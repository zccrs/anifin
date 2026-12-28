"""夸克网盘（QuarkTV 接口，流程参考 OpenList drivers/quark_uc_tv）
- 扫码登录：/oauth/authorize(qrcode=1) → qr_data + query_token
            → 轮询 /oauth/code 拿 code → POST codeApi/token 换 access_token/refresh_token
- 列目录  ：GET /file?method=list&parent_fid=...
- 直链    ：GET /file?method=download&fid=...

TV 端登录态只有 access_token/refresh_token，没有网页 Cookie；quark_offline.py 的
离线下载 API 只接受网页扫码 Cookie，两者不能混用。
"""
import timing
import cloud_gate
import base64, hashlib, io, json, time, urllib.error, urllib.parse, urllib.request, uuid

API = "https://open-api-drive.quark.cn"
CODE_API = "http://api.extscreen.com/quarkdrive"
CLIENT_ID = "d3194e61504e493eb6222857bccfed94"
SIGN_KEY = "kw2dvtd7p4t3pjl2d9ed9yc8yej8kw2d"
APP_VER = "1.8.2.2"
CHANNEL = "GENERAL"
UA = ("Mozilla/5.0 (Linux; U; Android 13; zh-cn; M2004J7AC Build/UKQ1.231108.001) "
      "AppleWebKit/533.1 (KHTML, like Gecko) Mobile Safari/533.1")
COMMON_Q = {
    "device_brand": "Xiaomi", "platform": "tv", "device_name": "M2004J7AC",
    "device_model": "M2004J7AC", "build_device": "M2004J7AC",
    "build_product": "M2004J7AC", "device_gpu": "Adreno (TM) 550",
    "activity_rect": "{}", "channel": CHANNEL, "app_ver": APP_VER,
}


def new_device_id():
    return hashlib.md5(str(int(time.time() * 1000)).encode()).hexdigest()


def _sign(method, path, device_id):
    tm = str(int(time.time() * 1000))
    token = hashlib.sha256(f"{method}&{path}&{tm}&{SIGN_KEY}".encode()).hexdigest()
    req_id = hashlib.md5((device_id + tm).encode()).hexdigest()
    return tm, token, req_id


def _account_key(token="", device_id=""):
    return cloud_gate.account_key("quark", token or device_id or "login")


def _req(path, method="GET", params=None, body=None, token="", device_id=""):
    """Every TV/open API call is gated and list/download responses are cached."""
    params = dict(params or {})
    kind = "write" if method.upper() not in ("GET", "HEAD") else "read"
    cache_key = None
    ttl = None
    if path == "/file" and method.upper() == "GET":
        if params.get("method") == "list":
            cache_key = ("vquark_list", str(params.get("parent_fid") or "0"),
                         str(params.get("page_index") or "0"),
                         str(params.get("page_size") or "100"))
            ttl = cloud_gate.list_cache_ttl()
        elif params.get("method") == "download":
            cache_key = ("vquark_req_download", str(params.get("fid") or ""))
            ttl = cloud_gate.link_cache_ttl()

    def _do():
        q = dict(COMMON_Q)
        q["device_id"] = device_id
        tm, sig, req_id = _sign(method, path, device_id)
        q["req_id"] = req_id
        if token:
            q["access_token"] = token
        q.update(params)
        url = API + path + "?" + urllib.parse.urlencode(q)
        data = json.dumps(body).encode() if body is not None else None
        hdr = {"Accept": "application/json, text/plain, */*", "User-Agent": UA,
               "x-pan-tm": tm, "x-pan-token": sig, "x-pan-client-id": CLIENT_ID}
        if data:
            hdr["Content-Type"] = "application/json"
        rq = urllib.request.Request(url, data=data, headers=hdr, method=method)
        try:
            raw = urllib.request.urlopen(rq, timeout=timing.seconds("cloud_seconds")).read()
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read()[:240].decode("utf-8", "replace")
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code}: {err_body}".strip()) from e
        d = json.loads(raw or b"{}")
        if d.get("status", 200) >= 400 or d.get("errno", 0) not in (0, None):
            raise RuntimeError(f"{d.get('error_info') or d.get('message') or d}")
        return d

    return cloud_gate.call(
        "quark", _account_key(token, device_id), _do, kind=kind,
        cache_key=cache_key, ttl=ttl,
        retries=1 if kind == "read" else 0)


