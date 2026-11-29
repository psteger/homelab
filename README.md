# homelab

A home network and small cluster, built entirely from git: a VyOS router, a Brocade
ICX 6610 switch, a three-node Talos Kubernetes cluster managed by Flux, Proxmox for VMs,
and a weekly backup server whose power is switched from a YAML file.

One USB stick plus a passphrase rebuilds the lot. The design, decisions and phases are in
**[PLAN.md](PLAN.md)**.

## What's here

| Path | What |
|---|---|
| `network/` | `vlans.yaml` (source of truth), VyOS router values + zone firewall, ICX port map, Suricata toggle |
| `tests/firewall-invariants.yaml` | Hand-written probes checked against the *rendered* router config by an independent parser |
| `talos/` | Talos 1.14 machine-config patches (generated with `talosctl`) |
| `kubernetes/` | Flux tree: Cilium, cert-manager, local-path, VolSync, VictoriaMetrics/Logs, Gateway |
| `power/` | R720 power schedule, applied over IPMI |
| `tools/` | `uv run homelab …` renderers and checks, VyOS VM test, key and secret tooling |
| `docs/runbooks/` | Step-by-step procedures |

## No secrets here, not even encrypted ones

Real values (secrets, MAC addresses, the domain) live in a private companion repo, SOPS/age
encrypted. This repo has `*.example.yaml` placeholders with the same keys, so CI renders
and tests everything without a single real secret. Pre-commit, CI and push protection all
reject SOPS or age files here.

## Try it

```sh
uv run homelab check all --examples        # render router + switch, check firewall invariants
uv run homelab render vyos --examples      # → rendered/vyos/commands.vyos
uv run --group dev pytest -q               # unit + mutation tests
uv run --group dev python tools/vyos-vm-test.py   # commit the render in a real VyOS VM (needs KVM)
```
