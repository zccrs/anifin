#!/usr/bin/env python3
"""用 media-index 分集标题补 catalog 中占位/空白的 ``name``（默认 dry-run）。

背景：catalog 仍有约 5,979 集标题是「第 N 集」这类占位（522 部作品），其中
一批单季作品能经 ``media-index/data/id-map.json``（TMDB id / Bangumi subject）
或标题精确匹配到唯一 AniList 条目，而
``anime/<aid//1000>/<aid>/episodes.json`` 带每集的真实标题（``title``）。

严格口径（任一不满足即跳过该候选，宁缺毋滥）：
1. 只处理 catalog 恰好一个季的作品，且分集数与 media-index 条目 ``episodes`` 相等；
2. 候选来源与 ``backfill_aired_media_index.py`` 一致：
   - 作品 tmdb → id-map ``tmdb`` 相同条目；
   - ``automation/bangumi-state.json`` 的 subject → id-map ``bangumi`` 相同条目；
   - 前两者都没有候选时才按标题规范化全等回退，且 ``season_year`` 严格同年；
   候选的 ``season_year`` 与作品年份相差 ≤ 1；
3. 通过校验的候选必须恰好唯一，否则按无候选/歧义跳过；
4. 只补 catalog 中空白或占位（``第 N 集`` / ``第 N 话`` / ``Episode N`` /
   ``EP N``）的 ``name``；media-index 的 ``title`` 也必须是「非占位」真实标题；
5. 分集 NFO 的 ``<title>`` 仅在缺失或同样为占位时同步写入，已有真实标题不覆盖。

写入（仅 ``--apply``）：
- ``catalog.json.gz`` 的分集 ``name``；
- 对应分集 NFO 的 ``<title>``；
- ``provenance/media_index_episode_titles.json``（按 path/season/episode 去重）。

用法：
  python3 tools/backfill_episode_titles_media_index.py [--root builtin_meta] \
      [--media-index /path/to/media-index/data] [--limit N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import backfill_aired_media_index as aired

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"
PLACEHOLDER_RE = re.compile(
    r"^(?:第\s*(?:\d+|[零〇一二三四五六七八九十百两]+)\s*[集话話]"
    r"|Episode\s*\d+|EP\.?\s*\d+)$", re.I)
TITLE_TAG_RE = re.compile(r"<title\s*/>|<title>(.*?)</title>", re.S)


def is_placeholder_name(text) -> bool:
    """空标题或「第 N 集 / Episode N」这类无信息占位标题。"""
    t = str(text or "").strip()
    return (not t) or bool(PLACEHOLDER_RE.match(t))


def escape_xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def find_episode_nfo(work_dir: Path, sn: int, ep: int) -> Path | None:
    pat = re.compile(r"S%02dE%02d" % (sn, ep), re.I)
    for name in ("Season %02d" % sn, "Season %d" % sn, "Season %02d " % sn):
        d = work_dir / name.strip()
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.nfo")):
            if pat.search(p.name):
                return p
    return None


def apply_title_to_nfo(text: str, name: str) -> str | None:
    """仅当 NFO 的 <title> 缺失/空白/占位时写入；返回新文本，无需改返回 None。"""
    name = (name or "").strip()
    if not name:
        return None
    m = TITLE_TAG_RE.search(text)
    if m:
        if not is_placeholder_name(m.group(1)):
            return None
        new = TITLE_TAG_RE.sub(
            lambda _m: "<title>%s</title>" % escape_xml(name), text, count=1)
    elif "</episodedetails>" in text:
        new = text.replace("</episodedetails>",
                           "  <title>%s</title>\n</episodedetails>" % escape_xml(name), 1)
    else:
        return None
    return new if new != text else None


def _episode_titles(episodes_json) -> dict:
    """episodes.json → {集号: title}；同集号重复的条目丢弃（避免歧义）。"""
    out = {}
    dup = set()
    for me in episodes_json or []:
        if not isinstance(me, dict):
            continue
        try:
            num = float(me.get("number"))
        except (TypeError, ValueError):
            continue
        if not num.is_integer() or num < 1:
            continue
        n = int(num)
        if n in out:
            dup.add(n)
        out[n] = str(me.get("title") or "").strip()
    for n in dup:
        out.pop(n, None)
    return out


def plan(meta_root: Path, media_index: Path) -> dict:
    catalog = aired.load_catalog(meta_root)
    id_map = aired.load_id_map(media_index)
    by_tmdb, by_bgm = aired.build_lookups(id_map)
    work_subjects = aired.load_work_subjects(meta_root)
    title_index = aired.load_title_index(media_index)

    items = []
    skipped_no_candidate = 0
    skipped_invalid = 0
    skipped_ambiguous = 0
    skipped_multi_season = 0
    title_candidate_works = 0
    placeholder_works = 0

    year_cache: dict = {}

    def season_year(aid: int) -> str:
        if aid not in year_cache:
            ix, _ = aired.load_anime_entry(media_index, aid)
            year_cache[aid] = str((ix or {}).get("season_year") or "")
        return year_cache[aid]

    for work in (catalog.get("works") or []):
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            skipped_multi_season += 1
            continue
        season = seasons[0]
        episodes = season.get("episodes") or []
        todo = [ep for ep in episodes
                if is_placeholder_name(ep.get("name"))]
        if not todo:
            continue
        placeholder_works += 1

        aids = set()
        tmdb = work.get("tmdb")
        if tmdb not in (None, ""):
            aids.update(by_tmdb.get(str(tmdb), []))
        subj = work_subjects.get(str(work.get("id")))
        if subj:
            aids.update(by_bgm.get(subj, []))
        title_only = not aids
        if title_only:
            aid_set = title_index.get(aired.match_key(work.get("title")))
            if aid_set:
                aids.update(aid_set)
                title_candidate_works += 1
        if not aids:
            skipped_no_candidate += 1
            continue

        valid = {}
        for aid in sorted(aids):
            if title_only and season_year(aid) != str(work.get("year") or ""):
                continue
            ix, epj = aired.load_anime_entry(media_index, aid)
            if not isinstance(ix, dict) or not epj:
                continue
            if ix.get("episodes") != len(episodes):
                continue
            try:
                sy = int(ix.get("season_year") or 0)
                wy = int(work.get("year") or 0)
            except (TypeError, ValueError):
                continue
            if not sy or not wy or abs(sy - wy) > 1:
                continue
            valid[aid] = _episode_titles(epj)
        if not valid:
            skipped_invalid += 1
            continue
        if len(valid) != 1:
            skipped_ambiguous += 1
            continue

        aid, titles = next(iter(valid.items()))
        fill = []
        for ep in todo:
            try:
                num = int(ep.get("ep"))
            except (TypeError, ValueError):
                continue
            new = titles.get(num)
            if not new or is_placeholder_name(new):
                continue
            fill.append({"ep": num, "old": str(ep.get("name") or ""),
                         "name": new})
        if fill:
            items.append({
                "work_id": work.get("id"),
                "title": work.get("title"),
                "path": work.get("path"),
                "anilist": aid,
                "season": season.get("season", 1),
                "episodes": fill,
            })

    return {
        "items": items,
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "placeholder_works": placeholder_works,
        "title_candidate_works": title_candidate_works,
        "skipped_no_candidate": skipped_no_candidate,
        "skipped_invalid": skipped_invalid,
        "skipped_ambiguous": skipped_ambiguous,
        "skipped_multi_season": skipped_multi_season,
    }


def apply_plan(meta_root: Path, items: list, rows: list | None = None) -> dict:
    catalog = aired.load_catalog(meta_root)
    by_id = {str(w.get("id")): w for w in (catalog.get("works") or [])}
    written = 0
    nfo_written = 0
    for it in items:
        work = by_id.get(str(it.get("work_id")))
        if not work:
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        season = seasons[0]
        ep_map = {}
        for ep in season.get("episodes") or []:
            try:
                ep_map[int(ep.get("ep"))] = ep
            except (TypeError, ValueError):
                continue
        rel = str(it.get("path") or "").strip("/")
        work_dir = meta_root / rel if rel else None
        for fill in it["episodes"]:
            num = int(fill["ep"])
            ep = ep_map.get(num)
            if ep is None or not is_placeholder_name(ep.get("name")):
                continue
            ep["name"] = fill["name"]
            written += 1
            if rows is not None:
                rows.append({
                    "path": it.get("path"),
                    "anilist": it.get("anilist"),
                    "season": it.get("season", season.get("season", 1)),
                    "episode": num,
                    "name": fill["name"],
                })
            if work_dir is not None:
                try:
                    sn = int(season.get("season") or 1)
                except (TypeError, ValueError):
                    sn = 1
                nfo = find_episode_nfo(work_dir, sn, num)
                if nfo is not None and nfo.is_file():
                    try:
                        text = nfo.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    new = apply_title_to_nfo(text, fill["name"])
                    if new is not None:
                        try:
                            nfo.write_text(new, encoding="utf-8")
                            nfo_written += 1
                        except OSError:
                            pass
    if written:
        aired.save_catalog(meta_root, catalog)
    return {"written": written, "nfo_written": nfo_written}


def merge_provenance(path: Path, rows: list) -> int:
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
        existing.append({
            "path": row.get("path"),
            "anilist": row.get("anilist"),
            "season": row.get("season"),
            "episode": row.get("episode"),
            "name": row.get("name"),
            "source": "media-index",
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--media-index", type=Path, default=aired.DEFAULT_MEDIA_INDEX)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    result = plan(args.root, args.media_index)
    items = result["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    rows: list = []
    applied = {"written": 0, "nfo_written": 0}
    if args.apply:
        applied = apply_plan(args.root, items, rows)
    prov_added = merge_provenance(
        args.root / "provenance" / "media_index_episode_titles.json", rows) if rows else 0
    out = {
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "applied": applied["written"],
        "nfo_written": applied["nfo_written"],
        "provenance_added": prov_added,
        "dry_run": not args.apply,
        "placeholder_works": result["placeholder_works"],
        "title_candidate_works": result["title_candidate_works"],
        "skipped_no_candidate": result["skipped_no_candidate"],
        "skipped_invalid": result["skipped_invalid"],
        "skipped_ambiguous": result["skipped_ambiguous"],
        "skipped_multi_season": result["skipped_multi_season"],
    }
    samples = [
        {"work": it["title"], "season": it["season"], "anilist": it["anilist"],
         "ep": fill["ep"], "name": fill["name"], "old": fill["old"]}
        for it in items[:3] for fill in it["episodes"][:3]
    ]
    if args.json:
        out["samples"] = samples
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    print(json.dumps(out, ensure_ascii=False, indent=2))
    for s in samples:
        print(f"  {s['work']} S{s['season']}E{s['ep']}: {s['old']!r} -> {s['name']!r}")


if __name__ == "__main__":
    main()
