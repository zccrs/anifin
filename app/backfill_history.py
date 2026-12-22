"""一键补全用户追番/收藏作品缺失的历史季度元信息。

层级（低 -> 高）：
    builtin（镜像只读） -> official（官方 Git 增量，只读）
    -> local（本地自更新层） -> user upper（用户可写层，最高优先级）

本模块只做两件事：
1. 扫描追番/收藏作品在 metadata ``seasons`` 中表示的历史季（早于最新一季），
   检查用户可写层 upper 中是否已有对应季度的元数据；
2. 把缺失季度的元数据（nfo / 剧照 / 作品级 nfo 等）从现有 lower 层或
   catalog / 外部 TMDB 元数据写入 upper。永远不修改 builtin、official、local，
   也不覆盖 upper 中已有的文件。

任务状态持久化在 config 同目录的 ``backfill_history.json``，接口可轮询。
"""
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import uuid
from xml.sax.saxutils import escape

import config as C
import library
import meta_layout as ML

_HISTORY_LIMIT = 10
_META_SUFFIXES = (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".json")
_WORK_META_NAMES = ("tvshow.nfo", "movie.nfo", "poster.webp", "poster.jpg", "poster.png",
                    "fanart.jpg", "cast.json")
_SEASON_DIR_RE = re.compile(r"^season\s*0*(\d+)$", re.I)

_LOCK = threading.RLock()
_JOBS = {}
_ACTIVE = {}          # state_path -> job_id
_JOB_STATE = {}       # job_id -> state_path


# --------------------------------------------------------------------------
# 状态存储
# --------------------------------------------------------------------------
def _default_state_path():
    env = (os.environ.get("ANIFIN_BACKFILL_HISTORY_STATE") or "").strip()
    if env:
        return env
    cfg_path = str(getattr(C, "CFG_PATH", "/data/config.json") or "/data/config.json")
    return os.path.join(os.path.dirname(cfg_path) or "/data", "backfill_history.json")


state_path = _default_state_path


def _copy(obj):
    try:
        return json.loads(json.dumps(obj, ensure_ascii=False))
    except Exception:
        return dict(obj or {})


def _read_state(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"current": None, "history": []}


def _write_state(path, data):
    try:
        parent = os.path.dirname(str(path)) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = str(path) + ".tmp-" + uuid.uuid4().hex[:6]
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _persist(sp, job):
    """Persist current job, and move terminal jobs into history (dedupe by id)."""
    data = _read_state(sp)
    job_copy = _copy(job)
    data["current"] = job_copy
    if job_copy.get("status") not in ("queued", "running"):
        hist = [x for x in (data.get("history") or [])
                if isinstance(x, dict) and x.get("id") != job_copy.get("id")]
        data["history"] = ([job_copy] + hist)[:_HISTORY_LIMIT]
    _write_state(sp, data)


def _find_job(job_id, sp):
    job_id = str(job_id or "")
    if not job_id:
        return None
    job = _JOBS.get(job_id)
    if job:
        return job
    data = _read_state(sp)
    for cand in [data.get("current")] + list(data.get("history") or []):
        if isinstance(cand, dict) and str(cand.get("id") or "") == job_id:
            return cand
    return None


def _state_path_for(job_id, sp=None):
    if sp:
        return sp
    return _JOB_STATE.get(str(job_id or "")) or _default_state_path()


# --------------------------------------------------------------------------
# 路径与层级工具
# --------------------------------------------------------------------------
def _safe_rel(rel):
    rel = os.path.normpath(str(rel or "").strip("/"))
    if not rel or rel in (".", "..") or os.path.isabs(rel):
        return ""
    parts = rel.split("/")
    if ".." in parts or parts[0] not in ML.CATS:
        return ""
    return rel


def _is_whiteout(path):
    try:
        import stat as _stat
        info = os.lstat(path)
        return (_stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == 0
                and os.minor(info.st_rdev) == 0)
    except OSError:
        return False


