"""未下载分集的动态占位视频流。

元数据里的占位 .strm 指向 `/v/placeholder/<work_id>/S01E01` 或 `.../movie`。
播放请求到达时：
- 已有真实视频/.strm → 302 到真实播放地址；
- 正在追番/下载 → 返回带当前进度的动态短视频；
- 未加入喜爱 → 触发单集试看下载，并返回提示短片。
"""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid

import config as C
import meta_layout as ML
import library
import timing

PREFIX = "/v/placeholder/"
_RE = re.compile(r"^/v/placeholder/([0-9a-fA-F]{6,24})/(?:S(\d+)E(\d+)|movie)(?:\.mp4)?/?$")
_HLS_RE = re.compile(r"^/v/placeholder/([0-9a-fA-F]{6,24})/(?:S(\d+)E(\d+)|movie)/hls/(ph|real|sub)/(\d+)\.(ts|vtt)$")
_HLS_SEG_DURATION = 1.0
_HLS_FRAME_RATE = 24
_HLS_INITIAL_SEGMENTS = 2
_HLS_MAX_PLACEHOLDER_SEGMENTS = 7200
_HLS_TTL = 4 * 3600
_HLS_SPINNER_CACHE_VERSION = "hls-ph-spinner-v5"
_WAIT_SUBTITLE_MAX_SECONDS = _HLS_TTL
_WAIT_SUBTITLE_MAX_SESSIONS = 256
_HLS_REAL_TIMEOUT = 1800
_HLS_ENDLIST_GRACE = 5.0
_HLS_SESSIONS = {}
_HLS_LOCK = threading.Lock()
_HLS_CACHE_LOCK = threading.Lock()
_HLS_DIR_CLEAN_AT = 0.0
_HLS_DIR_CLEAN_INTERVAL = 600.0
_HLS_PROGRESS_STEP = 10
_HLS_PROGRESS_BUCKETS = tuple(range(0, 101, _HLS_PROGRESS_STEP))
_HLS_PREWARMED_NAMES = set()
_HLS_PREWARM_LOCK = threading.Lock()
_HLS_PREWARM_STARTED = False
_HLS_PREWARM_DONE = threading.Event()
_CACHE_LOCK = threading.Lock()
_TRIGGER_LOCK = threading.Lock()
_TRIGGERED = {}
_ACTIVE_CLIPS = {}
_WAIT_SUBTITLE_SESSIONS = {}
_WAIT_SUBTITLE_LOCK = threading.Lock()
_PROMPT_WORK_SLOTS = threading.BoundedSemaphore(8)


def stream_base(cfg=None):
    cfg = cfg if cfg is not None else C.load()
    return C.stream_base(cfg)


def make_url(cfg, wid, season=1, episode=1, movie=False):
    tail = "movie" if movie else "S%02dE%02d" % (max(1, int(season)), max(1, int(episode)))
    return "%s/v/placeholder/%s/%s" % (stream_base(cfg), wid, tail)


def parse_path(path):
    u = urllib.parse.urlsplit(str(path or ""))
    m = _RE.match(u.path)
    if not m:
        return None
    wid, season, ep = m.group(1).lower(), m.group(2), m.group(3)
    if season is None:
        return {"work_id": wid, "movie": True, "season": 1, "episode": 1}
    return {"work_id": wid, "movie": False, "season": int(season), "episode": int(ep)}


def parse_hls_path(path):
    """Parse HLS media segment paths (manifest keeps the existing placeholder URL)."""
    u = urllib.parse.urlsplit(str(path or ""))
    m = _HLS_RE.match(u.path)
    if not m:
        return None
    wid, season, ep = m.group(1).lower(), m.group(2), m.group(3)
    kind, index = m.group(4), int(m.group(5))
    ext = m.group(6)
    if (kind == "sub") != (ext == "vtt"):
        return None
    if season is None:
        return {"work_id": wid, "movie": True, "season": 1, "episode": 1,
                "kind": kind, "index": index}
    return {"work_id": wid, "movie": False, "season": int(season),
            "episode": int(ep), "kind": kind, "index": index}


def is_placeholder_url(text):
    text = str(text or "").strip()
    if "/v/placeholder/" not in text:
        return False
    try:
        return bool(parse_path(text))
    except Exception:
        return False


def is_placeholder_file(path):
    try:
        with open(path, "rb") as fh:
            data = fh.read(512)
        return is_placeholder_url(data.decode("utf-8", "ignore"))
    except OSError:
        return False


def _meta_dir(cfg):
    return cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT


def _episode_name(work, season, ep):
    for s in work.get("seasons") or []:
        if int(s.get("season") or 0) != int(season):
            continue
        for e in s.get("episodes") or s.get("eps") or []:
            if isinstance(e, dict) and int(e.get("ep") or 0) == int(ep):
                return str(e.get("name") or "")
    return ""


def episode_from_name(name, season=None):
    """从文件名解析集号，兼容 SxxExx 与 `番名 - 01` / `EP01` / `第1集`。"""
    stem = os.path.splitext(str(name or ""))[0]
    m = re.search(r"S(\d{1,2})E(\d{1,4})", stem, re.I)
    if m:
        if season is not None and int(m.group(1)) != int(season):
            return None
        return int(m.group(2))
    m = re.search(r"第\s*(\d{1,4})\s*[话集話]", stem)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[\s._\-])E(?:P)?\.?\s*(\d{1,4})(?=$|[\s._\-\]\)\[])",
                  stem, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"[-–—]\s*(\d{1,4})(?=\s*(?:[\[【\(（]|\.|$))", stem)
    if m:
        return int(m.group(1))
    return None


def _find_real_url(cfg, work, season, ep, movie=False, trace=None):
    """兼容旧接口：委托统一 VideoManager 解析真实 .strm 播放地址。"""
    import video_manager
    trace = trace or uuid.uuid4().hex[:12]
    return timing.timed(trace, "find_real_url", lambda: video_manager.VideoManager(cfg).find_real_url(
        work, season, ep, movie=movie))


def _task_progress(task):
    if not isinstance(task, dict):
        return ""
    if task.get("progress_text"):
        return str(task["progress_text"])
    p = task.get("progress")
    try:
        p = int(p) if p is not None else None
    except (TypeError, ValueError):
        p = None
    if task.get("cloud_destination") or task.get("quark_destination"):
        label = "夸克离线下载" if task.get("quark_destination") or str(task.get("storage_type") or "") == "quark" else "115 离线下载"
        return ((label + " %d%%") % (p if p is not None else 0))
    if task.get("downloader_id"):
        return ("懒猫下载器下载 %d%%" % (p if p is not None else 0))
    return "等待开始下载（0%）"


def _trigger_engine(cfg, log=None, follow_check=True, work_id=None, season=None):
    with _TRIGGER_LOCK:
        now = time.time()
        if now - _TRIGGERED.get("engine", 0) < 5:
            return
        _TRIGGERED["engine"] = now
    try:
        import event_checker
        event_checker.download_requested(
            "placeholder", work_id=work_id or "", season=season,
            follow_check=bool(follow_check), playback_only=not bool(follow_check))
    except Exception:
        pass


def status_for(cfg, wid, season=1, ep=1, movie=False, resolve_real=True, trace=None):
    work = library.catalog_entry(wid) or library.get(_meta_dir(cfg), wid)
    if not work:
        return {"ok": False, "error": "找不到作品", "text": "找不到对应的番剧信息"}
    title = str(work.get("title") or wid)
    real = _find_real_url(cfg, work, season, ep, movie=movie, trace=trace) if resolve_real else ""
    if real:
        return {"ok": True, "real_url": real, "title": title}
    epname = _episode_name(work, season, ep)
    ep_label = "本片" if movie else ("第 %d 集" % int(ep))
    if epname:
        ep_label += "「%s」" % epname[:24]
    tasks = cfg.get("tasks") or []
    task = None
    fallback_task = None
    for t in tasks:
        if str(t.get("work")) != str(wid):
            continue
        if movie:
            if not t.get("trial"):
                task = t
                break
            if task is None:
                task = t
            continue
        if str(t.get("ep")) != str(ep):
            continue
        if str(t.get("season") or 1) == str(season or 1):
            task = t
            break
        if fallback_task is None:
            fallback_task = t
    if task is None:
        task = fallback_task
    follows = cfg.get("follow") or []
    followed = any(str(f.get("id")) == str(wid) for f in follows)
    trial_done = False
    if task:
        state = _task_progress(task)
        if task.get("error"):
            state += "（" + str(task.get("error"))[:60] + "）"
        lines = ["《%s》%s" % (title, ep_label), state,
                 "播放历史季度将下载第 %d 季整季" % int(season or 1) if followed else "正在为你试看下载这一集",
                 "当前是动态生成的视频流提示；下载完成后重新点击播放即可播放正片",
                 "本画面是下载前提示，并非正片；下载完成后请退出并重新点击本集播放（重新进入会直接播放已下载正片）",
                 "想看完整系列并自动追番，可把视频标记为喜爱，或在 Anifin 加入追番（两种方式一样）"]
        if followed:
            lines.append("可在 Anifin 查看整季下载进度")
        return {"ok": True, "text": "\n".join(lines), "task": task, "followed": followed}
    if followed:
        lines = ["《%s》%s" % (title, ep_label),
                 "该作品已加入追番，正在准备下载第 %d 季整季" % int(season or 1),
                 "播放历史季度会自动触发整季全部剧集下载",
                 "请稍候，下载完成后重新点击播放",
                 "也可打开 Anifin 查看下载进度"]
        season_tasks = [t for t in tasks if str(t.get("work")) == str(wid)
                        and (movie or str(t.get("season") or 1) == str(season or 1))]
        if season_tasks:
            states = []
            for t in season_tasks[:3]:
                ee = int(t.get("ep") or 0)
                st = _task_progress(t)
                states.append(("第%d集 " % ee if ee else "") + st)
            lines.insert(1, "本季下载任务 %d 个：%s%s" % (
                len(season_tasks), "、".join(states),
                " 等" if len(season_tasks) > 3 else ""))
        return {"ok": True, "text": "\n".join(lines), "followed": True}
    key = "%s:%s:%s" % (wid, season, ep)
    started = float((cfg.get("playback_trials") or {}).get(key) or 0)
    perr = (cfg.get("playback_errors") or {}).get(key) or {}
    if perr.get("error"):
        lines = ["《%s》%s" % (title, ep_label),
                 "试看下载未能开始：" + str(perr.get("error"))[:80],
                 "当前播放的是动态生成的视频流提示，不是正片；请稍后重新点击播放",
                 "也可把视频标记为喜爱，或在 Anifin 加入追番"]
        return {"ok": True, "text": "\n".join(lines), "followed": False, "error": str(perr.get("error"))[:120]}
    elif started:
        lines = ["《%s》%s" % (title, ep_label),
                 "已提交单集试看下载，正在等待开始",
                 "本次只会下载当前这一集用于试看",
                 "本画面是下载前提示，并非正片；下载完成后请退出并重新点击本集播放",
                 "想看完整系列并自动追番，可把视频标记为喜爱，或在 Anifin 加入追番"]
    else:
        lines = ["《%s》%s" % (title, ep_label),
                 "尚未下载",
                 "请重新点击播放，将开始单集试看下载",
                 "想看完整系列并自动追番，可把视频标记为喜爱，或在 Anifin 加入追番"]
    return {"ok": True, "text": "\n".join(lines), "followed": False}


def _work_by_rel(rel):
    rel = str(rel or "").strip()
    if not rel:
        return None
    best = None
    for w in library.catalog():
        p = str(w.get("path") or "")
        if p and (rel == p or rel.startswith(p + "/")):
            if best is None or len(p) > len(str(best.get("path") or "")):
                best = w
    return best


