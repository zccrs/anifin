#!/usr/bin/env python3
"""用 AniList 配音演员（characters.voiceActors）补没有 cast.json 的动漫作品。

- 只处理动漫且没有 ``cast.json`` 的作品，不改已有 cast.json；只补有日文配音演员的条目。
- AniList 条目经 media-index ``id-map.json`` 解析：作品 ``tmdb`` 精确相等，或
  ``automation/bangumi-state.json`` 绑定的 Bangumi subject 精确相等（要求
  ``bangumi_confidence`` 为 STRONG/OVERRIDE 或 tmdb 侧 confidence 为
  MAPPED/HIGH/MEDIUM）；同一键映射到多个 AniList 条目时按歧义跳过。
- 演员字段与 Bangumi 同步保持一致：``{"source": "anilist", "subject_id": <anilist_id>,
  "actors": [{"name", "role", "image"}]}``，最多 30 名；头像下载为 WebP
  （最长边 ≤240），存 ``cast/<staff_id>-anilist.webp``。
- ``--apply`` 时合并写 ``provenance/anilist_cast.json``（按 path 去重）。
- 默认 dry-run，``--apply`` 才写盘。

用法：
  python3 tools/backfill_cast_anilist.py [--root builtin_meta] \
      [--media-index /path/to/media-index/data] [--limit N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import hashlib
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENDPOINT = "https://graphql.anilist.co"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
MAX_ACTORS = 30
AVATAR_SIZE = 240
WEBP_QUALITY = 86
BATCH = 25
STRONG_CONF = {"STRONG", "OVERRIDE"}
TMDB_CONF = {"MAPPED", "HIGH", "MEDIUM"}

QUERY = (
    "query($ids:[Int]){Page(perPage:%d){media(id_in:$ids,type:ANIME){"
    "id title{romaji native english}"
    "characters(perPage:25,sort:[ROLE,RELEVANCE,ID]){edges{role "
    "node{id name{full native}} "
    "voiceActors(language:JAPANESE){id name{full native} image{large}}}}}}}"
) % BATCH


def _post_json(payload, timeout=30):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        ENDPOINT, data=body,
        headers={"User-Agent": UA, "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("AniList HTTP %s" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("AniList request failed: %s" % type(exc).__name__) from None


def fetch_media(ids, post_json=None, batch=BATCH):
    """批量取 AniList 条目（返回 {id: media}）。一次失败只影响这一批。"""
    post = post_json or _post_json
    out = {}
    ids = [int(i) for i in ids]
    for i in range(0, len(ids), max(1, batch)):
        chunk = ids[i:i + max(1, batch)]
        data = post({"query": QUERY, "variables": {"ids": chunk}})
        page = ((data or {}).get("data") or {}).get("Page") or {}
        for item in page.get("media") or []:
            if isinstance(item, dict) and item.get("id") is not None:
                out[int(item["id"])] = item
        errors = (data or {}).get("errors")
        if errors:
            raise RuntimeError("AniList errors: %s" % json.dumps(errors, ensure_ascii=False)[:200])
    return out


def load_gzip_json(path):
    return json.loads(gzip.decompress(Path(path).read_bytes()).decode("utf-8"))


def _index_map(entries, field):
    """{值: 唯一 anilist_id 或 None（多条目歧义）}。"""
    out = {}
    for aid, row in (entries or {}).items():
        if not isinstance(row, dict):
            continue
        key = str(row.get(field) or "").strip()
        if not key:
            continue
        aid_i = int(aid) if str(aid).isdigit() else None
        if aid_i is None:
            continue
        val = row.get("bangumi_confidence") if field == "bangumi" else row.get("confidence")
        if field == "bangumi":
            ok = str(val or "") in STRONG_CONF
        else:
            ok = str(val or "") in TMDB_CONF
        if not ok:
            continue
        out[key] = aid_i if key not in out else (
            out[key] if out[key] == aid_i else None)
    return out


def work_subjects(root):
    """work_id → Bangumi subject（automation/bangumi-state.json 的 subjects 是反向表）。"""
    path = Path(root) / "automation" / "bangumi-state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    subs = data.get("subjects") if isinstance(data, dict) else None
    out = {}
    if isinstance(subs, dict):
        for subject, row in subs.items():
            if isinstance(row, dict) and row.get("work_id"):
                out[str(row["work_id"])] = str(subject)
    return out


def collect(root, media_index_dir, catalog=None, limit=0):
    """列出缺 cast.json 且能唯一映射到 AniList 的动漫作品（尚不含演员）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_gzip_json(root / "catalog.json.gz")
    idmap_path = Path(media_index_dir) / "id-map.json"
    try:
        idmap = json.loads(idmap_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        idmap = {}
    by_tmdb = _index_map(idmap, "tmdb")
    by_bgm = _index_map(idmap, "bangumi")
    works_bgm = work_subjects(root)
    candidates = []
    for work in catalog.get("works") or []:
        if (work.get("library") or "动漫") != "动漫":
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel or (root / rel / "cast.json").exists():
            continue
        tmdb = str(work.get("tmdb") or "").strip()
        bgm = works_bgm.get(str(work.get("id") or ""), "")
        aid, via = None, ""
        if tmdb and by_tmdb.get(tmdb):
            aid, via = by_tmdb.get(tmdb), "tmdb"
        if not aid and bgm and by_bgm.get(bgm):
            aid, via = by_bgm.get(bgm), "bangumi"
        if not aid:
            continue
        candidates.append({
            "work_id": work.get("id"), "title": work.get("title"),
            "path": rel, "anilist": int(aid), "via": via,
        })
        if limit and len(candidates) >= limit * 4:
            break
    return candidates, works_bgm


def _name_text(name):
    if isinstance(name, str):
        return name.strip()
    if not isinstance(name, dict):
        return ""
    return str(name.get("native") or name.get("full") or "").strip()


def normalize_actors(media, max_actors=MAX_ACTORS):
    """AniList 条目 → 应用 cast 演员列表（日文声优、按 (name, role) 去重、最多 N 条）。"""
    actors, seen = [], set()
    edges = (((media or {}).get("characters") or {}).get("edges") or [])
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        role = _name_text((edge.get("node") or {}).get("name"))
        if not role:
            continue
        for va in edge.get("voiceActors") or []:
            if not isinstance(va, dict):
                continue
            name = _name_text(va.get("name"))
            if not name:
                continue
            key = (name, role)
            if key in seen:
                continue
            seen.add(key)
            vid = str(va.get("id") or "").strip()
            if not vid.isdigit():
                vid = "h" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]
            rel = "cast/%s-anilist.webp" % vid
            url = str(((va.get("image") or {}).get("large") or "")).strip()
            if url.rsplit("/", 1)[-1].lower() == "default.jpg":
                url = ""  # AniList 的默认占位头像，不当作真人照片
            actors.append({
                "name": name, "role": role,
                "_url": url, "_path": rel,
                "image": ("/api/img?path=" + urllib.parse.quote(rel, safe="")) if url else "",
            })
            if len(actors) >= max_actors:
                return actors
    return actors


