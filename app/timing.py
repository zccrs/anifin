"""超时、轮询与计划任务时间配置。时间单位由字段名确定。"""
import datetime
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# 默认值、最小值、最大值。长轮询需要覆盖服务端等待时间。
LIMITS = {
    "network_seconds": (10, 1, 600),
    "search_seconds": (25, 1, 600),
    "cloud_seconds": (40, 1, 900),
    "stream_seconds": (600, 10, 86400),
    "direct_seconds": (8, 1, 120),
    "notify_seconds": (8, 1, 120),
    "qr_poll_seconds": (55, 35, 180),
    "startup_seconds": (600, 10, 7200),
    "transfer_seconds": (3600, 30, 86400),
    "scheduler_poll_seconds": (60, 5, 3600),
    "pending_retry_seconds": (300, 5, 86400),
    "segment_delay_seconds": (12, 0, 600),
    "placeholder_wait_seconds": (10, 0, 120),
}
DEFAULTS = {key: values[0] for key, values in LIMITS.items()}


def seconds(key):
    # 延迟导入避免与配置模块循环依赖。
    import config
    try:
        value = (config.load().get("timing") or {}).get(key, DEFAULTS[key])
        _, low, high = LIMITS[key]
        return value if type(value) is int and low <= value <= high else DEFAULTS[key]
    except (OSError, ValueError, TypeError):
        return DEFAULTS[key]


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
