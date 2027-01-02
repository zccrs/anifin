"""Refresh Jellyfin Danmu items through the plugin's own source resolution.

The Jellyfin.Plugin.Danmu refresh endpoint queues both Add and Update events for
a Season. The plugin merges that Update into the pending Add event, so the
Add handler only searches/saves the Season provider id and never refreshes its
episodes. Its Renren lookup also strips season suffixes and can select a short
edition (fewer episodes than Jellyfin).

This module resolves a matching source from the plugin's own search API, writes
the unified DanmuID onto the Season (or onto a single Episode when it has no
source yet), and lets Jellyfin's ItemUpdated event drive the plugin download.
"""
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import urllib.parse

import config
import danmu_history
import jelly


UNIFIED_PROVIDER = "DanmuID"
KNOWN_SITES = {
    "bilibili", "dandan", "danmuapi", "iqiyi", "mgtv", "tencent", "youku", "renren",
}
PROVIDER_KEYS = {"danmuid"} | {site + "id" for site in KNOWN_SITES}
SEASON_FIELDS = ",".join((
    "Overview", "Genres", "Taglines", "Studios", "People", "ProviderIds",
    "ProductionLocations", "OriginalTitle", "Tags", "DateCreated", "CustomRating",
    "PremiereDate", "Path", "OriginalLanguage", "SpecialEpisodeNumbers",
))
# Full DTO fields needed to POST /Items/{id} without nulling persisted metadata.
UPDATE_FIELDS = ",".join((
    SEASON_FIELDS, "IndexNumber", "ParentIndexNumber", "ProductionYear",
    "SeriesId", "SeasonId", "SeriesName", "SeasonName", "OfficialRating",
    "CommunityRating", "RunTimeTicks", "MediaSources", "MediaStreams",
    "VideoType", "Container", "SortName", "ForcedSortName", "Chapters",
))
REFRESH_PATH = re.compile(
    r"/(?:api|plugin)/danmu/(?:([0-9a-fA-F-]{32,36})/)?refresh/?", re.I)
INFO_PATH = re.compile(
    r"/(?:api|plugin)/danmu/([0-9a-fA-F-]{32,36})/?", re.I)
GUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")
# Jellyfin.Plugin.Danmu's ScraperManager is not safe under concurrent /api/danmu
# requests (parallel searches corrupt its enabled-scraper list and return 500).
# Serialize all background refresh work through this process-wide lock.
_REFRESH_LOCK = threading.Lock()
PLAYBACK_COOLDOWN_SECONDS = 300
PLAYBACK_ITEM_FIELDS = (
    "ProviderIds,IndexNumber,ParentIndexNumber,SeasonId,SeriesId,"
    "SeriesName,ProductionYear,Name,Type,Path")
_PLAYBACK_RECENT = {}
_PLAYBACK_ACTIVE = set()
_PLAYBACK_LOCK = threading.Lock()
_ITEM_META_CACHE = {}
_ITEM_META_LOCK = threading.Lock()


def info_item_id(path, method="GET"):
    """Return the Jellyfin item id for a Danmu info request, else ''."""
    if str(method or "").upper() != "GET":
        return ""
    try:
        parsed = urllib.parse.urlsplit(str(path or ""))
    except ValueError:
        return ""
    route = parsed.path
    if route == "/jellyfin":
        return ""
    if route.startswith("/jellyfin/"):
        route = route[len("/jellyfin"):]
    match = INFO_PATH.fullmatch(route)
    return match.group(1) if match else ""


def rewrite_info_payload(payload, item_id, request_path, headers, cfg=None):
    """Rewrite the plugin's raw XML URL from the upstream JF host to our proxy."""
    if not isinstance(payload, dict) or not str(payload.get("url") or "").strip():
        return payload
    import playback_urls
    origin = playback_urls.origin(headers or {}, cfg if cfg is not None else config.load())
    route = urllib.parse.urlsplit(str(request_path or "")).path
    prefix = "/jellyfin" if route.startswith("/jellyfin") else ""
    out = dict(payload)
    raw_path = f"{prefix}/api/danmu/{item_id}/raw"
    out["url"] = (origin.rstrip("/") + raw_path) if origin else raw_path
    return out


def refresh_item_id(path, method="GET"):
    """Return the Jellyfin item id for a Danmu refresh request, else ''."""
    if str(method or "").upper() != "GET":
        return ""
    try:
        parsed = urllib.parse.urlsplit(str(path or ""))
    except ValueError:
        return ""
    route = parsed.path
    if route == "/jellyfin":
        return ""
    if route.startswith("/jellyfin/"):
        route = route[len("/jellyfin"):]
    match = REFRESH_PATH.fullmatch(route)
    if not match:
        return ""
    if match.group(1):
        return match.group(1)
    values = urllib.parse.parse_qs(parsed.query).get("id") or [""]
    value = values[0]
    return value if GUID_RE.fullmatch(value) else ""


def _has_provider(item):
    providers = item.get("ProviderIds") if isinstance(item, dict) else None
    if not isinstance(providers, dict):
        return False
    for key, value in providers.items():
        if str(key or "").lower() in PROVIDER_KEYS and str(value or "").strip():
            return True
    return False


def clean_candidate_title(name):
    """Strip danmu_api suffixes like ``(2024)【动画】from renren``."""
    text = str(name or "").strip()
    text = re.sub(r"\s*from\s+\S+\s*$", "", text, flags=re.I)
    for _ in range(3):
        before = text
        text = re.sub(r"\s*\(\d{4}\)\s*$", "", text)
        text = re.sub(r"\s*【[^】]*】\s*$", "", text)
        if text == before:
            break
    return text.strip()


