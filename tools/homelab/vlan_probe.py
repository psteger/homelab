"""Live VLAN + firewall probe (PLAN.md Phase 2/3: tools/vlan-probe).

Run as root on a laptop cabled to the switch's `test-trunk` port (all VLANs tagged):

  sudo uv run homelab vlan-probe --iface enp0s31f6           # DHCP checks + live invariants
  uv run homelab vlan-probe --iface enp0s31f6 --plan         # show what would run, touch nothing

Per VLAN it creates a network namespace with a VLAN sub-interface. DHCP check: the lease's
subnet, gateway (.1) and DNS server (Pi-hole). Invariants: every router-layer probe in
tests/firewall-invariants.yaml whose source is in a VLAN runs with that exact source
address. When the destination is a client address, a listener answers there from the
destination VLAN's namespace, so the probe measures the router, not an absent host.

Verdicts: TCP connect or RST = accept (the packet got through), timeout = drop. This relies
on the firewall only ever dropping, never rejecting (a firewall RST would read as accept);
tests/test_vlan_probe.py fails if a reject action appears.
UDP: DNS and NTP get real queries; other UDP needs a listener (datagram arrives = accept).
Probes needing another vantage point (from WAN, VPN, the router or a container) are
reported as skipped, with the reason.
"""

from __future__ import annotations

import ipaddress
import shutil
import struct
import subprocess
import threading
import time
from dataclasses import dataclass

from .config import ConfigError
from .net import Addressing

TIMEOUT = 3.0


@dataclass
class Planned:
    probe: dict
    src_vlan: str | None
    dst_vlan: str | None       # destination VLAN when a local listener is needed
    skip: str | None = None


def plan(probes: list[dict], addr: Addressing) -> list[Planned]:
    """Decide how each router-layer probe runs (pure; unit-tested)."""
    infra = {str(addr.host(net, part)) for net, names in addr.reservations.items()
             for name, part in names.items() if net in addr.vlans and name in ("router", "switch")}
    infra |= {str(addr.gateway(v)) for v in addr.vlans}
    out = []
    for p in probes:
        if p.get("layer", "router") != "router":
            continue
        src, dst = p["from"], p["to"]
        if src in ("router",):
            out.append(Planned(p, None, None, "source is the router itself"))
            continue
        sv = vlan_of(src, addr)
        if sv is None:
            why = {"wireguard": "needs a WireGuard peer (Phase 3 Slate test)",
                   "tailscale": "needs a tailnet client"}.get(net_of(src, addr) or "", "needs an external/WAN vantage point (Phase 3)")
            if src.startswith("172.16.255."):
                why = "break-glass port (cable the laptop to the router's onboard NIC to test)"
            if net_of(src, addr) == "containers":
                why = "source is a router container"
            out.append(Planned(p, None, None, why))
            continue
        if dst == "router-wan":
            out.append(Planned(p, sv, None, "WAN-side destination; test from outside (Phase 3)"))
            continue
        dv = vlan_of(dst, addr)
        needs_listener = dv is not None and dst not in infra
        out.append(Planned(p, sv, dv if needs_listener else None))
    return out


def vlan_of(ip: str, addr: Addressing) -> str | None:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    for v in addr.vlans:
        if a in addr.subnet(v):
            return v
    return None


def net_of(ip: str, addr: Addressing) -> str | None:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    for n, cidr in addr.networks.items():
        if a in ipaddress.ip_network(cidr):
            return n
    return None


# --- live side (root) ----------------------------------------------------------------

def sh(*cmd: str, check: bool = True, timeout: int = 30) -> str:
    r = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise ConfigError(f"{' '.join(cmd)}: {r.stderr.strip()}")
    return r.stdout


class Lab:
    """Namespaces + VLAN interfaces on the trunk; always torn down."""

    def __init__(self, iface: str, addr: Addressing):
        self.iface, self.addr, self.ns = iface, addr, {}

    def __enter__(self):
        for v, spec in self.addr.vlans.items():
            ns, dev = f"hp-{v}", f"hp{spec['id']}"
            sh("ip", "netns", "add", ns)
            sh("ip", "link", "add", "link", self.iface, "name", dev, "type", "vlan", "id", str(spec["id"]))
            sh("ip", "link", "set", dev, "netns", ns)
            sh("ip", "-n", ns, "link", "set", "lo", "up")
            sh("ip", "-n", ns, "link", "set", dev, "up")
            self.ns[v] = (ns, dev)
        return self

    def __exit__(self, *exc):
        for ns, _ in self.ns.values():
            sh("ip", "netns", "del", ns, check=False)

    def nsexec(self, vlan: str, *cmd: str, timeout: int = 30, check: bool = True) -> str:
        return sh("ip", "netns", "exec", self.ns[vlan][0], *cmd, timeout=timeout, check=check)

    def add_ip(self, vlan: str, ip: str) -> None:
        ns, dev = self.ns[vlan]
        pfx = self.addr.subnet(vlan).prefixlen
        sh("ip", "-n", ns, "addr", "replace", f"{ip}/{pfx}", "dev", dev)
        sh("ip", "-n", ns, "route", "replace", "default", "via", str(self.addr.gateway(vlan)), check=False)

    def dhcp(self, vlan: str) -> dict:
        """One DHCP exchange with whatever client exists; returns lease facts."""
        ns, dev = self.ns[vlan]
        if shutil.which("dhcpcd"):
            out = self.nsexec(vlan, "dhcpcd", "-1", "-4", "-T", dev, timeout=40, check=False)
            facts = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
            return {"ip": facts.get("new_ip_address"), "router": facts.get("new_routers"),
                    "dns": facts.get("new_domain_name_servers"), "mask": facts.get("new_subnet_cidr")}
        if shutil.which("udhcpc"):
            out = self.nsexec(vlan, "udhcpc", "-i", dev, "-n", "-q", "-f", "-s", "/bin/true", "-v", timeout=40, check=False)
            return {"raw": out}
        raise ConfigError("no DHCP client found: sudo dnf install dhcpcd")


