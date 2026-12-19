"""追番管家 配置存储：/data/config.json"""
import json, os, threading, time

CFG_PATH = os.environ.get("CHASEANIME_CFG", "/data/config.json")
_lock = threading.Lock()

DEFAULTS = {
    "meta_dir": "/data/user_meta",      # 用户元数据/strm 目录（user meta，Jellyfin 可见）
    "filter": {"min_rating": 0, "filter_kids": False, "filter_r18": False},
    "public_base": "",                  # 对播放器可见的本服务地址，如 http://192.168.1.10:8787
    "storage": {
        "115": {"enabled": False, "cookies": ""},
        "quark": {"enabled": False, "access_token": "", "refresh_token": "",
                  "device_id": "", "root_fid": "0", "library": "动漫"},
    },
    # 多挂载：每项 {id, type:115|quark|webdav, name, root, video_dir, ...凭据}
    "mounts": [],
    "jellyfin": {"url": "", "api_key": "", "user_id": "", "library_root": ""},
    "hermes": {"base_url": "", "api_key": ""},          # 旧内置 AI 配置（已废弃，仅兼容）
    # 小龙猫联动：不内嵌 AI；通过 MCP+Skill 双向协作
    "assistant": {"pick_source": False, "post_verify": False, "endpoint": ""},
    "assistant_tasks": [],
    "assistant_results": [],
    "bangumi": {"token": ""},
    "tmdb": {"api_key": ""},
    "omdb": {"api_key": ""},
    "quality": {"prefer_4k": True, "prefer_10bit": True, "allow_multi_version": False},
    "sources": {
        "bilibili": {"enabled": False, "cookies": ""},
    },
    "follow": [],                       # [{id, name, channels:[...]}]
    "tasks": [],                        # 离线下载中/待收尾任务
    "history": [],                      # 下载历史（完成/失败）
    "engine": {"enabled": True, "interval_minutes": 120},
    "notify": {"enabled": True, "webhook": "", "bark": "", "telegram_token": "", "telegram_chat": "", "channels": []},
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


_JFKEY = {"t": 0, "k": ""}


def _jf_db_paths():
    p = os.environ.get("CHASEANIME_JELLYFIN_DB", "").strip()
    out = [p] if p else []
    out += ["/jellyfin-config/data/jellyfin.db",
            "/lzcapp/var/jellyfin/config/data/jellyfin.db"]
    return [x for x in out if x]


def _read_jf_api_key():
    now = time.time()
    if now - _JFKEY["t"] < 30:
        return _JFKEY["k"]
    key = ""
    for p in _jf_db_paths():
        if not os.path.exists(p):
            continue
        try:
            import sqlite3
            con = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=3)
            row = con.execute("select AccessToken from ApiKeys limit 1").fetchone()
            con.close()
            if row and row[0]:
                key = row[0]
                break
            # 表存在但还没有任何 key → 造一个（用户无需进 Jellyfin 后台手动建）
            import uuid
            tok = uuid.uuid4().hex
            con = sqlite3.connect(p, timeout=3)
            con.execute("insert into ApiKeys (DateCreated, DateLastActivity, Name, AccessToken)"
                        " values (?, '0001-01-01 00:00:00', 'chaseanime', ?)",
                        (time.strftime("%Y-%m-%d %H:%M:%S"), tok))
            con.commit()
            con.close()
            key = tok
            break
        except Exception:
            continue
    _JFKEY.update(t=now, k=key)
    return key


def apply_auto_public(cfg):
    """对外访问地址：默认用懒猫应用域名 https://<LAZYCAT_APP_DOMAIN>
    仅当为空或存的是旧的内部 *.lzcapp 地址时才覆盖（用户手动填的其它地址保留）"""
    dom = (os.environ.get("LAZYCAT_APP_DOMAIN") or "").strip()
    pb = (cfg.get("public_base") or "").strip()
    if dom and (not pb or ".lzcapp" in pb):
        cfg["public_base"] = "https://" + dom
    return cfg


def apply_auto_jellyfin(cfg):
    """全托管模式：自动发现同包内嵌的 Jellyfin（URL 提示 + 直接从它的库读/建 API Key）"""
    jf = cfg.setdefault("jellyfin", {})
    if not jf.get("url"):
        hint = os.environ.get("CHASEANIME_JELLYFIN_HINT", "").strip()
        if hint:
            jf["url"] = hint
    if not jf.get("api_key"):
        k = _read_jf_api_key()
        if k:
            jf["api_key"] = k
    return cfg


def load():
    with _lock:
        if not os.path.exists(CFG_PATH):
            os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
            json.dump(DEFAULTS, open(CFG_PATH, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
            return apply_auto_public(apply_auto_jellyfin(json.loads(json.dumps(DEFAULTS))))
        try:
            cur = json.load(open(CFG_PATH, encoding="utf-8"))
        except Exception:
            cur = {}
        cfg = _merge(json.loads(json.dumps(DEFAULTS)), cur)
        # 旧默认 meta_dir=/data/meta 现拆分为：/data/meta（季度元数据软链目录）+ user meta
        if not cfg.get("meta_dir") or cfg.get("meta_dir") == "/data/meta":
            cfg["meta_dir"] = "/data/user_meta"
        return apply_auto_public(apply_auto_jellyfin(cfg))


def save(cfg):
    with _lock:
        os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
        tmp = CFG_PATH + ".tmp"
        json.dump(cfg, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.replace(tmp, CFG_PATH)
    return cfg


def patch(p):
    return save(_merge(load(), p))
