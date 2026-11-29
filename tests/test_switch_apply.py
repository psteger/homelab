"""Switch change planning (PLAN.md §8.2)."""

from homelab.config import Sources, load_network
from homelab.render_switch import render
from homelab.switch_apply import parse, parse_ports, plan_changes

RUNNING = """\
Current configuration:
!
ver 08.0.30uT7f3
!
hostname icx6610
default-vlan-id 999
!
vlan 999 name blackhole by port
!
vlan 10 name mgmt by port
 tagged ethe 1/3/1
 router-interface ve 10
!
vlan 20 name trusted by port
 tagged ethe 1/3/1
 untagged ethe 1/1/10 to 1/1/12 ethe 1/1/20
!
interface ethernet 1/1/4
 port-name hp
!
no telnet server
end
"""


def test_parse_ports_ranges():
    assert parse_ports("ethe 1/1/10 to 1/1/12 ethe 1/3/1") == {"1/1/10", "1/1/11", "1/1/12", "1/3/1"}


def test_parse_blocks():
    top, blocks = parse(RUNNING)
    assert "hostname icx6610" in top and "no telnet server" in top
    assert not any(l.startswith("ver ") for l in top)
    assert blocks["vlan 20"].members["untagged"] == {"1/1/10", "1/1/11", "1/1/12", "1/1/20"}


def test_port_move_orders_removal_before_addition():
    desired = RUNNING.replace(" untagged ethe 1/1/10 to 1/1/12 ethe 1/1/20", " untagged ethe 1/1/10 to 1/1/12") \
        .replace("interface ethernet 1/1/4", "vlan 30 name servers by port\n untagged ethe 1/1/20\n!\ninterface ethernet 1/1/4")
    p = plan_changes(RUNNING, desired, ["1/3/1"], 10)
    rm = p.commands.index(" no untagged ethe 1/1/20")
    add = p.commands.index(" untagged ethe 1/1/20")
    assert rm < add and not p.touches_uplink


def test_uplink_change_flagged():
    desired = RUNNING.replace("vlan 20 name trusted by port\n tagged ethe 1/3/1\n", "vlan 20 name trusted by port\n")
    assert plan_changes(RUNNING, desired, ["1/3/1"], 10).touches_uplink


def test_identical_render_is_empty_plan():
    m = load_network(Sources(examples=True))
    cfg = render(m)
    assert plan_changes(cfg, cfg, ["1/3/1"], 10).commands == []


def test_dual_mode_removed_before_vlan_membership():
    m = load_network(Sources(examples=True))
    before = render(m)
    m["switch"]["ports"]["1/1/4"] = {"role": "access", "vlan": "servers", "desc": "hp-proxmox"}
    after = render(m)
    p = plan_changes(before, after, ["1/3/1"], 10)
    assert p.commands.index(" no dual-mode 30") < p.commands.index(" no tagged ethe 1/1/4")
