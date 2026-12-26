#!/usr/bin/env bash
# 本地开发启动 Vite：/api 默认代理到本地后端 http://127.0.0.1:8766（先另开终端运行 python app.py）。
# 后端地址用 VITE_API_TARGET 覆盖，前端端口用 STOCK_AGENT_DEV_PORT 覆盖。
set -euo pipefail

DEV_PORT="${STOCK_AGENT_DEV_PORT:-5173}"

if lsof -nP -tiTCP:"${DEV_PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "端口 ${DEV_PORT} 已被占用，请先停掉占用进程：$(lsof -nP -tiTCP:"${DEV_PORT}" -sTCP:LISTEN | tr '\n' ' ')" >&2
  exit 1
fi

exec npx vite --port "${DEV_PORT}" --strictPort "$@"
