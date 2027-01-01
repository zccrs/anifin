"""超时、后台行为参数、追番调度与调度器内部常量。"""
import datetime
import re
import sys
import threading
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOG_LOCK = threading.Lock()
_LOG_STREAM = None


def emit(trace, stage, elapsed_ms, count=None):
    """Write one playback-timing record as a complete, serialized log line."""
    if count is None:
        line = "[playback-timing] trace=%s stage=%s elapsed_ms=%.1f" % (
            trace, stage, elapsed_ms)
    else:
        line = "[playback-timing] trace=%s stage=%s count=%d elapsed_ms=%.1f" % (
            trace, stage, count, elapsed_ms)
    with _LOG_LOCK:
        stream = _LOG_STREAM if _LOG_STREAM is not None else sys.stdout
        stream.write(line + "\n")
        stream.flush()


def timed(trace, stage, callback):
    """Run one playback stage and log only its correlation ID and duration."""
    started = time.perf_counter()
    try:
        return callback()
    finally:
        emit(trace, stage, (time.perf_counter() - started) * 1000)

# 默认值、最小值、最大值。高级设置中的用户可调参数；调度器内部轮询节拍
#（如 scheduler_poll_seconds）不在此列，由模块内部常量决定。
LIMITS = {
    "network_seconds": (10, 1, 600),
    "search_seconds": (25, 1, 600),
    "cloud_seconds": (40, 1, 900),
    "stream_seconds": (600, 10, 86400),
    "direct_seconds": (10, 1, 120),
    "notify_seconds": (8, 1, 120),
    "qr_poll_seconds": (55, 35, 180),
    "startup_seconds": (600, 10, 7200),
    "transfer_seconds": (3600, 30, 86400),
    "pending_retry_seconds": (300, 5, 86400),
    "segment_delay_seconds": (12, 0, 600),
    "placeholder_wait_seconds": (3, 0, 120),
    "playback_direct_budget_seconds": (20, 1, 120),
    "placeholder_request_seconds": (20, 1, 120),
}
DEFAULTS = {key: values[0] for key, values in LIMITS.items()}

# 调度器内部固定常量：不暴露为用户设置。
META_MARKER_WATCH_SECONDS = 60
DEFAULT_FOLLOW_INTERVAL_MINUTES = 120

# 已从高级设置移除的纯调度器内部节拍：仅用于旧代码/旧配置兼容读取。
INTERNAL_DEFAULTS = {
    "scheduler_poll_seconds": META_MARKER_WATCH_SECONDS,
}


def seconds(key, cfg=None):
    # 延迟导入避免与配置模块循环依赖。
    if key in LIMITS:
        try:
            if cfg is None:
                import config
                cfg = config.load()
            value = ((cfg or {}).get("timing") or {}).get(key, DEFAULTS[key])
            _, low, high = LIMITS[key]
            return value if type(value) is int and low <= value <= high else DEFAULTS[key]
        except (OSError, ValueError, TypeError):
            return DEFAULTS[key]
    if key in INTERNAL_DEFAULTS:
        return INTERNAL_DEFAULTS[key]
    raise KeyError(key)


def validate(patch):
    if not isinstance(patch, dict):
        raise ValueError("超时设置格式无效")
    for key, value in patch.items():
        if key not in LIMITS:
            raise ValueError("未知的超时设置")
        _, low, high = LIMITS[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} 应为 {low} 至 {high} 秒")


def validate_engine(patch):
    if not isinstance(patch, dict):
        raise ValueError("计划任务设置格式无效")
    if "enabled" in patch and type(patch["enabled"]) is not bool:
        raise ValueError("启用自动追番必须为布尔值")
    if "follow_history_threshold" in patch:
        value = patch["follow_history_threshold"]
        if type(value) is not int or not 1 <= value <= 9999:
            raise ValueError("追番自动下载历史阈值应为 1 至 9999 集")
    if "interval_minutes" in patch and (type(patch["interval_minutes"]) is not int or
            not 1 <= patch["interval_minutes"] <= 43200):
        raise ValueError("追番检查间隔应为 1 至 43200 分钟")
    if patch.get("schedule_mode", "interval") not in ("interval", "daily"):
        raise ValueError("计划任务模式无效")
    if "daily_time" in patch and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(patch["daily_time"])):
        raise ValueError("执行时间应为 HH:MM")
    if "timezone" in patch:
        try:
            ZoneInfo(patch["timezone"])
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ValueError("无效的时区") from None


def validate_jellyfin_refresh(patch):
    if not isinstance(patch, dict):
        raise ValueError("Jellyfin 刷新计划设置格式无效")
    if "enabled" in patch and type(patch["enabled"]) is not bool:
        raise ValueError("启用 Jellyfin 每日刷新必须为布尔值")
    if "time" in patch and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(patch["time"])):
        raise ValueError("Jellyfin 刷新时间应为 HH:MM")


def daily_due(engine, now=None):
    """每日任务在指定时刻之后执行一次，停机错过时在当日恢复后补执行。"""
    try:
        zone = ZoneInfo(engine.get("timezone") or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = datetime.timezone(datetime.timedelta(hours=8))
    local = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(zone)
    day = local.date().isoformat()
    due = local.strftime("%H:%M") >= (engine.get("daily_time") or "09:00")
    return day if due and engine.get("last_daily") != day else ""
