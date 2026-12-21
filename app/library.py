"""元数据/媒体库：扫描 meta_dir 下的作品，解析 nfo，供首页与详情页使用。
扫描在后台线程进行并落盘缓存（FUSE 上全量扫描较慢）。
"""
import gzip, hashlib, json, os, re, threading, time
import meta_layout as ML
import xml.etree.ElementTree as ET

_CACHE = {"ts": 0, "data": None, "dir": "", "stale": False}
_SCAN = {"on": False, "t0": 0}
_LOCK = threading.Lock()
_GENERATION = 0
# 不再按时间自动重扫本地库（太折腾 FUSE）：缓存常驻，只有事件（写完 strm / 手动刷新 /
# 首次无缓存）才失效重扫
def invalidate():
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _CACHE.update(ts=0, data=None, stale=True)
        # 元数据目录/内置 catalog 被更新或删除后，重新读取目录文件
        try:
            _CATALOG["data"] = None
            _CAT_IDX["data"] = None
        except NameError:
            pass
        try:
            os.unlink(_cache_file(""))
        except OSError:
            pass
CACHE_NAME = ".chaseanime_library_cache.json"


def _x(txt):
    return (txt or "").strip()


def read_cast(root):
    """读取作品目录里缓存好的 cast.json（含演员头像，无需联网重新查询）。"""
    fp = os.path.join(str(root or ""), "cast.json")
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        arr = data.get("actors") if isinstance(data, dict) else data
        out = []
        for a in arr or []:
            if isinstance(a, dict) and a.get("name"):
                out.append({"name": a.get("name"), "role": a.get("role") or "",
                            "image": a.get("image") or ""})
        return out
    except Exception:
        return []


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
    if not out.get("rating"):
        for rating in root.findall("./ratings/rating"):
            value = _x(rating.findtext("value"))
            if value:
                out["rating"] = value
                if rating.get("default") == "true":
                    break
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


_QUARTER_SEASONS = {"冬季番": 1, "春季番": 4, "夏季番": 7, "秋季番": 10}


def quarter_of_date(value):
    m = re.match(r"^(\d{4})-(\d{1,2})", str(value or ""))
    if not m:
        return ""
    month = int(m.group(2))
    if not 1 <= month <= 12:
        return ""
    name = "冬季番" if month <= 3 else "春季番" if month <= 6 else "夏季番" if month <= 9 else "秋季番"
    return f"{int(m.group(1))}年-{name}"


def _quarter_sort_key(q):
    m = re.match(r"^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$", str(q or ""))
    return (int(m.group(1)) * 10 + _QUARTER_SEASONS[m.group(2)]) if m else 0


def work_quarters(work):
    """作品覆盖的播出季度：合并分集播出日期（同一年内）与目录季度。"""
    work = work or {}
    qs = set()
    if isinstance(work.get("quarters"), list):
        qs.update(str(q) for q in work["quarters"] if isinstance(q, str))
    qs.update(q for q in (quarter_of_date(e.get("aired")) for s in (work.get("seasons") or [])
                          for e in (s.get("episodes") or []) if isinstance(e, dict)) if q)
    m = re.search(r"(\d{4})年-(冬季番|春季番|夏季番|秋季番)", str(work.get("path") or ""))
    if m:
        qs.add(m.group(0))
    return sorted(qs, key=_quarter_sort_key)



_CN_DIGITS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]


