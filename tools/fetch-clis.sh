#!/usr/bin/env bash
# tools/fetch-clis.sh: download the pinned CLIs the tooling needs into ~/.cache/homelab-bin
# (no system install; the tools look there automatically).
#   talosctl, kubectl  versions from talos/factory.yaml (must match the cluster)
#   helm, kustomize, kubeconform, flux: latest releases
# sops, age and gitleaks come from dnf:  sudo dnf install age gitleaks sops
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
B="${XDG_CACHE_HOME:-$HOME/.cache}/homelab-bin"
mkdir -p "$B"
cd "$B"
gh_latest() { curl -fsSL "https://api.github.com/repos/$1/releases/latest" | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -1; }

V=$(awk '/^version:/{print $2}' "$ROOT/talos/factory.yaml")
curl -fsSL -o talosctl "https://github.com/siderolabs/talos/releases/download/$V/talosctl-linux-amd64"
KV=$(awk '/^kubernetes_version:/{print $2}' "$ROOT/talos/factory.yaml")
curl -fsSL -o kubectl "https://dl.k8s.io/release/$KV/bin/linux/amd64/kubectl"
echo "$(curl -fsSL "https://dl.k8s.io/release/$KV/bin/linux/amd64/kubectl.sha256")  kubectl" | sha256sum -c --quiet -
H=$(gh_latest helm/helm)
curl -fsSL "https://get.helm.sh/helm-$H-linux-amd64.tar.gz" | tar xz --strip-components=1 linux-amd64/helm
K=$(curl -fsSL "https://api.github.com/repos/kubernetes-sigs/kustomize/releases" | sed -n 's/.*"tag_name": *"\(kustomize\/[^"]*\)".*/\1/p' | head -1)
curl -fsSL "https://github.com/kubernetes-sigs/kustomize/releases/download/$K/kustomize_${K#kustomize/}_linux_amd64.tar.gz" | tar xz kustomize
KC=$(gh_latest yannh/kubeconform)
curl -fsSL "https://github.com/yannh/kubeconform/releases/download/$KC/kubeconform-linux-amd64.tar.gz" | tar xz kubeconform
F=$(gh_latest fluxcd/flux2)
curl -fsSL "https://github.com/fluxcd/flux2/releases/download/$F/flux_${F#v}_linux_amd64.tar.gz" | tar xz flux
chmod +x talosctl kubectl helm kustomize kubeconform flux
echo "installed in $B: talosctl $V, kubectl $KV, helm $H, ${K#kustomize/}, kubeconform $KC, flux $F"
echo "optional, for your shell:  export PATH=\"$B:\$PATH\""
