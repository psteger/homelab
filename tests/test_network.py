"""Tests for the network renderers and the independent firewall checker.

The mutation tests are the important ones: they break the firewall policy on purpose and
require the hand-written invariants to catch it, proving the checker isn't vacuous.
"""

from __future__ import annotations

import copy

import pytest

from homelab import fwcheck, parity, render_switch, render_vyos
from homelab.config import PUBLIC_ROOT, ConfigError, Sources, deep_merge, load_network, load_yaml

INV = load_yaml(PUBLIC_ROOT / "tests/firewall-invariants.yaml")


@pytest.fixture()
def model():
    return load_network(Sources(examples=True))


def failures(model) -> list[str]:
    return fwcheck.check(render_vyos.render(model).commands, INV)


def failed_names(model) -> set[str]:
    return {f.split(":")[0] for f in failures(model)}


# --- baseline -------------------------------------------------------------------------

def test_examples_pass_all_invariants(model):
    assert failures(model) == []


def test_invariants_cover_every_zone_pair_that_matters():
    names = " ".join(p["name"] for p in INV["probes"])
    for word in ("guest", "cameras", "iot", "trusted", "talos", "idrac", "wan", "wg peer", "pihole", "breakglass"):
        assert word in names


# --- mutations: each must be caught ---------------------------------------------------

def test_mutation_guest_to_trusted_allowed(model):
    model["firewall"]["forward"]["guest"]["trusted"] = "accept"
    assert "guest->trusted ssh" in failed_names(model)


def test_mutation_guest_rfc1918_drop_removed(model):
    model["firewall"]["forward"]["guest"]["wan"] = "accept"
    assert {"guest->192.168/16 via wan", "guest->172.16/12 via wan"} <= failed_names(model)


def test_mutation_cameras_get_internet(model):
    model["firewall"]["forward"]["cameras"]["wan"] = "accept"
    assert "cameras->internet https" in failed_names(model)


def test_mutation_talos_group_widened(model):
    model["firewall"]["address_groups"]["talos-nodes"].append("servers.hp")
    assert "hp->switch ssh (not talos)" in failed_names(model)


def test_mutation_idrac_gets_internet(model):
    model["firewall"]["address_groups"]["mgmt-fw-updaters"].append("mgmt.r720-idrac")
    assert "idrac->internet" in failed_names(model)


def test_mutation_wan_ssh_open(model):
    model["firewall"]["local"]["wan"].append({"proto": "tcp", "port": 22})
    assert "wan->router ssh" in failed_names(model)


def test_mutation_wan_forward_without_dnat(model):
    model["firewall"]["forward"]["wan"]["servers"] = "accept"
    assert "wan->servers without forward" in failed_names(model)


def test_mutation_vpn_reaches_iot(model):
    model["firewall"]["forward"]["vpn"]["iot"] = "accept"
    assert "wg peer->iot" in failed_names(model)


def test_mutation_dns_redirect_removed(model):
    cmds = [c for c in render_vyos.render(model).commands if not c.startswith("set nat destination")]
    names = {f.split(":")[0] for f in fwcheck.check(cmds, INV)}
    assert "cameras dns redirected" in names


def test_mutation_pihole_dns_blocked_for_guest(model):
    model["firewall"]["forward"]["guest"]["containers"] = []
    assert "guest->pihole dns" in failed_names(model)


# --- renderer behaviour ---------------------------------------------------------------

def test_port_forward_into_servers_allowed_and_checked(model):
    model["values"]["port_forwards"] = [{"name": "ha", "proto": "tcp", "port": 8443, "to": "servers.home-assistant", "to_port": 8123}]
    pol = fwcheck.Policy(render_vyos.render(model).commands)
    assert pol.evaluate("203.0.113.9", "router-wan", "tcp", 8443)[0] == "accept"
    assert pol.evaluate("203.0.113.9", "router-wan", "tcp", 8444)[0] == "drop"


def test_port_forward_outside_servers_rejected(model):
    model["values"]["port_forwards"] = [{"name": "bad", "proto": "tcp", "port": 22, "to": "10.10.20.5"}]
    with pytest.raises(ConfigError, match="not in the servers VLAN"):
        render_vyos.render(model)


def test_suricata_toggle(model):
    off = render_vyos.render(model).commands
    assert not any("container name suricata" in c or "container name vector" in c for c in off)
    model["suricata"]["enabled"] = True
    r = render_vyos.render(model)
    on = r.commands
    assert any("container name suricata cpu-quota '1'" in c for c in on)
    assert any("--af-packet=eth2" in c for c in on)
    assert "/config/scripts/suricata-update.sh" in r.files
    model["suricata"]["profile"] = "full"
    assert any("container name suricata cpu-quota '4'" in c for c in render_vyos.render(model).commands)


