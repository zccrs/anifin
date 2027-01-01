"""下载任务持久状态机。

阶段：searching → queued → downloading → verifying → moving → done / failed
状态持久化在 config 的 tasks / history 记录里，尽量兼容历史记录字段：
- 权威字段 ``task_state`` 保存阶段；旧字段 ``status`` 继续保留给现有 UI/接口。
- 记录仅追加字段（task_state / retries / cooldown_until / state_updated），
  不删除、不改名既有字段。
"""
import time

STAGES = ("searching", "queued", "downloading", "verifying", "moving", "done", "failed")

# 合法转换表；done 为终态，failed 只允许重新进入 searching/queued（受重试/冷却约束）
TRANSITIONS = {
    "searching": ("queued", "downloading", "failed"),
    "queued": ("searching", "downloading", "failed"),
    "downloading": ("verifying", "moving", "done", "failed"),
    "verifying": ("moving", "done", "failed"),
    "moving": ("done", "failed"),
    "done": (),
    "failed": ("searching", "queued"),
}

# 旧记录里的 status 别名
STATUS_ALIASES = {
    "pending": "searching",
    "strm_fail": "failed",
    "preexisting": "done",
    "done_existing": "done",
}

# 写回旧 status 字段时的映射：verifying/moving 对旧接口仍是 downloading
LEGACY_STATUS = {
    "searching": "searching",
    "queued": "queued",
    "downloading": "downloading",
    "verifying": "downloading",
    "moving": "downloading",
    "done": "done",
    "failed": "failed",
}

DEFAULT_COOLDOWN_SECONDS = 300
DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_HISTORY = 300
DEFAULT_FAILED_TTL_SECONDS = 7 * 86400
_MAX_BACKOFF_FACTOR = 8
# Self-healing task errors (cloud concurrency/cooldown/transient network)
# retry in place with capped exponential backoff before becoming terminal.
TRANSIENT_MAX_RETRIES = 8
TRANSIENT_BACKOFF_BASE = 30.0
TRANSIENT_BACKOFF_CAP = 600.0


class InvalidTransition(ValueError):
    """非法状态转换。"""


def state_from_status(status):
    """把旧 status 字段映射为状态机阶段；无法识别返回 None。"""
    s = str(status or "").strip()
    if not s:
        return None
    if s in STAGES:
        return s
    return STATUS_ALIASES.get(s)


def current_state(record):
    """读取记录当前阶段，优先 task_state，其次兼容旧 status。"""
    if not isinstance(record, dict):
        return None
    st = str(record.get("task_state") or "").strip()
    if st in STAGES:
        return st
    return state_from_status(record.get("status"))


def can_transition(cur, new_state):
    if new_state not in STAGES:
        return False
    if cur is None:
        return new_state in ("searching", "queued")
    return new_state in TRANSITIONS.get(cur, ())


def cooldown_seconds(retries=None, base=None):
    """失败后的冷却时长：指数退避，封顶 8 倍基础冷却。"""
    if base is None:
        base = DEFAULT_COOLDOWN_SECONDS
    try:
        base = max(0, int(base))
    except (TypeError, ValueError):
        base = DEFAULT_COOLDOWN_SECONDS
    try:
        n = max(1, int(retries or 1))
    except (TypeError, ValueError):
        n = 1
    factor = min(2 ** (n - 1), _MAX_BACKOFF_FACTOR)
    return base * factor


def transient_backoff_seconds(retries, base=None, cap=None):
    """Exponential backoff for self-healing task retries, capped."""
    base = TRANSIENT_BACKOFF_BASE if base is None else max(0.0, float(base))
    cap = TRANSIENT_BACKOFF_CAP if cap is None else max(0.0, float(cap))
    try:
        n = max(1, int(retries or 1))
    except (TypeError, ValueError):
        n = 1
    return min(cap, base * (2 ** (n - 1)))


def transient_max_retries():
    try:
        return max(0, int(TRANSIENT_MAX_RETRIES))
    except (TypeError, ValueError):
        return 8


