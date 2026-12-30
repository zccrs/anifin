#!/usr/bin/env python3
"""可选真实凭证冒烟（默认跳过）。

启用方式：
  ANIFIN_REAL_E2E=1 ANIFIN_115_COOKIES='...' ANIFIN_BILI_COOKIES='...' \
    python3.12 -B -m unittest tests.test_real_credentials -v
或只读指定正式应用配置：
  ANIFIN_REAL_E2E=1 ANIFIN_REAL_CONFIG=/path/to/config.json \
    python3.12 -B -m unittest tests.test_real_credentials -v

只做只读账号/登录态检查；不打印、不落盘、不提交任何 cookie/token。
"""
import json
import os
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import vbili
import v115


def _config_path():
    return os.environ.get("ANIFIN_REAL_CONFIG", "").strip()


def load_115_cookies():
    env = os.environ.get("ANIFIN_115_COOKIES", "").strip()
    if env:
        return env
    path = _config_path()
    if not path:
        return ""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    storage = data.get("storage") if isinstance(data, dict) else {}
    if isinstance(storage, dict):
        cookies = ((storage.get("115") or {}).get("cookies") or "").strip()
        if cookies:
            return cookies
    for mount in (data.get("mounts") or []) if isinstance(data, dict) else []:
        if isinstance(mount, dict) and mount.get("type") == "115":
            cookies = str(mount.get("cookies") or "").strip()
            if cookies:
                return cookies
    return ""


def load_bili_cookies():
    env = (os.environ.get("ANIFIN_BILI_COOKIES") or
           os.environ.get("BILIBILI_COOKIES") or "").strip()
    if env:
        return env
    path = _config_path()
    if not path:
        return ""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    sources = data.get("sources") if isinstance(data, dict) else {}
    if isinstance(sources, dict):
        return str(((sources.get("bilibili") or {}).get("cookies")) or "").strip()
    return ""


class RealCredentialExtractionTests(unittest.TestCase):
    """无需真实凭证：验证从配置只读提取字段且不产生日志。"""

    def test_extracts_from_env_and_config_shape(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(json.dumps({
                "storage": {"115": {"cookies": "c115"}},
                "mounts": [{"type": "115", "cookies": "m115"}],
                "sources": {"bilibili": {"cookies": "cbili"}},
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {
                    "ANIFIN_REAL_CONFIG": str(p), "ANIFIN_115_COOKIES": "",
                    "ANIFIN_BILI_COOKIES": "", "BILIBILI_COOKIES": ""}, clear=False):
                self.assertEqual(load_115_cookies(), "c115")
                self.assertEqual(load_bili_cookies(), "cbili")
            with mock.patch.dict(os.environ, {
                    "ANIFIN_REAL_CONFIG": str(p), "ANIFIN_115_COOKIES": "e115",
                    "ANIFIN_BILI_COOKIES": "ebili"}, clear=False):
                self.assertEqual(load_115_cookies(), "e115")
                self.assertEqual(load_bili_cookies(), "ebili")


@unittest.skipUnless(os.environ.get("ANIFIN_REAL_E2E") == "1",
                     "真实凭证冒烟默认跳过；需要 ANIFIN_REAL_E2E=1 与凭证")
class RealCredentialSmokeTests(unittest.TestCase):
    def test_115_read_only_account_check(self):
        cookies = load_115_cookies()
        if not cookies:
            self.skipTest("未提供 115 凭证（ANIFIN_115_COOKIES 或 ANIFIN_REAL_CONFIG）")
        result = v115.account(cookies)
        self.assertTrue(result.get("ok"), "115 登录态无效或网络不可用")

    def test_bilibili_read_only_nav_check(self):
        cookies = load_bili_cookies()
        if not cookies:
            self.skipTest("未提供 B站凭证（ANIFIN_BILI_COOKIES 或 ANIFIN_REAL_CONFIG）")
        result = vbili.nav(cookies)
        self.assertTrue(result.get("ok"), "B站登录态无效或网络不可用")


if __name__ == "__main__":
    unittest.main()
