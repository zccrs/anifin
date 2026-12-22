"""Read per-episode danmaku sidecars from a resolved work directory."""
import json
import re
from pathlib import Path

MAX_BYTES = 32 * 1024 * 1024
NAME = re.compile(r".+ - S(\d+)E(\d+)\.danmaku\.json$", re.I)


def files(root):
    """Return only unambiguous, contained sidecars with matching season names."""
    if not root:
        return {}
    root = Path(root).resolve()
    found = {}
    try:
        for season in root.iterdir():
            match = re.fullmatch(r"Season (\d+)", season.name)
            if not match or season.is_symlink() or not season.is_dir():
                continue
            for path in season.iterdir():
                m = NAME.fullmatch(path.name)
                if (not m or int(m[1]) != int(match[1]) or path.is_symlink()
                        or not path.is_file() or not path.resolve().is_relative_to(root)):
                    continue
                key = (int(m[1]), int(m[2]))
                found[key] = path if key not in found else None
    except OSError:
        return {}
    return {key: path for key, path in found.items() if path is not None}


def read(root, work_id, season, episode):
    path = files(root).get((season, episode))
    if not path:
        return None
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None
        obj = json.loads(data)
        ep = obj.get("episode")
        if not isinstance(ep, dict):
            ep = obj
        if (obj.get("schema") != 1 or str(obj.get("work_id")) != str(work_id)
                or ep.get("season") != season or ep.get("episode") != episode
                or ep.get("format") not in ("xml", "json")
                or not isinstance(ep.get("data"), str if ep["format"] == "xml" else (list, dict))):
            return None
        return obj
    except (OSError, ValueError, TypeError, AttributeError):
        return None
