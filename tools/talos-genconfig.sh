#!/usr/bin/env bash
# tools/talos-genconfig.sh: generate per-node Talos machine configs with talosctl (PLAN.md Phase 5, D30).
#
#   tools/with-master-key.sh tools/talos-genconfig.sh [--out DIR]   real configs (decrypts private secrets)
#   tools/talos-genconfig.sh --examples [--out DIR]                 throwaway secrets + example MACs (CI)
#
# Inputs: talos/factory.yaml (pins), talos/patches/*.yaml, talos/nodes/talos-N.yaml with
# ${TALOS_N_MAC} from homelab-private/talos/talenv.sops.yaml, cluster secrets from
# homelab-private/talos/talsecret.sops.yaml. Every output is validated with
# `talosctl validate --mode metal --strict`.
#
# Output (default: a tmpfs dir, because machine configs embed cluster secrets):
#   talos-1.yaml talos-2.yaml talos-3.yaml talosconfig
set -euo pipefail
umask 077
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
TD="$ROOT/talos"
PRIV="${HOMELAB_PRIVATE:-$ROOT/../homelab-private}"
EXAMPLES=0
OUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --examples) EXAMPLES=1; shift ;;
    --out) OUT="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

CACHE_BIN="${XDG_CACHE_HOME:-$HOME/.cache}/homelab-bin"
TALOSCTL="${TALOSCTL:-$(command -v talosctl || echo "$CACHE_BIN/talosctl")}"
[[ -x "$TALOSCTL" ]] || { echo "talosctl not found (run tools/fetch-clis.sh, or set TALOSCTL)" >&2; exit 1; }
want=$(awk '/^version:/{print $2}' "$TD/factory.yaml")
have=$("$TALOSCTL" version --client --short 2>/dev/null | awk '/Talos/{print $2}')
[[ "$have" == "$want" ]] || { echo "talosctl is $have but factory.yaml pins $want" >&2; exit 1; }

get() { awk -v k="$1:" '$1==k{print $2}' "$TD/factory.yaml"; }
NAME=$(get cluster_name); ENDPOINT=$(get endpoint); K8S=$(get kubernetes_version); SCHEMATIC=$(get schematic_id)

W=$(mktemp -d -p "${XDG_RUNTIME_DIR:-/dev/shm}" homelab-talos.XXXXXX)
trap 'find "$W" -type f -exec shred -u {} + 2>/dev/null; rm -rf "$W"' EXIT
OUT="${OUT:-${XDG_RUNTIME_DIR:-/dev/shm}/homelab-talos-config}"
mkdir -p "$OUT"

if [[ "$EXAMPLES" -eq 1 ]]; then
  "$TALOSCTL" gen secrets -o "$W/secrets.yaml" >/dev/null
  cp "$TD/talenv.example.yaml" "$W/talenv.yaml"
else
  sops decrypt "$PRIV/talos/talsecret.sops.yaml" >"$W/secrets.yaml"
  sops decrypt "$PRIV/talos/talenv.sops.yaml" >"$W/talenv.yaml"
fi

if grep -q 'TODO' "$W/talenv.yaml"; then
  echo "talenv still has TODO values (node MACs, Phase 0 step 7):" >&2; grep TODO "$W/talenv.yaml" | cut -d: -f1 >&2; exit 1
fi

# KEY: "value" lines → exported env for envsubst. Only these names are substituted, so
# literal `$patch` keys in the node patches survive.
VARS=""
while IFS=: read -r k v; do
  [[ "$k" =~ ^[A-Z0-9_]+$ ]] || continue
  v="${v#"${v%%[![:space:]]*}"}"; v="${v%%#*}"; v="${v%"${v##*[![:space:]]}"}"; v="${v%\"}"; v="${v#\"}"
  export "$k=$v"
  VARS="$VARS \${$k}"
done <"$W/talenv.yaml"

"$TALOSCTL" gen config "$NAME" "$ENDPOINT" \
  --with-secrets "$W/secrets.yaml" \
  --kubernetes-version "${K8S#v}" \
  --install-image "factory.talos.dev/metal-installer/$SCHEMATIC:$want" \
  --additional-sans 10.10.30.10 \
  --config-patch "@$TD/patches/all.yaml" \
  --config-patch "@$TD/patches/storage.yaml" \
  --config-patch-control-plane "@$TD/patches/controlplane.yaml" \
  --output-types controlplane,talosconfig \
  -o "$W/gen" --force >/dev/null

for node in "$TD"/nodes/talos-*.yaml; do
  n=$(basename "$node" .yaml)
  envsubst "$VARS" <"$node" >"$W/$n.patch.yaml"
  if grep -q '\${' "$W/$n.patch.yaml"; then echo "$n: unresolved variable in $node" >&2; exit 1; fi
  "$TALOSCTL" machineconfig patch "$W/gen/controlplane.yaml" --patch "@$W/$n.patch.yaml" -o "$OUT/$n.yaml"
  "$TALOSCTL" validate --config "$OUT/$n.yaml" --mode metal --strict >/dev/null
  echo "ok  $n.yaml (validated)"
done
cp "$W/gen/talosconfig" "$OUT/talosconfig"
"$TALOSCTL" --talosconfig "$OUT/talosconfig" config endpoint 10.10.30.11 10.10.30.12 10.10.30.13 >/dev/null
echo "configs in $OUT (contain cluster secrets: tmpfs by default; delete when done)"