def _season_dir_name(sn):
    return f"Season {int(sn):02d}"


def _find_season_dir(work_dir, sn):
    """在指定目录中找第 sn 季目录（兼容 Season 01 / Season 1 等写法）。"""
    try:
        names = sorted(os.listdir(work_dir))
    except OSError:
        return ""
    direct = os.path.join(work_dir, _season_dir_name(sn))
    if os.path.isdir(direct) and not os.path.islink(direct):
        if not _is_whiteout(direct):
            return direct
    for name in names:
        p = os.path.join(work_dir, name)
        if not os.path.isdir(p) or os.path.islink(p):
            continue
        m = _SEASON_DIR_RE.match(name)
        if m and int(m.group(1)) == int(sn):
            return p
    return ""


def _metadata_files(season_dir):
    out = []
    try:
        for root, _dirs, files in os.walk(season_dir):
            for name in sorted(files):
                if name.lower().endswith(_META_SUFFIXES):
                    out.append(os.path.join(root, name))
    except OSError:
        return []
    return out


def _nfo_count(season_dir):
    return sum(1 for p in _metadata_files(season_dir) if p.lower().endswith(".nfo"))


def _season_complete_in_upper(upper_work, sn, expected_eps=0):
    """用户可写层是否已经具备该季的完整元数据。whiteout 表示用户主动隐藏/删除。"""
    season_path = os.path.join(str(upper_work), _season_dir_name(sn))
    if _is_whiteout(season_path):
        return True, "whiteout"
    sdir = _find_season_dir(str(upper_work), sn)
    if not sdir:
        return False, ""
    nfos = _nfo_count(sdir)
    if nfos <= 0:
        return False, ""
    if expected_eps and nfos < expected_eps:
        return False, ""
    return True, ""


def _lower_roots(priority=None):
    """只读 lower 层，按优先级从高到低（永远不含 upper）。"""
    if priority is None:
        try:
            priority = ((C.load().get("meta_sync") or {}).get("priority") or "local")
        except Exception:
            priority = "local"
    off = (("official", ML.OFFICIAL_ROOT),)
    loc = (("local", ML.LOCAL_ROOT),)
    base = (("builtin", ML.BUILTIN_ROOT),)
    roots = list((loc + off) if str(priority).lower() != "official" else (off + loc))
    roots.extend(base)
    out = []
    for name, root in roots:
        if root and root not in [r for _, r in out]:
            out.append((name, root))
    return out


def _safe_upper_root(upper_root=None):
    root = os.path.abspath(str(upper_root or ML.USER_LAYER_ROOT))
    return root


def _ensure_inside(root, path):
    root = os.path.realpath(str(root))
    path = os.path.realpath(str(path))
    try:
        return os.path.commonpath((root, path)) == root
    except ValueError:
        return False


def _write_file_no_clobber(dst, content):
    """只在目标不存在时原子写入；绝不覆盖用户层已有文件。"""
    if os.path.lexists(dst):
        return False
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, ".bh-" + uuid.uuid4().hex[:8] + ".tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(content)
        if os.path.lexists(dst):
            return False
        os.replace(tmp, dst)
        return True
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _copy_file_no_clobber(src, dst, root):
    if os.path.lexists(dst):
        return False
    if not _ensure_inside(root, dst):
        return False
    try:
        with open(src, "rb") as fh:
            content = fh.read()
    except OSError:
        return False
    return _write_file_no_clobber(dst, content)


