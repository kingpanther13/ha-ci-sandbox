#!/usr/bin/env bash
# Reads options, fetches the bundle if asked and starts the outbound relays, then
# hands over to supervisor.py, which relays the ports and runs one inner.sh per
# instance, each in its own network + mount namespace. Everything an instance
# can reach goes through the Unix sockets in /run/sb.
set -euo pipefail

unset SUPERVISOR_TOKEN HASSIO_TOKEN  # nothing here uses them

log() { echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] [run] $*"; }

OPTS=/data/options.json
LOG_LEVEL=$(jq -r '.log_level // "info"' "$OPTS")
mapfile -t RAW_HOSTS < <(jq -r '.allowed_hosts[]? // empty' "$OPTS")

[ "$LOG_LEVEL" = "debug" ] && set -x

# Operator notes (the `notes` option) are echoed first so anyone reading this
# log knows what the bundle is and how to reach it.
NOTES=$(jq -r '.notes // empty' "$OPTS")
if [ -n "$NOTES" ]; then
    echo "==================== OPERATOR NOTES ===================="
    printf '%s\n' "$NOTES"
    echo "========================================================"
fi

# Only plain DNS names are accepted (they end up in the hosts file and in socat
# addresses); duplicates are dropped.
HOSTS=()
for h in "${RAW_HOSTS[@]}"; do
    h=${h,,}
    if [[ ! "$h" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]; then
        log "Ignoring invalid allowed_hosts entry: '$h'"
        continue
    fi
    dup=0
    for e in "${HOSTS[@]}"; do [ "$e" = "$h" ] && dup=1; done
    [ "$dup" = 1 ] || HOSTS+=("$h")
done

chmod 0600 "$OPTS"
mkdir -p /run/sb /data
umount /run/sb/lan.ns 2>/dev/null || true
rm -rf /run/sb/*
install -d -m 0755 /run/sb
install -d -m 3777 -g 20000 /run/sb/shared  # what is made here belongs to the common group

# Validate every profile before starting applications or relays.
python3 /instances.py --options "$OPTS" --output /run/sb/instances.json

# One loopback alias per allowed host; the sandbox resolves names only through
# this file, and only these aliases have a listener behind them.
{
    echo "127.0.0.1 localhost $(hostname)"
    i=11
    for h in "${HOSTS[@]}"; do
        echo "127.0.0.$i $h"
        i=$((i + 1))
    done
} > /run/sb/hosts
: > /run/sb/resolv.conf

# Outside egress relays, shared by all instances: plain TCP passthrough to
# <host>:443, so TLS is negotiated end to end between the application and the
# real host.
i=11
for h in "${HOSTS[@]}"; do
    socat "UNIX-LISTEN:/run/sb/egress-$i.sock,fork,unlink-early" "TCP:$h:443" &
    log "Egress relay: $h via 127.0.0.$i"
    i=$((i + 1))
done

# The network that shared_network's instances have in common: a bridge in a network namespace of its own,
# which holds nothing else, so it leads nowhere but to those instances.
if [ "$(jq '.shared_network // [] | length' "$OPTS")" -gt 0 ]; then
    touch /run/sb/lan.ns
    unshare --net=/run/sb/lan.ns sh -c 'ip link add br0 type bridge mcast_snooping 0 && ip link set br0 up'
    log "Shared network for instances $(jq -c '.shared_network' "$OPTS")"
fi

# From here on: the ports, and starting and stopping the instances.
exec python3 /supervisor.py "$OPTS" /run/sb/instances.json
