"""未下载分集的 HLS 占位视频流。

元数据里的占位 .strm 指向 `/v/placeholder/<work_id>/S01E01` 或 `.../movie`。
播放请求到达时：
- 已有真实视频/.strm → 302 到真实播放地址；
- 真实视频未就绪 → 先按 placeholder_wait_seconds 等待，超时后返回占位 HLS 流
  （内置 6 秒 4K 占位视频按 3 秒拆成两个 fMP4 分片循环，状态字幕走 HLS WebVTT 轨道）；
- 真实视频就绪后默认把原视频流式封装为渐进 fMP4 分片，每完成一片立即追加到同一
  HLS 会话（init.mp4 + 单调编号 .m4s），第一片就绪即可续播；endlist 等待重新点播，
  旧 continue 值对 fMP4 占位同样走渐进 fMP4 续播，legacy TS 占位保留 2 秒 TS 续播；
  续播失败或复杂片源时占位清单继续循环增长，不写 #EXT-X-ENDLIST；
- 未加入喜爱 → 同时触发单集试看下载。
"""
import hashlib
import json
import math
import os
import re
import select
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid

import config as C
import meta_layout as ML
import library
import timing
import hls_utils

PREFIX = "/v/placeholder/"
_RE = re.compile(r"^/v/placeholder/([0-9a-fA-F]{6,24})/(?:S(\d+)E(\d+)|movie)(?:\.mp4)?/?$")
_HLS_RE = re.compile(r"^/v/placeholder/([0-9a-fA-F]{6,24})/(?:S(\d+)E(\d+)|movie)/hls/(ph|real|sub)/(init\.mp4|\d+\.(?:ts|m4s|vtt))$")
_HLS_SEG_DURATION = 3.0
# HLS WebVTT status subtitle segments share the 3s video segment duration.
_HLS_SUB_SEG_DURATION = _HLS_SEG_DURATION
_HLS_STATUS_REFRESH_INTERVAL = 0.5
_HLS_FRAME_RATE = 24
# The bundled 6s asset has a two-frame B-frame delay; copy-trimming at the
# 3s midpoint needs this lead so both halves contain exactly 72 frames.
_HLS_PLACEHOLDER_HALF_LEAD = 2.0 / _HLS_FRAME_RATE
_HLS_INITIAL_SEGMENTS = 2
_HLS_MAX_PLACEHOLDER_SEGMENTS = 7200
_HLS_TTL = 4 * 3600
_HLS_SPINNER_CACHE_VERSION = "hls-ph-spinner-v10"
_HLS_PLACEHOLDER_ASSET = os.path.join("assets", "placeholder-loop.mp4")
_HLS_REAL_TIMEOUT = 1800
_HLS_FMP4_MIN_FRAGMENT_SECONDS = 2.0
_HLS_FMP4_MAX_FRAGMENT_SECONDS = 4.0
_HLS_FMP4_POLL_SECONDS = 0.2
# HLS target duration must stay stable for the playlist lifetime. fMP4 final
# fragments are keyframe-aligned and may be longer than the placeholder's 3s
# cadence on long-GOP sources; reserve a fixed upper bound from session start.
_HLS_FMP4_TARGET_DURATION = 12
_HLS_READY_HOLD_SECONDS = 2.0
_HLS_READY_TEXT = "视频已就绪，请重新点击播放"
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
_HLS_PTS_CACHE = {}
_HLS_PTS_LOCK = threading.Lock()
# Subtitle lines wrap by display columns: full-width CJK glyphs count as 2.
_HLS_SUBTITLE_WIDTH = 40
_TRIGGER_LOCK = threading.Lock()
_TRIGGERED = {}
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
    kind, filename = m.group(4), m.group(5)
    ext = filename.rsplit(".", 1)[-1]
    index = -1 if filename == "init.mp4" else int(filename.rsplit(".", 1)[0])
    if kind == "sub":
        if ext != "vtt":
            return None
    elif kind in ("ph", "real"):
        if ext == "mp4":
            if filename != "init.mp4":
                return None
        elif ext not in ("ts", "m4s", "vtt"):
            return None
    else:
        return None
    if season is None:
        return {"work_id": wid, "movie": True, "season": 1, "episode": 1,
                "kind": kind, "index": index, "ext": ext}
    return {"work_id": wid, "movie": False, "season": int(season),
            "episode": int(ep), "kind": kind, "index": index, "ext": ext}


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
        text = str(task["progress_text"])
        if "115 离线下载" in text and _hls_percent(text) < 100:
            if (str(task.get("cloud_status") or "") == "2"
                    or _hls_percent(task.get("progress")) >= 100):
                return "115 离线下载 100%"
        return text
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
    if not followed:
        try:
            import video_manager as _vm
            refresh = _vm.VideoManager(cfg).source_refresh_state(wid, season, ep)
        except Exception:
            refresh = {}
        if refresh.get("status") == "running":
            progress = ""
            if refresh.get("total"):
                progress = "（%s/%s）" % (refresh.get("done", 0), refresh.get("total"))
            return {"ok": True, "text": "\n".join([
                "《%s》%s" % (title, ep_label),
                "已触发来源刷新，正在刷新%s" % progress,
                str(refresh.get("current") or "正在搜索可用来源"),
                "找到来源后会自动加入单集下载",
                "当前播放的是动态生成的视频流提示"]), "refreshing": True}
        if refresh.get("status") == "failed":
            error = str(refresh.get("error") or "来源刷新失败")[:120]
            return {"ok": True, "text": "\n".join([
                "《%s》%s" % (title, ep_label),
                "来源刷新完成，但未能开始下载：" + error,
                "可稍后重新点击播放，或手动刷新视频来源"]), "error": error}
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


# ---------------- 占位 HLS 工具 ----------------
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


def _char_width(ch):
    """Display columns for one character: full-width forms count as 2."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text):
    return sum(_char_width(ch) for ch in str(text or ""))


def _wrap_lines(text, width=40):
    """Split text into display-width-limited lines, preserving explicit breaks."""
    width = max(2, int(width))
    out = []
    for raw_line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        buf = []
        used = 0
        for ch in line:
            ch_width = _char_width(ch)
            if buf and used + ch_width > width:
                out.append("".join(buf).rstrip())
                buf = []
                used = 0
                if ch.isspace():
                    continue
            if not buf and ch.isspace():
                continue
            buf.append(ch)
            used += ch_width
        if buf:
            out.append("".join(buf).rstrip())
    return out


def _wrap(text, width=_HLS_SUBTITLE_WIDTH, max_lines=8):
    out = _wrap_lines(text, width)
    if max_lines and len(out) > int(max_lines):
        out = out[:int(max_lines)]
    return "\n".join(out)


def _hls_subtitle_caption(title, status):
    """Compose the title and status as wrapped multi-line subtitle text."""
    lines = []
    for value in (title, status):
        lines.extend(_wrap_lines(value, _HLS_SUBTITLE_WIDTH))
    return "\n".join(lines) or "正在准备播放"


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


# ---------------- HLS 占位流 ----------------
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


def _hls_compat_key(key):
    return tuple(key) + ("ts",)


def _hls_header_value(headers, name):
    if not headers:
        return None
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return value
    lname = str(name).lower()
    try:
        for key, val in headers.items():
            if str(key).lower() == lname:
                return val
    except Exception:
        pass
    return None


def _hls_request_compat_ts(handler):
    """FFmpeg-family clients cannot reinitialize MOV across EXT-X-MAP changes.

    FFmpeg's HTTP client (also used by mpv/ffprobe and server-side transcode)
    sends Icy-MetaData; browsers and Apple players do not.  Keep the fMP4 path
    for browser/SenPlayer and serve the FFmpeg family a TS-compat variant.
    """
    headers = getattr(handler, "headers", None) or {}
    if _hls_header_value(headers, "Icy-MetaData") is not None:
        return True
    ua = str(_hls_header_value(headers, "User-Agent") or "")
    return bool(re.search(r"(?:ffmpeg|ffprobe|lavf|mpv|vlc)", ua, re.I))


def _hls_session(parsed, compat=None):
    key = _hls_key(parsed)
    with _HLS_LOCK:
        if compat is None:
            ext = str(parsed.get("ext") or "")
            if ext == "ts":
                session = _HLS_SESSIONS.get(_hls_compat_key(key))
                if session is not None:
                    return session
            return _HLS_SESSIONS.get(key)
        if compat:
            return _HLS_SESSIONS.get(_hls_compat_key(key))
        return _HLS_SESSIONS.get(key)


def _hls_disable_mp4_tkhd_enabled(path):
    """Clear tkhd enabled flags so FFmpeg does not mark fMP4 streams default.

    FFmpeg's mov demuxer sets AV_DISPOSITION_DEFAULT for enabled tkhd tracks.
    Without this, ffmpeg/ffprobe always prefer the fMP4 variant over the TS
    compatibility variant in the same master playlist.  hls.js and browsers
    receive the unmodified init file.
    """
    try:
        with open(path, "rb") as fh:
            data = bytearray(fh.read())
        pos = 0
        changed = False
        while True:
            idx = data.find(b"tkhd", pos)
            if idx < 4 or idx + 8 > len(data):
                break
            p = idx + 4
            if p + 4 <= len(data):
                flags = (data[p + 1] << 16) | (data[p + 2] << 8) | data[p + 3]
                if flags & 1:
                    data[p + 3] &= 0xFE
                    changed = True
            pos = idx + 4
        if changed:
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        return changed
    except OSError:
        return False


def _hls_ready_mode(cfg=None):
    value = (cfg or {}).get("placeholder_hls_ready_mode")
    return value if value in ("continue", "fmp4", "endlist") else "fmp4"


def _hls_mp4_children(data, start, end):
    """Yield (kind, payload_start, payload_end) for the MP4 boxes in a range."""
    off = start
    while off + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, off)
        header = 8
        if size == 1:
            if off + 16 > end:
                return
            size = struct.unpack_from(">Q", data, off + 8)[0]
            header = 16
        elif size == 0:
            size = end - off
        if size < header or off + size > end:
            return
        yield kind, off + header, off + size
        off += size


def _hls_mp4_parse_init(data):
    """Return (track info by id, trex default sample durations) from fMP4 init."""
    tracks = {}
    defaults = {}
    for kind, body, end in _hls_mp4_children(data, 0, len(data)):
        if kind != b"moov":
            continue
        for k2, b2, e2 in _hls_mp4_children(data, body, end):
            if k2 == b"trak":
                track_id = 0
                timescale = 0
                handler = b""
                for k3, b3, e3 in _hls_mp4_children(data, b2, e2):
                    if k3 == b"tkhd" and e3 - b3 >= 16:
                        version = data[b3]
                        off = b3 + (20 if version == 1 else 12)
                        if off + 4 <= e3:
                            track_id = struct.unpack_from(">I", data, off)[0]
                    elif k3 == b"mdia":
                        for k4, b4, e4 in _hls_mp4_children(data, b3, e3):
                            if k4 == b"mdhd" and e4 - b4 >= 16:
                                version = data[b4]
                                off = b4 + (20 if version == 1 else 12)
                                if off + 4 <= e4:
                                    timescale = struct.unpack_from(">I", data, off)[0]
                            elif k4 == b"hdlr" and e4 - b4 >= 12:
                                handler = bytes(data[b4 + 8:b4 + 12])
                if track_id and timescale:
                    tracks[track_id] = {"timescale": timescale, "handler": handler}
            elif k2 == b"mvex":
                for k3, b3, e3 in _hls_mp4_children(data, b2, e2):
                    if k3 == b"trex" and e3 - b3 >= 16:
                        track_id = struct.unpack_from(">I", data, b3 + 4)[0]
                        defaults[track_id] = struct.unpack_from(">I", data, b3 + 12)[0]
    return tracks, defaults


def _hls_mp4_fragment_duration(moof, tracks, defaults):
    """Return the video/audio duration in seconds for one fragmented MP4 moof."""
    if not moof:
        return 0.0
    video_duration = 0.0
    audio_duration = 0.0
    for kind, body, end in _hls_mp4_children(moof, 0, len(moof)):
        if kind != b"moof":
            continue
        for k2, b2, e2 in _hls_mp4_children(moof, body, end):
            if k2 != b"traf":
                continue
            track_id = 0
            tfhd_duration = None
            total_ticks = 0
            for k3, b3, e3 in _hls_mp4_children(moof, b2, e2):
                if k3 == b"tfhd" and e3 - b3 >= 8:
                    flags = int.from_bytes(moof[b3 + 1:b3 + 4], "big")
                    track_id = struct.unpack_from(">I", moof, b3 + 4)[0]
                    pos = b3 + 8
                    if flags & 0x000001:
                        pos += 8
                    if flags & 0x000002:
                        pos += 4
                    if flags & 0x000008 and pos + 4 <= e3:
                        tfhd_duration = struct.unpack_from(">I", moof, pos)[0]
                        pos += 4
                elif k3 == b"trun" and e3 - b3 >= 8:
                    flags = int.from_bytes(moof[b3 + 1:b3 + 4], "big")
                    count = struct.unpack_from(">I", moof, b3 + 4)[0]
                    pos = b3 + 8
                    if flags & 0x000001:
                        pos += 4
                    if flags & 0x000004:
                        pos += 4
                    if flags & 0x000100:
                        stride = 4 * sum(1 for bit in
                                         (0x100, 0x200, 0x400, 0x800) if flags & bit)
                        if stride:
                            for _ in range(count):
                                if pos + 4 > e3:
                                    break
                                total_ticks += struct.unpack_from(">I", moof, pos)[0]
                                pos += stride
                    else:
                        default = (tfhd_duration if tfhd_duration is not None
                                   else defaults.get(track_id, 0))
                        total_ticks += count * int(default or 0)
            if not track_id:
                continue
            info = tracks.get(track_id) or {}
            timescale = int(info.get("timescale") or 0)
            if timescale <= 0 or total_ticks <= 0:
                continue
            duration = total_ticks / float(timescale)
            handler = info.get("handler")
            if handler == b"vide":
                video_duration = max(video_duration, duration)
            elif handler == b"soun":
                audio_duration = max(audio_duration, duration)
    return max(video_duration, audio_duration)


def _hls_mp4_shift_timestamps(data, offset_seconds, tracks):
    """Add offset_seconds to every track's tfdt inside fragmented MP4 moofs."""
    if not data or offset_seconds <= 0 or not tracks:
        return data
    buf = bytearray(data)
    for kind, body, end in _hls_mp4_children(buf, 0, len(buf)):
        if kind != b"moof":
            continue
        for k2, b2, e2 in _hls_mp4_children(buf, body, end):
            if k2 != b"traf":
                continue
            track_id = 0
            tfdt_pos = None
            tfdt_version = 0
            for k3, b3, e3 in _hls_mp4_children(buf, b2, e2):
                if k3 == b"tfhd" and e3 - b3 >= 8:
                    track_id = struct.unpack_from(">I", buf, b3 + 4)[0]
                elif k3 == b"tfdt" and e3 - b3 >= 8:
                    tfdt_pos = b3
                    tfdt_version = buf[b3]
            info = tracks.get(track_id) or {}
            timescale = int(info.get("timescale") or 0)
            if tfdt_pos is None or timescale <= 0:
                continue
            delta = int(round(float(offset_seconds) * timescale))
            if delta <= 0:
                continue
            if tfdt_version == 0:
                old = struct.unpack_from(">I", buf, tfdt_pos + 4)[0]
                struct.pack_into(">I", buf, tfdt_pos + 4,
                                 (old + delta) & 0xFFFFFFFF)
            else:
                old = struct.unpack_from(">Q", buf, tfdt_pos + 4)[0]
                struct.pack_into(">Q", buf, tfdt_pos + 4, old + delta)
    return bytes(buf)


