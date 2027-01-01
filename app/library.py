"""元数据/媒体库：扫描 meta_dir 下的作品，解析 nfo，供首页与详情页使用。
扫描在后台线程进行并落盘缓存（FUSE 上全量扫描较慢）。
"""
import difflib, gzip, hashlib, json, os, re, threading, time, unicodedata
import meta_layout as ML
import meta_stat as MS
import xml.etree.ElementTree as ET

_CACHE = {"ts": 0, "data": None, "dir": "", "stale": False, "sig": None}
_SCAN = {"on": False, "t0": 0}
_LOCK = threading.Lock()
_GENERATION = 0
_CACHE_SCHEMA = 2
_MERGED_CACHE = {"key": None, "data": None}
_MERGED_LOCK = threading.Lock()
_MERGED_INFLIGHT = {}
# 不再按时间自动重扫本地库（太折腾 FUSE）：缓存常驻，只有事件（写完 strm / 手动刷新 /
# 首次无缓存）才失效重扫
def invalidate():
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _CACHE.update(ts=0, data=None, stale=True, sig=None)
        with _MERGED_LOCK:
            _MERGED_CACHE.update(key=None, data=None)
        # 元数据目录/内置 catalog 被更新或删除后，重新读取目录文件
        try:
            _CATALOG["data"] = None
            _CAT_IDX["data"] = None
        except NameError:
            pass
        try:
            _SERIES_PRIOR_CACHE.clear()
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
                "tmdbid", "imdb_id", "premiered", "aired", "episode", "season", "showtitle",
                "series_id", "seriesid", "series_title", "seriestitle", "season_number", "seasonnumber",
                "season_label", "seasonlabel"):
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
    """作品所属季度：优先使用作品目录季度，不按分集 aired 扩展归属。"""
    work = work or {}
    m = re.search(r"(\d{4})年-(冬季番|春季番|夏季番|秋季番)", str(work.get("path") or ""))
    if m:
        return [m.group(0)]
    # Legacy/catalog entries without a path can still carry an explicit directory
    # assignment. Episode aired dates remain episode metadata, not work membership.
    qs = {str(q) for q in (work.get("quarters") or [])
          if isinstance(q, str) and re.match(r"^\d{4}年-(冬季番|春季番|夏季番|秋季番)$", q)}
    return sorted(qs, key=_quarter_sort_key)[:1]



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
    # "第2部分" is a part/cour suffix, not a season marker; only 季/期/部
    # (without 分) declare a season number.
    m = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*(?:季|期|部(?!分))", base)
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


_SERIES_ID_KEYS = ("series_id", "seriesId", "seriesid")
_SEASON_NUMBER_KEYS = ("season_number", "seasonNumber", "seasonnumber")
_SEASON_LABEL_KEYS = ("season_label", "seasonLabel", "seasonlabel")


def _first_str_value(work, keys):
    for k in keys:
        v = (work or {}).get(k)
        if isinstance(v, (str, int, float)) and str(v).strip():
            return str(v).strip()
    return ""


def series_fields(work):
    """显式季身份字段（series_id / season_number / season_label）。

    只读取元数据显式字段（兼容 nfo 标签别名）；season_number 未显式提供时，
    仅对单个季目录的作品取结构季号，绝不从标题猜季号/系列。
    """
    work = work or {}
    series_id = _first_str_value(work, _SERIES_ID_KEYS)
    season_label = _first_str_value(work, _SEASON_LABEL_KEYS)
    season_number = 0
    raw_sn = _first_str_value(work, _SEASON_NUMBER_KEYS)
    if raw_sn:
        try:
            n = int(float(raw_sn))
            if n > 0:
                season_number = n
        except (TypeError, ValueError):
            season_number = 0
    if season_number <= 0:
        nums = season_numbers(work)
        if len(nums) == 1:
            season_number = int(nums[0])
        elif not nums and str(work.get("library") or "") != "电影":
            season_number = 1
    return {"series_id": series_id, "season_number": season_number,
            "season_label": season_label}


def attach_series_fields(work):
    if isinstance(work, dict):
        work.update(series_fields(work))
    return work


def structural_season_numbers(work):
    """作品目录内实际存在的结构季号（拆分后的单季作品只有一个，可能是 1 也可能是 Season 07）。"""
    nums = []
    for si, s in enumerate((work or {}).get("seasons") or []):
        if not isinstance(s, dict):
            continue
        raw = s.get("season") if s.get("season") is not None else si + 1
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = si + 1
        if n not in nums:
            nums.append(n)
    return nums


def is_movie_work(work):
    """Whether *work* belongs to the movie library layout."""
    if not isinstance(work, dict):
        return False
    if str(work.get("library") or "").strip() == "电影":
        return True
    path = str(work.get("path") or "").replace("\\", "/")
    return path.startswith("电影/") or "/电影/" in "/" + path


def is_single_episode_movie(work):
    """Movie work with exactly one episode (release titles carry no ep number)."""
    if not is_movie_work(work):
        return False
    seasons = work.get("seasons") or []
    if not seasons:
        return True
    count = 0
    for season in seasons:
        if isinstance(season, dict):
            count += len(season.get("episodes") or season.get("eps") or [])
    return count <= 1


