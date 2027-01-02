"""下载编排的内部实现：下单预检、选源与去重，提交给引擎执行，并负责完成后的收尾处理。

对外统一入口是 :class:`video_manager.VideoManager`（单集存在性、.strm 真假判断、
空目录/0 字节清理等查询都走 VideoManager）；本模块只保留下载编排实现与旧模块级
名称的兼容导出，供 VideoManager 委托及旧测试 patch 使用。
"""
import hashlib
import json
import os
import re
import queue
import sys
import time
import threading
import urllib.parse

import config as C
import cloud_gate
import download_sources as DS
import bili_ugc_sources as BUS
import download_history
import library
import meta_layout as ML
import notify
import task_state as TS
import video_store
import video_manager
import videolayout as VL
import vbili
import lazy_drive

_SOURCE_REFRESH_LOCK = threading.Lock()
_SOURCE_REFRESH_ACTIVE = set()
_SOURCE_REFRESH_COOLDOWN = {}
_SOURCE_REFRESH_STATE = {}
_SOURCE_REFRESH_WAITERS = {}
_SOURCE_REFRESH_TTL = 60.0
SOURCE_REFRESH_SEARCH_TIMEOUT = 120.0
SOURCE_REFRESH_STATE_RETENTION = 6 * 60 * 60
MAX_NORMALIZE_RETRIES = 3


def _engine():
    """延迟导入引擎，避免与 engine 的兼容委托形成循环导入。"""
    import engine
    return engine


def _resolve_log(log):
    if log is not None:
        return log
    return _engine()._log


def _log(msg):
    return _engine()._log(msg)


def _byte_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


_OFFLINE_NEGATIVE_WORDS = ("未完成", "无法完成", "不能完成", "没完成",
                           "失败", "取消", "中断")


def _offline_row_negative(row):
    if not isinstance(row, dict):
        return False
    text = str(row.get("status_text") or "")
    return any(word in text for word in _OFFLINE_NEGATIVE_WORDS)


def _offline_row_completed(row):
    """115 marks finished offline tasks as status 2; progress may lag or read 0."""
    if not isinstance(row, dict):
        return False
    try:
        status = int(float(row.get("status")))
    except (TypeError, ValueError):
        status = None
    if _offline_row_negative(row):
        return False
    if status in (-1, 2):
        return status == 2
    if "完成" in str(row.get("status_text") or ""):
        return True
    try:
        pct = int(float(row.get("percentDone") or 0))
    except (TypeError, ValueError):
        pct = 0
    return max(0, min(100, pct)) >= 100


def _cleanup_task_temp(cfg, task, force=True):
    """Best-effort removal of a task's cloud/acceleration temp folder."""
    if not isinstance(task, dict):
        return
    if isinstance(task.get("cloud_destination"), dict):
        try:
            video_store.cleanup_cloud_temp(cfg, task, force=force)
        except Exception:
            pass
    try:
        video_store.cleanup_accel_temp(cfg, task)
    except Exception:
        pass


def _cleanup_bili_task_temp(task):
    """Remove a B站直下 partial/temp file once the job ends or fails."""
    dest = str((task or {}).get("bili_dest") or "")
    if not dest:
        return
    paths = [dest + ".part.mp4"]
    if str(task.get("bili_kind") or "local") == "115":
        paths.append(dest)
    for path in paths:
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
        except OSError:
            pass


def _clear_transient_fields(task, *, clear_progress=False):
    if not isinstance(task, dict):
        return
    task.pop("retry_after", None)
    task.pop("last_transient_error", None)
    task.pop("resubmit_pending", None)
    if clear_progress:
        task.pop("progress_text", None)


def _defer_transient(task, exc, provider="", account="", log=None):
    """Classify a self-healing error and keep the task queued when retries remain.

    Returns ``(is_transient, deferred)``. When ``is_transient`` is true and
    ``deferred`` is false the retry budget is exhausted and the caller records
    the terminal failure with ``TS.transient_failure_error``.
    """
    if not cloud_gate.is_transient_error(exc):
        return False, False
    deferred = TS.defer_transient(task, exc, provider=provider, account=account)
    if log:
        if deferred:
            log(f"{task.get('title', '') or '下载任务'}瞬态错误，{task.get('progress_text')}：{str(exc)[:100]}")
        else:
            log(f"{task.get('title', '') or '下载任务'}瞬态错误重试已用尽：{str(exc)[:100]}")
    return True, deferred


def _cloud_account(cfg, provider, mount_id="", cookie=""):
    provider = str(provider or "")
    cookie = str(cookie or "")
    if not cookie and provider == "115":
        mid = str(mount_id or "")
        if mid:
            try:
                cookie = video_store.cookies(cfg, mid) or ""
            except Exception:                          # noqa: BLE001
                cookie = ""
        if not cookie:
            cookie = str(((cfg or {}).get("storage") or {}).get("115", {}).get("cookies") or "")
        return "115", (cloud_gate.account_key("115", cookie) if cookie else "")
    if not cookie and provider == "quark":
        mid = str(mount_id or "")
        if mid:
            try:
                cookie = video_store.quark_cookie(cfg, mid) or ""
            except Exception:                          # noqa: BLE001
                cookie = ""
        if not cookie:
            cookie = str(((cfg or {}).get("storage") or {}).get("quark", {}).get("cookies") or "")
        return "quark", cloud_gate.account_key("quark", cookie or "anonymous")
    return provider, (cloud_gate.account_key(provider, cookie) if cookie else "")


def _task_cloud_account(cfg, task):
    dest = (task or {}).get("cloud_destination") or {}
    if not isinstance(dest, dict):
        return "", ""
    mid = dest.get("mount_id") or ""
    provider = dest.get("type") or video_store.mount_type(cfg, mid) or ""
    return _cloud_account(cfg, provider, mid)


def _direct_task_account(cfg, task):
    if str((task or {}).get("bili_kind") or "") != "115":
        return "", ""
    return _cloud_account(cfg, "115", (task or {}).get("bili_mount_id") or "")


def _retry_waiting(task):
    try:
        return float((task or {}).get("retry_after") or 0) > time.time()
    except (TypeError, ValueError):
        return False


def _video_target_account(cfg, exc):
    """Provider/account key of the configured video target matching *exc*."""
    text = str(exc or "")
    low = text.lower()
    targets = []
    for key in ("video_target", "video_fallback_target"):
        target = (cfg or {}).get(key)
        if isinstance(target, dict) and target:
            targets.append(target)
    for target in targets:
        mid = str(target.get("mount_id") or "")
        typ = target.get("type") or (video_store.mount_type(cfg, mid) if mid else "") or ""
        if typ == "115" and "115" in text:
            return _cloud_account(cfg, "115", mid)
        if typ == "quark" and ("夸克" in text or "quark" in low):
            return _cloud_account(cfg, "quark", mid)
    for target in targets:
        mid = str(target.get("mount_id") or "")
        typ = target.get("type") or (video_store.mount_type(cfg, mid) if mid else "") or ""
        if typ in ("115", "quark"):
            return _cloud_account(cfg, typ, mid)
    return "", ""


def _failure_error(task, error):
    """把主用失败原因和备用目录失败原因合并进最终错误，避免回退后信息丢失。"""
    error = str(error or "")
    primary = str((task or {}).get("primary_error") or "").strip()
    fallback = str((task or {}).get("fallback_error") or "").strip()
    extras = []
    if primary and primary != error and primary not in error:
        extras.append("主用失败：" + primary)
    if fallback and fallback != error and fallback not in error and fallback not in primary:
        extras.append("备用目录失败：" + fallback)
    return error + ("（" + "；".join(extras) + "）" if extras else "")


def _normalization_failed(task, exc, result, record):
    """Bound post-download normalization retries and persist an actionable terminal failure."""
    retries = _byte_count(task.get("normalize_retries")) + 1
    task["normalize_retries"] = retries
    reason = str(exc or "视频整理失败")[:240]
    if retries < MAX_NORMALIZE_RETRIES:
        task["error"] = reason
        task["progress_text"] = f"视频整理失败，等待重试（{retries}/{MAX_NORMALIZE_RETRIES}）"
        return False
    message = f"视频整理失败，已重试 {retries} 次，任务终止：{reason}"
    task["error"] = message
    task["progress_text"] = message
    task["status"] = "failed"
    task["task_state"] = "failed"
    result["failed"] += 1
    record(dict(task, status="failed", error=message))
    return True


# ---------------- 通知 / 历史记录 ----------------
def done_notify_title(work, task):
    wt = str((work or {}).get("title") or (task or {}).get("title") or "")
    lib = str((work or {}).get("library") or (task or {}).get("library") or "")
    if lib == "电影":
        title = f"《{wt}》下载完成"
    else:
        try:
            sn = int((task or {}).get("season") or 1)
        except (TypeError, ValueError):
            sn = 1
        title = f"《{wt}》第{sn}季 第{(task or {}).get('ep') or '?'}集 下载完成"
    if (task or {}).get("trial"):
        title += "（单集点播）"
    return title


def notify_done(work, task, body=None, extra=None):
    title = done_notify_title(work, task)
    if body is None:
        body = f"来源：{str((task or {}).get('title') or '')[:100]}"
    if extra is None:
        extra = {"work": (work or {}).get("id") or (task or {}).get("work"),
                 "season": (task or {}).get("season"), "ep": (task or {}).get("ep")}
    wid = str(extra.get("work") or "")
    season = str(extra.get("season") or 1)
    episode = str(extra.get("ep") or "")
    if wid and episode:
        try:
            prior = (C.load().get("notifications") or [])
            if any(str(n.get("work") or "") == wid
                   and str(n.get("season") or 1) == season
                   and str(n.get("ep") or "") == episode
                   and n.get("kind") == "download" for n in prior if isinstance(n, dict)):
                return title
        except Exception:
            pass
    notify.push(title, body, kind="download", extra=extra)
    return title


def record_history(hist, entry):
    """把一条完成/失败/排队记录合并进 history（一集只保留一条并原地更新）。"""
    now = int(time.time())
    entry["at"] = now
    st = TS.state_from_status(entry.get("status"))
    sync_status = str(entry.get("status") or "") in TS.STAGES
    key = download_history.record_key(entry)
    if key:
        target = None
        for h in reversed(hist):
            if isinstance(h, dict) and download_history.record_key(h) == key:
                target = h
                break
        if target is not None:
            download_history.reset_stale_attempt_fields(target, entry)
            download_history.merge_record(target, entry, now)
            if st:
                target["task_state"] = st
            return
    k = (str(entry.get("work") or ""), str(entry.get("season") or ""),
         str(entry.get("ep") or ""), str(entry.get("status") or ""),
         str(entry.get("strm") or entry.get("error") or ""))
    for h in hist[-80:]:
        hk = (str(h.get("work") or ""), str(h.get("season") or ""),
              str(h.get("ep") or ""), str(h.get("status") or ""),
              str(h.get("strm") or h.get("error") or ""))
        if hk == k and abs(int(h.get("at") or 0) - now) < 1800:
            return
    if st:
        try:
            TS.record_transition(entry, st, now=now, strict=False,
                                 sync_status=sync_status, error=entry.get("error"))
        except Exception:
            pass
    hist.append(entry)
    del hist[:-300]


# ---------------- 预检：真实视频 / 占位回退 / 去重 ----------------
def task_dedupe_match(cfg, ih, url, wid, season, ep):
    """仅按当前活动任务去重；下载历史记录不参与拦截新下载。"""
    key_url = (url or "").strip()
    for t in (cfg.get("tasks") or []):
        if ih and t.get("hash") == ih:
            return t
        if key_url and (t.get("source_url") or "").strip() == key_url:
            return t
    return None


