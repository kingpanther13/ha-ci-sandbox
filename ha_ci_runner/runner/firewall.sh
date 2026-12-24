#!/usr/bin/env bash
# The container may open connections to the public internet and to its DNS resolver, and to nothing on
# a private network. It accepts no connections. Slots never use this network: theirs has loopback only.
# Only basic rule types: Home Assistant OS has no REJECT or multiport.
set -euo pipefail

ipt() { iptables -w 10 "$@"; }
ip6() { ip6tables -w 10 "$@"; }

ipt -F OUTPUT; ipt -F INPUT; ipt -F FORWARD
ipt -P FORWARD DROP
ipt -A INPUT -i lo -j ACCEPT
ipt -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -A INPUT -j DROP
ipt -A OUTPUT -o lo -j ACCEPT
# Docker's own resolver at 127.0.0.11 passes queries on from in here, to the servers it lists as ExtServers.
while read -r ns; do
    ipt -A OUTPUT -d "$ns" -p udp --dport 53 -j ACCEPT
    ipt -A OUTPUT -d "$ns" -p tcp --dport 53 -j ACCEPT
# host(...) servers are asked from the host's own network, not from in here.
done < <(grep -E '^nameserver|ExtServers' /etc/resolv.conf | sed 's/host([^)]*)//g' | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | sort -u)
for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 \
           192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4; do
    ipt -A OUTPUT -d "$net" -j DROP
done
ipt -A OUTPUT -p tcp --dport 443 -j ACCEPT
ipt -A OUTPUT -j DROP

# LAN devices can have public IPv6 addresses, so IPv6 is closed completely.
if [ -e /proc/net/if_inet6 ]; then
    ip6 -F OUTPUT; ip6 -F INPUT; ip6 -F FORWARD
    ip6 -P FORWARD DROP
    ip6 -A INPUT -i lo -j ACCEPT; ip6 -A INPUT -j DROP
    ip6 -A OUTPUT -o lo -j ACCEPT; ip6 -A OUTPUT -j DROP
fi

# Proof: the default gateway (the host) must refuse every common port.
gw=$(ip -4 route show default | awk '{print $3; exit}')
if [ -n "$gw" ]; then
    checks=()
    for port in 22 53 80 443 8123; do
        timeout 3 bash -c "exec 3<>/dev/tcp/$gw/$port" 2>/dev/null &
        checks+=("$!:$port")
    done
    for check in "${checks[@]}"; do
        if wait "${check%%:*}"; then
            echo "firewall check failed: port ${check#*:} of the host is reachable" >&2; exit 1
        fi
    done
fi
