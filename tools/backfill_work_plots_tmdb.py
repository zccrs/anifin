#!/usr/bin/env python3
"""用 TMDB 整部作品简介（overview）补 catalog 缺失的作品 ``plot``（默认 dry-run）。

- 只处理 catalog 中 ``plot`` 为空/占位、且带 ``tmdb`` id 的作品，已有简介绝不覆盖；
- ``/tv/{id}`` 404 时回退 ``/movie/{id}``（与 ``backfill_rating_tmdb`` 一致）；
- 标题守卫复用 ``backfill_imdb_tmdb.title_ok``（规范化全等，或以 TMDB 总条目名
  为前缀——拆季条目），年份守卫复用 ``backfill_imdb_tmdb.year_guard``；
- 同一 TMDB id 已被其它已有简介的作品占用时跳过（``shared_tmdb_plotted``）：
  拆季条目在 TMDB 只有一个总条目，总简介写进每一部分会重复且张冠李戴；
- 只接受**中文**简介（含汉字且无假名、非占位、>= ``MIN_PLOT_LEN`` 字）；中文为空
  但有英文原文的记 ``needs_translation``，需 ``--translate`` 走
  ``translate_util.Translator``（Hermes 网关 + translation_cache.json）翻译并验收；
- ``--apply`` 写 catalog ``plot``、作品 ``tvshow.nfo`` / ``movie.nfo`` 的
  ``<plot>``（已有非空 ``<plot>`` 不动）与 ``provenance/tmdb_work_plots.json``
  （按 path 去重）；写盘前把 catalog 与改动的 NFO 备份到元数据根目录之外
  ``backfill-work-plots-tmdb-backup-<ts>/``（含 manifest.json，可用 ``--restore``）；
- TMDB key 解析顺序同其它 TMDB 工具（``TMDB_API_KEY`` / ``--config`` /
  ``ANIFIN_CONFIG`` / ``/data/config.json`` 的 ``tmdb.api_key``），不打印不落盘。

用法：
  python3 tools/backfill_work_plots_tmdb.py [--root builtin_meta] \
      [--config /data/config.json] [--limit N] [--workers 4] [--translate] \
      [--apply] [--json]
  python3 tools/backfill_work_plots_tmdb.py --restore <backup_dir>
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import re
import shutil
import sys
import time
import urllib.parse
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_fanart_tmdb import BASE_URL, _detail_names, _get_json  # noqa: E402
from backfill_imdb_tmdb import _year_int, title_ok, year_guard  # noqa: E402
from backfill_rating_bangumi import nfo_for_work  # noqa: E402
from cleanup_placeholder_plots import is_placeholder  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/tmdb_work_plots.json"
SOURCE = "tmdb"
KANA = re.compile(r"[\u3040-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
MIN_PLOT_LEN = 10
MAX_PLOT_LEN = 4000
PLOT_TAG = re.compile(r"<plot>(.*?)</plot>", re.S)


def is_chinese_plot(text) -> bool:
    t = str(text or "").strip()
    return bool(CJK.search(t)) and not KANA.search(t)


def acceptable_plot(text) -> bool:
    t = str(text or "").strip()
    if len(t) < MIN_PLOT_LEN or len(t) > MAX_PLOT_LEN:
        return False
    if is_placeholder(t):
        return False
    return is_chinese_plot(t)


def plot_missing(value) -> bool:
    t = str(value or "").strip()
    return (not t) or is_placeholder(t)


def _retryable(exc) -> bool:
    """网络类抖动可重试；HTTP 404/401 等明确状态不重试。"""
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        if "404" in msg or "401" in msg or "403" in msg:
            return False
        return "request failed" in msg
    return True


def _retrying(get_json, attempts=3, delay=1.0):
    def call(url):
        last = None
        for i in range(attempts):
            try:
                return get_json(url)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if not _retryable(exc) or i == attempts - 1:
                    raise
                time.sleep(delay * (i + 1))
        raise RuntimeError(str(last))
    return call


def fetch_card(tmdb_id, key, get_json=_get_json):
    """返回 {kind, names, seasons, year, overview, overview_en}；tv 404 回退 movie。"""
    get_json = _retrying(get_json)
    q = urllib.parse.quote(str(tmdb_id), safe="")
    for kind in ("tv", "movie"):
        url = "%s/%s/%s?api_key=%s&language=zh-CN" % (BASE_URL, kind, q, key)
        try:
            data = get_json(url)
        except RuntimeError as exc:
            if "404" in str(exc):
                continue
            raise
        if not isinstance(data, dict):
            continue
        seasons = []
        for season in data.get("seasons") or []:
            if not isinstance(season, dict):
                continue
            try:
                num = int(season.get("season_number"))
            except (TypeError, ValueError):
                continue
            try:
                count = int(season.get("episode_count"))
            except (TypeError, ValueError):
                count = None
            seasons.append({"season": num, "year": _year_int(season.get("air_date")),
                            "episodes": count})
        overview = str(data.get("overview") or "").strip()
        overview_en = ""
        if not acceptable_plot(overview):
            url_en = "%s/%s/%s?api_key=%s&language=en-US" % (BASE_URL, kind, q, key)
            try:
                data_en = get_json(url_en)
            except RuntimeError:
                data_en = None
            if isinstance(data_en, dict):
                overview_en = str(data_en.get("overview") or "").strip()
        return {
            "kind": kind,
            "names": _detail_names(data),
            "seasons": seasons,
            "year": _year_int(data.get("first_air_date") or data.get("release_date")),
            "overview": overview,
            "overview_en": overview_en,
        }
    return None


def _item(work, card, plot, translated=False, source_plot=""):
    return {
        "work_id": work.get("id"),
        "title": work.get("title") or "",
        "year": work.get("year") or "",
        "path": str(work.get("path") or "").strip("/"),
        "tmdb": str(work.get("tmdb") or "").strip(),
        "tmdb_type": card.get("kind"),
        "plot": plot,
        "chars": len(plot),
        "translated": bool(translated),
        "source_plot": source_plot or "",
        "source": SOURCE,
    }


def classify(work, card):
    """返回 ('ok'|'needs_translation'|跳过原因, item 或 None)。"""
    if not card:
        return "no_tmdb_entry", None
    if not title_ok(work.get("title") or "", card.get("names") or []):
        return "title_mismatch", None
    if not year_guard(work.get("year"), card):
        return "year_mismatch", None
    if acceptable_plot(card.get("overview")):
        return "ok", _item(work, card, card["overview"])
    if card.get("overview_en"):
        it = _item(work, card, "", source_plot=card["overview_en"])
        return "needs_translation", it
    return "no_overview", None


def collect(root, key, get_json=_get_json, limit=0, workers=4):
    root = Path(root)
    catalog = load_catalog(root)
    works = catalog.get("works") or []
    plotted_tmdb = {}
    for w in works:
        tmdb = str(w.get("tmdb") or "").strip()
        if tmdb and not plot_missing(w.get("plot")):
            plotted_tmdb[tmdb] = str(w.get("title") or "")
    candidates, skipped = [], {}
    for work in works:
        rel = str(work.get("path") or "").strip("/")
        tmdb = str(work.get("tmdb") or "").strip()
        if not rel or not tmdb:
            continue
        if not plot_missing(work.get("plot")):
            continue
        if tmdb in plotted_tmdb:
            # 拆季条目共用 TMDB 总条目：已有任一季简介时不再重复写总简介
            skipped["shared_tmdb_plotted"] = skipped.get("shared_tmdb_plotted", 0) + 1
            continue
        candidates.append((work, rel, tmdb))
    works_missing = len(candidates) + skipped.get("shared_tmdb_plotted", 0)
    if limit and len(candidates) > limit * 4:
        candidates = candidates[:limit * 4]

    def job(item):
        work, rel, tmdb = item
        try:
            return work, rel, tmdb, fetch_card(tmdb, key, get_json=get_json), None
        except Exception as exc:  # noqa: BLE001
            return work, rel, tmdb, None, "%s: %s" % (type(exc).__name__, exc)

    if workers > 1 and len(candidates) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(candidates))) as pool:
            results = list(pool.map(job, candidates))
    else:
        results = [job(item) for item in candidates]

    items, pending, errors = [], [], []
    for work, rel, tmdb, card, err in results:
        if err is not None:
            errors.append({"title": work.get("title"), "tmdb": tmdb, "error": err})
            continue
        if not card:
            skipped["no_tmdb_entry"] = skipped.get("no_tmdb_entry", 0) + 1
            continue
        reason, item = classify(work, card)
        if reason == "needs_translation":
            pending.append(item)
            continue
        if reason != "ok":
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        items.append(item)
        if limit and len(items) >= limit:
            break
    return {
        "items": items,
        "translate_candidates": pending,
        "count": len(items),
        "works_missing": works_missing,
        "skipped": skipped,
        "errors": errors,
    }


def translate_plan(candidates, translator):
    """把 needs_translation 候选交翻译器，返回 (已译 items, 失败标题列表)。"""
    texts = [c["source_plot"] for c in candidates]
    got = translator.translate_many(texts) if texts else {}
    out, failed = [], []
    for c in candidates:
        zh = str(got.get(c["source_plot"]) or "").strip()
        if acceptable_plot(zh):
            out.append(_item(
                {"id": c["work_id"], "title": c["title"], "year": c["year"],
                 "path": c["path"], "tmdb": c["tmdb"]},
                {"kind": c["tmdb_type"]}, zh, translated=True,
                source_plot=c["source_plot"]))
        else:
            failed.append(c["title"])
    return out, failed


def set_nfo_plot_text(text, plot):
    """(新文本, 原因)；已有非空 <plot> 不动。"""
    esc = xml_escape(str(plot))
    m = PLOT_TAG.search(text)
    if m:
        if m.group(1).strip():
            return None, "nfo_has_plot"
        return text[:m.start()] + "<plot>%s</plot>" % esc + text[m.end():], "ok"
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if "</year>" in line:
            indent = line[:len(line) - len(line.lstrip())]
            lines.insert(i + 1, "%s<plot>%s</plot>\n" % (indent, esc))
            return "".join(lines), "ok_ins"
    close = re.search(r"</(tv|movie)>", text)
    if close:
        return (text[:close.start()] + "  <plot>%s</plot>\n" % esc
                + text[close.start():], "ok_ins")
    return text.rstrip("\n") + "\n  <plot>%s</plot>\n" % esc, "ok_ins"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup_paths(root: Path, rel_paths, backup_dir=None):
    """备份 catalog.json.gz 与给定相对路径文件，写 manifest.json。"""
    root = Path(root).resolve()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / ("backfill-work-plots-tmdb-backup-%s" % stamp)
        n = 2
        while backup_dir.exists():
            backup_dir = root.parent / ("backfill-work-plots-tmdb-backup-%s-%d" % (stamp, n))
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    files = []
    if (root / "catalog.json.gz").is_file():
        files.append("catalog.json.gz")
    files.extend(p for p in rel_paths if p not in files)
    rows = []
    for rel in files:
        src = root / rel
        if not src.is_file():
            continue
        dest = backup_dir / "files" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        rows.append({"path": rel, "sha256": _sha256_bytes(dest.read_bytes())})
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "manifest.json").write_text(
        json.dumps({"root": str(root), "backup_dir": str(backup_dir),
                    "files": rows}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")
    return backup_dir


def restore_backup(backup_dir):
    backup_dir = Path(backup_dir).resolve()
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    root = Path(manifest["root"])
    restored = 0
    for row in manifest.get("files") or []:
        src = backup_dir / "files" / row["path"]
        if not src.is_file():
            continue
        dest = root / row["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        restored += 1
    return restored


def apply_items(root, items, backup_dir=None):
    """写回 catalog 与作品 NFO 的 plot（只补空缺），返回统计。"""
    root = Path(root).resolve()
    catalog = load_catalog(root)
    by_path = {str(w.get("path") or "").strip("/"): w for w in catalog.get("works") or []}
    stats = {"catalog": 0, "nfo_written": 0, "nfo_skipped": {}, "applied": [],
             "backup_dir": None}
    nfo_payloads = {}
    for item in items:
        rel = item["path"]
        work = by_path.get(rel)
        if work is None or not plot_missing(work.get("plot")):
            continue
        work["plot"] = item["plot"]
        stats["catalog"] += 1
        nfo = nfo_for_work(root, rel)
        if not nfo:
            stats["nfo_skipped"]["no_nfo"] = stats["nfo_skipped"].get("no_nfo", 0) + 1
        else:
            text = nfo.read_text(encoding="utf-8")
            new_text, reason = set_nfo_plot_text(text, item["plot"])
            if new_text is None:
                stats["nfo_skipped"][reason] = stats["nfo_skipped"].get(reason, 0) + 1
            else:
                nfo_payloads[nfo.relative_to(root)] = new_text
                stats["nfo_written"] += 1
        stats["applied"].append(item)
    if not stats["catalog"]:
        return stats
    stats["backup_dir"] = str(_backup_paths(
        root, [str(p) for p in nfo_payloads], backup_dir=backup_dir))
    save_catalog(root, catalog)
    for rel, text in nfo_payloads.items():
        (root / rel).write_text(text, encoding="utf-8")
    return stats


def merge_provenance(path, items):
    """合并写 provenance（按 path 去重）。"""
    path = Path(path)
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    by_path = {r.get("path"): r for r in rows if isinstance(r, dict) and r.get("path")}
    added = 0
    for item in items:
        row = {
            "path": item["path"],
            "work_id": item.get("work_id"),
            "title": item.get("title"),
            "year": item.get("year") or "",
            "tmdb": int(item["tmdb"]) if str(item["tmdb"]).isdigit() else item.get("tmdb"),
            "tmdb_type": item.get("tmdb_type"),
            "field": "plot",
            "chars": item.get("chars") or len(item.get("plot") or ""),
            "translated": bool(item.get("translated")),
            "source": SOURCE,
        }
        if by_path.get(item["path"]) == row:
            continue
        by_path[item["path"]] = row
        added += 1
    if added:
        out = [by_path[k] for k in sorted(by_path)]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 TMDB overview 补 catalog 缺失的作品 plot")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--translate", action="store_true", help="英文原文走 translate_util 翻译为中文")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", default=None, help="按 backup 目录 manifest.json 还原")
    args = ap.parse_args(argv)

    if args.restore:
        n = restore_backup(args.restore)
        print("已还原 %d 个文件（from %s）" % (n, args.restore))
        return 0

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）",
              file=sys.stderr)
        return 2
    plan = collect(args.root, key, limit=args.limit, workers=args.workers)
    items = list(plan["items"])
    failed_titles = []
    if args.translate and plan["translate_candidates"]:
        from translate_util import Translator
        cache = Path(args.root) / "translation_cache.json"
        translator = Translator(cache_path=cache)
        got, failed_titles = translate_plan(plan["translate_candidates"], translator)
        items.extend(got)
    out = {
        "count": len(items),
        "works_missing": plan["works_missing"],
        "skipped": plan["skipped"],
        "errors": len(plan["errors"]),
        "translate_candidates": len(plan["translate_candidates"]),
        "translated": sum(1 for it in items if it.get("translated")),
        "translate_failed": failed_titles,
        "items": [{"title": it["title"], "year": it["year"], "tmdb": it["tmdb"],
                   "tmdb_type": it["tmdb_type"], "chars": it["chars"],
                   "translated": it["translated"]} for it in items],
    }
    if args.apply and items:
        stats = apply_items(args.root, items)
        out["applied"] = stats["catalog"]
        out["nfo_written"] = stats["nfo_written"]
        out["nfo_skipped"] = stats["nfo_skipped"]
        out["backup_dir"] = stats["backup_dir"]
        out["provenance_added"] = merge_provenance(
            Path(args.root) / PROVENANCE, stats["applied"])
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print("待补 %d 部（缺 plot 且有 tmdb 共 %d 部；跳过 %s；请求错误 %d；待翻译 %d）"
              % (out["count"], out["works_missing"], out["skipped"],
                 out["errors"], out["translate_candidates"]))
        for it in out["items"]:
            print("  %s (%s) tmdb=%s %s → %d 字%s" % (
                it["title"], it["year"], it["tmdb"], it["tmdb_type"], it["chars"],
                "（译）" if it["translated"] else ""))
        if args.apply and items:
            print("已回填 catalog.plot %d 条、NFO %d 个（跳过 %s）、provenance +%d、备份 %s"
                  % (out["applied"], out["nfo_written"], out["nfo_skipped"],
                     out["provenance_added"], out["backup_dir"]))
        if plan["errors"][:10]:
            print("请求错误示例:", plan["errors"][:10])
        print("dry-run，未写盘" if not args.apply else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
