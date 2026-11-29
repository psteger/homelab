#!/bin/bash
# Stage A (PLAN.md §7.1): live USB → installed router. Run on the VyOS live system:
#
#   sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB
#   sudo bash /media/HOMELAB/stage-a.sh
#
# 1. passphrase → decrypt the router render (built and encrypted by `make usb`) into tmpfs
# 2. apply the base render (everything except containers) in the live session, commit, save
# 3. unattended `install image` onto the router's disk (you type YES for the exact disk)
# 4. copy rendered files, mark "Stage B pending", reboot into the installed system
#
# Containers are left for Stage B: images pulled now would stay in the live RAM overlay,
# and a container section without its image would fail on the first boot from disk.
set -euo pipefail
trap 'echo "stage-a: failed at line $LINENO: $BASH_COMMAND" >&2' ERR

D=$(cd "$(dirname "$0")" && pwd)
CONSOLE=${HOMELAB_CONSOLE:-K}
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
grep -q 'BOOT_IMAGE=/live/' /proc/cmdline || { echo "not a VyOS live boot; Stage A only runs from the USB"; exit 1; }

W=$(mktemp -d /dev/shm/homelab-a.XXXXXX)
TARGET_MNT=/mnt/homelab-target
cleanup() {
    mountpoint -q "$TARGET_MNT" && umount "$TARGET_MNT" || true
    find "$W" -type f -exec shred -u {} + 2>/dev/null || true
    rm -rf "$W"
}
trap cleanup EXIT
chown vyos:users "$W"           # VyOS config scripts run as vyos; the dir stays private (0700)
vsh() {   # run a VyOS script (stdin) as the vyos user
    { echo "export VYATTA_PAGER=cat"; echo "source /opt/vyatta/etc/functions/script-template"; cat; } > "$W/s.vsh"
    chown vyos:users "$W/s.vsh"; sudo -u vyos vbash "$W/s.vsh" 2>&1
}

echo "== Stage A: $(cat "$D/state/pinned-revisions" 2>/dev/null | tr '\n' ' ')"
echo "== decrypting the router render (master key passphrase)"
"$D/bin/age" -d -i "$D/age/master.key.age" "$D/render/router.age" | tar -x -C "$W"
python3 - "$W/meta.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
running = json.load(open("/usr/share/vyos/version.json"))["version"]
print(f"   render: host {m['host_name']}, rendered from {m['public_rev'][:12]} / {m['private_rev'][:12]} for VyOS {m['vyos_version']}")
if m["vyos_version"] != running:
    sys.exit(f"render is for VyOS {m['vyos_version']} but this USB booted {running}: rebuild the USB")
PY

echo "== checking the NICs the render uses"
missing=""
for nic in $(sed -n 's/^set interfaces ethernet \([^ ]*\) .*/\1/p' "$W/base.cmds" | sort -u); do
    [ -e "/sys/class/net/$nic" ] || missing="$missing $nic"
done
if [ -n "$missing" ]; then
    echo "missing network interfaces:$missing (present: $(ls /sys/class/net | tr '\n' ' '))"
    if dmesg 2>/dev/null | grep -q -i 'unsupported SFP'; then
        echo "dmesg reports an unsupported SFP+ module. Reboot from the stick and, at the GRUB menu,"
        echo "press 'e', append  ixgbe.allow_unsupported_sfp=1  to the 'linux' line, then Ctrl-X."
        echo "(The installed router gets this option from its pre-config boot script.)"
    fi
    echo "nothing changed"; exit 1
fi
echo "   all present"

echo "== applying the base render in the live session"
# Full replace: delete every top-level node, keep the detected NIC hw-ids, set the render.
echo "run show configuration commands" | vsh > "$W/running.cmds"
# Rendered files the base config refers to (e.g. the TFTP boot script) must exist first.
if [ -d "$W/files" ]; then (cd "$W/files" && find . -type f) | while read -r f; do
    install -D -m "$(stat -c %a "$W/files/$f")" "$W/files/$f" "/${f#./}"
