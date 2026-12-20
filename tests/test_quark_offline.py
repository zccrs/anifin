import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import quark_offline as qo


class FakeResp:
    def __init__(self, body, headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def close(self):
        pass


def req_headers(rq):
    return {str(k).lower(): v for k, v in rq.headers.items()}


class WgCryptoTest(unittest.TestCase):
    def test_golden_vector_and_roundtrip(self):
        self.assertEqual(qo.wg_encrypt("hello"), "NxTFGiL/qySwJSpexPNDuS1r")
        plain = '{"url":"magnet:?xt=urn:btih:abc","parse_mode":0}'
        cipher = qo.wg_encrypt(plain)
        self.assertEqual(qo.wg_decrypt(cipher).decode("utf-8"), plain)

    def test_unknown_key_and_invalid_padding(self):
        with self.assertRaises(ValueError):
            qo.wg_encrypt("hello", 13800)
        with self.assertRaises(ValueError):
            qo.wg_decrypt("not-base64!")


class QuarkOfflineProtocolTest(unittest.TestCase):
    def test_start_parse_submit_wg_and_task_status(self):
        seen = []

        def fake_open(rq, timeout=None):
            headers = req_headers(rq)
            url = rq.full_url
            parts = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qs(parts.query)
            if parts.path.endswith("/offline/download/parse"):
                self.assertEqual(headers.get("x-u-content-encoding"), "wg")
                plain = json.loads(qo.wg_decrypt(rq.data.decode("ascii")))
                seen.append(("parse", plain, query))
                return FakeResp({
                    "status": 200, "code": 0, "token": "parse-token", "finished": True,
                    "title": "Example", "total_size": 120,
                    "files": [
                        {"file_no": 0, "file_name": "ep1.mkv", "size": 100},
                        {"file_no": "1", "file_name": "ep2.mkv", "size": 20},
                    ],
                    "resource_info": {"download_task_finish": 1},
                })
            if parts.path.endswith("/offline/download/submit"):
                self.assertEqual(headers.get("x-u-content-encoding"), "wg")
                plain = json.loads(qo.wg_decrypt(rq.data.decode("ascii")))
                seen.append(("submit", plain, query))
                body = {"status": 200, "code": 0,
                        "data": {"task_id": "task-1", "dir_fid": "dir-1", "fid": "root-1"}}
                return FakeResp(qo.wg_encrypt(json.dumps(body)),
                                headers={"X-U-Content-Encoding": "wg"})
            if parts.path == "/1/clouddrive/task":
                self.assertEqual(query.get("task_id"), ["task-1"])
                seen.append(("task", None, query))
                return FakeResp({"status": 200, "code": 0,
                                 "data": {"task_id": "task-1", "status": 1, "progress": 500,
                                          "offdl_result": {"list": []}}})
            raise AssertionError("unexpected request " + url)

        with patch.object(qo.urllib.request, "urlopen", side_effect=fake_open):
            result = qo.start("COOKIE=1", "magnet:?xt=urn:btih:abc", "dest-dir", title="")
            task = qo.task_status("COOKIE=1", "task-1")

        self.assertEqual(result["task_id"], "task-1")
        self.assertEqual(result["dir_fid"], "dir-1")
        self.assertEqual(task["status"], 1)
        names = [x[0] for x in seen]
        self.assertEqual(names, ["parse", "submit", "task"])
        parse_body, parse_query = seen[0][1], seen[0][2]
        self.assertEqual(parse_body["entry"], "download")
        self.assertEqual(parse_body["url"], "magnet:?xt=urn:btih:abc")
        self.assertEqual(parse_query.get("api_ver"), ["2"])
        submit_body, submit_query = seen[1][1], seen[1][2]
        self.assertEqual(submit_body["token"], "parse-token")
        self.assertEqual(submit_body["pdir_fid"], "dest-dir")
        self.assertEqual(submit_body["selected_files"], [0, 1])
        self.assertEqual(submit_query.get("api_ver"), ["2"])
        self.assertEqual(seen[2][2].get("pr"), ["ucpro"])

    def test_parse_waits_until_finished(self):
        responses = [
            {"status": 200, "code": 0, "finished": False},
            {"status": 200, "code": 0, "finished": True, "token": "tok",
             "files": [{"file_no": 0, "file_name": "a.mkv"}]},
        ]
        with patch.object(qo.urllib.request, "urlopen", side_effect=lambda *a, **k: FakeResp(responses.pop(0))), \
             patch.object(qo.time, "sleep") as sleep:
            parsed = qo.parse_url("cookie", "https://example.org/a.mkv", attempts=2, delay=0.01)
        self.assertEqual(parsed["token"], "tok")
        sleep.assert_called_once()

    def test_list_dir_pagination(self):
        first = [{"fid": str(i), "file_name": "d" + str(i), "dir": True, "size": 0} for i in range(100)]
        def fake_open(rq, timeout=None):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(rq.full_url).query)
            if query.get("_page") == ["1"]:
                return FakeResp({"status": 200, "code": 0, "metadata": {"_total": 101},
                                 "data": {"list": first}})
            self.assertEqual(query.get("_page"), ["2"])
            return FakeResp({"status": 200, "code": 0, "metadata": {"_total": 101},
                             "data": {"list": [{"fid": "100", "file_name": "last",
                                                "file": True, "size": 12}]}})
        with patch.object(qo.urllib.request, "urlopen", side_effect=fake_open):
            r = qo.list_dir("cookie", "root")
        self.assertEqual(r["total"], 101)
        self.assertEqual(len(r["files"]), 101)
        self.assertTrue(r["files"][0]["is_dir"])
        self.assertFalse(r["files"][-1]["is_dir"])

    def test_resolve_staged_files_walks_submit_dir(self):
        tree = {
            "dest": [{"fid": "root-1", "name": "资源", "is_dir": True, "size": 0}],
            "root-1": [
                {"fid": "f1", "name": "ep01.mkv", "is_dir": False, "size": 10},
                {"fid": "sub", "name": "SP", "is_dir": True, "size": 0},
                {"fid": "note", "name": "readme.txt", "is_dir": False, "size": 2},
            ],
            "sub": [{"fid": "f2", "name": "ep02.mp4", "is_dir": False, "size": 8}],
        }
        calls = []
        def fake_list(cookie, fid, page_size=100):
            calls.append(fid)
            return {"files": tree.get(str(fid), []), "total": len(tree.get(str(fid), []))}
        dest = {"cid": "dest", "submit_dir_fid": "dest", "submit_fid": "root-1"}
        with patch.object(qo, "list_dir", side_effect=fake_list):
            files = qo.resolve_files("cookie", dest, {"offdl_result": {"list": []}})
            videos = qo.staged_videos("cookie", dest, {})
        self.assertEqual(sorted(f["fid"] for f in files), ["f1", "f2", "note"])
        self.assertEqual(sorted(f["name"] for f in videos), ["ep01.mkv", "ep02.mp4"])
        self.assertEqual({f["path"] for f in videos}, {"资源/ep01.mkv", "资源/SP/ep02.mp4"})
        self.assertIn("root-1", calls)

    def test_resolve_discovery_when_submit_omits_fid(self):
        tree = {
            "dest": [
                {"fid": "old", "name": "旧目录", "is_dir": True, "size": 0},
                {"fid": "new", "name": "新资源", "is_dir": True, "size": 0},
            ],
            "old": [{"fid": "other", "name": "old.mkv", "is_dir": False, "size": 1}],
            "new": [{"fid": "f1", "name": "ep1.mkv", "is_dir": False, "size": 5}],
        }
        def fake_list(cookie, fid, page_size=100):
            return {"files": tree.get(str(fid), []), "total": len(tree.get(str(fid), []))}
        task_data = {"offdl_result": {"list": [{"fid": "f1", "file_name": "ep1.mkv"}]}}
        dest = {"cid": "dest", "submit_dir_fid": "dest", "submit_fid": ""}
        with patch.object(qo, "list_dir", side_effect=fake_list):
            files = qo.resolve_files("cookie", dest, task_data)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["fid"], "f1")
        self.assertEqual(files[0]["path"], "新资源/ep1.mkv")

    def test_web_qr_start_and_poll(self):
        requests = []
        def fake_open(rq, timeout=None):
            requests.append(rq.full_url)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(rq.full_url).query)
            if "getTokenForQrcodeLogin" in rq.full_url:
                self.assertEqual(query.get("client_id"), ["532"])
                return FakeResp({"status": 2000000,
                                 "data": {"members": {"token": "qtoken"}}})
            if "getServiceTicketByQrcodeToken" in rq.full_url:
                tok = query.get("token", [""])[0]
                if tok == "wait":
                    return FakeResp({"status": 50004001})
                if tok == "expired":
                    return FakeResp({"status": 50004002})
                if tok == "ok":
                    return FakeResp({"status": 2000000,
                                     "data": {"members": {"service_ticket": "ticket-1"}}})
            raise AssertionError(rq.full_url)

        with patch.object(qo.urllib.request, "urlopen", side_effect=fake_open), \
             patch.object(qo, "qr_png", return_value="data:image/png;base64,AAA"):
            start = qo.web_qr_start()
            waiting = qo.web_qr_poll("wait")
            expired = qo.web_qr_poll("expired")
            with patch.object(qo, "_exchange_service_ticket", return_value="a=1; b=2") as exchange, \
                 patch.object(qo, "_validate_cookie", return_value="a=1; b=2; __puus=3") as validate:
                ok = qo.web_qr_poll("ok")
        self.assertEqual(start["token"], "qtoken")
        self.assertIn("https://su.quark.cn/4_eMHBJ?", start["url"])
        self.assertIn("token=qtoken", start["url"])
        self.assertEqual(start["qr_png"], "data:image/png;base64,AAA")
        self.assertEqual(waiting["state"], 0)
        self.assertEqual(expired["state"], -1)
        self.assertEqual(ok["state"], 2)
        self.assertEqual(ok["cookies"], "a=1; b=2; __puus=3")
        exchange.assert_called_once_with("ticket-1")
        validate.assert_called_once_with("a=1; b=2")


if __name__ == "__main__":
    unittest.main()