# --------------------------------------------------------------------------
# 作品 / 季度扫描
# --------------------------------------------------------------------------
def _season_map(work):
    """归一化 work['seasons'] -> {season_no: season_obj}。"""
    out = {}
    for si, s in enumerate((work or {}).get("seasons") or []):
        if not isinstance(s, dict):
            continue
        try:
            sn = int(s.get("season") if s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        if sn <= 0:
            continue
        out[sn] = s
    return out


def _season_eps(season_obj):
    return [e for e in (season_obj or {}).get("episodes") or [] if isinstance(e, dict)]


def _season_quarters(work, sn, season_obj):
    qs = set()
    try:
        for q in library.season_quarters(work, sn) or []:
            if q:
                qs.add(str(q))
    except Exception:
        pass
    for ep in _season_eps(season_obj):
        try:
            q = library.quarter_of_date(ep.get("aired"))
        except Exception:
            q = ""
        if q:
            qs.add(q)

    def key(q):
        try:
            return library._quarter_sort_key(q)
        except Exception:
            return str(q)

    return sorted(qs, key=key)


def _follow_refs(cfg, follow=None):
    """收集追番/收藏条目，去重并保留顺序。follow 可显式传入用于测试/API。"""
    refs = []
    seen = set()
    if follow is not None:
        sources = [follow]
    else:
        sources = []
        if isinstance(cfg, dict):
            for key in ("follow", "favorites", "favorite", "collections"):
                val = cfg.get(key)
                if isinstance(val, list):
                    sources.append(val)
    for arr in sources:
        for item in arr or []:
            if isinstance(item, dict):
                wid = str(item.get("id") or item.get("work_id") or "").strip()
                ref = dict(item)
            else:
                wid = str(item or "").strip()
                ref = {"id": wid}
            if not wid or wid in seen:
                continue
            seen.add(wid)
            ref["id"] = wid
            refs.append(ref)
    return refs


def _resolve_work(wid, meta_dir, works=None):
    if works is not None:
        if isinstance(works, dict):
            w = works.get(str(wid))
            if w:
                return dict(w) if isinstance(w, dict) else None
        elif isinstance(works, (list, tuple)):
            for w in works:
                if isinstance(w, dict) and str(w.get("id") or "") == str(wid):
                    return dict(w)
    try:
        w = library.get(meta_dir, str(wid))
        if w:
            return dict(w)
    except Exception:
        pass
    try:
        w = library.catalog_entry(str(wid))
        if w:
            return dict(w)
    except Exception:
        pass
    return None


def _upper_work_dir(rel, upper_root):
    return os.path.join(_safe_upper_root(upper_root), *rel.split("/"))


def scan_missing(cfg=None, *, meta_dir=None, upper_root=None, works=None,
                 follow=None, log=None):
    """扫描用户追番/收藏作品缺失的历史季度（旧季），生成去重后的缺失列表。

    历史季 = 作品 metadata ``seasons`` 中季号小于最新季号的季。
    “缺失” = 用户可写层 upper 中没有该季完整的元数据（nfo 数量不足/目录不存在）。
    返回 {"ok": True, "missing": [...], "total": N, ...}。
    """
    cfg = cfg if isinstance(cfg, dict) else (cfg or {})
    if not cfg:
        try:
            cfg = C.load()
        except Exception:
            cfg = {}
    meta_dir = meta_dir or cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    upper = _safe_upper_root(upper_root)
    refs = _follow_refs(cfg, follow=follow)
    missing = []
    seen_keys = set()
    seen_works = set()
    unresolved = []
    for ref in refs:
        wid = str(ref.get("id") or "")
        if wid in seen_works:
            continue
        seen_works.add(wid)
        work = _resolve_work(wid, meta_dir, works=works)
        if not work:
            unresolved.append(wid)
            continue
        rel = _safe_rel(ref.get("path") or work.get("path") or "")
        if not rel:
            unresolved.append(wid)
            continue
        smap = _season_map(work)
        nums = sorted(smap)
        if len(nums) <= 1:
            continue
        max_sn = max(nums)
        upper_work = _upper_work_dir(rel, upper)
        if _is_whiteout(upper_work):
            continue
        for sn in nums:
            if sn >= max_sn:
                continue
            expected = len(_season_eps(smap.get(sn)))
            complete, _why = _season_complete_in_upper(upper_work, sn, expected)
            if complete:
                continue
            key = f"{wid}:S{int(sn)}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            item = {
                "key": key,
                "work_id": wid,
                "title": str(work.get("title") or ref.get("name") or wid),
                "path": rel,
                "year": str(work.get("year") or ""),
                "season": int(sn),
                "season_dir": f"Season {int(sn):02d}",
                "quarters": _season_quarters(work, sn, smap.get(sn)),
                "expected_episodes": expected,
                "status": "pending",
                "source": "",
                "note": "",
                "attempts": 0,
                "updated": 0,
            }
            missing.append(item)
    result = {
        "ok": True,
        "missing": missing,
        "total": len(missing),
        "works_with_missing": len({x["work_id"] for x in missing}),
        "scanned_follows": len(refs),
        "unresolved": unresolved,
        "upper_root": upper,
        "meta_dir": str(meta_dir),
    }
    if log:
        log(f"历史季度缺失扫描：追番/收藏 {len(refs)} 部，缺失 {len(missing)} 季"
            + (f"，未找到作品 {len(unresolved)} 部" if unresolved else ""))
    return result


