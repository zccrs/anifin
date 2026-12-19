"""元数据/媒体库：扫描 meta_dir 下的作品，解析 nfo，供首页与详情页使用。
扫描在后台线程进行并落盘缓存（FUSE 上全量扫描较慢）。
"""
import gzip, hashlib, json, os, re, threading, time
import xml.etree.ElementTree as ET

_CACHE = {"ts": 0, "data": None, "dir": "", "stale": False}
_SCAN = {"on": False, "t0": 0}
_LOCK = threading.Lock()
# 不再按时间自动重扫本地库（太折腾 FUSE）：缓存常驻，只有事件（写完 strm / 手动刷新 /
# 首次无缓存）才失效重扫
def invalidate():
    _CACHE.update(ts=0, data=None, stale=True)
CACHE_NAME = ".chaseanime_library_cache.json"


def _x(txt):
    return (txt or "").strip()


def _parse_nfo(path):
    try:
        root = ET.parse(path).getroot()
    except Exception:
        return {}
    out = {}
    for tag in ("title", "originaltitle", "plot", "outline", "rating", "year",
                "tmdbid", "imdb_id", "premiered", "aired", "episode", "season", "showtitle"):
        el = root.find(tag)
        if el is not None and _x(el.text):
            out[tag] = _x(el.text)
    out["genres"] = [_x(g.text) for g in root.findall("genre") if _x(g.text)]
    out["studios"] = [_x(s.text) for s in root.findall("studio") if _x(s.text)]
    actors = []
    for a in root.findall("actor"):
        nm = _x((a.findtext("name") or ""))
        role = _x((a.findtext("role") or ""))
        if nm:
            actors.append({"name": nm, "role": role})
    out["actors"] = actors
    return out


def _groups_and_quality(name):
    base = os.path.splitext(name)[0]
    groups = [g.strip() for g in re.findall(r"\[([^\[\]]{1,28})\]", base)]
    low = base.lower()
    quality = []
    if "2160p" in low or "4k" in low:
        quality.append("4K")
    elif "1080p" in low:
        quality.append("1080p")
    elif "720p" in low:
        quality.append("720p")
    if "10bit" in low or "ma10p" in low or "hi10p" in low:
        quality.append("10bit")
    for tag in ("bdrip", "webrip", "web-dl", "remux", "hevc", "x265", "x264", "h264"):
        if tag in low:
            quality.append(tag.upper())
            break
    return groups, " ".join(dict.fromkeys(quality)) or "-"


POSTER_NAMES = ("poster.jpg", "poster.png", "poster.webp", "folder.jpg", "folder.png")


def _poster_name(root):
    for x in POSTER_NAMES:
        if os.path.exists(os.path.join(root, x)):
            return x
    return ""


