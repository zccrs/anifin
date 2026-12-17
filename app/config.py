"""追番管家 配置存储：/data/config.json"""
import json, os, threading

CFG_PATH = os.environ.get("CHASEANIME_CFG", "/data/config.json")
_lock = threading.Lock()

DEFAULTS = {
    "meta_dir": "/data/meta",           # 元数据/strm 目录（挂载到 Jellyfin 可见处）
    "public_base": "",                  # 对播放器可见的本服务地址，如 http://192.168.1.10:8787
    "storage": {
        "115": {"enabled": False, "cookies": ""},
        "quark": {"enabled": False, "access_token": "", "refresh_token": "",
                  "device_id": "", "root_fid": "0", "library": "动漫"},
    },
    # 多挂载：每项 {id, type:115|quark|webdav, name, root, video_dir, ...凭据}
    "mounts": [],
    "jellyfin": {"url": "", "api_key": "", "user_id": "", "library_root": ""},
    "hermes": {"base_url": "", "api_key": ""},
    "bangumi": {"token": ""},
    "tmdb": {"api_key": ""},
    "omdb": {"api_key": ""},
    "quality": {"prefer_4k": True, "prefer_10bit": True, "allow_multi_version": False},
    "sources": {
        "bilibili": {"enabled": False, "cookies": ""},
    },
    "follow": [],                       # [{id, name, channels:[...]}]
    "tasks": [],                        # 离线下载中/待收尾任务
    "engine": {"enabled": True, "interval_minutes": 120},
    "auto_refresh_hours": 6,
}


def _merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load():
    with _lock:
        if not os.path.exists(CFG_PATH):
            os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
            json.dump(DEFAULTS, open(CFG_PATH, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
            return json.loads(json.dumps(DEFAULTS))
        try:
            cur = json.load(open(CFG_PATH, encoding="utf-8"))
        except Exception:
            cur = {}
        return _merge(json.loads(json.dumps(DEFAULTS)), cur)


def save(cfg):
    with _lock:
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        tmp = CFG_PATH + ".tmp"
        json.dump(cfg, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.replace(tmp, CFG_PATH)
    return cfg


def patch(p):
    return save(_merge(load(), p))