def _cn_num(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    if n < 0:
        return str(n)
    if n < 10:
        return _CN_DIGITS[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return ("" if tens == 1 else _CN_DIGITS[tens]) + "十" + ("" if ones == 0 else _CN_DIGITS[ones])
    return str(n)


def _season_from_title(base):
    m = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*([季部期])", base)
    if m:
        v = m.group(1)
        if v.isdigit():
            return int(v)
        cn = {c: i for i, c in enumerate(_CN_DIGITS)}
        if v == "十":
            return 10
        if v.startswith("十"):
            return 10 + cn.get(v[1:], 0)
        if "十" in v:
            a, b = v.split("十", 1)
            return cn.get(a, 0) * 10 + (cn.get(b, 0) if b else 0)
        return cn.get(v, 0)
    m = re.search(r"(?:season|\bS)\s*(\d+)", base, re.I)
    return int(m.group(1)) if m else None


def season_numbers(work):
    return sorted({int(s.get("season") or 1) for s in (work or {}).get("seasons") or []
                   if isinstance(s, dict) and s.get("episodes") is not None} or [])


def season_title(work, sn):
    """多季合并作品的季度展示标题：冰之城墙 -> 冰之城墙 第二季；标题自带季号时替换为实际季号。"""
    work = work or {}
    base = str(work.get("title") or work.get("name") or "").strip()
    nums = season_numbers(work)
    sn = int(sn or 1)
    if len(nums) <= 1:
        return base
    marker = re.search(r"第\s*[一二三四五六七八九十\d]+\s*[季部期]", base)
    if marker:
        unit = marker.group(0).strip()[-1]
        return base[:marker.start()] + f"第{_cn_num(sn)}{unit}" + base[marker.end():]
    marker = re.search(r"(?:season|\bS)\s*\d+", base, re.I)
    if marker:
        matched = marker.group(0)
        prefix = re.match(r"(?:season|S)\s*", matched, re.I).group(0)
        return base[:marker.start()] + prefix + str(sn) + base[marker.end():]
    return f"{base} 第{_cn_num(sn)}季"


def season_overview(work, sn):
    """单季简介：优先季级 overview/plot，其次首集简介，最后回退作品总简介。"""
    work = work or {}
    sn = int(sn or 1)
    seasons = [x for x in (work.get("seasons") or []) if isinstance(x, dict)]
    obj = next((x for x in seasons if int(x.get("season") or 1) == sn), None)
    if obj:
        for k in ("overview", "plot", "summary"):
            v = str(obj.get(k) or "").strip()
            if v:
                return v
        for e in obj.get("episodes") or []:
            if isinstance(e, dict):
                v = str(e.get("plot") or e.get("overview") or "").strip()
                if v:
                    return v
    nums = season_numbers(work)
    if len(nums) <= 1:
        return str(work.get("plot") or "")
    return ""


def season_quarters(work, sn):
    sn = int(sn or 1)
    qs = set()
    for s in (work or {}).get("seasons") or []:
        if not isinstance(s, dict) or int(s.get("season") or 1) != sn:
            continue
        for e in s.get("episodes") or []:
            if isinstance(e, dict):
                q = quarter_of_date(e.get("aired"))
                if q:
                    qs.add(q)
    return sorted(qs, key=_quarter_sort_key)


def work_quarter_seasons(work):
    """季度 -> 对应的季号（同季取该季度内集数最多的季号）。"""
    counts = {}
    for s in (work or {}).get("seasons") or []:
        if not isinstance(s, dict):
            continue
        sn = int(s.get("season") or 1)
        for e in s.get("episodes") or []:
            if not isinstance(e, dict):
                continue
            q = quarter_of_date(e.get("aired"))
            if not q:
                continue
            bucket = counts.setdefault(q, {})
            bucket[sn] = bucket.get(sn, 0) + 1
    out = {q: max(b, key=b.get) for q, b in counts.items() if b}
    # 无分集日期时，按 quarters 归属到对应季（多季按顺序兜底）
    nums = season_numbers(work)
    for q in work_quarters(work):
        if q in out or not nums:
            continue
        for sn in nums:
            if q in season_quarters(work, sn):
                out[q] = sn
                break
        if q not in out:
            out[q] = nums[0]
    return out


def season_meta(work):
    out = []
    for sn in season_numbers(work):
        obj = next((s for s in (work.get("seasons") or [])
                    if isinstance(s, dict) and int(s.get("season") or 1) == sn), {})
        eps = obj.get("episodes") or []
        out.append({
            "season": sn,
            "title": season_title(work, sn),
            "overview": season_overview(work, sn)[:600],
            "episodes": len(eps),
            "quarters": season_quarters(work, sn),
        })
    return out


def attach_season_meta(work):
    if isinstance(work, dict):
        work["season_meta"] = season_meta(work)
        work["season_by_quarter"] = work_quarter_seasons(work)
    return work


def work_weekdays(work):
    """作品在各播出季度内最常见的播出星期（0=周一 … 6=周日；无日期不返回该季度）。"""
    counts = {}
    for s in (work or {}).get("seasons") or []:
        for e in (s.get("episodes") or []):
            if not isinstance(e, dict):
                continue
            d = str(e.get("aired") or "")[:10]
            try:
                y, m, dd = (int(x) for x in d.split("-"))
                import datetime
                wd = datetime.date(y, m, dd).weekday()
            except Exception:
                continue
            q = quarter_of_date(d)
            if not q:
                continue
            bucket = counts.setdefault(q, {})
            bucket[wd] = bucket.get(wd, 0) + 1
    return {q: max(b, key=b.get) for q, b in counts.items() if b}


def _scan_work(root, rel, episode_detail=False):
    """episode_detail=False 时只数集数（快），True 时解析每集 nfo（详情页用）"""
    wname = os.path.basename(root.rstrip("/"))
    tm = re.search(r"\{tmdb-(\d+)\}", wname)
    tmdb = tm.group(1) if tm else ""
    clean = re.sub(r"\s*\{tmdb-\d+\}", "", wname)
    ym = re.search(r"\((\d{4})\)", clean)
    year = ym.group(1) if ym else ""
    disp = re.sub(r"\s*\(\d{4}\)", "", clean).strip() or clean

    def _is_ph(path):
        try:
            import placeholder as _PH
            return _PH.is_placeholder_file(path)
        except Exception:
            return False

    nfo = {}
    for cand in ("tvshow.nfo", "movie.nfo"):
        p = os.path.join(root, cand)
        if os.path.exists(p):
            nfo = _parse_nfo(p)
            break
    local_cast = read_cast(root)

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
            ph = _is_ph(os.path.join(sp, f))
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
                                 "quality": q, "file": "" if ph else f, "thumb": thumb,
                                 "placeholder": ph})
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
            ph = _is_ph(os.path.join(root, f))
            base = os.path.splitext(f)[0]
            g, q = _groups_and_quality(f)
            groups.update(g)
            if q != "-":
                quals.add(q)
            ep = {"ep": len(root_eps) + 1, "name": base, "groups": g[:3], "quality": q,
                  "file": "" if ph else f, "placeholder": ph}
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
        "original_title": nfo.get("originaltitle") or "",
        "tmdb": nfo.get("tmdbid") or tmdb, "imdb": nfo.get("imdb_id", ""),
        "rating": nfo.get("rating", ""), "plot": nfo.get("plot") or nfo.get("outline") or "",
        "genres": nfo.get("genres", []), "studios": nfo.get("studios", [])[:4],
        "actors": (local_cast or nfo.get("actors", []))[:20],
        "seasons": seasons, "episodes": eps_total,
        "groups": sorted(groups)[:8], "quality": sorted(quals)[:3],
        "updated": latest,
        "has_poster": bool(_poster_name(root)), "poster_name": _poster_name(root),
        "has_fanart": os.path.exists(os.path.join(root, "fanart.jpg")),
        "last_ep": last_ep,
    }


