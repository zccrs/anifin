#!/usr/bin/env python3
"""为 builtin_meta 动漫作品预生成声优/演员信息：每部作品写 cast.json，并把声优头像
按 Bangumi actor id 全局去重保存到 builtin_meta/cast/<actor_id>.webp。

数据来源：Bangumi API（经实例代理访问，可配置）。匹配规则与 app/bgm.py 保持一致，
存在歧义或搜索不到时跳过，不写错误数据；支持断点续跑与本地请求缓存。
"""
import argparse
import concurrent.futures
import gzip
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META_DIR = os.path.join(BASE, "builtin_meta")
CATALOG = os.path.join(META_DIR, "catalog.json.gz")
CAST_DIR = os.path.join(META_DIR, "cast")
CACHE_DIR = os.environ.get("CHASEANIME_CAST_CACHE") or os.path.expanduser(
    "~/.hermes/cache/scratch/chaseanime_cast_cache")

PROXY_PREFIX = os.environ.get(
    "CHASEANIME_PROXY_PREFIX", "http://169.254.107.18:8080/proxy/1/").strip()
if PROXY_PREFIX and not PROXY_PREFIX.endswith("/"):
    PROXY_PREFIX += "/"
PROXY_AUTH = os.environ.get("CHASEANIME_PROXY_AUTH", "Bearer 475405").strip()
BGM_API = os.environ.get("CHASEANIME_BGM_API", "https://api.bgm.tv").rstrip("/")
UA = "ChaseAnime/1.0 (https://github.com/lazycat)"

MAX_ACTORS = 30
MAX_SIDE = 240
WEBP_QUALITY = 86
MIN_INTERVAL = 0.18          # API 请求全局最小间隔（秒），避免触发 Bangumi 限流
IMG_WORKERS = 16             # 图片 CDN 并发（不参与 API 限流）

_rate_lock = threading.Lock()
_last_request = 0.0
_search_lock = threading.Lock()
_char_lock = threading.Lock()
_img_lock = threading.Lock()
_img_pool = None


def _throttle():
    global _last_request
    with _rate_lock:
        wait = _last_request + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()


def _proxied(url):
    return PROXY_PREFIX + url if PROXY_PREFIX else url


def _open(url, data=None, method="GET", timeout=30, raw=False, headers=None, throttle=True):
    hdr = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hdr.update(headers)
    if PROXY_AUTH:
        hdr["Proxy-Authorization"] = PROXY_AUTH
    if data is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    rq = urllib.request.Request(_proxied(url), data=data, headers=hdr, method=method)
    last = None
    for attempt in range(5):
        if throttle:
            _throttle()
        try:
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                body = r.read()
                if raw:
                    return body
                return json.loads(body)
        except urllib.error.HTTPError as e:  # noqa: PERF203
            last = e
            if e.code in (400, 404):
                break
            wait = 2.0 * (attempt + 1)
            ra = (e.headers or {}).get("Retry-After")
            if ra and ra.isdigit():
                wait = max(wait, min(float(ra), 30.0))
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last if last else RuntimeError("bgm request failed")


def _cache_path(kind, key):
    d = os.path.join(CACHE_DIR, kind)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, hashlib.sha1(key.encode()).hexdigest() + ".json")


def _cache_read(kind, key):
    p = _cache_path(kind, key)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _cache_write(kind, key, value):
    p = _cache_path(kind, key)
    tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        try:
            os.unlink(tmp)
        except OSError:
            pass


def search(keyword, limit=20):
    """Bangumi 条目搜索，返回与 app/bgm.py search() 兼容的简化条目。"""
    key = f"{keyword}\x00{limit}"
    cached = _cache_read("search", key)
    if cached is not None:
        return cached
    with _search_lock:
        cached = _cache_read("search", key)
        if cached is not None:
            return cached
        body = {"keyword": keyword, "filter": {"type": [2]}, "limit": limit}
        d = _open(f"{BGM_API}/v0/search/subjects", data=body, method="POST")
        out = []
        for x in d.get("data") or []:
            r = x.get("rating") or {}
            out.append({
                "id": x.get("id"),
                "name": x.get("name_cn") or x.get("name"),
                "name_origin": x.get("name"),
                "score": r.get("score"),
                "votes": r.get("total"),
                "date": x.get("date"),
            })
        _cache_write("search", key, out)
        return out