def _movie_feature_title(text):
    """Normalize fullwidth ASCII (ＰＶ, ＯＳＴ, …) before release filtering."""
    return unicodedata.normalize("NFKC", str(text or ""))


def _norm_movie_title(text):
    s = _movie_feature_title(text).lower()
    s = s.replace("：", ":").replace("（", "(").replace("）", ")")
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", s)
    return re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]+", "", s)


_MOVIE_NON_FEATURE_RE = re.compile(
    r"(?:總集篇|总集篇|合集|全集|(?<![a-z])fin(?![a-z])|"
    r"全[两兩三四五六七八九十\d]+季|一口气|一口氣|"
    r"解说|解說|混剪|切片|reaction|预告|預告|特报|特報|teaser|"
    r"(?<![a-z])pv(?![a-z])|(?<![a-z])op(?![a-z])|(?<![a-z])ed(?![a-z])|"
    r"(?<![a-z])ost(?![a-z])|(?<![a-z])ncop(?![a-z])|(?<![a-z])nced(?![a-z])|"
    r"(?<![a-z])menu(?![a-z])|(?<![a-z])mad(?![a-z])|(?<![a-z])amv(?![a-z])|"
    r"(?<![a-z])cm(?![a-z])|(?<![a-z])cut(?![a-z])|(?<![a-z])tts(?![a-z])|"
    r"原声|原聲|主题曲|主題曲|片头|片頭|片尾|特典|片段|速看|"
    r"配音后谈|配音後談|后谈|後談|广播剧|廣播劇|广播第|廣播第|广播回|廣播回|"
    r"访谈|訪談|採訪|采访|座谈|座談|主创|主創|声优|聲優|"
    r"有声书|有聲書|有声小说|有聲小說|有声剧|有聲劇|听书|聽書|"
    r"ai朗读|ai朗讀|ai配音|朗读版|朗讀版|"
    r"(?:前|后)\s*\d+\s*分钟|语音|直播|生放送|生配信|音声|舞台|见面会|"
    r"上映会|上映纪念|花絮|バースデー|誕生日|記念|纪念|新番|补番|追番|盘点|"
    r"特别篇|特別篇|特别番組|特別番組|舞台挨拶|舞台问候|剧场公开前|劇場公開前|"
    r"第?\d{1,3}\s*[-~–]\s*\d{1,3}\s*[话話集回])", re.I)

_MOVIE_SEQUEL_RE = re.compile(
    r"(?:续集|續集|续作|續作|第[二三四五六七八九十\d]+部|"
    r"剧场版\s*[2-9]|劇場版\s*[2-9]|电影版\s*[2-9]|電影版\s*[2-9]|"
    r"第\s*[一二三四五六七八九十\d]+\s*(?:季|期)|(?<![a-z0-9])(?:season\s*|s)[2-9](?![0-9])|"
    r"(?<![0-9a-z])[2-9](?![0-9a-z]))", re.I)


def _movie_non_feature_text(work, norm):
    """Strip canonical title spans so film titles containing generic words pass."""
    aliases = []
    for key in ("title", "original_title", "originaltitle", "name"):
        alias = _movie_feature_title((work or {}).get(key))
        if alias:
            aliases.append(alias)
    for alias in sorted(set(aliases), key=len, reverse=True):
        norm = norm.replace(alias, " ")
    return norm


def movie_release_matches(work, title):
    """Strict main-feature match for a single-episode movie release."""
    check = _movie_non_feature_text(work, _movie_feature_title(title))
    if _MOVIE_NON_FEATURE_RE.search(check) or _MOVIE_SEQUEL_RE.search(check):
        return False
    return movie_title_matches(work, title)


def movie_title_matches(work, title, threshold=0.85):
    """Strict title match for single-episode movie releases/uploads."""
    release = _norm_movie_title(title)
    if not release:
        return False
    aliases = []
    for key in ("title", "original_title", "originaltitle", "name"):
        alias = _norm_movie_title((work or {}).get(key))
        if alias and alias not in aliases:
            aliases.append(alias)
    for alias in aliases:
        if alias in release:
            return True
        if len(alias) < 4:
            continue
        width = len(alias)
        for start in range(0, max(1, len(release) - width + 1)):
            window = release[start:start + width]
            if difflib.SequenceMatcher(None, alias, window).ratio() >= threshold:
                return True
    return False


def work_real_season(work):
    """Real season number used to validate release titles against a work.

    Prefer explicit season_number (split single-season works keep e.g. 2 while
    their sole directory is Season 01); fall back to the title marker and then
    to a single structural season. Multi-season legacy works without any
    marker return 0 so callers fall back to structural checks.
    """
    work = work or {}
    try:
        number = int((series_fields(work) or {}).get("season_number") or 0)
    except (TypeError, ValueError):
        number = 0
    if number > 0:
        return number
    title_number = _season_from_title(str(work.get("title") or ""))
    if title_number:
        return title_number
    nums = structural_season_numbers(work)
    return nums[0] if len(nums) == 1 else 0