def _scan_root(root):
    works = []
    if os.path.isdir(root):
        for lib in sorted(os.listdir(root)):
            lp = os.path.join(root, lib)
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
                    if not os.path.isdir(wp) or os.path.islink(wp):
                        continue
                    rel = os.path.relpath(wp, root)
                    try:
                        w = _scan_work(wp, rel)
                    except Exception:
                        w = None
                    if w:
                        w["library"] = lib
                        w["_root"] = root
                        works.append(w)
    return works


def _scan_all(meta_dir):
    """合并扫描 user meta 与 /data/meta（内置季度软链/在线元数据），同路径以 user meta 优先。"""
    works = []
    seen = set()
    roots = [meta_dir]
    season_root = ML.META_ROOT
    if os.path.abspath(season_root) != os.path.abspath(meta_dir):
        roots.append(season_root)
    for root in roots:
        for w in _scan_root(root):
            rel = w.get("path") or ""
            if rel in seen:
                continue
            seen.add(rel)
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


def _canonicalize_ids(works):
    """本地扫描按路径算 id；与内置目录同一路径时统一用目录 id，避免同一部作品出现两个 id。"""
    try:
        by_path, _ = _catalog_index()
    except Exception:
        return works
    for w in works:
        rel = os.path.normpath(str(w.get("path") or ""))
        c = by_path.get(rel)
        if c and c.get("id"):
            w["id_local"] = w.get("id")
            w["id"] = c["id"]
    return works