def defer_transient(record, exc, *, now=None, provider="", account=""):
    """Keep a task queued for an automatic retry after a self-healing error.

    Increments ``retries`` and stores ``retry_after``/``progress_text``; returns
    True while retries remain (the caller must keep the task pending) and
    False once the retry budget is exhausted (the caller records a terminal
    failure). ``progress_text`` is shown in place and no failure history or
    notification is written for the deferred attempts.
    """
    if not isinstance(record, dict):
        return False
    import cloud_gate
    now = time.time() if now is None else float(now)
    retries = max(0, int(record.get("retries") or 0)) + 1
    record["retries"] = retries
    if retries > transient_max_retries():
        return False
    backoff = transient_backoff_seconds(retries)
    cooldown = 0.0
    if provider and account:
        try:
            cooldown = float(cloud_gate.cooldown_remaining(provider, account))
        except Exception:                              # noqa: BLE001
            cooldown = 0.0
    wait = max(backoff, cooldown)
    label = cloud_gate.transient_error_label(exc)
    record["retry_after"] = now + wait
    record["last_transient_error"] = str(exc or "")[:180]
    record.pop("error", None)
    record.pop("bili_error", None)
    record["progress_text"] = "%s，等待自动重试（第 %d 次）" % (label, retries)
    if "status" in record:
        record["status"] = "queued"
    if "task_state" in record:
        record["task_state"] = "queued"
    return True


def transient_failure_error(record, exc):
    """Terminal failure text after the self-healing retry budget is used up."""
    try:
        retries = max(0, int((record or {}).get("retries") or 1))
    except (TypeError, ValueError):
        retries = 1
    used = max(0, retries - 1)
    base = str(exc or "")
    return "%s（已自动重试 %d 次）" % (base, used) if used else base


def normalize_record(record, now=None, default_state=None):
    """原地补齐状态字段，兼容旧记录；不删除任何既有字段。"""
    if not isinstance(record, dict):
        return record
    if now is None:
        now = int(time.time())
    st = current_state(record)
    if not st and default_state:
        st = default_state
        record["task_state"] = st
        if not record.get("status"):
            record["status"] = LEGACY_STATUS[st]
    if st:
        record["task_state"] = st
        if not record.get("status"):
            record["status"] = LEGACY_STATUS[st]
    try:
        record["retries"] = max(0, int(record.get("retries") or 0))
    except (TypeError, ValueError):
        record["retries"] = 0
    if record["retries"] and st != "failed" and "cooldown_until" not in record:
        record.setdefault("state_updated", now)
    if not record.get("state_updated"):
        record["state_updated"] = int(record.get("updated") or record.get("at") or now)
    return record


def init_record(record, state, *, now=None, sync_status=True):
    """初始化新记录的状态字段（不做转换合法性校验）。"""
    if state not in STAGES:
        raise ValueError("未知任务状态：" + str(state))
    if now is None:
        now = int(time.time())
    record["task_state"] = state
    if sync_status or not record.get("status"):
        record["status"] = LEGACY_STATUS[state]
    record.setdefault("retries", 0)
    record["state_updated"] = now
    if state == "failed":
        record["retries"] = max(1, int(record.get("retries") or 0))
    return record


def record_transition(record, new_state, *, now=None, error=None, cooldown=None,
                      strict=True, sync_status=True, from_state=None):
    """推进记录状态。

    strict=True（默认）时非法转换抛出 InvalidTransition 且不修改记录；
    strict=False 时非法转换也写入（供引擎兼容历史路径），返回 False 表示转换
    不合法但已被接受。返回值 True 表示合法转换。
    """
    if not isinstance(record, dict):
        if strict:
            raise InvalidTransition("记录不是字典")
        return False
    if new_state not in STAGES:
        raise ValueError("未知任务状态：" + str(new_state))
    if now is None:
        now = int(time.time())
    cur = from_state if from_state is not None else current_state(record)
    legal = can_transition(cur, new_state)
    if not legal and strict:
        raise InvalidTransition(f"非法状态转换：{cur or 'unknown'} -> {new_state}")

    record["task_state"] = new_state
    if sync_status or not record.get("status"):
        record["status"] = LEGACY_STATUS[new_state]
    record.setdefault("retries", 0)
    try:
        record["retries"] = max(0, int(record.get("retries") or 0))
    except (TypeError, ValueError):
        record["retries"] = 0
    record["state_updated"] = now

    if new_state == "failed":
        record["retries"] += 1
        if error:
            record["error"] = str(error)
        record["cooldown_until"] = now + cooldown_seconds(record["retries"], cooldown)
    else:
        record.pop("cooldown_until", None)
        if error is not None:
            record["error"] = str(error)
        if new_state == "done":
            record.pop("error", None)
    return legal


