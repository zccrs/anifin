"""极简 WebDAV 客户端：PROPFIND 列目录"""
import base64, urllib.parse, urllib.request
import xml.etree.ElementTree as ET


def _auth_hdr(user, password):
    if not user:
        return {}
    tok = base64.b64encode(f"{user}:{password or ''}".encode()).decode()
    return {"Authorization": "Basic " + tok}


def _propfind(url, user, password, depth="1", timeout=25):
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop><d:displayname/><d:resourcetype/>'
            '<d:getcontentlength/><d:getlastmodified/></d:prop></d:propfind>')
    hdr = {"Depth": depth, "Content-Type": "application/xml; charset=utf-8"}
    hdr.update(_auth_hdr(user, password))
    rq = urllib.request.Request(url, data=body.encode(), headers=hdr, method="PROPFIND")
    return urllib.request.urlopen(rq, timeout=timeout).read()


def list_dir(url, user, password, path="/"):
    base = url.rstrip("/")
    p = "/" + (path or "/").lstrip("/")
    target = base + urllib.parse.quote(p, safe="/")
    raw = _propfind(target, user, password)
    root = ET.fromstring(raw)
    ns = {"d": "DAV:"}
    out = []
    for resp in root.findall("d:response", ns):
        href = (resp.findtext("d:href", default="", namespaces=ns) or "").strip()
        if not href:
            continue
        name = urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1])
        is_dir = resp.find("d:propstat/d:prop/d:resourcetype/d:collection", ns) is not None
        if not is_dir and not name:
            continue
        if name in ("", "."):
            continue
        out.append({"name": name, "path": urllib.parse.unquote(href), "dir": is_dir})
    # 去掉自身
    me = urllib.parse.unquote(urllib.parse.urlparse(target).path).rstrip("/")
    return [x for x in out if x["path"].rstrip("/") != me]


def check(url, user, password):
    try:
        list_dir(url, user, password, "/")
        return {"ok": True}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
