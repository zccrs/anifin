"""多存储挂载：115 / 夸克，每类可添加多个，支持树形浏览。"""
import hashlib, time
import uuid

import config as C
import quark_offline
import v115, vquark
import lazy_drive

TYPE_LABEL = {"115": "115 网盘", "quark": "夸克网盘", "local": "懒猫网盘"}


def _nid():
    return "m" + uuid.uuid4().hex[:10]


def masked(m):
    out = dict(m)
    for k in ("cookies", "access_token", "refresh_token", "password"):
        if out.get(k):
            out[k] = "***已配置***"
    if m.get("type") == "115":
        try:
            _ck = _fill(m).get("cookies") or ""
            if _ck:
                out["client"] = v115.client_from_cookies(_ck)
        except Exception:
            pass
    if m.get("type") == "quark":
        try:
            _qm = _fill(m)
            _qc = quark_offline.client_for_record(_qm)
            if _qc.get("app"):
                out["client"] = _qc
        except Exception:
            pass
    out["ok"] = True
    return out


def quark_uses_global(m, q):
    q = q or {}
    token = m.get("access_token")
    cookie = m.get("cookies")
    own_token = token and token != "***已配置***"
    own_cookie = cookie and cookie != "***已配置***"
    if own_token:
        return (bool(m.get("device_id") and m.get("device_id") == q.get("device_id")) or
                bool(q.get("access_token") and token == q.get("access_token")) or
                bool(own_cookie and q.get("cookies") and cookie == q.get("cookies")))
    if own_cookie:
        return bool(q.get("cookies") and cookie == q.get("cookies"))
    return True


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
        # 未单独保存网页 Cookie 的夸克挂载沿用全局网页登录（旧版 TV 令牌挂载也借此恢复离线能力）。
        if _empty(m.get("cookies")) and q.get("cookies"):
            m["cookies"] = q.get("cookies") or ""
        # 未指定独立账号的挂载使用全局登录态。
        if quark_uses_global(m, q):
            if q.get("access_token") and _empty(m.get("access_token")):
                m["access_token"] = q.get("access_token") or ""
            if q.get("device_id"):
                m["device_id"] = q.get("device_id") or ""
            if _empty(m.get("cookies")):
                m["cookies"] = q.get("cookies") or ""
    return m


def quark_login_patch(cfg, cookies, client=None):
    """网页扫码成功后更新全局夸克登录态，并把依赖全局的旧 TV 挂载切到网页 Cookie。

    保留各自单独保存网页 Cookie 的夸克挂载（多账号）；没有独立网页 Cookie 的
    挂载清除旧 TV access_token/refresh_token/device_id，回落到全局网页 Cookie，
    这样重新扫码即可修复“TV 端登录无法离线下载”的挂载。
    """
    patch_client = dict(client) if isinstance(client, dict) else {}
    if not patch_client.get("app") and cookies:
        patch_client = quark_offline.client_from_cookies(cookies)
    mounts = [dict(m) for m in (cfg or {}).get("mounts") or []]
    for m in mounts:
        if m.get("type") != "quark":
            continue
        own = m.get("cookies")
        if own and own != "***已配置***":
            continue
        for k in ("access_token", "refresh_token", "device_id", "cookies"):
            m.pop(k, None)
        if patch_client.get("app"):
            m["client"] = dict(patch_client)
    st = {"cookies": cookies, "access_token": "", "refresh_token": "",
          "device_id": "", "enabled": True}
    if patch_client.get("app"):
        st["client"] = patch_client
    return {"mounts": mounts, "storage": {"quark": st}}


def test_conn(m):
    """连通性测试：115/夸克 列目录"""
    m = _fill(m)
    t = m.get("type")
    try:
        if t == "115":
            items = v115.list_dir(m.get("cookies", ""), m.get("root") or "0")
            return {"ok": True, "count": len(items)}
        if t == "quark":
            client = quark_offline.client_for_record(m)
            if m.get("cookies"):
                r = quark_offline.list_dir(m.get("cookies", ""), m.get("root") or "0", page_size=5)
                return {"ok": True, "count": r.get("total", 0),
                        "login_mode": "web", "offline_supported": True, "client": client}
            if m.get("access_token") or m.get("refresh_token"):
                r = vquark.list_dir(m.get("access_token", ""), m.get("device_id", ""),
                                    m.get("root") or "0", page_size=5)
                return {"ok": False, "error": quark_offline.TV_ONLY_ERROR,
                        "offline_supported": False, "login_mode": "tv",
                        "total": r.get("total", 0),
                        "sample": [f.get("filename") for f in r.get("files") or []],
                        "client": client}
            return {"ok": False, "error": quark_offline.NO_COOKIE_ERROR,
                    "offline_supported": False, "login_mode": "", "client": client}
        return {"ok": False, "error": "未知类型"}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:140]}


