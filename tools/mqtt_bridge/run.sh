#!/usr/bin/env bash
# Start the Sandi -> MQTT bridge. Creates ./.venv on first run, reads ./.env,
# and restarts the bridge 10 s after it exits (Ctrl-C to quit).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

# The collector server needs Python 3.11+ (asyncio.timeout), so Apple's
# /usr/bin/python3 (3.9) is not an option. Take the newest python3.x on PATH.
if [[ -z "${PYTHON:-}" ]]; then
    for v in 3.14 3.13 3.12 3.11; do
        if command -v "python$v" >/dev/null; then PYTHON="python$v"; break; fi
    done
fi
PYTHON="${PYTHON:-python3}"

if [[ ! -x .venv/bin/python ]]; then
    echo "[setup] creating .venv with $PYTHON" >&2
    "$PYTHON" -m venv .venv
fi
if ! .venv/bin/python -c "import paho.mqtt" 2>/dev/null; then
    echo "[setup] installing requirements" >&2
    .venv/bin/pip install --quiet -r requirements.txt
fi

# Forward Ctrl-C / launchd's SIGTERM so the bridge can mark itself offline.
pid=""
trap '[[ -n "$pid" ]] && kill -TERM "$pid" 2>/dev/null; wait; exit 0' INT TERM
while true; do
    .venv/bin/python sandi_bridge.py &
    pid=$!
    wait "$pid" || true
    echo "[run] bridge exited; restarting in 10 s" >&2
    sleep 10
done