def test_dhcp_reservations_from_inventory(model):
    cmds = render_vyos.render(model).commands
    assert "set service dhcp-server shared-network-name SERVERS subnet 10.10.30.0/24 static-mapping talos-1 ip-address '10.10.30.11'" in cmds
    assert any("static-mapping r720-idrac ip-address '10.10.10.21'" in c for c in cmds)


def test_reservation_inside_dhcp_range_rejected(model):
    model["vlans"]["reservations"]["servers"]["talos-1"] = 150
    with pytest.raises(ConfigError, match="inside the DHCP range"):
        render_vyos.render(model)


def test_no_quotes_in_values(model):
    model["secrets"]["vyos"]["api_key"] = "bad'key"
    with pytest.raises(ConfigError):
        render_vyos.render(model)


# --- switch ---------------------------------------------------------------------------

def test_switch_trunk_hypervisor_unused(model):
    cfg = render_switch.render(model)
    assert "default-vlan-id 999" in cfg
    for vid in (10, 20, 30, 40, 50, 60):
        block = cfg.split(f"vlan {vid} name ")[1].split("!")[0]
        assert "1/3/1" in block, f"router trunk missing from VLAN {vid}"
    assert "interface ethernet 1/1/4\n port-name hp-proxmox\n dual-mode 30" in cfg
    assert "interface ethernet 1/1/30\n port-name unused\n disable" in cfg
    assert "interface ve 10\n ip address 10.10.10.2 255.255.255.0" in cfg
    assert "access-list 10 permit host 10.10.30.11" in cfg


def test_switch_ap_role_flip(model):
    model["switch"]["ports"]["1/1/10"]["role"] = "ap-openwrt"
    cfg = render_switch.render(model)
    assert "interface ethernet 1/1/10\n port-name orbi-1\n dual-mode 10" in cfg


def test_switch_uplink_must_carry_mgmt(model):
    model["switch"]["ports"]["1/3/1"] = {"role": "access", "vlan": "servers", "uplink": True}
    with pytest.raises(ConfigError, match="mgmt VLAN"):
        render_switch.render(model)


def test_compress():
    assert render_switch.compress(["1/1/12", "1/1/10", "1/1/11", "1/3/1"]) == "ethe 1/1/10 to 1/1/12 ethe 1/3/1"


# --- config / parity ------------------------------------------------------------------

def test_deep_merge():
    assert deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"c": 3}, "d": 4}) == {"a": {"b": 1, "c": 3}, "d": 4}


def test_parity(tmp_path):
    priv = tmp_path
    (priv / "network/vyos").mkdir(parents=True)
    (priv / "network/vyos/secrets.sops.yaml").write_text("x")
    ex = load_yaml(PUBLIC_ROOT / "network/vyos/secrets.example.yaml")
    real = copy.deepcopy(ex)
    del real["api_key"]
    real["extra"] = 1
    errors, notes = parity.check(priv, decrypt=lambda p: real)
    assert any("missing key api_key" in e for e in errors)
    assert any("missing key extra" in e for e in errors)
    assert any("network/switch/secrets.sops.yaml" in n for n in notes)
    errors, _ = parity.check(priv, decrypt=lambda p: ex)
    assert errors == []


def test_mutation_router_output_blocked(model):
    del model["firewall"]["local_out"]["wan"]
    assert "router->internet dns" in failed_names(model)


def test_mutation_tailnet_reaches_iot(model):
    model["firewall"]["forward"]["vpn"]["iot"] = "accept"
    assert {"tailnet->iot", "wg peer->iot"} <= failed_names(model)


def test_container_macs_are_stable(model):
    a = [c for c in render_vyos.render(model).commands if " mac " in c and "container" in c]
    b = [c for c in render_vyos.render(model).commands if " mac " in c and "container" in c]
    assert a == b and len(a) == 2


def test_todo_secrets_block_render(model):
    model["secrets"]["vyos"]["tailscale_authkey"] = "TODO: get it from the admin console"
    with pytest.raises(ConfigError, match="tailscale_authkey"):
        render_vyos.render(model)


def test_flux_substitution():
    from homelab.k8s_check import substitute
    out, missing = substitute("host: a.${DOMAIN} mail: ${ACME_EMAIL} x: ${NOPE}", {"DOMAIN": "example.com", "ACME_EMAIL": "a@b"})
    assert out == "host: a.example.com mail: a@b x: ${NOPE}" and missing == ["NOPE"]