def select_source(items, preferred="", expected_eps=None):
    """按偏好/完整度选择字幕组来源（委托引擎的评分原语）。"""
    return _engine().choose_series_source(items, preferred, expected_eps=expected_eps)


def cleanup_invalid_video_entries(cfg, work, season=None, episode=None):
    """删除目标目录中无副作用的假视频：空目录、0 字节文件（仅限视频文件名）。"""
    return video_manager.VideoManager(cfg).cleanup_invalid_entries(work, season, episode)


def check_existing_video(cfg, work, season, ep, source_title=None, source_size=None):
    """兼容 wrapper：单集存在性与可补写 .strm 的视频信息统一委托 VideoManager。"""
    vm = video_manager.VideoManager(cfg)
    if source_title is None and source_size is None:
        return vm.check_existing_video(work, season, ep)
    if source_size is None:
        return vm.check_existing_video(work, season, ep, source_title)
    return vm.check_existing_video(work, season, ep, source_title, source_size)


# ---------------- 写 .strm / 完成收尾原语 ----------------
def _norm_variant_tag(value):
    return video_manager._norm_variant_tag(value)


def _strm_variant_from_fname(fname, movie=False, base_std=""):
    """从最终视频文件名提取版本后缀（如 [Group] - 1080p / 2160p）。"""
    return video_manager._strm_variant_from_fname(fname, movie=movie, base_std=base_std)


def _strm_item_variant(name, movie=False, base_std=""):
    """解析已有 .strm 文件名的版本后缀。"""
    return video_manager._strm_item_variant(name, movie=movie, base_std=base_std)


def write_strm(cfg, work, title, fid, fname="", provider="115", season_number=None, episode=None):
    """把新下的集写成 strm；委托统一 VideoManager 处理多版本与占位覆盖。"""
    return video_manager.VideoManager(cfg, log=_engine()._log).write_strm(
        work, title, fid, fname=fname, provider=provider,
        season_number=season_number, episode=episode)


def run_engine(log=None, jf_refresh=None, force=False, follow_check=True, playback_only=False,
               only_work=None, only_season=None):
    """订单入队后触发引擎执行（引擎负责实际下载与轮询）。"""
    E = _engine()
    return E.run_and_save(log=_resolve_log(log), jf_refresh=jf_refresh, force=force,
                          follow_check=follow_check, playback_only=playback_only,
                          only_work=only_work, only_season=only_season)


# ---------------- 下单入口 ----------------
def add_video_download(cfg, args, log=None):
    """通用视频下载（电影/电视剧/动漫/其他）：预检后提交给引擎执行。"""
    E = _engine()
    log = _resolve_log(log)
    title = str((args or {}).get("title") or "").strip()
    url = str((args or {}).get("url") or (args or {}).get("link") or "").strip()
    if not title or not url:
        return {"ok": False, "error": "需要 title 和 url（magnet / ed2k / HTTP 链接）"}
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme.lower() not in ("magnet", "ed2k", "http", "https") or
                (parsed.scheme.lower() in ("http", "https") and not parsed.hostname) or
                len(url) > 16384 or any(ord(c) < 32 for c in url)):
            raise ValueError()
    except ValueError:
        return {"ok": False, "error": "下载链接无效，请使用 magnet、ed2k 或 HTTP(S) 链接"}
    problem = video_store.target_error(cfg, live=True)
    if problem:
        return {"ok": False, "error": problem}
    kind = str((args or {}).get("kind") or "video").lower()
    lib = str((args or {}).get("library") or
              {"movie": "电影", "tv": "电视剧", "anime": "动漫", "video": "电影"}.get(kind, "电影"))
    if lib not in ("电影", "电视剧", "动漫"):
        return {"ok": False, "error": "library 只支持 电影/电视剧/动漫"}
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    year = str((args or {}).get("year") or "").strip()
    if (title in (".", "..") or len(title) > 200 or any(ord(c) < 32 for c in title) or
            "/" in title or "\\" in title or (year and not re.fullmatch(r"\d{4}", year))):
        return {"ok": False, "error": "标题或年份无效"}
    try:
        season = int((args or {}).get("season", 1))
        episode = int((args or {}).get("episode", 1))
        if not 1 <= season <= 999 or not 1 <= episode <= 9999:
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        return {"ok": False, "error": "季数或集数无效"}
    norm = lambda x: re.sub(r"\W+", "", str(x or "").lower())
    found = None
    want_wid = str((args or {}).get("work_id") or "").strip()
    want_rel = str((args or {}).get("rel") or "").strip()
    if want_wid and want_rel:
        found = {"id": want_wid, "path": want_rel, "title": title, "library": lib,
                 "year": year, "tmdb": str((args or {}).get("tmdb") or "")}
    try:
        if not found:
            for w in (library.scan(meta_dir) or []):
                if want_wid and str(w.get("id")) == want_wid:
                    found = w; break
                if norm(w.get("title")) == norm(title) and str(w.get("library") or "") == lib:
                    found = w; break
    except Exception:
        pass
    if (cfg.get("video_target") or cfg.get("video_fallback_target")) and not bool((args or {}).get("allow_multi_version")):
        layout_work = found or VL.work_for(title, lib, year, str((args or {}).get("tmdb") or ""))
        try:
            exists, linked = video_manager.VideoManager(cfg, log=log).check_existing_video(
                layout_work, season, episode,
                (args or {}).get("source_title") or (args or {}).get("name")
                or (args or {}).get("title"), source_size=(args or {}).get("size"))
            if exists:
                repaired = ""
                provider = "115"
                if linked and layout_work.get("path"):
                    provider = str(linked.get("provider") or "115")
                    fid = ((str(linked.get("mount_id") or "") + "~"
                            if linked.get("mount_id") else "")
                           + str(linked.get("pc") or linked.get("fid") or ""))
                    try:
                        repaired = video_manager.VideoManager(cfg, log=log).write_strm(
                            layout_work, title, fid, linked.get("name") or "",
                            provider, season, episode) or ""
                    except Exception:
                        repaired = ""
                try:
                    rec = {"work": str((found or {}).get("id") or want_wid), "season": season,
                           "ep": episode, "title": title, "status": "done", "preexisting": True,
                           "stage": "目标目录已有视频", "added": int(time.time())}
                    if linked:
                        try:
                            import download_history as _DH
                            dtype = (_DH.existing_bili_download_type(
                                C.load().get("history") or [], rec) or provider)
                        except Exception:
                            dtype = provider
                        rec.update({"name": linked.get("name") or "",
                                    "size_bytes": _byte_count(linked.get("size")),
                                    "download_type": dtype})
                    if repaired:
                        rec["strm"] = repaired
                    if repaired:
                        try:
                            import library as _L
                            _L.invalidate()
                        except Exception:                 # noqa: BLE001
                            pass
                    cur = C.load()
                    hist = list(cur.get("history") or [])
                    prior = next((h for h in reversed(hist) if isinstance(h, dict) and
                                  str(h.get("work") or "") == rec["work"] and
                                  str(h.get("season") or "") == str(season) and
                                  str(h.get("ep") or "") == str(episode) and
                                  h.get("preexisting")), None)
                    if prior:
                        if rec.get("download_type", "").startswith("bili_"):
                            prior["download_type"] = rec["download_type"]
                            C.patch({"history": hist[-300:]})
                    else:
                        hist.append(rec)
                        C.patch({"history": hist[-300:]})
                except Exception:
                    pass
                return {"ok": True, "duplicate": True, "message": "目标目录已有视频，已跳过下载",
                        "linked": linked, "strm": repaired}
        except (ValueError, OSError, RuntimeError) as exc:
            if not cloud_gate.is_transient_error(exc):
                return {"ok": False, "error": "检查视频目录失败：" + str(exc)}
            log("检查视频目录瞬态失败，跳过预检继续下载：" + str(exc)[:120])
    if found:
        wid, rel = found["id"], found["path"]
    else:
        grp = year if lib == "电影" else (f"{year}年-春季番" if year else "其他")
        if not grp:
            grp = "其他"
        folder = f"{title} ({year})" if year else title
        rel = f"{lib}/{grp}/{folder}"
        # FUSE paths are read-only projections; persist new work metadata in upper.
        root = os.path.join(ML.writable_meta_root(meta_dir), rel)
        os.makedirs(root, exist_ok=True)
        if lib != "电影":
            os.makedirs(os.path.join(root, f"Season {season:02d}"), exist_ok=True)
        nfo_path = os.path.join(root, "movie.nfo" if lib == "电影" else "tvshow.nfo")
        if not os.path.exists(nfo_path):
            tmdb = str((args or {}).get("tmdb") or "")
            plot = str((args or {}).get("plot") or "")
            from xml.sax.saxutils import escape as _esc
            tag = "movie" if lib == "电影" else "tv"
            body = (f"<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<{tag}>\n"
                    f"  <title>{_esc(title)}</title>\n  <year>{_esc(year)}</year>\n"
                    f"  <plot>{_esc(plot)}</plot>\n"
                    + (f"  <uniqueid type=\"tmdb\" default=\"true\">{_esc(tmdb)}</uniqueid>\n  <tmdbid>{_esc(tmdb)}</tmdbid>\n" if tmdb else "")
                    + f"</{tag}>\n")
            with open(nfo_path, "w", encoding="utf-8") as output:
                output.write(body)
        try:
            import jf_refresh
            jf_refresh.notify_path(root, reason="work_created", meta_dir=meta_dir)
        except Exception:                           # noqa: BLE001
            pass
        wid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
        try:
            VL.ensure_work_dir(cfg, VL.work_for(title, lib, year,
                                str((args or {}).get("tmdb") or "")),
                               None if lib == "电影" else season, log=E._log)
        except Exception:
            pass
        try:
            library.invalidate()
        except Exception:
            pass
    cookies = ((cfg.get("storage") or {}).get("115") or {}).get("cookies") or ""
    targets = E._video_targets(cfg)
    if not targets and not cookies:
        return {"ok": False, "error": "请配置懒猫网盘视频目录或登录 115"}
    ih = E.infohash_of_url(url)
    tasks = cfg.get("tasks") or []
    dup = task_dedupe_match(cfg, ih, url, wid, season, episode)
    if dup:
        return {"ok": True, "duplicate": True, "task": dup}
    local = {}
    offline_pending = None
    submit_pending = None
    if targets:
        try:
            local = E._submit_video_target(cfg, url, log=log)
        except Exception as e:                         # noqa: BLE001
            if cloud_gate.is_transient_error(e):
                submit_pending = e
                local = {}
            else:
                return {"ok": False, "error": str(e)}
    else:
        try:
            _added = bool(E.offline_add_url(cookies, title, url, log=log))
        except Exception as _exc:                      # noqa: BLE001
            if cloud_gate.is_transient_error(_exc):
                offline_pending = _exc
                _added = True
            else:
                return {"ok": False, "error": "115 离线添加失败（检查链接/115 登录）"}
        if not _added:
            return {"ok": False, "error": "115 离线添加失败（检查链接/115 登录）"}
    name = str((args or {}).get("name") or title)
    tk = {"hash": ih, "title": name,
          "source_title": str((args or {}).get("source_title") or name),
          "work": wid, "rel": rel, "library": lib,
          "ep": episode if lib != "电影" else 1, "season": season, "kind": kind,
          "generic": True, "added": int(time.time()), "source_url": url,
          "trial": bool(args.get("trial"))}
    if (args or {}).get("batch"):
        tk["batch"] = True
        tk["episode_range"] = (args or {}).get("episode_range")
        if (args or {}).get("batch_episodes") is not None:
            tk["batch_episodes"] = list(args.get("batch_episodes") or [])
    tk["layout"] = VL.layout_work(found or VL.work_for(
        title, lib, year, str((args or {}).get("tmdb") or "")))
    tk.update(local)
    if not ih:
        tk["match_name"] = name
    pending_exc = offline_pending if offline_pending is not None else submit_pending
    if pending_exc is not None:
        TS.init_record(tk, "queued", now=tk.get("added"))
        if offline_pending is not None:
            tk["offline_add_pending"] = True
            provider, account = "115", (
                cloud_gate.account_key("115", cookies or "") if cookies else "")
        else:
            tk["submit_pending"] = True
            provider, account = _video_target_account(cfg, pending_exc)
        if not TS.defer_transient(tk, pending_exc, provider=provider,
                                  account=account):
            return {"ok": False, "error": TS.transient_failure_error(tk, pending_exc)}
    else:
        TS.init_record(tk, "queued", now=tk.get("added"))
    tasks.append(tk)
    cfg["tasks"] = tasks
    log(f"通用视频下载已加入：{title[:50]} → {lib}")
    return {"ok": True, "task": tk, "work": wid, "rel": rel, "library": lib, "infohash": ih}


