#!/usr/bin/env python3
"""用 TMDB 配音演员（aggregate_credits）补没有 cast.json 的动漫作品。

- 只处理动漫且没有 ``cast.json`` 的作品，不改已有 cast.json。
- 演员字段与 Bangumi 同步保持一致：``{"source": "tmdb", "subject_id": <tmdb>,
  "actors": [{"name", "role", "image"}]}``，最多 30 名。
- 头像下载为 WebP（最长边 ≤240），存 ``cast/<person_id>-tmdb.webp``，
  ``image`` 指 ``/api/img?path=cast%2F<person_id>-tmdb.webp``。
- API key 按顺序解析：环境变量 ``TMDB_API_KEY`` → ``--config`` / 环境变量
  ``ANIFIN_CONFIG`` / 默认 ``/data/config.json`` 中的 ``tmdb.api_key``。
  key 只用于请求，不写入日志、输出或元数据文件。
- ``--apply`` 时同步合并写 ``provenance/tmdb_cast.json``（path/tmdb/actors/with_image，按 path 去重）。
- 默认 dry-run，``--apply`` 才写盘。

用法：
  python3 tools/backfill_cast_tmdb.py [--root builtin_meta] [--config /data/config.json] \
      [--limit N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import hashlib
import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "https://api.themoviedb.org/3"
IMAGE_URL = "https://image.tmdb.org/t/p/w185"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_CONFIG = "/data/config.json"
MAX_ACTORS = 30
AVATAR_SIZE = 240
WEBP_QUALITY = 86


def tmdb_api_key(config_path=None, config_env=None):
    """解析 TMDB API key（只返回值，不打印/记录）。"""
    key = (os.environ.get("TMDB_API_KEY") or "").strip()
    if key:
        return key
    candidates = []
    if config_path:
        candidates.append(str(config_path))
    if config_env:
        candidates.append(str(config_env))
    if not candidates:
        env_cfg = (os.environ.get("ANIFIN_CONFIG") or "").strip()
        if env_cfg:
            candidates.append(env_cfg)
        candidates.append(DEFAULT_CONFIG)
    for path in candidates:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        val = ((data or {}).get("tmdb") or {}).get("api_key")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("TMDB HTTP %s" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("TMDB request failed: %s" % type(exc).__name__) from None


def _get_bytes(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(8 * 1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("image download failed: %s" % type(exc).__name__) from None


def fetch_credits(tmdb_id, key, get_json=_get_json):
    """先按 tv 取 aggregate_credits，404 再按 movie 试。无演员返回 []。"""
    last_err = None
    for kind in ("tv", "movie"):
        url = "%s/%s/%s/aggregate_credits?api_key=%s&language=zh-CN" % (
            BASE_URL, kind, urllib.parse.quote(str(tmdb_id), safe=""), key)
        try:
            data = get_json(url)
        except RuntimeError as exc:
            last_err = exc
            if "404" in str(exc):
                continue
            raise
        cast = data.get("cast") if isinstance(data, dict) else None
        if cast:
            return cast
    if last_err is not None:
        return []
    return []


def _actor_pid(person):
    pid = str(person.get("id") or "").strip()
    if pid.isdigit():
        return pid
    name = str(person.get("name") or "")
    return "h" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]


def _role_of(person):
    for role in person.get("roles") or []:
        if isinstance(role, dict) and str(role.get("character") or "").strip():
            text = str(role.get("character")).strip()
            return re.sub(r"\s*\((?:voice|va|vocal)\)\s*$", "", text, flags=re.I)
    text = str(person.get("character") or "").strip()
    return re.sub(r"\s*\((?:voice|va|vocal)\)\s*$", "", text, flags=re.I)


def normalize_cast(cast, max_actors=MAX_ACTORS):
    """TMDB cast → 应用 cast.json 演员列表（去重、保留 TMDB 顺序、最多 N 条）。"""
    actors, seen = [], set()
    for person in cast or []:
        if not isinstance(person, dict):
            continue
        name = str(person.get("name") or "").strip()
        if not name:
            continue
        role = _role_of(person)
        dedupe = (name, role)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        pid = _actor_pid(person)
        profile = str(person.get("profile_path") or "").strip()
        rel = "cast/%s-tmdb.webp" % pid
        actors.append({
            "name": name,
            "role": role,
            "profile_path": profile,
            "_path": rel,
            "image": ("/api/img?path=" + urllib.parse.quote(rel, safe="")) if profile else "",
        })
        if len(actors) >= max_actors:
            break
    return actors


def load_catalog(root):
    return json.loads(gzip.decompress((Path(root) / "catalog.json.gz").read_bytes()))


def collect(root, key, credits_fn=None, catalog=None, limit=0, workers=8):
    """列出缺 cast.json 且有 TMDB 演员可补的动漫作品（并行请求 TMDB）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    credits_fn = credits_fn or (lambda tid: fetch_credits(tid, key))
    candidates = []
    for work in catalog.get("works") or []:
        if (work.get("library") or "动漫") != "动漫":
            continue
        rel = str(work.get("path") or "").strip("/")
        tmdb = str(work.get("tmdb") or "").strip()
        if not rel or not tmdb:
            continue
        if (root / rel / "cast.json").exists():
            continue
        candidates.append((work, rel, tmdb))
    works_missing = len(candidates)
    if limit and len(candidates) > limit * 4 and workers > 1:
        candidates = candidates[:limit * 4]

    def fetch(item):
        work, rel, tmdb = item
        try:
            return work, rel, tmdb, credits_fn(tmdb), None
        except RuntimeError as exc:
            return work, rel, tmdb, None, str(exc)

    results = []
    if workers > 1 and len(candidates) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(candidates))) as ex:
            results = list(ex.map(fetch, candidates))
    else:
        results = [fetch(item) for item in candidates]
    items, errors = [], []
    for work, rel, tmdb, cast, err in results:
        if err is not None:
            errors.append({"work": work.get("title"), "error": err})
            continue
        actors = normalize_cast(cast)
        if not actors:
            continue
        items.append({
            "work_id": work.get("id"),
            "title": work.get("title"),
            "path": rel,
            "tmdb": tmdb,
            "actors": actors,
        })
        if limit and len(items) >= limit:
            break
    return {"items": items, "count": len(items), "works_missing": works_missing,
            "errors": errors}


