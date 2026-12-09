#!/usr/bin/env bash
# ==============================================================================
# Autonomous QA Platform (AQA) — Detached Service Lifecycle Manager
# ==============================================================================
# Manages the 4 isolated AQA runtime services (never touching target SUT ports):
#   - aqa-postgres (Docker) : 127.0.0.1:5438
#   - aqa-redis    (Docker) : 127.0.0.1:6388
#   - platform-api (Node)   : http://127.0.0.1:4800/api/v1/health
#   - console-web  (Vite)   : http://127.0.0.1:4801/
#
# WHY Node child_process.spawn({ detached: true }) instead of `nohup ... &`:
#   On macOS (and under agent/worker subshells), `nohup cmd &` keeps the child
#   in the spawning process group/session so shell teardown sends SIGHUP/SIGTERM
#   and kills :4800/:4801. Using Node's `spawn(..., { detached: true })` invokes
#   `setsid()` to create an independent OS session completely immune to parent
#   shell termination, while writing the real session-leader PID to `.artifacts/pids`.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QAQ_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$QAQ_ROOT/infrastructure/docker/docker-compose.yml"
PID_DIR="$QAQ_ROOT/.artifacts/pids"
LOG_DIR="$QAQ_ROOT/.artifacts/logs"

API_HOST="${AQA_API_HOST:-127.0.0.1}"
API_PORT="${AQA_API_PORT:-4800}"
WEB_HOST="${AQA_WEB_HOST:-127.0.0.1}"
WEB_PORT="${AQA_WEB_PORT:-4801}"
PG_PORT="${AQA_PG_PORT:-5438}"
REDIS_PORT="${AQA_REDIS_PORT:-6388}"

API_HEALTH_URL="http://${API_HOST}:${API_PORT}/api/v1/health"
WEB_HEALTH_URL="http://${WEB_HOST}:${WEB_PORT}/"

API_PID_FILE="$PID_DIR/platform-api.pid"
WEB_PID_FILE="$PID_DIR/console-web.pid"
API_LOG_FILE="$LOG_DIR/platform-api.log"
WEB_LOG_FILE="$LOG_DIR/console-web.log"

mkdir -p "$PID_DIR" "$LOG_DIR"

# ------------------------------------------------------------------------------
# Low-level TCP / HTTP health probes (pure Node/curl, zero external deps)
# ------------------------------------------------------------------------------
check_tcp_port() {
  local host="$1"
  local port="$2"
  node -e '
    const net = require("net");
    const socket = net.createConnection({ host: process.argv[1], port: Number(process.argv[2]) });
    const timer = setTimeout(() => { socket.destroy(); process.exit(1); }, 1500);
    socket.on("connect", () => { clearTimeout(timer); socket.destroy(); process.exit(0); });
    socket.on("error", () => { clearTimeout(timer); process.exit(1); });
  ' "$host" "$port" >/dev/null 2>&1
}

check_http_200() {
  local url="$1"
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$url" 2>/dev/null || true)"
  [[ "$code" == "200" ]]
}

wait_for_http_200() {
  local name="$1"
  local url="$2"
  local timeout_sec="${3:-25}"
  local elapsed=0

  while (( elapsed < timeout_sec )); do
    if check_http_200 "$url"; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done

  echo "[platform-ctl] ERROR: ${name} did not return HTTP 200 at ${url} within ${timeout_sec}s" >&2
  return 1
}

wait_for_tcp_port() {
  local name="$1"
  local host="$2"
  local port="$3"
  local timeout_sec="${4:-20}"
  local elapsed=0

  while (( elapsed < timeout_sec )); do
    if check_tcp_port "$host" "$port"; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done

  echo "[platform-ctl] ERROR: ${name} (${host}:${port}) was not reachable within ${timeout_sec}s" >&2
  return 1
}

# ------------------------------------------------------------------------------
# Detached setsid spawner via Node child_process
# ------------------------------------------------------------------------------
spawn_detached() {
  local cmd="$1"
  local args_json="$2"
  local cwd="$3"
  local log_file="$4"
  local pid_file="$5"

  node -e '
    const fs = require("fs");
    const { spawn } = require("child_process");
    const [cmd, argsJson, cwd, logFile, pidFile] = process.argv.slice(1);
    const args = JSON.parse(argsJson);
    const out = fs.openSync(logFile, "a");
    const child = spawn(cmd, args, {
      cwd,
      detached: true,
      stdio: ["ignore", out, out],
      env: process.env,
    });
    fs.writeFileSync(pidFile, String(child.pid) + "\n", "utf-8");
    child.unref();
    fs.closeSync(out);
  ' "$cmd" "$args_json" "$cwd" "$log_file" "$pid_file"
}

