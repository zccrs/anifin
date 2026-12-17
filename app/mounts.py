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
        if _empty(m.get("access_token")):
            m["access_token"] = q.get("access_token") or ""
        if _empty(m.get("device_id")):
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


# ---------------- 镜像（挂载目录 → 本地媒体库 strm） ----------------
VIDEO_EXT = (".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")


def list_all(m, path=None):
    """列目录（目录 + 文件），供镜像遍历"""
    t = m.get("type")
    p = path if path not in (None, "") else (m.get("root") or ("/" if t == "webdav" else "0"))
    out = []
    if t == "115":
        items = v115.list_dir(m.get("cookies", ""), str(p))
        for x in items:
            if x.get("cid") and not x.get("fid"):
                out.append({"name": x.get("n"), "id": str(x.get("cid")), "dir": True})
            elif x.get("fid"):
                out.append({"name": x.get("n"), "id": str(x.get("fid")), "dir": False,
                            "size": x.get("s")})
        return out
    if t == "quark":
        r = vquark.list_dir(m.get("access_token", ""), m.get("device_id", ""), str(p),
                            page_size=200)
        for f in r.get("files", []):
            out.append({"name": f.get("filename"), "id": str(f.get("fid")),
                        "dir": f.get("isdir") == 1, "size": f.get("size")})
        return out
    if t == "webdav":
        for x in webdav.list_dir(m.get("url", ""), m.get("username", ""),
                                 m.get("password", ""), p or "/"):
            out.append({"name": x["name"], "id": x["path"], "dir": x.get("dir")})
        return out
    return out


def stream_url(base, m, fid, name):
    """生成指向本服务代理的取流地址（webdav 直连）"""
    import urllib.parse
    base = (base or "").rstrip("/")
    if m.get("type") == "115":
        return f"{base}/v/115/{fid}/{urllib.parse.quote(name)}"
    if m.get("type") == "quark":
        return f"{base}/v/quark/{fid}/{urllib.parse.quote(name)}"
    if m.get("type") == "webdav":
        url = (m.get("url") or "").rstrip("/")
        p = fid if str(fid).startswith("/") else "/" + str(fid)
        return url + p
    return ""


def mirror(mount, start_path, meta_root, library, public_base, log=print, limit=20000, label=None):
    """把挂载某目录下的视频写成 strm，落盘结构适配媒体库：
       <meta_dir>/<library>/_镜像_/<作品>/Season NN/<名字>.strm
    """
    import os, re
    from collections import defaultdict
    meta_lib = os.path.join(meta_root, library, "_镜像_")
    stats = {"dirs": 0, "strm": 0, "skipped": 0, "works": 0}
    buckets = defaultdict(list)          # (work, season) -> [(name, fid, url)]

    def norm(s):
        return re.sub(r'[\\/:*?"<>|]', "_", (s or "").strip()) or "未命名"

    def season_of(rel_parts):
        for p in rel_parts:
            m = re.search(r"(?i)season\s*(\d+)", p) or re.search(r"S(\d{2})", p)
            if m:
                return int(m.group(1))
            m = re.search(r"第\s*(\d+)\s*季", p)
            if m:
                return int(m.group(1))
        return 1

    def walk(path, rel_parts, seen):
        if seen[0] > limit:
            return
        try:
            items = list_all(mount, path)
        except Exception as e:                      # noqa: BLE001
            log(f"列目录失败 {str(path)[:20]}: {str(e)[:60]}")
            return
        files_here = []
        subdirs = []
        for it in items:
            seen[0] += 1
            nm = it.get("name") or ""
            if not nm:
                continue
            if it.get("dir"):
                stats["dirs"] += 1
                subdirs.append(it)
            elif nm.lower().endswith(VIDEO_EXT):
                files_here.append(it)
            else:
                stats["skipped"] += 1
        if files_here:
            # 作品 = 当前目录名（无则用挂载名）
            work = norm(rel_parts[-1] if rel_parts else (label or mount.get("name") or "镜像作品"))
            season = season_of(rel_parts[:-1])
            for it in files_here:
                u = stream_url(public_base, mount, it["id"], it.get("name"))
                if not u:
                    stats["skipped"] += 1
                    continue
                buckets[(work, season)].append((it.get("name"), u))
        for it in subdirs:
            walk(it["id"], rel_parts + [norm(it.get("name"))], seen)

    walk(start_path, [], [0])

    for (work, season), files in buckets.items():
        sdir = os.path.join(meta_lib, work, f"Season {int(season):02d}")
        try:
            os.makedirs(sdir, exist_ok=True)
        except Exception as e:                      # noqa: BLE001
            log(f"建目录失败 {work}: {str(e)[:60]}")
            continue
        stats["works"] += 1
        for name, u in files:
            dst = os.path.join(sdir, norm(os.path.splitext(name)[0]) + ".strm")
            try:
                if os.path.exists(dst) and open(dst, encoding="utf-8").read().strip() == u:
                    stats["skipped"] += 1
                    continue
                open(dst, "w", encoding="utf-8").write(u)
                stats["strm"] += 1
            except Exception:
                stats["skipped"] += 1
    return stats