_SEASON_SUFFIX = re.compile(
    r"[\s～~·:：・\-]*"
    r"(?:第[一二三四五六七八九十百千0-9]+季|Season\s*\d+)\s*$",
    re.I,
)


_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_number(text):
    if not text or any(ch in text for ch in "百千"):
        return None
    if "十" in text:
        left, right = text.split("十", 1)
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(text)


def _season_number_from_suffix(name):
    match = _SEASON_SUFFIX.search(clean_candidate_title(name) or "")
    if not match:
        return None
    digits = re.findall(r"\d+", match.group(0))
    if digits:
        return int(digits[-1])
    token = re.search(r"第([一二三四五六七八九十百千]+)季", match.group(0))
    if not token:
        return None
    return _cn_number(token.group(1))


def strip_season_suffix(name):
    """Remove a trailing season label such as ``第一季`` or ``Season 2``."""
    return _SEASON_SUFFIX.sub("", clean_candidate_title(name)).strip()


def _allows_stripped_title_retry(series_name, item):
    """Only first/unlabeled seasons may fall back to a season-less source title."""
    number = _season_number_from_suffix(series_name)
    if number is not None:
        return number == 1
    return _year((item or {}).get("IndexNumber")) <= 1


def _title_key(name):
    text = unicodedata.normalize("NFKC", str(name or "")).casefold()
    return re.sub(r"[\W_]+", "", text)


def _season_title_keys(series_name):
    """Exact title key first, then season-suffix-stripped key if different."""
    exact = _title_key(series_name)
    base = _title_key(strip_season_suffix(series_name))
    keys = [exact] if exact else []
    if base and base not in keys:
        keys.append(base)
    return keys


def _year(value):
    try:
        year = int(str(value).strip())
        return year if year > 0 else 0
    except (TypeError, ValueError):
        return 0


def rank_candidates(results, series_name, year=None):
    """Filter plugin search results to title/year matches.

    Exact title matches come first; only if the search results carry no exact
    match do season-suffix-stripped matches (e.g. ``第一季`` removed) qualify.
    Both passes enforce the year constraint.  Candidate order is preserved
    within each pass.
    """
    keys = _season_title_keys(series_name)
    if len(keys) > 1 and not _allows_stripped_title_retry(series_name, None):
        keys = keys[:1]
    if not keys:
        return []
    candidates = [c for c in (results or []) if isinstance(c, dict)]
    out = []
    for wanted in keys:
        for candidate in candidates:
            candidate_id = str(candidate.get("id") or "").strip()
            site = str(candidate.get("site_id") or "").strip().lower()
            if not candidate_id or site not in KNOWN_SITES:
                continue
            if _title_key(clean_candidate_title(candidate.get("name"))) != wanted:
                continue
            candidate_year = _year(candidate.get("year"))
            if year and candidate_year != year:
                continue
            out.append(candidate)
        if out:
            break
    return out


def _http_get_json(req, url, token):
    code, data = req(url, token)
    if not (200 <= int(code) < 300) or not isinstance(data, (dict, list)):
        return None
    return data


def _fetch_item(req, base, token, user_id, item_id, fields=""):
    query = {"Ids": item_id}
    if user_id:
        query["UserId"] = user_id
    if fields:
        query["Fields"] = fields
    data = _http_get_json(req, f"{base}/Items?{urllib.parse.urlencode(query)}", token)
    if not isinstance(data, dict):
        return None
    wanted = str(item_id or "").replace("-", "").lower()
    for item in data.get("Items") or []:
        if str(item.get("Id") or "").replace("-", "").lower() == wanted:
            return item
    return None


def _candidate_episodes(req, base, token, site, candidate_id):
    site = urllib.parse.quote(str(site), safe="")
    candidate_id = urllib.parse.quote(str(candidate_id), safe="")
    data = _http_get_json(
        req, f"{base}/api/{site}/danmu/{candidate_id}/episodes", token)
    return data if isinstance(data, list) else None


def _candidate_episode_count(req, base, token, site, candidate_id):
    episodes = _candidate_episodes(req, base, token, site, candidate_id)
    return len(episodes) if episodes is not None else -1


def _episode_count(episodes):
    # The caller already queries /Shows/{series}/Episodes?seasonId=..., so every
    # non-virtual item belongs to that season.  Jellyfin may omit
    # ParentIndexNumber on some episodes (e.g. after a metadata update), so
    # filtering by it drops valid episodes and breaks source matching.
    kept = [
        ep for ep in episodes or []
        if isinstance(ep, dict)
        and str(ep.get("LocationType") or "").lower() != "virtual"
    ]
    return len(kept)


def _pick_candidate(req, base, token, results, series_name, year, episode_count):
    for candidate in rank_candidates(results, series_name, year):
        size = _year(candidate.get("episode_size"))
        if size == episode_count:
            return candidate
        if _candidate_episode_count(
                req, base, token, candidate.get("site_id"), candidate.get("id")) == episode_count:
            return candidate
    return None


def _fetch_full_item(req, base, token, item_id):
    """Fetch the full item DTO through /Items?Ids= (works with API keys)."""
    try:
        return _fetch_item(
            req, base, token, "", item_id, UPDATE_FIELDS)
    except Exception:  # noqa: BLE001
        return None


