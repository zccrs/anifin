"""Anifin MCP server（Streamable HTTP / JSON-RPC 2.0，无状态）。

挂载点：POST /mcp
支持方法：initialize / tools/list / tools/call / ping
"""
import gzip
import json
import os
import threading
import time

import config as C
import engine
import library
import notify
import seasons
import video_store

HERE = os.path.dirname(os.path.abspath(__file__))
_PLOT_ZH = {"mt": 0, "map": {}}
PROTO = "2025-03-26"


def _log(msg):
    print("[mcp] %s" % msg, flush=True)


def _meta():
    return C.load().get("meta_dir") or "/data/user_meta"


def _plot_zh():
    p = os.path.join(HERE, "data", "plot_zh.json.gz")
    if not os.path.exists(p):
        return {}
    try:
        mt = os.path.getmtime(p)
        if _PLOT_ZH.get("mt") != mt:
            _PLOT_ZH["mt"] = mt
            _PLOT_ZH["map"] = json.loads(gzip.open(p, "rb").read())
    except Exception:
        pass
    return _PLOT_ZH.get("map") or {}


def _light(w):
    return {"id": w.get("id"), "title": w.get("title"), "year": w.get("year"),
            "rating": w.get("rating"), "episodes": w.get("episodes"),
            "library": w.get("library"), "local": bool(w.get("local")),
            "has_poster": bool(w.get("has_poster") or w.get("poster")),
            "quality": w.get("quality") or [], "groups": w.get("groups") or []}


def _merge_engine_save(before, after):
    try:
        cur = C.load()
        changed = {k: v for k, v in after.items()
                   if k not in ("follow", "tasks", "history") and before.get(k) != v}
        for k in ("follow", "tasks", "history"):
            if before.get(k) != after.get(k):
                cur[k] = after.get(k)
        cur.update(changed)
        C.save(cur)
    except Exception as e:  # noqa: BLE001
        _log("merge save err %s" % str(e)[:120])


def _translation_stats(works):
    try:
        import translations as TR
        return TR.stats(works)
    except Exception as e:                          # noqa: BLE001
        return {"error": str(e)[:120]}


# ---------------- tools ----------------
def t_status(a=None):
    cfg = C.load()
    works, scanning = library.merged(_meta())
    local = sum(1 for w in works if w.get("local"))
    return {"ok": True, "works": len(works), "local": local, "catalog": len(works) - local,
            "quarters": len(seasons.list_quarters(_meta())),
            "following": len(cfg.get("follow") or []),
            "scanning": scanning,
            "engine": {"running": engine.STATE["running"], "last_run": engine.STATE["last_run"],
                       "last_result": engine.STATE["last_result"]},
            "translations": _translation_stats(works),
            "public_url": cfg.get("public_base") or ""}


def t_search(a):
    kw = str((a or {}).get("keyword") or "").strip().lower()
    qtr = str((a or {}).get("quarter") or "").strip()
    kind = str((a or {}).get("kind") or "").strip().lower()
    limit = int((a or {}).get("limit") or 20)
    works, _ = library.merged(_meta())
    kind_libs = {"movie": ("电影",), "tv": ("电视剧",), "anime": ("动漫", "新番点播")}

    def inq(w):
        if not qtr:
            return True
        path = str(w.get("path") or "")
        return qtr.lower() in path.lower()

    def inkind(w):
        if not kind or kind == "video":
            return True
        libs = kind_libs.get(kind)
        if not libs:
            return True
        lib = str(w.get("library") or (str(w.get("path") or "").split("/", 1)[0]))
        return lib in libs

    out = []
    for w in works:
        if kw and kw not in str(w.get("title") or "").lower():
            continue
        if not inq(w) or not inkind(w):
            continue
        out.append(_light(w))
        if len(out) >= limit:
            break
    return {"ok": True, "count": len(out), "items": out}


def t_quarters(a=None):
    return {"ok": True, "quarters": seasons.list_quarters(_meta())}


