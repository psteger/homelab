#!/usr/bin/env python3
"""Unattended `install image` for Stage A (PLAN.md §7.1). Runs on the VyOS live system.

Loads VyOS's own installer (/usr/libexec/vyos/op_mode/image_installer.py) as a module and
replaces its prompt helpers in that module's namespace, so the real install code runs,
just without a terminal dialogue. Each answer is keyed on the installer's own message
constant; a prompt we don't know aborts the install (before partitioning for every prompt
that comes earlier than the disk confirmation).

Two installer side effects are turned off, so the installed config.boot is byte-for-byte
the config saved in the live session:
  * configure_authentication: would replace the rendered password hash with a typed one
  * configure_serial_console: would add/remove `ttyS0 kernel` behind the render's back

Disk choice is the dangerous step: candidates exclude every disk that holds the HOMELAB
data partition or the live medium, and USB disks. If the render recorded the router's
install disk (inventory `router.install_disk`), it must match; otherwise exactly one
candidate must remain. The operator then types YES.

stdlib only: this runs with the live system's python3.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import secrets
import subprocess
import sys

INSTALLER = "/usr/libexec/vyos/op_mode/image_installer.py"
LIVE_CONFIG = "/opt/vyatta/etc/config/config.boot"


def lsblk() -> list[dict]:
    out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,TRAN,RM,MODEL,SERIAL,PKNAME,MOUNTPOINTS"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["blockdevices"]


def disk_of(path_or_mount: str) -> str | None:
    """Whole-disk path that backs a mount point or partition."""
    src = subprocess.run(["findmnt", "-n", "-o", "SOURCE", "--target", path_or_mount],
                         capture_output=True, text=True).stdout.strip() if path_or_mount.startswith("/") else ""
    dev = src or path_or_mount
    if not dev.startswith("/dev/"):
        return None
    pk = subprocess.run(["lsblk", "-n", "-d", "-o", "PKNAME", dev], capture_output=True, text=True).stdout.strip()
    return f"/dev/{pk}" if pk else dev


def candidates(data_mount: str, live_medium: str = "/usr/lib/live/mount/medium") -> tuple[list[dict], list[str]]:
    protected = {d for d in (disk_of(data_mount), disk_of(live_medium)) if d}
    out, why = [], []
    for d in lsblk():
        if d["type"] != "disk":
            continue
        desc = f"{d['path']} ({d.get('model') or '?'}, serial {d.get('serial') or '?'}, {int(d['size']) / 1e9:.0f} GB)"
        if d["path"] in protected:
            why.append(f"skip {desc}: holds the HOMELAB partition or the live medium")
        elif (d.get("tran") or "") == "usb":
            why.append(f"skip {desc}: USB disk")
        elif int(d["size"]) < 8 * 10**9:
            why.append(f"skip {desc}: smaller than 8 GB")
        else:
            out.append(d)
    return out, why


def choose(cands: list[dict], expect: dict) -> dict:
    if expect:
        match = [d for d in cands if all((d.get(k) or "").strip() == str(v).strip() for k, v in expect.items() if v)]
        if len(match) != 1:
            raise SystemExit(f"expected exactly one disk matching {expect}, found {len(match)}: refusing to install")
        return match[0]
    if len(cands) != 1:
        raise SystemExit(f"{len(cands)} candidate disks and no recorded install disk (inventory router.install_disk): "
                         "refusing to guess")
    return cands[0]


def install(disk: str, console: str, image_name: str | None) -> None:
    spec = importlib.util.spec_from_file_location("vyos_image_installer", INSTALLER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)              # __name__ is not __main__: nothing runs yet
    throwaway = secrets.token_urlsafe(24)   # installer insists on a password; it's not written (see below)

    yes_no = {
        "Would you like to continue?": True,
        m.MSG_INFO_INSTALL_RAID_CONFIGURE: False,
        m.MSG_INFO_INSTALL_DISK_CONFIRM: True,      # the operator already typed YES for this exact disk
        m.MSG_INPUT_ROOT_SIZE_ALL: True,
        m.MSG_INPUT_COPY_DATA: False,               # fresh install: never pull data from an old image
        m.MSG_INPUT_COPY_ENC_DATA: False,
    }

    def ask_yes_no(question, default=False):
        if question not in yes_no:
            raise RuntimeError(f"unexpected installer question: {question!r}")
        print(f"[homelab] {question} -> {'yes' if yes_no[question] else 'no'}", flush=True)
        return yes_no[question]

    def ask_input(question, default="", numeric_only=False, valid_responses=(), no_echo=False, non_empty=False):
        if question == m.MSG_INPUT_IMAGE_NAME:
            ans = image_name or default
        elif question in (m.MSG_INPUT_PASSWORD, m.MSG_INPUT_PASSWORD_CONFIRM):
            ans = throwaway
        elif question == m.MSG_INPUT_CONSOLE_TYPE:
            ans = console
        elif question == m.MSG_INFO_INSTALL_DISK_SELECT:
            ans = disk
        else:
            raise RuntimeError(f"unexpected installer input: {question!r}")
        if valid_responses and ans not in valid_responses:
            raise RuntimeError(f"answer {ans!r} not offered for {question!r} (choices: {list(valid_responses)})")
        print(f"[homelab] {question} -> {'(hidden)' if no_echo else ans}", flush=True)
        return ans

    def select_entry(entries, list_msg="", prompt_msg="", list_format=None, default_entry=None):
        if prompt_msg == m.MSG_INPUT_CONFIG_CHOOSE and LIVE_CONFIG in entries:
            print(f"[homelab] {prompt_msg} -> {LIVE_CONFIG}", flush=True)
            return LIVE_CONFIG
        raise RuntimeError(f"unexpected installer choice: {prompt_msg!r} {entries}")

    m.ask_yes_no, m.ask_input, m.select_entry = ask_yes_no, ask_input, select_entry
    m.configure_authentication = lambda *a, **k: None
    m.configure_serial_console = lambda *a, **k: None
    try:
        m.install_image()
    except SystemExit as e:
        if e.code not in (None, 0):
            raise SystemExit(f"install image failed: {e.code}")
    else:
        raise SystemExit("install image returned without its success exit")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-mount", required=True, help="where the HOMELAB partition is mounted")
    ap.add_argument("--expect", default="{}", help='JSON, e.g. {"serial": "S4EVNX0N123456"} (from the render)')
    ap.add_argument("--console", choices=["K", "S"], default="K")
    ap.add_argument("--image-name")
    ap.add_argument("--list", action="store_true", help="show candidate disks and exit")
    a = ap.parse_args()

    cands, why = candidates(a.data_mount)
    for w in why:
        print("   " + w)
    for d in cands:
        print(f"   candidate {d['path']}: {d.get('model') or '?'}, serial {d.get('serial') or '?'}, "
              f"{int(d['size']) / 1e9:.0f} GB, {d.get('tran') or '?'}")
    if a.list:
        return 0
    target = choose(cands, json.loads(a.expect))
    print(f"\nInstall target: {target['path']}  {target.get('model') or '?'}  serial {target.get('serial') or '?'}  "
          f"{int(target['size']) / 1e9:.0f} GB")
    print("EVERYTHING on this disk will be erased.")
    with open("/dev/tty") as tty:
        sys.stdout.write("Type YES to install: ")
        sys.stdout.flush()
        if tty.readline().strip() != "YES":
            print("not confirmed; nothing changed")
            return 1
    install(target["path"], a.console, a.image_name)
    print(f"[homelab] installed to {target['path']}")
    print(f"HOMELAB_TARGET={target['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
