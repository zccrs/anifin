"""GitHub authorization and metadata contributions to the Anifin metadata repository."""
import base64
import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
import meta_layout as ML
import meta_stat as MS
import meta_manifest as MM

DEFAULT_CLIENT_ID = "Ov23ligiHWoSmFLOEnuh"
LOCK = threading.RLock()
FLOWS = {}
DRAFTS = {}
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 5 * 1024 * 1024
CATEGORIES = ("动漫", "电视剧", "电影")


def _repo():
    """Metadata repository slug for GitHub API calls (owner from environment)."""
    return MM.github_repo_slug(MM.configured_meta_repo())


def __getattr__(name):
    if name == "REPO":
        return _repo()
    raise AttributeError(name)


class TemporaryGitHubError(ValueError):
    """A network failure that can be retried without starting a new device flow."""


def _store_path():
    return Path(os.environ.get("ANIFIN_GITHUB_STORE") or
                str(Path(os.environ.get("CHASEANIME_CFG", "/data/config.json")).parent / ".github-community.json"))


def _load():
    try:
        with _store_path().open(encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"accounts": {}}


def _save(data):
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + "." + secrets.token_hex(8))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            tmp.unlink()


def _request(url, method="GET", data=None, token=None, form=False):
    for attempt in range(3 if method == "GET" else 1):
        try:
            return _request_once(url, method, data, token, form)
        except TemporaryGitHubError:
            if method != "GET" or attempt == 2:
                raise
            time.sleep(1 << attempt)


