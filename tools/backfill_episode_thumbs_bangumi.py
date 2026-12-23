#!/usr/bin/env python3
"""用 bangumi-tmdb 逐集映射（Bangumi 章节 → TMDB 季/集）补 TMDB 分集剧照与中文简介。

此前 ``backfill_episode_thumbs_tmdb.py`` 只能靠 ``aired`` ↔ ``air_date``
完全相等来选 TMDB 季/集；对缺 ``aired`` 或日期差 1 天的作品整季跳过。
bangumi-tmdb（open-ani）公开维护 Bangumi subject → TMDB (id, season) 以及
Bangumi 章节 sort → TMDB 集号的规则（``rules[].{tmdbId, season, start, end,
episodeStart, bangumiType}``），可以直接按集号对应，无需猜季。

严格口径（宁缺毋滥）：
1. 只处理 catalog 恰好一个季、且能经 ``automation/bangumi-state.json``
   唯一映射到 Bangumi subject 的作品；
2. 只用 ``bangumiType == 0``（本篇）规则，catalog ep 落在 ``[start, end]``
   内时映射到 TMDB 集号 ``episodeStart + (ep - start)``；
3. 对齐校验：映射与 TMDB 季之间必须至少有 1 集「catalog 已有 aired 且
   TMDB 有 air_date」，且全部重叠集的日期差 ≤ 1 天（首播日口径差异只会
   差 1 天，季号错位会差数周）；只要有一集差超过 1 天就整部作品跳过；
4. 只补空缺字段：``thumb`` 为空且有 ``still_path``、``plot`` 为空且 TMDB
   zh-CN overview 为中文（含汉字、无假名、≥4 字、非占位文案）；
5. 默认 dry-run，``--apply`` 才下载转 WebP 并写 catalog/provenance。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import (  # noqa: E402
    convert_bytes_to_webp, download_still, fetch_season,
)
from cleanup_placeholder_plots import is_placeholder  # noqa: E402

DEFAULT_MAPPING_DIR = "/home/abc/.hermes/workspace/datasets/bangumi-tmdb/data"
MAX_DRIFT_DAYS = 1
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
MAP_SOURCE = "bangumi-tmdb"


def load_subject_map(root: Path) -> dict:
    """automation/bangumi-state.json → {work_id: subject}（同一作品多 subject 跳过）。"""
    path = Path(root) / "automation" / "bangumi-state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    subjects = state.get("subjects") if isinstance(state, dict) else None
    if not isinstance(subjects, dict):
        return {}
    out, dup = {}, set()
    for subj, row in subjects.items():
        if not isinstance(row, dict):
            continue
        wid = str(row.get("work_id") or "").strip()
        if not wid:
            continue
        if wid in out:
            dup.add(wid)
            continue
        out[wid] = str(subj)
    for wid in dup:
        out.pop(wid, None)
    return out


def load_rules(mapping_dir: Path, subject: str):
    """读 bangumi-tmdb 的 ``<subject>.json``，返回本篇规则列表（无文件返回 None）。"""
    path = Path(mapping_dir) / ("%s.json" % subject)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rules = payload.get("rules") if isinstance(payload, dict) else None
    out = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        try:
            if int(rule.get("bangumiType")) != 0:
                continue
            out.append({
                "tmdbId": str(rule.get("tmdbId")),
                "season": int(rule.get("season")),
                "start": int(rule.get("start")),
                "end": int(rule.get("end")),
                "episodeStart": int(rule.get("episodeStart")),
            })
        except (TypeError, ValueError):
            continue
    return out


def parse_tmdb_eps(payload) -> dict:
    """TMDB 季 payload → {ep: {"air", "still", "overview"}}。"""
    out = {}
    for ep in (payload or {}).get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        try:
            no = int(ep.get("episode_number"))
        except (TypeError, ValueError):
            continue
        out[no] = {
            "air": str(ep.get("air_date") or "").strip()[:10],
            "still": str(ep.get("still_path") or "").strip(),
            "overview": str(ep.get("overview") or "").strip(),
        }
    return out


def _days(a: str, b: str) -> int:
    return abs((datetime.strptime(a, "%Y-%m-%d").date()
                - datetime.strptime(b, "%Y-%m-%d").date()).days)


def align_rule(cat_eps: dict, tmdb_eps: dict, rule: dict):
    """按规则把 catalog 集号映射到 TMDB 集号并做日期对齐校验。

    返回 ``(mapping, reason, evidence)``：
    mapping 为 ``{cat_ep: tmdb_ep}``；不可用时为 None，reason 取 ``no_overlap``
    （没有可用于对齐的日期）/ ``conflict``（重叠集日期差 > MAX_DRIFT_DAYS）。
    """
    start, end, estart = rule["start"], rule["end"], rule["episodeStart"]
    mapping, overlap, max_drift = {}, 0, 0
    for ep, row in cat_eps.items():
        if not (start <= ep <= end):
            continue
        tnum = estart + (ep - start)
        te = tmdb_eps.get(tnum)
        if not te:
            continue
        mapping[ep] = tnum
        aired = str(row.get("aired") or "").strip()[:10]
        if aired and te["air"]:
            try:
                drift = _days(aired, te["air"])
            except ValueError:
                continue
            overlap += 1
            max_drift = max(max_drift, drift)
    if overlap == 0:
        return None, "no_overlap", {"overlap": 0, "max_drift": 0}
    if max_drift > MAX_DRIFT_DAYS:
        return None, "conflict", {"overlap": overlap, "max_drift": max_drift}
    return mapping, "ok", {"overlap": overlap, "max_drift": max_drift}


def is_chinese_plot(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < 4 or is_placeholder(t):
        return False
    return bool(CJK_RE.search(t)) and not KANA_RE.search(t)


def collect(root, key, mapping_dir=DEFAULT_MAPPING_DIR, catalog=None, limit=0,
            workers=4, season_fn=None):
    """扫描 catalog，返回可补的分集剧照/简介条目（不下载、不写盘）。"""
    root = Path(root)
    mapping_dir = Path(mapping_dir)
    catalog = catalog if catalog is not None else load_catalog(root)
    subject_map = load_subject_map(root)
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))
    cache, lock = {}, threading.Lock()

    def season_payload(tid, sn):
        k = (str(tid), int(sn))
        with lock:
            hit = cache.get(k)
        if hit is not None:
            return hit
        payload = season_fn(tid, sn)
        with lock:
            cache[k] = payload
        return payload

    works = []
    for work in catalog.get("works") or []:
        subj = subject_map.get(str(work.get("id") or ""))
        if not subj:
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        eps = seasons[0].get("episodes") or []
        if not any(not (e.get("thumb") or "").strip() or not (e.get("plot") or "").strip()
                   for e in eps):
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel:
            continue
        works.append((work, subj, str(seasons[0].get("season") or 1), eps, rel))
    if limit and len(works) > limit:
        works = works[:limit]

    skipped = {"no_mapping": 0, "no_rule": 0, "no_overlap": 0, "conflict": 0}
    errors = []

    def process(item):
        work, subj, cat_sno, eps, rel = item
        rules = load_rules(mapping_dir, subj)
        if rules is None:
            return "no_mapping", [], []
        if not rules:
            return "no_rule", [], []
        try:
            sno = int(cat_sno)
        except (TypeError, ValueError):
            sno = 1
        cat_eps = {}
        for e in eps:
            try:
                cat_eps[int(e.get("ep"))] = e
            except (TypeError, ValueError):
                continue
        items, errs = [], []
        handled = False
        for rule in rules:
            try:
                payload = season_payload(rule["tmdbId"], rule["season"])
            except RuntimeError as exc:
                msg = str(exc)
                # 404 = 该 id 不是 TV 条目（电影/已删），不算失败
                if "404" in msg:
                    continue
                errs.append({"work": work.get("title"), "tmdb": rule["tmdbId"],
                             "season": rule["season"], "error": msg})
                continue
            teps = parse_tmdb_eps(payload)
            mapping, reason, _ev = align_rule(cat_eps, teps, rule)
            if mapping is None:
                if reason == "conflict":
                    return "conflict", [], errs
                continue
            handled = True
            season_no = rule["season"]
            for ep in sorted(mapping):
                row, te = cat_eps[ep], teps[mapping[ep]]
                if not (row.get("thumb") or "").strip() and te["still"]:
                    nfo = find_meta_nfo(root / rel, sno, ep)
                    if nfo is None:
                        continue
                    dest = nfo.with_name(nfo.stem + "-thumb.webp")
                    items.append({
                        "work": work.get("title"), "work_path": rel,
                        "tmdb": rule["tmdbId"], "tmdb_season": season_no,
                        "season": sno, "episode": ep, "still": te["still"],
                        "dest": str(dest),
                        "thumb": "Season %02d/%s" % (sno, dest.name),
                        "via": MAP_SOURCE,
                    })
                if not (row.get("plot") or "").strip() and is_chinese_plot(te["overview"]):
                    items.append({
                        "work": work.get("title"), "work_path": rel,
                        "tmdb": rule["tmdbId"], "tmdb_season": season_no,
                        "season": sno, "episode": ep,
                        "plot": te["overview"].strip(), "via": MAP_SOURCE,
                    })
        if not items:
            return ("ok" if handled else "no_overlap"), [], errs
        return "ok", items, errs

    results = []
    if workers > 1 and len(works) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(works))) as ex:
            results = list(ex.map(process, works))
    else:
        results = [process(w) for w in works]

    items = []
    for status, got, errs in results:
        if status in skipped:
            skipped[status] += 1
        items.extend(got)
        errors.extend(errs)
    thumbs = [it for it in items if it.get("still")]
    plots = [it for it in items if it.get("plot")]
    return {"items": items, "thumbs": thumbs, "plots": plots, "works": len(works),
            "skipped": skipped, "errors": errors}


def apply_all(root, items, catalog, download_fn=None, convert_fn=None):
    """下载/转换剧照并回填 catalog 的 thumb / plot（只填空缺，不覆盖）。"""
    download_fn = download_fn or download_still
    convert_fn = convert_fn or convert_bytes_to_webp
    by_path = {str(w.get("path") or "").strip("/"): w
               for w in catalog.get("works") or []}
    written = reused = thumbs_updated = plots_updated = 0
    errors = []
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        ep_row = None
        for season in work.get("seasons") or []:
            if int(season.get("season") or 1) != int(item["season"]):
                continue
            for ep in season.get("episodes") or []:
                try:
                    if int(ep.get("ep")) == int(item["episode"]):
                        ep_row = ep
                        break
                except (TypeError, ValueError):
                    continue
        if ep_row is None:
            continue
        if item.get("still"):
            dest = Path(item["dest"])
            try:
                if dest.is_file() and dest.stat().st_size > 0:
                    reused += 1
                else:
                    convert_fn(download_fn(item["still"]), dest)
                    written += 1
            except Exception as exc:  # noqa: BLE001
                errors.append({"work": item.get("work"), "season": item.get("season"),
                               "episode": item.get("episode"), "error": str(exc)})
                continue
            if not (ep_row.get("thumb") or "").strip():
                ep_row["thumb"] = item["thumb"]
                thumbs_updated += 1
        if item.get("plot") and not (ep_row.get("plot") or "").strip():
            ep_row["plot"] = item["plot"]
            plots_updated += 1
    if thumbs_updated or plots_updated:
        save_catalog(Path(root), catalog)
    return {"written": written, "reused": reused, "thumbs_updated": thumbs_updated,
            "plots_updated": plots_updated, "errors": errors}


def merge_provenance(path, items, fields):
    """把记录合并进 provenance 列表（按 path/season/episode 去重，带 mapping 标记）。"""
    path = Path(path)
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    seen = {(r.get("path"), r.get("season"), r.get("episode"))
            for r in rows if isinstance(r, dict)}
    added = 0
    for item in items:
        key = (item.get("work_path"), item.get("season"), item.get("episode"))
        if key in seen:
            continue
        seen.add(key)
        row = {
            "path": item.get("work_path"),
            "tmdb": int(item["tmdb"]) if str(item.get("tmdb", "")).isdigit() else item.get("tmdb"),
            "season": item.get("season"),
            "episode": item.get("episode"),
            "tmdb_season": item.get("tmdb_season"),
            "mapping": item.get("via") or MAP_SOURCE,
        }
        for f in fields:
            if item.get(f):
                row[f] = item[f]
        rows.append(row)
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None)
    ap.add_argument("--mapping-dir", default=DEFAULT_MAPPING_DIR)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY / --config tmdb.api_key）", file=sys.stderr)
        return 2
    root = Path(args.root)
    res = collect(root, key, mapping_dir=args.mapping_dir, limit=args.limit,
                  workers=args.workers)
    thumbs, plots = res["thumbs"], res["plots"]
    if args.json:
        print(json.dumps({"works": res["works"], "skipped": res["skipped"],
                          "thumbs": len(thumbs), "plots": len(plots),
                          "errors": res["errors"][:50],
                          "items": res["items"][:80]}, ensure_ascii=False, indent=2))
    else:
        sk = res["skipped"]
        print("待补：剧照 %d 张、简介 %d 集（扫描 %d 部；无映射 %d、无规则 %d、"
              "无日期对齐 %d、日期冲突跳过 %d；请求错误 %d）%s" % (
                  len(thumbs), len(plots), res["works"], sk["no_mapping"], sk["no_rule"],
                  sk["no_overlap"], sk["conflict"], len(res["errors"]),
                  "" if args.apply else "，dry-run 未写入"))
        for it in thumbs[:10]:
            print("  - %s S%02dE%02d tmdb S%02d %s" % (
                it["work"], it["season"], it["episode"], it["tmdb_season"], it["still"]))
        for it in plots[:5]:
            print("  + %s S%02dE%02d plot: %s" % (
                it["work"], it["season"], it["episode"], it["plot"][:40]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and (thumbs or plots):
        catalog = load_catalog(root)
        stats = apply_all(root, thumbs + plots, catalog)
        prov_dir = root / "provenance"
        add_t = merge_provenance(prov_dir / "tmdb_episode_thumbs.json", thumbs, ["still"])
        add_p = merge_provenance(prov_dir / "tmdb_episode_plots.json", plots, [])
        print("已写入剧照 %d 张（复用 %d 张），thumb 回填 %d 条、plot 回填 %d 条，"
              "provenance +%d/+%d，失败 %d" % (
                  stats["written"], stats["reused"], stats["thumbs_updated"],
                  stats["plots_updated"], add_t, add_p, len(stats["errors"])))
        for err in stats["errors"][:10]:
            print("  ! %s S%02dE%02d: %s" % (
                err.get("work"), int(err.get("season") or 0),
                int(err.get("episode") or 0), err.get("error")))
        if stats["errors"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
