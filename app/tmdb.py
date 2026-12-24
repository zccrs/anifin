"""TMDB / OMDb 客户端（需要用户填免费 key）"""
import timing
import gzip
import http.client
import json, time, urllib.parse

TMDB = "https://api.themoviedb.org/3"

# 传输层实测（2026-12-25）：urllib 会强制发 ``Connection: close``，经 CloudFront 的
# 分块响应常被中途截断（大一点的 tv detail 3/3 报 IncompleteRead）。改用
# http.client 保持 keep-alive，并带 Accept-Encoding: gzip（本地解压），同一响应稳定 200。
TRANSIENT = (OSError, http.client.HTTPException, EOFError)


def _fetch_json(url, timeout, attempts=2):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if not host:
        raise ValueError("invalid URL")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    headers = {"Accept": "application/json", "User-Agent": "ChaseAnime/1.0",
               "Accept-Encoding": "gzip"}
    last = None
    for attempt in range(max(1, int(attempts))):
        conn = None
        try:
            if parts.scheme == "http":
                conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
            else:
                conn = http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout)
            conn.request("GET", target, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            enc = (resp.getheader("Content-Encoding") or "").lower()
            status = resp.status
            if status != 200:
                raise RuntimeError("TMDB HTTP %s" % status)
            if "gzip" in enc:
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", "replace") or "{}")
        except TRANSIENT as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise RuntimeError("request failed: %s" % type(last).__name__)


def _get(url, timeout=None):
    return _fetch_json(url, timeout or timing.seconds("search_seconds"))


def tmdb_detail(api_key, kind, tid, lang="zh-CN"):
    """kind: tv | movie"""
    if not api_key or not tid:
        return {"ok": False, "error": "未配置 TMDB key 或缺 id"}
    q = urllib.parse.urlencode({"api_key": api_key, "language": lang, "append_to_response": "credits,external_ids"})
    try:
        d = _get(f"{TMDB}/{kind}/{tid}?{q}")
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
    cast = [{"name": c.get("name"), "role": c.get("character"), "img": c.get("profile_path")}
            for c in ((d.get("credits") or {}).get("cast") or [])[:15]]
    return {"ok": True, "title": d.get("name") or d.get("title"),
            "overview": d.get("overview") or "",
            "vote": d.get("vote_average"), "votes": d.get("vote_count"),
            "poster": d.get("poster_path"), "backdrop": d.get("backdrop_path"),
            "status": d.get("status"), "first_air": d.get("first_air_date") or d.get("release_date"),
            "seasons": d.get("number_of_seasons"), "episodes": d.get("number_of_episodes"),
            "genres": [g.get("name") for g in (d.get("genres") or [])],
            "cast": cast,
            "imdb_id": ((d.get("external_ids") or {}).get("imdb_id")) or d.get("imdb_id") or ""}


def omdb_by_imdb(api_key, imdb_id):
    if not api_key or not imdb_id:
        return {"ok": False, "error": "未配置 OMDb key 或缺 imdb id"}
    q = urllib.parse.urlencode({"apikey": api_key, "i": imdb_id})
    try:
        d = _get(f"https://www.omdbapi.com/?{q}")
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
    if d.get("Response") != "True":
        return {"ok": False, "error": d.get("Error") or "OMDb 查询失败"}
    return {"ok": True, "rating": d.get("imdbRating"), "votes": d.get("imdbVotes"),
            "director": d.get("Director"), "actors": d.get("Actors"),
            "runtime": d.get("Runtime"), "plot": d.get("Plot")}