def subject_characters(subject_id):
    key = str(subject_id)
    cached = _cache_read("characters", key)
    if cached is not None:
        return cached
    with _char_lock:
        cached = _cache_read("characters", key)
        if cached is not None:
            return cached
        d = _open(f"{BGM_API}/v0/subjects/{key}/characters")
        _cache_write("characters", key, d)
        return d


def match_subject(title, year="", original_title=""):
    """按 app/bgm.py cast_for_work 的规则解析唯一 Bangumi 条目，歧义/未命中返回 (None, reason)。"""
    wanted = {str(x).strip().casefold() for x in (title, original_title) if x}
    matches = {}
    queries = list(dict.fromkeys(x for x in (original_title, title) if x))
    for query in queries:
        try:
            items = search(query, limit=20)
        except Exception as e:  # noqa: BLE001
            return None, f"search_error:{type(e).__name__}"
        for item in items:
            names = {str(item.get(k) or "").strip().casefold() for k in ("name", "name_origin")}
            date = str(item.get("date") or "")
            if wanted.intersection(names) and (not year or date.startswith(str(year))):
                matches[item["id"]] = item
    if len(matches) == 1:
        return next(iter(matches.items())), ""
    if not matches:
        return None, "no_match"
    return None, "ambiguous"


def actor_key(actor):
    aid = actor.get("id")
    if aid:
        return str(aid)
    name = str(actor.get("name") or "").strip()
    return "h" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]


def image_path(actor_id):
    return "/api/img?path=" + urllib.parse.quote(f"cast/{actor_id}.webp", safe="")


def _valid_webp(path):
    if not os.path.isfile(path) or os.path.getsize(path) < 100:
        return False
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_actor_image(actor_id, url):
    """下载并转 WebP，全局去重。返回是否成功。"""
    dst = os.path.join(CAST_DIR, f"{actor_id}.webp")
    with _img_lock:
        if _valid_webp(dst):
            return True
    if not url:
        return False
    try:
        raw = _open(url, raw=True, timeout=40, throttle=False)
        with Image.open(io.BytesIO(raw)) as im0:
            im = im0.convert("RGB")
            if max(im.size) > MAX_SIDE:
                im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "WEBP", quality=WEBP_QUALITY, method=6)
            data = buf.getvalue()
        if len(data) < 100:
            return False
        with _img_lock:
            os.makedirs(CAST_DIR, exist_ok=True)
            if _valid_webp(dst):
                return True
            tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dst)
        return True
    except Exception:  # noqa: BLE001
        return False


def read_original_title(work_dir):
    p = os.path.join(work_dir, "tvshow.nfo")
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"<originaltitle>(.*?)</originaltitle>", txt, re.S)
    return m.group(1).strip() if m else ""


def cast_is_complete(work_dir):
    p = os.path.join(work_dir, "cast.json")
    if not os.path.isfile(p):
        return False
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        actors = d.get("actors")
        if not isinstance(actors, list):
            return False
        for a in actors:
            img = (a or {}).get("image") or ""
            if not img:
                continue
            q = urllib.parse.urlparse(img).query
            rel = (urllib.parse.parse_qs(q).get("path") or [""])[0]
            if not rel or not _valid_webp(os.path.join(META_DIR, rel)):
                return False
        return True
    except Exception:  # noqa: BLE001
        return False


