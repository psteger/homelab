"""Render the full VyOS configuration as `set` commands plus support files (PLAN.md §4, §8.1).

Output is a FULL config: applying it means `load` of an empty config followed by these
commands (the reconciler does a full replace so drift is removed).
"""

from __future__ import annotations

import hashlib
import ipaddress
from dataclasses import dataclass, field

from .config import ConfigError
from .net import Addressing
from .secrets_init import todos

PROTO = {"tcp", "udp", "tcp_udp", "icmp"}


def q(v) -> str:
    s = str(v)
    if "'" in s:
        raise ConfigError(f"single quote not allowed in VyOS value: {s!r}")
    return f"'{s}'"


@dataclass
class Rendered:
    commands: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)   # absolute router path → content

    def set(self, path: str, value=None) -> None:
        self.commands.append(f"set {path}" + (f" {q(value)}" if value is not None else ""))


# PLAN.md D3. VyOS runs this before it names interfaces and loads the config. It lives in
# /config, so it survives image upgrades; the modprobe.d file it writes doesn't (it's in the
# image), so the first boot of a new image reloads ixgbe once, later boots don't need to.
PRECONFIG_IXGBE = """#!/bin/sh
# Rendered by homelab (PLAN.md D3): the 82599 refuses non-Intel SFP+ modules unless ixgbe
# loads with allow_unsupported_sfp=1. A no-op for accepted modules and machines without ixgbe.
CONF=/etc/modprobe.d/homelab-ixgbe.conf
if ! modinfo ixgbe >/dev/null 2>&1; then
    logger -t homelab-preconfig "no ixgbe module on this machine"
    exit 0
fi
if [ ! -f "$CONF" ]; then
    echo "options ixgbe allow_unsupported_sfp=1" > "$CONF"
    if lsmod | grep -q '^ixgbe '; then
        modprobe -r ixgbe && modprobe ixgbe
        logger -t homelab-preconfig "ixgbe reloaded with allow_unsupported_sfp=1"
        exit 0
    fi
fi
logger -t homelab-preconfig "ixgbe options in place"
"""


def executable(path: str) -> bool:
    """Rendered files VyOS executes: boot hooks and shell scripts."""
    return path.startswith("/config/scripts/") or path.endswith(".sh")


def stable_mac(*parts: str) -> str:
    """Deterministic locally administered MAC, so a full re-apply never shows a diff."""
    h = hashlib.sha256("/".join(parts).encode()).digest()
    return "02:" + ":".join(f"{b:02x}" for b in h[:5])