# --------------------------------------------------------------------------
# 元数据来源与写入
# --------------------------------------------------------------------------
def _local_source_season(rel, sn):
    """在 lower 层（不含 upper）寻找已有 season 目录及文件。"""
    for layer, root in _lower_roots():
        work_dir = os.path.join(str(root), *rel.split("/"))
        sdir = _find_season_dir(work_dir, sn)
        if sdir and _metadata_files(sdir):
            return layer, work_dir, sdir
    return "", "", ""


def _copy_work_level_metadata(src_work_dir, dst_work_dir, upper_root):
    copied = 0
    for name in _WORK_META_NAMES:
        src = os.path.join(src_work_dir, name)
        if not os.path.isfile(src) or os.path.islink(src):
            continue
        dst = os.path.join(dst_work_dir, name)
        if _copy_file_no_clobber(src, dst, upper_root):
            copied += 1
    return copied


def _copy_season_metadata(src_season_dir, dst_season_dir, upper_root):
    copied = 0
    for src in _metadata_files(src_season_dir):
        rel = os.path.relpath(src, src_season_dir)
        dst = os.path.join(dst_season_dir, rel)
        if _copy_file_no_clobber(src, dst, upper_root):
            copied += 1
    return copied


def _catalog_season_rows(work, sn):
    smap = _season_map(work)
    rows = []
    for e in _season_eps(smap.get(sn)):
        rows.append({
            "season": int(sn),
            "ep": e.get("ep"),
            "name": str(e.get("name") or ""),
            "plot": str(e.get("plot") or e.get("overview") or ""),
            "aired": str(e.get("aired") or ""),
            "rating": str(e.get("rating") or ""),
            "thumb": str(e.get("thumb") or ""),
            "file": str(e.get("file") or ""),
        })
    return rows