def t_work(a):
    wid = str((a or {}).get("id") or "").strip()
    if not wid:
        return {"ok": False, "error": "缺 id"}
    w = library.get(_meta(), wid)
    if not w:
        w = library.catalog_entry(wid)
        if w:
            w = dict(w)
            w["local"] = False
    if not w:
        return {"ok": False, "error": "找不到这个作品"}
    zh = _plot_zh().get(wid)
    if zh:
        w["plot"] = zh
    try:
        import translations as _TR
        w = _TR.apply_work(w)
    except Exception:
        pass
    d = _light(w)
    d["plot"] = (w.get("plot") or "")[:600]
    d["tmdb"] = w.get("tmdb")
    d["seasons"] = [{"season": s.get("season"), "eps": len(s.get("episodes") or s.get("eps") or [])}
                    for s in (w.get("seasons") or [])]
    d["followed"] = any(str(x.get("id")) == wid for x in (C.load().get("follow") or []))
    return {"ok": True, "work": d}


def t_follow_list(a=None):
    return {"ok": True, "follow": C.load().get("follow") or []}


def t_follow_start(a):
    a = a or {}
    cfg = C.load()
    f = cfg.get("follow") or []
    wid = str(a.get("id") or "").strip()
    if not wid:
        return {"ok": False, "error": "缺 id"}
    import follow_ops
    result = follow_ops.start_follow(cfg.get("meta_dir") or "/data/user_meta", wid,
                                    title=a.get("name") or "", follow_existing=f)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "追番失败"}
    chans = a.get("channels") or ["mikan"]
    if isinstance(chans, str):
        chans = [chans]
    ex = next((x for x in f if str(x.get("id")) == wid), None)
    if ex:
        ex["channels"] = list(dict.fromkeys((ex.get("channels") or []) + list(chans)))
    else:
        name = a.get("name") or ""
        if not name:
            w = library.get(_meta(), wid) or library.catalog_entry(wid) or {}
            name = w.get("title") or wid
        f.append({"id": wid, "name": name, "channels": list(chans), "added": int(time.time())})
    C.patch({"follow": f})
    warning = video_store.target_error(cfg)
    return {"ok": True, "follow": f, **({"warning": warning + "，配置后才会下载新视频"} if warning else {})}


def t_follow_remove(a):
    wid = str((a or {}).get("id") or "").strip()
    cfg = C.load()
    f = [x for x in (cfg.get("follow") or []) if str(x.get("id")) != wid]
    C.patch({"follow": f})
    return {"ok": True, "follow": f}


def t_check_updates(a=None):
    if engine.STATE["running"]:
        return {"ok": True, "started": False, "note": "引擎正在运行中"}

    def _bg():
        try:
            cfg0 = C.load()
            before = json.loads(json.dumps(cfg0))
            r = engine.run(cfg0, log=_log, force=True)
            _merge_engine_save(before, cfg0)
            _log("engine done %s" % r)
        except Exception as e:  # noqa: BLE001
            _log("engine err %s" % str(e)[:160])

    threading.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "started": True, "note": "已开始检查更新（后台运行，新集下载完成会写入通知）"}


def t_engine_status(a=None):
    cfg = C.load()
    return {"ok": True, "running": engine.STATE["running"], "last_run": engine.STATE["last_run"],
            "last_result": engine.STATE["last_result"],
            "log": engine.STATE["log"][-20:],
            "tasks": cfg.get("tasks") or [],
            "enabled": (cfg.get("engine") or {}).get("enabled", True),
            "interval_minutes": (cfg.get("engine") or {}).get("interval_minutes", 120)}


def t_notifications(a):
    a = a or {}
    lim = int(a.get("limit") or 20)
    snap = notify.snapshot()
    items = snap.get("items") or []
    if a.get("unread_only"):
        items = [x for x in items if not x.get("read")]
    return {"ok": True, "unread": snap.get("unread", 0), "items": items[:lim]}