def on_playback(item_id, user_id=""):
    """由 jfproxy 在客户端发起 PlaybackInfo/stream 时调用：按需排队试看或触发追番下载。"""
    import jelly
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not url or not key:
        return {"ok": False}
    try:
        item = jelly.item_with_path(url, key, item_id, user_id) or {}
    except Exception:
        return {"ok": False}
    path = str(item.get("Path") or "")
    rel = ""
    for prefix in ("/media/anif/meta-view/", "/media/anif/meta/", "/media/anif/user_meta/",
                   "/media/anif/builtin_meta/", "/media/anif/quarter-library/"):
        if path.startswith(prefix):
            rel = path[len(prefix):]
            if "quarter-library" in prefix:
                try:
                    import jf_libraries
                    rel = jf_libraries.quarter_rel_to_real(rel)
                except Exception:
                    pass
            break
    if not rel:
        return {"ok": True, "ignored": True}
    work = _work_by_rel(rel)
    if not work:
        return {"ok": True, "ignored": True}
    wid = str(work.get("id") or "")
    movie = str(work.get("library") or "") == "电影"
    season = int(item.get("ParentIndexNumber") or 0) or 0
    ep = int(item.get("IndexNumber") or 0) or 0
    if not movie:
        if season < 1 or ep < 1:
            m = re.search(r"S(\d+)E(\d+)", os.path.basename(path), re.I)
            if m:
                season = int(m.group(1)); ep = int(m.group(2))
        if season < 1:
            season = 1
        if ep < 1:
            return {"ok": True, "ignored": True}
    else:
        season, ep = 1, 1
    return _queue_playback(work, season, ep, movie)


def on_placeholder_playback(path):
    """A signed direct-play URL can be opened without a PlaybackInfo request."""
    parsed = parse_path(path)
    if not parsed:
        return {"ok": False}
    work = library.catalog_entry(parsed["work_id"])
    if not work:
        return {"ok": False}
    return _queue_playback(work, parsed["season"], parsed["episode"], parsed["movie"])


def _queue_playback(work, season, ep, movie=False, trace=None):
    trace = trace or uuid.uuid4().hex[:12]
    cfg = timing.timed(trace, "config_load", C.load)
    wid = str(work.get("id") or "")
    if _find_real_url(cfg, work, season, ep, movie=movie, trace=trace):
        return {"ok": True, "real": True}
    import video_events
    video_events.request_playback(wid, season, ep)
    follows = cfg.get("follow") or []
    followed = any(str(f.get("id")) == str(wid) for f in follows)
    if followed:
        try:
            cur = timing.timed(trace, "config_load", C.load)
            fs = list(cur.get("follow") or [])
            f = next((x for x in fs if str(x.get("id") or "") == wid), None)
            if f is not None:
                ss = []
                for x in f.get("seasons") or []:
                    try:
                        ss.append(int(x))
                    except (TypeError, ValueError):
                        pass
                if int(season) not in ss:
                    ss.append(int(season))
                f["seasons"] = sorted(set(ss))
                sb = f.get("season_baselines") if isinstance(f.get("season_baselines"), dict) else {}
                sb[str(int(season))] = 0
                f["season_baselines"] = sb
                C.patch({"follow": fs})
                print(f"[placeholder] 追番作品 {wid} 播放历史第{season}季，已加入整季下载队列", flush=True)
        except Exception as exc:                    # noqa: BLE001
            print("[placeholder] 追番整季入队失败: %s" % str(exc)[:120], flush=True)
        _trigger_engine(timing.timed(trace, "config_load", C.load), work_id=wid, season=season)
        return {"ok": True, "followed": True, "whole_season": True, "season": int(season)}
    tkey = "%s:%s:%s" % (wid, season, ep)
    try:
        errs = dict(timing.timed(trace, "config_load", C.load).get("playback_errors") or {})
        if errs.pop(tkey, None) is not None:
            C.patch({"playback_errors": errs})
    except Exception:
        pass
    with _TRIGGER_LOCK:
        # Requests can load stale snapshots before taking this lock. Re-read
        # while serialized so one click persists the throttle before others check.
        try:
            latest = timing.timed(trace, "config_load", C.load)
            if isinstance(latest, dict):
                cfg = latest
        except Exception:
            pass
        now = time.time()
        last = float((cfg.get("playback_trials") or {}).get(tkey) or 0)
        if now - last < 60:
            return {"ok": True, "throttled": True}
        trials = dict(cfg.get("playback_trials") or {})
        trials[tkey] = now
        trials = dict(list(trials.items())[-100:])
        try:
            C.patch({"playback_trials": trials})
        except Exception:
            pass
    try:
        import video_manager
        res = video_manager.VideoManager(timing.timed(trace, "config_load", C.load)).enqueue_trial_episode(wid, season, ep)
        if res.get("ok"):
            try:
                errs = dict(timing.timed(trace, "config_load", C.load).get("playback_errors") or {})
                if errs.pop(tkey, None) is not None:
                    C.patch({"playback_errors": errs})
            except Exception:
                pass
            _trigger_engine(cfg, follow_check=False, work_id=wid, season=season)
        else:
            err = str(res.get("error") or "下载任务创建失败")
            print("[placeholder] 试看下载创建失败 %s: %s" % (tkey, err), flush=True)
            try:
                errs = dict(timing.timed(trace, "config_load", C.load).get("playback_errors") or {})
                errs[tkey] = {"error": err[:160], "at": int(time.time())}
                errs = dict(list(errs.items())[-100:])
                cur = dict(timing.timed(trace, "config_load", C.load).get("playback_trials") or {})
                cur.pop(tkey, None)
                C.patch({"playback_errors": errs, "playback_trials": cur})
                _record_trial_failure(wid, season, ep, err, str(work.get("title") or ""))
                import video_events
                video_events.notify()
            except Exception:
                pass
        return res
    except Exception as exc:
        err = str(exc)[:160]
        print("[placeholder] 试看下载异常 %s: %s" % (tkey, err), flush=True)
        try:
            errs = dict(timing.timed(trace, "config_load", C.load).get("playback_errors") or {})
            errs[tkey] = {"error": err, "at": int(time.time())}
            errs = dict(list(errs.items())[-100:])
            cur = dict(timing.timed(trace, "config_load", C.load).get("playback_trials") or {})
            cur.pop(tkey, None)
            C.patch({"playback_errors": errs, "playback_trials": cur})
            _record_trial_failure(wid, season, ep, err, str(work.get("title") or ""))
            import video_events
            video_events.notify()
        except Exception:
            pass
        return {"ok": False, "error": err}


def _record_trial_failure(wid, season, ep, err, title=""):
    """把试看/播放触发下载的失败写进下载历史，避免下载页完全没有反馈。"""
    try:
        cur = C.load()
        hist = list(cur.get("history") or [])
        now = int(time.time())
        if hist:
            last = hist[-1] or {}
            if (str(last.get("work") or "") == str(wid)
                    and str(last.get("ep") or "") == str(ep)
                    and str(last.get("status") or "") == "failed"
                    and str(last.get("error") or "") == str(err)[:160]
                    and now - int(last.get("at") or 0) < 600):
                return
        hist.append({"status": "failed", "title": title or wid, "work": str(wid),
                     "season": int(season), "ep": int(ep), "trial": True,
                     "error": str(err)[:160], "at": now})
        del hist[:-300]
        C.patch({"history": hist})
    except Exception:
        pass


# ---------------- 动态短视频 ----------------
def _find_ffmpeg():
    p = os.environ.get("ANIFIN_FFMPEG", "").strip()
    if p and os.path.isfile(p):
        return p
    base = "/data/.anifin-jellyfin-runtime"
    try:
        for name in sorted(os.listdir(base)):
            cand = os.path.join(base, name, "ffmpeg", "ffmpeg")
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    except OSError:
        pass
    return shutil.which("ffmpeg") or ""


def _find_ffprobe(ff=""):
    p = os.environ.get("ANIFIN_FFPROBE", "").strip()
    if p and os.path.isfile(p) and os.access(p, os.X_OK):
        return p
    if ff:
        sibling = os.path.join(os.path.dirname(os.path.abspath(ff)), "ffprobe")
        if os.path.isfile(sibling) and os.access(sibling, os.X_OK):
            return sibling
    return shutil.which("ffprobe") or ""


def _find_font():
    p = os.environ.get("ANIFIN_FONT", "").strip()
    if p and os.path.isfile(p):
        return p
    base = "/data/.anifin-jellyfin-runtime"
    try:
        for name in sorted(os.listdir(base)):
            root = os.path.join(base, name, "fonts")
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    if f.lower().endswith((".ttf", ".otf", ".ttc")) and "cjk" in f.lower():
                        return os.path.join(dirpath, f)
    except OSError:
        pass
    for cand in ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                 "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.isfile(cand):
            return cand
    return ""


def _ffmpeg_env(ff):
    """FFmpeg 运行环境：内置 jellyfin-ffmpeg 需要它自己的共享库目录。"""
    env = os.environ.copy()
    ff_dir = os.path.dirname(os.path.abspath(ff))
    if os.path.basename(ff_dir) == "ffmpeg":
        runtime = os.path.dirname(ff_dir)
        lib = os.path.join(runtime, "lib")
        if os.path.isdir(lib):
            cur = env.get("LD_LIBRARY_PATH") or ""
            parts = [p for p in cur.split(os.pathsep) if p]
            if lib not in parts:
                env["LD_LIBRARY_PATH"] = os.pathsep.join([lib] + parts) if parts else lib
            fonts_conf = os.path.join(runtime, "fonts.conf")
            if os.path.isfile(fonts_conf):
                env.setdefault("FONTCONFIG_FILE", fonts_conf)
    return env


def _cache_dir():
    d = os.environ.get("ANIFIN_PLACEHOLDER_CACHE", "").strip()
    if not d:
        d = "/data/placeholder-cache" if os.path.isdir("/data") and os.access("/data", os.W_OK) else os.path.join(tempfile.gettempdir(), "anifin-placeholder-cache")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = os.path.join(tempfile.gettempdir(), "anifin-placeholder-cache")
        os.makedirs(d, exist_ok=True)
    return d


def _stable_clip_text(text):
    """把会频繁变化的下载进度文字收敛为固定文案，避免提示视频反复重生成。"""
    lines = []
    for line in str(text or "").splitlines():
        if "下载" in line:
            # Keep progress percentages visible in the subtitle rendition.
            line = re.sub(r"（\s*(\d{1,3})\s*%）", r"（\1%）", line)
        lines.append(line)
    return "\n".join(lines)


def _wrap(text, width=20):
    out = []
    for line in str(text).splitlines():
        line = line.strip()
        if not line:
            continue
        while len(line) > width:
            out.append(line[:width])
            line = line[width:]
        if line:
            out.append(line)
    return "\n".join(out[:8])