_NON_VIDEO_RELEASE_RE = re.compile(
    r"(?:有声书|有聲書|有声小说|有聲小說|有声剧|有聲劇|听书|聽書|"
    r"ai朗读|ai朗讀|ai配音|朗读版|朗讀版)", re.I)


def candidate_season_ok(work, season, candidate):
    """Whether a release candidate title belongs to the work's season."""
    if not isinstance(candidate, dict):
        return False
    title = str(candidate.get("release_title") or candidate.get("title") or "")
    if _NON_VIDEO_RELEASE_RE.search(title):
        return False
    release = _season_from_title(title)
    if release is None:
        return True
    declared = work_real_season(work)
    if declared > 0:
        return release == declared
    nums = structural_season_numbers(work)
    if release in nums:
        return True
    try:
        sidecar_season = int(candidate.get("season") or season or 1)
    except (TypeError, ValueError):
        sidecar_season = 1
    try:
        wanted = int(season or 1)
    except (TypeError, ValueError):
        wanted = 1
    return release in (sidecar_season, wanted)


_SERIES_PRIOR_CACHE = {}


def series_prior_episode_count(work, season=None):
    """拆分单季作品的系列前作集数（用于把连续发布编号换算为本季集号）。"""
    work = work or {}
    sf = series_fields(work)
    sid = str(sf.get("series_id") or "")
    if not sid:
        return 0
    real_sn = 0
    try:
        real_sn = int(sf.get("season_number") or 0)
    except (TypeError, ValueError):
        real_sn = 0
    if real_sn <= 1:
        return 0
    wid = str(work.get("id") or "")
    key = (sid, real_sn, wid)
    cached = _SERIES_PRIOR_CACHE.get(key)
    if cached is not None:
        return cached
    total = 0
    for c in catalog():
        if not isinstance(c, dict) or str(c.get("id") or "") == wid:
            continue
        csf = series_fields(c)
        same_series = str(csf.get("series_id") or "") == sid
        parent_work = str(c.get("id") or "") == sid
        if not same_series and not parent_work:
            continue
        if parent_work and not same_series:
            # 新拆分的单季作品把旧合集作品 id 存成 series_id；直接取合集里更早季集数。
            for s in c.get("seasons") or []:
                try:
                    csn = int(s.get("season") or 1)
                except (TypeError, ValueError):
                    csn = 1
                if 0 < csn < real_sn:
                    total += len(s.get("episodes") or [])
            continue
        try:
            csn = int(csf.get("season_number") or 0)
        except (TypeError, ValueError):
            csn = 0
        if 0 < csn < real_sn:
            total += sum(len(s.get("episodes") or []) for s in (c.get("seasons") or []))
    if len(_SERIES_PRIOR_CACHE) > 500:
        _SERIES_PRIOR_CACHE.clear()
    _SERIES_PRIOR_CACHE[key] = total
    return total


def standard_episode_number(work, season, raw_ep, allow_offset=True):
    """把发布组连续编号/绝对集号换算到当前结构季的标准集号；无效返回 None。"""
    try:
        raw = int(raw_ep)
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    work = work or {}
    sn = resolve_season_number(work, season)
    eps = []
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        try:
            s_sn = int(s.get("season") or 1)
        except (TypeError, ValueError):
            continue
        if s_sn != int(sn):
            continue
        for e in s.get("episodes") or s.get("eps") or []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            if ep > 0:
                eps.append(ep)
    if not eps:
        return raw
    valid = set(eps)
    if raw in valid:
        return raw
    if not allow_offset:
        return None
    structural = structural_season_numbers(work)
    before = 0
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        try:
            s_sn = int(s.get("season") or 1)
        except (TypeError, ValueError):
            continue
        if s_sn < int(sn):
            before += len(s.get("episodes") or s.get("eps") or [])
    if before == 0 and len(structural) == 1:
        before = series_prior_episode_count(work, sn)
    mapped = raw - before
    return mapped if mapped in valid else None


def resolve_season_number(work, season=None, default=None):
    """把系列真实季号映射到作品内的结构季号。

    拆分后的单季作品只有一个季目录（结构季号可能是 1，也可能保留为 Season 07），
    真实季号（season_number，如第二季=2）保存在作品字段里。API/追番记录可能传
    真实季号；单季作品只有一个可操作季，统一落到该结构季号。
    """
    nums = structural_season_numbers(work)
    sn = 0
    for raw in (season, default):
        try:
            v = int(raw)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            sn = v
            break
    if sn <= 0:
        sn = max(nums) if nums else 1
    if not nums:
        return sn
    if sn in nums:
        return sn
    if len(nums) == 1:
        return nums[0]
    return sn


def follow_season_key(work, season):
    """追番记录按季存储的 key：单季拆分作品用真实季号（如 "2"），否则用结构季号。"""
    sn = resolve_season_number(work, season)
    nums = structural_season_numbers(work)
    if len(nums) == 1 and sn == nums[0]:
        sf = series_fields(work or {})
        try:
            real = int(sf.get("season_number") or 0)
        except (TypeError, ValueError):
            real = 0
        if real > 0 and real != sn:
            return str(real)
    return str(sn)


