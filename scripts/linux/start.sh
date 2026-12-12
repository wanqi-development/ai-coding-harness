#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/_common.sh"

preflight_backend
preflight_frontend
check_port "${BACKEND_PORT}" "后端"
check_port "${FRONTEND_PORT}" "前端"

echo "[1/3] 启动 Agent worker ..."
HARNESS_SKIP_PREFLIGHT=1 bash "${SCRIPT_DIR}/start-worker.sh" &
WORKER_PID=$!
BACKEND_PID=
FRONTEND_PID=
cleanup() {
  local pid
  for pid in "${WORKER_PID}" "${BACKEND_PID}" "${FRONTEND_PID}"; do
    [ -z "${pid}" ] || kill "${pid}" 2>/dev/null || true
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "[2/3] 启动后端 http://${BACKEND_HOST}:${BACKEND_PORT} ..."
HARNESS_SKIP_PORT_CHECK=1 HARNESS_SKIP_PREFLIGHT=1 \
  bash "${SCRIPT_DIR}/start-backend.sh" &
BACKEND_PID=$!

echo "      等待后端就绪（最多 30 秒）..."
if wait_http "${BACKEND_HOST}" "${BACKEND_PORT}" /health 30; then
  echo "后端就绪。"
else
  echo "[错误] Gateway 未就绪；请检查后台报错。" >&2
  exit 1
fi

if ! kill -0 "${WORKER_PID}" 2>/dev/null; then
  echo "[错误] Agent Worker 已退出；请检查后台报错。" >&2
  exit 1
fi

echo "[3/3] 启动前端 ${FRONTEND_URL} ..."
HARNESS_SKIP_PORT_CHECK=1 HARNESS_SKIP_PREFLIGHT=1 \
  bash "${SCRIPT_DIR}/start-frontend.sh" &
FRONTEND_PID=$!
wait -n "${BACKEND_PID}" "${WORKER_PID}" "${FRONTEND_PID}"
