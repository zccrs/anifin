"""Unified access gate for 115 / Quark cloud APIs.

Every cloud operation (directory listing, search, direct links, offline tasks,
account/quota calls, uploads, and all mutating writes) must pass through this
module so that:

- directory/search/account reads share a short, process-wide cache;
- one account has a bounded concurrency limit across all operations, including
  login/refresh and direct-link resolution;
- rate-limit responses put that account into an exponential cooldown that is
  visible to every caller;
- write operations are serialized and spaced out per account, and invalidate
  that account's read cache after an attempt so stale directory listings are
  never used after a move/rename/delete.

The module intentionally has no dependency on config or the provider modules;
providers register their specialized cooldown/semaphore maps (for example
``v115`` keeps its existing direct-link maps) via ``configure_provider``.
"""
import copy
import hashlib
import os
import re
import threading
import time


class CloudRateLimited(RuntimeError):
    """Raised when a cloud account is in rate-limit cooldown."""


class CloudBusy(RuntimeError):
    """Raised only when a caller explicitly configured a wait timeout and it expired."""


_CACHE = {}
_CACHE_GUARD = threading.Lock()
_CACHE_LOCKS = {}
_CACHE_LOCKS_GUARD = threading.Lock()
_TLS = threading.local()
_PROVIDERS = {}


def _provider(provider):
    provider = str(provider or "")
    p = _PROVIDERS.get(provider)
    if p is None:
        p = {
            "label": "115" if provider == "115" else ("夸克" if provider == "quark" else provider),
            "cooldown": {},
            "cooldown_lock": threading.Lock(),
            "semaphores": {},
            "sem_lock": threading.Lock(),
            "semaphore_factory": None,
            "max_cooldown": None,
            "max_concurrency": None,
            "write_locks": {},
            "write_lock_guard": threading.Lock(),
            "last_write": {},
            "acquire_timeout": None,
            "write_interval": None,
            "retry_sleep_cap": None,
        }
        _PROVIDERS[provider] = p
    return p


def configure_provider(provider, **kwargs):
    """Attach a provider-specific map/factory (used by v115's link limiter)."""
    p = _provider(provider)
    for key, value in kwargs.items():
        if key in p:
            p[key] = value


def account_key(provider, credential):
    """Stable, non-reversible account key for rate-limit buckets/cache scopes."""
    raw = str(credential or "").encode("utf-8", "ignore")
    return hashlib.sha1(raw).hexdigest()[:16]


