"""115 网盘：扫码登录 + 目录浏览 + 直链解析（供代理取流）"""
import timing
import re
from functools import lru_cache
import base64, io, json, time, urllib.parse, urllib.request

# 115 已下架电脑端（windows/mac/linux 会提示「电脑端已下架」）
APPS = ["web", "android", "ios", "tv", "wechatmini", "alipaymini", "qandroid"]
QR_TOKEN = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"
QR_STATUS = "https://qrcodeapi.115.com/get/status/?uid={uid}&time={time}&sign={sign}"
QR_IMAGE = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode?uid={uid}"
QR_LOGIN = "https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 115Browser/27.0.0.1")


def _get(url, retries=3, timeout=None):
    last = None
    for i in range(retries):
        try:
            rq = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://115.com/"})
            return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()
        except Exception as e:                      # noqa: BLE001
            last = e
            time.sleep(1 + i)
    raise last


def _post_form(url, data, timeout=None):
    body = urllib.parse.urlencode(data).encode()
    rq = urllib.request.Request(url, data=body, headers={
        "User-Agent": UA, "Referer": "https://115.com/",
        "Content-Type": "application/x-www-form-urlencoded"})
    return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()


def qr_start(app="web"):
    """申请二维码，返回 uid/time/sign 与 PNG(base64)。app 为设备端：web/android/ios/tv/..."""
    if app not in APPS:
        raise ValueError("不支持的 115 登录客户端")
    # QR token/identity must use the selected client app; using web here makes
    # every QR code show 「115 浏览器 Windows 版」 regardless of the chosen device.
    d = json.loads(_get(QR_TOKEN.format(app=app)).decode())
    data = d.get("data") or {}
    if not all(data.get(k) for k in ("uid", "time", "sign")):
        raise ValueError("115 未返回有效二维码信息")
    uid, ts, sign = str(data.get("uid")), str(data.get("time")), str(data.get("sign"))
    png = _get(QR_IMAGE.format(app=app, uid=uid), timeout=timing.seconds("cloud_seconds"))
    return {"uid": uid, "time": ts, "sign": sign, "app": app,
            "qr_png": "data:image/png;base64," + base64.b64encode(png).decode()}


def qr_poll(uid, ts, sign, app="web"):
    """返回 {state:0待扫/1已扫待确认/2成功, cookies?}"""
    if app not in APPS:
        raise ValueError("不支持的 115 登录客户端")
    # 115 的 /get/status/ 是长轮询（服务端 hold ~30s），超时必须给足
    d = json.loads(_get(QR_STATUS.format(uid=uid, time=ts, sign=sign), retries=2, timeout=timing.seconds("qr_poll_seconds")).decode())
    code = d.get("code", 0)
    data = d.get("data") or {}
    if code in (40199002,):
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if not data:
        return {"state": 0}
    status = data.get("status")
    if status == 2:
        # The status response may contain a web cookie. Always exchange
        # the confirmed UID using the selected device to bind the right type.
        try:
            raw2 = _post_form(QR_LOGIN.format(app=app), {"app": app, "account": uid})
            r2 = json.loads(raw2.decode())
            cookie = ((r2.get("data") or {}).get("cookie")) or {}
        except Exception as e:                  # noqa: BLE001
            return {"state": 0, "msg": f"换取所选客户端登录状态失败: {str(e)[:80]}"}
        pairs = [f"{k}={cookie[k]}" for k in ("UID", "CID", "SEID", "KID") if cookie.get(k)]
        if not pairs:
            return {"state": 0, "msg": "已确认但没拿到 cookie，请重试"}
        return {"state": 2, "cookies": "; ".join(pairs)}
    if status == 1:
        return {"state": 1}
    return {"state": 0}


def account_id(cookies):
    match = re.search(r"(?:^|;\s*)UID=(\d+)", cookies)
    return match[1] if match else cookies


@lru_cache(maxsize=1)
def _client_class():
    from p115client import P115Client

    class Timed115Client(P115Client):
        def request(self, *args, **kwargs):
            if "timeout" not in kwargs:
                kwargs["timeout"] = timing.seconds("cloud_seconds")
            return super().request(*args, **kwargs)

    return Timed115Client


def client(cookies: str):
    return _client_class()(cookies)


DL_UA = "curl/8.5.0"   # ⚠️ 直链带 f=1：取流 UA 必须与请求直链时一致


def download_link(cookies: str, fid: str, ua: str = DL_UA):
    """Keep the per-link headers supplied by 115 together with the URL."""
    c = client(cookies)
    for app in ("web", "open", "android"):
        try:
            link = (c.download_url_open(fid, user_agent=ua) if app == "open"
                    else c.download_url(fid, app=app, user_agent=ua))
            url = str(link) if isinstance(link, str) else link.get("url")
            if url:
                headers = link["headers"] if type(link) is not str else {}
                return url, {k.lower(): v for k, v in headers.items()
                             if k.lower() in ("cookie", "user-agent", "referer")}
        except Exception:
            continue
    raise RuntimeError("115 无法解析下载链接，请检查文件和登录状态")


def download_url(cookies: str, fid: str, ua: str = DL_UA) -> str:
    return download_link(cookies, fid, ua)[0]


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
