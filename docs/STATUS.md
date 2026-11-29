# Status

*Last updated: 2026-11-29. Living document: the latest state of the build and the
operator actions still needed. The plan itself is [PLAN.md](../PLAN.md).*

## Done, and how each piece is verified

| Area | What | Verified by | Commit |
|---|---|---|---|
| Router (VyOS) | `network/vlans.yaml` source of truth; renderer for the full config: VLANs, zone firewall, NAT, DNS redirect to Pi-hole, Kea DHCP + PXE, NTP, SSH, API, DDNS, WireGuard, Pi-hole + Tailscale containers, Suricata toggle, flowtable offload | Real VyOS VM (pinned 2026.11.26 rolling): both commits accepted, images pulled, containers running, idempotent re-apply clean | `678917d` |
| Stage A + Stage B router step | Bootstrap USB = stock pinned ISO + HOMELAB partition carrying the router render, age-encrypted. `stage-a.sh`: passphrase → base render committed live → install disk chosen by identity (USB excluded, you type YES) → VyOS's own installer driven unattended → reboot. `stage-b.sh`: second passphrase → images → full render with commit-confirm → health → saved (CP1) | UEFI VM from a real USB image (`make -C bootstrap/usb test`): NVMe chosen, stick excluded; boots from NVMe with the stick still in; installed config == base render; Pi-hole answers after Stage B; neither disk holds the age secret key or the decrypted render | `23e6db4` |
| Bugs that test found (fixed) | Debian's signed GRUB booted the live stick's menu from the NVMe (fix: `EFI/debian/grub.cfg`); installed VyOS also has `boot=live`; Stage B lacked container volume dirs; a failed `commit-confirm` left its reload timer armed; VyOS adds `offload gro` at boot | Same VM test | `23e6db4` |
| ixgbe on the installed router | D3 now covers the installed system: a rendered `/config/scripts` pre-config boot script (survives image upgrades) | Runs on boot in the VM; the reload itself needs the M720q | `23e6db4` |
| Tools image | `bootstrap/container`: sops, age, talosctl, kubectl, helm, kustomize, flux, each pinned by version **and** sha256; code runs from the pinned checkout | Built and run in CI; pins cross-checked by tests | `23e6db4` |
| Reconciler + handoff | `reconcilers/vyos-reconcile` CronJob (every 10 min, **dry-run** until you flip the apply-mode gate, refuses without a pinned router host key). `homelab handoff --check / --to-main / --to-commit` | kubeconform + unit tests; needs the cluster | `23e6db4` |
| Router apply path | `homelab apply vyos`: full-replace diff → prepare (volumes, files, image pre-pull) → `commit-confirm` → health (WAN, Pi-hole DNS, API) → confirm + save. Rollback reloads, no reboot | VM over SSH: no-op diff on an identical render, change confirmed + saved, unconfirmed commit rolled back by VyOS on its own | `acfba46` |
| Router fix found by that test | Containers had **no network at all**: the global invalid-state drop also applied to bridged ARP. Fixed (`accept-invalid arp`); containers now use upstream resolvers so Pi-hole can build its blocklist on a fresh volume. The earlier "containers running" check only proved the processes were up | Pi-hole answers DNS in the VM | `acfba46` |
| Switch apply planner | Port-set diff with FastIron-safe ordering (removals first, `dual-mode` before membership), uplink/mgmt guard, `reload after` session. Reload command syntax is a parameter until Phase 0 confirms it on 08.0.30 | 6 tests (no hardware) | `acfba46` |
| vlan-probe | `sudo uv run homelab vlan-probe --iface <nic>` on a laptop at the test-trunk port: DHCP lease check per VLAN, then 58 of the router invariants live (listeners stand in for absent hosts); the rest are skipped with the reason (need WAN/VPN vantage) | Plan tests; live part needs hardware | `acfba46`+ |
| Renovate | `renovate.json`: digest-pinned router images, Talos/Kubernetes (grouped with Cilium, never automerged), Flux/Helm, CI actions, pre-commit | JSON valid; takes effect once the Renovate app is enabled on the repo | `acfba46` |
| Firewall invariants | 87 hand-written probes, evaluated against the *rendered* commands by an independent parser | 12 mutation tests prove injected holes are caught | `678917d` |
| Switch | Full FastIron 08.0.30 config + Phase 0 serial baseline. Port map is a draft until the Phase 0 cabling record | Tests | `678917d`, `61d0ad8` |
| Phase 0 tooling | `docs/runbooks/phase0.md`, one-command Proxmox inventory (encrypted before it touches disk), `tools/with-master-key.sh` (one passphrase prompt) | Tests | `61d0ad8` |
| Private secrets | Every secret file exists in `homelab-private`, encrypted. Generated where possible, `TODO` where only the operator can supply; rendering refuses to run while any TODO remains | Hooks, CI | private `73363bb`, `0c7327a`, `2a4ee03` |
| Talos 1.14 | 3 node configs (kube-proxy off, Flannel removed, workloads on control planes, EPHEMERAL capped + local-path user volume). Real cluster secrets generated + encrypted | `talosctl validate --strict`, locally and in CI | `fcb2dd8` |
| Flux | Cilium, cert-manager, local-path, VolSync, VictoriaMetrics/Logs, Gateway, pod-to-mgmt deny policy. Domain stays private | kubeconform with CRD schemas + `helm template` of every HelmRelease at its pinned version | `af83e2c` |
| R720 power | Schedule / on / off, `max_on` safety, hard-off escalation | 9 tests | `098f36c` |
| Plan + docs | PLAN.md v2.4, README | | `9717b1d`, `a070ea3` |