def _update_item_provider(req, base, token, item_id, item, provider_value):
    # POST /Items/{id} replaces the item with the submitted DTO.  A sparse
    # /Items?Ids=...&Fields=... payload carries null for unrequested fields and
    # wipes IndexNumber/ParentIndexNumber/Overview in Jellyfin, so fetch the
    # full item first and change only ProviderIds.
    full = _fetch_full_item(req, base, token, item_id)
    if not isinstance(full, dict):
        return False
    body = dict(full)
    providers = dict(body.get("ProviderIds") or {})
    providers[UNIFIED_PROVIDER] = provider_value
    body["ProviderIds"] = providers
    code, _ = req(f"{base}/Items/{item_id}", token, method="POST", body=body)
    return 200 <= int(code) < 300


def _match_season_source(req, base, token, user_id, item_id, item):
    series_id = str(item.get("SeriesId") or "").strip()
    if not series_id:
        return {"ok": False, "error": "missing series"}
    series = _fetch_item(req, base, token, user_id, series_id, "ProductionYear")
    series_name = str(item.get("SeriesName") or (series or {}).get("Name") or "").strip()
    if not series_name:
        return {"ok": False, "error": "missing series name"}
    year = _year(item.get("ProductionYear")) or _year((series or {}).get("ProductionYear"))

    ep_query = {"seasonId": item_id, "Fields": "ProviderIds"}
    if user_id:
        ep_query["userId"] = user_id
    episodes_data = _http_get_json(
        req, f"{base}/Shows/{series_id}/Episodes?{urllib.parse.urlencode(ep_query)}", token)
    episodes = episodes_data.get("Items") if isinstance(episodes_data, dict) else None
    episode_count = _episode_count(episodes)
    if episode_count <= 0:
        return {"ok": False, "error": "no episodes"}

    search = _http_get_json(
        req, f"{base}/api/danmu/search?{urllib.parse.urlencode({'keyword': series_name})}", token)
    candidate = _pick_candidate(req, base, token, search, series_name, year, episode_count)
    if not candidate and _allows_stripped_title_retry(series_name, item):
        base_name = strip_season_suffix(series_name)
        if base_name and base_name != series_name:
            search = _http_get_json(
                req, f"{base}/api/danmu/search?{urllib.parse.urlencode({'keyword': base_name})}",
                token)
            candidate = _pick_candidate(
                req, base, token, search, base_name, year, episode_count)
    if not candidate:
        return {"ok": False, "error": "no matching source"}
    site = str(candidate.get("site_id") or "").strip().lower()
    candidate_id = str(candidate.get("id") or "").strip()
    return {
        "ok": True,
        "candidate": candidate,
        "provider": f"{site}:{candidate_id}",
        "site_id": site,
        "candidate_id": candidate_id,
        "episodes": episode_count,
        "name": clean_candidate_title(candidate.get("name")),
        "site": candidate.get("site") or site,
    }


def refresh_season(item_id, base, token, user_id="", item=None, req=None):
    """Resolve a Season's danmu source and trigger the plugin's Update flow."""
    req = req or jelly._req
    base = str(base or "").rstrip("/")
    if not base or not token:
        return {"ok": False, "error": "missing jellyfin connection"}
    if item is None:
        item = _fetch_item(req, base, token, user_id, item_id, SEASON_FIELDS)
    if not isinstance(item, dict) or item.get("Type") != "Season":
        return {"ok": False, "error": "not a season"}
    match = _match_season_source(req, base, token, user_id, item_id, item)
    if not match.get("ok"):
        return match
    if not _update_item_provider(req, base, token, item_id, item, match["provider"]):
        return {"ok": False, "error": "season metadata update failed"}
    return {
        "ok": True,
        "provider": match["provider"],
        "episodes": match["episodes"],
        "name": match["name"],
        "site": match["site"],
        "site_id": match["site_id"],
        "candidate_id": match["candidate_id"],
    }


def _episode_entry(episodes, index):
    for position, entry in enumerate(episodes or [], 1):
        if not isinstance(entry, dict):
            continue
        number = _year(entry.get("number")) or position
        if number == index:
            return entry
    return None


def _season_id_for_episode(req, base, token, user_id, item):
    """Resolve a Jellyfin Episode's parent Season id, with a seasons lookup fallback."""
    season_id = str((item or {}).get("SeasonId") or "").strip()
    if season_id and GUID_RE.fullmatch(season_id):
        return season_id
    series_id = str((item or {}).get("SeriesId") or "").strip()
    if not series_id:
        return ""
    query = {"userId": user_id} if user_id else {}
    url = f"{base}/Shows/{urllib.parse.quote(series_id, safe='')}/Seasons"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = _http_get_json(req, url, token)
    seasons = data.get("Items") if isinstance(data, dict) else None
    wanted = _year((item or {}).get("ParentIndexNumber"))
    for season in seasons or []:
        if not isinstance(season, dict):
            continue
        sid = str(season.get("Id") or "").strip()
        if not sid:
            continue
        if wanted and _year(season.get("IndexNumber")) == wanted:
            return sid
    if len(seasons or []) == 1:
        return str((seasons[0] or {}).get("Id") or "").strip()
    return ""


