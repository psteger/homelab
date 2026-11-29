"""The tools image's pins agree with the rest of the repo."""

import re

from homelab.config import PUBLIC_ROOT, load_yaml
from homelab.usb import lock

CF = (PUBLIC_ROOT / "bootstrap/container/Containerfile").read_text()


def arg(name: str) -> str:
    return re.search(rf"^ARG {name}=(\S+)$", CF, re.M).group(1)


def test_talosctl_and_kubectl_match_the_cluster():
    f = load_yaml(PUBLIC_ROOT / "talos/factory.yaml")
    assert arg("TALOS_VERSION") == f["version"]
    assert arg("KUBECTL_VERSION") == f["kubernetes_version"]


def test_age_matches_the_usb_binary():
    lk = lock("age.lock")
    assert (arg("AGE_VERSION"), arg("AGE_SHA256")) == (lk["version"], lk["sha256"])


def test_every_download_has_a_checksum():
    versions = re.findall(r"^ARG (\w+)_VERSION=", CF, re.M)
    for v in versions:
        sha = "TALOSCTL" if v == "TALOS" else v
        assert re.search(rf"^ARG {sha}_SHA256=[0-9a-f]{{64}}$", CF, re.M), v