# ---------- 登录（TV 端：只产生 access_token/refresh_token，不是网页 Cookie） ----------
def qr_start(device_id):
    d = _req("/oauth/authorize", params={"auth_type": "code", "client_id": CLIENT_ID,
                                          "scope": "netdisk", "qrcode": "1",
                                          "qr_width": "460", "qr_height": "460"},
             device_id=device_id)
    return {"qr_data": d.get("qr_data") or "", "query_token": d.get("query_token") or ""}


def qr_png(qr_data: str) -> str:
    """qr_data 通常已是 base64 PNG；否则用 segno 渲染"""
    if not qr_data:
        return ""
    if qr_data.startswith("iVBORw0KGgo"):
        return "data:image/png;base64," + qr_data
    try:
        import segno
    except ImportError:
        return ""
    buf = io.BytesIO()
    segno.make(qr_data, error="m").save(buf, kind="png", scale=6, border=2)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def qr_poll(query_token, device_id):
    """返回 {state: 0待扫 / 2成功(token) / -1过期}"""
    q = dict(COMMON_Q)
    q["device_id"] = device_id
    tm, sig, req_id = _sign("GET", "/oauth/code", device_id)
    q.update({"req_id": req_id, "client_id": CLIENT_ID, "scope": "netdisk",
              "query_token": query_token})
    url = API + "/oauth/code?" + urllib.parse.urlencode(q)
    rq = urllib.request.Request(url, headers={
        "Accept": "application/json, text/plain, */*", "User-Agent": UA,
        "x-pan-tm": tm, "x-pan-token": sig, "x-pan-client-id": CLIENT_ID})
    try:
        raw = cloud_gate.call(
            "quark", _account_key("", device_id),
            lambda: urllib.request.urlopen(rq, timeout=timing.seconds("cloud_seconds")).read(),
            kind="read", retries=0)
        d = json.loads(raw or b"{}")
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read() or b"{}")
        except Exception:                       # noqa: BLE001
            d = {"errno": 0, "error_info": f"HTTP {e.code}"}
    errno = d.get("errno") or 0
    info = (d.get("error_info") or d.get("message") or "").lower()
    if errno in (11003, 11001, 11002) or "未确认" in info or "未扫描" in info:
        return {"state": 0}
    if "过期" in info or "expired" in info:
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    code = d.get("code") or ""
    if not code:
        return {"state": 0, "msg": (d.get("error_info") or "")[:120]}
    # code → token
    tm, sig, req_id = _sign("POST", "/token", device_id)
    body = {"req_id": req_id, **COMMON_Q, "device_id": device_id, "code": code}
    rq = urllib.request.Request(CODE_API + "/token", data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json", "User-Agent": UA},
                               method="POST")
    raw = cloud_gate.call(
        "quark", _account_key("", device_id),
        lambda: urllib.request.urlopen(rq, timeout=timing.seconds("cloud_seconds")).read(),
        kind="write", retries=0)
    t = json.loads(raw or b"{}")
    if t.get("code") != 200:
        return {"state": 0, "msg": (t.get("message") or "换 token 失败")[:120]}
    dd = t.get("data") or {}
    if not dd.get("access_token"):
        return {"state": 0, "msg": "access_token 为空"}
    return {"state": 2, "access_token": dd.get("access_token", ""),
            "refresh_token": dd.get("refresh_token", "")}


def refresh_token(rt, device_id):
    body = {"req_id": _sign("POST", "/token", device_id)[2], **COMMON_Q,
            "device_id": device_id, "refresh_token": rt}
    rq = urllib.request.Request(CODE_API + "/token", data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json", "User-Agent": UA},
                               method="POST")
    raw = cloud_gate.call(
        "quark", _account_key(rt, device_id),
        lambda: urllib.request.urlopen(rq, timeout=timing.seconds("cloud_seconds")).read(),
        kind="write", retries=0)
    t = json.loads(raw or b"{}")
    if t.get("code") != 200:
        raise RuntimeError(t.get("message") or "刷新 token 失败")
    dd = t.get("data") or {}
    return dd.get("access_token", ""), dd.get("refresh_token", rt)


# ---------- 文件 ----------
def list_dir(token, device_id, parent_fid="0", page=1, page_size=100):
    d = _req("/file", params={"method": "list", "parent_fid": parent_fid, "order_by": "3",
                              "desc": "1", "category": "", "source": "", "ex_source": "",
                              "list_all": "0", "page_size": str(page_size),
                              "page_index": str(page - 1)},
             token=token, device_id=device_id)
    data = d.get("data") or {}
    files = data.get("files") or []
    return {"files": files, "total": data.get("total_count", len(files))}


