#!/usr/bin/env python3
"""
Manual LPK builder for LazyCat applications (V2 format).
Creates LPK tar archive from a pre-built Docker image.
No external dependencies (PyYAML) required.
"""
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import sys
import tempfile
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
OUTPUT_DIR = WORKSPACE / "release"
IMAGE_NAME = "lzcapp-chaseanime:latest"
PACKAGE = os.environ.get("ANIFIN_PACKAGE", "cloud.lazycat.app.anifin")
_GITHUB_REF = os.environ.get("GITHUB_REF", "")
_TAG_VERSION = (
    os.environ.get("GITHUB_REF_NAME", "")[1:]
    if _GITHUB_REF.startswith("refs/tags/v")
    and os.environ.get("GITHUB_REF_NAME", "").startswith("v")
    else ""
)
VERSION = os.environ.get("ANIFIN_VERSION") or _TAG_VERSION or "2.1.52"
SUBDOMAIN = os.environ.get("ANIFIN_SUBDOMAIN", "anifin")
APP_NAME = os.environ.get("ANIFIN_APP_NAME", "Anifin")
DATA_BIND = os.environ.get("ANIFIN_DATA_BIND", "/lzcapp/var/anifin")
JF_CONFIG_BIND = os.environ.get("ANIFIN_JF_CONFIG_BIND", "/lzcapp/var/jellyfin-config")
JF_CACHE_BIND = os.environ.get("ANIFIN_JF_CACHE_BIND", "/lzcapp/var/jellyfin-cache")
LPK_NAME = f"{PACKAGE}-v{VERSION}.lpk"
CONTENT_DIR = WORKSPACE / "content"
# 默认：LPK 内嵌代码镜像（不含元数据，很小）；元数据由远程 meta 服务镜像提供。
# 可选：--remote / ANIFIN_IMAGE 使用远程代码镜像（调试用）。
LEGACY_REMOTE_IMAGE = "registry.lazycat.cloud/zccrs/zccrs/anifin:c61f4b3ea063ee33"
LEGACY_META_IMAGE = "ghcr.io/zccrs/anifin-meta:latest"


def _owner_from_spec(value):
    text = str(value or "").strip().strip("/")
    if not text:
        return ""
    if text.startswith("git@"):
        rest = text.split(":", 1)[-1]
        return rest.split("/", 1)[0] if "/" in rest else ""
    if "://" in text:
        rest = text.split("://", 1)[1].split("@", 1)[-1]
        parts = rest.split("/")
        return parts[1] if len(parts) > 1 else ""
    return text.split("/", 1)[0] if "/" in text else ""


def _owner_from_image(ref):
    text = str(ref or "").strip()
    if not text:
        return ""
    text = text.split("@", 1)[0]
    last = text.rsplit("/", 1)[-1]
    if ":" in last:
        text = text[:len(text) - len(last)] + last.split(":", 1)[0]
    parts = text.split("/")
    return parts[1] if len(parts) > 2 else ""


def resolve_github_owner():
    explicit = os.environ.get("ANIFIN_GITHUB_OWNER", "").strip()
    if explicit:
        return explicit
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    if owner:
        return owner
    for key in ("ANIFIN_GITHUB_REPO", "ANIFIN_META_REPO", "GITHUB_REPOSITORY"):
        owner = _owner_from_spec(os.environ.get(key, ""))
        if owner:
            return owner
    return ""


GITHUB_OWNER = resolve_github_owner()
REMOTE_IMAGE = os.environ.get("ANIFIN_IMAGE", "").strip() or (
    f"registry.lazycat.cloud/{GITHUB_OWNER}/{GITHUB_OWNER}/anifin:c61f4b3ea063ee33"
    if GITHUB_OWNER else LEGACY_REMOTE_IMAGE)
META_IMAGE = os.environ.get("ANIFIN_META_IMAGE", "").strip() or (
    f"ghcr.io/{GITHUB_OWNER}/anifin-meta:latest"
    if GITHUB_OWNER else LEGACY_META_IMAGE)
