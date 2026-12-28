#!/usr/bin/env bash
# 拉取 Anifin 内置媒体元数据（独立仓库，代码仓库以 submodule 引用）
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f builtin_meta/catalog.json.gz ]; then
  echo "builtin_meta/ already present"
  exit 0
fi
if [ -f .gitmodules ]; then
  git submodule update --init --depth 1 builtin_meta
else
  OWNER="${ANIFIN_GITHUB_OWNER:-}"
  if [ -z "$OWNER" ]; then
    ORIGIN=$(git remote get-url origin 2>/dev/null || true)
    OWNER=$(printf '%s\n' "$ORIGIN" | sed -n 's#.*github\.com[:/]\([^/]*\)/.*#\1#p')
  fi
  OWNER="${OWNER:-anifin}"
  git clone --depth 1 "https://github.com/${OWNER}/anifin-meta.git" builtin_meta
fi
