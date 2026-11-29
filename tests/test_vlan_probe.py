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


def test_firewall_never_rejects():
    """RST-means-accept in tcp_verdict is only sound while the firewall drops silently."""
    from homelab.config import Sources, load_network
    from homelab.render_vyos import render
    cmds = render(load_network(Sources(examples=True))).commands
    assert not [c for c in cmds if c.startswith("set firewall") and "'reject'" in c]


def test_icmp_verdict_uses_exit_status(monkeypatch):
    import subprocess

    from homelab import vlan_probe

    class Lab:
        ns = {"guest": ("hp-guest", "hp50")}

    def fake(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="1 packets transmitted, 0 received, 100% packet loss\n")
    monkeypatch.setattr(vlan_probe.subprocess, "run", fake)
    assert vlan_probe.icmp_verdict(Lab(), "guest", "10.10.50.9", "10.10.20.5") == "drop"
