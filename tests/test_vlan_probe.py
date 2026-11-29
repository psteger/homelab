"""vlan-probe planning (the live part needs hardware)."""

from homelab.config import PUBLIC_ROOT, load_yaml
from homelab.net import Addressing
from homelab.vlan_probe import plan

ADDR = Addressing(load_yaml(PUBLIC_ROOT / "network/vlans.yaml"))
PROBES = load_yaml(PUBLIC_ROOT / "tests/firewall-invariants.yaml")["probes"]
P = {pl.probe["name"]: pl for pl in plan(PROBES, ADDR)}


def test_client_destination_gets_listener():
    pl = P["guest->trusted ssh"]
    assert (pl.src_vlan, pl.dst_vlan, pl.skip) == ("guest", "trusted", None)


def test_infra_destinations_are_real():
    assert P["guest->router ssh"].dst_vlan is None and P["guest->router ssh"].skip is None
    assert P["talos-1->switch ssh"].dst_vlan is None


def test_outside_vantage_points_skipped():
    for name in ("wan->router ssh", "wg peer->trusted", "tailnet->iot", "router->internet dns",
                 "pihole->trusted", "breakglass->router ssh"):
        assert P[name].skip, name
    assert "ordinary pod->switch ssh" not in P          # cluster layer: not a router probe


def test_most_router_probes_runnable_live():
    runnable = [pl for pl in P.values() if not pl.skip]
    assert len(runnable) >= 55
