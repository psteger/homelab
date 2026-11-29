#!/bin/sh
# `homelab ...` from the pinned public checkout (see Containerfile).
set -eu
: "${HOMELAB_PUBLIC:?set HOMELAB_PUBLIC to a homelab checkout}"
[ -d "$HOMELAB_PUBLIC/tools/homelab" ] || { echo "no homelab checkout at $HOMELAB_PUBLIC" >&2; exit 2; }
export PYTHONPATH="$HOMELAB_PUBLIC/tools${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m homelab.cli "$@"
