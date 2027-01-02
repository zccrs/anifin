"""追番管家 配置存储：/data/config.json"""
import json, os, threading
import urllib.parse

import source_sites
import timing

CFG_PATH = os.environ.get("CHASEANIME_CFG", "/data/config.json")
UNIFIED_META_ROOT = os.environ.get("ANIFIN_META_ROOT", "/data/meta")
_lock = threading.RLock()

PLACEHOLDER_HLS_READY_MODES = ("endlist", "continue")
DEFAULTS = {
    # 统一元数据目录 = Git/镜像只读下层 + 持久化用户可写上层
    "meta_dir": UNIFIED_META_ROOT,
    "meta_sync": {
        "mode": "git",               # 元数据只通过官方 Git 仓库更新
        "enabled": True,
        "branch": "master",
        "interval_minutes": 60,
        "priority": "official",      # 旧配置兼容字段；官方层固定优先于镜像基座
        "mirror": "github",
        "mirror_url": "",
    },
    "video_dir": "",                   # 视频存储目录：无默认值，必须由用户设置（取决于用户加的网盘挂载）
    "filter": {"min_rating": 0, "filter_kids": True, "filter_r18": True},
    "public_base": "",                  # 对播放器可见的本服务地址，如 http://192.168.1.10:8787
    "user_meta_host": "",               # 高级：写入用户元数据 .strm 的地址前缀；空=自动（懒猫内网地址优先，否则 public_base）
    "image_cache_ttl_days": 90,          # 本地图片缓存过期天数；0 表示永不清理
    "stream_mode": "direct",            # direct 或 proxy；直连不可用时自动回退代理
    "placeholder_hls_ready_mode": "endlist",  # endlist=就绪提示保持占位待重播；continue=切 2s 真实分片续播
    "placeholder_video_width": 3840,      # 占位画面尺寸；最高支持 3840x2160
    "placeholder_video_height": 2160,
    "placeholder_hls_subtitles": True,    # HLS 播放状态与进度使用 WebVTT
    "placeholder_legacy_text_video": False,  # 兼容不支持字幕的播放器
    "storage": {
        "115": {"enabled": False, "cookies": ""},
        "quark": {"enabled": False, "access_token": "", "refresh_token": "",
                  "cookies": "", "device_id": "", "root_fid": "0", "library": "动漫"},
    },
    # 多挂载：每项 {id, type:115|quark, name, root, video_dir, ...凭据}
    "mounts": [],
    "video_target": None,
    "video_fallback_target": None,     # 备用视频存储目录：主用不可达或下载失败时使用
    "video_fallback_dir": "",          # 备用目录为本地路径时的实际根目录（内部字段）
    "jellyfin": {"url": "", "api_key": "", "user_id": "", "library_root": ""},
    "jellyfin_refresh": {"enabled": True, "time": "02:00"},
    "danmu": {"enabled": False,
              "server_url": "https://danmu-api.zccrs.heiyu.space",
              "allowed_platforms": ""},
    "hermes": {"base_url": "", "api_key": ""},          # 旧内置 AI 配置（已废弃，仅兼容）
    # 小龙猫联动：不内嵌 AI；通过 MCP+Skill 双向协作
    "assistant": {"pick_source": False, "post_verify": False, "endpoint": "", "share_watch_history": True,
                  "probe_timeout": 180},  # 秒：发消息/手动检查后等待小龙猫回应的时限
    "assistant_recommendations": [],         # 小龙猫推荐的作品（首页轮播优先展示，含推荐理由）
    "watch_history": {"updated_at": 0, "source": "", "items": [], "total_minutes": 0,
                      "watched_episodes": 0, "preferences": {}},  # 观看历史本地缓存
    "assistant_tasks": [],
    "assistant_results": [],
    "quality": {"prefer_4k": True, "prefer_10bit": True, "allow_multi_version": False},
    "sources": {
        "bilibili": {"enabled": False, "cookies": ""},
        # 内置下载来源站点（国内直连/镜像优先）；base_url 可改成自己的镜像或反向代理
        **source_sites.defaults(),
        # 自定义 RSS/Atom 搜索源：[{id, name, url(含 {query}), enabled}]
        "custom": [],
    },
    "follow": [],                       # [{id, name, channels:[...]}]
    "tasks": [],                        # 离线下载中/待收尾任务
    "history": [],                      # 下载历史（完成/失败）
    "engine": {"enabled": True, "interval_minutes": 120, "schedule_mode": "interval",
               "follow_history_threshold": 30,
               "daily_time": "09:00", "timezone": "Asia/Shanghai", "last_daily": ""},
    "timing": dict(timing.DEFAULTS),
    "notify": {"enabled": True, "webhook": "", "bark": "", "telegram_token": "", "telegram_chat": "", "channels": []},
    "auto_meta": {"enabled": False, "interval_minutes": 180, "recent_days": 60,
                  "airing_notify": True, "airing_notify_recent_days": 3},  # 自动检查连载番剧元数据 + 新番开播通知
    "ignored_builtin": [],          # 用户隐藏的内置番剧 id（不改包内文件）
    "notifications": [],
}


