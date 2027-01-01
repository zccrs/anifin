"""一键补全用户追番/收藏作品缺失的历史季度元信息。

层级（低 -> 高）：
    builtin（镜像只读） -> official（官方 Git 增量，只读）
    -> upper（唯一用户可写层，最高优先级）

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
                if isinstance(x, dict) and x.get("id") != job_copy.get("id")
                and not _is_legacy_empty_job(x)]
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
    off = (("official", ML.OFFICIAL_ROOT),)
    base = (("builtin", ML.BUILTIN_ROOT),)
    roots = list(off + base)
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


_SERIES_ID_KEYS = ("series_id", "seriesId", "seriesid")
_SERIES_TITLE_KEYS = ("series_title", "seriesTitle", "seriestitle")
_SEASON_MARK_RE = re.compile(r"第\s*([0-9一二三四五六七八九十]+)\s*季")
_SEASON_EN_RE = re.compile(r"(?:season|\bS)\s*(\d+)", re.I)
_TMDB_SERIES_ID_RE = re.compile(r"^tmdb:(\d+)$", re.I)
_QUARTER_PATH_RE = re.compile(r"(\d{4})年-(冬季番|春季番|夏季番|秋季番)")


def _cn_to_int(value):
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    digits = {c: i for i, c in enumerate("零一二三四五六七八九")}
    if text == "十":
        return 10
    if text.startswith("十"):
        return 10 + digits.get(text[1:], 0)
    if "十" in text:
        a, b = text.split("十", 1)
        return digits.get(a, 0) * 10 + (digits.get(b, 0) if b else 0)
    return digits.get(text, 0)


def _cn_num(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    if n < 0:
        return str(n)
    if n < 10:
        return "零一二三四五六七八九"[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return ("" if tens == 1 else "零一二三四五六七八九"[tens]) + "十" + ("" if ones == 0 else "零一二三四五六七八九"[ones])
    return str(n)


def _season_label_text(sn):
    try:
        sn = int(sn)
    except (TypeError, ValueError):
        return ""
    return f"第{_cn_num(sn)}季" if sn > 0 else ""


def _season_from_title_strict(text):
    """只从标题/季标签提取明确的季号（第N季 / Season N / Sxx），不把“第2部分”当季号。"""
    text = str(text or "")
    m = _SEASON_MARK_RE.search(text)
    if m:
        return _cn_to_int(m.group(1))
    m = _SEASON_EN_RE.search(text)
    if m:
        try:
            return int(m.group(1))
        except (TypeError, ValueError):
            return 0
    return 0


def _series_identity(work, ref=None):
    """返回 (group_key, series_id, series_title)；没有显式系列字段时返回空。"""
    work = work or {}
    ref = ref or {}
    sid = ""
    for k in _SERIES_ID_KEYS:
        v = work.get(k) if work.get(k) not in (None, "") else ref.get(k)
        if v is not None and str(v).strip():
            sid = str(v).strip()
            break
    stitle = ""
    for k in _SERIES_TITLE_KEYS:
        v = work.get(k) if work.get(k) not in (None, "") else ref.get(k)
        if v is not None and str(v).strip():
            stitle = str(v).strip()
            break
    if sid:
        return f"id:{sid}", sid, stitle or str(work.get("title") or ref.get("name") or "")
    if stitle:
        return f"title:{stitle}", "", stitle
    return "", "", ""


def _series_season_of_work(work, nums=None):
    """单季拆分作品的“系列季号”：标题季号优先（拆分后结构季号恒为 1），其次显式 season_number。"""
    work = work or {}
    nums = sorted(_season_map(work)) if nums is None else list(nums or [])
    if len(nums) > 1:
        return 0
    for text in (work.get("title"), work.get("name"), work.get("season_label")):
        sn = _season_from_title_strict(text)
        if sn > 0:
            return sn
    for k in ("season_number", "seasonNumber", "seasonnumber"):
        v = work.get(k)
        if v in (None, ""):
            continue
        try:
            sn = int(float(v))
        except (TypeError, ValueError):
            sn = 0
        if sn > 0:
            return sn
    if len(nums) == 1:
        try:
            return int(nums[0])
        except (TypeError, ValueError):
            return 0
    return 1 if (work.get("title") or work.get("name")) else 0


def _tmdb_id_for_work(work):
    work = work or {}
    tid = str(work.get("tmdb") or "").strip()
    if tid.isdigit():
        return tid
    for k in _SERIES_ID_KEYS:
        m = _TMDB_SERIES_ID_RE.match(str(work.get(k) or "").strip())
        if m:
            return m.group(1)
    return ""


def _item_display_title(item):
    item = item or {}
    disp = str(item.get("display_title") or "").strip()
    if disp:
        return disp
    title = str(item.get("title") or item.get("work_title") or item.get("work_id") or "").strip()
    label = str(item.get("season_label") or "").strip()
    try:
        sn = int(item.get("season") or 0)
    except (TypeError, ValueError):
        sn = 0
    if label and title and label not in title:
        return f"{title} {label}"
    if title:
        if sn > 0 and not _season_from_title_strict(title) and not label:
            return f"{title} {_season_label_text(sn)}"
        return title
    return label or (f"S{sn:02d}" if sn > 0 else "")


def _parse_tmdb_series_seasons(html_text, tid):
    """从 TMDB 剧集页解析季列表（HTML 兜底）。"""
    out = {}
    tid = str(tid or "")
    if not tid:
        return []
    pat = re.compile(r"/tv/%s/season/(\d+)" % re.escape(tid))
    for m in pat.finditer(html_text or ""):
        try:
            sn = int(m.group(1))
        except (TypeError, ValueError):
            continue
        if sn <= 0:
            continue
        out.setdefault(sn, {"season": sn, "name": _season_label_text(sn),
                            "air_date": "", "episode_count": 0})
    return [out[k] for k in sorted(out)]


def _fetch_series_seasons(work):
    """查询 TMDB 系列的季列表；失败返回 []（可被测试 patch）。"""
    tid = _tmdb_id_for_work(work)
    if not tid:
        return []
    key = (os.environ.get("TMDB_API_KEY") or "").strip()
    if key:
        try:
            import tmdb as _tmdb
            url = f"https://api.themoviedb.org/3/tv/{tid}?api_key={key}&language=zh-CN"
            data = _tmdb._get(url)
            rows = []
            for s in (data or {}).get("seasons") or []:
                if not isinstance(s, dict):
                    continue
                try:
                    sn = int(s.get("season_number"))
                except (TypeError, ValueError):
                    continue
                if sn <= 0:
                    continue
                try:
                    cnt = int(s.get("episode_count") or 0)
                except (TypeError, ValueError):
                    cnt = 0
                rows.append({"season": sn, "name": str(s.get("name") or _season_label_text(sn)),
                             "air_date": str(s.get("air_date") or ""),
                             "episode_count": cnt})
            if rows:
                return sorted(rows, key=lambda x: x["season"])
        except Exception:
            pass
    try:
        import meta_auto
        page = meta_auto._http_text(
            f"https://www.themoviedb.org/tv/{tid}?language=zh-CN", timeout=8)
    except Exception:
        return []
    return _parse_tmdb_series_seasons(page, tid)


def _missing_season_work_path(series_title, sn, info, rep_work):
    """为不在 catalog 的缺失整季生成稳定的单季作品路径与展示标题。"""
    base = str(series_title or (rep_work or {}).get("title") or "").strip()
    # 去掉标题中的季号和之后的副标题（如“无职转生 第二季 ～到了异世界～” → “无职转生”）
    base = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*季.*$", "", base).strip() or base
    for suffix in (" Season", " season"):
        idx = base.rfind(suffix)
        if idx > 0:
            base = base[:idx].strip() or base
            break
    label = _season_label_text(sn)
    display = f"{base} {label}".strip() if label and label not in base else base
    info = info or {}
    air = str(info.get("air_date") or info.get("aired") or "").strip()
    year = air[:4] if re.match(r"^\d{4}", air) else ""
    quarter = ""
    if air:
        try:
            quarter = library.quarter_of_date(air) or ""
        except Exception:
            quarter = ""
    if not quarter:
        m = _QUARTER_PATH_RE.search(str((rep_work or {}).get("path") or ""))
        if m:
            quarter = m.group(0)
            if not year:
                year = m.group(1)
    if not year:
        year = str((rep_work or {}).get("year") or "").strip()
    if not quarter:
        quarter = f"{year}年-冬季番" if year else "未定档"
    rel = f"动漫/{quarter}/{display} ({year})" if year else f"动漫/{quarter}/{display}"
    return _safe_rel(rel), display, year, quarter


def _missing_season_item(group, sn, info, upper):
    works = [x for x in group if isinstance(x, dict)]
    rep = next((x for x in works if _tmdb_id_for_work(x)), works[0] if works else {})
    series_title = ""
    series_id = ""
    for w in works:
        _key, sid, st = _series_identity(w)
        if not series_id and sid:
            series_id = sid
        if not series_title and st:
            series_title = st
    if not series_title:
        series_title = str(rep.get("title") or rep.get("name") or "").strip()
    rel, display, year, quarter = _missing_season_work_path(series_title, sn, info, rep)
    if not rel:
        return None
    upper_work = _upper_work_dir(rel, upper)
    if _is_whiteout(upper_work):
        return None
    expected = 0
    try:
        expected = int((info or {}).get("episode_count") or 0)
    except (TypeError, ValueError):
        expected = 0
    target_sn = 1  # 拆分后的单季作品目录结构恒为 Season 01
    complete, _why = _season_complete_in_upper(upper_work, target_sn, expected)
    if complete:
        return None
    tmdb_id = _tmdb_id_for_work(rep) or _tmdb_id_for_work({"series_id": series_id})
    rep_id = str(rep.get("id") or "")
    label = _season_label_text(sn)
    return {
        "key": f"{rep_id}:S{int(sn)}",
        "work_id": rep_id,
        "title": series_title,
        "work_title": str(rep.get("title") or rep.get("name") or series_title),
        "display_title": display,
        "path": rel,
        "year": str(year or ""),
        "season": int(sn),
        "season_label": label,
        "season_dir": _season_dir_name(target_sn),
        "target_season": target_sn,
        "tmdb_season": int(sn),
        "quarters": [quarter] if quarter else [],
        "expected_episodes": expected,
        "status": "pending",
        "source": "",
        "note": "缺失整季（不在 catalog）",
        "missing_season": True,
        "series_id": series_id,
        "series_title": series_title,
        "tmdb": tmdb_id,
        "attempts": 0,
        "updated": 0,
    }


def _scan_work_history_items(ref, work, rel, upper, seen_keys, missing):
    """原有逻辑：多季合并作品检查早于最新季的季在 upper 是否完整。"""
    wid = str((work or {}).get("id") or ref.get("id") or "")
    smap = _season_map(work)
    nums = sorted(smap)
    if len(nums) <= 1:
        return
    max_sn = max(nums)
    upper_work = _upper_work_dir(rel, upper)
    if _is_whiteout(upper_work):
        return
    title = str(work.get("title") or ref.get("name") or wid)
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
        label = _season_label_text(sn)
        try:
            display = library.season_title(work, sn) or f"{title} {label}".strip()
        except Exception:
            display = f"{title} {label}".strip()
        item = {
            "key": key,
            "work_id": wid,
            "title": title,
            "work_title": title,
            "display_title": display,
            "path": rel,
            "year": str(work.get("year") or ""),
            "season": int(sn),
            "season_label": label,
            "season_dir": f"Season {int(sn):02d}",
            "target_season": int(sn),
            "tmdb_season": int(sn),
            "quarters": _season_quarters(work, sn, smap.get(sn)),
            "expected_episodes": expected,
            "status": "pending",
            "source": "",
            "note": "",
            "attempts": 0,
            "updated": 0,
        }
        missing.append(item)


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
                 follow=None, work_ids=None, log=None):
    """扫描用户追番/收藏作品缺失的历史季度（旧季），生成去重后的缺失列表。

    历史季 = 作品 metadata ``seasons`` 中季号小于最新季号的季；
    拆分后的单季作品按 series_id / series_title 聚合为同一系列，
    补齐系列中早于最新已知季、但 catalog 里缺失的整季（按 TMDB 系列季信息生成可补全项）。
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
    target_infos = []
    target_ids = []
    for raw_wid in (work_ids or []):
        wid = str(raw_wid or "").strip()
        if wid and wid not in target_ids:
            target_ids.append(wid)
    if target_ids:
        known_ref_ids = {str(ref.get("id") or "") for ref in refs}
        for wid in target_ids:
            work = _resolve_work(wid, meta_dir, works=works)
            if not work:
                continue
            rel = _safe_rel(work.get("path") or "")
            if not rel:
                continue
            ref = {"id": wid, "name": str(work.get("title") or work.get("name") or ""), "path": rel}
            if wid in known_ref_ids:
                for old_ref in refs:
                    if str(old_ref.get("id") or "") == wid:
                        old_ref.setdefault("path", rel)
                continue
            refs.append(ref)
            known_ref_ids.add(wid)
        for wid in target_ids:
            work = _resolve_work(wid, meta_dir, works=works)
            if not work:
                continue
            ref = {"id": wid, "name": str(work.get("title") or work.get("name") or ""),
                   "path": _safe_rel(work.get("path") or "")}
            _gkey, sid, stitle = _series_identity(work, ref)
            sn = _series_season_of_work(work)
            target_infos.append({
                "work_id": wid,
                "title": str(work.get("title") or work.get("name") or ""),
                "display_title": _item_display_title({
                    "work_id": wid, "title": work.get("title") or work.get("name") or "",
                    "series_title": stitle, "season": sn,
                    "season_label": _season_label_text(sn) if sn > 0 else "",
                }),
                "season": sn,
                "season_label": _season_label_text(sn) if sn > 0 else "",
                "series_id": sid,
                "series_title": stitle,
            })
    missing = []
    seen_keys = set()
    seen_works = set()
    unresolved = []
    # 先解析全部作品，再按显式系列字段聚合；无系列字段的保持原有按作品扫描。
    resolved = []          # [(ref, work, rel)]
    series_groups = {}     # group_key -> {"works": [work...], "series_id": "", "series_title": ""}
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
        resolved.append((ref, work, rel))
        gkey, sid, stitle = _series_identity(work, ref)
        if gkey:
            grp = series_groups.setdefault(gkey, {"works": [], "series_id": "", "series_title": ""})
            grp["works"].append(work)
            if not grp["series_id"] and sid:
                grp["series_id"] = sid
            if not grp["series_title"] and stitle:
                grp["series_title"] = stitle

    # 1) 原有按作品的历史季检查（多季合并作品）
    for ref, work, rel in resolved:
        _scan_work_history_items(ref, work, rel, upper, seen_keys, missing)

    # 2) 拆分后的单季作品：按系列聚合，找出缺失的历史整季
    for gkey, grp in series_groups.items():
        works_in_group = [w for w in grp["works"] if isinstance(w, dict)]
        if not works_in_group:
            continue
        known = set()
        for work in works_in_group:
            nums = sorted(_season_map(work))
            if len(nums) > 1:
                known.update(int(x) for x in nums if int(x) > 0)
            else:
                sn = _series_season_of_work(work, nums)
                if sn > 0:
                    known.add(int(sn))
        if not known:
            continue
        max_known = max(known)
        if max_known <= 1:
            continue
        missing_sns = [sn for sn in range(1, max_known) if sn not in known]
        if not missing_sns:
            continue
        # 缺失整季不在 catalog 时，按 TMDB 系列查季信息（失败不影响识别）
        rep = next((w for w in works_in_group if _tmdb_id_for_work(w)), works_in_group[0])
        season_infos = {}
        try:
            for info in _fetch_series_seasons(rep) or []:
                if not isinstance(info, dict):
                    continue
                try:
                    sn = int(info.get("season"))
                except (TypeError, ValueError):
                    continue
                if sn > 0:
                    season_infos.setdefault(sn, info)
        except Exception:
            season_infos = {}
        for sn in missing_sns:
            item = _missing_season_item(works_in_group, sn, season_infos.get(sn) or {}, upper)
            if not item:
                continue
            key = item.get("key") or ""
            if key in seen_keys:
                continue
            seen_keys.add(key)
            missing.append(item)

    # 结果按系列/季稳定排序，便于 UI 展示与测试
    missing.sort(key=lambda x: (
        str(x.get("series_id") or x.get("series_title") or x.get("work_id") or ""),
        int(x.get("season") or 0),
        str(x.get("work_id") or ""),
    ))
    result = {
        "ok": True,
        "missing": missing,
        "total": len(missing),
        "works_with_missing": len({x["work_id"] for x in missing}),
        "scanned_follows": len(refs),
        "unresolved": unresolved,
        "upper_root": upper,
        "meta_dir": str(meta_dir),
        "targets": target_infos,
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


def _is_poster_thumb(thumb):
    base = os.path.basename(str(thumb or "").strip().replace("\\", "/")).lower()
    return base in library.POSTER_NAMES


def _catalog_season_rows(work, sn):
    smap = _season_map(work)
    rows = []
    for e in _season_eps(smap.get(sn)):
        thumb = str(e.get("thumb") or "")
        if _is_poster_thumb(thumb):
            thumb = ""
        rows.append({
            "season": int(sn),
            "ep": e.get("ep"),
            "name": str(e.get("name") or ""),
            "plot": str(e.get("plot") or e.get("overview") or ""),
            "aired": str(e.get("aired") or ""),
            "rating": str(e.get("rating") or ""),
            "thumb": thumb,
            "file": str(e.get("file") or ""),
        })
    return rows


def _tmdb_api_key():
    return (os.environ.get("TMDB_API_KEY") or "").strip()


def _fetch_external_rows(work, sn):
    """外部元数据兜底：优先 TMDB API（有 key），再退化到中文分集页（可被测试 patch）。无数据返回 []。"""
    tid = str((work or {}).get("tmdb") or "").strip()
    if not tid.isdigit():
        return []
    key = _tmdb_api_key()
    if key:
        try:
            import tmdb as _tmdb
            data = _tmdb._get(f"https://api.themoviedb.org/3/tv/{tid}/season/{int(sn)}?api_key={key}&language=zh-CN")
            rows = []
            for e in (data or {}).get("episodes") or []:
                if not isinstance(e, dict):
                    continue
                try:
                    ep = int(e.get("episode_number") or 0)
                except (TypeError, ValueError):
                    ep = 0
                if ep <= 0:
                    continue
                rows.append({
                    "season": int(sn), "ep": ep,
                    "name": str(e.get("name") or ""),
                    "plot": str(e.get("overview") or ""),
                    "aired": str(e.get("air_date") or ""),
                    "rating": str(e.get("vote_average") or ""),
                })
            if rows:
                return rows
        except Exception:
            pass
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
    if _is_poster_thumb(thumb):
        thumb = ""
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
    if not thumb or _is_poster_thumb(thumb) or os.path.isabs(thumb) or ".." in thumb.split("/"):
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


def _tvshow_nfo(work, item):
    """缺失整季生成的最小 tvshow.nfo，便于合并视图识别作品与系列信息。"""
    title = work.get("title") or item.get("display_title") or item.get("title") or ""
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        "<tv>",
        f"  <title>{escape(str(title))}</title>",
        f"  <year>{escape(str(work.get('year') or item.get('year') or ''))}</year>",
    ]
    tmdb_id = str(work.get("tmdb") or item.get("tmdb") or "").strip()
    if tmdb_id:
        lines.append(f"  <tmdbid>{escape(tmdb_id)}</tmdbid>")
    series_id = str(item.get("series_id") or work.get("series_id") or "").strip()
    if series_id:
        lines.append(f"  <series_id>{escape(series_id)}</series_id>")
    label = str(item.get("season_label") or "").strip()
    if label:
        lines.append(f"  <season_label>{escape(label)}</season_label>")
    try:
        sn = int(item.get("season") or 0)
    except (TypeError, ValueError):
        sn = 0
    if sn > 0:
        lines.append(f"  <season_number>{sn}</season_number>")
    lines.append("</tv>")
    return "\n".join(lines) + "\n"


