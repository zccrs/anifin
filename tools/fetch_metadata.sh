#!/usr/bin/env bash
# 拉取 Anifin 内置媒体元数据（独立仓库 zccrs/anifin-meta）到 builtin_meta/
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -d builtin_meta ]; then
  echo "builtin_meta/ already exists; remove it first if you need a clean fetch" >&2
  exit 1
fi
git clone --depth 1 https://github.com/zccrs/anifin-meta.git builtin_meta