def t_downloads(a=None):
    cfg = C.load()
    hist = list(cfg.get("history") or [])
    hist.reverse()
    return {"ok": True, "tasks": cfg.get("tasks") or [], "history": hist[:30]}


def t_video_download(a):
    """通用视频下载：电影/电视剧/动漫/其他，任意 magnet/ed2k/HTTP 链接按视频目录使用懒猫下载器或 115 离线下载。"""
    cfg = C.load()
    r = engine.add_video_download(cfg, a or {})
    if r.get("ok") and not r.get("duplicate"):
        C.patch({"tasks": cfg.get("tasks") or []})
    return r


def t_settings_get(a=None):
    import assistant as AST
    cfg = C.load()
    return {"ok": True, "config": AST._mask_objs(cfg)}


_SAFE_SET_KEYS = ("public_base", "meta_dir", "quality", "notify", "assistant",
                  "engine", "bangumi", "tmdb", "omdb")


def t_settings_set(a):
    a = a or {}
    patch = a.get("patch") if isinstance(a.get("patch"), dict) else a
    patch = {k: v for k, v in patch.items() if k in _SAFE_SET_KEYS}
    if not patch:
        return {"ok": False, "error": "没有可修改的字段，仅支持：" + ", ".join(_SAFE_SET_KEYS)}

    def _scrub(v):
        if isinstance(v, dict):
            return {k: _scrub(x) for k, x in v.items()
                    if not (isinstance(x, str) and x == "***已配置***")}
        return v
    patch = _scrub(patch)
    C.patch(patch)
    import assistant as AST
    return {"ok": True, "updated": list(patch.keys()), "config": AST._mask_objs(C.load())}


def t_logs(a=None):
    cfg = C.load()
    return {"ok": True,
            "engine": {"running": engine.STATE["running"], "last_run": engine.STATE["last_run"],
                       "last_result": engine.STATE["last_result"], "log": engine.STATE["log"][-40:]},
            "tasks": cfg.get("tasks") or [],
            "history": (cfg.get("history") or [])[:20],
            "notifications": (cfg.get("notifications") or [])[:15],
            "meta_job": cfg.get("meta_job") or {}}


def t_assistant_tasks(a=None):
    a = a or {}
    cfg = C.load()
    tasks = list(cfg.get("assistant_tasks") or [])
    if a.get("pending_only"):
        tasks = [x for x in tasks if x.get("status") != "done"]
    lim = int(a.get("limit") or 30)
    return {"ok": True, "tasks": tasks[:lim], "results": (cfg.get("assistant_results") or [])[:lim],
            "settings": cfg.get("assistant") or {}}


def t_assistant_task_done(a):
    a = a or {}
    tid = str(a.get("id") or "").strip()
    if not tid:
        return {"ok": False, "error": "缺 id"}
    import assistant as AST
    t = AST.task_done(tid, a.get("result"))
    return {"ok": bool(t), "task": t}


def t_source_decision(a):
    a = a or {}
    if not (a.get("work_id") and (a.get("source") or a.get("channel"))):
        return {"ok": False, "error": "需要 work_id 与 source/channel"}
    import assistant as AST
    item = AST.record_result("source_decision", a)
    cfg = C.load()
    for t in cfg.get("assistant_tasks") or []:
        if t.get("type") == "pick_source" and str(t.get("work_id")) == str(a.get("work_id")) and t.get("status") != "done":
            AST.task_done(t["id"], a)
            break
    try:
        import notify
        notify.push("小龙猫选源建议：" + str(a.get("title") or a.get("work_id")),
                    "渠道=" + str(a.get("channel") or "-") + " 来源=" + str(a.get("source") or "-") +
                    ("\n" + str(a.get("note")) if a.get("note") else ""), kind="assistant")
    except Exception:
        pass
    return {"ok": True, "result": item}


