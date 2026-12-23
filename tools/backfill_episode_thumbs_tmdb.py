#!/usr/bin/env python3
"""用 TMDB 分集剧照（still_path）补 catalog 缺失的分集缩略图。

- 只处理已有 ``tmdb`` id、对应分集缺 ``thumb`` 且本地有分集 NFO 的作品；
- 不按「作品季号 == TMDB 季号」硬套：先取 TMDB 剧集详情，用分集播出日期
  （``aired`` ↔ ``air_date``）匹配出对应的 TMDB 季，再逐集匹配——
  分季拆播（如 Part 2、第 N 季）会自动落到正确的 TMDB 季；
- 只有存在播出日期佐证（至少 1 集日期完全相同）才采用整季，避免张冠李戴；
  同一日期多集同时放出且集数相等时按集号顺序对应；
- 下载 ``w1280`` 剧照转 WebP（宽 ≤1280、quality 78），命名为
  ``<分集 NFO 主干>-thumb.webp``，回填 ``catalog.thumb``，已有 thumb 不覆盖；
- 默认 dry-run，``--apply`` 才写盘。API key 解析顺序与其它 TMDB 工具一致
  （``TMDB_API_KEY`` → ``--config`` / ``ANIFIN_CONFIG`` / ``/data/config.json``），
  不在日志或文件中输出 key。

用法：
  python3 tools/backfill_episode_thumbs_tmdb.py [--root builtin_meta] \
      [--config /data/config.json] [--limit N] [--workers 4] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402

BASE_URL = "https://api.themoviedb.org/3"
IMAGE_URL = "https://image.tmdb.org/t/p/w1280"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_CONFIG = "/data/config.json"
MAX_WIDTH = 1280
QUALITY = 78
MAX_BYTES = 15 * 1024 * 1024


def _get_json(url, timeout=25):
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError("TMDB HTTP %s" % exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise RuntimeError("TMDB request failed: %s" % type(last_err).__name__)


def _get_bytes(url, timeout=30):
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("image too large")
            return data
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise RuntimeError("image download failed: %s" % type(last_err).__name__)


def fetch_detail(tmdb_id, key, get_json=_get_json):
    url = "%s/tv/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""), key)
    return get_json(url)


def fetch_season(tmdb_id, season_no, key, get_json=_get_json):
    url = "%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""),
        urllib.parse.quote(str(season_no), safe=""), key)
    return get_json(url)


def parse_episodes(payload):
    """TMDB season payload → [(ep, air_date, still_path)]（按集号排序）。"""
    out = []
    for ep in (payload or {}).get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        try:
            ep_no = int(ep.get("episode_number"))
        except (TypeError, ValueError):
            continue
        out.append((
            ep_no,
            str(ep.get("air_date") or "").strip()[:10],
            str(ep.get("still_path") or "").strip(),
        ))
    out.sort(key=lambda x: x[0])
    return out


def catalog_season_episodes(season):
    """catalog 季 → [(ep, aired, missing_thumb)]。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            ep_no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        out.append((ep_no, str(ep.get("aired") or "").strip()[:10],
                    not (ep.get("thumb") or "").strip()))
    return out


def _season_year(meta):
    return str(meta.get("air_date") or "")[:4]


def candidate_seasons(detail, cat_eps, cat_season_no, max_seasons=6):
    """从 TMDB 详情里挑出值得请求的季（按年份/集数/季号近似排序）。"""
    years = {d[:4] for _, d, _ in cat_eps if d[:4].isdigit()}
    total = len(cat_eps)
    rows = []
    for item in (detail or {}).get("seasons") or []:
        if not isinstance(item, dict):
            continue
        try:
            no = int(item.get("season_number"))
        except (TypeError, ValueError):
            continue
        if no == 0 and cat_season_no != 0:
            continue
        year = _season_year(item)
        score = 0
        if year and year in years:
            score += 4
        try:
            if int(item.get("episode_count") or 0) == total:
                score += 2
        except (TypeError, ValueError):
            pass
        if no == cat_season_no:
            score += 1
        rows.append((score, no))
    rows.sort(key=lambda x: (-x[0], x[1]))
    return [no for _, no in rows[:max_seasons]]


