"""Plan and push ICX (FastIron 08.0.30) changes safely (PLAN.md §8.2, Stage B CP2).

plan_changes(running, desired) is pure and unit-tested. It compares the two configs
block by block (vlan / interface / top level); VLAN memberships are compared as port SETS
so `ethe 1/1/10 to 1/1/12` and three single ports are equal. Order matters on FastIron:
  1. interface removals (e.g. `no dual-mode`), 2. VLAN removals (`no untagged ...`),
  3. top-level removals, 4. VLAN additions, 5. interface additions, 6. top-level additions.

SwitchSession (pexpect over ssh) runs: reload after → push → verify mgmt from a NEW SSH
connection → write memory → reload cancel → verify nothing is scheduled. The exact
reload/show commands on 08.0.30 are confirmed in Phase 0 (PLAN.md open items); they are
parameters here, not hard-coded assumptions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import ConfigError
from .render_switch import compress, expand_ranges

MEMBER = re.compile(r"^(tagged|untagged)\s+(.*)$")
IGNORE_TOP = re.compile(r"^(!|end$|ver |module |stack |Current configuration|Startup-config|"
                        r"ip ssh +pub-key|crypto|aaa|username|enable super-user|clock|logging buffered)")


def parse_ports(spec: str) -> set[str]:
    """'ethe 1/1/10 to 1/1/12 ethe 1/3/1' → {'1/1/10','1/1/11','1/1/12','1/3/1'}"""
    ports: set[str] = set()
    toks = spec.replace("ethernet", "ethe").split()
    i = 0
    while i < len(toks):
        if toks[i] == "ethe":
            a = toks[i + 1]
            if i + 3 < len(toks) and toks[i + 2] == "to":
                b = toks[i + 3]
                ua, _, na = a.rpartition("/")
                ports |= set(expand_ranges([f"{ua}/{na}-{b.rpartition('/')[2]}"]))
                i += 4
            else:
                ports.add(a)
                i += 2
        else:
            i += 1
    return ports


@dataclass
class Block:
    header: str
    lines: list[str] = field(default_factory=list)
    members: dict[str, set[str]] = field(default_factory=lambda: {"tagged": set(), "untagged": set()})


def parse(text: str) -> tuple[list[str], dict[str, Block]]:
    """→ (top-level lines, {header: Block}) for `vlan ...` and `interface ...` blocks."""
    top: list[str] = []
    blocks: dict[str, Block] = {}
    cur: Block | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.strip() == "!":
            cur = None
            continue
        if not line.startswith(" "):
            if re.match(r"^(vlan \d+|interface \S+ \S+)", line):
                key = re.match(r"^(vlan \d+|interface \S+ \S+)", line).group(1)
                cur = blocks.setdefault(key, Block(line.strip()))
                cur.header = line.strip()
            else:
                cur = None
                if not IGNORE_TOP.match(line.strip()):
                    top.append(line.strip())
            continue
        if cur is None:
            continue
        s = line.strip()
        m = MEMBER.match(s)
        if m and cur.header.startswith("vlan"):
            cur.members[m.group(1)] |= parse_ports(m.group(2))
        else:
            cur.lines.append(s)
    return top, blocks


@dataclass
class Plan:
    commands: list[str]
    touches_uplink: bool
    summary: list[str]


def plan_changes(running: str, desired: str, uplinks: list[str], mgmt_vlan_id: int) -> Plan:
    rtop, rb = parse(running)
    dtop, db = parse(desired)
    phases: dict[int, list[str]] = {i: [] for i in range(1, 7)}
    summary: list[str] = []
    touches = False

    def is_vlan(k: str) -> bool:
        return k.startswith("vlan ")

    for key in sorted(set(rb) | set(db)):
        r, d = rb.get(key), db.get(key)
        if d is None:
            phases[2 if is_vlan(key) else 1].append(f"no {key}")
            summary.append(f"remove {key}")
            continue
        header = d.header
        if is_vlan(key):
            for kind in ("untagged", "tagged"):
                have = r.members[kind] if r else set()
                want = d.members[kind]
                gone, new = sorted(have - want), sorted(want - have)
                if (set(gone) | set(new)) & set(uplinks) or (key == f"vlan {mgmt_vlan_id}" and (gone or new)):
                    touches = True
                if gone:
                    phases[2] += [header, f" no {kind} {compress(gone)}", " exit"]
                if new:
                    phases[4] += [header, f" {kind} {compress(new)}", " exit"]
                if gone or new:
                    summary.append(f"{key} {kind}: -{len(gone)} +{len(new)}")
        rl = r.lines if r else []
        gone_l = [l for l in rl if l not in d.lines]
        new_l = [l for l in d.lines if l not in rl]
        if key.startswith("interface") and key.split()[-1] in uplinks and (gone_l or new_l):
            touches = True
        if gone_l:
            phases[1 if not is_vlan(key) else 2] += [header] + [f" no {l}" for l in gone_l] + [" exit"]
        if new_l or (r is None and not is_vlan(key)):
            phases[5 if not is_vlan(key) else 4] += [header] + [f" {l}" for l in new_l] + [" exit"]
        if gone_l or new_l:
            summary.append(f"{key}: -{len(gone_l)} +{len(new_l)} lines")
    for l in rtop:
        if l not in dtop:
            phases[3].append(f"no {l}")
            summary.append(f"top: remove {l}")
    for l in dtop:
        if l not in rtop:
            phases[6].append(l)
            summary.append(f"top: add {l}")
    cmds = [c for i in range(1, 7) for c in phases[i]]
    return Plan(cmds, touches, summary)


class SwitchSession:
    """Interactive FastIron CLI over ssh (needs pexpect). Unverified until Phase 0 hardware."""

    def __init__(self, host: str, key_file: str, user: str = "homelab",
                 reload_arm: str = "reload after 00:{minutes:02d}:00", reload_cancel: str = "reload cancel",
                 reload_show: str = "show reload", nothing_scheduled: str = "No scheduled reload"):
        import pexpect
        self.pexpect = pexpect
        self.host, self.key, self.user = host, key_file, user
        self.arm, self.cancel, self.show, self.none = reload_arm, reload_cancel, reload_show, nothing_scheduled
        self.c = None

    def connect(self):
        p = self.pexpect.spawn("ssh", ["-tt", "-i", self.key, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                                       f"{self.user}@{self.host}"], encoding="utf-8", timeout=60)
        p.expect(r"[>#]\s*$")
        p.sendline("enable")
        p.expect(r"#\s*$")
        p.sendline("skip-page-display")
        p.expect(r"#\s*$")
        self.c = p
        return self

    def cmd(self, line: str, timeout: int = 60) -> str:
        self.c.sendline(line)
        self.c.expect(r"#\s*$", timeout=timeout)
        out = self.c.before
        if re.search(r"Invalid input|Error|not exist|already a member", out):
            raise ConfigError(f"switch rejected {line!r}: {out.strip()[-300:]}")
        return out

    def running(self) -> str:
        return self.cmd("show running-config", timeout=120)

    def push(self, plan: Plan, minutes: int, allow_uplink_change: bool) -> None:
        if plan.touches_uplink and not allow_uplink_change:
            raise ConfigError("plan changes the uplink port or mgmt VLAN: needs allow_uplink_change (PLAN.md §8.2)")
        self.cmd(self.arm.format(minutes=minutes))
        self.cmd("configure terminal")
        for line in plan.commands:
            self.cmd(line.strip())
        self.cmd("end")

    def finish(self) -> None:
        """Call only after a NEW connection proved mgmt still works."""
        self.cmd("write memory", timeout=120)
        self.cmd(self.cancel)
        if self.none not in self.cmd(self.show):
            raise ConfigError("a reload is still scheduled after reload cancel: check the switch NOW")
