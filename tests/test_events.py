import time, unittest
from app import events


class EventBusTests(unittest.TestCase):
    def setUp(self):
        events._SUBS.clear()
        for k in list(events._TIMERS):
            events.cancel(k)

    def tearDown(self):
        events._SUBS.clear()
        for k in list(events._TIMERS):
            events.cancel(k)

    def test_publish_and_once_and_failure_isolation(self):
        seen = []
        def bad(_payload):
            raise RuntimeError("boom")
        events.subscribe("x", bad)
        events.subscribe("x", lambda p: seen.append(("a", p)))
        events.subscribe("x", lambda p: seen.append(("once", p)), once=True)
        self.assertEqual(events.publish("x", 1), 2)
        self.assertEqual(seen, [("a", 1), ("once", 1)])
        self.assertEqual(events.publish("x", 2), 1)
        self.assertEqual(seen, [("a", 1), ("once", 1), ("a", 2)])

    def test_unsubscribe(self):
        seen = []
        off = events.subscribe("e", lambda p: seen.append(p))
        off()
        events.publish("e", 1)
        self.assertEqual(seen, [])

    def test_publish_advances_sse_revision(self):
        before = events.revision()
        events.publish("download.progress.internal", {"ep": 1})
        self.assertEqual(events.revision(), before)
        events.publish("download.requested", {"work_id": "demo1", "ep": 1})
        self.assertEqual(events.revision(), before + 1)

    def test_debounce_coalesces_same_key(self):
        calls = []
        events.debounce("k", 0.15, calls.append, "first")
        time.sleep(0.03)
        events.debounce("k", 0.15, calls.append, "second")
        time.sleep(0.08)
        self.assertEqual(calls, [])
        time.sleep(0.15)
        self.assertEqual(calls, ["second"])

    def test_debounce_separate_keys_both_run(self):
        calls = []
        events.debounce("a", 0.05, calls.append, "a")
        events.debounce("b", 0.05, calls.append, "b")
        time.sleep(0.15)
        self.assertEqual(sorted(calls), ["a", "b"])

    def test_debounce_callback_error_does_not_escape(self):
        calls = []
        def boom(): raise ValueError("x")
        events.debounce("bad", 0.01, boom)
        events.debounce("ok", 0.02, calls.append, 1)
        time.sleep(0.1)
        self.assertEqual(calls, [1])

    def test_cancel_and_pending(self):
        calls = []
        events.debounce("c", 0.2, calls.append, 1)
        self.assertEqual(events.pending("c"), 1)
        self.assertTrue(events.cancel("c"))
        self.assertEqual(events.pending("c"), 0)
        time.sleep(0.25)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