def refresh_episode(item_id, base, token, user_id="", item=None, season=None, req=None):
    """Match a single Episode when its Season has no danmu source yet.

    The plugin's ForceSingle handler only downloads an Episode when either the
    Episode or its Season already carries a provider id. On a fresh library a
    single-episode refresh is therefore ignored until the Season is matched; we
    resolve the Season source and write the Episode's own DanmuID so the
    plugin's Episode Update handler downloads just that episode.
    """
    req = req or jelly._req
    base = str(base or "").rstrip("/")
    if not base or not token:
        return {"ok": False, "error": "missing jellyfin connection"}
    if item is None:
        item = _fetch_item(req, base, token, user_id, item_id, SEASON_FIELDS)
    if not isinstance(item, dict) or item.get("Type") != "Episode":
        return {"ok": False, "error": "not an episode"}
    if _has_provider(item):
        return {"ok": False, "forward": True, "error": "episode already matched"}
    season_id = _season_id_for_episode(req, base, token, user_id, item)
    if not season_id:
        return {"ok": False, "error": "missing season"}
    if season is None:
        season = _fetch_item(req, base, token, user_id, season_id, SEASON_FIELDS)
    if not isinstance(season, dict) or season.get("Type") != "Season":
        return {"ok": False, "error": "missing season item"}
    if _has_provider(season):
        return {"ok": False, "forward": True, "error": "season already matched"}
    index = _year(item.get("IndexNumber"))
    if index <= 0:
        return {"ok": False, "error": "missing episode number"}
    match = _match_season_source(req, base, token, user_id, season_id, season)
    if not match.get("ok"):
        return match
    episodes = _candidate_episodes(
        req, base, token, match["site_id"], match["candidate_id"])
    entry = _episode_entry(episodes, index)
    episode_source_id, comment_id = _episode_comment_ids(entry)
    if not episode_source_id or not comment_id:
        return {"ok": False, "error": "missing episode source id"}
    provider_value = f"{match['site_id']}:{_provider_id(match['site_id'], episode_source_id, comment_id)}"
    if not _update_item_provider(req, base, token, item_id, item, provider_value):
        return {"ok": False, "error": "episode metadata update failed"}
    return {
        "ok": True,
        "provider": provider_value,
        "episode": index,
        "episodes": match["episodes"],
        "name": match["name"],
        "site": match["site"],
        "site_id": match["site_id"],
        "candidate_id": match["candidate_id"],
        "comment_id": comment_id,
    }


def _danmu_exists(req, base, token, item_id):
    """Whether Jellyfin.Plugin.Danmu already has an XML file for this item."""
    data = _http_get_json(
        req, f"{base}/api/danmu/{urllib.parse.quote(str(item_id), safe='')}", token)
    return bool(isinstance(data, dict) and str(data.get("url") or "").strip())


def _writable_meta_root():
    import meta_layout
    return meta_layout.writable_meta_root()


def _xml_target_path(item):
    """Map a Jellyfin item path to the writable XML path under upper."""
    path = str((item or {}).get("Path") or "").replace("\\", "/")
    if not path:
        return ""
    rel = ""
    for prefix in ("/media/anif/",):
        if path.startswith(prefix):
            rel = path[len(prefix):]
            break
    if not rel:
        if path.startswith(("动漫/", "电视剧/", "电影/")):
            rel = path
        else:
            return ""
    rel = rel.lstrip("/")
    try:
        import jf_libraries
        if rel.startswith("quarter-library/"):
            rel = jf_libraries.quarter_rel_to_real(rel[len("quarter-library/"):])
        elif rel.startswith("user-library/"):
            rel = jf_libraries.user_virtual_to_real(rel[len("user-library/"):])
        elif rel.startswith(("meta-view/", "builtin_meta/")):
            rel = rel.partition("/")[2]
    except Exception:  # noqa: BLE001
        pass
    root = _writable_meta_root()
    if not root or not rel:
        return ""
    target = os.path.join(str(root), rel.lstrip("/"))
    stem, _ext = os.path.splitext(target)
    return stem + ".xml"


def _write_danmu_xml(item, xml_bytes):
    path = _xml_target_path(item)
    if not path or not xml_bytes:
        return False
    parent = os.path.dirname(path)
    tmp = ""
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".",
                                   dir=parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(xml_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print(f"[jfproxy] danmu xml write failed: {str(exc)[:120]}", flush=True)
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _download_danmu_xml(req, base, token, site, comment_id, error_out=None):
    site = urllib.parse.quote(str(site or ""), safe="")
    comment_id = urllib.parse.quote(str(comment_id or ""), safe="")
    if not site or not comment_id:
        if error_out is not None:
            error_out["error"] = "missing site or comment id"
        return b""
    try:
        code, data = req(
            f"{base}/api/{site}/danmu/{comment_id}/download", token)
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)[:160]
        if error_out is not None:
            error_out["error"] = detail
        print(f"[jfproxy] danmu download failed: {detail[:120]}", flush=True)
        return b""
    if not (200 <= int(code) < 300):
        if error_out is not None:
            error_out["error"] = f"HTTP {code}"
        return b""
    if isinstance(data, str):
        raw = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    else:
        raw = b""
    if not raw.strip():
        if error_out is not None:
            error_out["error"] = "empty danmu xml"
        return b""
    return raw


def _split_provider(item):
    providers = item.get("ProviderIds") if isinstance(item, dict) else None
    if not isinstance(providers, dict):
        return "", ""
    for key, value in providers.items():
        lkey = str(key or "").lower()
        if lkey == UNIFIED_PROVIDER.lower():
            raw = str(value or "").strip()
            if ":" in raw:
                site, _sep, pid = raw.partition(":")
                if site.lower() in KNOWN_SITES and pid.strip():
                    return site.lower(), pid.strip()
        elif lkey.endswith("id") and lkey[:-2] in KNOWN_SITES:
            pid = str(value or "").strip()
            if pid:
                return lkey[:-2], pid
    return "", ""


