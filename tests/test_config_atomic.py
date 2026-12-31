"""Config read-modify-write must be atomic across concurrent writers."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import config as C
import engine


class ConfigAtomicityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        p.start()
        self.addCleanup(p.stop)

    def test_update_does_not_lose_concurrent_patch(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        entered = threading.Event()

        def mutator(cur):
            entered.set()
            time.sleep(0.1)
            return cur

        t = threading.Thread(target=C.update, args=(mutator,))
        t.start()
        self.assertTrue(entered.wait(2))
        C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual([x["id"] for x in C.load()["follow"]], ["w1", "w2"])

    def test_engine_save_merges_follow_changes_with_concurrent_follow_patch(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        before = C.load()
        after = C.load()
        after["follow"][0]["last_check"] = 123456
        self.assertNotEqual(before["follow"], after["follow"])
        # 引擎运行期间用户新增追番 w2
        C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
        engine.save_engine_changes(before, after)
        follow = C.load()["follow"]
        self.assertEqual([x["id"] for x in follow], ["w1", "w2"])
        self.assertEqual(follow[0].get("last_check"), 123456)
        self.assertEqual(follow[1].get("name"), "B")


if __name__ == "__main__":
    unittest.main()