def t_translations_pending(a=None):
    """小龙猫拉取待翻译的元数据（英文简介/分集），按作品分组。"""
    a = a or {}
    import translations as TR
    wid = str(a.get("work_id") or a.get("id") or "").strip()
    limit = int(a.get("limit") or a.get("limit_works") or 8)
    max_eps = int(a.get("max_eps") or 40)
    works, _ = library.merged(_meta())
    items = TR.pending(works, wid=wid, limit_works=max(1, min(limit, 30)), max_eps=max(1, min(max_eps, 100)))
    return {"ok": True, "count": len(items), "items": items, "stats": TR.stats(works)}


def t_translation_save(a=None):
    """小龙猫提交中文翻译（作品简介 / 分集简介 / 标题）。"""
    a = a or {}
    import translations as TR
    wid = str(a.get("work_id") or a.get("id") or "").strip()
    r = TR.save_work(wid, plot=a.get("plot"), episodes=a.get("episodes"),
                     title=a.get("title"), source="assistant")
    try:
        _log(f"translation saved work={wid} ok={r.get('ok')}")
    except Exception:
        pass
    return r


def _community_call(name, args, key):
    import community as G
    try:
        uid = G.mcp_uid(key)
        if name == "anifin_community_read":
            return G.read_file(uid, args.get("path"), hashed=True)
        if name in ("anifin_community_draft_pr", "anifin_community_draft_issue") and not args.get("report"):
            raise ValueError("请提供详细纠错报告及公开来源或证据图片")
        if name == "anifin_community_draft_pr":
            return G.draft_pr(uid, args.get("title"), args.get("description"), args.get("files"), hashed=True,
                              report=args.get("report"), as_draft=args.get("as_draft") is True)
        if name == "anifin_community_draft_issue":
            return G.draft_issue(uid, args.get("title"), args.get("description"), hashed=True, report=args.get("report"))
        if name == "anifin_community_submit":
            return G.submit(uid, args.get("draft_id"), args.get("confirm"), hashed=True)
        return {"ok": False, "error": "未知贡献操作"}
    except (ValueError, OSError, KeyError) as e:
        return {"ok": False, "error": str(e)[:200]}


_REPORT_SCHEMA = {"type": "object", "properties": {
    "category": {"type": "string", "enum": ["poster", "work", "episode", "source", "other"]},
    "target": {"type": "string"}, "actual": {"type": "string"}, "expected": {"type": "string"},
    "sources": {"type": "array", "items": {"type": "string"}},
    "evidence": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "content": {"type": "string", "description": "图片的 base64"}},
        "required": ["name", "content"]}}},
    "required": ["category", "target", "actual", "expected"]}

_COMMUNITY_TOOLS = [
    {"name": "anifin_community_read", "description": "读取元数据仓库文件，获得内容和 SHA。路径为 分类/季度或年份/作品/文件。",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "anifin_community_draft_pr", "description": "预览元数据 PR 草稿，不会发布。先读取文件获得 sha，新文件 sha 为 null。仅提交用户确认的内容。",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string"}, "description": {"type": "string"}, "report": _REPORT_SCHEMA,
         "as_draft": {"type": "boolean"},
         "files": {"type": "array", "items": {"type": "object", "properties": {
             "path": {"type": "string"}, "sha": {"type": ["string", "null"]},
             "content": {"type": "string"}, "encoding": {"type": "string", "enum": ["utf-8", "base64"]}},
             "required": ["path", "sha", "content"]}}}, "required": ["title", "description", "files", "report"]}},
    {"name": "anifin_community_draft_issue", "description": "生成元数据错误报告草稿，不会发布。",
     "inputSchema": {"type": "object", "properties": {"title": {"type": "string"},
         "description": {"type": "string"}, "report": _REPORT_SCHEMA}, "required": ["title", "description", "report"]}},
    {"name": "anifin_community_submit", "description": "发布已预览的草稿到 GitHub。必须先向用户展示内容并取得明确同意。",
     "inputSchema": {"type": "object", "properties": {"draft_id": {"type": "string"},
         "confirm": {"type": "boolean"}}, "required": ["draft_id", "confirm"]}},
]


