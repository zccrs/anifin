"""Opt-in test. JELLYFIN_TEST_URL must point to a disposable, fresh local server."""
import os
import secrets
import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import jelly


@unittest.skipUnless(os.environ.get("JELLYFIN_TEST_URL"), "requires disposable Jellyfin")
class JellyfinIntegrationTest(unittest.TestCase):
    def test_fresh_wizard(self):
        base = os.environ["JELLYFIN_TEST_URL"].rstrip("/")
        self.assertIn(urlparse(base).hostname, ("localhost", "127.0.0.1", "::1"))
        self.assertFalse(jelly.public_info(base)["StartupWizardCompleted"])
        password = secrets.token_urlsafe(24)
        self.assertTrue(jelly.setup_wizard(base, admin_name="anifin-test", admin_password=password)["ok"])
        auth = jelly.authenticate(base, "anifin-test", password)
        self.assertTrue(auth["ok"])
        _, users = jelly._req(base + "/Users", auth["token"])
        self.assertTrue(any(u["Name"] == "anifin-test" and u["Policy"]["IsAdministrator"] for u in users))
        self.assertTrue(jelly.public_info(base)["StartupWizardCompleted"])


if __name__ == "__main__":
    unittest.main()
