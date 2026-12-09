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

# COLLECTOR_MAC: look the datalogger's DHCP address up in the ARP cache before
# every start, pinging the local /24 first when it isn't cached. Done here, not
# in Python: macOS hides the ARP table from Homebrew Python. With a MAC set, the
# bridge exits after 5 min offline, so a new lease is picked up on restart.
mac_ip() {
    arp -an | awk -v mac="$1" '
        function norm(m,  n, i, p, out) {
            n = split(tolower(m), p, /[:-]/)
            for (i = 1; i <= n; i++) { if (length(p[i]) > 1) sub(/^0/, "", p[i]); out = out (i > 1 ? ":" : "") p[i] }
            return out
        }
        norm($4) == norm(mac) { gsub(/[()]/, "", $2); print $2; exit }'
}
sweep() {
    local own
    own="${BRIDGE_LISTEN_IP:-$(ipconfig getifaddr en0 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')}"
    [[ -n "$own" ]] || return 0
    for i in $(seq 1 254); do ping -c 1 "${own%.*}.$i" >/dev/null 2>&1 & done
    sleep 3
    kill $(jobs -p) 2>/dev/null || true
    wait 2>/dev/null || true
}
STATIC_IP="${COLLECTOR_IP:-}"
resolve_collector() {
    local ip
    ip="$(mac_ip "$COLLECTOR_MAC")"
    if [[ -z "$ip" ]]; then
        echo "[arp] $COLLECTOR_MAC not in the ARP cache; pinging the local /24" >&2
        sweep
        ip="$(mac_ip "$COLLECTOR_MAC")"
    fi
    export COLLECTOR_IP="${ip:-$STATIC_IP}"
    echo "[arp] $COLLECTOR_MAC is at ${COLLECTOR_IP:-an unknown address}" >&2
}

# Forward Ctrl-C / launchd's SIGTERM so the bridge can mark itself offline.
pid=""
trap '[[ -n "$pid" ]] && kill -TERM "$pid" 2>/dev/null; wait; exit 0' INT TERM
while true; do
    if [[ -n "${COLLECTOR_MAC:-}" ]]; then
        resolve_collector
        if [[ -z "$COLLECTOR_IP" ]]; then sleep 60; continue; fi
    fi
    .venv/bin/python sandi_bridge.py &
    pid=$!
    wait "$pid" || true
    echo "[run] bridge exited; restarting in 10 s" >&2
    sleep 10
done