RUNTIME_OWNER = GITHUB_OWNER or _owner_from_image(META_IMAGE) or _owner_from_image(REMOTE_IMAGE) or "anifin"
RUNTIME_CODE_REPO = os.environ.get("ANIFIN_GITHUB_REPO", "").strip()
if RUNTIME_CODE_REPO and "/" not in RUNTIME_CODE_REPO and "://" not in RUNTIME_CODE_REPO:
    RUNTIME_CODE_REPO = f"{RUNTIME_OWNER}/{RUNTIME_CODE_REPO}"
if not RUNTIME_CODE_REPO:
    RUNTIME_CODE_REPO = os.environ.get("GITHUB_REPOSITORY", "").strip() or f"{RUNTIME_OWNER}/anifin"
RUNTIME_META_REPO = os.environ.get("ANIFIN_META_REPO", "").strip()
if RUNTIME_META_REPO and "/" not in RUNTIME_META_REPO and "://" not in RUNTIME_META_REPO:
    RUNTIME_META_REPO = f"{RUNTIME_OWNER}/{RUNTIME_META_REPO}"
if not RUNTIME_META_REPO:
    RUNTIME_META_REPO = f"{RUNTIME_OWNER}/anifin-meta"

JELLYFIN_IMAGE = "registry.lazycat.cloud/zccrs/jellyfin/jellyfin:9893f6f7957cddc2"
JF_KEY = hashlib.sha256(JELLYFIN_IMAGE.encode()).hexdigest()


def run(cmd, **kwargs):
    print(f"  Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        print(f"  STDERR: {result.stderr}")
        raise RuntimeError(f"Command failed: {' '.join(cmd)}")
    return result.stdout.strip()


def to_yaml_val(val, indent=0):
    """Serialize a single YAML value."""
    p = "  " * indent
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    s = str(val)
    if "\n" in s:
        lines = s.split("\n")
        return "|\n" + "\n".join(f"{p}  {l}" for l in lines)
    if ":" in s or s.startswith((" ", "#", "'", '"')):
        return repr(s)
    return s


def to_yaml(data, indent=0):
    """Convert nested dict/list to YAML string."""
    p = "  " * indent
    lines = []
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict):
                lines.append(f"{p}{k}:")
                lines.append(to_yaml(v, indent + 1))
            elif isinstance(v, list):
                lines.append(f"{p}{k}:")
                for item in v:
                    if isinstance(item, dict):
                        lines.append(f"{p}  -")
                        for ik, iv in item.items():
                            lines.append(f"{p}    {ik}: {to_yaml_val(iv, indent + 2)}")
                    else:
                        lines.append(f"{p}  - {to_yaml_val(item, indent + 1)}")
            else:
                lines.append(f"{p}{k}: {to_yaml_val(v, indent)}")
    elif isinstance(data, list):
        for item in data:
            lines.append(f"{p}- {to_yaml_val(item, indent)}")
    return "\n".join(lines)


# ─── Steps ─────────────────────────────────────────────────────


def step_save_docker_image():
    """Save the Docker image to a temp tar file."""
    print("\n[1] Saving Docker image...")
    image_tar = tempfile.mktemp(suffix=".tar")
    run(["sudo", "docker", "save", IMAGE_NAME, "-o", image_tar])
    # Docker save with sudo creates root-owned file, make it readable
    subprocess.run(["sudo", "chmod", "644", image_tar], check=True)
    print(f"  Saved to: {image_tar}")
    return image_tar


