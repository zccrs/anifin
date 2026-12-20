"""Bangumi（api.bgm.tv）：搜索 / 章节列表 / 今日放送"""
import timing
from functools import lru_cache
import json, os, urllib.request

BASE = "https://api.bgm.tv"
UA = "ChaseAnime/1.0 (https://github.com/lazycat)"


def _proxy_handler():
    proxy = os.environ.get("CHASEANIME_PROXY", "").strip()
    if proxy:
        return urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.ProxyHandler({})


_OPENER = urllib.request.build_opener(_proxy_handler())


def _req(path, data=None, method="GET", timeout=None):
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    import config as C
    token = ((C.load().get("bangumi") or {}).get("token") or "").strip()
    if token:
        hdr["Authorization"] = "Bearer " + token
    if data is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    rq = urllib.request.Request(BASE + path, data=data, headers=hdr, method=method)
    with _OPENER.open(rq, timeout=timeout or timing.seconds("network_seconds")) as r:
        return json.loads(r.read())


def search(keyword, limit=10):
    d = _req("/v0/search/subjects", {"keyword": keyword, "filter": {"type": [2]}, "limit": limit}, "POST")
    out = []
    for x in d.get("data") or []:
        r = x.get("rating") or {}
        out.append({"id": x.get("id"), "name": x.get("name_cn") or x.get("name"),
                    "name_origin": x.get("name"), "score": r.get("score"),
                    "votes": r.get("total"), "date": x.get("date"),
                    "image": (x.get("images") or {}).get("small") or ""})
    return out


def subject(bid):
    d = _req(f"/v0/subjects/{bid}")
    r = d.get("rating") or {}
    return {"id": d.get("id"), "name": d.get("name_cn") or d.get("name"),
            "name_origin": d.get("name"), "score": r.get("score"), "votes": r.get("total"),
            "summary": (d.get("summary") or "")[:400],
            "total_episodes": d.get("total_episodes") or d.get("eps"),
            "air_date": d.get("date"), "image": (d.get("images") or {}).get("small") or ""}


def episodes(bid, limit=200):
    d = _req(f"/v0/episodes?subject_id={bid}&type=0&limit={limit}")
    return [{"id": e.get("id"), "sort": e.get("sort"), "name": e.get("name"),
             "airdate": e.get("airdate")} for e in (d.get("data") or [])]


SEASON_MONTHS = {"冬季番": (1, 4), "春季番": (4, 7), "夏季番": (7, 10), "秋季番": (10, 13)}


def season_subjects(year, season):
    """按放送日期范围抓该季度新番（Bangumi 搜索）。返回 dict 列表。"""
    import time as _t
    m0, m1 = SEASON_MONTHS[season]
    start = f"{int(year):04d}-{m0:02d}-01"
    if m1 == 13:
        end = f"{int(year) + 1:04d}-01-01"
    else:
        end = f"{int(year):04d}-{m1:02d}-01"
    out, offset = [], 0
    while True:
        body = {"filter": {"type": [2], "air_date": [f">={start}", f"<{end}"]},
                "limit": 50, "offset": offset}
        d = None
        last = None
        for i in range(4):
            try:
                d = _req(f"/v0/search/subjects?limit=50&offset={offset}", body, "POST")
                break
            except Exception as e:              # noqa: BLE001
                last = e
                _t.sleep(1.5 * (i + 1))
        if d is None:
            raise last if last else RuntimeError("bgm season fetch failed")
        data = d.get("data") or []
        out += data
        total = d.get("total") or 0
        offset += len(data)
        if not data or offset >= total:
            break
    return out


@lru_cache(maxsize=256)
def cast_for_work(title, year="", original_title="", subject_id=None):
    """Resolve an unambiguous anime subject and return voice cast with roles."""
    if not subject_id:
        wanted = {str(x).strip().casefold() for x in (title, original_title) if x}
        matches = {}
        for query in dict.fromkeys(x for x in (original_title, title) if x):
            for item in search(query, limit=20):
                names = {str(item.get(k) or "").strip().casefold() for k in ("name", "name_origin")}
                date = str(item.get("date") or "")
                if wanted.intersection(names) and (not year or date.startswith(str(year))):
                    matches[item["id"]] = item
        if len(matches) != 1:
            return []
        subject_id = next(iter(matches))
    if not str(subject_id).isdigit():
        return []
    characters = _req(f"/v0/subjects/{subject_id}/characters",
                      timeout=timing.seconds("search_seconds"))
    result, seen = [], set()
    for character in characters or []:
        if character.get("type") != 1:
            continue
        for actor in character.get("actors") or []:
            name, role = actor.get("name"), character.get("name")
            if name and (name, role) not in seen:
                seen.add((name, role))
                images = actor.get("images") or {}
                result.append({"name": name, "role": role or "",
                               "image": images.get("small") or images.get("medium") or ""})
    return result
