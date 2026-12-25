#!/usr/bin/env python3
"""用 media-index 分集播出日期补 catalog 里缺失的 ``aired``（默认 dry-run）。

背景：catalog 已有 4,048 集缺 ``aired``（362 部作品），其中一批作品有 TMDB id
或 Bangumi subject，能经 ``media-index/data/id-map.json`` 对应到唯一 AniList 条目，
而 ``anime/<aid//1000>/<aid>/episodes.json`` 带每集的 ``air_date``（TMDB 分集数据）。

严格口径（任一不满足即跳过该候选，宁缺毋滥）：
1. 只补 catalog 中 ``aired`` 为空的分集，不覆盖已有日期；
2. 只处理 catalog 恰好一个季的作品；作品集数 = 该季分集数；
3. 候选 AniList 条目来源：
   - ``id-map.json`` 中 ``tmdb == work["tmdb"]`` 的条目；
   - ``automation/bangumi-state.json`` 的 subject → ``id-map.json`` 中 ``bangumi == subject``；
   - 前两类都没有候选时，用作品标题规范化（NFKC + 小写 + 去标点空白）
     全等匹配 AniList 条目任一标题/别名（``anilist.title`` 各语言 +
     ``bangumi.name`` / ``name_cn`` / ``search_names``），键长须 >= 2；
     标题来源额外要求候选 ``season_year`` 与作品年份**严格同年**；
     命中多个条目时只保留通过后续全部校验的条目，仍不唯一即按歧义跳过；
4. 候选须同时满足：
   - ``index.json`` 存在且 ``episodes`` 等于该季分集数；
   - ``season_year`` 与作品年份相差不超过 1 年；
   - ``episodes.json`` 覆盖 1..N 全部集号且 ``air_date`` 为合法 ``YYYY-MM-DD``；
   - 至少一集的 ``air_date`` 年份等于作品年份（防止整季串到别的季）；
5. 通过全部条件的候选必须恰好唯一，否则按「无候选 / 歧义」跳过。

只写 ``catalog.json.gz`` 的 ``aired`` 字段；分集 NFO 的 ``<aired>`` 由
``tools/sync_episode_nfo_plots.py --apply`` 从 catalog 同步。

用法：
  python3 tools/backfill_aired_media_index.py [--root builtin_meta] \
      [--media-index /path/to/media-index/data] [--limit N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def save_catalog(meta_root: Path, catalog: dict) -> None:
    raw = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (meta_root / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))


def load_id_map(media_index: Path) -> dict:
    p = media_index / "id-map.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_PUNCT = re.compile(
    r"[\s\u3000·・:：\-—–_~!！?？,，.。'\"“”‘’()（）\[\]【】<>《》/\\|+&@#*]+")


def match_key(text) -> str:
    """标题/别名规范化：NFKC + 小写，去掉空白与标点（保留季号/续作数字）。"""
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _PUNCT.sub("", t)


def _str_list(values):
    out = []
    for v in values:
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    return out


def load_title_index(media_index: Path) -> dict:
    """AniList 条目标题/别名（规范化）→ set(anilist id)。"""
    base = Path(media_index) / "anime"
    index: dict = defaultdict(set)
    if not base.is_dir():
        return index
    for path in sorted(base.glob("*/*/index.json")):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        al = d.get("anilist") if isinstance(d.get("anilist"), dict) else {}
        ids = d.get("ids") if isinstance(d.get("ids"), dict) else {}
        aid = ids.get("anilist") or al.get("id")
        if not aid or not str(aid).isdigit():
            continue
        title = al.get("title") if isinstance(al.get("title"), dict) else {}
        bgm = d.get("bangumi") if isinstance(d.get("bangumi"), dict) else {}
        names = _str_list(
            list(title.values())
            + [bgm.get("name"), bgm.get("name_cn")]
            + list(bgm.get("search_names") or []))
        for name in names:
            k = match_key(name)
            if len(k) >= 2:
                index[k].add(int(aid))
    return index


def build_lookups(id_map: dict) -> tuple[dict, dict]:
    by_tmdb: dict = defaultdict(list)
    by_bgm: dict = defaultdict(list)
    for aid, rec in (id_map or {}).items():
        if not str(aid).isdigit() or not isinstance(rec, dict):
            continue
        try:
            n = int(aid)
        except (TypeError, ValueError):
            continue
        tmdb = rec.get("tmdb")
        if tmdb not in (None, ""):
            by_tmdb[str(tmdb)].append(n)
        bgm = rec.get("bangumi")
        if bgm not in (None, ""):
            by_bgm[str(bgm)].append(n)
    return by_tmdb, by_bgm


def load_work_subjects(meta_root: Path) -> dict:
    """work_id -> Bangumi subject id（bangumi-state.json 的 curated 映射）。"""
    p = meta_root / "automation" / "bangumi-state.json"
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for subj, rec in ((data or {}).get("subjects") or {}).items():
        if isinstance(rec, dict) and rec.get("work_id"):
            out[str(rec["work_id"])] = str(subj)
    return out


def load_anime_entry(media_index: Path, aid: int):
    """返回 (index_json, episodes_json)；数据缺失时对应项为 None。"""
    base = media_index / "anime" / str(int(aid) // 1000) / str(int(aid))
    ix_p = base / "index.json"
    ep_p = base / "episodes.json"
    if not ix_p.is_file():
        return None, None
    try:
        ix = json.loads(ix_p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    eps = None
    if ep_p.is_file():
        try:
            eps = json.loads(ep_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            eps = None
    return ix, eps


def episode_dates(episodes_json) -> dict:
    """episodes.json → {ep_no: 'YYYY-MM-DD'}；只收录合法日期。"""
    out = {}
    for item in episodes_json or []:
        if not isinstance(item, dict):
            continue
        try:
            num = int(float(item.get("number")))
        except (TypeError, ValueError):
            continue
        date = str(item.get("air_date") or "").strip()[:10]
        if DATE_RE.match(date):
            out[num] = date
    return out


def valid_candidate(media_index: Path, aid: int, work_year: str, count: int) -> dict | None:
    """候选 AniList 条目通过全部严格校验时返回 {ep: date}，否则 None。"""
    if not str(work_year or "").isdigit() or count <= 0:
        return None
    ix, eps = load_anime_entry(media_index, aid)
    if not isinstance(ix, dict):
        return None
    if ix.get("episodes") != count:
        return None
    try:
        sy = int(ix.get("season_year") or 0)
    except (TypeError, ValueError):
        sy = 0
    if not sy or abs(sy - int(work_year)) > 1:
        return None
    dates = episode_dates(eps)
    if set(dates) != set(range(1, count + 1)):
        return None
    if str(work_year) not in {d[:4] for d in dates.values()}:
        return None
    # 2026-12-25 第六十八轮加严：候选条目可能把**别的季**的日期拼进本季
    # （实测 药屋少女的呢喃 第二季：1-12 集是 2025 年、13-24 集是 2024 年第一季的日期；
    #   世界尽头的圣骑士 铁锈之山的君王 第 12 集是 2022 年第一季第 1 集的日期）。
    # 两条守卫：① 全部日期年份都落在作品年份 ±1 年内；② 日期随集号非降序
    # （同一天放出多集合法，但「后一集反而更早」必是串季）。
    wy = int(work_year)
    if any(abs(int(d[:4]) - wy) > 1 for d in dates.values()):
        return None
    seq = [dates[n] for n in range(1, count + 1)]
    if any(seq[i] > seq[i + 1] for i in range(len(seq) - 1)):
        return None
    return dates


def plan(meta_root: Path, media_index: Path) -> dict:
    catalog = load_catalog(meta_root)
    id_map = load_id_map(media_index)
    by_tmdb, by_bgm = build_lookups(id_map)
    work_subjects = load_work_subjects(meta_root)
    title_index = load_title_index(media_index)
    year_cache: dict = {}

    items = []
    skipped_no_candidate = 0
    skipped_ambiguous = 0
    skipped_invalid = 0
    skipped_multi_season = 0
    works_candidate = 0
    title_candidate_works = 0

    def exact_season_year(aid: int, year: str) -> bool:
        if aid not in year_cache:
            ix, _ = load_anime_entry(media_index, aid)
            year_cache[aid] = str((ix or {}).get("season_year") or "")
        return year_cache[aid] == str(year)

    for work in (catalog.get("works") or []):
        seasons = work.get("seasons") or []
        if not any(not str(ep.get("aired") or "").strip()
                   for s in seasons for ep in (s.get("episodes") or [])):
            continue
        if len(seasons) != 1:
            skipped_multi_season += 1
            continue
        season = seasons[0]
        episodes = season.get("episodes") or []
        missing = [ep for ep in episodes if not str(ep.get("aired") or "").strip()]
        if not missing:
            continue
        aids = set()
        tmdb = work.get("tmdb")
        if tmdb not in (None, ""):
            aids.update(by_tmdb.get(str(tmdb), []))
        subj = work_subjects.get(str(work.get("id")))
        if subj:
            aids.update(by_bgm.get(subj, []))
        title_only = not aids
        if title_only:
            aids.update(title_index.get(match_key(work.get("title")), set()))
            if aids:
                title_candidate_works += 1
        if not aids:
            skipped_no_candidate += 1
            continue
        works_candidate += 1
        valid = {}
        for aid in sorted(aids):
            if title_only and not exact_season_year(aid, work.get("year")):
                continue
            dates = valid_candidate(media_index, aid, str(work.get("year") or ""), len(episodes))
            if dates:
                valid[aid] = dates
        if not valid:
            skipped_invalid += 1
            continue
        if len(valid) != 1:
            skipped_ambiguous += 1
            continue
        aid, dates = next(iter(valid.items()))
        fill = []
        for ep in missing:
            try:
                num = int(ep.get("ep"))
            except (TypeError, ValueError):
                continue
            if num in dates:
                fill.append({"work_id": work.get("id"), "title": work.get("title"),
                             "season": season.get("season"), "ep": num,
                             "aired": dates[num], "anilist": aid})
        if fill:
            items.append({"work_id": work.get("id"), "title": work.get("title"),
                          "path": work.get("path"),
                          "year": work.get("year"), "anilist": aid, "episodes": fill})

    return {
        "items": items,
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "skipped_no_candidate": skipped_no_candidate,
        "skipped_invalid": skipped_invalid,
        "skipped_ambiguous": skipped_ambiguous,
        "skipped_multi_season": skipped_multi_season,
        "works_with_candidate": works_candidate,
        "title_candidate_works": title_candidate_works,
    }


def apply_plan(meta_root: Path, items: list, written_rows: list | None = None) -> int:
    catalog = load_catalog(meta_root)
    by_id = {str(w.get("id")): w for w in (catalog.get("works") or [])}
    written = 0
    for it in items:
        work = by_id.get(str(it["work_id"]))
        if not work:
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        ep_map = {}
        for s in seasons:
            for ep in s.get("episodes") or []:
                try:
                    ep_map[int(ep.get("ep"))] = ep
                except (TypeError, ValueError):
                    continue
        for fill in it["episodes"]:
            ep = ep_map.get(int(fill["ep"]))
            if ep is None or str(ep.get("aired") or "").strip():
                continue
            ep["aired"] = fill["aired"]
            written += 1
            if written_rows is not None:
                written_rows.append({
                    "path": it.get("path"),
                    "anilist": it.get("anilist"),
                    "season": it.get("season", s.get("season")),
                    "episode": int(fill["ep"]),
                    "aired": fill["aired"],
                })
    if written:
        save_catalog(meta_root, catalog)
    return written


def merge_provenance(path: Path, rows: list) -> int:
    """把本轮补齐记录并入 provenance JSON（按 path/season/episode 去重）。"""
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
            "aired": row.get("aired"),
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
    ap.add_argument("--root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--media-index", type=Path, default=Path(DEFAULT_MEDIA_INDEX))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    result = plan(args.root, args.media_index)
    items = result["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    rows: list = []
    written = apply_plan(args.root, items, rows) if args.apply else 0
    prov_added = merge_provenance(args.root / "provenance" / "media_index_episode_aired.json",
                                  rows) if rows else 0
    out = {
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "applied": written,
        "provenance_added": prov_added,
        "dry_run": not args.apply,
        "title_candidate_works": result.get("title_candidate_works", 0),
        "skipped_no_candidate": result["skipped_no_candidate"],
        "skipped_invalid": result["skipped_invalid"],
        "skipped_ambiguous": result["skipped_ambiguous"],
        "skipped_multi_season": result["skipped_multi_season"],
        "samples": [
            {"work": it["title"], "year": it["year"], "anilist": it["anilist"],
             "episodes": [(x["ep"], x["aired"]) for x in it["episodes"][:3]]}
            for it in items[:5]
        ],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("待补 %d 部 / %d 集（无候选 %d、候选不合法 %d、歧义 %d、多季跳过 %d；标题候选 %d 部），%s" % (
            out["works"], out["count"], out["skipped_no_candidate"], out["skipped_invalid"],
            out["skipped_ambiguous"], out["skipped_multi_season"], out["title_candidate_works"],
            "已写入 %d 集 / provenance +%d" % (written, prov_added) if args.apply else "dry-run 未写入"))
        for s in out["samples"]:
            print("  %s (%s) anilist=%s %s" % (s["work"], s["year"], s["anilist"], s["episodes"]))


if __name__ == "__main__":
    main()