def step_parse_docker_tar(image_tar_path):
    """Parse Docker tar and return image metadata."""
    print("\n[2] Parsing Docker tar...")
    with tarfile.open(image_tar_path, "r") as tar:
        manifests = json.loads(tar.extractfile("manifest.json").read())
        if not manifests:
            raise RuntimeError("Empty manifest in docker tar")

        m = manifests[0]
        config_path = m["Config"]
        layers = m.get("Layers", [])
        repoTags = m.get("RepoTags", [])

        config_raw = tar.extractfile(config_path).read()
        config_digest = hashlib.sha256(config_raw).hexdigest()
        config = json.loads(config_raw)
        diff_ids = config.get("rootfs", {}).get("diff_ids", [])

        print(f"  Config: {config_path}")
        print(f"  Image ID: sha256:{config_digest}")
        print(f"  Layers: {len(layers)}")
        print(f"  Tags: {repoTags}")

        return {
            "config_raw": config_raw,
            "config_digest": config_digest,
            "layers": layers,
            "diff_ids": diff_ids,
        }


def step_make_oci_layout(temp_dir, image_tar_path, info):
    """Convert Docker tar layers to OCI blobs + write index.json/manifest."""
    print("\n[3] Creating OCI layout...")
    blobs_dir = temp_dir / "images" / "blobs" / "sha256"
    blobs_dir.mkdir(parents=True)

    # Write config blob
    config = info["config_raw"]
    with open(blobs_dir / info["config_digest"], "wb") as f:
        f.write(config)

    # Extract + gzip layers
    layer_descs = []
    total_bytes = 0
    with tarfile.open(image_tar_path, "r") as tar:
        for i, (layer_path, diff_id) in enumerate(zip(info["layers"], info["diff_ids"])):
            raw = tar.extractfile(tar.getmember(layer_path)).read()
            # Docker 29 的 docker save 已是 OCI 格式：层 blob 本身就是 gzip，再压一次会 invalid tar header
            compressed = raw if raw[:2] == b"\x1f\x8b" else gzip.compress(raw)
            cd = hashlib.sha256(compressed).hexdigest()
            with open(blobs_dir / cd, "wb") as f:
                f.write(compressed)
            layer_descs.append({
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": f"sha256:{cd}",
                "size": len(compressed),
            })
            total_bytes += len(compressed)
            print(f"  Layer {i}: sha256:{cd} ({len(compressed)/1024/1024:.1f} MB)")

    # Write manifest blob
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": f"sha256:{info['config_digest']}",
            "size": len(config),
        },
        "layers": layer_descs,
    }
    manifest_raw = json.dumps(manifest, separators=(",", ":")).encode()
    man_digest = hashlib.sha256(manifest_raw).hexdigest()
    with open(blobs_dir / man_digest, "wb") as f:
        f.write(manifest_raw)
    print(f"  Manifest: sha256:{man_digest}")

    # oci-layout
    with open(temp_dir / "images" / "oci-layout", "w") as f:
        json.dump({"imageLayoutVersion": "1.0.0"}, f)

    # index.json
    index = {
        "schemaVersion": 2,
        "manifests": [{
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": f"sha256:{man_digest}",
            "size": len(manifest_raw),
        }],
    }
    with open(temp_dir / "images" / "index.json", "w") as f:
        json.dump(index, f, indent=2)

    print(f"  Total embedded: {len(layer_descs)} layers, {total_bytes/1024/1024:.1f} MB")
    return {"image_id": f"sha256:{info['config_digest']}", "layers": [d["digest"] for d in layer_descs]}


