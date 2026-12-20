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

import config as C
import meta_layout as ML
import library

DEFAULT_BASE = "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787"
PREFIX = "/v/placeholder/"
_RE = re.compile(r"^/v/placeholder/([0-9a-fA-F]{6,24})/(?:S(\d+)E(\d+)|movie)(?:\.mp4)?/?$")
_CACHE_LOCK = threading.Lock()
_TRIGGER_LOCK = threading.Lock()
_TRIGGERED = {}


def stream_base(cfg=None):
    if os.environ.get("CHASEANIME_JELLYFIN_HINT"):
        return DEFAULT_BASE
    cfg = cfg if cfg is not None else C.load()
    base = str((cfg or {}).get("public_base") or "").rstrip("/")
    return base or DEFAULT_BASE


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


def _find_real_url(cfg, work, season, ep, movie=False):
    rel = str(work.get("path") or "")
    if not rel:
        return ""
    roots = [_meta_dir(cfg), ML.META_ROOT, library.builtin_dir()]
    for root in roots:
        if not root:
            continue
        wd = os.path.join(root, rel)
        if not os.path.isdir(wd):
            continue
        dirs = [wd] if movie else [os.path.join(wd, "Season %02d" % int(season))]
        for d in dirs:
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for name in names:
                if not name.lower().endswith(".strm"):
                    continue
                m = re.search(r"S(\d+)E(\d+)", name, re.I)
                if not movie and (not m or int(m.group(1)) != int(season) or int(m.group(2)) != int(ep)):
                    continue
                fp = os.path.join(d, name)
                try:
                    with open(fp, "r", encoding="utf-8") as fh:
                        url = fh.read(8192).strip()
                except OSError:
                    continue
                if url.startswith("http") and not is_placeholder_url(url):
                    return url
    return ""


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
        return ((label + " %d%%") % p) if p is not None else ("已提交 " + label + "，等待完成")
    if task.get("downloader_id"):
        return ("正在下载 %d%%" % p) if p is not None else "懒猫下载器下载中"
    return "等待开始下载"


def _trigger_engine(cfg, log=None):
    import engine
    with _TRIGGER_LOCK:
        now = time.time()
        if now - _TRIGGERED.get("engine", 0) < 5:
            return
        _TRIGGERED["engine"] = now
    try:
        threading.Thread(target=lambda: engine.run(C.load(), log=log, force=True), daemon=True).start()
    except Exception:
        pass


def status_for(cfg, wid, season=1, ep=1, movie=False):
    work = library.catalog_entry(wid) or library.get(_meta_dir(cfg), wid)
    if not work:
        return {"ok": False, "error": "找不到作品", "text": "找不到对应的番剧信息"}
    title = str(work.get("title") or wid)
    real = _find_real_url(cfg, work, season, ep, movie=movie)
    if real:
        return {"ok": True, "real_url": real, "title": title}
    epname = _episode_name(work, season, ep)
    ep_label = "本片" if movie else ("第 %d 集" % int(ep))
    if epname:
        ep_label += "「%s」" % epname[:24]
    tasks = cfg.get("tasks") or []
    task = None
    for t in tasks:
        if str(t.get("work")) != str(wid):
            continue
        if movie and not t.get("trial"):
            task = t
            break
        if not movie and str(t.get("ep")) == str(ep):
            task = t
            break
    follows = cfg.get("follow") or []
    followed = any(str(f.get("id")) == str(wid) for f in follows)
    trial_done = False
    if task:
        state = _task_progress(task)
        if task.get("error"):
            state += "（" + str(task.get("error"))[:60] + "）"
        lines = ["《%s》%s" % (title, ep_label), state,
                 "下载完成后请重新点击播放" if followed else "正在为你试看下载这一集",
                 "想看完整系列并自动追番，请在 Anifin 加入喜爱列表"]
        return {"ok": True, "text": "\n".join(lines), "task": task, "followed": followed}
    if followed:
        lines = ["《%s》%s" % (title, ep_label),
                 "该作品已加入追番，正在排队准备下载",
                 "请稍候，下载完成后重新点击播放",
                 "也可打开 Anifin 查看下载进度"]
        return {"ok": True, "text": "\n".join(lines), "followed": True}
    key = "%s:%s:%s" % (wid, season, ep)
    started = float((cfg.get("playback_trials") or {}).get(key) or 0)
    if started:
        lines = ["《%s》%s" % (title, ep_label),
                 "已提交单集试看下载，正在等待开始",
                 "本次只会下载当前这一集用于试看",
                 "想看完整系列并自动追番，请把它加入喜爱列表"]
    else:
        lines = ["《%s》%s" % (title, ep_label),
                 "尚未下载",
                 "请重新点击播放，将开始单集试看下载",
                 "想看完整系列并自动追番，请把它加入喜爱列表"]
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
    for prefix in ("/media/anif/meta-view/", "/media/anif/meta/", "/media/anif/user_meta/", "/media/anif/builtin_meta/"):
        if path.startswith(prefix):
            rel = path[len(prefix):]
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


def _queue_playback(work, season, ep, movie=False):
    cfg = C.load()
    wid = str(work.get("id") or "")
    if _find_real_url(cfg, work, season, ep, movie=movie):
        return {"ok": True, "real": True}
    follows = cfg.get("follow") or []
    followed = any(str(f.get("id")) == str(wid) for f in follows)
    if followed:
        _trigger_engine(cfg)
        return {"ok": True, "followed": True}
    tkey = "%s:%s:%s" % (wid, season, ep)
    with _TRIGGER_LOCK:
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
        import engine
        res = engine.enqueue_trial_episode(C.load(), wid, season, ep)
        if res.get("ok"):
            _trigger_engine(cfg)
        else:
            try:
                cur = dict(C.load().get("playback_trials") or {})
                cur.pop(tkey, None)
                C.patch({"playback_trials": cur})
            except Exception:
                pass
        return res
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:120]}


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
    return shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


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
    text = _wrap(text)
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
        filt = "drawtext=textfile='%s':fontcolor=white:fontsize=22:line_spacing=10:x=(w-text_w)/2:y=(h-text_h)/2" % esc(txt)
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


def _serve_file(handler, path):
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
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                left -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


def serve(handler, path, query=None, redirect_url=None):
    parsed = parse_path(path)
    if not parsed:
        handler.send_error(404)
        return
    cfg = C.load()
    try:
        info = status_for(cfg, parsed["work_id"], parsed["season"], parsed["episode"], parsed["movie"])
    except Exception as exc:
        handler.send_response(500)
        body = json.dumps({"ok": False, "error": str(exc)[:160]}, ensure_ascii=False).encode()
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body)
        return
    real = info.get("real_url")
    if real:
        handler.send_response(302)
        handler.send_header("Location", redirect_url(real) if redirect_url else real)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return
    clip = make_clip(info.get("text") or "正在准备播放")
    if not clip:
        body = info.get("text") or "无法生成提示视频"
        handler.send_response(503)
        handler.send_header("Content-Type", "text/plain; charset=utf-8")
        handler.send_header("Content-Length", str(len(body.encode("utf-8"))))
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body.encode("utf-8"))
        return
    _serve_file(handler, clip)
