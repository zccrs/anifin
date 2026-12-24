#!/usr/bin/env python3
"""按 bangumi_tmdb 的季/集数偏移规则修正分集元数据（TMDB 季偏移）。

背景：catalog 分集使用作品自有的季号/集号，但有些 Bangumi 条目在 TMDB 上挂在
另一季、甚至从季中间集数开始（实测：迷你幼女战记2（Bangumi 658254）→
TMDB 69346 第 0 季第 18–29 集；按 catalog 季号直达 `/season/1` 会取到 2017
年《幼女战记》第一季，把 12 集标题/简介/剧照全写成了本篇的内容）。

规则来源 `builtin_meta/bangumi_tmdb.json`（open-ani/bangumi-tmdb 投影）的
``bangumiId -> rules[{start,end,episodeStart,season,tmdbId}]``，配合
``automation/bangumi-state.json`` 的 subject→work_id 绑定。映射：
catalog 第 ``ep`` 集 → TMDB 第 ``episodeStart + (ep - start)`` 集。

安全口径（任一不满足即跳过该作品）：
- 单季作品、catalog 集号恰好覆盖规则 ``start..end`` 的连续整数（不跳号）；
- 规则仅一条、``tmdbId`` 与作品 ``tmdb`` 一致；
- 规则确实有偏移（``season`` 与 catalog 季号不同 或 ``episodeStart != start``）；
- 目标 TMDB 季逐集取得到；作品 catalog 的 ``aired`` 与 TMDB ``air_date``
  非空项全部一致（至少一集可用）——日期是唯一对齐佐证；
- ``--apply`` 先备份（catalog + 作品目录 + 3 个 provenance 文件）；
- 已有 ``provenance/tmdb_season_offset_fixes.json`` 记录的作品默认跳过
  （``--refresh`` 可强制重写）。

写入：catalog 分集 ``name`` / ``plot`` / ``aired`` / ``thumb``、分集 NFO 的
``<title>`` / ``<plot>`` / ``<aired>``、剧照 WebP，并记 provenance
（``tmdb_episode_plots.json`` / ``tmdb_episode_titles.json`` /
``tmdb_episode_thumbs.json`` / ``tmdb_season_offset_fixes.json``）。
默认 dry-run，不写盘。

用法：
  python3 tools/backfill_episode_tmdb_offset.py [--meta-root builtin_meta]
      [--config /path/config.json] [--work-id ID] [--apply] [--refresh] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import shutil
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import convert_bytes_to_webp, download_still  # noqa: E402
from backfill_episode_titles_media_index import escape_xml, is_placeholder_name  # noqa: E402
import tmdb_http  # noqa: E402

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"
BASE_URL = "https://api.themoviedb.org/3"
KANA = re.compile(r"[\u3040-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
TITLE_TAG_RE = re.compile(r"<title\s*/>|<title>(.*?)</title>", re.S)
PLOT_TAG_RE = re.compile(r"<plot\s*/>|<plot>(.*?)</plot>", re.S)
PROV_PLOTS = "tmdb_episode_plots.json"
PROV_TITLES = "tmdb_episode_titles.json"
PROV_THUMBS = "tmdb_episode_thumbs.json"
PROV_OFFSETS = "tmdb_season_offset_fixes.json"


def acceptable_plot(text) -> bool:
    """仅接受含汉字且无假名的中文简介（与其它 TMDB 工具口径一致）。"""
    t = str(text or "").strip()
    return len(t) >= 4 and bool(CJK.search(t)) and not KANA.search(t)


def placeholder_name(ep_no: int) -> str:
    return "第%d集" % int(ep_no)


def display_name(tmdb_name, ep_no: int) -> str:
    name = str(tmdb_name or "").strip()
    if (not name) or is_placeholder_name(name):
        return placeholder_name(ep_no)
    return name


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def load_work_subjects(root: Path) -> dict:
    """work_id -> Bangumi subject id（bangumi-state.json 的 curated 绑定）。"""
    data = _load_json(root / "automation" / "bangumi-state.json", {})
    out = {}
    for subj, rec in ((data or {}).get("subjects") or {}).items():
        if isinstance(rec, dict) and rec.get("work_id"):
            out[str(rec["work_id"])] = str(subj)
    return out


def find_offset_rule(work: dict, subject_id: str, bgm_tmdb: dict):
    """返回 (rule, reason)；rule 为 None 时 reason 说明跳过原因。"""
    entry = (bgm_tmdb or {}).get(str(subject_id)) or {}
    rules = [r for r in (entry.get("rules") or []) if isinstance(r, dict)]
    if not rules:
        return None, "no_rule"
    if len(rules) != 1:
        return None, "multi_rule"
    rule = rules[0]
    tmdb = str(work.get("tmdb") or "").strip()
    rid = str(rule.get("tmdbId") or "").strip()
    if not tmdb or not rid or tmdb != rid:
        return None, "tmdb_mismatch"
    try:
        start = int(rule["start"])
        end = int(rule["end"])
        ep_start = int(rule["episodeStart"])
        season = int(rule.get("season") if rule.get("season") is not None else 1)
    except (KeyError, TypeError, ValueError):
        return None, "bad_rule"
    if end < start or ep_start < 1:
        return None, "bad_rule"
    return {"start": start, "end": end, "episode_start": ep_start,
            "tmdb_season": season, "tmdb": tmdb}, ""


def fetch_season(tmdb_id, season_no, key, timeout=25):
    url = "%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""),
        urllib.parse.quote(str(season_no), safe=""), key)
    return tmdb_http.get_json(url, timeout=timeout)


def load_fixed(root: Path) -> set:
    rows = _load_json(root / "provenance" / PROV_OFFSETS, [])
    out = set()
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("path"):
            out.add((str(r.get("path")), str(r.get("tmdb")), str(r.get("tmdb_season"))))
    return out


def plan(root: Path, key: str, work_id: str = "", refresh: bool = False,
         season_fn=None, get_json=None) -> dict:
    root = Path(root)
    catalog = load_catalog(root)
    subjects = load_work_subjects(root)
    bgm_tmdb = _load_json(root / "bangumi_tmdb.json", {})
    fixed = set() if refresh else load_fixed(root)
    if season_fn is None:
        season_fn = lambda tid, sn: fetch_season(tid, sn, key)
    items, skipped, errors = [], {}, []

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for work in catalog.get("works") or []:
        wid = str(work.get("id") or "")
        if work_id and wid != work_id:
            continue
        subject = subjects.get(wid)
        if not subject:
            continue
        rule, reason = find_offset_rule(work, subject, bgm_tmdb)
        if rule is None:
            skip(reason)
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            skip("multi_season")
            continue
        season = seasons[0]
        try:
            sn = int(season.get("season") or 1)
        except (TypeError, ValueError):
            skip("bad_season")
            continue
        eps = []
        for ep in season.get("episodes") or []:
            try:
                eps.append(int(ep.get("ep")))
            except (TypeError, ValueError):
                pass
        eps.sort()
        want = list(range(rule["start"], rule["end"] + 1))
        if eps != want:
            skip("episode_range")
            continue
        if sn == rule["tmdb_season"] and rule["episode_start"] == rule["start"]:
            skip("identity")
            continue
        if (str(work.get("path") or "").strip("/"), rule["tmdb"],
                str(rule["tmdb_season"])) in fixed:
            skip("already_fixed")
            continue
        try:
            payload = season_fn(rule["tmdb"], rule["tmdb_season"])
        except RuntimeError as exc:
            errors.append({"work": work.get("title"), "error": str(exc)})
            continue
        tmap = {}
        for te in (payload or {}).get("episodes") or []:
            try:
                tmap[int(te.get("episode_number"))] = te
            except (TypeError, ValueError):
                continue
        rows = []
        missing = False
        date_match = 0
        date_bad = False
        for ep in season.get("episodes") or []:
            ep_no = int(ep.get("ep"))
            tno = rule["episode_start"] + (ep_no - rule["start"])
            te = tmap.get(tno)
            if te is None:
                missing = True
                break
            aired = str(ep.get("aired") or "").strip()[:10]
            tair = str(te.get("air_date") or "").strip()[:10]
            if aired and tair:
                if aired != tair:
                    date_bad = True
                    break
                date_match += 1
            overview = str(te.get("overview") or "").strip()
            name = display_name(te.get("name"), ep_no)
            plot = overview if acceptable_plot(overview) else ""
            rows.append({"ep": ep_no, "tmdb_ep": tno, "name": name, "plot": plot,
                         "aired": tair, "still": str(te.get("still_path") or "").strip(),
                         "old_name": str(ep.get("name") or ""),
                         "old_plot": str(ep.get("plot") or ""),
                         "old_thumb": str(ep.get("thumb") or "")})
        if missing:
            skip("missing_tmdb_episode")
            continue
        if date_bad or date_match == 0:
            skip("date_mismatch")
            continue
        if all(r["name"] == r["old_name"] and r["plot"] == r["old_plot"]
               and r["old_thumb"] for r in rows):
            skip("unchanged")
            continue
        items.append({"work_id": wid, "work": work.get("title"),
                      "path": str(work.get("path") or "").strip("/"),
                      "season": sn, "tmdb": rule["tmdb"],
                      "tmdb_season": rule["tmdb_season"],
                      "episode_start": rule["episode_start"],
                      "start": rule["start"], "end": rule["end"],
                      "episodes": rows})
    return {"items": items, "count": len(items), "skipped": skipped,
            "errors": errors, "works": len(catalog.get("works") or [])}


def _replace_tag(text: str, tag: str, value: str, regex: re.Pattern) -> str:
    escaped = escape_xml(value)
    replacement = "<%s>%s</%s>" % (tag, escaped, tag) if value else "<%s />" % tag
    if regex.search(text):
        return regex.sub(lambda _m: replacement, text, count=1)
    if "</episodedetails>" in text:
        return text.replace("</episodedetails>",
                            "  %s\n</episodedetails>" % replacement, 1)
    return text


def apply_nfo(path: Path, name: str, plot: str, aired: str) -> bool:
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace")
    new = _replace_tag(text, "title", name, TITLE_TAG_RE)
    new = _replace_tag(new, "plot", plot, PLOT_TAG_RE)
    if aired and "<aired>" not in new:
        new = _replace_tag(new, "aired", aired, re.compile(r"<aired>\s*</aired>"))
    if new == text:
        return False
    data = new.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return True


def _upsert_json_list(path: Path, rows: list, key_fields) -> int:
    existing = _load_json(path, [])
    if not isinstance(existing, list):
        existing = []
    index = {tuple(str(r.get(k)) for k in key_fields): i
             for i, r in enumerate(existing) if isinstance(r, dict)}
    changed = 0
    for row in rows:
        key = tuple(str(row.get(k)) for k in key_fields)
        if key in index:
            existing[index[key]].update(row)
        else:
            existing.append(row)
        changed += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    return changed


def backup(root: Path, items: list, backup_dir: Path) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    catalog = root / "catalog.json.gz"
    if catalog.is_file():
        shutil.copy2(catalog, backup_dir / "catalog.json.gz")
    for rel in sorted({it["path"] for it in items}):
        src = root / rel
        if src.is_dir():
            dest = backup_dir / "tree" / rel
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest)
    for name in (PROV_PLOTS, PROV_TITLES, PROV_THUMBS, PROV_OFFSETS):
        p = root / "provenance" / name
        if p.is_file():
            (backup_dir / "provenance").mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, backup_dir / "provenance" / name)


def apply_plan(root: Path, result: dict, download_fn=None, convert_fn=None) -> dict:
    root = Path(root)
    download_fn = download_fn or download_still
    convert_fn = convert_fn or convert_bytes_to_webp
    catalog = load_catalog(root)
    by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
    stats = {"works": 0, "episodes": 0, "thumbs": 0, "nfo": 0, "errors": []}
    prov_plots, prov_titles, prov_thumbs, prov_offsets = [], [], [], []
    for item in result.get("items") or []:
        work = by_id.get(item["work_id"])
        if work is None:
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        season = seasons[0]
        sn = int(season.get("season") or 1)
        ep_by_no = {int(ep.get("ep")): ep for ep in season.get("episodes") or []
                    if str(ep.get("ep") or "").lstrip("-").isdigit()}
        work_dir = root / item["path"]
        done_eps = []
        for row in item["episodes"]:
            ep = ep_by_no.get(row["ep"])
            if ep is None:
                continue
            thumb_rel = row["old_thumb"]
            if not thumb_rel or "Season" not in thumb_rel:
                thumb_rel = "Season %02d/%s-S%02dE%02d-tmdb.webp" % (
                    sn, item["work_id"], sn, row["ep"])
            if row["still"]:
                dest = work_dir / thumb_rel
                try:
                    data = download_fn(row["still"])
                    convert_fn(data, dest)
                    stats["thumbs"] += 1
                except Exception as exc:  # noqa: BLE001
                    stats["errors"].append({"work": item["work"], "episode": row["ep"],
                                            "thumb": str(exc)})
                    thumb_rel = row["old_thumb"]
            elif not thumb_rel:
                thumb_rel = ""
            ep["name"] = row["name"]
            ep["plot"] = row["plot"]
            if row["aired"]:
                ep["aired"] = row["aired"]
            ep["thumb"] = thumb_rel
            nfo = find_meta_nfo(work_dir, sn, row["ep"])
            if nfo is not None and apply_nfo(nfo, row["name"], row["plot"], row["aired"]):
                stats["nfo"] += 1
            stats["episodes"] += 1
            done_eps.append(row["ep"])
            prov_plots.append({"path": item["path"], "tmdb": int(item["tmdb"])
                               if str(item["tmdb"]).isdigit() else item["tmdb"],
                               "season": sn, "episode": row["ep"],
                               "tmdb_season": item["tmdb_season"], "tmdb_type": "tv"})
            prov_titles.append({"path": item["path"], "tmdb": item["tmdb"],
                                "tmdb_season": item["tmdb_season"], "season": sn,
                                "episode": row["ep"], "old": row["old_name"],
                                "name": row["name"], "source": "tmdb"})
            if row["still"]:
                prov_thumbs.append({"path": item["path"], "tmdb": item["tmdb"],
                                   "season": sn, "episode": row["ep"],
                                   "tmdb_season": item["tmdb_season"], "still": row["still"]})
        if done_eps:
            stats["works"] += 1
            prov_offsets.append({"path": item["path"], "work": item["work"],
                                 "tmdb": item["tmdb"], "season": sn,
                                 "tmdb_season": item["tmdb_season"],
                                 "start": item["start"], "end": item["end"],
                                 "episode_start": item["episode_start"],
                                 "episodes": done_eps})
    if stats["episodes"]:
        save_catalog(root, catalog)
    if prov_plots:
        _upsert_json_list(root / "provenance" / PROV_PLOTS, prov_plots,
                          ("path", "season", "episode"))
    if prov_titles:
        _upsert_json_list(root / "provenance" / PROV_TITLES, prov_titles,
                          ("path", "season", "episode"))
    if prov_thumbs:
        _upsert_json_list(root / "provenance" / PROV_THUMBS, prov_thumbs,
                          ("path", "season", "episode"))
    if prov_offsets:
        _upsert_json_list(root / "provenance" / PROV_OFFSETS, prov_offsets,
                          ("path", "tmdb", "tmdb_season"))
    return stats


def resolve_key(config_path: str) -> str:
    p = Path(config_path) if config_path else Path("/data/config.json")
    data = _load_json(p, {})
    key = str(((data or {}).get("tmdb") or {}).get("api_key") or "").strip()
    if not key:
        raise SystemExit("tmdb.api_key missing in %s" % p)
    return key


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--meta-root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default="")
    ap.add_argument("--work-id", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--backup-dir", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.meta_root)
    key = resolve_key(args.config)
    result = plan(root, key, work_id=args.work_id, refresh=args.refresh)
    stats = None
    if args.apply and result["items"]:
        bdir = Path(args.backup_dir) if args.backup_dir else (
            root.parent / ("backfill-tmdb-offset-backup-" + time.strftime("%Y%m%d-%H%M")))
        backup(root, result["items"], bdir)
        stats = apply_plan(root, result)
        stats["backup_dir"] = str(bdir)
    out = {"plan": {"count": result["count"], "works": result["works"],
                    "skipped": result["skipped"], "errors": result["errors"]},
           "items": [{"work": it["work"], "path": it["path"],
                      "tmdb": it["tmdb"], "tmdb_season": it["tmdb_season"],
                      "season": it["season"], "episodes": len(it["episodes"])}
                     for it in result["items"]],
           "apply": stats}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print("候选作品 %d 部 / %d 集" % (
            result["count"], sum(len(it["episodes"]) for it in result["items"])))
        for it in result["items"]:
            print("  - %s -> TMDB %s S%02d 共 %d 集（catalog 第 %d..%d 集 → TMDB 第 %d 集起）" % (
                it["work"], it["tmdb"], it["tmdb_season"], len(it["episodes"]),
                it["start"], it["end"], it["episode_start"]))
        if result["skipped"]:
            print("跳过：", ", ".join("%s=%d" % kv for kv in sorted(result["skipped"].items())))
        if result["errors"]:
            print("错误：", json.dumps(result["errors"], ensure_ascii=False)[:500])
        if stats:
            print("已写入：%d 部 / %d 集（剧照 %d、NFO %d）备份 %s" % (
                stats["works"], stats["episodes"], stats["thumbs"], stats["nfo"],
                stats.get("backup_dir", "")))
            if stats["errors"]:
                print("写入错误：", json.dumps(stats["errors"], ensure_ascii=False)[:500])
        elif not args.apply:
            print("（dry-run，未写盘）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
