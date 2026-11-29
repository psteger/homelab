"""Render the ICX 6610 (FastIron 08.0.30) configuration from icx6610.yaml + vlans.yaml (PLAN.md §8.2).

FastIron notes this renderer relies on:
  * `default-vlan-id 999` makes the blackhole VLAN the default VLAN. Tagged-only ports
    stay untagged members of the default VLAN, so untagged frames on trunks land in an
    empty VLAN.
  * 08.0.30 needs `dual-mode <vlan>` (port tagged in that VLAN) for a native/untagged
    VLAN on a port that also carries tagged VLANs.
"""

from __future__ import annotations

import ipaddress
import re

from .config import ConfigError
from .net import Addressing
from .secrets_init import todos

PORT_RE = re.compile(r"^(\d+)/(\d+)/(\d+)$")


def _key(p: str) -> tuple[int, int, int]:
    m = PORT_RE.match(p)
    if not m:
        raise ConfigError(f"bad port name: {p}")
    return tuple(int(x) for x in m.groups())  # type: ignore[return-value]


def expand_ranges(ranges: list[str]) -> list[str]:
    out = []
    for r in ranges:
        unit_mod, _, span = r.rpartition("/")
        lo, _, hi = span.partition("-")
        for n in range(int(lo), int(hi or lo) + 1):
            out.append(f"{unit_mod}/{n}")
    return sorted(set(out), key=_key)


def compress(ports: list[str]) -> str:
    """['1/1/10','1/1/11','1/1/12','1/3/1'] → 'ethe 1/1/10 to 1/1/12 ethe 1/3/1'."""
    ps = sorted(set(ports), key=_key)
    parts, i = [], 0
    while i < len(ps):
        j = i
        while j + 1 < len(ps):
            a, b = _key(ps[j]), _key(ps[j + 1])
            if a[:2] == b[:2] and b[2] == a[2] + 1:
                j += 1
            else:
                break
        parts.append(f"ethe {ps[i]}" if i == j else f"ethe {ps[i]} to {ps[j]}")
        i = j + 1
    return " ".join(parts)


def resolve_port(spec: dict, roles: dict) -> dict:
    """Merge a port's role defaults with its own fields → {mode, vlan|native, tagged}."""
    role = spec.get("role", "access")
    base = dict(roles.get(role, {}))
    if role in ("access", "hypervisor") and role not in roles:
        base = {"mode": "access" if role == "access" else "trunk"}
    merged = {**base, **{k: v for k, v in spec.items() if k not in ("role", "desc", "uplink")}}
    merged.setdefault("mode", "access")
    return merged