NGINX_CONF_TMPL = 'map $http_upgrade $connection_upgrade {\n    default upgrade;\n    \'\'      close;\n}\n\nserver {\n    listen 80;\n    server_name _;\n    client_max_body_size 0;\n    resolver 127.0.0.11 valid=5s ipv6=off;\n    resolver_timeout 2s;\n    set $anifin_upstream jellyfin.{pkg}.lzcapp:8787;\n\n    proxy_http_version 1.1;\n    proxy_buffering off;\n    proxy_request_buffering off;\n    proxy_read_timeout 3600s;\n    proxy_send_timeout 3600s;\n    proxy_set_header Host $host;\n    proxy_set_header Upgrade $http_upgrade;\n    proxy_set_header Connection $connection_upgrade;\n    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n    proxy_set_header X-Forwarded-Proto $scheme;\n\n    location /jellyfin/ {\n        proxy_pass http://$anifin_upstream;\n    }\n\n    location / {\n        proxy_pass http://$anifin_upstream;\n        proxy_connect_timeout 3s;\n        error_page 502 504 = @starting;\n    }\n\n    location @starting {\n        default_type text/html;\n        add_header Cache-Control "no-store" always;\n        add_header Retry-After "3" always;\n        return 503 \'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="3"><title>Anifin 正在启动</title><body style="font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:90vh"><main><h2>Anifin 正在启动</h2><p>首次启动需要准备元数据，页面会自动刷新。</p></main></body></html>\';\n    }\n}\n'

def step_prepare_content():
    """写 nginx 配置到 content 目录（全托管模式下挂载到 nginx 服务）"""
    nginx_conf = CONTENT_DIR / "nginx.conf"
    nginx_conf.write_text(NGINX_CONF_TMPL.replace("{pkg}", PACKAGE))
    print("  wrote content/nginx.conf")


def step_content_tar_gz(temp_dir):
    """Create content.tar.gz from the content directory."""
    print("\n[4] Packaging content...")
    if not CONTENT_DIR.exists():
        print("  (no content dir)")
        return
    content_tar = temp_dir / "content.tar"
    with tarfile.open(content_tar, "w") as tar:
        for f in sorted(CONTENT_DIR.iterdir()):
            tar.add(f, arcname=f.name)
    with open(content_tar, "rb") as fin:
        with gzip.open(temp_dir / "content.tar.gz", "wb") as fout:
            shutil.copyfileobj(fin, fout)
    content_tar.unlink()
    print(f"  content.tar.gz: {(temp_dir / 'content.tar.gz').stat().st_size/1024:.1f} KB")


def step_write_images_lock(temp_dir, result):
    """写入 images.lock（嵌入镜像必需）"""
    lines = ["version: 1", "images:", "  anifin:", f"    image_id: '{result['image_id']}'", "    upstream: ''", "    layers:"]
    for d in result.get("layers", []):
        lines.append(f"      - digest: '{d}'")
        lines.append("        source: embed")
    (temp_dir / "images.lock").write_text("\n".join(lines) + "\n")
    print("\n[5.5] images.lock written")


MANIFEST_TPL = """lzc-sdk-version: '0.1'
images:
  anifin: '__IMG__'
ext_config:
  enable_document_access: true
application:
  subdomain: __SUBDOMAIN__
  multi_instance: false
  gpu_accel: true
  public_path:__TEST_PUBLIC_PATH__
    - /jellyfin
    - /v/signed
    - /mcp
    - /skill
    - /api/assistant/status
  routes:
    - /=http://nginx.__PKG__.lzcapp:80/
services:
  anifin:
    image: embed:anifin@__IMG__
    entrypoint: python
    command: /app/deploy/stage_runtime.py
    environment:
      - ANIFIN_CODE_KEY=__CODE_KEY__
    binds:
      - __DATA_BIND__:/data
  jellyfin-runtime:
    image: __JF_IMAGE__
    entrypoint: /bin/sh
    command: /usr/local/share/anifin/stage-jellyfin.sh
    environment:
      - ANIFIN_JF_KEY=__JF_KEY__
    binds:
      - __DATA_BIND__:/data
      - /lzcapp/pkg/content/stage-jellyfin.sh:/usr/local/share/anifin/stage-jellyfin.sh
    healthcheck:
      disable: true
  nginx:
    image: registry.lazycat.cloud/nginx:1.27.3
    environment:
      - TZ=Asia/Shanghai
    binds:
      - /lzcapp/pkg/content/nginx.conf:/etc/nginx/conf.d/default.conf
  jellyfin:
    image: __META_IMAGE__
    runtime: sysbox-runc
    entrypoint: /bin/sh
    command: /usr/local/share/anifin/start-overlay.sh
    environment:
      - TZ=Asia/Shanghai
      - CHASEANIME_PORT=8787
      - CHASEANIME_CFG=/data/config.json
      - CHASEANIME_JELLYFIN_HINT=http://127.0.0.1:8096
      - ANIFIN_OVERLAY_REQUIRED=1
      - ANIFIN_META_ROOT=/data/meta-view
      - ANIFIN_META_ROOT_DIR=/data/meta-git
      - ANIFIN_OFFICIAL_META_ROOT=/data/meta-git/worktree
      - ANIFIN_BUILTIN_ROOT=/app/builtin_meta
      - ANIFIN_BUILTIN_VERSION=__META_KEY__
      - ANIFIN_VERSION=__VERSION__
      - ANIFIN_JF_KEY=__JF_KEY__
      - ANIFIN_CODE_KEY=__CODE_KEY__
      - ANIFIN_GITHUB_OWNER=__GITHUB_OWNER__
      - ANIFIN_GITHUB_REPO=__GITHUB_REPO__
      - ANIFIN_META_REPO=__META_REPO__
    binds:
      - __JF_CONFIG_BIND__:/config
      - __JF_CACHE_BIND__:/cache
      - __DATA_BIND__:/data
      - /lzcapp/pkg/content/start-overlay.sh:/usr/local/share/anifin/start-overlay.sh
    healthcheck:
      disable: true
"""