def choose_tmdb_season(cat_eps, season_payloads, cat_season_no):
    """给定若干 TMDB 季（含分集），选出与 catalog 季播出日期最吻合的一季。

    返回 (tmdb_season_no, tmdb_eps) 或 None；没有任何日期吻合则放弃。
    season_payloads: {tmdb_season_no: [(ep, air_date, still_path), ...]}
    """
    cat_dates = {d for _, d, _ in cat_eps if d}
    missing = {(ep, d) for ep, d, miss in cat_eps if miss}
    best = None
    for no, teps in season_payloads.items():
        tdates = {d for _, d, _ in teps if d}
        match = sum(1 for _, d, _ in cat_eps if d and d in tdates)
        if match == 0:
            continue
        exact = sum(1 for _, d in missing if d and d in tdates)
        equal = 1 if len(teps) == len(cat_eps) else 0
        same = 1 if int(no) == int(cat_season_no) else 0
        score = (match, exact, equal, same)
        if best is None or score > best[0]:
            best = (score, no, teps)
    if best is None:
        return None
    return best[1], best[2]


def map_missing_thumbs(cat_eps, tmdb_eps):
    """把 catalog 缺 thumb 的集映射到 TMDB 剧照路径，返回 {ep: still_path}。"""
    if not tmdb_eps:
        return {}
    by_date = defaultdict(list)
    by_ep = {}
    for ep, air, still in tmdb_eps:
        by_ep[ep] = still
        if air:
            by_date[air].append((ep, still))
    equal_count = len(tmdb_eps) == len(cat_eps)
    out = {}
    for ep, aired, missing in cat_eps:
        if not missing:
            continue
        still = None
        if aired and aired in by_date:
            cands = by_date[aired]
            if len(cands) == 1:
                still = cands[0][1]
            elif equal_count:
                still = by_ep.get(ep)
        elif not aired and equal_count:
            still = by_ep.get(ep)
        if still:
            out[ep] = still
    return out


