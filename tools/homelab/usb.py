"""Build the bootstrap USB (PLAN.md §5, §7.4, D34).

  homelab usb build  → data dir: Stage A/B scripts, static age, master.key.age, the router
                       render encrypted to the recovery recipients, git bundles, pins
  homelab usb image  → usb.img: the pinned VyOS ISO byte-for-byte, plus a FAT32 partition
                       labelled HOMELAB appended after it (no root needed)
  make -C bootstrap/usb usb DEV=/dev/sdX → writes usb.img to the stick (operator)

The render is built in memory and piped into `age -e`; plaintext never touches disk. The
data dir holds only encrypted material and public scripts.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

from . import render_vyos
from .config import PUBLIC_ROOT, ConfigError, Sources, load_network
from .net import Addressing

USB = PUBLIC_ROOT / "bootstrap/usb"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
SCRIPTS = ["stage-a.sh", "stage-b.sh", "stage-b-login.sh", "vyos-install.py"]


def lock(name: str) -> dict:
    return dict(l.split("=", 1) for l in (USB / name).read_text().splitlines() if l and not l.startswith("#"))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(lk: dict, cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / lk["url"].rsplit("/", 1)[1]
    if not f.exists():
        subprocess.run(["curl", "-fsSL", "-o", str(f), lk["url"]], check=True)
    if sha256(f) != lk["sha256"]:
        f.unlink()
        raise ConfigError(f"checksum mismatch for {lk['url']}")
    return f


def age_binary() -> Path:
    lk = lock("age.lock")
    out = CACHE / "homelab-bin" / f"age-{lk['version']}"
    if not out.exists():
        tgz = fetch(lk, CACHE / "homelab-bin")
        with tarfile.open(tgz) as t:
            member = t.extractfile("age/age")
            out.write_bytes(member.read())
        out.chmod(0o755)
    return out


def git_rev(repo: Path) -> tuple[str, bool]:
    rev = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout.strip())
    return rev, dirty


def split(commands: list[str]) -> tuple[list[str], list[str]]:
    """Base = everything except container definitions (networks stay: they need no image)."""
    base = [c for c in commands if not c.startswith("set container name ")]
    return base, commands


def render_tar(model: dict, meta: dict) -> bytes:
    r = render_vyos.render(model)
    base, full = split(r.commands)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        def add(name: str, data: str, mode: int = 0o600) -> None:
            b = data.encode()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(b), mode, int(time.time())
            t.addfile(ti, io.BytesIO(b))
        add("meta.json", json.dumps(meta, indent=2) + "\n")
        add("base.cmds", "\n".join(base) + "\n")
        add("full.cmds", "\n".join(full) + "\n")
        for path, content in r.files.items():
            add("files" + path, content, 0o755 if render_vyos.executable(path) else 0o644)
    return buf.getvalue()


def age_encrypt(data: bytes, recipients: Path, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(age_binary()), "-e", "-R", str(recipients), "-o", str(out)], input=data, check=True)


def build(out: Path, src: Sources, key_dir: Path, allow_dirty: bool = False, log=print, tweak=None) -> dict:
    """Assemble the data partition contents in `out` (must be empty or absent)."""
    if out.exists() and any(out.iterdir()):
        raise ConfigError(f"{out} is not empty")
    for f in ("master.key.age", "recipients-recovery.txt"):
        if not (key_dir / f).exists():
            raise ConfigError(f"missing {key_dir / f} (tools/age-keygen.sh creates it)")
    model = load_network(src)
    if tweak:                       # tests only (e.g. a known console password in the VM)
        tweak(model)
    pub_rev, pub_dirty = git_rev(PUBLIC_ROOT)
    if src.examples:
        priv_rev, priv_dirty = "examples", False
    else:
        priv_rev, priv_dirty = git_rev(src.private)
    if (pub_dirty or priv_dirty) and not allow_dirty:
        raise ConfigError("uncommitted changes: the USB must render from committed revisions (or --allow-dirty)")
    addr = Addressing(model["vlans"])
    inv = src.inventory().get("router") or {}
    meta = {
        "render_id": str(uuid.uuid4()),
        "host_name": model["values"]["hostname"],
        "vyos_version": lock("vyos.lock")["version"],
        "public_rev": pub_rev, "private_rev": priv_rev,
        "pihole": str(addr.reservation("containers.pihole")),
        "install_disk": inv.get("install_disk") or {},
        "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    out.mkdir(parents=True, exist_ok=True)
    age_encrypt(render_tar(model, meta), key_dir / "recipients-recovery.txt", out / "render/router.age")
    log(f"   render encrypted ({meta['host_name']}, {pub_rev[:12]} / {priv_rev[:12]})")

    for s in SCRIPTS:
        shutil.copy(USB / "files" / s, out / s)
    (out / "bin").mkdir()
    shutil.copy(age_binary(), out / "bin/age")
    (out / "age").mkdir()
    for f in ("master.key.age", "cluster.key.age", "recipients-all.txt", "recipients-recovery.txt"):
        if (key_dir / f).exists():
            shutil.copy(key_dir / f, out / "age" / f)

    dk = key_dir.parent / "deploy-keys"       # read-only GitHub deploy key, encrypted to master + backup
    if dk.is_dir() and key_dir.name == "age":
        (out / "deploy-keys").mkdir()
        for f in sorted(dk.glob("*.age")) + sorted(dk.glob("*.pub")):
            shutil.copy(f, out / "deploy-keys" / f.name)

    (out / "bundles").mkdir()
    subprocess.run(["git", "-C", str(PUBLIC_ROOT), "bundle", "create", str(out / "bundles/homelab.bundle"), "HEAD"],
                   check=True, capture_output=True)
    if not src.examples:
        b = subprocess.run(["git", "-C", str(src.private), "bundle", "create", "-", "HEAD"],
                           check=True, capture_output=True).stdout
        age_encrypt(b, key_dir / "recipients-recovery.txt", out / "bundles/homelab-private.bundle.age")
    (out / "state").mkdir()
    (out / "state/pinned-revisions").write_text(f"homelab {pub_rev}\nhomelab-private {priv_rev}\n")
    (out / "README.txt").write_text(
        "homelab bootstrap USB (PLAN.md §7). From the VyOS live system:\n\n"
        "  sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB\n"
        "  sudo bash /media/HOMELAB/stage-a.sh\n\n"
        "After the reboot, log in: the banner shows the Stage B command.\n")
    log(f"   data dir ready: {out}")
    return meta


def image(data: Path, iso: Path, out: Path, data_mb: int = 256) -> None:
    """ISO as-is + a FAT32 HOMELAB partition in the MBR's free slot after it."""
    sector = 512
    iso_bytes = iso.stat().st_size
    start = -(-iso_bytes // (1 << 20)) * (1 << 20)          # first MiB boundary after the ISO
    with tempfile.TemporaryDirectory(dir=out.parent) as td:
        fs = Path(td) / "fs.img"
        subprocess.run(["mkfs.vfat", "-F", "32", "-n", "HOMELAB", "-C", str(fs), str(data_mb * 1024)],
                       check=True, capture_output=True)
        entries = [str(p) for p in sorted(data.iterdir())]
        subprocess.run(["mcopy", "-s", "-i", str(fs), *entries, "::/"], check=True)
        with open(out, "wb") as o:
            with open(iso, "rb") as i:
                shutil.copyfileobj(i, o, 1 << 20)
            o.truncate(start)
            o.seek(start)
            with open(fs, "rb") as f:
                shutil.copyfileobj(f, o, 1 << 20)
    spec = f"start={start // sector}, size={data_mb * 2048}, type=c\n"
    r = subprocess.run(["sfdisk", "--no-reread", "--no-tell-kernel", "--append", str(out)],
                       input=spec, capture_output=True, text=True)
    if r.returncode:
        raise ConfigError(f"sfdisk failed: {r.stderr.strip()}")