def follow_season_keys(work, season):
    """写追番按季字段时要同步的 key：结构季号 + 真实季号（拆分单季作品二者不同）。"""
    sn = resolve_season_number(work, season)
    keys = [str(sn)]
    rk = follow_season_key(work, sn)
    if rk not in keys:
        keys.append(rk)
    return keys


def follow_season_value(mapping, work, season):
    """从按季存储的追番字段取值：结构季号优先，其次真实季号（兼容迁移后的记录）。"""
    if not isinstance(mapping, dict):
        return None
    keys = []
    try:
        keys.append(str(int(season)))
    except (TypeError, ValueError):
        pass
    rk = follow_season_key(work, season)
    if rk not in keys:
        keys.append(rk)
    for k in keys:
        if k in mapping and mapping[k] not in (None, ""):
            return mapping[k]
    return None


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


def _good_overview(v):
    t = str(v or "").strip()
    if not t:
        return ""
    if "本集尚未下载" in t or "播放即提交点播请求" in t:
        return ""
    if "|||" in t:
        _parts = [x.strip() for x in t.split("|||") if x.strip()]
        if _parts:
            t = max(_parts, key=len)
    if t.startswith("【点播条目·尚未下载】"):
        # 点播占位前缀只是状态说明，取后面的正式简介（若有）
        body = t.split("\n", 2)
        rest = "\n".join(body[2:]).strip() if len(body) > 2 else ""
        return rest if rest else ""
    return t


def season_overview(work, sn):
    """单季简介：优先季级 overview/plot，其次作品总简介，最后才回退首集简介。"""
    work = work or {}
    sn = int(sn or 1)
    seasons = [x for x in (work.get("seasons") or []) if isinstance(x, dict)]
    obj = next((x for x in seasons if int(x.get("season") or 1) == sn), None)
    if obj:
        for k in ("overview", "plot", "summary"):
            v = _good_overview(obj.get(k))
            if v:
                return v
    wp = _good_overview(work.get("plot"))
    if wp:
        return wp
    if obj:
        for e in obj.get("episodes") or []:
            if isinstance(e, dict):
                v = _good_overview(e.get("plot") or e.get("overview"))
                if v:
                    return v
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
    if isinstance(work, dict):
        attach_series_fields(work)
    out = []
    nums = season_numbers(work)
    work_sn = int((work or {}).get("season_number") or 0)
    single_explicit_sn = work_sn if len(nums) == 1 and work_sn > 0 else 0
    multi_season = len(nums) > 1
    work_label = str((work or {}).get("season_label") or "").strip()
    for sn in nums:
        obj = next((s for s in (work.get("seasons") or [])
                    if isinstance(s, dict) and int(s.get("season") or 1) == sn), {})
        eps = obj.get("episodes") or []
        title = season_title(work, sn)
        obj_label = str(obj.get("season_label") or "").strip()
        if multi_season:
            # 多季合并作品的季标签必须跟着每个 season 走，不能把作品级的
            # season_label（例如拆季后残留的"第一季"）套到第二季上。
            season_label = obj_label or f"第{_cn_num(sn)}季"
        else:
            season_label = work_label or obj_label or title
        out.append({
            "season": sn,
            "title": title,
            "series_id": str((work or {}).get("series_id") or ""),
            "season_number": single_explicit_sn or sn,
            "season_label": season_label,
            "overview": season_overview(work, sn)[:600],
            "episodes": len(eps),
            "quarters": season_quarters(work, sn),
            "rating": obj.get("rating") or "",
            "rating_source": obj.get("rating_source") or "",
            "rating_source_id": obj.get("rating_source_id") or "",
            "rating_raw": obj.get("rating_raw") if obj.get("rating_raw") is not None else "",
        })
    return out


def attach_season_meta(work):
    if isinstance(work, dict):
        attach_series_fields(work)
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


