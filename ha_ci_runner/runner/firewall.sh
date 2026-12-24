#!/usr/bin/env bash
# The container may open connections to the public internet and to its DNS resolver, and to nothing on
# a private network. It accepts no connections. Slots never use this network: theirs has loopback only.
set -euo pipefail

ipt() { iptables -w 10 "$@"; }
ip6() { ip6tables -w 10 "$@"; }

ipt -F OUTPUT; ipt -F INPUT; ipt -F FORWARD
ipt -P FORWARD DROP
ipt -A INPUT -i lo -j ACCEPT
ipt -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
ipt -A INPUT -j DROP
ipt -A OUTPUT -o lo -j ACCEPT
# Docker's embedded resolver answers on 127.0.0.11 through its own NAT rules, so match the resolver's address.
while read -r ns; do
    [[ "$ns" =~ ^[0-9.]+$ ]] || continue
    ipt -A OUTPUT -d "$ns" -p udp --dport 53 -j ACCEPT
    ipt -A OUTPUT -d "$ns" -p tcp --dport 53 -j ACCEPT
done < <(awk '$1 == "nameserver" {print $2}' /etc/resolv.conf)
for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 \
           192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4; do
    ipt -A OUTPUT -d "$net" -j REJECT
done
ipt -A OUTPUT -p tcp -m multiport --dports 443,7844 -j ACCEPT
ipt -A OUTPUT -p udp -m multiport --dports 443,7844 -j ACCEPT
ipt -A OUTPUT -j REJECT

# LAN devices can have public IPv6 addresses, so IPv6 is closed completely.
if [ -e /proc/net/if_inet6 ]; then
    ip6 -F OUTPUT; ip6 -F INPUT; ip6 -F FORWARD
    ip6 -P FORWARD DROP
    ip6 -A INPUT -i lo -j ACCEPT; ip6 -A INPUT -j DROP
    ip6 -A OUTPUT -o lo -j ACCEPT; ip6 -A OUTPUT -j REJECT
fi

# Proof: the default gateway (the host) must refuse every common port.
gw=$(ip -4 route show default | awk '{print $3; exit}')
if [ -n "$gw" ]; then
    for port in 22 53 80 443 8123; do
        if timeout 3 bash -c "exec 3<>/dev/tcp/$gw/$port" 2>/dev/null; then
            echo "firewall check failed: $port on the host is reachable" >&2; exit 1
        fi
    done
fi
