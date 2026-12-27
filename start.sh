#!/usr/bin/env bash
# Start Shizu. Default: web setup in the foreground.
#   bash start.sh              foreground (Ctrl+C stops the bot)
#   bash start.sh --bg         start detached; survives closing the terminal
#   bash start.sh stop         stop the detached instance
#   bash start.sh status       show whether the detached instance is running
#
# --bg is a MANUAL FALLBACK only. It is not a system service: no boot start,
# no automatic restart after a crash. Prefer the systemd service created by
# install.sh (one per clone folder, named shizu_<folder>_<suffix>.service and
# recorded in .installer/state.json). This script refuses to start while an
# active service owned by THIS folder exists, so the bot never runs twice;
# services of other clones on the same server are irrelevant here.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

VENV_PY=".venv/bin/python"
PIDFILE="data/shizu.pid"
CONSOLE_LOG="data/console.log"
START_TIMEOUT=120

# True when a Shizu systemd service owned by THIS project folder is active.
# Ownership = unit carries our Description and our WorkingDirectory, so other
# Shizu clones on the same server never block a manual start here.
systemd_service_active() {
    local unit name dir root
    root="$(pwd -P)"
    for dir in /etc/systemd/system "$HOME/.config/systemd/user"; do
        [[ -d "$dir" ]] || continue
        for unit in "$dir"/shizu*.service; do
            [[ -f "$unit" ]] || continue
            grep -q "Description=Shizu Telegram userbot" "$unit" || continue
            grep -qF "$root" "$unit" || continue
            name=$(basename "$unit")
            if [[ "$dir" == /etc/* ]]; then
                systemctl is-active --quiet "$name" 2>/dev/null && return 0
            else
                systemctl --user is-active --quiet "$name" 2>/dev/null && return 0
            fi
        done
    done
    return 1
}

refuse_if_service_active() {
    if systemd_service_active; then
        echo "This Shizu clone already runs as its own systemd service. Refusing to start a second instance." >&2
        echo "The service name is stored in .installer/state.json. Manage it instead:" >&2
        echo "  systemctl status <service_name>      # or: systemctl --user status <service_name>" >&2
        echo "  systemctl restart <service_name>" >&2
        echo "  sudo systemctl stop <service_name>   # or: systemctl --user stop <service_name>" >&2
        echo "Other Shizu clones on this server have their own services and are not affected." >&2
        exit 1
    fi
}

usage() {
    cat <<EOF
Usage: bash start.sh [COMMAND] [OPTIONS] [-- ARGS...]

Commands:
  (none)       start Shizu in the foreground
  stop         stop the detached instance
  status       show whether the detached instance is running

Options:
  --bg         start detached: manual fallback, not a systemd service
               (no boot start, no auto-restart; refuses if shizu.service is active)
  --no-web     terminal setup instead of web setup
  --help, -h   show this help

Detached instance:
  console log  $CONSOLE_LOG
  pid file     $PIDFILE
  Telegram logs stay in shizu.log as usual

Examples:
  bash start.sh              # web setup, foreground
  bash start.sh --bg         # web setup, detached; prints the link and exits
  bash start.sh --no-web     # terminal setup, foreground
EOF
}

pid_alive() {
    [[ -f "$PIDFILE" ]] || return 1
    local pid
    pid=$(<"$PIDFILE") || return 1
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

cmd_stop() {
    if ! pid_alive; then
        echo "Shizu is not running in background"
        if [[ -f "$PIDFILE" ]]; then
            rm -f "$PIDFILE"
            echo "(removed stale pidfile)"
        fi
        return 0
    fi
    local pid
    pid=$(<"$PIDFILE")
    echo "Stopping Shizu (pid $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in {1..15}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PIDFILE"
            echo "Stopped"
            return 0
        fi
        sleep 1
    done
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "Force-killed"
}

cmd_status() {
    if pid_alive; then
        echo "Shizu is running in background (pid $(<"$PIDFILE"))"
        echo "Log: $(pwd)/$CONSOLE_LOG"
    else
        echo "Shizu is not running in background"
        if [[ -f "$PIDFILE" ]]; then
            echo "(stale pidfile: $PIDFILE)"
        fi
    fi
    return 0
}

MODE="fg"
ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --bg) MODE="bg"; shift ;;
        --no-web) ARGS+=(--no-web); shift ;;
        stop) cmd_stop; exit 0 ;;
        status) cmd_status; exit 0 ;;
        --) shift; ARGS+=("$@"); break ;;
        *) ARGS+=("$1"); shift ;;
    esac
done

# Only start paths need the venv; --help, stop and status work without it.
if [[ ! -x "$VENV_PY" ]]; then
    echo 'Shizu is not installed yet. Run: bash install.sh' >&2
    exit 1
fi

if [[ $EUID -eq 0 ]]; then
    export SHIZU_ALLOW_ROOT=1
fi

refuse_if_service_active

if [[ "$MODE" == fg ]]; then
    exec "$VENV_PY" -u -m shizu ${ARGS[@]+"${ARGS[@]}"}
fi

# ------------------------------------------------------------ background mode
mkdir -p data
if pid_alive; then
    echo "Shizu is already running in background (pid $(<"$PIDFILE"))." >&2
    echo "Stop it first: bash start.sh stop" >&2
    exit 1
fi

: > "$CONSOLE_LOG"
# setsid + bash -c so the recorded pid is the bot itself (bash execs into python).
# PYTHONFAULTHANDLER lets `kill -ABRT <pid>` dump thread stacks for diagnostics.
PYTHONFAULTHANDLER=1 setsid bash -c 'echo $$ > "$1"; exec "$2" -u -m shizu "${@:3}"' _ \
    "$PIDFILE" "$VENV_PY" ${ARGS[@]+"${ARGS[@]}"} < /dev/null >> "$CONSOLE_LOG" 2>&1 &

pid=""
for _ in {1..20}; do
    [[ -f "$PIDFILE" ]] && pid=$(<"$PIDFILE") && [[ -n "$pid" ]] && break
    sleep 0.25
done
if [[ -z "$pid" ]] || ! kill -0 "$pid" 2>/dev/null; then
    echo "Shizu failed to start. Last log lines:" >&2
    tail -n 20 "$CONSOLE_LOG" >&2
    rm -f "$PIDFILE"
    exit 1
fi

trap 'echo; echo "Launcher interrupted; Shizu keeps running in background (pid $pid)."; exit 0' INT

if [[ " ${ARGS[*]-} " == *" --no-web "* ]]; then
    sleep 3
    if kill -0 "$pid" 2>/dev/null; then
        echo "Shizu started in background (pid $pid)."
        echo "It waits for terminal login codes in the log: $(pwd)/$CONSOLE_LOG"
        echo "Stop: bash start.sh stop"
        exit 0
    fi
    echo "Shizu failed to start. Last log lines:" >&2
    tail -n 20 "$CONSOLE_LOG" >&2
    rm -f "$PIDFILE"
    exit 1
fi

deadline=$((SECONDS + START_TIMEOUT))
while ((SECONDS < deadline)); do
    if line=$(grep -m1 -E "Shizu is online|Web interface available at" "$CONSOLE_LOG" 2>/dev/null); then
        line=${line//$'\x1b'\[[0-9;]*m/}
        echo
        if [[ "$line" == *"Web interface available at"* ]]; then
            echo "Shizu is starting in background (pid $pid). Login is not finished yet:"
            echo "$line"
            echo "Open the link, log in, then follow progress in: $(pwd)/$CONSOLE_LOG"
        else
            echo "Shizu is running in background (pid $pid)."
            echo "$line"
            echo "Log: $(pwd)/$CONSOLE_LOG   Stop: bash start.sh stop"
        fi
        exit 0
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
        echo "Shizu failed to start. Last log lines:" >&2
        tail -n 20 "$CONSOLE_LOG" >&2
        rm -f "$PIDFILE"
        exit 1
    fi
    sleep 1
done

echo "Shizu is still starting after ${START_TIMEOUT}s (pid $pid)."
echo "Check the log: $(pwd)/$CONSOLE_LOG"
