"""统一的视频管理与播放地址解析单入口。

把原先分散在 video_store / download_manager / placeholder / proxy 的
“视频是否存在、是否有效、.strm 内容解析、标准路径/多版本命名、写入 .strm”
全部收敛到 :class:`VideoManager`：

- 真实视频有效性统一校验：必须有 fid、fc/isdir 非目录、文件大小非 0；
  占位 .strm 永远不算真实视频；空目录与 0 字节文件可在预检时清理。
- 支持 115 / 夸克 / 懒猫网盘本地目录。
- 解析真实 `.strm`（``/v/115|quark/local/...`` 或 http(s)）与伪装占位 URL，
  并映射到标准虚拟存储路径。
- 写入 / 更新 `.strm`（覆盖同版本占位、同集多版本互不覆盖）、版本标签读取、
  标准路径、重命名整理。
- 下载编排统一入口（下单预检/选源/试看入队/触发引擎/完成收尾）也挂在
  :class:`VideoManager` 上，内部委托 ``download_manager`` 的编排实现，
  调用方不再直接依赖 ``download_manager``。

旧模块里的函数保留为薄 wrapper，兼容现有导入与测试 patch。
"""
import glob
import os
import re
import time
import urllib.parse

import config as C
import cloud_gate
import meta_layout as ML
import strm_verify
import videolayout as layout
import video_store

ROOT = "/懒猫网盘"
VIDEO_EXTS = tuple(layout.VIDEO_EXTS)

_SAMPLE_RE = re.compile(r"(?i)(?:^|[ ._-])(sample|trailer|preview)(?:$|[ ._-])")


# ---------------- 通用小工具（模块级，便于旧模块薄 wrapper） ----------------
def _entry_name(entry):
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("n") or entry.get("name") or entry.get("file_name") or "")


def _entry_size(entry):
    if not isinstance(entry, dict):
        return 0
    raw = entry.get("s")
    if raw in (None, ""):
        raw = entry.get("size")
    if raw in (None, ""):
        raw = entry.get("file_size")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes")


def is_dir_entry(provider, entry):
    """115 目录项没有 fid 或 fc=0；夸克目录项 is_dir=True。"""
    if not isinstance(entry, dict):
        return True
    provider = str(provider or "")
    if provider == "115":
        if "is_dir" in entry and _truthy(entry.get("is_dir")):
            return True
        if "fc" in entry and str(entry.get("fc")) == "0":
            return True
        return not str(entry.get("fid") or "").strip()
    if provider == "quark":
        if _truthy(entry.get("is_dir")):
            return True
        if "fc" in entry and str(entry.get("fc")) == "0":
            return True
        return False
    return False


def _video_ext_ok(name):
    return os.path.splitext(str(name or ""))[1].lower() in VIDEO_EXTS


def _sample_name(name):
    return bool(_SAMPLE_RE.search(os.path.splitext(str(name or ""))[0]))


def is_valid_video_entry(provider, entry):
    """真实视频文件统一有效性：fid、非目录、非 0 字节、视频扩展名。

    兼容测试/旧接口里可能省略 fc 的 115 文件项（无 fid 或 fc=0 仍判目录）。
    """
    if not isinstance(entry, dict) or is_dir_entry(provider, entry):
        return False
    fid = str(entry.get("fid") or "").strip()
    if not fid or fid == "0":
        return False
    name = _entry_name(entry)
    if not _video_ext_ok(name) or _sample_name(name):
        return False
    if _entry_size(entry) <= 0:
        return False
    return True


def _video_names_match(names, movie, season, episode):
    for name in names:
        stem, ext = os.path.splitext(str(name or ""))
        if ext.lower() not in VIDEO_EXTS or _SAMPLE_RE.search(stem):
            continue
        if movie:
            return True
        match = re.search(r"(?i)S(\d+)E(\d+)", stem)
        if match and int(match[1]) == int(season or 1) and int(match[2]) == int(episode or 1):
            return True
    return False


def _episode_from_video_name(name, movie=False, season=None, work=None):
    if not movie:
        m = re.search(r"(?i)S(\d{1,2})E(\d{1,4})", str(name or ""))
        if m:
            try:
                ps, pe = int(m.group(1)), int(m.group(2))
            except (TypeError, ValueError):
                return None
            if work is not None:
                import library as _L
                structural = _L.structural_season_numbers(work)
                sf = _L.series_fields(work)
                real_sn = int(sf.get("season_number") or 0)
                title_sn = _L._season_from_title(
                    str(work.get("title") or work.get("name") or "")) or 0
                expected_real = real_sn
                if expected_real <= 1 and title_sn > 1 and len(structural) == 1:
                    expected_real = title_sn
                if (len(structural) == 1 and expected_real > 0 and ps == expected_real
                        and structural[0] != ps):
                    ps = structural[0]
                elif season is not None and ps != int(season):
                    return None
                if season is not None:
                    mapped = _L.standard_episode_number(
                        work, season, pe, allow_offset=False)
                    if mapped is None:
                        return None
                    pe = mapped
            elif season is not None and ps != int(season):
                return None
            return ps, pe
        # Preserve-original-name downloads often use release names such as
        # "[Group] Title - 12.mkv" without SxxExx; parse those as well.
        try:
            from placeholder import episode_from_name
            ep = episode_from_name(name, season)
            if ep:
                if work is not None and season is not None:
                    import library as _L
                    mapped = _L.standard_episode_number(work, season, ep)
                    if mapped is None:
                        return None
                    ep = mapped
                return (int(season or 1), int(ep))
        except Exception:
            pass
    return (1, 1) if movie else None


def _add_existing_video(out, key, name, size, virtual):
    if not key or not name:
        return
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        size = 0
    info = {"name": str(name), "size": size, "path": virtual}
    old = out.get(key)
    if old is None:
        out[key] = dict(info, videos=[dict(info)])
        return
    vids = [dict(v) for v in (old.get("videos") or [])]
    if not vids:
        vids = [{k: old.get(k) for k in ("name", "size", "path")}]
    if not any(v.get("path") == virtual and v.get("name") == info["name"] for v in vids):
        vids.append(dict(info))
    vids.sort(key=lambda v: int(v.get("size") or 0), reverse=True)
    out[key] = dict(vids[0], videos=vids)


def _norm_variant_tag(value):
    return re.sub(r"[\s._\-–—]+", " ", str(value or "")).strip().lower()


def _variant_match_tag(value):
    text = str(value or "").strip()
    # Canonical filename suffixes already use the same separator and order.
    if re.search(r"\s+-\s+", text):
        return _norm_variant_tag(text)
    parsed = layout.version_from_title(text)
    return _norm_variant_tag(parsed or text)


def _strm_variant_from_fname(fname, movie=False, base_std=""):
    """从最终视频文件名提取版本后缀（如 [Group] - 1080p / 2160p）。"""
    stem = os.path.splitext(os.path.basename(str(fname or "")))[0].strip()
    if not stem:
        return ""
    tag = ""
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        if m:
            tag = m.group(1).strip(" ._-–—")
    elif base_std and stem.lower().startswith(base_std.lower()):
        rest = stem[len(base_std):]
        m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
        if m:
            tag = m.group(1).strip(" ._-–—")
    if not tag:
        try:
            tag = layout.version_from_title(stem)
        except Exception:
            tag = ""
    return re.sub(r'[\\/:*?"<>|]', "_", str(tag or "")).strip(" ._-–—")[:80]


def _strm_item_variant(name, movie=False, base_std=""):
    """解析已有 .strm 文件名的版本后缀。"""
    stem = os.path.splitext(str(name or ""))[0]
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        return m.group(1).strip(" ._-–—") if m else ""
    if base_std:
        if stem.lower() == base_std.lower():
            return ""
        if stem.lower().startswith(base_std.lower()):
            rest = stem[len(base_std):]
            m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
            if m:
                return m.group(1).strip(" ._-–—")
    return ""


_VARIANT_COUNTER_RE = re.compile(r"(?i)(?:^|[\s._\-–—]+)v\d+$")


def _strip_variant_counter(value):
    """去掉重复命名计数器（如 ``1080p - 10bit v2`` / ``- v2`` / ``v2``）。"""
    return _VARIANT_COUNTER_RE.sub("", str(value or "").strip()).strip(" ._-–—")


def _has_variant_counter(name):
    stem = os.path.splitext(os.path.basename(str(name or "")))[0]
    return bool(_VARIANT_COUNTER_RE.search(stem.strip()))


def _strm_canonical_stem(name):
    stem = os.path.splitext(os.path.basename(str(name or "")))[0].strip()
    return _strip_variant_counter(stem)


def _strm_entry_key(name, movie=False, base_std=""):
    """同一集同一来源的等价键：规范化版本标签，忽略 vN 重复计数器。"""
    stem = _strm_canonical_stem(name)
    tag = _strip_variant_counter(
        _strm_item_variant(stem + ".mkv", movie=movie, base_std=base_std))
    norm = _norm_variant_tag(tag)
    return ("tag", norm) if norm else ("stem", _norm_variant_tag(stem))


def _movie_base_std(work):
    return re.sub(r'[\\/:*?"<>|]', "_",
                  str((work or {}).get("title") or "").strip())[:150]


def _virtual_join(*parts):
    out = ""
    for part in parts:
        s = str(part or "").strip("/")
        if not s:
            continue
        out = out + "/" + s
    return out or "/"


