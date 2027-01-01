"""未下载分集的动态占位视频流。

元数据里的占位 .strm 指向 `/v/placeholder/<work_id>/S01E01` 或 `.../movie`。
播放请求到达时：
- 已有真实视频/.strm → 302 到真实播放地址；
- 正在追番/下载 → 返回带当前进度的动态短视频；
- 未加入喜爱 → 触发单集试看下载，并返回提示短片。
"""
import hashlib
import json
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
_CACHE_LOCK = threading.Lock()
_TRIGGER_LOCK = threading.Lock()
_TRIGGERED = {}
_ACTIVE_CLIPS = {}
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
            line = re.sub(r"（\s*\d{1,3}\s*%）", "", line)
            line = re.sub(r"\s*\d{1,3}\s*%", "进行中", line)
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


def serve(handler, path, query=None, redirect_url=None):
    request_started = time.monotonic()
    trace = uuid.uuid4().hex[:12]
    total_started = time.perf_counter()
    try:
        return _serve(handler, path, query, redirect_url, request_started, trace)
    finally:
        timing.emit(trace, "placeholder_total", (time.perf_counter() - total_started) * 1000)


def _serve(handler, path, query, redirect_url, request_started, trace):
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
    info = timing.timed(trace, "status_lookup", lambda: _bounded_call(
        request_deadline,
        lambda: status_for(cfg, parsed["work_id"], parsed["season"],
                           parsed["episode"], parsed["movie"], True, trace), None))
    if not isinstance(info, dict):
        info = {"ok": False, "error": "状态查询超时或异常",
                "text": "播放状态暂时不可用，请稍后重试"}
    real = info.get("real_url")
    if real:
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
            return _bounded_call(
                request_deadline, lambda: _find_real_url(
                    latest, _work, parsed["season"], parsed["episode"], parsed["movie"], trace), "")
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
    if not info.get("real_url") and not info.get("error") and handler.command != "HEAD":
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
            handler.send_response(302)
            handler.send_header("Location", redirect_url(real) if redirect_url else real)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        if isinstance(latest_info, dict):
            info = latest_info
    clip = timing.timed(trace, "clip_generate", lambda: _bounded_call(
        request_deadline, lambda: _prompt_clip(info.get("text") or "正在准备播放"), ""))
    if not clip:
        clip = os.path.join(os.path.dirname(__file__), "assets", "placeholder-fallback.mp4")
    _ACTIVE_CLIPS[path] = (clip, time.time())
    _work = _bounded_call(request_deadline,
                          lambda: library.catalog_entry(parsed["work_id"]) or
                          library.get(_meta_dir(cfg), parsed["work_id"]), None)
    def _wait_real():
        if not _work:
            return ""
        latest = _bounded_call(request_deadline, lambda: timing.timed(trace, "config_load", C.load), {})
        return _bounded_call(
            request_deadline, lambda: _find_real_url(
                latest, _work, parsed["season"], parsed["episode"], parsed["movie"], trace), "")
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
