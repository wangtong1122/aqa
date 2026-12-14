#!/usr/bin/env bash
# AQA v2 本地开发环境一键启停脚本（Provider Proxy :8790 + Platform API :4810 + Console Web :4811）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PID_DIR="$ROOT_DIR/.aqa/pids"
LOG_DIR="$ROOT_DIR/.aqa/logs"
mkdir -p "$PID_DIR" "$LOG_DIR"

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
      (cd "$ROOT_DIR/services/provider-proxy" && npm run build)
    fi
    start_one proxy node "$ROOT_DIR/services/provider-proxy/dist/server.js"
    start_one api uv --directory "$ROOT_DIR" run aqa serve --host 127.0.0.1 --port 4810
    if [ -d "$ROOT_DIR/web/node_modules" ]; then
      start_one web npm --prefix "$ROOT_DIR/web" run dev -- --host 127.0.0.1 --port 4811
    fi
    sleep 2
    "$0" status
    ;;
  stop)
    stop_one web
    stop_one api
    stop_one proxy
    ;;
  restart)
    "$0" stop
    "$0" start
    ;;
  status)
    for svc in proxy api web; do
      if is_running "$svc"; then
        echo "  $svc : UP (pid=$(cat "$PID_DIR/$svc.pid"))"
      else
        echo "  $svc : DOWN"
      fi
    done
    echo "  控制台: http://127.0.0.1:4811   API 文档: http://127.0.0.1:4810/api/v1/docs   Proxy: http://127.0.0.1:8790/health"
    ;;
  logs)
    tail -n 60 "$LOG_DIR"/*.log
    ;;
  *)
    echo "用法: $0 {start|stop|restart|status|logs}" >&2
    exit 1
    ;;
esac
