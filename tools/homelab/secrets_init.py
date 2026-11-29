"""Create the private secret files (PLAN.md §5, D29) without ever writing plaintext to disk.

Values that can be random are generated; values only the operator can supply are set to
"TODO: <where to get it>". The renderers refuse to run while any TODO remains, and say
which. Encryption needs only the PUBLIC recipients in homelab-private/.sops.yaml, so this
runs without the master key. Existing files are never touched.

Rotate any generated value later with `sops edit <file>`.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
from pathlib import Path

import yaml

from .config import ConfigError


def _sha512_crypt(password: str) -> str:
    if not shutil.which("openssl"):
        raise ConfigError("openssl is needed to hash the console password")
    return subprocess.run(["openssl", "passwd", "-6", "-stdin"], input=password, text=True,
                          capture_output=True, check=True).stdout.strip()


def _vyos() -> dict:
    console = secrets.token_urlsafe(18)
    return {
        "console_password": console,
        "console_password_hash": _sha512_crypt(console),
        "api_key": secrets.token_hex(32),
        "wireguard_private_key": "TODO: the OLD WireGuard server's private key (Proxmox dump, etc/wireguard/*.conf) - docs/runbooks/phase0.md step 4",
        "pihole_web_password": secrets.token_urlsafe(18),
        "tailscale_authkey": "TODO: Tailscale admin console auth key, tag:router - phase0.md step 9",
        "cloudflare_api_token": "TODO: Cloudflare zone-scoped DNS-edit token - phase0.md step 1",
    }


def _switch() -> dict:
    return {"snmp_community": secrets.token_hex(16)}


def _power() -> dict:
    return {
        "ipmi_user": "TODO: iDRAC IPMI user - phase0.md step 5",
        "ipmi_password": "TODO: iDRAC IPMI password - phase0.md step 5",
    }


def _automation_ssh() -> dict:
    """ed25519 key for Stage B and the network reconciler. Generated in tmpfs, then shredded."""
    import tempfile
    d = tempfile.mkdtemp(dir="/dev/shm" if Path("/dev/shm").is_dir() else None)
    try:
        k = Path(d) / "k"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "homelab-automation", "-f", str(k)], check=True)
        return {"private_key": k.read_text(), "public_key": (Path(d) / "k.pub").read_text().strip()}
    finally:
        for f in Path(d).iterdir():
            subprocess.run(["shred", "-u", str(f)], check=False)
        Path(d).rmdir()


def _talsecret() -> dict:
    """Talos cluster secrets (CA keys, tokens) from `talosctl gen secrets`, via tmpfs."""
    import os
    import tempfile
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "homelab-bin" / "talosctl"
    talosctl = os.environ.get("TALOSCTL") or shutil.which("talosctl") or (str(cache) if cache.exists() else None)
    if not talosctl:
        raise ConfigError("talosctl not found (set TALOSCTL) - needed for talos/talsecret")
    d = tempfile.mkdtemp(dir="/dev/shm" if Path("/dev/shm").is_dir() else None)
    try:
        f = Path(d) / "s.yaml"
        subprocess.run([talosctl, "gen", "secrets", "-o", str(f)], check=True, capture_output=True)
        return yaml.safe_load(f.read_text())
    finally:
        for x in Path(d).iterdir():
            subprocess.run(["shred", "-u", str(x)], check=False)
        Path(d).rmdir()


def _talenv() -> dict:
    return {f"TALOS_{n}_MAC": f"TODO: talos-{n} NIC MAC (Phase 0 step 7)" for n in (1, 2, 3)}


def _k8s_secret(name: str, ns: str, data: dict) -> dict:
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns}, "stringData": data}


def _cluster_settings() -> dict:
    return _k8s_secret("cluster-settings", "flux-system", {
        "DOMAIN": "TODO: the domain bought in Phase 0 step 1",
        "ACME_EMAIL": "TODO: email for Let's Encrypt expiry notices",
    })


def _cloudflare_k8s() -> dict:
    return _k8s_secret("cloudflare-api-token", "cert-manager", {
        "api-token": "TODO: same Cloudflare DNS-edit token as the router's (Phase 0 step 1)",
    })


OVERRIDES_SKELETON = """\
# Identifying, not secret (PLAN.md D29). Deep-merged over homelab/network/vyos/values.yaml.
# Schema and examples: homelab/network/overrides.example.yaml. TODO values block rendering.
domain: "TODO: the domain bought in Phase 0 step 1"

admin_ssh_keys: {}       # add your workstation key: { workstation: { type: ssh-ed25519, key: AAAA... } }

wireguard:
  address: "TODO: the OLD WireGuard server tunnel address, e.g. 10.x.y.1/24 (Phase 0 step 4)"
  peers: {}              # slate-ax: { public_key: ..., allowed_ips: [10.x.y.2/32] }

port_forwards: []        # from the Calix inventory (Phase 0 step 2); targets in the servers VLAN only
"""


TARGETS = {
    "network/vyos/secrets.sops.yaml": _vyos,
    "network/switch/secrets.sops.yaml": _switch,
    "power/secrets.sops.yaml": _power,
    "network/automation-ssh.sops.yaml": _automation_ssh,
    "talos/talsecret.sops.yaml": _talsecret,
    "talos/talenv.sops.yaml": _talenv,
    "kubernetes/secrets/flux-system/cluster-settings.sops.yaml": _cluster_settings,
    "kubernetes/secrets/cert-manager/cloudflare-api-token.sops.yaml": _cloudflare_k8s,
}


def encrypt_to(private: Path, rel: str, data: dict) -> None:
    """sops-encrypt `data` into private/rel, reading plaintext from stdin only."""
    out = private / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    plain = yaml.safe_dump(data, sort_keys=False)
    res = subprocess.run(
        ["sops", "encrypt", "--filename-override", rel, "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
        cwd=private, input=plain, text=True, capture_output=True,
    )
    if res.returncode:
        raise ConfigError(f"sops failed for {rel}: {res.stderr.strip()}")
    out.write_text(res.stdout)


def init(private: Path) -> list[str]:
    if not (private / ".sops.yaml").exists():
        raise ConfigError(f"{private}/.sops.yaml missing: run tools/age-keygen.sh first")
    if not shutil.which("sops"):
        raise ConfigError("sops is not installed")
    report = []
    for rel, make in TARGETS.items():
        if (private / rel).exists():
            report.append(f"exists, left alone: {rel}")
            continue
        data = make()
        encrypt_to(private, rel, data)
        todo = [t.split(" (")[0] for t in find_todos(data)]
        report.append(f"created: {rel}" + (f"  (you fill in: {', '.join(todo)})" if todo else ""))
    ov = private / "network/overrides.yaml"
    if ov.exists():
        report.append("exists, left alone: network/overrides.yaml")
    else:
        ov.write_text(OVERRIDES_SKELETON)
        report.append("created: network/overrides.yaml  (you fill in: domain, wireguard.address, peers)")
    return report


def find_todos(d, prefix="") -> list[str]:
    out = []
    if isinstance(d, dict):
        for k, v in d.items():
            out += find_todos(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(d, list):
        for i, v in enumerate(d):
            out += find_todos(v, f"{prefix}[{i}]")
    elif isinstance(d, str) and d.startswith("TODO"):
        out.append(f"{prefix} ({d.split(':', 1)[-1].strip()})")
    return out


def todos(sec: dict, label: str) -> None:
    """Raise if any secret value is still a TODO placeholder."""
    missing = find_todos(sec)
    if missing:
        raise ConfigError(f"{label} still has TODO values - fill them in:\n  " + "\n  ".join(missing))
