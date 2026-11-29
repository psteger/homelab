#!/usr/bin/env bash
# tools/with-master-key.sh: run ONE command with the master age key available to sops.
#
#   tools/with-master-key.sh uv run homelab render vyos
#   tools/with-master-key.sh sops edit ../homelab-private/network/vyos/secrets.sops.yaml
#
# Asks for the master passphrase once, decrypts the key into tmpfs, exports
# SOPS_AGE_KEY_FILE for the command, and shreds the key when the command exits
# (including on Ctrl-C). Run it yourself in a terminal: the passphrase prompt needs a TTY.
set -euo pipefail
umask 077
REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
KEY_AGE="${HOMELAB_MASTER_KEY:-$REPO_ROOT/bootstrap/usb/secrets/age/master.key.age}"
[[ $# -gt 0 ]] || { echo "usage: $0 <command> [args...]" >&2; exit 2; }
[[ -f "$KEY_AGE" ]] || { echo "master key not found: $KEY_AGE (set HOMELAB_MASTER_KEY)" >&2; exit 1; }

TMPBASE=""
for d in "${XDG_RUNTIME_DIR:-}" /dev/shm; do
  if [[ -n "$d" && -d "$d" && -w "$d" && "$(stat -f -c %T "$d")" == tmpfs ]]; then TMPBASE="$d"; break; fi
done
[[ -n "$TMPBASE" ]] || { echo "no tmpfs available; refusing to write the key to disk" >&2; exit 1; }

KEY=$(mktemp -p "$TMPBASE" homelab-master.XXXXXXXX)
trap 'shred -u "$KEY" 2>/dev/null || rm -f "$KEY"' EXIT
trap 'exit 130' INT TERM HUP
age -d -o "$KEY" "$KEY_AGE"
SOPS_AGE_KEY_FILE="$KEY" "$@"