def _hls_mp4_split_fragment(src, init_path, segment_path):
    """Split an FFmpeg fragmented MP4 into one init section and media bytes."""
    init_tmp, segment_tmp = init_path + ".tmp", segment_path + ".tmp"
    in_media = False
    wrote_media = False
    try:
        with open(src, "rb") as inp, open(init_tmp, "wb") as init, open(segment_tmp, "wb") as segment:
            while True:
                header = inp.read(8)
                if not header:
                    break
                if len(header) != 8:
                    raise OSError("truncated MP4 box header")
                size, kind = struct.unpack(">I4s", header)
                head = header
                if size == 1:
                    ext = inp.read(8)
                    if len(ext) != 8:
                        raise OSError("truncated MP4 extended box size")
                    size = struct.unpack(">Q", ext)[0]
                    head += ext
                elif size == 0:
                    size = os.fstat(inp.fileno()).st_size - inp.tell() + 8
                if size < len(head):
                    raise OSError("invalid MP4 box size")
                if kind == b"moof":
                    in_media = True
                if kind == b"mfra":
                    inp.seek(size - len(head), os.SEEK_CUR)
                    continue
                out = segment if in_media else init
                out.write(head)
                remaining = size - len(head)
                while remaining:
                    block = inp.read(min(1024 * 1024, remaining))
                    if not block:
                        raise OSError("truncated MP4 box")
                    out.write(block)
                    remaining -= len(block)
                if in_media:
                    wrote_media = True
        if not wrote_media or os.path.getsize(init_tmp) <= 16 or os.path.getsize(segment_tmp) <= 16:
            raise OSError("fragmented MP4 has no init or media data")
        if not os.path.exists(init_path):
            os.replace(init_tmp, init_path)
        else:
            os.unlink(init_tmp)
        os.replace(segment_tmp, segment_path)
        return True
    except Exception:
        for path in (init_tmp, segment_tmp):
            try:
                os.unlink(path)
            except OSError:
                pass
        return False


def _hls_make_fmp4(source, init_path, segment_path, *,
                   offset=0.0, limit_duration=None, source_offset=0.0,
                   silent_audio=False, timeout=30):
    """Mux one fMP4 media segment (video + optional audio)."""
    if os.path.isfile(segment_path) and os.path.getsize(segment_path) > 256:
        return True
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return False
    os.makedirs(os.path.dirname(segment_path), exist_ok=True)
    full_path = segment_path + ".full.mp4"
    init_tmp = init_path + ".tmp"
    try:
        cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
        if float(source_offset) > 0:
            # The bundled loop has IDRs at 0s and 3s; input seeking lands on
            # the second half's keyframe while audio input starts at 0.
            cmd += ["-ss", "%.6f" % max(0.0, float(source_offset))]
        cmd += ["-i", source]
        if silent_audio:
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        cmd += ["-map", "0:v:0"]
        if silent_audio:
            cmd += ["-map", "1:a:0"]
        else:
            cmd += ["-map", "0:a:0?"]
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-ar", "48000", "-ac", "2",
                "-movflags", "+empty_moov+default_base_moof+frag_keyframe+separate_moof"]
        if limit_duration is not None:
            limit = max(0.1, float(limit_duration) - _HLS_PLACEHOLDER_HALF_LEAD)
            cmd += ["-t", "%.6f" % limit]
        cmd += ["-f", "mp4", full_path]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=max(1, float(timeout)), check=True, env=_ffmpeg_env(ff))
        if not _hls_mp4_split_fragment(full_path, init_path, segment_path):
            return False
        if float(offset) > 0:
            try:
                with open(init_path, "rb") as fh:
                    tracks, _defaults = _hls_mp4_parse_init(fh.read())
                with open(segment_path, "rb") as fh:
                    media = fh.read()
                shifted = _hls_mp4_shift_timestamps(media, float(offset), tracks)
                shift_tmp = segment_path + ".shift.tmp"
                with open(shift_tmp, "wb") as fh:
                    fh.write(shifted)
                os.replace(shift_tmp, segment_path)
            except Exception:
                try:
                    os.unlink(segment_path + ".shift.tmp")
                except OSError:
                    pass
                raise
        return True
    except Exception as exc:
        print("[placeholder] fMP4 片段封装失败：%s" % str(exc)[:120], flush=True)
        return False
    finally:
        for path in (full_path, init_tmp):
            if not path:
                continue
            try:
                os.unlink(path)
            except OSError:
                pass


def _hls_real_fmp4_stream(session, ff, source, probe, rdir, timeout=None):
    """Stream ffmpeg fragmented MP4 output into init.mp4 + published .m4s files.

    Returns (published_count, ffmpeg_returncode, reason, timed_out). Each
    moof+mdat fragment is renamed into place and appended to the session as
    soon as its mdat completes, so the HLS playlist exposes the first fragment
    before the rest of the episode has been remuxed.
    """
    init_path = os.path.join(rdir, "init.mp4")
    init_tmp = init_path + ".tmp"
    total_timeout = float(timeout or _HLS_REAL_TIMEOUT)
    cmd = [
        ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", source,
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        "-ar", "48000", "-ac", "2",
    ]
    if str(probe.get("codec_name") or "") == "hevc":
        cmd += ["-tag:v", "hvc1"]
    cmd += [
        # Start every fragment on a keyframe. Do not add -frag_duration: on
        # long-GOP sources it cuts mid-GOP fragments that are not decodable on
        # their own. min_frag_duration only coalesces shorter keyframe cycles.
        "-movflags", "+empty_moov+default_base_moof+frag_keyframe",
        "-min_frag_duration", str(int(_HLS_FMP4_MIN_FRAGMENT_SECONDS * 1_000_000)),
        "-f", "mp4", "-",
    ]
    err_path = os.path.join(rdir, "ffmpeg.err")
    err_fh = open(err_path, "w+", encoding="utf-8", errors="ignore")
    proc = None
    init_fh = None
    seg_fh = None
    seg_tmp = ""
    published = 0
    rc = None
    reason = ""
    timed_out = False
    init_done = False
    target_limit = int(session.get("playlist_target_duration") or
                       (_HLS_FMP4_TARGET_DURATION
                        if str(session.get("ready_mode") or "") == "fmp4" else 0))
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=err_fh, bufsize=0, env=_ffmpeg_env(ff))
        with _HLS_LOCK:
            session["proc"] = proc
        fd = proc.stdout.fileno()
        init_fh = open(init_tmp, "wb")
        init_mem = bytearray()
        tracks, defaults = {}, {}
        media_started = False
        seg_index = 0
        seg_moof = bytearray()
        seg_duration = 0.0
        first_logged = False
        box = None
        buf = bytearray()
        started = time.monotonic()
        eof = False

        def drop_segment_file():
            nonlocal seg_fh, seg_tmp
            if seg_fh is not None:
                try:
                    seg_fh.close()
                except OSError:
                    pass
                seg_fh = None
            if seg_tmp:
                try:
                    os.unlink(seg_tmp)
                except OSError:
                    pass
                seg_tmp = ""

        def finalize_init():
            nonlocal init_fh, init_done, tracks, defaults
            if init_fh is not None:
                try:
                    init_fh.flush()
                    init_fh.close()
                finally:
                    init_fh = None
            if init_done:
                return
            if os.path.getsize(init_tmp) <= 16:
                raise OSError("fragmented MP4 init segment is empty")
            os.replace(init_tmp, init_path)
            init_done = True
            tracks, defaults = _hls_mp4_parse_init(bytes(init_mem))

        def begin_box(kind, header, size):
            nonlocal media_started, seg_fh, seg_tmp, seg_moof, seg_duration
            payload = size - len(header)
            if not media_started:
                if kind == b"moof":
                    finalize_init()
                    media_started = True
                    seg_tmp = os.path.join(rdir, "real_%05d.m4s.tmp" % seg_index)
                    seg_fh = open(seg_tmp, "wb")
                    seg_fh.write(header)
                    seg_moof = bytearray(header)
                    seg_duration = 0.0
                    return {"kind": kind, "remaining": payload, "target": "moof"}
                if kind == b"mfra":
                    return {"kind": kind, "remaining": payload, "target": "skip"}
                init_fh.write(header)
                init_mem.extend(header)
                return {"kind": kind, "remaining": payload, "target": "init"}
            if kind == b"moof":
                drop_segment_file()
                seg_tmp = os.path.join(rdir, "real_%05d.m4s.tmp" % seg_index)
                seg_fh = open(seg_tmp, "wb")
                seg_fh.write(header)
                seg_moof = bytearray(header)
                seg_duration = 0.0
                return {"kind": kind, "remaining": payload, "target": "moof"}
            if kind == b"mfra":
                return {"kind": kind, "remaining": payload, "target": "skip"}
            if seg_fh is not None:
                seg_fh.write(header)
                return {"kind": kind, "remaining": payload, "target": "seg"}
            return {"kind": kind, "remaining": payload, "target": "skip"}

        def write_payload(current, chunk):
            target = current["target"]
            if target == "init":
                init_fh.write(chunk)
                init_mem.extend(chunk)
            elif target == "moof":
                seg_fh.write(chunk)
                seg_moof.extend(chunk)
            elif target == "seg":
                seg_fh.write(chunk)

        def finish_box(current):
            nonlocal seg_fh, seg_tmp, seg_index, seg_duration, seg_moof
            nonlocal published, first_logged
            if current["target"] == "moof":
                seg_duration = _hls_mp4_fragment_duration(
                    bytes(seg_moof), tracks, defaults)
                if (target_limit > 0 and math.isfinite(seg_duration)
                        and seg_duration > target_limit + 0.01):
                    raise OSError(
                        "fragment duration %.3fs exceeds target duration %ds"
                        % (seg_duration, target_limit))
                seg_moof = bytearray()
                return
            if current["target"] == "seg" and current["kind"] == b"mdat":
                seg_fh.flush()
                seg_fh.close()
                seg_fh = None
                name = "real_%05d.m4s" % seg_index
                final_path = os.path.join(rdir, name)
                os.replace(seg_tmp, final_path)
                seg_tmp = ""
                duration = seg_duration
                if not (math.isfinite(duration) and duration > 0):
                    duration = _HLS_FMP4_MIN_FRAGMENT_SECONDS
                duration = max(0.001, float(duration))
                appended = False
                with _HLS_LOCK:
                    segments = session.setdefault("real_segments", [])
                    if seg_index == len(segments):
                        segments.append((name, duration))
                        target_duration = max(1, int(math.ceil(duration)))
                        session["real_target_duration"] = max(
                            int(session.get("real_target_duration") or 1),
                            target_duration)
                        appended = True
                if appended:
                    published += 1
                if not first_logged:
                    first_logged = True
                    print("[placeholder] HLS 真实视频渐进 fMP4 首片已就绪：%s (%.3fs)"
                          % (name, duration), flush=True)
                seg_index += 1
                seg_duration = 0.0

        def consume_available():
            nonlocal box
            while True:
                if box is None:
                    if len(buf) < 8:
                        return
                    size, kind = struct.unpack_from(">I4s", buf, 0)
                    header_len = 8
                    if size == 1:
                        if len(buf) < 16:
                            return
                        size = struct.unpack_from(">Q", buf, 8)[0]
                        header_len = 16
                    if size < header_len:
                        raise OSError("invalid fragmented MP4 box size")
                    header = bytes(buf[:header_len])
                    del buf[:header_len]
                    box = begin_box(kind, header, size)
                    if not box["remaining"]:
                        current = box
                        box = None
                        finish_box(current)
                        continue
                take = min(len(buf), box["remaining"])
                if take:
                    chunk = bytes(buf[:take])
                    del buf[:take]
                    write_payload(box, chunk)
                    box["remaining"] -= take
                if box["remaining"]:
                    return
                current = box
                box = None
                finish_box(current)

        while True:
            if buf:
                consume_available()
            if eof:
                if buf or box is not None:
                    raise OSError("truncated fragmented MP4 output")
                break
            if time.monotonic() - started > total_timeout:
                timed_out = True
                reason = "ffmpeg 渐进封装超时"
                break
            ready, _w, _x = select.select([fd], [], [], _HLS_FMP4_POLL_SECONDS)
            if ready:
                chunk = os.read(fd, 256 * 1024)
                if chunk:
                    buf.extend(chunk)
                else:
                    eof = True
    except Exception as exc:
        reason = str(exc)[:160]
    finally:
        if init_fh is not None:
            try:
                init_fh.close()
            except OSError:
                pass
        if not init_done:
            try:
                os.unlink(init_tmp)
            except OSError:
                pass
        if seg_fh is not None or seg_tmp:
            try:
                if seg_fh is not None:
                    seg_fh.close()
                if seg_tmp:
                    os.unlink(seg_tmp)
            except OSError:
                pass
        if proc is not None:
            if (timed_out or reason) and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                rc = proc.wait()
            except Exception:
                rc = proc.poll()
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
        if not reason:
            try:
                err_fh.flush()
                err_fh.seek(0)
                err = (err_fh.read() or "").strip()
            except Exception:
                err = ""
            if rc != 0:
                reason = ((err.splitlines()[-1] if err else "")
                          or ("ffmpeg 退出码 %s" % rc))[:160]
        try:
            err_fh.close()
        except Exception:
            pass
        with _HLS_LOCK:
            session["proc"] = None
    return published, rc, reason, timed_out