def _merge_source_items(*groups):
    items = []
    for group in groups:
        for it in group or []:
            if isinstance(it, dict):
                items.append(it)
    return DS.dedupe_candidates(items)


def _live_source_items(cfg, title, fchs, season, log=None):
    import sys
    if os.environ.get("ANIFIN_DISABLE_LIVE_SOURCES") == "1" or "unittest" in sys.modules:
        return []
    try:
        import engine as E
        live = E.collect_sources(cfg, title, fchs, log=log) or []
    except Exception as exc:
        if log:
            log("实时搜索片源失败：" + str(exc)[:80])
        return []
    for it in live:
        it.setdefault("season", season)
    return live


def _source_refresh_key(wid, season):
    return (str(wid), int(season))


def source_refresh_state(wid, season, episode):
    """Return playback refresh state for one episode, if a detached search ran."""
    with _SOURCE_REFRESH_LOCK:
        _prune_source_refresh_states_locked(time.time())
        return dict(_SOURCE_REFRESH_STATE.get((str(wid), int(season), int(episode))) or {})


def source_refresh_records():
    """Return detached playback refreshes for the downloads UI."""
    with _SOURCE_REFRESH_LOCK:
        _prune_source_refresh_states_locked(time.time())
        return [(key, dict(value)) for key, value in _SOURCE_REFRESH_STATE.items()]


def _prune_source_refresh_states_locked(now):
    """Close orphaned running rows and discard old terminal refresh state."""
    for key, state in list(_SOURCE_REFRESH_STATE.items()):
        status = str(state.get("status") or "")
        try:
            updated = float(state.get("updated") or now)
        except (TypeError, ValueError, OverflowError):
            updated = now
        age = max(0.0, now - updated)
        if status == "running" and age > SOURCE_REFRESH_SEARCH_TIMEOUT + 30:
            state.update(status="failed", error="来源刷新超时，请重新点播", updated=now)
        elif status in ("failed", "queued") and age > SOURCE_REFRESH_STATE_RETENTION:
            _SOURCE_REFRESH_STATE.pop(key, None)


def _collect_sources_with_timeout(engine, cfg, title, channels, log=None):
    """Collect sources on a daemon worker and bound how long refresh stays running."""
    result = queue.Queue(maxsize=1)

    def collect():
        try:
            result.put((True, engine.collect_sources(cfg, title, channels, log=log)))
        except BaseException as exc:  # propagate worker errors into the refresh finalizer
            result.put((False, exc))

    threading.Thread(target=collect, name="source-refresh-search", daemon=True).start()
    try:
        ok, value = result.get(timeout=max(0.01, float(SOURCE_REFRESH_SEARCH_TIMEOUT)))
    except queue.Empty as exc:
        raise TimeoutError("在线来源搜索超时") from exc
    if not ok:
        raise value
    return value or []


def _persist_live_sources(work, meta_dir, rel, season, items):
    """Merge live-search candidates into sidecars without dropping dedupe state.

    Live search runs on playback/follow precheck and shares sidecar files with
    the background source refresh. Merge + dedupe through download_sources so
    whichever writer runs last cannot reintroduce mirror/infohash duplicates
    or discard existing provider fields.
    """
    import engine as E
    grouped = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        ep = item.get("episode")
        if ep in (None, ""):
            ep = item.get("ep")
        if ep in (None, ""):
            try:
                ep = E._item_episode(item)
            except Exception:
                ep = 0
        try:
            ep = int(ep or 0)
        except (TypeError, ValueError):
            continue
        if ep < 1:
            continue
        grouped.setdefault(ep, []).append(item)
    if not grouped:
        return 0
    return DS.merge_and_write_sidecars(work, meta_dir, rel, season, grouped)


def _refresh_sources_detached(cfg, wid, work, season, episode, log=None, fallback=False,
                              episodes=None):
    """Launch/reuse one season search and retry every waiting episode after it persists."""
    key = _source_refresh_key(wid, season)
    try:
        waiting_eps = {int(episode)}
        waiting_eps.update(int(ep) for ep in (episodes or []) if int(ep) > 0)
    except (TypeError, ValueError):
        waiting_eps = {int(episode)}
    now = time.monotonic()
    with _SOURCE_REFRESH_LOCK:
        last = _SOURCE_REFRESH_COOLDOWN.get(key)
        if key in _SOURCE_REFRESH_ACTIVE:
            _SOURCE_REFRESH_WAITERS.setdefault(key, set()).update(waiting_eps)
            for ep in waiting_eps:
                _SOURCE_REFRESH_STATE[(str(wid), int(season), ep)] = {
                    "status": "running", "done": 0, "total": 0,
                        "current": "正在搜索可用来源", "work_name": str(work.get("title") or ""),
                        "updated": time.time()}
            return True
        if last is not None and now - last < _SOURCE_REFRESH_TTL:
            return False
        _SOURCE_REFRESH_ACTIVE.add(key)
        _SOURCE_REFRESH_COOLDOWN[key] = now
        _SOURCE_REFRESH_WAITERS[key] = set(waiting_eps)
        for ep in waiting_eps:
            _SOURCE_REFRESH_STATE[(str(wid), int(season), ep)] = {
                "status": "running", "done": 0, "total": 0, "current": "正在搜索可用来源",
                "work_name": str(work.get("title") or ""), "updated": time.time()}

    def run():
        queued_any = False
        try:
            E = _engine()
            title = work.get("title") or ""
            chans = next((f.get("channels") for f in (cfg.get("follow") or [])
                          if str(f.get("id")) == str(wid)), None) or []
            fresh = _collect_sources_with_timeout(E, cfg, title, chans, log=log)
            for item in fresh:
                item.setdefault("season", int(season))
            fresh = E._normalize_season_items(fresh, work, season)
            _persist_live_sources(work, cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT,
                                  work.get("path") or "", season, fresh)
            refresh_error = "" if fresh else "来源刷新完成，未找到可下载的这一集片源"
        except Exception as exc:
            if log:
                log("后台刷新点播来源失败：" + str(exc)[:100])
            fresh = []
            refresh_error = "来源刷新失败：" + str(exc)[:120]
        # Requests may join this active season refresh while it runs. Drain the
        # waiter set until empty, then remove active+waiters atomically.
        while True:
            with _SOURCE_REFRESH_LOCK:
                eps = sorted(_SOURCE_REFRESH_WAITERS.get(key) or [])
                if eps:
                    _SOURCE_REFRESH_WAITERS[key].clear()
                else:
                    _SOURCE_REFRESH_WAITERS.pop(key, None)
                    _SOURCE_REFRESH_ACTIVE.discard(key)
                    break
            for ep in eps:
                state_key = (str(wid), int(season), ep)
                if not fallback or refresh_error:
                    with _SOURCE_REFRESH_LOCK:
                        _SOURCE_REFRESH_STATE[state_key] = {
                            "status": "failed", "done": len(fresh), "total": len(fresh),
                            "error": refresh_error or "来源刷新未能完成",
                            "work_name": str(work.get("title") or ""), "updated": time.time()}
                    continue
                current = C.load()
                already_queued = any(
                    str(task.get("work") or "") == str(wid)
                    and str(task.get("season") or "1") == str(season)
                    and str(task.get("ep") or "") == str(ep)
                    and str(task.get("status") or "queued") not in ("failed", "cancelled", "done")
                    for task in current.get("tasks") or [] if isinstance(task, dict))
                if already_queued:
                    result = {"ok": True, "already": True}
                else:
                    retry_cfg = dict(current)
                    retry_cfg.setdefault("meta_dir", cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)
                    result = enqueue_trial_episode(retry_cfg, wid, season, ep,
                                                   log=log, trial=True, _refresh=False)
                if result.get("ok"):
                    queued_any = queued_any or not result.get("already")
                    with _SOURCE_REFRESH_LOCK:
                        _SOURCE_REFRESH_STATE[state_key] = {
                            "status": "queued", "done": len(fresh), "total": len(fresh),
                            "current": ("已存在下载任务" if result.get("already")
                                        else "新来源已找到，已自动加入下载"),
                            "work_name": str(work.get("title") or ""), "updated": time.time()}
                    if log and not result.get("already"):
                        log(f"在线来源兜底已加入下载：{title} S{season:02d}E{ep:02d}")
                else:
                    with _SOURCE_REFRESH_LOCK:
                        _SOURCE_REFRESH_STATE[state_key] = {
                            "status": "failed", "done": len(fresh), "total": len(fresh),
                            "error": str(result.get("error") or "新来源未能加入下载"),
                            "work_name": str(work.get("title") or ""), "updated": time.time()}
        if queued_any:
            try:
                import video_events
                video_events.wake()
            except Exception:
                pass
            try:
                import event_checker
                event_checker.download_requested(
                    "source_fallback", work_id=wid, season=season, follow_check=False)
            except Exception:
                pass

    threading.Thread(target=run, name=f"source-refresh-{wid}-{season}", daemon=True).start()
    return True


