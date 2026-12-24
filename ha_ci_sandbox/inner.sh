#!/usr/bin/env bash
# Runs inside one instance's sandbox namespaces (own network stack with
# loopback only, private mount namespace). Wires the inside half of the relays,
# proves the isolation with a self-test, then waits for a bundle and runs its
# launcher. Instance 1 uses /data/hub and /data/work; instance N uses
# /data/hub-N and /data/work-N, bind-mounted over the same paths so the
# launcher never has to know which instance it is.
set -euo pipefail

INSTANCE=${INSTANCE:-1}
log() { echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] [sandbox $INSTANCE] $*"; }

[ "${LOG_LEVEL:-info}" = "debug" ] && set -x
BUNDLE_DIR=${BUNDLE_DIR-/share/ha-ci-sandbox}
BUNDLE_CACHE=${BUNDLE_CACHE:-/data/bundle}
APP_JAR=${APP_JAR:-}

has_bundle() { [ -f "$1/app.jar" ] && [ -f "$1/launcher/start.sh" ]; }

# Until the launcher runs, a stop just ends the wait.
trap 'log "Stop requested while waiting"; exit 0' TERM INT

echo $$ > "/run/sb/pid-$INSTANCE"
ip link set lo up
if [ -n "${LAN:-}" ]; then
    # 10.99.0.1N on the shared network. The address sits on a bridge called eth0, because some applications
    # do not recognise a veth's "eth0@if5". The gateway does not exist: traffic to anywhere else goes nowhere.
    # The kernel takes a moment to remove the one of this instance's last run.
    nsenter --net=/run/sb/lan.ns ip link del "v$INSTANCE" 2>/dev/null || true
    ip link add lan0 type veth peer name "v$INSTANCE"
    ip link set "v$INSTANCE" netns /run/sb/lan.ns
    nsenter --net=/run/sb/lan.ns ip link set "v$INSTANCE" master br0 up
    ip link add eth0 type bridge
    ip link set lan0 master eth0
    ip link set lan0 up
    ip addr add "10.99.0.1$INSTANCE/24" brd + dev eth0
    ip link set eth0 up
    ip route add default via 10.99.0.254 dev eth0
    log "Shared network: 10.99.0.1$INSTANCE"
fi
mount --bind /run/sb/hosts /etc/hosts
mount --bind /run/sb/resolv.conf /etc/resolv.conf

# Per-instance persistent storage behind the launcher's fixed paths.
mkdir -p /data/hub /data/work
DATA_DIR=${DATA_DIR:-/data/hub}
WORK_DIR=${WORK_DIR:-/data/work}
mkdir -p "$DATA_DIR" "$WORK_DIR"
[ "$DATA_DIR" = /data/hub ] || mount --bind "$DATA_DIR" /data/hub
[ "$WORK_DIR" = /data/work ] || mount --bind "$WORK_DIR" /data/work

# Inside egress listeners: 127.0.0.N:443 -> shared Unix socket -> outside relay.
HOSTS=()
while read -r ip host _; do
    [ "$ip" = "127.0.0.1" ] && continue
    n=${ip##*.}
    socat "TCP-LISTEN:443,bind=$ip,fork,reuseaddr" "UNIX-CONNECT:/run/sb/egress-$n.sock" &
    HOSTS+=("$host")
done < /run/sb/hosts

# Inside ingress listener: this instance's Unix socket -> the application's port 8080.
socat "UNIX-LISTEN:/run/sb/ingress-$INSTANCE.sock,fork,unlink-early" "TCP:127.0.0.1:8080" &
sleep 1

# ---- self-test -------------------------------------------------------------
ok() { log "Self-test $1: OK"; }
bad() { log "Self-test $1: FAILED ($2)"; }

for h in "${HOSTS[@]}"; do
    r=$(getent hosts "$h" | awk '{print $1}' || true)
    case "$r" in
        127.0.0.*) ok "resolve $h -> $r" ;;
        *) bad "resolve $h" "got '$r'" ;;
    esac
done

if [ "${#HOSTS[@]}" -gt 0 ]; then
    first=${HOSTS[0]}
    if curl -sS -o /dev/null --max-time 20 "https://$first/" 2>/tmp/curl.err; then
        ok "egress TLS to $first"
    else
        bad "egress TLS to $first" "$(tr -d '\n' < /tmp/curl.err)"
    fi
fi

if curl -s -o /dev/null --max-time 8 https://example.com/ 2>/dev/null; then
    bad "unlisted host blocked" "example.com was reachable"
else
    ok "unlisted host blocked"
fi

if curl -s -o /dev/null --max-time 8 http://1.1.1.1/ 2>/dev/null; then
    bad "direct IP blocked" "1.1.1.1 was reachable"
else
    ok "direct IP blocked"
fi