def collect(root, key, catalog=None, limit=0, workers=4, detail_fn=None, season_fn=None):
    """扫描 catalog，返回可补分集剧照条目（不下载、不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    detail_fn = detail_fn or (lambda tid: fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))

    works = []
    for work in catalog.get("works") or []:
        tmdb = str(work.get("tmdb") or "").strip()
        if not tmdb:
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel:
            continue
        seasons = []
        for season in work.get("seasons") or []:
            try:
                sn = int(season.get("season") or 1)
            except (TypeError, ValueError):
                continue
            eps = catalog_season_episodes(season)
            if any(miss for _, _, miss in eps):
                seasons.append((sn, eps))
        if seasons:
            works.append((work, rel, tmdb, seasons))
    if limit and len(works) > limit:
        works = works[:limit]

    def process(item):
        work, rel, tmdb, seasons = item
        try:
            detail = detail_fn(tmdb)
        except RuntimeError as exc:
            # 404 = 该 id 是电影/无 TV 条目（没有分季剧照），不算失败
            if "404" in str(exc):
                return None, []
            return None, [{"work": work.get("title"), "error": str(exc)}]
        items, errors = [], []
        for sn, eps in seasons:
            cand_nos = candidate_seasons(detail, eps, sn)
            payloads = {}
            for sno in cand_nos:
                try:
                    payloads[sno] = parse_episodes(season_fn(tmdb, sno))
                except RuntimeError as exc:
                    errors.append({"work": work.get("title"), "season": sn,
                                   "tmdb_season": sno, "error": str(exc)})
            picked = choose_tmdb_season(eps, payloads, sn)
            if picked is None:
                continue
            tno, teps = picked
            mapping = map_missing_thumbs(eps, teps)
            for ep_no, still in sorted(mapping.items()):
                nfo = find_meta_nfo(root / rel, sn, ep_no)
                if nfo is None:
                    continue
                dest = nfo.with_name(nfo.stem + "-thumb.webp")
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "still": still,
                    "dest": str(dest),
                    "thumb": "Season %02d/%s" % (sn, dest.name),
                })
        return items, errors

    results = []
    if workers > 1 and len(works) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(works))) as ex:
            results = list(ex.map(process, works))
    else:
        results = [process(item) for item in works]

    items, errors = [], []
    for got, errs in results:
        items.extend(got or [])
        errors.extend(errs)
    return {"items": items, "count": len(items), "errors": errors, "works": len(works)}


def convert_bytes_to_webp(data, dest, max_width=MAX_WIDTH, quality=QUALITY):
    """把下载到的 JPEG/PNG 字节转为 WebP 原子写入；无 Pillow 时退回 ffmpeg。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".anifin-tmp")
    try:
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if Image is not None:
            with Image.open(io.BytesIO(data)) as im:
                im.load()
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                if im.width > max_width:
                    im = im.resize(
                        (max_width, max(1, int(im.height * max_width / im.width))),
                        Image.LANCZOS)
                im.save(tmp, "WEBP", quality=quality, method=4)
        else:
            with tempfile.NamedTemporaryFile(
                    prefix="anifin-thumb-", suffix=".img", delete=False) as fh:
                fh.write(data)
                src = fh.name
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                     "-vf", "scale='min(%d,iw)':-2" % max_width,
                     "-c:v", "libwebp", "-quality", str(quality), "-f", "webp", str(tmp)],
                    check=True, capture_output=True)
            finally:
                try:
                    os.unlink(src)
                except OSError:
                    pass
        if not tmp.is_file() or tmp.stat().st_size < 100:
            raise RuntimeError("converted webp missing or too small")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def download_still(still, get_bytes=_get_bytes):
    url = IMAGE_URL + (still if still.startswith("/") else "/" + still)
    data = get_bytes(url)
    if len(data) < 100 or not (
            data[:2] == b"\xff\xd8" or data[:8] == b"\x89PNG\r\n\x1a\n"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        raise RuntimeError("downloaded still is not a valid image")
    return data


def apply_all(root, items, catalog, download_fn=None, convert_fn=None):
    """下载/转换剧照并回填 catalog.thumb，返回统计（不覆盖已有 thumb）。"""
    download_fn = download_fn or download_still
    convert_fn = convert_fn or convert_bytes_to_webp
    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work
    written = reused = updated = 0
    errors = []
    for item in items:
        dest = Path(item["dest"])
        try:
            if dest.is_file() and dest.stat().st_size > 0:
                reused += 1
            else:
                data = download_fn(item["still"])
                convert_fn(data, dest)
                written += 1
        except Exception as exc:  # noqa: BLE001
            errors.append({"work": item.get("work"), "season": item.get("season"),
                           "episode": item.get("episode"), "error": str(exc)})
            continue
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        for season in work.get("seasons") or []:
            if int(season.get("season") or 1) != int(item["season"]):
                continue
            for ep in season.get("episodes") or []:
                try:
                    eno = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                if eno == int(item["episode"]) and not (ep.get("thumb") or "").strip():
                    ep["thumb"] = item["thumb"]
                    updated += 1
    if updated:
        save_catalog(Path(root), catalog)
    return {"written": written, "reused": reused, "updated_fields": updated,
            "errors": errors}


def merge_provenance(path, root, items):
    """把本轮补齐记录合并进 provenance JSON（按 path/season/episode 去重）。"""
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
        rows.append({
            "path": item.get("work_path"),
            "tmdb": int(item["tmdb"]) if str(item.get("tmdb", "")).isdigit() else item.get("tmdb"),
            "season": item.get("season"),
            "episode": item.get("episode"),
            "tmdb_season": item.get("tmdb_season"),
            "still": item.get("still"),
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None)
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
    res = collect(root, key, limit=args.limit, workers=args.workers)
    items = res["items"]
    if args.json:
        print(json.dumps({"count": len(items), "works": res["works"],
                          "errors": res["errors"][:50], "items": items[:50]},
                         ensure_ascii=False, indent=2))
    else:
        print("待补分集剧照 %d 集（扫描 %d 部，请求错误 %d）%s" % (
            len(items), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:8]:
            print("  - %s S%02dE%02d tmdb S%02d %s" % (
                it["work"], it["season"], it["episode"], it["tmdb_season"], it["still"]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        stats = apply_all(root, items, catalog)
        prov = root / "provenance" / "tmdb_episode_thumbs.json"
        added = merge_provenance(prov, root, items)
        print("已写入剧照 %d 张（复用已有 %d 张），回填 catalog.thumb %d 条，provenance +%d，失败 %d" % (
            stats["written"], stats["reused"], stats["updated_fields"], added,
            len(stats["errors"])))
        for err in stats["errors"][:10]:
            print("  ! %s S%02dE%02d: %s" % (
                err.get("work"), int(err.get("season") or 0), int(err.get("episode") or 0),
                err.get("error")))
        if stats["errors"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
