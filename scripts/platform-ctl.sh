#!/usr/bin/env bash
# AQA v2 本地开发环境一键启停脚本（Provider Proxy :8790 + Platform API :4810 + Worker + Scheduler + Console Web :4811）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SELF="$ROOT_DIR/scripts/platform-ctl.sh"
PID_DIR="$ROOT_DIR/.aqa/pids"
LOG_DIR="$ROOT_DIR/.aqa/logs"
mkdir -p "$PID_DIR" "$LOG_DIR"
cd "$ROOT_DIR"

load_env() {
  if [ -f "$ROOT_DIR/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "$ROOT_DIR/.env"
    set +a
  fi
}

is_running() {
  local pid_file="$PID_DIR/$1.pid"
  [ -f "$pid_file" ] && kill -0 "$(cat "$pid_file")" 2>/dev/null
}

start_one() {
  local name="$1"; shift
  if is_running "$name"; then
    echo "[$name] 已在运行 (pid=$(cat "$PID_DIR/$name.pid"))"
    return
  fi
  python3 - "$LOG_DIR/$name.log" "$PID_DIR/$name.pid" "$@" <<'PY'
import os, subprocess, sys
log_path, pid_path, *cmd = sys.argv[1:]
with open(os.devnull, "rb") as devnull, open(log_path, "ab") as log:
    proc = subprocess.Popen(cmd, stdin=devnull, stdout=log, stderr=log, start_new_session=True, close_fds=True)
with open(pid_path, "w", encoding="utf-8") as fh:
    fh.write(str(proc.pid))
PY
  echo "[$name] 已启动 (pid=$(cat "$PID_DIR/$name.pid"), log=$LOG_DIR/$name.log)"
}

stop_one() {
  local name="$1"
  local pid_file="$PID_DIR/$name.pid"
  if is_running "$name"; then
    local pid
    pid="$(cat "$pid_file")"
    kill -TERM -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    # 等待进程真正退出，避免 restart 时旧进程仍占用 4810/8790 端口
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.5
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL -"$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$pid_file"
    echo "[$name] 已停止"
  else
    rm -f "$pid_file"
    echo "[$name] 未运行"
  fi
}

case "${1:-status}" in
  start)
    load_env
    if [ ! -f "$ROOT_DIR/services/provider-proxy/dist/server.js" ]; then
      (cd "$ROOT_DIR/services/provider-proxy" && "${NPM_BIN:-npm}" run build)
    fi
    start_one proxy "${NODE_BIN:-node}" "$ROOT_DIR/services/provider-proxy/dist/server.js"
    if { [ "${AQA_OFFLINE:-0}" = "1" ] || ! command -v uv >/dev/null 2>&1; } && [ -x "$ROOT_DIR/.venv/bin/python" ]; then
      python_cmd=(env PYTHONPATH="$ROOT_DIR/src" "$ROOT_DIR/.venv/bin/python")
    else
      python_cmd=(uv --directory "$ROOT_DIR" run python)
    fi
    start_one api "${python_cmd[@]}" -m aqa.cli serve --host 127.0.0.1 --port 4810
    start_one worker "${python_cmd[@]}" -m aqa.coordination.service worker
    start_one scheduler "${python_cmd[@]}" -m aqa.coordination.service scheduler
    if [ "${AQA_ENABLE_WEB_DEV:-1}" = "1" ] && [ -d "$ROOT_DIR/web/node_modules" ]; then
      start_one web "${NPM_BIN:-npm}" --prefix "$ROOT_DIR/web" run dev -- --host 127.0.0.1 --port 4811
    fi
    # 等待 API 真正可用（表结构需提前手动初始化，启动仅做连接池与默认账号/基线补齐）
    for _ in $(seq 1 30); do
      if curl -sS --max-time 1 http://127.0.0.1:4810/api/v1/health >/dev/null 2>&1; then
        break
      fi
      sleep 0.5
    done
    "$SELF" status
    ;;
  stop)
    stop_one web
    stop_one api
    stop_one scheduler
    stop_one worker
    stop_one proxy
    ;;
  restart)
    "$SELF" stop
    "$SELF" start
    ;;
  status)
    for svc in proxy api worker scheduler web; do
      if is_running "$svc"; then
        echo "  $svc : UP (pid=$(cat "$PID_DIR/$svc.pid"))"
      elif [ "$svc" = "web" ] && [ -f "$ROOT_DIR/web/dist/index.html" ]; then
        echo "  web : STATIC (web/dist 由 API :4810 托管)"
      else
        echo "  $svc : DOWN"
      fi
    done
    echo "  控制台: http://127.0.0.1:4811（开发）/ http://127.0.0.1:4810（静态托管）"
    echo "  API 文档: http://127.0.0.1:4810/api/v1/docs   Proxy: http://127.0.0.1:8790/health"
    ;;
  logs)
    tail -n 60 "$LOG_DIR"/*.log
    ;;
  *)
    echo "用法: $0 {start|stop|restart|status|logs}" >&2
    exit 1
    ;;
esac
