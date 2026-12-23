"""下载管理者：下单预检、选源与去重，提交给引擎执行，并负责完成后的收尾处理。

引擎只保留下载执行原语与轮询；所有“是否该下 / 下到哪里 / 下完怎么入库”的决策
集中在这里，供 HTTP 路由、MCP、占位播放与引擎委托共同调用。
"""
import hashlib
import json
import os
import re
import time
import urllib.parse

import config as C
import download_sources as DS
import download_history
import library
import meta_layout as ML
import notify
import task_state as TS
import video_store
import videolayout as VL
import vbili
import lazy_drive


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
    removed = []
    import os as _os
    import v115 as _v115
    import videolayout as _VL
    for target in (cfg.get("video_target"), cfg.get("video_fallback_target")):
        if not isinstance(target, dict) or not target or not target.get("mount_id"):
            continue
        if (target.get("type") or video_store.mount_type(cfg, target["mount_id"])) != "115":
            continue
        cookie = video_store.cookies(cfg, target["mount_id"])
        cid = str(target.get("cid") or "")
        if not cookie or not cid:
            continue
        rel = _os.path.dirname(_VL.target_path({"video_dir": "/virtual"}, work, season or 1, episode or 1))
        parts = _os.path.relpath(rel, "/virtual").split(_os.sep)
        ok = True
        for part in parts:
            ch = next((x for x in _v115.list_dir(cookie, cid) if x.get("n") == part and not x.get("fid")), None)
            if not ch:
                ok = False; break
            cid = str(ch.get("cid") or "")
        if not ok or not cid:
            continue
        try:
            client = _v115.client(cookie)
        except Exception:
            continue
        for x in _v115.list_dir(cookie, cid):
            name = str(x.get("n") or "")
            if not name.lower().endswith(tuple(_VL.VIDEO_EXTS)):
                continue
            is_dir = not x.get("fid")
            zero = (not is_dir) and int(x.get("s") or x.get("size") or 0) == 0
            if is_dir:
                try:
                    zero = zero or not _v115.list_dir(cookie, str(x.get("cid") or ""))
                except Exception:
                    zero = False
            if not zero:
                continue
            fid = str(x.get("cid") if is_dir else x.get("fid"))
            try:
                r = client.fs_delete({"fid": fid})
                if isinstance(r, dict) and r.get("state"):
                    removed.append({"name": name, "id": fid, "kind": "dir" if is_dir else "zero"})
            except Exception:
                pass
    return removed


def check_existing_video(cfg, work, season, ep):
    """预检目标存储是否已有本集视频；返回 (exists, 可补写 .strm 的 115 文件信息)。"""
    if not video_store.has_video(cfg, work, season, ep):
        return False, None
    linked = None
    for _tgt in (cfg.get("video_target"), cfg.get("video_fallback_target")):
        if not isinstance(_tgt, dict) or not _tgt:
            continue
        try:
            hit = video_store.find_existing_video(cfg, _tgt, work, season, ep)
        except Exception:
            hit = None
        if hit:
            linked = hit
            break
    return True, linked


def _real_video_present(cfg, work, season, episode):
    """确认目标存储里确有真实视频；空目录、占位 .strm 不算已下载。"""
    for target in (cfg.get("video_target"), cfg.get("video_fallback_target")):
        if not isinstance(target, dict) or not target:
            continue
        try:
            if video_store.find_existing_video(cfg, target, work, season, episode):
                return True
        except Exception:
            pass
        try:
            if video_store.has_video(cfg, work, season, episode, target=target):
                return True
        except Exception:
            pass
    return False