TOOLS = [
    {"name": "anifin_status",
     "description": "Anifin 追番应用的总体状态：媒体库作品数、追番数、引擎运行情况",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_search",
     "description": "按关键词/季度/类型搜索 Anifin 媒体库（动漫、电影、电视剧都支持）",
     "inputSchema": {"type": "object", "properties": {
         "keyword": {"type": "string", "description": "标题关键词（可空）"},
         "quarter": {"type": "string", "description": "季度，如 2026年-秋季番（可空）"},
         "kind": {"type": "string", "description": "类型过滤：movie/tv/anime/video（可空=全部）"},
         "limit": {"type": "integer", "description": "最多返回条数，默认20"}}}},
    {"name": "anifin_quarters",
     "description": "列出 Anifin 媒体库里的所有季度（含元数据目录里的季度）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_work",
     "description": "查看某部番剧详情（简介、评分、集数、是否已追番）。id 可先用 anifin_search 得到",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "anifin_follow_list",
     "description": "列出当前正在追的番剧（含追番渠道）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_follow_start",
     "description": "开始追某部番剧（可指定渠道，默认 mikan）",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "作品 id"},
         "name": {"type": "string", "description": "作品名（可空，会自动查）"},
         "channels": {"type": "array", "items": {"type": "string"},
                      "description": "渠道 id 列表，如 [\"mikan\"] / [\"nyaa\"] / [\"bilibili\"]"}},
         "required": ["id"]}},
    {"name": "anifin_follow_remove",
     "description": "取消追番（不会删除已下载文件）",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "anifin_check_updates",
     "description": "立即触发一次追番检查更新（后台运行）。下载完成会产生通知",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_engine_status",
     "description": "查看追番下载引擎状态、最近日志和任务",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_notifications",
     "description": "查看 Anifin 通知（新集下载完成等），可只看未读",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer"}, "unread_only": {"type": "boolean"}}}},
    {"name": "anifin_downloads",
     "description": "查看下载任务与历史记录",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_video_download",
     "description": "下载电影/电视剧/动漫/其他视频资源：传入标题与下载链接（magnet/ed2k/HTTP，需下载器支持），应用会按视频目录使用懒猫下载器或 115 离线下载、自动创建元数据目录/NFO，完成后写 strm 入库并通知。电视剧/动漫多集请每集调用一次并传 season/episode。",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string", "description": "作品标题"},
         "kind": {"type": "string", "description": "类型：movie / tv / anime / video（默认 video）"},
         "url": {"type": "string", "description": "下载链接：magnet / ed2k / HTTP"},
         "name": {"type": "string", "description": "离线任务名/发布名（可空，默认用标题）"},
         "year": {"type": "string", "description": "年份（可空）"},
         "season": {"type": "integer", "description": "季号（电视剧/动漫，可空默认1）"},
         "episode": {"type": "integer", "description": "集号（电视剧/动漫，可空默认1）"},
         "tmdb": {"type": "string", "description": "TMDB id（可空）"},
         "plot": {"type": "string", "description": "简介（可空）"},
         "library": {"type": "string", "description": "入库分类 电影/电视剧/动漫（可空按 kind 推断）"}},
         "required": ["title", "url"]}},
    {"name": "anifin_settings_get",
     "description": "读取 Anifin 当前设置（敏感字段脱敏）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_settings_set",
     "description": "修改 Anifin 设置（仅白名单字段：public_base/meta_dir/quality/notify/assistant/engine/bangumi/tmdb/omdb；传 {\"patch\":{...}} 或直接键值）",
     "inputSchema": {"type": "object", "properties": {"patch": {"type": "object", "description": "要修改的字段对象"}}}},
    {"name": "anifin_logs",
     "description": "查看引擎运行日志、任务/历史、通知与元数据任务状态，用于排查故障",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_assistant_tasks",
     "description": "查看 Anifin 请求小龙猫处理的待办任务（如追番选源、下载质检）与历史结果",
     "inputSchema": {"type": "object", "properties": {
         "pending_only": {"type": "boolean"}, "limit": {"type": "integer"}}}},
    {"name": "anifin_assistant_task_done",
     "description": "把某个小龙猫任务标记为已完成（可带 result 摘要）",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "result": {}}, "required": ["id"]}},
    {"name": "anifin_source_decision",
     "description": "小龙猫提交追番选源结果：推荐渠道/片源与说明（会记录并通知用户）",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string"}, "title": {"type": "string"},
         "channel": {"type": "string"}, "source": {"type": "string"},
         "note": {"type": "string"}, "episode": {"type": "string"}}, "required": ["work_id", "source"]}},
    {"name": "anifin_translations_pending",
     "description": "获取仍缺中文翻译的元数据（作品简介 / 分集简介与标题，原文可能是英文）。小龙猫用此工具拉取待翻译内容，逐条翻译后用 anifin_translation_save 写回。",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string", "description": "只取某部作品（可空=按顺序取待翻译作品）"},
         "limit": {"type": "integer", "description": "最多返回几部作品，默认 8"},
         "max_eps": {"type": "integer", "description": "每部作品最多返回多少条待翻译分集，默认 40"}}}},
    {"name": "anifin_translation_save",
     "description": "提交中文翻译并保存到 Anifin 翻译覆盖层（不修改内建元数据，不写作品目录）。",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string", "description": "作品 id"},
         "plot": {"type": "string", "description": "作品中文简介（可空）"},
         "title": {"type": "string", "description": "作品中文标题（可空）"},
         "episodes": {"type": "array", "description": "分集翻译列表：[{season?, ep, plot?, name?}]",
                      "items": {"type": "object", "properties": {
                          "season": {"type": "integer"}, "ep": {"type": "integer"},
                          "episode": {"type": "integer"},
                          "plot": {"type": "string"}, "name": {"type": "string"}}}}},
     "required": ["work_id"]}},
]

