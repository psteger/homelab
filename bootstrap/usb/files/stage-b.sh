#!/bin/bash
# Stage B, router step (PLAN.md §7.2, CP1). Run on the installed router after Stage A:
#
#   sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB
#   sudo bash /media/HOMELAB/stage-b.sh
#   sudo bash /media/HOMELAB/stage-b.sh --verify-base   # only show drift from the base render
#
# Second passphrase prompt (the key is never kept across the reboot) → pull the pinned
# router images → full render with commit-confirm → health (WAN, Pi-hole DNS) → confirm +
# save. If health fails nothing is confirmed and VyOS reloads the base config by itself.
set -euo pipefail
trap 'echo "stage-b: failed at line $LINENO: $BASH_COMMAND" >&2' ERR

D=$(cd "$(dirname "$0")" && pwd)
CONFIRM_MIN=${HOMELAB_CONFIRM_MINUTES:-10}
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[ "${1:-}" = --verify-base ] || [ -f /config/homelab/stage-b-pending ] || { echo "no Stage B pending on this router"; exit 0; }
grep -q 'BOOT_IMAGE=/live/' /proc/cmdline && { echo "this is the live USB system; Stage B runs on the installed router"; exit 1; }

W=$(mktemp -d /dev/shm/homelab-b.XXXXXX)
chown vyos:users "$W"           # VyOS config scripts run as vyos; the dir stays private (0700)
trap 'find "$W" -type f -exec shred -u {} + 2>/dev/null || true; rm -rf "$W"' EXIT
vsh() {   # run a VyOS script as the vyos user; output to stdout
    { echo "export VYATTA_PAGER=cat"; echo "source /opt/vyatta/etc/functions/script-template"; cat; } > "$W/s.vsh"
    chown vyos "$W/s.vsh"; sudo -u vyos vbash "$W/s.vsh" 2>&1
}

echo "== decrypting the router render (master key passphrase)"
"$D/bin/age" -d -i "$D/age/master.key.age" "$D/render/router.age" | tar -x -C "$W"
chown -R vyos:users "$W"
python3 - "$W/meta.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
running = json.load(open("/usr/share/vyos/version.json"))["version"]
if m["vyos_version"] != running:
    sys.exit(f"render is for VyOS {m['vyos_version']} but the router runs {running}")
PY
PIHOLE=$(python3 -c "import json;print(json.load(open('$W/meta.json'))['pihole'])")
echo "run show configuration commands" | vsh > "$W/running.cmds"
replace_with() {   # $1 = commands file; full replace keeping the detected NIC hw-ids
    echo "configure"
    awk '/^set /{print $2}' "$W/running.cmds" | sort -u | sed 's/^/delete /'
    grep -E '^set interfaces ethernet \S+ hw-id ' "$W/running.cmds" || true
    cat "$1"
}

if [ "${1:-}" = --verify-base ]; then
    out=$({ replace_with "$W/base.cmds"; echo "compare"; echo "exit discard"; } | vsh || true)   # exit discard returns 1
    if echo "$out" | grep -q '^[+-]'; then
        echo "DRIFT from the base render:"; echo "$out" | grep -E '^[+-]|^\[' | head -60; exit 1
    fi
    echo "BASE-MATCH: running config equals the base render"; exit 0
fi

echo "== pulling pinned router images"
for img in $(sed -n "s/^set container name [^ ]* image '\(.*\)'$/\1/p" "$W/full.cmds" | sort -u); do
    if podman image exists "$img"; then echo "   have ${img%@*}"; continue; fi
    for try in 1 2 3 4 5 6; do
        out=$(echo "run add container image $img" | vsh || true)
        podman image exists "$img" && { echo "   pulled ${img%@*}"; break; }
        echo "   pull failed (try $try): $(echo "$out" | tail -1)"; sleep 10
    done
    podman image exists "$img" || { echo "cannot pull $img (WAN up? DNS?): nothing changed"; exit 1; }
done

echo "== container volume directories"
sed -n "s/^set container name [^ ]* volume [^ ]* source '\(.*\)'$/\1/p" "$W/full.cmds" | sort -u | while read -r d; do
    mkdir -p "$d"; echo "   $d"
done

echo "== full render with commit-confirm $CONFIRM_MIN"
echo "run show configuration commands" | vsh > "$W/running.cmds"
{
    replace_with "$W/full.cmds"
    echo "commit-confirm $CONFIRM_MIN no-prompt"
    echo "exit"
} | vsh > "$W/commit.log" || true      # judged by its output below
if grep -q -E 'Commit failed|\[\[.*\]\] failed|Set failed|is not valid' "$W/commit.log"; then
    grep -E -B3 'failed|not valid' "$W/commit.log" | head -40
    # commit-confirm arms its reload timer before committing; disarm it (nothing was applied)
    printf 'configure\nconfirm\nexit\n' | vsh >/dev/null || true
    echo "full render rejected; the base config is still active"; exit 1
fi

echo "== health checks (up to 3 minutes)"
ok=""
for i in $(seq 1 18); do
    sleep 10
    if /bin/ping -c2 -W3 1.1.1.1 >/dev/null 2>&1 \
       && dig +short +time=3 +tries=1 @"$PIHOLE" one.one.one.one 2>/dev/null | grep -q '^1\.1\.1\.1$'; then
        ok=1; break
    fi
done
if [ -z "$ok" ]; then
    echo "health FAILED (WAN or Pi-hole at $PIHOLE): not confirming."
    echo "VyOS reloads the base config within $CONFIRM_MIN minutes. podman logs pihole may say why."
    exit 1
fi
printf 'configure\nconfirm\nsave\nexit\n' | vsh > "$W/confirm.log" || true
grep -q -i -E 'error|failed' "$W/confirm.log" && { cat "$W/confirm.log"; exit 1; }
mv /config/homelab/stage-b-pending /config/homelab/stage-b-router-done
echo "== CP1 reached: full router config confirmed and saved; Pi-hole answers at $PIHOLE"
echo "   Next (PLAN.md §7.2 step 3): switch, verification, Talos and Flux from the bootstrap container."
