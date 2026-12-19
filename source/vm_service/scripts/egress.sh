#!/usr/bin/env bash
# Install before starting any QEMU. The controller drops NET_ADMIN afterwards.
set -euo pipefail
uids="$(python -c 'import isolation; print(f"{isolation.UID_MIN}-{isolation.UID_MAX}")' | tail -1)"
[[ "$uids" =~ ^[0-9]+-[0-9]+$ ]] || exit 1

install_filter() {
  local tool="$1" chain="$2" destination
  shift 2
  "$tool" -N "$chain" 2>/dev/null || "$tool" -F "$chain"
  # Remove the legacy unconditional jump before using UID-scoped jumps.
  if "$tool" -C OUTPUT -j "$chain" 2>/dev/null; then
    "$tool" -D OUTPUT -j "$chain"
  fi
  for owner in vmnet "$uids"; do
    "$tool" -C OUTPUT -m owner --uid-owner "$owner" -j "$chain" 2>/dev/null ||
      "$tool" -I OUTPUT -m owner --uid-owner "$owner" -j "$chain"
  done
  # Replies on host-initiated connections (SSH, SFTP and preview).
  "$tool" -A "$chain" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  if [[ "$tool" == iptables && "${VM_NETWORK:-internet}" == internet ]]; then
    # Docker translates its embedded resolver's port in nat/OUTPUT.
    for proto in tcp udp; do
      "$tool" -A "$chain" -d 127.0.0.11 -p "$proto" -m conntrack --ctorigdstport 53 -j RETURN
    done
  fi
  "$tool" -A "$chain" -m addrtype --dst-type LOCAL -j REJECT
  for destination in "$@"; do
    "$tool" -A "$chain" -d "$destination" -j REJECT
  done
  if [[ "${VM_NETWORK:-internet}" == offline ]]; then
    "$tool" -A "$chain" -j REJECT
  fi
}

install_filter iptables VM_HOST_EGRESS \
  0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 \
  172.16.0.0/12 192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4
if [[ -e /proc/net/if_inet6 && "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6)" != 1 ]]; then
  install_filter ip6tables VM_HOST_EGRESS6 \
    ::/128 ::1/128 fc00::/7 fe80::/10 ff00::/8 64:ff9b::/96 2002::/16
fi
