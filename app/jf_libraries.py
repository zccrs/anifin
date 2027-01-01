"""Synchronize user libraries and one Jellyfin library per anime quarter."""
import json
import os
import time
import re
import threading

import jelly
import meta_layout as ML
import timing

USER_CATEGORIES = ("动漫", "电视剧", "电影")
USER_LIBRARY_NAMES = {cat: cat for cat in USER_CATEGORIES}
USER_LIBRARY_ROOT = os.environ.get("ANIFIN_USER_LIBRARY_ROOT", "/data/user-library")
USER_LIB_MANIFEST = os.environ.get("ANIFIN_USER_MOUNT_MANIFEST", "/data/.anifin-overlay/user-mounts.json")
QUARTER_LIBRARY_ROOT = os.environ.get("ANIFIN_QUARTER_LIBRARY_ROOT", "/data/quarter-library")
QUARTER = re.compile(r"^\d{4}年-(冬季番|春季番|夏季番|秋季番)$")
QUARTER_SUFFIX = re.compile(r"^(\d{4}年-(?:冬季番|春季番|夏季番|秋季番))(\d+)$")
SEASON_TO_MONTH = {"冬季番": "一月", "春季番": "四月", "夏季番": "七月", "秋季番": "十月"}
QUARTER_MONTH = re.compile(r"^\d{4}年-(一月|四月|七月|十月)$")
QUARTER_ANY = re.compile(r"^\d{4}年-(?:冬季番|春季番|夏季番|秋季番|一月|四月|七月|十月)\d*$")


def _library_timeout():
    return max(300, timing.seconds("cloud_seconds"))


# refreshLibrary=false avoids starting a full library scan, but Jellyfin's
# AddVirtualFolder handler still awaits folder validation and watcher restart.
# Bound that work so one slow create cannot serialize quarter migration for
# five minutes.
_QUARTER_CREATE_TIMEOUT = 5


def _create_quarter_library(url, key, name, paths, kind):
    """Create a quarter folder quickly, verifying ambiguous timeouts.

    Jellyfin may commit the virtual folder and then stall while returning from
    POST. A follow-up list makes that case idempotent; if it is not visible,
    the caller records a per-library error and the next sync can retry safely.
    """
    import urllib.parse

    pairs = [("name", name), ("collectionType", kind),
             ("refreshLibrary", "false")]
    pairs.extend(("paths", path) for path in paths)
    endpoint = url.rstrip("/") + "/Library/VirtualFolders?" + urllib.parse.urlencode(pairs)
    try:
        code, _ = jelly._req(endpoint, key, method="POST", body={},
                             timeout=_QUARTER_CREATE_TIMEOUT)
        if code in (200, 204):
            return {"ok": True, "paths": len(paths)}
        raise ValueError(f"季度媒体库创建失败：{name} HTTP{code}")
    except Exception as exc:  # noqa: BLE001
        # Never infer failure from the POST alone: Jellyfin can have committed
        # it before the client-side timeout. Keep the verification bounded too.
        try:
            _code, libraries = jelly._req(
                url.rstrip("/") + "/Library/VirtualFolders", key,
                timeout=_QUARTER_CREATE_TIMEOUT)
        except Exception:
            libraries = None
        found = next((lib for lib in (libraries or [])
                      if isinstance(lib, dict) and lib.get("Name") == name), None)
        expected = {os.path.normpath(str(path)) for path in paths}
        actual = {os.path.normpath(str(path))
                  for path in (found or {}).get("Locations", [])}
        if found and expected == actual:
            return {"ok": True, "existed": True, "confirmed_after_error": True,
                    "paths": len(paths)}
        raise exc


def _meta_view_ready(meta_dir=None):
    root = str(meta_dir or ML.META_ROOT)
    if not os.path.isdir(os.path.join(root, "动漫")):
        return False
    if ML.is_fuse_view_path(root):
        marker = getattr(ML, "MOUNT_MARKER", "")
        try:
            if not marker or not os.path.isfile(marker) or os.path.getsize(marker) <= 0:
                return False
        except OSError:
            return False
    return True


def _quarter_view_ready(meta_dir=None):
    return _meta_view_ready(meta_dir)


def quarter_display_name(dir_name):
    """季度目录名（春季番）→ JF/界面显示名（四月）；目录本身保持不变。"""
    m = re.match(r"^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$", str(dir_name or ""))
    return f"{m.group(1)}年-{SEASON_TO_MONTH[m.group(2)]}" if m else str(dir_name or "")


def _has_user_work(root):
    try:
        for dirpath, _dirs, files in os.walk(root):
            if any(f in files for f in ("tvshow.nfo", "movie.nfo")):
                return True
            if os.path.basename(dirpath).lower().startswith("season") and any(
                    f.lower().endswith((".strm", ".mkv", ".mp4")) for f in files):
                return True
    except OSError:
        return False
    return False


def _ensure_user_metadata(log=print):
    """所有元数据统一走 OverlayFS / 软链引用，任何情况下都不向用户层拷贝封面等元数据。"""
    return 0


def _has_real_video_work(root):
    """只把真正有视频（本地视频文件或非占位符 strm）的作品算作用户视频库。"""
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            low = f.lower()
            if low.endswith((".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")):
                return True
            if low.endswith(".strm"):
                try:
                    with open(os.path.join(dirpath, f), "r", encoding="utf-8", errors="ignore") as fh:
                        c = fh.read(512)
                except OSError:
                    continue
                if "/v/placeholder/" in c:
                    continue
                if c.strip():
                    return True
    return False


def _followed_paths():
    """用户动漫/电影/电视剧库成员：只包含应用自己的追番记录。"""
    try:
        import config as C
        import library as L
    except Exception:
        return set()
    cfg = C.load()
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    out = set()
    for f in cfg.get("follow") or []:
        wid = str((f or {}).get("id") or "")
        if not wid:
            continue
        if (f or {}).get("path"):
            out.add(os.path.normpath(str(f["path"])))
            continue
        w = L.catalog_entry(wid) or L.get(meta, wid)
        if w and w.get("path"):
            out.add(os.path.normpath(str(w.get("path"))))
    return out


def _valid_work_path(rel):
    rel = str(rel or "")
    return bool(rel and not os.path.isabs(rel) and ".." not in rel.split("/")
                and os.path.normpath(rel) == rel and rel.split("/")[0] in USER_CATEGORIES)


def sync_user_work(rel):
    """Legacy entry point retained for callers; the FUSE projection is live."""
    return _valid_work_path(rel)


def _series_map_file():
    parent = os.path.dirname(USER_LIB_MANIFEST) or "."
    return os.path.join(parent, "user-series.json")


def _quarter_series_file():
    parent = os.path.dirname(USER_LIB_MANIFEST) or "."
    return os.environ.get("ANIFIN_QUARTER_SERIES_MAP") or os.path.join(parent, "quarter-series.json")


def _series_base_title(work):
    title = str((work or {}).get("series_title") or "").strip()
    if title:
        return title
    title = str((work or {}).get("title") or (work or {}).get("name") or "").strip()
    title = re.sub(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季部期]|"
                   r"Season\s*\d+|S\d{1,2})\s*", " ", title, flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" -_～~")
    return title or str((work or {}).get("title") or (work or {}).get("name") or "").strip()


