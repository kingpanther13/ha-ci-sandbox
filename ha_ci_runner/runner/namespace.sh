#!/bin/sh
# Runs as root in a slot's new network and mount namespaces, just long enough to prepare them, then
# becomes the sandbox. EGRESS holds "loopback-ip=unix-socket" pairs; it is empty for the application.
set -eu
mount -t proc proc /proc
echo 0 > /proc/sys/net/ipv4/ip_unprivileged_port_start
echo 1000 > /proc/self/oom_score_adj
ip link set lo up
for pair in ${EGRESS:-}; do
    setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs \
        socat "TCP-LISTEN:443,bind=${pair%%=*},fork,reuseaddr" "UNIX-CONNECT:${pair#*=}" &
done
unset EGRESS
[ "$#" -gt 0 ]
exec "$@"
