#!/usr/bin/env bash
# Anifin 本地自动化测试一键入口（不依赖懒猫应用安装）
# 用法：
#   bash scripts/test_all.sh              # 全量 Python 单测 + 验收流程（默认）
#   bash scripts/test_all.sh --acceptance # 只跑追番/点播/选源/重复判断验收流程
#   bash scripts/test_all.sh --e2e        # 另跑前端 Playwright E2E（需 web/node_modules 与 Chromium）
#   bash scripts/test_all.sh --real       # 另跑真实凭证只读冒烟（需 ANIFIN_REAL_E2E=1 与凭证）
#   bash scripts/test_all.sh --all        # 全量 Python + Playwright + 真实凭证冒烟
# 环境变量：
#   ANIFIN_PYTHON / ANIFIN_NODE           指定解释器/Node 路径
#   ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH     指定 Chromium 动态库目录（默认尝试 /tmp/chromelibs）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

pick_python() {
  if [[ -n "${ANIFIN_PYTHON:-}" && -x "${ANIFIN_PYTHON}" ]]; then
    echo "$ANIFIN_PYTHON"; return
  fi
  local c
  for c in python3.12 python3 python; do
    if command -v "$c" >/dev/null 2>&1; then command -v "$c"; return; fi
  done
  if [[ -x /home/alma/.local/bin/python3.12 ]]; then
    echo /home/alma/.local/bin/python3.12; return
  fi
  echo "错误：找不到 Python 3（可设置 ANIFIN_PYTHON=/path/to/python3.12）" >&2
  exit 2
}

pick_node() {
  if [[ -n "${ANIFIN_NODE:-}" && -x "${ANIFIN_NODE}" ]]; then
    echo "$ANIFIN_NODE"; return
  fi
  if [[ -x /opt/alma-server/runtime/node ]]; then
    echo /opt/alma-server/runtime/node; return
  fi
  if command -v node >/dev/null 2>&1; then command -v node; return; fi
  echo "错误：找不到 Node（可设置 ANIFIN_NODE=/path/to/node）" >&2
  exit 2
}

PY="$(pick_python)"
NODE="$(pick_node)"

run_acceptance() {
  echo "==> 验收流程：追番/点播/选源/重复文件判断"
  "$PY" -B -m unittest tests.test_acceptance_flows -v
}

run_python_all() {
  echo "==> 全量 Python 测试"
  "$PY" -B -m unittest discover -s tests -q
}

run_playwright() {
  echo "==> 前端 Playwright E2E"
  if [[ ! -d "$ROOT/web/node_modules/@playwright/test" ]]; then
    echo "错误：缺少 web/node_modules，请先在 web/ 执行 npm ci" >&2
    exit 2
  fi
  local ld="${ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH:-}"
  if [[ -z "$ld" ]]; then
    if [[ -d /tmp/chromelibs/root/usr/lib/x86_64-linux-gnu ]]; then
      ld="/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu"
    elif [[ -d /tmp/chromelibs/usr/lib/x86_64-linux-gnu ]]; then
      ld="/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu"
    fi
  fi
  (
    cd "$ROOT/web"
    if [[ -n "$ld" ]]; then
      LD_LIBRARY_PATH="$ld${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
        "$NODE" node_modules/@playwright/test/cli.js test --reporter=line
    else
      "$NODE" node_modules/@playwright/test/cli.js test --reporter=line
    fi
  )
}

run_real() {
  echo "==> 真实凭证只读冒烟（需要 ANIFIN_REAL_E2E=1 与凭证；未提供则自动跳过）"
  ANIFIN_REAL_E2E=1 "$PY" -B -m unittest tests.test_real_credentials -v
}

MODE="python"
case "${1:-}" in
  ""|--unit|--python) MODE="python" ;;
  --acceptance)       MODE="acceptance" ;;
  --e2e|--playwright) MODE="e2e" ;;
  --real)             MODE="real" ;;
  --all)              MODE="all" ;;
  -h|--help)
    sed -n '1,16p' "$0"; exit 0 ;;
  *)
    echo "未知参数：$1（--help 查看用法）" >&2; exit 2 ;;
esac

case "$MODE" in
  python)     run_python_all ;;
  acceptance) run_acceptance ;;
  e2e)        run_playwright ;;
  real)       run_real ;;
  all)
    run_python_all
    run_playwright
    run_real
    ;;
esac
echo "==> 完成"
