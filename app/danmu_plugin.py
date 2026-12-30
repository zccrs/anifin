"""Install and configure Jellyfin.Plugin.Danmu for the embedded Jellyfin."""
import hashlib
import io
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


PLUGIN_GUID = "5B39DA44-5314-4940-8E26-54C821C17F86"
PLUGIN_VERSION = "2.8.0.0"
PLUGIN_DIR_NAME = "Danmu_" + PLUGIN_VERSION
PLUGIN_DLL = "Jellyfin.Plugin.Danmu.dll"
PLUGIN_URL = ("https://github.com/cxfksword/jellyfin-plugin-danmu/releases/download/"
              "v2.8.0/danmu_2.8.0.0.zip")
PLUGIN_MD5 = "8498d9a1ed6cdfe27b94d78e77d2752b"
CONFIG_NAME = "Jellyfin.Plugin.Danmu.xml"
MAX_PLUGIN_BYTES = 16 * 1024 * 1024
DEFAULT_SERVER_URL = "https://danmu-api.zccrs.heiyu.space"


def validate_settings(value):
    if not isinstance(value, dict):
        raise ValueError("无效的弹幕设置")
    enabled = value.get("enabled") is True
    server_url = str(value.get("server_url") or DEFAULT_SERVER_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(server_url)
    if (parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment
            or any(c.isspace() for c in server_url)):
        raise ValueError("danmu_api 地址需为有效的 http(s):// 地址，不能带查询参数或片段")
    if len(server_url) > 500:
        raise ValueError("danmu_api 地址过长")
    platforms = str(value.get("allowed_platforms") or "").strip().lower()
    if platforms and (len(platforms) > 500 or not re.fullmatch(r"[a-z0-9_-]+(?:\s*,\s*[a-z0-9_-]+)*", platforms)):
        raise ValueError("平台限制请填写逗号分隔的平台 ID")
    platforms = ",".join(x.strip() for x in platforms.split(",") if x.strip())
    return {"enabled": enabled, "server_url": server_url, "allowed_platforms": platforms}


def _atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _metadata():
    return {
        "category": "Metadata",
        "description": "Jellyfin 弹幕自动下载插件",
        "name": "Danmu",
        "owner": "cxfksword",
        "version": PLUGIN_VERSION,
        "status": "Active",
        "autoUpdate": False,
        "targetAbi": "10.11.0.0",
        "sourceUrl": "https://github.com/cxfksword/jellyfin-plugin-danmu",
        "timestamp": "2026-09-11T04:11:53Z",
        "guid": PLUGIN_GUID,
    }


def _install(plugins_dir):
    plugin_dir = Path(plugins_dir) / PLUGIN_DIR_NAME
    dll_path = plugin_dir / PLUGIN_DLL
    meta_path = plugin_dir / "meta.json"
    if dll_path.is_file() and meta_path.is_file():
        return False
    request = urllib.request.Request(PLUGIN_URL, headers={"User-Agent": "Anifin/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        archive = response.read(MAX_PLUGIN_BYTES + 1)
    if len(archive) > MAX_PLUGIN_BYTES or hashlib.md5(archive).hexdigest() != PLUGIN_MD5:
        raise RuntimeError("Danmu 插件包校验失败")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            info = bundle.getinfo(PLUGIN_DLL)
            if info.file_size > MAX_PLUGIN_BYTES:
                raise RuntimeError("Danmu 插件 DLL 超过大小限制")
            dll = bundle.read(info)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise RuntimeError("Danmu 插件包格式无效") from exc
    if not dll:
        raise RuntimeError("Danmu 插件 DLL 为空")
    plugin_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(dll_path, dll)
    _atomic_write(meta_path, (json.dumps(_metadata(), ensure_ascii=False, indent=2) + "\n").encode())
    return True


def _set_text(parent, tag, value):
    node = parent.find(tag)
    if node is None:
        node = ET.SubElement(parent, tag)
    node.text = str(value)
    return node


def _ordered_child(parent, tag, order):
    node = parent.find(tag)
    if node is not None:
        return node
    node = ET.Element(tag)
    rank = order.index(tag)
    for index, current in enumerate(list(parent)):
        if current.tag in order and order.index(current.tag) > rank:
            parent.insert(index, node)
            return node
    parent.append(node)
    return node


def _configure(config_path, settings):
    config_path = Path(config_path)
    previous = config_path.read_bytes() if config_path.is_file() else b""
    if previous:
        try:
            root = ET.fromstring(previous)
        except ET.ParseError as exc:
            raise RuntimeError("Danmu 插件 XML 配置无法解析") from exc
    else:
        root = ET.Element("PluginConfiguration")
    config_order = ["ToAss", "AssFont", "AssFontSize", "AssLineCount", "AssSpeed",
                    "AssRemoveEmoji", "DanmuDiskCooldownHours", "DownloadOption",
                    "AssTextOpacity", "Dandan", "DanmuApi", "Scrapers"]
    download = _ordered_child(root, "DownloadOption", config_order)
    api = _ordered_child(root, "DanmuApi", config_order)
    _set_text(api, "ServerUrl", settings["server_url"])
    _set_text(api, "AllowedPlatforms", settings["allowed_platforms"])
    if api.find("AllowedSources") is None:
        _set_text(api, "AllowedSources", "")
    scrapers = _ordered_child(root, "Scrapers", config_order)
    scraper = next((x for x in scrapers.findall("Scraper") if x.findtext("Name") == "弹幕API"), None)
    if scraper is None:
        scraper = ET.SubElement(scrapers, "Scraper")
    _set_text(scraper, "Enable", "true" if settings["enabled"] else "false")
    _set_text(scraper, "Name", "弹幕API")
    # 弹幕改为播放时按需下载：关闭扫描/元数据更新触发的自动下载，
    # 播放请求由代理层 danmu_refresh 触发单集 ForceSingle 刷新。
    _set_text(download, "EnableAutoDownload", "false")
    if download.find("EnableEpisodeCountSame") is None:
        _set_text(download, "EnableEpisodeCountSame", "true")
    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if content != previous:
        _atomic_write(config_path, content)
        return True
    return False


def sync(settings, plugins_dir, config_path):
    """Install when enabled, then update the plugin XML; return restart status."""
    settings = validate_settings(settings)
    plugins_dir = Path(plugins_dir)
    plugin_dir = plugins_dir / PLUGIN_DIR_NAME
    if settings["enabled"]:
        installed = _install(plugins_dir)
    else:
        installed = False
    if not plugin_dir.is_dir():
        return {"ok": True, "installed": False, "changed": False}
    configured = _configure(config_path, settings)
    return {"ok": True, "installed": installed, "changed": installed or configured}


def sync_embedded(settings, data_dir="/config", marker="/data/.anifin-overlay/danmu-restart"):
    if not os.environ.get("CHASEANIME_JELLYFIN_HINT"):
        return {"ok": True, "embedded": False, "changed": False}
    result = sync(settings, Path(data_dir) / "plugins", Path(data_dir) / "plugins/configurations" / CONFIG_NAME)
    if result["changed"]:
        path = Path(marker)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, str(time.time_ns()).encode())
    result["embedded"] = True
    return result


def sync_from_config(config_path="/data/config.json", data_dir="/config"):
    try:
        cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    settings = cfg.get("danmu") or {}
    return sync(settings, Path(data_dir) / "plugins",
                Path(data_dir) / "plugins/configurations" / CONFIG_NAME)