def _request_once(url, method="GET", data=None, token=None, form=False):
    headers = {"Accept": "application/json" if form else "application/vnd.github+json",
               "User-Agent": "Anifin-community", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = (urllib.parse.urlencode(data) if form else json.dumps(data)).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 429 or e.code >= 500:
            raise TemporaryGitHubError("GitHub 暂时不可用，请重试") from None
        if form:
            raise ValueError("GitHub 授权请求失败，请检查应用配置") from None
        raise ValueError("GitHub 请求失败（HTTP %s），请检查权限或稍后重试" % e.code) from None
    except (OSError, ValueError):
        raise TemporaryGitHubError("无法访问 GitHub 或响应无效，请重试") from None


def api(path, token=None, method="GET", data=None):
    return _request("https://api.github.com" + path, method, data, token)


def _uid(uid):
    if not uid:
        raise ValueError("缺少懒猫用户身份，请从应用入口登录")
    return hashlib.sha256(str(uid).encode()).hexdigest()


def client_id():
    with LOCK:
        return os.environ.get("ANIFIN_GITHUB_CLIENT_ID") or _load().get("client_id") or DEFAULT_CLIENT_ID


def configure(value):
    value = str(value or "").strip()
    if value and not re.fullmatch(r"[A-Za-z0-9_]{8,100}", value):
        raise ValueError("Client ID 格式无效")
    with LOCK:
        d = _load()
        d["client_id"] = value
        _save(d)
    return {"ok": True}


def status(uid):
    key = _uid(uid)
    with LOCK:
        d = _load()
        a = d.get("accounts", {}).get(key) or {}
        return {"ok": True, "configured": bool(client_id()), "client_id": client_id(),
                "connected": bool(a.get("token")), "login": a.get("login", ""),
                "mcp_enabled": bool(a.get("mcp_key_hash")),
                "star_prompt": bool(a.get("token") and not a.get("star_prompt_seen"))}


def start(uid):
    key = _uid(uid)
    cid = client_id()
    if not cid:
        raise ValueError("请管理员先配置 GitHub OAuth App Client ID 并启用 Device Flow")
    r = _request("https://github.com/login/device/code", "POST",
                 {"client_id": cid, "scope": "public_repo"}, form=True)
    if not all(r.get(k) for k in ("device_code", "user_code", "verification_uri")):
        raise ValueError("GitHub 未返回授权码，请检查 Device Flow 设置")
    fid = secrets.token_urlsafe(24)
    with LOCK:
        now = time.time()
        for k in list(FLOWS):
            if FLOWS[k]["expires"] < now:
                del FLOWS[k]
        FLOWS[fid] = {"uid": key, "device": r["device_code"], "client": cid,
                      "expires": now + int(r.get("expires_in", 900)),
                      "interval": max(5, int(r.get("interval", 5))), "next": now + 5}
    return {"ok": True, "flow": fid, "user_code": r["user_code"],
            "verification_uri": "https://github.com/login/device", "expires_in": int(r.get("expires_in", 900)),
            "interval": max(5, int(r.get("interval", 5)))}


def _token_fields(response, cid):
    now = time.time()
    fields = {"token": response["access_token"], "client_id": cid}
    if response.get("refresh_token"):
        fields["refresh_token"] = response["refresh_token"]
    if response.get("expires_in"):
        fields["expires_at"] = now + int(response["expires_in"])
    if response.get("refresh_token_expires_in"):
        fields["refresh_expires_at"] = now + int(response["refresh_token_expires_in"])
    return fields


def poll(uid, fid):
    key = _uid(uid)
    with LOCK:
        f = FLOWS.get(str(fid))
        if not f or f["uid"] != key or f["expires"] <= time.time():
            raise ValueError("授权已过期，请重新登录")
        if time.time() < f["next"]:
            return {"ok": True, "state": "pending", "interval": f["interval"]}
        f["next"] = time.time() + f["interval"]
        if "token_response" in f:
            r = f["token_response"]
        else:
            r = _request("https://github.com/login/oauth/access_token", "POST",
                         {"client_id": f["client"], "device_code": f["device"],
                          "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}, form=True)
        err = r.get("error")
        if err in ("authorization_pending", "slow_down"):
            if err == "slow_down":
                f["interval"] += 5
                f["next"] = time.time() + f["interval"]
            return {"ok": True, "state": "pending", "interval": f["interval"]}
        if err or not r.get("access_token"):
            del FLOWS[str(fid)]
            raise ValueError("GitHub 授权被拒绝或已过期")
        token = r["access_token"]
        # Keep the exchanged token until the user lookup and storage succeed.
        f["token_response"] = r
        user = api("/user", token)
        d = _load()
        d.setdefault("accounts", {})[key] = dict(_token_fields(r, f["client"]), login=user["login"])
        _save(d)
        del FLOWS[str(fid)]
        return {"ok": True, "state": "connected", "login": user["login"]}


def disconnect(uid):
    with LOCK:
        d = _load()
        d.get("accounts", {}).pop(_uid(uid), None)
        _save(d)
        for k in list(FLOWS):
            if FLOWS[k]["uid"] == _uid(uid):
                del FLOWS[k]
    return {"ok": True}


def star_project(uid):
    """Star Anifin only after the signed-in user explicitly requests it."""
    account = _account(uid)
    code_repo = MM.github_repo_slug(MM.configured_code_repo())
    api("/user/starred/" + code_repo, account["token"], method="PUT")
    dismiss_star_prompt(uid)
    return {"ok": True}


def dismiss_star_prompt(uid):
    with LOCK:
        d = _load()
        account = d.get("accounts", {}).get(_uid(uid))
        if not account or not account.get("token"):
            raise ValueError("请先登录 GitHub")
        account["star_prompt_seen"] = True
        _save(d)
    return {"ok": True}


def bind_mcp(uid, key, enabled):
    if not key:
        raise ValueError("请先连接小龙猫")
    with LOCK:
        d = _load()
        a = d.get("accounts", {}).get(_uid(uid))
        if not a:
            raise ValueError("请先登录 GitHub")
        a.pop("mcp_key_hash", None)
        if enabled:
            digest = hashlib.sha256(key.encode()).hexdigest()
            for other in d.get("accounts", {}).values():
                if other.get("mcp_key_hash") == digest:
                    other.pop("mcp_key_hash", None)
            a["mcp_key_hash"] = hashlib.sha256(key.encode()).hexdigest()
        _save(d)
    return {"ok": True}


def mcp_uid(key):
    if not key:
        raise ValueError("小龙猫尚未获准使用 GitHub 账号")
    digest = hashlib.sha256(key.encode()).hexdigest()
    with LOCK:
        for uid, a in _load().get("accounts", {}).items():
            if a.get("mcp_key_hash") and hmac.compare_digest(a["mcp_key_hash"], digest):
                return uid
    raise ValueError("请在设置中授权小龙猫使用 GitHub 账号")


def _account(uid, hashed=False):
    key = uid if hashed else _uid(uid)
    # Refresh tokens rotate on use. Serialize refresh and persist the new pair
    # before another request can use the old token.
    with LOCK:
        d = _load()
        a = d.get("accounts", {}).get(key)
        if not a or not a.get("token"):
            raise ValueError("请先登录 GitHub")
        if a.get("expires_at") and a["expires_at"] <= time.time() + 60:
            refresh = a.get("refresh_token")
            cid = a.get("client_id")
            if not refresh or not cid or (a.get("refresh_expires_at") and a["refresh_expires_at"] <= time.time()):
                a.pop("token", None)
                a.pop("refresh_token", None)
                _save(d)
                raise ValueError("GitHub 授权已过期，请重新连接")
            r = _request("https://github.com/login/oauth/access_token", "POST",
                         {"client_id": cid, "grant_type": "refresh_token", "refresh_token": refresh}, form=True)
            if r.get("error") == "bad_refresh_token":
                a.pop("token", None)
                a.pop("refresh_token", None)
                _save(d)
                raise ValueError("GitHub 授权已过期，请重新连接")
            if r.get("error") or not r.get("access_token") or not r.get("refresh_token"):
                raise ValueError("GitHub 令牌刷新失败，请稍后重试")
            for field in ("token", "refresh_token", "expires_at", "refresh_expires_at", "client_id"):
                a.pop(field, None)
            a.update(_token_fields(r, cid))
            _save(d)
        return dict(a)


def valid_path(path):
    if not isinstance(path, str) or len(path) > 500 or "\\" in path or any(ord(c) < 32 for c in path):
        raise ValueError("元数据路径无效")
    parts = path.split("/")
    if (len(parts) not in (4, 5) or parts[0] not in CATEGORIES or
            any(not p or p in (".", "..") or p.startswith(".") for p in parts)):
        raise ValueError("路径应为 分类/季度或年份/作品/文件")
    if len(parts) == 5 and not re.fullmatch(r"Season [0-9]{2}", parts[3], re.I):
        raise ValueError("分季目录格式应为 Season 01")
    name = parts[-1].lower()
    if not (name.endswith((".nfo", ".jpg", ".jpeg", ".png", ".webp", ".sources.json"))
            and not name.startswith(".")):
        raise ValueError("仅允许 NFO、图片和分集 sources.json 文件")
    return path


def _quoted(path):
    return urllib.parse.quote(path, safe="/")


def list_work_files(uid, path, wid=None, meta_dir=None):
    """List editable files for one work, including its season directories."""
    account = _account(uid)
    if not isinstance(path, str) or len(path.split("/")) != 3:
        raise ValueError("作品路径无效")
    valid_path(path + "/tvshow.nfo")
    token = account["token"]
    _, head = _head(token)
    files = set()
    def add_file(p):
        try:
            valid_path(p)
            files.add(p)
        except ValueError:
            pass
    def remote_dir(p):
        try:
            result = api("/repos/" + _repo() + "/contents/" + _quoted(p) + "?ref=" + head, token)
        except ValueError as e:
            if "HTTP 404" in str(e):
                return []
            raise
        if not isinstance(result, list):
            raise ValueError("作品目录无效")
        return result
    root = remote_dir(path)
    for item in root:
        name = item.get("name", "")
        if not name or "/" in name or "\\" in name:
            continue
        if item.get("type") == "file":
            add_file(path + "/" + name)
        elif item.get("type") == "dir" and re.fullmatch(r"Season [0-9]{2}", name, re.I):
            for child in remote_dir(path + "/" + name):
                n = child.get("name", "")
                if child.get("type") == "file" and n and "/" not in n and "\\" not in n:
                    add_file(path + "/" + name + "/" + n)
    if wid and meta_dir:
        import library
        import meta_layout as _ML
        work = library.get(meta_dir, str(wid))
        if work and work.get("path") == path:
            # 贡献只读取用户编辑的 upper 元数据；下载地址受文件类型白名单限制。
            local_root = os.path.join(_ML.USER_LAYER_ROOT, path)
            if os.path.isdir(local_root):
                for parent, dirs, names in os.walk(local_root, followlinks=False):
                    rel = Path(parent).relative_to(local_root)
                    dirs[:] = [d for d in dirs if rel == Path(".") and re.fullmatch(r"Season [0-9]{2}", d, re.I)]
                    for name in names:
                        add_file(path + "/" + (str(rel) + "/" if rel != Path(".") else "") + name)
    return {"ok": True, "files": sorted(files)}


def _head(token):
    repo = api("/repos/" + _repo(), token)
    branch = repo["default_branch"]
    ref = api("/repos/" + _repo() + "/git/ref/heads/" + _quoted(branch), token)
    return branch, ref["object"]["sha"]


def read_file(uid, path, hashed=False):
    a = _account(uid, hashed)
    path = valid_path(path)
    branch, head = _head(a["token"])
    try:
        obj = api("/repos/" + _repo() + "/contents/" + _quoted(path) + "?ref=" + head, a["token"])
    except ValueError as e:
        if "HTTP 404" in str(e):
            return {"ok": True, "path": path, "sha": None, "content": "", "head": head}
        raise
    if obj.get("type") != "file" or obj.get("size", 0) > MAX_FILE:
        raise ValueError("文件类型或大小不支持")
    try:
        if obj.get("encoding") != "base64":
            obj = api("/repos/" + _repo() + "/git/blobs/" + obj["sha"], a["token"])
        raw = base64.b64decode(obj["content"])
        image = path.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        content = base64.b64encode(raw).decode() if image else raw.decode("utf-8")
    except (KeyError, UnicodeError, ValueError):
        raise ValueError("文件内容无法读取") from None
    return {"ok": True, "path": path, "sha": obj["sha"], "content": content,
            "encoding": "base64" if image else "utf-8", "head": head}


def _validate_files(files):
    if not isinstance(files, list) or not 1 <= len(files) <= 50:
        raise ValueError("请提供 1 至 50 个文件")
    out, seen, total = [], set(), 0
    for f in files:
        if not isinstance(f, dict):
            raise ValueError("文件格式无效")
        path = valid_path(f.get("path"))
        if path in seen:
            raise ValueError("文件路径重复")
        seen.add(path)
        if "sha" not in f:
            raise ValueError("请先读取文件以获取版本 SHA")
        sha = f["sha"]
        if sha is not None and not re.fullmatch(r"[0-9a-f]{40}", str(sha)):
            raise ValueError("文件版本无效")
        content = f.get("content")
        if not isinstance(content, str):
            raise ValueError("文件内容必须是文本或 base64")
        encoding = f.get("encoding", "utf-8")
        if encoding == "base64":
            try:
                raw = base64.b64decode(content, validate=True)
            except ValueError:
                raise ValueError("图片编码无效") from None
            if not path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                raise ValueError("仅图片允许 base64 编码")
            valid = ((path.lower().endswith((".jpg", ".jpeg")) and raw.startswith(b"\xff\xd8\xff")) or
                     (path.lower().endswith(".png") and raw.startswith(b"\x89PNG\r\n\x1a\n")) or
                     (path.lower().endswith(".webp") and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"))
            if not valid:
                raise ValueError("图片格式与扩展名不符")
        elif encoding == "utf-8":
            if not path.lower().endswith((".nfo", ".sources.json")):
                raise ValueError("图片请使用 base64 编码")
            raw = content.encode()
            if path.lower().endswith(".nfo"):
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                    raise ValueError("NFO 不允许 DTD 或实体声明")
                try:
                    ET.fromstring(raw)
                except ET.ParseError:
                    raise ValueError("NFO XML 格式无效") from None
            else:
                try:
                    json.loads(content)
                except ValueError:
                    raise ValueError("sources JSON 格式无效") from None
        else:
            raise ValueError("编码无效")
        total += len(raw)
        if len(raw) > MAX_FILE or total > MAX_TOTAL:
            raise ValueError("贡献文件超过大小限制")
        out.append({"path": path, "sha": sha, "raw": raw, "encoding": encoding})
    return out


def _remember(uid, draft):
    did = secrets.token_urlsafe(24)
    now = time.time()
    with LOCK:
        for k in list(DRAFTS):
            if DRAFTS[k]["expires"] < now:
                del DRAFTS[k]
        DRAFTS[did] = dict(draft, uid=uid, expires=now + 1800)
    return did


def _title(value):
    value = str(value or "").strip()
    if not 1 <= len(value) <= 200 or "\n" in value:
        raise ValueError("标题长度应为 1 至 200 字")
    return value


def _report(value):
    if not isinstance(value, dict):
        raise ValueError("请填写详细纠错报告")
    category = value.get("category")
    if category not in ("poster", "work", "episode", "source", "other"):
        raise ValueError("请选择纠错类型")
    actual = str(value.get("actual") or "").strip()
    expected = str(value.get("expected") or "").strip()
    target = str(value.get("target") or "").strip()
    if not 1 <= len(target) <= 500:
        raise ValueError("请填写受影响的作品、单集或资源")
    if not 1 <= len(actual) <= 5000 or not 1 <= len(expected) <= 5000:
        raise ValueError("请详细填写错误现状和建议修正")
    urls = value.get("sources") or []
    if not isinstance(urls, list) or len(urls) > 10:
        raise ValueError("参考来源格式无效")
    for url in urls:
        if not isinstance(url, str) or len(url) > 2000:
            raise ValueError("参考链接无效")
        p = urllib.parse.urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.username or p.password:
            raise ValueError("参考来源须为公开 HTTPS 链接")
    evidence = value.get("evidence") or []
    if not isinstance(evidence, list) or len(evidence) > 3:
        raise ValueError("最多附加 3 张证据图片")
    checked, total = [], 0
    for f in evidence:
        if not isinstance(f, dict):
            raise ValueError("证据图片格式无效")
        name = str(f.get("name") or "").replace("\\", "/").split("/")[-1][:100]
        if not name or any(ord(c) < 32 for c in name):
            raise ValueError("证据图片名称无效")
        ext = Path(name).suffix.lower()
        try:
            raw = base64.b64decode(f.get("content") or "", validate=True)
        except (ValueError, TypeError):
            raise ValueError("证据图片编码无效") from None
        valid = ((ext in (".jpg", ".jpeg") and raw.startswith(b"\xff\xd8\xff")) or
                 (ext == ".png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or
                 (ext == ".webp" and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"))
        total += len(raw)
        if not valid or len(raw) > MAX_FILE or total > MAX_TOTAL:
            raise ValueError("证据图片格式或大小无效")
        checked.append({"name": name, "ext": ext, "raw": raw, "sha256": hashlib.sha256(raw).hexdigest()})
    if not urls and not checked:
        raise ValueError("请提供公开参考链接或证据截图")
    return {"category": category, "target": target, "actual": actual, "expected": expected, "sources": urls, "evidence": checked}


def _report_body(description, report, files=None, links=None):
    if not report:
        return description
    evidence = [{"name": f["name"], "sha256": f["sha256"], "url": (links or {}).get(f["sha256"], "")}
                for f in report["evidence"]]
    changes = [{"path": f["path"], "base_sha": f["sha"],
                "sha256": hashlib.sha256(f["raw"]).hexdigest()} for f in (files or [])]
    record = {"schema": "anifin.correction.v1", "category": report["category"], "target": report["target"],
              "actual": report["actual"], "expected": report["expected"],
              "sources": report["sources"], "evidence": evidence, "files": changes}
    images = "\n\n".join(("![证据图片 " + str(i + 1) + "](" + e["url"] + ")") if e["url"] else
                          ("- " + e["name"] + "（提交时上传）") for i, e in enumerate(evidence))
    machine = json.dumps(record, ensure_ascii=False, indent=2).replace("`", "\\u0060")
    return ("## 说明\n" + description + "\n\n## 受影响资源\n" + report["target"] + "\n\n## 错误现状\n" + report["actual"] +
            "\n\n## 建议修正\n" + report["expected"] + "\n\n## 参考来源\n" +
            ("\n".join("- " + u for u in report["sources"]) or "无") +
            "\n\n## 证据图片\n" + (images or "无") + "\n\n## 机器审核信息\n```json\n" +
            machine + "\n```")


def draft_pr(uid, title, description, files, hashed=False, report=None, as_draft=False):
    key = uid if hashed else _uid(uid)
    a = _account(uid, hashed)
    title = _title(title)
    report = _report(report) if report else None
    description = str(description or "").strip()
    if not 1 <= len(description) <= 10000:
        raise ValueError("请填写修改说明，最多 10000 字")
    files = _validate_files(files)
    branch, head = _head(a["token"])
    diffs = []
    for f in files:
        try:
            obj = api("/repos/" + _repo() + "/contents/" + _quoted(f["path"]) + "?ref=" + head, a["token"])
            current = obj.get("sha")
        except ValueError as e:
            if "HTTP 404" not in str(e):
                raise
            current = None
        if current != f["sha"]:
            raise ValueError("上游文件已变化，请重新读取：" + f["path"])
        if f["encoding"] == "utf-8":
            old = ""
            if current:
                blob = api("/repos/" + _repo() + "/git/blobs/" + current, a["token"])
                old = base64.b64decode(blob["content"]).decode("utf-8")
            diff = "".join(difflib.unified_diff(old.splitlines(keepends=True),
                                                f["raw"].decode().splitlines(keepends=True),
                                                fromfile=f["path"], tofile=f["path"]))
            diffs.append(diff[:12000])
        else:
            diffs.append("图片：" + f["path"])
    if not any(diffs):
        raise ValueError("没有发现文件变化")
    did = _remember(key, {"kind": "pr", "title": title, "description": description, "report": report,
                          "files": files, "branch": branch, "head": head, "as_draft": as_draft is True})
    return {"ok": True, "draft_id": did, "title": title,
            "files": [f["path"] for f in files], "diff": "\n".join(diffs)[:40000], "base": head,
            "body": _report_body(description, report, files)}


def _issue_image(name, raw):
    ext = Path(str(name or "")).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return None
    if len(raw) > MAX_FILE or len(raw) < 8:
        return None
    valid = ((ext in (".jpg", ".jpeg") and raw.startswith(b"\xff\xd8\xff")) or
             (ext == ".png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or
             (ext == ".webp" and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"))
    if not valid:
        return None
    safe = str(name).replace("\\", "/").split("/")[-1][:100]
    return {"name": safe, "ext": ext, "raw": raw, "sha256": hashlib.sha256(raw).hexdigest()}


def _local_issue_context(work_id, target, meta_dir):
    """读取当前本地元数据，为纠错 Issue 生成上下文和当前图片证据。"""
    if not work_id:
        return "", []
    try:
        import library as _lib
    except Exception:
        return "", []
    meta_dir = meta_dir or ML.DEFAULT_USER_ROOT
    try:
        work = _lib.get(meta_dir, str(work_id)) or _lib.catalog_entry(str(work_id))
    except Exception:
        work = None
    if not work:
        return "", []
    target = target if isinstance(target, dict) else {}
    kind = str(target.get("kind") or "other")
    root = None
    try:
        root = _lib._work_root(meta_dir, work)
    except Exception:
        root = None
    lines = ["- 当前本地作品：" + str(work.get("title") or ""),
             "- 年份：" + str(work.get("year") or ""),
             "- 本地路径：" + str(work.get("path") or "-")]
    qs = work.get("quarters") or []
    if isinstance(qs, list) and qs:
        lines.append("- 本地季度：" + " / ".join(str(x) for x in qs))
    if work.get("tmdb") or work.get("imdb"):
        lines.append("- 外部 ID：TMDB " + str(work.get("tmdb") or "-") + " / IMDb " + str(work.get("imdb") or "-"))
    if kind == "episode":
        sn = int(target.get("season") or 1)
        epn = int(target.get("episode") or 1)
        lines.append(f"- 当前本地分集：Season {sn:02d} E{epn:02d}")
        ep_obj = None
        for ss in work.get("seasons") or []:
            if int(ss.get("season") or 1) != sn:
                continue
            for ee in ss.get("episodes") or []:
                if int(ee.get("ep") or 0) == epn:
                    ep_obj = ee
                    break
        if ep_obj:
            lines.extend(["- 当前分集标题：" + str(ep_obj.get("name") or "-"),
                          "- 当前分集播出日期：" + str(ep_obj.get("aired") or "-"),
                          "- 当前分集评分：" + str(ep_obj.get("rating") or "-"),
                          "- 当前分集简介：" + (str(ep_obj.get("plot") or "-")[:1500])])
            thumb = str(ep_obj.get("thumb") or "")
            if root and thumb:
                tp = Path(root) / thumb
                try:
                    raw = tp.read_bytes()
                    ev = _issue_image(Path(thumb).name, raw)
                    if ev:
                        ev["name"] = "当前本地分集剧照" + ev["ext"]
                        return "\n".join(lines), [ev]
                except OSError:
                    pass
        else:
            lines.append("- 当前分集信息：本地未找到该集")
    elif kind == "poster":
        lines.append("- 纠错目标：当前本地作品海报")
        poster_name = str(work.get("poster") or work.get("poster_name") or "")
        candidates = [poster_name] if poster_name else []
        candidates += ["poster.webp", "poster.jpg", "poster.jpeg", "poster.png", "folder.jpg", "folder.png"]
        seen = set()
        for name in candidates:
            if not name or name in seen:
                continue
            seen.add(name)
            if not root:
                break
            path = Path(root) / name
            try:
                raw = path.read_bytes()
                ev = _issue_image(path.name, raw)
                if ev:
                    lines.append("- 当前本地海报文件：" + path.name + f"（{len(raw)} 字节）")
                    ev["name"] = "当前本地海报" + ev["ext"]
                    return "\n".join(lines), [ev]
            except OSError:
                continue
        lines.append("- 当前本地海报文件：未找到")
    elif kind == "source":
        lines.append("- 纠错目标：当前本地视频来源")
        snippets = []
        for ss in work.get("seasons") or []:
            for ee in ss.get("episodes") or []:
                srcs = ee.get("sources") or []
                if srcs:
                    snippets.append(f"S{int(ss.get('season') or 1):02d}E{int(ee.get('ep') or 0):02d}: " +
                                    "、".join(str(x.get("source") or x.get("release_title") or "未知来源") for x in srcs[:4]))
        lines.append("- 当前本地来源记录：" + ("；".join(snippets[:8]) if snippets else "本地暂无来源记录"))
    else:
        lines.append("- 当前本地标题：" + str(work.get("title") or "-"))
        lines.append("- 当前本地评分：" + str(work.get("rating") or "-"))
        lines.append("- 当前本地简介：" + (str(work.get("plot") or "-")[:2000]))
        genres = work.get("genres") or []
        if genres:
            lines.append("- 当前本地分类：" + " / ".join(str(x) for x in genres[:8]))
    return "\n".join(lines), []


def draft_issue(uid, title, description, hashed=False, report=None, work_id="", target=None, meta_dir=""):
    key = uid if hashed else _uid(uid)
    _account(uid, hashed)
    title = _title(title)
    description = str(description or "").strip()
    ctx, auto_evidence = _local_issue_context(work_id, target, meta_dir)
    if ctx:
        description = (description + "\n\n### 当前本地元数据（自动读取）\n" + ctx).strip()
    if len(description) > 10000:
        description = description[:10000]
    if not 1 <= len(description) <= 10000:
        raise ValueError("请填写错误描述，最多 10000 字")
    report = _report(report) if report else None
    did = _remember(key, {"kind": "issue", "title": title, "description": description, "report": report,
                          "auto_evidence": auto_evidence})
    return {"ok": True, "draft_id": did, "title": title, "description": description,
            "body": _report_body(description, report),
            "local_evidence": [e["name"] for e in auto_evidence]}

    key = uid if hashed else _uid(uid)
    _account(uid, hashed)
    title = _title(title)
    description = str(description or "").strip()
    if not 1 <= len(description) <= 10000:
        raise ValueError("请填写错误描述，最多 10000 字")
    report = _report(report) if report else None
    did = _remember(key, {"kind": "issue", "title": title, "description": description, "report": report})
    return {"ok": True, "draft_id": did, "title": title, "description": description,
            "body": _report_body(description, report)}


def auto_draft_pr(uid, wid, meta_dir=None):
    """自动比对本地作品元数据与官方仓库，生成待确认的 PR 草稿（无需用户填写内容）。"""
    key = uid
    a = _account(uid)
    token = a["token"]
    import os as _os
    import library as _lib
    import meta_layout as _ML
    meta_dir = meta_dir or _ML.META_ROOT
    work = _lib.get(meta_dir, str(wid)) or _lib.catalog_entry(wid)
    if not work:
        raise ValueError("找不到作品")
    path = str(work.get("path") or "").strip("/")
    if not path:
        raise ValueError("作品缺少元数据路径")
    valid_path(path + "/tvshow.nfo")
    # upper 也存放真实视频 STRM；下面的文件类型白名单只纳入元数据内容。
    local_root = _os.path.join(_ML.USER_LAYER_ROOT, path)
    if not _os.path.isdir(local_root):
        raise ValueError("用户可写层没有可贡献的元数据")
    branch, head = _head(token)
    allowed = (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".json")
    local_files = []
    total = 0
    for parent, dirs, names in _os.walk(local_root, followlinks=False):
        rel_dir = _os.path.relpath(parent, local_root)
        dirs[:] = [d for d in dirs if rel_dir == "." and re.fullmatch(r"Season [0-9]{2}", d, re.I)]
        for name in sorted(names):
            if name.startswith("."):
                continue
            low = name.lower()
            if MS.is_stat_name(name) or not low.endswith(allowed):
                continue
            if low.endswith(".json") and not low.endswith(".sources.json"):
                continue
            fp = _os.path.join(parent, name)
            if not _os.path.isfile(fp) or _os.path.islink(fp):
                continue
            arc = path + "/" + ("" if rel_dir == "." else rel_dir.replace(_os.sep, "/") + "/") + name
            try:
                valid_path(arc)
                raw = open(fp, "rb").read()
            except (ValueError, OSError):
                continue
            if len(raw) > MAX_FILE or total + len(raw) > MAX_TOTAL:
                continue
            total += len(raw)
            local_files.append((arc, raw))
    if not local_files:
        raise ValueError("本地没有可贡献的元数据文件")
    files, changed = [], []
    for arc, raw in local_files:
        remote_sha, remote_raw = None, b""
        try:
            obj = api("/repos/" + _repo() + "/contents/" + _quoted(arc) + "?ref=" + head, token)
            if obj.get("type") == "file":
                remote_sha = obj.get("sha")
                if obj.get("encoding") == "base64" and obj.get("content"):
                    remote_raw = base64.b64decode(obj.get("content") or "")
                elif remote_sha:
                    blob = api("/repos/" + _repo() + "/git/blobs/" + remote_sha, token)
                    remote_raw = base64.b64decode(blob.get("content") or "") if blob.get("encoding") == "base64" else b""
        except ValueError as e:
            if "HTTP 404" not in str(e):
                raise
        if remote_sha and remote_raw == raw:
            continue
        image = arc.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        files.append({"path": arc, "sha": remote_sha,
                      "content": base64.b64encode(raw).decode() if image else raw.decode("utf-8"),
                      "encoding": "base64" if image else "utf-8"})
        changed.append(arc)
    if not files:
        raise ValueError("本地元数据与仓库一致，没有可贡献的修改")
    name = str(work.get("title") or path.split("/")[-1]).strip()
    title = ("同步本地更新层元数据：" + name)[:200]
    description = "自动提交本地更新层元数据修改（共 %d 个文件）：\n%s" % (
        len(files), "\n".join("- " + p for p in changed))
    result = draft_pr(uid, title, description, files, hashed=False, report=None, as_draft=False)
    result["auto"] = True
    result["work_id"] = str(wid)
    return result


def _ensure_fork(login, token):
    repo = _repo()
    fork = login + "/" + repo.rsplit("/", 1)[-1]
    try:
        fr = api("/repos/" + fork, token)
    except ValueError as e:
        if "HTTP 404" not in str(e):
            raise
        api("/repos/" + _repo() + "/forks", token, "POST", {})
        for _ in range(12):
            time.sleep(2)
            try:
                fr = api("/repos/" + fork, token)
                break
            except ValueError as err:
                if "HTTP 404" not in str(err):
                    raise
        else:
            raise ValueError("派生仓库正在创建，请稍后重试")
    if fork.lower() != _repo().lower() and (fr.get("parent") or {}).get("full_name", "").lower() != _repo().lower():
        raise ValueError("同名仓库不是目标仓库的派生仓库")
    return fork


def _upload_evidence(report, login, token):
    if not report or not report["evidence"]:
        return {}
    fork = _ensure_fork(login, token)
    _, head = _head(token)
    base = api("/repos/" + _repo() + "/git/commits/" + head, token)["tree"]["sha"]
    ref = "anifin-evidence/" + secrets.token_hex(12)
    entries, paths = [], {}
    for i, f in enumerate(report["evidence"]):
        path = ".anifin-evidence/" + ref + "/" + str(i + 1) + f["ext"]
        blob = api("/repos/" + fork + "/git/blobs", token, "POST",
                   {"content": base64.b64encode(f["raw"]).decode(), "encoding": "base64"})
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        paths[f["sha256"]] = path
    tree = api("/repos/" + fork + "/git/trees", token, "POST", {"base_tree": base, "tree": entries})
    commit = api("/repos/" + fork + "/git/commits", token, "POST",
                 {"message": "Anifin correction evidence", "tree": tree["sha"], "parents": [head]})
    api("/repos/" + fork + "/git/refs", token, "POST", {"ref": "refs/heads/" + ref, "sha": commit["sha"]})
    return {digest: "https://raw.githubusercontent.com/" + fork + "/" + commit["sha"] + "/" + path
            for digest, path in paths.items()}


def submit(uid, did, confirm=False, hashed=False):
    if confirm is not True:
        raise ValueError("请先确认提交")
    key = uid if hashed else _uid(uid)
    a = _account(uid, hashed)
    with LOCK:
        d = DRAFTS.get(str(did))
        if not d or d["uid"] != key or d["expires"] <= time.time():
            raise ValueError("草稿不存在或已过期")
        if d.get("busy"):
            raise ValueError("草稿正在提交，请勿重复操作")
        d["busy"] = True
    token = a["token"]
    try:
        if d["kind"] == "pr" and _head(token)[1] != d["head"]:
            raise ValueError("上游已有更新，请重新生成草稿")
        report = d.get("report")
        links = d.get("evidence_links")
        if links is None:
            links = _upload_evidence(report, a["login"], token) if report else {}
            with LOCK:
                d["evidence_links"] = links
        auto_ev = d.get("auto_evidence") or []
        auto_links = d.get("auto_evidence_links")
        if auto_links is None:
            auto_links = _upload_evidence({"evidence": auto_ev}, a["login"], token) if auto_ev else {}
            with LOCK:
                d["auto_evidence_links"] = auto_links
        body = _report_body(d["description"], report, d.get("files"), links)
        if auto_ev:
            shots = []
            for ev in auto_ev:
                url = auto_links.get(ev.get("sha256"), "")
                if url:
                    shots.append("![当前本地文件：" + ev.get("name", "图片") + "](" + url + ")")
            if shots:
                body = body + "\n\n## 当前本地文件截图\n" + "\n\n".join(shots)
        if d["kind"] == "issue":
            result = api("/repos/" + _repo() + "/issues", token, "POST",
                         {"title": d["title"], "body": body})
        else:
            branch, head = _head(token)
            if head != d["head"]:
                raise ValueError("上游已有更新，请重新生成草稿")
            login = a["login"]
            fork = _ensure_fork(login, token)
            tree_base = api("/repos/" + _repo() + "/git/commits/" + head, token)["tree"]["sha"]
            entries = []
            for f in d["files"]:
                blob = api("/repos/" + fork + "/git/blobs", token, "POST",
                           {"content": base64.b64encode(f["raw"]).decode(), "encoding": "base64"})
                entries.append({"path": f["path"], "mode": "100644", "type": "blob", "sha": blob["sha"]})
            tree = api("/repos/" + fork + "/git/trees", token, "POST", {"base_tree": tree_base, "tree": entries})
            commit = api("/repos/" + fork + "/git/commits", token, "POST",
                         {"message": d["title"], "tree": tree["sha"], "parents": [head]})
            ref = "anifin/" + secrets.token_hex(8)
            api("/repos/" + fork + "/git/refs", token, "POST", {"ref": "refs/heads/" + ref, "sha": commit["sha"]})
            result = api("/repos/" + _repo() + "/pulls", token, "POST",
                         {"title": d["title"], "body": body, "head": login + ":" + ref, "base": branch,
                          "draft": d.get("as_draft", False)})
        with LOCK:
            DRAFTS.pop(str(did), None)
        return {"ok": True, "url": result["html_url"], "number": result["number"]}
    finally:
        with LOCK:
            if str(did) in DRAFTS:
                DRAFTS[str(did)]["busy"] = False


def local_file(uid, wid, path, meta_dir):
    _account(uid)
    path = valid_path(path)
    import library
    import meta_layout as _ML
    w = library.get(meta_dir, str(wid))
    if not w:
        raise ValueError("作品不存在")
    rel = w.get("path") or ""
    if not path.startswith(rel + "/"):
        raise ValueError("文件不属于此作品")
    # 贡献预览只读取 upper 中指定的元数据文件。
    root = os.path.join(_ML.USER_LAYER_ROOT, str(rel).strip("/"))
    if not os.path.isdir(root):
        raise ValueError("用户可写层没有该作品元数据")
    file = Path(root) / path[len(rel) + 1:]
    try:
        file.resolve().relative_to(Path(root).resolve())
    except ValueError:
        raise ValueError("文件路径无效") from None
    if not file.is_file() or file.stat().st_size > MAX_FILE:
        raise ValueError("用户可写层文件不存在或过大")
    raw = file.read_bytes()
    if path.lower().endswith((".nfo", ".sources.json")):
        return {"ok": True, "content": raw.decode("utf-8"), "encoding": "utf-8"}
    return {"ok": True, "content": base64.b64encode(raw).decode(), "encoding": "base64"}