def freeze(value):
    """Turn nested request arguments into a stable, hashable cache key."""
    if isinstance(value, dict):
        return tuple(sorted((str(k), freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(freeze(x) for x in value)
    if isinstance(value, (str, int, float, bool, bytes, type(None))):
        return value
    return repr(value)


def _list_ttl():
    return max(0.0, float(os.environ.get("ANIFIN_CLOUD_LIST_TTL", "15")))


def _account_ttl():
    return max(0.0, float(os.environ.get("ANIFIN_CLOUD_ACCOUNT_TTL", "60")))


def _link_ttl():
    return max(0.0, float(os.environ.get("ANIFIN_CLOUD_LINK_TTL", "60")))


def list_cache_ttl():
    return _list_ttl()


def account_cache_ttl():
    return _account_ttl()


def link_cache_ttl():
    return _link_ttl()


def _clone(value):
    try:
        return copy.deepcopy(value)
    except Exception:                                  # pragma: no cover - exotic types
        return value


def _full_cache_key(provider, account, cache_key):
    return (str(provider or ""), str(account or ""), freeze(cache_key))


def _cache_get(full_key):
    now = time.time()
    with _CACHE_GUARD:
        item = _CACHE.get(full_key)
        if item is not None and item[0] > now:
            return True, item[1]
        if item is not None:
            _CACHE.pop(full_key, None)
    return False, None


def _cache_set(full_key, value, ttl):
    with _CACHE_GUARD:
        _CACHE[full_key] = (time.time() + float(ttl), _clone(value))


def _cache_lock(full_key):
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(full_key)
        if lock is None:
            lock = threading.Lock()
            _CACHE_LOCKS[full_key] = lock
        return lock


def invalidate(provider=None, account=None):
    """Drop cached reads for a provider/account (all accounts when omitted)."""
    provider = None if provider in (None, "") else str(provider)
    account = None if account in (None, "") else str(account)
    with _CACHE_GUARD:
        for key in list(_CACHE):
            if (provider is None or key[0] == provider) and (account is None or key[1] == account):
                _CACHE.pop(key, None)


def is_rate_limit(exc):
    if exc is None:
        return False
    if isinstance(exc, CloudRateLimited):
        return True
    code = getattr(exc, "code", None)
    if code in (405, 429):
        return True
    text = str(exc)
    low = text.lower()
    # 115's payload often contains file hashes; avoid matching 405/429 inside
    # a sha1/pickcode just like v115._is_rate_limit does.
    if "filetoobig" in low or "50028" in low or "文件大小超出限制" in text:
        return False
    if any(x in low for x in ("190044", "限流", "频繁", "too many", "rate limit",
                              "请求过快", "请求过多", "qps", "冷却")):
        return True
    return bool(re.search(r"(?<![0-9a-f])(?:405|429)(?![0-9a-f])", low))


_TRANSIENT_NETWORK_MARKERS = (
    "timed out", "timeout", "超时", "connection reset", "connection refused",
    "connection aborted", "broken pipe", "temporarily unavailable",
    "temporary failure", "remote end closed", "eof occurred",
    "network is unreachable", "网络不可达", "网络连接", "连接重置", "连接中断",
    "服务暂时不可用",
)


def is_transient_error(exc):
    """Whether an error is self-healing (rate limit, cooldown, busy slot, network blip)."""
    if exc is None:
        return False
    if isinstance(exc, (CloudRateLimited, CloudBusy, TimeoutError, ConnectionError,
                        BrokenPipeError)):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (
            110, 104, 111, 32, 101, 113, -2, -3):
        return True
    code = getattr(exc, "code", None)
    if code in (405, 429, 500, 502, 503, 504):
        return True
    if is_rate_limit(exc):
        return True
    text = str(exc)
    low = text.lower()
    if any(x in low for x in ("并发已达上限", "并发已满", "写操作并发",
                              "等待超时", "concurrency limit")):
        return True
    return any(x in low for x in _TRANSIENT_NETWORK_MARKERS)


def transient_error_label(exc):
    """Short user-facing reason for a transient error (e.g. 115 并发已满)."""
    text = str(exc or "")
    low = text.lower()
    if "夸克" in text:
        provider = "夸克"
    elif "115" in text:
        provider = "115"
    else:
        provider = ""
    if "等待超时" in low and "并发" in low:
        return ("%s 并发等待超时" % provider).strip()
    if any(x in low for x in ("并发已达上限", "并发已满", "写操作并发",
                              "concurrency limit")):
        return ("%s 并发已满" % provider).strip()
    if is_rate_limit(exc) or any(x in low for x in (
            "限流", "冷却", "rate limit", "too many", "请求过快", "请求过多",
            "请求过于频繁", "频繁", "qps")):
        return ("%s 账号限流冷却中" % provider).strip()
    if any(x in low for x in ("timed out", "timeout", "超时")):
        return "网络超时"
    if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError)) or any(
            x in low for x in _TRANSIENT_NETWORK_MARKERS):
        return "网络连接瞬态异常"
    return "临时错误"


def cooldown_remaining(provider, account):
    p = _provider(provider)
    with p["cooldown_lock"]:
        until, _step = p["cooldown"].get(str(account), (0.0, 0.0))
    return max(0.0, until - time.time())


def _max_cooldown(p):
    fn = p.get("max_cooldown")
    if callable(fn):
        try:
            return max(5.0, float(fn()))
        except Exception:
            pass
    try:
        return max(5.0, float(os.environ.get("ANIFIN_CLOUD_COOLDOWN_MAX", "30")))
    except (TypeError, ValueError):
        return 30.0


def mark_cooldown(provider, account):
    p = _provider(provider)
    account = str(account)
    limit = _max_cooldown(p)
    with p["cooldown_lock"]:
        _until, step = p["cooldown"].get(account, (0.0, 0.0))
        step = max(5.0, min(step * 2 or 5.0, limit))
        p["cooldown"][account] = (time.time() + step, step)
    return step


def clear_cooldown(provider, account):
    p = _provider(provider)
    with p["cooldown_lock"]:
        p["cooldown"].pop(str(account), None)


def _held():
    held = getattr(_TLS, "held", None)
    if held is None:
        held = set()
        _TLS.held = held
    return held


def _semaphore(provider, account):
    p = _provider(provider)
    factory = p.get("semaphore_factory")
    if factory is not None:
        return factory(account)
    with p["sem_lock"]:
        sem = p["semaphores"].get(account)
        if sem is None:
            limit = p.get("max_concurrency")
            if limit is None:
                try:
                    limit = int(os.environ.get("ANIFIN_CLOUD_MAX_CONCURRENCY", "4"))
                except (TypeError, ValueError):
                    limit = 4
            sem = threading.BoundedSemaphore(max(1, int(limit)))
            p["semaphores"][account] = sem
        return sem


def _acquire_timeout(p):
    """Wait limit for a free slot.

    Empty/unset, 0, negative and invalid values mean queue until a slot is
    free (``None``); a positive number is a finite wait shared by both the
    write-lock and semaphore acquisition of one attempt.
    """
    limit = p.get("acquire_timeout")
    if limit is None:
        raw = os.environ.get("ANIFIN_CLOUD_ACQUIRE_TIMEOUT", "").strip()
        if not raw:
            return None
        try:
            limit = float(raw)
        except (TypeError, ValueError):
            return None
    try:
        limit = float(limit)
    except (TypeError, ValueError):
        return None
    return limit if limit > 0 else None


def _write_lock(provider, account):
    p = _provider(provider)
    with p["write_lock_guard"]:
        lock = p["write_locks"].get(account)
        if lock is None:
            lock = threading.Lock()
            p["write_locks"][account] = lock
        return lock


def _write_interval(p):
    value = p.get("write_interval")
    if value is None:
        try:
            value = float(os.environ.get("ANIFIN_CLOUD_WRITE_INTERVAL", "0.05"))
        except (TypeError, ValueError):
            value = 0.05
    return max(0.0, float(value))


def _retry_sleep_cap(p):
    value = p.get("retry_sleep_cap")
    if value is None:
        try:
            value = float(os.environ.get("ANIFIN_CLOUD_RETRY_SLEEP_CAP", "1.2"))
        except (TypeError, ValueError):
            value = 1.2
    return max(0.0, float(value))


def _execute_once(provider, account, fn, kind, retries):
    p = _provider(provider)
    label = p["label"]
    account = str(account)
    write = kind == "write"
    held = _held()
    sem_key = (provider, account, "sem")
    write_key = (provider, account, "write")
    reentrant = sem_key in held

    if not reentrant:
        remaining = cooldown_remaining(provider, account)
        if remaining > 0:
            raise CloudRateLimited("%s 账号限流冷却中，请 %.0f 秒后重试" % (label, remaining))

    attempts = max(0, int(retries if retries is not None else (0 if write else 1))) + 1
    for attempt in range(attempts):
        if attempt > 0:
            remaining = cooldown_remaining(provider, account)
            time.sleep(min(max(remaining, 0.05), _retry_sleep_cap(p)))

        sem = None
        acquired_sem = False
        write_lock = None
        acquired_write = False
        tried = False
        try:
            timeout = _acquire_timeout(p)
            deadline = (time.time() + timeout) if timeout is not None else None

            def _wait(obj, message):
                if deadline is None:
                    obj.acquire()
                    return
                remaining = deadline - time.time()
                if remaining <= 0 or not obj.acquire(timeout=remaining):
                    raise CloudBusy(message)

            # Lock order is write_lock -> semaphore so queued writes do not
            # occupy semaphore slots and starve reads. Reentrant calls on the
            # same thread skip slots already in ``held``; callers must not
            # nest a write inside an outer read on the same account.
            if write and write_key not in held:
                write_lock = _write_lock(provider, account)
                _wait(write_lock, "%s 账号写操作并发等待超时，请稍后重试" % label)
                held.add(write_key)
                acquired_write = True
            if sem_key not in held:
                sem = _semaphore(provider, account)
                _wait(sem, "%s 账号并发等待超时，请稍后重试" % label)
                held.add(sem_key)
                acquired_sem = True
            if attempt == 0 and not reentrant:
                remaining = cooldown_remaining(provider, account)
                if remaining > 0:
                    raise CloudRateLimited(
                        "%s 账号限流冷却中，请 %.0f 秒后重试" % (label, remaining))
            if write and acquired_write:
                interval = _write_interval(p)
                if interval > 0:
                    last = p["last_write"].get(account)
                    if last is not None:
                        wait = last + interval - time.time()
                        if wait > 0:
                            time.sleep(wait)
            tried = True
            try:
                result = fn()
            except CloudRateLimited:
                raise
            except Exception as exc:                   # noqa: BLE001
                if is_rate_limit(exc):
                    step = mark_cooldown(provider, account)
                    if attempt + 1 < attempts:
                        continue
                    raise CloudRateLimited(
                        "%s 请求限流，已进入冷却（%.0f 秒）：%s"
                        % (label, step, str(exc)[:120])) from exc
                raise
            clear_cooldown(provider, account)
            return result
        finally:
            if write and tried:
                p["last_write"][account] = time.time()
                invalidate(provider, account)
            if acquired_sem and sem is not None:
                sem.release()
                held.discard(sem_key)
            if acquired_write and write_lock is not None:
                write_lock.release()
                held.discard(write_key)


def call(provider, account, fn, *, kind="read", cache_key=None, ttl=None,
         retries=None, force=False):
    """Run one cloud operation under the unified gate.

    ``cache_key`` plus a positive ``ttl`` enables the shared short cache and
    single-flight de-duplication for concurrent identical reads. ``kind`` is
    ``"read"`` or ``"write"``; writes never cache, are serialized per account,
    spaced by ``write_interval``, and invalidate that account's read cache.
    """
    account = str(account or "")
    write = str(kind or "read").lower() == "write"
    if retries is None:
        retries = 0 if write else 1

    if cache_key is not None and ttl is not None and float(ttl) > 0:
        full = _full_cache_key(provider, account, cache_key)
        if not force:
            hit, value = _cache_get(full)
            if hit:
                return _clone(value)
        lock = _cache_lock(full)
        with lock:
            if not force:
                hit, value = _cache_get(full)
                if hit:
                    return _clone(value)
            result = _execute_once(provider, account, fn, kind, retries)
            _cache_set(full, result, float(ttl))
            return _clone(result)

    return _execute_once(provider, account, fn, kind, retries)


def cached(provider, account, cache_key, loader, *, ttl=None, force=False):
    """Read through the shared short cache (defaults to the list/search TTL)."""
    return call(provider, account, loader, kind="read", cache_key=cache_key,
                ttl=_list_ttl() if ttl is None else ttl, retries=1, force=force)


def reset(provider=None):
    """Test/maintenance hook: drop cache and in-memory limiter state."""
    provider = None if provider in (None, "") else str(provider)
    with _CACHE_GUARD:
        for key in list(_CACHE):
            if provider is None or key[0] == provider:
                _CACHE.pop(key, None)
    with _CACHE_LOCKS_GUARD:
        for key in list(_CACHE_LOCKS):
            if provider is None or key[0] == provider:
                _CACHE_LOCKS.pop(key, None)
    for name, p in list(_PROVIDERS.items()):
        if provider is not None and name != provider:
            continue
        with p["cooldown_lock"]:
            p["cooldown"].clear()
        with p["sem_lock"]:
            p["semaphores"].clear()
        with p["write_lock_guard"]:
            p["write_locks"].clear()
        p["last_write"].clear()