def _downgrade_invalid_real_strm(cfg, wid, work, season, episode):
    """.strm 指向的真实地址在网盘不存在时回退为占位地址，让下载继续。"""
    try:
        import placeholder as _PH
        movie = (work.get("library") == "电影")
        _ph_url = _PH.make_url(cfg, wid, season, episode, movie=movie)
        if not _ph_url:
            return 0
        for _r in (cfg.get("meta_dir") or "", "/data/user-library", "/data/user-library-upper",
                   ML.META_ROOT, library.builtin_dir()):
            if not _r:
                continue
            _wd = os.path.join(str(_r), str(work.get("path") or ""))
            _dirs = ([_wd] if movie else [os.path.join(_wd, "Season %02d" % season)])
            for _d in _dirs:
                try:
                    for _fn in os.listdir(_d):
                        if not _fn.lower().endswith(".strm"):
                            continue
                        if not movie and _PH.episode_from_name(_fn, season) != int(episode):
                            continue
                        _fp = os.path.join(_d, _fn)
                        try:
                            with open(_fp, encoding="utf-8") as _fh:
                                _old = _fh.read(4096)
                            if not _PH.is_placeholder_url(_old):
                                with open(_fp, "w", encoding="utf-8") as _fh:
                                    _fh.write(_ph_url)
                        except OSError:
                            pass
                except OSError:
                    pass
    except Exception:
        pass
    return 1


# ---------------- 写 .strm / 完成收尾原语 ----------------
def _norm_variant_tag(value):
    return re.sub(r"[\s._\-–—]+", " ", str(value or "")).strip().lower()


def _strm_variant_from_fname(fname, movie=False, base_std=""):
    """从最终视频文件名提取版本后缀（如 [Group] - 1080p / 2160p）。"""
    stem = os.path.splitext(os.path.basename(str(fname or "")))[0].strip()
    if not stem:
        return ""
    tag = ""
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        if m:
            tag = m.group(1).strip(" ._-–—")
    elif base_std and stem.lower().startswith(base_std.lower()):
        rest = stem[len(base_std):]
        m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
        if m:
            tag = m.group(1).strip(" ._-–—")
    if not tag:
        try:
            import videolayout as _VL
            tag = _VL.version_from_title(stem)
        except Exception:
            tag = ""
    return re.sub(r'[\\/:*?"<>|]', "_", str(tag or "")).strip(" ._-–—")[:80]


def _strm_item_variant(name, movie=False, base_std=""):
    """解析已有 .strm 文件名的版本后缀。"""
    stem = os.path.splitext(str(name or ""))[0]
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        return m.group(1).strip(" ._-–—") if m else ""
    if base_std:
        if stem.lower() == base_std.lower():
            return ""
        if stem.lower().startswith(base_std.lower()):
            rest = stem[len(base_std):]
            m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
            if m:
                return m.group(1).strip(" ._-–—")
    return ""


