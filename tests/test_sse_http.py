import http.client
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "app"))
import main


class SSEHttpTests(unittest.TestCase):
    def test_download_publish_reaches_events_endpoint_as_change(self):
        server = main.ThreadingHTTPServer(("127.0.0.1", 0), main.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.request("GET", "/api/events")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.readline().strip(), b": connected")
            # Allow the server loop to snapshot its initial revision before publishing.
            time.sleep(0.15)
            main.events.publish("download.requested", {"work_id": "sse-test", "season": 1, "ep": 1})
            received_change = False
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if response.readline().strip() == b"event: change":
                    received_change = True
                    break
            self.assertTrue(received_change, "download.requested did not reach /api/events")
        finally:
            conn.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
