"""Integration test for an isolated, disposable Jellyfin server."""
import os
import sys
import time
from pathlib import Path

os.environ["ANIFIN_META_ROOT"] = "/testvol/meta"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import jelly
import jf_libraries

url = "http://127.0.0.1:8096"
assert jelly.setup_wizard(url, admin_name="testadmin", admin_password="test-only-password")["ok"]
auth = jelly.authenticate(url, "testadmin", "test-only-password")
assert auth["ok"], auth
key = auth["token"]
for cat in ("动漫", "电影", "电视剧"):
    (Path("/testvol/user") / cat).mkdir(parents=True)
for q in ("2024年-冬季番", "2024年-秋季番"):
    (Path("/testvol/meta/动漫") / q / "测试作品").mkdir(parents=True)
assert jelly.book_library(url, key, "Anifin·我的追番", ["/testvol/user/动漫"])["ok"]
assert jelly.book_library(url, key, "Anifin·追番", [
    "/testvol/meta/动漫/2024年-冬季番", "/testvol/meta/动漫/2024年-秋季番"])["ok"]
result = jf_libraries.sync(url, key, "/testvol/user")
print("sync", result["names"], flush=True)
_, libs = jelly._req(url + "/Library/VirtualFolders", key)
assert set(result["names"]).issubset({x["Name"] for x in libs})
assert "Anifin·追番" not in {x["Name"] for x in libs}
uid = auth["userId"]
for _ in range(30):
    _, views = jelly._req(url + "/Users/" + uid + "/Views", key)
    names = [x["Name"] for x in views.get("Items") or []]
    if all(n in names for n in result["names"]) and "Anifin·追番" not in names:
        break
    time.sleep(2)
assert [n for n in names if n in result["names"]] == result["names"], names
assert "Anifin·追番" not in names, names
print("Jellyfin actual views ordered", names, flush=True)
# Repeated synchronization should keep the same libraries.
ids = {x["Name"]: x.get("ItemId") for x in libs}
jf_libraries.sync(url, key, "/testvol/user")
_, again = jelly._req(url + "/Library/VirtualFolders", key)
assert ids == {x["Name"]: x.get("ItemId") for x in again}
print("idempotent", flush=True)
Path("/testvol/user/动漫/2024年-冬季番").mkdir()
import shutil
shutil.rmtree("/testvol/meta/动漫/2024年-冬季番")
jf_libraries.sync(url, key, "/testvol/user")
_, updated = jelly._req(url + "/Library/VirtualFolders", key)
assert "2024年-冬季番" not in {x["Name"] for x in updated}
assert next(x for x in updated if x["Name"] == "动漫")["Locations"] == ["/testvol/user/动漫/2024年-冬季番"]
print("path update and quarter removal verified", flush=True)
