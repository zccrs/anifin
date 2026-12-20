"""TMDB / OMDb 客户端（需要用户填免费 key）"""
import timing
import json, urllib.parse, urllib.request

TMDB = "https://api.themoviedb.org/3"


def _get(url, timeout=None):
    rq = urllib.request.Request(url, headers={"Accept": "application/json",
                                              "User-Agent": "ChaseAnime/1.0"})
    return json.loads(urllib.request.urlopen(rq, timeout=timeout or timing.seconds("search_seconds")).read() or b"{}")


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