def write_strm(cfg, work, title, fid, fname="", provider="115", season_number=None, episode=None):
    """把新下的集写成 strm；同集多版本各自独立 .strm（带版本后缀，不互相覆盖）。"""
    E = _engine()
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    base = E._stream_base(cfg)
    if not base:
        return None
    wid = str(work.get("id") or "")
    followed = bool(wid) and any(str(f.get("id") or "") == wid for f in (cfg.get("follow") or []))
    _user_view = False
    if followed:
        try:
            import jf_libraries
            root = os.path.join(jf_libraries.USER_LIBRARY_UPPER, work["path"])
            _user_view = True
        except Exception:
            root = os.path.join(meta_dir, work["path"])
    else:
        root = os.path.join(meta_dir, work["path"])
    movie = str(work.get("library") or "") == "电影"
    if movie:
        sdir = root
        VL.ensure_work_dir(cfg, work, None, log=E._log)
    else:
        seasons = sorted(s["season"] for s in (work.get("seasons") or [])) or [1]
        season = int(season_number or seasons[-1])
        sdir = os.path.join(root, f"Season {int(season):02d}")
        os.makedirs(sdir, exist_ok=True)
        VL.ensure_work_dir(cfg, work, season, log=E._log)
    base_name = os.path.splitext(fname)[0] if fname else title
    safe = re.sub(r'[\\/:*?"<>|]', "_", base_name).strip()[:150]
    try:
        import placeholder as _PH
    except Exception:
        _PH = None
    if _PH is not None and episode is None and not movie:
        episode = _PH.episode_from_name(fname or title, season_number)
    wtitle = str(work.get("title") or title or "").strip()
    if movie:
        base_std = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:150]
    else:
        try:
            ep_num = int(episode) if episode is not None else None
        except (TypeError, ValueError):
            ep_num = None
        try:
            sn_num = int(season_number or (sorted(s["season"] for s in (work.get("seasons") or [])) or [1])[-1])
        except (TypeError, ValueError):
            sn_num = 1
        safe_wtitle = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:120]
        base_std = (f"{safe_wtitle} - S{sn_num:02d}E{ep_num:02d}") if ep_num else safe
    version = _strm_variant_from_fname(fname or title, movie, base_std)

    def _read_strm(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                return fh.read(4096).strip()
        except OSError:
            return ""

    entries = []
    try:
        names = sorted(os.listdir(sdir))
    except OSError:
        names = []
    for name in names:
        if not name.lower().endswith(".strm"):
            continue
        fp = os.path.join(sdir, name)
        txt = _read_strm(fp)
        if not txt:
            continue
        if movie:
            ep_ok = True
        else:
            if _PH is None or ep_num is None:
                continue
            try:
                ep_ok = int(_PH.episode_from_name(name, season_number) or 0) == int(ep_num)
            except Exception:
                ep_ok = False
        if not ep_ok:
            continue
        entries.append({"path": fp, "name": name,
                        "tag": _strm_item_variant(name, movie, base_std),
                        "placeholder": bool(_PH is not None and _PH.is_placeholder_url(txt)),
                        "text": txt})
    url = f"{base}/v/{provider}/{fid}/{urllib.parse.quote(fname or (safe + '.mkv'))}"
    version_norm = _norm_variant_tag(version)
    same_real = next((e for e in entries if not e["placeholder"] and
                      _norm_variant_tag(e["tag"]) == version_norm), None)
    same_ph = next((e for e in entries if e["placeholder"] and
                    _norm_variant_tag(e["tag"]) == version_norm), None)
    consume = None
    if same_real:
        dst = same_real["path"]
    elif same_ph:
        dst = same_ph["path"]
    else:
        cand_stem = base_std + (f" - {version}" if version else "")
        dst = os.path.join(sdir, cand_stem + ".strm")
        old_txt = _read_strm(dst)
        if old_txt and not (_PH is not None and _PH.is_placeholder_url(old_txt)) and old_txt != url:
            n = 2
            while True:
                alt_tag = (f"{version} v{n}" if version else f"v{n}")
                alt = os.path.join(sdir, f"{base_std} - {alt_tag}.strm")
                alt_txt = _read_strm(alt)
                if not alt_txt or alt_txt == url or (_PH is not None and _PH.is_placeholder_url(alt_txt)):
                    dst = alt
                    break
                n += 1
            consume = None
        if version:
            consume = next((e["path"] for e in entries
                            if e["placeholder"] and not e["tag"] and e["path"] != dst), None)
    was_placeholder = False
    try:
        old_txt = _read_strm(dst)
        was_placeholder = bool(old_txt and _PH is not None and _PH.is_placeholder_url(old_txt))
    except Exception:
        was_placeholder = False
    if consume:
        was_placeholder = True
    mode_tmp = dst + ".tmp-writing"
    with open(mode_tmp, "w", encoding="utf-8") as fh:
        fh.write(url)
    os.replace(mode_tmp, dst)
    if consume:
        try:
            os.remove(consume)
        except OSError:
            pass
    try:
        import video_events
        video_events.playback_ready(wid, season_number, episode)
        video_events.notify()
    except Exception:
        pass
    if _user_view:
        try:
            import jf_libraries
            jf_libraries.sync_user_work(work.get("path") or "")
        except Exception:
            pass
    if was_placeholder:
        try:
            import threading as _threading
            import played_guard as _played_guard
            _threading.Thread(target=_played_guard.clear_local_path, args=(dst,), kwargs={"log": E._log}, daemon=True).start()
        except Exception:
            pass
    try:
        library.invalidate()        # 新集写入 → 让本地库缓存失效（事件驱动重扫）
    except Exception:
        pass
    return dst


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
            if video_store.has_video(cfg, layout_work, season, episode):
                try:
                    rec = {"work": str((found or {}).get("id") or want_wid), "season": season,
                           "ep": episode, "title": title, "status": "done", "preexisting": True,
                           "stage": "目标目录已有视频", "added": int(time.time())}
                    cur = C.load()
                    hist = list(cur.get("history") or [])
                    if not any(str(h.get("work") or "") == rec["work"] and
                               str(h.get("season") or "") == str(season) and
                               str(h.get("ep") or "") == str(episode) and
                               h.get("preexisting") for h in hist if isinstance(h, dict)):
                        hist.append(rec)
                        C.patch({"history": hist[-300:]})
                except Exception:
                    pass
                return {"ok": True, "duplicate": True, "message": "目标目录已有视频，已跳过下载"}
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "error": "检查视频目录失败：" + str(exc)}
    if found:
        wid, rel = found["id"], found["path"]
    else:
        grp = year if lib == "电影" else (f"{year}年-春季番" if year else "其他")
        if not grp:
            grp = "其他"
        folder = f"{title} ({year})" if year else title
        rel = f"{lib}/{grp}/{folder}"
        root = os.path.join(meta_dir, rel)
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
    if targets:
        try:
            local = E._submit_video_target(cfg, url, log=log)
        except (ValueError, OSError, RuntimeError) as e:
            return {"ok": False, "error": str(e)}
    elif not E.offline_add_url(cookies, title, url, log=log):
        return {"ok": False, "error": "115 离线添加失败（检查链接/115 登录）"}
    name = str((args or {}).get("name") or title)
    tk = {"hash": ih, "title": name, "work": wid, "rel": rel, "library": lib,
          "ep": episode if lib != "电影" else 1, "season": season, "kind": kind,
          "generic": True, "added": int(time.time()), "source_url": url,
          "trial": bool(args.get("trial"))}
    tk["layout"] = {k: (found or VL.work_for(title, lib, year,
                       str((args or {}).get("tmdb") or ""))).get(k)
                    for k in ("title", "year", "tmdb", "library")}
    tk.update(local)
    if not ih:
        tk["match_name"] = name
    TS.init_record(tk, "queued", now=tk.get("added"))
    tasks.append(tk)
    cfg["tasks"] = tasks
    log(f"通用视频下载已加入：{title[:50]} → {lib}")
    return {"ok": True, "task": tk, "work": wid, "rel": rel, "library": lib, "infohash": ih}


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
            r = follow_ops.copy_meta_to_user(meta_dir, str(wid), title=title)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "复制元数据失败"}
    side_all = DS.sources_for_work(str(wid), meta_dir=meta_dir, rel_path=rel)
    items = E._items_from_sidecars(side_all, season_filter=season)
    if not items:
        fchs = next((f.get("channels") for f in (cfg.get("follow") or [])
                     if str(f.get("id")) == str(wid)), None) or []
        items = E.collect_sources(cfg, title, fchs, log=log) or []
        for it in items:
            it.setdefault("season", season)
    items = E._normalize_season_items(items, work, season)
    pool = [it for it in items
            if (not source or str(it.get("source") or "") == str(source))
            and (not group or E._item_group(it) == str(group))]
    by_ep = {}
    for it in pool:
        ep = E._item_episode(it)
        ih = E._resolve_infohash(it)
        if not ep or not ih:
            continue
        sc = E._item_score(it)
        tag = str(it.get("title") or it.get("release_title") or "")
        if ep not in by_ep or sc > by_ep[ep][0]:
            by_ep[ep] = (sc, ih, tag)
    if not by_ep:
        return {"ok": False, "error": "该来源没有可用片源"}
    added = []
    errors = []
    for ep in sorted(by_ep):
        _sc, ih, tag = by_ep[ep]
        args = {"title": title, "url": E._magnet(ih, tag or title), "library": lib,
                "year": str(work.get("year") or ""), "tmdb": str(work.get("tmdb") or ""),
                "season": season, "episode": ep, "work_id": str(wid), "rel": rel,
                "allow_multi_version": True}
        r = E.add_video_download(cfg, args, log=log)
        if r.get("ok"):
            added.append(ep)
        else:
            errors.append(f"E{ep}:{r.get('error') or '失败'}")
    if added:
        try:
            C.save(cfg)
        except Exception:
            pass
    return {"ok": bool(added), "added": len(added), "episodes": added,
            "errors": errors[:5], "source": source, "group": group,
            "error": "" if added else "未能加入任何集"}


