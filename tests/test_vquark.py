"""夸克登录态 / 离线下载认证兼容测试。

覆盖：TV 端令牌与网页 Cookie 的区别、网页扫码修复旧 TV 挂载、明确错误提示、
登录方式选择（web 默认 / tv 仅浏览）以及离线入口的 Cookie 校验。
"""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main as A
import mounts
import quark_offline as qo
import video_store
import vquark


class QuarkAuthUnitTest(unittest.TestCase):
    def test_login_mode_distinguishes_web_cookie_and_tv_token(self):
        self.assertEqual(qo.login_mode({}), "")
        self.assertEqual(qo.login_mode({"access_token": "tv", "refresh_token": "rt"}), "tv")
        self.assertEqual(qo.login_mode({"cookies": "__pus=1; __puus=2"}), "web")
        # 两种都有时以网页 Cookie 为准（可用离线）
        self.assertEqual(qo.login_mode({"cookies": "c=1", "access_token": "tv"}), "web")

    def test_client_from_account_distinguishes_web_and_tv(self):
        web = qo.client_from_cookies("__pus=1; __puus=2")
        self.assertEqual(web["app"], "web")
        self.assertEqual(web["label"], "夸克网页端")
        self.assertEqual(web["client_id"], qo.LOGIN_CLIENT_ID)
        self.assertEqual(web["source"], "__pus/__puus")
        tv = qo.client_from_account({"access_token": "at", "refresh_token": "rt",
                                     "device_id": "dev"})
        self.assertEqual(tv["app"], "tv")
        self.assertEqual(tv["label"], "夸克TV端")
        self.assertEqual(tv["client_id"], qo.QUARK_TV_CLIENT_ID)
        self.assertEqual(tv["source"], "token")
        # 网页 Cookie 与 TV 令牌并存时优先网页登录态
        both = qo.client_from_account({"cookies": "c=1", "access_token": "at"})
        self.assertEqual(both["app"], "web")
        unknown = qo.client_from_account({})
        self.assertEqual(unknown["app"], "")
        self.assertEqual(unknown["label"], "未知客户端")
        mismatched = qo.mark_requested(web, "tv")
        self.assertEqual(mismatched["requested_app"], "tv")
        self.assertFalse(mismatched["matched"])
        self.assertTrue(qo.mark_requested(web, "web")["matched"])
        self.assertEqual(qo.client_for_record({"cookies": "c=1", "client": mismatched}),
                         mismatched)

    def test_require_cookie_gives_actionable_tv_error(self):
        with self.assertRaises(ValueError) as ctx:
            qo.require_cookie("", {"access_token": "tv-token"})
        msg = str(ctx.exception)
        self.assertIn("TV 端登录", msg)
        self.assertIn("离线下载", msg)
        self.assertIn("网页扫码", msg)
        self.assertEqual(msg, qo.TV_ONLY_ERROR)
        self.assertEqual(qo.require_cookie("c=1", {"access_token": "tv"}), "c=1")
        with self.assertRaises(ValueError) as empty:
            qo.require_cookie("", {})
        self.assertIn("网页扫码", str(empty.exception))

    def test_tv_offline_api_rejects_with_web_cookie_error(self):
        cfg = {"mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                           "access_token": "tv-token", "device_id": "dev"}],
               "storage": {"quark": {"access_token": "tv-token", "device_id": "dev"}}}
        with self.assertRaises(ValueError) as ctx:
            video_store._submit_quark(cfg, {"mount_id": "mq", "cid": "0"}, "magnet:?xt=urn:btih:x")
        self.assertEqual(str(ctx.exception), qo.TV_ONLY_ERROR)
        with self.assertRaises(ValueError) as direct:
            qo.parse_url("", "magnet:?xt=urn:btih:x")
        self.assertEqual(str(direct.exception), qo.NO_COOKIE_ERROR)
        with self.assertRaises(ValueError) as direct_submit:
            qo.submit("", "token", "0")
        self.assertEqual(str(direct_submit.exception), qo.NO_COOKIE_ERROR)

    def test_target_error_accepts_web_cookie_and_rejects_tv_token_with_reason(self):
        tv_cfg = {"mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                              "access_token": "tv-token", "device_id": "dev"}],
                  "storage": {"quark": {"access_token": "tv-token", "device_id": "dev"}}}
        target = {"mode": "mount", "type": "quark", "mount_id": "mq", "cid": "123", "virtual": "/夸克/电影"}
        tv_cfg["video_target"] = target
        self.assertEqual(video_store.target_error(tv_cfg), qo.TV_ONLY_ERROR)

        web_cfg = {"mounts": [{"id": "mq", "type": "quark", "name": "夸克"}],
                   "storage": {"quark": {"cookies": "web=1"}},
                   "video_target": target}
        self.assertEqual(video_store.target_error(web_cfg), "")

    def test_legacy_tv_mount_falls_back_to_global_web_cookie(self):
        cfg = {"mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                           "access_token": "old-tv", "device_id": "old-dev"}],
               "storage": {"quark": {"cookies": "web=1"}}}
        self.assertEqual(video_store.quark_cookie(cfg, "mq"), "web=1")
        # 挂载自己保存的网页 Cookie 优先（多账号）
        cfg2 = {"mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                            "cookies": "own=1"}],
                "storage": {"quark": {"cookies": "global=1"}}}
        self.assertEqual(video_store.quark_cookie(cfg2, "mq"), "own=1")

    def test_quark_login_patch_migrates_tv_mount_and_keeps_own_cookie_mount(self):
        cfg = {"mounts": [
            {"id": "tv", "type": "quark", "name": "TV挂载",
             "access_token": "old", "refresh_token": "rt", "device_id": "dev"},
            {"id": "web", "type": "quark", "name": "独立网页",
             "cookies": "own=1"},
            {"id": "m115", "type": "115", "name": "115", "cookies": "115=1"},
        ]}
        patch_data = mounts.quark_login_patch(cfg, "global-web=1")
        by_id = {m["id"]: m for m in patch_data["mounts"]}
        self.assertNotIn("access_token", by_id["tv"])
        self.assertNotIn("refresh_token", by_id["tv"])
        self.assertNotIn("device_id", by_id["tv"])
        self.assertEqual(by_id["web"]["cookies"], "own=1")
        self.assertEqual(by_id["m115"]["cookies"], "115=1")
        q = patch_data["storage"]["quark"]
        self.assertEqual(q["cookies"], "global-web=1")
        self.assertEqual(q["access_token"], "")
        self.assertEqual(q["refresh_token"], "")
        self.assertEqual(q["device_id"], "")
        self.assertTrue(q["enabled"])
        self.assertEqual(q["client"]["app"], "web")
        self.assertEqual(q["client"]["label"], "夸克网页端")
        self.assertEqual(by_id["tv"]["client"]["label"], "夸克网页端")

    def test_mount_test_conn_rejects_tv_only_login(self):
        with patch.object(mounts.C, "load", return_value={}), \
             patch.object(mounts.vquark, "list_dir",
                          return_value={"files": [{"filename": "a", "fid": "1"}], "total": 1}):
            r = mounts.test_conn({"type": "quark", "access_token": "tv", "device_id": "d"})
        self.assertFalse(r["ok"])
        self.assertFalse(r["offline_supported"])
        self.assertEqual(r["login_mode"], "tv")
        self.assertEqual(r["error"], qo.TV_ONLY_ERROR)

    def test_vquark_tv_qr_returns_tokens_not_cookie(self):
        with patch.object(vquark, "_req", return_value={"qr_data": "qr", "query_token": "qt"}):
            r = vquark.qr_start("dev")
        self.assertEqual(r, {"qr_data": "qr", "query_token": "qt"})
        with patch.object(vquark, "qr_poll", return_value={
                "state": 2, "access_token": "at", "refresh_token": "rt"}):
            polled = vquark.qr_poll("qt", "dev")
        self.assertIn("access_token", polled)
        self.assertNotIn("cookies", polled)


class QuarkRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.cfg.stop()
        if not cls.ready:
            A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def setUp(self):
        Path(A.C.CFG_PATH).unlink(missing_ok=True)
        A._QKQ.clear()
        A._QR.clear()
        A.C.patch({"storage": {"quark": {"cookies": "", "access_token": "",
                                         "refresh_token": "", "device_id": ""}},
                   "mounts": []})

    def test_qr_defaults_to_web_and_status_migrates_legacy_tv_mount(self):
        A.C.patch({"storage": {"115": {"cookies": "115-session", "enabled": True}}})
        legacy = {"id": "mq", "type": "quark", "name": "夸克",
                  "access_token": "old-tv", "device_id": "old-dev"}
        A.C.patch({"mounts": [legacy],
                   "storage": {"quark": {"access_token": "old-tv", "device_id": "old-dev"}}})
        with patch.object(A.quark_offline, "web_qr_start",
                          return_value={"token": "qt-web", "query_token": "qt-web",
                                        "url": "https://su.quark.cn/x", "qr_data": "d",
                                        "qr_png": "png"}):
            qr = self.call("/api/quark/qr", {})
        self.assertTrue(qr["ok"])
        self.assertEqual(qr["mode"], "web")
        self.assertEqual(qr["query_token"], "qt-web")
        self.assertTrue(qr["offline_supported"])
        with patch.object(A.quark_offline, "web_qr_poll",
                          return_value={"state": 2, "cookies": "__pus=web; __puus=web2"}):
            st = self.call("/api/quark/qr/status?query_token=qt-web")
        self.assertTrue(st["ok"])
        self.assertEqual(st["state"], 2)
        self.assertEqual(st["login_mode"], "web")
        self.assertTrue(st["offline_supported"])
        self.assertEqual(st["client"]["app"], "web")
        self.assertEqual(st["client"]["label"], "夸克网页端")
        self.assertEqual(st["client"]["requested_app"], "web")
        self.assertTrue(st["client"]["matched"])
        self.assertEqual(st["requested_app"], "web")
        self.assertTrue(st["matched"])
        cfg = A.C.load()
        self.assertEqual(cfg["storage"]["115"]["cookies"], "115-session")
        self.assertEqual(cfg["storage"]["quark"]["cookies"], "__pus=web; __puus=web2")
        self.assertEqual(cfg["storage"]["quark"]["access_token"], "")
        self.assertEqual(cfg["storage"]["quark"]["device_id"], "")
        self.assertEqual(cfg["storage"]["quark"]["client"]["label"], "夸克网页端")
        self.assertEqual(cfg["storage"]["quark"]["client"]["requested_app"], "web")
        self.assertTrue(cfg["storage"]["quark"]["client"]["matched"])
        m = next(x for x in cfg["mounts"] if x["id"] == "mq")
        self.assertNotIn("access_token", m)
        self.assertNotIn("device_id", m)
        self.assertEqual(m["client"]["label"], "夸克网页端")
        state = self.call("/api/state")["config"]
        self.assertEqual(state["storage"]["quark"]["client"]["label"], "夸克网页端")
        masked_m = next(x for x in state["mounts"] if x["id"] == "mq")
        self.assertEqual(masked_m["client"]["label"], "夸克网页端")

    def test_115_qr_login_preserves_global_quark_credentials(self):
        A.C.patch({"storage": {"quark": {
            "cookies": "__pus=q; __puus=q2", "access_token": "qat",
            "refresh_token": "qrt", "device_id": "qdev", "enabled": True}}})
        with patch.object(A.v115, "qr_start", return_value={
                "uid": "qr-115-preserve", "time": "t", "sign": "s"}), \
             patch.object(A.v115, "qr_poll", return_value={
                 "state": 2, "cookies": "UID=115-session"}):
            qr = self.call("/api/115/qr", {})
            self.assertTrue(qr["ok"])
            self.call("/api/115/qr/status?uid=qr-115-preserve")
            deadline = time.time() + 2
            while time.time() < deadline:
                cfg = A.C.load()
                if (cfg.get("storage", {}).get("115") or {}).get("cookies") == "UID=115-session":
                    break
                time.sleep(0.01)
        cfg = A.C.load()
        self.assertEqual(cfg["storage"]["115"]["cookies"], "UID=115-session")
        self.assertEqual(cfg["storage"]["quark"]["cookies"], "__pus=q; __puus=q2")
        self.assertEqual(cfg["storage"]["quark"]["access_token"], "qat")
        self.assertEqual(cfg["storage"]["quark"]["refresh_token"], "qrt")
        self.assertEqual(cfg["storage"]["quark"]["device_id"], "qdev")

    def test_qr_tv_method_stores_token_and_reports_offline_unsupported(self):
        with patch.object(A.vquark, "new_device_id", return_value="dev-tv"), \
             patch.object(A.vquark, "qr_start",
                          return_value={"qr_data": "tvqr", "query_token": "qt-tv"}), \
             patch.object(A.vquark, "qr_png", return_value="tvpng"):
            qr = self.call("/api/quark/qr", {"method": "tv"})
        self.assertTrue(qr["ok"])
        self.assertEqual(qr["mode"], "tv")
        self.assertFalse(qr["offline_supported"])
        self.assertEqual(qr["qr_png"], "tvpng")
        with patch.object(A.vquark, "qr_poll",
                          return_value={"state": 2, "access_token": "at", "refresh_token": "rt"}):
            st = self.call("/api/quark/qr/status?query_token=qt-tv")
        self.assertTrue(st["ok"])
        self.assertEqual(st["state"], 2)
        self.assertEqual(st["login_mode"], "tv")
        self.assertFalse(st["offline_supported"])
        self.assertEqual(st["msg"], qo.TV_ONLY_ERROR)
        self.assertEqual(st["client"]["app"], "tv")
        self.assertEqual(st["client"]["label"], "夸克TV端")
        self.assertTrue(st["matched"])
        q = A.C.load()["storage"]["quark"]
        self.assertEqual(q["access_token"], "at")
        self.assertEqual(q["refresh_token"], "rt")
        self.assertEqual(q["device_id"], "dev-tv")
        self.assertEqual(q["cookies"], "")
        self.assertEqual(q["client"]["label"], "夸克TV端")
        self.assertEqual(q["client"]["requested_app"], "tv")
        self.assertTrue(q["client"]["matched"])
        status = self.call("/api/quark/status")
        self.assertEqual(status["client"]["label"], "夸克TV端")
        masked = self.call("/api/state")["config"]["storage"]["quark"]
        self.assertEqual(masked["client"]["label"], "夸克TV端")

    def test_quark_test_and_status_report_login_mode(self):
        A.C.patch({"storage": {"quark": {"access_token": "tv", "device_id": "d"}}})
        with patch.object(A.vquark, "list_dir",
                          return_value={"files": [{"filename": "a", "fid": "1"}], "total": 1}):
            r = self.call("/api/quark/test")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], qo.TV_ONLY_ERROR)
        self.assertEqual(r["login_mode"], "tv")
        self.assertFalse(r["offline_supported"])
        self.assertEqual(r["client"]["label"], "夸克TV端")
        status = self.call("/api/quark/status")
        self.assertEqual(status["login_mode"], "tv")
        self.assertFalse(status["offline_supported"])
        self.assertEqual(status["error"], qo.TV_ONLY_ERROR)
        self.assertEqual(status["client"]["label"], "夸克TV端")

        A.C.patch({"storage": {"quark": {"cookies": "web=1"}}})
        with patch.object(A.quark_offline, "list_entries",
                          return_value={"total": 2, "files": [{"name": "a"}, {"name": "b"}]}):
            r2 = self.call("/api/quark/test")
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["login_mode"], "web")
        self.assertTrue(r2["offline_supported"])
        self.assertEqual(r2["client"]["label"], "夸克网页端")
        status2 = self.call("/api/quark/status")
        self.assertTrue(status2["offline_supported"])
        self.assertEqual(status2["client"]["label"], "夸克网页端")
        masked = self.call("/api/state")["config"]["storage"]["quark"]
        self.assertEqual(masked["login_mode"], "web")
        self.assertTrue(masked["offline_supported"])
        self.assertEqual(masked["client"]["label"], "夸克网页端")

    def test_mount_test_uses_global_web_cookie_to_heal_tv_mount(self):
        A.C.patch({"storage": {"quark": {"access_token": "tv", "device_id": "d"}},
                   "mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                               "access_token": "tv", "device_id": "d"}]})
        with patch.object(A.vquark, "list_dir",
                          return_value={"files": [], "total": 0}):
            r = self.call("/api/mount/test", {"id": "mq", "type": "quark"})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], qo.TV_ONLY_ERROR)

        A.C.patch({"storage": {"quark": {"cookies": "web=1"}}})
        with patch.object(A.quark_offline, "list_dir",
                          return_value={"files": [], "total": 3}):
            r2 = self.call("/api/mount/test", {"id": "mq", "type": "quark"})
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["login_mode"], "web")
        self.assertTrue(r2["offline_supported"])

    def test_legacy_state_populates_quark_client_and_mount_client(self):
        A.C.patch({"storage": {"quark": {"cookies": "__pus=1; __puus=2",
                                         "access_token": "", "refresh_token": "",
                                         "device_id": ""}},
                   "mounts": [{"id": "mq", "type": "quark", "name": "夸克"}]})
        state = self.call("/api/state")["config"]
        self.assertEqual(state["storage"]["quark"]["client"]["label"], "夸克网页端")
        masked = next(x for x in state["mounts"] if x["id"] == "mq")
        self.assertEqual(masked["client"]["label"], "夸克网页端")
        A.C.patch({"storage": {"quark": {"cookies": "", "access_token": "tv",
                                         "refresh_token": "rt", "device_id": "d"}}})
        state2 = self.call("/api/state")["config"]
        self.assertEqual(state2["storage"]["quark"]["client"]["label"], "夸克TV端")
        masked2 = next(x for x in state2["mounts"] if x["id"] == "mq")
        self.assertEqual(masked2["client"]["label"], "夸克TV端")

    def test_quark_qr_status_reports_client_mismatch(self):
        A.C.patch({"mounts": [{"id": "mq", "type": "quark", "name": "夸克",
                               "access_token": "old", "device_id": "d"}]})
        with patch.object(A.quark_offline, "web_qr_start",
                          return_value={"token": "qt-web", "query_token": "qt-web",
                                        "url": "https://su.quark.cn/x", "qr_data": "d",
                                        "qr_png": "png"}):
            qr = self.call("/api/quark/qr", {})
        self.assertTrue(qr["ok"])
        fake_tv = {"app": "tv", "label": "夸克TV端", "client_id": qo.QUARK_TV_CLIENT_ID,
                   "source": "token"}
        with patch.object(A.quark_offline, "web_qr_poll",
                          return_value={"state": 2, "cookies": "__pus=web; __puus=web2"}), \
             patch.object(A.quark_offline, "client_from_account", return_value=fake_tv):
            st = self.call("/api/quark/qr/status?query_token=qt-web")
        self.assertTrue(st["ok"])
        self.assertEqual(st["client"]["app"], "tv")
        self.assertEqual(st["requested_app"], "web")
        self.assertFalse(st["matched"])
        q = A.C.load()["storage"]["quark"]
        self.assertEqual(q["client"]["requested_app"], "web")
        self.assertFalse(q["client"]["matched"])
        state = self.call("/api/state")["config"]
        self.assertEqual(state["storage"]["quark"]["client"]["app"], "tv")
        self.assertEqual(state["storage"]["quark"]["client"]["requested_app"], "web")
        self.assertFalse(state["storage"]["quark"]["client"]["matched"])
        masked_m = next(x for x in state["mounts"] if x["id"] == "mq")
        self.assertEqual(masked_m["client"]["app"], "tv")
        self.assertFalse(masked_m["client"]["matched"])

    def test_mount_add_records_quark_client(self):
        A.C.patch({"storage": {"quark": {"cookies": "__pus=1; __puus=2"}}})
        r = self.call("/api/mount/add", {"type": "quark", "name": "夸克挂载"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["mount"]["client"]["label"], "夸克网页端")
        cfg = A.C.load()
        m = next(x for x in cfg["mounts"] if x["name"] == "夸克挂载")
        self.assertEqual(m["client"]["label"], "夸克网页端")


if __name__ == "__main__":
    unittest.main()