def _scan_work(root, rel, episode_detail=False, meta_dir=None):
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
        if MS.is_stat_name(e):
            continue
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
            if MS.is_stat_name(f) or not f.lower().endswith(".strm"):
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
                thumb_v = ""
                for suf in ("-thumb.jpg", "-thumb.jpeg", "-thumb.png", "-thumb.webp"):
                    if os.path.exists(os.path.join(sp, base + suf)):
                        thumb = os.path.join(e, base + suf)      # 相对作品目录
                        thumb_v = _file_version(os.path.join(root, thumb))
                        break
                episodes.append({"ep": ep, "name": en.get("title") or base,
                                 "plot": en.get("plot") or "", "aired": en.get("aired") or "",
                                 "rating": en.get("rating") or "", "groups": g[:3],
                                 "quality": q, "file": "" if ph else f, "thumb": thumb,
                                 "thumb_v": thumb_v, "placeholder": ph})
            else:
                episodes.append({"ep": ep, "name": base, "groups": g[:3], "quality": q})
        episodes.sort(key=lambda x: x["ep"])
        eps_total += len(episodes)
        try:
            latest = max(latest, int(os.stat(sp).st_mtime))
        except OSError:
            pass
        seasons.append({"season": num, "episodes": episodes})
    if not seasons or not any(s.get("episodes") for s in seasons):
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
                thumb = ""
                thumb_v = ""
                for suf in ("-thumb.jpg", "-thumb.jpeg", "-thumb.png", "-thumb.webp"):
                    if os.path.exists(os.path.join(root, base + suf)):
                        thumb = base + suf
                        thumb_v = _file_version(os.path.join(root, thumb))
                        break
                ep.update(name=en.get("title") or base, plot=en.get("plot") or "",
                          aired=en.get("aired") or "", rating=en.get("rating") or "",
                          thumb=thumb, thumb_v=thumb_v)
            root_eps.append(ep)
        if root_eps:
            seasons = [s for s in seasons if s.get("episodes")]
            seasons.append({"season": 1, "episodes": root_eps})
    poster_name = _poster_name(root)
    poster_v = _file_version(os.path.join(root, poster_name)) if poster_name else ""
    if episode_detail and poster_name:
        _rel = str(rel or "").replace("\\", "/").strip("/")
        _found, _fp = (_img_accessible_rel(_rel + "/" + poster_name,
                                          _scan_poster_roots(root, rel, meta_dir=meta_dir))
                       if _rel else ("", ""))
        if _found:
            _fallback_v = _file_version(_fp)
            for _s in seasons:
                if not isinstance(_s, dict):
                    continue
                for _e in _s.get("episodes") or []:
                    if not isinstance(_e, dict) or str(_e.get("thumb") or "").strip():
                        continue
                    _e["thumb"] = _found
                    _e["thumb_v"] = _fallback_v
                    _e["_thumb_poster_fallback"] = True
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
    fanart_file = "fanart.jpg" if os.path.exists(os.path.join(root, "fanart.jpg")) else ""
    rec = {
        "id": wid, "path": rel, "title": disp, "year": year,
        "original_title": nfo.get("originaltitle") or "",
        "tmdb": nfo.get("tmdbid") or tmdb, "imdb": nfo.get("imdb_id", ""),
        "rating": nfo.get("rating", ""), "plot": nfo.get("plot") or nfo.get("outline") or "",
        "genres": nfo.get("genres", []), "studios": nfo.get("studios", [])[:4],
        "actors": (local_cast or nfo.get("actors", []))[:20],
        "seasons": seasons, "episodes": eps_total,
        "groups": sorted(groups)[:8], "quality": sorted(quals)[:3],
        "updated": latest,
        "has_poster": bool(poster_name), "poster_name": poster_name,
        "poster_v": poster_v,
        "has_fanart": bool(fanart_file), "fanart": fanart_file,
        "fanart_v": _file_version(os.path.join(root, fanart_file)) if fanart_file else "",
        "last_ep": last_ep,
        "series_id": nfo.get("series_id") or nfo.get("seriesid") or "",
        "series_title": nfo.get("series_title") or nfo.get("seriestitle") or "",
        "season_number": nfo.get("season_number") or nfo.get("seasonnumber") or "",
        "season_label": nfo.get("season_label") or nfo.get("seasonlabel") or "",
    }
    return attach_series_fields(rec)


def _scan_root(root):
    works = []
    if os.path.isdir(root):
        try:
            libraries = sorted(os.listdir(root))
        except OSError:
            return works
        for lib in libraries:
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
                    if MS.is_stat_name(name):
                        continue
                    wp = os.path.join(gp, name)
                    if not os.path.isdir(wp) or os.path.islink(wp):
                        continue
                    rel = os.path.relpath(wp, root)
                    try:
                        w = _scan_work(wp, rel, meta_dir=root)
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


def _file_version(path):
    try:
        st = os.stat(path)
        return "%x-%x" % (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""


def _sig_key(raw):
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (list, tuple)) and len(raw) == 4 and isinstance(raw[2], (list, tuple)):
        raw = [raw[0], raw[1], list(raw[2]), raw[3]]
    try:
        return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _cache_signature(meta_dir):
    """缓存所属元数据版本：内置镜像版本 + 当前 catalog 文件签名（JSON 字符串，落盘后可直接比较）。"""
    try:
        cf = _catalog_file()
        st = os.stat(cf)
        cat = [cf, st.st_mtime_ns, st.st_size]
    except OSError:
        cat = ["", 0, 0]
    return _sig_key([_CACHE_SCHEMA, str(meta_dir), cat,
                     os.environ.get("ANIFIN_BUILTIN_VERSION", "")])