def download_source_season(cfg, wid, season=1, source="", group="", log=None):
    """按指定来源/字幕组把一季可用集加入下载队列（允许与现有版本并存）。"""
    E = _engine()
    log = _resolve_log(log)
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        season = int(season)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的季号"}
    work = library.get(meta_dir, str(wid)) or library.catalog_entry(str(wid))
    if not work:
        return {"ok": False, "error": "找不到作品"}
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "作品缺少元数据路径"}
    if lib != "电影":
        user_abs = os.path.join(meta_dir, rel)
        if not os.path.isdir(user_abs):
            import follow_ops
            r = follow_ops.ensure_meta_reference(meta_dir, str(wid), title=title)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "元数据引用失败"}
    side_all = DS.sources_for_work(str(wid), meta_dir=meta_dir, rel_path=rel, work=work)
    bili_cfg = ((cfg.get("sources") or {}).get("bilibili") or {})
    if BUS.expand_and_persist(work, bili_cfg.get("cookies") or "", side_all, meta_dir, rel):
        side_all = DS.sources_for_work(str(wid), meta_dir=meta_dir, rel_path=rel, work=work)
    items = E._items_from_sidecars(side_all, season_filter=season)
    fchs = next((f.get("channels") for f in (cfg.get("follow") or [])
                 if str(f.get("id")) == str(wid)), None) or []
    # 点播/按来源下载也要实时查一次，避免只用旧 .sources.json 里缺失或不完整的候选。
    if not items:
        items = E.collect_sources(cfg, title, fchs, log=log) or []
        for it in items:
            it.setdefault("season", season)
    else:
        items = _merge_source_items(items, _live_source_items(cfg, title, fchs, season, log=log))
    items = E._normalize_season_items(items, work, season)
    pool = [it for it in items
            if (not source or str(it.get("source") or "") == str(source))
            and (not group or E._item_group(it) == str(group))]
    by_ep = {}
    for it in pool:
        if E.is_batch_item(it):
            continue
        ep = E._item_episode(it)
        if it.get("direct") and isinstance(it.get("bili_ep"), dict) and it["bili_ep"].get("bvid"):
            # Direct B站 is not an offlineable playback/source download.
            continue
        ih = E._resolve_infohash(it)
        if not ep or not ih:
            continue
        sc = E._item_score(it)
        tag = str(it.get("title") or it.get("release_title") or "")
        if ep not in by_ep or sc > by_ep[ep][0]:
            by_ep[ep] = (sc, ih, tag)
    all_eps = E._season_episode_numbers(work, season)
    if not all_eps:
        all_eps = sorted(by_ep.keys())
    missing_eps = [ep for ep in all_eps if ep not in by_ep]
    batch_plan = []
    if missing_eps:
        picked = set()
        for ep in missing_eps:
            cand = E.pick_batch_item(pool, episode=ep, work=work, season=season)
            if not cand:
                continue
            ih = E._resolve_infohash(cand)
            if not ih or ih in picked:
                continue
            picked.add(ih)
            batch_plan.append((ep, cand, ih))
    if not by_ep and not batch_plan:
        return {"ok": False, "error": "该来源没有可用片源"}
    added = []
    errors = []
    new_tasks = []
    tasks_added = 0
    for ep in sorted(by_ep):
        _sc, ih, tag = by_ep[ep]
        args = {"title": title, "source_title": tag or title,
                "url": E._magnet(ih, tag or title), "library": lib,
                "year": str(work.get("year") or ""), "tmdb": str(work.get("tmdb") or ""),
                "season": season, "episode": ep, "work_id": str(wid), "rel": rel,
                "allow_multi_version": True}
        r = E.add_video_download(cfg, args, log=log)
        if r.get("ok"):
            added.append(ep)
            tasks_added += 1
            if isinstance(r.get("task"), dict):
                new_tasks.append(r["task"])
        else:
            errors.append(f"E{ep}:{r.get('error') or '失败'}")
    batch_tasks = 0
    for anchor_ep, it, ih in batch_plan:
        tag = str(it.get("title") or it.get("release_title") or "")
        covered = E.batch_episodes_for(it, work, season) or [anchor_ep]
        args = {"title": title, "source_title": tag or title,
                "url": E._magnet(ih, tag or title), "library": lib,
                "year": str(work.get("year") or ""), "tmdb": str(work.get("tmdb") or ""),
                "season": season, "episode": anchor_ep, "work_id": str(wid), "rel": rel,
                "allow_multi_version": True, "batch": True,
                "episode_range": it.get("episode_range"),
                "batch_episodes": covered}
        r = E.add_video_download(cfg, args, log=log)
        if r.get("ok"):
            tasks_added += 1
            batch_tasks += 1
            added.extend(covered)
            if isinstance(r.get("task"), dict):
                new_tasks.append(r["task"])
        else:
            errors.append(f"batch:{r.get('error') or '失败'}")
    episodes = sorted(set(added))
    if tasks_added:
        try:
            def _merge_tasks(cur):
                cur_tasks = list(cur.get("tasks") or [])
                for tk in new_tasks:
                    if TS.find_duplicate(cur_tasks, tk) is None:
                        cur_tasks.append(tk)
                cur["tasks"] = cur_tasks
            C.update(_merge_tasks)
        except Exception:
            pass
    return {"ok": bool(tasks_added), "added": tasks_added, "episodes": episodes,
            "batch_tasks": batch_tasks, "errors": errors[:5], "source": source,
            "group": group, "error": "" if tasks_added else "未能加入任何集"}


def _history_retry_record(cfg, wid, season, episode, work_index=None):
    hist = cfg.get("history")
    if not isinstance(hist, list):
        return None
    key = (str(wid), str(season), str(episode))
    for item in reversed(hist):
        if isinstance(item, dict) and download_history.record_key(item) == key:
            return item
    # /api/downloads 会把旧多季 work_id 注解成拆分后的单季作品；重试请求带的是
    # 注解后的 id，需要按同一解析规则找回原始历史记录里的参数。
    index = work_index
    if not getattr(index, "by_id", None):
        try:
            meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
            works, _scanning = library.merged(meta_dir)
            index = download_history.WorkIndex(works)
        except Exception:
            index = None
    if not getattr(index, "by_id", None):
        return None
    for item in reversed(hist):
        if not isinstance(item, dict):
            continue
        try:
            row = download_history.annotate_record(item, index)
        except Exception:
            continue
        if (str(row.get("work") or "") == str(wid)
                and str(row.get("season") or 1) == str(season)
                and str(row.get("ep") or "") == str(episode)):
            return item
    return None


def _record_bili_hint(record):
    """True/False/None: whether a failed history record was a B站 direct job."""
    if not isinstance(record, dict):
        return None
    dt = str(record.get("download_type") or "").strip().lower()
    if dt.startswith("bili"):
        return True
    family = download_history.latest_attempt_family(record)
    url = str(record.get("source_url") or record.get("url") or "").strip().lower()
    if family == "bili":
        if url and "bilibili.com" not in url and not url.startswith("bilibili:"):
            return False
        return True
    if family == "generic":
        return False
    if url:
        return ("bilibili.com" in url or url.startswith("bilibili:"))
    src = str(record.get("source") or "").strip().lower()
    if src == "bilibili":
        return True
    if src:
        return False
    return None


def _work_bili_only_follow(cfg, wid):
    for f in cfg.get("follow") or []:
        if isinstance(f, dict) and str(f.get("id")) == str(wid):
            chans = [str(c or "").strip().lower() for c in (f.get("channels") or [])
                     if str(c or "").strip()]
            return bool(chans) and all(c == "bilibili" for c in chans)
    return False


def _bili_task_from_history(record, work, wid, season, episode):
    """Rebuild the exact B站直下 task saved in a failed history record."""
    if not isinstance(record, dict):
        return None
    epinfo = record.get("bili_ep")
    if not isinstance(epinfo, dict) or not epinfo:
        return None
    if not (epinfo.get("bvid") or epinfo.get("ep_id") or epinfo.get("cid")):
        return None
    job_id = str(record.get("bili_job") or "").strip() or f"bili-{wid}-{season}-{episode}"
    kind = str(record.get("bili_kind") or "").strip().lower()
    dest = str(record.get("bili_dest") or "").strip()
    mount_id = str(record.get("bili_mount_id") or "").strip()
    cid = str(record.get("bili_cid") or "").strip()
    parts = record.get("bili_dir_parts")
    filename = str(record.get("bili_filename") or "").strip()
    uid = str(record.get("bili_uid") or "").strip()
    dest_rel = str(record.get("bili_dest_rel") or "").strip()
    if not kind:
        if mount_id and cid:
            kind = "115"
        elif dest or uid or dest_rel:
            kind = "local"
        else:
            return None
    if kind == "115":
        if not (mount_id and cid and isinstance(parts, (list, tuple))
                and parts and filename):
            return None
        if not dest:
            dest = _engine()._bili_temp_path(job_id)
    elif kind == "local":
        if not (dest and uid and dest_rel):
            return None
    else:
        return None
    title = str(record.get("title") or record.get("original_name")
                or work.get("title") or "")
    original_name = str(record.get("original_name") or record.get("title") or title)
    surl = str(record.get("source_url") or "").strip()
    if not surl:
        surl = (f"https://www.bilibili.com/video/{epinfo.get('bvid')}"
                if epinfo.get("bvid") else
                f"https://www.bilibili.com/bangumi/play/ep{epinfo.get('ep_id')}")
    tk = {
        "bili": True, "bili_job": job_id, "bili_ep": dict(epinfo),
        "bili_hash": str(record.get("bili_hash") or job_id),
        "title": title, "original_name": original_name,
        "work": str(wid),
        "rel": str(work.get("path") or record.get("rel") or ""),
        "library": str(work.get("library") or record.get("library") or "动漫"),
        "season": season, "ep": episode, "layout": VL.layout_work(work),
        "source_url": surl, "bili_remaster": bool(record.get("bili_remaster")),
        "bili_kind": kind, "bili_dest": dest,
        "trial": False, "added": int(time.time()),
    }
    if kind == "115":
        tk.update({"bili_cid": cid, "bili_mount_id": mount_id,
                   "bili_dir_parts": list(parts), "bili_filename": filename})
    else:
        tk.update({"bili_dest_rel": dest_rel, "bili_uid": uid,
                   "bili_filename": filename or os.path.basename(dest_rel or dest)})
    return tk


def _plan_bili_direct_task(cfg, work, wid, season, episode, direct_item, trial=False):
    """Plan a B站直下 task from the current storage target and a direct source item."""
    E = _engine()
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    _brole, btarget, bkind = E._bili_storage_target(cfg)
    if not btarget:
        msg = ("B站源试看需要配置本地或 115 视频存储目录（也可加入追番等待整季下载）"
               if trial else
               "B站直下需要配置本地或 115 视频存储目录（也可加入追番等待整季下载）")
        return None, {"ok": False, "error": msg}
    job_id = f"bili-{wid}-{season}-{episode}"
    item_title = str(direct_item.get("title") or direct_item.get("release_title") or title)
    extra = {"bili_kind": bkind}
    if bkind == "local":
        try:
            bdest, brel = E._bili_dest_path(btarget, work, season, episode, item_title)
        except Exception as exc:
            return None, {"ok": False, "error": f"B站直下目标路径无效：{str(exc)[:120]}"}
        if os.path.isfile(bdest) and os.path.getsize(bdest) > 0:
            return None, {"ok": True, "already": True, "message": "本地目标已有视频"}
        extra.update({"bili_dest": bdest, "bili_dest_rel": brel, "bili_uid": btarget["uid"],
                      "bili_filename": os.path.basename(brel)})
    else:
        parts, fname = E._bili_115_plan(work, season, episode, item_title)
        bdest = E._bili_temp_path(job_id)
        extra.update({"bili_dest": bdest, "bili_cid": str(btarget.get("cid") or ""),
                      "bili_mount_id": btarget.get("mount_id") or "",
                      "bili_dir_parts": parts, "bili_filename": fname})
    bili_ep = direct_item.get("bili_ep") or {}
    surl = (f"https://www.bilibili.com/video/{bili_ep.get('bvid')}"
            if bili_ep.get("bvid") else
            f"https://www.bilibili.com/bangumi/play/ep{bili_ep.get('ep_id')}")
    tk = {"bili": True, "bili_job": job_id, "bili_ep": bili_ep, "bili_hash": job_id,
          "title": item_title, "original_name": item_title,
          "work": wid, "rel": rel, "library": lib, "season": season, "ep": episode,
          "layout": VL.layout_work(work), "source_url": surl,
          "bili_remaster": bool(direct_item.get("remaster")),
          "trial": bool(trial), "added": int(time.time())}
    tk.update(extra)
    return tk, None


def _queue_bili_direct_task(cfg, tk, log=None):
    cookies = ((cfg.get("sources") or {}).get("bilibili") or {}).get("cookies") or ""
    if not cookies:
        return {"ok": False, "error": "B站直下需要登录哔哩哔哩（缺少登录 cookie）"}
    job_id = tk.get("bili_job") or ""
    cur_cfg = C.load()
    existing_task = next((t for t in (cur_cfg.get("tasks") or [])
                          if isinstance(t, dict) and t.get("bili_job") == job_id
                          and str(t.get("status") or "queued") not in ("failed", "cancelled", "done")),
                         None)
    if existing_task:
        return {"ok": True, "duplicate": True, "task": existing_task, "direct": True}
    try:
        _engine()._bili_start_job(cfg, tk, cookies, log=log)
    except Exception as exc:
        return {"ok": False, "error": f"B站直下启动失败：{str(exc)[:120]}"}
    TS.init_record(tk, "queued", now=tk.get("added"))

    def _put(cur):
        tasks = [t for t in (cur.get("tasks") or [])
                 if not (isinstance(t, dict) and t.get("bili_job") == job_id
                         and str(t.get("status") or "queued") in ("failed", "cancelled", "done"))]
        if not any(isinstance(t, dict) and t.get("bili_job") == job_id for t in tasks):
            tasks.append(tk)
        cur["tasks"] = tasks

    C.update(_put)
    import video_events
    video_events.wake()
    return {"ok": True, "task": tk, "work": tk.get("work"), "rel": tk.get("rel"),
            "library": tk.get("library"), "direct": True}