def _merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def apply_auto_public(cfg):
    """对外访问地址：默认用懒猫应用域名 https://<LAZYCAT_APP_DOMAIN>
    仅当为空或存的是旧的内部 *.lzcapp 地址时才覆盖（用户手动填的其它地址保留）"""
    dom = (os.environ.get("LAZYCAT_APP_DOMAIN") or "").strip()
    pb = (cfg.get("public_base") or "").strip()
    envbase = str(os.environ.get("ANIFIN_PUBLIC_BASE") or "").strip().rstrip("/")
    if envbase and not pb:
        cfg["public_base"] = envbase
    elif dom and (not pb or ".lzcapp" in pb):
        cfg["public_base"] = "https://" + dom
    return cfg


def apply_auto_jellyfin(cfg):
    """全托管模式：自动发现同包内嵌的 Jellyfin 地址。"""
    jf = cfg.setdefault("jellyfin", {})
    if not jf.get("url"):
        hint = os.environ.get("CHASEANIME_JELLYFIN_HINT", "").strip()
        if hint:
            jf["url"] = hint
    return cfg


def public_base(cfg=None):
    """Public base URL derived from config / platform env (never a hardcoded domain)."""
    cfg = cfg if cfg is not None else load()
    pb = str((cfg or {}).get("public_base") or "").strip().rstrip("/")
    if pb:
        return pb
    envbase = str(os.environ.get("ANIFIN_PUBLIC_BASE") or "").strip().rstrip("/")
    if envbase:
        return envbase
    dom = str(os.environ.get("LAZYCAT_APP_DOMAIN") or "").strip().strip("/")
    if dom:
        return dom.rstrip("/") if dom.startswith(("http://", "https://")) else "https://" + dom
    return ""


def normalize_user_meta_host(value):
    """规范化高级设置 user_meta_host（地址前缀）。"""
    v = str(value or "").strip().rstrip("/")
    if not v:
        return ""
    if "://" not in v:
        v = "http://" + v
    u = urllib.parse.urlsplit(v)
    if u.scheme not in ("http", "https") or not u.netloc or u.query or u.fragment:
        raise ValueError("用户元数据 Host 需为 http(s)://host[:port]")
    if u.path not in ("", "/"):
        raise ValueError("用户元数据 Host 只填写协议、主机和端口，不要带路径")
    return (u.scheme + "://" + u.netloc).rstrip("/")


def default_user_meta_host(cfg=None):
    """默认用户元数据 .strm 地址：懒猫内网服务地址优先，独立部署用 public_base。"""
    if os.environ.get("CHASEANIME_JELLYFIN_HINT"):
        svc = str(os.environ.get("LAZYCAT_APP_SERVICE_NAME") or "").strip()
        app_id = str(os.environ.get("LAZYCAT_APP_ID") or "").strip()
        if svc and app_id:
            return f"http://{svc}.{app_id}.lzcapp:8787"
    return public_base(cfg)


def user_meta_host(cfg=None):
    """Effective host/base written into user metadata .strm (advanced override aware)."""
    cfg = cfg if cfg is not None else load()
    v = str((cfg or {}).get("user_meta_host") or "").strip().rstrip("/")
    if v:
        return v
    return default_user_meta_host(cfg)


