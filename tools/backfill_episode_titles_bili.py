#!/usr/bin/env python3
"""用 B 站番剧分集标题（``long_title``）补 catalog 中占位/空白的 ``name``（默认 dry-run）。

背景：catalog 仍有约 5,050 集标题是「第 N 集 / Episode N」这类占位（约 454 部作品）。
已有来源只有 media-index / TMDB / Bangumi；``builtin_meta/bili_matches.json`` 里
（B 站番剧搜索结果缓存，由 ``tools/bili_fill.py`` 写入）其实已经带了每集的
``long_title``，其中「剑网3·沈剑心的365天」「百妖谱·洛阳篇」等作品的占位标题
可从该缓存直接补齐，此前只被用来补剧照、从未用于标题。

口径（宁缺毋滥，任一不满足即跳过该作品）：
1. 只处理 catalog 中恰好一个季的作品，且分集号 1..N 连续；
2. B 站缓存记录 ``bili_matches.json[work_id]`` 必须存在 ``epmap``；
3. 标题必须一致：``norm_title(clean_ver(bili.title)) == norm_title(clean_ver(work.title))``
   （去掉 ``<em>``、去掉「中配版/国语版」等版本后缀后规范化全等）；
4. 集数必须一致：``eps_total == our_total``，且每个待补集号在 ``epmap`` 中存在；
5. ``long_title`` 必须非空、非占位（``第 N 集`` 等）、长度 ≤ 120、不含假名/谚文、
   含汉字（与 Bangumi 标题同一套中文口径）；
6. 只补 catalog 中空白/占位的 ``name``，已有真实标题绝不覆盖；分集 NFO 的
   ``<title>`` 仅在缺失/空白/占位时替换；
7. ``--search N``：从 ``bili_matches.json`` 里没有记录、且有占位标题的 N 部作品
   出发，调用 B 站搜索接口找候选 season（标题规范化全等 + 集数相等才写入缓存，
   只写命中项）。默认不联网，仅用已有缓存。

写入（仅 ``--apply``）：``catalog.json.gz`` 分集 ``name``、分集 NFO ``<title>``、
``provenance/bili_episode_titles.json``（按 path/season/episode 去重）。

用法：
  python3 tools/backfill_episode_titles_bili.py [--root builtin_meta]
      [--cache FILE] [--cookies FILE] [--search N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from backfill_episode_titles_media_index import (  # noqa: E402
    find_episode_nfo, is_placeholder_name, escape_xml, TITLE_TAG_RE,
    is_placeholder_name as _is_placeholder,
)
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
DEFAULT_CACHE = "bili_matches.json"
DEFAULT_COOKIES = "/home/abc/.bili-cookies.txt"
PROVENANCE = "provenance/bili_episode_titles.json"
SOURCE = "bilibili"
MAX_TITLE_LEN = 120
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/125.0 Safari/537.36")
SEARCH_URL = "https://api.bilibili.com/x/web-interface/search/type"

EM_RE = re.compile(r"<[^>]+>")
VER_RE = re.compile(r"[（(]?\s*(中配版|国语版|日语版|普通话版|中文字幕|中配)\s*[）)]?$")
SEASON_RE = re.compile(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期部].*$")
MULTI_SPACE = re.compile(r"\s+")
KANA_RE = re.compile(r"[\u3040-\u30fa\u30fc-\u30ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
CJK_RE = re.compile(r"[\u3400-\u9fff]")
CN_PLACEHOLDER_RE = re.compile(r"^第\s*[零〇一二三四五六七八九十百]+\s*[集话話]$")


def strip_em(text) -> str:
    return EM_RE.sub("", str(text or "")).strip()


def clean_ver(text) -> str:
    return VER_RE.sub("", strip_em(text)).strip()


def norm_title(text) -> str:
    return re.sub(r"[\s\W_]+", "", strip_em(text)).lower()


def collapse(text) -> str:
    return MULTI_SPACE.sub(" ", str(text or "")).strip()


def is_placeholder_title(text) -> bool:
    t = str(text or "").strip()
    if not t:
        return True
    if _is_placeholder(t):
        return True
    return bool(CN_PLACEHOLDER_RE.match(collapse(t)))


def acceptable_title(text) -> bool:
    """B 站分集长标题是否可直接写入（中文、非占位、长度受限）。"""
    t = collapse(strip_em(text))
    if not t or len(t) > MAX_TITLE_LEN:
        return False
    if is_placeholder_title(t):
        return False
    if KANA_RE.search(t) or HANGUL_RE.search(t) or not CJK_RE.search(t):
        return False
    return True


def title_matches(work, rec) -> bool:
    """作品标题与 B 站缓存条目标题是否规范化全等（去版本后缀后）。"""
    a = norm_title(clean_ver(work.get("title")))
    b = norm_title(clean_ver(rec.get("title")))
    return bool(a) and a == b


def single_episodes(work):
    """单季作品的 [(赛季号, 分集号, ep)]；不满足 1..N 连续时返回 None。"""
    seasons = work.get("seasons") or []
    if len(seasons) != 1:
        return None
    season = seasons[0]
    eps = season.get("episodes") or []
    if not eps:
        return None
    out, numbers = [], []
    for ep in eps:
        try:
            n = int(ep.get("ep"))
        except (TypeError, ValueError):
            return None
        numbers.append(n)
        out.append((n, ep))
    numbers.sort()
    if numbers != list(range(1, len(numbers) + 1)):
        return None
    try:
        sn = int(season.get("season") or 1)
    except (TypeError, ValueError):
        sn = 1
    return sn, out


def epmap_lookup(epmap, num):
    if not isinstance(epmap, dict):
        return None
    return epmap.get(str(num)) or epmap.get(num)


def plan_for_work(work, rec):
    """单个作品 + B 站缓存 → 待填 title 列表；不满足口径返回 (None, reason)。"""
    if not isinstance(rec, dict) or not rec.get("epmap"):
        return None, "no_bili_match"
    one = single_episodes(work)
    if one is None:
        return None, "multi_season"
    sn, eps = one
    if not title_matches(work, rec):
        return None, "title_mismatch"
    if int(rec.get("eps_total") or 0) != len(eps):
        return None, "count_mismatch"
    fill = []
    for num, ep in eps:
        if not is_placeholder_title(ep.get("name")):
            continue
        be = epmap_lookup(rec.get("epmap"), num)
        raw = (be or {}).get("long_title") if isinstance(be, dict) else ""
        title = collapse(strip_em(raw))
        if not acceptable_title(title):
            continue
        fill.append({"ep": num, "old": str(ep.get("name") or ""), "name": title})
    if not fill:
        return None, "no_title"
    return {
        "work_id": work.get("id"),
        "title": work.get("title"),
        "path": work.get("path"),
        "season": sn,
        "season_id": rec.get("season_id"),
        "bili_title": rec.get("title"),
        "episodes": fill,
    }, "ok"


def build_plan(catalog, cache):
    items, skipped = [], {}
    for work in catalog.get("works") or []:
        eps_all = [e for s in (work.get("seasons") or [])
                   for e in (s.get("episodes") or [])]
        if not any(is_placeholder_title(e.get("name")) for e in eps_all):
            continue
        rec = cache.get(str(work.get("id") or "")) or {}
        item, reason = plan_for_work(work, rec)
        if item is None:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        items.append(item)
    return {
        "items": items,
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "skipped": skipped,
    }


def apply_title_to_nfo(text: str, name: str):
    name = collapse(name)
    if not acceptable_title(name):
        return None
    m = TITLE_TAG_RE.search(text)
    if m:
        if not is_placeholder_title(m.group(1)):
            return None
        new = TITLE_TAG_RE.sub(
            lambda _m: "<title>%s</title>" % escape_xml(name), text, count=1)
    elif "</episodedetails>" in text:
        new = text.replace("</episodedetails>",
                           "  <title>%s</title>\n</episodedetails>" % escape_xml(name), 1)
    else:
        return None
    return new if new != text else None


def apply_plan(root, catalog, items):
    root = Path(root)
    by_id = {str(w.get("id") or ""): w for w in (catalog.get("works") or [])}
    written = nfo_written = 0
    rows = []
    for it in items:
        work = by_id.get(str(it.get("work_id") or ""))
        if work is None:
            continue
        one = single_episodes(work)
        if one is None:
            continue
        sn, eps = one
        ep_by = {n: ep for n, ep in eps}
        for fill in it["episodes"]:
            num = int(fill["ep"])
            ep = ep_by.get(num)
            if ep is None or not is_placeholder_title(ep.get("name")):
                continue
            new = collapse(fill.get("name"))
            if not acceptable_title(new):
                continue
            ep["name"] = new
            written += 1
            rows.append({
                "path": it.get("path"), "work_id": it.get("work_id"),
                "title": it.get("title"), "season_id": it.get("season_id"),
                "season": sn, "episode": num,
                "old": str(fill.get("old") or ""), "name": new,
                "source": SOURCE,
            })
            nfo = find_episode_nfo(root / str(it.get("path") or ""), sn, num)
            if nfo is not None and nfo.is_file():
                try:
                    text = nfo.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                updated = apply_title_to_nfo(text, new)
                if updated is not None:
                    try:
                        nfo.write_text(updated, encoding="utf-8")
                        nfo_written += 1
                    except OSError:
                        pass
    if written:
        save_catalog(root, catalog)
    return written, nfo_written, rows


def merge_provenance(path, rows):
    path = Path(path)
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    seen = {(r.get("path"), r.get("season"), r.get("episode"))
            for r in existing if isinstance(r, dict)}
    added = 0
    for row in rows:
        key = (row.get("path"), row.get("season"), row.get("episode"))
        if key in seen or not row.get("path"):
            continue
        seen.add(key)
        existing.append(row)
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(path)
    return added


# --------------------------------------------------------------------------- #
# B 站搜索（仅在 --search 时调用；缓存写入仅限命中项）
# --------------------------------------------------------------------------- #
def load_cookie_header(path):
    cookies = []
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.strip().split("\t")
        if len(parts) >= 7:
            cookies.append("%s=%s" % (parts[5], parts[6]))
    return "; ".join(cookies)


def search_bili(keyword, cookie_header, opener=None, timeout=20):
    url = SEARCH_URL + "?" + urllib.parse.urlencode(
        {"search_type": "media_bangumi", "keyword": keyword, "page": 1})
    headers = {"User-Agent": UA, "Referer": "https://search.bilibili.com/"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=headers)
    fetch = opener or urllib.request.urlopen
    with fetch(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if data.get("code") != 0:
        return []
    return (data.get("data") or {}).get("result") or []


def record_from_item(item, work):
    """B 站搜索结果条目 → 缓存记录（标题全等 + 集数相等才返回，否则 None）。"""
    title = clean_ver(item.get("title"))
    if norm_title(title) != norm_title(clean_ver(work.get("title"))):
        return None
    bili_eps = item.get("eps") or []
    our = single_episodes(work)
    if our is None:
        return None
    _sn, eps = our
    if len(bili_eps) != len(eps):
        return None
    epmap = {}
    for idx, e in enumerate(bili_eps, 1):
        if not isinstance(e, dict):
            return None
        epmap[str(idx)] = {
            "id": e.get("id"),
            "cover": e.get("cover"),
            "long_title": strip_em(e.get("long_title") or e.get("index_title") or ""),
        }
    return {
        "season_id": item.get("season_id"),
        "title": title,
        "eps_total": len(bili_eps),
        "our_total": len(eps),
        "cover_cnt": sum(1 for e in bili_eps if e.get("cover")),
        "epmap": epmap,
    }


def search_into_cache(catalog, cache, limit, cookie_header, sleep=time.sleep,
                      delay=1.0, fetch=None):
    """对无缓存记录的占位作品做 B 站搜索，仅把命中项写入 cache。返回命中列表。"""
    if limit <= 0:
        return []
    todo = []
    for work in catalog.get("works") or []:
        wid = str(work.get("id") or "")
        if wid in cache:
            continue
        eps = [e for s in (work.get("seasons") or [])
               for e in (s.get("episodes") or [])]
        ph = sum(1 for e in eps if is_placeholder_title(e.get("name")))
        if not ph or single_episodes(work) is None:
            continue
        todo.append((ph, work))
    todo.sort(key=lambda x: -x[0])
    hits = []
    for _ph, work in todo[:limit]:
        title = str(work.get("title") or "")
        base = SEASON_RE.sub("", title).strip()
        queries = [q for q in (title, base) if q]
        found = None
        for q in queries:
            try:
                items = (fetch or search_bili)(q, cookie_header)
            except Exception:
                items = []
            if delay:
                sleep(delay)
            for it in items:
                rec = record_from_item(it, work)
                if rec:
                    found = rec
                    break
            if found:
                break
        if found:
            cache[str(work.get("id"))] = found
            hits.append({"work_id": work.get("id"), "title": title,
                         "season_id": found.get("season_id"),
                         "episodes": found.get("eps_total")})
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--cache", type=Path, default=None)
    ap.add_argument("--cookies", type=Path, default=Path(DEFAULT_COOKIES))
    ap.add_argument("--search", type=int, default=0)
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    root = args.root
    cache_path = args.cache or (root / DEFAULT_CACHE)
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    catalog = load_catalog(root)

    hits = []
    if args.search > 0:
        cookie = load_cookie_header(args.cookies)
        if not cookie:
            print("未找到 B 站 cookie 文件：%s" % args.cookies)
        else:
            hits = search_into_cache(catalog, cache, args.search, cookie,
                                     delay=args.delay)
            if hits:
                tmp = cache_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
                tmp.replace(cache_path)

    plan = build_plan(catalog, cache)
    items = plan["items"]
    if args.limit:
        items = items[:args.limit]
        plan["items"] = items
        plan["works"] = len(items)
        plan["count"] = sum(len(it["episodes"]) for it in items)
    result = {
        "search_hits": len(hits), "works": plan["works"],
        "count": plan["count"], "skipped": plan["skipped"], "applied": False,
    }
    if args.verbose:
        for it in items:
            result.setdefault("plans", []).append(
                {"title": it["title"], "season": it["season"],
                 "episodes": [(e["ep"], e["old"], e["name"]) for e in it["episodes"]]})
    if args.apply and items:
        written, nfo_written, rows = apply_plan(root, catalog, items)
        added = merge_provenance(root / PROVENANCE, rows)
        result.update({"applied": True, "written": written,
                       "nfo_written": nfo_written, "provenance_added": added})
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print("待补 %d 集 / %d 部；跳过 %s；搜索命中 %d" % (
            plan["count"], plan["works"], plan["skipped"], len(hits)))
        if result.get("applied"):
            print("已写入 catalog %d 集，NFO %d 个，provenance +%d" % (
                result["written"], result["nfo_written"],
                result["provenance_added"]))
        else:
            print("dry-run；加 --apply 才写盘")


if __name__ == "__main__":
    main()