def revalidate(meta_dir=None):
    """布局就绪/重挂载后清 catalog 视图缓存；元数据签名变化时保留旧数据并后台重扫。"""
    with _LOCK:
        _CATALOG["data"] = None
        _CAT_IDX["data"] = None
        with _MERGED_LOCK:
            _MERGED_CACHE.update(key=None, data=None)
        if _CACHE.get("data") is not None:
            target = meta_dir or _CACHE.get("dir") or ""
            if target and _CACHE.get("dir") == target:
                sig = _cache_signature(target)
                if _CACHE.get("sig") != sig:
                    _CACHE.update(sig=sig, stale=True)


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
        if not works:
            raise RuntimeError("library scan returned no works")
        with _LOCK:
            if generation != _GENERATION or _CACHE.get("dir") != meta_dir:
                return
            sig = _cache_signature(meta_dir)
            _CACHE.update(ts=time.time(), data=works, dir=meta_dir, stale=False, sig=sig)
            try:
                with open(_cache_file(meta_dir), "w", encoding="utf-8") as out:
                    json.dump({"ts": _CACHE["ts"], "works": works, "sig": sig},
                              out, ensure_ascii=False)
            except OSError:
                pass
    except Exception as exc:
        print(f"[library] scan failed: {str(exc)[:200]}", flush=True)
    finally:
        with _LOCK:
            _SCAN["on"] = False


def _start_scan(meta_dir, now):
    with _LOCK:
        if not _SCAN["on"]:
            _SCAN.update(on=True, t0=now)
            threading.Thread(target=_worker, args=(meta_dir, _GENERATION), daemon=True).start()


def ensure(meta_dir, force=False):
    """返回 (works, scanning)。缓存过期/为空时后台扫描；元数据签名不匹配时保留旧数据后台刷新。"""
    now = time.time()
    if _CACHE.get("dir") != meta_dir:
        _CACHE.update(ts=0, data=None, dir=meta_dir, stale=False, sig=None)
    if not force and _CACHE["data"] is not None:
        if _CACHE.get("stale") and not _SCAN["on"]:
            _start_scan(meta_dir, now)
            return _CACHE["data"], True
        return _CACHE["data"], _SCAN["on"]
    if not force and _CACHE["data"] is None and not _CACHE.get("stale"):
        try:
            d = json.load(open(_cache_file(meta_dir), encoding="utf-8"))
            if d.get("works"):
                sig_now = _cache_signature(meta_dir)
                sig_ok = bool(d.get("sig")) and _sig_key(d.get("sig")) == sig_now
                _CACHE.update(ts=d.get("ts") or 0, data=d["works"],
                              sig=sig_now, stale=not sig_ok)
                if sig_ok:
                    return _CACHE["data"], False
                _start_scan(meta_dir, now)
                return _CACHE["data"], True
        except Exception:
            pass
    _start_scan(meta_dir, now)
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
                full = (_scan_work(root, w["path"], episode_detail=True, meta_dir=meta_dir)
                        if root else None)
            except Exception:
                full = None
            if full:
                full.update(library=w.get("library", ""), _root=root)
                out = _enrich_work(full)
                if str(wid) in _TITLE_MAP:
                    out["title"] = _TITLE_MAP[str(wid)]
                return _with_episode_poster_fallback(out, meta_dir=meta_dir)
            out = _enrich_work(dict(w))
            if str(wid) in _TITLE_MAP:
                out["title"] = _TITLE_MAP[str(wid)]
            return _with_episode_poster_fallback(out, meta_dir=meta_dir)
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


_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _img_accessible_rel(rel, roots):
    """按 /api/img 同款路径安全规则返回可加载文件的 (basename, realpath)。"""
    rel = str(rel or "").replace("\\", "/")
    if os.path.splitext(rel)[1].lower() not in _IMG_EXTS:
        return "", ""
    for base in roots:
        text = str(base or "").strip()
        if not text:
            continue
        root = os.path.abspath(text)
        fp = os.path.abspath(os.path.join(root, rel))
        if not fp.startswith(root + os.sep):
            continue
        rp, rr = os.path.realpath(fp), os.path.realpath(root)
        if not rp.startswith(rr + os.sep) or not os.path.isfile(rp):
            continue
        return os.path.basename(rel), rp
    return "", ""


def _poster_access_roots(meta_dir=None):
    roots = []
    for base in (meta_dir, ML.DEFAULT_USER_ROOT, ML.META_ROOT, "/data/meta"):
        text = str(base or "").strip()
        if not text:
            continue
        root = os.path.abspath(text)
        if root not in roots:
            roots.append(root)
    return roots


def _scan_poster_roots(root, rel, meta_dir=None):
    """本地扫描回退 poster 时复用 /api/img 的可服务根目录与 realpath 校验。"""
    roots = list(_poster_access_roots(meta_dir))
    if meta_dir is None:
        # 兼容直接调用 _scan_work 的测试/后台扫描：从 root/rel 反推 meta 根；
        # 仍然按 realpath 校验，越出该根的符号链接海报不会被采用。
        base = os.path.abspath(root)
        parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
        for part in reversed(parts):
            if os.path.basename(base) != part:
                base = ""
                break
            base = os.path.dirname(base)
        if base and os.path.dirname(base) != base:
            base = os.path.abspath(base)
            if base not in roots:
                roots.append(base)
    bdir = os.path.abspath(builtin_dir())
    if bdir not in roots:
        roots.append(bdir)
    return roots


def _poster_accessible(work, poster, meta_dir=None):
    rel = str(work.get("path") or "").strip("/")
    if not rel or not poster:
        return "", ""
    found, fp = _img_accessible_rel(rel + "/" + poster, _poster_access_roots(meta_dir))
    if found:
        return found, fp
    return _img_accessible_rel(rel + "/" + poster, [os.path.abspath(builtin_dir())])


