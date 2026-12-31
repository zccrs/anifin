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

    def test_engine_save_does_not_clobber_concurrent_follow_patch(self):
        C.patch({"follow": [{"id": "w1", "name": "A"}]})
        before = C.load()
        after = C.load()
        loaded = threading.Event()
        real_load = C._load_unlocked

        def slow_load():
            cur = real_load()
            if threading.current_thread().name == "engine-save":
                loaded.set()
                time.sleep(0.1)
            return cur

        def run_engine_save():
            engine.save_engine_changes(before, after)

        with patch.object(C, "_load_unlocked", side_effect=slow_load):
            t = threading.Thread(target=run_engine_save, name="engine-save")
            t.start()
            self.assertTrue(loaded.wait(2))
            C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
            t.join(2)
            self.assertFalse(t.is_alive())
        self.assertEqual([x["id"] for x in C.load()["follow"]], ["w1", "w2"])


if __name__ == "__main__":
    unittest.main()