def download_url(token, device_id, fid):
    d = _req("/file", params={"method": "download", "group_by": "source", "fid": fid,
                              "resolution": "low,normal,high,super,2k,4k",
                              "support": "dolby_vision"},
             token=token, device_id=device_id)
    return (d.get("data") or {}).get("download_url") or ""


# ================= 官方开放接口（Agent/third_party_agent）=================
# 与官方 CLI 相同的签名方式：x-pan-token = sha256("METHOD&path&timestampMillis&signKey")
# access_token 过期（errno 10001/11001）时用 refresh_token 自动轮换并回写配置。
OFF_API = "https://open-api-drive.quark.cn"
OFF_CLIENT_ID = "third_party_agent"
OFF_SIGN_KEY = "cf134812e2de4032bd1cb7c3727e84b3"


class TokenExpired(Exception):
    pass


def _off_call(path, body=None, token=None, method="POST"):
    cache_key = None
    ttl = None
    if str(path or "").endswith("/file/list"):
        b = body or {}
        cache_key = ("vquark_open_list", str(b.get("parent_fid") or "0"),
                     str(b.get("size") or "100"))
        ttl = cloud_gate.list_cache_ttl()
    elif str(path or "").endswith("/get_download_url"):
        cache_key = ("vquark_open_download", str((body or {}).get("fid") or ""))
        ttl = cloud_gate.link_cache_ttl()
    kind = "write" if path and "token" in str(path).lower() else "read"

    def _do():
        rid = str(uuid.uuid4())
        tm = str(int(time.time() * 1000))
        sig = hashlib.sha256(f"{method}&{path}&{tm}&{OFF_SIGN_KEY}".encode()).hexdigest()
        hdr = {"x-pan-client-id": OFF_CLIENT_ID, "x-pan-tm": tm, "x-pan-token": sig,
               "Accept": "application/json", "Content-Type": "application/json"}
        if token:
            hdr["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        rq = urllib.request.Request(OFF_API + path + "?req_id=" + rid, data=data,
                                    headers=hdr, method=method)
        try:
            raw = urllib.request.urlopen(rq, timeout=timing.seconds("cloud_seconds")).read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.code in (405, 429):
                raise RuntimeError(f"HTTP {e.code}: " + raw[:160].decode("utf-8", "replace")) from e
        d = json.loads(raw or b"{}")
        errno = d.get("errno") or 0
        info = str(d.get("error_info") or "")
        if errno in (10001, 11001) or "access token" in info.lower() or "token无效" in info:
            raise TokenExpired(info or str(errno))
        if d.get("status") not in (0, None):
            raise RuntimeError(info or str(d.get("errno")))
        return d

    acct = _account_key(token or "", str((body or {}).get("device_id") or ""))
    return cloud_gate.call(
        "quark", acct, _do, kind=kind, cache_key=cache_key, ttl=ttl,
        retries=1 if kind == "read" else 0)


def _qcfg():
    try:
        import config as C
        return (C.load().get("storage") or {}).get("quark") or {}
    except Exception:                                   # noqa: BLE001
        return {}


def _save_tokens(at, rt):
    try:
        import config as C
        C.patch({"storage": {"quark": {"access_token": at, "refresh_token": rt}}})
    except Exception:                                   # noqa: BLE001
        pass


def rotate(refresh, device_id=""):
    d = _off_call("/agent/v1/oauth/access_token/rotate",
                  {"refresh_token": refresh, "device_id": device_id}, token=None)
    dd = d.get("data") or {}
    if not dd.get("access_token"):
        raise RuntimeError("刷新 access_token 失败")
    nt, nr = dd["access_token"], dd.get("refresh_token") or refresh
    _save_tokens(nt, nr)
    return nt, nr


def _call(fn, token, device_id=""):
    try:
        return fn(token)
    except TokenExpired:
        q = _qcfg()
        rt = q.get("refresh_token") or ""
        if not rt:
            raise
        nt, _ = rotate(rt, device_id or q.get("device_id") or "")
        return fn(nt)


def _tv_refresh(device_id=""):
    """TV 登录态的 refresh_token 走 codescreen 的 /token（不是开放平台 rotate）。"""
    q = _qcfg()
    rt = q.get("refresh_token") or ""
    if not rt:
        raise RuntimeError("没有 refresh_token，请重新扫码登录夸克")
    nt, nr = refresh_token(rt, device_id or q.get("device_id") or "")
    if not nt:
        raise RuntimeError("刷新夸克 token 失败")
    _save_tokens(nt, nr)
    return nt