# ------------------------------------------------------------------------------
# Docker infrastructure check (aqa-postgres:5438 & aqa-redis:6388)
# ------------------------------------------------------------------------------
ensure_docker_infra() {
  local pg_ok=0
  local redis_ok=0

  check_tcp_port "127.0.0.1" "$PG_PORT" && pg_ok=1 || pg_ok=0
  check_tcp_port "127.0.0.1" "$REDIS_PORT" && redis_ok=1 || redis_ok=0

  if (( pg_ok == 1 && redis_ok == 1 )); then
    echo "[platform-ctl] Docker infra already UP (aqa-postgres:${PG_PORT}, aqa-redis:${REDIS_PORT})"
    return 0
  fi

  echo "[platform-ctl] Starting Docker infra via ${COMPOSE_FILE}..."
  if ! command -v docker >/dev/null 2>&1; then
    echo "[platform-ctl] ERROR: docker CLI not found and Postgres/Redis are not listening." >&2
    return 1
  fi

  (cd "$QAQ_ROOT" && docker compose -f "$COMPOSE_FILE" up -d)
  wait_for_tcp_port "aqa-postgres" "127.0.0.1" "$PG_PORT" 25
  wait_for_tcp_port "aqa-redis" "127.0.0.1" "$REDIS_PORT" 20
  echo "[platform-ctl] Docker infra ready."
}

# ------------------------------------------------------------------------------
# Kill a tracked PID and its detached process group safely
# ------------------------------------------------------------------------------
stop_tracked_service() {
  local name="$1"
  local pid_file="$2"

  if [[ ! -f "$pid_file" ]]; then
    echo "[platform-ctl] ${name}: no PID file (${pid_file}); skipping."
    return 0
  fi

  local pid
  pid="$(tr -d '[:space:]' < "$pid_file" || true)"
  if [[ -z "$pid" || ! "$pid" =~ ^[0-9]+$ ]]; then
    rm -f "$pid_file"
    echo "[platform-ctl] ${name}: removed invalid PID file."
    return 0
  fi

  if kill -0 "$pid" 2>/dev/null; then
    echo "[platform-ctl] Stopping ${name} (PID ${pid}, detached session group -${pid})..."
    # Because spawn({ detached: true }) creates a new process group with PGID == PID,
    # signalling -PID cleanly stops wrapper shells (like pnpm) AND child servers (vite/node).
    kill -TERM -- "-${pid}" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true

    local waited=0
    while (( waited < 8 )) && kill -0 "$pid" 2>/dev/null; do
      sleep 0.5
      waited=$((waited + 1))
    done

    if kill -0 "$pid" 2>/dev/null; then
      echo "[platform-ctl] Force-killing ${name} (PID ${pid})..."
      kill -KILL -- "-${pid}" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    fi
    echo "[platform-ctl] ${name}: stopped."
  else
    echo "[platform-ctl] ${name}: stale PID ${pid} already exited."
  fi

  rm -f "$pid_file"
}

# ------------------------------------------------------------------------------
# Commands: start | stop | restart | status | logs
# ------------------------------------------------------------------------------
cmd_start() {
  ensure_docker_infra

  # 1. Start platform-api (:4800) if not already healthy
  if check_http_200 "$API_HEALTH_URL"; then
    echo "[platform-ctl] platform-api already healthy at ${API_HEALTH_URL}"
  else
    local api_entry="$QAQ_ROOT/apps/platform-api/dist/main.js"
    if [[ ! -f "$api_entry" ]]; then
      echo "[platform-ctl] Building @aqa/platform-api because dist/main.js is missing..."
      (cd "$QAQ_ROOT" && pnpm --filter @aqa/platform-api build)
    fi
    echo "[platform-ctl] Spawning detached platform-api -> ${API_LOG_FILE}"
    spawn_detached \
      "node" \
      '["apps/platform-api/dist/main.js"]' \
      "$QAQ_ROOT" \
      "$API_LOG_FILE" \
      "$API_PID_FILE"
    echo "[platform-ctl] platform-api PID=$(tr -d '[:space:]' < "$API_PID_FILE")"
  fi

  # 2. Start console-web (:4801) if not already healthy
  if check_http_200 "$WEB_HEALTH_URL"; then
    echo "[platform-ctl] console-web already healthy at ${WEB_HEALTH_URL}"
  else
    echo "[platform-ctl] Spawning detached console-web -> ${WEB_LOG_FILE}"
    spawn_detached \
      "pnpm" \
      '["--filter", "@aqa/console-web", "dev"]' \
      "$QAQ_ROOT" \
      "$WEB_LOG_FILE" \
      "$WEB_PID_FILE"
    echo "[platform-ctl] console-web PID=$(tr -d '[:space:]' < "$WEB_PID_FILE")"
  fi

  # 3. Wait up to 25s for both HTTP endpoints to return 200
  wait_for_http_200 "platform-api" "$API_HEALTH_URL" 25
  wait_for_http_200 "console-web" "$WEB_HEALTH_URL" 25

  cmd_status
}