def _worker(meta_dir, generation):
    try:
        works = _canonicalize_ids(_scan_all(meta_dir))
        with _LOCK:
            if generation != _GENERATION or _CACHE.get("dir") != meta_dir:
                return
            _CACHE.update(ts=time.time(), data=works, dir=meta_dir, stale=False)
            try:
                with open(_cache_file(meta_dir), "w", encoding="utf-8") as out:
                    json.dump({"ts": _CACHE["ts"], "works": works}, out, ensure_ascii=False)
            except OSError:
                pass
    except Exception:
        pass
    finally:
        with _LOCK:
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
            threading.Thread(target=_worker, args=(meta_dir, _GENERATION), daemon=True).start()
    return (_CACHE["data"] or []), True


def scan(meta_dir, force=False):
    return ensure(meta_dir, force=force)[0]


def _work_root(meta_dir, work):
    rel = work.get("path") or ""
    # 用户库（追番/收藏）优先：详情页能读到真实下载 strm 的 file 标记
    p_user = os.path.join("/data/user-library", rel)
    if rel and os.path.isdir(p_user):
        return p_user
    p = os.path.join(meta_dir, rel)
    if os.path.isdir(p):
        return p
    p2 = os.path.join(ML.META_ROOT, rel)
    if os.path.isdir(p2):
        return p2
    return None


def get(meta_dir, wid):
    """详情：重新解析该作品的每集 nfo（只扫一个作品，快）；user meta 优先，否则 /data/meta。"""
    wid = _DUP_ALIAS.get(str(wid), str(wid))
    for w in scan(meta_dir):
        if w["id"] == wid:
            root = _work_root(meta_dir, w)
            try:
                full = _scan_work(root, w["path"], episode_detail=True) if root else None
            except Exception:
                full = None
            if full:
                full.update(library=w.get("library", ""), _root=root)
                out = _enrich_work(full)
                if str(wid) in _TITLE_MAP:
                    out["title"] = _TITLE_MAP[str(wid)]
                return out
            out = _enrich_work(dict(w))
            if str(wid) in _TITLE_MAP:
                out["title"] = _TITLE_MAP[str(wid)]
            return out
    return None


# ---------------- 内置目录（应用自带的番剧元数据） ----------------
_CATALOG = {"data": None, "key": None}
_CAT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "catalog.json.gz")
IMAGE_BUILTIN_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "builtin_meta")


def builtin_dir():
    """内置只读元数据目录：优先 /data/builtin_meta（启动时从镜像同步过来，便于调试），否则用镜像内路径。"""
    if os.path.isfile(os.path.join(ML.BUILTIN_ROOT, "catalog.json.gz")):
        return ML.BUILTIN_ROOT
    return IMAGE_BUILTIN_DIR


BUILTIN_DIR = IMAGE_BUILTIN_DIR


def _catalog_file():
    """优先读取 OverlayFS 合并视图里的 catalog（包含官方 Git 增量层），再退回内置目录。"""
    for p in (os.path.join(ML.META_ROOT, "catalog.json.gz"),
              os.path.join(builtin_dir(), "catalog.json.gz"), _CAT_FILE):
        if os.path.isfile(p):
            return p
    return _CAT_FILE