def _find_bili_direct_item(cfg, work, wid, season, episode, record=None, log=None):
    """Find a B站 direct item when a failed history record lacks original params."""
    E = _engine()
    if isinstance(record, dict):
        epinfo = record.get("bili_ep")
        if isinstance(epinfo, dict) and (epinfo.get("bvid") or epinfo.get("ep_id")
                                        or epinfo.get("cid")):
            title = str(record.get("title") or record.get("original_name")
                        or work.get("title") or "")
            return {"source": "bilibili", "direct": True, "bili_ep": epinfo,
                    "title": title, "release_title": title,
                    "remaster": bool(record.get("bili_remaster")), "score": 0,
                    "ep": episode, "season": season}
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    rel = work.get("path") or ""
    side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel, work=work)
    bili_cfg = ((cfg.get("sources") or {}).get("bilibili") or {})
    cookies = bili_cfg.get("cookies") or ""
    if BUS.expand_and_persist(work, cookies, side_all, meta_dir, rel):
        side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel, work=work)
    items = E._items_from_sidecars(side_all, season_filter=season)
    items = E._normalize_season_items(items, work, season)
    pool = [it for it in items if it.get("direct") and it.get("bili_ep")
            and E._item_episode(it) == episode]
    if not pool:
        try:
            found, _errors = vbili.collect_for_work(work, cookies=cookies, log=log)
        except Exception:
            found = {}
        for key in ((season, episode),
                    (library.resolve_season_number(work, season), episode)):
            for it in (found or {}).get(key) or []:
                if isinstance(it, dict) and it.get("bili_ep") and it.get("direct"):
                    pool.append(it)
    if not pool:
        return None
    return max(pool, key=lambda it: E._item_score(it))


def _history_original_url(record):
    for key in ("source_url", "url", "magnet", "torrent", "torrent_url", "link"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    ih = str(record.get("hash") or record.get("infohash") or "").strip()
    if ih:
        return _engine()._magnet(ih, str(record.get("source_title") or record.get("title") or ""))
    return ""


def _retry_generic_download(cfg, work, wid, season, episode, record, log=None):
    E = _engine()
    url = _history_original_url(record)
    if not url:
        return None
    work_title = str(work.get("title") or "").strip()
    record_title = str(record.get("title") or "").strip()
    title = work_title or record_title
    source_title = str(record.get("source_title") or record.get("release_title")
                       or record_title or title).strip()
    lib = str(work.get("library") or record.get("library") or "动漫")
    args = {
        "title": title,
        "source_title": source_title or title,
        "url": url,
        "library": lib,
        "year": str(work.get("year") or record.get("year") or ""),
        "tmdb": str(work.get("tmdb") or record.get("tmdb") or ""),
        "season": season, "episode": episode,
        "work_id": str(wid),
        "rel": str(work.get("path") or record.get("rel") or ""),
        "trial": False,
    }
    for key in ("batch", "episode_range", "batch_episodes"):
        if record.get(key) not in (None, "", False):
            args[key] = record.get(key)
    result = E.add_video_download(cfg, args, log=log)
    if not result.get("ok"):
        return result
    if result.get("duplicate") and not result.get("task"):
        return {"ok": True, "already": True,
                "message": result.get("message") or "目标目录已有视频",
                "strm": result.get("strm") or "", "linked": result.get("linked")}
    if result.get("duplicate"):
        return result
    try:
        tk = result.get("task") or {}
        key = (str(tk.get("work") or ""), str(tk.get("season") or ""),
               str(tk.get("ep") or ""), str(tk.get("hash") or tk.get("cloud_hash") or ""))

        def _put(cur):
            cur_tasks = list(cur.get("tasks") or [])
            if tk and not any(
                    (str(t.get("work") or ""), str(t.get("season") or ""),
                     str(t.get("ep") or ""), str(t.get("hash") or t.get("cloud_hash") or "")) == key
                    for t in cur_tasks if isinstance(t, dict)):
                cur_tasks.append(tk)
            cur["tasks"] = cur_tasks

        C.update(_put)
        import video_events
        video_events.wake()
        log(f"失败任务已按原链接重新排队：{title} S{season:02d}E{episode:02d}")
    except Exception:
        pass
    return result


def retry_failed_download(cfg, wid, season=1, episode=1, log=None, _refresh=True,
                          work_index=None):
    """Retry a failed download-history entry with its original download parameters."""
    log = _resolve_log(log)
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的集号"}
    if season < 0 or episode < 1:
        return {"ok": False, "error": "无效的集号"}
    work = library.catalog_entry(wid) or library.get(meta_dir, wid)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    if not work.get("path"):
        return {"ok": False, "error": "作品缺少元数据路径"}
    record = _history_retry_record(cfg, wid, season, episode, work_index=work_index)
    bili_hint = _record_bili_hint(record)
    if bili_hint is True:
        tk = _bili_task_from_history(record, work, wid, season, episode)
        if tk is not None:
            out = _queue_bili_direct_task(cfg, tk, log=log)
            if out.get("ok"):
                log(f"B站直下失败记录已按原参数重新入队：{work.get('title') or ''} "
                    f"S{season:02d}E{episode:02d}")
            return out
        direct_item = _find_bili_direct_item(cfg, work, wid, season, episode, record, log=log)
        if not direct_item:
            return {"ok": False, "error": "未找到这一集的B站片源"}
        tk, err = _plan_bili_direct_task(cfg, work, wid, season, episode,
                                         direct_item, trial=False)
        if err:
            return err
        out = _queue_bili_direct_task(cfg, tk, log=log)
        if out.get("ok"):
            log(f"B站直下失败记录已按来源补齐后重新入队：{work.get('title') or ''} "
                f"S{season:02d}E{episode:02d}")
        return out
    if record is not None:
        out = _retry_generic_download(cfg, work, wid, season, episode, record, log=log)
        if out is not None:
            return out
    # 旧记录缺少原始参数：B站专用追番仍补齐 B站直下，其余走来源查找。
    if bili_hint is None and _work_bili_only_follow(cfg, wid):
        direct_item = _find_bili_direct_item(cfg, work, wid, season, episode, record, log=log)
        if direct_item:
            tk, err = _plan_bili_direct_task(cfg, work, wid, season, episode,
                                             direct_item, trial=False)
            if err:
                return err
            return _queue_bili_direct_task(cfg, tk, log=log)
    return enqueue_trial_episode(cfg, wid, season, episode, log=log,
                                 trial=False, _refresh=_refresh)


def enqueue_trial_episode(cfg, wid, season=1, episode=1, log=None, trial=True, _refresh=True):
    """Queue one episode for a single-episode playback trial without following the series."""
    E = _engine()
    log = _resolve_log(log)
    import follow_ops
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的集号"}
    if season < 0 or episode < 1:
        return {"ok": False, "error": "无效的集号"}
    work = library.catalog_entry(wid) or library.get(meta_dir, wid)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    vm = video_manager.VideoManager(cfg, log=log)
    try:
        vm.cleanup_invalid_entries(work, season, episode)
    except Exception:
        pass
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "作品缺少元数据路径"}
    if _refresh and "unittest" not in sys.modules:
        _refresh_sources_detached(cfg, wid, work, season, episode, log=log, fallback=True)
    user_abs = os.path.join(meta_dir, rel)
    if not os.path.isdir(user_abs):
        r = follow_ops.ensure_meta_reference(meta_dir, wid, title=title)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "元数据引用失败"}
        try:
            c = C.load()
            c.setdefault("meta_dir", meta_dir)
        except Exception:
            pass
    side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel, work=work)
    bili_cfg = ((cfg.get("sources") or {}).get("bilibili") or {})
    if BUS.expand_and_persist(work, bili_cfg.get("cookies") or "", side_all, meta_dir, rel):
        side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel, work=work)
    items = E._items_from_sidecars(side_all, season_filter=season)
    # Point-and-play requires an offlineable release. B站 direct jobs are for
    # follow automation only because they must download and upload the whole file.
    items = [it for it in items if not (it.get("direct") or
             str(it.get("source") or "").lower() == "bilibili")]
    fchs = next((f.get("channels") for f in (cfg.get("follow") or []) if str(f.get("id")) == str(wid)), None) or []
    # 播放路径只消费既有 sidecar；在线刷新由独立后台任务完成。
    items = E._normalize_season_items(items, work, season)
    expected = E._season_expected_eps(work, season)
    chosen_group, _ginfo = select_source(items, expected_eps=expected)
    pool = [it for it in items if E._item_episode(it) == episode
            and (not chosen_group or E._item_group(it) == chosen_group)]
    if not pool:
        pool = [it for it in items if E._item_episode(it) == episode]
    best = None
    for it in pool:
        ih = E._resolve_infohash(it)
        if not ih:
            continue
        sc = E._item_score(it)
        if best is None or sc > best[0]:
            best = (sc, ih, str(it.get("release_title") or it.get("title") or title))
    batch_item = None
    if best:
        url = E._magnet(best[1], best[2] or title)
    else:
        batch_item = E.pick_batch_item(items, episode=episode, work=work, season=season,
                                       preferred_group=chosen_group)
        if batch_item:
            ih = E._resolve_infohash(batch_item)
            if not ih:
                batch_item = None
            else:
                url = E._magnet(ih, str(batch_item.get("title") or title))
        if not batch_item:
            url = ""
    direct_item = None
    if not url:
        direct_pool = [it for it in pool if it.get("direct") and it.get("bili_ep")]
        if not direct_pool:
            direct_pool = [it for it in items
                           if it.get("direct") and it.get("bili_ep")
                           and E._item_episode(it) == episode]
        if direct_pool:
            direct_item = max(direct_pool, key=lambda it: E._item_score(it))
    if not url and not direct_item and _refresh:
        state = source_refresh_state(wid, season, episode)
        if state.get("status") == "running":
            return {"ok": True, "refreshing": True, "message": "已触发来源刷新，正在刷新"}
    if best:
        selected_source_title = str(best[2] or title)
    elif batch_item:
        selected_source_title = str(
            batch_item.get("release_title") or batch_item.get("title") or title)
    elif direct_item:
        selected_source_title = direct_item
    else:
        selected_source_title = ""
    if selected_source_title:
        try:
            if vm.find_real_url(work, season, episode,
                                movie=(work.get("library") == "电影")):
                if vm.has_video(work, season, episode):
                    return {"ok": True, "already": True}
                # Repair a real .strm only when the target has no valid episode video.
                if not vm.real_video_present(work, season, episode):
                    vm.downgrade_invalid_real_strm(wid, work, season, episode)
        except Exception:
            pass
    if direct_item:
        tk, err = _plan_bili_direct_task(cfg, work, wid, season, episode,
                                         direct_item, trial=trial)
        if err:
            return err
        out = _queue_bili_direct_task(cfg, tk, log=log)
        if out.get("ok"):
            log(f"B站源单集{'试看' if trial else '下载'}已排队：{title} S{season:02d}E{episode:02d}")
        return out
    if not url:
        return {"ok": False, "error": "未找到这一集的片源"}
    args = {"title": title, "source_title": selected_source_title,
            "url": url, "library": lib, "year": str(work.get("year") or ""),
            "tmdb": str(work.get("tmdb") or ""), "season": season, "episode": episode,
            "work_id": str(wid), "rel": rel, "trial": bool(trial)}
    if batch_item:
        args.update({"batch": True,
                     "episode_range": batch_item.get("episode_range"),
                     "batch_episodes": E.batch_episodes_for(batch_item, work, season)})
    result = E.add_video_download(cfg, args, log=log)
    if not result.get("ok"):
        return result
    if result.get("duplicate") and not result.get("task"):
        # 预检发现目标目录已有真实视频：不重复下单，按已存在处理。
        return {"ok": True, "already": True,
                "message": result.get("message") or "目标目录已有视频",
                "strm": result.get("strm") or "", "linked": result.get("linked")}
    if result.get("duplicate"):
        # 同一合集/链接已有活动任务：不要每集重复排队。
        return result
    try:
        cur = C.load()
        cur_tasks = list(cur.get("tasks") or [])
        tk = result.get("task") or {}
        key = (str(tk.get("work") or ""), str(tk.get("season") or ""), str(tk.get("ep") or ""),
               str(tk.get("hash") or tk.get("cloud_hash") or ""))
        if tk and not any((str(t.get("work") or ""), str(t.get("season") or ""), str(t.get("ep") or ""),
                           str(t.get("hash") or t.get("cloud_hash") or "")) == key for t in cur_tasks):
            cur_tasks.append(tk)
        C.patch({"tasks": cur_tasks})
        import video_events
        video_events.wake()
        log(f"试看任务已保存，当前任务数 {len(cur_tasks)}")
    except Exception:
        pass
    log(f"单集{'试看' if trial else '下载'}已排队：{title} S{season:02d}E{episode:02d}")
    return result


