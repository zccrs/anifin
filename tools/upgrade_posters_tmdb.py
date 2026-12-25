#!/usr/bin/env python3
"""按 TMDB 主海报原图升级 builtin_meta 海报（仅低分辨率/缺失时替换）。

- 源：TMDB /images 接口（失败回退条目主页 og:image）-> /t/p/original/<hash>.<ext>
- 目标：builtin_meta/<work path>/poster.webp（保持原始像素，WebP quality 82）
- 可重复执行：只处理当前宽度 < min-width 的作品；已够高清的不重复下载。
- API key 解析顺序：环境变量 ``TMDB_API_KEY`` → ``--config`` / ``ANIFIN_CONFIG``
  / 默认 ``/data/config.json`` 的 ``tmdb.api_key``；key 只用于请求，不进日志。
- 传输统一走 ``tmdb_http``（http.client keep-alive + gzip + 截断校验），
  避免 urllib 的 ``Connection: close`` 被 CloudFront 半途切断。
- PIL 延迟导入：无 Pillow 的环境也能导入本模块做纯逻辑/单测。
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
from pathlib import Path

import tmdb_http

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
TMDB_KEY = ""
DEFAULT_CONFIG = "/data/config.json"
MAX_IMAGE_BYTES = 40 * 1024 * 1024


def _pil():
    """延迟导入 PIL：本机（无 Pillow）也能导入本模块做纯逻辑/单测。"""
    from PIL import Image
    return Image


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


def current_tmdb_key():
    """进程内缓存 key（线程安全），供 api_poster_url 默认使用。"""
    global TMDB_KEY
    if TMDB_KEY:
        return TMDB_KEY
    with _LOCK:
        if not TMDB_KEY:
            TMDB_KEY = tmdb_api_key()
    return TMDB_KEY


def api_poster_url(tid, is_movie=False, key=None):
    """用 TMDB ``/images`` 取原图 URL；无 key 返回空串。"""
    key = (key if key is not None else current_tmdb_key()).strip()
    if not key:
        return ""
    kinds = ["movie", "tv"] if is_movie else ["tv", "movie"]
    for kind in kinds:
        url = f"https://api.themoviedb.org/3/{kind}/{tid}/images?api_key={key}"
        try:
            d = tmdb_http.get_json(url, timeout=20, attempts=2, ua=UA)
        except RuntimeError as exc:
            if "404" not in str(exc):
                log("api_poster_url failed tid=%s kind=%s: %s" % (tid, kind, exc))
            continue
        ps = [p for p in (d.get("posters") or []) if (p.get("width") or 0) >= 600]
        if ps:
            ps.sort(key=lambda p: ((p.get("vote_average") or 0), (p.get("width") or 0)), reverse=True)
            return "https://image.tmdb.org/t/p/original" + ps[0].get("file_path", "")
        return ""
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


def fetch_bytes(url, timeout=35, tries=2):
    """下载原图字节：tmdb_http.get_bytes（http.client + Content-Length 截断校验）。"""
    last = None
    for i in range(max(1, tries)):
        try:
            return tmdb_http.get_bytes(url, timeout=timeout, attempts=1, ua=UA_IMG,
                                       max_bytes=MAX_IMAGE_BYTES)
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


def poster_state(out, min_width, include_missing):
    """判断作品海报是否需要处理，返回 ``(是否纳入, 当前宽度)``。

    - 海报文件不存在：目录下已有 ``poster.jpg`` / ``poster.png`` 时跳过（本工具只维护
      ``poster.webp``，不重复造同款海报）；否则仅当 ``include_missing`` 为真时纳入
      （宽度按 0 记，视为新建）；
    - 海报文件损坏/无法读取：不纳入；
    - 已存在：宽度小于 ``min_width`` 才纳入。
    """
    if not os.path.exists(out):
        d = os.path.dirname(out)
        for other in ("poster.jpg", "poster.png"):
            if os.path.exists(os.path.join(d, other)):
                return (False, 0)
        return (bool(include_missing), 0)
    try:
        with _pil().open(out) as im:
            cw = im.size[0]
    except Exception:
        return (False, 0)
    return (cw < min_width, cw)


def work_task(w, tid):
    path = str(w.get("path") or "")
    out = os.path.join(BM, path, "poster.webp")
    title = str(w.get("title") or "")
    is_movie = str(w.get("library") or "") == "电影"
    try:
        cur_w = 0
        if os.path.exists(out):
            with _pil().open(out) as im:
                cur_w = im.size[0]
        pu = api_poster_url(tid, is_movie)
        if not pu:
            pu = page_poster_url(tid, is_movie)
        if not pu:
            return ("nopage", title, tid, cur_w)
        data = fetch_bytes(pu)
        im = _pil().open(io.BytesIO(data))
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
        return ("created" if not cur_w else "ok", title, tid, cur_w, (nw, nh))
    except Exception as exc:
        return ("err", title, tid, str(exc)[:80])


def main():
    global _LOG
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-width", type=int, default=1000)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--include-missing", action="store_true",
                    help="把完全没有 poster 文件的作品也纳入（默认只升级已有的低分辨率海报）")
    ap.add_argument("--log", default="/home/abc/.hermes/state/poster_upgrade.log")
    ap.add_argument("--config", default="", help="Anifin 配置路径（默认 $ANIFIN_CONFIG 或 /data/config.json）")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(a.log), exist_ok=True)
    _LOG = open(a.log, "a", encoding="utf-8")
    global TMDB_KEY
    TMDB_KEY = tmdb_api_key(a.config or None)
    log(f"START min_width={a.min_width} workers={a.workers} tmdb_key={'yes' if TMDB_KEY else 'no'}")
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = json.load(open(IDS, encoding="utf-8"))
    todo = []
    for w in ws:
        path = str(w.get("path") or "")
        if not path:
            continue
        out = os.path.join(BM, path, "poster.webp")
        need, _cw = poster_state(out, a.min_width, a.include_missing)
        if not need:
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
            if k in ("ok", "created", "err", "small", "nopage"):
                log(f"{k} {r}")
            if n % 50 == 0:
                log(f"progress {n}/{len(todo)} {stats}")
    log(f"DONE {stats}")


if __name__ == "__main__":
    main()