def _episode_comment_ids(entry):
    """Return (provider_id, download_comment_id) for a candidate episode entry.

    Bilibili exposes the aid as ``id`` and the cid used by the danmu download
    API as ``cid``; other sites use ``commentId`` or ``id``.  Passing the aid to
    /api/bilibili/danmu/{cid}/download fails with HTTP 500 (the exact Frieren
    playback failure), so prefer ``commentId`` and ``cid`` for downloads.
    """
    ep_id = str((entry or {}).get("id") or (entry or {}).get("commentId") or "").strip()
    comment_id = str((entry or {}).get("commentId")
                     or (entry or {}).get("cid") or ep_id).strip()
    return ep_id, comment_id


def _provider_id(site, ep_id, comment_id):
    """DanmuID suffix accepted by /api/{site}/danmu/{id}/download.

    Bilibili's episode ``id`` is the aid while its download API needs the cid;
    other sites keep their episode/comment id.
    """
    if str(site or "").lower() == "bilibili" and comment_id:
        return comment_id
    return ep_id or comment_id


def _episode_comment_info(req, base, token, user_id, item, season):
    """Resolve site/candidate/comment id for one Episode from its Season."""
    index = _year((item or {}).get("IndexNumber"))
    if index <= 0:
        return None
    site, candidate_id = _split_provider(season)
    if not (site and candidate_id):
        season_id = str((season or {}).get("Id") or "").strip()
        if not season_id:
            return None
        match = _match_season_source(req, base, token, user_id, season_id, season)
        if not match.get("ok"):
            return {"ok": False, "error": match.get("error") or "no matching source"}
        site = match["site_id"]
        candidate_id = match["candidate_id"]
    episodes = _candidate_episodes(req, base, token, site, candidate_id)
    if episodes is None:
        return {"ok": False, "error": "missing episode list"}
    entry = _episode_entry(episodes, index)
    if not entry:
        return {"ok": False, "error": "missing episode source id"}
    ep_id, comment_id = _episode_comment_ids(entry)
    if not ep_id or not comment_id:
        return {"ok": False, "error": "missing episode source id"}
    return {
        "ok": True,
        "site_id": site,
        "candidate_id": candidate_id,
        "ep_id": ep_id,
        "comment_id": comment_id,
    }


def _save_episode_xml(item, base, token, req, site, comment_id, error_out=None):
    xml = _download_danmu_xml(
        req, base, token, site, comment_id, error_out=error_out)
    if not xml:
        return False
    return _write_danmu_xml(item, xml)


def _fallback_series_names(item, season):
    """Candidate search keywords for one item, stripping season suffixes."""
    names = []
    original = ""
    for name in ((item or {}).get("SeriesName"), (season or {}).get("SeriesName")):
        clean = clean_candidate_title(name)
        if clean and clean not in names:
            names.append(clean)
        if not original and clean:
            original = clean
    if not original or (strip_season_suffix(original) != original
                        and not _allows_stripped_title_retry(original, None)):
        return names[:3]
    for name in list(names):
        base = re.sub(r"\s*[～~][^～~]*[～~]\s*$", "", strip_season_suffix(name)).strip()
        base = clean_candidate_title(base)
        if base and base not in names:
            names.append(base)
    return names[:3]


def _fallback_episode_danmu(req, base, token, user_id, item, season,
                            failed_site, failed_comment_id, errors):
    """Try other plugin-matched sources for one Episode when its provider fails."""
    series_id = str((item or {}).get("SeriesId") or "").strip()
    season_id = str((item or {}).get("SeasonId") or "").strip()
    index = _year((item or {}).get("IndexNumber"))
    if not series_id or not season_id or index <= 0:
        return None
    ep_query = {"seasonId": season_id, "Fields": "ProviderIds"}
    if user_id:
        ep_query["userId"] = user_id
    episodes_data = _http_get_json(
        req, f"{base}/Shows/{series_id}/Episodes?{urllib.parse.urlencode(ep_query)}",
        token)
    episode_count = _episode_count(
        episodes_data.get("Items") if isinstance(episodes_data, dict) else None)
    year = _year((item or {}).get("ProductionYear")) or _year((season or {}).get("ProductionYear"))
    seen = set()
    tried = 0
    for keyword in _fallback_series_names(item, season):
        search = _http_get_json(
            req, f"{base}/api/danmu/search?{urllib.parse.urlencode({'keyword': keyword})}",
            token)
        ranked = rank_candidates(search, keyword, year)
        # Prefer candidates whose episode count matches the Season, then try the
        # remaining ranked ones (bounded) if the first download fails.
        ranked.sort(key=lambda c: int(_year(c.get("episode_size"))) == episode_count,
                    reverse=True)
        for candidate in ranked:
            site = str(candidate.get("site_id") or "").strip().lower()
            candidate_id = str(candidate.get("id") or "").strip()
            key = (site, candidate_id)
            if site not in KNOWN_SITES or not candidate_id or key in seen:
                continue
            seen.add(key)
            tried += 1
            if tried > 8:
                return None
            episodes = _candidate_episodes(req, base, token, site, candidate_id)
            entry = _episode_entry(episodes, index)
            if not entry:
                continue
            _ep_id, comment_id = _episode_comment_ids(entry)
            if (site, comment_id) == (failed_site, failed_comment_id):
                continue
            err = {}
            if _save_episode_xml(item, base, token, req, site, comment_id,
                                 error_out=err):
                provider = f"{site}:{_provider_id(site, _ep_id, comment_id)}"
                _update_item_provider(req, base, token, str(item.get("Id") or ""),
                                      item, provider)
                return {"ok": True, "saved": True, "site_id": site,
                        "comment_id": comment_id, "provider": provider,
                        "item_id": str(item.get("Id") or ""), "fallback": True,
                        "candidate_id": candidate_id}
            errors.append(f"{site}:{comment_id} "
                          f"{err.get('error') or 'danmu download failed'}")
    return None