COMPOSE_OVERRIDE_TPL = """services:
  # The overlay supervisor and Jellyfin share this service namespace.
  jellyfin:
    devices:
      - "/dev/fuse:/dev/fuse"
"""

def _test_public_path():
    return "\n    - /" if os.environ.get("ANIFIN_TEST_PUBLIC") == "1" else ""


def step_write_manifest(temp_dir, result):
    text = (MANIFEST_TPL.replace("__IMG__", result["image_id"])
            .replace("__TEST_PUBLIC_PATH__", _test_public_path())
            .replace("__META_IMAGE__", META_IMAGE)
            .replace("__VERSION__", VERSION)
            .replace("__CODE_KEY__", hashlib.sha256(result["image_id"].encode()).hexdigest())
            .replace("__META_KEY__", hashlib.sha256(META_IMAGE.encode()).hexdigest())
            .replace("__JF_KEY__", JF_KEY)
            .replace("__JF_IMAGE__", JELLYFIN_IMAGE)
            .replace("__GITHUB_OWNER__", RUNTIME_OWNER)
            .replace("__GITHUB_REPO__", RUNTIME_CODE_REPO)
            .replace("__META_REPO__", RUNTIME_META_REPO)
            .replace("__PKG__", PACKAGE)
            .replace("__SUBDOMAIN__", SUBDOMAIN)
            .replace("__DATA_BIND__", DATA_BIND)
            .replace("__JF_CONFIG_BIND__", JF_CONFIG_BIND)
            .replace("__JF_CACHE_BIND__", JF_CACHE_BIND))
    for _ph in ("__TEST_PUBLIC_PATH__", "__META_IMAGE__", "__VERSION__",
                "__SUBDOMAIN__", "__DATA_BIND__", "__JF_CONFIG_BIND__",
                "__JF_CACHE_BIND__", "__GITHUB_OWNER__", "__GITHUB_REPO__",
                "__META_REPO__"):
        if _ph in text:
            raise RuntimeError("manifest template not fully replaced: " + _ph)
    (temp_dir / "manifest.yml").write_text(text)


