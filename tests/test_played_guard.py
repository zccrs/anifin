import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import played_guard


class PlayedGuardTest(unittest.TestCase):
    def test_schedule_clear_rechecks_placeholder_before_clearing(self):
        captured = {}

        class FakeThread:
            def __init__(self, target=None, daemon=None, **kwargs):
                captured["target"] = target

            def start(self):
                pass

        with patch.object(played_guard.C, "load", return_value={}), \
             patch.object(played_guard, "_jf", return_value=("http://jf", "key")), \
             patch.object(played_guard, "_item_path", return_value={"Path": "/data/x.strm"}), \
             patch.object(played_guard, "is_placeholder_path", return_value=True), \
             patch.object(played_guard, "clear_item_once") as clear, \
             patch.object(played_guard.time, "sleep", return_value=None), \
             patch.object(played_guard.threading, "Thread", FakeThread):
            played_guard._SCHEDULED.pop("item-1", None)
            played_guard.schedule_clear("item-1", "u1")
            captured["target"]()
        self.assertEqual(clear.call_count, 5)
        for call in clear.call_args_list:
            self.assertTrue(call.kwargs.get("require_placeholder"))
            self.assertEqual(call.args[:2], ("item-1", "u1"))

    def test_clear_item_once_does_not_clear_real_strm(self):
        with patch.object(played_guard.C, "load", return_value={}), \
             patch.object(played_guard, "_jf", return_value=("http://jf", "key")), \
             patch.object(played_guard, "_users", return_value=[{"Id": "u1"}]), \
             patch.object(played_guard, "_item_path", return_value={"Path": "/data/x.strm"}), \
             patch.object(played_guard, "is_placeholder_path", return_value=False), \
             patch.object(played_guard, "_clear_one") as clear_one:
            self.assertEqual(played_guard.clear_item_once("item-1", "u1"), [])
        clear_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