DISPATCH = {
    "anifin_status": t_status,
    "anifin_search": t_search,
    "anifin_quarters": t_quarters,
    "anifin_work": t_work,
    "anifin_follow_list": t_follow_list,
    "anifin_follow_start": t_follow_start,
    "anifin_follow_remove": t_follow_remove,
    "anifin_check_updates": t_check_updates,
    "anifin_engine_status": t_engine_status,
    "anifin_notifications": t_notifications,
    "anifin_downloads": t_downloads,
    "anifin_video_download": t_video_download,
    "anifin_settings_get": t_settings_get,
    "anifin_settings_set": t_settings_set,
    "anifin_logs": t_logs,
    "anifin_assistant_tasks": t_assistant_tasks,
    "anifin_assistant_task_done": t_assistant_task_done,
    "anifin_source_decision": t_source_decision,
    "anifin_translations_pending": t_translations_pending,
    "anifin_translation_save": t_translation_save,
}


for _tool in _COMMUNITY_TOOLS:
    _name = _tool["name"]
    DISPATCH[_name] = lambda args, key=None, name=_name: _community_call(name, args, key)


def _connection_gate(rpc, key=None):
    """断开后只允许携带新 key 的连接重新接入；错误 key 一律拒绝。"""
    try:
        method = (rpc or {}).get("method") or ""
        if method.startswith("notifications/"):
            return ""
        cfg = C.load()
        a = cfg.get("assistant") or {}
        conn = a.get("connection") or {}
        akey = str(a.get("key") or "")
        key = str(key or "")
        if akey and key != akey:
            # 记录无效 key 尝试：让设置页知道连接已经不成立，而不是一直显示已连接
            try:
                cfg2 = C.load()
                a2 = dict(cfg2.get("assistant") or {})
                c2 = dict(a2.get("connection") or {})
                c2["connected"] = False
                c2["offline_reason"] = "key_invalid"
                c2["last_bad_key_at"] = int(time.time())
                a2["connection"] = c2
                C.patch({"assistant": a2})
            except Exception:
                pass
            return "Anifin 连接 key 无效或已失效，请让用户重新复制并发送新的 Anifin 连接说明。"
        if conn.get("disconnected") and (not akey or key != akey):
            return "用户已在 Anifin 中断开小龙猫连接。请告知用户重新发送新的 Anifin 连接说明（含新 key）后再继续操作。"
    except Exception:
        return ""
    return ""