def enqueue_trial_episode(cfg, wid, season=1, episode=1, log=None, trial=True):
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
    try:
        cleanup_invalid_video_entries(cfg, work, season, episode)
    except Exception:
        pass
    try:
        import placeholder as _PH
        _real_url = _PH._find_real_url(cfg, work, season, episode, movie=(work.get("library") == "电影"))
        if _real_url:
            if _real_video_present(cfg, work, season, episode):
                return {"ok": True, "already": True}
            # .strm 指向的真实地址在网盘不存在：回退为占位地址，继续走下载。
            _downgrade_invalid_real_strm(cfg, wid, work, season, episode)
    except Exception:
        pass
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "作品缺少元数据路径"}
    user_abs = os.path.join(meta_dir, rel)
    if not os.path.isdir(user_abs):
        r = follow_ops.copy_meta_to_user(meta_dir, wid, title=title)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "复制元数据失败"}
        try:
            c = C.load()
            c.setdefault("meta_dir", meta_dir)
        except Exception:
            pass
    side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel)
    items = E._items_from_sidecars(side_all, season_filter=season)
    if not items:
        fchs = next((f.get("channels") for f in (cfg.get("follow") or []) if str(f.get("id")) == str(wid)), None) or []
        items = E.collect_sources(cfg, title, fchs, log=log)
        for it in items:
            it.setdefault("season", season)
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
            best = (sc, ih, it.get("title", ""))
    url = E._magnet(best[1], best[2] or title) if best else ""
    if not url:
        return {"ok": False, "error": "未找到这一集的片源"}
    args = {"title": title, "url": url, "library": lib, "year": str(work.get("year") or ""),
            "tmdb": str(work.get("tmdb") or ""), "season": season, "episode": episode,
            "work_id": str(wid), "rel": rel, "trial": bool(trial)}
    result = E.add_video_download(cfg, args, log=log)
    if not result.get("ok"):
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