def _fetch_external_rows(work, sn):
    """外部元数据兜底：TMDB 中文分集页（可被测试 patch）。无数据返回 []。"""
    tid = str((work or {}).get("tmdb") or "").strip()
    if not tid.isdigit():
        return []
    import meta_auto
    url = f"https://www.themoviedb.org/tv/{tid}/season/{int(sn)}?language=zh-CN"
    try:
        page = meta_auto._http_text(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    if 'class="card"' not in (page or ""):
        return []
    rows = meta_auto.parse_tmdb_season(page, int(sn))
    return [dict(x, season=int(sn)) for x in rows or [] if isinstance(x, dict)]


def _safe_filename_part(text):
    txt = re.sub(r'[\\/:*?"<>|]', "_", str(text or "")).strip()
    return txt[:150] or "未命名"


def _episode_base_name(work, sn, ep_row):
    thumb = str(ep_row.get("thumb") or "")
    if thumb:
        base = os.path.splitext(os.path.basename(thumb.replace("\\", "/")))[0]
        if base.lower().endswith("-thumb"):
            base = base[:-6]
        if base:
            return _safe_filename_part(base)
    ep = ep_row.get("ep")
    try:
        ep = int(ep)
    except (TypeError, ValueError):
        ep = 0
    title = _safe_filename_part(work.get("title") or work.get("name") or "未命名")
    return f"{title} - S{int(sn):02d}E{ep:02d}"


def _episode_nfo(work, sn, ep_row):
    ep = ep_row.get("ep")
    try:
        ep = int(ep)
    except (TypeError, ValueError):
        ep = 0
    title = work.get("title") or work.get("name") or ""
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        "<episodedetails>\n"
        f"  <title>{escape(str(ep_row.get('name') or ''))}</title>\n"
        f"  <plot>{escape(str(ep_row.get('plot') or ''))}</plot>\n"
        f"  <aired>{escape(str(ep_row.get('aired') or ''))}</aired>\n"
        f"  <rating>{escape(str(ep_row.get('rating') or ''))}</rating>\n"
        f"  <season>{int(sn)}</season>\n"
        f"  <episode>{ep}</episode>\n"
        f"  <year>{escape(str(work.get('year') or ''))}</year>\n"
        f"  <showtitle>{escape(str(title))}</showtitle>\n"
        "</episodedetails>\n"
    )


def _copy_thumb_for_row(rel, ep_row, dst_season_dir, upper_root):
    thumb = str(ep_row.get("thumb") or "").strip().replace("\\", "/")
    if not thumb or os.path.isabs(thumb) or ".." in thumb.split("/"):
        return False
    for _layer, root in _lower_roots():
        src = os.path.join(str(root), *rel.split("/"), *thumb.split("/"))
        if os.path.isfile(src):
            dst = os.path.join(dst_season_dir, os.path.basename(thumb))
            if _copy_file_no_clobber(src, dst, upper_root):
                return True
    return False


def _write_rows_metadata(work, rel, sn, rows, dst_season_dir, upper_root):
    """由分集元数据写入 missing 的 nfo（不覆盖已有文件），返回新增文件数。"""
    created = 0
    for row in rows:
        base = _episode_base_name(work, sn, row)
        nfo_path = os.path.join(dst_season_dir, base + ".nfo")
        if not os.path.lexists(nfo_path):
            if _write_file_no_clobber(nfo_path, _episode_nfo(work, sn, row).encode("utf-8")):
                created += 1
        _copy_thumb_for_row(rel, row, dst_season_dir, upper_root)
    return created