def catalog():
    """应用番剧目录：Git 增量更新后 catalog 文件变化时自动重新加载。"""
    path = _catalog_file()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (path, 0, 0)
    if _CATALOG["data"] is None or _CATALOG.get("key") != key:
        try:
            with gzip.open(path, "rb") as fh:
                _CATALOG["data"] = json.loads(fh.read()).get("works") or []
        except Exception:
            _CATALOG["data"] = []
        _CATALOG["key"] = key
        _CAT_IDX["data"] = None
    return _CATALOG["data"]


_CAT_IDX = {"data": None}


def _catalog_index():
    if _CAT_IDX["data"] is None:
        by_path, by_id = {}, {}
        for c in catalog():
            p = os.path.normpath(str(c.get("path") or ""))
            if p and p != ".":
                by_path[p] = c
            if c.get("id"):
                by_id[c["id"]] = c
        _CAT_IDX["data"] = (by_path, by_id)
    return _CAT_IDX["data"]


def _merge_episodes(local_seasons, cat_seasons):
    """把内置目录的完整分集信息与本地 strm 分集合并（本地 file/strm 字段优先保留）。"""
    if not cat_seasons:
        return local_seasons or []
    lmap = {}
    for s in (local_seasons or []):
        for e in (s.get("episodes") or []):
            lmap[(s.get("season"), e.get("ep"))] = e
    out = []
    used = set()
    for cs in cat_seasons:
        eps = []
        for ce in (cs.get("episodes") or []):
            key = (cs.get("season"), ce.get("ep"))
            ep = dict(ce)
            le = lmap.get(key)
            if le:
                used.add(key)
                for k, v in le.items():
                    if v not in (None, "", []):
                        ep[k] = v
                if le.get("file"):
                    ep["file"] = le["file"]
            eps.append(ep)
        out.append({"season": cs.get("season"), "episodes": eps})
    if local_seasons:
        for s in local_seasons:
            extra = [e for e in (s.get("episodes") or []) if (s.get("season"), e.get("ep")) not in used]
            if extra:
                cur = next((x for x in out if x.get("season") == s.get("season")), None)
                if cur:
                    cur["episodes"] = sorted(cur["episodes"] + extra, key=lambda e: e.get("ep") or 0)
                else:
                    out.append({"season": s.get("season"), "episodes": extra})
        out.sort(key=lambda s: s.get("season") or 0)
    return out


def _enrich_work(w):
    """用内置目录补全本地扫描作品缺的简介/分集/剧照信息（不改内置文件，不写作品目录），再叠中文翻译覆盖层。"""
    if not isinstance(w, dict):
        return w
    out = dict(w)
    by_path, by_id = _catalog_index()
    rel = os.path.normpath(str(out.get("path") or ""))
    c = by_path.get(rel) or by_id.get(out.get("id"))
    if c:
        if c.get("id") and c.get("id") != out.get("id"):
            out["id"] = c["id"]
        if c.get("title"):
            out["title"] = c["title"]
        for k in ("plot", "rating", "tmdb", "imdb", "genres", "actors", "studios", "year", "quarters"):
            if (not out.get(k)) and c.get(k):
                out[k] = c.get(k)
        if c.get("seasons"):
            out["seasons"] = _merge_episodes(out.get("seasons"), c.get("seasons"))
            out["episodes"] = sum(len(s.get("episodes") or []) for s in out["seasons"])
    out["quarters"] = work_quarters(out)
    attach_season_meta(out)
    try:
        import translations as _TR
        out = _TR.apply_work(out)
    except Exception:
        pass
    return out


_TITLE_MAP = {}
_DUP_ALIAS = {}
_SEASON_MARK_RE = re.compile(r"第\s*[0-9一二三四五六七八九十]+\s*[季部期]")
_SEASON_TAIL_RE = re.compile(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季部期]|Season\s*\d+)\s*$", re.I)