def tcp_verdict(lab: Lab, vlan: str, src: str, dst: str, port: int) -> str:
    code = (f"import socket;s=socket.socket();s.settimeout({TIMEOUT});s.bind(('{src}',0))\n"
            f"try:\n s.connect(('{dst}',{port}));print('accept')\n"
            "except ConnectionRefusedError:print('accept')\n"
            "except OSError:print('drop')")
    return lab.nsexec(vlan, "python3", "-c", code, timeout=15).strip()


def icmp_verdict(lab: Lab, vlan: str, src: str, dst: str) -> str:
    """ping prints statistics on failure too: the verdict is the exit status, never stdout."""
    r = subprocess.run(["ip", "netns", "exec", lab.ns[vlan][0], "ping", "-c1", "-W2", "-I", src, dst],
                       capture_output=True, text=True, timeout=15)
    return "accept" if r.returncode == 0 else "drop"


def dns_query() -> bytes:
    return struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"\x03one\x03one\x03one\x03one\x00\x00\x01\x00\x01"


def udp_verdict(lab: Lab, vlan: str, src: str, dst: str, port: int, listener_hit=None) -> str:
    payload = dns_query() if port == 53 else (b"\x1b" + 47 * b"\0" if port == 123 else b"homelab-probe")
    code = (f"import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.settimeout({TIMEOUT});"
            f"s.bind(('{src}',0));s.sendto({payload!r},('{dst}',{port}))\n"
            "try:\n s.recvfrom(2048);print('accept')\nexcept OSError:print('noreply')")
    r = lab.nsexec(vlan, "python3", "-c", code, timeout=15).strip()
    if r == "accept":
        return "accept"
    if listener_hit is not None:
        time.sleep(0.5)
        return "accept" if listener_hit.is_set() else "drop"
    return "drop" if port in (53, 123) else "unknown"


def listener(lab: Lab, vlan: str, ip: str, proto: str, port: int):
    """Start a one-shot listener in the destination namespace; returns (proc, hit-event)."""
    hit = threading.Event()
    kind = "SOCK_STREAM" if proto == "tcp" else "SOCK_DGRAM"
    code = (f"import socket;s=socket.socket(socket.AF_INET,socket.{kind});"
            "s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
            f"s.bind(('{ip}',{port}));s.settimeout(8)\n"
            + ("s.listen(1)\ntry:\n c,_=s.accept();print('hit',flush=True)\nexcept OSError:pass"
               if proto == "tcp" else
               "try:\n s.recvfrom(2048);print('hit',flush=True)\nexcept OSError:pass"))
    proc = subprocess.Popen(["ip", "netns", "exec", lab.ns[vlan][0], "python3", "-c", code],
                            stdout=subprocess.PIPE, text=True)

    def watch():
        if proc.stdout and "hit" in proc.stdout.read():
            hit.set()
    threading.Thread(target=watch, daemon=True).start()
    time.sleep(0.4)
    return proc, hit


def run_live(iface: str, addr: Addressing, probes: list[dict], log=print) -> list[str]:
    failures = []
    with Lab(iface, addr) as lab:
        log("== DHCP")
        for v in addr.vlans:
            lease = lab.dhcp(v)
            gw, dns = str(addr.gateway(v)), str(addr.reservation("containers.pihole"))
            ok = (lease.get("router") == gw and dns in (lease.get("dns") or "")
                  and lease.get("ip") and ipaddress.ip_address(lease["ip"]) in addr.subnet(v)) if "ip" in lease else None
            log(f"   {v:8} {'ok' if ok else ('?' if ok is None else 'FAIL')} {lease}")
            if ok is False:
                failures.append(f"DHCP {v}: {lease}")
            sh("ip", "-n", lab.ns[v][0], "addr", "flush", "dev", lab.ns[v][1], check=False)
        log("== invariants")
        for pl in plan(probes, addr):
            p = pl.probe
            if pl.skip:
                log(f"   skip  {p['name']}: {pl.skip}")
                continue
            lab.add_ip(pl.src_vlan, p["from"])
            proc = hit = None
            if pl.dst_vlan:
                lab.add_ip(pl.dst_vlan, p["to"])
                proc, hit = listener(lab, pl.dst_vlan, p["to"], "tcp" if p.get("proto") == "tcp" else "udp", p["port"])
            proto = p.get("proto", "tcp")
            if proto == "tcp":
                got = tcp_verdict(lab, pl.src_vlan, p["from"], p["to"], p["port"])
            elif proto == "udp":
                got = udp_verdict(lab, pl.src_vlan, p["from"], p["to"], p["port"], hit)
            else:
                got = icmp_verdict(lab, pl.src_vlan, p["from"], p["to"])
            if proc:
                proc.kill()
            status = "ok  " if got == p["expect"] else ("??  " if got == "unknown" else "FAIL")
            log(f"   {status} {p['name']}: expected {p['expect']}, got {got}")
            if status == "FAIL":
                failures.append(f"{p['name']}: expected {p['expect']}, got {got}")
    return failures