def attach_episode_poster_fallback(work, meta_dir=None):
    """分集没有独立剧照时复用作品海报，已有 thumb（如 -thumb.*）优先保留。"""
    if not isinstance(work, dict):
        return work
    poster = str(work.get("poster") or work.get("poster_name") or "").strip()
    if not poster or "/" in poster or "\\" in poster or poster in (".", ".."):
        return work
    found, _fp = _poster_accessible(work, poster, meta_dir=meta_dir)
    if not found:
        return work
    poster = found
    poster_v = str(work.get("poster_v") or "")
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        for e in (s.get("episodes") or s.get("eps") or []):
            if not isinstance(e, dict):
                continue
            if str(e.get("thumb") or "").strip():
                continue
            e["thumb"] = poster
            e["_thumb_poster_fallback"] = True
            if not e.get("thumb_v"):
                e["thumb_v"] = poster_v
    return work


# 兼容 PR #10 引入的旧调用名：现在对所有 library 生效。
attach_movie_episode_poster_fallback = attach_episode_poster_fallback


def _catalog_episode_poster(work, meta_dir=None):
    """找作品海报：只返回 /api/img 实际可加载且通过路径安全规则的文件。"""
    rel = str(work.get("path") or "").strip("/")
    if not rel:
        return "", "", False
    meta_roots = _poster_access_roots(meta_dir)
    bdir = os.path.abspath(builtin_dir())
    candidates = []
    poster = str(work.get("poster") or work.get("poster_name") or "").strip()
    if poster and "/" not in poster and "\\" not in poster and poster not in (".", ".."):
        candidates.append(poster)
    for name in POSTER_NAMES:
        if name not in candidates:
            candidates.append(name)
    for name in candidates:
        found, fp = _img_accessible_rel(rel + "/" + name, meta_roots)
        if found:
            return found, fp, False
        found, fp = _img_accessible_rel(rel + "/" + name, [bdir])
        if found:
            return found, fp, True
    return "", "", False


def _copy_episode_thumbs(work):
    seasons = []
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            seasons.append(s)
            continue
        ns = dict(s)
        for key in ("episodes", "eps"):
            if isinstance(ns.get(key), list):
                ns[key] = [dict(e) if isinstance(e, dict) else e for e in ns[key]]
        seasons.append(ns)
    return seasons


def _with_episode_poster_fallback(work, meta_dir=None):
    """分集无 thumb 时返回带 poster 回退的副本，避免污染共享 catalog。"""
    if not isinstance(work, dict):
        return work
    needs = False
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        for e in (s.get("episodes") or s.get("eps") or []):
            if isinstance(e, dict) and not str(e.get("thumb") or "").strip():
                needs = True
                break
        if needs:
            break
    if not needs:
        return work
    poster, fp, from_builtin = _catalog_episode_poster(work, meta_dir=meta_dir)
    if not poster:
        return work
    out = dict(work)
    out["seasons"] = _copy_episode_thumbs(work)
    out["poster"] = poster
    out["poster_name"] = poster
    out["has_poster"] = True
    if not out.get("poster_v") and fp:
        out["poster_v"] = _file_version(fp)
    out["poster_cache"] = bool(from_builtin)
    return attach_episode_poster_fallback(out, meta_dir=meta_dir)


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


