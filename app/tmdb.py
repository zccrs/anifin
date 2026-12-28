"""TMDB HTTP 客户端（回填/工具可选通过 TMDB_API_KEY 环境变量访问 API）。"""
import timing
import gzip
import http.client
import json, time, urllib.parse

TMDB = "https://api.themoviedb.org/3"

# 传输层实测（2026-12-25）：urllib 会强制发 ``Connection: close``，经 CloudFront 的
# 分块响应常被中途截断（大一点的 tv detail 3/3 报 IncompleteRead）。改用
# http.client 保持 keep-alive，并带 Accept-Encoding: gzip（本地解压），同一响应稳定 200。
TRANSIENT = (OSError, http.client.HTTPException, EOFError)


def _fetch_json(url, timeout, attempts=2):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if not host:
        raise ValueError("invalid URL")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    headers = {"Accept": "application/json", "User-Agent": "ChaseAnime/1.0",
               "Accept-Encoding": "gzip"}
    last = None
    for attempt in range(max(1, int(attempts))):
        conn = None
        try:
            if parts.scheme == "http":
                conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
            else:
                conn = http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout)
            conn.request("GET", target, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            enc = (resp.getheader("Content-Encoding") or "").lower()
            status = resp.status
            if status != 200:
                raise RuntimeError("TMDB HTTP %s" % status)
            if "gzip" in enc:
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", "replace") or "{}")
        except TRANSIENT as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise RuntimeError("request failed: %s" % type(last).__name__)


def _get(url, timeout=None):
    return _fetch_json(url, timeout or timing.seconds("search_seconds"))