def _fill_item(item, work, upper_root, log=None):
    """处理一个缺失季。返回 (status, source, note, created_files)。"""
    rel = _safe_rel(item.get("path") or (work or {}).get("path") or "")
    sn = int(item.get("season") or 0)
    wid = str(item.get("work_id") or "")
    if not rel or sn <= 0:
        return "unfillable", "", "作品路径或季号无效", 0
    if not work:
        work = {"id": wid, "title": item.get("title") or wid, "path": rel}
    upper_root = _safe_upper_root(upper_root)
    upper_work = os.path.join(upper_root, *rel.split("/"))
    dst_season = os.path.join(upper_work, _season_dir_name(sn))
    if _is_whiteout(upper_work) or _is_whiteout(dst_season):
        return "skipped", "upper", "用户层已隐藏该季度", 0
    if not _ensure_inside(upper_root, dst_season):
        return "unfillable", "", "目标路径越出用户可写层", 0

    expected = len(_season_eps(_season_map(work).get(sn)))
    complete, why = _season_complete_in_upper(upper_work, sn, expected)
    if complete:
        return "skipped", "upper", "用户层已存在" if why != "whiteout" else "用户层已隐藏", 0

    created_total = 0
    sources = []

    # 1) 现有 lower 层（local / official / builtin）直接复制元数据文件
    layer, src_work, src_season = _local_source_season(rel, sn)
    if src_season:
        os.makedirs(dst_season, exist_ok=True)
        created = _copy_season_metadata(src_season, dst_season, upper_root)
        created += _copy_work_level_metadata(src_work, upper_work, upper_root)
        if created:
            created_total += created
            sources.append(layer)
            complete, _ = _season_complete_in_upper(upper_work, sn, expected)
            if complete:
                return "filled", "+".join(sources), f"已从 {layer} 层补齐 {created_total} 个文件", created_total
        nfos = _nfo_count(dst_season)
        if nfos and (not expected or nfos >= expected):
            return "skipped", layer, "用户层已存在", 0

    # 2) catalog / 内置作品 metadata 的分集信息（补齐 lower 层缺少的剩余分集）
    rows = _catalog_season_rows(work, sn)
    if rows:
        os.makedirs(dst_season, exist_ok=True)
        created = _write_rows_metadata(work, rel, sn, rows, dst_season, upper_root)
        if created:
            created_total += created
            sources.append("catalog")
        complete, _ = _season_complete_in_upper(upper_work, sn, expected)
        if created_total and complete:
            return "filled", "+".join(sources), f"已补齐 {created_total} 个文件（{'/'.join(sources)}）", created_total

    # 3) 外部元数据（TMDB）；异常向上抛以记录 failed 并可重试
    try:
        rows = _fetch_external_rows(work, sn)
    except Exception as exc:                       # noqa: BLE001
        if created_total:
            return "filled", "+".join(sources), (
                f"已部分补齐 {created_total} 个文件，外部来源失败: {str(exc)[:100]}"), created_total
        return "failed", "external", f"外部元数据获取失败: {str(exc)[:120]}", 0
    if rows:
        os.makedirs(dst_season, exist_ok=True)
        created = _write_rows_metadata(work, rel, sn, rows, dst_season, upper_root)
        if created:
            created_total += created
            sources.append("external")
    if created_total:
        complete, _ = _season_complete_in_upper(upper_work, sn, expected)
        note = (f"已补齐 {created_total} 个文件（{'/'.join(sources)}）" if complete
                else f"已部分补齐 {created_total} 个文件（{'/'.join(sources)}）")
        return "filled", "+".join(sources), note, created_total
    if _nfo_count(dst_season):
        return "skipped", "", "用户层已存在", 0
    return "unfillable", "", "无可用元数据来源（本地/外部均缺失）", 0


# --------------------------------------------------------------------------
# Job 管理（状态 / 幂等 / 去重 / 重试）
# --------------------------------------------------------------------------
def _new_job(items, retry_of=""):
    now = int(time.time())
    return {
        "id": "bh_" + str(int(time.time() * 1000)) + "_" + uuid.uuid4().hex[:6],
        "kind": "backfill_history",
        "status": "queued",
        "running": False,
        "total": len(items),
        "done": 0,
        "filled": 0,
        "skipped": 0,
        "unfillable": 0,
        "failed": 0,
        "percent": 0,
        "current": "",
        "started": now,
        "updated": now,
        "ended": 0,
        "retry_of": retry_of or "",
        "error": "",
        "items": items,
    }


def _new_item(item):
    out = _copy(item)
    out.setdefault("status", "pending")
    out.setdefault("attempts", 0)
    out.setdefault("source", "")
    out.setdefault("note", "")
    out.setdefault("updated", 0)
    return out


def _recount(job):
    counts = {"filled": 0, "skipped": 0, "unfillable": 0, "failed": 0, "pending": 0}
    for it in job.get("items") or []:
        st = str(it.get("status") or "pending")
        if st not in counts:
            counts[st] = 0
        counts[st] = counts.get(st, 0) + 1
    job["total"] = len(job.get("items") or [])
    job["filled"] = counts.get("filled", 0)
    job["skipped"] = counts.get("skipped", 0)
    job["unfillable"] = counts.get("unfillable", 0)
    job["failed"] = counts.get("failed", 0)
    job["done"] = job["filled"] + job["skipped"] + job["unfillable"] + job["failed"]
    job["percent"] = int(job["done"] * 100 / job["total"]) if job.get("total") else 100
    return counts