def step_write_package_yml(temp_dir):
    """Write package.yml (V2: only package-level metadata, permissions, locales)."""
    print("\n[6] Writing package.yml...")
    pkg = {
        "package": PACKAGE,
        "version": VERSION,
        "name": APP_NAME,
        "description": "网盘追番/老剧自动化：扫码绑定 115/夸克、本地元数据、内置取流代理、Jellyfin 集成",
        "author": "zccrs",
        "license": "MIT",
        "homepage": "https://lazycat.cloud/",
        "min_os_version": "1.6.3",
        "locales": {
            "zh": {"name": APP_NAME, "description": "网盘追番/老剧自动化：扫码绑定 115/夸克、本地元数据、内置取流代理、Jellyfin 集成"},
            "zh-CN": {"name": APP_NAME, "description": "网盘追番/老剧自动化：扫码绑定 115/夸克、本地元数据、内置取流代理、Jellyfin 集成"},
            "en": {"name": APP_NAME.lower(), "description": "Anime following automation with cloud-drive storage, local metadata, built-in stream proxy and Jellyfin integration"},
            "en-US": {"name": APP_NAME.lower(), "description": "Anime following automation with cloud-drive storage, local metadata, built-in stream proxy and Jellyfin integration"},
        },
        "permissions": {
            "required": ["net.internet", "document.private", "lzcapp.user_delegate",
                         "compose.override", "fuse.mount"],
            "optional": ["net.lan"],
        },
    }
    text = to_yaml(pkg)
    (temp_dir / "package.yml").write_text(text)
    print(text)


def step_write_compose_override(temp_dir):
    """Write the standalone LPK compose override that grants the FUSE device."""
    (temp_dir / "compose.override.yml").write_text(COMPOSE_OVERRIDE_TPL, encoding="utf-8")
    print("  compose.override.yml: jellyfin /dev/fuse device")


def step_assemble_lpk(temp_dir):
    """Tar everything into the final LPK file."""
    print("\n[7] Assembling LPK...")
    output_dir = Path(OUTPUT_DIR)
    output_dir.mkdir(parents=True, exist_ok=True)
    lpk_path = output_dir / LPK_NAME

    with tarfile.open(lpk_path, "w") as lpk:
        for root, dirs, files in os.walk(temp_dir):
            for f in files:
                fp = Path(root) / f
                arcname = str(fp.relative_to(temp_dir))
                lpk.add(fp, arcname=arcname)
                sz = fp.stat().st_size
                hs = f"{sz/1024/1024:.1f} MB" if sz > 1e6 else f"{sz/1024:.1f} KB"
                print(f"  [{hs}] {arcname}")

    print(f"\n  ✅ LPK: {lpk_path} ({lpk_path.stat().st_size/1024/1024:.1f} MB)")


def step_verify(lpk_path):
    """Verify LPK structure."""
    print("\n[8] Verification:")
    with tarfile.open(lpk_path, "r") as lpk:
        names = lpk.getnames()
        print(f"  Entries: {len(names)}")
        for n in names:
            print(f"    {n}")


# ─── Main ──────────────────────────────────────────────────────


def step_write_exports(td):
    """导出 Skill / MCP provider（供小龙猫等 agent 原生发现）"""
    (td / "exports" / "mcp-providers" / "default").mkdir(parents=True, exist_ok=True)
    (td / "exports" / "mcp-providers" / "default" / "mcp.yml").write_text(
        "endpoint: /mcp?view=default\n", encoding="utf-8")
    (td / "exports" / "skills" / "anifin").mkdir(parents=True, exist_ok=True)
    _src = WORKSPACE / "skills" / "anifin" / "SKILL.md"
    if _src.exists():
        (td / "exports" / "skills" / "anifin" / "SKILL.md").write_text(
            _src.read_text(encoding="utf-8"), encoding="utf-8")
    print("  exports: skills/anifin + mcp-providers/default")