cmd_stop() {
  stop_tracked_service "platform-api" "$API_PID_FILE"
  stop_tracked_service "console-web" "$WEB_PID_FILE"
}

cmd_restart() {
  cmd_stop
  sleep 1
  cmd_start
}

cmd_status() {
  local all_up=0
  local pg_state="DOWN"
  local redis_state="DOWN"
  local api_state="DOWN"
  local web_state="DOWN"

  if check_tcp_port "127.0.0.1" "$PG_PORT"; then pg_state="UP"; else all_up=1; fi
  if check_tcp_port "127.0.0.1" "$REDIS_PORT"; then redis_state="UP"; else all_up=1; fi
  if check_http_200 "$API_HEALTH_URL"; then api_state="UP"; else all_up=1; fi
  if check_http_200 "$WEB_HEALTH_URL"; then web_state="UP"; else all_up=1; fi

  local api_pid="-"
  local web_pid="-"
  [[ -f "$API_PID_FILE" ]] && api_pid="$(tr -d '[:space:]' < "$API_PID_FILE")"
  [[ -f "$WEB_PID_FILE" ]] && web_pid="$(tr -d '[:space:]' < "$WEB_PID_FILE")"

  printf "\n%-18s %-10s %-8s %-38s\n" "SERVICE" "PORT" "STATUS" "ENDPOINT / PID"
  printf "%-18s %-10s %-8s %-38s\n" "------------------" "----------" "--------" "--------------------------------------"
  printf "%-18s %-10s %-8s %-38s\n" "aqa-postgres" "${PG_PORT}" "${pg_state}" "postgresql://127.0.0.1:${PG_PORT}/aqa_platform"
  printf "%-18s %-10s %-8s %-38s\n" "aqa-redis" "${REDIS_PORT}" "${redis_state}" "redis://127.0.0.1:${REDIS_PORT}"
  printf "%-18s %-10s %-8s %-38s\n" "platform-api" "${API_PORT}" "${api_state}" "${API_HEALTH_URL} (pid=${api_pid})"
  printf "%-18s %-10s %-8s %-38s\n\n" "console-web" "${WEB_PORT}" "${web_state}" "${WEB_HEALTH_URL} (pid=${web_pid})"

  return "$all_up"
}

cmd_logs() {
  local service="${1:-all}"
  local lines="${2:-80}"

  case "$service" in
    platform-api|api)
      echo "=== platform-api (${API_LOG_FILE}) ==="
      [[ -f "$API_LOG_FILE" ]] && tail -n "$lines" "$API_LOG_FILE" || echo "(no log file yet)"
      ;;
    console-web|web)
      echo "=== console-web (${WEB_LOG_FILE}) ==="
      [[ -f "$WEB_LOG_FILE" ]] && tail -n "$lines" "$WEB_LOG_FILE" || echo "(no log file yet)"
      ;;
    all)
      echo "=== platform-api (${API_LOG_FILE}) ==="
      [[ -f "$API_LOG_FILE" ]] && tail -n "$lines" "$API_LOG_FILE" || echo "(no log file yet)"
      echo ""
      echo "=== console-web (${WEB_LOG_FILE}) ==="
      [[ -f "$WEB_LOG_FILE" ]] && tail -n "$lines" "$WEB_LOG_FILE" || echo "(no log file yet)"
      ;;
    *)
      echo "Usage: $0 logs [platform-api|console-web|all] [lines]" >&2
      return 1
      ;;
  esac
}

usage() {
  cat <<EOF
Usage: $(basename "$0") <start|stop|restart|status|logs> [args...]

Commands:
  start                    Ensure Docker Postgres/Redis, spawn detached platform-api (:4800) & console-web (:4801)
  stop                     Stop tracked platform-api & console-web PIDs cleanly
  restart                  Stop then start platform-api & console-web
  status                   Print live health table for all 4 AQA services (exit 0 iff all UP)
  logs [service] [lines]   Show tail of logs (platform-api | console-web | all)
EOF
}

ACTION="${1:-}"
shift || true

case "$ACTION" in
  start)   cmd_start "$@" ;;
  stop)    cmd_stop "$@" ;;
  restart) cmd_restart "$@" ;;
  status)  cmd_status "$@" ;;
  logs)    cmd_logs "$@" ;;
  -h|--help|help|"") usage ;;
  *)
    echo "[platform-ctl] Unknown action: $ACTION" >&2
    usage
    exit 1
    ;;
esac