def _norm_title_key(value):
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _base_title(value):
    t = str(value or "").strip()
    stripped = _SEASON_TAIL_RE.sub("", t).strip()
    return stripped or t


def _norm_ep_name(value):
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _is_generic_ep_name(name):
    raw = str(name or "").strip()
    return bool(re.fullmatch(r"第?\s*\d+\s*[集话話]?", raw)) or bool(re.search(r"S\d+E\d+", raw, re.I))


def _dup_sig(work):
    names = set()
    for s in (work.get("seasons") or []):
        for e in (s.get("episodes") or []):
            if not isinstance(e, dict):
                continue
            nm = str(e.get("name") or "").strip()
            if nm and not _is_generic_ep_name(nm):
                key = _norm_ep_name(nm)
                if key:
                    names.add(key)
    return names


def _ep_overlap(a, b):
    ea, eb = _dup_sig(a), _dup_sig(b)
    if not ea or not eb:
        return 0.0
    return len(ea & eb) / len(ea | eb)


def _plot_cn(work):
    txt = str(work.get("plot") or "")
    return bool(re.search(r"[\u3400-\u9fff]", txt)) and not re.search(r"[\u3040-\u30ff]", txt)


def _season_nums(work):
    nums = set()
    for s in (work.get("seasons") or []):
        if not isinstance(s, dict):
            continue
        try:
            nums.add(int(s.get("season") or 1))
        except (TypeError, ValueError):
            pass
    return nums or {1}


def _canon_score(work, follow_ids):
    eps = [e for s in (work.get("seasons") or []) for e in (s.get("episodes") or []) if isinstance(e, dict)]
    real_names = sum(1 for e in eps if e.get("name") and not _is_generic_ep_name(e.get("name")))
    score = 0
    wid = str(work.get("id") or "")
    if wid in follow_ids:
        score += 1000000
    if work.get("local"):
        score += 1000
    if _plot_cn(work):
        score += 500
    if work.get("tmdb"):
        score += 200
    score += real_names * 5 + len(eps)
    score += len(_season_nums(work)) * 30
    if work.get("has_poster"):
        score += 20
    try:
        score -= int(work.get("year") or 9999) * 0.001
    except (TypeError, ValueError):
        pass
    return score