def step_write_manifest_remote(temp_dir):
    """写远程镜像 manifest.yml：不包含 images/embed，LPK 体积只有配置与 skill。"""
    print("\n[5] Writing manifest.yml (remote image, no embedded data)...")
    text = (MANIFEST_TPL
            .replace("__TEST_PUBLIC_PATH__", _test_public_path())
            .replace("images:\n  anifin: '__IMG__'\n", "")
            .replace("    image: embed:anifin@__IMG__", "    image: __REMOTE_IMAGE__"))
    text = (text.replace("__REMOTE_IMAGE__", REMOTE_IMAGE)
                .replace("__META_IMAGE__", META_IMAGE)
                .replace("__VERSION__", VERSION)
                .replace("__PKG__", PACKAGE)
                .replace("__CODE_KEY__", hashlib.sha256(REMOTE_IMAGE.encode()).hexdigest())
                .replace("__META_KEY__", hashlib.sha256(META_IMAGE.encode()).hexdigest())
                .replace("__JF_KEY__", JF_KEY)
                .replace("__JF_IMAGE__", JELLYFIN_IMAGE)
                .replace("__GITHUB_OWNER__", RUNTIME_OWNER)
                .replace("__GITHUB_REPO__", RUNTIME_CODE_REPO)
                .replace("__META_REPO__", RUNTIME_META_REPO)
                .replace("__SUBDOMAIN__", SUBDOMAIN)
                .replace("__DATA_BIND__", DATA_BIND)
                .replace("__JF_CONFIG_BIND__", JF_CONFIG_BIND)
                .replace("__JF_CACHE_BIND__", JF_CACHE_BIND))
    for _ph in ("__IMG__", "__REMOTE_IMAGE__", "__META_IMAGE__", "__TEST_PUBLIC_PATH__",
                "__VERSION__", "__SUBDOMAIN__", "__DATA_BIND__", "__JF_CONFIG_BIND__",
                "__JF_CACHE_BIND__", "__GITHUB_OWNER__", "__GITHUB_REPO__",
                "__META_REPO__"):
        if _ph in text:
            raise RuntimeError("remote manifest template not fully replaced: " + _ph)
    (temp_dir / "manifest.yml").write_text(text)
    print(text)


def build_remote():
    print("\n  mode: remote code image (--remote)")
    print(f"  remote image: {REMOTE_IMAGE}")
    with tempfile.TemporaryDirectory(prefix="lpk-") as tmp:
        td = Path(tmp)
        step_prepare_content()
        step_content_tar_gz(td)
        shutil.copyfile(WORKSPACE / "icon.png", td / "icon.png")
        step_write_exports(td)
        step_write_manifest_remote(td)
        step_write_package_yml(td)
        step_write_compose_override(td)
        step_assemble_lpk(td)
    lpk = OUTPUT_DIR / LPK_NAME
    step_verify(lpk)
    return lpk


def build_embedded():
    print("\n  mode: embedded code image (default, small; metadata via remote meta service)")
    image_tar = step_save_docker_image()
    try:
        info = step_parse_docker_tar(image_tar)
        with tempfile.TemporaryDirectory(prefix="lpk-") as tmp:
            td = Path(tmp)
            result = step_make_oci_layout(td, image_tar, info)
            step_prepare_content()
            step_content_tar_gz(td)
            shutil.copyfile(WORKSPACE / "icon.png", td / "icon.png")
            step_write_images_lock(td, result)
            step_write_exports(td)
            step_write_manifest(td, result)
            step_write_package_yml(td)
            step_write_compose_override(td)
            step_assemble_lpk(td)
        lpk = OUTPUT_DIR / LPK_NAME
        step_verify(lpk)
        return lpk
    finally:
        if os.path.exists(image_tar):
            subprocess.run(["sudo", "rm", "-f", image_tar], check=False)


def main():
    print("=" * 56)
    print(f"  LPK Builder: {PACKAGE} v{VERSION}")
    print("=" * 56)
    if "--remote" in sys.argv[1:]:
        lpk = build_remote()
    else:
        lpk = build_embedded()
    print("\n" + "=" * 56)
    print(f"  ✅ COMPLETE: {lpk}")
    print("=" * 56)


if __name__ == "__main__":
    main()
