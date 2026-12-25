#!/usr/bin/env python3
"""TMDB JSON 拉取的共享实现：网络抖动重试 + 异常归一成 ``RuntimeError``。

各 TMDB 工具原来各写一份 ``_get_json``，只捕获 ``URLError`` / ``TimeoutError`` /
``OSError``。``http.client.IncompleteRead``（分块响应被中途截断，实测
``api.themoviedb.org`` 偶发）与 ``BadStatusLine`` 属于 ``http.client.HTTPException``
而不是 ``OSError``，会原样抛出线程池 → 整批扫描直接崩掉（一条网络抖动报废整轮）。

``get_json()`` 统一做两件事：

1. 把 ``http.client.HTTPException`` 与 URL/超时/OS 错误都归成
   ``RuntimeError("TMDB request failed: <异常类名>")``（HTTP 状态错误仍然是
   ``RuntimeError("TMDB HTTP <code>")``，调用方按 "404" 子串回退 movie 的逻辑不变）；
2. 对非 HTTP 状态的网络失败最多重试 ``attempts`` 次（默认 3 次，间隔 1s / 2s）。

两个传输层的实测结论（2026-12-25，同一 URL 反复对照）：

* ``urllib.request.urlopen`` 会强制发 ``Connection: close``，CloudFront 的
  chunked 响应经常在未完成时被切断（``IncompleteRead(0 bytes read)`` /
  ``RemoteDisconnected``；同一个 URL 经 curl 或 ``http.client`` 100% 成功）
  → 默认传输改用 ``http.client``，不复用 urllib 的 open 处理器；
* 响应统一带 ``Accept-Encoding: gzip`` 并在本地解压（未压缩的大响应更容易被
  截断；``Content-Encoding`` 不是 gzip 时按原文解析）。

API key 通过 URL 传入，本模块不打印任何 URL 或 key。
"""
from __future__ import annotations

import gzip
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

DEFAULT_UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_ATTEMPTS = 3
DEFAULT_DELAY = 1.0

# 需要重试的异常：网络/连接/读取中断类。HTTPError 单独处理（明确状态码不重试）。
TRANSIENT = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
    # 截断的 gzip 响应体：BadGzipFile 属 OSError，gzip.decompress 还会抛
    # EOFError（数据在结束标记前断掉）与 zlib.error。
    EOFError,
    zlib.error,
)


def _decode_body(raw, encoding):
    """按 ``Content-Encoding`` 解压响应体（只处理 gzip，其余原样返回）。"""
    if "gzip" in (encoding or "").lower():
        return gzip.decompress(raw)
    return raw


def _fetch_http_client(url, headers, timeout, label="TMDB"):
    """默认传输：``http.client``（不发 ``Connection: close``），返回 (body, encoding)。"""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if not host:
        raise urllib.error.URLError("invalid URL")
    if parts.scheme == "http":
        conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
    else:
        conn = http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    try:
        conn.request("GET", target, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        encoding = resp.getheader("Content-Encoding") or ""
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if status != 200:
        raise RuntimeError("%s HTTP %s" % (label, status))
    return raw, encoding


def _fetch_bytes_http_client(url, headers, timeout, max_bytes=None, label="TMDB"):
    """图片传输：``http.client`` + Content-Length 截断校验，返回 (body, encoding)。

    实测（2026-12-25）：``urllib.request.urlopen`` 抓 ``image.tmdb.org`` 的 jpg 经常
    只收到一半（``IncompleteRead(81544 of 154463 bytes)``，同一个 URL 用
    ``http.client`` 100% 拿全），半张图会被 PIL 报 "image file is truncated"。
    """
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if not host:
        raise urllib.error.URLError("invalid URL")
    if parts.scheme == "http":
        conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
    else:
        conn = http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    try:
        conn.request("GET", target, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        encoding = resp.getheader("Content-Encoding") or ""
        expected = resp.getheader("Content-Length") or ""
        raw = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if status != 200:
        raise RuntimeError("%s HTTP %s" % (label, status))
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError("image too large")
    if (expected.isdigit() and "gzip" not in (encoding or "").lower()
            and len(raw) != int(expected)):
        raise EOFError("truncated response: %d of %s bytes" % (len(raw), expected))
    return raw, encoding


def get_bytes(url, timeout=30, attempts=2, delay=DEFAULT_DELAY, ua=DEFAULT_UA,
              opener=None, sleep=None, max_bytes=None, label="TMDB"):
    """下载图片原始字节：可重试，截断/超限直接报错而不是交半张图给 PIL。"""
    sleep = sleep or time.sleep
    attempts = max(1, int(attempts or 1))
    headers = {
        "User-Agent": ua,
        "Accept": "image/*",
        "Accept-Encoding": "gzip",
    }
    last = None
    for attempt in range(attempts):
        try:
            if opener is not None:
                req = urllib.request.Request(url, headers=headers)
                with opener(req, timeout=timeout) as resp:
                    raw = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
                    encoding = str(getattr(resp, "headers", None) and resp.headers.get("Content-Encoding") or "")
            else:
                raw, encoding = _fetch_bytes_http_client(url, headers, timeout, max_bytes,
                                                         label)
            data = _decode_body(raw, encoding)
        except urllib.error.HTTPError as exc:
            raise RuntimeError("%s HTTP %s" % (label, exc.code)) from None
        except RuntimeError:
            raise
        except TRANSIENT as exc:
            last = exc
            if attempt < attempts - 1:
                sleep(delay * (attempt + 1))
            continue
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("image too large")
        return data
    raise RuntimeError("image download failed: %s" % type(last).__name__)


def get_json(url, timeout=20, attempts=DEFAULT_ATTEMPTS, delay=DEFAULT_DELAY,
             ua=DEFAULT_UA, opener=None, sleep=None, label="TMDB"):
    """拉取 JSON：可重试的网络抖动自动重试，失败统一抛 ``RuntimeError``。"""
    sleep = sleep or time.sleep
    attempts = max(1, int(attempts or 1))
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    last = None
    for attempt in range(attempts):
        try:
            if opener is not None:
                req = urllib.request.Request(url, headers=headers)
                with opener(req, timeout=timeout) as resp:
                    raw = resp.read()
                    hdrs = getattr(resp, "headers", None)
                    encoding = ""
                    if hdrs is not None:
                        try:
                            encoding = str(hdrs.get("Content-Encoding") or "")
                        except AttributeError:
                            encoding = ""
            else:
                raw, encoding = _fetch_http_client(url, headers, timeout, label)
            return json.loads(_decode_body(raw, encoding).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError("%s HTTP %s" % (label, exc.code)) from None
        except RuntimeError:
            raise
        except TRANSIENT as exc:
            last = exc
            if attempt < attempts - 1:
                sleep(delay * (attempt + 1))
    raise RuntimeError("%s request failed: %s" % (label, type(last).__name__))