def save_episode_danmu(item_id, base, token, user_id="", item=None, season=None,
                       req=None):
    """Download one Episode's XML through the plugin and save it into upper."""
    req = req or jelly._req
    base = str(base or "").rstrip("/")
    item_id = str(item_id or "").strip()
    if not base or not token or not GUID_RE.fullmatch(item_id):
        return {"ok": False, "error": "missing jellyfin connection"}
    if item is None:
        item = _fetch_item(
            req, base, token, user_id, item_id, PLAYBACK_ITEM_FIELDS)
    if not isinstance(item, dict) or item.get("Type") != "Episode":
        return {"ok": False, "error": "not an episode"}
    if season is None:
        season_id = _season_id_for_episode(req, base, token, user_id, item)
        if season_id:
            season = _fetch_item(req, base, token, user_id, season_id, SEASON_FIELDS)
    if not isinstance(season, dict):
        season = {}
    errors = []
    site, provider_id = _split_provider(item)
    if site and provider_id:
        err = {}
        if _save_episode_xml(item, base, token, req, site, provider_id,
                             error_out=err):
            return {"ok": True, "saved": True, "site_id": site,
                    "comment_id": provider_id, "item_id": item_id}
        errors.append(f"{site}:{provider_id} "
                      f"{err.get('error') or 'danmu download failed'}")
        fallback = _fallback_episode_danmu(
            req, base, token, user_id, item, season, site, provider_id, errors)
        if fallback:
            return fallback
    if not isinstance(season, dict) or season.get("Type") != "Season":
        return {"ok": False, "error": "missing season item",
                "details": errors}
    if not _has_provider(season) and not _has_provider(item):
        matched = refresh_episode(
            item_id, base, token, user_id=user_id,
            item=item, season=season, req=req)
        if matched.get("ok"):
            err = {}
            if (matched.get("site_id") and matched.get("comment_id")
                    and _save_episode_xml(
                        item, base, token, req,
                        matched["site_id"], matched["comment_id"],
                        error_out=err)):
                return {"ok": True, "saved": True,
                        "site_id": matched["site_id"],
                        "comment_id": matched["comment_id"],
                        "item_id": item_id}
            errors.append(f"{matched['site_id']}:{matched['comment_id']} "
                          f"{err.get('error') or 'danmu download failed'}")
            return {"ok": False, "error": "danmu download failed",
                    "details": errors}
        if not matched.get("forward"):
            return dict(matched, details=errors)
    info = _episode_comment_info(req, base, token, user_id, item, season)
    if not isinstance(info, dict) or not info.get("ok"):
        return {"ok": False,
                "error": (info or {}).get("error") or "no matching source",
                "details": errors}
    if not _has_provider(item):
        provider_value = f"{info['site_id']}:{_provider_id(info['site_id'], info['ep_id'], info['comment_id'])}"
        _update_item_provider(req, base, token, item_id, item, provider_value)
    err = {}
    if not _save_episode_xml(item, base, token, req,
                             info["site_id"], info["comment_id"], error_out=err):
        errors.append(f"{info['site_id']}:{info['comment_id']} "
                      f"{err.get('error') or 'danmu download failed'}")
        return {"ok": False, "error": "danmu download failed",
                "details": errors}
    return {"ok": True, "saved": True, "site_id": info["site_id"],
            "comment_id": info["comment_id"], "item_id": item_id}


def _trigger_plugin_refresh(req, base, token, item_id):
    """Queue a plugin ForceSingle refresh for one item.

    EnableAutoDownload is off so ItemUpdated no longer drives downloads; calling
    the plugin's refresh endpoint directly queues the item without that gate.
    """
    try:
        code, _ = req(
            f"{base}/api/danmu/{urllib.parse.quote(str(item_id), safe='')}/refresh",
            token)
        return 200 <= int(code) < 300
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] danmu plugin refresh failed: {str(exc)[:120]}", flush=True)
        return False


def _season_episode_ids(req, base, token, user_id, season_id):
    try:
        query = {"ParentId": season_id, "Fields": "ProviderIds"}
        if user_id:
            query["UserId"] = user_id
        data = _http_get_json(
            req, f"{base}/Items?{urllib.parse.urlencode(query)}", token)
        items = data.get("Items") if isinstance(data, dict) else None
        return [str(ep.get("Id")) for ep in items or []
                if isinstance(ep, dict) and ep.get("Id")]
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] danmu season episodes lookup failed: {str(exc)[:120]}", flush=True)
        return []


def _throttled_locked(item_id, now):
    previous = _PLAYBACK_RECENT.get(item_id)
    return previous is not None and now - previous < PLAYBACK_COOLDOWN_SECONDS


def _playback_begin(item_id, now=None):
    """Claim one playback check, rejecting cooldown hits and concurrent checks."""
    now = time.monotonic() if now is None else now
    with _PLAYBACK_LOCK:
        if _throttled_locked(item_id, now):
            return "throttled"
        if item_id in _PLAYBACK_ACTIVE:
            return "busy"
        _PLAYBACK_ACTIVE.add(item_id)
        return ""


def _playback_end(item_id, now=None, *, cooldown=False):
    now = time.monotonic() if now is None else now
    with _PLAYBACK_LOCK:
        _PLAYBACK_ACTIVE.discard(item_id)
        if not cooldown:
            return
        if len(_PLAYBACK_RECENT) > 512:
            for key in [k for k, ts in _PLAYBACK_RECENT.items()
                        if now - ts >= PLAYBACK_COOLDOWN_SECONDS]:
                _PLAYBACK_RECENT.pop(key, None)
        _PLAYBACK_RECENT[item_id] = now


