"""视频就绪事件：下载完成写入真实 .strm 后唤醒等待中的点播请求。"""
import threading
import time

_COND = threading.Condition()
_VERSION = 0
_REQUESTS = {}
_REQUEST_TTL = 1800
_WAKE = threading.Event()


def request_playback(work, season=1, episode=1):
    """Prioritize a requested episode while its download is pending."""
    key = (str(work), str(season or 1), str(episode or 1))
    if not key[0]:
        return
    with _COND:
        _REQUESTS[key] = time.monotonic()
        _WAKE.set()
        _COND.notify_all()
    try:
        import events
        events.publish("playback.requested", {
            "work_id": key[0], "season": int(season or 1), "ep": int(episode or 1)})
    except Exception:                               # noqa: BLE001
        pass


def requested(task):
    key = (str(task.get("work") or ""), str(task.get("season") or 1),
           str(task.get("ep") or 1))
    with _COND:
        now = time.monotonic()
        for old, at in list(_REQUESTS.items()):
            if now - at > _REQUEST_TTL:
                del _REQUESTS[old]
        return key in _REQUESTS


def wait_for_request(timeout):
    """Wake the playback worker when a request arrives."""
    _WAKE.wait(timeout)
    _WAKE.clear()


def wake():
    _WAKE.set()
    with _COND:
        _COND.notify_all()


def playback_ready(work, season=1, episode=1):
    key = (str(work), str(season or 1), str(episode or 1))
    with _COND:
        _REQUESTS.pop(key, None)


def version():
    with _COND:
        return _VERSION


def notify():
    global _VERSION
    with _COND:
        _VERSION += 1
        _COND.notify_all()


def wait(version_seen, timeout):
    """Wait until a notification newer than version_seen, or timeout."""
    with _COND:
        if _VERSION != version_seen:
            return _VERSION
        if timeout > 0:
            _COND.wait(timeout)
        return _VERSION
