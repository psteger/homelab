#!/usr/bin/env python3
"""Validate the rendered VyOS config in a real VyOS VM (PLAN.md Phase 2).

Boots the pinned ISO (bootstrap/usb/vyos.lock) headless under KVM with three NICs
(eth0 break-glass, eth1 WAN via QEMU user networking, eth2 LAN trunk) and applies the
rendered config the way the reconciler will:

  1. commit everything except containers  (WAN comes up via DHCP)
  2. pull the pinned container images      (the reconciler's pre-pull step)
  3. commit the containers
  4. checks: interfaces, zones in nftables, containers running, idempotent re-apply

Usage:  uv run tools/vyos-vm-test.py [--examples | --private PATH] [--keep-open]
Exit 0 only if every set command was accepted and both commits succeeded.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pexpect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from homelab import render_vyos  # noqa: E402
from homelab.config import Sources, load_network  # noqa: E402

CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "homelab-vyos"
PROMPT = r"vyos@vyos:~\$ "
ERR = re.compile(r"(Invalid|is not valid|not a valid|Set failed|Commit failed|Configuration path: .* is not valid|\[\[.*\]\] failed|ERROR|Error:)", re.I)


def lock() -> dict:
    out = {}
    for line in (ROOT / "bootstrap/usb/vyos.lock").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k] = v
    return out


def ensure_iso(lk: dict) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    iso = CACHE / lk["url"].rsplit("/", 1)[1]
    if not iso.exists():
        print(f"downloading {iso.name} ...")
        subprocess.run(["curl", "-fL", "-o", str(iso), lk["url"]], check=True)
    h = hashlib.sha256()
    with open(iso, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != lk["sha256"]:
        sys.exit(f"checksum mismatch for {iso}")
    ex = CACHE / f"extract-{lk['version']}"
    if not (ex / "live/vmlinuz").exists():
        ex.mkdir(parents=True, exist_ok=True)
        subprocess.run(["7z", "x", "-y", f"-o{ex}", str(iso), "live/vmlinuz", "live/initrd.img"],
                       check=True, capture_output=True)
    return iso


def script(cmds: list[str], deletes: list[str]) -> str:
    body = "\n".join(deletes + cmds)
    return ("source /opt/vyatta/etc/functions/script-template\n"
            "configure\n" + body + "\ncommit\nexit\n")


def test_apply(model: dict, r, keydir: Path, ssh_port: int, api_port: int) -> bool:
    """Drive the real apply path (SSH from this host through the break-glass port)."""
    import copy
    import time

    from homelab.vyos_apply import Target, VyosApplier
    pihole = str(model["vlans"]["reservations"]["containers"]["pihole"])
    pihole = f"10.10.250.{pihole}"
    t = Target(host="127.0.0.1", port=ssh_port, key_file=keydir / "k", known_hosts=keydir / "known_hosts",
               api_url=f"https://127.0.0.1:{api_port}", api_key=model["secrets"]["vyos"]["api_key"])
    ap = VyosApplier(t, confirm_minutes=1, log=lambda m: print(m, flush=True))
    ok = True

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= cond
        print(f"   {'ok  ' if cond else 'FAIL'} {label}{(': ' + detail) if detail and not cond else ''}", flush=True)

    print("== apply path over SSH (break-glass port)", flush=True)
    d = ap.diff(r.commands)
    check("full replace of the same render shows no diff (hw-ids kept, deletes re-set)", d == "", d[:600])

    changed = copy.deepcopy(model)
    changed["values"]["ntp_servers"] = changed["values"]["ntp_servers"] + ["time.google.com"]
    r2 = render_vyos.render(changed)
    try:
        res = ap.apply(r2.commands, r2.files, pihole, health_wait=10, health_retries=18)
    except Exception as e:  # noqa: BLE001
        print(ap.ssh("sudo podman logs --tail 25 pihole 2>&1\n"), flush=True)
        check("change applied", False, str(e))
        return False
    check("change: diff → prepare → commit-confirm → health → confirm + save", res.steps[-1] == "confirmed + saved", str(res.steps))
    saved = ap.ssh("grep -c time.google.com /config/config.boot || true\n").strip().splitlines()
    check("change is in the saved config (/config/config.boot)", bool(saved) and saved[-1] not in ("", "0"), str(saved))
    check("re-apply of the new render is a no-op", ap.diff(r2.commands) == "")

    bad = copy.deepcopy(changed)
    bad["values"]["ntp_servers"] = ["time.example.invalid"]
    r3 = render_vyos.render(bad)
    ap.commit_confirm(r3.commands)                 # deliberately never confirmed
    live = ap.running()
    check("unconfirmed change is active before the timer fires", any("time.example.invalid" in c for c in live))
    print("   waiting 100 s for VyOS to roll back the unconfirmed commit ...", flush=True)
    time.sleep(100)
    check("unconfirmed commit rolled back by VyOS (back to the confirmed render)", ap.diff(r2.commands) == "",
          ap.diff(r2.commands)[:400])
    return ok


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--examples", action="store_true", default=True)
    g.add_argument("--private", help="homelab-private path; run under tools/with-master-key.sh")
    ap.add_argument("--keep-open", action="store_true", help="drop into the VM console at the end")
    ap.add_argument("--test-apply", action="store_true",
                    help="after the commits, exercise tools/homelab/vyos_apply over SSH: no-op, change+confirm, unconfirmed rollback")
    ap.add_argument("--run", action="append", default=[], help="extra shell command to run and print after the checks (repeatable)")
    a = ap.parse_args()

    lk = lock()
    iso = ensure_iso(lk)
    ex = CACHE / f"extract-{lk['version']}"
    model = load_network(Sources.from_args(a.private, a.private is None))
    keydir = None
    if a.test_apply:
        # Throwaway automation key: the render puts its public half in the router login.
        keydir = Path(tempfile.mkdtemp(prefix="vyos-vm-key-", dir=os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"))
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(keydir / "k")], check=True)
        model["secrets"]["automation_ssh"]["public_key"] = (keydir / "k.pub").read_text().strip()
    ssh_port, api_port = 22000 + os.getpid() % 1000, 23000 + os.getpid() % 1000
    r = render_vyos.render(model)
    containers = [c for c in r.commands if c.startswith("set container")]
    base = [c for c in r.commands if not c.startswith("set container")]
    images = sorted({re.search(r"image '([^']+)'", c).group(1) for c in containers if " image " in c})
    vols = sorted({re.search(r"source '([^']+)'", c).group(1) for c in containers if "volume" in c and " source " in c})
    deletes = ["delete service", "delete nat", "delete firewall", "delete container", "delete interfaces",
               "delete system name-server", "delete system console"]

    # The share holds the rendered commands (real secrets in --private mode): tmpfs, shredded on exit.
    share = Path(tempfile.mkdtemp(prefix="vyos-vm-", dir=os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"))
    private_mode = a.private is not None
    (share / "base.vsh").write_text(script(base, deletes))
    (share / "containers.vsh").write_text(script(containers, []))
    (share / "compare.vsh").write_text(
        "source /opt/vyatta/etc/functions/script-template\nconfigure\n"
        + "\n".join(deletes + r.commands) + "\ncompare\nexit discard\n")
    files_sh = ["#!/bin/sh", "set -e"] + [f"mkdir -p {v}" for v in vols]
    for path, content in r.files.items():
        files_sh += [f"mkdir -p {os.path.dirname(path)}", f"cat > {path} <<'HOMELAB_EOF'", content.rstrip("\n"), "HOMELAB_EOF"]
        if render_vyos.executable(path):
            files_sh.append(f"chmod 755 {path}")
    (share / "files.sh").write_text("\n".join(files_sh) + "\n")
    for i, extra in enumerate(a.run):        # long lines garble on the serial console: run from files
        (share / f"run{i}.sh").write_text(extra + "\n")

    qemu = [
        "qemu-system-x86_64", "-enable-kvm", "-cpu", "host", "-m", "4096", "-smp", "4",
        "-kernel", str(ex / "live/vmlinuz"), "-initrd", str(ex / "live/initrd.img"),
        "-append", "boot=live components hostname=vyos username=live nopersistence noautologin "
                   "nonetworking union=overlay console=ttyS0,115200 net.ifnames=0 biosdevname=0",
        "-cdrom", str(iso),
        "-drive", f"file=fat:ro:{share},format=raw,if=virtio,readonly=on",
        # eth0 break-glass: host 127.0.0.1 forwards reach the router's break-glass address
        "-netdev", f"user,id=bg,restrict=on,net=172.16.255.0/24,host=172.16.255.2,"
                   f"hostfwd=tcp:127.0.0.1:{ssh_port}-172.16.255.1:22,hostfwd=tcp:127.0.0.1:{api_port}-172.16.255.1:443",
        "-device", "virtio-net-pci,netdev=bg",
        "-netdev", "user,id=wan", "-device", "virtio-net-pci,netdev=wan",               # eth1 WAN
        "-netdev", "user,id=lan,restrict=on", "-device", "virtio-net-pci,netdev=lan",   # eth2 LAN trunk
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
    ]
    log = open(share / "console.log", "w")
    vm = pexpect.spawn(qemu[0], qemu[1:], encoding="utf-8", timeout=300, codec_errors="replace")
    vm.logfile_read = log
    ok = True

    def sh(cmd: str, timeout: int = 300) -> str:
        vm.sendline(cmd)
        vm.expect(PROMPT, timeout=timeout)
        return vm.before

    def step(title: str) -> None:
        print(f"== {title}", flush=True)

    try:
        step(f"booting VyOS {lk['version']}")
        vm.expect("login:", timeout=400)
        vm.sendline("vyos")
        vm.expect("Password:")
        vm.sendline("vyos")
        vm.expect(PROMPT, timeout=120)
        sh("stty cols 250; export TERM=dumb")
        sh("sudo mkdir -p /mnt/share && sudo mount -o ro /dev/vda1 /mnt/share && ls /mnt/share")
        sh("sudo sh /mnt/share/files.sh")

        step(f"commit 1: {len(base)} commands (everything except containers)")
        out = sh("vbash /mnt/share/base.vsh 2>&1 | tail -n 400", timeout=900)
        errs = [l for l in out.splitlines() if ERR.search(l)]
        if errs:
            ok = False
            print("\n".join("   " + e for e in errs[:40]))
        else:
            print("   accepted")

        step("WAN DHCP lease and DNS")
        print("   " + " | ".join(l.strip() for l in sh("ip -4 -br addr show eth1; /bin/ping -c1 -W3 9.9.9.9 >/dev/null && echo ping-ok; getent hosts docker.io >/dev/null && echo dns-ok").splitlines()[1:] if l.strip()))

        step(f"pulling {len(images)} pinned image(s)")
        for img in images:
            out = sh(f"add container image {img} 2>&1 | tail -n 3", timeout=900)
            pulled = not ERR.search(out)
            ok &= pulled
            print(f"   {'ok ' if pulled else 'FAIL'} {img.split('@')[0]}")

        step(f"commit 2: {len(containers)} container commands")
        out = sh("vbash /mnt/share/containers.vsh 2>&1 | tail -n 200", timeout=900)
        errs = [l for l in out.splitlines() if ERR.search(l)]
        if errs:
            ok = False
            print("\n".join("   " + e for e in errs[:40]))
        else:
            print("   accepted")

        step("checks")
        checks = {
            "vlan interfaces up": "ip -br link | grep -c 'eth2\\.'",
            "zones in nftables": "sudo nft list ruleset | grep -c 'VZONE_'",
            "flowtable present": "sudo nft list flowtables 2>/dev/null | grep -c 'flowtable'",
            "dns redirect rules": "sudo nft list table ip vyos_nat | grep -c 'dport 53'",
            "kea running": "systemctl list-units --no-legend --state=running | grep -c -i kea",
            "containers": "sudo podman ps --format '{{.Names}}:{{.Status}}' | tr '\\n' ' '",
            "sshd listening": "sudo ss -ltn | grep -c ':22 '",
        }
        for name, cmd in checks.items():
            res = [l.strip() for l in sh(cmd).splitlines()[1:] if l.strip()]
            print(f"   {name}: {res[-1] if res else '?'}")

        if a.test_apply:
            ok &= test_apply(model, r, keydir, ssh_port, api_port)

        for i, extra in enumerate(a.run):
            step(f"run: {extra}")
            print(sh(f"bash /mnt/share/run{i}.sh 2>&1", timeout=600))

        step("idempotency: re-apply the full render; compare must be empty")
        if a.test_apply:
            print("   skipped: --test-apply changed the config on purpose (its own no-op checks passed above)")
        else:
            ok &= idempotency(sh)

        if a.keep_open:
            print("VM console (Ctrl-] to quit)")
            vm.interact()
    except pexpect.TIMEOUT:
        ok = False
        print("TIMEOUT waiting for the VM; see console log")
    finally:
        _cleanup(vm, log, keydir, private_mode, share)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def idempotency(sh) -> bool:
    out = sh("vbash /mnt/share/compare.vsh 2>&1 | tail -n 60", timeout=900)
    changed = [l for l in out.splitlines() if l.startswith(("+", "-")) and not l.startswith(("+++", "---"))]
    print("   no changes" if not changed else "   CHANGES:\n" + "\n".join("     " + c for c in changed[:30]))
    return not changed


def _cleanup(vm, log, keydir, private_mode, share) -> None:
    vm.terminate(force=True)
    log.close()
    if keydir:
        shutil.rmtree(keydir, ignore_errors=True)
    if private_mode:
        subprocess.run(f"find {share} -type f -exec shred -u {{}} +", shell=True, check=False)
        shutil.rmtree(share, ignore_errors=True)
        print("share dir and console log shredded (real config)")
    else:
        keep = Path(tempfile.gettempdir()) / "vyos-vm-console.log"
        shutil.copy(share / "console.log", keep)
        shutil.rmtree(share, ignore_errors=True)
        print(f"console log: {keep}")


if __name__ == "__main__":
    sys.exit(main())
