"""Refresh every episode of a matched Jellyfin Season through the Danmu plugin.

The Jellyfin.Plugin.Danmu refresh endpoint queues both Add and Update events for
a Season. The plugin merges that Update into the pending Add event, so the
Add handler only searches/saves the Season provider id and never refreshes its
episodes. Its Renren lookup also strips season suffixes and can select a short
edition (fewer episodes than Jellyfin).

This module resolves a matching source from the plugin's own search API, writes
the unified DanmuID onto the Season, and lets Jellyfin's ItemUpdated event drive
the plugin's Season Update handler (which downloads every episode).
"""
import json
import re
import threading
import urllib.parse

import config
import jelly


UNIFIED_PROVIDER = "DanmuID"
KNOWN_SITES = {
    "bilibili", "dandan", "danmuapi", "iqiyi", "mgtv", "tencent", "youku", "renren",
}
SEASON_FIELDS = ",".join((
    "Overview", "Genres", "Taglines", "Studios", "People", "ProviderIds",
    "ProductionLocations", "OriginalTitle", "Tags", "DateCreated", "CustomRating",
    "PremiereDate", "Path", "OriginalLanguage", "SpecialEpisodeNumbers",
))
REFRESH_PATH = re.compile(
    r"/(?:api|plugin)/danmu/(?:([0-9a-fA-F-]{32,36})/)?refresh/?", re.I)
GUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")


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


def _title_key(name):
    return re.sub(r"\s+", "", str(name or "")).casefold()


def _year(value):
    try:
        year = int(str(value).strip())
        return year if year > 0 else 0
    except (TypeError, ValueError):
        return 0


def rank_candidates(results, series_name, year=None):
    """Filter plugin search results to title/year matches, preserving order."""
    wanted = _title_key(series_name)
    if not wanted:
        return []
    out = []
    for candidate in results or []:
        if not isinstance(candidate, dict):
            continue
        candidate_id = str(candidate.get("id") or "").strip()
        site = str(candidate.get("site_id") or "").strip().lower()
        if not candidate_id or site not in KNOWN_SITES:
            continue
        if _title_key(clean_candidate_title(candidate.get("name"))) != wanted:
            continue
        candidate_year = _year(candidate.get("year"))
        if year and candidate_year and candidate_year != year:
            continue
        out.append(candidate)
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


def _candidate_episode_count(req, base, token, site, candidate_id):
    site = urllib.parse.quote(str(site), safe="")
    candidate_id = urllib.parse.quote(str(candidate_id), safe="")
    data = _http_get_json(
        req, f"{base}/api/{site}/danmu/{candidate_id}/episodes", token)
    return len(data) if isinstance(data, list) else -1


def _episode_count(episodes):
    kept = [
        ep for ep in episodes or []
        if isinstance(ep, dict)
        and str(ep.get("LocationType") or "").lower() != "virtual"
        and (_year(ep.get("ParentIndexNumber")) > 0)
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


def _update_season_provider(req, base, token, item_id, item, provider_value):
    body = dict(item)
    providers = dict(body.get("ProviderIds") or {})
    providers[UNIFIED_PROVIDER] = provider_value
    body["ProviderIds"] = providers
    code, _ = req(f"{base}/Items/{item_id}", token, method="POST", body=body)
    return 200 <= int(code) < 300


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
    if not candidate:
        return {"ok": False, "error": "no matching source"}
    site = str(candidate.get("site_id") or "").strip().lower()
    candidate_id = str(candidate.get("id") or "").strip()
    provider_value = f"{site}:{candidate_id}"
    if not _update_season_provider(req, base, token, item_id, item, provider_value):
        return {"ok": False, "error": "season metadata update failed"}
    return {
        "ok": True,
        "provider": provider_value,
        "episodes": episode_count,
        "name": clean_candidate_title(candidate.get("name")),
        "site": candidate.get("site") or site,
    }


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


def intercept(handler, host, port):
    """Handle GET /jellyfin/api/danmu/{season}/refresh in the proxy.

    Returns True after writing a response, False to let the normal proxy handle
    the request (non-seasons, missing credentials, or a lookup failure).
    """
    item_id = refresh_item_id(getattr(handler, "path", ""), getattr(handler, "command", "GET"))
    if not item_id:
        return False
    cfg = config.load() or {}
    jf = cfg.get("jellyfin") or {}
    base = str(jf.get("url") or "").strip().rstrip("/") or f"http://{host}:{port}"
    token = str(jf.get("api_key") or "").strip()
    user_id = str(jf.get("user_id") or "").strip()
    if not token:
        return False
    item = _fetch_item(jelly._req, base, token, user_id, item_id, SEASON_FIELDS)
    if not isinstance(item, dict) or item.get("Type") != "Season":
        return False
    if getattr(handler, "command", "GET").upper() != "GET":
        return False

    def work():
        result = {"ok": False, "error": "unhandled"}
        try:
            result = refresh_season(
                item_id, base, token, user_id=user_id, item=item, req=jelly._req)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)[:160]}
        if result.get("ok"):
            print(
                f"[jfproxy] danmu season refresh queued: {item.get('Name')} -> "
                f"{result.get('provider')} ({result.get('episodes')} episodes)",
                flush=True,
            )
            return
        print(
            f"[jfproxy] danmu season refresh fallback: {item.get('Name')}: "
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
        "type": "Season",
        "success": True,
        "message": "已加入弹幕刷新队列",
    })
    return True