def list_children(m, path=None, include_files=False):
    """列某个挂载路径下的一级子目录"""
    m = _fill(m)
    t = m.get("type")
    p = path if path not in (None, "") else (m.get("root") or "0")
    if t == "115":
        items = v115.list_dir(m.get("cookies", ""), str(p))
        out = []
        for x in items:
            if x.get("cid") and not x.get("fid"):
                out.append({"name": x.get("n"), "id": str(x.get("cid")), "has_children": True, "dir": True})
            elif include_files and x.get("fid"):
                out.append({"name": x.get("n"), "id": str(x.get("fid")), "has_children": False, "dir": False,
                            "size": int(x.get("s") or x.get("size") or 0)})
        return out
    if t == "quark":
        if m.get("cookies"):
            r = quark_offline.list_dir(m.get("cookies", ""), str(p), page_size=100)
            files = r.get("files") or []
            out = [{"name": x.get("name"), "id": str(x.get("fid")), "dir": True}
                   for x in files if x.get("is_dir")]
            if include_files:
                out += [{"name": x.get("name"), "id": str(x.get("fid")), "dir": False,
                         "size": int(x.get("size") or 0)} for x in files if not x.get("is_dir")]
            return out
        items = []
        page = 1
        while True:
            r = vquark.list_dir(m.get("access_token", ""), m.get("device_id", ""), str(p),
                                page=page, page_size=100)
            files = r.get("files") or []
            items.extend({"name": f.get("filename"), "id": str(f.get("fid")), "dir": f.get("isdir") == 1,
                          "size": int(f.get("size") or 0)}
                         for f in files if include_files or f.get("isdir") == 1)
            if len(files) < 100 or page * 100 >= int(r.get("total") or 0):
                break
            page += 1
        return items
    raise RuntimeError("未知类型")


def name_error(name):
    if not isinstance(name, str) or not name.strip() or name.strip() in (".", ".."):
        return "挂载名称无效"
    if "/" in name:
        return "挂载名称不能包含 /"
    if name.strip() == lazy_drive.MOUNT["name"]:
        return "懒猫网盘是固定挂载"
    return ""


def login_patch(cfg, cookies, client=None):
    previous = (cfg.get("storage", {}).get("115") or {}).get("cookies")
    mounts = [dict(m) for m in cfg.get("mounts") or []]
    for m in mounts:
        if m.get("type") == "115":
            old = m.get("cookies") or previous
            m["cookies"] = cookies if not old or v115.account_id(old) == v115.account_id(cookies) else old
    st = {"cookies": cookies, "enabled": True}
    if client:
        st["client"] = client
    elif cookies:
        st["client"] = v115.client_from_cookies(cookies)
    return {"mounts": mounts, "storage": {"115": st}}


def add(cfg, data):
    t = (data.get("type") or "").strip()
    if t not in ("115", "quark"):
        return {"ok": False, "error": "类型必须是 115 / quark"}
    name = (data.get("name") or "").strip() or TYPE_LABEL[t]
    if error := name_error(name):
        return {"ok": False, "error": error}
    m = {"id": _nid(), "type": t, "name": name, "created": int(time.time())}
    for k in ("cookies", "access_token", "refresh_token", "device_id", "url",
              "username", "password", "root", "video_dir", "video_dir_path"):
        if data.get(k) not in (None, ""):
            m[k] = data[k]
    # 挂载可以不带凭据：使用设置页已登录的全局账号（test/tree 时由 _fill 回落）
    _st = C.load().get("storage") or {}
    if t == "115" and not m.get("cookies") and not (_st.get("115") or {}).get("cookies"):
        return {"ok": False, "error": "115 未登录：请先扫码/粘贴 cookies，或在设置页登录 115"}
    if t == "quark" and not m.get("access_token") and not m.get("cookies"):
        q_global = _st.get("quark") or {}
        if not q_global.get("access_token") and not q_global.get("cookies"):
            return {"ok": False, "error": "夸克未登录：请先扫码登录（网页 Cookie）"}
    if t == "115":
        m = _fill(m)
    if t == "quark":
        _qc = quark_offline.client_from_account(_fill(m))
        if _qc.get("app"):
            m["client"] = _qc
    ms = cfg.get("mounts") or []
    ms.append(m)
    return {"ok": True, "mount": m, "mounts": ms}


def visible(cfg):
    return [lazy_drive.MOUNT] + [masked(m) for m in cfg.get("mounts") or []]


def remove(cfg, mid):
    ms = [x for x in (cfg.get("mounts") or []) if x.get("id") != mid]
    return {"ok": True, "mounts": ms}


def find(cfg, mid):
    for m in cfg.get("mounts") or []:
        if m.get("id") == mid:
            return m
    return None
