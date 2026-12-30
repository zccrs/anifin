"""元数据刷新任务（新增季度库 / 刷新季度 / 刷新单部）的进度与结果——按作品统计，不按文件"""
import json, os, threading, time

PATH = "/data/meta_jobs.json"
_lock = threading.Lock()
_state = {"current": None, "history": []}

KIND_LABEL = {"quarter_add": "新增季度库", "quarter_refresh": "刷新季度元数据",
              "work_refresh": "刷新单部元数据", "batch_refresh": "批量刷新元数据",
              "meta_git": "git 元数据更新",
              "meta_git_cleanup": "git 元数据清理"}


def _load():
    global _state
    try:
        d = json.load(open(PATH, encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("history"), list):
            _state = {"current": None, "history": d.get("history")[:20]}
            if isinstance(d.get("current"), dict) and d["current"].get("running"):
                d["current"]["running"] = False
                d["current"]["error"] = d["current"].get("error") or "中断"
                _state["history"].insert(0, d["current"])
    except Exception:
        pass


_load()


def _save():
    try:
        json.dump(_state, open(PATH, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


def running():
    return bool((_state.get("current") or {}).get("running"))


def start(kind, title, total=0):
    with _lock:
        if running():
            return None
        job = {"id": int(time.time() * 1000), "kind": kind, "title": title, "running": True,
               "total": int(total), "done": 0, "ok": 0, "fail": 0, "skip": 0,
               "current": "", "started": int(time.time()), "ended": 0, "error": "",
               "results": []}
        _state["current"] = job
        _save()
        return job


def check(job_id):
    """任务循环调用：暂停时阻塞等待；被终止/任务切换返回 False。"""
    while True:
        with _lock:
            j = _state.get("current")
            if not j or j.get("id") != job_id or not j.get("running"):
                return False
            if j.get("cancel_requested"):
                return False
            if not j.get("paused"):
                return True
        time.sleep(0.4)


def was_cancelled(job_id):
    j = _state.get("current")
    return bool(j and j.get("id") == job_id and j.get("cancel_requested"))


def pause(job_id=None, paused=True):
    with _lock:
        j = _state.get("current")
        if not j or (job_id and j.get("id") != job_id) or not j.get("running"):
            return None
        j["paused"] = bool(paused)
        j["status"] = "已暂停" if paused else "运行中"
        _save()
        return j


def cancel(job_id=None):
    with _lock:
        j = _state.get("current")
        if not j or (job_id and j.get("id") != job_id) or not j.get("running"):
            return None
        j["cancel_requested"] = True
        j["paused"] = False
        _save()
        return j


def update(job_id, **kw):
    with _lock:
        j = _state.get("current")
        if not j or j.get("id") != job_id:
            return
        j.update(kw)
        _save()


def add_result(job_id, name, status="ok", note=""):
    with _lock:
        j = _state.get("current")
        if not j or j.get("id") != job_id:
            return
        j["results"].append({"name": name, "status": status, "note": note})
        j["done"] = j.get("done", 0) + 1
        if status == "ok":
            j["ok"] += 1
        elif status == "skip":
            j["skip"] = j.get("skip", 0) + 1
        else:
            j["fail"] += 1
        j["current"] = name
        del j["results"][:-600]
        _save()


def finish(job_id, error=""):
    with _lock:
        j = _state.get("current")
        if not j or j.get("id") != job_id:
            return
        j["running"] = False
        j["ended"] = int(time.time())
        if error:
            j["error"] = error
        _state["current"] = j
        _state["history"] = ([j] + [x for x in (_state.get("history") or [])
                                     if x.get("id") != j.get("id")])[:20]
        _save()


def record(kind, title, done=0, total=0, ok=0, fail=0, skip=0, error="", started=None, ended=None, **extra):
    """Append a completed background job (e.g. Git metadata update) to history."""
    with _lock:
        now = int(time.time())
        job = {"id": int(time.time() * 1000), "kind": kind, "title": title, "running": False,
               "total": int(total), "done": int(done), "ok": int(ok), "fail": int(fail), "skip": int(skip),
               "current": "", "started": int(started or now), "ended": int(ended or now),
               "error": error or "", "results": []}
        job.update(extra)
        _state["history"] = [job] + [x for x in (_state.get("history") or [])
                                     if x.get("id") != job.get("id")][:19]
        _save()


def snapshot():
    with _lock:
        cur = _state.get("current")
        return {"current": cur, "history": _state.get("history") or [],
                "labels": KIND_LABEL}
