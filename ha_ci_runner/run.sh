#!/usr/bin/env bash
# Closes the container's own network off from the LAN, proves it, then starts the broker.
# Fails closed: without the firewall nothing runs.
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] [start] $*"; }
unset SUPERVISOR_TOKEN HASSIO_TOKEN || true

if ! /opt/runner/firewall.sh; then
    log "The firewall could not be set up, so no hub will be started. Fix that and restart."
    trap 'exit 0' TERM INT
    sleep infinity & wait $!
fi
exec python3 -I /opt/runner/main.py
