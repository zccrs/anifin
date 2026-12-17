"""Bangumi（api.bgm.tv）：搜索 / 章节列表 / 今日放送"""
import json, os, urllib.request

BASE = "https://api.bgm.tv"
UA = "ChaseAnime/1.0 (https://github.com/lazycat)"


def _proxy_handler():
    proxy = os.environ.get("CHASEANIME_PROXY", "").strip()
    if proxy:
        return urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.ProxyHandler({})


_OPENER = urllib.request.build_opener(_proxy_handler())


def _req(path, data=None, method="GET", timeout=30):
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    rq = urllib.request.Request(BASE + path, data=data, headers=hdr, method=method)
    with _OPENER.open(rq, timeout=timeout) as r:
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
