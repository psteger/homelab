# Installed by Stage A into the router image (/etc/profile.d). Shown at login until Stage B
# has finished; Stage B removes /config/homelab/stage-b-pending.
if [ -f /config/homelab/stage-b-pending ] && [ -t 0 ] && [ -z "${HOMELAB_STAGE_B_SHOWN:-}" ]; then
    export HOMELAB_STAGE_B_SHOWN=1
    cat <<'EOF'

  ==== homelab: Stage B pending ====
  The router runs its base config. Stage B adds the containers (Pi-hole, Tailscale) and
  continues the bootstrap. With the USB still plugged in:

    sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB
    sudo bash /media/HOMELAB/stage-b.sh

EOF
fi
