"""115 网盘：扫码登录 + 目录浏览 + 直链解析（供代理取流）"""
import base64, io, json, time, urllib.parse, urllib.request

APPS = ["web", "android", "ios", "windows", "mac", "tv", "wechatmini", "alipaymini", "qandroid"]
QR_TOKEN = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"
QR_STATUS = "https://qrcodeapi.115.com/get/status/?uid={uid}&time={time}&sign={sign}"
QR_IMAGE = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode?uid={uid}"
QR_LOGIN = "https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/?app={app}&account={uid}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 115Browser/27.0.0.1")


def _get(url, retries=3, timeout=30):
    last = None
    for i in range(retries):
        try:
            rq = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://115.com/"})
            return urllib.request.urlopen(rq, timeout=timeout).read()
        except Exception as e:                      # noqa: BLE001
            last = e
            time.sleep(1 + i)
    raise last


def qr_start(app="web"):
    """申请二维码，返回 uid/time/sign 与 PNG(base64)。app 为设备端：web/android/ios/tv/..."""
    app = app if app in APPS else "web"
    d = json.loads(_get(QR_TOKEN.format(app=app)).decode())
    data = d.get("data") or {}
    uid, ts, sign = str(data.get("uid")), str(data.get("time")), str(data.get("sign"))
    png = _get(QR_IMAGE.format(app=app, uid=uid), timeout=45)
    return {"uid": uid, "time": ts, "sign": sign, "app": app,
            "qr_png": "data:image/png;base64," + base64.b64encode(png).decode()}


def qr_poll(uid, ts, sign, app="web"):
    """返回 {state:0待扫/1已扫待确认/2成功, cookies?}"""
    app = app if app in APPS else "web"
    d = json.loads(_get(QR_STATUS.format(uid=uid, time=ts, sign=sign)).decode())
    code = d.get("code", 0)
    data = d.get("data") or {}
    if code in (40199002,):
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if not data:
        return {"state": 0}
    status = data.get("status")
    if status == 2:
        cookie = data.get("cookie") or {}
        if not cookie:
            # App 端 login/qrcode 接口取 cookie
            try:
                r2 = json.loads(_get(QR_LOGIN.format(app=app, uid=uid)).decode())
                cookie = ((r2.get("data") or {}).get("cookie")) or {}
            except Exception:                   # noqa: BLE001
                cookie = {}
        pairs = [f"{k}={cookie[k]}" for k in ("UID", "CID", "SEID", "KID") if cookie.get(k)]
        if not pairs:
            return {"state": 0, "msg": "已确认但没拿到 cookie，请重试"}
        return {"state": 2, "cookies": "; ".join(pairs)}
    if status == 1:
        return {"state": 1}
    return {"state": 0}


def client(cookies: str):
    from p115client import P115Client
    return P115Client(cookies)


DL_UA = "curl/8.5.0"   # ⚠️ 直链带 f=1：取流 UA 必须与请求直链时一致


def download_url(cookies: str, fid: str, ua: str = DL_UA) -> str:
    """解析文件直链（把 UA 一并签进去，取流时必须用同一 UA）"""
    c = client(cookies)
    u = c.download_url(fid, app="android", user_agent=ua)
    return u if isinstance(u, str) else (u.get("url") or "")


def list_dir(cookies: str, cid: str = "0"):
    c = client(cookies)
    out, off = [], 0
    while True:
        r = c.fs_files({"cid": str(cid), "limit": 1150, "offset": off, "show_dir": 1})
        data = r.get("data") or []
        out += data
        if len(data) < 1150:
            break
        off += 1150
    return out


def account(cookies: str):
    try:
        c = client(cookies)
        r = c.user_info() or {}
        return {"ok": True, "name": r.get("data", {}).get("name") or r.get("name") or "已登录"}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
