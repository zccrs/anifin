"""Run only in an isolated Linux sysbox container with /testvol on a disposable volume."""
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

base = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(base / "app"), str(base / "deploy")]
import overlay_supervisor as ov
import seasons

vol = Path("/testvol")
lower = Path("/app/builtin_meta")
view = vol / "view"
quarter = "2024年-冬季番"


def manifest(root):
    result = {}
    for d, dirs, files in os.walk(root):
        for n in files:
            p = Path(d) / n
            result[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def check_real(phase):
    source = lower / "动漫" / quarter
    assert source.is_dir()
    original = manifest(source)
    assert original
    ov.mount_overlay(str(lower), str(vol / "upper"), str(vol / "work"), str(view))
    try:
        target = view / "动漫" / quarter
        with patch.object(seasons, "META_ROOT", str(view)):
            if phase == "before":
                assert manifest(target) == original
                seasons.remove_quarter("", quarter, log=lambda _: None)
                assert not target.exists()
                with patch.object(seasons.bgm, "season_subjects", return_value=[]), \
                     patch.object(seasons.ML, "BUILTIN_ROOT", str(lower)):
                    seasons.add_quarter("", 2024, "冬季番", log=lambda _: None)
                assert manifest(target) == original, "restored files differ"
                # Exercise copy-up and whiteouts on another built-in quarter.
                other = view / "动漫" / "2024年-春季番"
                files = sorted(p for p in other.rglob("*") if p.is_file() and not p.is_symlink())
                edit, remove = files[:2]
                edit.write_bytes(b"user override")
                remove.unlink()
                (vol / "state.json").write_text(json.dumps({
                    "edit": str(edit.relative_to(view)), "remove": str(remove.relative_to(view)),
                    "count": len(original)}))
                (vol / "user_meta").mkdir()
                (vol / "user_meta" / "user.nfo").write_text("user data")
                ov.preserve_server_id(vol / "jellyfin-config", vol)
            else:
                state = json.loads((vol / "state.json").read_text())
                assert manifest(target) == original
                assert (view / state["edit"]).read_bytes() == b"user override"
                assert not (view / state["remove"]).exists()
                assert (vol / "user_meta" / "user.nfo").read_text() == "user data"
                identity = ov.preserve_server_id(vol / "jellyfin-config", vol)
                assert identity == (vol / ".jellyfin-server-id").read_text()
        print("real overlay", phase, "quarter files", len(original), flush=True)
    finally:
        ov.unmount(view)
        ov.unmount(lower)


def check_update():
    # A new lower layer retains user modifications/deletions in the old upper.
    one, two = vol / "lower1", vol / "lower2"
    for d in (one, two):
        d.mkdir()
        (d / "modified").write_text("built-in")
        (d / "deleted").write_text("built-in")
        (d / "unchanged").write_text("v1" if d == one else "v2")
    (two / "new").write_text("new")
    ov.mount_overlay(str(one), str(vol / "u2"), str(vol / "w2"), str(view))
    try:
        (view / "modified").write_text("user")
        (view / "deleted").unlink()
    finally:
        ov.unmount(view)
        ov.unmount(one)
    ov.mount_overlay(str(two), str(vol / "u2"), str(vol / "w2"), str(view))
    try:
        assert (view / "modified").read_text() == "user"
        assert not (view / "deleted").exists()
        assert (view / "unchanged").read_text() == "v2"
        assert (view / "new").read_text() == "new"
    finally:
        ov.unmount(view)
        ov.unmount(two)
    print("lower update preserved upper changes", flush=True)


if __name__ == "__main__":
    check_real(sys.argv[1])
    if sys.argv[1] == "after":
        check_update()