def _touch_connection(rpc, key=None):
    """记录小龙猫（任意 MCP 客户端）连接活动，用于设置页显示连接/在线状态。"""
    try:
        method = rpc.get("method")
        params = rpc.get("params") or {}
        client = ""
        if method == "initialize" and isinstance(params, dict):
            ci = params.get("clientInfo") or {}
            client = (str(ci.get("name") or "") + (" " + str(ci.get("version")) if ci.get("version") else "")).strip()
        cfg = C.load()
        a = dict(cfg.get("assistant") or {})
        conn = dict(a.get("connection") or {})
        now = int(time.time())
        prev = int(conn.get("last_seen") or 0)
        changed = False
        if conn.get("disconnected"):
            if str(key or "") != str(a.get("key") or ""):
                return
            conn["disconnected"] = False
            conn["disconnected_at"] = 0
            conn["connected"] = True
            conn["first_at"] = now
            changed = True
        if not conn.get("connected"):
            conn["connected"] = True; conn.setdefault("first_at", now); changed = True
        if conn.get("offline_reason"):
            conn["offline_reason"] = ""; changed = True
        if conn.get("disconnected"):
            conn["disconnected"] = False; conn["disconnected_at"] = 0; changed = True
        if client and conn.get("client") != client:
            conn["client"] = client; changed = True
        if now - prev >= 5:
            conn["last_seen"] = now
            conn["calls"] = int(conn.get("calls") or 0) + 1
            changed = True
        if changed:
            a["connection"] = conn
            C.patch({"assistant": a})
    except Exception:
        pass


def handle(rpc, key=None):
    """处理一条 JSON-RPC 请求；返回 dict（响应）或 None（通知无需响应）。"""
    if isinstance(rpc, dict):
        gate = _connection_gate(rpc, key)
        if gate:
            method = rpc.get("method") or ""
            if method.startswith("notifications/"):
                return None
            return {"jsonrpc": "2.0", "id": rpc.get("id"),
                    "error": {"code": -32001, "message": gate}}
        _touch_connection(rpc, key)
    if not isinstance(rpc, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    rid = rpc.get("id")
    method = rpc.get("method") or ""
    params = rpc.get("params") or {}
    if method.startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            res = {"protocolVersion": PROTO,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "anifin", "version": "1.0.0"}}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": TOOLS + _COMMUNITY_TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            fn = DISPATCH.get(name)
            if not fn:
                res = {"content": [{"type": "text", "text": json.dumps(
                    {"ok": False, "error": "unknown tool " + str(name)}, ensure_ascii=False)}],
                    "isError": True}
            else:
                out = fn(args, key) if name in {t["name"] for t in _COMMUNITY_TOOLS} else fn(args)
                res = {"content": [{"type": "text",
                                    "text": json.dumps(out, ensure_ascii=False)}],
                       "isError": False if out.get("ok", True) else True}
        elif method == "resources/list":
            res = {"resources": []}
        elif method == "prompts/list":
            res = {"prompts": []}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": "Method not found: " + method}}
        return {"jsonrpc": "2.0", "id": rid, "result": res}
    except Exception as e:  # noqa: BLE001
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32603, "message": str(e)[:300]}}
