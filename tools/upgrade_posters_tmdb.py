#!/usr/bin/env python3
"""按 TMDB 主海报原图升级 builtin_meta 海报（仅低分辨率/缺失时替换）。

- 源：TMDB 条目主页 og:image 中的海报 path -> /t/p/original/<hash>.<ext>
- 目标：builtin_meta/<work path>/poster.webp（保持原始像素，WebP quality 82）
- 可重复执行：只处理当前宽度 < min-width 的作品；已够高清的不重复下载。
"""
import argparse
import concurrent.futures as cf
import gzip
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
IDS = f"{BM}/tmdb_ids.json"
PROXY = "http://b4a8ca:475405@169.254.107.18:8080/proxy/1"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
UA_IMG = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
_LOCK = threading.Lock()
_LOG = None
TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()


def api_poster_url(tid, is_movie=False):
    if not TMDB_KEY:
        return ""
    kinds = ["movie", "tv"] if is_movie else ["tv", "movie"]
    for kind in kinds:
        url = f"https://api.themoviedb.org/3/{kind}/{tid}/images?api_key={TMDB_KEY}"
        for i in range(3):
            try:
                rq = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(rq, timeout=20) as r:
                    d = json.loads(r.read())
                ps = [p for p in (d.get("posters") or []) if (p.get("width") or 0) >= 600]
                if ps:
                    ps.sort(key=lambda p: ((p.get("vote_average") or 0), (p.get("width") or 0)), reverse=True)
                    return "https://image.tmdb.org/t/p/original" + ps[0].get("file_path", "")
                return ""
            except Exception:
                time.sleep(0.8 + i)
    return ""


def log(msg):
    line = f"[{time.strftime('%F %T')}] {msg}"
    print(line, flush=True)
    if _LOG:
        try:
            _LOG.write(line + "\n")
            _LOG.flush()
        except Exception:
            pass


def curl_get(url, timeout=25, tries=3):
    for i in range(tries):
        try:
            p = subprocess.run(
                ["curl", "-sL", "--compressed", "-m", str(timeout), "-A", UA, url],
                capture_output=True, timeout=timeout + 5)
            if p.stdout:
                return p.stdout.decode("utf-8", "replace")
        except Exception:
            pass
        try:
            p = subprocess.run(
                ["curl", "-sL", "--compressed", "-m", str(timeout), "-A", UA,
                 "-x", PROXY, url],
                capture_output=True, timeout=timeout + 5)
            if p.stdout:
                return p.stdout.decode("utf-8", "replace")
        except Exception:
            pass
        time.sleep(0.8 + i)
    return ""


def fetch_bytes(url, timeout=35, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA_IMG, "Referer": "https://www.themoviedb.org/"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:
            last = exc
            time.sleep(1.0 + i * 1.5)
    raise last or RuntimeError("download failed")


def page_poster_url(tid, is_movie=False):
    kinds = ["movie", "tv"] if is_movie else ["tv", "movie"]
    for kind in kinds:
        html = curl_get(f"https://www.themoviedb.org/{kind}/{tid}?language=zh-CN")
        if not html:
            continue
        m = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html)
        url = m.group(1) if m else ""
        if not url:
            m = re.search(r'https://media\.themoviedb\.org/t/p/w500/[^"\s]+', html)
            url = m.group(0) if m else ""
        if not url:
            continue
        m = re.search(r"/t/p/[^/]+/([^/\"?]+)", url)
        if not m:
            continue
        fn = m.group(1)
        return "https://image.tmdb.org/t/p/original/" + fn
    return ""


def work_task(w, tid):
    path = str(w.get("path") or "")
    out = os.path.join(BM, path, "poster.webp")
    title = str(w.get("title") or "")
    is_movie = str(w.get("library") or "") == "电影"
    try:
        cur_w = 0
        if os.path.exists(out):
            with Image.open(out) as im:
                cur_w = im.size[0]
        pu = api_poster_url(tid, is_movie)
        if not pu:
            pu = page_poster_url(tid, is_movie)
        if not pu:
            return ("nopage", title, tid, cur_w)
        data = fetch_bytes(pu)
        im = Image.open(io.BytesIO(data))
        nw, nh = im.size
        if nw < 600 or nh < 600:
            return ("small", title, tid, cur_w, (nw, nh))
        if cur_w and nw <= cur_w * 1.05:
            return ("skip", title, tid, cur_w, (nw, nh))
        rgb = im.convert("RGB")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        rgb.save(tmp, "WEBP", quality=82, method=6)
        os.replace(tmp, out)
        im.close(); rgb.close()
        return ("ok", title, tid, cur_w, (nw, nh))
    except Exception as exc:
        return ("err", title, tid, str(exc)[:80])


def main():
    global _LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-width", type=int, default=1000)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--log", default="/home/abc/.hermes/state/poster_upgrade.log")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(a.log), exist_ok=True)
    _LOG = open(a.log, "a", encoding="utf-8")
    log(f"START min_width={a.min_width} workers={a.workers}")
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = json.load(open(IDS, encoding="utf-8"))
    todo = []
    for w in ws:
        path = str(w.get("path") or "")
        out = os.path.join(BM, path, "poster.webp")
        if not path or not os.path.exists(out):
            continue
        try:
            with Image.open(out) as im:
                cw = im.size[0]
        except Exception:
            continue
        if cw >= a.min_width:
            continue
        tid = str((ids.get(w.get("id")) or {}).get("tmdb") or w.get("tmdb") or "")
        if not tid.isdigit():
            continue
        todo.append((w, tid))
    if a.limit:
        todo = todo[:a.limit]
    log(f"todo {len(todo)} works")
    stats = {}
    n = 0
    with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = [ex.submit(work_task, w, tid) for w, tid in todo]
        for fut in cf.as_completed(futs):
            r = fut.result()
            n += 1
            k = r[0]
            stats[k] = stats.get(k, 0) + 1
            if k in ("ok", "err", "small", "nopage"):
                log(f"{k} {r}")
            if n % 50 == 0:
                log(f"progress {n}/{len(todo)} {stats}")
    log(f"DONE {stats}")


if __name__ == "__main__":
    main()