def _logging(log, msg):
    if log:
        try:
            log(msg)
        except Exception:
            pass


def _run_job(job_id, cfg, *, meta_dir=None, upper_root=None, works=None, log=None,
             state_path=None):
    sp = state_path or _state_path_for(job_id)
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return
        job.update(status="running", running=True, updated=int(time.time()),
                   started=job.get("started") or int(time.time()))
        _recount(job)
        _persist(sp, job)
    worked = 0
    try:
        for item in list(job.get("items") or []):
            with _LOCK:
                if job.get("status") not in ("running", "queued"):
                    break
                item["attempts"] = int(item.get("attempts") or 0) + 1
                job["current"] = f"{item.get('title') or item.get('work_id')} S{int(item.get('season') or 0):02d}"
                _persist(sp, job)
            try:
                work = _resolve_work(str(item.get("work_id") or ""), meta_dir or (cfg or {}).get("meta_dir"), works=works)
                status, source, note, created = _fill_item(item, work, upper_root, log=log)
                if created:
                    worked += int(created)
            except Exception as exc:                # noqa: BLE001
                status, source, note, created = "failed", "", f"补全失败: {str(exc)[:140]}", 0
            with _LOCK:
                item.update(status=status, source=source, note=note,
                            updated=int(time.time()))
                _recount(job)
                job["updated"] = int(time.time())
                _persist(sp, job)
        with _LOCK:
            _recount(job)
            total = job.get("total") or 0
            if job.get("failed") and job["failed"] >= total and total > 0:
                job["status"] = "failed"
            elif job.get("failed"):
                job["status"] = "partial"
            else:
                job["status"] = "done"
            job["running"] = False
            job["ended"] = int(time.time())
            job["updated"] = job["ended"]
            job["current"] = ""
            if job.get("failed") and not job.get("error"):
                job["error"] = f"{job['failed']} 个季度补全失败，可重试"
            _recount(job)
            _persist(sp, job)
            if _ACTIVE.get(sp) == job_id:
                _ACTIVE.pop(sp, None)
        if worked:
            try:
                library.invalidate()
            except Exception:
                pass
            try:
                ML.request_view_reload(wait=False, log=log)
            except Exception:
                pass
        _logging(log, "历史季度元信息补全完成："
                   f"total={job.get('total')} filled={job.get('filled')} "
                   f"skipped={job.get('skipped')} unfillable={job.get('unfillable')} "
                   f"failed={job.get('failed')} status={job.get('status')}")
    except Exception as exc:                        # noqa: BLE001
        with _LOCK:
            if job:
                job.update(status="failed", running=False, ended=int(time.time()),
                           updated=int(time.time()), error=str(exc)[:200])
                _persist(sp, job)
                if _ACTIVE.get(sp) == job_id:
                    _ACTIVE.pop(sp, None)
        _logging(log, f"历史季度元信息补全任务异常：{str(exc)[:160]}")


