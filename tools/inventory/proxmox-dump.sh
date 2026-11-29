#!/usr/bin/env bash
# tools/inventory/proxmox-dump.sh: Phase 0 Proxmox inventory (PLAN.md Phase 0).
#
# From your workstation (recommended):
#   tools/inventory/proxmox-dump.sh root@<hp-ip>
# It runs the collector on the host over SSH, ENCRYPTS the tarball locally to the
# recovery recipients (master + backup) and writes it into homelab-private:
#   homelab-private/inventory-dumps/proxmox-<date>.tar.gz.age
# It also prints a short plaintext summary (guests, storage, what's on the HDDs).
#
# The dump includes /etc/pve, network config, cron, and /etc/wireguard (private keys),
# which is why it's encrypted before it touches disk.
#
# Options: HOMELAB_PRIVATE=/path/to/homelab-private (default: ../homelab-private)
set -euo pipefail

collect() {
  # Runs ON the Proxmox host. Writes a tar.gz to stdout; human summary to stderr.
  set -euo pipefail
  W=$(mktemp -d)
  trap 'rm -rf "$W"' EXIT
  cd "$W"
  mkdir -p out
  run() { local f="$1"; shift; { echo "# $*"; "$@" 2>&1 || true; } >"out/$f"; }
  run pveversion.txt pveversion -v
  run qm-list.txt qm list
  run pct-list.txt pct list
  run pvesm-status.txt pvesm status
  run lsblk.json lsblk -J -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL,SERIAL,ROTA
  run df.txt df -hT
  run zpool.txt zpool status
  run zfs-list.txt zfs list
  run ip-addr.txt ip -br addr
  run ip-route.txt ip route
  run services.txt systemctl list-units --type=service --state=running --no-pager
  run crontab-root.txt crontab -l
  run smart.txt sh -c 'for d in /dev/sd? /dev/nvme?n1; do [ -e "$d" ] && { echo "== $d"; smartctl -H -i "$d"; }; done'
  run mounts-du.txt sh -c 'for m in $(findmnt -rn -o TARGET -t ext4,xfs,zfs,btrfs | grep -Ev "^/(boot|proc|sys|dev|run)?$"); do echo "== $m"; du -xhd1 "$m" 2>/dev/null | sort -h | tail -20; done'
  for d in /etc/pve /etc/network /etc/wireguard /etc/cron.d /etc/hosts /etc/fstab /etc/vzdump.conf; do
    [ -e "$d" ] && cp -a --parents "$d" out/ 2>/dev/null || true
  done
  for id in $(qm list 2>/dev/null | awk 'NR>1{print $1}'); do qm config "$id" >"out/qm-$id.conf" 2>&1 || true; done
  for id in $(pct list 2>/dev/null | awk 'NR>1{print $1}'); do pct config "$id" >"out/pct-$id.conf" 2>&1 || true; done
  {
    echo "== guests"; qm list 2>/dev/null; pct list 2>/dev/null
    echo "== storage"; pvesm status 2>/dev/null
    echo "== filesystems"; df -hT -x tmpfs -x devtmpfs 2>/dev/null
  } >&2
  tar -C out -czf - .
}

if [[ "${1:-}" == "--collect" ]]; then
  collect
  exit 0
fi

TARGET="${1:?usage: $0 root@<proxmox-host>}"
PRIV="${HOMELAB_PRIVATE:-$(cd "$(dirname "$0")/../../../homelab-private" 2>/dev/null && pwd)}"
[[ -d "$PRIV/.git" ]] || { echo "homelab-private not found (set HOMELAB_PRIVATE)" >&2; exit 1; }
RCPT="$PRIV/recipients/recovery.txt"
[[ -f "$RCPT" ]] || { echo "missing $RCPT (run tools/age-keygen.sh first)" >&2; exit 1; }
command -v age >/dev/null || { echo "age not installed" >&2; exit 1; }

mkdir -p "$PRIV/inventory-dumps"
OUT="$PRIV/inventory-dumps/proxmox-$(date +%Y%m%d-%H%M).tar.gz.age"
echo "Collecting from $TARGET (summary below; full dump goes straight into age)..." >&2
# Ship this script's collect() over SSH and encrypt the stream before it hits disk.
{ declare -f collect; echo 'collect'; } | ssh "$TARGET" bash -s | age -a -R "$RCPT" -o "$OUT"
echo >&2
echo "Encrypted dump: $OUT" >&2
echo "Commit it in homelab-private:  git -C $PRIV add inventory-dumps && git -C $PRIV commit -m 'Proxmox inventory'" >&2
