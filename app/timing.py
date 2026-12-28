"""网络/接口超时设置与内部固定时间常量。

高级设置只暴露真正的请求/传输超时；调度器内部节拍、后台重试、下载后
扫描延迟、点播等待等由任务创建方/模块内部决定，固定为模块常量，不再作为
用户配置项。
"""
# 默认值、最小值、最大值（仅用户可调的超时项）。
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
}
DEFAULTS = {key: values[0] for key, values in LIMITS.items()}

# 内部固定调度/延迟常量：由任务创建方决定，不是设置项。
META_MARKER_WATCH_SECONDS = 60
PENDING_RETRY_SECONDS = 300
PENDING_FALLBACK_SECONDS = 60
SEGMENT_SCAN_DELAY_SECONDS = 12
PLACEHOLDER_WAIT_SECONDS = 10
DEFAULT_FOLLOW_INTERVAL_MINUTES = 120

# 已从设置移除的旧字段：仅用于旧代码/旧配置兼容读取，不写入新配置。
INTERNAL_DEFAULTS = {
    "scheduler_poll_seconds": META_MARKER_WATCH_SECONDS,
    "pending_retry_seconds": PENDING_RETRY_SECONDS,
    "segment_delay_seconds": SEGMENT_SCAN_DELAY_SECONDS,
    "placeholder_wait_seconds": PLACEHOLDER_WAIT_SECONDS,
}


def seconds(key):
    # 延迟导入避免与配置模块循环依赖。
    if key in LIMITS:
        try:
            import config
            value = (config.load().get("timing") or {}).get(key, DEFAULTS[key])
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