def work_at_path(rel, root_dir=None):
    """Resolve one Jellyfin path while the full library scan is still running."""
    rel = os.path.normpath(str(rel or ""))
    if rel == "." or os.path.isabs(rel) or ".." in rel.split("/"):
        return None
    root = os.path.join(str(root_dir or ML.META_ROOT), rel)
    if not any(os.path.isfile(os.path.join(root, n)) for n in ("tvshow.nfo", "movie.nfo")):
        return None
    by_path, _ = _catalog_index()
    if rel in by_path:
        w = _with_episode_poster_fallback(by_path[rel], meta_dir=root_dir)
    else:
        w = _with_episode_poster_fallback(
            _scan_work(root, rel, meta_dir=root_dir), meta_dir=root_dir)
    return attach_series_fields(w) if isinstance(w, dict) else w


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
    # 目录里若误把发布组连续编号（如 SweetSub - 27）写成 E27，会形成跳号幽灵集；
    # 本季标准集号必须是 1..N 连续序列，遇到跳号后的幽灵条目直接丢弃。
    cat_keep = {}
    for cs in cat_seasons:
        try:
            sn = int(cs.get("season") or 1)
        except (TypeError, ValueError):
            sn = 1
        expect = 1
        keep = set()
        ordered = []
        for ce in cs.get("episodes") or []:
            try:
                ep_no = int(ce.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            ordered.append((ep_no, ce))
        for ep_no, _ce in sorted(ordered, key=lambda x: x[0]):
            if ep_no == expect:
                keep.add(ep_no)
                expect += 1
        cat_keep[sn] = keep
    lmap = {}
    for s in (local_seasons or []):
        for e in (s.get("episodes") or []):
            lmap[(s.get("season"), e.get("ep"))] = e
    out = []
    used = set()
    for cs in cat_seasons:
        try:
            csn = int(cs.get("season") or 1)
        except (TypeError, ValueError):
            csn = 1
        eps = []
        for ce in (cs.get("episodes") or []):
            try:
                ep_no = int(ce.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            if ep_no not in cat_keep.get(csn, set()):
                continue
            key = (cs.get("season"), ce.get("ep"))
            ep = dict(ce)
            le = lmap.get(key)
            if le:
                used.add(key)
                local_fallback = bool(le.get("_thumb_poster_fallback"))
                catalog_has_thumb = bool(str(ep.get("thumb") or "").strip())
                for k, v in le.items():
                    if (local_fallback and catalog_has_thumb
                            and k in ("thumb", "thumb_v", "_thumb_poster_fallback")):
                        continue
                    if v not in (None, "", []):
                        ep[k] = v
                if le.get("file"):
                    ep["file"] = le["file"]
            eps.append(ep)
        merged = dict(cs)
        merged["episodes"] = eps
        out.append(merged)
    if local_seasons:
        cat_max = {}
        for s in out:
            try:
                sn = int(s.get("season") or 1)
            except (TypeError, ValueError):
                sn = 1
            eps = []
            for e in s.get("episodes") or []:
                try:
                    eps.append(int(e.get("ep") or 0))
                except (TypeError, ValueError):
                    pass
            cat_max[sn] = max(eps) if eps else 0
        for s in local_seasons:
            try:
                sn = int(s.get("season") or 1)
            except (TypeError, ValueError):
                sn = 1
            raw_extra = [e for e in (s.get("episodes") or [])
                         if (s.get("season"), e.get("ep")) not in used]
            # 目录已声明本季标准集数时，只保留紧邻标准末集的连续扩展集；
            # 像 SweetSub 连续编号 27 被误当成本季第 27 集这种跳号幽灵集必须丢弃。
            max_ep = cat_max.get(sn, 0)
            extra = []
            for e in sorted(raw_extra, key=lambda x: x.get("ep") or 0):
                try:
                    ep = int(e.get("ep") or 0)
                except (TypeError, ValueError):
                    continue
                if max_ep and ep > 0 and ep == max_ep + 1:
                    extra.append(e)
                    max_ep = ep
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
        for k in ("plot", "rating", "tmdb", "imdb", "genres", "actors", "studios", "year", "quarters",
                  "series_id", "series_title", "season_number", "season_label"):
            if (not out.get(k)) and c.get(k):
                out[k] = c.get(k)
        if c.get("seasons"):
            local_seasons = out.get("seasons")
            if c.get("series_id") and int(c.get("season_number") or 0) > 0:
                # 拆分后的单季作品：只合并目录里声明的季。旧版追番往作品目录里
                # 写过其他季的 strm（例如第一季目录残留 Season 02），不能把它
                # 当成额外季拼回来，否则详情页会混入上一季的分集与文件。
                allowed = {int(s.get("season") or 1) for s in (c.get("seasons") or [])}
                local_seasons = [s for s in (local_seasons or [])
                                 if int(s.get("season") or 1) in allowed]
            out["seasons"] = _merge_episodes(local_seasons, c.get("seasons"))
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


def merged(meta_dir, force=False):
    """本地扫描结果（user meta + /data/meta）+ 内置目录（本地没有的用目录补上）"""
    works, scanning = ensure(meta_dir, force=force)
    try:
        import config as _C
        _ignored = set(str(x) for x in (_C.load().get("ignored_builtin") or []))
    except Exception:
        _ignored = set()
    cat_list = catalog()
    cache_key = (meta_dir, _GENERATION, id(_CACHE.get("data")), _CACHE.get("ts") or 0,
                 _CACHE.get("sig"), bool(_CACHE.get("stale")), bool(_SCAN.get("on")),
                 (_CATALOG.get("key"), id(cat_list)), tuple(sorted(_ignored)))
    while True:
        with _MERGED_LOCK:
            cached = _MERGED_CACHE
            if cached.get("key") == cache_key and cached.get("data") is not None:
                return cached["data"], scanning
            ev = _MERGED_INFLIGHT.get(cache_key)
            if ev is None:
                ev = threading.Event()
                _MERGED_INFLIGHT[cache_key] = ev
                owner = True
                break
        ev.wait()
    try:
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
        out.sort(key=lambda w: (w.get("updated") or 0), reverse=True)
        with _MERGED_LOCK:
            _MERGED_CACHE.update(key=cache_key, data=out)
        return out, scanning
    finally:
        if owner:
            with _MERGED_LOCK:
                _MERGED_INFLIGHT.pop(cache_key, None)
            ev.set()


def catalog_entry(wid, meta_dir=None):
    wid = _DUP_ALIAS.get(str(wid), str(wid))
    for c in catalog():
        if c.get("id") == wid:
            if str(wid) in _TITLE_MAP:
                c = dict(c)
                c["title"] = _TITLE_MAP[str(wid)]
            return _with_episode_poster_fallback(c, meta_dir=meta_dir)
    return None