def render(model: dict) -> str:
    sw, vlans_doc, sec = model["switch"], model["vlans"], model["secrets"]["switch"]
    todos(sec, "switch")
    addr = Addressing(vlans_doc)
    vlans = vlans_doc["vlans"]
    bh = vlans_doc["blackhole"]
    managed = expand_ranges(sw["port_ranges"])
    for p in sw["ports"]:
        if p not in managed:
            raise ConfigError(f"port {p} is not inside port_ranges")

    untagged: dict[str, list[str]] = {v: [] for v in vlans}
    tagged: dict[str, list[str]] = {v: [] for v in vlans}
    dual: dict[str, str] = {}
    for port, spec in sw["ports"].items():
        r = resolve_port(spec, sw.get("roles", {}))
        if r["mode"] == "access":
            v = r.get("vlan")
            if v not in vlans:
                raise ConfigError(f"{port}: access VLAN {v!r} unknown")
            untagged[v].append(port)
        else:
            t = list(vlans) if r.get("tagged") == "all" else list(r.get("tagged") or [])
            native = r.get("native")
            if native:
                t = [native] + [x for x in t if x != native]
                dual[port] = native
            for v in t:
                if v not in vlans:
                    raise ConfigError(f"{port}: tagged VLAN {v!r} unknown")
                tagged[v].append(port)

    mgmt_vlan = sw["mgmt"]["vlan"]
    uplinks = [p for p, s in sw["ports"].items() if s.get("uplink")]
    for u in uplinks:
        if u not in tagged[mgmt_vlan]:
            raise ConfigError(f"uplink {u} must carry the mgmt VLAN tagged")

    L: list[str] = []
    a = L.append
    a(f"! Rendered by tools/homelab from network/switch/{sw['switch']}.yaml (PLAN.md §8.2). Do not edit on the switch.")
    a("!")
    a(f"hostname {sw['hostname']}")
    a(f"default-vlan-id {bh['id']}")
    a("!")
    a(f"vlan {bh['id']} name {bh['name']} by port")
    a("!")
    for name, vl in sorted(vlans.items(), key=lambda kv: kv[1]["id"]):
        a(f"vlan {vl['id']} name {name} by port")
        if tagged[name]:
            a(f" tagged {compress(tagged[name])}")
        if untagged[name]:
            a(f" untagged {compress(untagged[name])}")
        if name == mgmt_vlan:
            a(f" router-interface ve {vl['id']}")
        a(" spanning-tree 802-1w")
        a("!")

    used = set(sw["ports"])
    for port in managed:
        a(f"interface ethernet {port}")
        if port in used:
            desc = str(sw["ports"][port].get("desc", "")).replace(" ", "_")
            if desc:
                a(f" port-name {desc}")
            if port in dual:
                a(f" dual-mode {vlans[dual[port]]['id']}")
            a(" enable")
        else:
            a(" port-name unused")
            a(" disable")
        a("!")

    m = sw["mgmt"]
    ip = ipaddress.ip_interface(m["ip"])
    a(f"interface ve {vlans[mgmt_vlan]['id']}")
    a(f" ip address {ip.ip} {ip.netmask}")
    a("!")
    a(f"ip route 0.0.0.0/0 {m['gateway']}")
    a(f"ip dns server-address {m['dns']}")
    a("!")
    a("access-list 10 remark snmp-scrapers")
    for ref in sw.get("snmp_allowed", []):
        a(f"access-list 10 permit host {addr.resolve(ref)}")
    a("access-list 10 deny any")
    a(f"snmp-server community {sec['snmp_community']} ro 10")
    a("!")
    a("ntp")
    a(f" server {m['ntp']}")
    a("!")
    a("no telnet server")
    a("no web-management http")
    a("ip ssh password-authentication no")
    a("!")
    a("end")
    return "\n".join(L) + "\n"


def baseline(model: dict) -> str:
    """Phase 0 baseline to paste over the serial console (PLAN.md Phase 0, §7.5).

    Deliberately minimal: it only adds the final management path. Existing VLAN 1 ports
    keep serving the old LAN; the default-VLAN move and port assignments happen in the
    Stage B push, inside its reload-after window.
    """
    sw, vlans = model["switch"], model["vlans"]["vlans"]
    m = sw["mgmt"]
    vid = vlans[m["vlan"]]["id"]
    ip = ipaddress.ip_interface(m["ip"])
    uplinks = [p for p, s in sw["ports"].items() if s.get("uplink")]
    if len(uplinks) != 1:
        raise ConfigError("exactly one port must be marked uplink: true")
    return "\n".join([
        "! Phase 0 switch baseline (PLAN.md). Paste in config mode over the serial console.",
        "! Keeps VLAN 1 serving the current LAN; adds only the final management path.",
        "enable",
        "configure terminal",
        f"hostname {sw['hostname']}",
        f"vlan {vid} name {m['vlan']} by port",
        f" tagged ethe {uplinks[0]}",
        f" router-interface ve {vid}",
        " exit",
        f"interface ve {vid}",
        f" ip address {ip.ip} {ip.netmask}",
        " exit",
        f"ip route 0.0.0.0/0 {m['gateway']}",
        "crypto key generate rsa modulus 2048",
        "! Import the Stage B / workstation public key here (see docs/runbooks/phase0.md, step 6),",
        "! confirm key login works from the trusted side, THEN disable passwords:",
        "! ip ssh password-authentication no",
        "no telnet server",
        "no web-management http",
        "write memory",
        "end",
    ]) + "\n"