def _scan_work(root, rel, episode_detail=False):
    """episode_detail=False 时只数集数（快），True 时解析每集 nfo（详情页用）"""
    wname = os.path.basename(root.rstrip("/"))
    tm = re.search(r"\{tmdb-(\d+)\}", wname)
    tmdb = tm.group(1) if tm else ""
    clean = re.sub(r"\s*\{tmdb-\d+\}", "", wname)
    ym = re.search(r"\((\d{4})\)", clean)
    year = ym.group(1) if ym else ""
    disp = re.sub(r"\s*\(\d{4}\)", "", clean).strip() or clean

    nfo = {}
    for cand in ("tvshow.nfo", "movie.nfo"):
        p = os.path.join(root, cand)
        if os.path.exists(p):
            nfo = _parse_nfo(p)
            break

    seasons = []
    eps_total = 0
    groups, quals = set(), set()
    latest = 0
    try:
        entries = sorted(os.listdir(root))
    except Exception:
        return None
    for e in entries:
        sp = os.path.join(root, e)
        if not (os.path.isdir(sp) and e.lower().startswith("season")):
            continue
        try:
            num = int(re.sub(r"\D", "", e) or 0)
        except ValueError:
            num = 0
        try:
            files = sorted(os.listdir(sp))
        except Exception:
            files = []
        episodes = []
        for f in files:
            if not f.lower().endswith(".strm"):
                continue
            em = re.search(r"S(\d+)E(\d+)", f, re.I)
            ep = int(em.group(2)) if em else len(episodes) + 1
            base = os.path.splitext(f)[0]
            g, q = _groups_and_quality(f)
            groups.update(g)
            if q != "-":
                quals.add(q)
            if episode_detail:
                en = {}
                p = os.path.join(sp, base + ".nfo")
                if os.path.exists(p):
                    en = _parse_nfo(p)
                thumb = ""
                for suf in ("-thumb.jpg", "-thumb.jpeg", "-thumb.png", "-thumb.webp"):
                    if os.path.exists(os.path.join(sp, base + suf)):
                        thumb = os.path.join(e, base + suf)      # 相对作品目录
                        break
                episodes.append({"ep": ep, "name": en.get("title") or base,
                                 "plot": en.get("plot") or "", "aired": en.get("aired") or "",
                                 "rating": en.get("rating") or "", "groups": g[:3],
                                 "quality": q, "file": f, "thumb": thumb})
            else:
                episodes.append({"ep": ep, "name": base, "groups": g[:3], "quality": q})
        episodes.sort(key=lambda x: x["ep"])
        eps_total += len(episodes)
        try:
            latest = max(latest, int(os.stat(sp).st_mtime))
        except OSError:
            pass
        seasons.append({"season": num, "episodes": episodes})
    if not seasons:
        # 电影等没有 Season 目录的作品：根目录下的 strm 当作第 1 季
        root_eps = []
        for f in entries:
            if not f.lower().endswith(".strm"):
                continue
            base = os.path.splitext(f)[0]
            g, q = _groups_and_quality(f)
            groups.update(g)
            if q != "-":
                quals.add(q)
            ep = {"ep": len(root_eps) + 1, "name": base, "groups": g[:3], "quality": q, "file": f}
            if episode_detail:
                en = {}
                pp = os.path.join(root, base + ".nfo")
                if os.path.exists(pp):
                    en = _parse_nfo(pp)
                ep.update(name=en.get("title") or base, plot=en.get("plot") or "",
                          aired=en.get("aired") or "", rating=en.get("rating") or "", thumb="")
            root_eps.append(ep)
        if root_eps:
            seasons.append({"season": 1, "episodes": root_eps})
    seasons.sort(key=lambda s: s["season"])
    last_ep = None
    for _s in reversed(seasons):
        _eps = _s.get("episodes") or []
        if _eps:
            _e = _eps[-1]
            last_ep = {"season": _s.get("season"), "ep": _e.get("ep"),
                       "name": _e.get("name", ""), "aired": _e.get("aired", "")}
            break

    wid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
    return {
        "id": wid, "path": rel, "title": disp, "year": year,
        "tmdb": nfo.get("tmdbid") or tmdb, "imdb": nfo.get("imdb_id", ""),
        "rating": nfo.get("rating", ""), "plot": nfo.get("plot") or nfo.get("outline") or "",
        "genres": nfo.get("genres", []), "studios": nfo.get("studios", [])[:4],
        "actors": nfo.get("actors", [])[:20],
        "seasons": seasons, "episodes": eps_total,
        "groups": sorted(groups)[:8], "quality": sorted(quals)[:3],
        "updated": latest,
        "has_poster": bool(_poster_name(root)), "poster_name": _poster_name(root),
        "has_fanart": os.path.exists(os.path.join(root, "fanart.jpg")),
        "last_ep": last_ep,
    }


def _scan_all(meta_dir):
    works = []
    if os.path.isdir(meta_dir):
        for lib in sorted(os.listdir(meta_dir)):
            lp = os.path.join(meta_dir, lib)
            if not os.path.isdir(lp) or lib.startswith("."):
                continue
            try:
                groups = sorted(os.listdir(lp))
            except Exception:
                continue
            for grp in groups:
                gp = os.path.join(lp, grp)
                if not os.path.isdir(gp):
                    continue
                try:
                    names = sorted(os.listdir(gp))
                except Exception:
                    continue
                for name in names:
                    wp = os.path.join(gp, name)
                    if not os.path.isdir(wp):
                        continue
                    rel = os.path.relpath(wp, meta_dir)
                    try:
                        w = _scan_work(wp, rel)
                    except Exception:
                        w = None
                    if w:
                        w["library"] = lib
                        works.append(w)
    works.sort(key=lambda w: w.get("updated") or 0, reverse=True)
    return works