def in_cooldown(record, now=None):
    """失败记录是否仍在冷却期。"""
    if not isinstance(record, dict):
        return False
    try:
        until = int(record.get("cooldown_until") or 0)
    except (TypeError, ValueError):
        until = 0
    if until <= 0:
        return False
    if now is None:
        now = int(time.time())
    return until > int(now)


def can_retry(record, now=None, max_retries=DEFAULT_MAX_RETRIES):
    """失败记录是否允许重试：未超重试上限且不在冷却期。"""
    if current_state(record) != "failed":
        return False
    try:
        retries = int((record or {}).get("retries") or 0)
    except (TypeError, ValueError):
        retries = 0
    try:
        limit = int(max_retries)
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_RETRIES
    if retries >= limit:
        return False
    return not in_cooldown(record, now=now)


def dedupe_key(record):
    """任务去重键：优先内容哈希，其次来源 URL / 作品-季-集坐标。"""
    if not isinstance(record, dict):
        return ("", "", "", "", "")
    ih = str(record.get("hash") or record.get("cloud_hash") or
             record.get("bili_hash") or "").strip()
    url = str(record.get("source_url") or "").strip()
    if ih:
        return ("hash", ih, "", "", "")
    if url:
        return ("url", url, str(record.get("work") or ""),
                str(record.get("season") or ""), str(record.get("ep") or ""))
    return ("coord", "", str(record.get("work") or ""),
            str(record.get("season") or ""), str(record.get("ep") or ""))


def find_duplicate(records, record):
    """在记录列表中查找重复项；坐标/URL 键完全相同才算重复。"""
    if not isinstance(records, (list, tuple)):
        return None
    key = dedupe_key(record)
    if key[0] == "coord" and not key[2]:
        return None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if dedupe_key(rec) == key:
            return rec
    return None


def dedupe_records(records):
    """原地去重列表，保留首次出现的记录；返回移除数量。"""
    if not isinstance(records, list):
        return 0
    seen = set()
    kept = []
    removed = 0
    for rec in records:
        key = dedupe_key(rec)
        if key[0] == "coord" and not key[2]:
            kept.append(rec)
            continue
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        kept.append(rec)
    if removed:
        records[:] = kept
    return removed


def load(cfg=None, *, now=None):
    """读取配置并归一化 tasks/history 记录（兼容旧记录，不改字段名）。"""
    if cfg is None:
        import config
        cfg = config.load()
    for key in ("tasks", "history"):
        records = cfg.get(key)
        if isinstance(records, list):
            default_state = "queued" if key == "tasks" else None
            for rec in records:
                normalize_record(rec, now=now, default_state=default_state)
    return cfg


def save(cfg):
    """持久化包含 tasks/history 状态的配置。"""
    import config
    return config.save(cfg)


def cleanup(cfg=None, *, now=None, max_history=DEFAULT_MAX_HISTORY,
            failed_ttl=DEFAULT_FAILED_TTL_SECONDS, dedupe=True,
            max_retries=DEFAULT_MAX_RETRIES, persist=None):
    """清理/归一化持久化任务记录。

    - 归一化旧记录状态字段
    - 去重 tasks（及历史中的完全重复项）
    - 裁剪 history 至 max_history
    - 移除超过 failed_ttl 且无法再重试的失败历史
    返回统计信息；cfg 为 None 时从配置加载并默认写回。
    """
    if now is None:
        now = int(time.time())
    if cfg is None:
        cfg = load(now=now)
        if persist is None:
            persist = True
    else:
        load(cfg, now=now)
    stats = {"tasks": 0, "history": 0, "deduped": 0, "expired": 0}
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    hist = cfg.get("history") if isinstance(cfg.get("history"), list) else []
    if dedupe:
        stats["deduped"] += dedupe_records(tasks)
    if failed_ttl is not None:
        ttl = max(0, int(failed_ttl))
        kept = []
        for rec in hist:
            if isinstance(rec, dict) and current_state(rec) == "failed":
                ts = int(rec.get("state_updated") or rec.get("updated") or
                         rec.get("at") or rec.get("added") or 0)
                if ts and (now - ts) > ttl and not can_retry(rec, now=now, max_retries=max_retries):
                    stats["expired"] += 1
                    continue
            kept.append(rec)
        if stats["expired"]:
            hist[:] = kept
    if isinstance(max_history, int) and max_history > 0 and len(hist) > max_history:
        del hist[:-max_history]
    stats["tasks"] = len(tasks)
    stats["history"] = len(hist)
    if persist:
        save(cfg)
    return stats