def _work_for_rel(rel, meta_dir):
    try:
        import library as L
    except Exception:
        return None
    try:
        w = L.work_at_path(rel, root_dir=meta_dir)
    except TypeError:
        w = L.work_at_path(rel)
    except Exception:
        w = None
    if not isinstance(w, dict):
        try:
            by_path, _by_id = L._catalog_index()
            c = by_path.get(os.path.normpath(str(rel or "")))
            if c:
                w = L.attach_series_fields(dict(c))
        except Exception:
            w = None
    return w if isinstance(w, dict) else None


def _real_season_dirs(meta_dir, rel):
    root = os.path.join(str(meta_dir or ""), rel)
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        m = re.fullmatch(r"Season\s+0*(\d+)", str(name), re.I)
        if not m:
            continue
        if os.path.isdir(os.path.join(root, name)):
            out.append((int(m.group(1)), name))
    return out


def _insert_xml_lines(raw, lines):
    if not lines:
        return raw
    m = re.search(r"(</[^<>\s]+>\s*)$", raw)
    block = "\n".join(lines) + "\n"
    if m:
        return raw[:m.start()] + block + raw[m.start():]
    return raw.rstrip() + "\n" + block


def _series_nfo_text(meta_dir, anchor_rel, title, year, tmdb, series_id):
    from xml.sax.saxutils import escape
    raw = ""
    try:
        with open(os.path.join(str(meta_dir or ""), anchor_rel, "tvshow.nfo"),
                  encoding="utf-8", errors="ignore") as fh:
            raw = fh.read()
    except OSError:
        raw = ""
    esc_title = escape(str(title or ""))
    if raw.strip():
        if re.search(r"<title(?:\s[^>]*)?>.*?</title>", raw, re.I | re.S):
            raw = re.sub(r"<title(?:\s[^>]*)?>.*?</title>",
                         f"<title>{esc_title}</title>", raw, count=1, flags=re.I | re.S)
        else:
            raw = _insert_xml_lines(raw, [f"  <title>{esc_title}</title>"])
        raw = re.sub(r"\s*<(?:season_number|seasonnumber|season_label|seasonlabel)"
                     r"(?:\s[^>]*)?>.*?</(?:season_number|seasonnumber|season_label|seasonlabel)>",
                     "", raw, flags=re.I | re.S)
        add = []
        if series_id and not re.search(r"<series_id(?:\s[^>]*)?>", raw, re.I):
            add.append(f"  <series_id>{escape(str(series_id))}</series_id>")
        if tmdb and not re.search(r"<tmdbid(?:\s[^>]*)?>", raw, re.I):
            add.append(f"  <tmdbid>{escape(str(tmdb))}</tmdbid>")
        raw = _insert_xml_lines(raw, add)
        return raw if raw.endswith("\n") else raw + "\n"
    lines = [
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
        "<tvshow>",
        f"  <title>{esc_title}</title>",
        f"  <year>{escape(str(year or ''))}</year>",
    ]
    if tmdb:
        lines.append(f"  <tmdbid>{escape(str(tmdb))}</tmdbid>")
    if series_id:
        lines.append(f"  <series_id>{escape(str(series_id))}</series_id>")
    lines.append("</tvshow>")
    return "\n".join(lines) + "\n"