def enqueue_trial_season(cfg, wid, season=1, episodes=None, log=None):
    """Queue a season from current sidecars and defer missing episodes to one refresh."""
    log = _resolve_log(log)
    try:
        season = int(season)
        eps = sorted({int(ep) for ep in (episodes or []) if int(ep) > 0})
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的季号或集号"}
    if season < 0:
        return {"ok": False, "error": "无效的季号或集号"}
    work = library.catalog_entry(wid) or library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    if not eps:
        eps = _engine()._season_episode_numbers(work, season) or [1]
    queued = exist = 0
    pending = []
    errors = []
    for ep in eps:
        result = enqueue_trial_episode(cfg, wid, season, ep, log=log,
                                       trial=False, _refresh=False)
        if result.get("ok"):
            if result.get("already"):
                exist += 1
            else:
                queued += 1
        elif str(result.get("error") or "") == "未找到这一集的片源":
            pending.append(ep)
        else:
            errors.append(f"E{ep}:{result.get('error') or '失败'}")
    if pending:
        started = _refresh_sources_detached(
            cfg, wid, work, season, pending[0], log=log, fallback=True, episodes=pending)
        if started:
            pending_count = 0
            for ep in pending:
                refresh = source_refresh_state(wid, season, ep)
                if refresh.get("status") == "queued":
                    queued += 1
                elif refresh.get("status") == "failed":
                    errors.append(f"E{ep}:{refresh.get('error') or '来源刷新失败'}")
                else:
                    pending_count += 1
        else:
            pending_count = 0
            errors.extend(f"E{ep}:来源刷新暂不可用，请稍后重试" for ep in pending)
    else:
        pending_count = 0
    return {"ok": bool(queued or exist or pending_count), "queued": queued,
            "pending": pending_count, "exist": exist, "total": len(eps),
            "errors": errors[:5],
            "error": "" if (queued or exist or pending_count) else
                     ("；".join(errors[:3]) or "未能加入任何集")}


# ---------------- 完成后的收尾（由引擎委托调用） ----------------
def process_submit_pending_tasks(cfg, tasks, result, record, log=None):
    """Retry video-target submissions deferred by a self-healing error."""
    E = _engine()
    log = _resolve_log(log)
    pending = []
    for task in tasks:
        if _retry_waiting(task):
            pending.append(task)
            continue
        task.pop("retry_after", None)
        url = str(task.get("source_url") or task.get("url") or "").strip()
        if not url:
            ih = str(task.get("hash") or "").strip()
            url = "magnet:?xt=urn:btih:" + ih if ih else ""
        if not url:
            _clear_transient_fields(task, clear_progress=True)
            result["failed"] += 1
            record(dict(task, status="failed", error="缺少下载提交链接"))
            continue
        try:
            local = E._submit_video_target(cfg, url, log=log)
        except Exception as exc:                       # noqa: BLE001
            provider, account = _video_target_account(cfg, exc)
            transient, deferred = _defer_transient(
                task, exc, provider=provider, account=account, log=log)
            if transient:
                if deferred:
                    pending.append(task)
                    continue
                _clear_transient_fields(task, clear_progress=True)
                result["failed"] += 1
                record(dict(task, status="failed",
                            error=TS.transient_failure_error(task, exc)))
                continue
            _clear_transient_fields(task, clear_progress=True)
            result["failed"] += 1
            record(dict(task, status="failed", error=str(exc)[:160]))
            continue
        task.pop("submit_pending", None)
        _clear_transient_fields(task, clear_progress=True)
        task["retries"] = 0
        task.update(local)
        pending.append(task)
    return pending


