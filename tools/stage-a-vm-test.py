#!/usr/bin/env python3
"""Stage A + Stage B router step, end to end in a UEFI VM (PLAN.md Phase 2, §7.1–7.2).

Builds a real bootstrap USB image from the example config with a THROWAWAY age key
(never the real secrets/age files), then under QEMU/KVM + OVMF:

  boot 1  USB stick (usb-storage) → stock pinned VyOS live → mount HOMELAB → stage-a.sh
          → passphrase → base render committed live → YES → unattended install onto NVMe
  boot 2  from NVMe (GRUB on disk) → Stage B banner at login → stage-b.sh --verify-base
          (installed config == base render) → stage-b.sh (pull images, full render,
          commit-confirm, health, confirm + save) → Pi-hole answers → verify full render
  after   the target disk holds neither the throwaway age secret key nor the render's
          unique id (the decrypted render only ever lived in tmpfs); neither does the USB

Usage:  uv run --group dev tools/stage-a-vm-test.py [--keep]
Needs:  qemu-system-x86_64 with KVM, edk2-ovmf, mtools, dosfstools, age-keygen, internet.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pexpect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from homelab import usb  # noqa: E402
from homelab.config import Sources  # noqa: E402

OVMF = Path("/usr/share/edk2/ovmf")
PROMPT = r"vyos@[\w.-]+:~\$ "
WORK_BASE = Path(os.environ.get("HOMELAB_VM_WORK", Path.home() / ".cache/homelab-usb/vm-test"))


def throwaway_keys(d: Path, passphrase: str) -> str:
    ident = d / "identity.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(ident)], capture_output=True, text=True, check=True).stdout.strip()
    for f in ("recipients-recovery.txt", "recipients-all.txt"):
        (d / f).write_text(pub + "\n")
    p = pexpect.spawn(str(usb.age_binary()), ["-p", "-o", str(d / "master.key.age"), str(ident)],
                      encoding="utf-8", timeout=30)
    p.expect("passphrase")
    p.sendline(passphrase)
    p.expect("onfirm")
    p.sendline(passphrase)
    p.expect(pexpect.EOF)
    key = next(l for l in ident.read_text().splitlines() if l.startswith("AGE-SECRET-KEY-"))
    subprocess.run(["shred", "-u", str(ident)], check=True)
    return key


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="keep the work dir (USB image, target disk, console log)")
    a = ap.parse_args()

    WORK_BASE.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=WORK_BASE))
    keys = Path(tempfile.mkdtemp(prefix="stage-a-keys-", dir=os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"))
    passphrase = "test-" + secrets.token_urlsafe(12)
    console_pw = "console-" + secrets.token_urlsafe(9)
    ok = True

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"   {'ok  ' if cond else 'FAIL'} {label}{(': ' + detail) if detail and not cond else ''}")

    try:
        print("== building the USB (example config, throwaway age key)")
        age_secret = throwaway_keys(keys, passphrase)
        pw_hash = subprocess.run(["openssl", "passwd", "-6", console_pw], capture_output=True, text=True,
                                 check=True).stdout.strip()

        def tweak(m: dict) -> None:
            m["secrets"]["vyos"]["console_password_hash"] = pw_hash

        meta = usb.build(work / "data", Sources(examples=True), keys, allow_dirty=True, tweak=tweak)
        iso = usb.fetch(usb.lock("vyos.lock"), usb.CACHE / "homelab-vyos")
        img = work / "usb.img"
        usb.image(work / "data", iso, img)
        parts = subprocess.run(["sfdisk", "-l", str(img)], capture_output=True, text=True).stdout
        check("USB image: ISO partitions kept, HOMELAB partition appended", "W95 FAT32 (LBA)" in parts, parts)
        target = work / "target.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(target), "16G"], check=True)
        vars_fd = work / "OVMF_VARS.fd"
        shutil.copy(OVMF / "OVMF_VARS.fd", vars_fd)

        qemu = [
            "qemu-system-x86_64", "-machine", "q35,accel=kvm", "-cpu", "host", "-m", "4096", "-smp", "4",
            "-drive", f"if=pflash,format=raw,readonly=on,file={OVMF / 'OVMF_CODE.fd'}",
            "-drive", f"if=pflash,format=raw,file={vars_fd}",
            "-device", "qemu-xhci,id=xhci",
            "-drive", f"if=none,id=stick,format=raw,file={img}",
            "-device", "usb-storage,bus=xhci.0,drive=stick,removable=on,bootindex=2",
            "-drive", f"if=none,id=nvm,format=qcow2,file={target}",
            "-device", "nvme,serial=HOMELABTEST01,drive=nvm,bootindex=1",   # empty on boot 1 → falls to USB
            "-netdev", "user,id=bg,restrict=on", "-device", "virtio-net-pci,netdev=bg",      # eth0 break-glass
            "-netdev", "user,id=wan", "-device", "virtio-net-pci,netdev=wan",                # eth1 WAN
            "-netdev", "user,id=lan,restrict=on", "-device", "virtio-net-pci,netdev=lan",    # eth2 LAN trunk
            "-display", "none", "-serial", "stdio", "-monitor", "none",
        ]
        log = open(work / "console.log", "w")
        vm = pexpect.spawn(qemu[0], qemu[1:], encoding="utf-8", timeout=300, codec_errors="replace")
        vm.logfile_read = log

        def sh(cmd: str, timeout: int = 300) -> str:
            vm.sendline(cmd)
            vm.expect(PROMPT, timeout=timeout)
            return vm.before

        def login(user_pw: str) -> str:
            vm.expect("login:", timeout=600)
            vm.sendline("vyos")
            vm.expect("Password:")
            vm.sendline(user_pw)
            vm.expect(PROMPT, timeout=120)
            banner = vm.before
            sh("stty cols 250; export TERM=dumb")
            return banner

        def mount_usb() -> None:
            sh("sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB && ls /media/HOMELAB")

        print("== boot 1: live system from the USB stick")
        login("vyos")
        # Installed VyOS also boots with boot=live (live-boot + vyos-union); BOOT_IMAGE tells them apart
        check("live boot (BOOT_IMAGE=/live/...)", "BOOT_IMAGE=/live/" in sh("cat /proc/cmdline"))
        mount_usb()
        print("== Stage A")
        vm.sendline("sudo bash /media/HOMELAB/stage-a.sh 2>&1 | tee /tmp/stage-a.log")
        vm.expect("Enter passphrase", timeout=120)
        vm.sendline(passphrase)
        i = vm.expect(["Type YES to install: ", "refusing", "rejected", PROMPT], timeout=900)
        if i != 0:
            print(vm.before[-2500:])
            raise RuntimeError("Stage A stopped before the install confirmation")
        cands = vm.before
        check("USB stick excluded from install candidates", "holds the HOMELAB partition" in cands or "USB disk" in cands,
              cands[-800:])
        check("NVMe chosen as the install target", "Install target: /dev/nvme0n1" in cands, cands[-400:])
        vm.sendline("YES")
        i = vm.expect([r"Stage A done", r"install did not complete|failed|differs|Error", pexpect.TIMEOUT], timeout=1200)
        if i != 0:
            print(vm.before[-3000:])
            raise RuntimeError("Stage A failed")
        check("Stage A finished", True)
        print("== boot 2: installed system from NVMe")
        banner = login(console_pw)
        check("login with the rendered console password hash", True)
        check("Stage B banner shown at login", "Stage B pending" in banner, banner[-500:])
        cmdline = sh("cat /proc/cmdline")
        check("booted the installed image from NVMe with the live USB still plugged in",
              "BOOT_IMAGE=/boot/" in cmdline and "BOOT_IMAGE=/live/" not in cmdline, cmdline)
        check("rendered host name", meta["host_name"] in sh("hostname"))
        check("rendered TFTP file copied into /config", "autoexec" in sh("ls /config/tftpboot/ 2>&1"))
        pre = sh("sudo journalctl -b -t homelab-preconfig --no-pager | tail -n 3; cat /etc/modprobe.d/homelab-ixgbe.conf")
        check("ixgbe pre-config boot script ran (D3)", "homelab-preconfig" in pre and "allow_unsupported_sfp=1" in pre, pre)
        mount_usb()

        print("== Stage B: verify the installed base config")
        vm.sendline("sudo bash /media/HOMELAB/stage-b.sh --verify-base 2>&1 | tail -n 70")
        vm.expect("Enter passphrase", timeout=120)
        vm.sendline(passphrase)
        vm.expect(PROMPT, timeout=600)
        out = vm.before
        check("installed config equals the base render (full-replace compare is empty)", "BASE-MATCH" in out, out[-2500:])

        print("== Stage B: router step")
        vm.sendline("sudo bash /media/HOMELAB/stage-b.sh 2>&1 | tail -n 40")
        vm.expect("Enter passphrase", timeout=120)
        vm.sendline(passphrase)
        vm.expect(PROMPT, timeout=1500)
        out = vm.before
        check("Stage B reached CP1 (confirmed + saved)", "CP1 reached" in out, out[-2500:])
        dns = sh("dig +short +time=3 +tries=2 @" + meta["pihole"] + " one.one.one.one")
        check("Pi-hole answers DNS", re.search(r"^1\.1\.1\.1\s*$", dns, re.M) is not None, dns)
        check("Stage B marker cleared", "router-done" in sh("ls /config/homelab/"))
        rs = sh("sudo podman ps --format '{{.Names}}' | sort | tr '\\n' ' '")
        check("Pi-hole container running", "pihole" in rs, rs)
        # Tailscale can't authenticate with the example's placeholder auth key, so its unit ends
        # failed here; on the router it runs with the real key. Check it started and got as far
        # as the login, which proves image, network and DNS.
        rs = sh("sudo journalctl -u vyos-container-tailscale --no-pager | grep -c 'failed to auth tailscale'")
        check("Tailscale container started and reached the login (placeholder key rejected)",
              re.search(r"^[1-9]\d*\s*$", rs, re.M) is not None, rs)
        # By file name: typing the render id here would put it in the journal (sudo logs commands)
        found = sh("sudo find /config /home /root /var /tmp /opt /etc /usr/lib/live/mount/persistence "
                   "\\( -name base.cmds -o -name full.cmds -o -name router.age \\) 2>/dev/null | head -5")
        hits = [l for l in found.splitlines() if l.startswith("/")]
        check("no decrypted render left on the installed system", not hits, str(hits))
        vm.sendline("sudo poweroff")
        vm.expect(pexpect.EOF, timeout=180)
        log.close()

        print("== secrets hygiene on the disks")
        raw = work / "target.raw"
        subprocess.run(["qemu-img", "convert", "-O", "raw", str(target), str(raw)], check=True)
        for label, path in (("target disk", raw), ("USB image", img)):
            for what, needle in (("throwaway age secret key", age_secret), ("render id", meta["render_id"])):
                hit = subprocess.run(["grep", "-a", "-c", "-F", needle, str(path)], capture_output=True, text=True)
                check(f"{label}: no {what}", hit.stdout.strip() in ("", "0"))
        raw.unlink()
    except (pexpect.TIMEOUT, pexpect.EOF, RuntimeError) as e:
        ok = False
        print(f"ERROR: {type(e).__name__}: {e}")
    finally:
        subprocess.run(f"find {keys} -type f -exec shred -u {{}} +", shell=True, check=False)
        shutil.rmtree(keys, ignore_errors=True)
        try:
            vm.terminate(force=True)  # noqa: F821
        except Exception:  # noqa: BLE001
            pass
        log_copy = Path(tempfile.gettempdir()) / "stage-a-vm-console.log"
        if (work / "console.log").exists():
            shutil.copy(work / "console.log", log_copy)
            print(f"console log: {log_copy}")
        if a.keep:
            print(f"work dir kept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
