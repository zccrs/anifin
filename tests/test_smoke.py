#!/usr/bin/env python3
"""Anifin 容器功能冒烟测试（仅依赖标准库）。

运行前提：容器已启动并暴露 BASE_URL（默认 http://127.0.0.1:8787），
宿主机挂载的 /data 目录传给 TEST_DATA_DIR 以便检查元数据布局/文件。
"""
import base64
import gzip
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8787").rstrip("/")
DATA = os.environ.get("TEST_DATA_DIR", "/tmp/anifin-test-data")
WEBDAV_PORT = int(os.environ.get("TEST_WEBDAV_PORT", "18999"))
TIMEOUT = int(os.environ.get("TEST_HTTP_TIMEOUT", "60"))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("PASS:", msg, flush=True)


def raw_http(path, method="GET", body=None, headers=None, timeout=TIMEOUT):
    hdr = dict(headers or {})
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode()
            hdr.setdefault("Content-Type", "application/json")
        else:
            data = body
    rq = urllib.request.Request(BASE + path, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(rq, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def api(path, method="GET", body=None, timeout=TIMEOUT):
    code, _h, raw = raw_http(path, method, body, timeout=timeout)
    try:
        d = json.loads(raw or b"{}")
    except Exception:
        raise AssertionError(f"{method} {path} 非 JSON 响应 HTTP {code}: {raw[:200]!r}")
    if code != 200:
        raise AssertionError(f"{method} {path} HTTP {code}: {d}")
    return d


def rpc(name, args=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args or {}}}
    code, _h, raw = raw_http("/mcp", "POST", body)
    d = json.loads(raw or b"{}")
    check(code == 200 and "result" in d, f"MCP {name} 返回 JSON-RPC result")
    txt = (d["result"].get("content") or [{}])[0].get("text") or "{}"
    out = json.loads(txt)
    check(isinstance(out, dict), f"MCP {name} 内容为 JSON 对象")
    return out


def wait_library(timeout=240):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        d = api("/api/library")
        last = d
        if not d.get("scanning"):
            return d
        time.sleep(2)
    raise AssertionError(f"媒体库扫描超时: {last and {'n': len(last.get('works') or []), 'scanning': last.get('scanning')}}")


def wait_meta_job(job_id=None, timeout=360):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        d = api("/api/meta/job")
        j = d.get("current")
        last = j
        if j and (job_id is None or j.get("id") == job_id):
            if not j.get("running"):
                return j
        elif job_id is not None and j and j.get("id") != job_id and not j.get("running"):
            # 新任务尚未登记完成（极短窗口）
            pass
        time.sleep(1.5)
    raise AssertionError(f"元数据任务超时: {last}")


# ---------------- fake WebDAV ----------------
WEBDAV_USER = "tester"
WEBDAV_PASS = "secret"


class DavHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _auth_ok(self):
        h = self.headers.get("Authorization") or ""
        expect = "Basic " + base64.b64encode(f"{WEBDAV_USER}:{WEBDAV_PASS}".encode()).decode()
        return h == expect

    def _resp(self, path):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="dav"')
            self.end_headers()
            return
        p = urllib.parse.unquote(urllib.parse.urlparse(path).path)
        def response(href, is_dir):
            rtype = "<d:resourcetype><d:collection/></d:resourcetype>" if is_dir else "<d:resourcetype/>"
            return (f"<d:response><d:href>{href}</d:href><d:propstat>"
                    f"<d:prop>{rtype}<d:displayname>{urllib.parse.unquote(href.rstrip('/').rsplit('/', 1)[-1])}</d:displayname></d:prop>"
                    f"<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")
        items = []
        if p in ("", "/"):
            items += [response("/", True), response("/%E7%94%B5%E5%BD%B1/", True), response("/%E5%8A%A8%E6%BC%AB/", True)]
        elif p.rstrip("/") == "/电影":
            items += [response("/%E7%94%B5%E5%BD%B1/", True), response("/%E7%94%B5%E5%BD%B1/demo.mkv", False)]
        elif p.rstrip("/") == "/动漫":
            items += [response("/%E5%8A%A8%E6%BC%AB/", True)]
        else:
            items += [response(p, False)]
        xml = '<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:">' + "".join(items) + "</d:multistatus>"
        data = xml.encode()
        self.send_response(207)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_PROPFIND(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self._resp(self.path)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("DAV", "1")
        self.send_header("Allow", "OPTIONS, PROPFIND")
        self.end_headers()


def start_fake_webdav():
    srv = ThreadingHTTPServer(("0.0.0.0", WEBDAV_PORT), DavHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"fake WebDAV on :{WEBDAV_PORT}", flush=True)
    return srv



def test_video_layout_unit():
    """纯本地验证视频存储目录标准目录结构与命名（不依赖容器）。"""
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app")))
    import videolayout as VL
    tmp = tempfile.mkdtemp(prefix="anifin_vl_")
    try:
        cfg = {"video_dir": tmp}
        info = VL.ensure_video_layout(cfg)
        check(info.get("ok"), "视频布局初始化成功")
        for c in ("动漫", "电视剧", "电影"):
            check(os.path.isdir(os.path.join(tmp, c)), f"视频目录/{c} 已创建")
        anime = {"title": "七叶树王国的七名骑士", "library": "动漫", "year": "2026", "tmdb": "12345"}
        p = VL.target_path(cfg, anime, season=2, episode=3, ext=".mkv")
        rel = os.path.relpath(p, tmp).replace(os.sep, "/")
        check(rel == "动漫/七叶树王国的七名骑士 (2026) {tmdb-12345}/Season 02/七叶树王国的七名骑士 - S02E03.mkv",
              "动漫标准目录/文件名: " + rel)
        wd = VL.ensure_work_dir(cfg, anime, 2)
        check(bool(wd) and os.path.isdir(os.path.join(wd, "Season 02")), "下载完成可建作品/Season 目录")
        movie = {"title": "片:名?", "library": "电影", "year": "2025", "tmdb": "999"}
        pm = VL.target_path(cfg, movie, ext=".mp4")
        relm = os.path.relpath(pm, tmp).replace(os.sep, "/")
        check(relm == "电影/片_名_ (2025)/片_名_ (2025).mp4", "电影标准目录/文件名(不含 tmdb-ID): " + relm)
        tv = {"title": "想谈一场韩剧般的恋爱", "library": "电视剧", "year": "2023", "tmdb": "232433"}
        pt = VL.target_path(cfg, tv, season=1, episode=1)
        relt = os.path.relpath(pt, tmp).replace(os.sep, "/")
        check(relt == "电视剧/想谈一场韩剧般的恋爱 (2023) {tmdb-232433}/Season 01/想谈一场韩剧般的恋爱 - S01E01.mkv",
              "电视剧标准目录/文件名: " + relt)
        weird = VL.target_path(cfg, {"title": "x", "library": "动漫", "year": ""}, season=1, episode=1, ext=".exe")
        check(weird.endswith("/Season 01/x - S01E01.mkv"), "未知扩展名回退 .mkv")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def main():
    test_video_layout_unit()
    srv = start_fake_webdav()
    try:
        # 1) 基础接口与服务状态
        v = api("/api/version")
        check(v.get("ok") and v.get("v"), "GET /api/version 正常")
        st = api("/api/state")
        check(st.get("ok"), "GET /api/state 正常")
        cfg = st.get("config") or {}
        check(cfg.get("meta_dir") == "/data/user_meta", "默认用户元数据目录为 /data/user_meta")
        check(not cfg.get("video_dir"), "视频存储目录不应有默认值（未设置）")
        check("/" not in str(v) or isinstance(v.get("v"), str), "version 字段存在")

        # 2) 三目录布局与 metadata 初始内容
        check(os.path.isfile(os.path.join(DATA, "builtin_meta", "catalog.json.gz")),
              "启动后共享卷存在 builtin_meta/catalog.json.gz")
        cat = json.loads(gzip.open(os.path.join(DATA, "builtin_meta", "catalog.json.gz"), "rb").read())
        cat_works = cat.get("works") or []
        check(len(cat_works) >= 1700, f"catalog 含 {len(cat_works)} 部作品")
        for c in ("动漫", "电视剧", "电影"):
            check(os.path.isdir(os.path.join(DATA, "user_meta", c)), f"user_meta/{c} 已创建")
            check(os.path.isdir(os.path.join(DATA, "meta", c)), f"meta/{c} 已创建")
            check(not os.path.exists(os.path.join(DATA, "videos")), "未设置时不创建视频存储目录")
        # 视频存储目录配置：修改后立即建分类目录，禁止覆盖元数据目录，恢复默认
        vr = api("/api/config", "POST", {"video_dir": "/data/video_custom"})
        check(vr.get("ok"), "保存视频存储目录 /data/video_custom")
        for c in ("动漫", "电视剧", "电影"):
            check(os.path.isdir(os.path.join(DATA, "video_custom", c)), f"新视频目录/{c} 已创建")
        bad = api("/api/config", "POST", {"video_dir": "/data/builtin_meta"})
        check(bad.get("ok") is False, "视频目录不能设为 /data/builtin_meta")
        back = api("/api/config", "POST", {"video_dir": ""})
        check(back.get("ok"), "保存未设置视频存储目录成功")
        check(not (api("/api/state").get("config") or {}).get("video_dir"), "视频目录可恢复为未设置")
        md = os.path.join(DATA, "meta", "动漫")
        qs = [x for x in os.listdir(md) if x.startswith("202")]
        check(qs, "meta/动漫 有初始季度条目")
        links = [os.path.join(md, x) for x in qs if os.path.islink(os.path.join(md, x))]
        check(links, "meta/动漫 的初始季度为软链")
        one = links[0]
        check(os.path.isdir(one), f"软链季度可访问: {os.path.basename(one)}")
        check(os.path.realpath(one).startswith(os.path.realpath(os.path.join(DATA, "builtin_meta"))),
              "软链指向 builtin_meta")

        # 3) 季度列表
        q = api("/api/quarters")
        qnames = [x.get("name") for x in (q.get("quarters") or [])]
        check(q.get("ok") and len(qnames) >= 10, f"/api/quarters 返回 {len(qnames)} 个季度")
        check("2026年-秋季番" in qnames and "2022年-冬季番" in qnames, "季度列表包含内置季度")

        # 4) 媒体库扫描 + 作品详情/中文翻译/图片
        lib = wait_library()
        works = lib.get("works") or []
        check(len(works) == len(cat_works), f"合并媒体库数量 {len(works)} == catalog {len(cat_works)}")
        wmap = {w["id"]: w for w in works}
        wid = "b5ebbf1f3f10"
        check(wid in wmap, "媒体库包含《七叶树王国的七名骑士》")
        check(wmap[wid].get("local") is True, "七叶树本地元数据标记 local")
        w = api("/api/work?id=" + wid).get("work") or {}
        check("七叶树王国" in (w.get("plot") or "") and "At the heart" not in (w.get("plot") or ""),
              "七叶树作品简介为中文翻译")
        eps = [e for s in (w.get("seasons") or []) for e in (s.get("episodes") or [])]
        check(len(eps) >= 20, f"七叶树分集数 {len(eps)}")
        ep1 = next((e for e in eps if e.get("ep") == 1), {})
        check("七名骑士" == ep1.get("name") and "八国大陆" in (ep1.get("plot") or ""),
              "七叶树第 1 集标题/简介已翻译")
        check(w.get("has_poster"), "详情返回 has_poster")
        post_path = str(w.get("path") or "") + "/poster.webp"
        code, hdr, raw = raw_http("/api/img?path=" + urllib.parse.quote(post_path))
        check(code == 200 and hdr.get("Content-Type", "").startswith("image/webp") and raw[:4] == b"RIFF",
              "/api/img 返回 WebP 海报")
        ep_thumb = next((e.get("thumb") for e in eps if e.get("thumb")), "")
        check(ep_thumb, "分集存在 thumb 字段")
        tpath = str(w.get("path") or "") + "/" + ep_thumb
        code, hdr, raw = raw_http("/api/img?path=" + urllib.parse.quote(tpath))
        check(code == 200 and hdr.get("Content-Type", "").startswith("image/webp") and raw[:4] == b"RIFF",
              "/api/img 返回 WebP 分集剧照")

        # 5) 配置过滤规则
        baseline = len(works)
        r = api("/api/config", "POST", {"filter": {"min_rating": 8, "filter_kids": False, "filter_r18": False}})
        check(r.get("ok"), "保存过滤规则 min_rating=8")
        filt = api("/api/library").get("works") or []
        check(len(filt) < baseline, f"过滤后作品数 {len(filt)} < {baseline}")
        r = api("/api/config", "POST", {"filter": {"min_rating": 0, "filter_kids": False, "filter_r18": False}})
        check(r.get("ok"), "恢复过滤规则")
        restored = api("/api/library").get("works") or []
        check(len(restored) == baseline, "恢复后作品数还原")

        # 6) MCP 工具：状态/搜索/详情/翻译
        tl_code, _h, tl_raw = raw_http("/mcp", "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tlist = json.loads(tl_raw).get("result", {}).get("tools") or []
        names = {x.get("name") for x in tlist}
        for need in ("anifin_status", "anifin_search", "anifin_work", "anifin_quarters",
                     "anifin_translations_pending", "anifin_translation_save", "anifin_follow_start",
                     "anifin_video_download", "anifin_settings_get"):
            check(need in names, f"MCP 工具列表包含 {need}")
        ms = rpc("anifin_status")
        check(ms.get("ok") and (ms.get("works") or 0) >= 1700, f"anifin_status works={ms.get('works')}")
        tr = ms.get("translations") or {}
        check(tr.get("works_pending_plot") == 0 and tr.get("episodes_pending") == 0,
              f"MCP 翻译待处理为 0: {tr}")
        mq = rpc("anifin_quarters")
        check(any(x.get("name") == "2026年-秋季番" for x in (mq.get("quarters") or [])), "MCP 季度列表正常")
        sr = rpc("anifin_search", {"keyword": "七叶树"})
        check(sr.get("count") == 1 and sr["items"][0]["id"] == wid, "MCP 搜索《七叶树》命中 1 条")
        mw = rpc("anifin_work", {"id": wid})
        check("七叶树王国" in ((mw.get("work") or {}).get("plot") or ""), "MCP 详情返回中文简介")
        tp = rpc("anifin_translations_pending", {"limit": 3})
        check(tp.get("count") == 0, "MCP translations_pending 为 0")
        orig_plot = w.get("plot") or ""
        sv = rpc("anifin_translation_save", {"work_id": wid, "plot": "测试中文覆盖"})
        check(sv.get("ok"), "MCP translation_save 保存成功")
        check((api("/api/work?id=" + wid).get("work") or {}).get("plot") == "测试中文覆盖",
              "翻译覆盖层立即生效")
        sv2 = rpc("anifin_translation_save", {"work_id": wid, "plot": orig_plot})
        check(sv2.get("ok"), "翻译覆盖恢复")

        # 7) 追番：meta -> user_meta 复制
        fr = api("/api/follow/start", "POST", {"id": wid, "name": "七叶树王国的七名骑士", "channels": ["mikan"]})
        check(fr.get("ok"), "开始追番接口返回成功")
        user_work = os.path.join(DATA, "user_meta", "动漫", "2026年-秋季番", "七叶树王国的七名骑士 (2026)")
        check(os.path.isfile(os.path.join(user_work, "tvshow.nfo")), "user_meta 已复制作品 tvshow.nfo")
        strms = []
        for root, dirs, files in os.walk(user_work):
            strms += [f for f in files if f.endswith(".strm")]
        check(not strms, "追番复制不包含 strm")
        fl = api("/api/follow")
        check(any(str(x.get("id")) == wid for x in (fl.get("follow") or [])), "/api/follow 包含新追番")
        rr = api("/api/follow/remove", "POST", {"id": wid})
        check(rr.get("ok"), "取消追番接口成功")

        # 8) WebDAV 挂载（宿主机假 WebDAV 服务）
        dav_url = f"http://host.docker.internal:{WEBDAV_PORT}/"
        bad = api("/api/mount/test", "POST", {"type": "webdav", "url": dav_url, "username": WEBDAV_USER, "password": "wrong"})
        check(bad.get("ok") is False, "WebDAV 错误密码测试返回失败")
        good = api("/api/mount/test", "POST", {"type": "webdav", "url": dav_url,
                                               "username": WEBDAV_USER, "password": WEBDAV_PASS})
        check(good.get("ok") is True, "WebDAV 连接测试成功")
        add = api("/api/mount/add", "POST", {"type": "webdav", "name": "SmokeDAV", "url": dav_url,
                                             "username": WEBDAV_USER, "password": WEBDAV_PASS})
        check(add.get("ok"), "添加 WebDAV 挂载成功")
        mid = (add.get("mount") or {}).get("id")
        ms2 = api("/api/mounts")
        check(any(x.get("id") == mid for x in (ms2.get("mounts") or [])), "挂载列表含 SmokeDAV")
        tree = api("/api/mount/tree?id=" + urllib.parse.quote(str(mid)) +
                   "&path=" + urllib.parse.quote("/"))
        dirs = [x.get("name") for x in (tree.get("items") or [])]
        check(tree.get("ok") and "电影" in dirs, f"WebDAV 目录树包含 电影: {dirs}")
        api("/api/mount/remove", "POST", {"id": mid})
        check(not any(x.get("id") == mid for x in (api("/api/mounts").get("mounts") or [])), "删除 WebDAV 挂载成功")

        if os.environ.get("TEST_SKIP_ONLINE") == "1":
            print("SKIP: online metadata pull/update tests (TEST_SKIP_ONLINE=1)", flush=True)
        else:
            # 9) 在线元数据拉取：新增 2000 年冬季番
            r = api("/api/season/add", "POST", {"year": 2000, "season": "冬季番"})
            check(r.get("ok") and r.get("started"), "POST /api/season/add 已启动")
            jid = (r.get("job") or {}).get("id")
            job = wait_meta_job(job_id=jid, timeout=420)
            check(job.get("kind") == "quarter_add" and "2000年-冬季番" in str(job.get("title") or ""),
                  "元数据任务为新增 2000年-冬季番")
            check(not job.get("error"), f"新增季度任务无错误: error={job.get('error')}")
            qdir = os.path.join(DATA, "meta", "动漫", "2000年-冬季番")
            check(os.path.isdir(qdir) and not os.path.islink(qdir), "在线新增的季度目录为真实目录（非软链）")
            wdirs = [x for x in os.listdir(qdir) if os.path.isdir(os.path.join(qdir, x))]
            check(len(wdirs) > 0, f"新增季度目录含 {len(wdirs)} 部作品")
            check(any(os.path.isfile(os.path.join(qdir, x, "tvshow.nfo")) for x in wdirs),
                  "新增季度作品含 tvshow.nfo")
            check(any(os.path.isfile(os.path.join(qdir, x, "poster.jpg")) or
                      os.path.isfile(os.path.join(qdir, x, "poster.webp")) for x in wdirs),
                  "新增季度作品含下载海报")

            # 10) 在线元数据更新：刷新新增季度的第一部作品
            api("/api/config", "POST", {"filter": {"min_rating": 0}})
            lib2 = wait_library()
            new_work = next((x for x in (lib2.get("works") or [])
                             if "2000年-冬季番" in str(x.get("path") or "")), None)
            check(new_work is not None, "媒体库可扫描到新增季度作品")
            old_job = api("/api/meta/job").get("current") or {}
            r = api("/api/meta/refresh_work", "POST", {"id": new_work["id"]})
            check(r.get("ok") and r.get("started"), "POST /api/meta/refresh_work 已启动")
            # 等新任务（id 不同于旧任务）完成
            deadline = time.time() + 180
            job2 = None
            while time.time() < deadline:
                cur = api("/api/meta/job").get("current") or {}
                if cur and cur.get("id") != old_job.get("id") and not cur.get("running"):
                    job2 = cur
                    break
                if cur and cur.get("id") != old_job.get("id") and cur.get("running"):
                    time.sleep(1.5)
                    continue
                time.sleep(1)
            check(job2 is not None, "单部元数据刷新任务完成")
            check(job2.get("kind") == "work_refresh", f"任务类型为 work_refresh: {job2.get('kind')}")
            check(not job2.get("error"), f"单部元数据刷新无错误: error={job2.get('error')}")

        # 11) 删除内置季度软链（不影响 builtin_meta 原件）
        target = "2023年-冬季番"
        rr = api("/api/season/remove", "POST", {"name": target})
        check(rr.get("ok") and rr.get("was_symlink") is True, f"删除内置季度 {target} 返回 was_symlink")
        check(not os.path.lexists(os.path.join(DATA, "meta", "动漫", target)),
              "meta 下已删除季度软链")
        check(os.path.isdir(os.path.join(DATA, "builtin_meta", "动漫", target)),
              "builtin_meta 原季度仍保留")

        print("\nALL TESTS PASSED")
    finally:
        srv.shutdown()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("FAILED:", repr(e), flush=True)
        sys.exit(1)
