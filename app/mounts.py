"""多存储挂载：115 / 夸克 / WebDAV，每类可添加多个，支持树形浏览。"""
import hashlib, time
import uuid

import config as C
import v115, vquark, webdav

TYPE_LABEL = {"115": "115 网盘", "quark": "夸克网盘", "webdav": "WebDAV"}


def _nid():
    return "m" + uuid.uuid4().hex[:10]


def masked(m):
    out = dict(m)
    for k in ("cookies", "access_token", "refresh_token", "password"):
        if out.get(k):
            out[k] = "***已配置***"
    out["ok"] = True
    return out


def _fill(m):
    """挂载没带凭据（或带了掩码串 ***已配置***）时，回落到全局账号（115/夸克）"""
    m = dict(m)
    st = (C.load().get("storage") or {})
    MASK = "***已配置***"

    def _empty(v):
        return v in (None, "", MASK)

    if m.get("type") == "115" and _empty(m.get("cookies")):
        m["cookies"] = (st.get("115") or {}).get("cookies") or ""
    if m.get("type") == "quark":
        q = st.get("quark") or {}
        # 夸克挂载复用全局登录态（刷新 token 会更新全局；挂载自己的旧 token 会失效）
        if q.get("access_token"):
            m["access_token"] = q.get("access_token") or ""
        if q.get("device_id"):
            m["device_id"] = q.get("device_id") or ""
    return m


def test_conn(m):
    """连通性测试：115/夸克 列目录，webdav PROPFIND"""
    m = _fill(m)
    t = m.get("type")
    try:
        if t == "115":
            items = v115.list_dir(m.get("cookies", ""), m.get("root") or "0")
            return {"ok": True, "count": len(items)}
        if t == "quark":
            r = vquark.list_dir(m.get("access_token", ""), m.get("device_id", ""),
                                 m.get("root") or "0", page_size=5)
            return {"ok": True, "count": r.get("total", 0)}
        if t == "webdav":
            return webdav.check(m.get("url", ""), m.get("username", ""), m.get("password", ""))
        return {"ok": False, "error": "未知类型"}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:140]}


def list_children(m, path=None):
    """列某个挂载路径下的一级子目录"""
    m = _fill(m)
    t = m.get("type")
    p = path if path not in (None, "") else (m.get("root") or ("/" if t == "webdav" else "0"))
    if t == "115":
        items = v115.list_dir(m.get("cookies", ""), str(p))
        return [{"name": x.get("n"), "id": str(x.get("cid")),
                 "has_children": True} for x in items if x.get("cid") and not x.get("fid")]
    if t == "quark":
        r = vquark.list_dir(m.get("access_token", ""), m.get("device_id", ""), str(p),
                            page_size=200)
        return [{"name": f.get("filename"), "id": str(f.get("fid"))}
                for f in r.get("files", []) if f.get("isdir") == 1]
    if t == "webdav":
        return [{"name": x["name"], "id": x["path"]}
                for x in webdav.list_dir(m.get("url", ""), m.get("username", ""),
                                         m.get("password", ""), p or "/") if x.get("dir")]
    raise RuntimeError("未知类型")


def add(cfg, data):
    t = (data.get("type") or "").strip()
    if t not in TYPE_LABEL:
        return {"ok": False, "error": "类型必须是 115 / quark / webdav"}
    name = (data.get("name") or "").strip() or TYPE_LABEL[t]
    m = {"id": _nid(), "type": t, "name": name, "created": int(time.time())}
    for k in ("cookies", "access_token", "refresh_token", "device_id", "url",
              "username", "password", "root", "video_dir", "video_dir_path"):
        if data.get(k) not in (None, ""):
            m[k] = data[k]
    if t == "webdav" and not m.get("url"):
        return {"ok": False, "error": "WebDAV 需要 URL"}
    # 挂载可以不带凭据：使用设置页已登录的全局账号（test/tree 时由 _fill 回落）
    _st = C.load().get("storage") or {}
    if t == "115" and not m.get("cookies") and not (_st.get("115") or {}).get("cookies"):
        return {"ok": False, "error": "115 未登录：请先扫码/粘贴 cookies，或在设置页登录 115"}
    if t == "quark" and not m.get("access_token") and not (_st.get("quark") or {}).get("access_token"):
        return {"ok": False, "error": "夸克未登录：请先扫码或填写 token"}
    ms = cfg.get("mounts") or []
    ms.append(m)
    return {"ok": True, "mount": m, "mounts": ms}


def remove(cfg, mid):
    ms = [x for x in (cfg.get("mounts") or []) if x.get("id") != mid]
    return {"ok": True, "mounts": ms}


def find(cfg, mid):
    for m in cfg.get("mounts") or []:
        if m.get("id") == mid:
            return m
    return None
