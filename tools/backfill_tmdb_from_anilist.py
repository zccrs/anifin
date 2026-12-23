#!/usr/bin/env python3
"""用 media-index 的 AniList 条目（标题 + 年份 + 集数）为缺 TMDB id 的作品匹配 TMDB id。

数据来源：media-index 数据集的 ``anime/*/*/index.json``（每个 AniList 条目含
``anilist.title`` 的 romaji/english/native、``bangumi.name`` / ``name_cn`` /
``search_names`` 别名、``season_year`` 与 ``episodes``）以及 ``id-map.json``
（AniList id → TMDB id/类型）。

与 ``backfill_tmdb_from_media_index.py`` 的区别：那条路径只走「Bangumi subject →
id-map」，本工具用作品标题（catalog title + tvshow.nfo/movie.nfo 的
title/originaltitle/sorttitle）直接对 AniList 条目的标题/别名做规范化**全等**匹配，
覆盖没有 Bangumi subject 的作品。

严格口径（任一不满足即跳过，宁缺毋滥）：
1. 作品当前没有 tmdb id，且 catalog 有年份、集数 > 0；
2. 标题规范化全等（去空白与标点、保留季号数字/文字）命中 AniList 条目的任一标题
   或 Bangumi 别名，命中多个 AniList 条目则跳过；
3. 命中条目里按「年份严格同年 + 集数相等（条目缺集数时不参与比较）」过滤后恰好剩
   一个条目；
4. 该 AniList 条目在 id-map 中有唯一 ``tmdb`` 与 ``tmdb_type``（tv/movie）；
5. 复用 ``backfill_tmdb_from_media_index.validate``：TMDB 详情标题（含
   alternative_titles）相似度 >= 0.85、TV 恰好一个正式季满足同年+同集数 /
   Movie 上映年份同年；
6. 若第 5 条只因「TMDB 把两季合并成一条（如 胆大党 S1=24 集涵盖 2024+2025）」失败
   （``season_none``），回退到分集播出日期校验：逐个正式季取 ``/tv/{id}/season/{n}``，
   统计 ``air_date`` 落在地年内的分集恰好等于作品集数的季，唯一命中即接受
   （``season_source=episodes``）。

写入：``catalog.json.gz`` 的 ``tmdb``、``tmdb_ids.json``（source=anilist）、
作品 NFO 的 ``<tmdbid>`` 与 ``<uniqueid type="tmdb">``。默认 dry-run，``--apply``
才写盘。TMDB key 从 ``TMDB_API_KEY`` 或 ``--config``/``ANIFIN_CONFIG``/``/data/config.json``
的 ``tmdb.api_key`` 解析，绝不写入日志或文件。

用法：
  python3 tools/backfill_tmdb_from_anilist.py [--root builtin_meta] \
      [--media-index /path/to/media-index/data] [--config /path/to/credentials.json] \
      [--limit N] [--workers 8] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import unicodedata
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backfill_tmdb_from_bangumi as B  # noqa: E402
import backfill_tmdb_from_media_index as M  # noqa: E402

DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
SOURCE = "anilist"
_PUNCT = re.compile(
    r"[\s\u3000·・:：\-—–_~!！?？,，.。'\"“”‘’()（）\[\]【】<>《》/\\|+&@#*]+")


def match_key(text):
    """标题规范化：NFKC + 小写，去掉空白与标点（保留季号/续作数字）。"""
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _PUNCT.sub("", t)


def _str_list(values):
    out = []
    for v in values:
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    return out


def load_entries(media_index):
    """读取 media-index 的 AniList 条目（标题、年份、集数、anilist id）。"""
    base = Path(media_index) / "anime"
    out = []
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
        if not aid:
            continue
        title = al.get("title") if isinstance(al.get("title"), dict) else {}
        bgm = d.get("bangumi") if isinstance(d.get("bangumi"), dict) else {}
        titles = _str_list(
            list(title.values())
            + [bgm.get("name"), bgm.get("name_cn")]
            + list(bgm.get("search_names") or []))
        year = d.get("season_year") or al.get("seasonYear")
        episodes = d.get("episodes") or al.get("episodes")
        try:
            year = int(year) if year else None
        except (TypeError, ValueError):
            year = None
        try:
            episodes = int(episodes) if episodes else None
        except (TypeError, ValueError):
            episodes = None
        out.append({"anilist": str(aid), "titles": titles,
                    "year": year, "episodes": episodes})
    return out


def pick_season_by_episodes(payload, tmdb, episodes, year, season_fn):
    """按 TMDB 分集 air_date 年份回退确定季号（应对 TMDB 合并多季的情况）。

    ``season_fn(season_number)`` 返回该季详情（含 episodes 列表）。只检查
    ``season_number > 0`` 且 ``episode_count >= 作品集数`` 的正式季，统计
    ``air_date`` 年份等于作品 year 的分集数，恰好等于作品集数时记一票；
    唯一命中才返回季号，否则 ``(None, reason)``。
    """
    if not str(year or "").isdigit() or not episodes:
        return None, "year_or_episodes_missing"
    hits = []
    for item in (payload or {}).get("seasons") or []:
        if not isinstance(item, dict):
            continue
        no = item.get("season_number")
        if not isinstance(no, int) or no <= 0:
            continue
        try:
            cnt = int(item.get("episode_count") or 0)
        except (TypeError, ValueError):
            cnt = 0
        if cnt < int(episodes):
            continue
        detail = season_fn(no) or {}
        matched = 0
        for ep in detail.get("episodes") or []:
            if str(ep.get("air_date") or "")[:4] == str(year):
                matched += 1
        if matched == int(episodes):
            hits.append(no)
    if len(hits) == 1:
        return hits[0], "ok"
    return None, ("season_ambiguous" if hits else "season_none")


def work_titles(root, work):
    """作品标题候选：catalog title + NFO 的 title/originaltitle/sorttitle。"""
    titles = [str(work.get("title") or "")]
    rel = str(work.get("path") or "").strip("/")
    if rel:
        for name in ("tvshow.nfo", "movie.nfo"):
            p = Path(root) / rel / name
            if not p.is_file():
                continue
            try:
                tree = ET.parse(str(p))
            except (ET.ParseError, OSError):
                continue
            for tag in ("title", "originaltitle", "sorttitle"):
                el = tree.getroot().find(tag)
                if el is not None and (el.text or "").strip():
                    titles.append(el.text.strip())
    seen, out = set(), []
    for t in titles:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def collect_candidates(root, media_index, catalog=None, entries=None, idmap=None):
    """列出缺 tmdb 且标题/年份/集数唯一匹配到 AniList→id-map TMDB 的作品。"""
    root = Path(root)
    catalog = catalog if catalog is not None else B.load_catalog(root)
    idmap = idmap if idmap is not None else M.load_idmap(media_index)
    if entries is None:
        entries = load_entries(media_index)
    index = {}
    for e in entries:
        for t in e.get("titles") or []:
            k = match_key(t)
            if k:
                index.setdefault(k, []).append(e)
    out = []
    for work in catalog.get("works") or []:
        if str(work.get("tmdb") or "").strip():
            continue
        try:
            year = int(str(work.get("year") or "").strip())
        except (TypeError, ValueError):
            continue
        episodes = M.work_episodes(work)
        if not episodes:
            continue
        hits = {}
        for title in work_titles(root, work):
            for e in index.get(match_key(title), []):
                hits[e["anilist"]] = e
        if not hits:
            continue
        ok = []
        for e in hits.values():
            if e.get("year") != year:
                continue
            eeps = e.get("episodes")
            if eeps is not None and int(eeps) != int(episodes):
                continue
            ok.append(e)
        if len(ok) != 1:
            continue
        e = ok[0]
        row = idmap.get(str(e["anilist"])) or {}
        if not isinstance(row, dict):
            continue
        tid = str(row.get("tmdb") or "").strip()
        kind = str(row.get("tmdb_type") or "").strip()
        if not tid or kind not in M.KINDS:
            continue
        out.append({
            "work_id": str(work.get("id")),
            "title": str(work.get("title") or ""),
            "year": str(year),
            "episodes": episodes,
            "path": str(work.get("path") or ""),
            "subject_id": None,
            "anilist": str(e["anilist"]),
            "matched_title": next(
                (t for t in e.get("titles") or []
                 if match_key(t) in {match_key(x) for x in work_titles(root, work)}), ""),
            "kind": kind,
            "tmdb": tid,
            "season": None,
        })
    return out


def scan(root, media_index, key, detail_fn=None, alt_fn=None, season_fn=None,
         workers=8, limit=0, entries=None, idmap=None):
    root = Path(root)
    catalog = B.load_catalog(root)
    cands = collect_candidates(root, media_index, catalog, entries=entries, idmap=idmap)
    if limit:
        cands = cands[:limit]
    detail_fn = detail_fn or (lambda c: B.fetch_detail(c["kind"], c["tmdb"], key))
    alt_fn = alt_fn or (lambda c: M.fetch_alt_titles(c["kind"], c["tmdb"], key))
    season_fn = season_fn or (
        lambda c, no: M._get_json("%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
            M.BASE_URL, c["tmdb"], no, key)))

    def one(c):
        try:
            payload = detail_fn(c)
        except RuntimeError as exc:
            return c, None, str(exc)
        alts = []
        if M.title_score(c["title"], M.base_names(payload or {}, c["kind"])) < M.MIN_TITLE_RATIO:
            try:
                alts = alt_fn(c) or []
            except RuntimeError:
                alts = []
        ok, info = M.validate(c, payload, alts)
        if not ok and info.get("reason") == "season_none" and c["kind"] == "tv":
            try:
                season, _why = pick_season_by_episodes(
                    payload, c["tmdb"], c["episodes"], c["year"],
                    lambda no: season_fn(c, no))
            except RuntimeError:
                season = None
            if season is not None:
                ok = True
                info = dict(info, reason="ok", season=season, season_source="episodes")
        return c, (ok, info), None

    results = []
    if workers > 1 and len(cands) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(cands))) as ex:
            results = list(ex.map(one, cands))
    else:
        results = [one(c) for c in cands]
    accepted, rejected, errors = [], [], []
    for c, truth, err in results:
        if err is not None:
            errors.append(dict(c, error=err))
            continue
        ok, info = truth
        row = dict(c, **info)
        (accepted if ok else rejected).append(row)
    return catalog, cands, accepted, rejected, errors


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--media-index", default=DEFAULT_MEDIA_INDEX)
    ap.add_argument("--config", default=None, help="Anifin config/credentials JSON（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    key = B.tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）")
        return 2
    catalog, cands, accepted, rejected, errors = scan(
        args.root, args.media_index, key, workers=args.workers, limit=args.limit)
    reasons = {}
    for r in rejected:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    out = {
        "candidates": len(cands),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "errors": len(errors),
        "reject_reasons": reasons,
        "items": [{"title": it["title"], "year": it["year"], "episodes": it["episodes"],
                   "anilist": it["anilist"], "tmdb": it["tmdb"], "kind": it["kind"],
                   "season": it.get("season"), "title_ratio": it.get("title_ratio"),
                   "title_source": it.get("title_source"),
                   "season_source": it.get("season_source"),
                   "matched_title": it.get("matched_title")} for it in accepted],
    }
    if args.apply and accepted:
        out["apply"] = M.apply(args.root, accepted, catalog, source=SOURCE)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("候选 %d，接受 %d，拒绝 %d（%s），请求错误 %d%s" % (
            len(cands), len(accepted), len(rejected),
            ", ".join("%s=%d" % kv for kv in sorted(reasons.items())),
            len(errors), "" if args.apply else "，dry-run 未写入"))
        for it in accepted[:30]:
            print("  + %s (%s, %d 集) -> %s %s S%s [anilist %s, %s %.2f]" % (
                it["title"], it["year"], it["episodes"], it["kind"], it["tmdb"],
                it.get("season"), it["anilist"], it.get("title_source"), it.get("title_ratio") or 0))
        if "apply" in out:
            s = out["apply"]
            print("已写入 catalog %d 部，NFO %d 个，tmdb_ids 新增 %d 条" % (
                s["catalog_updated"], s["nfo_updated"], s["tmdb_ids_added"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