def process_cloud_tasks(cfg, cloud_tasks, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    cloud_pending = []
    local_requeued = []
    for task in cloud_tasks:
        try:
            if _retry_waiting(task):
                cloud_pending.append(task)
                continue
            task.pop("retry_after", None)
            work = library.get(meta_dir, task.get("work"))
            if not work and task.get("rel"):
                root = os.path.join(meta_dir, task["rel"])
                work = library._scan_work(root, task["rel"], episode_detail=True,
                                          meta_dir=meta_dir)
                if work:
                    work["library"] = task.get("library", "")
            # Cloud task status is not authoritative once this episode already
            # has a valid video in either configured destination. In
            # particular, providers can later report an old batch task as
            # failed even though its files were imported and the STRM is live.
            if work and video_manager.VideoManager(cfg).has_video(
                    work, task.get("season"), task.get("ep")):
                task.pop("error", None)
                task.pop("_staged_items", None)
                result["done"] += 1
                existing = next((h for h in reversed(cfg.get("history") or [])
                                 if isinstance(h, dict)
                                 and download_history.record_key(h) ==
                                 download_history.record_key(task)
                                 and h.get("status") == "done"), {})
                record(dict(task, status="done", preexisting=True,
                            **{key: existing[key] for key in
                               ("strm", "name", "size_bytes", "download_type")
                               if existing.get(key) not in (None, "")}))
                continue
            items = video_store.completed(cfg, task)
            task.pop("error", None)
            if items and work:
                provider = (task["cloud_destination"].get("type") or
                            video_store.mount_type(cfg, task["cloud_destination"]["mount_id"]) or "115")
                if provider == "115" and not video_store.ensure_115_ready(
                        task, video_store.cookies(cfg, task["cloud_destination"]["mount_id"]),
                        [str(x.get("pc") or x["fid"]) for x in items]):
                    cloud_pending.append(task)
                    continue
                if provider == "quark" and not video_store.ensure_quark_ready(
                        task, cfg, task["cloud_destination"]["mount_id"],
                        [str(x["fid"]) for x in items]):
                    cloud_pending.append(task)
                    continue
                task["_staged_items"] = items
                task["progress_text"] = "正在整理视频目录和文件名"
                items = video_manager.VideoManager(cfg, log=log).normalize_cloud(
                    task, work, items, provider)
                dest = task["cloud_destination"]
                mid = dest["mount_id"]
                provider = dest.get("type") or video_store.mount_type(cfg, mid) or "115"
                size_bytes = 0
                last_name = ""
                last_original_name = ""
                for item in items:
                    fid = mid + "~" + str(item.get("pc") or item["fid"])
                    fname = item.get("n") or item.get("name") or ""
                    if fname:
                        last_name = fname
                    if item.get("source_name") or item.get("original_name"):
                        last_original_name = str(item.get("source_name") or item.get("original_name"))
                    try:
                        size_bytes += int(item.get("s") or item.get("size") or 0)
                    except (TypeError, ValueError):
                        pass
                    dst = E._write_strm(cfg, work, task["title"], fid, fname, provider,
                                        item["season"], item["ep"])
                    if not dst:
                        raise ValueError("无法生成播放地址")
                task.pop("_staged_items", None)
                _clear_transient_fields(task, clear_progress=True)
                try:
                    video_store.cleanup_cloud_temp(cfg, task, force=True)
                except Exception:
                    pass
                result["done"] += 1
                record(dict(task, status="done", strm=dst, size_bytes=size_bytes,
                            name=last_original_name or last_name,
                            download_type=("quark" if provider == "quark" else "115")))
                try:
                    notify_done(work, task,
                                body=f"来源：{str(task.get('title') or '')[:100]}",
                                extra={"work": work.get("id"), "season": task.get("season"),
                                       "ep": task.get("ep")})
                except Exception:
                    pass
                continue
        except video_store.CloudTaskFailed as exc:
            err = str(exc)
            provider, account = _task_cloud_account(cfg, task)
            transient, deferred = _defer_transient(
                task, err, provider=provider, account=account, log=log)
            if transient:
                if deferred:
                    cloud_pending.append(task)
                    continue
                err = TS.transient_failure_error(task, err)
            if not task.get("using_fallback"):
                task["primary_error"] = err[:240]
            _cleanup_task_temp(cfg, task, force=True)
            kind = E._submit_video_fallback(cfg, task, log=log,
                                            primary_error=task.get("primary_error") or err)
            if kind == "cloud":
                cloud_pending.append(task)
                continue
            if kind == "local":
                local_requeued.append(task)
                continue
            _clear_transient_fields(task, clear_progress=True)
            result["failed"] += 1
            record(dict(task, status="failed", error=_failure_error(task, err)))
            continue
        except Exception as exc:
            provider, account = _task_cloud_account(cfg, task)
            transient, deferred = _defer_transient(
                task, exc, provider=provider, account=account, log=log)
            if transient:
                if deferred:
                    cloud_pending.append(task)
                    continue
                task.pop("_staged_items", None)
                _clear_transient_fields(task, clear_progress=True)
                result["failed"] += 1
                record(dict(task, status="failed",
                            error=TS.transient_failure_error(task, exc)))
                continue
            if task.get("_staged_items"):
                if _normalization_failed(task, exc, result, record):
                    task.pop("_staged_items", None)
                    continue
        cloud_pending.append(task)
    return cloud_pending, local_requeued


def process_direct_tasks(cfg, direct_tasks, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    direct_pending = []
    for tk in direct_tasks:
        jid = tk.get("bili_job") or ""
        dest = tk.get("bili_dest") or ""
        kind = tk.get("bili_kind") or "local"
        retry_due = False
        if tk.get("retry_after") not in (None, "", 0):
            try:
                due = float(tk.get("retry_after") or 0)
            except (TypeError, ValueError):
                due = 0.0
            if due > time.time():
                direct_pending.append(tk)
                continue
            tk.pop("retry_after", None)
            retry_due = True
        st = vbili.job_state(jid)
        if retry_due and st.get("state") in ("failed", "not_found"):
            bb2 = ((cfg.get("sources") or {}).get("bilibili") or {})
            if tk.get("bili_ep") and bb2.get("cookies") and dest:
                _cleanup_bili_task_temp(tk)
                try:
                    E._bili_start_job(cfg, tk, bb2["cookies"], log=log)
                except Exception as exc:               # noqa: BLE001
                    transient, deferred = _defer_transient(
                        tk, exc, *_direct_task_account(cfg, tk), log=log)
                    if transient:
                        if deferred:
                            direct_pending.append(tk)
                            continue
                        _cleanup_bili_task_temp(tk)
                        _clear_transient_fields(tk, clear_progress=True)
                        result["failed"] += 1
                        record(dict(tk, status="failed",
                                    error=TS.transient_failure_error(tk, exc)))
                        continue
                    tk["error"] = str(exc)[:160]
                else:
                    tk.pop("bili_error", None)
                    tk.pop("error", None)
                    tk["progress_text"] = "已重新开始下载（第 %d 次重试）" % max(
                        1, int(tk.get("retries") or 0))
                    direct_pending.append(tk)
                    continue
            else:
                tk["error"] = "B站直下无法自动重试：缺少 B站登录或任务信息"
        if st.get("state") == "running":
            tk["progress"] = int(st.get("progress") or 0)
            tk["progress_text"] = "B站直下 %d%%" % tk["progress"]
            direct_pending.append(tk)
            continue
        if st.get("state") == "not_found":
            bb2 = ((cfg.get("sources") or {}).get("bilibili") or {})
            _cleanup_bili_task_temp(tk)
            if tk.get("bili_ep") and bb2.get("cookies") and dest:
                try:
                    E._bili_start_job(cfg, tk, bb2["cookies"], log=log)
                except Exception:
                    pass
                direct_pending.append(tk)
                continue
            tk["bili_error"] = "B站直下任务丢失"
        if st.get("state") == "done":
            _cleanup_bili_task_temp(tk)
            try:
                work = library.get(meta_dir, tk.get("work"))
                if not work and tk.get("rel"):
                    work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"],
                                              episode_detail=True, meta_dir=meta_dir)
                    if work:
                        work["library"] = tk.get("library") or ""
                if not work:
                    raise ValueError("找不到作品")
                if kind == "115":
                    fid = str(st.get("fid") or tk.get("bili_fid") or "")
                    if not fid:
                        raise ValueError("B站上传后未返回文件 id")
                    variant = str(st.get("variant") or tk.get("bili_variant") or "")
                    if variant:
                        tk["bili_variant"] = variant
                        tk["bili_filename"] = E._bili_final_filename(
                            work, tk.get("season"), tk.get("ep"), variant)
                    fname = tk.get("bili_filename") or os.path.basename(dest)
                    try:
                        vm = video_manager.VideoManager(cfg, log=log)
                        target = {"mount_id": tk["bili_mount_id"], "cid": tk["bili_cid"]}
                        adapter = vm.cloud_adapter(target, "115")
                        item = vm.normalize(adapter, target["cid"], tk, work,
                                            [{"fid": fid, "n": fname}])[0]
                        if not video_store.ensure_115_ready(tk, adapter.cookie, [fid]):
                            direct_pending.append(tk)
                            continue
                        fname = item["n"]
                        bili_orig = str(item.get("source_name") or item.get("name") or fname)
                    except Exception as exc:
                        transient, deferred = _defer_transient(
                            tk, exc, *_direct_task_account(cfg, tk), log=log)
                        if transient:
                            if deferred:
                                direct_pending.append(tk)
                                continue
                            tk.pop("error", None)
                            _clear_transient_fields(tk, clear_progress=True)
                            result["failed"] += 1
                            record(dict(tk, status="failed",
                                        error=TS.transient_failure_error(tk, exc)))
                            continue
                        if not _normalization_failed(tk, exc, result, record):
                            direct_pending.append(tk)
                        continue
                    dst = E._write_strm(cfg, work, tk.get("title", ""),
                                        target["mount_id"] + "~" + fid, fname, "115",
                                        tk.get("season"), tk.get("ep"))
                else:
                    import secrets
                    if not dest or not os.path.isfile(dest) or not os.path.getsize(dest):
                        raise ValueError("B站视频尚未保存完成")
                    actual = lazy_drive.resolve(tk["bili_uid"], tk["bili_dest_rel"], False)
                    if not os.path.samefile(dest, actual):
                        raise ValueError("B站视频不在标准目录")
                    key = secrets.token_hex(24)
                    lazy_drive.save_private(key, [tk["bili_uid"], tk["bili_dest_rel"]])
                    fname = os.path.basename(tk["bili_dest_rel"])
                    bili_orig = str(tk.get("original_name") or tk.get("title") or fname)
                    dst = E._write_strm(cfg, work, tk.get("title", ""), key, fname, "local",
                                        tk.get("season"), tk.get("ep"))
                if not dst:
                    raise ValueError("无法生成播放地址")
                _clear_transient_fields(tk, clear_progress=True)
                result["done"] += 1
                sz = 0
                try:
                    sz = int(st.get("size") or tk.get("size") or 0)
                    if not sz and kind == "local" and os.path.isfile(dest):
                        sz = os.path.getsize(dest)
                except Exception:
                    sz = 0
                record(dict(tk, status="done", strm=dst, size_bytes=sz,
                            name=bili_orig or fname,
                            download_type=("bili_115" if kind == "115" else "bili_local")))
                try:
                    notify_done(work, tk,
                                body=f"来源：{str(tk.get('title') or '')[:100]}",
                                extra={"work": work.get("id"), "season": tk.get("season"),
                                       "ep": tk.get("ep")})
                except Exception:
                    pass
            except Exception as exc:
                transient, deferred = _defer_transient(
                    tk, exc, *_direct_task_account(cfg, tk), log=log)
                if transient:
                    if deferred:
                        direct_pending.append(tk)
                        continue
                    tk.pop("error", None)
                    _clear_transient_fields(tk, clear_progress=True)
                    result["failed"] += 1
                    record(dict(tk, status="failed",
                                error=TS.transient_failure_error(tk, exc)))
                    continue
                if not _normalization_failed(tk, exc, result, record):
                    direct_pending.append(tk)
            continue
        error_text = str(st.get("error") or tk.get("bili_error") or "")
        if tk.get("error"):
            error_text = str(tk.get("error"))
        provider_account = _direct_task_account(cfg, tk)
        transient, deferred = _defer_transient(
            tk, error_text, *provider_account, log=log)
        if transient:
            if deferred:
                _cleanup_bili_task_temp(tk)
                direct_pending.append(tk)
                continue
            error_text = TS.transient_failure_error(tk, error_text)
        log(f"B站直下失败 {tk.get('title','')[:40]}: {error_text}")
        _cleanup_bili_task_temp(tk)
        _clear_transient_fields(tk, clear_progress=True)
        result["failed"] += 1
        record(dict(tk, status="failed", error=error_text))
    return direct_pending


def process_local_tasks(cfg, local_tasks, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    cloud_requeued = []
    for task in list(local_tasks):
        try:
            if _retry_waiting(task):
                continue
            task.pop("retry_after", None)
            # 上一轮失败残留的标记不能影响本轮异常分类（否则后续下载器错误永远不会触发备用目录）。
            task.pop("_normalizing", None)
            if task.get("resubmit_pending"):
                url = str(task.get("source_url") or task.get("url") or "").strip()
                dest = task.get("destination")
                if not url or not isinstance(dest, dict):
                    _clear_transient_fields(task, clear_progress=True)
                    result["failed"] += 1
                    record(dict(task, status="failed",
                                error="下载器下载失败且缺少原下载链接，无法自动重试"))
                    local_tasks.remove(task)
                    continue
                try:
                    local = lazy_drive.submit(dest, url)
                except Exception as exc:               # noqa: BLE001
                    transient, deferred = _defer_transient(task, exc, log=log)
                    if transient:
                        if deferred:
                            continue
                        err = TS.transient_failure_error(task, exc)
                        _clear_transient_fields(task, clear_progress=True)
                        result["failed"] += 1
                        record(dict(task, status="failed", error=err))
                        local_tasks.remove(task)
                        continue
                    _clear_transient_fields(task, clear_progress=True)
                    result["failed"] += 1
                    record(dict(task, status="failed", error=str(exc)[:160]))
                    local_tasks.remove(task)
                    continue
                task.pop("resubmit_pending", None)
                task.pop("error", None)
                task.pop("_transfers", None)
                task.pop("preexisting_sources", None)
                task.pop("retrieved", None)
                task["downloader_id"] = local.get("downloader_id") or task.get("downloader_id")
                if isinstance(local.get("destination"), dict):
                    task["destination"] = local["destination"]
                if local.get("submitted_ns") is not None:
                    task["submitted_ns"] = local["submitted_ns"]
                if local.get("preexisting_sources") is not None:
                    task["preexisting_sources"] = local["preexisting_sources"]
                task["status"] = "waiting"
                task["progress"] = 0
                task.pop("progress_text", None)
                _cleanup_task_temp(cfg, task, force=True)
            work = library.get(meta_dir, task.get("work"))
            if work:
                task["layout"] = VL.layout_work(work)
            videos = lazy_drive.completed(task, cfg)
            if task.get("status") != "error":
                task.pop("error", None)
            if task.get("status") == "error":
                err = str(task.get("error") or "")
                url = str(task.get("source_url") or task.get("url") or "").strip()
                can_resubmit = bool(url) and isinstance(task.get("destination"), dict)
                if cloud_gate.is_transient_error(err) and can_resubmit:
                    transient, deferred = _defer_transient(task, err, log=log)
                    if transient:
                        if deferred:
                            task["resubmit_pending"] = True
                            continue
                        _clear_transient_fields(task, clear_progress=True)
                        result["failed"] += 1
                        record(dict(task, status="failed",
                                    error=TS.transient_failure_error(task, err)))
                        local_tasks.remove(task)
                        continue
                if cloud_gate.is_transient_error(err) and not can_resubmit:
                    log("本地下载器瞬态失败但缺少原下载链接，无法自动重试")
                    task["error"] = err + "（缺少原下载链接，无法自动重试）"
                _cleanup_task_temp(cfg, task, force=True)
                kind = E._submit_video_fallback(cfg, task, log=log,
                                                primary_error=task.get("error") or "")
                if kind == "cloud":
                    local_tasks.remove(task)
                    cloud_requeued.append(task)
                    continue
                if kind == "local":
                    continue
                result["failed"] += 1
                record(dict(task, status="failed",
                            error=_failure_error(task, task.get("error") or "")))
                local_tasks.remove(task)
                continue
            if not videos:
                continue
            work = work or dict(task.get("layout") or {}, id=task.get("work"),
                                path=task["rel"], library=task["library"])
            task["_normalizing"] = True
            plan = VL.episode_plan(work, task, [fname for fname, _ in videos])
            last_local_name = ""
            last_original_name = ""
            originals = list(task.get("_original_names") or [])
            for idx, ((fname, key), (season, ep)) in enumerate(zip(videos, plan)):
                last_local_name = fname
                if idx < len(originals):
                    last_original_name = originals[idx]
                dst = E._write_strm(cfg, work, task["title"], key, fname, "local", season, ep)
                if not dst:
                    raise ValueError("无法生成播放地址")
            result["done"] += 1
            task.pop("retrieved", None)
            lazy_drive.finish_transfer(task)
            task.pop("_normalizing", None)
            task.pop("_original_names", None)
            _clear_transient_fields(task, clear_progress=True)
            record(dict(task, status="done", strm=dst,
                        size_bytes=_byte_count(task.get("size") or task.get("size_bytes")),
                        name=last_original_name or last_local_name, download_type="local"))
            local_tasks.remove(task)
            notify_done({}, task,
                        body=f"来源：{str(task.get('title') or '')[:100]} {task.get('warning', '')}".strip(),
                        extra={"work": task.get("work"), "ep": task.get("ep")})
        except Exception as exc:
            if task.get("_normalizing"):
                task.pop("_transfers", None)
                transient, deferred = _defer_transient(task, exc, log=log)
                if transient:
                    task.pop("_normalizing", None)
                    if deferred:
                        continue
                    _clear_transient_fields(task, clear_progress=True)
                    result["failed"] += 1
                    record(dict(task, status="failed",
                                error=TS.transient_failure_error(task, exc)))
                    local_tasks.remove(task)
                    continue
                if _normalization_failed(task, exc, result, record):
                    local_tasks.remove(task)
                continue
            task.pop("_transfers", None)
            transient, deferred = _defer_transient(task, exc, log=log)
            if transient:
                if deferred:
                    continue
                err = TS.transient_failure_error(task, exc)
                task["error"] = err
                log("懒猫下载器：" + err)
                _cleanup_task_temp(cfg, task, force=True)
                kind = E._submit_video_fallback(cfg, task, log=log,
                                                primary_error=err)
                if kind == "cloud":
                    local_tasks.remove(task)
                    cloud_requeued.append(task)
                elif kind != "local":
                    _clear_transient_fields(task, clear_progress=True)
                    result["failed"] += 1
                    record(dict(task, status="failed",
                                error=_failure_error(task, err)))
                    local_tasks.remove(task)
                continue
            task["error"] = str(exc)[:140]
            log("懒猫下载器：" + task["error"])
            _cleanup_task_temp(cfg, task, force=True)
            kind = E._submit_video_fallback(cfg, task, log=log,
                                            primary_error=task.get("error") or "")
            if kind == "cloud":
                local_tasks.remove(task)
                cloud_requeued.append(task)
            elif kind != "local":
                task["error"] = _failure_error(task, task.get("error") or "")
    return local_tasks, cloud_requeued


def process_legacy_tasks(cfg, tasks, cookies, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    provider = "115"
    account = cloud_gate.account_key("115", cookies or "") if cookies else ""
    otlist = E.offline_tasks(cookies)
    otasks = {t.get("info_hash"): t for t in otlist}
    dl_cid = E.offline_dir_cid(cookies)
    pending = []
    for tk in tasks:
        if _retry_waiting(tk):
            pending.append(tk)
            continue
        tk.pop("retry_after", None)
        if tk.get("offline_add_pending"):
            if tk.get("offline_failed_task"):
                try:
                    _client = E._client(cookies)
                    if tk.get("hash"):
                        __import__("v115").call(
                            cookies, _client, "clouddownload_task_del",
                            tk.get("hash"))
                    tk.pop("offline_failed_task", None)
                except Exception as exc:                   # noqa: BLE001
                    transient, deferred = _defer_transient(
                        tk, exc, provider=provider, account=account, log=log)
                    if transient:
                        if deferred:
                            pending.append(tk)
                            continue
                        _clear_transient_fields(tk, clear_progress=True)
                        result["failed"] += 1
                        record(dict(tk, status="failed",
                                    error=TS.transient_failure_error(tk, exc)))
                        continue
                    log("删除旧 115 离线任务失败：" + str(exc)[:120])
            try:
                url = str(tk.get("source_url") or tk.get("url") or "").strip()
                if url:
                    ok = E.offline_add_url(cookies, tk.get("title") or "",
                                           url, log=log)
                else:
                    ok = E.offline_add(cookies, tk.get("title") or "",
                                       tk.get("hash") or "", log=log)
            except Exception as exc:                   # noqa: BLE001
                transient, deferred = _defer_transient(
                    tk, exc, provider=provider, account=account, log=log)
                if transient:
                    if deferred:
                        pending.append(tk)
                        continue
                    _clear_transient_fields(tk, clear_progress=True)
                    result["failed"] += 1
                    record(dict(tk, status="failed",
                                error=TS.transient_failure_error(tk, exc)))
                    continue
                _clear_transient_fields(tk, clear_progress=True)
                result["failed"] += 1
                record(dict(tk, status="failed",
                            error="115 离线提交失败：" + str(exc)[:120]))
                continue
            if ok:
                tk.pop("offline_add_pending", None)
                tk.pop("offline_failed_task", None)
                tk.pop("error", None)
                tk.pop("bili_error", None)
                tk.pop("last_transient_error", None)
                tk["retries"] = 0
                tk["progress_text"] = "115 离线已提交，等待开始下载"
                pending.append(tk)
                continue
            last = str(tk.get("last_transient_error") or "").strip()
            if last and cloud_gate.is_transient_error(last):
                transient, deferred = _defer_transient(
                    tk, last, provider=provider, account=account, log=log)
                if deferred:
                    pending.append(tk)
                    continue
                _clear_transient_fields(tk, clear_progress=True)
                result["failed"] += 1
                record(dict(tk, status="failed",
                            error=TS.transient_failure_error(tk, last)))
                continue
            _clear_transient_fields(tk, clear_progress=True)
            result["failed"] += 1
            record(dict(tk, status="failed", error="115 离线提交失败"))
            continue
        ih = tk.get("hash")
        ot = otasks.get(ih) if ih else None
        if not ot and tk.get("match_name"):
            mn = str(tk.get("match_name"))
            ot = next((x for x in otlist if str(x.get("name") or "") == mn), None) \
                or next((x for x in otlist if mn and mn[:16] in str(x.get("name") or "")), None)
        completed = bool(ot and _offline_row_completed(ot))
        if ot:
            if completed:
                tk["progress"] = 100
            elif _offline_row_negative(ot):
                try:
                    prev = int(float(tk.get("progress") or 0))
                except (TypeError, ValueError):
                    prev = 0
                tk["progress"] = max(0, min(99, prev))
            else:
                try:
                    tk["progress"] = max(0, min(100, int(float(
                        ot.get("percentDone") or 0))))
                except (TypeError, ValueError):
                    tk["progress"] = 0
            tk["progress_text"] = "115 离线下载 %d%%" % tk["progress"]
            tk["cloud_status"] = str(ot.get("status"))
        if ot and completed:
            fid_info = tk.get("_legacy_staged") or E.locate_downloaded(cookies, ot, tk)
            if not fid_info:
                try:
                    _w = library.get(meta_dir, tk.get("work"))
                    _hit = (video_manager.VideoManager(cfg, log=log).check_existing_video(
                        _w, tk.get("season") or 1, tk.get("ep") or 1,
                        tk.get("source_title") or tk.get("title"))[1] if _w else None)
                    if _hit:
                        fid_info = {**_hit, "name": _hit.get("name") or "",
                                    "pc": _hit.get("pc") or _hit.get("fid") or ""}
                except Exception:
                    fid_info = None
            if fid_info:
                try:
                    ready = video_store.ensure_115_ready(tk, cookies, [fid_info.get("pc") or fid_info["fid"]])
                except video_store.CloudTaskFailed as exc:
                    transient, deferred = _defer_transient(
                        tk, exc, provider=provider, account=account, log=log)
                    if transient:
                        if deferred:
                            pending.append(tk)
                            continue
                        _clear_transient_fields(tk, clear_progress=True)
                        result["failed"] += 1
                        record(dict(tk, status="failed",
                                    error=TS.transient_failure_error(tk, exc)))
                        continue
                    _clear_transient_fields(tk, clear_progress=True)
                    result["failed"] += 1
                    record(dict(tk, status="failed", error=str(exc)))
                    continue
                if not ready:
                    pending.append(tk)
                    continue
                work = library.get(meta_dir, tk.get("work"))
                if not work and tk.get("rel"):
                    try:
                        work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"],
                                                  episode_detail=True, meta_dir=meta_dir)
                        if work:
                            work["library"] = tk.get("library") or ""
                    except Exception:
                        work = None
                if work:
                    try:
                        vm = video_manager.VideoManager(cfg, log=log)
                        tk["_legacy_staged"] = fid_info
                        adapter = vm.cloud_adapter({}, "115")
                        adapter.cookie = cookies
                        adapter.client = __import__("v115").client(cookies)
                        root = E.offline_dir_cid(cookies)
                        if not root:
                            raise ValueError("无法确认 115 视频存储目录")
                        item = vm.normalize(adapter, root, tk, work, [{
                            "fid": fid_info["fid"], "pc": fid_info.get("pc") or "",
                            "n": fid_info.get("name") or ""}])[0]
                        fid_info = dict(fid_info, name=item["n"])
                    except Exception as exc:
                        transient, deferred = _defer_transient(
                            tk, exc, provider=provider, account=account, log=log)
                        if transient:
                            if deferred:
                                pending.append(tk)
                                continue
                            _clear_transient_fields(tk, clear_progress=True)
                            result["failed"] += 1
                            record(dict(tk, status="failed",
                                        error=TS.transient_failure_error(tk, exc)))
                            continue
                        if not _normalization_failed(tk, exc, result, record):
                            pending.append(tk)
                        continue
                    dst = E._write_strm(cfg, work, tk.get("title", ""),
                                        fid_info.get("pc") or fid_info["fid"], fid_info.get("name", ""), "115",
                                        tk.get("season"), tk.get("ep"))
                    log(f"已收尾 {str(tk.get('title',''))[:50]} → {'strm ok' if dst else 'strm fail'}")
                    _legacy_orig = str(item.get("source_name") or item.get("name") or fid_info.get("name", ""))
                    result["done" if dst else "failed"] += 1
                    if dst:
                        try:
                            notify_done(
                                work, tk,
                                body=f"来源：{str(tk.get('title') or '')[:90]}",
                                extra={"work": work.get("id"), "season": tk.get("season"),
                                       "ep": tk.get("ep")})
                        except Exception:
                            pass
                    _clear_transient_fields(tk, clear_progress=True)
                    if dst and (cfg.get("assistant") or {}).get("post_verify"):
                        try:
                            ats = list(cfg.get("assistant_tasks") or [])
                            ats.insert(0, {"id": "at_" + str(int(time.time()*1000)), "type": "verify_download",
                                           "title": f"检查《{work.get('title') or ''}》第{tk.get('ep') or '?'}集下载结果",
                                           "body": "已收尾写入 strm，请核对来源质量/字幕/文件是否正常并汇报。",
                                           "status": "pending", "created": int(time.time()),
                                           "work_id": work.get("id"), "ep": tk.get("ep"),
                                           "strm": dst or ""})
                            cfg["assistant_tasks"] = ats[:100]
                        except Exception:
                            pass
                    record({"status": "done" if dst else "strm_fail",
                            "title": tk.get("title", ""), "ep": tk.get("ep"),
                            "work": tk.get("work"), "work_name": work.get("title", ""),
                            "name": _legacy_orig or fid_info.get("name", ""), "strm": dst or "",
                            "size_bytes": _byte_count(fid_info.get("size")),
                            "download_type": "115"})
                    continue
            tk["progress"] = 99
            tk["progress_text"] = "115 离线已完成，等待定位视频"
            now = time.time()
            tk.setdefault("_115_ready_since", now)
            if now - float(tk["_115_ready_since"]) >= 1800:
                result["failed"] += 1
                record(dict(tk, status="failed",
                            error="115 离线任务已完成，但 30 分钟内未在下载目录找到匹配视频（可能文件被移动/删除或文件名无法识别）"))
            else:
                pending.append(tk)
        elif ot and str(ot.get("status")) == "-1":
            log(f"离线任务失败 {tk.get('title','')[:40]}")
            _detail = str(ot.get("status_text") or "").strip()
            _err = "115 离线任务失败" + (("：" + _detail) if _detail else "")
            transient, deferred = _defer_transient(
                tk, _err, provider=provider, account=account, log=log)
            if transient:
                if deferred:
                    tk["offline_add_pending"] = True
                    tk["offline_failed_task"] = True
                    tk.pop("cloud_status", None)
                    pending.append(tk)
                    continue
                _clear_transient_fields(tk, clear_progress=True)
                result["failed"] += 1
                record(dict(tk, status="failed", cloud_status="-1",
                            error=TS.transient_failure_error(tk, _err)))
                continue
            _clear_transient_fields(tk, clear_progress=True)
            result["failed"] += 1
            record({"status": "failed", "title": tk.get("title", ""),
                    "ep": tk.get("ep"), "work": tk.get("work"),
                    "cloud_status": "-1", "error": _err})
        else:
            pending.append(tk)
    return pending