# ---------------- 完成后的收尾（由引擎委托调用） ----------------
def process_cloud_tasks(cfg, cloud_tasks, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    cloud_pending = []
    local_requeued = []
    for task in cloud_tasks:
        try:
            items = video_store.completed(cfg, task)
            task.pop("error", None)
            work = library.get(meta_dir, task.get("work"))
            if not work and task.get("rel"):
                root = os.path.join(meta_dir, task["rel"])
                work = library._scan_work(root, task["rel"], episode_detail=True)
                if work:
                    work["library"] = task.get("library", "")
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
                import cloud_layout
                task["_staged_items"] = items
                task["progress_text"] = "正在整理视频目录和文件名"
                items = cloud_layout.normalize_cloud(cfg, task, work, items, provider)
                dest = task["cloud_destination"]
                mid = dest["mount_id"]
                provider = dest.get("type") or video_store.mount_type(cfg, mid) or "115"
                size_bytes = 0
                last_name = ""
                for item in items:
                    fid = mid + "~" + str(item.get("pc") or item["fid"])
                    fname = item.get("n") or item.get("name") or ""
                    if fname:
                        last_name = fname
                    try:
                        size_bytes += int(item.get("s") or item.get("size") or 0)
                    except (TypeError, ValueError):
                        pass
                    dst = E._write_strm(cfg, work, task["title"], fid, fname, provider,
                                        item["season"], item["ep"])
                    if not dst:
                        raise ValueError("无法生成播放地址")
                task.pop("_staged_items", None)
                try:
                    video_store.cleanup_cloud_temp(cfg, task)
                except Exception:
                    pass
                result["done"] += 1
                record(dict(task, status="done", strm=dst, size_bytes=size_bytes,
                            name=last_name, download_type=("quark" if provider == "quark" else "115")))
                try:
                    notify_done(work, task,
                                body=f"来源：{str(task.get('title') or '')[:100]}",
                                extra={"work": work.get("id"), "season": task.get("season"),
                                       "ep": task.get("ep")})
                except Exception:
                    pass
                continue
        except video_store.CloudTaskFailed as exc:
            kind = E._submit_video_fallback(cfg, task, log=log)
            if kind == "cloud":
                cloud_pending.append(task)
                continue
            if kind == "local":
                local_requeued.append(task)
                continue
            result["failed"] += 1
            record(dict(task, status="failed", error=str(exc)))
            continue
        except Exception as exc:
            task["error"] = str(exc)[:120]
            if task.get("_staged_items"):
                task["progress_text"] = "视频整理失败，等待重试"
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
        st = vbili.job_state(jid)
        if st.get("state") == "running":
            tk["progress"] = int(st.get("progress") or 0)
            tk["progress_text"] = "B站直下 %d%%" % tk["progress"]
            direct_pending.append(tk)
            continue
        if st.get("state") == "not_found":
            bb2 = ((cfg.get("sources") or {}).get("bilibili") or {})
            if kind == "115" and dest and os.path.isfile(dest):
                try:
                    os.remove(dest)
                except OSError:
                    pass
            if tk.get("bili_ep") and bb2.get("cookies") and dest:
                try:
                    E._bili_start_job(cfg, tk, bb2["cookies"], log=log)
                except Exception:
                    pass
                direct_pending.append(tk)
                continue
            tk["bili_error"] = "B站直下任务丢失"
        if st.get("state") == "done":
            try:
                work = library.get(meta_dir, tk.get("work"))
                if not work and tk.get("rel"):
                    work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"], episode_detail=True)
                    if work:
                        work["library"] = tk.get("library") or ""
                if not work:
                    raise ValueError("找不到作品")
                if kind == "115":
                    fid = str(st.get("fid") or tk.get("bili_fid") or "")
                    if not fid:
                        raise ValueError("B站上传后未返回文件 id")
                    fname = tk.get("bili_filename") or os.path.basename(dest)
                    try:
                        import cloud_layout
                        target = {"mount_id": tk["bili_mount_id"], "cid": tk["bili_cid"]}
                        adapter = cloud_layout.CloudLayout(cfg, target, "115")
                        item = cloud_layout.normalize(adapter, target["cid"], work, tk,
                                                      [{"fid": fid, "n": fname}])[0]
                        if not video_store.ensure_115_ready(tk, adapter.cookie, [fid]):
                            direct_pending.append(tk)
                            continue
                        fname = item["n"]
                    except Exception as exc:
                        tk["error"] = str(exc)[:120]
                        tk["progress_text"] = "视频整理失败，等待重试"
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
                    dst = E._write_strm(cfg, work, tk.get("title", ""), key, fname, "local",
                                        tk.get("season"), tk.get("ep"))
                if not dst:
                    raise ValueError("无法生成播放地址")
                result["done"] += 1
                sz = 0
                try:
                    sz = int(st.get("size") or tk.get("size") or 0)
                    if not sz and kind == "local" and os.path.isfile(dest):
                        sz = os.path.getsize(dest)
                except Exception:
                    sz = 0
                record(dict(tk, status="done", strm=dst, size_bytes=sz,
                            name=fname, download_type=("bili_115" if kind == "115" else "bili_local")))
                try:
                    notify_done(work, tk,
                                body=f"来源：{str(tk.get('title') or '')[:100]}",
                                extra={"work": work.get("id"), "season": tk.get("season"),
                                       "ep": tk.get("ep")})
                except Exception:
                    pass
            except Exception as exc:
                tk["error"] = str(exc)[:140]
                tk["progress_text"] = "视频整理失败，等待重试"
                direct_pending.append(tk)
            continue
        log(f"B站直下失败 {tk.get('title','')[:40]}: {st.get('error') or tk.get('bili_error') or ''}")
        result["failed"] += 1
        record(dict(tk, status="failed", error=st.get("error") or tk.get("bili_error") or ""))
    return direct_pending


def process_local_tasks(cfg, local_tasks, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    cloud_requeued = []
    for task in list(local_tasks):
        try:
            work = library.get(meta_dir, task.get("work"))
            if work:
                task["layout"] = {k: work.get(k) for k in ("title", "year", "tmdb", "library")}
            videos = lazy_drive.completed(task, cfg)
            if task.get("status") != "error":
                task.pop("error", None)
            if task.get("status") == "error":
                kind = E._submit_video_fallback(cfg, task, log=log)
                if kind == "cloud":
                    local_tasks.remove(task)
                    cloud_requeued.append(task)
                    continue
                if kind == "local":
                    continue
                result["failed"] += 1
                record(dict(task, status="failed"))
                local_tasks.remove(task)
                continue
            if not videos:
                continue
            work = work or dict(task.get("layout") or {}, id=task.get("work"),
                                path=task["rel"], library=task["library"])
            task["_normalizing"] = True
            plan = VL.episode_plan(work, task, [fname for fname, _ in videos])
            last_local_name = ""
            for (fname, key), (season, ep) in zip(videos, plan):
                last_local_name = fname
                dst = E._write_strm(cfg, work, task["title"], key, fname, "local", season, ep)
                if not dst:
                    raise ValueError("无法生成播放地址")
            result["done"] += 1
            task.pop("retrieved", None)
            lazy_drive.finish_transfer(task)
            task.pop("_normalizing", None)
            record(dict(task, status="done", strm=dst,
                        size_bytes=_byte_count(task.get("size") or task.get("size_bytes")),
                        name=last_local_name, download_type="local"))
            local_tasks.remove(task)
            notify_done({}, task,
                        body=f"来源：{str(task.get('title') or '')[:100]} {task.get('warning', '')}".strip(),
                        extra={"work": task.get("work"), "ep": task.get("ep")})
        except Exception as exc:
            if task.get("_normalizing"):
                task.pop("_transfers", None)
                task["error"] = str(exc)[:140]
                task["progress_text"] = "视频整理失败，等待重试"
                continue
            task.pop("_transfers", None)
            task["error"] = str(exc)[:140]
            log("懒猫下载器：" + task["error"])
            kind = E._submit_video_fallback(cfg, task, log=log)
            if kind == "cloud":
                local_tasks.remove(task)
                cloud_requeued.append(task)
            elif kind != "local":
                pass
    return local_tasks, cloud_requeued


def process_legacy_tasks(cfg, tasks, cookies, meta_dir, result, record, log=None):
    E = _engine()
    log = _resolve_log(log)
    otlist = E.offline_tasks(cookies)
    otasks = {t.get("info_hash"): t for t in otlist}
    dl_cid = E.offline_dir_cid(cookies)
    pending = []
    for tk in tasks:
        ih = tk.get("hash")
        ot = otasks.get(ih) if ih else None
        if not ot and tk.get("match_name"):
            mn = str(tk.get("match_name"))
            ot = next((x for x in otlist if str(x.get("name") or "") == mn), None) \
                or next((x for x in otlist if mn and mn[:16] in str(x.get("name") or "")), None)
        if ot:
            try:
                tk["progress"] = max(0, min(100, int(ot.get("percentDone") or 0)))
            except (TypeError, ValueError):
                tk["progress"] = 0
            tk["progress_text"] = "115 离线下载 %d%%" % tk["progress"]
            tk["cloud_status"] = str(ot.get("status"))
        if ot and (ot.get("percentDone") == 100 or str(ot.get("status")) == "2"
                   or "完成" in str(ot.get("status_text", ""))):
            fid_info = tk.get("_legacy_staged") or E.locate_downloaded(cookies, ot, tk)
            if not fid_info:
                try:
                    _w = library.get(meta_dir, tk.get("work"))
                    for _tname in ("video_target", "video_fallback_target"):
                        _tgt = cfg.get(_tname)
                        if not isinstance(_tgt, dict) or not _tgt:
                            continue
                        _hit = video_store.find_existing_video(
                            cfg, _tgt, _w, tk.get("season") or 1, tk.get("ep") or 1) if _w else None
                        if _hit:
                            fid_info = {**_hit, "name": _hit.get("name") or "",
                                        "pc": _hit.get("pc") or _hit.get("fid") or ""}
                            break
                except Exception:
                    fid_info = None
            if fid_info:
                try:
                    ready = video_store.ensure_115_ready(tk, cookies, [fid_info.get("pc") or fid_info["fid"]])
                except video_store.CloudTaskFailed as exc:
                    result["failed"] += 1
                    record(dict(tk, status="failed", error=str(exc)))
                    continue
                if not ready:
                    pending.append(tk)
                    continue
                work = library.get(meta_dir, tk.get("work"))
                if not work and tk.get("rel"):
                    try:
                        work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"], episode_detail=True)
                        if work:
                            work["library"] = tk.get("library") or ""
                    except Exception:
                        work = None
                if work:
                    try:
                        import cloud_layout
                        tk["_legacy_staged"] = fid_info
                        adapter = cloud_layout.CloudLayout(cfg, {}, "115")
                        adapter.cookie = cookies
                        adapter.client = __import__("v115").client(cookies)
                        root = E.offline_dir_cid(cookies)
                        if not root:
                            raise ValueError("无法确认 115 视频存储目录")
                        item = cloud_layout.normalize(adapter, root, work, tk, [{
                            "fid": fid_info["fid"], "pc": fid_info.get("pc") or "",
                            "n": fid_info.get("name") or ""}])[0]
                        fid_info = dict(fid_info, name=item["n"])
                    except Exception as exc:
                        tk["error"] = str(exc)[:120]
                        tk["progress_text"] = "视频整理失败，等待重试"
                        pending.append(tk)
                        continue
                    dst = E._write_strm(cfg, work, tk.get("title", ""),
                                        fid_info.get("pc") or fid_info["fid"], fid_info.get("name", ""), "115",
                                        tk.get("season"), tk.get("ep"))
                    log(f"已收尾 {str(tk.get('title',''))[:50]} → {'strm ok' if dst else 'strm fail'}")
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
                            "name": fid_info.get("name", ""), "strm": dst or "",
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
            result["failed"] += 1
            _detail = str(ot.get("status_text") or "").strip()
            record({"status": "failed", "title": tk.get("title", ""),
                    "ep": tk.get("ep"), "work": tk.get("work"),
                    "cloud_status": "-1",
                    "error": "115 离线任务失败" + (("：" + _detail) if _detail else "")})
        else:
            pending.append(tk)
    return pending