_QUARTER_SEASON_ORDER = {"冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4}
_SYNC_LOCK = threading.Lock()
_SEASON_EP_RE = re.compile(r"S(\d+)E(\d+)", re.I)
_EPISODE_MEDIA_EXTS = (".strm", ".mkv", ".mp4", ".avi", ".m4v", ".mov",
                       ".webm", ".ts", ".m2ts", ".flv", ".wmv")


def _meta_dir_for_mapping():
    try:
        import config as C
        return str(C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
    except Exception:
        return str(ML.META_ROOT)


def _season_episode_maps(meta, targets, vsn):
    """Per-target {original episode key: virtual episode number}."""
    maps = []
    offset = 0
    for target in targets:
        root = os.path.join(str(meta or ""), str(target))
        try:
            names = sorted(os.listdir(root))
        except OSError:
            names = []
        found = set()
        for name in names:
            low = name.lower()
            if low in ("tvshow.nfo", "season.nfo"):
                continue
            if not (low.endswith(".nfo") or low.endswith(_EPISODE_MEDIA_EXTS)):
                continue
            fm = _SEASON_EP_RE.search(name)
            if fm:
                found.add(("n", int(fm.group(2))))
            elif low.endswith(".nfo"):
                try:
                    with open(os.path.join(root, name), encoding="utf-8",
                              errors="ignore") as fh:
                        text = fh.read(256 * 1024)
                    em = re.search(r"<episode(?:\s[^>]*)?>\s*(\d+)\s*</episode>",
                                   text, re.I | re.S)
                except OSError:
                    em = None
                if em:
                    found.add(("n", int(em.group(1))))
                else:
                    found.add(("f", os.path.splitext(name)[0]))
        distinct = sorted(
            found, key=lambda k: (0, k[1], "") if k[0] == "n" else (1, 0, k[1]))
        maps.append({k: offset + i + 1 for i, k in enumerate(distinct)})
        offset += len(distinct)
    return maps


def _episode_virtual_name(name, vsn, mapping):
    fm = _SEASON_EP_RE.search(str(name or ""))
    if not fm:
        return name
    v_ep = mapping.get(("n", int(fm.group(2))))
    if v_ep is None:
        return name
    return _SEASON_EP_RE.sub(f"S{int(vsn):02d}E{int(v_ep):02d}", name, count=1)


def _resolve_season_tail(meta, targets, vsn, tail):
    maps = _season_episode_maps(meta, targets, vsn)
    for target, mapping in zip(targets, maps):
        root = os.path.join(str(meta or ""), str(target))
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        for name in names:
            if _episode_virtual_name(name, vsn, mapping) == tail or name == tail:
                return str(target), name
    return None


def _part_release_sort_key(rel):
    m = re.search(r"/(\d{4})年-(冬季番|春季番|夏季番|秋季番)/", "/" + str(rel or ""))
    if m:
        return (int(m.group(1)), _QUARTER_SEASON_ORDER.get(m.group(2), 9), str(rel))
    return (9999, 9, str(rel))


def _series_group_core(members, meta):
    """Shared series identity + full-season map for one aggregated group."""
    import library as L
    import videolayout as VL
    works_by_rel = {rel: work for rel, work, _cat, _sid, _tmdb in members}
    season_map = {}
    for rel, work, _cat, _sid, _tmdb in sorted(members, key=lambda x: x[0]):
        dirs = _real_season_dirs(meta, rel)
        if not dirs:
            return None
        sf = L.series_fields(work)
        try:
            real_sn = int(sf.get("season_number") or 0)
        except (TypeError, ValueError):
            real_sn = 0
        matching = next((name for dsn, name in dirs if dsn == real_sn), None) \
            if real_sn > 0 else None
        if matching:
            maps = [(real_sn, rel + "/" + matching)]
        elif len(dirs) == 1 and real_sn > 0:
            maps = [(real_sn, rel + "/" + dirs[0][1])]
        else:
            maps = [(dsn, rel + "/" + name) for dsn, name in dirs]
        for vsn, target_rel in maps:
            if vsn <= 0:
                return None
            # Multiple parts of one season (e.g. S2 part 1 + part 2) share a
            # virtual season directory instead of invalidating the whole group.
            parts = season_map.setdefault(vsn, [])
            if target_rel not in parts:
                parts.append(target_rel)
    for _vsn, parts in season_map.items():
        parts.sort(key=_part_release_sort_key)
    if len(season_map) < 2 and not any(len(parts) > 1 for parts in season_map.values()):
        return None
    ordered = sorted(season_map.items())
    first_target = ordered[0][1][0]
    anchor_rel = ""
    for rel in sorted(works_by_rel):
        if first_target == rel or first_target.startswith(rel + "/"):
            anchor_rel = rel
            break
    if not anchor_rel:
        anchor_rel = sorted(works_by_rel)[0]
    anchor_work = works_by_rel.get(anchor_rel) or {}
    series_title = str(anchor_work.get("series_title") or "").strip()
    if not series_title:
        for _rel, work, _cat, _sid, _tmdb in sorted(members, key=lambda x: x[0]):
            if str(work.get("series_title") or "").strip():
                series_title = str(work.get("series_title")).strip()
                break
    if not series_title:
        series_title = _series_base_title(anchor_work)
    year = str(anchor_work.get("year") or "").strip()
    if not re.fullmatch(r"\d{4}", year):
        years = sorted(str(w.get("year") or "").strip()
                       for _r, w, _c, _s, _t in members
                       if re.fullmatch(r"\d{4}", str(w.get("year") or "").strip()))
        year = years[0] if years else ""
    tmdb = str(anchor_work.get("tmdb") or anchor_work.get("tmdbid") or "").strip()
    if not tmdb:
        for _rel, work, _cat, _sid, _tmdb in sorted(members, key=lambda x: x[0]):
            tmdb = str(work.get("tmdb") or work.get("tmdbid") or "").strip()
            if tmdb:
                break
    sid = next((str(_sid).strip() for _rel, _work, _cat, _sid, _tmdb in members
                if str(_sid).strip()), "")
    return {
        "works_by_rel": works_by_rel,
        "season_map": season_map,
        "anchor_rel": anchor_rel,
        "series_title": series_title,
        "year": year,
        "tmdb": tmdb,
        "sid": sid,
        "folder": VL.series_folder_name({"title": series_title, "year": year}),
        "nfo": _series_nfo_text(meta, anchor_rel, series_title, year, tmdb, sid),
    }


def _collect_series_groups(work_rels, meta, by_path=None):
    """Group series work rows; movies stay singleton entries for movie projection."""
    import library as L
    entries = []
    parent = []
    key_owner = {}

    def find(idx):
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for rel in sorted({str(p) for p in (work_rels or []) if _valid_work_path(p)}):
        cat = rel.split("/", 1)[0]
        if cat not in USER_CATEGORIES:
            continue
        work = None
        if by_path is not None and rel in by_path:
            work = dict(by_path[rel])
        else:
            work = _work_for_rel(rel, meta)
        if not work:
            continue
        if cat == "电影":
            idx = len(entries)
            entries.append((rel, work, cat, "",
                            str(work.get("tmdb") or work.get("tmdbid") or "").strip()))
            parent.append(idx)
            continue
        sf = L.series_fields(work)
        sid = str(sf.get("series_id") or "").strip()
        series_title = str(work.get("series_title") or "").strip()
        season_number = int(sf.get("season_number") or 0)
        tmdb = str(work.get("tmdb") or work.get("tmdbid") or "").strip()
        keys = []
        if sid:
            keys.append((cat, "sid", sid))
        if tmdb:
            keys.append((cat, "tmdb", tmdb))
        if series_title and season_number > 0:
            keys.append((cat, "series_title", series_title))
        if not keys:
            continue
        idx = len(entries)
        entries.append((rel, work, cat, sid, tmdb))
        parent.append(idx)
        for key in keys:
            if key in key_owner:
                union(idx, key_owner[key])
            else:
                key_owner[key] = idx
    grouped = {}
    for idx, item in enumerate(entries):
        grouped.setdefault(find(idx), []).append(item)
    return sorted(grouped.values(), key=lambda mem: (mem[0][2], mem[0][0]))


def _series_rows_base(members, meta):
    if len(members) < 2:
        return None
    core = _series_group_core(members, meta)
    if not core:
        return None
    core["cat"] = members[0][2]
    return core


def _read_work_nfo(meta, rel):
    try:
        with open(os.path.join(str(meta or ""), rel, "tvshow.nfo"),
                  encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _unique_user_dir(cat, name, used_dirs, allowed, own_rel=""):
    base = f"{cat}/{name}"
    cand = base
    n = 2
    while (cand in used_dirs or
           any(p != own_rel and (p == cand or p.startswith(cand + "/"))
               for p in allowed or ())):
        cand = f"{base} ({n})"
        n += 1
    used_dirs.add(cand)
    return cand


def _movie_work(rel, meta):
    work = _work_for_rel(rel, meta)
    if not isinstance(work, dict):
        return None
    out = dict(work)
    if not out.get("path"):
        out["path"] = rel
    if not out.get("library"):
        out["library"] = "电影"
    return out


def _movie_row(rel, work, dir_rel, hide_paths=None):
    name = os.path.basename(str(rel).rstrip("/"))
    title = str(work.get("title") or work.get("name") or name).strip()
    year = str(work.get("year") or "").strip()
    tmdb = str(work.get("tmdb") or work.get("tmdbid") or "").strip()
    return {
        "dir": dir_rel,
        "category": "电影",
        "kind": "movie",
        "series_id": "",
        "tmdb": tmdb,
        "title": title,
        "year": year,
        "root_path": rel,
        "seasons": {},
        "hide_paths": sorted(set(hide_paths or [])),
        "nfo": "",
    }


def _movie_user_row(rel, meta, used_dirs, allowed):
    """Map a followed movie to a top-level movie folder under user-library/电影."""
    src_rel = os.path.normpath(str(rel or ""))
    if not _valid_work_path(src_rel) or not src_rel.startswith("电影/"):
        return None
    work = _movie_work(src_rel, meta)
    if not work:
        return None
    try:
        import videolayout as VL
        folder = VL.movie_folder_name(work)
    except Exception:
        folder = ""
    if not folder:
        folder = os.path.basename(src_rel.rstrip("/"))
    if not folder:
        return None
    dir_rel = _unique_user_dir("电影", folder, used_dirs, allowed, own_rel=src_rel)
    return _movie_row(src_rel, work, dir_rel, [])


def _unique_quarter_dir(quarter_rel, folder, used_dirs, taken):
    base = quarter_rel + "/" + folder
    cand = base
    n = 2
    while (cand in used_dirs or
           any(p == cand or p.startswith(cand + "/") for p in taken or ())):
        cand = f"{base} ({n})"
        n += 1
    used_dirs.add(cand)
    return cand


def _movie_catalog_rels(meta, by_path=None):
    """Catalog movies that belong to a valid quarter (existing metadata dir only)."""
    import library as L
    if by_path is None:
        try:
            by_path, _ = L._catalog_index()
        except Exception:
            by_path = {}
    out = []
    for raw_rel, entry in (by_path or {}).items():
        rel = os.path.normpath(str(raw_rel or ""))
        if not rel.startswith("电影/") or not _valid_work_path(rel):
            continue
        if not isinstance(entry, dict):
            continue
        lib = str(entry.get("library") or "").strip()
        if lib and lib != "电影":
            continue
        work = _movie_work(rel, meta)
        if not work:
            continue
        if not work.get("quarters") and entry.get("quarters"):
            work = dict(work)
            work["quarters"] = entry.get("quarters")
        if not L.work_quarters(work):
            continue
        out.append(rel)
    return sorted(set(out))


def _simple_user_row(rel, meta, cat, used_dirs, allowed):
    """Raw directory mapping for a followed work outside series aggregation."""
    season_dirs = _real_season_dirs(meta, rel)
    if not season_dirs:
        return None
    name = os.path.basename(str(rel).rstrip("/"))
    if not name:
        return None
    work = _work_for_rel(rel, meta) or {}
    seasons = {}
    for sn, sname in season_dirs:
        if sn > 0:
            seasons.setdefault(f"Season {sn:02d}", rel + "/" + sname)
    if not seasons:
        return None
    title = str(work.get("title") or name)
    year = str(work.get("year") or "")
    tmdb = str(work.get("tmdb") or work.get("tmdbid") or "")
    sid = str(work.get("series_id") or "")
    nfo = _read_work_nfo(meta, rel)
    if not nfo:
        nfo = _series_nfo_text(meta, rel, title, year, tmdb, sid)
    dir_rel = _unique_user_dir(cat, name, used_dirs, allowed, own_rel=rel)
    return {
        "dir": dir_rel,
        "category": cat,
        "series_id": sid,
        "tmdb": tmdb,
        "title": title,
        "year": year,
        "root_path": rel,
        "seasons": seasons,
        "hide_paths": [rel],
        "nfo": nfo,
    }


def _build_series_map(allowed, meta_dir=None):
    """User-library mirrors quarter-library series/season aggregation.

    Followed works only select which aggregated series entries are exposed;
    season directories and virtual filenames are shared with quarter-library.
    """
    import library as L
    try:
        import config as C
        meta = str(meta_dir or C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
    except Exception:
        meta = str(meta_dir or ML.META_ROOT)
    allowed = {str(p) for p in (allowed or []) if _valid_work_path(p)}
    rows = []
    used_dirs = set()
    by_path = None
    try:
        by_path, _ = L._catalog_index()
    except Exception:
        by_path = {}
    all_rels = set(_quarter_work_rels(meta, by_path=by_path)) | allowed
    groups = _collect_series_groups(sorted(all_rels), meta, by_path=by_path)
    covered = set()
    for members in groups:
        core = _series_rows_base(members, meta)
        if not core:
            continue
        works = core["works_by_rel"]
        followed = [rel for rel in works if rel in allowed]
        if not followed:
            continue
        cat = core["cat"]
        dir_rel = _unique_user_dir(cat, core["folder"], used_dirs, allowed)
        seasons = {
            f"Season {sn:02d}": (targets[0] if len(targets) == 1 else list(targets))
            for sn, targets in sorted(core["season_map"].items())
        }
        rows.append({
            "dir": dir_rel,
            "category": cat,
            "series_id": core["sid"],
            "tmdb": core["tmdb"],
            "title": core["series_title"],
            "year": core["year"],
            "root_path": core["anchor_rel"],
            "seasons": seasons,
            "hide_paths": sorted(works),
            "nfo": core["nfo"],
        })
        covered.update(followed)
    for rel in sorted(allowed - covered):
        cat = rel.split("/", 1)[0]
        if cat == "电影":
            row = _movie_user_row(rel, meta, used_dirs, allowed)
            if row:
                rows.append(row)
            continue
        if cat not in ("动漫", "电视剧"):
            continue
        row = _simple_user_row(rel, meta, cat, used_dirs, allowed)
        if row:
            rows.append(row)
    hide = set(allowed)
    for row in rows:
        hide.update(row.get("hide_paths") or [])
    # Virtual projection roots (e.g. a movie row sharing the real rel) stay visible.
    hide -= {row.get("dir") for row in rows if row.get("dir")}
    return {"version": 1, "series": rows, "hide": sorted(hide)}

def _quarter_work_rels(meta, by_path=None):
    out = []
    for cat in ("动漫", "电视剧"):
        base = os.path.join(meta, cat)
        try:
            quarters = sorted(os.listdir(base))
        except OSError:
            continue
        for q in quarters:
            if not QUARTER.fullmatch(q):
                continue
            qdir = os.path.join(base, q)
            if not os.path.isdir(qdir):
                continue
            try:
                names = sorted(os.listdir(qdir))
            except OSError:
                continue
            for name in names:
                if name.startswith("."):
                    continue
                p = os.path.join(qdir, name)
                if os.path.isdir(p):
                    out.append(cat + "/" + q + "/" + name)
    out.extend(_movie_catalog_rels(meta, by_path=by_path))
    return out


def _build_quarter_series_map(meta_dir=None, allowed=None):
    """Build per-quarter virtual series entries referencing all real season dirs."""
    import library as L
    try:
        import config as C
        meta = str(meta_dir or C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
    except Exception:
        meta = str(meta_dir or ML.META_ROOT)
    by_path = None
    try:
        by_path, _ = L._catalog_index()
    except Exception:
        by_path = {}
    work_rels = (sorted({str(p) for p in allowed if _valid_work_path(p)})
                 if allowed is not None else _quarter_work_rels(meta, by_path=by_path))
    all_work_rels = set(work_rels)
    groups = _collect_series_groups(work_rels, meta, by_path=by_path)
    rows = []
    hidden = set()
    used_dirs = set()
    for members in groups:
        if members and members[0][2] == "电影":
            rel, work, _cat, _sid, _tmdb = members[0]
            quarters = L.work_quarters(work)
            if not quarters:
                continue
            qname = quarters[0]
            if not QUARTER.fullmatch(qname):
                continue
            try:
                import videolayout as VL
                folder = VL.movie_folder_name(work)
            except Exception:
                folder = ""
            if not folder:
                folder = os.path.basename(str(rel).rstrip("/"))
            if not folder:
                continue
            desired = _unique_quarter_dir("动漫/" + qname, folder,
                                          used_dirs, all_work_rels)
            rows.append(_movie_row(rel, work, desired, [rel]))
            hidden.add(rel)
            continue
        core = _series_rows_base(members, meta)
        if not core:
            continue
        cat = core["cat"]
        folder = core["folder"]
        works = core["works_by_rel"]
        quarters = {}
        for rel in sorted(works):
            parts = rel.split("/")
            if len(parts) >= 3 and parts[0] in ("动漫", "电视剧") and QUARTER.fullmatch(parts[1]):
                quarters.setdefault(parts[0] + "/" + parts[1], []).append(rel)
        if not quarters:
            continue
        plans = []
        virtual_dirs = []
        for q in sorted(quarters):
            q_members = quarters[q]
            own = set(q_members)
            desired = q + "/" + folder
            if (desired in used_dirs or
                    (desired in all_work_rels and desired not in own) or
                    any(p.startswith(desired + "/") for p in all_work_rels)):
                n = 2
                base = q + "/" + folder
                while (f"{base} ({n})" in used_dirs or
                       (f"{base} ({n})" in all_work_rels and f"{base} ({n})" not in own)):
                    n += 1
                desired = f"{base} ({n})"
            used_dirs.add(desired)
            virtual_dirs.append(desired)
            plans.append((q, desired, q_members))
        group_hidden = set(works) - set(virtual_dirs)
        hidden.update(group_hidden)
        for q, desired, q_members in plans:
            if desired in q_members:
                anchor_rel = desired
            else:
                qset = set(q_members)
                anchor_rel = ""
                for _vsn, targets in sorted(core["season_map"].items()):
                    for target in targets:
                        for rel in sorted(qset):
                            if target == rel or target.startswith(rel + "/"):
                                anchor_rel = rel
                                break
                        if anchor_rel:
                            break
                    if anchor_rel:
                        break
                if not anchor_rel:
                    anchor_rel = sorted(q_members)[0]
            # Each quarter gets its own entry and title, while exposing every
            # real season in the aggregate so Jellyfin can switch seasons.
            q_seasons = {
                f"Season {sn:02d}": (targets[0] if len(targets) == 1 else list(targets))
                for sn, targets in sorted(core["season_map"].items())
            }
            q_work = works.get(anchor_rel) or {}
            q_title = str(q_work.get("title") or core["series_title"])
            try:
                with open(os.path.join(meta, anchor_rel, "tvshow.nfo"),
                          encoding="utf-8", errors="ignore") as fh:
                    source_nfo = fh.read()
                source_title = re.search(
                    r"<title(?:\s[^>]*)?>(.*?)</title>", source_nfo, re.I | re.S)
                if source_title:
                    from html import unescape
                    nfo_title = unescape(source_title.group(1)).strip()
                    if nfo_title:
                        q_title = nfo_title
            except OSError:
                pass
            if q_title == core["series_title"]:
                try:
                    season_number = int(L.series_fields(q_work).get("season_number") or 0)
                except (TypeError, ValueError):
                    season_number = 0
                if season_number > 0:
                    chinese_numbers = ("", "一", "二", "三", "四", "五", "六",
                                       "七", "八", "九", "十")
                    season_label = (chinese_numbers[season_number]
                                    if season_number < len(chinese_numbers)
                                    else str(season_number))
                    q_title = f"{q_title} 第{season_label}季"
            q_nfo = _series_nfo_text(
                meta, anchor_rel, q_title, core["year"], core["tmdb"], core["sid"])
            rows.append({
                "dir": desired,
                "category": cat,
                "series_id": core["sid"],
                "tmdb": core["tmdb"],
                "title": q_title,
                "year": core["year"],
                "root_path": anchor_rel,
                "seasons": q_seasons,
                "hide_paths": sorted(group_hidden),
                "nfo": q_nfo,
            })
    return {"version": 1, "view": "quarter", "series": rows, "hide": sorted(hidden)}


_QUARTER_VIEW_CACHE = {"key": None, "data": None}


def _quarter_rows_payload():
    path = _quarter_series_file()
    try:
        st = os.stat(path)
        key = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    cached = _QUARTER_VIEW_CACHE.get("data")
    if cached is not None and _QUARTER_VIEW_CACHE.get("key") == key:
        return cached
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        payload = {}
    _QUARTER_VIEW_CACHE.update(key=key, data=payload)
    return payload


def quarter_rel_to_real(rel):
    """Map a quarter-library virtual rel to the real metadata rel it exposes."""
    rel = os.path.normpath(str(rel or ""))
    if not rel or rel == ".":
        return rel
    payload = _quarter_rows_payload()
    best = None
    for row in (payload or {}).get("series") or []:
        if not isinstance(row, dict):
            continue
        d = os.path.normpath(str(row.get("dir") or ""))
        if d and (rel == d or rel.startswith(d + "/")):
            if best is None or len(d) > len(best[0]):
                best = (d, row)
    if not best:
        return rel
    d, row = best
    root = os.path.normpath(str(row.get("root_path") or ""))
    if rel == d:
        return root or rel
    rest = rel[len(d) + 1:]
    first, _sep, tail = rest.partition("/")
    m = re.fullmatch(r"(?i)Season\s+0*(\d+)", first)
    if m:
        vname = f"Season {int(m.group(1)):02d}"
        value = (row.get("seasons") or {}).get(vname)
        targets = value if isinstance(value, list) else [value]
        candidates = [str(t or "") for t in targets if str(t or "")]
        if tail and candidates:
            resolved = _resolve_season_tail(
                _meta_dir_for_mapping(), candidates, int(m.group(1)), tail)
            if resolved:
                return resolved[0] + "/" + resolved[1]
        if candidates:
            return candidates[0] + ("/" + tail if tail else "")
        return rel
    if first.lower().startswith("season"):
        return rel
    return (root or "") + "/" + rest if root else rel


def _write_atomic_if_changed(path, text):
    try:
        with open(path, encoding="utf-8") as fh:
            if fh.read() == text:
                return False
    except OSError:
        pass
    temp = path + ".tmp.%d.%d" % (os.getpid(), threading.get_ident())
    with open(temp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(temp, path)
    return True


def _prepare_user_library(allowed_paths=None, meta_dir=None, update_quarter=True, notify=True):
    """Publish followed work paths and virtual projection map for the FUSE view."""
    allowed = {str(p) for p in (allowed_paths or []) if _valid_work_path(p)}
    os.makedirs(USER_LIBRARY_ROOT, exist_ok=True)
    os.makedirs(os.path.dirname(USER_LIB_MANIFEST), exist_ok=True)
    temp = USER_LIB_MANIFEST + ".tmp.%d.%d" % (os.getpid(), threading.get_ident())
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(sorted(allowed), fh, ensure_ascii=False)
    os.replace(temp, USER_LIB_MANIFEST)
    try:
        series_map = _build_series_map(sorted(allowed), meta_dir=meta_dir)
    except Exception:
        series_map = {"version": 1, "series": [], "hide": []}
    series_changed = _write_atomic_if_changed(
        _series_map_file(),
        json.dumps(series_map, ensure_ascii=False,
                   sort_keys=True, separators=(",", ":")))
    if update_quarter:
        if _quarter_view_ready(meta_dir):
            try:
                quarter_map = _build_quarter_series_map(meta_dir=meta_dir)
            except Exception:
                quarter_map = None
            if quarter_map is not None:
                _write_atomic_if_changed(_quarter_series_file(),
                                         json.dumps(quarter_map, ensure_ascii=False,
                                                    sort_keys=True, separators=(",", ":")))
    if notify and series_changed and ML.is_fuse_view_path(USER_LIBRARY_ROOT):
        try:
            import jf_refresh
            for cat in USER_CATEGORIES:
                path = os.path.join(USER_LIBRARY_ROOT, cat)
                if os.path.isdir(path):
                    jf_refresh.notify_path(path, reason="user_projection")
        except Exception:                           # noqa: BLE001
            pass
    return series_map


def prepare_user_library_early(log=None):
    """Refresh the user projection before Jellyfin starts its startup scan."""
    try:
        import config as C
        cfg = C.load()
    except Exception:
        return False
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    allowed = set()
    for item in (cfg.get("follow") or []):
        if not isinstance(item, dict):
            continue
        rel = os.path.normpath(str(item.get("path") or ""))
        if rel and _valid_work_path(rel):
            allowed.add(rel)
    for item in (cfg.get("jf_follow_pending") or []):
        if not isinstance(item, dict):
            continue
        rel = os.path.normpath(str(item.get("rel") or ""))
        if rel and _valid_work_path(rel):
            allowed.add(rel)
    if not allowed:
        return False
    _prepare_user_library(sorted(allowed), meta_dir=meta, update_quarter=False, notify=False)
    if log:
        try:
            log(f"启动前用户库投影已刷新：{len(allowed)} 部")
        except Exception:                           # noqa: BLE001
            pass
    return True


def _series_rows_payload():
    path = _series_map_file()
    try:
        st = os.stat(path)
        key = (path, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    cached = _SERIES_VIEW_CACHE.get("data")
    if cached is not None and _SERIES_VIEW_CACHE.get("key") == key:
        return cached
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        payload = {}
    _SERIES_VIEW_CACHE.update(key=key, data=payload)
    return payload


def _virtual_rel_from_rows(rel, rows):
    rel = os.path.normpath(str(rel or ""))
    if not rel or rel == ".":
        return rel
    real_quarter = rel.split("/", 2)[1] if len(rel.split("/", 2)) >= 3 else ""
    best = None

    def consider(score, cand, d):
        nonlocal best
        v_quarter = d.split("/", 2)[1] if len(d.split("/", 2)) >= 3 else ""
        rank = (score, int(bool(real_quarter) and v_quarter == real_quarter))
        if best is None or rank > best[0]:
            best = (rank, cand)

    for row in rows or []:
        if not isinstance(row, dict):
            continue
        d = os.path.normpath(str(row.get("dir") or ""))
        if not d:
            continue
        for season_name, value in (row.get("seasons") or {}).items():
            targets = value if isinstance(value, list) else [value]
            sm = re.fullmatch(r"(?i)Season\s+0*(\d+)", str(season_name))
            vsn = int(sm.group(1)) if sm else 0
            for target in targets:
                t = os.path.normpath(str(target or ""))
                if t and (rel == t or rel.startswith(t + "/")):
                    tail = rel[len(t):].lstrip("/")
                    if tail and vsn:
                        meta = _meta_dir_for_mapping()
                        maps = _season_episode_maps(
                            meta, [os.path.normpath(str(x or "")) for x in targets], vsn)
                        try:
                            idx = [os.path.normpath(str(x or "")) for x in targets].index(t)
                        except ValueError:
                            idx = -1
                        mapping = maps[idx] if 0 <= idx < len(maps) else {}
                        if "/" in tail:
                            head, _sep, fname = tail.rpartition("/")
                            vtail = head + "/" + _episode_virtual_name(fname, vsn, mapping)
                        else:
                            vtail = _episode_virtual_name(tail, vsn, mapping)
                    else:
                        vtail = tail
                    cand = d + "/" + str(season_name) + \
                        (("/" + vtail) if vtail else "")
                    consider(len(t), cand, d)
        for hide in list(row.get("hide_paths") or []) + [row.get("root_path")]:
            h = os.path.normpath(str(hide or ""))
            if h and (rel == h or rel.startswith(h + "/")):
                cand = d + rel[len(h):]
                consider(len(h), cand, d)
    return best[1] if best else rel


def user_virtual_rel(rel):
    """Map a real work/season/file path to the user-library virtual path."""
    payload = _series_rows_payload()
    return _virtual_rel_from_rows(rel, (payload or {}).get("series") or [])


def quarter_virtual_rel(rel):
    """Map a real work/season/file path to the quarter-library virtual path."""
    payload = _quarter_rows_payload()
    return _virtual_rel_from_rows(rel, (payload or {}).get("series") or [])


def user_virtual_to_real(rel):
    """Map a user-library virtual path back to the real metadata work path."""
    rel = os.path.normpath(str(rel or ""))
    if not rel or rel == ".":
        return rel
    payload = _series_rows_payload()
    best = None
    for row in (payload or {}).get("series") or []:
        if not isinstance(row, dict):
            continue
        d = os.path.normpath(str(row.get("dir") or ""))
        root = os.path.normpath(str(row.get("root_path") or ""))
        if not d or not root or not (rel == d or rel.startswith(d + "/")):
            continue
        if rel == d:
            cand = root
        else:
            rest = rel[len(d) + 1:]
            first, _sep, tail = rest.partition("/")
            m = re.fullmatch(r"(?i)Season\s+0*(\d+)", first)
            target = ""
            resolved_tail = tail
            if m:
                value = (row.get("seasons") or {}).get(
                    f"Season {int(m.group(1)):02d}")
                targets = value if isinstance(value, list) else [value]
                candidates = [str(t or "") for t in targets if str(t or "")]
                if tail and candidates:
                    resolved = _resolve_season_tail(
                        _meta_dir_for_mapping(), candidates, int(m.group(1)), tail)
                    if resolved:
                        target, resolved_tail = resolved
                if not target:
                    target = candidates[0] if candidates else ""
            if target:
                cand = target + ("/" + resolved_tail if resolved_tail else "")
            else:
                cand = root + "/" + rest
        if best is None or len(d) > best[0]:
            best = (len(d), cand)
    return best[1] if best else rel


def projected_user_rel(rel):
    """Return the work-specific virtual user-library path."""
    return user_virtual_rel(rel)


_SERIES_VIEW_CACHE = {"key": None, "data": None}


def _user_layer_category_paths(cat):
    """JF 用户库路径：聚合视图直接指向用户库分类根路径。"""
    base = os.path.join(USER_LIBRARY_ROOT, cat)
    if not os.path.isdir(base):
        return []
    try:
        visible = [n for n in os.listdir(base)
                   if n not in (".", "..") and not n.startswith(".")]
    except OSError:
        return []
    return [ML.jf_visible_path(base)] if visible else []


def plan(user_root):
    unified = os.path.realpath(str(user_root)) == os.path.realpath(str(ML.META_ROOT))
    result = []
    if unified:
        # 顶级库只展示「用户层」里的内容（追番、下载的 strm、手动修改）；
        # 所有季度点播番剧只放在各自的季度库里，不再聚合到「动漫」。
        for cat in USER_CATEGORIES:
            paths = _user_layer_category_paths(cat)
            if paths:
                name = USER_LIBRARY_NAMES.get(cat, cat)
                result.append((name, paths, "movies" if cat == "电影" else "tvshows"))
    else:
        result = [(USER_LIBRARY_NAMES.get(cat, cat),
                   [ML.jf_visible_path(p) for p in ML.user_category_dirs(user_root, cat)],
                   "movies" if cat == "电影" else "tvshows") for cat in USER_CATEGORIES]
    seasons = {"冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4}
    quarters = [n for n in ML.meta_quarters("动漫") if QUARTER.fullmatch(n)]
    for name in sorted(quarters, key=lambda n: (int(n[:4]), seasons[n[6:]]), reverse=True):
        if QUARTER.fullmatch(name):
            result.append((quarter_display_name(name),
                           [ML.jf_visible_path(os.path.join(QUARTER_LIBRARY_ROOT, "动漫", name))],
                           "mixed"))
    return result


def _inside(path, root):
    return os.path.commonpath([os.path.normpath(path), os.path.normpath(root)]) == os.path.normpath(root)


_COLLECTION_TYPE_NAMES = {
    0: "movies", 1: "tvshows", 2: "music", 3: "musicvideos",
    4: "homevideos", 5: "boxsets", 6: "books", 7: "mixed",
}


def _lib_collection_type(lib):
    value = (lib or {}).get("CollectionType")
    if value is None:
        return ""
    if isinstance(value, int):
        return _COLLECTION_TYPE_NAMES.get(value, str(value))
    return str(value).strip().lower()


def _locations_owned(lib, owned_roots, exact=False):
    roots = [os.path.normpath(str(x)) for x in (owned_roots or []) if x]
    old = [os.path.normpath(str(p)) for p in ((lib or {}).get("Locations") or []) if p]
    if not old or not roots:
        return False
    for path in old:
        owned = False
        for root in roots:
            try:
                if (path == root if exact else
                        os.path.commonpath([path, root]) == root):
                    owned = True
                    break
            except ValueError:
                continue
        if not owned:
            return False
    return True


def _migrate_collection_type(url, key, name, lib, kind, owned_roots, log=print,
                            exact=False):
    """Recreate an app-owned library when Jellyfin content type is stale."""
    old_kind = _lib_collection_type(lib)
    if not old_kind or old_kind == kind:
        return False
    if not _locations_owned(lib, owned_roots, exact=exact):
        raise ValueError("同名媒体库的路径不属于当前应用")
    r = jelly.delete_library(url, key, name, refresh=False)
    if not r.get("ok"):
        raise ValueError("媒体库类型更新失败：" + name)
    log("媒体库类型变更：" + name + " " + old_kind + " -> " + kind)
    return True


def order_views(url, key, names):
    """Set per-user home order while retaining unrelated libraries and preferences.

    Use ``/Library/VirtualFolders`` ItemIds as a fallback because a library
    created or renamed during this sync may not appear in ``/Users/{uid}/Views``
    until Jellyfin refreshes its per-user view cache.  Jellyfin uses the same
    collection-folder ItemId in both endpoints.
    """
    _, libs = jelly._req(url + "/Library/VirtualFolders", key)
    library_ids = {
        x.get("Name"): x.get("ItemId")
        for x in (libs or [])
        if isinstance(x, dict) and x.get("Name") and x.get("ItemId")
    }
    _, users = jelly._req(url + "/Users", key)
    updated = 0
    errors = []
    month_order = {
        "一月": 1, "四月": 2, "七月": 3, "十月": 4,
        "冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4,
    }
    def quarter_key(lib_name):
        m = re.match(r"^(\d{4})年-(一月|四月|七月|十月|冬季番|春季番|夏季番|秋季番)\d*$",
                     str(lib_name or ""))
        return (int(m.group(1)), month_order.get(m.group(2), 0)) if m else None
    for user in users or []:
        uid = user.get("Id")
        if not uid:
            continue
        try:
            _, views = jelly._req(url + "/Users/" + uid + "/Views", key)
            views = (views or {}).get("Items") or []
            ids = {v.get("Name"): v.get("Id") for v in views if v.get("Id")}
            for name, lib_id in library_ids.items():
                if name not in ids and lib_id:
                    ids[name] = lib_id
            available = list(ids)
            categories = [cat for cat in USER_CATEGORIES if cat in ids]
            quarters = [n for n in available if quarter_key(n)]
            quarters.sort(key=lambda n: (quarter_key(n), n), reverse=True)
            preferred = categories + quarters
            rest = [n for n in (list(names) + available) if n in ids and n not in preferred]
            ordered_names = list(dict.fromkeys(preferred + rest))
            ordered = [ids[n] for n in ordered_names]
            if not ordered:
                continue
            _, full = jelly._req(url + "/Users/" + uid, key)
            config = (full or {}).get("Configuration")
            if not isinstance(config, dict):
                continue
            old = config.get("OrderedViews") or []
            order = list(dict.fromkeys(ordered + old))
            if order != old:
                config["OrderedViews"] = order
                code, _ = jelly._req(url + "/Users/" + uid + "/Configuration", key,
                                     method="POST", body=config)
                if code in (200, 204):
                    updated += 1
                else:
                    errors.append(f"{user.get('Name') or uid}:HTTP{code}")
        except Exception as exc:                # noqa: BLE001
            errors.append(f"{user.get('Name') or uid}:{str(exc)[:80]}")
    return {"ok": not errors, "updated": updated, "errors": errors}


def sync(url, key, user_root, log=print):
    with _SYNC_LOCK:
        return _sync_locked(url, key, user_root, log=log)


def _sync_locked(url, key, user_root, log=print):
    url = url.rstrip("/")
    _, libs = jelly._req(url + "/Library/VirtualFolders", key)
    if not isinstance(libs, list):
        raise ValueError("无法读取 Jellyfin 媒体库")
    by_name = {x.get("Name"): x for x in libs}
    changed = False
    user_base = ML.jf_visible_path(user_root)
    meta_base = ML.jf_visible_path(ML.META_ROOT)
    quarter_base = ML.jf_visible_path(QUARTER_LIBRARY_ROOT)
    meta_anime = os.path.normpath(os.path.join(meta_base, "动漫"))
    quarter_anime = os.path.normpath(os.path.join(quarter_base, "动漫"))

    def _is_meta_quarter_lib(lib):
        locs = [os.path.normpath(p) for p in (lib.get("Locations") or [])]
        return bool(locs) and all(
            (os.path.dirname(p) in (meta_anime, quarter_anime))
            and QUARTER.fullmatch(os.path.basename(p)) for p in locs)

    meta_quarters = [n for n in ML.meta_quarters("动漫") if QUARTER.fullmatch(n)]
    existing_quarters = [n for n, lib in by_name.items()
                         if QUARTER_ANY.match(str(n or "")) and _is_meta_quarter_lib(lib)]
    existing_quarter_dirs = set()
    for name in existing_quarters:
        for path in by_name[name].get("Locations") or []:
            basename = os.path.basename(os.path.normpath(str(path)))
            if QUARTER.fullmatch(basename):
                existing_quarter_dirs.add(basename)
    view_ready = _quarter_view_ready(ML.META_ROOT)
    partial_quarters = bool(meta_quarters) and bool(
        existing_quarter_dirs - set(meta_quarters))

    def _not_ready():
        log("元数据季度目录尚未就绪，跳过媒体库同步并保留现有 %d 个季度媒体库"
            % len(existing_quarters))
        return {"ok": False, "skipped": True, "reason": "meta_quarters_not_ready",
                "names": []}

    if existing_quarters and not view_ready:
        return _not_ready()
    try:
        _ensure_user_metadata(log)
        _prepare_user_library(_followed_paths(), meta_dir=user_root,
                              update_quarter=view_ready and not partial_quarters)
    except Exception as exc:                    # noqa: BLE001
        log(f"用户层元数据补齐失败：{str(exc)[:120]}")
    desired = plan(user_root)
    desired_quarters = [n for n, _, _ in desired
                        if QUARTER_ANY.match(str(n or ""))]
    if existing_quarters and meta_quarters and not desired_quarters:
        return _not_ready()
    sync_errors = []
    legacy_user = {"动漫": "我的追番", "电影": "我的电影", "电视剧": "我的电视剧"}
    # Rename only libraries whose locations belong to the user metadata tree.
    for name, old in legacy_user.items():
        try:
            for prefix in ("Anifin·", "", "Anifin "):
                candidate = prefix + old
                lib = by_name.get(candidate)
                paths = (lib or {}).get("Locations") or []
                if name not in by_name and paths and all(_inside(p, user_base) for p in paths):
                    r = jelly.rename_library(url, key, candidate, name)
                    if not r.get("ok"):
                        raise ValueError("媒体库改名失败：" + candidate)
                    by_name[name] = by_name.pop(candidate)
                    changed = True
                    break
        except Exception as exc:  # noqa: BLE001
            sync_errors.append((name, exc))
            log(f"媒体库同步失败，继续处理其余库：{name} {type(exc).__name__}: {str(exc)[:120]}")
    unified = os.path.realpath(str(user_root)) == os.path.realpath(str(ML.META_ROOT))
    cat_by_libname = {v: k for k, v in USER_LIBRARY_NAMES.items()}
    # 用户库（我的番剧/我的电影/我的电视剧）：只指向用户层里有作品的季度/分组目录
    for name, paths, kind in desired:
        try:
            cat = cat_by_libname.get(name)
            if not cat:
                continue
            base_root = ML.USER_LAYER_ROOT if unified else user_root
            allowed = [ML.jf_visible_path(os.path.join(USER_LIBRARY_ROOT if unified else base_root, cat))]
            lib = by_name.get(name)
            # Historical app layouts used these category directories directly.
            # Keep an explicit path list; never claim an entire user/meta tree.
            legacy_owned = [
                ML.jf_visible_path(os.path.join(root, cat))
                for root in (user_base, meta_base,
                             ML.jf_visible_path(ML.USER_LAYER_ROOT),
                             ML.jf_visible_path(USER_LIBRARY_ROOT))
                if root
            ]
            user_owned = list(dict.fromkeys(allowed + legacy_owned))
            if lib and _migrate_collection_type(url, key, name, lib, kind,
                                                user_owned, log=log, exact=True):
                by_name.pop(name, None)
                lib = None
                changed = True
            if lib:
                old = (lib.get("Locations") or [])
                if set(map(os.path.normpath, old)) != set(map(os.path.normpath, paths)):
                    r = jelly.book_library(url, key, name, paths, kind, owned_root=allowed,
                                           timeout=_library_timeout())
                    if not r.get("ok"):
                        raise ValueError("用户媒体库路径更新失败：" + name)
                    lib["Locations"] = paths
                    changed = True
            else:
                r = jelly.book_library(url, key, name, paths, kind, owned_root=allowed,
                                       timeout=_library_timeout())
                if not r.get("ok"):
                    raise ValueError("用户媒体库创建失败：" + name)
                by_name[name] = {"Name": name, "Locations": paths}
                changed = True
            if name == "动漫":
                grouped = jelly.disable_automatic_series_grouping(url, key, name)
                if not grouped.get("ok"):
                    raise ValueError("关闭追番库自动系列分组失败：" +
                                     str(grouped.get("error") or grouped.get("code") or "未知错误"))
                if grouped.get("changed"):
                    changed = True
                    log("已关闭动漫用户库的自动系列分组")
        except Exception as exc:  # noqa: BLE001
            sync_errors.append((name, exc))
            log(f"媒体库同步失败，继续处理其余库：{name} {type(exc).__name__}: {str(exc)[:120]}")
    # 季度库：指向季度 FUSE 聚合视图，并平滑迁移旧 meta-view 路径
    for name, paths, kind in desired:
        try:
            if name in USER_CATEGORIES or name in USER_LIBRARY_NAMES.values():
                continue
            want = sorted(os.path.normpath(p) for p in paths)
            path_options = {tuple(want)}
            for p in want:
                bn = os.path.basename(p)
                if QUARTER.fullmatch(bn):
                    path_options.add(tuple(sorted([os.path.join(meta_anime, bn)])))
            lib = by_name.get(name)
            if lib is None:
                matching = [x for x in by_name.values()
                            if tuple(sorted(os.path.normpath(p) for p in (x.get("Locations") or [])))
                            in path_options]
                candidate = next((x for x in matching
                                  if QUARTER_ANY.match(str(x.get("Name") or ""))), None)
                if candidate:
                    old_name = candidate.get("Name")
                    if old_name != name:
                        r = jelly.rename_library(url, key, old_name, name)
                        if not r.get("ok"):
                            raise ValueError("季度媒体库改名失败：" + str(old_name))
                        by_name[name] = candidate
                        by_name.pop(old_name, None)
                        candidate["Name"] = name
                        changed = True
                    lib = candidate
                elif matching:
                    raise ValueError("同名媒体库路径冲突：" + name)
            migrated = False
            if lib is not None and _migrate_collection_type(
                    url, key, name, lib, kind, [quarter_anime, meta_anime], log=log):
                by_name.pop(name, None)
                lib = None
                changed = True
                migrated = True
            if lib is not None:
                old = [os.path.normpath(p) for p in (lib.get("Locations") or [])]
                if set(old) != set(want):
                    r = jelly.book_library(url, key, name, paths, kind,
                                           owned_root=[quarter_anime, meta_anime],
                                           timeout=_library_timeout())
                    if not r.get("ok"):
                        raise ValueError("季度媒体库路径更新失败：" + name)
                    lib["Locations"] = paths
                    by_name[name] = lib
                    changed = True
                continue
            created = _create_quarter_library(url, key, name, paths, kind)
            if created.get("confirmed_after_error"):
                log("媒体库创建请求超时，但已确认建库成功：" + name)
            by_name[name] = {"Name": name, "Locations": paths}
            changed = True

        except Exception as exc:  # noqa: BLE001
            sync_errors.append((name, exc))
            log(f"媒体库同步失败，继续处理其余库：{name} {type(exc).__name__}: {str(exc)[:120]}")
    # 删除旧/重复季度库（带数字后缀的历史重复库）以及旧版聚合库
    desired_names = {n for n, _, _ in desired}
    legacy_base = ML.jf_visible_path("/data/user_meta")
    truly_empty_quarters = view_ready and not meta_quarters
    visible_quarters = set(meta_quarters)
    for name, lib in list(by_name.items()):
        if name in desired_names:
            continue
        paths = lib.get("Locations") or []
        if not paths:
            continue
        in_meta = all(_inside(p, meta_base) for p in paths)
        in_legacy = all(_inside(p, legacy_base) or _inside(p, meta_base) for p in paths)
        obsolete_quarter = bool(QUARTER_ANY.match(str(name or "")) and _is_meta_quarter_lib(lib))
        if obsolete_quarter and not truly_empty_quarters:
            lib_quarters = {os.path.basename(os.path.normpath(str(p))) for p in paths}
            if not (lib_quarters & visible_quarters):
                obsolete_quarter = False
        legacy_category = (name in ("动漫", "Anifin·追番", "Anifin·新番点播", "Anifin·电视剧",
                                    "Anifin·电影", "追番", "新番点播")
                           and name not in desired_names and in_legacy and in_meta)
        orphan_category = (name in USER_CATEGORIES and name not in desired_names
                           and in_legacy and in_meta)
        legacy_userlib = (name in ("我的番剧", "我的电影", "我的电视剧")
                          and name not in desired_names
                          and bool(paths) and all((_inside(p, ML.jf_visible_path(ML.USER_LAYER_ROOT)) or _inside(p, ML.jf_visible_path(USER_LIBRARY_ROOT))) for p in paths))
        if obsolete_quarter or legacy_category or orphan_category or legacy_userlib:
            try:
                r = jelly.delete_library(url, key, name, refresh=False)
            except Exception as exc:                # noqa: BLE001
                log("旧媒体库移除失败：" + str(name) + " " + str(exc)[:80])
                continue
            if not r.get("ok"):
                log("旧媒体库移除失败：" + str(name))
            else:
                log("移除旧/重复媒体库：" + str(name))
                changed = True
    if changed:
        try:
            # Jellyfin accepts this request immediately and scans in the
            # background; never wait for a full-library scan here.
            refresh = jelly.refresh_all(url, key)
            if not refresh.get("ok"):
                log("Jellyfin 媒体库已同步，但全库刷新未启动：" +
                    str(refresh.get("reason") or refresh.get("error") or refresh.get("code") or "未知错误"))
        except Exception as exc:  # noqa: BLE001
            log("Jellyfin 媒体库已同步，但全库刷新请求失败：" +
                f"{type(exc).__name__}: {str(exc)[:120]}")
    try:
        order_views(url, key, [n for n, _, _ in desired])
    except Exception as exc:
        log("Jellyfin 用户库排序失败：" + type(exc).__name__)
    return {"ok": not sync_errors, "names": [n for n, _, _ in desired],
            "errors": [{"name": name, "error": str(exc)[:160]}
                       for name, exc in sync_errors]}