class VideoManager:
    """Anifin 视频存在性、有效性与 .strm 播放地址的统一管理者。"""

    def __init__(self, cfg=None, log=None):
        self.cfg = cfg if cfg is not None else C.load()
        self._explicit_log = log
        self.log = log or (lambda *a, **k: None)
        # Per-instance precheck memo; network reads still go through
        # cloud_gate's process-wide short cache and account limiter.
        self._cloud_list_cache = {}
        self._cloud_list_ttl = cloud_gate.list_cache_ttl()

    # ---------------- 目标与目录辅助 ----------------
    def resolve_target(self, target):
        return video_store.resolve_target(self.cfg, target)

    def mount_type(self, mount_id):
        return video_store.mount_type(self.cfg, mount_id)

    def targets(self, target=None):
        raw = [target] if target is not None else [
            self.cfg.get("video_target"), self.cfg.get("video_fallback_target")]
        out = []
        for item in raw:
            if not isinstance(item, dict) or not item:
                continue
            try:
                out.append(self.resolve_target(item))
            except Exception:
                out.append(item)
        return out

    def target_virtual_base(self, target):
        virtual = str((target or {}).get("virtual") or "").strip()
        if virtual:
            return virtual.rstrip("/")
        mid = str((target or {}).get("mount_id") or "")
        if mid:
            mount = video_store.mounts.find(self.cfg, mid)
            if mount and mount.get("name"):
                return "/" + str(mount["name"]).strip("/")
            return ""
        path = str((target or {}).get("path") or "").strip()
        if path:
            return ROOT + "/" + path.strip("/")
        return ""

    # 旧名称兼容
    def _existing_video_virtual_base(self, target):
        return self.target_virtual_base(target)

    def standard_path(self, work, season=None, episode=None, ext=".mkv"):
        """标准视频落盘相对路径（不创建目录/文件）。"""
        return layout.target_path({"video_dir": "/virtual"}, work, season, episode, ext)

    def episode_plan(self, work, task, names):
        return layout.episode_plan(work, task, names)

    def plan_episodes(self, work, task, names):
        return layout.episode_plan(work, task, names)

    def normalize_cloud(self, task, work, items, provider):
        import cloud_layout
        return cloud_layout.normalize_cloud(self.cfg, task, work, items, provider)

    def normalize_with(self, adapter, root, task, work, items):
        import cloud_layout
        return cloud_layout.normalize(adapter, root, work, task, items)

    def normalize(self, adapter, root, task, work, items):
        return self.normalize_with(adapter, root, task, work, items)

    def cloud_adapter(self, dest, provider):
        import cloud_layout
        return cloud_layout.CloudLayout(self.cfg, dest, provider)

    def variant_from_fname(self, fname, movie=False, base_std=""):
        return _strm_variant_from_fname(fname, movie=movie, base_std=base_std)

    def version_from_title(self, title):
        return layout.version_from_title(title)

    def read_version(self, name, movie=False, base_std=""):
        return _strm_item_variant(name, movie=movie, base_std=base_std)

    # ---------------- 115 / 夸克 / 本地 目录遍历 ----------------
    def _cloud_list(self, provider, cookie, cid, loader):
        now = time.monotonic()
        key = (provider, cookie, str(cid))
        hit = self._cloud_list_cache.get(key)
        if hit and now - hit[0] < self._cloud_list_ttl:
            return list(hit[1])
        # Network reads go through v115.list_dir / quark list_dir, which use
        # cloud_gate's process-wide cache, concurrency limit and cooldown.
        data = list(loader() or [])
        self._cloud_list_cache[key] = (now, data)
        return list(data)

    def _list_115(self, cookie, cid):
        return self._cloud_list(
            "115", cookie, cid,
            lambda: video_store.v115.list_dir(cookie, str(cid)) or [])

    def _list_quark(self, cookie, cid):
        return self._cloud_list(
            "quark", cookie, cid,
            lambda: (video_store.quark_offline.list_dir(cookie, str(cid)) or {}).get("files") or [])

    def clear_cloud_list_cache(self):
        self._cloud_list_cache.clear()
        cloud_gate.invalidate("115")
        cloud_gate.invalidate("quark")

    @staticmethod
    def _child_dir(provider, entries, name):
        want = str(name or "")
        dirs = [x for x in (entries or []) if is_dir_entry(provider, x)]
        for x in dirs:
            if _entry_name(x) == want:
                return x
        # 旧 {tmdb-ID} 作品目录兼容：规范目录不存在时复用等价旧目录。
        for x in dirs:
            if layout.folder_matches(_entry_name(x), want):
                return x
        return None

    def _walk_cloud(self, provider, list_fn, cookie, root_cid, parts):
        cid = str(root_cid or "")
        if not cid:
            return ""
        for part in parts or []:
            if not part:
                continue
            child = self._child_dir(provider, list_fn(cookie, cid), part)
            if child is None:
                return ""
            cid = str(child.get("cid") if provider == "115" else child.get("fid"))
            if not cid:
                cid = str(child.get("fid") or "")
            if not cid:
                return ""
        return cid

    def _walk_115(self, cookie, root_cid, parts):
        cid = str(root_cid or "")
        if not cid:
            return ""
        for part in parts or []:
            if not part:
                continue
            child = self._child_dir("115", self._list_115(cookie, cid), part)
            if child is None:
                return ""
            cid = str(child.get("cid") or child.get("fid") or "")
            if not cid:
                return ""
        return cid

    def _walk_quark(self, cookie, root_cid, parts):
        cid = str(root_cid or "")
        if not cid:
            return ""
        for part in parts or []:
            if not part:
                continue
            child = self._child_dir("quark", self._list_quark(cookie, cid), part)
            if child is None:
                return ""
            cid = str(child.get("fid") or "")
            if not cid:
                return ""
        return cid

    def _record(self, target, provider, entry, season, episode, virtual_dir):
        name = _entry_name(entry)
        size = _entry_size(entry)
        return {
            "season": int(season),
            "episode": int(episode),
            "name": name,
            "size": size,
            "path": _virtual_join(virtual_dir, name),
            "provider": provider,
            "fid": str(entry.get("fid") or ""),
            "pc": str(entry.get("pc") or entry.get("pickcode") or entry.get("pick_code") or ""),
            "mount_id": str(target.get("mount_id") or ""),
            "source": "storage",
        }

    @staticmethod
    def _work_dir_keys(work, title_dir, movie):
        """云端作品目录匹配键：(tmdb 标记, 归一化标题, 年份)。"""
        tmdb = "" if movie else layout._tmdb_of(work)
        year = layout._year_of(work)
        stem = re.sub(r"(?i)\s*\{tmdb-\d+\}", "", str(title_dir or "")).strip()
        stem = re.sub(r"\s*\(\d{4}\)$", "", stem).strip()
        return tmdb, stem, year

    def _cloud_work_dirs(self, provider, cookie, root, cat, title_dir, work, movie):
        """列出该作品在云端可能对应的作品目录 [(目录名, cid)]，当前规范目录优先。

        结论（c_8p1koy 复核）：保留旧目录兼容，不删除。生产仍有大量带
        ``{tmdb-ID}`` 的云端作品目录（元数据 path 含 tmdb 或历史目录）以及改名前的
        旧标题目录；只认当前单一目录会把本地 .strm 指向的真实视频隐藏。规范目录
        仍排在最前；写入侧统一复用旧目录（videolayout.folder_matches）。
        """
        list_fn = self._list_115 if provider == "115" else self._list_quark
        walk = self._walk_115 if provider == "115" else self._walk_quark
        try:
            cat_cid = walk(cookie, root, [cat])
        except Exception:
            return []
        if not cat_cid:
            return []
        tmdb, stem, year = self._work_dir_keys(work, title_dir, movie)
        if movie:
            cur_season = 0
        else:
            import library as _L
            cur_season = _L._season_from_title(title_dir) or 0
            if not cur_season:
                try:
                    cur_season = int(work.get("season_number") or 0)
                except (TypeError, ValueError):
                    cur_season = 0
            if not cur_season:
                cur_season = layout._series_season_number(work)

        def _sibling_season(name):
            import library as _L
            return _L._season_from_title(str(name or "")) or 0

        def _stem_of(name):
            s = re.sub(r"(?i)\s*\{tmdb-\d+\}", "", str(name or "")).strip()
            s = re.sub(r"\s*\(\d{4}\)$", "", s).strip()
            return re.sub(r"\s+", " ", s)

        out, seen, sibs = [], set(), []
        for e in list_fn(cookie, cat_cid):
            if not is_dir_entry(provider, e):
                continue
            name = _entry_name(e)
            if provider == "115":
                cid = str(e.get("cid") or e.get("fid") or "")
            else:
                cid = str(e.get("fid") or "")
            if not cid:
                continue
            if name == title_dir:
                out.append((name, cid))
                seen.add(cid)
                continue
            ok = False
            if tmdb:
                ok = bool(re.search(r"(?i)\{tmdb-%s\}" % re.escape(tmdb), name))
            else:
                o_stem = _stem_of(name)
                ok = bool(o_stem) and bool(stem) and (
                    o_stem == stem or o_stem.startswith(stem + " ")
                    or stem.startswith(o_stem + " "))
                if ok and year and ("(%s)" % year) not in name:
                    ok = False
            if ok and not movie:
                # 同一 tmdb 的多季作品：只纳同季（或旧目录无季标签）的兄弟目录
                sib_season = _sibling_season(name)
                if cur_season:
                    ok = sib_season in (0, cur_season)
                else:
                    ok = sib_season == 0
            if ok:
                sibs.append((name, cid))
        for name, cid in sorted(sibs):
            if cid not in seen:
                out.append((name, cid))
                seen.add(cid)
        return out

    def _iter_115_records(self, target, work, season=None, episode=None):
        mid = str(target.get("mount_id") or "")
        cookie = video_store.cookies(self.cfg, mid)
        root = str(target.get("cid") or "")
        if not cookie or not root:
            return
        movie = layout._category(work) == "电影"
        base = self.target_virtual_base(target)
        cat = layout._category(work)
        title_dir = layout.movie_folder_name(work) if movie else layout.series_folder_name(work)
        dirs = self._cloud_work_dirs("115", cookie, root, cat, title_dir, work, movie)
        seen_dirs, seen_files = set(), set()
        for _dname, wcid in dirs:
            if not wcid or wcid in seen_dirs:
                continue
            seen_dirs.add(wcid)
            if movie:
                vdir = _virtual_join(base, cat, title_dir)
                for x in self._list_115(cookie, wcid):
                    if not is_valid_video_entry("115", x):
                        continue
                    key = (str(x.get("fid") or ""), _entry_name(x))
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    yield self._record(target, "115", x, 1, 1, vdir)
                continue
            for sd in self._list_115(cookie, wcid):
                if not is_dir_entry("115", sd):
                    continue
                sname = _entry_name(sd)
                m = re.fullmatch(r"Season\s+(\d+)", sname, re.I)
                if not m:
                    continue
                sn = int(m.group(1))
                if season is not None and sn != int(season):
                    continue
                scid = str(sd.get("cid") or sd.get("fid") or "")
                if not scid:
                    continue
                vdir = _virtual_join(base, cat, title_dir, sname)
                for x in self._list_115(cookie, scid):
                    if not is_valid_video_entry("115", x):
                        continue
                    parsed = _episode_from_video_name(_entry_name(x), season=sn, work=work)
                    if not parsed or int(parsed[0]) != sn:
                        continue
                    if episode is not None and int(parsed[1]) != int(episode):
                        continue
                    key = (str(x.get("fid") or ""), _entry_name(x))
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    yield self._record(target, "115", x, sn, parsed[1], vdir)

    def _iter_quark_records(self, target, work, season=None, episode=None):
        mid = str(target.get("mount_id") or "")
        cookie = video_store._require_quark_cookie(self.cfg, mid)
        root = str(target.get("cid") or "")
        if not cookie or not root:
            return
        movie = layout._category(work) == "电影"
        base = self.target_virtual_base(target)
        cat = layout._category(work)
        title_dir = layout.movie_folder_name(work) if movie else layout.series_folder_name(work)
        dirs = self._cloud_work_dirs("quark", cookie, root, cat, title_dir, work, movie)
        seen_dirs, seen_files = set(), set()
        for _dname, wcid in dirs:
            if not wcid or wcid in seen_dirs:
                continue
            seen_dirs.add(wcid)
            if movie:
                vdir = _virtual_join(base, cat, title_dir)
                for x in self._list_quark(cookie, wcid):
                    if not is_valid_video_entry("quark", x):
                        continue
                    key = (str(x.get("fid") or ""), _entry_name(x))
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    yield self._record(target, "quark", x, 1, 1, vdir)
                continue
            for sd in self._list_quark(cookie, wcid):
                if not is_dir_entry("quark", sd):
                    continue
                sname = _entry_name(sd)
                m = re.fullmatch(r"Season\s+(\d+)", sname, re.I)
                if not m:
                    continue
                sn = int(m.group(1))
                if season is not None and sn != int(season):
                    continue
                scid = str(sd.get("fid") or "")
                if not scid:
                    continue
                vdir = _virtual_join(base, cat, title_dir, sname)
                for x in self._list_quark(cookie, scid):
                    if not is_valid_video_entry("quark", x):
                        continue
                    parsed = _episode_from_video_name(_entry_name(x), season=sn, work=work)
                    if not parsed or int(parsed[0]) != sn:
                        continue
                    if episode is not None and int(parsed[1]) != int(episode):
                        continue
                    key = (str(x.get("fid") or ""), _entry_name(x))
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    yield self._record(target, "quark", x, sn, parsed[1], vdir)

    def _iter_local_records(self, target, work, season=None, episode=None):
        uid, path = target.get("uid"), str(target.get("path") or "")
        if not uid or not path:
            return
        movie = layout._category(work) == "电影"
        if movie:
            try:
                if ((season is not None and int(season) != 1) or
                        (episode is not None and int(episode) != 1)):
                    return
            except (TypeError, ValueError):
                return
        base = self.target_virtual_base(target)
        cat = layout._category(work)
        title_dir = layout.movie_folder_name(work) if movie else layout.series_folder_name(work)
        root_rel = "/" + "/".join([p for p in path.split("/") if p])
        work_rel = root_rel + "/" + cat + "/" + title_dir
        try:
            folder = video_store.drive.resolve(uid, work_rel, directory=True)
        except (ValueError, OSError):
            return
        if not folder.is_dir():
            # 旧 {tmdb-ID} 目录兼容：规范目录不存在时复用等价旧目录。
            try:
                cat_dir = video_store.drive.resolve(uid, root_rel + "/" + cat, directory=True)
                names = sorted(p.name for p in cat_dir.iterdir()
                               if p.is_dir() and not p.is_symlink()) if cat_dir.is_dir() else []
            except (ValueError, OSError):
                names = []
            legacy = next((n for n in names if layout.folder_matches(n, title_dir)), "")
            if not legacy:
                return
            try:
                folder = video_store.drive.resolve(
                    uid, root_rel + "/" + cat + "/" + legacy, directory=True)
            except (ValueError, OSError):
                return
            if not folder.is_dir():
                return
        if movie:
            vdir = _virtual_join(base, cat, title_dir)
            for p in folder.iterdir():
                if not p.is_file() or p.is_symlink():
                    continue
                name = p.name
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if not _video_ext_ok(name) or _sample_name(name) or size <= 0:
                    continue
                yield {"season": 1, "episode": 1, "name": name, "size": size,
                       "path": _virtual_join(vdir, name), "provider": "local",
                       "fid": "", "pc": "", "mount_id": "",
                       "source": "storage"}
            return
        for sd in folder.iterdir():
            if not sd.is_dir() or sd.is_symlink():
                continue
            m = re.fullmatch(r"Season\s+(\d+)", sd.name, re.I)
            if not m:
                continue
            sn = int(m.group(1))
            if season is not None and sn != int(season):
                continue
            try:
                files = list(sd.iterdir())
            except OSError:
                continue
            vdir = _virtual_join(base, cat, title_dir, sd.name)
            for p in files:
                parsed = _episode_from_video_name(p.name, season=sn, work=work)
                if not parsed or int(parsed[0]) != sn:
                    continue
                if episode is not None and int(parsed[1]) != int(episode):
                    continue
                if not p.is_file() or p.is_symlink():
                    continue
                name = p.name
                if not _video_ext_ok(name) or _sample_name(name):
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if size <= 0:
                    continue
                yield {"season": sn, "episode": int(parsed[1]), "name": name, "size": size,
                       "path": _virtual_join(vdir, name), "provider": "local",
                       "fid": "", "pc": "", "mount_id": "",
                       "source": "storage"}

    def _iter_target_records(self, target, work, season=None, episode=None):
        target = self.resolve_target(target) if isinstance(target, dict) else target
        if not isinstance(target, dict) or not target:
            return
        if target.get("mount_id"):
            typ = target.get("type") or self.mount_type(target["mount_id"])
            if typ == "quark":
                yield from self._iter_quark_records(target, work, season, episode)
            elif typ == "115":
                yield from self._iter_115_records(target, work, season, episode)
        elif target.get("uid") and target.get("path"):
            yield from self._iter_local_records(target, work, season, episode)

    # ---------------- 视频列表 / 有效性 / 清理 ----------------
    def list_videos(self, work, season=None, episode=None, target=None, cleanup=False):
        """返回某作品（可限定季/集）在存储目标中的有效真实视频列表。"""
        records = []
        if not isinstance(work, dict):
            return records
        if cleanup:
            try:
                self.cleanup_invalid_entries(work, season, episode)
            except Exception:
                pass
        for tgt in self.targets(target):
            try:
                for rec in self._iter_target_records(tgt, work):
                    if season is not None and int(rec["season"]) != int(season or 1):
                        continue
                    if episode is not None and int(rec["episode"]) != int(episode or 1):
                        continue
                    records.append(rec)
            except (ValueError, OSError, RuntimeError):
                if target is not None:
                    raise
        return records

    # 语义别名
    def videos(self, work, season=None, episode=None, target=None, cleanup=False):
        return self.list_videos(work, season, episode, target=target, cleanup=cleanup)

    def episode_videos(self, work, season=None, episode=None, target=None, cleanup=False):
        return self.list_videos(work, season, episode, target=target, cleanup=cleanup)

    def _record_matches_version(self, rec, work, version=None, source_size=None):
        if layout._category(work) == "电影":
            return True
        if version is None and source_size is None:
            return True
        wanted = _norm_variant_tag(self.version_from_title(version)) if version is not None else ""
        got = _variant_match_tag(self.variant_from_fname(rec.get("name"), movie=False))
        if wanted and got:
            if got != wanted:
                return False
        elif got:
            # A labelled target cannot be identified from an unlabelled source
            # by size alone; same-size releases can still be different versions.
            return False
        # Legacy files without a variant suffix have no reliable version
        # identity. For labelled targets, equal labels are also insufficient
        # without equal, known file sizes.
        try:
            source_size = int(source_size or 0)
            target_size = int(rec.get("size") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return source_size > 0 and target_size > 0 and source_size == target_size

    def _target_has_video(self, target, work, season=None, episode=None, source_title=None, source_size=None):
        sn, ep = int(season or 1), int(episode or 1)
        movie = layout._category(work) == "电影"
        version = source_title if source_title is not None else None
        for rec in self._iter_target_records(target, work):
            if movie:
                return True
            if (int(rec["season"]) == sn and int(rec["episode"]) == ep
                    and self._record_matches_version(rec, work, version, source_size)):
                return True
        return False

    def has_video(self, work, season=None, episode=None, target=None, source_title=None, source_size=None):
        """目标存储是否已存在有效视频（空目录/0 字节/占位 strm 不算）。"""
        targets = [target] if target is not None else [
            self.cfg.get("video_target"), self.cfg.get("video_fallback_target")]
        last_error = None
        for item in targets:
            if not isinstance(item, dict) or not item:
                continue
            try:
                if self._target_has_video(item, work, season, episode, source_title, source_size):
                    return True
            except (ValueError, OSError, RuntimeError) as exc:
                last_error = exc
                if target is not None:
                    raise
        if last_error is not None:
            # 网盘接口/挂载异常不能当成“没有视频”，否则预检会把已有集重新下单。
            raise last_error
        return False

    def _has_video_one(self, target, work, season=None, episode=None, source_title=None, source_size=None):
        return self._target_has_video(target, work, season, episode, source_title, source_size)

    def find_existing_video(self, target, work, season=None, episode=None, source_title=None, source_size=None):
        """已存在目标目录的视频时返回文件信息以便补写真实 .strm。"""
        target = self.resolve_target(target)
        if not isinstance(target, dict) or not target.get("mount_id"):
            return None
        typ = target.get("type") or self.mount_type(target["mount_id"])
        if typ not in ("115", "quark"):
            return None
        sn, ep = int(season or 1), int(episode or 1)
        movie = layout._category(work) == "电影"
        version = source_title if source_title is not None else None
        records = (self._iter_115_records(target, work) if typ == "115"
                   else self._iter_quark_records(target, work))
        for rec in records:
            if movie or (int(rec["season"]) == sn and int(rec["episode"]) == ep
                         and self._record_matches_version(rec, work, version, source_size)):
                return {"name": rec["name"], "fid": rec["fid"], "pc": rec["pc"],
                        "size": rec["size"],
                        "mount_id": str(target.get("mount_id") or ""),
                        "provider": typ}
        return None

    def real_video_present(self, work, season=None, episode=None):
        return self.has_video(work, season, episode)

    def check_existing_video(self, work, season, ep, source_title=None, source_size=None):
        """下载预检：任一可播放版本都满足本集，避免重复下载已有的 vN。"""
        try:
            self.cleanup_invalid_entries(work, season, ep)
        except Exception:
            pass
        # Follow checks are episode-level. Version matching here caused a source
        # release to be downloaded again whenever its existing file had a vN tag.
        if not self.has_video(work, season, ep):
            return False, None
        linked = None
        for tgt in self.targets():
            try:
                hit = self.find_existing_video(tgt, work, season, ep)
            except Exception:
                hit = None
            if hit:
                linked = hit
                break
        return True, linked

    def cleanup_invalid_entries(self, work, season=None, episode=None):
        """删除预检目标目录中的空目录与 0 字节视频文件（仅限视频名条目）。"""
        removed = []
        if not isinstance(work, dict):
            return removed
        sn, ep = int(season or 1), int(episode or 1)
        expected = layout.target_path({"video_dir": "/virtual"}, work, sn, ep)
        if not expected:
            return removed
        rel_dir = os.path.relpath(os.path.dirname(expected), "/virtual")
        parts = [p for p in rel_dir.split(os.sep) if p]
        for raw_target in (self.cfg.get("video_target"), self.cfg.get("video_fallback_target")):
            if not isinstance(raw_target, dict) or not raw_target:
                continue
            try:
                target = self.resolve_target(raw_target)
                if not target.get("mount_id"):
                    continue
                typ = target.get("type") or self.mount_type(target["mount_id"])
                if typ == "115":
                    removed.extend(self._cleanup_115_episode(target, work, parts))
                elif typ == "quark":
                    removed.extend(self._cleanup_quark_episode(target, work, parts))
            except Exception:
                continue
        return removed

    # 旧名称兼容
    def cleanup_invalid_video_entries(self, work, season=None, episode=None):
        return self.cleanup_invalid_entries(work, season, episode)

    def cleanup_invalid_videos(self, work, season=None, episode=None):
        return self.cleanup_invalid_entries(work, season, episode)

    def _cleanup_115_episode(self, target, work, parts):
        removed = []
        cookie = video_store.cookies(self.cfg, target["mount_id"])
        cid = str(target.get("cid") or "")
        if not cookie or not cid:
            return removed
        cid = self._walk_115(cookie, cid, parts)
        if not cid:
            return removed
        try:
            client = video_store.v115.client(cookie)
        except Exception:
            return removed
        for x in self._list_115(cookie, cid):
            name = _entry_name(x)
            if not _video_ext_ok(name):
                continue
            is_dir = is_dir_entry("115", x)
            zero = (not is_dir) and _entry_size(x) == 0
            if is_dir:
                child_id = str(x.get("cid") or x.get("fid") or "")
                try:
                    zero = zero or (not self._list_115(cookie, child_id))
                except Exception:
                    zero = False
            if not zero:
                continue
            fid = str((x.get("cid") or x.get("fid") or "") if is_dir
                      else (x.get("fid") or ""))
            if not fid:
                continue
            try:
                import v115
                r = v115.call(cookie, client, "fs_delete", {"fid": fid})
                if isinstance(r, dict) and r.get("state"):
                    removed.append({"name": name, "id": fid,
                                    "kind": "dir" if is_dir else "zero"})
            except Exception:
                pass
        if removed:
            self.clear_cloud_list_cache()
        return removed

    def _cleanup_quark_episode(self, target, work, parts):
        removed = []
        cookie = video_store._require_quark_cookie(self.cfg, target.get("mount_id"))
        cid = str(target.get("cid") or "")
        if not cookie or not cid:
            return removed
        cid = self._walk_quark(cookie, cid, parts)
        if not cid:
            return removed
        for x in self._list_quark(cookie, cid):
            name = _entry_name(x)
            if not _video_ext_ok(name):
                continue
            is_dir = is_dir_entry("quark", x)
            zero = (not is_dir) and _entry_size(x) == 0
            if is_dir:
                child_id = str(x.get("fid") or "")
                try:
                    zero = zero or (not self._list_quark(cookie, child_id))
                except Exception:
                    zero = False
            if not zero:
                continue
            fid = str(x.get("fid") or "")
            if not fid:
                continue
            try:
                ok = video_store.quark_offline.delete_items(cookie, [fid])
                if ok:
                    removed.append({"name": name, "id": fid,
                                    "kind": "dir" if is_dir else "zero"})
            except Exception:
                pass
        if removed:
            self.clear_cloud_list_cache()
        return removed

    # ---------------- .strm 解析 / 真实地址 ----------------
    def parse_strm_url(self, text):
        """解析 .strm 内容：返回 real / placeholder / invalid 及 URL、provider、fid 等。"""
        text = str(text or "").strip()
        if not text:
            return {"kind": "empty", "url": "", "is_real": False, "is_placeholder": False,
                    "provider": "", "fid": "", "name": "", "path": "", "storage_path": ""}
        import placeholder as PH
        if PH.is_placeholder_url(text):
            parsed = PH.parse_path(text) or {}
            return {"kind": "placeholder", "url": text, "is_real": False,
                    "is_placeholder": True, "provider": "placeholder",
                    "fid": "", "name": "",
                    "path": urllib.parse.urlsplit(text).path,
                    "work_id": str(parsed.get("work_id") or ""),
                    "movie": bool(parsed.get("movie")),
                    "season": int(parsed.get("season") or 1),
                    "episode": int(parsed.get("episode") or 1),
                    "storage_path": ""}
        try:
            u = urllib.parse.urlsplit(text)
        except ValueError:
            return {"kind": "invalid", "url": text, "is_real": False,
                    "is_placeholder": False, "provider": "", "fid": "", "name": "",
                    "path": "", "storage_path": ""}
        if u.scheme.lower() not in ("http", "https"):
            return {"kind": "invalid", "url": text, "is_real": False,
                    "is_placeholder": False, "provider": "", "fid": "", "name": "",
                    "path": "", "storage_path": ""}
        segs = [urllib.parse.unquote(x) for x in u.path.split("/") if x]
        provider, fid, name = "", "", ""
        if len(segs) >= 4 and segs[0] == "v" and segs[1] in ("115", "quark", "local"):
            provider, fid, name = segs[1], segs[2], segs[-1]
        elif len(segs) >= 3 and segs[0] == "v" and segs[1] in ("115", "quark", "local"):
            provider, fid = segs[1], segs[2]
        else:
            provider = "external"
            name = segs[-1] if segs else ""
        return {"kind": "real", "url": text, "is_real": True, "is_placeholder": False,
                "provider": provider, "fid": fid, "name": name,
                "path": "/" + "/".join(segs) if segs else u.path,
                "request_path": urllib.parse.unquote(u.path),
                "storage_path": ""}

    def parse_strm(self, text, work=None, season=None, episode=None, target=None):
        """解析 .strm 并结合作品映射为存储路径（可选）。"""
        info = self.parse_strm_url(text)
        if work and info.get("is_real"):
            info = dict(info)
            info["storage_path"] = self.strm_storage_path(work, info, season, episode)
        return info

    def parse_strm_file(self, path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read(8192).strip()
        except OSError:
            return self.parse_strm_url("")
        return self.parse_strm_url(text)

    def is_real_strm(self, text):
        return bool(self.parse_strm_url(text).get("is_real"))

    def is_placeholder_strm(self, text):
        return bool(self.parse_strm_url(text).get("is_placeholder"))

    def strm_storage_path(self, work, parsed, season=None, episode=None, target=None):
        """把解析出的 .strm 视频名映射到当前存储目标的虚拟路径。"""
        if not isinstance(parsed, dict) or parsed.get("kind") != "real":
            return ""
        name = str(parsed.get("name") or "").strip()
        if not name:
            return ""
        movie = layout._category(work) == "电影"
        if not _video_ext_ok(name):
            name = os.path.splitext(name)[0] + ".mkv"
        if isinstance(target, dict) and target:
            target = target
        else:
            target = (self.cfg.get("video_target")
                      or self.cfg.get("video_fallback_target") or {})
        base = self.target_virtual_base(target) if isinstance(target, dict) else ""
        cat = layout._category(work)
        title_dir = (layout.movie_folder_name(work) if movie
                     else layout.series_folder_name(work))
        rel_parts = [cat, title_dir]
        if not movie:
            rel_parts.append("Season %02d" % max(1, int(season or 1)))
        rel_parts.append(name)
        rel = "/".join(rel_parts)
        return (base.rstrip("/") + "/" + rel) if base else "/" + rel

    def find_real_url(self, work, season=1, ep=1, movie=False):
        """在元数据目录查找非占位 .strm，返回真实播放地址；占位不算。"""
        rel = str((work or {}).get("path") or "")
        if not rel:
            return ""
        import library
        import placeholder as PH
        meta_dir = self.cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        roots = [meta_dir, "/data/user-library",
                 ML.META_ROOT, library.builtin_dir()]
        for root in roots:
            if not root:
                continue
            wd = os.path.join(root, rel)
            if not os.path.isdir(wd):
                continue
            dirs = [wd] if movie else [os.path.join(wd, "Season %02d" % int(season))]
            for d in dirs:
                try:
                    names = sorted(os.listdir(d))
                except OSError:
                    continue
                for name in names:
                    if not name.lower().endswith(".strm"):
                        continue
                    if not movie and PH.episode_from_name(name, int(season)) != int(ep):
                        continue
                    fp = os.path.join(d, name)
                    info = self.parse_strm_file(fp)
                    if info.get("is_real"):
                        return info["url"]
        return ""

    def find_real_strm_file(self, work, season=1, ep=1, movie=False):
        """返回 (真实 .strm 文件路径, 内容 URL)，占位/不存在返回 ("", "")。"""
        rel = str((work or {}).get("path") or "")
        if not rel:
            return "", ""
        import library
        import placeholder as PH
        meta_dir = self.cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        for root in (meta_dir, "/data/user-library",
                     ML.META_ROOT, library.builtin_dir()):
            if not root:
                continue
            wd = os.path.join(root, rel)
            if not os.path.isdir(wd):
                continue
            dirs = [wd] if movie else [os.path.join(wd, "Season %02d" % int(season))]
            for d in dirs:
                try:
                    names = sorted(os.listdir(d))
                except OSError:
                    continue
                for name in names:
                    if not name.lower().endswith(".strm"):
                        continue
                    if not movie and PH.episode_from_name(name, int(season)) != int(ep):
                        continue
                    fp = os.path.join(d, name)
                    info = self.parse_strm_file(fp)
                    if info.get("is_real"):
                        return fp, info["url"]
        return "", ""

    def placeholder_url(self, wid, season=1, ep=1, movie=False):
        import placeholder as PH
        try:
            return PH.make_url(self.cfg, wid, season, ep, movie=movie)
        except Exception:
            return ""

    def playable_url(self, work, season=1, ep=1, movie=None):
        """单集最终可播放地址：优先真实 .strm，否则从有效存储视频生成。"""
        if movie is None:
            movie = layout._category(work) == "电影"
        sn, epn = (1, 1) if movie else (int(season or 1), int(ep or 1))
        url = self.find_real_url(work, sn, epn, movie=movie)
        if url:
            return url
        return self.playable_url_from_storage(work, sn, epn)

    def playable_url_from_storage(self, work, season=1, ep=1):
        try:
            records = self.list_videos(work, season, ep)
        except Exception:
            records = []
        base = C.stream_base(self.cfg)
        if not base:
            return ""
        for rec in records:
            provider = str(rec.get("provider") or "")
            if provider not in ("115", "quark"):
                continue
            fid = str(rec.get("fid") or "")
            if not fid:
                continue
            mid = str(rec.get("mount_id") or "")
            key = (mid + "~" + (str(rec.get("pc") or "") or fid)) if mid else fid
            name = urllib.parse.quote(str(rec.get("name") or ""))
            return f"{base.rstrip('/')}/v/{provider}/{key}/{name}"
        return ""

    def episode_status(self, work, season=1, episode=1, movie=None):
        """单集存在性与播放地址的统一查询结果。"""
        if movie is None:
            movie = layout._category(work) == "电影"
        sn, epn = (1, 1) if movie else (int(season or 1), int(episode or 1))
        real = self.find_real_url(work, sn, epn, movie=movie)
        try:
            records = self.list_videos(work, sn, epn)
        except Exception:
            records = []
        url = real or self.playable_url_from_storage(work, sn, epn)
        return {"exists": bool(real or records), "url": url, "real_url": real,
                "videos": records, "season": sn, "episode": epn, "movie": bool(movie),
                "placeholder": not bool(real)}

    # ---------------- .strm 扫描 -> 详情视频映射 ----------------
    def _work_view_roots(self, work):
        roots = []
        for r in (getattr(ML, "USER_LAYER_ROOT", ""), getattr(ML, "META_ROOT", ""),
                  self.cfg.get("meta_dir") or ""):
            if not r:
                continue
            cand = os.path.join(str(r), str(work.get("path") or ""))
            if os.path.isdir(cand) and cand not in roots:
                roots.append(cand)
        return roots

    def _strm_view_base(self, work, movie):
        target = self.cfg.get("video_target") or self.cfg.get("video_fallback_target") or {}
        base = self.target_virtual_base(target) if isinstance(target, dict) else ""
        title_dir = layout.movie_folder_name(work) if movie else layout.series_folder_name(work)
        return base, title_dir

    def _collect_strm_files(self, work):
        """列出可见元数据视图中真实存在的 .strm 文件（同路径只计一次）。"""
        import placeholder as PH
        movie = layout._category(work) == "电影"
        base_std = _movie_base_std(work) if movie else ""
        files = {}
        seen_rel = set()
        patterns = "*.strm" if movie else os.path.join("Season *", "*.strm")
        for root in self._work_view_roots(work):
            for fp in glob.glob(os.path.join(root, patterns)):
                bn = os.path.basename(fp)
                if bn.startswith(".wh."):
                    continue
                rel = os.path.relpath(fp, root)
                if rel in seen_rel:
                    continue
                seen_rel.add(rel)
                info = self.parse_strm_file(fp)
                if not info.get("is_real"):
                    continue
                text = info.get("url") or ""
                name = info.get("name") or ""
                ext = os.path.splitext(name)[1].lower() if name else ""
                if ext not in VIDEO_EXTS:
                    name = os.path.splitext(bn)[0] + ".mkv"
                    ext = ".mkv"
                if movie:
                    sn, ep = 1, 1
                else:
                    sdm = re.fullmatch(r"Season\s+(\d+)",
                                       os.path.basename(os.path.dirname(fp)), re.I)
                    sn = int(sdm.group(1)) if sdm else 1
                    try:
                        ep = int(PH.episode_from_name(bn, sn) or 0)
                    except Exception:
                        ep = 0
                    if not ep:
                        continue
                stem = os.path.splitext(bn)[0]
                tag = ""
                if not movie:
                    vm = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
                    tag = vm.group(1).strip(" ._-–—") if vm else ""
                else:
                    vm = re.search(r"(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", stem)
                    tag = vm.group(1).strip(" ._-–—") if vm else ""
                files[rel] = {
                    "root": root, "fp": fp, "rel": rel, "name": name, "ext": ext,
                    "sn": sn, "ep": ep, "tag": tag, "url": text,
                    "provider": str(info.get("provider") or ""),
                    "fid": str(info.get("fid") or ""),
                    "key": _strm_entry_key(bn, movie=movie, base_std=base_std),
                }
        return list(files.values())

    def _verified_target_records(self, work, season=None, episode=None, strict=False):
        """列举已配置存储的真实视频，用于剔除指向已删视频的 strm。

        会列网盘目录（B09）：只允许后台核验/整理调用；详情读路径严禁调用。
        凭据不可用或列举失败时跳过该目标；绝不把网盘记录当作视频来源。
        """
        verified = {}
        for tgt in self.targets():
            if not isinstance(tgt, dict) or not tgt:
                continue
            mid = str(tgt.get("mount_id") or "")
            if not mid or not tgt.get("cid"):
                continue
            typ = str(tgt.get("type") or "")
            if not typ:
                try:
                    typ = self.mount_type(mid)
                except Exception:
                    continue
            if typ not in ("115", "quark"):
                continue
            try:
                if typ == "115":
                    cookie = video_store.cookies(self.cfg, mid)
                else:
                    cookie = video_store._require_quark_cookie(self.cfg, mid)
                if not cookie:
                    continue
                # 找不到该作品的云端目录（可能改名/换分类/路径变化）时无法核验，
                # 不写入 verified 让 _strm_entry_exists 回退为“保留本地 strm”。
                movie = layout._category(work) == "电影"
                title_dir = (layout.movie_folder_name(work) if movie
                             else layout.series_folder_name(work))
                if not self._cloud_work_dirs(typ, cookie, str(tgt.get("cid") or ""),
                                              layout._category(work), title_dir,
                                              work, movie):
                    continue
                verified[(typ, mid)] = list(self._iter_target_records(
                    tgt, work, season=season, episode=episode))
            except Exception:
                if strict:
                    raise
                continue
        return verified

    @staticmethod
    def _strm_entry_exists(entry, verified):
        if not verified:
            return True
        provider = str(entry.get("provider") or "")
        fid = str(entry.get("fid") or "")
        mid, suffix = (fid.split("~", 1) if "~" in fid else ("", fid))
        if provider in ("115", "quark") and mid:
            targets = [verified[(provider, mid)]] if (provider, mid) in verified else []
        elif provider in ("115", "quark"):
            targets = [recs for (p, _m), recs in verified.items() if p == provider]
        else:
            return True
        if not targets:
            return True  # 目标不可核验时保留本地 strm，避免误隐藏
        sn, ep = int(entry.get("sn") or 0), int(entry.get("ep") or 0)
        name = str(entry.get("name") or "")
        for recs in targets:
            for rec in recs:
                if int(rec.get("season") or 0) != sn or int(rec.get("episode") or 0) != ep:
                    continue
                if suffix and suffix in (str(rec.get("fid") or ""), str(rec.get("pc") or "")):
                    return True
                if name and name == str(rec.get("name") or ""):
                    return True
        return False

    def _writable_strm_path(self, entry, work):
        fp = entry["fp"]
        rel_to_work = os.path.relpath(fp, entry["root"])
        for wr in (getattr(ML, "USER_LAYER_ROOT", ""),
                   ML.writable_meta_root(self.cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)):
            if not wr:
                continue
            cand = os.path.join(str(wr), str(work.get("path") or ""), rel_to_work)
            if os.path.isfile(cand):
                return cand
        return fp

    def cleanup_duplicate_strm(self, work, files=None, verified=None):
        """合并同一集同一来源的历史重复 .strm（仅删重复项，不删唯一文件）。

        有写副作用（os.remove + jf_refresh）：只能在后台核验/下载整理里执行，
        不得挂在详情 GET 上（B09）。
        """
        if files is None:
            files = self._collect_strm_files(work)
        if verified is None:
            verified = self._verified_target_records(work) if files else {}
        by_ep = {}
        for entry in files:
            by_ep.setdefault((entry["sn"], entry["ep"]), []).append(entry)
        removed = []
        for items in by_ep.values():
            if len(items) < 2:
                continue
            parent = list(range(len(items)))

            def find(i):
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            def union(a, b):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra

            for i in range(len(items)):
                for j in range(i + 1, len(items)):
                    a, b = items[i], items[j]
                    same_fid = bool(a["provider"] and a["fid"]
                                    and a["provider"] == b["provider"] and a["fid"] == b["fid"])
                    if a["key"] == b["key"] or same_fid:
                        union(i, j)
            groups = {}
            for i, entry in enumerate(items):
                groups.setdefault(find(i), []).append(entry)
            for group in groups.values():
                if len(group) < 2:
                    continue
                keeper = min(group, key=lambda e: (
                    0 if self._strm_entry_exists(e, verified) else 1,
                    1 if _has_variant_counter(e["name"]) else 0,
                    e["name"]))
                for entry in group:
                    if entry is keeper:
                        continue
                    fp = self._writable_strm_path(entry, work)
                    try:
                        os.remove(fp)
                        removed.append(fp)
                    except OSError:
                        continue
                    try:
                        import jf_refresh
                        jf_refresh.notify_path(fp, reason="strm", meta_dir=self.cfg.get("meta_dir"))
                    except Exception:
                        pass
        return removed

    def _add_strm_records(self, work, records, out):
        movie = layout._category(work) == "电影"
        base, title_dir = self._strm_view_base(work, movie)
        seen_sources = set()
        deduped = []
        for rec in records:
            provider = str(rec.get("provider") or "")
            fid = str(rec.get("fid") or "")
            source_key = ((rec["sn"], rec["ep"], provider, fid) if fid else
                          (rec["sn"], rec["ep"], "url", str(rec.get("url") or "").strip()))
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)
            deduped.append(rec)
        groups = {}
        for rec in deduped:
            groups.setdefault((rec["sn"], rec["ep"], rec["name"]), []).append(rec)
        for (sn, ep, _name), group in groups.items():
            used = set()
            for rec in group:
                name = rec["name"]
                stem, ext = os.path.splitext(name)
                tag = rec["tag"]
                if len(group) > 1 and tag and tag.lower() not in stem.lower():
                    cand = f"{stem} - {tag}{ext}"
                else:
                    cand = name
                if cand in used:
                    n = 2
                    base_cand = (f"{stem} - {tag}{ext}"
                                 if tag and tag.lower() not in stem.lower() else cand)
                    stem2, ext2 = os.path.splitext(base_cand)
                    while f"{stem2} v{n}{ext2}" in used:
                        n += 1
                    cand = f"{stem2} v{n}{ext2}"
                used.add(cand)
                rel = "/".join([layout._category(work), title_dir]
                               + ([] if movie else ["Season %02d" % sn]) + [cand])
                vpath = (base.rstrip("/") + "/" + rel) if base else "/" + rel
                _add_existing_video(out, (sn, ep), cand, 0, vpath)

    def _scan_local_playable_videos(self, work, out):
        """本地真实可播放视频文件（非 .strm、非占位）也算已有视频。"""
        movie = layout._category(work) == "电影"
        base, title_dir = self._strm_view_base(work, movie)
        seen = set()
        for root in self._work_view_roots(work):
            dirs = [(1, root)] if movie else []
            if not movie:
                for sd in glob.glob(os.path.join(root, "Season *")):
                    m = re.fullmatch(r"Season\s+(\d+)", os.path.basename(sd), re.I)
                    if m and os.path.isdir(sd):
                        dirs.append((int(m.group(1)), sd))
            for sn, d in dirs:
                try:
                    names = os.listdir(d)
                except OSError:
                    continue
                for name in names:
                    if name.lower().endswith(".strm") or name.startswith(".wh."):
                        continue
                    if not _video_ext_ok(name) or _sample_name(name):
                        continue
                    fp = os.path.join(d, name)
                    try:
                        st = os.stat(fp)
                    except OSError:
                        continue
                    if not os.path.isfile(fp) or st.st_size <= 0:
                        continue
                    rel = os.path.relpath(fp, root)
                    if rel in seen:
                        continue
                    seen.add(rel)
                    if movie:
                        ep = 1
                    else:
                        parsed = _episode_from_video_name(name, season=sn, work=work)
                        if not parsed or int(parsed[0]) != sn:
                            continue
                        ep = int(parsed[1])
                    rel_path = "/".join([layout._category(work), title_dir]
                                        + ([] if movie else ["Season %02d" % sn]) + [name])
                    vpath = (base.rstrip("/") + "/" + rel_path) if base else "/" + rel_path
                    _add_existing_video(out, (sn, ep), name, st.st_size, vpath)

    def _scan_strm_existing_videos(self, work, out):
        files = self._collect_strm_files(work)
        # 详情读路径零网盘（B09）：核验结果只从后台落盘缓存读，缓存缺失/过期按
        # “不可核验 → 保留本地 strm”处理，同时把作品排给后台核验队列。
        try:
            verified, current = strm_verify.lookup(self.cfg, work, files=files) if files else ({}, True)
        except Exception:                               # noqa: BLE001
            # 缓存损坏也不许影响详情：按不可核验保留本地 strm。
            verified, current = {}, True
        if files and not current:
            strm_verify.request_refresh(self.cfg, work)
        records = [f for f in files if self._strm_entry_exists(f, verified)]
        self._add_strm_records(work, records, out)

    def refresh_verified_videos(self, work, *, cleanup=True):
        """后台核验入口：列网盘真实视频并落盘缓存（详情 GET 不得调用）。"""
        return strm_verify.refresh(self.cfg, work, cleanup=cleanup)

    def existing_video_map(self, work):
        """详情页视频映射 {(season, ep): {name,size,path,videos}}。

        只以真实存在的本地 .strm / 可播放文件为准；strm 指向的存储视频不存在
        时不返回该条，且不从 sidecar/网盘记录或过期缓存凭空生成视频。

        读路径严格只读：不列网盘目录、不删重复 .strm、不发 jf_refresh 通知。
        """
        out = {}
        if not isinstance(work, dict):
            return out
        for scan in (self._scan_strm_existing_videos,
                     self._scan_local_playable_videos):
            try:
                scan(work, out)
            except Exception:                           # noqa: BLE001
                pass
        return out

    # ---------------- 写入/更新 .strm ----------------
    def writable_strm_path(self, fp, root):
        """Map a FUSE-view .strm path to the writable upper layer.  The
        meta-view/user-library/quarter-library mounts are read-only; a copy-up
        must go to the physical upper path with the same real relative path."""
        p = str(fp or "")
        if not p:
            return p
        try:
            upper = getattr(ML, "USER_LAYER_ROOT", "") or ""
            meta_dir = self.cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
            writable = ML.writable_meta_root(meta_dir)
        except Exception:                               # noqa: BLE001
            return p
        for wr in (upper, writable):
            if wr and (p == wr or p.startswith(wr.rstrip("/") + "/")):
                return p
        root = str(root or "")
        if not root:
            return p
        try:
            rel = os.path.relpath(p, root).replace(os.sep, "/")
        except ValueError:
            return p
        try:
            is_fuse = ML.is_fuse_view_path(root)
        except Exception:                               # noqa: BLE001
            is_fuse = False
        if not is_fuse:
            return p
        real_rel = rel
        try:
            import jf_libraries
            norm_root = root.replace("\\", "/").rstrip("/")
            if norm_root.endswith("/user-library") or "/user-library/" in norm_root:
                real_rel = jf_libraries.user_virtual_to_real(rel)
            elif "quarter-library" in norm_root:
                real_rel = jf_libraries.quarter_rel_to_real(rel)
        except Exception:                               # noqa: BLE001
            pass
        if not upper:
            return p
        return os.path.join(upper, str(real_rel or rel).lstrip("/"))

    def write_strm_text(self, path, text, meta_dir=None):
        path = self.writable_strm_path(path, "")
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp-writing"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        try:
            import library
            library.invalidate()
        except Exception:                               # noqa: BLE001
            pass
        try:
            import jf_refresh
            jf_refresh.notify_path(path, reason="strm", meta_dir=meta_dir)
        except Exception:                           # noqa: BLE001
            pass
        return path

    def write_strm(self, work, title, fid, fname="", provider="115",
                   season_number=None, episode=None):
        """把新下的集写成 strm；同集多版本各自独立 .strm，覆盖占位。"""
        cfg = self.cfg
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        base = C.stream_base(cfg)
        if not base:
            return None
        import placeholder as _PH
        wid = str(work.get("id") or "")
        followed = bool(wid) and any(str(f.get("id") or "") == wid
                                     for f in (cfg.get("follow") or []))
        _user_view = False
        write_root = ML.USER_LAYER_ROOT if followed else ML.writable_meta_root(meta_dir)
        root = os.path.join(write_root, work["path"])
        _user_view = followed
        movie = str(work.get("library") or "") == "电影"
        if movie:
            sdir = root
            layout.ensure_work_dir(cfg, work, None, log=self.log)
        else:
            seasons = sorted(s["season"] for s in (work.get("seasons") or [])) or [1]
            season = int(season_number or seasons[-1])
            sdir = os.path.join(root, f"Season {int(season):02d}")
            os.makedirs(sdir, exist_ok=True)
            layout.ensure_work_dir(cfg, work, season, log=self.log)
        base_name = os.path.splitext(fname)[0] if fname else title
        safe = re.sub(r'[\\/:*?"<>|]', "_", base_name)[:150]
        if episode is None and not movie:
            episode = _PH.episode_from_name(fname or title, season_number)
        wtitle = str(work.get("title") or title or "").strip()
        ep_num = None
        sn_num = 1
        if movie:
            base_std = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:150]
        else:
            try:
                ep_num = int(episode) if episode is not None else None
            except (TypeError, ValueError):
                ep_num = None
            try:
                sn_num = int(season_number or (
                    sorted(s["season"] for s in (work.get("seasons") or [])) or [1])[-1])
            except (TypeError, ValueError):
                sn_num = 1
            safe_wtitle = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:120]
            base_std = (f"{safe_wtitle} - S{sn_num:02d}E{ep_num:02d}") if ep_num else safe
        version = _strip_variant_counter(
            _strm_variant_from_fname(fname or title, movie, base_std))
        canonical_name = base_std + (f" - {version}" if version else "") + ".strm"
        new_key = _strm_entry_key(canonical_name, movie=movie, base_std=base_std)
        new_fid = str(fid or "")

        def _read_strm(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    return fh.read(4096).strip()
            except OSError:
                return ""

        entries = []
        try:
            names = sorted(os.listdir(sdir))
        except OSError:
            names = []
        for name in names:
            if not name.lower().endswith(".strm") or name.startswith(".wh."):
                continue
            fp = os.path.join(sdir, name)
            txt = _read_strm(fp)
            if not txt:
                continue
            if movie:
                ep_ok = True
            else:
                if ep_num is None:
                    continue
                try:
                    ep_ok = int(_PH.episode_from_name(name, sn_num) or 0) == int(ep_num)
                except Exception:
                    ep_ok = False
            if not ep_ok:
                continue
            entries.append({"path": fp, "name": name,
                            "tag": _strm_item_variant(name, movie, base_std),
                            "key": _strm_entry_key(name, movie=movie, base_std=base_std),
                            "placeholder": bool(_PH.is_placeholder_url(txt)),
                            "text": txt})
        url = (f"{base}/v/{provider}/{fid}/"
               f"{urllib.parse.quote(fname or (safe + '.mkv'))}")

        def _same_source(entry):
            info = self.parse_strm_url(entry["text"])
            return bool(new_fid and info.get("provider") == provider
                        and str(info.get("fid") or "") == new_fid)

        # 幂等去重：等价版本或同一 fid 复用规范文件并覆盖；历史 vN 重复一并清理。
        matches = [e for e in entries if e["key"] == new_key or _same_source(e)]
        if matches:
            dst = min(matches, key=lambda e: (
                1 if _has_variant_counter(e["name"]) else 0,
                1 if e["placeholder"] else 0,
                0 if e["key"] == new_key else 1,
                e["name"]))["path"]
        else:
            dst = os.path.join(sdir, canonical_name)
        consume = None
        if version and not matches:
            consume = next((e["path"] for e in entries
                            if e["placeholder"] and not e["tag"]
                            and e["path"] != dst), None)
        was_placeholder = False
        try:
            old_txt = _read_strm(dst)
            was_placeholder = bool(old_txt and _PH.is_placeholder_url(old_txt))
        except Exception:
            was_placeholder = False
        if consume:
            was_placeholder = True
        self.write_strm_text(dst, url, meta_dir=meta_dir)
        for entry in matches:
            if entry["path"] != dst:
                try:
                    os.remove(entry["path"])
                except OSError:
                    pass
        if consume:
            try:
                os.remove(consume)
            except OSError:
                pass
        ready_season, ready_episode = ((1, 1) if movie else (sn_num, int(ep_num or 1)))
        try:
            import video_events
            video_events.playback_ready(wid, ready_season, ready_episode)
            video_events.notify()
        except Exception:
            pass
        try:
            import events
            events.publish("file.landed", {
                "work_id": wid, "season": ready_season, "episode": ready_episode,
                "provider": provider, "path": dst})
        except Exception:                           # noqa: BLE001
            pass
        if _user_view:
            try:
                import jf_libraries
                jf_libraries.sync_user_work(work.get("path") or "")
            except Exception:
                pass
        if was_placeholder:
            try:
                import threading
                import played_guard
                threading.Thread(target=played_guard.clear_local_path,
                                 args=(dst,), kwargs={"log": self.log},
                                 daemon=True).start()
            except Exception:
                pass
        try:
            import library
            library.invalidate()
        except Exception:
            pass
        return dst

    def downgrade_invalid_real_strm(self, wid, work, season, episode):
        """真实 .strm 指向的视频无效时回退成占位地址，让下载继续。"""
        import placeholder as PH
        movie = (work or {}).get("library") == "电影"
        try:
            ph_url = PH.make_url(self.cfg, wid, season, episode, movie=movie)
        except Exception:
            ph_url = ""
        if not ph_url:
            return 0
        count = 0
        seen_dest = set()
        for root in (self.cfg.get("meta_dir") or "", "/data/user-library",
                     ML.META_ROOT, library_builtin_dir()):
            if not root:
                continue
            wd = os.path.join(str(root), str(work.get("path") or ""))
            dirs = [wd] if movie else [os.path.join(wd, "Season %02d" % int(season))]
            for d in dirs:
                try:
                    names = os.listdir(d)
                except OSError:
                    continue
                for fn in names:
                    if not fn.lower().endswith(".strm"):
                        continue
                    if not movie and PH.episode_from_name(fn, season) != int(episode):
                        continue
                    fp = os.path.join(d, fn)
                    wfp = self.writable_strm_path(fp, str(root))
                    if wfp in seen_dest:
                        continue
                    try:
                        info = self.parse_strm_file(fp)
                        if not info.get("is_placeholder"):
                            self.write_strm_text(
                                wfp, ph_url,
                                meta_dir=self.cfg.get("meta_dir") or None)
                            seen_dest.add(wfp)
                            count += 1
                    except OSError:
                        pass
        return count

    # 旧名称兼容
    def _downgrade_invalid_real_strm(self, wid, work, season, episode):
        return self.downgrade_invalid_real_strm(wid, work, season, episode)

    # ---------------- proxy 缺失取流定位 ----------------
    def strm_roots(self):
        try:
            import meta_layout as ML2
        except Exception:
            ML2 = None
        candidates = [self.cfg.get("meta_dir") if isinstance(self.cfg, dict) else "",
                      "/data/user-library"]
        if ML2 is not None:
            candidates += [getattr(ML2, "USER_LAYER_ROOT", ""),
                           getattr(ML2, "META_ROOT", ""),
                           getattr(ML2, "OFFICIAL_ROOT", "")]
        roots, seen = [], set()
        for raw in candidates:
            p = str(raw or "").strip()
            if not p or p in seen:
                continue
            try:
                rp = os.path.realpath(p)
            except OSError:
                continue
            if rp in seen or not os.path.isdir(rp):
                continue
            seen.add(rp)
            roots.append(rp)
        return roots

    def find_strm_for_stream(self, stream_path):
        """按 .strm 内容里的播放地址反查真实 .strm 文件与元数据根。"""
        want = urllib.parse.unquote(str(stream_path or ""))
        if not want.startswith("/"):
            want = "/v/" + want
        elif not want.startswith("/v/"):
            want = "/v/" + want.lstrip("/")
        for root in self.strm_roots():
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if not fn.lower().endswith(".strm"):
                        continue
                    fp = os.path.join(dirpath, fn)
                    try:
                        if os.path.getsize(fp) > 8192:
                            continue
                    except OSError:
                        continue
                    info = self.parse_strm_file(fp)
                    if not info.get("is_real"):
                        continue
                    if info.get("request_path") == want:
                        return fp, root
        return "", ""

    def resolve_strm_file_target(self, fp, root):
        """从 .strm 相对路径解析作品、季、集，供占位流与补下载使用。"""
        import hashlib
        import library
        import placeholder as PH
        try:
            rel = os.path.relpath(fp, root).replace(os.sep, "/")
        except ValueError:
            return None
        parts = [p for p in rel.split("/") if p]
        if len(parts) < 3:
            return None
        season = 1
        work_parts = parts[:-1]
        for idx in range(len(parts) - 2, -1, -1):
            m = re.fullmatch(r"Season\s+(\d+)", parts[idx], re.I)
            if m:
                season = int(m.group(1))
                work_parts = parts[:idx]
                break
        if len(work_parts) < 2:
            return None
        work_rel = "/".join(work_parts)
        wid = hashlib.sha1(work_rel.encode("utf-8")).hexdigest()[:12]
        work = None
        try:
            work = library.catalog_entry(wid)
        except Exception:
            work = None
        if not work:
            try:
                for w in (library.catalog() or []):
                    if str(w.get("path") or "") == work_rel:
                        work = w
                        break
            except Exception:
                work = None
        if not work:
            title = re.sub(r"\s*\{tmdb-\d+\}", "", work_parts[-1])
            title = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip() or work_parts[-1]
            lib = work_parts[0] if work_parts[0] in ("动漫", "电视剧", "电影") else "动漫"
            work = {"id": wid, "path": work_rel, "title": title, "library": lib}
        movie = (str(work.get("library") or "") == "电影"
                 or (work_parts and work_parts[0] == "电影"))
        if movie:
            season, ep = 1, 1
        else:
            try:
                ep = int(PH.episode_from_name(os.path.basename(fp), season) or 0)
            except Exception:
                ep = 0
            if ep < 1:
                return None
        return {"work": work, "season": int(season), "episode": int(ep),
                "movie": bool(movie), "strm": fp}

    def placeholder_route(self, parsed):
        wid = str((parsed.get("work") or {}).get("id") or "")
        tail = "movie" if parsed.get("movie") else "S%02dE%02d" % (
            max(1, int(parsed.get("season") or 1)),
            max(1, int(parsed.get("episode") or 1)))
        return "/v/placeholder/%s/%s" % (wid, tail)

    def reset_strm_to_placeholder(self, fp, parsed):
        """失效真实 .strm 回退为占位地址，让播放走占位流并触发补下载。"""
        import placeholder as PH
        try:
            target = PH.make_url(self.cfg, (parsed.get("work") or {}).get("id") or "",
                                 parsed.get("season") or 1, parsed.get("episode") or 1,
                                 movie=bool(parsed.get("movie")))
        except Exception:
            target = ""
        if not target:
            target = self.placeholder_route(parsed)
        try:
            self.write_strm_text(fp, target,
                                 meta_dir=self.cfg.get("meta_dir") or None)
            return True
        except OSError:
            return False

    # ---------------- 下载编排统一入口（内部委托 download_manager 实现） ----------------
    @staticmethod
    def _downloads():
        import download_manager
        return download_manager

    def _orch_log(self, log):
        return log if log is not None else self._explicit_log

    @staticmethod
    def done_notify_title(work, task):
        import download_manager
        return download_manager.done_notify_title(work, task)

    def notify_done(self, work, task, body=None, extra=None):
        return self._downloads().notify_done(work, task, body=body, extra=extra)

    def record_history(self, hist, entry):
        return self._downloads().record_history(hist, entry)

    def task_dedupe_match(self, ih, url, wid, season, ep):
        return self._downloads().task_dedupe_match(self.cfg, ih, url, wid, season, ep)

    def select_source(self, items, preferred="", expected_eps=None):
        return self._downloads().select_source(items, preferred, expected_eps=expected_eps)

    def add_video_download(self, args, log=None):
        """通用视频下载入口：统一预检（含空目录/0 字节清理）后提交给引擎。"""
        return self._downloads().add_video_download(
            self.cfg, args, log=self._orch_log(log))

    def download_source_season(self, wid, season=1, source="", group="", log=None):
        return self._downloads().download_source_season(
            self.cfg, wid, season=season, source=source, group=group,
            log=self._orch_log(log))

    def enqueue_trial_episode(self, wid, season=1, episode=1, log=None, trial=True):
        return self._downloads().enqueue_trial_episode(
            self.cfg, wid, season=season, episode=episode,
            log=self._orch_log(log), trial=trial)

    def retry_failed_download(self, wid, season=1, episode=1, log=None, work_index=None):
        return self._downloads().retry_failed_download(
            self.cfg, wid, season=season, episode=episode,
            log=self._orch_log(log), work_index=work_index)

    def enqueue_trial_season(self, wid, season=1, episodes=None, log=None):
        return self._downloads().enqueue_trial_season(
            self.cfg, wid, season=season, episodes=episodes,
            log=self._orch_log(log))

    def source_refresh_state(self, wid, season=1, episode=1):
        return self._downloads().source_refresh_state(wid, season, episode)

    def source_refresh_records(self):
        return self._downloads().source_refresh_records()

    def run_engine(self, log=None, jf_refresh=None, force=False, follow_check=True,
                   playback_only=False, only_work=None, only_season=None):
        return self._downloads().run_engine(
            log=self._orch_log(log), jf_refresh=jf_refresh, force=force,
            follow_check=follow_check, playback_only=playback_only,
            only_work=only_work, only_season=only_season)

    def process_submit_pending_tasks(self, tasks, result, record, log=None):
        return self._downloads().process_submit_pending_tasks(
            self.cfg, tasks, result, record, log=self._orch_log(log))

    def video_target_account(self, exc):
        return self._downloads()._video_target_account(self.cfg, exc)

    def process_cloud_tasks(self, cloud_tasks, meta_dir, result, record, log=None):
        return self._downloads().process_cloud_tasks(
            self.cfg, cloud_tasks, meta_dir, result, record, log=self._orch_log(log))

    def process_direct_tasks(self, direct_tasks, meta_dir, result, record, log=None):
        return self._downloads().process_direct_tasks(
            self.cfg, direct_tasks, meta_dir, result, record, log=self._orch_log(log))

    def process_local_tasks(self, local_tasks, meta_dir, result, record, log=None):
        return self._downloads().process_local_tasks(
            self.cfg, local_tasks, meta_dir, result, record, log=self._orch_log(log))

    def process_legacy_tasks(self, tasks, cookies, meta_dir, result, record, log=None):
        return self._downloads().process_legacy_tasks(
            self.cfg, tasks, cookies, meta_dir, result, record, log=self._orch_log(log))


def library_builtin_dir():
    try:
        import library
        return library.builtin_dir()
    except Exception:
        return ""


# ---------------- 模块级便捷入口（旧 wrapper / 外部调用） ----------------
def get_manager(cfg=None, log=None):
    return VideoManager(cfg, log=log)


def existing_video_map(cfg, work):
    return VideoManager(cfg).existing_video_map(work)


def has_video(cfg, work, season=None, episode=None, target=None, source_title=None, source_size=None):
    return VideoManager(cfg).has_video(work, season, episode, target=target,
                                       source_title=source_title, source_size=source_size)


def find_existing_video(cfg, target, work, season=None, episode=None, source_title=None, source_size=None):
    return VideoManager(cfg).find_existing_video(target, work, season, episode, source_title, source_size)


def find_real_url(cfg, work, season=1, ep=1, movie=False):
    return VideoManager(cfg).find_real_url(work, season, ep, movie=movie)


def check_existing_video(cfg, work, season, ep, source_title=None, source_size=None):
    return VideoManager(cfg).check_existing_video(work, season, ep, source_title, source_size)


def cleanup_invalid_entries(cfg, work, season=None, episode=None):
    return VideoManager(cfg).cleanup_invalid_entries(work, season, episode)


def write_strm(cfg, work, title, fid, fname="", provider="115",
               season_number=None, episode=None, log=None):
    return VideoManager(cfg, log=log).write_strm(
        work, title, fid, fname=fname, provider=provider,
        season_number=season_number, episode=episode)
