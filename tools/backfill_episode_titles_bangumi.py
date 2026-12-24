#!/usr/bin/env python3
"""用 Bangumi 分集名称补 catalog 中占位/空白的 ``name``（默认 dry-run）。

背景：catalog 仍有约 5,300 集标题是「第 N 集 / 第 N 话 / Episode N」这类占位
（约 466 部作品）。此前的标题来源只有 media-index（``backfill_episode_titles_media_index.py``）
与 TMDB（``backfill_episode_titles_tmdb.py``），而 Bangumi 分集接口本身带
``name`` / ``name_cn``，对已绑定 subject 的作品（``automation/bangumi-state.json``）
还有相当多真实分集名没有走过。

口径（与 ``backfill_bangumi_episodes.py`` 的简介/播出日期同一套对齐守卫）：
1. 只处理 ``automation/bangumi-state.json`` 里该作品绑定**唯一** subject 的作品；
   分集 ``name`` 只补空白/占位（``第 N 集`` / ``第 N 话`` / ``Episode N`` /
   ``EP N`` / ``第<中文数字>集``），已有真实标题绝不覆盖；
2. 结构校验：作品全部季的分集号必须唯一且都落在 Bangumi 分集号内；catalog
   分集号是 Bangumi 的严格子集时（长番只收录前若干集）还要求已有播出日期与
   Bangumi 逐集完全一致（至少 1 条可比对且零冲突）才放行，否则整部跳过，
   避免季号/集号错位把标题写到别的集上；
3. 标题取 ``name_cn`` 优先、其次 ``name``；必须为非占位且中文（含汉字、无假名
   ``・`` U+30FB 不算假名、无谚文），长度 ≤ ``MAX_TITLE_LEN``（120），
   空白折叠为单空格；
4. 默认 dry-run；``--apply`` 写 ``catalog.json.gz`` 的 ``name``、分集 NFO 的
   ``<title>``（仅在缺失/空白/占位时替换）与 ``provenance/bangumi_episode_titles.json``
   （按 path/season/episode 去重）。

用法：
  python3 tools/backfill_episode_titles_bangumi.py [--root builtin_meta]
      [--apply] [--limit N] [--workers 4] [--delay 0.55] [--cache-dir DIR]
      [--refresh] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from backfill_bangumi_episodes import (  # noqa: E402
    fetch_episodes, polite_get_json, read_cached, write_cached, work_season_numbers,
    subset_align_ok,
)
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_episode_titles_media_index import (  # noqa: E402
    find_episode_nfo, is_placeholder_name,
)

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/bangumi_episode_titles.json"
SOURCE = "bangumi"
MAX_TITLE_LEN = 120

KANA = re.compile(r"[\u3040-\u30fa\u30fc-\u30ff]")
HANGUL = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
CN_PLACEHOLDER = re.compile(r"^第\s*[零〇一二三四五六七八九十百]+\s*[集话話]$")
TITLE_TAG_RE = re.compile(r"<title\s*/>|<title>(.*?)</title>", re.S)
MULTI_SPACE = re.compile(r"\s+")


def collapse(text) -> str:
    """空白折叠为单空格并去首尾空白（Bangumi 分集名常带换行/全角空格）。"""
    return MULTI_SPACE.sub(" ", str(text or "")).strip()


def is_placeholder_title(text) -> bool:
    """空标题或占位标题：``第 N 集``/``第 N 话``/``Episode N``/``EP N``/``第<中文数字>集``。"""
    t = str(text or "").strip()
    if not t:
        return True
    if is_placeholder_name(t):
        return True
    return bool(CN_PLACEHOLDER.match(collapse(t)))


def acceptable_title(text) -> bool:
    """Bangumi 分集名可直接写入的中文标题判定。"""
    t = collapse(text)
    if not t or len(t) > MAX_TITLE_LEN:
        return False
    if is_placeholder_title(t):
        return False
    if KANA.search(t) or HANGUL.search(t) or not CJK.search(t):
        return False
    return True


def pick_title(name_cn, name) -> str:
    """name_cn 优先、其次 name；返回通过 acceptable_title 的标题或空串。"""
    for raw in (name_cn, name):
        t = collapse(raw)
        if acceptable_title(t):
            return t
    return ""


def episode_title_map(raws):
    """Bangumi 分集响应 → ({集号: {"title", "air"}}, conflict)。重复/非法集号记 conflict。"""
    out, conflict = {}, False
    for raw in raws or []:
        if not isinstance(raw, dict):
            continue
        num = raw.get("ep") if raw.get("ep") is not None else raw.get("sort")
        try:
            n = int(num)
        except (TypeError, ValueError):
            continue
        if n < 1 or n > 9999 or n in out:
            conflict = True
            continue
        out[n] = {
            "title": pick_title(raw.get("name_cn"), raw.get("name")),
            "air": str(raw.get("airdate") or "").strip()[:10],
        }
    return out, conflict


def load_state(root) -> dict:
    path = Path(root) / "automation" / "bangumi-state.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def subject_by_work(state) -> tuple[dict, set]:
    """work_id → subject；同一作品绑定多个 subject 的视为歧义（不参与）。"""
    mapping, ambiguous = {}, set()
    for sid, info in (state.get("subjects") or {}).items():
        wid = str((info or {}).get("work_id") or "")
        if not wid:
            continue
        if wid in mapping and mapping[wid] != str(sid):
            ambiguous.add(wid)
            continue
        mapping[wid] = str(sid)
    for wid in ambiguous:
        mapping.pop(wid, None)
    return mapping, ambiguous


def collect_candidates(catalog, state):
    """只读：返回 (candidates, stats)。candidates 为占位/空标题分集。"""
    mapping, ambiguous = subject_by_work(state)
    out, invalid, ambiguous_hits = [], 0, 0
    for work in catalog.get("works") or []:
        wid = str(work.get("id") or "")
        if wid in ambiguous:
            ambiguous_hits += 1
            continue
        subject = mapping.get(wid)
        if not subject:
            continue
        seasons = work_season_numbers(work)
        if not seasons:
            invalid += 1
            continue
        for sn, eps in seasons:
            for _sn, ep_no, ep in eps:
                if is_placeholder_title(ep.get("name")):
                    out.append({
                        "work_id": wid, "title": work.get("title") or "",
                        "path": work.get("path") or "", "season": sn,
                        "episode": ep_no, "field": "name", "subject": subject,
                    })
    return out, {"align": invalid, "ambiguous_subject": ambiguous_hits}


def build_plan(catalog, state, fetch_subject, sleep=time.sleep, delay=0.55, workers=4,
               cache_dir=None):
    """抓 Bangumi 分集并按对齐守卫产出标题候选（不含写入）。"""
    pending, skipped = collect_candidates(catalog, state)
    subjects = sorted({c["subject"] for c in pending})
    episodes = {}
    todo = []
    for sid in subjects:
        cached = read_cached(cache_dir, sid) if cache_dir else None
        if cached is None:
            todo.append(sid)
        else:
            episodes[sid] = episode_title_map(cached)

    def one(sid):
        try:
            raws = fetch_subject(sid)
            write_cached(cache_dir, sid, raws)
            return sid, episode_title_map(raws)
        except (RuntimeError, ValueError):
            return sid, ({}, True)

    workers = max(1, int(workers or 1))
    if workers == 1 or len(todo) <= 1:
        for sid in todo:
            key, val = one(sid)
            episodes[key] = val
            if delay:
                sleep(delay)
    else:
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for key, val in ex.map(one, todo):
                episodes[key] = val

    by_id = {str(w.get("id") or ""): w for w in catalog.get("works") or []}
    plan = []
    skipped = dict(skipped)
    skipped.setdefault("no_source", 0)
    cache = {}
    for cand in pending:
        wid = cand["work_id"]
        key = (wid, cand["subject"])
        if key not in cache:
            seasons = work_season_numbers(by_id.get(wid) or {}) or []
            numbers = [n for _sn, eps in seasons for _s, n, _e in eps]
            bgm, conflict = episodes.get(cand["subject"], ({}, True))
            cache[key] = (seasons, numbers, bgm, conflict)
        seasons, numbers, bgm, conflict = cache[key]
        if conflict or not numbers or not set(numbers) <= set(bgm):
            skipped["align"] += 1
            continue
        if set(numbers) != set(bgm) and not subset_align_ok(seasons, bgm):
            skipped["align"] += 1
            continue
        title = (bgm.get(cand["episode"]) or {}).get("title") or ""
        if not acceptable_title(title):
            skipped["no_source"] += 1
            continue
        plan.append(dict(cand, value=title, source=SOURCE))
    return plan, skipped


def apply_title_to_nfo(text: str, name: str) -> str | None:
    """仅当 NFO 的 <title> 缺失/空白/占位时写入；返回新文本，无需改返回 None。"""
    name = collapse(name)
    if not acceptable_title(name):
        return None
    m = TITLE_TAG_RE.search(text)
    if m:
        if not is_placeholder_title(m.group(1)):
            return None
        new = TITLE_TAG_RE.sub(
            lambda _m: "<title>%s</title>" % name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
            text, count=1)
    elif "</episodedetails>" in text:
        safe = name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        new = text.replace("</episodedetails>",
                           "  <title>%s</title>\n</episodedetails>" % safe, 1)
    else:
        return None
    return new if new != text else None


def apply_plan(root, catalog, plan):
    """写 catalog.name / 分集 NFO <title>；返回 (written, nfo_written, rows)。"""
    root = Path(root)
    by_path = {str(w.get("path") or "").strip("/"): w for w in catalog.get("works") or []}
    written, nfo_written, rows = 0, 0, []
    for item in plan:
        work = by_path.get(str(item.get("path") or "").strip("/"))
        if work is None:
            continue
        ep = None
        for season in work.get("seasons") or []:
            try:
                if int(season.get("season") or 1) != int(item["season"]):
                    continue
            except (TypeError, ValueError):
                continue
            for cand in season.get("episodes") or []:
                try:
                    if int(cand.get("ep")) == int(item["episode"]):
                        ep = cand
                        break
                except (TypeError, ValueError):
                    continue
            if ep is not None:
                break
        if ep is None or not is_placeholder_title(ep.get("name")):
            continue
        new = collapse(item.get("value"))
        if not acceptable_title(new):
            continue
        old = str(ep.get("name") or "")
        ep["name"] = new
        written += 1
        rows.append({
            "path": item.get("path"), "work_id": item.get("work_id"),
            "title": item.get("title"), "subject": int(item["subject"]),
            "season": item["season"], "episode": item["episode"],
            "old": old, "name": new, "source": SOURCE,
        })
        nfo = find_episode_nfo(root / str(item.get("path") or ""), int(item["season"]),
                               int(item["episode"]))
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


def merge_provenance(path, rows) -> int:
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
    for row in rows or []:
        key = (row.get("path"), row.get("season"), row.get("episode"))
        if key in seen or not row.get("path"):
            continue
        seen.add(key)
        existing.append({
            "path": row.get("path"), "work_id": row.get("work_id"),
            "title": row.get("title"), "subject": row.get("subject"),
            "season": row.get("season"), "episode": row.get("episode"),
            "old": row.get("old"), "name": row.get("name"), "source": SOURCE,
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--delay", type=float, default=0.55)
    ap.add_argument("--cache-dir", default="")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    catalog = load_catalog(root)
    state = load_state(root)
    cache_dir = None if args.refresh else (args.cache_dir or str(root / ".bgm-cache" / "episodes"))
    plan, skipped = build_plan(
        catalog, state,
        lambda sid: fetch_episodes(sid, get_json=lambda url: polite_get_json(url, args.delay),
                                   delay=0),
        workers=args.workers, cache_dir=cache_dir)
    if args.limit and args.limit > 0:
        plan = plan[:args.limit]
    summary = {"candidates": len(plan), "works": len({c["work_id"] for c in plan}),
               "skipped": skipped, "dry_run": not args.apply}
    if args.apply:
        written, nfo_written, rows = apply_plan(root, catalog, plan)
        added = merge_provenance(root / PROVENANCE, rows)
        summary.update({"applied": written, "nfo_written": nfo_written,
                        "provenance_added": added})
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print("候选 %d 集 / %d 部；跳过 对齐 %d / 无来源 %d / 歧义 subject %d；%s" % (
        summary["candidates"], summary["works"], skipped.get("align", 0),
        skipped.get("no_source", 0), skipped.get("ambiguous_subject", 0),
        ("已写 catalog %d 条、NFO %d 个、provenance +%d" % (
            summary["applied"], summary["nfo_written"], summary["provenance_added"]))
        if args.apply else "dry-run 未写入"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