def _hls_hold_ready(session, now=None, cfg=None):
    """Keep an endlist-mode placeholder session alive with the ready prompt."""
    now = time.time() if now is None else now
    with _HLS_LOCK:
        session["ready"] = True
        if not session.get("ready_at"):
            session["ready_at"] = now
        session["ph_text"] = _HLS_READY_TEXT
        subtitles = bool(session.get("subtitles", True))
    if not subtitles:
        _hls_kick_placeholder_ts(session, _HLS_READY_TEXT, cfg=cfg)


def hls_current_stream_info(path):
    """Return real HLS stream parameters once real segments are being served."""
    parsed = parse_path(path)
    if not parsed:
        return {}
    session = _hls_session(parsed) or _hls_session(parsed, compat=True)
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
    for rdir in (session.get("real_dir"), session.get("ph_dir")):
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
        active_dirs = set()
        for active in _HLS_SESSIONS.values():
            for key_name in ("real_dir", "ph_dir"):
                value = str(active.get(key_name) or "")
                if value:
                    active_dirs.add(value)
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
            ended_at = float(session.get("endlist_served_at") or 0)
            if (now - last > _HLS_TTL
                    or (ended_at and now - ended_at >= _HLS_ENDLIST_GRACE)):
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


def _hls_placeholder_asset_path():
    return os.path.join(os.path.dirname(__file__), _HLS_PLACEHOLDER_ASSET)