def _tv_call(fn, token, device_id=""):
    """调用 TV 接口；token 失效时用 TV 方式刷新 refresh_token 后重试一次。"""
    try:
        return fn(token)
    except Exception as e1:                         # noqa: BLE001
        s = str(e1)
        low = s.lower()
        token_like = any(k in low for k in ("token", "access_token", "400", "401", "403",
                                            "10001", "11001", "unauthor", "login"))
        if not token_like:
            raise
        try:
            nt = _tv_refresh(device_id)
            return fn(nt)
        except Exception as e2:                     # noqa: BLE001
            raise RuntimeError(s if e2 is e1 else f"{s}; 刷新: {e2}") from e2


def _tv_list_dir_raw(token, device_id, parent_fid="0", page=1, page_size=100):
    page_size = min(100, max(1, int(page_size)))
    page = max(1, int(page))
    d = _req("/file", params={"method": "list", "parent_fid": parent_fid, "order_by": "3",
                              "desc": "1", "category": "", "source": "", "ex_source": "",
                              "list_all": "0", "page_size": str(page_size),
                              "page_index": str(page - 1)},
             token=token, device_id=device_id)
    data = d.get("data") or {}
    files = [{"filename": f.get("filename") or f.get("file_name"), "fid": f.get("fid"),
              "isdir": 1 if str(f.get("file_type")) == "0" else 0,
              "size": f.get("size") or 0} for f in (data.get("files") or [])]
    return {"files": files, "total": data.get("total_count", len(files))}


def _tv_download_url_raw(token, device_id, fid):
    d = _req("/file", params={"method": "download", "group_by": "source", "fid": fid,
                              "resolution": "low,normal,high,super,2k,4k",
                              "support": "dolby_vision"},
             token=token, device_id=device_id)
    return (d.get("data") or {}).get("download_url") or ""


def _tv_list_dir(token, device_id, parent_fid="0", page=1, page_size=100):
    return _tv_call(lambda tk: _tv_list_dir_raw(tk, device_id, parent_fid, page, page_size),
                    token, device_id)


def _tv_download_url(token, device_id, fid):
    return _tv_call(lambda tk: _tv_download_url_raw(tk, device_id, fid), token, device_id)


def download_url_cached(token, device_id, fid):
    """TV direct-link resolve with shared short cache (used by mount targets too)."""
    def _do():
        return _tv_download_url_raw(token, device_id, fid)
    return cloud_gate.call(
        "quark", _account_key(token, device_id), _do, kind="read",
        cache_key=("vquark_download_cached", str(fid)),
        ttl=cloud_gate.link_cache_ttl(), retries=1)


def list_dir(token, device_id="", parent_fid="0", page=1, page_size=100):   # noqa: F811
    page_size = min(100, max(1, int(page_size)))
    page = max(1, int(page))
    pf = str(parent_fid or "0")
    body = {"parent_fid": pf, "size": int(min(max(page_size, 1), 100))}

    def _do():
        # 应用二维码登录拿到的是 TV 端 token，优先走 TV 接口 & TV refresh；官方开放接口仅作兜底
        try:
            return _tv_call(lambda tk: _tv_list_dir_raw(tk, device_id, pf, page, page_size),
                            token, device_id)
        except Exception as e1:
            try:
                d = _call(lambda tk: _off_call("/open/v1/file/list", body, token=tk), token, device_id)
                fl = (d.get("data") or {}).get("file_list") or []
                files = [{"filename": f.get("filename"), "fid": f.get("fid"),
                          "isdir": 1 if str(f.get("file_type")) == "0" else 0,
                          "size": f.get("size") or 0} for f in fl]
                return {"files": files, "total": len(files)}
            except Exception as e2:
                raise RuntimeError(f"tv: {e1}; open: {e2}") from e2
    return cloud_gate.call(
        "quark", _account_key(token, device_id), _do, kind="read",
        cache_key=("vquark_list_dir", pf, page, page_size),
        ttl=cloud_gate.list_cache_ttl(), retries=1)


def download_url(token, device_id, fid):            # noqa: F811
    def _do():
        try:
            return download_url_cached(token, device_id, fid)
        except Exception as e1:
            def _go(tk):
                d = _off_call("/open/v1/file/get_download_url", {"fid": fid}, token=tk)
                return (d.get("data") or {}).get("download_url") or ""
            try:
                return _call(_go, token, device_id)
            except Exception as e2:
                raise RuntimeError(f"tv: {e1}; open: {e2}") from e2
    return cloud_gate.call(
        "quark", _account_key(token, device_id), _do, kind="read",
        cache_key=("vquark_download_url", str(fid)),
        ttl=cloud_gate.link_cache_ttl(), retries=1)