def process_work(task):
    work = task
    work_dir = os.path.join(META_DIR, work["path"])
    result = {"id": work.get("id"), "path": work["path"], "title": work.get("title")}
    if not os.path.isdir(work_dir):
        result["status"] = "skip"
        result["reason"] = "no_dir"
        return result
    if cast_is_complete(work_dir):
        result["status"] = "skip"
        result["reason"] = "done"
        return result

    title = str(work.get("title") or "").strip()
    year = str(work.get("year") or "").strip()
    original_title = read_original_title(work_dir)
    if original_title == title:
        original_title = ""
    try:
        hit, reason = match_subject(title, year, original_title)
    except Exception as e:  # noqa: BLE001
        result["status"] = "skip"
        result["reason"] = f"match_error:{type(e).__name__}"
        return result
    if not hit:
        result["status"] = "skip"
        result["reason"] = reason
        return result
    subject_id, item = hit

    try:
        characters = subject_characters(subject_id)
    except Exception as e:  # noqa: BLE001
        result["status"] = "skip"
        result["reason"] = f"characters_error:{type(e).__name__}"
        return result

    actors, seen, image_jobs = [], set(), []
    for character in characters or []:
        if character.get("type") != 1:
            continue
        role = character.get("name") or ""
        for actor in character.get("actors") or []:
            name = actor.get("name")
            if not name or (name, role) in seen:
                continue
            seen.add((name, role))
            images = actor.get("images") or {}
            src = images.get("medium") or images.get("small") or ""
            aid = actor_key(actor)
            actors.append({"name": name, "role": role, "image": "", "_aid": aid})
            if src:
                image_jobs.append((actors[-1], aid, src))
            if len(actors) >= MAX_ACTORS:
                break
        if len(actors) >= MAX_ACTORS:
            break

    # 图片并行下载（全局去重）；每个 actor 完成后回填 image 字段
    if image_jobs:
        futs = {_img_pool.submit(ensure_actor_image, aid, src): (a, aid)
                for a, aid, src in image_jobs}
        for fut in concurrent.futures.as_completed(futs):
            a, aid = futs[fut]
            try:
                ok = fut.result()
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                a["image"] = image_path(aid)
    for a in actors:
        a.pop("_aid", None)

    if not actors:
        result["status"] = "skip"
        result["reason"] = "no_actors"
        return result

    out = {"source": "bangumi", "subject_id": subject_id, "actors": actors}
    p = os.path.join(work_dir, "cast.json")
    tmp = p + f".{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, p)
    result["status"] = "ok"
    result["actors"] = len(actors)
    result["subject_id"] = subject_id
    return result


def load_targets():
    with gzip.open(CATALOG, "rb") as f:
        data = json.load(f)
    out = []
    for w in data.get("works") or []:
        if w.get("library") != "动漫" or not w.get("path"):
            continue
        out.append(w)
    return out


def main():
    global _img_pool
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    os.makedirs(CACHE_DIR, exist_ok=True)
    targets = load_targets()
    if args.limit:
        # 仅用于调试：优先未完成的
        pending = [w for w in targets if not cast_is_complete(os.path.join(META_DIR, w["path"]))]
        targets = pending[:args.limit]
    print(f"targets={len(targets)} workers={args.workers} cache={CACHE_DIR}", flush=True)

    results_path = os.path.join(CACHE_DIR, "results.jsonl")
    done = 0
    counts = {}
    ok = 0
    lock = threading.Lock()

    def _run(w):
        nonlocal done, ok
        try:
            r = process_work(w)
        except Exception as e:  # noqa: BLE001
            r = {"id": w.get("id"), "path": w.get("path"), "title": w.get("title"),
                 "status": "skip", "reason": f"error:{type(e).__name__}:{e}"}
        with lock:
            done += 1
            key = r.get("reason") or r.get("status")
            counts[key] = counts.get(key, 0) + 1
            if r.get("status") == "ok":
                ok += 1
            with open(results_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            if done % 25 == 0 or done == len(targets):
                print(f"[{done}/{len(targets)}] ok={ok} stats={counts}", flush=True)
        return r

    _img_pool = concurrent.futures.ThreadPoolExecutor(max_workers=IMG_WORKERS)
    try:
        if args.workers <= 1:
            for w in targets:
                _run(w)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
                list(ex.map(_run, targets))
    finally:
        _img_pool.shutdown(wait=True, cancel_futures=True)

    print(f"DONE ok={ok} stats={json.dumps(counts, ensure_ascii=False)}", flush=True)


if __name__ == "__main__":
    main()