def make_clip(text, cache_dir=None):
    text = _wrap(_stable_clip_text(text))
    cdir = cache_dir or _cache_dir()
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()
    out = os.path.join(cdir, key + ".mp4")
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        return out
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    font = _find_font()
    with _CACHE_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 1000:
            return out
        txt = os.path.join(cdir, key + ".txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        esc = lambda s: s.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
        filt = "drawtext=textfile='%s':expansion=none:fontcolor=white:fontsize=22:line_spacing=10:x=(w-text_w)/2:y=(h-text_h)/2" % esc(txt)
        if font:
            filt = "drawtext=fontfile='%s':" % esc(font) + filt.split("drawtext=", 1)[1]
        tmp = out + ".tmp.mp4"
        cmds = [
            [ff, "-y", "-f", "lavfi", "-i", "color=c=0x0f172a:s=640x360:d=6", "-vf", filt,
             "-r", "24", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", "-t", "6", tmp],
            [ff, "-y", "-f", "lavfi", "-i", "color=c=0x0f172a:s=640x360:d=6", "-vf", filt,
             "-r", "24", "-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p", "-t", "6", tmp],
        ]
        env = _ffmpeg_env(ff)
        for cmd in cmds:
            try:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=40, check=True, env=env)
                if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
                    os.replace(tmp, out)
                    try:
                        os.unlink(txt)
                    except OSError:
                        pass
                    return out
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return ""


PLACEHOLDER_SECONDS = 4 * 3600
_LONG_CLIP_FPS = "1/30"
_LONG_CLIP_GOP = 30


def _long_clip_seconds():
    raw = os.environ.get("ANIFIN_PLACEHOLDER_SECONDS", "").strip()
    try:
        v = int(raw) if raw else PLACEHOLDER_SECONDS
    except ValueError:
        v = PLACEHOLDER_SECONDS
    return max(600, min(v, 24 * 3600))


def make_long_clip(text, cache_dir=None):
    """生成一个超长（默认 4 小时）且带当前下载状态的占位视频。

    静态画面按 1/30 fps 编码（4 小时共 480 帧），编码约 0.1 秒、文件几十 KB；
    降低帧率不改变静态画面观感，时长仍向播放器/媒体服务器报告 4 小时，
    避免播放完短片后自动跳到下一集并误触发下一集下载。
    """
    text = _wrap(_stable_clip_text(text))
    seconds = _long_clip_seconds()
    cdir = cache_dir or _cache_dir()
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha1((text + "\n" + str(seconds)).encode("utf-8")).hexdigest()
    out = os.path.join(cdir, "long-" + key + "-%d.mp4" % seconds)
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        return out
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    font = _find_font()
    with _CACHE_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 1000:
            return out
        txt = os.path.join(cdir, "long-" + key + ".txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write(text)
        esc = lambda s: s.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
        filt = "drawtext=textfile='%s':expansion=none:fontcolor=white:fontsize=22:line_spacing=10:x=(w-text_w)/2:y=(h-text_h)/2" % esc(txt)
        if font:
            filt = "drawtext=fontfile='%s':" % esc(font) + filt.split("drawtext=", 1)[1]
        tmp = out + ".tmp.mp4"
        cmds = [
            [ff, "-y", "-f", "lavfi",
             "-i", "color=c=0x0f172a:s=640x360:r=%s:d=%d" % (_LONG_CLIP_FPS, seconds),
             "-vf", filt, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "35",
             "-g", str(_LONG_CLIP_GOP), "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", "-t", str(seconds), tmp],
            [ff, "-y", "-f", "lavfi",
             "-i", "color=c=0x0f172a:s=640x360:r=%s:d=%d" % (_LONG_CLIP_FPS, seconds),
             "-vf", filt, "-c:v", "mpeg4", "-q:v", "8", "-g", str(_LONG_CLIP_GOP),
             "-pix_fmt", "yuv420p", "-t", str(seconds), tmp],
        ]
        env = _ffmpeg_env(ff)
        for cmd in cmds:
            try:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60, check=True, env=env)
                if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
                    os.replace(tmp, out)
                    try:
                        os.unlink(txt)
                    except OSError:
                        pass
                    _trim_clip_cache(cdir)
                    return out
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return ""


def make_long_spinner_clip(cache_dir=None, cfg=None):
    """Use the packaged wait spinner, generating it on older/broken installs."""
    asset = os.path.join(os.path.dirname(__file__), "assets",
                         "placeholder-wait-spinner.mp4")
    try:
        size = os.path.getsize(asset)
        if size > 1000:
            with open(asset, "rb") as fh:
                header = fh.read(min(size, 1024 * 1024))
            if header[4:8] == b"ftyp" and b"moov" in header and b"mdat" in header:
                return asset
    except OSError:
        pass

    # Keep this generation path for old deployments and damaged package files.
    seconds = _long_clip_seconds()
    width, height = _hls_dimensions(cfg)
    cdir = cache_dir or _cache_dir()
    os.makedirs(cdir, exist_ok=True)
    key = hashlib.sha1(("%s|long|%dx%d|%d" % (
        _HLS_SPINNER_CACHE_VERSION, width, height, seconds)).encode()).hexdigest()
    out = os.path.join(cdir, "long-spinner-%s-%d.mp4" % (key, seconds))
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        return out
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    spinner_ts = _hls_placeholder_ts("", static=True, cfg=cfg)
    if not spinner_ts or not os.path.isfile(spinner_ts):
        return ""
    with _CACHE_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 1000:
            return out
        tmp = out + ".tmp.mp4"
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-stream_loop", "-1", "-i", spinner_ts, "-map", "0:v:0", "-an",
               "-c:v", "copy", "-t", str(seconds), "-movflags", "+faststart", tmp]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=90, check=True, env=_ffmpeg_env(ff))
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
                os.replace(tmp, out)
                _trim_clip_cache(cdir)
                return out
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    return ""


def _trim_clip_cache(cdir, keep=60):
    try:
        files = [os.path.join(cdir, x) for x in os.listdir(cdir)
                 if x.startswith("long-") and x.endswith(".mp4")]
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for p in files[keep:]:
            try:
                os.unlink(p)
            except OSError:
                pass
    except OSError:
        pass


def _serve_file(handler, path, wait_real=None, redirect_url=None, chunk_cap=512 * 1024,
                wait_deadline=None):
    """Serve the placeholder MP4 in small chunks.

    While a download is in progress the player is kept on the placeholder by
    making it issue successive Range requests.  On a later Range request we
    wait briefly for the real file and, once available, answer 302 so players
    that follow redirects switch to the real video; players that do not simply
    stop and the user can replay.
    """
    size = os.path.getsize(path)
    start, end = 0, size - 1
    rng = handler.headers.get("Range") or ""
    if rng:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m:
            handler.send_response(416); handler.send_header("Content-Range", "bytes */%d" % size)
            handler.send_header("Content-Length", "0"); handler.end_headers(); return
        if m.group(1):
            start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
        elif m.group(2):
            start = max(0, size - int(m.group(2))); end = size - 1
        if start >= size or end < start:
            handler.send_response(416); handler.send_header("Content-Range", "bytes */%d" % size)
            handler.send_header("Content-Length", "0"); handler.end_headers(); return
        end = min(end, size - 1)
    if wait_real and start > 0:
        deadline = time.monotonic() + 5.0
        if wait_deadline is not None:
            deadline = min(deadline, wait_deadline)
        while time.monotonic() < deadline:
            try:
                real = wait_real()
            except Exception:
                real = ""
            if real:
                loc = redirect_url(real) if redirect_url else real
                handler.send_response(302)
                handler.send_header("Location", loc)
                handler.send_header("Content-Length", "0")
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                return
            time.sleep(min(0.35, max(0, deadline - time.monotonic())))
    if chunk_cap:
        end = min(end, start + int(chunk_cap) - 1)
    payload = b""
    if getattr(handler, "command", "") != "HEAD":
        # Read the complete response chunk before committing headers. If the
        # cached/generated file disappeared or became unreadable, serve() can
        # still switch to the bundled MP4 without sending a second response.
        with open(path, "rb") as fh:
            fh.seek(start)
            payload = fh.read(end - start + 1)
        if len(payload) != end - start + 1:
            raise OSError("提示视频文件读取不完整")
    handler.send_response(206 if rng else 200)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(end - start + 1))
    if rng:
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
    handler.end_headers()
    if getattr(handler, "command", "") == "HEAD":
        return
    try:
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        # Headers are committed; a socket/write failure cannot be replaced by
        # a second HTTP response. Keep the connection failure local.
        print("[placeholder] 提示流写入中断: %s" % str(exc)[:120], flush=True)


def _prompt_clip(text):
    """Return a usable prompt MP4 even if one generator/cache path fails."""
    for generator in (make_long_clip, make_clip):
        try:
            clip = generator(text)
            if clip and os.path.isfile(clip) and os.path.getsize(clip) > 0:
                return clip
        except Exception as exc:
            print("[placeholder] 提示视频生成失败: %s" % str(exc)[:120], flush=True)
    try:
        files = [os.path.join(_cache_dir(), name) for name in os.listdir(_cache_dir())
                 if name.endswith(".mp4") and ".tmp." not in name]
        files = [path for path in files if os.path.isfile(path) and os.path.getsize(path) > 0]
        if files:
            return max(files, key=os.path.getmtime)
    except Exception:
        pass
    bundled = os.path.join(os.path.dirname(__file__), "assets", "placeholder-fallback.mp4")
    try:
        if os.path.isfile(bundled) and os.path.getsize(bundled) > 0:
            return bundled
    except OSError:
        pass
    return ""


