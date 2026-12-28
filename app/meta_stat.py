"""Parse ``*.anifin-stat`` image sidecars and map virtual image names."""
from __future__ import annotations

import json
import os
import re

STAT_SUFFIX = ".anifin-stat"
DEFAULT_MODE = 0o644
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MEDIA_REPO_RE = re.compile(r"^anifin-media-(?:\d{4}|common)$")


def split_repo_path(path):
    """Return (media repo prefix or empty, repository relative path)."""
    text = normalize_rel(path)
    repo, sep, rel = text.partition("/")
    if sep and _MEDIA_REPO_RE.fullmatch(repo):
        return repo, rel
    return "", text


def is_stat_name(name):
    text = str(name or "")
    return text.endswith(STAT_SUFFIX) and len(text) > len(STAT_SUFFIX)


def is_sha256(value):
    return bool(_SHA_RE.match(str(value or "")))


def virtual_name(name):
    return str(name)[:-len(STAT_SUFFIX)] if is_stat_name(name) else ""


def stat_name(rel):
    text = str(rel or "")
    return text if is_stat_name(text) else text + STAT_SUFFIX


def normalize_rel(rel):
    text = str(rel or "").replace("\\", "/").strip()
    if text.startswith("/"):
        raise ValueError("absolute path")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text:
        raise ValueError("empty relative path")
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or part.startswith("/"):
            raise ValueError("invalid relative path")
        parts.append(part)
    if not parts:
        raise ValueError("empty relative path")
    return "/".join(parts)


def _int_value(value, *, minimum=0):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
    else:
        return None
    return n if n >= minimum else None


def _mtime_value(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        n = float(value)
    elif isinstance(value, str):
        try:
            n = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return n if n >= 0 else None


def parse_stat_bytes(raw):
    """Parse sidecar bytes into a normalized dict; returns None when invalid."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        data = json.loads(text)
    except (ValueError, UnicodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        path = normalize_rel(data.get("path"))
    except ValueError:
        return None
    media_repo, media_path = split_repo_path(path)
    size = _int_value(data.get("size"), minimum=0)
    mtime = _mtime_value(data.get("mtime"))
    mode = _int_value(data.get("mode"), minimum=0)
    if size is None or mtime is None:
        return None
    if mode is None or mode > 0o7777:
        mode = DEFAULT_MODE
    sha = str(data.get("sha256") or "").strip().lower()
    if sha and not _SHA_RE.match(sha):
        return None
    content_type = str(data.get("content_type") or "").strip()
    return {
        "app": str(data.get("app") or "anifin"),
        "kind": str(data.get("kind") or "stat"),
        "schema": data.get("schema") or 1,
        "path": path,
        "media_repo": media_repo,
        "media_path": media_path,
        "size": size,
        "mtime": mtime,
        "mode": mode,
        "sha256": sha,
        "content_type": content_type,
    }


def parse_stat_file(path):
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    return parse_stat_bytes(raw)


def read_stat_for(root, virtual_rel):
    """Read the sidecar for ``root/<virtual_rel>`` and verify its embedded path."""
    try:
        rel = normalize_rel(virtual_rel)
    except ValueError:
        return None
    sidecar = os.path.join(str(root), *rel.split("/")) + STAT_SUFFIX
    doc = parse_stat_file(sidecar)
    if not doc or doc.get("media_path") != rel:
        return None
    return doc


def visible_names(names):
    """Map sidecar names to virtual image names, hiding the sidecars themselves."""
    real, virtual = set(), []
    for name in names:
        text = str(name or "")
        if not text or text in (".", ".."):
            continue
        if is_stat_name(text):
            vname = virtual_name(text)
            if vname and vname not in real and vname not in virtual:
                virtual.append(vname)
        else:
            if text not in real:
                real.add(text)
    out = list(real)
    for name in virtual:
        if name not in real:
            out.append(name)
    return out