def start(cfg=None, *, background=True, retry=False, retry_of=None,
          meta_dir=None, upper_root=None, works=None, follow=None,
          log=None, state_path=None, dedupe=True):
    """启动补全任务。

    - 相同 state 下已有运行中任务：dedupe=True 时返回已有任务（幂等去重）；
    - retry=True：从 retry_of（缺省为当前/最近任务）提取 failed/unfillable 项重试；
    - 默认后台线程执行，返回 {"ok": True, "deduped": False, "job": ...}。
    """
    cfg = cfg if isinstance(cfg, dict) else (cfg or {})
    if not cfg:
        try:
            cfg = C.load()
        except Exception:
            cfg = {}
    sp = state_path or _default_state_path()
    with _LOCK:
        active_id = _ACTIVE.get(sp)
        active = _JOBS.get(active_id) if active_id else None
        if active and active.get("status") in ("queued", "running"):
            if dedupe:
                return {"ok": True, "deduped": True, "job": _copy(active)}
            return {"ok": False, "error": "已有历史季度补全任务在运行", "job": _copy(active)}

        prev = None
        if retry:
            prev = _find_job(retry_of, sp) if retry_of else None
            if prev is None:
                data = _read_state(sp)
                cand = data.get("current")
                if not cand:
                    hist = data.get("history") or []
                    cand = hist[0] if hist else None
                prev = cand
            if not isinstance(prev, dict):
                return {"ok": False, "error": "找不到可重试的任务"}
            retry_items = []
            for it in prev.get("items") or []:
                if str(it.get("status") or "") in ("failed", "unfillable"):
                    x = _copy(it)
                    x.update(status="pending", note="", updated=0)
                    retry_items.append(x)
            if not retry_items:
                return {"ok": False, "error": "没有失败或无法补全的季度可重试"}
            retry_id = str(prev.get("id") or "")
            items = retry_items
        else:
            scan = scan_missing(cfg, meta_dir=meta_dir, upper_root=upper_root,
                                works=works, follow=follow, log=log)
            if not scan.get("ok"):
                return scan
            items = scan.get("missing") or []
            retry_id = ""

        job = _new_job([_new_item(it) for it in items], retry_of=retry_id)
        _JOBS[job["id"]] = job
        _JOB_STATE[job["id"]] = sp
        _ACTIVE[sp] = job["id"]
        _recount(job)
        _persist(sp, job)

    args = (job["id"], cfg)
    kwargs = dict(meta_dir=meta_dir, upper_root=upper_root, works=works,
                  log=log, state_path=sp)
    if background:
        threading.Thread(target=_run_job, args=args, kwargs=kwargs, daemon=True).start()
        return {"ok": True, "deduped": False, "job": _copy(job)}
    _run_job(*args, **kwargs)
    return {"ok": True, "deduped": False, "job": _copy(_JOBS.get(job["id"]) or job)}


def status(job_id=None, state_path=None):
    """返回任务状态，供 UI 轮询。job_id 缺省返回当前/最近任务。"""
    sp = state_path or _state_path_for(job_id)
    with _LOCK:
        data = _read_state(sp)
        if job_id:
            job = _find_job(job_id, sp)
            if job is None:
                return {"ok": False, "error": "找不到补全任务", "job": None}
            if (str(job.get("id") or "") not in _JOBS
                    and job.get("status") in ("queued", "running")):
                job = dict(job)
                job.update(status="failed", running=False,
                           error=job.get("error") or "任务中断（服务重启）",
                           ended=job.get("ended") or int(time.time()))
                _write_state(sp, {**data, "current": job})
            return {"ok": True, "job": _copy(job)}
        active_id = _ACTIVE.get(sp)
        job = _JOBS.get(active_id) if active_id else None
        if job is None:
            job = data.get("current")
            if isinstance(job, dict) and job.get("status") in ("queued", "running"):
                job = dict(job)
                job.update(status="failed", running=False,
                           error=job.get("error") or "任务中断（服务重启）",
                           ended=job.get("ended") or int(time.time()))
                _write_state(sp, {**data, "current": job})
        hist = data.get("history") or []
        return {
            "ok": True,
            "job": _copy(job) if isinstance(job, dict) else None,
            "current": _copy(job) if isinstance(job, dict) else None,
            "status": (job or {}).get("status") if isinstance(job, dict) else "idle",
            "running": bool(isinstance(job, dict) and job.get("status") in ("queued", "running")),
            "history": _copy(hist),
        }


def reset_memory():
    """测试辅助：清理进程内任务缓存（不影响磁盘状态）。"""
    with _LOCK:
        _JOBS.clear()
        _ACTIVE.clear()
        _JOB_STATE.clear()
