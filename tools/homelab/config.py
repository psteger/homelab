"""Load and merge the public repo, the private repo and secrets (PLAN.md §6, D29).

Two modes:
  * examples: public files plus the *.example.yaml placeholders (CI, tests).
  * private:  public files plus homelab-private overrides, inventory and
              SOPS-decrypted secrets (needs the master or cluster key).
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# The public checkout. In the tools container the code runs from the pinned checkout itself,
# so this is normally the code's own repo; HOMELAB_PUBLIC overrides it.
PUBLIC_ROOT = Path(os.environ.get("HOMELAB_PUBLIC") or Path(__file__).resolve().parents[2])


class ConfigError(Exception):
    pass


def load_yaml(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError as e:
        raise ConfigError(f"missing file: {path}") from e


def deep_merge(base: Any, override: Any) -> Any:
    """Return base with override merged in. Dicts merge recursively; anything else replaces."""
    if isinstance(base, dict) and isinstance(override, dict):
        out = copy.deepcopy(base)
        for k, v in override.items():
            out[k] = deep_merge(out[k], v) if k in out else copy.deepcopy(v)
        return out
    return copy.deepcopy(override)


def sops_decrypt(path: Path) -> Any:
    if not shutil.which("sops"):
        raise ConfigError("sops is not installed (sudo dnf install sops)")
    try:
        out = subprocess.run(
            ["sops", "decrypt", "--output-type", "yaml", str(path)],
            check=True, capture_output=True, text=True,
        ).stdout
    except subprocess.CalledProcessError as e:
        hint = ("" if os.environ.get("SOPS_AGE_KEY_FILE") else
                "\n  hint: run it as `tools/with-master-key.sh <command>` (asks for the master passphrase once)")
        raise ConfigError(f"sops could not decrypt {path}: {e.stderr.strip().splitlines()[0]}{hint}") from e
    return yaml.safe_load(out) or {}


@dataclass
class Sources:
    public: Path = PUBLIC_ROOT
    private: Path | None = None
    examples: bool = False

    @classmethod
    def from_args(cls, private: str | None, examples: bool) -> "Sources":
        if examples:
            return cls(examples=True)
        p = private or os.environ.get("HOMELAB_PRIVATE")
        if not p:
            sibling = PUBLIC_ROOT.parent / "homelab-private"
            p = str(sibling) if sibling.is_dir() else None
        if not p:
            raise ConfigError("no private repo: pass --private PATH, set HOMELAB_PRIVATE, or use --examples")
        return cls(private=Path(p).resolve())

    # -- individual inputs --------------------------------------------------

    def overrides(self) -> dict:
        if self.examples:
            return load_yaml(self.public / "network/overrides.example.yaml")
        f = self.private / "network/overrides.yaml"
        return load_yaml(f) if f.exists() else {}

    def inventory(self) -> dict:
        if self.examples:
            return load_yaml(self.public / "inventory/hosts.example.yaml")
        f = self.private / "inventory/hosts.yaml"
        return load_yaml(f) if f.exists() else {"hosts": {}}

    def secrets(self, rel: str) -> dict:
        """rel like 'network/vyos/secrets' → .example.yaml (public) or .sops.yaml (private)."""
        if self.examples:
            return load_yaml(self.public / f"{rel}.example.yaml")
        return sops_decrypt(self.private / f"{rel}.sops.yaml")


def load_network(src: Sources) -> dict:
    """Everything the network renderers need, merged."""
    pub = src.public
    values = deep_merge(load_yaml(pub / "network/vyos/values.yaml"), src.overrides())
    return {
        "vlans": load_yaml(pub / "network/vlans.yaml"),
        "values": values,
        "firewall": load_yaml(pub / "network/vyos/firewall.yaml"),
        "suricata": load_yaml(pub / "network/vyos/suricata.yaml")["suricata"],
        "switch": load_yaml(pub / "network/switch/icx6610.yaml"),
        "talos": load_yaml(pub / "talos/factory.yaml"),
        "inventory": src.inventory().get("hosts") or {},
        "secrets": {
            "vyos": src.secrets("network/vyos/secrets"),
            "switch": src.secrets("network/switch/secrets"),
            "automation_ssh": src.secrets("network/automation-ssh"),
        },
    }