def _synthetic_missing_work(item, base_work):
    """缺失整季复用单季作品结构：用系列/季信息覆盖临时 work 供外部抓取与写入。"""
    work = dict(base_work or {})
    series_title = str(item.get("series_title") or item.get("title") or "").strip()
    display = str(item.get("display_title") or "").strip()
    if not display:
        display = _item_display_title(item)
    if not display:
        display = series_title or str(work.get("title") or "")
    tmdb_id = str(item.get("tmdb") or "").strip() or _tmdb_id_for_work(work)
    if not tmdb_id:
        tmdb_id = _tmdb_id_for_work({"series_id": item.get("series_id") or ""})
    work.update({
        "id": str(item.get("work_id") or work.get("id") or ""),
        "title": display,
        "name": display,
        "year": str(item.get("year") or work.get("year") or ""),
        "tmdb": tmdb_id,
        "path": str(item.get("path") or work.get("path") or ""),
        "series_id": str(item.get("series_id") or work.get("series_id") or ""),
        "series_title": series_title,
        "seasons": [],
    })
    return work


def _fill_item(item, work, upper_root, log=None):
    """处理一个缺失季。返回 (status, source, note, created_files)。"""
    rel = _safe_rel(item.get("path") or (work or {}).get("path") or "")
    sn = int(item.get("season") or 0)
    target_sn = int(item.get("target_season") or sn)
    tmdb_sn = int(item.get("tmdb_season") or sn)
    missing_season = bool(item.get("missing_season"))
    wid = str(item.get("work_id") or "")
    if not rel or sn <= 0 or target_sn <= 0:
        return "unfillable", "", "作品路径或季号无效", 0
    if not work:
        work = {"id": wid, "title": item.get("title") or wid, "path": rel}
    if missing_season:
        work = _synthetic_missing_work(item, work)
    upper_root = _safe_upper_root(upper_root)
    upper_work = os.path.join(upper_root, *rel.split("/"))
    dst_season = os.path.join(upper_work, _season_dir_name(target_sn))
    if _is_whiteout(upper_work) or _is_whiteout(dst_season):
        return "skipped", "upper", "用户层已隐藏该季度", 0
    if not _ensure_inside(upper_root, dst_season):
        return "unfillable", "", "目标路径越出用户可写层", 0

    try:
        expected = int(item.get("expected_episodes") or 0)
    except (TypeError, ValueError):
        expected = 0
    if expected <= 0:
        expected = len(_season_eps(_season_map(work).get(target_sn)))
    complete, why = _season_complete_in_upper(upper_work, target_sn, expected)
    if complete:
        return "skipped", "upper", "用户层已存在" if why != "whiteout" else "用户层已隐藏", 0

    created_total = 0
    sources = []

    def _finish_missing():
        if missing_season and created_total:
            try:
                _write_file_no_clobber(
                    os.path.join(upper_work, "tvshow.nfo"),
                    _tvshow_nfo(work, item).encode("utf-8"))
            except Exception:
                pass

    # 1) 现有 lower 层（local / official / builtin）直接复制元数据文件
    if not missing_season:
        layer, src_work, src_season = _local_source_season(rel, target_sn)
        if src_season:
            os.makedirs(dst_season, exist_ok=True)
            created = _copy_season_metadata(src_season, dst_season, upper_root)
            created += _copy_work_level_metadata(src_work, upper_work, upper_root)
            if created:
                created_total += created
                sources.append(layer)
                complete, _ = _season_complete_in_upper(upper_work, target_sn, expected)
                if complete:
                    return "filled", "+".join(sources), f"已从 {layer} 层补齐 {created_total} 个文件", created_total
            nfos = _nfo_count(dst_season)
            if nfos and (not expected or nfos >= expected):
                return "skipped", layer, "用户层已存在", 0

    # 2) catalog / 内置作品 metadata 的分集信息（补齐 lower 层缺少的剩余分集）
    rows = _catalog_season_rows(work, target_sn)
    if rows:
        os.makedirs(dst_season, exist_ok=True)
        created = _write_rows_metadata(work, rel, target_sn, rows, dst_season, upper_root)
        if created:
            created_total += created
            sources.append("catalog")
        complete, _ = _season_complete_in_upper(upper_work, target_sn, expected)
        if created_total and complete:
            _finish_missing()
            return "filled", "+".join(sources), f"已补齐 {created_total} 个文件（{'/'.join(sources)}）", created_total

    # 3) 外部元数据（TMDB）；异常向上抛以记录 failed 并可重试
    try:
        rows = _fetch_external_rows(work, tmdb_sn)
    except Exception as exc:                       # noqa: BLE001
        if created_total:
            _finish_missing()
            return "filled", "+".join(sources), (
                f"已部分补齐 {created_total} 个文件，外部来源失败: {str(exc)[:100]}"), created_total
        return "failed", "external", f"外部元数据获取失败: {str(exc)[:120]}", 0
    if rows:
        os.makedirs(dst_season, exist_ok=True)
        created = _write_rows_metadata(work, rel, target_sn, rows, dst_season, upper_root)
        if created:
            created_total += created
            sources.append("external")
    if created_total:
        _finish_missing()
        complete, _ = _season_complete_in_upper(upper_work, target_sn, expected)
        note = (f"已补齐 {created_total} 个文件（{'/'.join(sources)}）" if complete
                else f"已部分补齐 {created_total} 个文件（{'/'.join(sources)}）")
        return "filled", "+".join(sources), note, created_total
    if _nfo_count(dst_season):
        return "skipped", "", "用户层已存在", 0
    return "unfillable", "", "无可用元数据来源（本地/外部均缺失）", 0