## Departures from the plan (recorded in PLAN.md)

- **D30** Talos configs from `talosctl`, not talhelper (talhelper can't parse Talos 1.14 yet).
- **D31** Tailscale on its own container network, so the firewall can apply vpn rules to it.
- **D32** Router SSH/API also from trusted and vpn; the router's own traffic is allowed out.
- **D33** Random secrets generated by tooling; rotate any with `sops edit`.
- **D34** Stage A uses the stock ISO plus an encrypted, pre-built router render (no custom
  ISO, no container on the live system). Containers are added by Stage B, not at first boot.
- Guest invariant: "no RFC1918" except Pi-hole DNS and the router's DHCP/NTP.

## Operator actions still needed

`PRIV=~/source/homelab-private`, run from `~/source/homelab`. Prefix every `sops edit`
with `tools/with-master-key.sh`. Details: [docs/runbooks/phase0.md](runbooks/phase0.md).

1. **Workstation SSH key:** `ssh-keygen -t ed25519`. Add the public key under
   `admin_ssh_keys` in `$PRIV/network/overrides.yaml` (plain edit). The router has password
   login off, and the switch baseline needs the same key.
2. **Domain + Cloudflare token.** The token goes in two files, the domain in two:
   - `sops edit $PRIV/network/vyos/secrets.sops.yaml` → `cloudflare_api_token`
   - `sops edit $PRIV/kubernetes/secrets/cert-manager/cloudflare-api-token.sops.yaml` → `api-token`
   - `domain:` in `$PRIV/network/overrides.yaml`
   - `sops edit $PRIV/kubernetes/secrets/flux-system/cluster-settings.sops.yaml` → `DOMAIN`, `ACME_EMAIL`
3. **Tailscale auth key** (tag `router`) → `tailscale_authkey` in the router secrets file.
4. **Proxmox inventory:** `tools/inventory/proxmox-dump.sh root@<hp-ip>`, commit in `$PRIV`.
   Then the old WireGuard server private key → `wireguard_private_key` (router secrets), and
   in `overrides.yaml` set `wireguard.address` (old tunnel address) and the Slate AX peer key.
5. **Calix:** port forwards → `overrides.yaml` `port_forwards`; DHCP reservations →
   `$PRIV/inventory/hosts.yaml` (shape: `inventory/hosts.example.yaml`).
6. **Slate AX:** add `10.10.0.0/16` to AllowedIPs, check the WireGuard watchdog, switch the
   endpoint to `vpn.<domain>`.
7. **R720:** firmware updates, IPMI over LAN on, PERC to IT mode, AC power recovery off.
   IPMI user/password → `sops edit $PRIV/power/secrets.sops.yaml`.
8. **Switch (serial):** confirm 08.0.30, capture the current config (encrypted), paste
   `uv run homelab render switch-baseline --examples`, import your SSH key, check the
   `reload after`/`reload cancel` commands, reboot once. Record the real port map in
   `network/switch/icx6610.yaml`, or tell Claude which device is in which port.
9. **Mini PCs:** BIOS settings. Each MAC goes in two places:
   `sops edit $PRIV/talos/talenv.sops.yaml` and `$PRIV/inventory/hosts.yaml`.
10. **M720q live-USB test:** confirm a public WAN lease; note the interface names. If they
    aren't eth1 = WAN, eth2 = LAN, eth0 = onboard, edit `network/vyos/values.yaml`.
    Also note whether `dmesg | grep -i sfp` says "unsupported SFP+": if so, Stage A needs
    `ixgbe.allow_unsupported_sfp=1` added at the stick's GRUB menu (`e`), and tell Claude.
    While booted: `lsblk -d -o PATH,MODEL,SERIAL,TRAN`, and put the NVMe's serial in
    `$PRIV/inventory/hosts.yaml` as `router: { install_disk: { serial: "…" } }`. Stage A refuses
    to guess if it sees more than one internal disk.
11. **Then:** `tools/with-master-key.sh uv run homelab check all` renders the real config and
    lists any TODO left.
12. **Deploy key** for `homelab-private` (read-only; Flux and the reconcilers clone with it).
    Already generated; the private half is encrypted next to your age keys:
    `gh repo deploy-key add bootstrap/usb/secrets/deploy-keys/homelab-private.pub --repo psteger/homelab-private --title "homelab Flux + reconcilers (read-only)"`

**Later, when you get there (not blocking now):**

13. **Write the USB** after 1–12: `make -C bootstrap/usb usb DEV=/dev/sdX` (asks for the master
    passphrase to render, refuses non-USB disks, asks for YES). Boot the M720q from it (F12),
    log in `vyos`/`vyos`, then the two commands in `README.txt` on the stick. **Before you
    start, get the router's console password:** after Stage A reboots, `vyos`/`vyos` no longer
    works. `tools/with-master-key.sh sops decrypt $PRIV/network/vyos/secrets.sops.yaml` →
    `console_password` (keep it at hand for the Stage B login).
14. **After Stage B:** pin the router's SSH host key for the reconciler:
    `ssh-keyscan -t ed25519 10.10.30.1 > $PRIV/network/router-known-hosts`, compare with
    `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the router console, commit.
15. **Tools image for the CronJobs:** `gh variable set PUBLISH_TOOLS_IMAGE --body true --repo psteger/homelab`,
    run the `tools-image` workflow, make the `homelab-tools` package public (or add a pull
    secret), and put the digest from the run summary in `cluster-settings` as `TOOLS_IMAGE`.
    Flip `VYOS_RECONCILE_MODE=apply` there once the dry-run diffs stay clean.
16. **Optional:** install the Renovate GitHub app on `psteger/homelab` for version-bump PRs.

## Good to know (no action)

- Router console and Pi-hole passwords: `tools/with-master-key.sh sops decrypt $PRIV/network/vyos/secrets.sops.yaml`.
- Real renders go to tmpfs only (plaintext secrets); example renders go to `rendered/`.
- Watch on hardware (PLAN.md open items): the GRUB fix and the ixgbe reload on the M720q's
  first NVMe boot, and whether Tailscale recovers if it starts before WAN is up (in the VM a
  failed start leaves its unit stopped).
- The VM tests: `uv run --group dev tools/vyos-vm-test.py [--test-apply]` (config + apply
  path, ~10 min) and `make -C bootstrap/usb test` (Stage A/B, ~20 min). Both need KVM.
- CLIs live in `~/.cache/homelab-bin` (the tools find them; `tools/fetch-clis.sh` on another
  machine). The VyOS ISO is cached in `~/.cache/homelab-vyos`.

## Next autonomous work

- Stage B part 2 in the tools container: switch push (reload-after), verification,
  Talos apply/bootstrap, Cilium, Flux with pinned commits, handoff.
- Switch and power reconciler CronJobs (same pattern as the VyOS one).
- Proxmox/PBS Ansible + OpenTofu; Phase 8 app manifests.