done; fi
{
    echo "configure"
    awk '/^set /{print $2}' "$W/running.cmds" | sort -u | sed 's/^/delete /'
    grep -E '^set interfaces ethernet \S+ hw-id ' "$W/running.cmds" || true
    cat "$W/base.cmds"
    echo "commit"
    echo "save"
    echo "exit"
} | vsh > "$W/commit.log" || true
if grep -q -E 'Commit failed|\[\[.*\]\] failed|Set failed|is not valid' "$W/commit.log"; then
    grep -E -B3 'failed|not valid' "$W/commit.log" | head -40
    echo "base render rejected by the live system; nothing installed"; exit 1
fi
echo "   committed and saved"

echo "== installing to disk"
EXPECT=$(python3 -c "import json;print(json.dumps(json.load(open('$W/meta.json')).get('install_disk') or {}))")
python3 "$D/vyos-install.py" --data-mount "$D" --expect "$EXPECT" --console "$CONSOLE" | tee "$W/install.log"
TARGET=$(sed -n 's/^HOMELAB_TARGET=//p' "$W/install.log")
[ -n "$TARGET" ] || { echo "install did not complete"; exit 1; }

echo "== finishing the installed image"
ROOT=$(lsblk -l -n -p -o PATH,FSTYPE "$TARGET" | awk '$2=="ext4"{print $1}' | tail -1)
[ -n "$ROOT" ] || { echo "no ext4 root partition found on $TARGET"; exit 1; }
mkdir -p "$TARGET_MNT" && mount "$ROOT" "$TARGET_MNT"
IMG=""
for d in "$TARGET_MNT"/boot/*/; do
    if [ -d "${d}rw" ]; then IMG=$(basename "$d"); break; fi
done
[ -n "$IMG" ] || { echo "no installed image found on $ROOT"; exit 1; }
RW="$TARGET_MNT/boot/$IMG/rw"
CFG="$RW/opt/vyatta/etc/config"
cmp -s /opt/vyatta/etc/config/config.boot "$CFG/config.boot" \
    || { echo "installed config.boot differs from the live render"; exit 1; }
if [ -d "$W/files" ]; then (cd "$W/files" && find . -type f) | while read -r f; do
    p="/${f#./}"
    case "$p" in /config/*) dst="$CFG/${p#/config/}" ;; *) dst="$RW$p" ;; esac
    install -D -m "$(stat -c %a "$W/files/$f")" "$W/files/$f" "$dst"
done; fi
# Boot from NVMe even with a live USB plugged in (Stage B needs the stick). VyOS installs
# Debian's signed GRUB behind shim; its built-in prefix is /EFI/debian. When that's missing it
# falls back to `search --file /.disk/info`, which finds the live stick and boots its menu.
# A copy of VyOS's own EFI/VyOS/grub.cfg (search by root-fs UUID) there closes that path.
ESP=$(lsblk -l -n -p -o PATH,PARTTYPE "$TARGET" | awk 'tolower($2)=="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"{print $1}' | head -1)
[ -n "$ESP" ] || { echo "no EFI system partition on $TARGET"; exit 1; }
mkdir -p /mnt/homelab-esp && mount "$ESP" /mnt/homelab-esp
[ -f /mnt/homelab-esp/EFI/VyOS/grub.cfg ] || { umount /mnt/homelab-esp; echo "no EFI/VyOS/grub.cfg on $ESP"; exit 1; }
mkdir -p /mnt/homelab-esp/EFI/debian
cp /mnt/homelab-esp/EFI/VyOS/grub.cfg /mnt/homelab-esp/EFI/debian/grub.cfg
umount /mnt/homelab-esp
install -d -m 0750 "$CFG/homelab"
{ date -u +%FT%TZ; cat "$D/state/pinned-revisions" 2>/dev/null; } > "$CFG/homelab/stage-b-pending"
install -D -m 0644 "$D/stage-b-login.sh" "$RW/etc/profile.d/homelab-stage-b.sh"
chgrp -R vyattacfg "$CFG/homelab" 2>/dev/null || true
sync
umount "$TARGET_MNT"
echo "== Stage A done: image $IMG on $TARGET. Leave the USB in; Stage B needs it."
if [ "${HOMELAB_NO_REBOOT:-}" = 1 ]; then exit 0; fi
echo "   rebooting in 10 s (Ctrl-C to stay)"; sleep 10; reboot