def _cache_file(meta_dir):
    """缓存放应用自己的数据目录，不往用户媒体库写文件"""
    cfg = os.environ.get("CHASEANIME_CFG", "/data/config.json")
    d = os.path.dirname(cfg) or "/data"
    try:
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, "library_cache.json")
    except Exception:
        return os.path.join(meta_dir, CACHE_NAME)


def _worker(meta_dir):
    try:
        works = _scan_all(meta_dir)
        _CACHE.update(ts=time.time(), data=works, dir=meta_dir, stale=False)
        try:
            json.dump({"ts": _CACHE["ts"], "works": works},
                      open(_cache_file(meta_dir), "w", encoding="utf-8"), ensure_ascii=False)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        _SCAN["on"] = False


def ensure(meta_dir, force=False):
    """返回 (works, scanning)。缓存过期/为空时后台扫描。"""
    now = time.time()
    if _CACHE.get("dir") != meta_dir:
        _CACHE.update(ts=0, data=None, dir=meta_dir, stale=False)
    if not force and _CACHE["data"] is not None:
        return _CACHE["data"], _SCAN["on"]
    if not force and _CACHE["data"] is None and not _CACHE.get("stale"):
        try:
            d = json.load(open(_cache_file(meta_dir), encoding="utf-8"))
            if d.get("works"):
                _CACHE.update(ts=d.get("ts") or 0, data=d["works"])
                return _CACHE["data"], False
        except Exception:
            pass
    with _LOCK:
        if not _SCAN["on"]:
            _SCAN.update(on=True, t0=now)
            threading.Thread(target=_worker, args=(meta_dir,), daemon=True).start()
    return (_CACHE["data"] or []), True


def scan(meta_dir, force=False):
    return ensure(meta_dir, force=force)[0]


def get(meta_dir, wid):
    """详情：重新解析该作品的每集 nfo（只扫一个作品，快）"""
    for w in scan(meta_dir):
        if w["id"] == wid:
            root = os.path.join(meta_dir, w["path"])
            try:
                full = _scan_work(root, w["path"], episode_detail=True)
            except Exception:
                full = None
            if full:
                full.update(library=w.get("library", ""))
                return full
            return w
    return None


# ---------------- 内置目录（应用自带的番剧元数据） ----------------
_CATALOG = {"data": None}
_CAT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "catalog.json.gz")
IMAGE_BUILTIN_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "builtin_meta")


def builtin_dir():
    """内置只读元数据目录：优先 /data/builtin_meta（启动时从镜像同步过来，便于调试），否则用镜像内路径。"""
    if os.path.isfile("/data/builtin_meta/catalog.json.gz"):
        return "/data/builtin_meta"
    return IMAGE_BUILTIN_DIR


BUILTIN_DIR = IMAGE_BUILTIN_DIR


def catalog():
    """应用内置番剧目录（来自安装包解压到 /data/meta/builtin 的数据）。"""
    if _CATALOG["data"] is None:
        path = os.path.join(builtin_dir(), "catalog.json.gz")
        if not os.path.exists(path):
            path = _CAT_FILE
        try:
            with gzip.open(path, "rb") as fh:
                _CATALOG["data"] = json.loads(fh.read()).get("works") or []
        except Exception:
            _CATALOG["data"] = []
    return _CATALOG["data"]


def merged(meta_dir, force=False):
    """本地扫描结果 + 内置目录（本地没有的用目录补上）"""
    works, scanning = ensure(meta_dir, force=force)
    out = []
    ids = set()
    for w in works:
        w = dict(w)
        w["local"] = True
        ids.add(w["id"])
        out.append(w)
    try:
        import config as _C
        _ignored = set(_C.load().get("ignored_builtin") or [])
    except Exception:
        _ignored = set()
    for c in catalog():
        if c.get("id") in ids or c.get("id") in _ignored:
            continue
        c = dict(c)
        c["local"] = False
        c.setdefault("updated", 0)
        out.append(c)
    out.sort(key=lambda w: (w.get("updated") or 0), reverse=True)
    return out, scanning


def catalog_entry(wid):
    for c in catalog():
        if c.get("id") == wid:
            return c
    return None
