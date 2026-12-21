"""视频就绪事件：下载完成写入真实 .strm 后唤醒等待中的点播请求。"""
import threading

_COND = threading.Condition()
_VERSION = 0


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
