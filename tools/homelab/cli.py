"""homelab: render and check the network config.

  uv run homelab render vyos   [--examples | --private PATH] [--out DIR]
  uv run homelab render switch [--examples | --private PATH] [--out FILE]
  uv run homelab render switch-baseline --examples   # Phase 0 serial-console paste
  uv run homelab check firewall [--examples | --private PATH]
  uv run homelab check parity  [--private PATH]
  uv run homelab check k8s                     # kustomize build + kubeconform + helm template
  uv run homelab check all --examples          # what CI runs
  uv run homelab secrets init [--private PATH] # create encrypted secret files (generated + TODOs)
  uv run homelab apply vyos [--dry-run]        # live router: diff → commit-confirm → health → confirm + save
  uv run homelab power reconcile [--dry-run]   # R720 power from power/r720xd.yaml (needs master/cluster key)

Without --examples, the private repo is --private, $HOMELAB_PRIVATE, or ../homelab-private,
and secrets are decrypted with sops (needs your master or cluster key).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import fwcheck, k8s_check, parity, render_switch, render_vyos, secrets_init
from .config import PUBLIC_ROOT, ConfigError, Sources, load_network, load_yaml


def _sources(a) -> Sources:
    return Sources.from_args(getattr(a, "private", None), getattr(a, "examples", False))


def _write_vyos(r: render_vyos.Rendered, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "commands.vyos").write_text("\n".join(r.commands) + "\n")
    for path, content in r.files.items():
        f = out / "files" / path.lstrip("/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)


def _default_out(a, rel: str) -> Path:
    """Example renders go to ./rendered (CI artifact). Real renders contain secrets in
    plaintext, so they go to tmpfs ($XDG_RUNTIME_DIR), never to persistent disk."""
    if getattr(a, "examples", False):
        return PUBLIC_ROOT / "rendered" / rel
    base = os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"
    return Path(base) / "homelab-rendered" / rel


def cmd_render(a) -> int:
    model = load_network(_sources(a))
    if a.target == "switch-baseline":
        print(render_switch.baseline(model), end="")
        return 0
    if a.target == "vyos":
        r = render_vyos.render(model)
        out = Path(a.out) if a.out else _default_out(a, "vyos")
        _write_vyos(r, out)
        print(f"wrote {out}/commands.vyos ({len(r.commands)} commands) and {len(r.files)} file(s)")
        if not a.examples:
            print("  (contains secrets in plaintext: tmpfs only; it disappears at logout/reboot)")
    else:
        text = render_switch.render(model)
        out = Path(a.out) if a.out else _default_out(a, "switch/icx6610.cfg")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(f"wrote {out} ({len(text.splitlines())} lines)")
    return 0


def check_firewall(model: dict) -> int:
    cmds = render_vyos.render(model).commands
    inv = load_yaml(PUBLIC_ROOT / "tests/firewall-invariants.yaml")
    failures = fwcheck.check(cmds, inv)
    n = sum(1 for p in inv["probes"] if p.get("layer", "router") == "router")
    if failures:
        print(f"firewall invariants: {len(failures)} of {n} FAILED")
        for f in failures:
            print(f"  FAIL {f}")
        return 1
    print(f"firewall invariants: all {n} router probes pass")
    return 0


def cmd_check(a) -> int:
    if a.what == "k8s":
        errors = k8s_check.check()
        for e in errors:
            print(f"  FAIL {e}")
        print("k8s: OK" if not errors else f"k8s: {len(errors)} problem(s)")
        return 1 if errors else 0
    if a.what == "parity":
        src = Sources.from_args(a.private, False)
        errors, notes = parity.check(src.private)
        for n in notes:
            print(f"  note {n}")
        for e in errors:
            print(f"  FAIL {e}")
        print("parity: OK" if not errors else f"parity: {len(errors)} problem(s)")
        return 1 if errors else 0
    model = load_network(_sources(a))
    if a.what == "firewall":
        return check_firewall(model)
    # all
    rc = check_firewall(model)
    render_switch.render(model)
    print("switch render: OK")
    return rc


def cmd_power(a) -> int:
    from . import power
    from .net import Addressing
    src = Sources.from_args(a.private, False)
    cfg = load_yaml(PUBLIC_ROOT / "power/r720xd.yaml")
    bmc = str(Addressing(load_yaml(PUBLIC_ROOT / "network/vlans.yaml")).reservation(cfg["bmc"]))
    creds = src.secrets("power/secrets")
    secrets_init.todos(creds, "power secrets")
    d = power.reconcile(cfg, bmc, creds, Path(a.state), a.dry_run)
    print(f"{'DRY RUN ' if a.dry_run else ''}action={d.action} reason={d.reason}")
    return 0


def cmd_vlan_probe(a) -> int:
    from . import vlan_probe
    from .net import Addressing
    addr = Addressing(load_yaml(PUBLIC_ROOT / "network/vlans.yaml"))
    probes = load_yaml(PUBLIC_ROOT / "tests/firewall-invariants.yaml")["probes"]
    if a.plan:
        for pl in vlan_probe.plan(probes, addr):
            how = pl.skip and f"skip: {pl.skip}" or f"{pl.src_vlan} -> {'listener in ' + pl.dst_vlan if pl.dst_vlan else 'real target'}"
            print(f"  {pl.probe['name']:40} {how}")
        return 0
    if os.geteuid() != 0:
        raise ConfigError("vlan-probe needs root (namespaces, VLAN interfaces): sudo uv run homelab vlan-probe ...")
    failures = vlan_probe.run_live(a.iface, addr, probes)
    print("vlan-probe: OK" if not failures else f"vlan-probe: {len(failures)} FAILED")
    return 1 if failures else 0


def cmd_apply(a) -> int:
    import tempfile

    from .net import Addressing
    from .vyos_apply import Target, VyosApplier
    model = load_network(_sources(a))
    if a.examples:
        raise ConfigError("apply needs the real config: use --private (under tools/with-master-key.sh)")
    addr = Addressing(model["vlans"])
    host = a.host or str(addr.gateway("servers"))
    r = render_vyos.render(model)
    kdir = Path(tempfile.mkdtemp(dir=os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"))
    key = kdir / "id"
    try:
        key.write_text(model["secrets"]["automation_ssh"]["private_key"])
        key.chmod(0o600)
        t = Target(host=host, port=a.port, key_file=key,
                   api_url=a.api_url or f"https://{host}", api_key=model["secrets"]["vyos"]["api_key"])
        if a.known_hosts:
            t.known_hosts, t.strict_host_key = Path(a.known_hosts), True
        dry = a.dry_run or a.mode == "dry-run"
        res = VyosApplier(t, confirm_minutes=a.confirm_minutes).apply(
            r.commands, r.files, str(addr.reservation("containers.pihole")), dry_run=dry)
        if res.diff:
            print(res.diff)
        print("steps: " + " → ".join(res.steps))
        return 0
    finally:
        subprocess.run(["shred", "-u", str(key)], check=False)
        kdir.rmdir()


def cmd_usb(a) -> int:
    from . import usb
    cache = usb.CACHE / "homelab-usb"
    if a.action == "build":
        out = Path(a.out) if a.out else cache / "data"
        if out.exists() and a.out is None:
            shutil.rmtree(out)
        key_dir = Path(a.key_dir) if a.key_dir else PUBLIC_ROOT / "bootstrap/usb/secrets/age"
        usb.build(out, _sources(a), key_dir, allow_dirty=a.allow_dirty)
    else:
        data = Path(a.data) if a.data else cache / "data"
        out = Path(a.out) if a.out else cache / "usb.img"
        lk = usb.lock("vyos.lock")
        iso = usb.fetch(lk, usb.CACHE / "homelab-vyos")
        usb.image(data, iso, out)
        print(f"usb image: {out}  (write it: make -C bootstrap/usb usb DEV=/dev/sdX)")
    return 0


def cmd_handoff(a) -> int:
    from . import handoff
    if a.to_main:
        handoff.to_main()
    elif a.to_commit:
        handoff.to_commit(a.to_commit, a.repo)
    else:
        ok, problems = handoff.state()
        print("ready for handoff" if ok else "not ready:\n  " + "\n  ".join(problems))
        return 0 if ok else 1
    return 0


def cmd_secrets(a) -> int:
    src = Sources.from_args(a.private, False)
    for line in secrets_init.init(src.private):
        print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="homelab", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def src_args(sp):
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--examples", action="store_true", help="use *.example.yaml placeholders (no private repo)")
        g.add_argument("--private", help="path to a homelab-private checkout")

    r = sub.add_parser("render")
    r.add_argument("target", choices=["vyos", "switch", "switch-baseline"])
    r.add_argument("--out")
    src_args(r)
    r.set_defaults(func=cmd_render)

    si = sub.add_parser("secrets", help="create private secret files (generated values + TODOs), encrypted")
    si.add_argument("action", choices=["init"])
    si.add_argument("--private")
    si.set_defaults(func=cmd_secrets)

    apl = sub.add_parser("apply", help="apply the rendered config to the live router (commit-confirm, health, confirm, save)")
    apl.add_argument("target", choices=["vyos"])
    apl.add_argument("--host", help="router address (default: servers gateway)")
    apl.add_argument("--port", type=int, default=22)
    apl.add_argument("--api-url")
    apl.add_argument("--confirm-minutes", type=int, default=5)
    apl.add_argument("--dry-run", action="store_true", help="show the diff only (same as --mode dry-run)")
    apl.add_argument("--mode", choices=["dry-run", "apply"], default="apply",
                     help="the apply-mode gate (D15): cluster jobs start in dry-run")
    apl.add_argument("--known-hosts", help="pinned router host key file; required in cluster jobs (strict checking)")
    src_args(apl)
    apl.set_defaults(func=cmd_apply)

    ub = sub.add_parser("usb", help="build the bootstrap USB data dir and image (PLAN.md §7.4)")
    ub.add_argument("action", choices=["build", "image"])
    ub.add_argument("--out", help="build: data dir; image: usb.img path (default ~/.cache/homelab-usb/)")
    ub.add_argument("--data", help="image: data dir to put on the HOMELAB partition")
    ub.add_argument("--key-dir", help="age key dir (default bootstrap/usb/secrets/age)")
    ub.add_argument("--allow-dirty", action="store_true", help="render from an uncommitted tree (tests only)")
    src_args(ub)
    ub.set_defaults(func=cmd_usb)

    ho = sub.add_parser("handoff", help="move Flux from the pinned bootstrap commits to main (PLAN.md §7.2)")
    g = ho.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="report readiness only (default)")
    g.add_argument("--to-main", action="store_true")
    g.add_argument("--to-commit", metavar="SHA", help="pin a repo back to a commit")
    ho.add_argument("--repo", default="homelab", choices=["homelab", "homelab-private"])
    ho.set_defaults(func=cmd_handoff)

    vp = sub.add_parser("vlan-probe", help="live DHCP + firewall invariants from a laptop on the test trunk")
    vp.add_argument("--iface", required=True, help="laptop NIC cabled to the switch test-trunk port")
    vp.add_argument("--plan", action="store_true", help="print the probe plan only")
    vp.set_defaults(func=cmd_vlan_probe)

    pw = sub.add_parser("power", help="R720 power reconciler (PLAN.md §8.4)")
    pw.add_argument("action", choices=["reconcile"])
    pw.add_argument("--private")
    pw.add_argument("--dry-run", action="store_true")
    pw.add_argument("--state", default=str(Path.home() / ".local/state/homelab/power-r720xd.json"))
    pw.set_defaults(func=cmd_power)

    c = sub.add_parser("check")
    c.add_argument("what", choices=["firewall", "parity", "k8s", "all"])
    src_args(c)
    c.set_defaults(func=cmd_check)

    a = p.parse_args(argv)
    try:
        return a.func(a)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
