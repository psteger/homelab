"""Address helpers over network/vlans.yaml."""

from __future__ import annotations

import ipaddress
from ipaddress import IPv4Address, IPv4Network

from .config import ConfigError


class Addressing:
    def __init__(self, vlans_doc: dict):
        self.doc = vlans_doc
        self.vlans: dict = vlans_doc["vlans"]
        self.networks: dict = vlans_doc.get("networks", {})
        self.reservations: dict = vlans_doc.get("reservations", {})

    def subnet(self, name: str) -> IPv4Network:
        if name in self.vlans:
            return ipaddress.ip_network(self.vlans[name]["subnet"])
        if name in self.networks:
            return ipaddress.ip_network(self.networks[name])
        raise ConfigError(f"unknown VLAN or network: {name}")

    def host(self, net: str, host_part: int) -> IPv4Address:
        s = self.subnet(net)
        ip = s.network_address + int(host_part)
        if ip not in s or ip in (s.network_address, s.broadcast_address):
            raise ConfigError(f"host .{host_part} is outside {net} ({s})")
        return ip

    def gateway(self, vlan: str) -> IPv4Address:
        return self.host(vlan, 1)

    def iface_cidr(self, vlan: str) -> str:
        return f"{self.gateway(vlan)}/{self.subnet(vlan).prefixlen}"

    def reservation(self, ref: str) -> IPv4Address:
        """'servers.talos-1' → 10.10.30.11"""
        try:
            net, name = ref.split(".", 1)
            return self.host(net, self.reservations[net][name])
        except (ValueError, KeyError) as e:
            raise ConfigError(f"unknown reservation: {ref}") from e

    def resolve(self, ref: str) -> str:
        """A CIDR/IP passes through; 'vlan.name' resolves to an IP."""
        try:
            return str(ipaddress.ip_network(ref, strict=False))
        except ValueError:
            return str(self.reservation(ref))

    def check_reservations(self) -> None:
        """Every reservation sits inside its subnet and outside the DHCP range."""
        for net, names in self.reservations.items():
            rng = self.vlans.get(net, {}).get("dhcp")
            seen: dict[int, str] = {}
            for name, part in names.items():
                self.host(net, part)
                if part in seen and seen[part] != name:
                    raise ConfigError(f"{net}: .{part} reserved twice ({seen[part]}, {name})")
                seen[part] = name
                if rng and rng["start"] <= part <= rng["stop"]:
                    raise ConfigError(f"{net}.{name} (.{part}) is inside the DHCP range")
