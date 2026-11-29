"""Independent firewall invariant checker (PLAN.md §4.3).

Reads ONLY the rendered VyOS `set` commands (never network/vyos/firewall.yaml or the
renderer's model) and evaluates hand-written probes from tests/firewall-invariants.yaml
against them: interface subnets → zones → destination NAT → zone rule sets → verdict.

It models what the policy *says*, for new connections. Live behaviour is checked
separately by tools/vlan-probe on real hardware.
"""

from __future__ import annotations

import ipaddress
import shlex
from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class Rule:
    action: str = "accept"
    protocol: str | None = None
    dports: str | None = None
    src: list = field(default_factory=list)   # [(kind, value)] kind: addr|addr-group|net-group
    dst: list = field(default_factory=list)
    nat_destination: bool = False


@dataclass
class Ruleset:
    default: str = "drop"
    rules: dict[int, Rule] = field(default_factory=dict)


@dataclass
class DnatRule:
    inbound: str | None = None
    protocol: str | None = None
    dports: str | None = None
    dst: str | None = None
    to_addr: str | None = None
    to_port: str | None = None


class Policy:
    def __init__(self, commands: list[str]):
        self.iface_nets: dict[str, list] = defaultdict(list)
        self.wan: set[str] = set()
        self.zone_members: dict[str, set] = defaultdict(set)
        self.zone_default: dict[str, str] = {}
        self.zone_from: dict[str, dict[str, str]] = defaultdict(dict)
        self.local_zone: str | None = None
        self.rulesets: dict[str, Ruleset] = defaultdict(Ruleset)
        self.addr_groups: dict[str, list] = defaultdict(list)
        self.net_groups: dict[str, list] = defaultdict(list)
        self.dnat: dict[int, DnatRule] = defaultdict(DnatRule)
        for line in commands:
            line = line.strip()
            if line.startswith("set "):
                self._parse(shlex.split(line)[1:])

    # -- parsing ----------------------------------------------------------------

    def _parse(self, t: list[str]) -> None:
        n = len(t)
        if t[:2] == ["interfaces", "ethernet"] and n >= 5:
            ifname = t[2]
            if t[3] == "vif" and n == 7 and t[5] == "address":
                ifname, val = f"{t[2]}.{t[4]}", t[6]
            elif t[3] == "address" and n == 5:
                val = t[4]
            else:
                return
            if val == "dhcp":
                self.wan.add(ifname)
            else:
                self.iface_nets[ifname].append(ipaddress.ip_interface(val))
        elif t[:2] == ["interfaces", "wireguard"] and n == 5 and t[3] == "address":
            self.iface_nets[t[2]].append(ipaddress.ip_interface(t[4]))
        elif t[:2] == ["container", "network"] and n == 5 and t[3] == "prefix":
            net = ipaddress.ip_network(t[4])
            self.iface_nets[f"pod-{t[2]}"].append(ipaddress.ip_interface(f"{net.network_address + 1}/{net.prefixlen}"))
        elif t[:2] == ["firewall", "zone"] and n >= 4:
            z = t[2]
            if t[3:5] == ["member", "interface"]:
                self.zone_members[z].add(t[5])
            elif t[3] == "default-action":
                self.zone_default[z] = t[4]
            elif t[3] == "local-zone":
                self.local_zone = z
            elif t[3] == "from" and t[5:7] == ["firewall", "name"]:
                self.zone_from[z][t[4]] = t[7]
        elif t[:3] == ["firewall", "ipv4", "name"] and n >= 6:
            rs = self.rulesets[t[3]]
            if t[4] == "default-action":
                rs.default = t[5]
            elif t[4] == "rule":
                r = rs.rules.setdefault(int(t[5]), Rule())
                k = t[6:]
                if k[0] == "action":
                    r.action = k[1]
                elif k[0] == "protocol":
                    r.protocol = k[1]
                elif k[:2] == ["destination", "port"]:
                    r.dports = k[2]
                elif k[:2] == ["connection-status", "nat"] and k[2] == "destination":
                    r.nat_destination = True
                elif k[0] in ("source", "destination"):
                    side = r.src if k[0] == "source" else r.dst
                    if k[1] == "address":
                        side.append(("addr", k[2]))
                    elif k[1] == "group":
                        side.append(({"address-group": "addr-group", "network-group": "net-group"}[k[2]], k[3]))
        elif t[:3] == ["firewall", "group", "address-group"] and n == 6:
            self.addr_groups[t[3]].append(t[5])
        elif t[:3] == ["firewall", "group", "network-group"] and n == 6:
            self.net_groups[t[3]].append(t[5])
        elif t[:3] == ["nat", "destination", "rule"] and n >= 6:
            d = self.dnat[int(t[3])]
            k = t[4:]
            if k[:2] == ["inbound-interface", "name"]:
                d.inbound = k[2]
            elif k[0] == "protocol":
                d.protocol = k[1]
            elif k[:2] == ["destination", "port"]:
                d.dports = k[2]
            elif k[:2] == ["destination", "address"]:
                d.dst = k[2]
            elif k[:2] == ["translation", "address"]:
                d.to_addr = k[2]
            elif k[:2] == ["translation", "port"]:
                d.to_port = k[2]

    # -- evaluation ---------------------------------------------------------------

    def iface_for(self, ip) -> str:
        for ifname, nets in self.iface_nets.items():
            if any(ip in n.network for n in nets):
                return ifname
        return next(iter(self.wan)) if self.wan else "wan"

    def is_router(self, ip) -> bool:
        return any(ip == n.ip for nets in self.iface_nets.values() for n in nets)

    def zone_of(self, ifname: str) -> str | None:
        for z, members in self.zone_members.items():
            if ifname in members:
                return z
        return None

    @staticmethod
    def _proto_ok(rule_proto: str | None, proto: str) -> bool:
        if rule_proto is None:
            return True
        if rule_proto == "tcp_udp":
            return proto in ("tcp", "udp")
        return rule_proto == proto

    @staticmethod
    def _port_ok(spec: str | None, port: int | None) -> bool:
        if spec is None:
            return True
        if port is None:
            return False
        for part in spec.split(","):
            lo, _, hi = part.partition("-")
            if int(lo) <= port <= int(hi or lo):
                return True
        return False

    def _addr_ok(self, matchers: list, ip) -> bool:
        for kind, val in matchers:
            neg = val.startswith("!")
            v = val.lstrip("!")
            if kind == "addr":
                hit = ip in ipaddress.ip_network(v, strict=False)
            elif kind == "addr-group":
                hit = any(ip == ipaddress.ip_address(a) for a in self.addr_groups.get(v, []))
            else:
                hit = any(ip in ipaddress.ip_network(nw) for nw in self.net_groups.get(v, []))
            if hit == neg:
                return False
        return True

    def evaluate(self, src: str, dst: str, proto: str, port: int | None) -> tuple[str, str]:
        # "router" = traffic the router itself originates (zone LOCAL as the source).
        from_router = src == "router"
        s_ip = ipaddress.ip_address("0.0.0.0" if from_router else src)
        # "router-wan" = the router's DHCP-assigned WAN address (unknown until runtime).
        to_router_wan = dst == "router-wan"
        d_ip = ipaddress.ip_address("0.0.0.0" if to_router_wan else dst)
        in_if = "local" if from_router else self.iface_for(s_ip)
        dnat_applied = False
        for _, d in sorted(self.dnat.items()):
            if from_router:
                break
            if d.inbound and d.inbound != in_if:
                continue
            if not self._proto_ok(d.protocol, proto) or not self._port_ok(d.dports, port):
                continue
            if d.dst:
                neg = d.dst.startswith("!")
                hit = d_ip in ipaddress.ip_network(d.dst.lstrip("!"), strict=False)
                if hit == neg:
                    continue
            if d.to_addr:
                d_ip = ipaddress.ip_address(d.to_addr)
            if d.to_port:
                port = int(d.to_port)
            dnat_applied = True
            break

        src_zone = self.local_zone if from_router else self.zone_of(in_if)
        to_router = (to_router_wan and not dnat_applied) or self.is_router(d_ip)
        if to_router:
            dst_zone = self.local_zone
        else:
            dst_zone = self.zone_of(self.iface_for(d_ip))
        trace = f"{in_if}({src_zone}) -> {d_ip}:{port}({dst_zone})" + (" [dnat]" if dnat_applied else "")
        if src_zone is None or dst_zone is None:
            return "drop", trace + " no zone"
        if src_zone == dst_zone and not to_router:
            return "accept", trace + " intra-zone"
        rs_name = self.zone_from.get(dst_zone, {}).get(src_zone)
        if rs_name is None:
            return self.zone_default.get(dst_zone, "drop"), trace + " no ruleset (zone default)"
        rs = self.rulesets[rs_name]
        for num, r in sorted(rs.rules.items()):
            if r.nat_destination and not dnat_applied:
                continue
            if not self._proto_ok(r.protocol, proto) or not self._port_ok(r.dports, port):
                continue
            if r.src and not self._addr_ok(r.src, s_ip):
                continue
            if r.dst and not self._addr_ok(r.dst, d_ip):
                continue
            return r.action, f"{trace} {rs_name} rule {num}"
        return rs.default, f"{trace} {rs_name} default"


def check(commands: list[str], invariants: dict) -> list[str]:
    """Return a list of failure messages (empty = all probes passed)."""
    pol = Policy(commands)
    failures = []
    for p in invariants.get("probes", []):
        if p.get("layer", "router") != "router":
            continue
        verdict, trace = pol.evaluate(p["from"], p["to"], p.get("proto", "tcp"), p.get("port"))
        if verdict != p["expect"]:
            failures.append(f"{p['name']}: expected {p['expect']}, got {verdict} ({trace})")
    return failures
