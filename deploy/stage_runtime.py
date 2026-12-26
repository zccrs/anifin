"""Stage the small embedded code image for the shared Jellyfin mount namespace."""
import os
import shutil
import time
from pathlib import Path

key = os.environ["ANIFIN_CODE_KEY"]
if not key.isalnum():
    raise ValueError("invalid code key")
base = Path("/data/.anifin-runtime")
base.mkdir(parents=True, exist_ok=True)
dest = base / key
if not (dest / ".ready").is_file():
    tmp = base / (key + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    shutil.copytree("/usr/local", tmp / "python", symlinks=True)
    shutil.copytree("/app/app", tmp / "app", symlinks=True)
    shutil.copytree("/app/skills", tmp / "skills", symlinks=True)
    shutil.copytree("/app/deploy", tmp / "deploy", symlinks=True)
    shutil.copytree("/app/meta_git", tmp / "meta_git", symlinks=True)
    (tmp / ".ready").touch()
    if dest.exists():
        raise RuntimeError("incomplete runtime directory exists: " + str(dest))
    tmp.rename(dest)
# 运行代码是历史版本的完整副本（约 146MB）；只保留当前版本，避免每次升级堆积几十 GB。
for old in base.iterdir():
    if old.name == key:
        continue
    try:
        if old.is_dir():
            shutil.rmtree(old)
        else:
            old.unlink()
    except OSError:
        pass
while True:
    time.sleep(3600)
