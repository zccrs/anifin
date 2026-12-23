"""自动检查连载中番剧的在线元数据，把新播出集同步到本地元数据目录。

- 覆盖所有能识别的连载作品（不只当前季度，也不要求用户追番）：最近播出过、或位于近几个季度的作品。
- 优先用 TMDB 网页（有中文简介/分集标题/剧照），失败或无 TMDB id 时回退 Bangumi API。
- 新集写成 nfo + 占位 strm，写入 meta-view（OverlayFS 上层）和已存在的 user_meta 副本；不覆盖已有集。
"""
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import config as C
import library
import meta_layout as ML
import placeholder as PH

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
_STATE_LOCK = threading.Lock()
STATE_PATH = os.path.join(os.path.dirname(os.environ.get("CHASEANIME_CFG", "/data/config.json") or "/data"),
                          "auto_meta_state.json")
_WORK_LOCK = threading.Lock()


def _state_load():
    try:
        d = json.load(open(STATE_PATH, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _state_save(d):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def snapshot():
    return _state_load()


def _http_text(url, timeout=20):
    hdr = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6", "Referer": "https://www.themoviedb.org/"}
    rq = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _http_bytes(url, timeout=20):
    hdr = {"User-Agent": UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6", "Referer": "https://www.themoviedb.org/"}
    rq = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return r.read()


def _strip_tags(x):
    x = re.sub(r"<br\s*/?>", "\n", x or "", flags=re.I)
    x = re.sub(r"<[^>]+>", "", x)
    return html.unescape(x).strip()


def _norm_date(value):
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(value or ""))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def _rating(v):
    try:
        n = float(v or 0) / 10
        return (f"{n:.1f}".rstrip("0").rstrip(".")) if n > 0 else ""
    except Exception:
        return ""


def parse_tmdb_season(html_text, season):
    out = []
    for part in (html_text or "").split('<div class="card" ')[1:]:
        me = re.search(r'data-episode-number="(\d+)"', part)
        if not me:
            continue
        ep = int(me.group(1))
        mt = re.search(r'<div class="episode_title">.*?<h3[^>]*>\s*<a[^>]*>(.*?)</a>', part, re.S)
        mo = re.search(r'<div class="overview">\s*<p>(.*?)</p>', part, re.S)
        md = re.search(r'<span class="date">([^<]*)</span>', part)
        mr = re.search(r'episode_rating_[^>]*>.*?star[^>]*></span>\s*(\d+)', part, re.S)
        img = ""
        for im in re.finditer(r"<img[^>]+>", part):
            tag = im.group(0)
            if "backdrop" not in tag or "no_image_holder" in tag:
                continue
            ms = re.search(r'src="([^"]+)"', tag)
            if not ms:
                continue
            u = ms.group(1).strip()
            if re.match(r"^https://(?:media|image)\.themoviedb\.org/t/p/[^\s\"']+\.(?:jpg|jpeg|png|webp)$", u):
                img = u
                break
        out.append({"season": int(season), "ep": ep,
                    "name": _strip_tags(mt.group(1)) if mt else f"第{ep}集",
                    "plot": _strip_tags(mo.group(1)) if mo else "",
                    "aired": _norm_date(md.group(1)) if md else "",
                    "rating": _rating(mr.group(1)) if mr else "", "img": img})
    d = {x["ep"]: x for x in out}
    return [d[k] for k in sorted(d)]


def _tmdb_fetch(work):
    tid = str(work.get("tmdb") or "").strip()
    if not tid.isdigit():
        return []
    sns = sorted(set(library.season_numbers(work) or [1]) | {1})
    rows = []
    for sn in sns:
        try:
            page = _http_text(f"https://www.themoviedb.org/tv/{tid}/season/{sn}?language=zh-CN")
        except Exception:
            continue
        if 'class="card"' not in page:
            continue
        got = parse_tmdb_season(page, sn)
        if got:
            rows.extend(got)
    return rows


def _bgm_subject_id(work, meta_refresh):
    """TMDB→Bangumi 高置信度唯一映射优先，否则回退带阈值的标题搜索。"""
    try:
        sid, _why = meta_refresh.resolve_bangumi_id(work.get("tmdb"))
    except Exception:
        sid = ""
    if sid:
        try:
            return int(sid)
        except (TypeError, ValueError):
            pass
    title = str(work.get("title") or work.get("name") or "")
    best, score = meta_refresh.match(title, str(work.get("year") or ""))
    if not best or score < 2:
        return None
    return best.get("id")


def _bgm_fetch(work):
    """Bangumi 兜底：只返回分集号/标题/播出日期（无简介/剧照）。"""
    try:
        import bgm
        import meta_refresh
        sid = _bgm_subject_id(work, meta_refresh)
        if not sid:
            return []
        eps = bgm.episodes(sid)
    except Exception:
        return []
    out = []
    for e in eps or []:
        try:
            ep = int(float(e.get("sort") or 50))
        except (TypeError, ValueError):
            continue
        if ep > 50:
            continue
        out.append({"season": int(work.get("seasons", [{}])[0].get("season") or 1), "ep": ep,
                    "name": str(e.get("name") or f"第{ep}集"), "plot": "",
                    "aired": _norm_date(e.get("airdate")), "rating": "", "img": ""})
    return out


def _ep_rows(work):
    rows = []
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        eps = s.get("episodes")
        if eps is None:
            eps = []
            for x in s.get("eps") or []:
                if isinstance(x, dict):
                    eps.append(x)
                elif isinstance(x, (list, tuple)) and len(x) >= 2:
                    eps.append({"ep": x[0], "name": x[1]})
        sn = int(s.get("season") or 1)
        for e in eps:
            if isinstance(e, dict):
                rows.append({"sn": sn, "ep": int(e.get("ep") or 0),
                             "name": str(e.get("name") or ""),
                             "aired": _norm_date(e.get("aired")), "raw": e})
    return rows


def _latest_date(rows):
    ds = [r["aired"] for r in rows if r.get("aired")]
    return max(ds) if ds else ""


def _recent_quarters(today, n=4):
    y, m = int(today[:4]), int(today[5:7])
    idx = (y * 4) + (0 if m <= 3 else 1 if m <= 6 else 2 if m <= 9 else 3)
    out = []
    for i in range(n):
        v = idx - i
        yy, q = divmod(v, 4)
        out.append(f"{yy}年-{('冬季番', '春季番', '夏季番', '秋季番')[q]}")
    return out


def is_candidate(work, today, recent_days=60):
    rows = _ep_rows(work)
    latest = _latest_date(rows)
    if latest:
        y, m, d = (int(x) for x in today.split("-"))
        ly, lm, ld = (int(x) for x in latest.split("-"))
        import datetime
        delta = (datetime.date(y, m, d) - datetime.date(ly, lm, ld)).days
        if 0 <= delta <= int(recent_days):
            return True
    qs = library.work_quarters(work)
    recent = _recent_quarters(today, 4)
    return any(q in recent for q in qs)


def _sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', "_", str(name or "")).strip()[:150] or "未命名"


def _write_episode(root, work, sn, ep, item, cfg, save_thumb=True):
    root = str(root)
    if not root or not os.path.isdir(root):
        return []
    sdir = os.path.join(root, f"Season {int(sn):02d}")
    os.makedirs(sdir, exist_ok=True)
    base = _sanitize(work.get("title") or "未命名") + f" - S{int(sn):02d}E{int(ep):02d}"
    nfo = os.path.join(sdir, base + ".nfo")
    strm = os.path.join(sdir, base + ".strm")
    made = []
    if not os.path.exists(nfo):
        body = ('<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<episodedetails>\n'
                f'  <plot>{html.escape(str(item.get("plot") or ""))}</plot>\n'
                f'  <title>{html.escape(str(item.get("name") or ""))}</title>\n'
                f'  <rating>{html.escape(str(item.get("rating") or ""))}</rating>\n'
                f'  <year>{html.escape(str(work.get("year") or ""))}</year>\n'
                f'  <showtitle>{html.escape(str(work.get("title") or ""))}</showtitle>\n'
                f'  <episode>{int(ep)}</episode>\n  <season>{int(sn)}</season>\n'
                f'  <aired>{html.escape(str(item.get("aired") or ""))}</aired>\n'
                '  <fileinfo><streamdetails /></fileinfo>\n</episodedetails>\n')
        with open(nfo, "w", encoding="utf-8") as f:
            f.write(body)
        made.append(nfo)
    if not os.path.exists(strm):
        try:
            url = PH.make_url(cfg, work.get("id") or "", sn, ep)
        except Exception:
            import placeholder as _PH
            url = _PH.make_url(cfg, work.get("id") or "", sn, ep)
        with open(strm, "w", encoding="utf-8") as f:
            f.write(url)
        made.append(strm)
    if save_thumb and item.get("img"):
        tpath = os.path.join(sdir, base + "-thumb.jpg")
        if not os.path.exists(tpath):
            try:
                raw = _http_bytes(item["img"])
                if len(raw) > 300:
                    with open(tpath, "wb") as f:
                        f.write(raw)
                    made.append(tpath)
            except Exception:
                pass
    return made


def sync_work(work, cfg, today=None, log=None, save_thumb=True):
    """检查一部作品，必要时写入新集元数据；返回新增集数。"""
    today = today or time.strftime("%Y-%m-%d")
    rows = _ep_rows(work)
    if not rows:
        return 0
    latest = _latest_date(rows)
    if not latest:
        return 0
    src = _tmdb_fetch(work)
    if not src:
        src = _bgm_fetch(work)
    if not src:
        return 0
    # 已有日期或 (season,ep) 集合
    have_dates = {r["aired"] for r in rows if r.get("aired")}
    have_keys = {(r["sn"], r["ep"]) for r in rows}
    matched = {}
    for x in src:
        for r in rows:
            if r.get("aired") and r["aired"] == x.get("aired"):
                matched[(x["season"], x["ep"])] = (r["sn"], r["ep"])
                break
    # 新增：源数据中晚于本地最后日期、且已播出的集
    new_rows = [x for x in src if x.get("aired") and latest < x["aired"] <= today
                and x["aired"] not in have_dates]
    if not new_rows:
        return 0
    new_rows.sort(key=lambda x: (x["season"], x["ep"]))
    roots = []
    rel = str(work.get("path") or "")
    # 自动补集属于“本地自更新层”，直接写 backing 目录（绕开合并视图，
    # 不进入用户追番层，也不会覆盖用户下载写入的 strm/NFO）。
    view_root = os.path.join(ML.META_ROOT, rel) if rel else ""
    if view_root and os.path.isdir(view_root):
        try:
            local_root = ML.local_work_root(rel, create=True)
            if local_root and os.path.realpath(local_root) not in [os.path.realpath(x) for x in roots]:
                roots.append(local_root)
        except OSError:
            pass
    if not roots:
        return 0
    added = 0
    # 按源顺序确定目标本地季号/集号
    all_src = sorted(src, key=lambda x: (x["season"], x["ep"]))
    last_sn = max([r["sn"] for r in rows] or [1])
    last_ep_by_sn = {}
    for r in rows:
        last_ep_by_sn[r["sn"]] = max(last_ep_by_sn.get(r["sn"], 0), r["ep"])
    taken_keys = set(have_keys)
    for x in new_rows:
        idx = next((i for i, y in enumerate(all_src)
                    if (y["season"], y["ep"]) == (x["season"], x["ep"])), -1)
        target = None
        for j in range(idx - 1, -1, -1):
            prev = all_src[j]
            m = matched.get((prev["season"], prev["ep"]))
            if m:
                target = (m[0], m[1] + (idx - j))
                break
        if not target:
            # 没有前序匹配：沿用该源季对应的本地季（若有），否则最后一季
            same = [m for (ss, _), m in matched.items() if ss == x["season"]]
            sn_t = same[-1][0] if same else last_sn
            target = (sn_t, last_ep_by_sn.get(sn_t, 0) + 1)
        sn, ep = target
        if (sn, ep) in taken_keys:
            # 冲突时向后顺延
            while (sn, ep) in taken_keys:
                ep += 1
        taken_keys.add((sn, ep))
        last_ep_by_sn[sn] = max(last_ep_by_sn.get(sn, 0), ep)
        made_any = []
        for rp in roots:
            made_any.extend(_write_episode(rp, work, sn, ep, x, cfg, save_thumb=save_thumb))
        if made_any:
            added += 1
            # 同步更新内存中的 work，便于连续多集映射
            s = next((ss for ss in work.get("seasons") or [] if int(ss.get("season") or 1) == sn), None)
            if s is None:
                s = {"season": sn, "episodes": []}
                work.setdefault("seasons", []).append(s)
            s.setdefault("episodes", []).append({"ep": ep, "name": x.get("name"), "plot": x.get("plot"),
                                                "aired": x.get("aired"), "rating": x.get("rating"),
                                                "thumb": ""})
            rows.append({"sn": sn, "ep": ep, "name": x.get("name"), "aired": x.get("aired")})
            have_dates.add(x.get("aired"))
            if log:
                log(f"元数据自动更新：{work.get('title')} S{sn:02d}E{ep:02d}（{x.get('aired')}）")
    if added:
        # 单部测试/直接 caller：写入本地层 backing 后标记库缓存失效；
        # 批量 run_once 会在全部写完后统一重挂载一次视图。
        try:
            library.invalidate()
        except Exception:
            pass
    return added


def run_once(cfg=None, log=None, workers=4, recent_days=60, save_thumb=True):
    cfg = cfg or C.load()
    if not (cfg.get("auto_meta") or {}).get("enabled", True):
        return {"ok": True, "skipped": True, "added": 0}
    today = time.strftime("%Y-%m-%d")
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        works, _ = library.merged(meta_dir)
    except Exception:
        works = library.catalog()
    # 本地刷新与在线协作任务保持同一份“在播/未完结”清单，不再按近4季度猜测。
    airing_ids = None
    for af in (os.path.join(ML.BUILTIN_ROOT, "airing.json"),
               os.path.join(ML.META_ROOT, "airing.json"),
               os.environ.get("CHASEANIME_AIRING_FILE", "")):
        if af and os.path.isfile(af):
            try:
                airing_ids = {str(x.get("id")) for x in (json.load(open(af, encoding="utf-8")).get("works") or [])}
                break
            except Exception:
                pass
    if airing_ids is not None:
        cand = [w for w in works if str(w.get("id")) in airing_ids]
    else:
        cand = [w for w in works if is_candidate(w, today, recent_days)]
    added_total = 0
    errors = []
    checked = 0

    def task(w):
        try:
            return w, sync_work(w, cfg, today=today, log=log, save_thumb=save_thumb), ""
        except Exception as exc:                 # noqa: BLE001
            return w, 0, str(exc)[:120]

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        for w, n, err in ex.map(task, cand):
            checked += 1
            added_total += n or 0
            if err:
                errors.append((w.get("title"), err))
    if added_total:
        # 写入本地自更新层 backing 后重挂载 OverlayFS，让合并视图立即看到新集。
        ML.request_view_reload(wait=True, log=log)
        try:
            library.invalidate()
        except Exception:
            pass
    if added_total:
        try:
            marker = os.path.join(os.path.dirname(STATE_PATH), "meta_changed.marker")
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(int(time.time())))
        except Exception:
            pass
    with _STATE_LOCK:
        st = _state_load()
        st.update(last_run=int(time.time()), last_day=today, checked=checked,
                  added=added_total, candidates=len(cand),
                  errors=errors[:20], updated_at=time.strftime("%F %T"))
        _state_save(st)
    if log:
        log(f"元数据自动检查完成：候选 {len(cand)} 部，新增 {added_total} 集" +
            (f"，失败 {len(errors)} 部" if errors else ""))
    return {"ok": True, "checked": checked, "candidates": len(cand), "added": added_total,
            "errors": errors[:20], "last_day": today}


def loop(log=None, stop_event=None):
    """后台循环：启动后延迟一段时间执行首次检查，之后按配置间隔运行。"""
    initial = float(os.environ.get("CHASEANIME_AUTO_META_INITIAL_DELAY") or 45)
    if stop_event:
        stop_event.wait(initial)
    else:
        time.sleep(initial)
    while True:
        try:
            cfg = C.load()
            ms = cfg.get("meta_sync") or {}
            if str(ms.get("mode") or "local") == "git":
                # Git 仓库模式：元数据由 meta_git 增量同步，本地自动检查模式停用。
                pass
            elif (cfg.get("auto_meta") or {}).get("enabled", True):
                r = run_once(cfg, log=log, workers=4)
                if r.get("added"):
                    jf = cfg.get("jellyfin") or {}
                    if jf.get("url") and jf.get("api_key"):
                        try:
                            import jelly
                            jelly.refresh_all(jf["url"], jf["api_key"])
                        except Exception:
                            pass
        except Exception as exc:                 # noqa: BLE001
            if log:
                log(f"元数据自动检查异常：{str(exc)[:160]}")
        cfg = C.load()
        iv = int(((cfg.get("auto_meta") or {}).get("interval_minutes") or 180)) * 60
        iv = max(300, iv)
        if stop_event:
            if stop_event.wait(iv):
                break
        else:
            time.sleep(iv)
