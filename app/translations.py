"""元数据中文翻译覆盖层。

- 翻译结果只存应用自己的数据卷（默认 /data/translations.json），不改内建元数据、不写作品目录。
- 内置种子 data/translations_seed.json 提供已翻译条目；小龙猫连接后可通过 MCP 拉取待翻译内容并写回。
"""
import json
import os
import re
import threading
import time

import config as C
import meta_layout as ML

_LOCK = threading.Lock()
_CACHE = {"path": "", "mtime": 0, "legacy_mtime": 0, "seed_mtime": 0, "data": None}
HERE = os.path.dirname(os.path.abspath(__file__))
SEED = os.path.join(HERE, "data", "translations_seed.json")


def store_path():
    """Translations remain in their app-owned JSON store."""
    p = os.environ.get("CHASEANIME_TRANSLATIONS", "").strip()
    if p:
        return p
    return os.path.join(ML.USER_LAYER_ROOT, ".anifin", "translations.json")


def _legacy_store_path():
    return os.path.join(ML.LOCAL_ROOT, ".anifin", "translations.json")


def _load_file(p):
    try:
        if os.path.isfile(p):
            d = json.load(open(p, encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _merge(a, b):
    out = dict(a or {})
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load():
    p = store_path()
    try:
        sm = os.path.getmtime(SEED) if os.path.isfile(SEED) else 0
        um = os.path.getmtime(p) if os.path.isfile(p) else 0
        legacy_path = _legacy_store_path()
        lm = os.path.getmtime(legacy_path) if os.path.isfile(legacy_path) else 0
        if (_CACHE["data"] is not None and _CACHE["path"] == p and _CACHE["mtime"] == um
                and _CACHE["legacy_mtime"] == lm and _CACHE["seed_mtime"] == sm):
            return _CACHE["data"]
        seed = _load_file(SEED).get("works") or {}
        legacy = _load_file(legacy_path).get("works") or {}
        user = _load_file(p).get("works") or {}
        data = {"works": _merge(_merge(seed, legacy), user)}
        _CACHE.update(path=p, mtime=um, legacy_mtime=lm, seed_mtime=sm, data=data)
        return data
    except Exception:
        return _CACHE.get("data") or {"works": {}}


def save():
    return load()


def get_work(wid):
    return (load().get("works") or {}).get(str(wid)) or {}


def apply_work(w):
    """把翻译覆盖层应用到作品/分集（plots / names）。"""
    if not isinstance(w, dict):
        return w
    tw = get_work(w.get("id"))
    if not tw:
        return w
    # The translation store is user writable and may contain source text from
    # older/imported records. Never let an English source string replace the
    # Chinese catalog text returned by the metadata layer.
    if tw.get("plot") and not is_untranslated(tw["plot"]):
        w["plot"] = tw["plot"]
    if tw.get("title"):
        w["title"] = tw["title"]
    eps_map = {}
    for e in (tw.get("episodes") or []):
        try:
            key = (int(e.get("season") or 1), int(e.get("ep") if e.get("ep") is not None else e.get("episode")))
            eps_map[key] = e
        except Exception:
            continue
    if eps_map and w.get("seasons"):
        for s in w["seasons"]:
            sn = int(s.get("season") or 1)
            for e in (s.get("episodes") or []):
                try:
                    en = int(e.get("ep"))
                except Exception:
                    continue
                ov = eps_map.get((sn, en))
                if not ov:
                    continue
                if ov.get("plot") and not is_untranslated(ov["plot"]):
                    e["plot"] = ov["plot"]
                if ov.get("name"):
                    e["name"] = ov["name"]
    return w


def _xml_cdata(s):
    return str(s or "").replace("]]>", "] ]>")


def _xml_escape(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _replace_tag(xml, tag, value, cdata=False):
    if cdata:
        repl = f"<{tag}><![CDATA[{_xml_cdata(value)}]]></{tag}>"
    else:
        repl = f"<{tag}>{_xml_escape(value)}</{tag}>"
    out, n = re.subn(rf"<{tag}>.*?</{tag}>", lambda _m: repl, xml, flags=re.S)
    if n == 0:
        out = re.sub(r"</(?:tvshow|episodedetails)>", f"  {repl}\n</\\g<0>", out, count=1) if False else out
    return out


def _materialize_local_nfo(wid, tw):
    """把小龙猫/人工翻译同步写入可写 upper 的 NFO 文件，供贡献功能读取。

    翻译覆盖层 JSON 本身仍供界面读取；这里把 title/plot 写进 upper
    backing 的作品/分集 NFO，避免贡献源读取用户追番层（含视频地址）。
    """
    try:
        import library
        work = library.get(ML.META_ROOT, str(wid)) or library.catalog_entry(str(wid))
        if not work or not work.get("path"):
            return
        rel = str(work.get("path")).strip("/")
        view_root = os.path.join(ML.META_ROOT, rel)
        local_root = ML.local_work_root(rel, create=True)
        written = []
        # 作品 NFO
        name = "movie.nfo" if rel.startswith("电影/") else "tvshow.nfo"
        src = os.path.join(local_root, name)
        if not os.path.isfile(src):
            src = os.path.join(view_root, name)
        if os.path.isfile(src):
            try:
                xml = open(src, encoding="utf-8", errors="replace").read()
                if tw.get("title"):
                    xml = _replace_tag(xml, "title", tw["title"])
                if tw.get("plot") and not is_untranslated(tw["plot"]):
                    xml = _replace_tag(xml, "plot", tw["plot"], cdata=True)
                    xml = _replace_tag(xml, "outline", tw["plot"], cdata=True)
                dst = os.path.join(local_root, name)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(xml)
                written.append(dst)
            except OSError:
                pass
        # 分集 NFO
        eps = tw.get("episodes") or []
        if not eps:
            if written:
                try:
                    import jf_refresh
                    jf_refresh.notify_paths(written, reason="translation")
                except Exception:               # noqa: BLE001
                    pass
            return
        for e in eps:
            try:
                sn = int(e.get("season") or 1)
                ep = int(e.get("ep") if e.get("ep") is not None else e.get("episode"))
            except Exception:
                continue
            sdir = f"Season {sn:02d}"
            view_sdir = os.path.join(view_root, sdir)
            local_sdir = os.path.join(local_root, sdir)
            if not os.path.isdir(view_sdir) and not os.path.isdir(local_sdir):
                continue
            pat = re.compile(rf"S{sn:02d}E{ep:02d}.*\.nfo$", re.I)
            cands = []
            for d in (local_sdir, view_sdir):
                if os.path.isdir(d):
                    cands += [f for f in os.listdir(d) if pat.search(f)]
            if not cands:
                continue
            fname = sorted(cands)[0]
            src2 = os.path.join(local_sdir, fname)
            if not os.path.isfile(src2):
                src2 = os.path.join(view_sdir, fname)
            try:
                xml = open(src2, encoding="utf-8", errors="replace").read()
                if e.get("name"):
                    xml = _replace_tag(xml, "title", e["name"])
                if e.get("plot") and not is_untranslated(e["plot"]):
                    xml = _replace_tag(xml, "plot", e["plot"], cdata=True)
                os.makedirs(local_sdir, exist_ok=True)
                dst = os.path.join(local_sdir, fname)
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(xml)
                written.append(dst)
            except OSError:
                continue
        if written:
            try:
                import jf_refresh
                jf_refresh.notify_paths(written, reason="translation")
            except Exception:                   # noqa: BLE001
                pass
    except Exception:
        pass


def save_work(wid, plot=None, episodes=None, title=None, source="assistant"):
    """写入/合并一部作品的翻译（小龙猫/人工）。episodes: [{season?,ep,plot?,name?}]"""
    wid = str(wid or "").strip()
    if not wid:
        return {"ok": False, "error": "缺 work_id"}
    p = store_path()
    with _LOCK:
        cur = _load_file(p)
        works = dict(cur.get("works") or {})
        tw = dict(works.get(wid) or {})
        if title:
            tw["title"] = str(title)
        if plot and not is_untranslated(plot):
            tw["plot"] = str(plot)
        if episodes:
            by = {}
            for e in (tw.get("episodes") or []):
                try:
                    by[(int(e.get("season") or 1), int(e.get("ep") if e.get("ep") is not None else e.get("episode")))] = e
                except Exception:
                    pass
            for e in episodes:
                if not isinstance(e, dict):
                    continue
                try:
                    sn = int(e.get("season") or 1)
                    ep = int(e.get("ep") if e.get("ep") is not None else e.get("episode"))
                except Exception:
                    continue
                item = dict(by.get((sn, ep)) or {"season": sn, "ep": ep})
                if e.get("plot") and not is_untranslated(e["plot"]):
                    item["plot"] = str(e["plot"])
                if e.get("name"):
                    item["name"] = str(e["name"])
                by[(sn, ep)] = item
            tw["episodes"] = sorted(by.values(), key=lambda x: (int(x.get("season") or 1), int(x.get("ep") or 0)))
        tw["updated"] = int(time.time())
        tw["source"] = source
        works[wid] = tw
        cur["works"] = works
        try:
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            tmp = p + ".tmp"
            json.dump(cur, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            os.replace(tmp, p)
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": f"保存翻译失败: {str(e)[:120]}"}
        _CACHE["data"] = None
        try:
            _materialize_local_nfo(wid, tw)
            ML.request_view_reload(wait=False)
        except Exception:
            pass
    try:
        import library
        library.invalidate()
    except Exception:
        pass
    return {"ok": True, "work_id": wid, "work": get_work(wid), "stats": stats()}


def _cjk(s):
    return len(re.findall(r"[\u4e00-\u9fff]", str(s or "")))


def is_untranslated(text):
    s = str(text or "").strip()
    if len(s) < 25:
        return False
    if _cjk(s) >= 8:
        return False
    if "暂无英文版" in s or "暂无简介" in s:
        return False
    return len(re.findall(r"[A-Za-z]", s)) >= 20


def work_missing(w, include_plot=True, include_eps=True, max_eps=40):
    """一部作品里仍需要翻译的 plot / 分集。返回 None 或 {work_id,title,plot?,episodes?}。"""
    if not isinstance(w, dict):
        return None
    out = {"work_id": w.get("id"), "title": w.get("title") or ""}
    plot = str(w.get("plot") or "")
    # 有些简介中文前缀 + 英文正文
    if include_plot and is_untranslated(plot):
        out["plot"] = plot
    eps = []
    if include_eps:
        for s in (w.get("seasons") or []):
            for e in (s.get("episodes") or []):
                p = e.get("plot") or ""
                nm = e.get("name") or ""
                need_p = is_untranslated(p)
                need_n = is_untranslated(nm) and len(nm) >= 12 and bool(re.search(r"[A-Za-z]{4}", nm))
                if need_p or need_n:
                    it = {"season": s.get("season") or 1, "ep": e.get("ep")}
                    if need_p:
                        it["plot"] = p
                    if need_n:
                        it["name"] = nm
                    eps.append(it)
                if len(eps) >= max_eps:
                    break
            if len(eps) >= max_eps:
                break
    if eps:
        out["episodes"] = eps
    if out.get("plot") or out.get("episodes"):
        return out
    return None


def pending(works, wid="", limit_works=8, max_eps=40):
    """从未翻译作品列表中挑待翻译项（供小龙猫逐批翻译）。"""
    items = []
    for w in works:
        if wid and str(w.get("id")) != str(wid):
            continue
        miss = work_missing(w, max_eps=max_eps)
        if miss:
            items.append(miss)
            if not wid and len(items) >= limit_works:
                break
    return items


def stats(works=None):
    if works is None:
        try:
            import library
            works, _ = library.merged(C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
        except Exception:
            works = []
    nw = ne = 0
    for w in works:
        m = work_missing(w, max_eps=100000)
        if not m:
            continue
        if m.get("plot"):
            nw += 1
            ne += 1 if False else 0
        # 尽量按条目计：work plot 和分集都算待翻译项
    for w in works:
        m = work_missing(w, max_eps=100000)
        if not m:
            continue
        if m.get("plot"):
            pass
    # 重算：works_with_plot + episodes
    works_n = 0
    eps_n = 0
    for w in works:
        m = work_missing(w, max_eps=100000)
        if not m:
            continue
        if m.get("plot"):
            works_n += 1
        eps_n += len(m.get("episodes") or [])
    return {"works_pending_plot": works_n, "episodes_pending": eps_n,
            "works_translated": len((load().get("works") or {})), "store": store_path()}