def _has_cached_item_meta(item_id):
    with _ITEM_META_LOCK:
        meta = _ITEM_META_CACHE.get(item_id)
    return bool(meta and (meta.get("series") or meta.get("season") is not None
                          or meta.get("episode") is not None
                          or meta.get("episode_name")))


def _playback_item_meta(item_id, base, token, user_id, req):
    """Best-effort metadata lookup for skip records when the cache is empty."""
    if _has_cached_item_meta(item_id):
        return None
    try:
        item = _fetch_item(
            req, base, token, user_id, item_id, PLAYBACK_ITEM_FIELDS)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(item, dict):
        _cache_item_meta(item_id, item)
        return item
    return None


def _cache_item_meta(item_id, item):
    if not isinstance(item, dict):
        return None
    meta = {
        "series": str(item.get("SeriesName") or ""),
        "season": _year(item.get("ParentIndexNumber")) or None,
        "episode": _year(item.get("IndexNumber")) or None,
        "episode_name": str(item.get("Name") or ""),
    }
    with _ITEM_META_LOCK:
        if len(_ITEM_META_CACHE) > 512:
            _ITEM_META_CACHE.clear()
        _ITEM_META_CACHE[item_id] = meta
    return meta


def _record_playback(item_id, status, *, item=None, result=None, error="",
                     message="", reason=""):
    _cache_item_meta(item_id, item)
    with _ITEM_META_LOCK:
        meta = dict(_ITEM_META_CACHE.get(item_id) or {})
    result = result or {}
    details = result.get("details") or []
    err = "；".join(p for p in (
        str(error or ""),
        str(result.get("error") or ""),
        "；".join(str(d) for d in details),
    ) if p)
    return danmu_history.record(
        status,
        item_id=item_id,
        series=meta.get("series", ""),
        season=meta.get("season"),
        episode=meta.get("episode"),
        episode_name=meta.get("episode_name", ""),
        site_id=result.get("site_id", ""),
        comment_id=result.get("comment_id", ""),
        provider=result.get("provider", ""),
        message=message,
        error=err[:500],
        reason=reason,
    )


def ensure_playback_danmu(item_id, base, token, user_id="", req=None, now=None):
    """Ensure an Episode has danmu when playback starts.

    Skips items that already have a danmu XML, throttles repeated playbacks of
    the same item, resolves the Season source when needed, downloads the XML
    through the plugin and writes it into the writable upper layer. Falls back
    to alternative plugin-matched sources and then the plugin's ForceSingle
    download. Successful/queued attempts occupy the playback cooldown; failures
    retry on the next trigger. In-flight and cooldown hits are ignored without
    writing skip rows so the previous task state stays visible.
    """
    req = req or jelly._req
    base = str(base or "").rstrip("/")
    item_id = str(item_id or "").strip()
    if not base or not token or not GUID_RE.fullmatch(item_id):
        out = {"ok": False, "error": "missing jellyfin connection"}
        _record_playback(item_id, "failed", result=out, message="播放触发失败")
        return out
    try:
        if _danmu_exists(req, base, token, item_id):
            item = _playback_item_meta(item_id, base, token, user_id, req)
            out = {"ok": True, "skipped": True, "reason": "exists"}
            _record_playback(item_id, "skipped", item=item, result=out,
                             reason="exists", message="已有弹幕 XML，跳过下载")
            return out
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] danmu playback check failed: {str(exc)[:120]}", flush=True)
        out = {"ok": False, "error": "danmu check failed"}
        _record_playback(item_id, "failed", result=out,
                         error=str(exc)[:160], message="弹幕状态检查失败")
        return out
    blocked = _playback_begin(item_id, now=now)
    if blocked:
        return {"ok": True, "skipped": True, "reason": blocked}
    cooldown = False
    try:
        with _REFRESH_LOCK:
            try:
                item = _fetch_item(
                    req, base, token, user_id, item_id, PLAYBACK_ITEM_FIELDS)
                if not isinstance(item, dict):
                    out = {"ok": False, "error": "item not found"}
                    _record_playback(item_id, "failed", result=out,
                                     message="未找到剧集元数据")
                    return out
                _cache_item_meta(item_id, item)
                _record_playback(item_id, "triggered", item=item,
                                 message="播放触发弹幕下载检查")
                if item.get("Type") != "Episode":
                    out = {"ok": True, "skipped": True, "reason": "not an episode"}
                    _record_playback(item_id, "skipped", item=item, result=out,
                                     reason="not an episode", message="非剧集，跳过弹幕下载")
                    return out
                saved = save_episode_danmu(
                    item_id, base, token, user_id=user_id, item=item, req=req)
                if saved.get("ok") and saved.get("saved"):
                    _record_playback(item_id, "saved", item=item, result=saved,
                                     message="弹幕下载成功并写入元数据层"
                                     + ("（已自动切换可用源）" if saved.get("fallback") else ""))
                    cooldown = True
                    return saved
                if _trigger_plugin_refresh(req, base, token, item_id):
                    out = {"ok": True, "queued": True, "fallback": True,
                           "item_id": item_id}
                    _record_playback(item_id, "queued", item=item, result=saved,
                                     message="已回退为插件 ForceSingle 排队下载",
                                     reason="plugin refresh")
                    cooldown = True
                    return out
                out = saved if not saved.get("ok") else {
                    "ok": False, "error": "plugin refresh failed"}
                _record_playback(item_id, "failed", item=item, result=out,
                                 message="弹幕下载失败")
                return out
            except Exception as exc:  # noqa: BLE001
                out = {"ok": False, "error": str(exc)[:160]}
                _record_playback(item_id, "failed", result=out,
                                 message="弹幕下载异常")
                return out
    finally:
        _playback_end(item_id, now=now, cooldown=cooldown)