def _dedupe_and_disambiguate(works, cfg=None):
    """扫描阶段按“系列基础标题 + 季号 + 分集内容”去重和消歧。

    - 同基础标题、季号有重叠且分集内容高度重合（或同年同简介）→ 同一季重复，保留最完整的一条，
      其余隐藏并把旧 id 映射到保留条目。
    - 同基础标题但季号不重叠（多季/多部分）→ 保留所有季，并按实际季号规范成
      “基础标题 / 基础标题 第二季 / 第三季 …”，不再出现同名卡片。
    """
    global _TITLE_MAP, _DUP_ALIAS
    follow_ids = {str(f.get("id") or "") for f in ((cfg or {}).get("follow") or [])
                  if isinstance(f, dict)}
    groups = {}
    for w in works:
        key = _norm_title_key(_base_title(w.get("title")))
        if key:
            groups.setdefault(key, []).append(w)
    hidden = set()
    title_map = {}
    alias = {}
    renamed = []

    def find(par, x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    for key, items in groups.items():
        if len(items) < 2:
            continue
        par = list(range(len(items)))

        def union(i, j):
            ri, rj = find(par, i), find(par, j)
            if ri != rj:
                par[rj] = ri

        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                sa, sb = _season_nums(a), _season_nums(b)
                if not (sa & sb):
                    continue
                pa = _norm_ep_name(a.get("plot"))
                pb = _norm_ep_name(b.get("plot"))
                same_plot = bool(pa) and pa == pb
                same_year = bool(a.get("year")) and str(a.get("year")) == str(b.get("year"))
                ea = sum(len(s.get("episodes") or []) for s in (a.get("seasons") or [])
                         if isinstance(s, dict))
                eb = sum(len(s.get("episodes") or []) for s in (b.get("seasons") or [])
                         if isinstance(s, dict))
                stub_dup = (min(ea, eb) <= 1 < max(ea, eb))
                if _ep_overlap(a, b) >= 0.5 or (same_plot and same_year) or stub_dup:
                    union(i, j)
        clusters = {}
        for i, w in enumerate(items):
            clusters.setdefault(find(par, i), []).append(w)
        remaining = []
        for cluster in clusters.values():
            if len(cluster) == 1:
                remaining.append(cluster[0])
                continue
            canonical = max(cluster, key=lambda x: _canon_score(x, follow_ids))
            remaining.append(canonical)
            for w in cluster:
                if w is canonical:
                    continue
                wid = str(w.get("id") or "")
                if wid:
                    hidden.add(wid)
                    alias[wid] = str(canonical.get("id") or "")
        if len(remaining) > 1:
            renamed.append((key, remaining))

    kept = [w for w in works if str(w.get("id") or "") not in hidden]
    in_rename = {id(w) for _, gg in renamed for w in gg}
    taken = {_norm_title_key(w.get("title")) for w in kept if id(w) not in in_rename}
    for key, remaining in renamed:
        remaining.sort(key=lambda x: (sorted(_season_nums(x))[0], str(x.get("year") or ""), str(x.get("path") or "")))
        base = _base_title(remaining[0].get("title"))
        used = set()
        for w in remaining:
            nums = sorted(_season_nums(w))
            if len(nums) == 1:
                sn = nums[0]
                cand = base if sn <= 1 else f"{base} 第{_cn_num(sn)}季"
            else:
                cand = base
            ck = _norm_title_key(cand)
            # 避免与其他作品/本组已用标题冲突
            bump = 2
            while ck in taken or ck in used:
                cand = f"{base} 第{_cn_num(bump)}季"
                ck = _norm_title_key(cand)
                bump += 1
            taken.add(ck)
            used.add(ck)
            if str(w.get("title") or "") != cand:
                w["title"] = cand
                if w.get("id"):
                    title_map[str(w.get("id"))] = cand
    _TITLE_MAP = title_map
    _DUP_ALIAS = alias
    return kept


def merged(meta_dir, force=False):
    """本地扫描结果（user meta + /data/meta）+ 内置目录（本地没有的用目录补上）"""
    works, scanning = ensure(meta_dir, force=force)
    try:
        import config as _C
        _ignored = set(str(x) for x in (_C.load().get("ignored_builtin") or []))
    except Exception:
        _ignored = set()
    out = []
    ids = set()
    paths = set()
    for w in works:
        if str(w.get("id")) in _ignored:
            continue
        w = _enrich_work(dict(w))
        w["local"] = True
        ids.add(w["id"])
        if w.get("path"):
            paths.add(os.path.normpath(w["path"]))
        out.append(w)
    for c in catalog():
        if c.get("id") in ids or c.get("id") in _ignored:
            continue
        cp = os.path.normpath(str(c.get("path") or ""))
        if cp and cp in paths:
            continue
        c = dict(c)
        try:
            import translations as _TR
            c = _TR.apply_work(c)
        except Exception:
            pass
        c["quarters"] = work_quarters(c)
        attach_season_meta(c)
        c["local"] = False
        c.setdefault("updated", 0)
        out.append(c)
    try:
        import config as _C
        _cfg_now = _C.load()
    except Exception:
        _cfg_now = {}
    out = _dedupe_and_disambiguate(out, _cfg_now)
    out.sort(key=lambda w: (w.get("updated") or 0), reverse=True)
    return out, scanning


def catalog_entry(wid):
    wid = _DUP_ALIAS.get(str(wid), str(wid))
    for c in catalog():
        if c.get("id") == wid:
            if str(wid) in _TITLE_MAP:
                c = dict(c)
                c["title"] = _TITLE_MAP[str(wid)]
            return c
    return None
