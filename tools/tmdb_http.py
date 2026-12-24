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

API key 通过 URL 传入，本模块不打印任何 URL 或 key。
"""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request

DEFAULT_UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_ATTEMPTS = 3
DEFAULT_DELAY = 1.0

# 需要重试的异常：网络/连接/读取中断类。HTTPError 单独处理（明确状态码不重试）。
TRANSIENT = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    http.client.HTTPException,
)


def get_json(url, timeout=20, attempts=DEFAULT_ATTEMPTS, delay=DEFAULT_DELAY,
             ua=DEFAULT_UA, opener=None, sleep=None):
    """拉取 JSON：可重试的网络抖动自动重试，失败统一抛 ``RuntimeError``。"""
    opener = opener or urllib.request.urlopen
    sleep = sleep or time.sleep
    attempts = max(1, int(attempts or 1))
    last = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
        try:
            with opener(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError("TMDB HTTP %s" % exc.code) from None
        except TRANSIENT as exc:
            last = exc
            if attempt < attempts - 1:
                sleep(delay * (attempt + 1))
    raise RuntimeError("TMDB request failed: %s" % type(last).__name__)