def _bounded_call(deadline, callback, default=None):
    """Run best-effort work without holding the playback request past deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _PROMPT_WORK_SLOTS.acquire(blocking=False):
        return default
    result = []
    def run():
        try:
            result.append(callback())
        except Exception:
            result.append(default)
        finally:
            _PROMPT_WORK_SLOTS.release()
    worker = threading.Thread(target=run, name="placeholder-bounded-work", daemon=True)
    try:
        worker.start()
    except Exception:
        _PROMPT_WORK_SLOTS.release()
        return default
    worker.join(remaining)
    return result[0] if result else default


# ---------------- HLS 点播模式（vod_mode=hls） ----------------
def _hls_key(parsed):
    return (str(parsed.get("work_id") or "").lower(),
            int(parsed.get("season") or 1),
            int(parsed.get("episode") or 1),
            bool(parsed.get("movie")))


def _hls_base_path(parsed):
    wid = str(parsed.get("work_id") or "").lower()
    if parsed.get("movie"):
        return "/v/placeholder/%s/movie" % wid
    return "/v/placeholder/%s/S%02dE%02d" % (
        wid, int(parsed.get("season") or 1), int(parsed.get("episode") or 1))


def _hls_session(parsed):
    with _HLS_LOCK:
        return _HLS_SESSIONS.get(_hls_key(parsed))


def hls_current_stream_info(path):
    """Return real HLS stream parameters once real segments are being served."""
    parsed = parse_path(path)
    if not parsed:
        return {}
    session = _hls_session(parsed)
    if not session:
        return {}
    with _HLS_LOCK:
        if not (session.get("real_started") or session.get("real_segments")):
            return {}
        return dict(session.get("real_stream_info") or {})


def _hls_cleanup_session_resources(session):
    if not isinstance(session, dict):
        return
    proc = session.get("proc")
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
    rdir = session.get("real_dir")
    if rdir and os.path.isdir(rdir):
        try:
            shutil.rmtree(rdir, ignore_errors=True)
        except Exception:
            pass


def _hls_cleanup_cache_dirs(now=None):
    global _HLS_DIR_CLEAN_AT
    now = now or time.time()
    with _HLS_LOCK:
        if now - _HLS_DIR_CLEAN_AT < _HLS_DIR_CLEAN_INTERVAL:
            return
        _HLS_DIR_CLEAN_AT = now
        active_dirs = {str(s.get("real_dir") or "") for s in _HLS_SESSIONS.values()}
    cdir = _cache_dir()
    try:
        names = os.listdir(cdir)
    except OSError:
        return
    for name in names:
        if not name.startswith("hls-"):
            continue
        path = os.path.join(cdir, name)
        if path in active_dirs or not os.path.isdir(path):
            continue
        try:
            if now - os.path.getmtime(path) > _HLS_TTL:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def _hls_cleanup_stale(now=None):
    now = now or time.time()
    stale = []
    with _HLS_LOCK:
        for key, session in list(_HLS_SESSIONS.items()):
            last = float(session.get("last_seen") or session.get("started") or now)
            if now - last > _HLS_TTL:
                stale.append(_HLS_SESSIONS.pop(key))
    for session in stale:
        _hls_cleanup_session_resources(session)
    _hls_cleanup_cache_dirs(now)


def _hls_source_url(cfg, real_url):
    """Prefer the local Anifin proxy for owned /v/ paths; external URLs pass through."""
    value = str(real_url or "").strip()
    if not value:
        return ""
    u = urllib.parse.urlsplit(value)
    if u.scheme in ("http", "https"):
        if u.path.startswith("/v/") and not u.query and not u.fragment:
            return C.internal_base().rstrip("/") + u.path
        return value
    if value.startswith("/v/"):
        return C.internal_base().rstrip("/") + value
    return value


def _hls_h264_codec_string(profile, level):
    profile_idc = {
        "Constrained Baseline": "42c0", "Baseline": "4200",
        "Main": "4d00", "High": "6400", "High 10": "6e00",
        "High 4:2:2": "7a00", "High 4:4:4 Predictive": "f400",
    }.get(str(profile or ""))
    try:
        level = int(level)
    except (TypeError, ValueError):
        return ""
    if not profile_idc or level <= 0 or level > 255:
        return ""
    return "avc1.%s%02x" % (profile_idc, level)


def _hls_frame_rate(value):
    try:
        numerator, denominator = str(value or "").split("/", 1)
        rate = float(numerator) / float(denominator)
        return rate if math.isfinite(rate) and rate > 0 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def _hls_probe_source(ff, source, cfg=None):
    """Probe stream layout and AVC properties needed by the HLS master."""
    fp = _find_ffprobe(ff)
    if not fp:
        return {"ok": False, "reason": "ffprobe 不可用"}
    try:
        res = subprocess.run(
            [fp, "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,profile,level,width,height,pix_fmt,avg_frame_rate,r_frame_rate,channels,sample_rate,bit_rate",
             "-of", "json", source],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=20, env=_ffmpeg_env(ff))
        info = json.loads(res.stdout or "{}")
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "探测超时"}
    except Exception as exc:
        return {"ok": False, "reason": "探测失败: %s" % str(exc)[:60]}
    if res.returncode != 0 or not isinstance(info, dict):
        return {"ok": False, "reason": "ffprobe 未返回媒体流"}
    streams = [s for s in info.get("streams", []) if isinstance(s, dict)]
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not video:
        return {"ok": False, "reason": "没有视频流"}
    if len(video) > 1:
        return {"ok": False, "reason": "多个视频流"}
    if len(audio) > 1:
        return {"ok": False, "reason": "多个音轨"}
    if subtitle:
        return {"ok": False, "reason": "包含内嵌字幕"}
    stream = video[0]
    if str(stream.get("codec_name") or "").lower() != "h264":
        return {"ok": False, "reason": "视频编码不是 H.264"}
    rate = (_hls_frame_rate(stream.get("avg_frame_rate"))
            or _hls_frame_rate(stream.get("r_frame_rate")))
    codec = _hls_h264_codec_string(stream.get("profile"), stream.get("level"))
    try:
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (TypeError, ValueError):
        width, height = 0, 0
    if not codec or width <= 0 or height <= 0 or rate <= 0:
        return {"ok": False, "reason": "无法确认 H.264 格式参数"}
    expected_width, expected_height = _hls_dimensions(cfg)
    expected_level = _hls_h264_level(expected_width, expected_height)
    expected_codec = "avc1.42c0%02x" % expected_level
    if (codec != expected_codec or width != expected_width or height != expected_height
            or abs(rate - _HLS_FRAME_RATE) > 0.01
            or str(stream.get("pix_fmt") or "") != "yuv420p"):
        return {"ok": False, "reason": "真实 H.264 参数与占位 HLS master 不一致"}
    return {
        "ok": True, "audio_streams": len(audio), "subtitle_streams": 0,
        "codec": codec, "profile": str(stream.get("profile") or ""),
        "level": int(stream.get("level") or 0), "width": width,
        "height": height, "frame_rate": rate,
        "pixel_format": str(stream.get("pix_fmt") or ""),
        "video_bit_rate": int(stream.get("bit_rate") or 0),
    }


_HLS_STATIC_STATUS_TEXTS = (
    "正在搜索片源…",
    "正在准备播放",
    "找不到对应的番剧信息",
    "尚未下载，请重新点击播放",
    "已提交单集试看下载，正在等待开始",
    "试看下载未能开始，请稍后重新点击播放",
    "下载任务出错，请稍后重试",
    "正在准备下载整季",
    "本季下载任务进行中",
    "等待开始下载（0%）",
    "下载任务已中断",
    "正在整理视频目录和文件名",
    "视频整理失败，等待重试",
    "115 离线已完成，等待定位视频",
    "夸克离线已完成，等待视频可播放",
    "夸克离线排队中",
    "夸克离线下载完成，等待文件就绪",
    "夸克网页登录已过期，等待重新扫码",
    "夸克离线任务失败",
    "夸克离线任务已取消",
    "已提交夸克离线下载",
    "懒猫下载器下载中",
    "115 离线已完成，等待视频可播放",
    "115 视频已验证可播放",
    "夸克视频已验证可播放",
    "下载进行中",
)
_HLS_PROGRESS_STATUS_TEMPLATES = (
    "下载中 %d%%",
    "115 离线下载 %d%%",
    "夸克离线下载 %d%%",
    "夸克离线下载中 %d%%",
    "懒猫下载器下载 %d%%",
    "B站直下 %d%%",
)
_HLS_PERCENT_RE = re.compile(r"(\d{1,3})\s*[%％]")


def _hls_bucket_percent(value):
    try:
        if isinstance(value, str):
            m = re.search(r"(\d{1,3})\s*[%％]", value)
            if not m:
                m = re.search(r"(\d{1,3})", value)
            p = int(m.group(1)) if m else 0
        else:
            p = int(float(value))
    except (TypeError, ValueError):
        p = 0
    p = max(0, min(100, p))
    return (p // _HLS_PROGRESS_STEP) * _HLS_PROGRESS_STEP


def _hls_percent(value):
    try:
        if isinstance(value, str):
            m = re.search(r"(\d{1,3})\s*[%％]", value)
            if not m:
                m = re.search(r"\d{1,3}", value)
            p = int(m.group(1)) if m else 0
        else:
            p = int(float(value))
    except (TypeError, ValueError):
        p = 0
    return max(0, min(100, p))


def _hls_normalize_percent_text(text):
    return _HLS_PERCENT_RE.sub(
        lambda m: "%d%%" % _hls_bucket_percent(m.group(1)), str(text or ""))


def _hls_task_status_text(task):
    if not isinstance(task, dict):
        return "等待开始下载（0%）"
    if task.get("error"):
        return "下载任务出错，请稍后重试"
    raw = str(task.get("progress_text") or "").strip()
    if raw:
        if "视频整理失败" in raw:
            return "视频整理失败，等待重试"
        if "B站直下" in raw:
            return "B站直下 %d%%" % _hls_percent(raw)
        if "115 离线下载" in raw:
            return "115 离线下载 %d%%" % _hls_percent(raw)
        if "夸克离线下载中" in raw:
            return "夸克离线下载中 %d%%" % _hls_percent(raw)
        if "懒猫下载器下载" in raw:
            return "懒猫下载器下载 %d%%" % _hls_percent(raw)
        if raw in _HLS_STATIC_STATUS_TEXTS:
            return raw
        if "%" in raw or "％" in raw:
            return "下载中 %d%%" % _hls_percent(raw)
        return "下载进行中"
    p = _hls_percent(task.get("progress"))
    if task.get("cloud_destination") or task.get("quark_destination"):
        label = "夸克离线下载" if (
            task.get("quark_destination")
            or str(task.get("storage_type") or "") == "quark") else "115 离线下载"
        return "%s %d%%" % (label, p)
    if task.get("downloader_id"):
        return "懒猫下载器下载 %d%%" % p
    return "等待开始下载（0%）"


def _hls_status_text(info):
    """Collapse status_for() output into the finite HLS status text space.

    Progress percentages are bucketed to 10% steps; title/episode/error
    details that vary per work are mapped to fixed status categories.
    """
    if isinstance(info, dict):
        if info.get("error"):
            return "试看下载未能开始，请稍后重新点击播放"
        task = info.get("task")
        if isinstance(task, dict):
            return _hls_task_status_text(task)
        text = str(info.get("text") or "").strip()
        if info.get("followed"):
            if "本季下载任务" in text:
                return "本季下载任务进行中"
            return "正在准备下载整季"
        if "找不到对应的番剧" in text:
            return "找不到对应的番剧信息"
        if "已提交单集试看下载" in text:
            return "已提交单集试看下载，正在等待开始"
        if "尚未下载" in text:
            return "尚未下载，请重新点击播放"
        if "正在准备播放" in text or "正在搜索" in text:
            return "正在搜索片源…"
        return _hls_normalize_percent_text(text or "正在搜索片源…")
    raw = str(info or "").strip() or "正在搜索片源…"
    if "找不到对应的番剧" in raw:
        return "找不到对应的番剧信息"
    if "试看下载未能开始" in raw:
        return "试看下载未能开始，请稍后重新点击播放"
    if "本季下载任务" in raw:
        return "本季下载任务进行中"
    if "正在准备下载第" in raw:
        return "正在准备下载整季"
    if "已提交单集试看下载" in raw:
        return "已提交单集试看下载，正在等待开始"
    if "尚未下载" in raw:
        return "尚未下载，请重新点击播放"
    if "正在准备播放" in raw or "正在搜索片源" in raw:
        return "正在搜索片源…"
    return _hls_normalize_percent_text(raw)


def _hls_prewarm_texts():
    out = []
    seen = set()
    def add(value):
        text = _hls_status_text(value)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    for value in _HLS_STATIC_STATUS_TEXTS:
        add(value)
    for pct in _HLS_PROGRESS_BUCKETS:
        for template in _HLS_PROGRESS_STATUS_TEMPLATES:
            add(template % pct)
    return out


def _hls_ph_cache_path(text):
    normalized = _wrap(_hls_status_text(text))
    key = hashlib.sha1(("hls-ph-v3-1s|" + normalized).encode("utf-8")).hexdigest()
    return os.path.join(_cache_dir(), "hls-ph-%s.ts" % key)


def _hls_cached_placeholder_ts(text):
    try:
        path = _hls_ph_cache_path(text)
        if os.path.isfile(path) and os.path.getsize(path) > 1000:
            return path
    except Exception:
        pass
    return ""


def _hls_mark_prewarmed(path):
    if not path:
        return
    with _HLS_PREWARM_LOCK:
        _HLS_PREWARMED_NAMES.add(os.path.basename(path))


def _trim_hls_ph_cache(cdir, keep=120):
    try:
        files = [os.path.join(cdir, name) for name in os.listdir(cdir)
                 if name.startswith("hls-ph-") and name.endswith(".ts")]
        with _HLS_PREWARM_LOCK:
            protected = set(_HLS_PREWARMED_NAMES)
        removable = [p for p in files if os.path.basename(p) not in protected]
        removable.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for path in removable[keep:]:
            try:
                os.unlink(path)
            except OSError:
                pass
    except OSError:
        pass


def _hls_placeholder_ts_via_clip(text, out, prewarm=False):
    try:
        clip = make_clip(text)
    except Exception:
        clip = ""
    if not clip or not os.path.isfile(clip):
        try:
            clip = _prompt_clip(text)
        except Exception:
            clip = ""
    if not clip or not os.path.isfile(clip):
        return ""
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    cdir = os.path.dirname(out)
    try:
        os.makedirs(cdir, exist_ok=True)
    except OSError:
        return ""
    with _HLS_CACHE_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 1000:
            if prewarm:
                _hls_mark_prewarmed(out)
            return out
        tmp = out + ".tmp.ts"
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-stream_loop", "-1", "-i", clip,
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-map", "0:v:0", "-map", "1:a:0", "-t", "1",
            "-vf", "fps=24",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p",
            "-g", "24", "-keyint_min", "24", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "64k", "-ar", "48000", "-ac", "2",
            "-f", "mpegts", tmp,
        ]
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=True, env=_ffmpeg_env(ff))
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
                os.replace(tmp, out)
                if prewarm:
                    _hls_mark_prewarmed(out)
                _trim_hls_ph_cache(cdir)
                return out
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    return ""


def _hls_placeholder_ts(text, prewarm=False, static=False, cfg=None):
    """Return a cached 1s H.264 + silent AAC TS segment.

    Direct generation uses lavfi + drawtext so bucket percentages are preserved
    (make_clip collapses download percentages for the long prompt MP4).
    """
    text = str(text or "") if static else _hls_status_text(text)
    wrapped = _wrap(text)
    try:
        if static:
            dimensions = _hls_dimensions(cfg)
            key = hashlib.sha1(("%s|%dx%d" % (
                (_HLS_SPINNER_CACHE_VERSION,) + dimensions)).encode("utf-8")).hexdigest()
            out = os.path.join(_cache_dir(), "hls-ph-static-%s.ts" % key)
        else:
            out = _hls_ph_cache_path(text)
    except Exception:
        return ""
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        if prewarm:
            _hls_mark_prewarmed(out)
        return out
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    font = "" if static else _find_font()
    cdir = os.path.dirname(out)
    try:
        os.makedirs(cdir, exist_ok=True)
    except OSError:
        return ""
    with _HLS_CACHE_LOCK:
        if os.path.isfile(out) and os.path.getsize(out) > 1000:
            if prewarm:
                _hls_mark_prewarmed(out)
            return out
        txt = out + ".txt"
        tmp = out + ".tmp.ts"
        try:
            width, height = _hls_dimensions(cfg)
            level = _hls_h264_level(width, height)
            if static:
                # Eight dim dots with a bright dot advancing clockwise at 1 Hz.
                # The frame contains no work, episode, or status text.
                radius = "min(iw\\,ih)*0.12"
                diagonal = "min(iw\\,ih)*0.085"
                coords = [
                    ("iw/2-10", "ih/2-10-%s" % radius),
                    ("iw/2-10+%s" % diagonal, "ih/2-10-%s" % diagonal),
                    ("iw/2-10+%s" % radius, "ih/2-10"),
                    ("iw/2-10+%s" % diagonal, "ih/2-10+%s" % diagonal),
                    ("iw/2-10", "ih/2-10+%s" % radius),
                    ("iw/2-10-%s" % diagonal, "ih/2-10+%s" % diagonal),
                    ("iw/2-10-%s" % radius, "ih/2-10"),
                    ("iw/2-10-%s" % diagonal, "ih/2-10-%s" % diagonal),
                ]
                parts = ["drawbox=x=%s:y=%s:w=20:h=20:color=0x334155:t=fill" % xy
                         for xy in coords]
                for i, (x, y) in enumerate(coords):
                    start, end = i / 8.0, (i + 1) / 8.0
                    if i == 0:
                        enable = "lt(t\\,%.3f)" % end
                    else:
                        enable = "gte(t\\,%.3f)*lt(t\\,%.3f)" % (start, end)
                    parts.append("drawbox=x=%s:y=%s:w=20:h=20:color=0x38bdf8:t=fill:enable='%s'" %
                                 (x, y, enable))
                filt = ",".join(parts)
            else:
                with open(txt, "w", encoding="utf-8") as fh:
                    fh.write(wrapped)
                esc = lambda s: s.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
                filt = ("drawtext=textfile='%s':expansion=none:fontcolor=white:fontsize=22:"
                        "line_spacing=10:x=(w-text_w)/2:y=(h-text_h)/2" % esc(txt))
                if font:
                    filt = "drawtext=fontfile='%s':" % esc(font) + filt.split("drawtext=", 1)[1]
            cmd = [
                ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=%d:d=1" % (
                    "0x000000" if static else "0x0f172a",
                    width, height, _HLS_FRAME_RATE),
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-vf", filt, "-map", "0:v:0", "-map", "1:a:0", "-t", "1",
                "-c:v", "libx264", "-profile:v", "baseline", "-level:v",
                "%d.%d" % (level // 10, level % 10),
                "-preset", "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p",
                "-r", str(_HLS_FRAME_RATE), "-g", str(_HLS_FRAME_RATE),
                "-keyint_min", str(_HLS_FRAME_RATE), "-sc_threshold", "0",
                "-c:a", "aac", "-b:a", "64k", "-ar", "48000", "-ac", "2",
                "-f", "mpegts", tmp,
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=True, env=_ffmpeg_env(ff))
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
                os.replace(tmp, out)
                if prewarm:
                    _hls_mark_prewarmed(out)
                _trim_hls_ph_cache(cdir)
                return out
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            try:
                if os.path.exists(txt):
                    os.unlink(txt)
            except OSError:
                pass
    return _hls_placeholder_ts_via_clip(wrapped, out, prewarm=prewarm)


def _hls_dimensions(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        width = int(cfg.get("placeholder_video_width", 640))
        height = int(cfg.get("placeholder_video_height", 360))
    except (TypeError, ValueError):
        width, height = 640, 360
    width = max(320, min(width, 3840))
    height = max(180, min(height, 2160))
    return width - width % 2, height - height % 2


def _hls_h264_level(width, height, frame_rate=_HLS_FRAME_RATE):
    """Lowest H.264 level that can carry the generated dimensions and rate."""
    width = max(16, int(width))
    height = max(16, int(height))
    fps = max(1, int(frame_rate))
    macroblocks = math.ceil(width / 16) * math.ceil(height / 16)
    for level, max_fs, max_mbps in (
            (30, 1620, 40500), (31, 3600, 108000), (32, 5120, 216000),
            (40, 8192, 245760), (41, 8192, 245760), (42, 8704, 522240),
            (50, 22080, 589824), (51, 36864, 983040), (52, 36864, 2073600)):
        if macroblocks <= max_fs and macroblocks * fps <= max_mbps:
            return level
    return 52


def _hls_subtitle_title(work, parsed):
    title = str((work or {}).get("title") or parsed.get("work_id") or "Anifin")
    if parsed.get("movie"):
        label = "本片"
    else:
        label = "第 %d 集" % int(parsed.get("episode") or 1)
        epname = _episode_name(work or {}, parsed.get("season") or 1,
                               parsed.get("episode") or 1)
        if epname:
            label += "「%s」" % epname[:32]
    return "《%s》%s" % (title, label)


def _wait_subtitle_key(item_id):
    return str(item_id or "").replace("-", "").lower()


def _normalize_wait_user_id(user_id):
    return str(user_id or "").strip().replace("-", "").lower()


def _wait_subtitle_retry(subtitle_format, session_token):
    fmt = str(subtitle_format or "vtt").lower().lstrip(".")
    return {
        "retry": True,
        "format": fmt,
        "content_type": ("text/vtt; charset=utf-8" if fmt == "vtt"
                         else "text/x-ssa; charset=utf-8"),
        "session_token": session_token or "",
    }


def _purge_wait_subtitles_locked(now):
    for key, session in list(_WAIT_SUBTITLE_SESSIONS.items()):
        if not isinstance(session, dict):
            _WAIT_SUBTITLE_SESSIONS.pop(key, None)
            continue
        started = float(session.get("started") or 0)
        last_seen = float(session.get("last_seen") or 0)
        if now - started > _WAIT_SUBTITLE_MAX_SECONDS or now - last_seen > _HLS_TTL:
            _WAIT_SUBTITLE_SESSIONS.pop(key, None)


def _register_wait_subtitle(item_id, user_id, parsed, work):
    key = _wait_subtitle_key(item_id)
    uid = _normalize_wait_user_id(user_id)
    if not key or not uid or not work:
        return False
    now = time.time()
    session = {
        "item_id": str(item_id), "user_id": uid,
        "token": uuid.uuid4().hex,
        "work_id": str(parsed.get("work_id") or ""),
        "season": int(parsed.get("season") or 1),
        "episode": int(parsed.get("episode") or 1),
        "movie": bool(parsed.get("movie")),
        "subtitle_title": _hls_subtitle_title(work, parsed),
        "started": now, "started_mono": time.monotonic(), "last_seen": now,
    }
    with _WAIT_SUBTITLE_LOCK:
        _purge_wait_subtitles_locked(now)
        if len(_WAIT_SUBTITLE_SESSIONS) >= _WAIT_SUBTITLE_MAX_SESSIONS:
            oldest = min(_WAIT_SUBTITLE_SESSIONS,
                         key=lambda k: float(_WAIT_SUBTITLE_SESSIONS[k].get("started") or 0))
            _WAIT_SUBTITLE_SESSIONS.pop(oldest, None)
        _WAIT_SUBTITLE_SESSIONS[key] = session
    return True


def _touch_wait_subtitle(item_id):
    key = _wait_subtitle_key(item_id)
    if not key:
        return
    now = time.time()
    with _WAIT_SUBTITLE_LOCK:
        session = _WAIT_SUBTITLE_SESSIONS.get(key)
        if not isinstance(session, dict):
            return
        started = float(session.get("started") or 0)
        if now - started > _WAIT_SUBTITLE_MAX_SECONDS:
            _WAIT_SUBTITLE_SESSIONS.pop(key, None)
            return
        session["last_seen"] = now


def _clear_wait_subtitle(item_id, token=None):
    key = _wait_subtitle_key(item_id)
    if not key:
        return
    with _WAIT_SUBTITLE_LOCK:
        session = _WAIT_SUBTITLE_SESSIONS.get(key)
        if token and isinstance(session, dict) and session.get("token") != token:
            return
        _WAIT_SUBTITLE_SESSIONS.pop(key, None)


def wait_subtitle_for_item(item_id, user_id="", subtitle_format="vtt", trace=None):
    """Return an in-memory status subtitle only for an active wait-mode placeholder."""
    key = _wait_subtitle_key(item_id)
    req_user = _normalize_wait_user_id(user_id)
    now = time.time()
    with _WAIT_SUBTITLE_LOCK:
        session = _WAIT_SUBTITLE_SESSIONS.get(key)
        if not isinstance(session, dict):
            return None
        started = float(session.get("started") or 0)
        last_seen = float(session.get("last_seen") or 0)
        if now - started > _WAIT_SUBTITLE_MAX_SECONDS or now - last_seen > _HLS_TTL:
            _WAIT_SUBTITLE_SESSIONS.pop(key, None)
            return None
        session_user = _normalize_wait_user_id(session.get("user_id"))
        # Both sides must be present and normalized equal; missing UserId is
        # never allowed to bypass the check.
        if not req_user or not session_user or req_user != session_user:
            return None
        snapshot = dict(session)
    trace = trace or uuid.uuid4().hex[:12]
    try:
        cfg = timing.timed(trace, "config_load", C.load)
    except Exception as exc:  # noqa: BLE001
        # Transient config failures must be retried by the streaming loop
        # instead of looking like the placeholder session ended.
        print(f"[placeholder] wait subtitle config load retry: {str(exc)[:100]}", flush=True)
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    if not isinstance(cfg, dict):
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    if str(cfg.get("vod_mode") or "hls") != "wait":
        _clear_wait_subtitle(item_id, token=snapshot.get("token"))
        return None
    try:
        work = library.catalog_entry(snapshot["work_id"]) or library.get(
            _meta_dir(cfg), snapshot["work_id"])
    except Exception as exc:  # noqa: BLE001
        print(f"[placeholder] wait subtitle work lookup retry: {str(exc)[:100]}", flush=True)
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    if not work:
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    # Re-check the real source for every subtitle request. Once it exists, let
    # Jellyfin serve its original subtitle stream again.
    try:
        real = _find_real_url(cfg, work, snapshot["season"], snapshot["episode"],
                              snapshot["movie"], trace)
    except Exception as exc:  # noqa: BLE001
        print(f"[placeholder] wait subtitle real lookup retry: {str(exc)[:100]}", flush=True)
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    if real:
        _clear_wait_subtitle(item_id, token=snapshot.get("token"))
        return None
    try:
        info = status_for(cfg, snapshot["work_id"], snapshot["season"],
                          snapshot["episode"], snapshot["movie"], False, trace)
    except Exception as exc:  # noqa: BLE001
        print(f"[placeholder] wait subtitle status retry: {str(exc)[:100]}", flush=True)
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    if not isinstance(info, dict):
        return _wait_subtitle_retry(subtitle_format, snapshot.get("token"))
    status = _hls_status_text(info)
    line = (snapshot["subtitle_title"] + "  " + status)
    line = line.replace("\r", " ").replace("\n", " ").replace("-->", "→")
    start_offset = max(0.0, time.monotonic() - float(
        snapshot.get("started_mono") or time.monotonic()))
    fmt = str(subtitle_format or "vtt").lower().lstrip(".")
    if fmt == "vtt":
        return {"content_type": "text/vtt; charset=utf-8",
                "format": "vtt", "text": line, "start_offset": start_offset,
                "session_token": snapshot.get("token") or "",
                "body": "WEBVTT\n\n00:00:00.000 --> 04:00:00.000\n%s\n" % line}
    if fmt in ("ass", "ssa"):
        escaped = line.replace("\\", "\\\\").replace("\n", "\\N").replace(",", "，")
        header = ("[Script Info]\nScriptType: v4.00+\n[V4+ Styles]\n"
                  "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                  "Style: Default,Arial,28,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,1,2,0,2,20,20,24,1\n"
                  "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
        return {"content_type": "text/x-ssa; charset=utf-8",
                "format": fmt, "text": line, "header": header,
                "start_offset": start_offset,
                "session_token": snapshot.get("token") or "",
                "body": header + "Dialogue: 0,0:00:00.00,4:00:00.00,Default,,0,0,0,,%s\n" % escaped}
    return None


def _hls_prewarm_worker(texts=None):
    try:
        if texts is None:
            try:
                cfg = C.load()
            except Exception:
                cfg = {}
            if (cfg.get("placeholder_hls_subtitles", True)
                    and not cfg.get("placeholder_legacy_text_video", False)):
                return
        items = list(texts) if texts is not None else _hls_prewarm_texts()
        for text in items:
            try:
                _hls_placeholder_ts(text, prewarm=True)
            except Exception:
                pass
    finally:
        if texts is None:
            _HLS_PREWARM_DONE.set()


def hls_prewarm_async():
    global _HLS_PREWARM_STARTED
    with _HLS_PREWARM_LOCK:
        if _HLS_PREWARM_STARTED:
            return False
        _HLS_PREWARM_STARTED = True
    _HLS_PREWARM_DONE.clear()
    try:
        threading.Thread(target=_hls_prewarm_worker,
                         name="placeholder-hls-prewarm", daemon=True).start()
        return True
    except Exception:
        with _HLS_PREWARM_LOCK:
            _HLS_PREWARM_STARTED = False
        return False


def _hls_parse_real_playlist(rdir):
    playlist = os.path.join(rdir, "real.m3u8")
    try:
        with open(playlist, encoding="utf-8", errors="ignore") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return [], 2, False
    segments = []
    target = 2
    duration = None
    endlist = False
    for raw in lines:
        line = raw.strip()
        if line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target = max(2, int(float(line.split(":", 1)[1])))
            except Exception:
                pass
        elif line.startswith("#EXTINF:"):
            try:
                duration = float(line.split(":", 1)[1].split(",", 1)[0])
            except Exception:
                duration = None
        elif line.startswith("#EXT-X-ENDLIST"):
            endlist = True
        elif line and not line.startswith("#") and duration is not None:
            name = os.path.basename(line)
            fp = os.path.join(rdir, name)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                segments.append((name, max(0.001, duration)))
            duration = None
    return segments, target, endlist


def _hls_real_worker(session, cfg, real_url, trace):
    ff = ""
    proc = None
    err_fh = None
    try:
        ff = _find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            raise RuntimeError("ffmpeg 不可用")
        source = _hls_source_url(cfg, real_url)
        if not source:
            raise RuntimeError("真实播放地址为空")
        probe = _hls_probe_source(ff, source, cfg)
        if not probe.get("ok"):
            reason = str(probe.get("reason") or "复杂片源")
            with _HLS_LOCK:
                session["real_status"] = "complex"
                session["real_reason"] = reason
                session["real_error"] = reason
                session["real_done"] = True
                session["fallback"] = True
            print("[placeholder] HLS 复杂片源回退等待模式：%s" % reason[:120], flush=True)
            return
        with _HLS_LOCK:
            session["real_stream_info"] = dict(probe)
        cdir = _cache_dir()
        os.makedirs(cdir, exist_ok=True)
        rdir = tempfile.mkdtemp(prefix="hls-", dir=cdir)
        with _HLS_LOCK:
            session["real_dir"] = rdir
            session["real_status"] = "packaging"
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", source,
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "0",
            "-hls_segment_type", "mpegts", "-hls_flags", "independent_segments",
            "-hls_segment_filename", os.path.join(rdir, "real_%05d.ts"),
            os.path.join(rdir, "real.m3u8"),
        ]
        err_path = os.path.join(rdir, "ffmpeg.err")
        err_fh = open(err_path, "w+", encoding="utf-8", errors="ignore")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err_fh,
                                text=True, env=_ffmpeg_env(ff))
        with _HLS_LOCK:
            session["proc"] = proc
        started = time.monotonic()
        rc = None
        while True:
            time.sleep(0.4)
            segments, target, _endlist = _hls_parse_real_playlist(rdir)
            with _HLS_LOCK:
                if segments:
                    session["real_segments"] = segments
                if target:
                    session["real_target_duration"] = max(2, int(target))
            rc = proc.poll()
            if rc is not None:
                break
            if time.monotonic() - started > _HLS_REAL_TIMEOUT:
                proc.kill()
                rc = -9
                break
        segments, target, endlist = _hls_parse_real_playlist(rdir)
        err = ""
        try:
            if err_fh is not None:
                err_fh.flush()
                err_fh.seek(0)
                err = err_fh.read() or ""
        except Exception:
            pass
        with _HLS_LOCK:
            if segments:
                session["real_segments"] = segments
            if target:
                session["real_target_duration"] = max(2, int(target))
            session["proc"] = None
            if rc == 0 and segments:
                session["real_status"] = "done"
                session["real_done"] = True
            else:
                reason = ((err.strip().splitlines()[-1] if err.strip() else "")
                          or ("ffmpeg 退出码 %s" % rc))[:160]
                session["real_status"] = "failed"
                session["real_error"] = reason
                session["real_reason"] = "真实视频分片失败"
                session["real_done"] = True
                session["fallback"] = True
                print("[placeholder] HLS 真实分片失败，回退等待模式：%s" % reason[:120], flush=True)
    except Exception as exc:
        reason = str(exc)[:160]
        with _HLS_LOCK:
            session["real_status"] = "failed"
            session["real_error"] = reason
            session["real_reason"] = "真实视频分片异常"
            session["real_done"] = True
            session["fallback"] = True
        print("[placeholder] HLS 真实分片异常，回退等待模式：%s" % reason[:120], flush=True)
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        if err_fh is not None:
            try:
                err_fh.close()
            except Exception:
                pass


def _hls_ensure_real(session, cfg, trace, deadline):
    with _HLS_LOCK:
        if session.get("real_status") != "idle":
            return
        session["real_status"] = "checking"
    work = _bounded_call(
        deadline,
        lambda: library.catalog_entry(session.get("work_id")) or
        library.get(_meta_dir(cfg), session.get("work_id")), None)
    real = ""
    if work:
        real = _bounded_call(
            deadline,
            lambda: _find_real_url(cfg, work, session.get("season"), session.get("episode"),
                                   session.get("movie"), trace), "")
    if not real:
        with _HLS_LOCK:
            if session.get("real_status") == "checking":
                session["real_status"] = "idle"
        return
    with _HLS_LOCK:
        if session.get("real_status") != "checking":
            return
        session["real_url"] = real
        session["real_status"] = "probing"
    worker = threading.Thread(
        target=_hls_real_worker,
        args=(session, cfg, real, trace),
        name="placeholder-hls-real", daemon=True)
    worker.start()


def _hls_kick_placeholder_ts(session, text):
    if not text:
        return
    with _HLS_LOCK:
        if session.get("ph_pending_text") == text:
            return
        session["ph_pending_text"] = text
    def worker():
        try:
            path = _hls_placeholder_ts(text)
        except Exception:
            path = ""
        with _HLS_LOCK:
            if session.get("ph_pending_text") == text:
                session["ph_pending_text"] = ""
            if (path and os.path.isfile(path)
                    and str(session.get("ph_text") or "") == text):
                session["ph_ts"] = path
                session["ph_ready_text"] = text
    threading.Thread(target=worker, name="placeholder-hls-ts", daemon=True).start()


def _hls_refresh_status(session, cfg, trace, deadline):
    with _HLS_LOCK:
        if session.get("real_started") or session.get("real_done"):
            return
    try:
        info = _bounded_call(
            deadline,
            lambda: status_for(cfg, session.get("work_id"), session.get("season"),
                               session.get("episode"), session.get("movie"), False, trace),
            None)
    except Exception:
        info = None
    if isinstance(info, dict):
        text = _hls_status_text(info)
        if text:
            with _HLS_LOCK:
                session["ph_text"] = text
            changed = text != session.get("ph_ready_text")
            if changed and not session.get("subtitles", True):
                _hls_kick_placeholder_ts(session, text)


def _hls_segment_url(base_path, kind, index, sign_url=None):
    path = "%s/hls/%s/%d.ts" % (base_path, kind, int(index))
    return _hls_sign_path(path, sign_url)


def _hls_sign_path(path, sign_url=None):
    if sign_url:
        try:
            signed = sign_url(path)
            if signed:
                return signed
        except Exception:
            pass
    return path


def _hls_video_manifest(session, sign_url=None):
    now = time.time()
    with _HLS_LOCK:
        segments = list(session.get("real_segments") or [])
        real_done = bool(session.get("real_done"))
        fallback = bool(session.get("fallback"))
        real_started = bool(session.get("real_started"))
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        started = float(session.get("started") or now)
        target = max(1, int(session.get("real_target_duration") or 1))
        base_path = str(session.get("base_path") or "")
        if not real_started and not segments:
            elapsed = max(0.0, now - started)
            wanted = int(elapsed // _HLS_SEG_DURATION) + 1
            wanted = max(_HLS_INITIAL_SEGMENTS,
                         min(wanted, _HLS_MAX_PLACEHOLDER_SEGMENTS))
            if wanted > ph_count:
                ph_count = wanted
                session["ph_count"] = ph_count
        if segments and not real_started:
            session["real_started"] = True
            real_started = True
        if segments:
            target = max(target, int(math.ceil(max(d for _n, d in segments))))
        endlist = bool(real_done or fallback)
        if endlist:
            session["endlist_served"] = True
            if not session.get("endlist_served_at"):
                session["endlist_served_at"] = now
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:%d" % target,
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for index in range(ph_count):
        lines.append("#EXTINF:%.3f," % _HLS_SEG_DURATION)
        lines.append(_hls_segment_url(base_path, "ph", index, sign_url))
    if segments:
        lines.append("#EXT-X-DISCONTINUITY")
        for index, (_name, duration) in enumerate(segments):
            lines.append("#EXTINF:%.3f," % float(duration))
            lines.append(_hls_segment_url(base_path, "real", index, sign_url))
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_manifest(session, sign_url=None):
    if not session.get("subtitles", True):
        return _hls_video_manifest(session, sign_url)
    with _HLS_LOCK:
        base = str(session.get("base_path") or "")
        real_info = (dict(session.get("real_stream_info") or {})
                     if session.get("real_started") or session.get("real_segments") else {})
    sub = _hls_sign_path(base + "/hls/subs.m3u8", sign_url)
    video = _hls_sign_path(base + "/hls/video.m3u8", sign_url)
    # Describe the streams produced by the placeholder TS encoder in the
    # master so clients can select the variant before opening its segments.
    if real_info:
        codec = str(real_info.get("codec") or "")
        width = int(real_info.get("width") or 0)
        height = int(real_info.get("height") or 0)
        frame_rate = float(real_info.get("frame_rate") or 0)
        audio_streams = int(real_info.get("audio_streams") or 0)
    else:
        width = max(320, int(session.get("width") or 640))
        height = max(180, int(session.get("height") or 360))
        level = _hls_h264_level(width, height)
        codec = "avc1.42c0%02x" % level
        frame_rate = float(_HLS_FRAME_RATE)
        audio_streams = 1
    codecs = [codec] if codec else []
    if audio_streams:
        codecs.append("mp4a.40.2")
    attrs = "BANDWIDTH=1500000"
    if codecs:
        attrs += ',CODECS="%s"' % ",".join(codecs)
    if width > 0 and height > 0:
        attrs += ",RESOLUTION=%dx%d" % (width, height)
    if frame_rate > 0:
        attrs += ",FRAME-RATE=%.3f" % frame_rate
    attrs += ',SUBTITLES="status"'
    return ("#EXTM3U\n#EXT-X-VERSION:3\n"
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="status",NAME="播放状态",'
            'DEFAULT=YES,AUTOSELECT=YES,URI="%s"\n'
            "#EXT-X-STREAM-INF:%s\n%s\n" % (sub, attrs, video))


def _hls_subtitle_manifest(session, sign_url=None):
    now = time.time()
    with _HLS_LOCK:
        started = float(session.get("started") or now)
        count = max(_HLS_INITIAL_SEGMENTS, min(int(max(0, now - started)) + 1,
                                               _HLS_MAX_PLACEHOLDER_SEGMENTS))
        session["sub_count"] = max(count, int(session.get("sub_count") or 0))
        count = session["sub_count"]
        ended = bool(session.get("real_done") or session.get("fallback"))
        base = str(session.get("base_path") or "")
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:1",
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for i in range(count):
        lines.extend(("#EXTINF:1.000,", _hls_sign_path("%s/hls/sub/%d.vtt" % (base, i), sign_url)))
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_subtitle_vtt(session, index):
    with _HLS_LOCK:
        status = str(session.get("ph_text") or "正在准备播放")
        title = str(session.get("subtitle_title") or "")
    safe = (title + ("  " if title else "") + status).replace("-->", "→")
    return "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n%s\n" % safe


def _send_hls_manifest(handler, body):
    data = body.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if getattr(handler, "command", "") == "HEAD":
        return
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        print("[placeholder] HLS manifest 写入中断: %s" % str(exc)[:120], flush=True)


def _serve_hls_segment(handler, seg):
    session = _hls_session(seg)
    if session is None:
        handler.send_error(404)
        return
    with _HLS_LOCK:
        session["last_seen"] = time.time()
        ph_ts = session.get("ph_ts") or ""
        ph_text = str(session.get("ph_text") or "")
        ph_ready = str(session.get("ph_ready_text") or "")
        rdir = session.get("real_dir") or ""
        segments = list(session.get("real_segments") or [])
    fp = ""
    if seg["kind"] == "ph":
        if ph_text and ph_text != ph_ready:
            _hls_kick_placeholder_ts(session, ph_text)
        fp = ph_ts
    else:
        index = int(seg["index"])
        if rdir and 0 <= index < len(segments):
            fp = os.path.join(rdir, segments[index][0])
    if not fp or not os.path.isfile(fp):
        handler.send_error(404)
        return
    try:
        size = os.path.getsize(fp)
    except OSError:
        handler.send_error(404)
        return
    start, end = 0, size - 1
    rng = handler.headers.get("Range") or ""
    if not isinstance(rng, str):
        rng = ""
    if rng:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m:
            handler.send_response(416)
            handler.send_header("Content-Range", "bytes */%d" % size)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        elif m.group(2):
            start = max(0, size - int(m.group(2)))
            end = size - 1
        if start >= size or end < start:
            handler.send_response(416)
            handler.send_header("Content-Range", "bytes */%d" % size)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        end = min(end, size - 1)
    payload = b""
    if getattr(handler, "command", "") != "HEAD":
        with open(fp, "rb") as fh:
            fh.seek(start)
            payload = fh.read(end - start + 1)
        if len(payload) != end - start + 1:
            raise OSError("HLS 分片读取不完整")
    handler.send_response(206 if rng else 200)
    handler.send_header("Content-Type", "video/mp2t")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(end - start + 1))
    if rng:
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if getattr(handler, "command", "") == "HEAD":
        return
    try:
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        print("[placeholder] HLS 分片写入中断: %s" % str(exc)[:120], flush=True)


def _hls_wait_for_real(parsed, cfg, request_started, trace, request_deadline,
                       stale_playback_error=None):
    """Wait up to placeholder_wait_seconds for a real video in HLS mode."""
    try:
        import video_events
        wait_s = timing.seconds("placeholder_wait_seconds", cfg)
    except Exception:
        return ""
    if wait_s <= 0:
        return ""
    deadline = min(request_deadline, request_started + max(0.0, float(wait_s)))
    wait_started = time.perf_counter()
    real = ""
    try:
        work = _bounded_call(
            deadline,
            lambda: library.catalog_entry(parsed["work_id"]) or
            library.get(_meta_dir(cfg), parsed["work_id"]), None)
        wait_key = "%s:%s:%s" % (parsed["work_id"], parsed["season"], parsed["episode"])
        start_sec = int(time.time())
        ver = video_events.version()
        while True:
            try:
                cfg_now = _bounded_call(deadline, C.load, {})
                real_now = (_bounded_call(
                    deadline, lambda: _find_real_url(
                        cfg_now, work, parsed["season"], parsed["episode"],
                        parsed["movie"], trace), "")
                    if work else "")
                if real_now:
                    real = real_now
                    break
                perr = ((cfg_now.get("playback_errors") or {}).get(wait_key) or {})
                try:
                    err_at = int(perr.get("at") or 0)
                except (TypeError, ValueError):
                    err_at = 0
                if (perr.get("error") and err_at >= start_sec
                        and perr != stale_playback_error):
                    break
            except Exception:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ver = video_events.wait(ver, remaining)
    except Exception as exc:
        print("[placeholder] HLS 等待真实视频异常，直接返回占位流: %s" % str(exc)[:120], flush=True)
    timing.emit(trace, "wait_cloud", (time.perf_counter() - wait_started) * 1000)
    return real


def _serve_hls(handler, path, parsed, cfg, redirect_url, sign_url,
               request_started, trace, request_deadline, stale_playback_error=None):
    _hls_cleanup_stale()
    key = _hls_key(parsed)
    now = time.time()
    stale = None
    with _HLS_LOCK:
        session = _HLS_SESSIONS.get(key)
        if session is not None and session.get("endlist_served"):
            served_at = float(session.get("endlist_served_at") or 0)
            if now - served_at >= _HLS_ENDLIST_GRACE:
                stale = _HLS_SESSIONS.pop(key, None)
                session = None
        if session is not None:
            session["last_seen"] = now
    if stale is not None:
        _hls_cleanup_session_resources(stale)
    if session is not None:
        _hls_ensure_real(session, cfg, trace, request_deadline)
        _hls_refresh_status(session, cfg, trace, request_deadline)
        body = _hls_manifest(session, sign_url)
        _send_hls_manifest(handler, body)
        return True
    # Fresh request: if the real video is already available, preserve the
    # existing native 302 path. Never redirect a live HLS session mid-stream.
    work = _bounded_call(
        request_deadline,
        lambda: library.catalog_entry(parsed["work_id"]) or
        library.get(_meta_dir(cfg), parsed["work_id"]), None)
    real = ""
    if work:
        real = _bounded_call(
            request_deadline,
            lambda: _find_real_url(cfg, work, parsed["season"], parsed["episode"],
                                   parsed["movie"], trace), "")
    if real:
        handler.send_response(302)
        handler.send_header("Location", redirect_url(real) if redirect_url else real)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if handler.command == "GET":
        try:
            import video_events
            video_events.request_playback(parsed["work_id"], parsed["season"], parsed["episode"])
        except Exception as exc:
            print("[placeholder] HLS 播放事件通知失败: %s" % str(exc)[:120], flush=True)
    info = None
    try:
        info = _bounded_call(
            request_deadline,
            lambda: status_for(cfg, parsed["work_id"], parsed["season"], parsed["episode"],
                               parsed["movie"], False, trace), None)
    except Exception:
        info = None
    if not isinstance(info, dict):
        info = {"ok": False, "text": "正在准备播放"}
    if handler.command == "GET" and not info.get("task") and work:
        try:
            threading.Thread(
                target=lambda _w=work: _queue_playback(
                    _w, parsed["season"], parsed["episode"], parsed["movie"], trace),
                daemon=True).start()
            if not info.get("error"):
                title = str(work.get("title") or parsed["work_id"])
                ep_label = "本片" if parsed["movie"] else ("第 %d 集" % int(parsed["episode"]))
                info = dict(info)
                info["text"] = "《%s》%s\n正在准备播放，请稍候" % (title, ep_label)
        except Exception:
            pass
    # placeholder_wait_seconds is shared by both vod modes: wait for a real
    # video up to the configured timeout (bounded by request deadline) before
    # serving the HLS placeholder stream.
    if handler.command != "HEAD" and not info.get("error"):
        real = _hls_wait_for_real(parsed, cfg, request_started, trace,
                                  request_deadline, stale_playback_error)
        if real:
            handler.send_response(302)
            handler.send_header("Location", redirect_url(real) if redirect_url else real)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True
    text = _hls_status_text(info)
    use_static = bool(cfg.get("placeholder_hls_subtitles", True)) and not bool(
        cfg.get("placeholder_legacy_text_video", False))
    if not use_static:
        ts = _hls_cached_placeholder_ts(text)
        if not ts:
            ts = _bounded_call(request_deadline, lambda: _hls_placeholder_ts(text), "")
    else:
        ts = _bounded_call(request_deadline,
                           lambda: _hls_placeholder_ts("", static=True, cfg=cfg), "")
    if not ts or not os.path.isfile(ts):
        return False
    session_started = time.time()
    session = {
        "key": key,
        "base_path": _hls_base_path(parsed),
        "work_id": parsed["work_id"],
        "season": parsed["season"],
        "episode": parsed["episode"],
        "movie": parsed["movie"],
        "started": session_started,
        "last_seen": session_started,
        "ph_ts": ts,
        "ph_text": text,
        "subtitle_title": _hls_subtitle_title(work, parsed),
        "width": _hls_dimensions(cfg)[0],
        "height": _hls_dimensions(cfg)[1],
        "subtitles": bool(cfg.get("placeholder_hls_subtitles", True)) and not bool(
            cfg.get("placeholder_legacy_text_video", False)),
        "ph_ready_text": text,
        "ph_pending_text": "",
        "ph_count": _HLS_INITIAL_SEGMENTS,
        "real_status": "idle",
        "real_url": "",
        "real_dir": "",
        "real_segments": [],
        "real_done": False,
        "real_started": False,
        "fallback": False,
        "endlist_served": False,
        "endlist_served_at": 0.0,
        "real_target_duration": 1,
        "real_error": "",
        "proc": None,
    }
    # HEAD must not persist a session: a following GET still needs the
    # playback event and queue trigger. Only GET creates a session.
    if handler.command != "HEAD":
        with _HLS_LOCK:
            _HLS_SESSIONS[key] = session
    body = _hls_manifest(session, sign_url)
    _send_hls_manifest(handler, body)
    return True


def serve(handler, path, query=None, redirect_url=None, trace=None, sign_url=None,
          item_id="", user_id=""):
    request_started = time.monotonic()
    trace = trace or uuid.uuid4().hex[:12]
    total_started = time.perf_counter()
    try:
        return _serve(handler, path, query, redirect_url, request_started, trace,
                      sign_url=sign_url, item_id=item_id, user_id=user_id)
    finally:
        timing.emit(trace, "placeholder_total", (time.perf_counter() - total_started) * 1000)


def _serve(handler, path, query, redirect_url, request_started, trace, sign_url=None,
           item_id="", user_id=""):
    path_only = urllib.parse.urlsplit(str(path or "")).path
    aux = re.match(r"^(/v/placeholder/[0-9a-fA-F]{6,24}/(?:S\d+E\d+|movie))/hls/(video|subs)\.m3u8$", path_only)
    if aux:
        parsed_aux = parse_path(aux.group(1))
        session_aux = _hls_session(parsed_aux or {})
        if not session_aux:
            handler.send_error(404)
            return
        with _HLS_LOCK:
            session_aux["last_seen"] = time.time()
        if aux.group(2) == "subs":
            try:
                cfg_aux = timing.timed(trace, "config_load", C.load)
                _hls_refresh_status(session_aux, cfg_aux, trace, time.monotonic() + 1.5)
            except Exception:
                pass
        body_aux = (_hls_video_manifest(session_aux, sign_url) if aux.group(2) == "video"
                    else _hls_subtitle_manifest(session_aux, sign_url))
        _send_hls_manifest(handler, body_aux)
        return
    hls_seg = parse_hls_path(path)
    if hls_seg:
        try:
            if hls_seg.get("kind") == "sub":
                session_sub = _hls_session(hls_seg)
                if not session_sub:
                    handler.send_error(404)
                    return
                payload = _hls_subtitle_vtt(session_sub, hls_seg["index"]).encode("utf-8")
                handler.send_response(200)
                handler.send_header("Content-Type", "text/vtt; charset=utf-8")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                if getattr(handler, "command", "") != "HEAD":
                    handler.wfile.write(payload)
            else:
                _serve_hls_segment(handler, hls_seg)
        except Exception as exc:
            print("[placeholder] HLS 分片响应失败: %s" % str(exc)[:120], flush=True)
            try:
                handler.send_error(404)
            except Exception:
                pass
        return
    parsed = parse_path(path)
    if not parsed:
        handler.send_error(404)
        return
    if item_id:
        _touch_wait_subtitle(item_id)
    # Load once before starting the request budget; timing.seconds accepts this
    # snapshot so configuring the deadline does not read config a second time.
    try:
        cfg = timing.timed(trace, "config_load", C.load)
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    request_deadline = request_started + timing.seconds("placeholder_request_seconds", cfg)
    # A GET starts a fresh playback attempt. Remove the previous attempt's
    # failure before status_for() can turn it into an immediate error clip.
    # _queue_playback also clears this key before enqueueing, but it runs in a
    # background thread and can start after this request has already rendered.
    range_header = handler.headers.get("Range") or ""
    if not isinstance(range_header, str):
        range_header = ""
    range_match = re.match(r"bytes=(\d+)-", range_header.strip())
    initial_get = handler.command == "GET" and not (
        range_match and int(range_match.group(1)) > 0)
    stale_playback_error = None
    if initial_get:
        try:
            wait_key = "%s:%s:%s" % (parsed["work_id"], parsed["season"], parsed["episode"])
            errs = dict(cfg.get("playback_errors") or {})
            stale_playback_error = errs.pop(wait_key, None)
            if stale_playback_error is not None:
                # Use the cleaned snapshot even if persistence fails, so this
                # request cannot render an old error as its current result.
                cfg = dict(cfg)
                cfg["playback_errors"] = errs
                _bounded_call(request_deadline, lambda: C.patch({"playback_errors": errs}), None)
        except Exception:
            pass
    # HLS mode only changes the placeholder URL's representation. Fresh
    # requests with an already available real video keep the native 302 path;
    # active HLS sessions append real segments instead of redirecting.
    hls_attempted = False
    if str(cfg.get("vod_mode") or "wait") == "hls":
        hls_attempted = True
        try:
            if _serve_hls(handler, path, parsed, cfg, redirect_url, sign_url,
                          request_started, trace, request_deadline,
                          stale_playback_error):
                return
        except Exception as exc:
            print("[placeholder] HLS 模式异常，回退提示 MP4: %s" % str(exc)[:120], flush=True)
    # The HLS fallback path continues into the existing wait/prompt flow below.
    info = timing.timed(trace, "status_lookup", lambda: _bounded_call(
        request_deadline,
        lambda: status_for(cfg, parsed["work_id"], parsed["season"],
                           parsed["episode"], parsed["movie"], True, trace), None))
    if not isinstance(info, dict):
        info = {"ok": False, "error": "状态查询超时或异常",
                "text": "播放状态暂时不可用，请稍后重试"}
    real = info.get("real_url")
    if real:
        _clear_wait_subtitle(item_id)
        handler.send_response(302)
        handler.send_header("Location", redirect_url(real) if redirect_url else real)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    # 播放同一占位片段的后续 Range 请求沿用同一片段文件，避免进度文案变化
    # 导致同一个播放会话中途换成不同大小的 MP4；重新点击播放（start=0）才刷新状态。
    rng = range_header
    range_start = int(range_match.group(1)) if range_match else 0
    active = _ACTIVE_CLIPS.get(path)
    if range_start > 0 and active and time.time() - active[1] < 4 * 3600 and os.path.isfile(active[0]):
        clip = active[0]
        _work = _bounded_call(request_deadline,
                              lambda: library.catalog_entry(parsed["work_id"]) or
                              library.get(_meta_dir(cfg), parsed["work_id"]), None)
        def _wait_real_active():
            if not _work:
                return ""
            latest = _bounded_call(request_deadline, lambda: timing.timed(trace, "config_load", C.load), {})
            real_now = _bounded_call(
                request_deadline, lambda: _find_real_url(
                    latest, _work, parsed["season"], parsed["episode"], parsed["movie"], trace), "")
            if real_now:
                _clear_wait_subtitle(item_id)
            return real_now
        try:
            timing.timed(trace, "placeholder_response_active", lambda: _serve_file(
                handler, clip, wait_real=_wait_real_active,
                redirect_url=redirect_url, wait_deadline=request_deadline))
            return
        except Exception as exc:
            print("[placeholder] 续传提示视频失败，改用备用流: %s" % str(exc)[:120], flush=True)
    if handler.command == "GET":
        try:
            import video_events
            video_events.request_playback(parsed["work_id"], parsed["season"], parsed["episode"])
        except Exception as exc:
            print("[placeholder] 播放事件通知失败: %s" % str(exc)[:120], flush=True)
    # 没有真实片源也没有进行中任务时，后台发起试看/追番下载，短轮询等待任务创建，
    # 让第一段提示视频就能显示当前下载任务/进度，而不是只有“正在准备”文案。
    if not info.get("task"):
        followed = False
        try:
            work = _bounded_call(request_deadline,
                                 lambda: library.catalog_entry(parsed["work_id"]) or
                                 library.get(_meta_dir(cfg), parsed["work_id"]), None)
            if work:
                threading.Thread(target=lambda _w=work: _queue_playback(
                    _w, parsed["season"], parsed["episode"], parsed["movie"], trace), daemon=True).start()
                title = str(work.get("title") or parsed["work_id"])
                ep_label = "本片" if parsed["movie"] else ("第 %d 集" % int(parsed["episode"]))
                followed = any(str(f.get("id")) == str(work.get("id")) for f in (cfg.get("follow") or []))
                if not info.get("task") and not info.get("error"):
                    # 事件驱动的任务队列：当前已有任务就显示任务进度；
                    # 没有任务就明确提示“已提交，等待开始下载”，不做固定时长轮询。
                    info = dict(info)
                    if followed:
                        info["text"] = "\n".join([
                            "《%s》%s" % (title, ep_label),
                            "已提交第 %d 季整季下载任务，等待开始下载（0%%）" % int(parsed["season"] or 1),
                            "播放历史季度会触发整季全部剧集下载，不只当前这一集",
                            "下载完成后重新点击播放即可观看",
                            "可在 Anifin 查看下载进度"])
                    else:
                        info["text"] = "\n".join([
                            "《%s》%s" % (title, ep_label),
                            "已提交单集试看下载任务，等待开始下载（0%%）",
                            "本次只会下载当前这一集用于试看",
                            "等待超时后会显示动态生成的视频流提示",
                            "想看完整系列并自动追番，可把视频标记为喜爱，或在 Anifin 加入追番（两种方式一样）"])
        except Exception as exc:                    # noqa: BLE001
            print("[placeholder] 播放触发下载失败: %s" % str(exc)[:120], flush=True)
    # 点播无真实视频时先触发下载，并短暂等待网盘离线完成（事件唤醒）。
    # 若在等待时间内下载完成写入真实 .strm，直接 302 到视频实现无缝播放；
    # 超过等待时间才返回实时提示视频流。
    wait_s = 0
    wait_started = time.perf_counter()
    wait_config_metrics = [0.0, 0]
    def _load_wait_config():
        started = time.perf_counter()
        try:
            return C.load()
        finally:
            wait_config_metrics[0] += (time.perf_counter() - started) * 1000
            wait_config_metrics[1] += 1
    if (not hls_attempted) and not info.get("real_url") and not info.get("error") and handler.command != "HEAD":
        try:
            import timing as _timing
            import video_events
            wait_s = _timing.seconds("placeholder_wait_seconds")
        except Exception:
            wait_s = 10
        try:
            if wait_s > 0:
                deadline = min(request_deadline, request_started + max(0.0, float(wait_s)))
                _w = _bounded_call(
                    deadline,
                    lambda: library.catalog_entry(parsed["work_id"]) or
                    library.get(_meta_dir(cfg), parsed["work_id"]), None)
                wait_key = "%s:%s:%s" % (parsed["work_id"], parsed["season"], parsed["episode"])
                start_sec = int(time.time())
                ver = video_events.version()
                while True:
                    try:
                        cfg_now = _bounded_call(deadline, _load_wait_config, {})
                        real_now = (_bounded_call(
                            deadline, lambda: _find_real_url(
                                cfg_now, _w, parsed["season"], parsed["episode"], parsed["movie"], trace), "")
                            if _w else "")
                        if real_now:
                            real = real_now
                            break
                        perr = ((cfg_now.get("playback_errors") or {}).get(wait_key) or {})
                        try:
                            err_at = int(perr.get("at") or 0)
                        except (TypeError, ValueError):
                            err_at = 0
                        if (perr.get("error") and err_at >= start_sec
                                and perr != stale_playback_error):
                            break
                    except Exception:
                        pass
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    ver = video_events.wait(ver, remaining)
        except Exception as exc:
            print("[placeholder] 等待真实视频时异常，直接返回提示流: %s" % str(exc)[:120], flush=True)
    if wait_s > 0:
        timing.emit(trace, "wait_cloud", (time.perf_counter() - wait_started) * 1000)
        timing.emit(trace, "config_load_wait", wait_config_metrics[0],
                    count=wait_config_metrics[1])
    if real and not info.get("real_url"):
        _clear_wait_subtitle(item_id)
        handler.send_response(302)
        handler.send_header("Location", redirect_url(real) if redirect_url else real)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    if not info.get("real_url"):
        cfg_latest = _bounded_call(
            request_deadline, lambda: timing.timed(trace, "config_load", C.load), cfg)
        latest_info = timing.timed(trace, "status_lookup_refresh", lambda: _bounded_call(
            request_deadline,
            lambda: status_for(cfg_latest, parsed["work_id"], parsed["season"],
                               parsed["episode"], parsed["movie"],
                               # The wait loop checked the URL on its final
                               # iteration; refresh task text without resolving
                               # the same URL a second time. Keep the final
                               # race-closing lookup when no wait was done.
                               not (wait_s > 0 and handler.command != "HEAD"), trace), None))
        if isinstance(latest_info, dict) and latest_info.get("real_url"):
            real = latest_info.get("real_url")
            _clear_wait_subtitle(item_id)
            handler.send_response(302)
            handler.send_header("Location", redirect_url(real) if redirect_url else real)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if isinstance(latest_info, dict):
            info = latest_info
    # 提示视频生成与等待共用同一个请求 deadline，不额外延长；等待耗尽预算时
    # _bounded_call 立即返回空并回退内置通用 MP4。
    wait_mode = str(cfg_latest.get("vod_mode") or "hls") == "wait"
    _work = _bounded_call(request_deadline,
                          lambda: library.catalog_entry(parsed["work_id"]) or
                          library.get(_meta_dir(cfg_latest), parsed["work_id"]), None)
    wait_subtitle_ok = (
        wait_mode and handler.command == "GET" and range_start == 0
        and bool(_wait_subtitle_key(item_id))
        and bool(_normalize_wait_user_id(user_id))
        and _work is not None)
    registered = False
    if wait_subtitle_ok:
        registered = _register_wait_subtitle(item_id, user_id, parsed, _work)
    if wait_mode and registered:
        clip = timing.timed(trace, "clip_generate", lambda: _bounded_call(
            request_deadline, lambda: make_long_spinner_clip(cfg=cfg_latest), ""))
    else:
        # Without a registered subtitle session the wait spinner would have no
        # status text (direct /v/placeholder/, missing claims, missing work, or
        # range continuation), so fall back to the status-text prompt clip.
        clip = timing.timed(trace, "clip_generate", lambda: _bounded_call(
            request_deadline, lambda: _prompt_clip(info.get("text") or "正在准备播放"), ""))
    if not clip:
        clip = os.path.join(os.path.dirname(__file__), "assets", "placeholder-fallback.mp4")
    _ACTIVE_CLIPS[path] = (clip, time.time())
    def _wait_real():
        if not _work:
            return ""
        latest = _bounded_call(request_deadline, lambda: timing.timed(trace, "config_load", C.load), {})
        real_now = _bounded_call(
            request_deadline, lambda: _find_real_url(
                latest, _work, parsed["season"], parsed["episode"], parsed["movie"], trace), "")
        if real_now:
            _clear_wait_subtitle(item_id)
        return real_now
    try:
        timing.timed(trace, "placeholder_response", lambda: _serve_file(
            handler, clip, wait_real=_wait_real, redirect_url=redirect_url,
            wait_deadline=request_deadline))
    except Exception as exc:
        print("[placeholder] 提示流读取失败，切换内置 MP4: %s" % str(exc)[:120], flush=True)
        fallback = os.path.join(os.path.dirname(__file__), "assets", "placeholder-fallback.mp4")
        _ACTIVE_CLIPS[path] = (fallback, time.time())
        timing.timed(trace, "placeholder_response_fallback", lambda: _serve_file(
            handler, fallback, redirect_url=redirect_url))
