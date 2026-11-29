"""R720 power reconciler (PLAN.md §8.4).

`decide()` is pure: (config, now, observed power, saved state) → (action, new state).
`reconcile()` wraps it with ipmitool and a JSON state file (in the cluster the CronJob
keeps that file on a small PVC or ConfigMap).

Modes:
  on        ensure powered on; never powers off.
  off       soft-off (ACPI); hard-off if still on after `off.hard_off_after`.
  schedule  power on once at each window start (edge-triggered: if the host finishes its
            job and powers itself off inside the window, it stays off). Soft-off if the
            host has been on longer than the window's `max_on`, whether the reconciler
            started it or someone else did.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ConfigError

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse_duration(s: str) -> timedelta:
    m = re.fullmatch(r"(\d+)\s*([smhd])", str(s).strip())
    if not m:
        raise ConfigError(f"bad duration: {s!r} (use e.g. 30m, 6h, 1d)")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(**{{"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[unit]: n})


def window_starts(start: str, now: datetime) -> tuple[datetime, datetime]:
    """Most recent occurrence of 'Sun 02:00' at or before now, and the one before it."""
    m = re.fullmatch(r"(\w{3})\s+(\d{1,2}):(\d{2})", start.strip())
    if not m or m.group(1).lower() not in DAYS:
        raise ConfigError(f"bad schedule start: {start!r} (use e.g. 'Sun 02:00')")
    wd, hh, mm = DAYS.index(m.group(1).lower()), int(m.group(2)), int(m.group(3))
    cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0) - timedelta(days=(now.weekday() - wd) % 7)
    if cand > now:
        cand -= timedelta(days=7)
    return cand, cand - timedelta(days=7)


@dataclass
class Decision:
    action: str          # none | on | soft | hard
    reason: str
    state: dict


def decide(cfg: dict, now: datetime, power: str, state: dict) -> Decision:
    """power is 'on' or 'off'. state keys: last_window, on_since, soft_off_at."""
    st = dict(state)
    if power == "on":
        st.setdefault("on_since", now.isoformat())
    else:
        st.pop("on_since", None)
        st.pop("soft_off_at", None)
    mode = cfg["mode"]

    if mode == "on":
        return Decision("on" if power == "off" else "none", "mode: on", st)

    if mode == "off":
        if power == "off":
            return Decision("none", "mode: off, already off", st)
        hard_after = parse_duration(cfg.get("off", {}).get("hard_off_after", "10m"))
        if "soft_off_at" in st and now - datetime.fromisoformat(st["soft_off_at"]) >= hard_after:
            return Decision("hard", f"mode: off, soft-off ignored for {hard_after}", st)
        if "soft_off_at" not in st:
            st["soft_off_at"] = now.isoformat()
            return Decision("soft", "mode: off", st)
        return Decision("none", "mode: off, waiting for soft-off", st)

    if mode != "schedule":
        raise ConfigError(f"bad mode: {mode!r}")

    max_on_all = []
    for w in cfg.get("schedule") or []:
        start, _ = window_starts(w["start"], now)
        max_on = parse_duration(w["max_on"])
        max_on_all.append(max_on)
        in_window = start <= now < start + max_on
        if in_window and st.get("last_window") != start.isoformat():
            st["last_window"] = start.isoformat()
            if power == "off":
                return Decision("on", f"window {w['start']} opened", st)
            return Decision("none", f"window {w['start']} opened, already on", st)

    if power == "on" and max_on_all:
        on_for = now - datetime.fromisoformat(st["on_since"])
        limit = max(max_on_all)
        if on_for >= limit and "soft_off_at" not in st:
            st["soft_off_at"] = now.isoformat()
            return Decision("soft", f"on for {on_for}, over max_on {limit}", st)
    return Decision("none", "schedule: nothing to do", st)


# --- side effects --------------------------------------------------------------------

def ipmi(host: str, user: str, password: str, *args: str) -> str:
    exe = os.environ.get("IPMITOOL") or shutil.which("ipmitool")
    if not exe:
        raise ConfigError("ipmitool not found")
    env = dict(os.environ, IPMI_PASSWORD=password)
    r = subprocess.run([exe, "-I", "lanplus", "-H", host, "-U", user, "-E", *args],
                       capture_output=True, text=True, env=env, timeout=30)
    if r.returncode:
        raise ConfigError(f"ipmitool {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def power_state(host: str, user: str, password: str) -> str:
    out = ipmi(host, user, password, "chassis", "power", "status").lower()
    return "on" if "is on" in out else "off"


def reconcile(cfg: dict, bmc_ip: str, creds: dict, state_file: Path, dry_run: bool) -> Decision:
    now = datetime.now(ZoneInfo(cfg.get("timezone", "UTC")))
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    power = power_state(bmc_ip, creds["ipmi_user"], creds["ipmi_password"])
    d = decide(cfg, now, power, state)
    if d.action != "none" and not dry_run:
        ipmi(bmc_ip, creds["ipmi_user"], creds["ipmi_password"], "chassis", "power",
             {"on": "on", "soft": "soft", "hard": "off"}[d.action])
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(d.state, indent=2))
    return d