def plan(root, media_index_dir, limit=0, catalog=None, post_json=None):
    """解析候选并抓 AniList 条目，返回可写入的 items 与统计。"""
    candidates, _ = collect(root, media_index_dir, catalog=catalog, limit=limit)
    ids = sorted({c["anilist"] for c in candidates})
    media_map = fetch_media(ids, post_json=post_json) if ids else {}
    items, errors = [], []
    for cand in candidates:
        media = media_map.get(cand["anilist"])
        if not media:
            continue
        try:
            # 与 AniList 重建标题比对仅做记录，不做硬门槛（id-map 已是强映射）
            actors = normalize_actors(media)
        except Exception as exc:  # pragma: no cover - defensive
            errors.append({"work": cand["title"], "error": str(exc)})
            continue
        if not actors:
            continue
        item = dict(cand)
        item["actors"] = actors
        items.append(item)
        if limit and len(items) >= limit:
            break
    return {"items": items, "candidates": len(candidates),
            "works_missing_cast": len(candidates), "errors": errors}


def _get_bytes(url, timeout=30, retries=1):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*"})
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(8 * 1024 * 1024 + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
    raise RuntimeError("image download failed: %s" % type(last).__name__) from None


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


def apply_items(root, items, get_bytes=_get_bytes, convert=convert_webp, workers=6):
    """下载头像并写 cast.json；已有 cast.json 不覆盖。"""
    root = Path(root)
    jobs = {}
    for item in items:
        for actor in item["actors"]:
            if actor.get("image") and actor.get("_url") and actor.get("_path"):
                jobs.setdefault(actor["_path"], actor["_url"])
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
        try:
            convert(raw, root / rel)
        except Exception:
            failed.add(rel)
    stats = {"cast_written": 0, "skipped_existing": 0, "images_written": len(downloaded) - len(failed),
             "images_failed": len(failed), "actors": 0}
    for item in items:
        dest_cast = root / item["path"] / "cast.json"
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
        payload = {"source": "anilist", "subject_id": int(item["anilist"]), "actors": actors}
        _write_atomic(dest_cast, (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        stats["cast_written"] += 1
        stats["actors"] += len(actors)
    return stats


def write_provenance(root, items, path=None):
    """合并写入 AniList cast 来源记录（按 path 去重，仅记 source=anilist 的 cast.json）。"""
    root = Path(root)
    dest = Path(path) if path else (root / "provenance" / "anilist_cast.json")
    existing = []
    try:
        existing = json.loads(dest.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        existing = []
    by_path = {row["path"]: row for row in existing if isinstance(row, dict) and row.get("path")}
    for item in items:
        rel = item.get("path")
        if not rel:
            continue
        try:
            payload = json.loads((root / rel / "cast.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("source") != "anilist":
            continue
        actors = payload.get("actors") or []
        if not actors:
            continue
        by_path[rel] = {
            "path": rel, "anilist": int(payload.get("subject_id") or item.get("anilist") or 0),
            "actors": len(actors),
            "with_image": sum(1 for a in actors if isinstance(a, dict) and a.get("image")),
        }
    if by_path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".anifin-tmp")
        tmp.write_text(json.dumps(list(by_path.values()), ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
        os.replace(tmp, dest)
    return len(by_path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--media-index", default=DEFAULT_MEDIA_INDEX)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    res = plan(args.root, args.media_index, limit=args.limit)
    items = res["items"]
    out = {
        "count": len(items),
        "mapped_missing_cast": res["candidates"],
        "errors": len(res["errors"]),
        "items": [{"title": it["title"], "anilist": it["anilist"], "via": it["via"],
                   "actors": len(it["actors"])} for it in items[:50]],
    }
    if args.apply and items:
        out["apply"] = apply_items(args.root, items)
        out["provenance"] = write_provenance(args.root, items)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("缺 cast 且能映射 AniList 的动漫待补：%d 部（已找到日文配音演员 %d 部，candidate %d，错误 %d）%s" % (
            len(items), len(items), res["candidates"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:5]:
            print("  - %s (anilist %s, %s) %d 位演员" % (it["title"], it["anilist"], it["via"], len(it["actors"])))
        if "apply" in out:
            s = out["apply"]
            print("已写入 cast.json %d 部（%d 位演员），新头像 %d 个（失败 %d），跳过 %d 部，provenance 记录 %d 条" % (
                s["cast_written"], s["actors"], s["images_written"], s["images_failed"],
                s["skipped_existing"], out["provenance"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