def _send_json(handler, status, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _proxy_info(handler, host, port, item_id):
    """Proxy GET /api/danmu/{id} and rewrite the upstream plugin URL."""
    import http.client
    import jfproxy
    conn = http.client.HTTPConnection(host, port, timeout=15)
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    for key in ("Authorization", "X-Emby-Token"):
        try:
            value = handler.headers.get(key)
        except Exception:
            value = ""
        if value:
            headers[key] = value
    try:
        conn.request(handler.command or "GET", jfproxy.fwd_path(handler.path), headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        ctype = response.getheader("Content-Type") or ""
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass
    payload = None
    if status == 200 and "json" in ctype.lower():
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            payload = None
    if isinstance(payload, dict):
        out = rewrite_info_payload(payload, item_id, handler.path, handler.headers, config.load() or {})
        _send_json(handler, 200, out)
        return True
    handler.send_response(status)
    if ctype:
        handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if (handler.command or "GET").upper() != "HEAD":
        try:
            handler.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
    return True


def intercept(handler, host, port):
    """Handle Danmu info/refresh requests through the proxy.

    Info responses have their upstream Jellyfin URL rewritten to this public
    proxy. Seasons whose source is unknown are matched and saved on the Season.
    Episodes whose Episode/Season carries no source are matched on the Season
    and saved on the Episode itself so only that Episode downloads. Already
    matched items and non-Season/Episode items are forwarded to the plugin.
    """
    method = getattr(handler, "command", "GET")
    info_id = info_item_id(getattr(handler, "path", ""), method)
    if info_id:
        return _proxy_info(handler, host, port, info_id)
    item_id = refresh_item_id(getattr(handler, "path", ""), method)
    if not item_id:
        return False
    cfg = config.load() or {}
    jf = cfg.get("jellyfin") or {}
    base = str(jf.get("url") or "").strip().rstrip("/") or f"http://{host}:{port}"
    token = str(jf.get("api_key") or "").strip()
    user_id = str(jf.get("user_id") or "").strip()
    if not token:
        return False
    if getattr(handler, "command", "GET").upper() != "GET":
        return False
    item = _fetch_item(jelly._req, base, token, user_id, item_id, SEASON_FIELDS)
    if not isinstance(item, dict) or item.get("Type") not in ("Season", "Episode"):
        return False
    item_type = str(item.get("Type"))
    season = None
    if item_type == "Episode":
        if _has_provider(item):
            return False
        season_id = _season_id_for_episode(
            jelly._req, base, token, user_id, item)
        if not season_id:
            return False
        season = _fetch_item(jelly._req, base, token, user_id, season_id, SEASON_FIELDS)
        if not isinstance(season, dict) or season.get("Type") != "Season":
            return False
        if _has_provider(season):
            return False

    def work():
        with _REFRESH_LOCK:
            result = {"ok": False, "error": "unhandled"}
            try:
                if item_type == "Season":
                    result = refresh_season(
                        item_id, base, token, user_id=user_id, item=item, req=jelly._req)
                else:
                    result = refresh_episode(
                        item_id, base, token, user_id=user_id, item=item,
                        season=season, req=jelly._req)
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": str(exc)[:160]}
            if result.get("ok"):
                extra = (f" ({result.get('episodes')} episodes)" if item_type == "Season"
                         else f" (episode {result.get('episode')})")
                print(
                    f"[jfproxy] danmu {item_type.lower()} refresh queued: "
                    f"{item.get('Name')} -> {result.get('provider')}{extra}",
                    flush=True,
                )
                if item_type == "Episode":
                    saved = False
                    if result.get("site_id") and result.get("comment_id"):
                        saved = _save_episode_xml(
                            item, base, token, jelly._req,
                            result["site_id"], result["comment_id"])
                    if not saved:
                        _trigger_plugin_refresh(jelly._req, base, token, item_id)
                else:
                    season_for_save = dict(item or {})
                    providers = dict(season_for_save.get("ProviderIds") or {})
                    providers[UNIFIED_PROVIDER] = result.get("provider") or ""
                    season_for_save["ProviderIds"] = providers
                    for ep_id in _season_episode_ids(
                            jelly._req, base, token, user_id, item_id):
                        ep_item = _fetch_item(
                            jelly._req, base, token, user_id, ep_id,
                            PLAYBACK_ITEM_FIELDS)
                        saved = False
                        if isinstance(ep_item, dict):
                            saved = bool(save_episode_danmu(
                                ep_id, base, token, user_id=user_id,
                                item=ep_item, season=season_for_save,
                                req=jelly._req).get("saved"))
                        if not saved:
                            _trigger_plugin_refresh(jelly._req, base, token, ep_id)
                return
            print(
                f"[jfproxy] danmu {item_type.lower()} refresh fallback: {item.get('Name')}: "
                f"{result.get('error')}",
                flush=True,
            )
            try:
                jelly._req(f"{base}/api/danmu/{item_id}/refresh", token)
            except Exception as exc:  # noqa: BLE001
                print(f"[jfproxy] danmu fallback refresh failed: {str(exc)[:120]}", flush=True)

    threading.Thread(target=work, daemon=True).start()
    _send_json(handler, 200, {
        "id": item_id,
        "type": item_type,
        "success": True,
        "message": "已加入弹幕刷新队列" if item_type == "Season" else "已加入单集弹幕刷新队列",
    })
    return True
