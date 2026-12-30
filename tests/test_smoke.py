#!/usr/bin/env python3
"""Anifin 容器功能冒烟测试（仅依赖标准库）。

运行前提：容器已启动并暴露 BASE_URL（默认 http://127.0.0.1:8787），
宿主机挂载的 /data 目录传给 TEST_DATA_DIR 以便检查元数据布局/文件。
"""
import gzip
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8787").rstrip("/")
DATA = os.environ.get("TEST_DATA_DIR", "/tmp/anifin-test-data")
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


MCP_KEY = ""


def _mcp_path():
    return "/mcp" + ("?key=" + MCP_KEY if MCP_KEY else "")


def rpc(name, args=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args or {}}}
    code, _h, raw = raw_http(_mcp_path(), "POST", body)
    d = json.loads(raw or b"{}")
    check(code == 200 and "result" in d, f"MCP {name} 返回 JSON-RPC result")
    txt = (d["result"].get("content") or [{}])[0].get("text") or "{}"
    out = json.loads(txt)
    check(isinstance(out, dict), f"MCP {name} 内容为 JSON 对象")
    return out


def wait_metadata_ready(timeout=300):
    """内置元数据同步到共享卷是异步的（约 1.7GB），等 catalog 与季度可用后再继续。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            if os.path.isfile(os.path.join(DATA, "builtin_meta", "catalog.json.gz")):
                q = api("/api/quarters")
                if q.get("quarters"):
                    return
                last = q
        except Exception as e:                      # noqa: BLE001
            last = e
        time.sleep(2)
    raise AssertionError(f"等待内置元数据同步超时: {last!r}")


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
    wait_metadata_ready()
    # 1) 基础接口与服务状态
    v = api("/api/version")
    check(v.get("ok") and v.get("v"), "GET /api/version 正常")
    st = api("/api/state")
    check(st.get("ok"), "GET /api/state 正常")
    cfg = st.get("config") or {}
    check(cfg.get("meta_dir") == "/data/builtin_meta",
          f"独立模式元数据目录为内置目录: {cfg.get('meta_dir')}")
    check("/" not in str(v) or isinstance(v.get("v"), str), "version 字段存在")

    # 2) 三目录布局与 metadata 初始内容
    check(os.path.isfile(os.path.join(DATA, "builtin_meta", "catalog.json.gz")),
          "启动后共享卷存在 builtin_meta/catalog.json.gz")
    cat = json.loads(gzip.open(os.path.join(DATA, "builtin_meta", "catalog.json.gz"), "rb").read())
    cat_works = cat.get("works") or []
    check(len(cat_works) >= 1700, f"catalog 含 {len(cat_works)} 部作品")
    meta_root = os.path.join(DATA, "builtin_meta")
    for c in ("动漫", "电视剧", "电影"):
        check(os.path.isdir(os.path.join(meta_root, c)), f"元数据目录/{c} 已创建")
    md = os.path.join(meta_root, "动漫")
    qs = sorted(x for x in os.listdir(md) if x.startswith("20"))
    check(len(qs) >= 20, f"元数据/动漫 含 {len(qs)} 个季度目录")
    check(all(os.path.isdir(os.path.join(md, x)) and not os.path.islink(os.path.join(md, x))
              for x in qs), "独立模式季度目录为真实目录（非软链）")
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

    # 3) 季度列表
    q = api("/api/quarters")
    qnames = [x.get("name") for x in (q.get("quarters") or [])]
    check(q.get("ok") and len(qnames) >= 10, f"/api/quarters 返回 {len(qnames)} 个季度")
    check("2026年-秋季番" in qnames and "2022年-冬季番" in qnames, "季度列表包含内置季度")

    # 4) 媒体库扫描 + 作品详情/中文翻译/图片
    check(cfg["filter"]["filter_kids"] and cfg["filter"]["filter_r18"], "默认过滤儿童剧和 R18")
    check(not cfg.get("video_dir"), "新安装不预设视频目录")
    check(api("/api/config", "POST", {"filter": {"filter_kids": False, "filter_r18": False}})["ok"],
          "关闭默认过滤以核对全部内置目录")
    lib = wait_library()
    works = lib.get("works") or []
    check(len(works) == len(cat_works), f"合并媒体库数量 {len(works)} == catalog {len(cat_works)}")
    wmap = {w["id"]: w for w in works}
    wid = "b5ebbf1f3f10"
    check(wid in wmap, "媒体库包含《七叶树王国的七名骑士》")
    check(wmap[wid].get("local") is True, "七叶树本地元数据标记 local")
    w = api("/api/work?id=" + wid).get("work") or {}
    plot_zh = w.get("plot") or ""
    check(("点播条目" in plot_zh or "七名骑士" in plot_zh) and "At the heart" not in plot_zh,
          "七叶树作品简介为中文")
    eps = [e for s in (w.get("seasons") or []) for e in (s.get("episodes") or [])]
    check(len(eps) >= 20, f"七叶树分集数 {len(eps)}")
    ep1 = next((e for e in eps if e.get("ep") == 1), {})
    check("七名骑士" == ep1.get("name") and "八国大陆" in (ep1.get("plot") or ""),
          "七叶树第 1 集标题/简介已翻译")
    work_dir = os.path.join(DATA, "builtin_meta", "动漫", "2026年-秋季番", "七叶树王国的七名骑士 (2026)")
    poster_sidecar = next(
        (n for n in sorted(os.listdir(work_dir))
         if n.startswith("poster.") and n.endswith(".anifin-stat")), "")
    check(bool(poster_sidecar), "内置元数据包含海报 sidecar")
    season_dir = os.path.join(work_dir, "Season 01")
    thumb_sidecar = next(
        (n for n in sorted(os.listdir(season_dir))
         if "-thumb." in n and n.endswith(".anifin-stat")), "")
    check(bool(thumb_sidecar), "内置元数据包含分集剧照 sidecar")
    # 独立容器无 FUSE 虚拟图片层；用临时图片验证 /api/img 的静态图片读取链路。
    fixture_dir = os.path.join(DATA, "meta")
    fixture = os.path.join(fixture_dir, "smoke-fixture.webp")
    try:
        os.makedirs(fixture_dir, exist_ok=True)
        with open(fixture, "wb") as fh:
            fh.write(b"RIFF\x00\x00\x00\x00WEBP")
        code, hdr, raw = raw_http("/api/img?path=" + urllib.parse.quote("smoke-fixture.webp"))
        check(code == 200 and hdr.get("Content-Type", "").startswith("image/webp") and raw[:4] == b"RIFF",
              "/api/img 返回 WebP 图片")
    finally:
        try:
            os.unlink(fixture)
        except OSError:
            pass

    # 5) 配置过滤规则
    baseline = len(works)
    r = api("/api/config", "POST", {"filter": {"min_rating": 8, "filter_kids": False, "filter_r18": False}})
    check(r.get("ok"), "保存过滤规则 min_rating=8")
    catalog = api("/api/library")
    filt = catalog.get("display_works") or []
    check(len(catalog.get("works") or []) == baseline, "目录 API 保留全量作品")
    check(len(filt) < baseline, f"过滤后作品数 {len(filt)} < {baseline}")
    r = api("/api/config", "POST", {"filter": {"min_rating": 0, "filter_kids": False, "filter_r18": False}})
    check(r.get("ok"), "恢复过滤规则")
    restored = api("/api/library")
    check(len(restored.get("display_works") or []) == baseline, "恢复后展示作品数还原")

    # 6) MCP 工具：状态/搜索/详情/翻译（需先在小龙猫连接流程中生成连接 key）
    global MCP_KEY
    conn = api("/api/assistant/connect")
    MCP_KEY = str(conn.get("key") or "")
    check(bool(MCP_KEY), "GET /api/assistant/connect 返回连接 key")
    tl_code, _h, tl_raw = raw_http(_mcp_path(), "POST", {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    tlist = json.loads(tl_raw).get("result", {}).get("tools") or []
    names = {x.get("name") for x in tlist}
    for need in ("anifin_status", "anifin_search", "anifin_work", "anifin_quarters",
                 "anifin_translations_pending", "anifin_translation_save", "anifin_follow_start",
                 "anifin_video_download", "anifin_settings_get"):
        check(need in names, f"MCP 工具列表包含 {need}")
    ms = rpc("anifin_status")
    check(ms.get("ok") and (ms.get("works") or 0) >= 1700, f"anifin_status works={ms.get('works')}")
    tr = ms.get("translations") or {}
    check(isinstance(tr.get("works_pending_plot"), int) and isinstance(tr.get("episodes_pending"), int),
          f"MCP 翻译状态可读: {tr}")
    mq = rpc("anifin_quarters")
    check(any(x.get("name") == "2026年-秋季番" for x in (mq.get("quarters") or [])), "MCP 季度列表正常")
    sr = rpc("anifin_search", {"keyword": "七叶树"})
    check(sr.get("count") == 1 and sr["items"][0]["id"] == wid, "MCP 搜索《七叶树》命中 1 条")
    mw = rpc("anifin_work", {"id": wid})
    mw_plot = (mw.get("work") or {}).get("plot") or ""
    check(("点播条目" in mw_plot or "七名骑士" in mw_plot) and "At the heart" not in mw_plot,
          "MCP 详情返回中文简介")
    tp = rpc("anifin_translations_pending", {"limit": 3})
    check(isinstance(tp.get("count"), int) and tp.get("count") == len(tp.get("items") or []),
          f"MCP translations_pending 返回计数与条目一致: {tp.get('count')}")
    orig_plot = w.get("plot") or ""
    sv = rpc("anifin_translation_save", {"work_id": wid, "plot": "测试中文覆盖"})
    check(sv.get("ok"), "MCP translation_save 保存成功")
    check((api("/api/work?id=" + wid).get("work") or {}).get("plot") == "测试中文覆盖",
          "翻译覆盖层立即生效")
    sv2 = rpc("anifin_translation_save", {"work_id": wid, "plot": orig_plot})
    check(sv2.get("ok"), "翻译覆盖恢复")

    # 7) 追番：统一元数据视图（独立/OverlayFS），不另建 user_meta 副本
    # Follow membership now requires an explicitly selected Jellyfin account.
    jf_users = api("/api/jellyfin/users")
    users = (jf_users.get("users") or []) if jf_users.get("ok") else []
    if not users:
        check(False, "smoke Jellyfin 没有可选追番用户")
    selected = api("/api/jellyfin/follow-user", "POST", {"user_id": users[0].get("id") or ""})
    check(selected.get("ok"), "选择 Jellyfin 追番权威账号")
    fr = api("/api/follow/start", "POST", {"id": wid, "name": "七叶树王国的七名骑士", "channels": ["mikan"]})
    check(fr.get("ok"), "开始追番接口返回成功")
    # 统一元数据视图（独立/懒猫 OverlayFS）下追番直接引用元数据目录，不再另建 user_meta 副本
    check(any(str(x.get("id")) == wid for x in (fr.get("follow") or [])),
          "追番响应包含新追番条目")
    check(os.path.isfile(os.path.join(work_dir, "tvshow.nfo")), "追番作品元数据目录含 tvshow.nfo")
    fl = api("/api/follow")
    check(any(str(x.get("id")) == wid for x in (fl.get("follow") or [])), "/api/follow 包含新追番")
    rr = api("/api/follow/remove", "POST", {"id": wid})
    check(rr.get("ok"), "取消追番接口成功")

    # 8) 固定网盘入口和未授权拒绝
    mount = api("/api/mounts")["mounts"][0]
    check(mount["id"] == "lazycat" and mount["fixed"], "懒猫网盘固定挂载")
    check(mount["name"] == "懒猫网盘", "固定挂载名不含路径分隔符")
    for name in ("/电影", "动漫/新番", "网盘/"):
        r = api("/api/mount/add", "POST", {"name": name, "type": "115"})
        check(not r["ok"] and "/" in r["error"], "拒绝含分隔符的挂载名 " + name)
    check(not api("/api/mount/remove", "POST", {"id": "lazycat"})["ok"], "禁止移除固定挂载")
    check(not api("/api/mount/add", "POST", {"type": "webdav"})["ok"], "禁用旧挂载")
    check(not api("/api/video-target", "POST", {"mode": "local", "path": "/"})["ok"], "拒绝未授权保存")

    print("\nALL TESTS PASSED")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("FAILED:", repr(e), flush=True)
        sys.exit(1)