def convert_webp(raw, dest, max_size=AVATAR_SIZE, quality=WEBP_QUALITY):
    from PIL import Image  # 延迟导入：dry-run / 单测不需要 Pillow
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    if max(im.size) > max_size:
        im.thumbnail((max_size, max_size))
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=quality)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".anifin-tmp")
    tmp.write_bytes(buf.getvalue())
    os.replace(tmp, dest)


def _write_atomic(dest, data):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".anifin-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def apply_items(root, items, key, get_bytes=_get_bytes, convert=convert_webp, workers=8):
    root = Path(root)
    jobs = {}
    for item in items:
        for actor in item["actors"]:
            if actor.get("image") and actor.get("profile_path"):
                jobs.setdefault(actor["_path"], IMAGE_URL + actor["profile_path"])
    # 先下载头像（已存在的复用）
    pending = {rel: url for rel, url in jobs.items() if not (root / rel).exists()}
    downloaded, failed = {}, set()
    if pending:
        def work(pair):
            rel, url = pair
            try:
                return rel, get_bytes(url)
            except RuntimeError:
                return rel, None
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for rel, raw in ex.map(work, pending.items()):
                if raw:
                    downloaded[rel] = raw
                else:
                    failed.add(rel)
    for rel, raw in downloaded.items():
        convert(raw, root / rel)
    stats = {"cast_written": 0, "skipped_existing": 0, "images_written": 0,
             "images_failed": 0, "actors": 0}
    for item in items:
        rel_work = root / item["path"]
        dest_cast = rel_work / "cast.json"
        if dest_cast.exists():
            stats["skipped_existing"] += 1
            continue
        actors = []
        for actor in item["actors"]:
            image = actor.get("image") or ""
            if image and (actor.get("_path") in failed or not (root / actor["_path"]).exists()):
                image = ""
            actors.append({"name": actor["name"], "role": actor["role"], "image": image})
        if not actors:
            continue
        payload = {"source": "tmdb", "subject_id": int(item["tmdb"]), "actors": actors}
        _write_atomic(dest_cast, (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        stats["cast_written"] += 1
        stats["actors"] += len(actors)
    stats["images_written"] = len(downloaded)
    stats["images_failed"] = len(failed)
    return stats


def write_provenance(root, items, path=None):
    """合并写入 TMDB cast 来源记录（按 path 去重，仅记 source=tmdb 的 cast.json）。"""
    root = Path(root)
    dest = Path(path) if path else (root / "provenance" / "tmdb_cast.json")
    existing = []
    try:
        existing = json.loads(dest.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        existing = []
    by_path = {}
    for row in existing:
        if isinstance(row, dict) and row.get("path"):
            by_path[row["path"]] = row
    added = 0
    for item in items:
        rel = item.get("path")
        if not rel:
            continue
        dest_cast = root / rel / "cast.json"
        try:
            payload = json.loads(dest_cast.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("source") != "tmdb":
            continue
        actors = payload.get("actors") or []
        if not actors:
            continue
        tmdb = str(payload.get("subject_id") or item.get("tmdb") or "")
        row = {
            "path": rel,
            "tmdb": int(tmdb) if tmdb.isdigit() else tmdb,
            "actors": len(actors),
            "with_image": sum(1 for a in actors if isinstance(a, dict) and a.get("image")),
        }
        if by_path.get(rel) != row:
            added += 1
        by_path[rel] = row
    if by_path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload_text = json.dumps(list(by_path.values()), ensure_ascii=False, indent=1)
        tmp = dest.with_name(dest.name + ".anifin-tmp")
        tmp.write_text(payload_text, encoding="utf-8")
        os.replace(tmp, dest)
    return len(by_path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）")
        return 2
    plan = collect(args.root, key, limit=args.limit)
    items = plan["items"]
    out = {
        "count": len(items),
        "works_missing_cast": plan["works_missing"],
        "errors": len(plan["errors"]),
        "items": [{"title": it["title"], "tmdb": it["tmdb"],
                   "actors": len(it["actors"])} for it in items[:50]],
    }
    if args.apply and items:
        stats = apply_items(args.root, items, key)
        out["apply"] = stats
        out["provenance"] = write_provenance(args.root, items)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("缺 cast 的动漫（带 TMDB）待补：%d 部（缺 cast 且有 tmdb 共 %d 部，错误 %d）%s" % (
            len(items), plan["works_missing"], len(plan["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:5]:
            print("  - %s (tmdb %s) %d 位演员" % (it["title"], it["tmdb"], len(it["actors"])))
        if "apply" in out:
            s = out["apply"]
            print("已写入 cast.json %d 部（%d 位演员），新头像 %d 个（失败 %d），跳过 %d 部，provenance 记录 %d 条" % (
                s["cast_written"], s["actors"], s["images_written"], s["images_failed"], s["skipped_existing"],
                out["provenance"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
