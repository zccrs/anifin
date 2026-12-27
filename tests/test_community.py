import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import community as G
import mcp


class CommunityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "ANIFIN_GITHUB_STORE": self.tmp.name + "/accounts.json",
            "ANIFIN_GITHUB_CLIENT_ID": "testclient123",
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_GITHUB_REPO": "acme/anifin",
            "ANIFIN_META_REPO": "acme/anifin-meta",
        })
        self.env.start()
        G.FLOWS.clear()
        G.DRAFTS.clear()
        G._save({"accounts": {"x": {}}})
        self.add_account("alice", "alice")
        self.add_account("bob", "bob")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()
        G.FLOWS.clear()
        G.DRAFTS.clear()

    def add_account(self, uid, login):
        d = G._load()
        d["accounts"][G._uid(uid)] = {"token": "secret-" + login, "login": login}
        G._save(d)

    def report(self):
        return {"category": "work", "target": "作品", "actual": "简介有误", "expected": "正确简介",
                "sources": ["https://example.org/source"]}

    def test_status_and_storage(self):
        self.assertTrue(G.status("alice")["connected"])
        self.assertNotIn("secret", json.dumps(G.status("alice")))
        self.assertFalse(G.status("other")["connected"])
        self.assertEqual(Path(self.tmp.name, "accounts.json").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            G.status("")
        G.disconnect("alice")
        self.assertFalse(G.status("alice")["connected"])
        self.assertTrue(G.status("bob")["connected"])

    def test_device_flow_is_bound_to_user(self):
        def request(url, *a, **kw):
            if url.endswith("/device/code"):
                return {"device_code": "private-code", "user_code": "ABCD-EFGH", "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 5}
            return {"access_token": "new-secret"}
        with patch.object(G, "_request", side_effect=request), patch.object(G, "api", return_value={"login": "carol"}):
            f = G.start("carol")
            self.assertNotIn("private-code", json.dumps(f))
            with self.assertRaises(ValueError):
                G.poll("alice", f["flow"])
            G.FLOWS[f["flow"]]["next"] = 0
            self.assertEqual(G.poll("carol", f["flow"])["state"], "connected")
        self.assertEqual(G.status("carol")["login"], "carol")

    def test_refresh_rotates_and_persists_tokens(self):
        d = G._load()
        key = G._uid("alice")
        d["accounts"][key].update(client_id="testclient123", refresh_token="old-refresh", expires_at=1)
        G._save(d)
        with patch.object(G, "_request", return_value={"access_token": "new-access",
                "refresh_token": "new-refresh", "expires_in": 28800, "refresh_token_expires_in": 100000}) as request:
            a = G._account("alice")
            self.assertEqual(a["token"], "new-access")
            self.assertEqual(a["refresh_token"], "new-refresh")
            self.assertEqual(G._account("alice")["token"], "new-access")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[2]["grant_type"], "refresh_token")
        self.assertEqual(G._load()["accounts"][key]["refresh_token"], "new-refresh")

    def test_user_lookup_retry_keeps_exchanged_token(self):
        with patch.object(G, "_request", side_effect=[
                {"device_code": "device", "user_code": "ABCD-EFGH", "verification_uri": "https://github.com/login/device"},
                {"access_token": "access"}]) as request, patch.object(G, "api", side_effect=[
                    G.TemporaryGitHubError("网络失败"), {"login": "carol"}]):
            flow = G.start("carol")
            G.FLOWS[flow["flow"]]["next"] = 0
            with self.assertRaises(G.TemporaryGitHubError):
                G.poll("carol", flow["flow"])
            G.FLOWS[flow["flow"]]["next"] = 0
            self.assertEqual(G.poll("carol", flow["flow"])["state"], "connected")
            self.assertEqual(request.call_count, 2)

    def test_expired_refresh_requires_login(self):
        d = G._load()
        d["accounts"][G._uid("alice")].update(client_id="testclient123", refresh_token="old", expires_at=1)
        G._save(d)
        with patch.object(G, "_request", return_value={"error": "bad_refresh_token"}):
            with self.assertRaisesRegex(ValueError, "重新连接"):
                G._account("alice")
        self.assertFalse(G.status("alice")["connected"])

    def test_mcp_opt_in_and_key_rotation(self):
        with self.assertRaises(ValueError):
            G.mcp_uid("key")
        G.bind_mcp("alice", "key", True)
        self.assertEqual(G.mcp_uid("key"), G._uid("alice"))
        G.bind_mcp("bob", "key", True)
        self.assertEqual(G.mcp_uid("key"), G._uid("bob"))
        self.assertFalse(G.status("alice")["mcp_enabled"])
        with self.assertRaises(ValueError):
            G.mcp_uid("new-key")
        G.bind_mcp("bob", "key", False)
        with self.assertRaises(ValueError):
            G.mcp_uid("key")

    def test_star_requires_connected_account_and_uses_its_token(self):
        self.assertTrue(G.status("alice")["star_prompt"])
        with patch.object(G, "api") as api:
            with self.assertRaises(ValueError):
                G.star_project("unknown")
            api.assert_not_called()
            self.assertTrue(G.star_project("alice")["ok"])
            api.assert_called_once_with("/user/starred/acme/anifin", "secret-alice", method="PUT")
        self.assertFalse(G.status("alice")["star_prompt"])
        self.assertTrue(G.status("bob")["star_prompt"])
        G.dismiss_star_prompt("bob")
        self.assertFalse(G.status("bob")["star_prompt"])

    def test_path_and_content_validation(self):
        for path in ("../secret", "/动漫/a/b/tvshow.nfo", "动漫/a/../x.nfo",
                     "动漫/a/b/.env", "动漫/a/b/file.strm", "动漫/a/b/../../x.nfo"):
            with self.assertRaises(ValueError, msg=path):
                G.valid_path(path)
        path = "动漫/2026年-秋季番/Test (2026)/tvshow.nfo"
        for content in ("<bad>", '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'):
            with self.assertRaises(ValueError):
                G._validate_files([{"path": path, "sha": None, "content": content}])
        self.assertEqual(G._validate_files([{"path": path, "sha": None, "content": "<tvshow/>"}])[0]["raw"], b"<tvshow/>")

    def test_issue_requires_confirmation_and_owner(self):
        d = G.draft_issue("alice", "错误", "作品简介有误", report=self.report())
        with patch.object(G, "api", return_value={"html_url": "https://github.com/test/issues/1", "number": 1}) as api:
            with self.assertRaises(ValueError):
                G.submit("alice", d["draft_id"])
            with self.assertRaises(ValueError):
                G.submit("bob", d["draft_id"], True)
            api.assert_not_called()
            self.assertEqual(G.submit("alice", d["draft_id"], True)["number"], 1)
            self.assertEqual(api.call_args.args[0], "/repos/acme/anifin-meta/issues")
            with self.assertRaises(ValueError):
                G.submit("alice", d["draft_id"], True)

    def test_pr_preview_and_submit(self):
        path = "动漫/2026年-秋季番/Test/tvshow.nfo"
        sha = "a" * 40
        head = "b" * 40
        calls = []
        def api(url, token=None, method="GET", data=None):
            calls.append((url, method, data))
            if url == "/repos/acme/anifin-meta":
                return {"default_branch": "master"}
            if "/git/ref/heads/" in url:
                return {"object": {"sha": head}}
            if "/contents/" in url:
                return {"sha": sha, "type": "file", "size": 12, "encoding": "base64",
                        "content": base64.b64encode(b"<tvshow/>").decode()}
            if "/git/blobs/" in url:
                return {"content": base64.b64encode(b"<tvshow/>").decode()}
            if url == "/repos/alice/anifin-meta":
                return {"parent": {"full_name": G._repo()}}
            if "/git/commits/" in url:
                return {"tree": {"sha": "c" * 40}}
            if url.endswith("/git/blobs"):
                return {"sha": "d" * 40}
            if url.endswith("/git/trees"):
                return {"sha": "e" * 40}
            if url.endswith("/git/commits"):
                return {"sha": "f" * 40}
            if url.endswith("/git/refs"):
                return {}
            if url.endswith("/pulls"):
                return {"html_url": "https://github.com/test/pull/2", "number": 2}
            raise AssertionError(url)
        with patch.object(G, "api", side_effect=api):
            d = G.draft_pr("alice", "修正", "依据", [{"path": path, "sha": sha, "content": "<tvshow><title>A</title></tvshow>"}], report=self.report())
            self.assertIn("title", d["diff"])
            self.assertFalse(any(method == "POST" for _, method, _ in calls))
            result = G.submit("alice", d["draft_id"], True)
            self.assertEqual(result["number"], 2)
            self.assertTrue(any(url.endswith("/pulls") for url, _, _ in calls))
            self.assertFalse(any(url.endswith("/git/refs") and "/repos/acme/" in url for url, _, _ in calls))

    def test_stale_file_rejected(self):
        with patch.object(G, "_head", return_value=("master", "b" * 40)), patch.object(G, "api", return_value={"sha": "a" * 40}):
            with self.assertRaisesRegex(ValueError, "上游文件已变化"):
                G.draft_pr("alice", "修正", "依据", [{"path": "动漫/q/w/tvshow.nfo", "sha": None, "content": "<tvshow/>"}], report=self.report())

    def test_mcp_tools_do_not_expose_token(self):
        G.bind_mcp("alice", "secret-mcp", True)
        args = {"title": "错误", "description": "说明", "report": {
            "category": "work", "target": "作品", "actual": "简介有误", "expected": "正确简介",
            "sources": ["https://example.org/source"]}}
        r = mcp._community_call("anifin_community_draft_issue", args, "secret-mcp")
        self.assertTrue(r["ok"])
        self.assertNotIn("secret-alice", json.dumps(r))
        self.assertFalse(mcp._community_call("anifin_community_draft_issue", {"title": "错误", "description": "说明"}, "")["ok"])


if __name__ == "__main__":
    unittest.main()