# Ingress half: serve a page on 8080 and let the outer script fetch it.
mkdir -p "/run/sb/www-$INSTANCE"
echo "ha-ci-sandbox self-test instance $INSTANCE" > "/run/sb/www-$INSTANCE/index.html"
python3 -m http.server 8080 --bind 127.0.0.1 --directory "/run/sb/www-$INSTANCE" >/dev/null 2>&1 &
http_pid=$!
sleep 1
touch "/run/sb/selftest-ready-$INSTANCE"
for _ in $(seq 1 30); do
    [ -f "/run/sb/selftest-done-$INSTANCE" ] && break
    sleep 1
done
kill "$http_pid" 2>/dev/null || true
wait "$http_pid" 2>/dev/null || true
rm -rf "/run/sb/www-$INSTANCE"
log "Self-test finished"

# ---- bundle ------------------------------------------------------------------
SRC=""
while true; do
    SRC=""
    if [ -n "$BUNDLE_DIR" ] && has_bundle "$BUNDLE_DIR"; then SRC=$BUNDLE_DIR
    elif has_bundle "$BUNDLE_CACHE"; then SRC=$BUNDLE_CACHE; fi
    # A configured app.jar replacement must be present: never start the bundle's own jar instead.
    if [ -n "$SRC" ] && { [ -z "$APP_JAR" ] || [ -f "$APP_JAR" ]; }; then break; fi
    if [ -z "$SRC" ]; then
        log "No bundle found at $BUNDLE_DIR (expects app.jar and launcher/start.sh). Waiting..."
    else
        log "The app_jar_url download is missing (check the URL and app_jar_sha256, then restart). Waiting..."
    fi
    sleep 30 &
    wait $! || exit 0
done

log "Using bundle from $SRC"
# /data/work may be a bind mount point, so empty it rather than removing it.
# It was the application's until now, and becomes that again only when it is filled.
chown root:root /data/work
chmod 0700 /data/work
find /data/work -mindepth 1 -maxdepth 1 -exec rm -rf {} +
cp -a "$SRC"/. /data/work/
if [ -n "$APP_JAR" ]; then
    # Remove first: a bundle's app.jar may be a symlink, which cp would write through.
    rm -f /data/work/app.jar
    cp "$APP_JAR" /data/work/app.jar
    log "app.jar replaced by the app_jar_url download (sha256 $(basename "$APP_JAR" .jar))"
fi
chmod +x /data/work/launcher/start.sh

# The application is not trusted with this container: it runs as this instance's own user, without
# capabilities, and sees neither the share, other instances' data nor their temporary files. The common group
# only matters in /run/sb/shared, whose files get it.
chown -R "2000$INSTANCE:2000$INSTANCE" "$DATA_DIR" "$WORK_DIR"
chmod 0700 "$DATA_DIR" "$WORK_DIR"
mount -t tmpfs -o ro,size=4k none /share
mkdir -p /mnt/hub /mnt/work
mount --bind /data/hub /mnt/hub
mount --bind /data/work /mnt/work
mount -t tmpfs -o size=64k,mode=0755 none /data
mkdir /data/hub /data/work
mount --move /mnt/hub /data/hub
mount --move /mnt/work /data/work
mount -o remount,ro,size=64k,mode=0755 /data
for shared in /tmp /var/tmp /dev/shm /home; do
    mount -t tmpfs -o mode=1777,size=256m none "$shared"
done
umask 0002
# HOME is set for the application only: root must never read settings from a folder the application can write.
as_app() {
    exec setpriv --reuid "2000$INSTANCE" --regid "2000$INSTANCE" --groups 20000 --no-new-privs \
        --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- env HOME=/data/work "$@"
}
cd /data/work
export JAVA_OPTS="${JAVA_OPTS:-}"
log "Starting launcher with JAVA_OPTS='$JAVA_OPTS'"
as_app ./launcher/start.sh &
LP=$!
trap 'log "Forwarding stop to launcher"; kill -TERM "$LP" 2>/dev/null || true' TERM INT
(
    # Ready: any HTTP answer, or 200 from the ready_path option when it is set.
    while kill -0 "$LP" 2>/dev/null; do
        # "|| true" stays outside: as_app replaces the shell in there, which would never get to it.
        code=$(as_app curl -q -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:8080${READY_PATH:-/}") || true
        if [ "$code" = 200 ] || { [ -z "${READY_PATH:-}" ] && [ "$code" != 000 ]; }; then
            touch "/run/sb/ready-$INSTANCE"
            if [ -f launcher/ready.sh ]; then
                log "Running the bundle's ready.sh"
                (APP_PID=$LP as_app bash launcher/ready.sh) || log "ready.sh failed (code $?)"
            fi
            break
        fi
        sleep 1
    done
) &
# A trapped signal ends wait early; the launcher may still be closing its files.
rc=0
while true; do
    rc=0
    wait "$LP" || rc=$?
    kill -0 "$LP" 2>/dev/null || break
done
log "Launcher exited with code $rc"
exit "$rc"