def stream_base(cfg=None):
    """Base URL written into user metadata .strm files (advanced setting with auto default).

    Reverse-proxy playback URLs are NOT built from this value; they use the
    requester's Host header so multiple domains keep working.
    """
    return user_meta_host(cfg)


def internal_base():
    """Base URL for app <-> embedded Jellyfin traffic inside the same container."""
    return str(os.environ.get("ANIFIN_INTERNAL_BASE") or "http://127.0.0.1:8787").rstrip("/")


_LEGACY_ENGINE_KEYS = ("favorite_download_mode",)


def _sanitize(cfg):
    """Drop removed scheduling settings while keeping old config readable."""
    if not isinstance(cfg, dict):
        return cfg
    # 旧 wait 模式已移除，历史配置中的 vod_mode 字段直接忽略。
    cfg.pop("vod_mode", None)
    if cfg.get("placeholder_hls_ready_mode") not in PLACEHOLDER_HLS_READY_MODES:
        cfg["placeholder_hls_ready_mode"] = "endlist"
    # Migrate pre-4K default 640x360 dimensions. Default asset/subtitle mode
    # always uses the bundled 4K asset; legacy text mode keeps explicit sizes.
    if (cfg.get("placeholder_hls_subtitles", True)
            and not cfg.get("placeholder_legacy_text_video", False)):
        try:
            width = int(cfg.get("placeholder_video_width", 3840))
            height = int(cfg.get("placeholder_video_height", 2160))
        except (TypeError, ValueError):
            width = height = 0
        if (width, height) == (640, 360):
            cfg["placeholder_video_width"] = 3840
            cfg["placeholder_video_height"] = 2160
    timing_cfg = cfg.get("timing")
    if isinstance(timing_cfg, dict):
        cfg["timing"] = {k: v for k, v in timing_cfg.items() if k in timing.LIMITS}
    engine_cfg = cfg.get("engine")
    if isinstance(engine_cfg, dict):
        for key in _LEGACY_ENGINE_KEYS:
            engine_cfg.pop(key, None)
    return cfg


def _load_unlocked():
    if not os.path.exists(CFG_PATH):
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULTS, f, ensure_ascii=False, indent=1)
        return _sanitize(apply_auto_public(
            apply_auto_jellyfin(json.loads(json.dumps(DEFAULTS)))))
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            cur = json.load(f)
    except Exception:
        cur = {}
    cfg = _merge(json.loads(json.dumps(DEFAULTS)), cur)
    # 丢弃旧版可自定义 Git 仓库/镜像配置，防止继续从设置 API 暴露。
    for key in ("repo", "token"):
        (cfg.get("meta_sync") or {}).pop(key, None)
    # 高级设置已移除评分源凭据，兼容读取旧配置时直接忽略，避免状态接口回显旧值。
    for key in ("bangumi", "tmdb", "omdb"):
        cfg.pop(key, None)
    cfg.setdefault("meta_sync", {}).update(mode="git", priority="official")
    # 旧的全局收藏/追番下载范围选项已移除；兼容读取旧配置并忽略。
    cfg = _sanitize(cfg)
    cfg["mounts"] = [m for m in cfg.get("mounts") or [] if m.get("type") in ("115", "quark")]
    # 元数据不再分 user_meta / meta：统一落到 OverlayFS 合并视图。
    # 历史默认路径直接归一到 ANIFIN_META_ROOT 指向的合并视图。
    md = (cfg.get("meta_dir") or "").strip()
    if not md or md in ("/data/meta", "/data/user_meta"):
        cfg["meta_dir"] = UNIFIED_META_ROOT
    return apply_auto_public(apply_auto_jellyfin(cfg))


def load():
    with _lock:
        return _load_unlocked()


def _save_unlocked(cfg):
    cfg = _sanitize(cfg)
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_PATH)
    return cfg


def save(cfg):
    with _lock:
        return _save_unlocked(cfg)


def patch(p):
    with _lock:
        return _save_unlocked(_merge(_load_unlocked(), p))


def update(fn):
    """Atomic read-modify-write: fn(cur) may mutate cur or return a new config."""
    with _lock:
        cur = _load_unlocked()
        out = fn(cur)
        return _save_unlocked(cur if out is None else out)
