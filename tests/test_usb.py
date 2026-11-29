"""Bootstrap USB pieces that don't need a VM (the VM test covers the rest)."""

import importlib.util
import io
import json
import tarfile

import pytest

from homelab import render_vyos, usb
from homelab.config import PUBLIC_ROOT, Sources, load_network

spec = importlib.util.spec_from_file_location("vyos_install", PUBLIC_ROOT / "bootstrap/usb/files/vyos-install.py")
vi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vi)

MODEL = load_network(Sources(examples=True))


def test_base_has_no_container_definitions_but_keeps_networks():
    base, full = usb.split(render_vyos.render(MODEL).commands)
    assert not [c for c in base if c.startswith("set container name ")]
    assert [c for c in base if c.startswith("set container network ")]
    assert [c for c in full if c.startswith("set container name pihole ")]


def test_render_tar_contents_and_modes():
    data = usb.render_tar(MODEL, {"render_id": "x", "vyos_version": "v"})
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        names = {m.name: m for m in t.getmembers()}
        assert {"meta.json", "base.cmds", "full.cmds"} <= set(names)
        assert names["files/config/scripts/vyos-preconfig-bootup.script"].mode == 0o755
        assert names["files/config/tftpboot/autoexec.ipxe"].mode == 0o644
        assert names["meta.json"].mode == 0o600
        assert json.load(t.extractfile("meta.json"))["render_id"] == "x"


DISKS = [
    {"path": "/dev/sda", "type": "disk", "size": 32 * 10**9, "tran": "usb", "model": "Stick", "serial": "U1"},
    {"path": "/dev/nvme0n1", "type": "disk", "size": 256 * 10**9, "tran": "nvme", "model": "PM991", "serial": "S4EV1"},
    {"path": "/dev/sdb", "type": "disk", "size": 500 * 10**9, "tran": "sata", "model": "SSD", "serial": "X9"},
]


def cands(monkeypatch, protected=("/dev/sda",)):
    monkeypatch.setattr(vi, "lsblk", lambda: DISKS)
    it = iter(protected + (None,) * 3)
    monkeypatch.setattr(vi, "disk_of", lambda _p: next(it))
    return vi.candidates("/media/HOMELAB")


def test_usb_stick_and_protected_disks_never_candidates(monkeypatch):
    c, why = cands(monkeypatch, protected=("/dev/sdb",))
    assert [d["path"] for d in c] == ["/dev/nvme0n1"]
    assert any("USB disk" in w for w in why) and any("HOMELAB" in w for w in why)


def test_two_internal_disks_need_a_recorded_identity(monkeypatch):
    c, _ = cands(monkeypatch)
    with pytest.raises(SystemExit, match="refusing to guess"):
        vi.choose(c, {})
    assert vi.choose(c, {"serial": "S4EV1"})["path"] == "/dev/nvme0n1"


def test_recorded_identity_must_match_exactly_one(monkeypatch):
    c, _ = cands(monkeypatch)
    with pytest.raises(SystemExit, match="refusing to install"):
        vi.choose(c, {"serial": "NOPE"})


def test_build_private_mode(tmp_path, monkeypatch):
    """The real-config branch of usb.build (the VM test uses examples): private bundle
    encrypted, dirty-tree refusal, deploy keys copied, pins recorded. Needs age-keygen."""
    import shutil
    import subprocess

    if not shutil.which("age-keygen"):
        pytest.skip("age-keygen not installed")
    priv = tmp_path / "homelab-private"
    priv.mkdir()
    git = ["git", "-C", str(priv), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", str(priv)], check=True)
    (priv / "README.md").write_text("x\n")
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    rev = subprocess.run(["git", "-C", str(priv), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    secrets = tmp_path / "secrets"
    (secrets / "age").mkdir(parents=True)
    (secrets / "deploy-keys").mkdir()
    ident = tmp_path / "id.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(ident)], capture_output=True, text=True, check=True).stdout
    (secrets / "age/recipients-recovery.txt").write_text(pub)
    (secrets / "age/master.key.age").write_text("placeholder\n")
    (secrets / "deploy-keys/homelab-private.age").write_text("encrypted\n")

    monkeypatch.setattr(usb, "load_network", lambda src: MODEL)
    src = Sources(private=priv)
    out = tmp_path / "data"
    meta = usb.build(out, src, secrets / "age", allow_dirty=True, log=lambda *_: None)
    assert meta["private_rev"] == rev
    assert f"homelab-private {rev}" in (out / "state/pinned-revisions").read_text()
    assert (out / "deploy-keys/homelab-private.age").exists()
    b = subprocess.run([str(usb.age_binary()), "-d", "-i", str(ident), str(out / "bundles/homelab-private.bundle.age")],
                       capture_output=True, check=True).stdout
    (tmp_path / "p.bundle").write_bytes(b)
    subprocess.run(["git", "clone", "-q", str(tmp_path / "p.bundle"), str(tmp_path / "clone")], check=True,
                   capture_output=True)
    assert (tmp_path / "clone/README.md").exists()

    (priv / "README.md").write_text("dirty\n")
    with pytest.raises(usb.ConfigError, match="uncommitted"):
        usb.build(tmp_path / "data2", src, secrets / "age", log=lambda *_: None)