class VyosRenderer:
    def __init__(self, model: dict):
        self.m = model
        self.v = model["values"]
        self.fw = model["firewall"]
        self.sec = model["secrets"]["vyos"]
        todos(self.sec, "VyOS secrets")
        todos(self.v, "network values/overrides")
        self.addr = Addressing(model["vlans"])
        self.addr.check_reservations()
        self.out = Rendered()
        ifs = self.v["interfaces"]
        self.wan, self.lan, self.bg = ifs["wan"], ifs["lan"], ifs["breakglass"]

    # -- naming ---------------------------------------------------------------

    def vlan_if(self, vlan: str) -> str:
        return f"{self.lan}.{self.addr.vlans[vlan]['id']}"

    def iface(self, symbolic: str) -> str:
        """Firewall zone interface names: values.interfaces keys, or literal names."""
        return self.v["interfaces"].get(symbolic, symbolic)

    @property
    def pihole_ip(self) -> str:
        return str(self.addr.reservation("containers.pihole"))

    # -- top level ------------------------------------------------------------

    def render(self) -> Rendered:
        self.system()
        self.interfaces()
        self.firewall()
        self.nat()
        self.dhcp()
        self.services()
        self.containers()
        self.suricata()
        return self.out

    # -- system ---------------------------------------------------------------

    def system(self) -> None:
        s, v = self.out.set, self.v
        s("system host-name", v["hostname"])
        s("system time-zone", v["timezone"])
        for ns in v["system_name_servers"]:
            s("system name-server", ns)
        s("system console device ttyS0 speed", 115200)
        if v.get("console", "kvm") == "serial":         # kernel console on serial; kvm keeps it on the monitor
            s("system console device ttyS0 kernel")
        s("system config-management commit-revisions", 100)
        s("system config-management commit-confirm action", "reload")   # rollback = reload, not reboot (§8.1)
        s("system login user vyos authentication encrypted-password", self.sec["console_password_hash"])
        s("system login user vyos authentication plaintext-password", "")   # VyOS keeps this empty next to the hash
        # Stock VyOS defaults: rendered so a full replace doesn't silently drop them.
        s("system login operator-group default command-policy allow", "*")
        s("system option reboot-on-upgrade-failure", 5)
        s("system syslog local facility local7 level", "debug")
        keys = dict(v.get("admin_ssh_keys") or {})
        ktype, kdata = self.m["secrets"]["automation_ssh"]["public_key"].split()[:2]
        keys["automation"] = {"type": ktype, "key": kdata}
        for name, k in sorted(keys.items()):
            s(f"system login user vyos authentication public-keys {name} key", k["key"])
            s(f"system login user vyos authentication public-keys {name} type", k["type"])
        s("system ipv6 disable-forwarding")
        s("system syslog local facility all level", "info")
        if v["pxe"]["enabled"]:
            s("system conntrack modules tftp")

    # -- interfaces -----------------------------------------------------------

    def interfaces(self) -> None:
        s, v = self.out.set, self.v
        w = f"interfaces ethernet {self.wan}"
        s(f"{w} description", v["wan"]["description"])
        s(f"{w} address", "dhcp")
        for o in v["wan"]["offload"]:
            s(f"{w} offload {o}")
        if v["wan"].get("mac"):
            s(f"{w} mac", v["wan"]["mac"])

        l = f"interfaces ethernet {self.lan}"
        s(f"{l} description", v["lan"]["description"])
        for o in v["lan"]["offload"]:
            s(f"{l} offload {o}")
        for name, vl in self.addr.vlans.items():
            s(f"{l} vif {vl['id']} description", name)
            s(f"{l} vif {vl['id']} address", self.addr.iface_cidr(name))

        s("interfaces loopback lo")
        b = f"interfaces ethernet {self.bg}"
        s(f"{b} description", v["breakglass"]["description"])
        s(f"{b} address", v["breakglass"]["address"])
        for o in v["breakglass"].get("offload", []):
            s(f"{b} offload {o}")

        wg = v["wireguard"]
        i = f"interfaces wireguard {wg['interface']}"
        s(f"{i} address", wg["address"])
        s(f"{i} port", wg["port"])
        s(f"{i} private-key", self.sec["wireguard_private_key"])
        s(f"{i} description", "WireGuard (Slate AX and other peers)")
        for name, p in sorted((wg.get("peers") or {}).items()):
            s(f"{i} peer {name} public-key", p["public_key"])
            for a in p["allowed_ips"]:
                s(f"{i} peer {name} allowed-ips", a)

    # -- firewall -------------------------------------------------------------

    def _ports(self, port) -> str:
        if port == "wireguard":
            return str(self.v["wireguard"]["port"])
        if isinstance(port, list):
            return ",".join(str(p) for p in port)
        return str(port)

    def _group_kind(self, name: str) -> str | None:
        if name in (self.fw.get("address_groups") or {}):
            return "address-group"
        if name in (self.fw.get("network_groups") or {}):
            return "network-group"
        return None

    def _match(self, base: str, side: str, ref: str) -> None:
        kind = self._group_kind(ref)
        if kind:
            self.out.set(f"{base} {side} group {kind}", ref.upper())
        else:
            self.out.set(f"{base} {side} address", self.addr.resolve(ref))

    def _policy(self, pol) -> tuple[str, list[dict]]:
        if pol == "accept":
            return "accept", []
        if isinstance(pol, list):
            return "drop", pol
        if isinstance(pol, dict):
            return pol.get("default", "drop"), pol.get("rules", [])
        raise ConfigError(f"bad firewall policy: {pol!r}")

    def _ruleset(self, name: str, pol) -> None:
        s = self.out.set
        default, rules = self._policy(pol)
        base = f"firewall ipv4 name {name}"
        s(f"{base} default-action", default)
        for n, r in enumerate(rules, start=1):
            rb = f"{base} rule {n * 10}"
            s(f"{rb} action", r.get("action", "accept"))
            if r.get("dnat"):
                s(f"{rb} connection-status nat", "destination")
            if "proto" in r:
                if r["proto"] not in PROTO:
                    raise ConfigError(f"{name}: bad proto {r['proto']}")
                s(f"{rb} protocol", r["proto"])
            if "src" in r:
                self._match(rb, "source", r["src"])
            if "dst" in r:
                self._match(rb, "destination", r["dst"])
            if "port" in r:
                if r.get("proto") not in ("tcp", "udp", "tcp_udp"):
                    raise ConfigError(f"{name}: port needs proto tcp/udp/tcp_udp")
                s(f"{rb} destination port", self._ports(r["port"]))

    def firewall(self) -> None:
        s, fw = self.out.set, self.fw
        for st, act in (("established", "accept"), ("related", "accept"), ("invalid", "drop")):
            s(f"firewall global-options state-policy {st} action", act)
        # The state policy also applies to bridged traffic, and ARP has no conntrack state
        # ("invalid"), so without this the container bridges drop ARP and containers are cut off.
        s("firewall global-options apply-to-bridged-traffic accept-invalid ethernet-type", "arp")

        for g, members in sorted((fw.get("address_groups") or {}).items()):
            for m in members:
                s(f"firewall group address-group {g.upper()} address", self.addr.resolve(m))
        for g, nets in sorted((fw.get("network_groups") or {}).items()):
            for n in nets:
                s(f"firewall group network-group {g.upper()} network", n)

        zones = fw["zones"]
        for z, spec in zones.items():
            Z = f"firewall zone {z.upper()}"
            s(f"{Z} default-action", "drop")
            for vl in spec.get("vlans", []):
                s(f"{Z} member interface", self.vlan_if(vl))
            for i in spec.get("interfaces", []):
                s(f"{Z} member interface", self.iface(i))
        s("firewall zone LOCAL local-zone")
        s("firewall zone LOCAL default-action", "drop")

        for src, dsts in fw.get("forward", {}).items():
            for dst, pol in dsts.items():
                if src not in zones or dst not in zones:
                    raise ConfigError(f"forward {src}->{dst}: unknown zone")
                name = f"{src.upper()}-{dst.upper()}"
                self._ruleset(name, pol)
                s(f"firewall zone {dst.upper()} from {src.upper()} firewall name", name)
        for src, pol in fw.get("local", {}).items():
            if src not in zones:
                raise ConfigError(f"local from {src}: unknown zone")
            name = f"{src.upper()}-LOCAL"
            self._ruleset(name, pol)
            s(f"firewall zone LOCAL from {src.upper()} firewall name", name)
        # Traffic the router itself originates also passes zone policy in VyOS.
        for dst, pol in (fw.get("local_out") or {}).items():
            if dst not in zones:
                raise ConfigError(f"local_out to {dst}: unknown zone")
            name = f"LOCAL-{dst.upper()}"
            self._ruleset(name, pol)
            s(f"firewall zone {dst.upper()} from LOCAL firewall name", name)

        if self.v.get("flowtable"):
            s("firewall flowtable FT interface", self.wan)
            s("firewall flowtable FT interface", self.lan)
            s("firewall flowtable FT offload", "software")
            fb = "firewall ipv4 forward filter"
            s(f"{fb} default-action", "accept")   # zones do the filtering; this chain only offloads
            s(f"{fb} rule 10 action", "offload")
            s(f"{fb} rule 10 offload-target", "FT")
            s(f"{fb} rule 10 state", "established")
            s(f"{fb} rule 10 state", "related")
            s(f"{fb} rule 10 description", "software flow offload for established flows")

    # -- NAT ------------------------------------------------------------------

    def nat(self) -> None:
        s, v = self.out.set, self.v
        lan_super = self.addr.networks["lan_supernet"]
        s("nat source rule 100 description", "masquerade internal networks to WAN")
        s("nat source rule 100 outbound-interface name", self.wan)
        s("nat source rule 100 source address", lan_super)
        s("nat source rule 100 translation address", "masquerade")

        # DNS redirect: any port-53 traffic not aimed at Pi-hole goes to Pi-hole.
        redirect_ifs = [self.vlan_if(n) for n in self.addr.vlans] + [v["wireguard"]["interface"]]
        for n, ifname in enumerate(redirect_ifs, start=1):
            rb = f"nat destination rule {n * 10}"
            s(f"{rb} description", f"DNS redirect {ifname}")
            s(f"{rb} inbound-interface name", ifname)
            s(f"{rb} protocol", "tcp_udp")
            s(f"{rb} destination port", 53)
            s(f"{rb} destination address", f"!{self.pihole_ip}")
            s(f"{rb} translation address", self.pihole_ip)

        # Built-in: Tailscale direct connections to its container (WAN udp 41641).
        ts = v["containers"]["tailscale"]
        rb = "nat destination rule 90"
        s(f"{rb} description", "Tailscale direct connections")
        s(f"{rb} inbound-interface name", self.wan)
        s(f"{rb} protocol", "udp")
        s(f"{rb} destination port", 41641)
        s(f"{rb} translation address", str(self.addr.reservation(f"{ts['network']}.tailscale")))

        servers = self.addr.subnet("servers")
        for n, pf in enumerate(v.get("port_forwards") or [], start=100):
            to = ipaddress.ip_address(self.addr.resolve(pf["to"]).split("/")[0])
            if to not in servers:
                raise ConfigError(f"port forward {pf['name']}: target {to} is not in the servers VLAN")
            rb = f"nat destination rule {n * 10}"
            s(f"{rb} description", f"port forward {pf['name']}")
            s(f"{rb} inbound-interface name", self.wan)
            s(f"{rb} protocol", pf["proto"])
            s(f"{rb} destination port", pf["port"])
            s(f"{rb} translation address", str(to))
            if pf.get("to_port"):
                s(f"{rb} translation port", pf["to_port"])

    # -- DHCP -----------------------------------------------------------------

    def dhcp(self) -> None:
        s, v = self.out.set, self.v
        hosts = self.m["inventory"]
        for name, vl in self.addr.vlans.items():
            if not vl.get("dhcp"):
                continue
            net = self.addr.subnet(name)
            sn = f"service dhcp-server shared-network-name {name.upper()}"
            sub = f"{sn} subnet {net}"
            s(f"{sn} authoritative")
            s(f"{sub} subnet-id", vl["id"])
            s(f"{sub} option default-router", self.addr.gateway(name))
            s(f"{sub} option name-server", self.pihole_ip)
            s(f"{sub} option ntp-server", self.addr.gateway(name))
            if v["dhcp"].get("domain_search"):
                s(f"{sub} option domain-search", v["dhcp"]["domain_search"])
            s(f"{sub} lease", vl["dhcp"].get("lease_seconds", v["dhcp"]["lease_seconds"]))
            s(f"{sub} range 0 start", self.addr.host(name, vl["dhcp"]["start"]))
            s(f"{sub} range 0 stop", self.addr.host(name, vl["dhcp"]["stop"]))
            if vl.get("pxe") and v["pxe"]["enabled"]:
                s(f"{sub} option tftp-server-name", self.addr.gateway(name))
                s(f"{sub} option bootfile-name", v["pxe"]["bootfile"])
            for h, spec in sorted(hosts.items()):
                if spec["vlan"] != name:
                    continue
                ip = spec.get("ip") or str(self.addr.reservation(f"{name}.{h}"))
                if ipaddress.ip_address(ip) not in net:
                    raise ConfigError(f"inventory {h}: {ip} not in {name}")
                s(f"{sub} static-mapping {h} mac", spec["mac"].lower())
                s(f"{sub} static-mapping {h} ip-address", ip)

    # -- services -------------------------------------------------------------

    def services(self) -> None:
        s, v = self.out.set, self.v
        for srv in v["ntp_servers"]:
            s("service ntp server", srv)
        s("service ntp allow-client address", self.addr.networks["lan_supernet"])
        s("service ntp allow-client address", str(ipaddress.ip_network(v["breakglass"]["address"], strict=False)))
        # VyOS NTP admits only one IPv4 listen-address, so it listens on all of them and
        # the firewall decides who may ask (WAN can't).

        s("service ssh port", v["ssh"]["port"])
        s("service ssh disable-password-authentication")

        if v["api"]["enabled"]:
            s("service https api keys id reconciler key", self.sec["api_key"])
            s("service https api rest")

        if v["ddns"]["enabled"]:
            d = "service dns dynamic name cloudflare"
            s(f"{d} address interface", self.wan)
            s(f"{d} protocol", "cloudflare")
            s(f"{d} zone", v["domain"])
            s(f"{d} host-name", f"{v['ddns']['host']}.{v['domain']}")
            s(f"{d} password", self.sec["cloudflare_api_token"])
            s(f"{d} ip-version", "ipv4")

        for n in v.get("mdns_repeater") or []:
            s("service mdns repeater interface", self.vlan_if(n))

        if (v.get("nic") or {}).get("ixgbe_allow_unsupported_sfp", True):
            self.out.files["/config/scripts/vyos-preconfig-bootup.script"] = PRECONFIG_IXGBE

        if v["pxe"]["enabled"]:
            s("service tftp-server directory", v["pxe"]["tftp_dir"])
            for n, vl in self.addr.vlans.items():
                if vl.get("pxe"):
                    s("service tftp-server listen-address", self.addr.gateway(n))
            self.out.files[f"{v['pxe']['tftp_dir']}/autoexec.ipxe"] = self._ipxe()

        if v.get("node_exporter"):
            s("service monitoring prometheus node-exporter listen-address", self.addr.gateway("servers"))

    def _ipxe(self) -> str:
        t = self.m.get("talos") or {}
        schematic = t.get("schematic_id", "SCHEMATIC_ID")
        version = t.get("version", "TALOS_VERSION")
        return (
            "#!ipxe\n"
            "# Served by VyOS TFTP. ipxe.efi runs autoexec.ipxe automatically, then chains to\n"
            "# Talos Image Factory (PLAN.md Phase 5). Values come from talos/talconfig.yaml.\n"
            "dhcp\n"
            f"chain --autofree https://pxe.factory.talos.dev/pxe/{schematic}/{version}/metal-amd64\n"
        )

    # -- containers -----------------------------------------------------------

    def containers(self) -> None:
        s, v = self.out.set, self.v
        c = v["containers"]
        net = c["network"]
        s(f"container network {net} prefix", self.addr.networks["containers"])
        s(f"container network {net} description", "router-internal container network")
        s(f"container network {net} no-name-server")     # containers set their own resolvers below

        p = c["pihole"]
        b = "container name pihole"
        s(f"{b} image", p["image"])
        s(f"{b} network {net} address", self.pihole_ip)
        s(f"{b} network {net} mac", stable_mac("pihole", net))
        # Pi-hole's own resolver must not depend on Pi-hole: on a fresh volume it builds its
        # blocklist DB (needs DNS) before FTL answers, and the router runs no resolver.
        for ns in p["upstream_dns"][:2]:
            s(f"{b} name-server", ns)
        s(f"{b} memory", p["memory_mb"])
        s(f"{b} restart", "on-failure")
        s(f"{b} environment TZ value", v["timezone"])
        s(f"{b} environment FTLCONF_webserver_api_password value", self.sec["pihole_web_password"])
        s(f"{b} environment FTLCONF_dns_upstreams value", ";".join(p["upstream_dns"]))
        s(f"{b} environment FTLCONF_dns_listeningMode value", "all")
        s(f"{b} volume etc source", "/config/containers/pihole/etc")
        s(f"{b} volume etc destination", "/etc/pihole")

        # Tailscale gets its own container network instead of host networking: VyOS
        # creates pod-<net> at commit time, so it can be a firewall zone member (tailscale0
        # can't: it doesn't exist until the container runs). Subnet-route traffic is
        # SNATed by tailscaled to the container address, so the router sees it arrive on
        # pod-<net> and the vpn zone policy applies.
        t = c["tailscale"]
        tnet = t["network"]
        b = "container name tailscale"
        routes = ",".join(str(self.addr.subnet(n)) for n in t["advertise_routes"])
        s(f"container network {tnet} prefix", self.addr.networks[tnet])
        s(f"container network {tnet} description", "Tailscale subnet router")
        s(f"container network {tnet} no-name-server")
        s(f"{b} image", t["image"])
        s(f"{b} network {tnet} address", str(self.addr.reservation(f"{tnet}.tailscale")))
        s(f"{b} network {tnet} mac", stable_mac("tailscale", tnet))
        for ns in c["pihole"]["upstream_dns"][:2]:     # reach the control plane even if Pi-hole is down
            s(f"{b} name-server", ns)
        s(f"{b} sysctl parameter net.ipv4.ip_forward value", 1)
        s(f"{b} capability", "net-admin")
        s(f"{b} capability", "net-raw")
        s(f"{b} device tun source", "/dev/net/tun")
        s(f"{b} device tun destination", "/dev/net/tun")
        s(f"{b} memory", t["memory_mb"])
        s(f"{b} restart", "on-failure")
        s(f"{b} environment TS_AUTHKEY value", self.sec["tailscale_authkey"])
        s(f"{b} environment TS_STATE_DIR value", "/var/lib/tailscale")
        s(f"{b} environment TS_USERSPACE value", "false")
        s(f"{b} environment TS_ROUTES value", routes)
        if t.get("exit_node"):
            s(f"{b} environment TS_EXTRA_ARGS value", "--advertise-exit-node")
        s(f"{b} volume state source", "/config/containers/tailscale")
        s(f"{b} volume state destination", "/var/lib/tailscale")

    def suricata(self) -> None:
        """Rendered only when enabled (PLAN.md §4.5): disabling removes both containers."""
        su = self.m["suricata"]
        if not su["enabled"]:
            return
        s = self.out.set
        prof = su["profiles"][su["profile"]]
        capture = self.iface(su["capture"])
        b = "container name suricata"
        s(f"{b} image", su["image"])
        s(f"{b} allow-host-networks")
        for cap in ("net-admin", "net-raw", "sys-nice"):
            s(f"{b} capability", cap)
        s(f"{b} cpu-quota", prof["cpu_quota"])
        s(f"{b} memory", prof["memory_mb"])
        s(f"{b} restart", "on-failure")
        args = [f"--af-packet={capture}", "--user=suricata"]
        if prof.get("bpf"):
            args.append(prof["bpf"])
        s(f"{b} arguments", " ".join(args))
        s(f"{b} volume log source", su["log_dir"])
        s(f"{b} volume log destination", "/var/log/suricata")
        s(f"{b} volume lib source", "/config/containers/suricata/lib")
        s(f"{b} volume lib destination", "/var/lib/suricata")

        b = "container name vector"
        s(f"{b} image", su["vector_image"])
        s(f"{b} allow-host-networks")
        s(f"{b} memory", 256)
        s(f"{b} restart", "on-failure")
        s(f"{b} volume log source", su["log_dir"])
        s(f"{b} volume log destination", "/var/log/suricata")
        s(f"{b} volume log mode", "ro")
        s(f"{b} volume config source", "/config/containers/vector")
        s(f"{b} volume config destination", "/etc/vector")

        s("system task-scheduler task suricata-update interval", "7d")
        s("system task-scheduler task suricata-update executable path", "/config/scripts/suricata-update.sh")
        self.out.files["/config/scripts/suricata-update.sh"] = (
            "#!/bin/sh\n"
            "# Weekly ET Open rule refresh (PLAN.md §4.5). A failed download keeps the old rules.\n"
            "podman exec suricata suricata-update --no-test && "
            "podman exec suricata suricatasc -c reload-rules\n"
        )
        self.out.files["/config/containers/vector/vector.yaml"] = self._vector(su)

    @staticmethod
    def _vector(su: dict) -> str:
        sinks = su.get("sinks") or {}
        out = [
            "# Ships Suricata EVE alerts to VictoriaLogs and stats to VictoriaMetrics (PLAN.md §4.5).",
            "sources:",
            "  eve:",
            "    type: file",
            "    include: [/var/log/suricata/eve.json]",
            "transforms:",
            "  parsed:",
            "    type: remap",
            "    inputs: [eve]",
            "    source: '. = parse_json!(.message)'",
            "  alerts:",
            "    type: filter",
            "    inputs: [parsed]",
            "    condition: '.event_type == \"alert\"'",
            "sinks:",
        ]
        if sinks.get("victorialogs"):
            out += [
                "  victorialogs:",
                "    type: elasticsearch",
                "    inputs: [alerts]",
                f"    endpoints: [{sinks['victorialogs']}/insert/elasticsearch/]",
                "    api_version: v8",
                "    compression: gzip",
                "    healthcheck: { enabled: false }",
                "    query: { _msg_field: alert.signature, _time_field: timestamp, _stream_fields: host }",
            ]
        else:
            out += ["  blackhole:", "    type: blackhole", "    inputs: [alerts]"]
        return "\n".join(out) + "\n"


def render(model: dict) -> Rendered:
    return VyosRenderer(model).render()