# --------------------------------------------------------------------------
# Job 管理（状态 / 幂等 / 去重 / 重试）
# --------------------------------------------------------------------------
def _is_legacy_empty_job(job):
    """历史遗留的 0/0 任务没有触发作品上下文，界面不再展示。"""
    if not isinstance(job, dict):
        return False
    try:
        total = int(job.get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    if total > 0 or job.get("items"):
        return False
    return not (job.get("targets") or job.get("target_work_id") or job.get("target_title") or job.get("target_display"))


def _new_job(items, retry_of="", targets=None, scope="follow"):
    now = int(time.time())
    targets = [x for x in (targets or []) if isinstance(x, dict)]
    first_target = targets[0] if targets else {}
    return {
        "id": "bh_" + str(int(time.time() * 1000)) + "_" + uuid.uuid4().hex[:6],
        "kind": "backfill_history",
        "scope": "work" if (scope == "work" or targets) else "follow",
        "targets": _copy(targets),
        "target_work_id": str(first_target.get("work_id") or ""),
        "target_title": str(first_target.get("title") or ""),
        "target_display": str(first_target.get("display_title") or ""),
        "target_series_title": str(first_target.get("series_title") or ""),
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
        "current_work_id": "",
        "current_title": "",
        "current_season": 0,
        "current_season_label": "",
        "current_display": "",
        "last_item": None,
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
    if not out.get("display_title"):
        out["display_title"] = _item_display_title(out)
    if not out.get("season_label"):
        try:
            sn = int(out.get("season") or 0)
        except (TypeError, ValueError):
            sn = 0
        if sn > 0:
            out["season_label"] = _season_label_text(sn)
    return out


def _item_record(item):
    """任务记录中保留的最小项信息：work_id / 标题 / 季，供 UI 展示。"""
    item = item or {}
    try:
        sn = int(item.get("season") or 0)
    except (TypeError, ValueError):
        sn = 0
    return {
        "work_id": str(item.get("work_id") or ""),
        "title": str(item.get("title") or ""),
        "display_title": _item_display_title(item),
        "season": sn,
        "season_label": str(item.get("season_label") or _season_label_text(sn)),
        "status": str(item.get("status") or ""),
        "note": str(item.get("note") or ""),
        "source": str(item.get("source") or ""),
    }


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
                disp = _item_display_title(item)
                job["current"] = f"{disp or item.get('title') or item.get('work_id')} S{int(item.get('season') or 0):02d}"
                job["current_work_id"] = str(item.get("work_id") or "")
                job["current_title"] = str(item.get("title") or "")
                job["current_season"] = int(item.get("season") or 0)
                job["current_season_label"] = str(item.get("season_label") or _season_label_text(item.get("season") or 0))
                job["current_display"] = disp
                _persist(sp, job)
            try:
                work = _resolve_work(str(item.get("work_id") or ""), meta_dir or (cfg or {}).get("meta_dir"), works=works)
                status, source, note, created = _fill_item(item, work, upper_root, log=log)
                if created:
                    worked += int(created)
                    try:
                        import jf_refresh
                        rel = _safe_rel(item.get("path") or (work or {}).get("path") or "")
                        sn = int(item.get("target_season") or item.get("season") or 0)
                        if rel and sn > 0:
                            upper_work = os.path.join(_safe_upper_root(upper_root),
                                                      *rel.split("/"))
                            dst_season = os.path.join(upper_work, _season_dir_name(sn))
                            jf_refresh.notify_paths([upper_work, dst_season],
                                                    reason="backfill",
                                                    meta_dir=meta_dir)
                    except Exception:               # noqa: BLE001
                        pass
            except Exception as exc:                # noqa: BLE001
                status, source, note, created = "failed", "", f"补全失败: {str(exc)[:140]}", 0
            with _LOCK:
                item.update(status=status, source=source, note=note,
                            updated=int(time.time()))
                job["last_item"] = _item_record(item)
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
            job["current_display"] = ""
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
          work_ids=None, meta_dir=None, upper_root=None, works=None, follow=None,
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
            targets = prev.get("targets") or []
        else:
            scan = scan_missing(cfg, meta_dir=meta_dir, upper_root=upper_root,
                                works=works, follow=follow, work_ids=work_ids, log=log)
            if not scan.get("ok"):
                return scan
            items = scan.get("missing") or []
            targets = scan.get("targets") or []
            retry_id = ""

        job = _new_job([_new_item(it) for it in items], retry_of=retry_id,
                       targets=targets,
                       scope=("work" if (work_ids or targets) else "follow"))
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
            if _is_legacy_empty_job(job):
                job = None
            elif isinstance(job, dict) and job.get("status") in ("queued", "running"):
                job = dict(job)
                job.update(status="failed", running=False,
                           error=job.get("error") or "任务中断（服务重启）",
                           ended=job.get("ended") or int(time.time()))
                _write_state(sp, {**data, "current": job})
        hist = [x for x in (data.get("history") or []) if not _is_legacy_empty_job(x)]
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
