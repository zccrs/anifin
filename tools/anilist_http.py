#!/usr/bin/env python3
"""AniList GraphQL / 图片下载的共享实现：网络抖动重试 + 异常归一成 ``RuntimeError``。

背景（2026-12-25 实测）：``tools/backfill_cast_anilist.py`` 的 ``_post_json`` 只捕
``URLError`` / ``TimeoutError`` / ``OSError``，而 ``http.client.RemoteDisconnected``
（AniList 偶发直接断连）属于 ``http.client.HTTPException``，不是 ``OSError`` →
原样抛出，一次抖动就让整批 cast 补齐扫描失败（cast 缺 472 部一直补不上）。

与 ``tools/tmdb_http.py`` 同口径：

1. ``http.client`` 传输（不发 ``Connection: close``）+ ``Accept-Encoding: gzip``；
2. 非 HTTP 状态码的网络失败重试 ``attempts`` 次（默认 3，间隔 1s / 2s）；
   HTTP 状态码错误不重试，直接 ``RuntimeError("AniList HTTP <code>")``；
3. 重试耗尽统一抛 ``RuntimeError("AniList request failed: <异常类名>")``
   （图片下载为 ``"image download failed: <异常类名>"``）。

本模块不打印任何请求体或 URL 中的敏感信息。
"""
from __future__ import annotations

import gzip
import http.client
import json
import time
import urllib.error
import urllib.parse
import zlib

ENDPOINT = "https://graphql.anilist.co"
DEFAULT_UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_ATTEMPTS = 3
DEFAULT_DELAY = 1.0
IMAGE_ATTEMPTS = 2

# 需要重试的异常：网络/连接/读取中断类。HTTP 状态码单独处理（明确状态码不重试）。
TRANSIENT = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
    EOFError,
    zlib.error,
)


def _decode_body(raw, encoding):
    """按 ``Content-Encoding`` 解压响应体（只处理 gzip，其余原样返回）。"""
    if "gzip" in (encoding or "").lower():
        return gzip.decompress(raw)
    return raw


def _plain_request(method, url, body, headers, timeout):
    """默认传输：``http.client`` 直连，返回 (body, encoding)。"""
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
        conn.request(method, target, body=body, headers=headers)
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
        raise RuntimeError("AniList HTTP %s" % status)
    return raw, encoding


def _with_retry(label, call, attempts, delay, sleep):
    """执行 ``call()``，对 ``TRANSIENT`` 重试，失败归一成 ``RuntimeError``。"""
    attempts = max(1, int(attempts or 1))
    last = None
    for attempt in range(attempts):
        try:
            return call()
        except RuntimeError:
            raise
        except urllib.error.HTTPError as exc:
            raise RuntimeError("AniList HTTP %s" % exc.code) from None
        except TRANSIENT as exc:
            last = exc
            if attempt < attempts - 1:
                sleep(delay * (attempt + 1))
    raise RuntimeError("%s: %s" % (label, type(last).__name__))


def post_graphql(payload, timeout=30, attempts=DEFAULT_ATTEMPTS, delay=DEFAULT_DELAY,
                 ua=DEFAULT_UA, endpoint=ENDPOINT, transport=None, sleep=None):
    """POST JSON 到 AniList GraphQL 端点，返回解析后的 dict。"""
    sleep = sleep or time.sleep
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "User-Agent": ua,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Content-Length": str(len(body)),
    }
    do = transport or _plain_request

    def call():
        raw, encoding = do("POST", endpoint, body, headers, timeout)
        return json.loads(_decode_body(raw, encoding).decode("utf-8", "replace"))

    return _with_retry("AniList request failed", call, attempts, delay, sleep)


def get_bytes(url, timeout=30, attempts=IMAGE_ATTEMPTS, delay=DEFAULT_DELAY,
              ua=DEFAULT_UA, transport=None, sleep=None):
    """下载图片原始字节（可重试）。"""
    sleep = sleep or time.sleep
    headers = {
        "User-Agent": ua,
        "Accept": "image/*",
        "Accept-Encoding": "gzip",
    }
    do = transport or _plain_request

    def call():
        raw, encoding = do("GET", url, None, headers, timeout)
        return _decode_body(raw, encoding)

    return _with_retry("image download failed", call, attempts, delay, sleep)