def _hls_use_static_video(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    return bool(cfg.get("placeholder_hls_subtitles", True)) and not bool(
        cfg.get("placeholder_legacy_text_video", False))


def _hls_placeholder_profile(cfg=None):
    return "High" if _hls_use_static_video(cfg) else "Constrained Baseline"


def _hls_placeholder_codec(cfg=None, static=True):
    width, height = _hls_dimensions(cfg)
    level = _hls_h264_level(width, height)
    if static:
        return _hls_h264_codec_string("High", level)
    return "avc1.42c0%02x" % level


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


def _hls_probe_source(ff, source, cfg=None, require_placeholder_format=False,
                      require_h264=False):
    """Probe whether the real source can be used by the HLS placeholder flow.

    fMP4 continuation keeps the original H.264/HEVC codec and dimensions.
    Legacy TS continuation still requires an exact placeholder H.264 match;
    compat TS also rejects non-H.264 sources because H.264 placeholder TS
    cannot switch codec mid-playlist.
    """
    fp = _find_ffprobe(ff)
    if not fp:
        return {"ok": False, "reason": "ffprobe 不可用"}
    try:
        res = subprocess.run(
            [fp, "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,profile,level,width,height,pix_fmt,avg_frame_rate,r_frame_rate,channels,sample_rate,bit_rate",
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
    codec_name = str(stream.get("codec_name") or "").lower()
    rate = (_hls_frame_rate(stream.get("avg_frame_rate"))
            or _hls_frame_rate(stream.get("r_frame_rate")))
    codec = (_hls_h264_codec_string(stream.get("profile"), stream.get("level"))
             if codec_name == "h264" else "")
    try:
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (TypeError, ValueError):
        width, height = 0, 0
    if not codec_name or width <= 0 or height <= 0 or rate <= 0:
        return {"ok": False, "reason": "无法确认视频格式参数"}
    if require_h264 and codec_name != "h264":
        return {"ok": False, "reason": "HLS TS 兼容续播仅支持 H.264 视频源"}
    if codec_name == "hevc":
        codec = "hvc1.1.6.L%d.B0" % int(stream.get("level") or 120)
    elif codec_name not in ("h264", "hevc"):
        return {"ok": False, "reason": "当前播放器续播暂不支持 %s 视频编码" % codec_name}
    if not codec:
        return {"ok": False, "reason": "无法确认视频编码参数"}
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if not math.isfinite(duration) or duration <= 0:
        duration = 0
    if require_placeholder_format:
        expected_width, expected_height = _hls_dimensions(cfg)
        expected_level = _hls_h264_level(expected_width, expected_height)
        expected_codec = _hls_placeholder_codec(
            cfg, static=_hls_use_static_video(cfg))
        if (codec != expected_codec or width != expected_width
                or height != expected_height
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
        "duration": duration, "codec_name": codec_name,
    }


_HLS_STATIC_STATUS_TEXTS = (
    "正在搜索片源…",
    "已触发来源刷新，正在刷新",
    "来源刷新完成，未找到可下载片源",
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
    "视频已就绪，请重新点击播放",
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


def _hls_bucket_percent(value, step=None):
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
    step = max(1, int(step or _HLS_PROGRESS_STEP))
    return (p // step) * step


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


def _hls_normalize_percent_text(text, step=None):
    return _HLS_PERCENT_RE.sub(
        lambda m: "%d%%" % _hls_bucket_percent(m.group(1), step), str(text or ""))


def _hls_task_status_text(task, progress_step=None):
    if not isinstance(task, dict):
        return "等待开始下载（0%）"
    if task.get("error"):
        return "下载任务出错，请稍后重试"
    raw = str(task.get("progress_text") or "").strip()
    percent = (_hls_percent if progress_step is None else
               lambda value: _hls_bucket_percent(value, progress_step))
    if raw:
        if "视频整理失败" in raw:
            return "视频整理失败，等待重试"
        if "B站直下" in raw:
            return "B站直下 %d%%" % percent(raw)
        if "115 离线下载" in raw:
            pct = percent(raw)
            if pct < 100 and (str(task.get("cloud_status") or "") == "2"
                              or _hls_percent(task.get("progress")) >= 100):
                pct = 100
            return "115 离线下载 %d%%" % pct
        if "夸克离线下载中" in raw:
            return "夸克离线下载中 %d%%" % percent(raw)
        if "懒猫下载器下载" in raw:
            return "懒猫下载器下载 %d%%" % percent(raw)
        if raw in _HLS_STATIC_STATUS_TEXTS:
            return raw
        if "%" in raw or "％" in raw:
            return "下载中 %d%%" % percent(raw)
        return "下载进行中"
    p = percent(task.get("progress"))
    if task.get("cloud_destination") or task.get("quark_destination"):
        label = "夸克离线下载" if (
            task.get("quark_destination")
            or str(task.get("storage_type") or "") == "quark") else "115 离线下载"
        return "%s %d%%" % (label, p)
    if task.get("downloader_id"):
        return "懒猫下载器下载 %d%%" % p
    return "等待开始下载（0%）"


def _hls_status_text(info, progress_step=None):
    """Collapse status_for() output into stable HLS status categories.

    Pass a progress_step for mode-specific progress precision (1% for VTT,
    10% for legacy text TS); title/episode/error details map to fixed text.
    """
    if isinstance(info, dict):
        if info.get("error"):
            if "片源" in str(info.get("error") or ""):
                return "来源刷新完成，未找到可下载片源"
            return "试看下载未能开始，请稍后重新点击播放"
        task = info.get("task")
        if isinstance(task, dict):
            return _hls_task_status_text(task, progress_step)
        if info.get("refreshing"):
            return "已触发来源刷新，正在刷新"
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
        return _hls_normalize_percent_text(text or "正在搜索片源…", progress_step)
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
    return _hls_normalize_percent_text(raw, progress_step)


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


def _hls_ph_cache_path(text, cfg=None):
    normalized = _wrap(_hls_status_text(text))
    width, height = _hls_dimensions(cfg)
    key = hashlib.sha1(("%s|hls-ph-v3-%.1fs|%dx%d|%s" % (
        _HLS_SPINNER_CACHE_VERSION, _HLS_SEG_DURATION,
        width, height, normalized)).encode("utf-8")).hexdigest()
    return os.path.join(_cache_dir(), "hls-ph-%s.ts" % key)


def _hls_cached_placeholder_ts(text, cfg=None):
    try:
        path = _hls_ph_cache_path(text, cfg)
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


_HLS_TS_PACKET_SIZE = 188
_HLS_TS_CLOCK = 90000
_HLS_TS_META = {}
_HLS_TS_META_LOCK = threading.Lock()


def _hls_ts_read_clock(data):
    return (((data[0] >> 1) & 0x07) << 30
            | (data[1] << 22)
            | (((data[2] >> 1) & 0x7f) << 15)
            | (data[3] << 7)
            | ((data[4] >> 1) & 0x7f))


def _hls_ts_write_clock(value, prefix=2):
    value &= (1 << 33) - 1
    return bytes((
        ((prefix & 0x0f) << 4) | (((value >> 30) & 0x07) << 1) | 1,
        (value >> 22) & 0xff,
        (((value >> 15) & 0x7f) << 1) | 1,
        (value >> 7) & 0xff,
        ((value & 0x7f) << 1) | 1,
    ))


def _hls_ts_pes_flags(payload):
    if len(payload) < 9 or payload[0:3] != b"\x00\x00\x01":
        return 0
    if payload[3] in (0xbc, 0xbe, 0xbf, 0xf0, 0xf1, 0xf2, 0xf8, 0xff):
        return 0
    flags = (payload[7] >> 6) & 3
    if flags == 2 and len(payload) >= 14:
        return 2
    if flags == 3 and len(payload) >= 19:
        return 3
    return 0


def _hls_ts_analyze(data):
    """Collect placeholder TS clock bounds and per-PID payload counts."""
    min_pts = max_pts = None
    first_video_pts = None
    min_pcr = max_pcr = None
    counts = {}
    packets = 0
    for off in range(0, len(data) - _HLS_TS_PACKET_SIZE + 1, _HLS_TS_PACKET_SIZE):
        if data[off] != 0x47:
            continue
        packets += 1
        pid = ((data[off + 1] & 0x1f) << 8) | data[off + 2]
        afc = (data[off + 3] >> 4) & 3
        if pid != 0x1fff and (afc & 1):
            counts[pid] = counts.get(pid, 0) + 1
        pos = off + 4
        if afc & 2:
            alen = data[off + 4]
            if alen > 0 and pos + 1 + alen <= off + _HLS_TS_PACKET_SIZE:
                if (data[off + 5] & 0x10) and alen >= 7:
                    b = data[off + 6:off + 12]
                    base = ((b[0] << 25) | (b[1] << 17) | (b[2] << 9)
                            | (b[3] << 1) | (b[4] >> 7))
                    min_pcr = base if min_pcr is None else min(min_pcr, base)
                    max_pcr = base if max_pcr is None else max(max_pcr, base)
            pos = off + 5 + data[off + 4]
        if afc & 1 and pos < off + _HLS_TS_PACKET_SIZE and (data[off + 1] & 0x40):
            payload = data[pos:off + _HLS_TS_PACKET_SIZE]
            flags = _hls_ts_pes_flags(payload)
            if flags:
                pts = _hls_ts_read_clock(payload[9:14])
                if (first_video_pts is None
                        and 0xE0 <= payload[3] <= 0xEF):
                    first_video_pts = pts
                min_pts = pts if min_pts is None else min(min_pts, pts)
                max_pts = pts if max_pts is None else max(max_pts, pts)
                if flags == 3:
                    dts = _hls_ts_read_clock(payload[14:19])
                    min_pts = min(min_pts, dts)
                    max_pts = max(max_pts, dts)
    if not packets or min_pts is None:
        return None
    return {
        "min_pts": min_pts, "max_pts": max_pts,
        "first_video_pts": first_video_pts,
        "min_pcr": min_pcr if min_pcr is not None else min_pts,
        "max_pcr": max_pcr if max_pcr is not None else max_pts,
        "counts": counts,
    }


def _hls_ts_meta(path):
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        with _HLS_TS_META_LOCK:
            meta = _HLS_TS_META.get(key)
    except OSError:
        return None, b""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None, b""
    if meta is not None:
        return meta, data
    meta = _hls_ts_analyze(data)
    if meta is not None:
        with _HLS_TS_META_LOCK:
            if len(_HLS_TS_META) >= 256:
                _HLS_TS_META.pop(next(iter(_HLS_TS_META)), None)
            _HLS_TS_META[key] = meta
    return meta, data


def _hls_ts_rewrite(data, meta, index, cc_starts=None, delta_ticks=None):
    """Lay one TS segment onto a continuous TS timeline / continuity counters.

    By default placeholder segments map onto index * segment duration. Real TS
    segments pass an explicit global delta and CC starts so all segments keep
    their relative timestamps and continuity counters across the boundary.
    """
    if not meta or not data:
        return data
    out = bytearray(data)
    seg_index = max(0, int(index))
    seg_ticks = int(round(_HLS_SEG_DURATION * _HLS_TS_CLOCK))
    if delta_ticks is None:
        target = seg_index * seg_ticks
        delta_pts = target - meta["min_pts"]
        delta_pcr = target - meta["min_pcr"]
    else:
        delta_pts = int(delta_ticks)
        delta_pcr = delta_pts
    counts = meta.get("counts") or {}
    if cc_starts is not None:
        cc = {pid: (int(cc_starts.get(pid, (seg_index * count) % 16)) & 0x0f)
              for pid, count in counts.items()}
    else:
        cc = {pid: (seg_index * count) % 16 for pid, count in counts.items()}
    try:
        for off in range(0, len(out) - _HLS_TS_PACKET_SIZE + 1, _HLS_TS_PACKET_SIZE):
            if out[off] != 0x47:
                continue
            pid = ((out[off + 1] & 0x1f) << 8) | out[off + 2]
            afc = (out[off + 3] >> 4) & 3
            if pid != 0x1fff and pid in cc and (afc & 1):
                out[off + 3] = (out[off + 3] & 0xf0) | (cc[pid] & 0x0f)
                cc[pid] = (cc[pid] + 1) & 0x0f
            pos = off + 4
            if afc & 2:
                alen = out[off + 4]
                if alen > 0 and pos + 1 + alen <= off + _HLS_TS_PACKET_SIZE:
                    if (out[off + 5] & 0x10) and alen >= 7:
                        b = bytes(out[off + 6:off + 12])
                        base = ((b[0] << 25) | (b[1] << 17) | (b[2] << 9)
                                | (b[3] << 1) | (b[4] >> 7))
                        ext = ((b[4] & 1) << 8) | b[5]
                        base = (base + delta_pcr) & ((1 << 33) - 1)
                        out[off + 6:off + 12] = bytes((
                            (base >> 25) & 0xff,
                            (base >> 17) & 0xff,
                            (base >> 9) & 0xff,
                            (base >> 1) & 0xff,
                            ((base & 1) << 7) | 0x7e | ((ext >> 8) & 1),
                            ext & 0xff,
                        ))
                pos = off + 5 + out[off + 4]
            if afc & 1 and pos < off + _HLS_TS_PACKET_SIZE and (out[off + 1] & 0x40):
                payload = out[pos:off + _HLS_TS_PACKET_SIZE]
                flags = _hls_ts_pes_flags(payload)
                if flags:
                    old = bytes(out[pos + 9:pos + 14])
                    prefix = (old[0] >> 4) & 0x0f
                    value = (_hls_ts_read_clock(old) + delta_pts) & ((1 << 33) - 1)
                    out[pos + 9:pos + 14] = _hls_ts_write_clock(value, prefix)
                    if flags == 3:
                        oldd = bytes(out[pos + 14:pos + 19])
                        prefixd = (oldd[0] >> 4) & 0x0f
                        valued = (_hls_ts_read_clock(oldd) + delta_pts) & ((1 << 33) - 1)
                        out[pos + 14:pos + 19] = _hls_ts_write_clock(valued, prefixd)
        return bytes(out)
    except Exception:
        return data


def _hls_ts_segment_bytes(path, index, cc_starts=None):
    meta, data = _hls_ts_meta(path)
    return _hls_ts_rewrite(data, meta, index, cc_starts=cc_starts)


def _hls_compat_real_ts_norm(session, rdir, segments):
    """Return (or create) the shared timestamp/CC mapping for compat real TS."""
    if not rdir or not segments:
        return None
    first_name = str(segments[0][0] or "")
    first_meta, _first_data = _hls_ts_meta(os.path.join(rdir, first_name))
    with _HLS_LOCK:
        ph_ts = str(session.get("ph_ts") or "")
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        actual = session.get("ph_cc_totals")
        actual_totals = (
            {int(pid): int(value) & 0x0f for pid, value in actual.items()}
            if isinstance(actual, dict) and actual else None)
    ph_meta, _ph_data = _hls_ts_meta(ph_ts) if ph_ts else (None, b"")
    if not first_meta or not ph_meta:
        return None
    ph_counts = ph_meta.get("counts") or {}
    norm_key = (rdir, ph_ts, ph_count, first_name,
                tuple(sorted((actual_totals or {}).items())))
    with _HLS_LOCK:
        state = session.get("ts_real_norm")
        if isinstance(state, dict) and state.get("key") == norm_key:
            return state
        seg_ticks = int(round(_HLS_SEG_DURATION * _HLS_TS_CLOCK))
        ph_video_offset = max(
            0, int(ph_meta.get("first_video_pts") or 0)
            - int(ph_meta.get("min_pts") or 0))
        real_video_offset = max(
            0, int(first_meta.get("first_video_pts") or 0)
            - int(first_meta.get("min_pts") or 0))
        target = ph_count * seg_ticks + ph_video_offset - real_video_offset
        delta = target - int(first_meta["min_pts"])
        totals = {
            pid: (
                int(actual_totals.get(pid, (ph_count * int(count)) & 0x0f))
                & 0x0f
                if actual_totals is not None
                else (ph_count * int(count)) & 0x0f)
            for pid, count in ph_counts.items()
        }
        state = {"key": norm_key, "delta": delta,
                 "starts": [], "totals": totals}
        session["ts_real_norm"] = state
        return state


def _hls_compat_real_ts_bytes(session, rdir, segments, index):
    """Rewrite one compat real TS segment onto the placeholder timeline.

    All real segments share one global delta (first real min PTS aligned to the
    next placeholder video PTS) and continuity counters continue from the
    placeholder segments, so FFmpeg/mpv/JF see one monotonic MPEG-TS stream.
    """
    if not rdir or index < 0 or index >= len(segments):
        return None
    name = str(segments[index][0] or "")
    fp = os.path.join(rdir, name)
    meta, data = _hls_ts_meta(fp)
    if not meta or not data:
        return data
    state = _hls_compat_real_ts_norm(session, rdir, segments)
    if not state:
        return data
    with _HLS_LOCK:
        starts = state["starts"]
        totals = state["totals"]
        while len(starts) <= index and len(starts) < len(segments):
            j = len(starts)
            j_name = str(segments[j][0] or "")
            j_meta, _ = _hls_ts_meta(os.path.join(rdir, j_name))
            if not j_meta:
                break
            j_counts = j_meta.get("counts") or {}
            cc_starts = {
                pid: int(totals.get(pid, 0)) & 0x0f for pid in j_counts
            }
            starts.append(cc_starts)
            for pid, count in j_counts.items():
                totals[pid] = (int(totals.get(pid, 0)) + int(count)) & 0x0f
        if index >= len(starts):
            return data
        delta = int(state["delta"])
        cc_starts = dict(starts[index])
    return _hls_ts_rewrite(
        data, meta, index, cc_starts=cc_starts, delta_ticks=delta)


def _hls_ph_cc_plan(session, path, index):
    """Return per-PID starting continuity counters for a served ph segment.

    The default asset placeholder reuses one file so index*packet_count is enough, but
    legacy burned-text TS files change packet counts when the status text
    changes. Track cumulative counts in the session so CC stays continuous
    across those base-file switches.
    """
    if session is None:
        return None
    meta, _data = _hls_ts_meta(path)
    counts = (meta or {}).get("counts") or {}
    if not counts:
        return None
    index = max(0, int(index))
    with _HLS_LOCK:
        starts = session.setdefault("ph_cc_starts", {})
        saved = starts.get(index)
        if saved is not None:
            return {pid: saved.get(pid, (index * count) % 16)
                    for pid, count in counts.items()}
        next_index = session.get("ph_cc_next")
        totals = session.get("ph_cc_totals")
        if next_index is None:
            if index != 0:
                return None
            next_index = 0
            totals = {}
        if next_index != index:
            return None
        start = {}
        new_totals = dict(totals)
        for pid, count in counts.items():
            current = int(new_totals.get(pid, 0)) & 0x0f
            start[pid] = current
            new_totals[pid] = (current + int(count)) & 0x0f
        starts[index] = dict(start)
        if len(starts) > 256:
            for old in sorted(starts)[:-256]:
                starts.pop(old, None)
        session["ph_cc_totals"] = new_totals
        session["ph_cc_next"] = index + 1
        return start


def _hls_placeholder_ts(text, prewarm=False, static=False, cfg=None):
    """Return a cached placeholder H.264 + silent AAC TS segment.

    Static mode muxes the bundled 6s 4K H.264 asset directly into one 3s
    segment (72 frames at 24 fps, video copied at native dimensions, scaled
    or re-encoded only for explicit legacy dimensions) with a silent AAC
    stereo track.
    """
    text = str(text or "") if static else _hls_status_text(text)
    wrapped = _wrap(text)
    try:
        if static:
            dimensions = _hls_dimensions(cfg)
            key = hashlib.sha1(("%s|%.1fs|%dx%d" % (
                (_HLS_SPINNER_CACHE_VERSION, _HLS_SEG_DURATION) + dimensions))
                .encode("utf-8")).hexdigest()
            out = os.path.join(_cache_dir(), "hls-ph-static-%s.ts" % key)
        else:
            out = _hls_ph_cache_path(text, cfg)
    except Exception:
        return ""
    if os.path.isfile(out) and os.path.getsize(out) > 1000:
        if prewarm:
            _hls_mark_prewarmed(out)
        return out
    ff = _find_ffmpeg()
    if not ff or not os.path.isfile(ff):
        return ""
    asset = _hls_placeholder_asset_path() if static else ""
    if static and not os.path.isfile(asset):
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
                frames = max(1, int(round(_HLS_FRAME_RATE * _HLS_SEG_DURATION)))
                cmd = [
                    ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-i", asset,
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-frames:v", str(frames),
                    "-t", "%g" % _HLS_SEG_DURATION,
                    "-c:v", "copy",
                    # Keep AAC frame padding from overlapping the next repeated
                    # segment when timestamps are laid out back-to-back.
                    "-af", "atrim=end=%g" % max(0.0, _HLS_SEG_DURATION - 0.10),
                    "-c:a", "aac", "-b:a", "64k", "-ar", "48000", "-ac", "2",
                    "-muxdelay", "0", "-muxpreload", "0",
                    "-f", "mpegts", tmp,
                ]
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
                    "-f", "lavfi", "-i", "color=c=0x0f172a:s=%dx%d:r=%d:d=%g" % (
                        width, height, _HLS_FRAME_RATE, _HLS_SEG_DURATION),
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                    "-vf", filt, "-map", "0:v:0", "-map", "1:a:0",
                    "-t", "%g" % _HLS_SEG_DURATION,
                    "-c:v", "libx264", "-profile:v", "baseline", "-level:v",
                    "%d.%d" % (level // 10, level % 10),
                    "-preset", "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p",
                    "-r", str(_HLS_FRAME_RATE), "-g", str(_HLS_FRAME_RATE),
                    "-keyint_min", str(_HLS_FRAME_RATE), "-sc_threshold", "0",
                    "-af", "atrim=end=%g" % max(0.0, _HLS_SEG_DURATION - 0.05),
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
    return ""


def _hls_dimensions(cfg=None):
    # Placeholder dimensions are fixed to the bundled 4K asset. Legacy
    # placeholder dimension settings are no longer read.
    return 3840, 2160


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


def _hls_prewarm_worker(texts=None):
    try:
        try:
            cfg = C.load()
        except Exception:
            cfg = {}
        if (texts is None
                and cfg.get("placeholder_hls_subtitles", True)
                and not cfg.get("placeholder_legacy_text_video", False)):
            _hls_placeholder_ts("", prewarm=True, static=True, cfg=cfg)
            return
        items = list(texts) if texts is not None else _hls_prewarm_texts()
        for text in items:
            try:
                _hls_placeholder_ts(text, prewarm=True, cfg=cfg)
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
                target = max(2, int(math.ceil(float(line.split(":", 1)[1]))))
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


def _hls_bandwidths(session, ph_count):
    """Measure the currently available single-rendition HLS segment window."""
    entries = []
    ph_path = str(session.get("ph_ts") or "")
    try:
        ph_size = os.path.getsize(ph_path) if ph_path else 0
    except OSError:
        ph_size = 0
    if ph_size:
        entries.extend((ph_size, float(_HLS_SEG_DURATION)) for _ in range(max(0, ph_count)))
    real_dir = str(session.get("real_dir") or "")
    for item in session.get("real_segments") or []:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        name, duration = item[0], item[1]
        try:
            size = os.path.getsize(os.path.join(real_dir, os.path.basename(str(name))))
            duration = float(duration)
        except (OSError, TypeError, ValueError):
            continue
        if size > 0 and math.isfinite(duration) and duration > 0:
            entries.append((size, duration))
    if not entries:
        # The placeholder encoder's configured video and audio rates plus TS
        # mux overhead give a conservative representative value during startup.
        return 1_500_000, 1_500_000

    total_bits = sum(size * 8 for size, _duration in entries)
    total_duration = sum(duration for _size, duration in entries)
    average = max(1, int(math.ceil(total_bits / total_duration)))
    target = max(1, int(math.ceil(max(duration for _size, duration in entries))))
    min_window = target * 0.5
    max_window = target * 1.5
    peak = average
    for start in range(len(entries)):
        bits = 0
        duration = 0.0
        for size, segment_duration in entries[start:]:
            bits += size * 8
            duration += segment_duration
            if duration >= min_window and duration < max_window:
                peak = max(peak, int(math.ceil(bits / duration)))
            if duration >= max_window:
                break
    return max(average, peak), average


def _hls_real_worker(session, cfg, real_url, trace):
    """Handle the real video after it becomes ready, according to the mode.

    - continue: when the placeholder is legacy TS, probe strictly and slice
      real video to 2s TS segments with ffmpeg -c:v copy, continuing the
      placeholder playlist with #EXT-X-DISCONTINUITY. When the placeholder is
      in-band fMP4, real media must also be fMP4 and uses the progressive path.
    - fmp4 (default): stream-copy the source video through ffmpeg fragmented MP4
      output and publish each completed fragment as init.mp4 + N.m4s, then
      switch at a discontinuity as soon as the first fragment is ready.
    - endlist: probe playability, show the ready subtitle and keep the
      placeholder playlist alive without #EXT-X-ENDLIST; a fresh playback
      request uses the original real-video path.

    Complex sources, probe failures or missing ffmpeg/ffprobe keep the
    placeholder playlist alive indefinitely without #EXT-X-ENDLIST in
    continuation modes; endlist holds the ready prompt for replay.
    """
    mode = str(session.get("ready_mode") or _hls_ready_mode(cfg))
    fmp4_media = bool(session.get("fmp4_media"))
    use_fmp4 = mode == "fmp4" or (mode == "continue" and fmp4_media)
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
        probe = _hls_probe_source(
            ff, source, cfg,
            require_placeholder_format=(mode == "continue"
                                        and not session.get("compat_ts")
                                        and not fmp4_media),
            require_h264=bool(session.get("compat_ts")))
        if not probe.get("ok"):
            reason = str(probe.get("reason") or "复杂片源")
            with _HLS_LOCK:
                session["real_status"] = "complex"
                session["real_reason"] = reason
                session["real_error"] = reason
                session["real_done"] = True
                session["fallback"] = True
            if mode == "endlist":
                _hls_hold_ready(session, cfg=cfg)
                print("[placeholder] HLS 复杂片源保持占位提示，等待用户重新点播：%s"
                      % reason[:120], flush=True)
            else:
                print("[placeholder] HLS 复杂片源保持占位流继续循环：%s"
                      % reason[:120], flush=True)
            return
        if mode == "endlist":
            with _HLS_LOCK:
                session["real_status"] = "ready"
            _hls_hold_ready(session, cfg=cfg)
            print("[placeholder] HLS 真实视频已就绪，保持占位流等待用户重新点播",
                  flush=True)
            return
        # continue + in-band fMP4 placeholder must also append fMP4 real
        # segments; legacy TS placeholders retain the 2s TS continuation.
        with _HLS_LOCK:
            session["real_stream_info"] = dict(probe)
        cdir = _cache_dir()
        os.makedirs(cdir, exist_ok=True)
        rdir = tempfile.mkdtemp(prefix="hls-", dir=cdir)
        with _HLS_LOCK:
            session["real_dir"] = rdir
            session["real_status"] = "packaging"
        if use_fmp4:
            with _HLS_LOCK:
                session["real_segment_format"] = "fmp4"
                session["real_segments"] = []
                if not session.get("playlist_target_duration"):
                    session["playlist_target_duration"] = _HLS_FMP4_TARGET_DURATION
            published, rc, reason, timed_out = _hls_real_fmp4_stream(
                session, ff, source, probe, rdir,
                timeout=_HLS_REAL_TIMEOUT)
            with _HLS_LOCK:
                session["proc"] = None
                ok = rc == 0 and published > 0 and not timed_out
                if ok:
                    session["real_status"] = "done"
                    session["real_done"] = True
                    session["fallback"] = False
                else:
                    session["real_status"] = "failed"
                    session["real_error"] = reason or "渐进 fMP4 分片封装失败"
                    session["real_reason"] = "真实视频分片失败"
                    session["real_done"] = True
                    session["fallback"] = True
            if ok:
                print("[placeholder] HLS 真实视频渐进 fMP4 分片完成：共 %d 片"
                      % published, flush=True)
            else:
                print("[placeholder] HLS 真实视频渐进 fMP4 分片失败：%s"
                      % (reason or ("ffmpeg 退出码 %s" % rc))[:120], flush=True)
            return
        segment_type = "mpegts"
        segment_name = "real_%05d.ts"
        segment_time = "2"
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", source,
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-f", "hls", "-hls_time", segment_time, "-hls_list_size", "0",
            "-hls_segment_type", segment_type, "-hls_flags", "independent_segments+temp_file",
            "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", os.path.join(rdir, segment_name),
            os.path.join(rdir, "real.m3u8"),
        ]
        with _HLS_LOCK:
            session["real_segment_format"] = segment_type
        err_path = os.path.join(rdir, "ffmpeg.err")
        err_fh = open(err_path, "w+", encoding="utf-8", errors="ignore")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err_fh,
                                text=True, env=_ffmpeg_env(ff))
        with _HLS_LOCK:
            session["proc"] = proc
        started = time.monotonic()
        rc = None
        oversize = None

        def _oversize_segment(seg_list):
            limit = int(session.get("playlist_target_duration") or 0)
            if limit <= 0:
                return None
            for seg_name, seg_duration in seg_list:
                try:
                    value = float(seg_duration)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value) and value > limit + 0.01:
                    return seg_name, value, limit
            return None

        while True:
            time.sleep(0.4)
            segments, target, _endlist = _hls_parse_real_playlist(rdir)
            bad = _oversize_segment(segments)
            if bad is not None:
                oversize = bad
                proc.kill()
                rc = -9
                break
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
        if oversize is None:
            oversize = _oversize_segment(segments)
        if oversize is not None:
            with _HLS_LOCK:
                _hls_clear_real_media_locked(session)
                session["proc"] = None
                session["real_status"] = "failed"
                session["real_error"] = (
                    "真实视频分片 %s 时长 %.3fs 超过目标上限 %ds"
                    % (oversize[0], oversize[1], oversize[2]))
                session["real_reason"] = "真实视频分片超过目标时长"
                session["real_done"] = True
                session["fallback"] = True
            print("[placeholder] HLS 真实视频分片超过目标时长，停止真实分片：%s"
                  % session["real_error"][:120], flush=True)
            return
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
                print("[placeholder] HLS 真实分片失败，保持占位流继续循环：%s"
                      % reason[:120], flush=True)
    except Exception as exc:
        reason = str(exc)[:160]
        with _HLS_LOCK:
            session["real_status"] = "failed"
            session["real_error"] = reason
            session["real_reason"] = (
                "真实视频分片异常" if mode in ("continue", "fmp4") else "真实视频就绪检查异常")
            session["real_done"] = True
            session["fallback"] = True
        if mode == "endlist":
            _hls_hold_ready(session, cfg=cfg)
            print("[placeholder] HLS 真实视频处理异常，保持占位提示等待用户重新点播：%s"
                  % reason[:120], flush=True)
        else:
            print("[placeholder] HLS 真实视频处理异常，保持占位流继续循环：%s"
                  % reason[:120], flush=True)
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


def _hls_kick_placeholder_ts(session, text, cfg=None):
    if not text:
        return
    if cfg is None:
        try:
            cfg = C.load()
        except Exception:
            cfg = {}
    with _HLS_LOCK:
        if session.get("ph_pending_text") == text:
            return
        session["ph_pending_text"] = text
    def worker():
        try:
            path = _hls_placeholder_ts(text, cfg=cfg)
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
        if (session.get("ready") or session.get("real_started")
                or session.get("real_segments")):
            return
        now = time.monotonic()
        if now - float(session.get("status_refresh_at") or 0) < _HLS_STATUS_REFRESH_INTERVAL:
            return
        # Claim the refresh slot before releasing the lock so simultaneous VTT
        # requests cannot all query status_for() at once.
        session["status_refresh_at"] = now
        progress_step = 1 if session.get("subtitles", True) else _HLS_PROGRESS_STEP
    try:
        info = _bounded_call(
            deadline,
            lambda: status_for(cfg, session.get("work_id"), session.get("season"),
                               session.get("episode"), session.get("movie"), False, trace),
            None)
    except Exception:
        info = None
    if isinstance(info, dict):
        meaningful = bool(info.get("task") or info.get("error")
                          or info.get("refreshing") or info.get("followed"))
        text = _hls_status_text(info, progress_step=progress_step)
        if text:
            with _HLS_LOCK:
                if (session.get("ready") or session.get("real_started")
                        or session.get("real_segments")):
                    return
                if ((session.get("fallback") or session.get("real_done"))
                        and not meaningful):
                    return
                session["ph_text"] = text
            changed = text != session.get("ph_ready_text")
            if changed and not session.get("subtitles", True):
                _hls_kick_placeholder_ts(session, text, cfg=cfg)


def _hls_segment_url(base_path, kind, index, sign_url=None, session=None, fmp4=None):
    if fmp4 is not None:
        is_fmp4 = bool(fmp4)
    else:
        if session is None:
            parsed = parse_path(base_path)
            session = _hls_session(parsed) if parsed else None
        is_fmp4 = False
        if session:
            if kind == "ph":
                is_fmp4 = bool(session.get("fmp4_media"))
            elif kind == "real":
                is_fmp4 = str(session.get("real_segment_format") or "") == "fmp4"
    if is_fmp4:
        suffix = "init.mp4" if int(index) < 0 else "%d.m4s" % int(index)
    else:
        suffix = "%d.ts" % int(index)
    path = "%s/hls/%s/%s" % (base_path, kind, suffix)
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


def _hls_compat_master(session, sign_url=None):
    with _HLS_LOCK:
        real_info = (dict(session.get("real_stream_info") or {})
                     if session.get("real_started") or session.get("real_segments") else {})
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        base_path = str(session.get("base_path") or "")
    width = int(real_info.get("width") or session.get("width") or 3840)
    height = int(real_info.get("height") or session.get("height") or 2160)
    codec = str(real_info.get("codec") or _hls_placeholder_codec(None, static=True))
    frame_rate = float(real_info.get("frame_rate") or _HLS_FRAME_RATE)
    audio_streams = int(real_info.get("audio_streams") or 1)
    codecs = [codec]
    if audio_streams:
        codecs.append("mp4a.40.2")
    with_subtitles = bool(session.get("subtitles", True))
    if with_subtitles:
        codecs.append("wvtt")
    bandwidth, average_bandwidth = _hls_bandwidths(session, ph_count)
    ts_bw = max(int(bandwidth) + 1000000, 1000000)
    fmp4_bw = max(1, int(bandwidth))
    common = ('CODECS="%s",RESOLUTION=%dx%d' % (",".join(codecs), width, height))
    if frame_rate > 0:
        common += ",FRAME-RATE=%.3f" % frame_rate
    common += ",CLOSED-CAPTIONS=NONE"
    ts_attrs = common + (',SUBTITLES="status"' if with_subtitles else "")
    media = ""
    if with_subtitles:
        sub_uri = _hls_sign_path(base_path + "/hls/subs.m3u8", sign_url)
        media = ('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="status",'
                 'NAME="播放状态",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
                 'LANGUAGE="zh",URI="%s"\n' % sub_uri)
    ts_uri = _hls_sign_path(base_path + "/hls/ts.m3u8", sign_url)
    fmp4_uri = _hls_sign_path(base_path + "/hls/fmp4.m3u8", sign_url)
    return ("#EXTM3U\n#EXT-X-VERSION:7\n" + media +
            "#EXT-X-STREAM-INF:BANDWIDTH=%d,AVERAGE-BANDWIDTH=%d,%s\n%s\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=%d,AVERAGE-BANDWIDTH=%d,%s\n%s\n"
            % (ts_bw, ts_bw, ts_attrs, ts_uri,
               fmp4_bw, fmp4_bw, common, fmp4_uri))


def _hls_fmp4_placeholder_manifest(session, sign_url=None):
    """Placeholder-only fMP4 variant for FFmpeg's variant probe.

    The TS variant is the selected stream for FFmpeg/mpv/ffprobe.  This variant
    exists so the master still offers a variant switch and never performs a
    MAP switch inside the selected media playlist.
    """
    with _HLS_LOCK:
        base_path = str(session.get("base_path") or "")
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-TARGETDURATION:%d" % _HLS_FMP4_TARGET_DURATION,
        "#EXT-X-MEDIA-SEQUENCE:0",
        '#EXT-X-MAP:URI="%s"' % _hls_segment_url(
            base_path, "ph", -1, sign_url, session=session, fmp4=True),
    ]
    for index in range(2):
        lines.append("#EXTINF:%.3f," % _HLS_SEG_DURATION)
        lines.append(_hls_segment_url(
            base_path, "ph", index, sign_url, session=session, fmp4=True))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_ts_variant_manifest(session, sign_url=None):
    now = time.time()
    with _HLS_LOCK:
        segments = list(session.get("real_segments") or [])
        real_started = bool(session.get("real_started"))
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        started = float(session.get("started") or now)
        target = max(int(math.ceil(_HLS_SEG_DURATION)),
                     int(session.get("real_target_duration") or 1))
        fixed_target = int(session.get("playlist_target_duration") or 0)
        if fixed_target:
            target = max(int(math.ceil(_HLS_SEG_DURATION)), fixed_target)
        base_path = str(session.get("base_path") or "")
        if segments and fixed_target:
            try:
                oversize = any(float(d) > fixed_target + 0.01
                               for _n, d in segments)
            except (TypeError, ValueError):
                oversize = False
            if oversize:
                segments = []
                _hls_clear_real_media_locked(session)
                session["fallback"] = True
                session["real_done"] = True
                real_started = False
        if segments and not real_started:
            session["real_started"] = True
            real_started = True
        endlist = (_hls_manifest_ended(session, now)
                   or bool(session.get("endlist_served")))
        frozen = bool(endlist or real_started or segments)
        if not frozen:
            elapsed = max(0.0, now - started)
            wanted = int(elapsed // _HLS_SEG_DURATION) + 2
            wanted = max(_HLS_INITIAL_SEGMENTS,
                         min(wanted, _HLS_MAX_PLACEHOLDER_SEGMENTS))
            if wanted > ph_count:
                ph_count = wanted
                session["ph_count"] = ph_count
        if segments and not fixed_target:
            target = max(target, int(math.ceil(max(d for _n, d in segments))))
        endlist = (_hls_manifest_ended(session, now)
                   or bool(session.get("endlist_served")))
        if endlist:
            _hls_mark_endlist_locked(session, now)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-TARGETDURATION:%d" % target,
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    for index in range(ph_count):
        lines.append("#EXTINF:%.3f," % _HLS_SEG_DURATION)
        lines.append(_hls_segment_url(
            base_path, "ph", index, sign_url, session=session, fmp4=False))
    if segments:
        lines.append("#EXT-X-DISCONTINUITY")
        for index, (_name, duration) in enumerate(segments):
            lines.append("#EXTINF:%.3f," % float(duration))
            lines.append(_hls_segment_url(
                base_path, "real", index, sign_url, session=session, fmp4=False))
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_clear_real_media_locked(session):
    """Drop real segments that must no longer be served or ended on."""
    session["real_segments"] = []
    session["real_started"] = False
    session.pop("ts_real_norm", None)


def _hls_has_real_media(session):
    return bool(session.get("real_started") or session.get("real_segments"))


def _hls_manifest_ended(session, now):
    """End only after real media was published; fallback keeps placeholder alive."""
    if str(session.get("ready_mode") or "endlist") == "endlist":
        return False
    if session.get("fallback") or session.get("real_done"):
        return _hls_has_real_media(session)
    return False


def _hls_ready_for_replay(session):
    return bool(session.get("ready") or session.get("fallback")
                or session.get("real_done"))


def _hls_mark_endlist_locked(session, now):
    session["endlist_served"] = True
    if not session.get("endlist_served_at"):
        session["endlist_served_at"] = now


def _hls_video_manifest(session, sign_url=None):
    now = time.time()
    with _HLS_LOCK:
        segments = list(session.get("real_segments") or [])
        real_format = str(session.get("real_segment_format") or "mpegts")
        real_started = bool(session.get("real_started"))
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        started = float(session.get("started") or now)
        target = max(int(math.ceil(_HLS_SEG_DURATION)),
                     int(session.get("real_target_duration") or 1))
        fixed_target = int(session.get("playlist_target_duration") or 0)
        if fixed_target:
            target = max(int(math.ceil(_HLS_SEG_DURATION)), fixed_target)
        base_path = str(session.get("base_path") or "")
        if segments and not real_started:
            session["real_started"] = True
            real_started = True
        endlist = (_hls_manifest_ended(session, now)
                   or bool(session.get("endlist_served")))
        # Only real media (or an explicit ENDLIST) freezes the placeholder
        # span. Fallback/ready states without real segments keep the
        # placeholder playlist growing forever so players never see EOF.
        frozen = bool(endlist or real_started or segments)
        if not frozen:
            elapsed = max(0.0, now - started)
            # Keep one placeholder segment ahead of the clock so playlist
            # reloads never race the next segment boundary.
            wanted = int(elapsed // _HLS_SEG_DURATION) + 2
            wanted = max(_HLS_INITIAL_SEGMENTS,
                         min(wanted, _HLS_MAX_PLACEHOLDER_SEGMENTS))
            if wanted > ph_count:
                ph_count = wanted
                session["ph_count"] = ph_count
        if segments and not fixed_target:
            target = max(target, int(math.ceil(max(d for _n, d in segments))))
        if endlist:
            _hls_mark_endlist_locked(session, now)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7" if session.get("fmp4_media") else
        ("#EXT-X-VERSION:7" if real_format == "fmp4" and segments else "#EXT-X-VERSION:4"),
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-TARGETDURATION:%d" % target,
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    if not session.get("fmp4_media"):
        lines.insert(3, "#EXT-X-INDEPENDENT-SEGMENTS")
    if session.get("fmp4_media"):
        lines.append('#EXT-X-MAP:URI="%s"' % _hls_segment_url(
            base_path, "ph", -1, sign_url, session=session))
    for index in range(ph_count):
        # Each three-second fMP4 media segment contains video and audio.
        lines.append("#EXTINF:%.3f," % _HLS_SEG_DURATION)
        lines.append(_hls_segment_url(
            base_path, "ph", index, sign_url, session=session))
    if segments:
        lines.append("#EXT-X-DISCONTINUITY")
        if real_format == "fmp4":
            lines.append('#EXT-X-MAP:URI="%s"' % _hls_segment_url(
                base_path, "real", -1, sign_url, session=session))
        for index, (_name, duration) in enumerate(segments):
            lines.append("#EXTINF:%.3f," % float(duration))
            lines.append(_hls_segment_url(
                base_path, "real", index, sign_url, session=session))
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_manifest(session, sign_url=None):
    if session.get("compat_ts"):
        return _hls_compat_master(session, sign_url)
    if session.get("fmp4_media"):
        with _HLS_LOCK:
            real_info = (dict(session.get("real_stream_info") or {})
                         if session.get("real_started") or session.get("real_segments") else {})
            ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
            width = int(real_info.get("width") or session.get("width") or 3840)
            height = int(real_info.get("height") or session.get("height") or 2160)
            codec = str(real_info.get("codec") or _hls_placeholder_codec(
                None, static=True))
            frame_rate = float(real_info.get("frame_rate") or _HLS_FRAME_RATE)
            audio_streams = int(real_info.get("audio_streams") or 1)
        codecs = [codec]
        if audio_streams:
            codecs.append("mp4a.40.2")
        with_subtitles = bool(session.get("subtitles", True))
        if with_subtitles:
            codecs.append("wvtt")
        bandwidth, average_bandwidth = _hls_bandwidths(session, ph_count)
        attrs = "BANDWIDTH=%d,AVERAGE-BANDWIDTH=%d" % (bandwidth, average_bandwidth)
        attrs += ',CODECS="%s"' % ",".join(codecs)
        attrs += ",RESOLUTION=%dx%d" % (width, height)
        if frame_rate > 0:
            attrs += ",FRAME-RATE=%.3f" % frame_rate
        attrs += ",CLOSED-CAPTIONS=NONE"
        base = str(session.get("base_path") or "")
        sub = _hls_sign_path(base + "/hls/subs.m3u8", sign_url)
        video = _hls_sign_path(base + "/hls/video.m3u8", sign_url)
        media = ""
        if with_subtitles:
            attrs += ',SUBTITLES="status"'
            media = ('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="status",'
                     'NAME="播放状态",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
                     'LANGUAGE="zh",URI="%s"\n' % sub)
        return ("#EXTM3U\n#EXT-X-VERSION:7\n" + media +
                "#EXT-X-STREAM-INF:%s\n%s\n" % (attrs, video))
    if not session.get("subtitles", True):
        return _hls_video_manifest(session, sign_url)
    with _HLS_LOCK:
        base = str(session.get("base_path") or "")
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        real_info = (dict(session.get("real_stream_info") or {})
                     if session.get("real_started") or session.get("real_segments") else {})
    sub = _hls_sign_path(base + "/hls/subs.m3u8", sign_url)
    video = _hls_sign_path(base + "/hls/video.m3u8", sign_url)
    # Describe the streams produced by the placeholder TS encoder (or the real
    # segments once continue mode has switched to them).
    if real_info:
        codec = str(real_info.get("codec") or "")
        width = int(real_info.get("width") or 0)
        height = int(real_info.get("height") or 0)
        frame_rate = float(real_info.get("frame_rate") or 0)
        audio_streams = int(real_info.get("audio_streams") or 0)
    else:
        default_width, default_height = _hls_dimensions(None)
        width = max(320, int(session.get("width") or default_width))
        height = max(180, int(session.get("height") or default_height))
        level = _hls_h264_level(width, height)
        if session.get("subtitles", True):
            codec = _hls_h264_codec_string("High", level)
        else:
            codec = "avc1.42c0%02x" % level
        frame_rate = float(_HLS_FRAME_RATE)
        audio_streams = 1
    # Default placeholder uses the bundled H.264 High asset; legacy text TS
    # uses H.264 Baseline. Both carry AAC audio when audio_streams is non-zero.
    # Do not emit an incomplete CODECS value if probe metadata is unavailable.
    if not codec:
        level = _hls_h264_level(width, height)
        codec = (_hls_h264_codec_string("High", level)
                 if session.get("subtitles", True)
                 else "avc1.42c0%02x" % level)
    codecs = [codec]
    if audio_streams:
        codecs.append("mp4a.40.2")
    if session.get("subtitles", True):
        codecs.append("wvtt")
    bandwidth, average_bandwidth = _hls_bandwidths(session, ph_count)
    attrs = "BANDWIDTH=%d,AVERAGE-BANDWIDTH=%d" % (bandwidth, average_bandwidth)
    attrs += ',CODECS="%s"' % ",".join(codecs)
    if width > 0 and height > 0:
        attrs += ",RESOLUTION=%dx%d" % (width, height)
    if frame_rate > 0:
        attrs += ",FRAME-RATE=%.3f" % frame_rate
    attrs += ',CLOSED-CAPTIONS=NONE,SUBTITLES="status"'
    return ("#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-INDEPENDENT-SEGMENTS\n"
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="status",NAME="播放状态",'
            'DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,LANGUAGE="zh",URI="%s"\n'
            "#EXT-X-STREAM-INF:%s\n%s\n" % (sub, attrs, video))


def _hls_subtitle_manifest(session, sign_url=None):
    now = time.time()
    with _HLS_LOCK:
        started = float(session.get("started") or now)
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        real_segments = list(session.get("real_segments") or [])
        real_format = str(session.get("real_segment_format") or "mpegts")
        ph_slots = max(0, int(round(
            ph_count * _HLS_SEG_DURATION / _HLS_SUB_SEG_DURATION)))
        max_slots = max(1, int(round(
            _HLS_MAX_PLACEHOLDER_SEGMENTS * _HLS_SEG_DURATION
            / _HLS_SUB_SEG_DURATION)))
        ended = _hls_manifest_ended(session, now)
        has_real = bool(session.get("real_started") or real_segments)
        frozen = bool(ended or session.get("endlist_served") or has_real)
        if has_real or frozen:
            ph_sub_count = min(ph_slots, max_slots)
        else:
            # Subtitle rendition uses the same 6s segmentation/target
            # duration as video (Apple HLS 5.5/5.6) and mirrors the video
            # manifest's lookahead so both playlists expose the same span.
            lookahead_slots = max(1, int(math.ceil(
                _HLS_SEG_DURATION / _HLS_SUB_SEG_DURATION)))
            elapsed_slots = max(
                _HLS_INITIAL_SEGMENTS,
                min(int(max(0, now - started) // _HLS_SUB_SEG_DURATION)
                    + 1 + lookahead_slots, max_slots))
            # Never shrink below the video manifest's published span; keep
            # both playlists growing monotonically.
            ph_sub_count = min(max(ph_slots, elapsed_slots), max_slots)
            if ph_sub_count > ph_count:
                session["ph_count"] = ph_sub_count
        real_sub_count = (2 if real_segments and real_format == "fmp4"
                          else len(real_segments))
        count = ph_sub_count + real_sub_count
        session["sub_count"] = count
        target = max(int(math.ceil(_HLS_SUB_SEG_DURATION)),
                     int(session.get("real_target_duration") or 1))
        fixed_target = int(session.get("playlist_target_duration") or 0)
        if fixed_target:
            target = max(target, fixed_target)
        if real_segments and real_format != "fmp4":
            target = max(target, int(math.ceil(max(
                float(duration) for _name, duration in real_segments))))
        if ended:
            _hls_mark_endlist_locked(session, now)
        base = str(session.get("base_path") or "")
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-PLAYLIST-TYPE:EVENT",
             "#EXT-X-TARGETDURATION:%d" % target,
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for i in range(count):
        if i == ph_sub_count and real_segments:
            lines.append("#EXT-X-DISCONTINUITY")
        duration = (float(real_segments[i - ph_sub_count][1])
                    if i >= ph_sub_count and real_segments and real_format != "fmp4"
                    else float(_HLS_SUB_SEG_DURATION))
        lines.extend(("#EXTINF:%.6f," % duration,
                      _hls_sign_path("%s/hls/sub/%d.vtt" % (base, i), sign_url)))
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _hls_subtitle_vtt(session, index):
    with _HLS_LOCK:
        if session.get("ready"):
            status = _HLS_READY_TEXT
        else:
            status = str(session.get("ph_text") or "正在准备播放")
        title = str(session.get("subtitle_title") or "")
        ph_count = int(session.get("ph_count") or _HLS_INITIAL_SEGMENTS)
        real_segments = list(session.get("real_segments") or [])
        real_format = str(session.get("real_segment_format") or "mpegts")
        ph_ts = str(session.get("ph_ts") or "")
        real_dir = str(session.get("real_dir") or "")
    index = max(0, int(index))
    ph_slots = max(0, int(round(
        ph_count * _HLS_SEG_DURATION / _HLS_SUB_SEG_DURATION)))
    if index < ph_slots:
        duration = float(_HLS_SUB_SEG_DURATION)
        if session.get("fmp4_media") and not ph_ts:
            mpegts = int(round(index * _HLS_SUB_SEG_DURATION * _HLS_TS_CLOCK))
        else:
            mpegts = _hls_placeholder_vtt_pts(ph_ts, index)
    else:
        real_index = index - ph_slots
        if real_format == "fmp4" and real_index < 2 and real_segments:
            safe = _hls_subtitle_caption(title, _HLS_READY_TEXT)
            return hls_utils.webvtt_segment(
                safe, float(_HLS_SUB_SEG_DURATION), 0)
        if real_index >= len(real_segments):
            duration = float(_HLS_SUB_SEG_DURATION)
            mpegts = 0
        else:
            duration = max(0.001, float(real_segments[real_index][1]))
            ts_path = os.path.join(
                real_dir, os.path.basename(str(real_segments[real_index][0])))
            mpegts = _hls_first_video_pts(ts_path)
            if session.get("compat_ts") and real_format == "mpegts":
                norm = _hls_compat_real_ts_norm(session, real_dir, real_segments)
                if norm:
                    mpegts = (int(mpegts) + int(norm["delta"])) & ((1 << 33) - 1)
    safe = _hls_subtitle_caption(title, status)
    return hls_utils.webvtt_segment(safe, duration, mpegts)


def _hls_placeholder_vtt_pts(ts_path, index):
    """First video PTS at the start of placeholder WebVTT segment index."""
    ticks = int(round(max(0, int(index)) * _HLS_SUB_SEG_DURATION * _HLS_TS_CLOCK))
    meta, _data = _hls_ts_meta(ts_path)
    if meta:
        first_video = meta.get("first_video_pts")
        if first_video is None:
            first_video = _hls_first_video_pts(ts_path)
        return (ticks + int(first_video) - int(meta["min_pts"])) % (1 << 33)
    return _hls_first_video_pts(ts_path)


def _hls_first_video_pts(ts_path):
    """Read the first video PES PTS from an MPEG-TS segment in 90 kHz ticks."""
    if not ts_path:
        return 0
    try:
        stat = os.stat(ts_path)
        key = (os.path.abspath(ts_path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return 0
    with _HLS_PTS_LOCK:
        cached = _HLS_PTS_CACHE.get(key)
        if cached is not None:
            return cached
    ff = _find_ffmpeg()
    fp = _find_ffprobe(ff) if ff else ""
    if not fp:
        return 0
    try:
        result = subprocess.run(
            [fp, "-v", "error", "-show_packets", "-select_streams", "v:0",
             "-show_entries", "packet=pts", "-of", "csv=p=0",
             "-read_intervals", "%+0.05", ts_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=5, env=_ffmpeg_env(fp))
        pts = None
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                value = line.split(",", 1)[0].strip()
                if value.lstrip("-").isdigit():
                    pts = int(value) % (1 << 33)
                    break
        if pts is None:
            return 0
    except (OSError, subprocess.TimeoutExpired):
        return 0
    with _HLS_PTS_LOCK:
        if len(_HLS_PTS_CACHE) >= 2048:
            _HLS_PTS_CACHE.clear()
        _HLS_PTS_CACHE[key] = pts
    return pts



def _send_hls_manifest(handler, body):
    data = body.encode("utf-8")
    compressed = hls_utils.accepts_gzip(getattr(handler, "headers", {}))
    if compressed:
        data = hls_utils.gzip_bytes(data)
    handler.send_response(200)
    handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
    if compressed:
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Vary", "Accept-Encoding")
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
    session = _hls_session(seg, compat=_hls_request_compat_ts(handler))
    if session is None:
        handler.send_error(404)
        return
    with _HLS_LOCK:
        session["last_seen"] = time.time()
        ph_ts = session.get("ph_ts") or ""
        ph_text = str(session.get("ph_text") or "")
        ph_ready = str(session.get("ph_ready_text") or "")
        rdir = session.get("real_dir") or ""
        ph_dir = session.get("ph_dir") or ""
        segments = list(session.get("real_segments") or [])
        real_format = str(session.get("real_segment_format") or "mpegts")
        fmp4_media = bool(session.get("fmp4_media"))
    fp = ""
    if seg.get("ext") == "mp4" and seg["kind"] == "ph":
        fp = str(session.get("ph_init") or "")
    elif seg.get("ext") == "mp4" and seg["kind"] == "real" and real_format == "fmp4":
        fp = os.path.join(rdir, "init.mp4") if rdir else ""
    elif seg["kind"] == "ph" and (fmp4_media or seg.get("ext") == "m4s"):
        index = int(seg["index"])
        fp = os.path.join(ph_dir, "%d.m4s" % index) if ph_dir else ""
        if (not fp or not os.path.isfile(fp)) and ph_dir:
            os.makedirs(ph_dir, exist_ok=True)
            with _HLS_CACHE_LOCK:
                ok = _hls_make_fmp4(
                    _hls_placeholder_asset_path(),
                    str(session.get("ph_init") or os.path.join(ph_dir, "init.mp4")),
                    fp, offset=index * _HLS_SEG_DURATION,
                    source_offset=(index % 2) * _HLS_SEG_DURATION,
                    limit_duration=_HLS_SEG_DURATION, silent_audio=True, timeout=20)
            if not ok:
                handler.send_error(503, "placeholder fMP4 segment unavailable")
                return
            if session.get("compat_ts") and session.get("ph_init"):
                _hls_disable_mp4_tkhd_enabled(str(session.get("ph_init") or ""))
    elif seg["kind"] == "ph":
        if (ph_text and ph_text != ph_ready
                and not session.get("subtitles", True)):
            _hls_kick_placeholder_ts(session, ph_text)
        fp = str(session.get("ph_ts") or ph_ts)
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
    is_ph_ts = (seg["kind"] == "ph" and seg.get("ext") == "ts"
                and not fmp4_media)
    is_compat_real_ts = (
        seg["kind"] == "real" and seg.get("ext") == "ts"
        and not fmp4_media and bool(session.get("compat_ts"))
        and real_format == "mpegts")
    payload = None
    if getattr(handler, "command", "") != "HEAD":
        if is_ph_ts:
            cc_starts = _hls_ph_cc_plan(session, fp, seg["index"])
            payload = _hls_ts_segment_bytes(
                fp, seg["index"], cc_starts=cc_starts)[start:end + 1]
        elif is_compat_real_ts:
            full = _hls_compat_real_ts_bytes(
                session, rdir, segments, int(seg["index"]))
            if full is not None:
                payload = full[start:end + 1]
        if payload is not None and len(payload) != end - start + 1:
            raise OSError("HLS 分片读取不完整")
    handler.send_response(206 if rng else 200)
    is_mp4 = (seg.get("ext") in ("mp4", "m4s")
              or (seg["kind"] == "real" and real_format == "fmp4"))
    handler.send_header("Content-Type", "video/mp4" if is_mp4 else "video/mp2t")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(end - start + 1))
    if rng:
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if getattr(handler, "command", "") == "HEAD":
        return
    try:
        if payload is not None:
            handler.wfile.write(payload)
        else:
            remaining = end - start + 1
            with open(fp, "rb") as fh:
                fh.seek(start)
                while remaining:
                    chunk = fh.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise OSError("HLS 分片读取不完整")
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        print("[placeholder] HLS 分片写入中断: %s" % str(exc)[:120], flush=True)


def _hls_wait_for_real(parsed, cfg, request_started, trace, request_deadline,
                       stale_playback_error=None):
    """Wait up to placeholder_wait_seconds for a real video before serving HLS."""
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
    compat_ts = _hls_request_compat_ts(handler)
    session_key = _hls_compat_key(key) if compat_ts else key
    now = time.time()
    stale = None
    with _HLS_LOCK:
        session = _HLS_SESSIONS.get(session_key)
        if session is not None:
            mode = str(session.get("ready_mode") or "endlist")
            if mode == "continue" and session.get("endlist_served"):
                served_at = float(session.get("endlist_served_at") or 0)
                if now - served_at >= _HLS_ENDLIST_GRACE:
                    stale = _HLS_SESSIONS.pop(session_key, None)
                    session = None
            elif (mode == "continue" and session.get("fallback")
                    and not _hls_has_real_media(session)):
                # Fallback placeholder never ENDLISTs; a fresh playback
                # request (base manifest, not aux playlist refresh) should
                # follow the real-video path when one exists.
                stale = _HLS_SESSIONS.pop(session_key, None)
                session = None
            elif mode != "continue" and _hls_ready_for_replay(session):
                # A fresh playback request after readiness/fallback follows the
                # original real-video path (native 302); held HLS manifest
                # refreshes use the aux endpoints and keep serving the prompt.
                stale = _HLS_SESSIONS.pop(session_key, None)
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
    if handler.command == "GET" and not info.get("task") and not info.get("refreshing") and work:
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
    # Wait for a real video up to placeholder_wait_seconds (bounded by the
    # request deadline) before serving the HLS placeholder stream.
    if handler.command != "HEAD" and not info.get("error"):
        real = _hls_wait_for_real(parsed, cfg, request_started, trace,
                                  request_deadline, stale_playback_error)
        if real:
            handler.send_response(302)
            handler.send_header("Location", redirect_url(real) if redirect_url else real)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True
    static_video = _hls_use_static_video(cfg)
    use_fmp4 = static_video and not compat_ts
    text = _hls_status_text(info, progress_step=1 if (use_fmp4 or compat_ts) else None)
    title = _hls_subtitle_title(work, parsed)
    ph_dir = ""
    ph_init = ""
    ph_ts = ""
    if compat_ts:
        ph_ts = _bounded_call(
            request_deadline,
            lambda: _hls_placeholder_ts("", static=True, cfg=cfg), "")
        if not ph_ts or not os.path.isfile(ph_ts):
            return False
        ph_dir = tempfile.mkdtemp(prefix="hls-ph-", dir=_cache_dir())
        ph_init = os.path.join(ph_dir, "init.mp4")
        remaining = max(1.0, request_deadline - time.monotonic())
        for index in range(2):
            if not _hls_make_fmp4(
                    _hls_placeholder_asset_path(), ph_init,
                    os.path.join(ph_dir, "%d.m4s" % index),
                    offset=index * _HLS_SEG_DURATION,
                    source_offset=(index % 2) * _HLS_SEG_DURATION,
                    limit_duration=_HLS_SEG_DURATION, silent_audio=True,
                    timeout=remaining):
                shutil.rmtree(ph_dir, ignore_errors=True)
                return False
        _hls_disable_mp4_tkhd_enabled(ph_init)
    elif use_fmp4:
        ph_dir = tempfile.mkdtemp(prefix="hls-ph-", dir=_cache_dir())
        ph_init = os.path.join(ph_dir, "init.mp4")
        ph_segment = os.path.join(ph_dir, "0.m4s")
        remaining = max(1.0, request_deadline - time.monotonic())
        if not _hls_make_fmp4(
                _hls_placeholder_asset_path(), ph_init, ph_segment,
                limit_duration=_HLS_SEG_DURATION,
                silent_audio=True, timeout=remaining):
            shutil.rmtree(ph_dir, ignore_errors=True)
            return False
    else:
        ph_ts = _hls_cached_placeholder_ts(text, cfg)
        if not ph_ts:
            ph_ts = _bounded_call(
                request_deadline,
                lambda: _hls_placeholder_ts(text, cfg=cfg), "")
        if not ph_ts or not os.path.isfile(ph_ts):
            return False
    session_started = time.time()
    ready_mode = _hls_ready_mode(cfg)
    if compat_ts:
        ready_mode = "continue"
    session = {
        "key": session_key,
        "compat_ts": bool(compat_ts),
        "base_path": _hls_base_path(parsed),
        "work_id": parsed["work_id"],
        "season": parsed["season"],
        "episode": parsed["episode"],
        "movie": parsed["movie"],
        "started": session_started,
        "last_seen": session_started,
        "ph_ts": ph_ts,
        "ph_dir": ph_dir,
        "ph_init": ph_init,
        "fmp4_media": bool(use_fmp4),
        "ph_text": text,
        "subtitle_title": _hls_subtitle_title(work, parsed),
        "width": _hls_dimensions(cfg)[0],
        "height": _hls_dimensions(cfg)[1],
        "subtitles": bool(static_video),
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
        "ready": False,
        "ready_at": 0.0,
        "ready_mode": ready_mode,
        "playlist_target_duration": (
            _HLS_FMP4_TARGET_DURATION
            if (compat_ts or ready_mode == "fmp4"
                or (ready_mode == "continue" and use_fmp4))
            else 0),
    }
    # HEAD must not persist a session: a following GET still needs the
    # playback event and queue trigger. Only GET creates a session.
    if handler.command != "HEAD":
        with _HLS_LOCK:
            _HLS_SESSIONS[session_key] = session
    body = _hls_manifest(session, sign_url)
    _send_hls_manifest(handler, body)
    if handler.command == "HEAD":
        _hls_cleanup_session_resources(session)
    return True


def serve(handler, path, query=None, redirect_url=None, trace=None, sign_url=None):
    request_started = time.monotonic()
    trace = trace or uuid.uuid4().hex[:12]
    total_started = time.perf_counter()
    try:
        return _serve(handler, path, query, redirect_url, request_started, trace,
                      sign_url=sign_url)
    finally:
        timing.emit(trace, "placeholder_total", (time.perf_counter() - total_started) * 1000)


def _serve(handler, path, query, redirect_url, request_started, trace, sign_url=None):
    path_only = urllib.parse.urlsplit(str(path or "")).path
    aux = re.match(r"^(/v/placeholder/[0-9a-fA-F]{6,24}/(?:S\d+E\d+|movie))/hls/(video|subs|ts|fmp4)\.m3u8$", path_only)
    if aux:
        parsed_aux = parse_path(aux.group(1))
        session_aux = _hls_session(parsed_aux or {},
                                   compat=_hls_request_compat_ts(handler))
        if not session_aux:
            handler.send_error(404)
            return
        with _HLS_LOCK:
            session_aux["last_seen"] = time.time()
            need_real_check = session_aux.get("real_status") == "idle"
        aux_kind = aux.group(2)
        need_status = (aux_kind in ("subs", "ts", "fmp4")
                       or not session_aux.get("subtitles", True)
                       or bool(session_aux.get("fmp4_media")))
        if need_status or need_real_check:
            try:
                cfg_aux = timing.timed(trace, "config_load", C.load)
                deadline_aux = time.monotonic() + 1.5
                if need_status:
                    _hls_refresh_status(session_aux, cfg_aux, trace, deadline_aux)
                if need_real_check:
                    _hls_ensure_real(session_aux, cfg_aux, trace, deadline_aux)
            except Exception:
                pass
        if aux_kind == "video":
            body_aux = _hls_video_manifest(session_aux, sign_url)
        elif aux_kind == "ts":
            body_aux = _hls_ts_variant_manifest(session_aux, sign_url)
        elif aux_kind == "fmp4":
            body_aux = _hls_fmp4_placeholder_manifest(session_aux, sign_url)
        else:
            body_aux = _hls_subtitle_manifest(session_aux, sign_url)
        _send_hls_manifest(handler, body_aux)
        return
    hls_seg = parse_hls_path(path)
    if hls_seg:
        try:
            if hls_seg.get("ext") == "vtt":
                session_sub = _hls_session(
                    hls_seg, compat=_hls_request_compat_ts(handler))
                if not session_sub:
                    handler.send_error(404)
                    return
                now = time.time()
                with _HLS_LOCK:
                    session_sub["last_seen"] = now
                try:
                    cfg_sub = timing.timed(trace, "config_load", C.load)
                    _hls_refresh_status(
                        session_sub, cfg_sub, trace, time.monotonic() + 1.5)
                except Exception:
                    pass
                payload = _hls_subtitle_vtt(session_sub, hls_seg["index"]).encode("utf-8")
                compressed = hls_utils.accepts_gzip(getattr(handler, "headers", {}))
                if compressed:
                    payload = hls_utils.gzip_bytes(payload)
                handler.send_response(200)
                handler.send_header("Content-Type", "text/vtt; charset=utf-8")
                if compressed:
                    handler.send_header("Content-Encoding", "gzip")
                handler.send_header("Vary", "Accept-Encoding")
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
    # failure before status_for() can turn it into an immediate error status.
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
    handled = False
    try:
        handled = _serve_hls(handler, path, parsed, cfg, redirect_url, sign_url,
                             request_started, trace, request_deadline,
                             stale_playback_error)
    except Exception as exc:
        print("[placeholder] HLS 占位流异常: %s" % str(exc)[:120], flush=True)
    if handled:
        return
    handler.send_error(503)
