"""Reproducible local `/api/events` and `/api/downloads` timing fixture.

Run an HTTP/SSE measurement:
  python tests/measure_download_sse.py --enqueue-delay-ms 350

Run a local app server for the live Playwright case:
  python tests/measure_download_sse.py --serve --port 18787 --enqueue-delay-ms 1200
  ANIFIN_SSE_LIVE_TEST_BASE=http://127.0.0.1:18787 npm run test:e2e -- --grep "retry shows an immediate" --project=desktop

The enqueue operation is deliberately synthetic. Its configured delay is
reported separately and must not be read as production download latency.
"""
import argparse
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request


def prepare(args):
    temp = tempfile.TemporaryDirectory(prefix="anifin-sse-fixture-")
    os.environ["CHASEANIME_CFG"] = os.path.join(temp.name, "config.json")
    os.environ["ANIFIN_STANDALONE"] = "1"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.join(root, "app"))
    import config
    import events
    import event_checker
    import main
    import video_manager

    cfg = config.load()
    cfg["history"] = ([{"work": "demo1", "work_name": "测试作品", "title": "第一集",
                        "season": 1, "ep": 1, "status": "failed", "error": "fixture failure",
                        "at": time.time()}] if args.serve else [])
    cfg["tasks"] = []
    config.save(cfg)
    main._download_work_index = lambda _cfg: {}
    main._cleanup_ghost_history = lambda _cfg, _idx: False
    main._heal_existing_video_failures = lambda _cfg, _idx: False
    # The HTTP handler publishes the real request event; suppress only the
    # unrelated engine worker so this fixture never starts a real download.
    event_checker._on_download_requested = lambda _payload: None

    def enqueue(_manager, work_id, season=1, episode=1, log=None, trial=True):
        def persist():
            time.sleep(max(0, args.enqueue_delay_ms) / 1000)
            data = config.load()
            row = {"work": str(work_id), "work_name": "测试作品", "title": "第一集",
                   "season": int(season), "ep": int(episode), "status": "queued",
                   "state": "已找到片源，准备下载", "at": time.time()}
            data["history"] = [row]
            data["tasks"] = [row]
            config.save(data)
            events.publish("tasks.changed", {"work_id": str(work_id), "ep": int(episode)})
        threading.Thread(target=persist, daemon=True).start()
        return {"ok": True}

    video_manager.VideoManager.enqueue_trial_episode = enqueue

    def retry(_manager, work_id, season=1, episode=1, log=None, work_index=None):
        return enqueue(_manager, work_id, season=season, episode=episode, log=log, trial=False)

    video_manager.VideoManager.retry_failed_download = retry
    server = main.ThreadingHTTPServer(("127.0.0.1", args.port), main.H)
    return temp, server


def measure(server, delay_ms):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/api/events")
        stream = conn.getresponse()
        if stream.status != 200 or stream.readline().strip() != b": connected":
            raise RuntimeError("could not establish /api/events stream")
        started = time.perf_counter()
        request = urllib.request.Request(
            f"http://{host}:{port}/api/work/download_episode",
            data=json.dumps({"id": "demo1", "season": 1, "ep": 1}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise RuntimeError(f"download request failed: {result}")
        while stream.readline().strip() != b"event: change":
            pass
        change_ms = (time.perf_counter() - started) * 1000

        deadline = time.monotonic() + 5
        task_visible_ms = None
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"http://{host}:{port}/api/downloads", timeout=5) as response:
                downloads = json.load(response)
            if downloads.get("tasks"):
                task_visible_ms = (time.perf_counter() - started) * 1000
                break
            time.sleep(0.01)
        if task_visible_ms is None:
            raise RuntimeError("fixture task did not appear in /api/downloads")
        print(json.dumps({
            "http_handler": "app.main.H",
            "download_post_ok": True,
            "sse_change_after_post_ms": round(change_ms, 1),
            "backend_task_visible_after_post_ms": round(task_visible_ms, 1),
            "synthetic_enqueue_delay_ms": delay_ms,
            "task_status": downloads["tasks"][0].get("status"),
            "note": "backend visibility includes the synthetic fixture delay; not production enqueue latency",
        }, ensure_ascii=False))
    finally:
        conn.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="serve fixture HTTP app for Playwright")
    parser.add_argument("--port", type=int, default=0, help="listen port (0 chooses an ephemeral port)")
    parser.add_argument("--enqueue-delay-ms", type=int, default=350,
                        help="synthetic delay before a queued backend row is persisted")
    args = parser.parse_args()
    temp, server = prepare(args)
    try:
        if args.serve:
            print(f"fixture_ready=http://{server.server_address[0]}:{server.server_address[1]} synthetic_enqueue_delay_ms={args.enqueue_delay_ms}", flush=True)
            server.serve_forever()
        else:
            measure(server, args.enqueue_delay_ms)
    finally:
        server.server_close()
        temp.cleanup()


if __name__ == "__main__":
    main()
