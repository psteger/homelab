# Homelab Deployment Plan

> **Status:** v2.5: design consensus after two rounds of external review, plus later additions (see §13) · **Last updated:** 2026-11-29
> **Scope:** Rebuild of the home network and servers so that a single USB stick plus two git repos can bring everything back from a defined starting state (§7.5).
> This file is meant to live in the **public** `homelab` repo. Identifying details (MAC addresses, public IP, device inventories, usernames) belong in the **private** `homelab-private` repo and are never written here.

---

## 1. Goals

1. **The USB stick is the root of trust.** Plug it into the router, boot, and enter one passphrase (once per stage, two stages). It installs VyOS, configures the switch, builds the Kubernetes cluster and hands off to GitOps.
2. **Git is the source of truth** for router, switch, Wi-Fi, cluster, Proxmox guests and even server power state.
3. **No plaintext secrets in GitHub, and no secrets at all in the public repo.** Secrets are SOPS-encrypted with age keys and live only in the private repo (D29). The public repo carries placeholder examples.
   - The **master key**, which decrypts everything, lives only on the USB stick (passphrase-protected) and in an offline backup.
   - The cluster holds a narrower **cluster key** that decrypts only what the cluster runs.
   - A cluster compromise therefore exposes network credentials and the nightly VolSync repository credentials. It does **not** expose backup encryption keys, the R720 backup copy or recovery credentials (§5).
4. **Low idle power.** Always on: router, switch, 3 mini PCs, HP. The R720XD wakes weekly for backups and otherwise stays off.
5. **Blog-able.** Most of the work lives in a public repo.

---

## 2. Hardware and roles

| Device | Specs | Role | Always on? |
|---|---|---|---|
| Lenovo ThinkCentre M720q | i3-8100T (→ i7-9700T later, Phase 11), 16 GB, 128 GB NVMe, Supermicro AOC-STGN-i2S (Intel 82599, 2× SFP+) | **VyOS router**: firewall, inter-VLAN routing, DHCP, DDNS, WireGuard, Pi-hole + Tailscale containers, PXE for Talos, optional Suricata detect-only (toggle, D28) | Yes |
| Brocade ICX 6610-48P-E | 48× 1G PoE+, 8× 1/10G SFP+ (front) | **Core switch**, Layer 2 only (all routing on VyOS) | Yes |
| 2× iProda MPC12P0ES | N97, 16 GB DDR4, 512 GB NVMe | **Talos** control-plane nodes that also run workloads | Yes |
| 1× GMKtec G5 | N97, 12 GB DDR5, 256 GB | **Talos** control-plane node that also runs workloads | Yes |
| HP EliteDesk 800 G4 TWR | i5-8500, 64 GB, 4 TB NVMe, 2× 16 TB HDD | **Proxmox VE + Proxmox Backup Server co-installed on the host**: Immich, Home Assistant, restic rest-server LXC, NFS media | Yes |
| Dell R720XD LFF | iDRAC 7, PERC H710 (→ IT mode), mixed 2/3 TB HDDs | **Proxmox Backup Server** (bare metal) + restic: the independent weekly backup copy. Power from git | **No**, weekly window |
| Netgear Orbi ×3 (v1): 1× RBR50, 2× RBS50 (one RBS50 cross-flashed to run RBR firmware) | IPQ4019, tri-band | **Wi-Fi APs**: stock AP mode first, then OpenWrt 25.12.x (optional phase) | Yes |
| ISP | Brightspeed Fiber, 8 Gbit, plain DHCP, untagged, MTU 1500, **no IPv6** | ONT → copper 10GBASE-T SFP+ (ipolex) → router | — |
| GL.iNet GL-AXT1800 | Travel router | WireGuard client to home | — |

There's no 10G LAN client today: ICX copper ports are 1G, and the N97s and HP have 1G/2.5G NICs. Full 8 Gbit *forwarding* stays unverified until one exists (§10, Phase 3). A ~$25 Intel X520 or ConnectX-3 in the HP on an SFP+ port would fix that.

---

## 3. Decisions log

| # | Topic | Decision | Why |
|---|---|---|---|
| D1 | Router OS | **VyOS rolling**, build pinned in git | Free, has git-friendly config, built-in containers, WireGuard, DDNS |
| D2 | WAN | DHCP on the SFP+ port, untagged, IPv4 only. Calix MAC is a commented-out fallback (value in private repo) | Matches what the Calix uses today |
| D3 | 82599 SFP quirk | Always load ixgbe with `allow_unsupported_sfp=1`. Installed router: a rendered pre-config boot script in `/config/scripts` (survives image upgrades) | Does nothing if the module is accepted; prevents a dead WAN if it isn't |
| D4 | DNS filtering | **Pi-hole v6** container on VyOS | Settings live in TOML (git-friendly). DNS stays up when the cluster is down |
| D5 | Remote access | **WireGuard on VyOS**, moved from the Proxmox VM with the same keys, port and peers, plus **Tailscale** container (subnet router + exit node) | No Slate AX changes at cutover (Phase 0 prep allowed). Tailscale covers phones and laptops |
| D6 | Switch management | YAML → template → full FastIron config, **diff then push** over SSH, with a `reload after` safety timer | The Ansible ICX modules are largely unmaintained. Diff-first is safer |
| D7 | Wi-Fi now | Orbis in AP mode on Trusted VLAN (`ap-stock` port role). **Optional:** OpenWrt 25.12.x on all three for VLAN-per-SSID (`ap-openwrt` role). Each unit gets the image for its **physical hardware** (the converted unit is an RBS50 → `netgear_rbs50`) | Stock/Voxel can't do VLANs. 25.12.6 images exist for RBR50 and RBS50 |
| D8 | Wi-Fi later | Wi-Fi 7 APs on SFP+ ports (copper SFP+ modules + PoE injectors) | ICX copper ports are 1G only |
| D9 | Kubernetes | **Talos**, 3 control-plane nodes that also run workloads, config via **talosctl** patches (D30) | Immutable, API-driven, all config in git |
| D10 | CNI / ingress | **Cilium** (kube-proxy replacement, LB IPAM + L2 announcements, Gateway API, cluster-wide network policy) | One component covers networking, load balancer IPs, ingress and egress control |
| D11 | Cluster storage | Node-local volumes (**local-path-provisioner** on a Talos user volume) + **VolSync** (restic). NFS from HP for media | Lightest option for single-disk N97 nodes. Ceph and Longhorn are too heavy |
| D12 | GitOps | **Flux** + **SOPS/age**. GitRepositories start pinned to the bootstrap commit, then move to `main` | Light, decrypts SOPS natively. Pinned-first handoff can't undo a just-proven config |
| D13 | Secrets | SOPS + age with **three recipients**: **cluster key** (in cluster; cluster-run paths only), **master key** (USB, passphrase-protected; everything), **offline backup key** (paper + password manager; everything) | Limits what a cluster compromise exposes. Losing the USB can't lock you out |
| D14 | Repos | **Public** `homelab` + **private** `homelab-private` on GitHub. **Push protection** on both | Public for blogging. Private for identifying data |
| D15 | Reconciliation (non-k8s) | One-shot bootstrap container on the router at first boot only. After that, **in-cluster CronJobs** reconcile VyOS, switch, OpenWrt and R720 power. They start in dry-run and move to apply mode through an explicit **apply-mode gate**. The same scripts run from a workstation | No permanent load on the router (it needs to route 8 Gbit) |
| D16 | Proxmox as code | **Ansible** for the host (incl. PBS), **OpenTofu** (`bpg/proxmox` provider) for guests | Standard tools, both well supported |
| D17 | HP disks | 4 TB NVMe = guests + Immich library (protected). HDD-A = **fixed-size backup partition** + media partition. HDD-B = media. mergerfs pools only the media *subdirectories* | Hard capacity isolation for backups. A dead drive loses only its own media |
| D18 | Backups | **Nightly → HP**: PBS on the host; restic rest-server `--append-only`, one repo per PVC. Both on the backup partition. **Weekly → R720**: PBS pull sync + `restic copy` into independent repos. **Later → cloud**, Immich first | The R720 is off most of the time. Append-only stops a compromised cluster from deleting backups |
| D19 | R720 | **Bare-metal PBS on ZFS mirror pairs**. PERC crossflashed to IT mode. Power driven by `power/r720xd.yaml` via IPMI | Mirror pairs suit mixed drive sizes and can be upgraded a pair at a time |
| D20 | Photos | **Immich** on the HP (VM), library on NVMe, one account per person | Built-in per-user libraries and opt-in sharing |
| D21 | Home Assistant | **HAOS VM** on the HP with NICs on Servers and IoT VLANs | Avoids USB radio passthrough and multicast pain in k8s. Can move later |
| D22 | Domain | Buy via **Cloudflare Registrar**. DDNS from VyOS, wildcard internal DNS in Pi-hole, TLS via cert-manager DNS-01 | Real certificates without opening ports |
| D23 | Bitwarden | **Vaultwarden** | Much lighter, and works with the Bitwarden apps |
| D24 | CI | GitHub Actions on GitHub-hosted runners: lint, render with **placeholder secrets**, gitleaks. CI is **detection** (triggers rotation), not prevention | No secrets in GitHub, not even Actions secrets |
| D25 | Cutover | **Checkpointed** (CP1–CP3) with an explicit **commit point**. Nothing irreversible before it. **The Calix is retired:** it's a fallback only until the commit point, then unplugged and removed | Every step before commit has a tested rollback. After commit, the M720q is the only router |
| D26 | OpenWrt changes | **AP-local persistent watchdog** (reboot-safe, serialized confirm/rollback). rpcd `uci apply`/`confirm` documented as the alternative | Fits whole-file rendering; reverts even if SSH drops or the AP reboots |
| D27 | Database backups | Each DB app: **dump → atomic publish → trigger VolSync** in one job. Failure or a stale dump means no backup and an alert | Live-file copies of SQLite/Postgres aren't consistent (local-path has no CSI snapshots) |
| D28 | Router IDS | **Suricata, detect-only (never inline), as a VyOS container, toggled from git** (`network/vyos/suricata.yaml`, default **off**). Two profiles: `lite` for the i3-8100T, `full` after the i7-9700T upgrade. No automatic toggling | Inline IPS can't reach 8 Gbit on this hardware and would put the internet behind Suricata. Detect-only can't block or slow traffic, but packet capture still costs router CPU, so it's a deliberate per-PR choice. An auto-toggle would fight the reconciler's drift removal |
| D29 | Secret placement | **Every `*.sops.yaml` lives in `homelab-private`**, at the same path it would have in `homelab`. The public repo has only `*.example.yaml` placeholders (same keys, dummy values) and **rejects** any SOPS or age file in pre-commit and CI. Kubernetes Secrets come from a private-repo Flux Kustomization (`secrets`) that app Kustomizations `dependsOn` | Public ciphertext can be harvested forever: one leaked age key would decrypt all history, including rotated secrets. SOPS also leaves key names (which services and credentials exist) in plaintext. Both repos are already pulled and merged, so the move costs almost nothing |
| D30 | Talos config tooling | **`talosctl gen config` + multi-document patches** (`talos/patches`, `talos/nodes`), wrapped by `tools/talos-genconfig.sh`, which validates every node config with `talosctl validate --strict` | Talos 1.14 split the machine config into many documents; talhelper 3.1.17 can't parse them yet. talosctl always matches the pinned Talos version |
| D31 | Tailscale networking | Tailscale runs on **its own container network** (`pod-tailscale`, 10.10.251.0/24) in the `vpn` zone, not host networking. WAN udp/41641 is forwarded to it | A zone member must exist at commit time; `tailscale0` only exists once the container runs, so it can't be zoned (it would also fail at boot). VyOS drops traffic from un-zoned interfaces, so this is the only way tailnet traffic gets the vpn policy |
| D32 | Router-local access | Router SSH/API also from **trusted** and **vpn**, not only break-glass and Talos nodes. Router-originated traffic is allowed to every zone (`local_out`) | The workstation fallback (same `tools/` from a workstation, §11) needs SSH/API to the router; trusted already reaches mgmt. VyOS zone policy filters the router's own traffic too, and the plan treats router output as trusted |
| D33 | Generated secrets | `homelab secrets init` creates every private secret file: random values where possible (console password + hash, API key, Pi-hole password, SNMP community, automation SSH key, Talos cluster secrets), `TODO: <where to get it>` where only the operator can supply them. Renderers refuse to run while any TODO remains | Plaintext is piped straight into sops (public recipients only), never written to disk. Rotate any value with `sops edit` |
| D34 | Stage A without a container or custom ISO | The **stock pinned ISO** boots as-is from the stick; a FAT32 `HOMELAB` partition is appended after it. `make usb` renders the router config on the workstation and stores it **age-encrypted** (master + backup) with a static `age` binary. Stage A decrypts it with the passphrase, commits the base render in the live session and drives VyOS's own installer (`vyos-install.py`). The installed config is the base render **without containers**; Stage B pulls the pinned images and applies the full render with commit-confirm | The live system has no sops, age or renderer, and the bootstrap container is only needed from the switch step on. Container images pulled live stay in the RAM overlay, and a container section without its image fails on first boot. A remastered ISO would only add auto-start and a baked-in `ixgbe.allow_unsupported_sfp=1` for the live session; Stage A instead checks that every NIC the render uses exists and, if the SFP+ module was rejected, tells you to add the option at the GRUB menu (`e`). Revisit if Phase 0 shows the module is rejected |

---

## 4. Network design

### 4.1 Physical topology

```
                  Brightspeed ONT
                        │ 10GBASE-T (copper SFP+)
              ┌─────────┴──────────┐
              │  M720q · VyOS       │ eth? = SFP+ #1  WAN
              │                     │ eth? = SFP+ #2  LAN trunk (all VLANs tagged, no native/VLAN 1)
              │                     │ eth0 = onboard 1G  BREAK-GLASS (static, out-of-band)
              └─────────┬──────────┘
                        │ 10G DAC → ICX 1/3/1
              ┌─────────┴──────────┐
              │  ICX 6610-48P       │  L2 only
              └─┬────┬────┬────┬──┘
     1G copper  │    │    │    │  SFP+ / 1G as available
          talos-1..3  HP   R720  Orbis ×3 (→ later Wi-Fi 7 APs on SFP+ + PoE injectors)
```

- Interface names (`eth0/1/2`) are confirmed during the Phase 0 live-USB test.
- **Break-glass port:** the M720q's onboard 1G NIC gets a static address on a tiny out-of-band subnet (e.g. `172.16.255.0/30`) that only allows SSH and the API.
- **First management path to the switch** (fixed in Phase 0, tested in Phase 2): router `ethX.10` (10.10.10.1) → DAC → ICX 1/3/1 with VLAN 10 **tagged** → switch mgmt 10.10.10.2. That's `ve 10` on the router image, or management VLAN + global IP on the switch image.

### 4.2 VLANs (source of truth: `network/vlans.yaml`)

| VLAN | Name | Subnet | Gateway | Purpose |
|---|---|---|---|---|
| 10 | mgmt | 10.10.10.0/24 | .1 | Switch, iDRAC, AP management, Proxmox/PBS web UIs. **No internet** except where listed |
| 20 | trusted | 10.10.20.0/24 | .1 | Personal devices. Stock-Orbi Wi-Fi lands here |
| 30 | servers | 10.10.30.0/24 | .1 | Talos nodes, HP, R720, Proxmox guests, k8s LoadBalancer pool |
| 40 | iot | 10.10.40.0/24 | .1 | Smart devices. Internet only, isolated |
| 50 | guest | 10.10.50.0/24 | .1 | Guest Wi-Fi. Internet only (no RFC1918), client isolation |
| 60 | cameras | 10.10.60.0/24 | .1 | Cameras. **No internet** |
| 999 | blackhole | — | — | ICX default VLAN moved here. Unused ports live here |
| — | containers | 10.10.250.0/24 | — | Router-internal container network (Pi-hole `.2`) |
| — | wg0 | 10.10.200.0/24 | — | WireGuard tunnel. Keeps the old server's tunnel address so peers don't change |

- **Reserved (servers):** `.5` cutover test host (Phase 3) · `.10` Talos API VIP · `.11–.13` talos-1..3 · `.20` HP (Proxmox VE + PBS on :8007) · `.21` R720 (PBS) · `.23` Immich · `.24` Home Assistant · `.25` restic rest-server · `.200–.249` Cilium LoadBalancer pool (`.200` = Gateway).
- **Reserved (mgmt):** `.1` router · `.2` switch · `.21` R720 iDRAC · `.30–.32` Orbis.
- MAC-based DHCP reservations live in `homelab-private/inventory/hosts.yaml`.

Example `network/vlans.yaml` shape (illustrative):

```yaml
vlans:
  trusted: { id: 20, subnet: 10.10.20.0/24, dhcp: true, ssid: "Home" }
  iot:     { id: 40, subnet: 10.10.40.0/24, dhcp: true, ssid: "Home-IoT", internet: true, isolate: true }
  guest:   { id: 50, subnet: 10.10.50.0/24, dhcp: true, ssid: "Home-Guest", client_isolation: true }
```

The VyOS, ICX and OpenWrt templates all read this one file.

### 4.3 Firewall policy

**Forwarding (zone matrix):**

| From ↓ / To → | WAN | mgmt | trusted | servers | iot | guest | cameras |
|---|---|---|---|---|---|---|---|
| trusted | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ |
| servers | ✅ | Narrow flows only (below) | ❌ | ✅ | ❌ (HA has its own IoT NIC) | ❌ | NVR only (future) |
| iot | ✅ (per-device block list possible) | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ |
| guest | ✅ (no RFC1918) | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| cameras | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ |
| mgmt | Firmware updates only (switch/APs). iDRAC ❌ | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| wg0 / Tailscale | ✅ | ✅ | ✅ | ✅ | ❌ | ❌ | ❌ |

**Narrow platform flows (source = Talos node IPs `.11–.13`):**

| Flow | Ports | Consumer |
|---|---|---|
| Talos → switch 10.10.10.2 | 22/tcp, 161/udp | network reconciler, SNMP scrape |
| Talos → OpenWrt APs | 22/tcp (+ 9100/tcp if exporter) | network reconciler, scrape |
| Talos → iDRAC 10.10.10.21 | 623/udp | power reconciler |
| Talos → router-local | 22/tcp, 443/tcp (API), 9100/tcp | network reconciler, scrape |
| Router → monitoring ingest LB IP (servers) | VictoriaLogs + VictoriaMetrics ingest ports | Vector on the router, only while Suricata is enabled (§4.5) |

**Router-local (VyOS input filter, separate from forwarding):**
- All VLANs → Pi-hole (53), DHCP, NTP.
- mgmt devices → DNS, NTP, DHCP (+ syslog if added).
- Platform flows above.
- Break-glass port → SSH/API.
- trusted and vpn → SSH/API (D32), for the workstation fallback.
- Router-originated traffic may reach every zone (D32).
- Everything else to the router is dropped.

**Other rules:**
- Replies to established connections are allowed.
- **DNS redirect:** NAT any outbound port-53 traffic not aimed at Pi-hole back to Pi-hole.
- **wg0 DNS:** VyOS DNATs port 53 on the preserved wg0 server address to Pi-hole, so tunnel clients get the same DNS address before and after cutover.
- **mDNS repeater** between trusted ↔ iot.
- **WAN inbound:** WireGuard port only, plus port forwards listed in the private repo. IPv6 dropped entirely.

**Inside the cluster:**
- Cilium masquerades pod egress to the node IP for off-cluster destinations. Phase 6 verifies the source address VyOS actually sees.
- A **CiliumClusterwideNetworkPolicy** denies egress to the mgmt subnet and router-local addresses from every namespace except `reconcilers` and `monitoring`. Without it, the node-IP firewall rule would grant the same path to every pod on the node.
- The deny set **excludes the Pi-hole address** (10.10.250.2), so the deny can't override DNS. A positive DNS test from an ordinary pod is part of Phase 6.

**Independent firewall invariants:** `tests/firewall-invariants.yaml` is hand-written, *not* generated from the renderer, so a mistaken allow rule can't be faithfully reproduced into the test. It asserts that:
- guest can't reach any RFC1918 address,
- cameras can't reach the WAN,
- an ordinary pod can't reach switch SSH, iDRAC 623 or the router API,
- an ordinary pod **can** resolve DNS.

### 4.4 Router services

| Service | How | Notes |
|---|---|---|
| DHCP | VyOS (Kea) per VLAN | Reservations from private repo |
| DNS | Pi-hole v6 container at 10.10.250.2 | Upstream Quad9/Cloudflare. Wildcard `*.home.<domain>` → Cilium Gateway `.200` via `misc.dnsmasq_lines`. Blocklists synced from git through Pi-hole's API |
| DDNS | `service dns dynamic` → Cloudflare | Updates `vpn.<domain>` (60 s TTL) |
| WireGuard | Native `interfaces wireguard wg0` | Server key, port, peers and tunnel address migrated from the Proxmox VM |
| Tailscale | Container, host networking | Advertises LAN subnets. Exit node |
| PXE / TFTP | DHCP options + `service tftp-server` + iPXE → Talos Image Factory PXE URL | For Talos install/rebuild only |
| Monitoring | `service monitoring prometheus node-exporter` | Scraped by the cluster |
| NTP | VyOS | Serves all VLANs |
| IDS | Suricata container, **detect-only, off by default**, toggled from git | See §4.5 |
| Skipped | Inline IPS, UPnP | Inline IPS is too heavy at 8 Gbit (D28). UPnP off by default |

### 4.5 Suricata detect-only toggle

**Toggle file** (`network/vyos/suricata.yaml`, public repo):

```yaml
suricata:
  enabled: false        # flip in a PR; the network reconciler applies it (commit-confirm as usual)
  profile: lite         # lite = i3-8100T, full = after the i7-9700T upgrade
  image: docker.io/jasonish/suricata@sha256:<pinned>   # Renovate bumps the digest
  vector_image: docker.io/timberio/vector@sha256:<pinned>
  capture: lan-trunk    # renderer resolves this to the LAN parent NIC (pre-NAT, real client IPs)
  profiles:
    lite:
      cpu_quota: 1.0    # VyOS container cpu-quota (CPUs)
      memory_mb: 1536
      workers: 1
      rules: et-open-reduced   # malware/exploit/compromised/C2 categories only
      bpf: "not (src net 10.0.0.0/8 and dst net 10.0.0.0/8)"   # internet-facing traffic only
      eve: [alert, stats]
    full:
      cpu_quota: 4.0
      memory_mb: 3072
      workers: 4
      cpu_affinity: [4, 5, 6, 7]   # leave cores 0–3 for forwarding
      rules: et-open
      bpf: ""                      # also inspects inter-VLAN traffic
      eve: [alert, stats, anomaly, dns, tls]
```

**What the renderer does:**
- `enabled: false`: **no** Suricata or Vector container blocks are rendered. Because the reconciler does a full replace, turning it off removes and stops both containers. Logs on disk are kept.
- `enabled: true`: renders two containers:
  - `suricata`: host networking, capabilities `net-admin`/`net-raw`/`sys-nice`, the profile's `cpu-quota` and memory, AF_PACKET on the capture NIC, drops to an unprivileged user after opening sockets. `suricata.yaml` comes from `network/vyos/suricata/` with the profile's values. EVE JSON goes to a size-capped volume (2 GB, rotated).
  - `vector` (small): tails EVE. Sends alerts to **VictoriaLogs** and Suricata stats (including kernel drops) to **VictoriaMetrics**.
- Before committing, the reconciler pulls the pinned images (`add container image`). An image that won't pull fails the run before any config is touched.
- Weekly rule refresh: a VyOS task-scheduler job, rendered only while enabled, runs `suricata-update` in the container, then `reload-rules`. A failed download keeps the previous rules.

**Guardrails (alert, never auto-toggle):**
- Grafana alert: router CPU > 85% on any core for 10 min while Suricata is enabled.
- Grafana alert: Suricata kernel drops > 5% for 15 min. That means the profile is undersized: switch to `lite` or turn it off.
- A Suricata crash or stall can't affect traffic: it isn't in the forwarding path.
- Packet capture still costs CPU *in the kernel on the forwarding cores*, which `cpu-quota` doesn't cover. That's why it's off by default on the i3, and why on/off throughput numbers are recorded (Phase 6.6).

**Toggling day to day:** a one-line PR (`enabled: true|false`, or `profile: lite|full`). The reconciler applies it within 10 minutes. From a workstation, `tools/` applies it immediately using the same render path. Runbook: `docs/runbooks/suricata.md`.

---

## 5. Secrets model

```
USB stick = pinned VyOS ISO (unchanged) + FAT32 partition "HOMELAB"
├── stage-a.sh, stage-b.sh, vyos-install.py, stage-b-login.sh
├── bin/age                          ← static age (the live system has none), pinned in age.lock
├── age/master.key.age               ← master age identity, encrypted with your passphrase (age -p)
├── age/cluster.key.age              ← cluster age identity, encrypted to the master key
├── render/router.age                ← router render (base + full commands, files, meta), encrypted to master + backup
├── bundles/homelab.bundle           ← git bundle of the public repo (offline bootstrap)
├── bundles/homelab-private.bundle.age
├── state/pinned-revisions           ← the commit pair the render and bundles came from
└── images/bootstrap.tar             ← bootstrap container image (switch/Talos/Flux steps; not built yet)
```

**Where secrets live:** only in `homelab-private` (D29). Its paths mirror the public repo (for example `network/vyos/secrets.sops.yaml`), so the renderers find a secret next to the template's path, just in the other checkout.

**Recipients by path** (enforced by `.sops.yaml` creation rules in `homelab-private`):

| Paths (in `homelab-private`) | Recipients | Why |
|---|---|---|
| `kubernetes/**`, `network/**`, `power/**`, `talos/**`, `inventory/**`, `people/**` | cluster, master, backup | The cluster runs these, or renders from them |
| `proxmox/**`, `pbs/**`, `recovery/**` (PBS encryption key, R720 restic password, Proxmox/PBS root credentials) | master, backup | Recovery-only: never in the cluster |

**Handling rules:**
- **At boot:** the passphrase decrypts the master key into **tmpfs only**. It's used, then wiped. The installed router never stores an age key, only the rendered config it needs to run.
- **In the cluster:** Flux and the reconcilers hold the **cluster key** as the `sops-age` Secret.
- **Master key during routine operation:** offline. It's loaded on a workstation only for provisioning (Ansible runs) and recovery.
- **Leak prevention:**
  - pre-commit is the primary guard.
    - **Public repo:** gitleaks, plus a hook that **rejects** any `*.sops.yaml`, `*.age` or file containing SOPS metadata. `.gitignore` also ignores those patterns.
    - **Private repo:** gitleaks, plus a check that every `*.sops.yaml` (and every file under `secrets/`-style paths) actually contains SOPS metadata.
  - **GitHub push protection** blocks supported token formats before publication.
  - CI scanning is detection. It triggers rotation, because a pushed commit is already public.

**Credential holders:**

| Credential | Held by in normal operation | Recovery / drill |
|---|---|---|
| HP restic repo passwords + rest-server user (append-only) | Cluster (cluster key) | Same |
| HP restic repo passwords (for local forget/prune) | HP host (provisioned by Ansible) | — |
| R720 restic repo passwords | R720 only (root-only file, provisioned by Ansible from master-key SOPS) | Operator creates a **temporary** restore Secret from a workstation and deletes it after |
| HP repo passwords for `restic copy` | R720 (same provisioning) | — |
| PBS API token (HP Proxmox VE → local PBS) | HP host | — |
| PBS remote credential (R720 pulls from HP PBS) | R720 | — |
| PBS client-side encryption key | HP host (it must have it to encrypt) | Master-key SOPS copy |
| IPMI credentials | Cluster (power reconciler) | Same |
| Master age identity | USB (passphrase) + offline only | Workstation, temporarily |

`homelab-private` holds **all encrypted secrets**, plus MAC addresses and DHCP reservations, the Calix WAN MAC fallback, port forwards, device and people names, Proxmox inventory dumps and the switch's pre-cutover config. Identifying-but-not-secret data may be plaintext there. Credentials are always SOPS-encrypted, even in the private repo.

---

## 6. Repository layout

### Public: `homelab`

```
homelab/
├── PLAN.md  README.md
├── docs/runbooks/                            # phase0 (done), switch baseline (serial), restore drills, cutover checklist, suricata toggle
├── pyproject.toml  uv.lock                   # `uv run homelab ...` (render, check, secrets, power)
├── inventory/      hosts.example.yaml        # schema for homelab-private/inventory/hosts.yaml
├── .pre-commit-config.yaml  .gitleaks.toml   # rejects any *.sops.yaml / *.age (D29)
├── .github/workflows/ci.yaml                 # lint, render w/ *.example.yaml placeholders, secret scan, no-SOPS check
├── network/
│   ├── vlans.yaml                            # single source of truth (VLANs, subnets, SSIDs)
│   ├── vyos/      templates/  values.yaml  secrets.example.yaml  suricata.yaml (toggle)  suricata/ (suricata.yaml, rule categories, vector.toml)
│   ├── switch/    icx6610.yaml  templates/  secrets.example.yaml
│   └── openwrt/   templates/  watchdog/  secrets.example.yaml
├── tests/
│   └── firewall-invariants.yaml              # hand-written, NOT generated
├── bootstrap/
│   ├── usb/        # custom VyOS ISO + data partition (Makefile: usb, usb-refresh)
│   └── container/  # bootstrap image: talosctl, flux, kubectl, helm, sops, age, renderers
├── tools/          # homelab/ (Python: renderers, fwcheck, parity, k8s check, secrets init, power), vyos-vm-test.py,
│                   # talos-genconfig.sh, age-keygen.sh, with-master-key.sh, inventory/ (+ later: diff/apply, vlan-probe, handoff)
├── talos/          factory.yaml  patches/  nodes/  talenv.example.yaml     # talosctl-based (D30)
├── kubernetes/
│   ├── flux/             # cluster entrypoint Kustomizations (incl. the GitRepository + `secrets` Kustomization for homelab-private)
│   ├── infrastructure/   # cilium (+ network policies), cert-manager, local-path, volsync, monitoring, reconcilers
│   └── apps/             # vaultwarden, gitea, jellyfin, arr/, gatus, ... (+ per-app db-dump jobs); Secrets referenced by name only
├── power/          r720xd.yaml  secrets.example.yaml
├── proxmox/        ansible/  tofu/
└── pbs/            ansible/        # HP host PBS + R720 PBS
```

### Private: `homelab-private`

```
homelab-private/
├── .sops.yaml  .pre-commit-config.yaml       # path → recipient rules (§5); enforce "every secret is encrypted"
├── inventory/hosts.yaml                      # MACs, serials, reservations
├── network/
│   ├── overrides.yaml                        # port forwards, WAN MAC fallback, device firewall exceptions
│   ├── vyos/secrets.sops.yaml                # mirrors homelab/network/vyos/
│   ├── switch/secrets.sops.yaml
│   └── openwrt/secrets.sops.yaml
├── talos/talsecret.sops.yaml  talenv.sops.yaml
├── network/automation-ssh.sops.yaml          # Stage B / reconciler SSH key
├── power/secrets.sops.yaml                   # IPMI
├── kubernetes/secrets/<namespace>/*.sops.yaml  # Secret manifests; applied by Flux Kustomization `secrets` with SOPS decryption
├── proxmox/  pbs/                            # *.sops.yaml: master-only provisioning secrets
├── recovery/*.sops.yaml                      # master-only material
├── people/                                   # user lists for Immich/Vaultwarden (SOPS)
└── inventory-dumps/                          # Phase 0 output (Calix, Proxmox, Slate AX, switch pre-cutover config)
```

**How the two repos combine:**
- **Renderers** (VyOS, switch, OpenWrt, power, Talos) read templates and values from `homelab`, then overrides and decrypted secrets from the same path in `homelab-private`.
- **CI in `homelab`** renders with the `*.example.yaml` files instead, so every template is tested without any real secret.
- **Flux** pulls both repos: the public one over HTTPS, the private one with a read-only deploy key. App Kustomizations in `homelab` `dependsOn` the `secrets` Kustomization from `homelab-private`, so a pod never starts before its Secret exists.
- **Every `*.example.yaml` must list exactly the keys of its real counterpart.** A renderer check fails if either side has a key the other lacks.

---

## 7. How the bootstrap works

### 7.1 Stage A: live USB (installs the router)

1. Boot the M720q from USB (F12 one-time boot menu). Stock pinned VyOS live system; log in as `vyos`/`vyos`.
2. `sudo mkdir -p /media/HOMELAB && sudo mount LABEL=HOMELAB /media/HOMELAB && sudo bash /media/HOMELAB/stage-a.sh`
3. **Passphrase prompt** → the router render is decrypted into tmpfs (never to disk). Refuses if the render was built for another VyOS version.
4. The **base render** (everything except container definitions) is committed and saved in the live session: a full replace that keeps the detected NIC `hw-id`s.
5. **Disk choice:** the USB stick, the live medium and any USB disk are excluded; the disk must match `router.install_disk` from the private inventory if set, otherwise exactly one candidate may remain. You type `YES` for that exact disk.
6. VyOS's own `install image` runs unattended (`vyos-install.py` answers its prompts by their message constants; an unknown prompt aborts). It copies the saved live config; its password and console rewrites are disabled, so the installed `config.boot` equals the render.
7. Rendered files (TFTP script, boot script) are copied into the image, "Stage B pending" is marked, and it reboots into the installed VyOS. The installed system has no age key on disk.
   - **GRUB fix:** VyOS installs Debian's signed GRUB (prefix `/EFI/debian`). Without that directory it runs `search --file /.disk/info`, finds the live stick and boots *its* menu, even though the firmware started the NVMe. Stage A copies VyOS's `EFI/VyOS/grub.cfg` (search by root-fs UUID) to `EFI/debian/grub.cfg`, so the router boots from NVMe with the stick plugged in (found in the VM test).

### 7.2 Stage B: first boot from disk (builds everything else)

1. VyOS boots with its **base** config: WAN, VLANs, DHCP, firewall, WireGuard and DDNS. The login banner says "Stage B pending" and shows the command.
2. **Router step** (`stage-b.sh`): **second passphrase prompt** (the key wasn't kept across the reboot, by design) → pull the pinned Pi-hole and Tailscale images → full render with `commit-confirm` → health (WAN, Pi-hole answers DNS) → `confirm` + `save`. If health fails nothing is confirmed and VyOS reloads the base config. **→ CP1**. `stage-b.sh --verify-base` only reports drift between the running config and the base render.
3. Loads `bootstrap.tar` from USB and runs it once, checking out the **pinned SHAs** (from GitHub if reachable, otherwise the bundles):
   1. **Switch:** render → diff → push the final config **without `write memory`**, with `reload after 00:45:00` armed. The operator sees a countdown. **→ CP2**
   2. **Verify:** `tools/vlan-probe` + independent invariants (automated, ~5 min), then human checks (DDNS, Tailscale, external WireGuard to the cutover test host). **→ CP3**
   3. **Commit point:** the operator types `commit-cutover` (see Phase 3).
   4. **Talos:** nodes PXE-boot into maintenance mode → `tools/talos-genconfig.sh` → `talosctl apply-config --insecure` per node → `talosctl bootstrap` → wait for the VIP and etcd health.
   5. **Cilium** via `helm template` (Talos runs with `cni: none` and kube-proxy disabled).
   6. **Flux:** install, create the `sops-age` (cluster key) and deploy-key secrets, in `flux-system` **and** `reconcilers` (the reconciler CronJobs clone the repos and decrypt `network/` themselves). Create GitRepositories with **`ref.commit: <pinned SHA>`** and apply the root Kustomization.
   7. **Handoff:** once Flux reports Ready at the pinned commit and the platform checks pass, patch the GitRepositories to `ref.branch: main`. If Stage B has exited, the operator runs `tools/handoff --to-main`.
4. Print a summary, clear the marker, remove the container image. **The router is back to just routing.**

Each step is **idempotent and resumable** (`bootstrap run --from talos`). It detects existing state and skips.

### 7.3 Manual fallback

`stage-a.sh` commits and saves the base render **before** the install question. If the scripted install fails, answer anything but `YES`, run `install image` by hand (choose `/opt/vyatta/etc/config/config.boot` as the boot config, and re-enter the console password), reboot, then `sudo mkdir -p /config/homelab && sudo touch /config/homelab/stage-b-pending` and continue with Stage B. Copy `/config/tftpboot` and `/config/scripts` from the render by hand only if Stage B's apply reports them missing (the reconciler writes them on its first run anyway).

### 7.4 Building the USB

- **`make -C bootstrap/usb image`:** asks for the master passphrase (SOPS needs it to render), renders the router config from **committed** revisions of both repos (refuses a dirty tree), encrypts it, adds the scripts, the static `age`, the key files and the bundles, and appends the `HOMELAB` partition to the checksum-verified pinned ISO → `~/.cache/homelab-usb/usb.img`. Only encrypted material and public scripts are in the image.
- **`make -C bootstrap/usb usb DEV=/dev/sdX`:** writes it; refuses anything that isn't a removable, unmounted USB disk, and asks for `YES`.
- **`make -C bootstrap/usb test`:** the whole Stage A + Stage B router step in a UEFI VM from the example config and a throwaway key (§10, Phase 2).
- Rebuild after any router config change or VyOS bump: the stick carries the render.

### 7.5 Recovery scope (what "from nothing" assumes)

| Assumption | Required? | Notes |
|---|---|---|
| Working ISP WAN | **Yes** | Talos PXE uses Image Factory. Talos (kubelet from `ghcr.io/siderolabs`), Cilium (quay.io) and Flux (ghcr.io) images come from public registries |
| ICX holding its Phase 0 baseline in startup-config | **Yes** | If factory-reset: `tools/switch-baseline` prints the ~10 lines to paste over serial (runbook) |
| Mini PC BIOS settings (NVMe → UEFI PXE) | **Yes** | Set in Phase 0 |
| USB + passphrase (or offline backup key) | **Yes** | — |
| GitHub | No for infra | Bundles cover config. **With GitHub fully down:** routing, DNS, Talos *if its images are reachable*, Kubernetes API and Cilium work. **GitOps, including Flux's own controller images on ghcr.io, stays pending** until GitHub returns. How far bootstrap really gets is measured in the Phase 2 rehearsal |
| HP / R720 | No for infra | Only for **data** restores (post-handoff runbook: PBS restore + VolSync ReplicationDestinations) |
| Cloudflare | No | Certificates and DDNS lag. Everything else comes up |

---

## 8. Reconciliation after day one

All reconcilers live in `kubernetes/infrastructure/reconcilers/` and share code in `tools/`. They apply only from `main`, start in **dry-run** (log diffs only), and move to apply mode only through the **apply-mode gate** (Phase 6.5).

### 8.1 VyOS (`network-reconciler`, every 10 min)

1. Pull both repos, decrypt, and render a **full** config (full replace removes drift).
2. `compare` against running. If there's no diff, stop. If the render includes containers whose pinned images aren't present (for example, Suricata just enabled), pull them first, and abort if a pull fails.
3. `commit-confirm 5` (configured to **reload, not reboot**, on rollback).
4. Health checks: WAN reachable, Pi-hole answering, router API still reachable from the job.
5. **`confirm`**, then **`save`**. If the job never confirms because it lost connectivity, VyOS rolls back automatically after 5 minutes.

### 8.2 Switch (same reconciler)

1. Render the full FastIron config and diff it against `show running-config`.
2. If there's a diff: arm `reload after 00:10:00`, push the changed lines, and check that the management IP and the router trunk still respond.
3. `write memory` → `reload cancel` → **verify no reload is scheduled** (the exact `show` command on 08.0.30 is confirmed in Phase 0).
4. If the push locked us out, the switch reboots into the last saved config. The next run compares running against saved before trying again.

Guardrails:
- Changes to the router trunk port or the mgmt VLAN require `allow_uplink_change: true` in the commit.
- The cutover uses the longer 45-minute window (§7.2).

Example `network/switch/icx6610.yaml` shape:

```yaml
switch: icx6610
mgmt: { vlan: mgmt, ip: 10.10.10.2/24, gateway: 10.10.10.1 }
ports:
  1/3/1:  { role: trunk,      vlans: all, desc: "router LAN (DAC)" }
  1/1/1:  { role: access,     vlan: servers, desc: talos-1 }
  1/1/4:  { role: hypervisor, native: servers, tagged: [iot], desc: hp-proxmox }   # VLAN-aware bridge
  1/1/10: { role: ap-stock,   vlan: trusted, desc: orbi-1 }   # flips to ap-openwrt in the same change that flashes it
  1/1/47: { role: test-trunk, vlans: all, desc: "vlan-probe laptop" }
roles:
  ap-stock:   { mode: access, vlan: trusted }
  ap-openwrt: { mode: trunk, native: mgmt, tagged: [trusted, iot, guest] }
defaults: { unused_ports: blackhole }
```

### 8.3 OpenWrt APs (same reconciler, once Phase 10 is done)

This uses a reboot-safe **AP-local watchdog** (`network/openwrt/watchdog/`):

1. Under a lock (`flock`), save the current managed files to `/etc/config.rollback/`, then write a **persistent pending-change ID** to flash (`/etc/homelab/pending`).
2. Arm the timer: a procd-managed service that restores `/etc/config.rollback/` and runs `reload_config` after 180 s if the pending ID still matches.
3. **Early boot hook** (an init script ordered before network): if a pending ID exists at boot, restore `/etc/config.rollback/` before the network starts. This covers a reboot between write and confirm, where a sleeping process would have been lost.
4. Write the new files, then `reload_config`.
5. The reconciler reconnects over the intended mgmt VLAN, then checks that the **intended config is active**: the hashes of the managed files match the rendered ones. A reconnect alone could mean the timer already rolled back.
6. **Confirm** = clear the matching pending ID, under the same lock. Whichever of confirm and rollback takes the lock first wins. The loser sees the ID gone, or mismatched, and does nothing.

The rpcd alternative is documented but not primary: session login → stage via `uci` ubus calls within that session → `uci apply {rollback:true, timeout, ubus_rpc_session}` → reconnect → `uci confirm` with the same session ID.

### 8.4 R720 power (`power-reconciler`, every 5 min)

`power/r720xd.yaml`:

```yaml
host: r720xd
mode: schedule            # schedule | on | off   ← change this in git for manual override
schedule:
  - start: "Sun 02:00"    # power on (edge-triggered: once per window)
    max_on: 6h            # safety: soft-off via IPMI if still on after this (unless mode: on)
```

- **`on`:** ensure powered on, and the R720 stays up.
- **`off`:** IPMI soft-off (ACPI), with a hard-off after a timeout.
- **`schedule`:** IPMI power-on at window start. The R720 runs its weekly job and **powers itself off**. The reconciler only intervenes if `max_on` is exceeded.

**On the R720, a boot-time systemd unit runs the weekly job:**

1. Wait for the network. Read `power/r720xd.yaml` from the public repo; if `mode: on`, stop here and stay up.
2. PBS **sync job**: pull from the HP's PBS.
3. **`restic copy`** from each HP repo (read through the append-only rest-server) into its **independently initialized** R720 repo (`restic init --from-repo … --copy-chunker-params`). restic's locking prevents collisions with HP-side prune, which rsync couldn't.
4. `restic check --read-data-subset=5%` on each R720 repo. Run R720-side `forget --prune` with longer retention. PBS **verify** + **garbage collection**. Monthly ZFS scrub.
5. Report status to Gatus, then `poweroff`.

The R720 also runs a restic rest-server (only while powered on), so VolSync can restore from it directly during drills or real recovery.

---

## 9. Backup design

```
                       nightly                                   weekly (Sun 02:00)                later
 Proxmox guests ───► PBS on HP host (backup partition) ──PBS pull sync──► R720 PBS (ZFS) ───────► cloud (PBS S3 / B2)
 k8s DB apps:  dump ─► atomic publish ─► VolSync trigger ┐
 k8s other PVCs ─────► VolSync (nightly schedule) ───────┴► HP rest-server --append-only ──restic copy──► R720 repos ──► cloud
                                                           (one repo per PVC, backup partition)
 Immich library ───► Immich VM backup (+ Immich's own DB dumps) ───────────────────────────► R720 ─────► cloud FIRST
 Media (HDDs) ─────► not backed up (disposable)
```

| Data | Lives on | Nightly | Weekly | Offsite (later) |
|---|---|---|---|---|
| Proxmox guests (Immich, HA, rest-server LXC) | HP NVMe | HP PBS | R720 | ✅ |
| Vaultwarden, Gitea, *arr configs, etc. | Talos local volumes | VolSync → HP rest-server (DB apps gated on a fresh dump) | R720 | ✅ |
| Talos/cluster, router, switch, AP config | Git | — | — | GitHub |
| Media | HP HDDs (mergerfs) | ❌ | ❌ | ❌ |

### 9.1 HP storage layout

- **HDD-A:** a **fixed-size backup partition** (`/mnt/backup`, sized in Phase 0 from the inventory) plus a media partition (`/mnt/hdd-a-media`).
- **HDD-B:** a media filesystem (`/mnt/hdd-b`).
- **mergerfs** pools only `/mnt/hdd-a-media/media` and `/mnt/hdd-b/media`, never filesystem roots. `minfreespace` is set as a second guard.
- `/mnt/backup` is **outside every NFS export**. Media can't fill it.
- **PBS is co-installed on the Proxmox VE host**, with its datastore at `/mnt/backup/pbs`. There's no PBS guest, so nothing can back up into itself.
- **restic rest-server** runs as an LXC, with `/mnt/backup/restic` as a **bind mount with `backup=0`**.

### 9.2 restic details

- **One repository per PVC** (e.g. `rest:https://…:8000/<namespace>-<pvc>/`).
- rest-server runs **`--append-only`**: the cluster can add snapshots but not delete them.
- **VolSync's in-mover retention is disabled**: no `retain`, and `pruneIntervalDays` set beyond the drill horizon. Verify that against the pinned VolSync version.
- **forget + prune run HP-locally** (systemd timer, Saturday) against the repo filesystem paths, not through rest-server.
- Verify a backup still succeeds after the first time retention comes due.

### 9.3 Database apps: dump-gated backups

One CronJob per DB app (Vaultwarden SQLite, Gitea, *arr SQLite, any Postgres), scheduled before the backup window:

1. Dump (`sqlite3 .backup` / `pg_dump`) to a temp file on the PVC, `fsync`, **rename atomically** into place, and write `dump.timestamp`.
2. Trigger the backup by bumping that app's ReplicationSource `spec.trigger.manual` (scoped RBAC). DB apps have **no VolSync schedule** of their own.
3. Wait for `status.lastManualSync` to match. The job **fails** if the dump failed, the timestamp is stale, or the sync didn't complete.

A failed dump means no backup that night and a visible alert, not a stale copy. Monitoring alerts on dump age and ReplicationSource `lastSyncTime`.

Immich (a Proxmox VM) relies on its built-in scheduled DB dumps, plus qemu-guest-agent fs-freeze during PBS backups.

### 9.4 Accepted tradeoffs

- **If the HP is unavailable, the newest independently accessible backup is the last successful R720 sync**, up to 7 days old. The R720 is the independent server Proxmox recommends.
- If the HP's backup partition dies, we lose up to one week of backup history, but no live data.

---

## 10. Phases

Each phase lists **entry** and **exit** criteria. Phases 0–2 have only the short, scheduled outages listed in Phase 0.

### Phase 0: Preparation and inventory

**Entry:** none.

**Planned outages:**
- Live-USB WAN test, ~10 min. Rollback = move the ONT cable back to the Calix.
- Switch baseline-verification reboot, ~5 min of LAN outage.

Tasks:
- [ ] **Domain:** buy via Cloudflare Registrar. Create a zone-scoped API token (DNS edit) for DDNS and cert-manager.
- [x] **Repos and keys** (2026-11-29):
  - [x] Create `homelab` (public) and `homelab-private` (private). Push protection is on for the public repo; GitHub doesn't offer it on personal private repos, so pre-commit + CI (gitleaks over full history) guard the private one.
  - [x] Generate the **cluster**, **master** and **offline backup** age keys (`tools/age-keygen.sh`). `.sops.yaml` path rules in `homelab-private`; pre-commit in both repos (the public one rejects SOPS/age files, D29).
  - [x] Store the backup key offline.
  - [x] Generated secrets created (D33); operator TODOs are listed by `homelab render`.
- Step-by-step for everything below: `docs/runbooks/phase0.md`.
- [ ] **Calix inventory** (it's the live router today): port forwards, DHCP reservations, DNS settings. Note where its status page shows the WAN IP (needed for rollback).
- [ ] **Slate AX:**
  - Record its WireGuard endpoint, **AllowedIPs**, DNS and routes → private repo.
  - If the endpoint is a raw IP, create `vpn.<domain>` (60 s TTL) at the current IP and switch the Slate to the hostname.
  - Add `10.10.0.0/16` to its AllowedIPs, alongside `192.168.1.0/24`.
  - DNS: if the Slate should use the wg0 server address for DNS, first **verify the old WireGuard setup serves DNS at that address**, then change it.
  - **Endpoint re-resolution:** check for or enable OpenWrt's `wireguard_watchdog` cron. Test with a controlled DNS record change. If re-resolution doesn't work, the documented fallback is restarting the interface on the Slate.
- [ ] **Proxmox inventory:** a dump script collects the guest list and configs, `storage.cfg`, network, disk layout, cron jobs and the WireGuard config (SOPS). It confirms **nothing but media lives on the HDDs** and gathers what's needed to size the backup partition.
- [ ] **R720:**
  - Update iDRAC, BIOS and Lifecycle Controller. Change the iDRAC password. Enable **IPMI over LAN**.
  - **Crossflash the PERC H710 to IT mode** (or fit an HBA).
  - Inventory the drives. Set AC power recovery to *off*.
- [ ] **Switch baseline** (serial console):
  - Update to the final FastIron **08.0.30** release (router image).
  - **Capture the pre-cutover running config → private repo.**
  - Configure the **final management path**: VLAN 10 tagged on 1/3/1, mgmt IP 10.10.10.2/24 (gw .1), SSH key auth with the Stage B key, telnet and HTTP off.
  - Keep all existing VLAN 1 ports serving the Calix LAN.
  - `write memory`, then **verify with one reboot** (scheduled outage).
  - Confirm the `reload after`, `reload cancel` and "show scheduled reload" commands on this firmware.
  - Record the port map → first draft of `icx6610.yaml`.
- [ ] **Mini PCs:** BIOS boot order **NVMe → UEFI PXE**, power-on after AC loss, Wake-on-LAN on, Secure Boot off. Record MACs → private repo.
- [ ] **M720q live-USB test:** BIOS AC recovery on. Stock VyOS ISO, move the ONT cable to the SFP+ module, check `dmesg | grep ixgbe` and `show interfaces`, and confirm a public DHCP lease on WAN. Record interface names and transceiver temperature (`ethtool -m`). Move the cable back.

**Exit:**
- Domain, repos (with push protection) and keys ready. Backup key offline.
- Inventories committed. Switch baseline saved and survived a reboot. iDRAC and PERC prepped.
- SFP+ WAN lease confirmed. Slate AX routes and DNS ready for both networks.

### Phase 1: Safety-net backups (no outage)

**Entry:** Phase 0 R720 items done.

- [ ] Install **PBS** bare-metal on the R720 (OS on a small SSD/mirror, data on **ZFS mirror pairs**). Use the current 192.168.1.x network for now.
- [ ] Back up **every** HP guest to R720-PBS. Archive the host config (`/etc/pve`, `/etc/network`, `/etc/wireguard`, crontabs) into the private repo (SOPS where sensitive).
- [ ] **Restore drill:** restore one guest to a new VMID on the HP, boot it, then delete it.

**Exit:** all guests backed up off-box, and one restore verified.

### Phase 2: Repos, templates, USB and rehearsals (no outage)

**Entry:** Phase 0 complete.

- [x] Write `network/vlans.yaml`, the VyOS and switch renderers (`tools/homelab`), and `tests/firewall-invariants.yaml` (by hand: 87 router probes, checked against the rendered commands by an independent parser; mutation tests prove injected holes are caught).
- [ ] Render with real values and **diff the switch config against its running config** (needs the Phase 0 port map and baseline).
- [x] Validate the rendered VyOS config in a **VyOS VM** (`tools/vyos-vm-test.py`, pinned 2026.11.26-0016-rolling): both commits accepted, images pulled, containers running, idempotent re-apply clean. Re-run with the real config once its TODOs are filled in.
- [ ] **First-SSH-path test:** boot VyOS live on the M720q with a **LAN-only** config (VLAN 10 sub-interface on SFP+ #2, no WAN). SSH to 10.10.10.2 with the exact key, port and VLAN Stage B will use.
- [ ] Build `tools/vlan-probe`: per VLAN, create a sub-interface on the `test-trunk` port, check the DHCP lease (subnet, gateway, DNS), then check the expected reachability, plus the independent invariants.
- [x] Write the Talos config (`talos/`, D30): Image Factory schematic with `siderolabs/intel-ucode` + `siderolabs/i915`; VIP `.10`; control-plane taint removed; Flannel removed and kube-proxy off; EPHEMERAL capped at 80 GiB plus a local-path user volume. Validated with `talosctl validate --strict` in CI.
- [x] Write the Flux tree (infrastructure only to start). CI: pre-commit, gitleaks over history, unit + mutation tests, render with placeholder secrets, firewall invariants, Talos validation, `kustomize build` + kubeconform + `helm template` of every HelmRelease.
- [x] Stage A + Stage B router step tested in a UEFI VM from a real USB image (`make -C bootstrap/usb test`).
- [ ] Build the bootstrap container (switch/Talos/Flux steps). **Write the USB** (`make -C bootstrap/usb usb DEV=…`).
- [ ] **GitHub-outage rehearsal** (VM or spare hardware), on the pinned versions with **empty node caches**:
  - Block github.com and ghcr.io at Pi-hole and the firewall.
  - Inventory every image Talos, Cilium and Flux pull.
  - Record how far Stage B gets. That result updates §7.5.

**Exit:**
- USB built. Rendered configs validated in CI and the VyOS VM. Switch diff reviewed.
- **First-SSH-path test passed.** This is a Phase 3 entry criterion.
- GitHub-outage result recorded.

### Phase 3: Router cutover (planned outage, ~60–90 min)

**Entry:**
- Phases 1–2 complete, including the first-SSH-path test.
- Slate AX prepped (Phase 0).
- Cutover test host ready: a laptop that will sit on a servers-VLAN access port at `.5`, serving a page at `cutover-test.home.<domain>` via a Pi-hole local record.
- Maintenance window scheduled.

**The Calix is being retired.** During this window only, it stays powered with its LAN cable left in its baseline switch port and its config untouched, as the rollback path up to the commit point. It's disconnected at the commit point and removed afterwards (see *Calix retirement* below). While the switch runs its baseline config, the HP and R720 stay on 192.168.1.x. From CP2 onward they're offline until moved, and that's acceptable because nothing in the cutover depends on them.

| Checkpoint | State | Rollback |
|---|---|---|
| **CP1** router installed | VyOS on NVMe, WAN on the M720q. Switch still on its baseline | Move the ONT cable → Calix. LAN unchanged |
| **CP2** switch pushed, **not saved** | Final VLANs live. `reload after 00:45:00` armed, countdown shown | Let the timer fire (or power-cycle the switch). **Prove the baseline came back:** running port/VLAN assignments match the saved baseline, *and* a client gets a Calix-era lease on a designated access port. Only then retry, or move the ONT cable → Calix |
| **CP3** verified | vlan-probe + invariants pass. DDNS, Tailscale OK. **Slate AX, from an external connection, reaches `cutover-test.home.<domain>` through the tunnel** | Same as CP2 (timer still armed) |
| **Commit point** `commit-cutover` | `write memory` → `reload cancel` → verify no reload scheduled. **Unplug the Calix** (power and LAN). Then move the HP's Proxmox IP to the servers VLAN (console + Ansible; `/etc/network/interfaces.pre-cutover` kept). The old WireGuard VM stays until Phase 7 | No return to the Calix: problems after commit are fixed forward. Switch: restore the pre-cutover config from the private repo over serial. HP: restore `interfaces.pre-cutover`. Router: re-run the USB |

**Rollback steps for remote access** (any checkpoint before commit):
1. Read the WAN IP the Calix actually reacquires from its status page.
2. Publish it to `vpn.<domain>` by hand.
3. Verify the Slate **resolves it, reconnects and reaches a real 192.168.1.x service**.

**Recommended in the first window:** rehearse this rollback once at CP3, then roll forward.

If there's no WAN lease at CP1: power-cycle the ONT, then enable the Calix-MAC fallback (private repo).

**Calix retirement** (after the commit point):
- [ ] Optional 7-day soak with the Calix unplugged on a shelf. It's only an emergency source of internet if the M720q hardware dies: plugged into a laptop, it gives basic internet. It is **not** a way back to the old network.
- [ ] After the soak, return or dispose of it per Brightspeed's equipment policy.
- [ ] Delete Calix-specific items: the Calix-era port forwards from the private repo inventory, and the rollback steps from the cutover runbook.
- [ ] Keep the Calix **MAC** fallback in the private repo. The ISP may still have that MAC on record, and it costs nothing to keep.

**Exit (headline criterion first):**
1. **Slate AX, external, reaches a named service on a new subnet through the tunnel** (and, if rehearsed, reached a 192.168.1.x service after rollback).
2. Pi-hole answering on all VLANs. DDNS updated. Tailscale up.
3. **Throughput**, recorded as three separate numbers:
   - router-originated speed test,
   - single wired client, forwarded,
   - aggregate of the wired clients available in parallel. Re-run after Phase 5 with the Talos nodes and the HP as clients.
   
   Full 8 Gbit forwarding is marked **unverified** until a 10G client exists.

### Phase 4: Switch (Stage B, CP2–CP3)

**Exit:**
- `vlan-probe` and the independent invariants pass on every VLAN (e.g. cameras gets a lease and Pi-hole but fails WAN and trusted; guest gets WAN but no RFC1918).
- Router trunk carries all VLANs. Unused ports are in the blackhole VLAN. Orbis are on `ap-stock` (trusted).
- Config saved. Reconciler dry-run shows **no diff**.

### Phase 5: Talos cluster (Stage B)

**Exit:** 3 nodes `Ready`, VIP `.10` answers, etcd healthy on 3 members, `/dev/dri` present on all nodes. `talosctl`/`kubeconfig` regenerate from git on a workstation.

### Phase 6: Flux and platform

**Entry:** Phase 5 complete.

- [ ] Flux reconciles, initially at the **pinned commit**:
  - **Cilium**: LB IPAM pool `.200–.249`, L2 announcements, Gateway API, and the **cluster-wide egress policy** for mgmt/router-local.
  - **cert-manager**: Cloudflare DNS-01 wildcard for `*.home.<domain>`.
  - **local-path-provisioner** and **VolSync**.
  - **Monitoring**: VictoriaMetrics + VictoriaLogs + Grafana, scraping VyOS node-exporter, switch SNMP, Talos. Ingest exposed on an LB IP for the router's Vector (§4.5).
  - **Gatus**: internet uptime/outage history, plus service checks.
  - **Reconcilers**, in dry-run.
- [ ] Handoff to `main` once Ready (§7.2).
- [ ] **Platform flow tests:**
  - From the reconciler pod and the monitoring scraper pod, check every narrow flow in §4.3 works.
  - Check, using VyOS conntrack or the firewall log, which **source address VyOS actually sees**.
  - From an ordinary app pod, run the **negative tests** (switch SSH, iDRAC 623, router API all fail) and the **positive DNS test**.
- [ ] Optional: Renovate (GitHub App) opens PRs for chart and image updates.

**Exit:** `flux get all` is green and tracking `main`. `https://test.home.<domain>` serves a valid certificate. Flow tests pass. Gatus has 24 h of WAN uptime.

### Phase 6.5: Network reconciler apply-mode gate

**Entry:** Phase 6 complete, with dry-run diffs clean for a week.

- [ ] An explicit go/no-go to switch the VyOS and switch reconcilers to apply mode.
- [ ] Gate test: a reconciler-applied VyOS change (commit-confirm → confirm → save), then a **router reboot**: the change survives.
- [ ] Gate test: a reconciler-applied switch change goes through the full `reload after` → `write memory` → `reload cancel` → verify-none-scheduled path.

**Exit:** both reconcilers in apply mode. Gate tests recorded.

### Phase 6.6 (optional): Router Suricata, detect-only

**Entry:** Phase 6.5 complete. Run in a low-traffic window.

- [ ] Renderer support for `network/vyos/suricata.yaml` (§4.5) and the render-with-placeholders CI check, with `enabled: false` rendering **zero** container lines for Suricata/Vector.
- [ ] Baseline with Suricata **off**: Phase 3's three throughput numbers plus per-core router CPU during the test.
- [ ] PR `enabled: true` (`lite`). Reconciler applies it: commit-confirm, health checks, confirm, save.
- [ ] End-to-end test: from a trusted client, `curl http://testmynids.org/uid/index.html`. The ET "id check returned root" alert shows up in Grafana (VictoriaLogs) within a minute.
- [ ] Repeat the throughput numbers and per-core CPU with Suricata **on**. Record kernel drops.
- [ ] PR `enabled: false`. Both containers are gone and throughput matches the baseline.
- [ ] Router reboot with it enabled: it comes back enabled. With it disabled: it stays off.
- [ ] Leave it at whatever setting you choose. Expected while on the i3: **off** most of the time, `lite` when wanted.

**Exit:** on → off → on works via PRs alone. Test alert visible. On/off numbers recorded in `docs/runbooks/suricata.md`.

### Phase 7: HP Proxmox rework

**Entry:** Phases 1 and 3 complete.

- [ ] **Ansible host role:** VLAN-aware `vmbr0`, NFS exports (media only), packages, users, **PBS co-installed** on the host, and HP-local restic forget/prune timer.
- [ ] **Repartition the HDDs per §9.1:** HDD-A = backup partition + media partition, HDD-B = media. mergerfs pools only the media subdirectories, with `minfreespace` set.
- [ ] **OpenTofu** for all guests:
  - **restic rest-server** (LXC, `--append-only`, bind mount `backup=0`).
  - **Immich** (VM, docker compose in git, library on NVMe, built-in DB dumps on).
  - **HAOS** (VM, NICs on servers + iot).
  - Retire the old WireGuard VM.
  - Import or recreate the remaining existing guests.
- [ ] Nightly PBS job: all guests → the HP's PBS.
- [ ] **Immich:** one account per person. Each person's phones back up into their own account. Sharing is opt-in.

**Exit:**
- `tofu plan` shows no drift, and the Ansible run is idempotent.
- Nightly backup is green for 3 nights.
- Restore drill of one guest from the HP's PBS passes. Immich users created.

### Phase 8: Kubernetes apps

**Entry:** Phases 6–7 complete.

- [ ] **Vaultwarden**: reachable only via LAN, Tailscale or WireGuard.
- [ ] **Gitea**: mirrors of GitHub repos. Flux does **not** depend on it.
- [ ] **Jellyfin**: Intel QuickSync via i915, media over NFS from the HP.
- [ ] ***arr stack**: Sonarr, Radarr, Prowlarr, Bazarr, a download client, and Jellyseerr.
- [ ] VolSync on every stateful app. DB apps use the **dump-gated job** (§9.3). The rest use a nightly schedule. One repo per PVC.

**Exit:**
- All apps reachable at `https://<app>.home.<domain>`.
- **Restore drill** (from the HP): restore a **known recent record plus its associated file** and verify both (a Vaultwarden item with an attachment, a Gitea repo at its latest commit).
- A forced dump failure produces no backup and an alert.

### Phase 9: R720 weekly cycle and power as code

**Entry:** Phases 6–7 complete. The R720 has moved to servers/mgmt VLANs.

- [ ] `power-reconciler` CronJob plus the IPMI secret.
- [ ] R720 boot unit (§8.4): PBS pull sync, `restic copy`, `restic check`, R720-side retention, PBS verify and GC, monthly scrub, report, poweroff.
- [ ] Switch the power reconciler from dry-run to live.

**Exit (headline criterion first):**
1. **Restore from the R720 with HP staging offline.**
   - Stop the HP's PBS services and the rest-server LXC. **Leave Proxmox VE running** as the restore target.
   - Restore one guest from R720-PBS to the HP.
   - Restore one DB-backed app from the R720 restic repo, using a **temporary restore Secret** created from a workstation.
   - Verify a **known recent record plus its associated file**. For Immich, **open an original photo** from the restored VM.
2. One full **unattended** weekly cycle observed (power on → sync/copy → off).
3. `mode: on` in git keeps it up. `mode: off` shuts it down gracefully. `max_on` safety tested.
4. A VolSync backup still succeeds after HP-local retention first comes due.

### Phase 10 (optional): OpenWrt on the Orbis

**Entry:** Phase 6.5 complete (the reconciler is in apply mode).

- [ ] **Identify each unit by its label and port layout, not its current firmware.** The converted unit is RBS50 hardware → `netgear_rbs50` image. It may report an RBR50 board ID, so flash via **nmrpflash**. Record which is which in `homelab-private/inventory/hosts.yaml`.
- [ ] Flash the **genuine RBR50 first** with OpenWrt **25.12.x** (`netgear_rbr50`). Keep both RBS50s on stock until it's stable.
- [ ] Install the **watchdog** (§8.3). On the first wired AP, **drill two failure cases**:
  - a harmless change left to time out → the old config returns,
  - a reboot before confirm → the old config is restored at boot.
- [ ] Render UCI from `vlans.yaml`: SSIDs Home → trusted, Home-IoT → iot, Home-Guest → guest. 802.11r/k/v + usteer for roaming. That unit's switch port flips `ap-stock` → `ap-openwrt` **in the same change**.
- [ ] **Both RBS50s**, one at a time: preferably **run Ethernet to each**. Fallback: wireless backhaul with VLANs (802.11s + batman-adv, or WDS with VLAN-aware bridging). It's fiddly, so budget time for it.
- [ ] Revert path: nmrpflash stock firmware.

**Exit:**
- All three units on OpenWrt. Both watchdog drills passed.
- A device on Home-IoT gets a 10.10.40.x address and can't reach trusted.
- Roaming across all three units works. 24 h stable.

### Phase 11: Future

- **Wi-Fi 7 APs** on SFP+ ports (10G copper SFP+ modules + PoE injectors). Controller (UniFi/Omada) in k8s. VLAN-per-SSID/PPSK from `vlans.yaml`.
- **10G LAN client** (X520/ConnectX-3 in the HP) to verify full 8 Gbit forwarding.
- **Cloud backups:** Immich library first (~2 TB ≈ $12–14/mo on B2), then PBS S3 datastore (tech preview in PBS 4) or `restic copy` for VolSync repos.
- **UPS** + NUT (graceful shutdown of the HP and cluster, and the router last).
- **XGS-PON SFP+ stick** to replace the ONT (a WAN module swap plus small config change). **Research item:** the ONT is believed to be a Calix GP1100X. No public WAS-110/8311 guide or Brightspeed success report exists yet. Blocked on the GP1100X identity values (equipment ID, hardware/software version) and on whether Brightspeed's Calix OLT accepts a non-Calix ONU. Ask the 8311/pon.wiki community before buying. Keep the GP1100X for rollback and support calls. The serial goes in the private repo only.
- **Router CPU upgrade, i3-8100T → i7-9700T** (not the i9-9900T: hyperthreading adds little for routing, at 2–2.5× the price):
  1. Update the M720q BIOS **before** swapping (9th-gen support).
  2. Use a 90 W power adapter (i7 plus the 82599 in the riser).
  3. Watch transceiver and CPU temperatures. Sustained turbo is limited in the Tiny case.
  4. Re-run the Phase 3 throughput numbers with Suricata off, then on with `full`.
  5. PR: `profile: full`, `enabled: true` (expected to be on most of the time afterwards).
- **Dedicated low-power NAS.** Then the HP returns to compute only.
- **R720 burst compute:** reinstall as Proxmox VE + PBS and add a Talos worker VM, if wanted.
- **Registry pull-through cache**, if the GitHub-outage rehearsal shows it's worth it.
- **IPv6**, if Brightspeed starts offering it.

---

## 11. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| 82599 rejects the copper SFP+ module | No WAN | `allow_unsupported_sfp=1`. Phase 0 live-USB test |
| Copper 10G SFP+ runs hot in the M720q | Link flaps | Monitor transceiver temperature. Add airflow if needed |
| Stage B can't reach the switch | Bootstrap stalls mid-cutover | Final mgmt path set in Phase 0. LAN-only SSH test is a Phase 3 entry criterion |
| Scripted VyOS install is brittle | Bootstrap stalls | Manual fallback (§7.3). Stage A tested in a VM |
| Router and switch rendered from different revisions | Inconsistent network | Pinned SHA pair for the whole run (§7.1) |
| ISP binds the lease to the Calix MAC | No WAN at cutover | ONT power-cycle, then the Calix-MAC fallback |
| Partial rollback leaves clients stranded | No DHCP or remote access | Checkpointed cutover, unsaved switch config with a timer, commit point, Calix kept cabled |
| Switch reboots mid-verification | Healthy cutover interrupted | 45-min bounded window with countdown; automated checks first |
| Wrong config after a timeout | False confidence on retry | Compare port/VLAN assignments against the baseline and check for a Calix-era lease before retrying |
| Slate handshakes but routes only the old LAN | "Working" tunnel, no access | AllowedIPs cover both networks (Phase 0). Named-service test through the tunnel |
| Slate doesn't re-resolve the endpoint | No remote access after IP change | `wireguard_watchdog` verified in Phase 0. Interface restart fallback |
| Bad router push | Locked out of network | `commit-confirm` with auto-rollback, then `save` only after checks. Break-glass port. Apply-mode gate |
| Bad switch push | Locked out of switch | `reload after` timer. No `write memory` until verified. Serial console |
| Bad OpenWrt push or AP reboot mid-change | Locked-out AP | Persistent watchdog + boot hook. Both drills on the first AP |
| Any pod can reach management ports | Wider blast radius | Cilium cluster-wide egress policy. Negative tests from an ordinary pod |
| Cilium deny overrides DNS | Pods can't resolve | Pi-hole address excluded from the deny. Positive DNS test |
| Renderer reproduces a wrong allow rule in its own tests | Undetected hole | Hand-written firewall invariants |
| Lost USB or forgotten passphrase | Can't decrypt the repo | Offline backup age key as an extra SOPS recipient |
| Cluster compromise | Network creds + nightly backups exposed | Cluster key scoped by path. rest-server append-only. R720 copy, PBS keys and master key outside the cluster |
| Plaintext secret committed to public repo | Leak (history is forever) | pre-commit + **push protection** (prevention). CI (detection → rotate). Identifying data in the private repo |
| Encrypted secret committed to public repo by mistake | Ciphertext public forever | Public pre-commit, CI and `.gitignore` all reject `*.sops.yaml`/`*.age`/SOPS metadata. If one slips through: rotate those secrets |
| Private repo leaks (account compromise, deploy key) | Identifying data exposed; secrets still encrypted | Credentials are SOPS-encrypted even there. Deploy key is read-only. Rotate the age keys if the master key could also be affected |
| `*.example.yaml` drifts from the real secret keys | CI passes but the real render fails | Key-parity check in the renderer (§6) |
| Stale or failed DB dump | Inconsistent or old restore | Dump-gated trigger. Staleness check. Alerts |
| Append-only repo meets VolSync retention | Backups start failing | VolSync retention disabled. HP-local forget/prune. Verified after the first retention cycle |
| rsync of a live restic repo | Inconsistent copy | Replaced by `restic copy` into independent repos + `restic check` |
| GitHub/ghcr outage during rebuild | GitOps pending | Accepted, with the scope documented (§7.5) and measured in the Phase 2 rehearsal |
| Mini PC disk dies | Node down | etcd tolerates one node loss. VolSync restore. Talos node rebuilt from git |
| HP unavailable | Newest independent backup up to 7 days old | Accepted. The R720 is the independent copy |
| HP backup partition dies | Lose ≤ 1 week of backup history | Accepted. Media is disposable |
| All backups on-site until cloud | Fire/theft loses photos | Immich to cloud is the first cloud task |
| R720 fails to power off | Wasted power | `max_on` safety soft-off via IPMI. Status in Gatus |
| Cluster down | No reconcilers | Same `tools/` scripts run from a workstation. Devices keep their last config |
| Converted RBS50 flashed with the wrong image | Wrong port mapping or unbootable unit | Choose the image by physical label, flash via nmrpflash, keep stock firmware for revert |
| VLANs over wireless mesh backhaul | Fiddly, unstable | Prefer Ethernet backhaul to the RBS50s |
| VyOS rolling regressions | Router bugs | Pinned known-good build. Upgrade deliberately, validated in a VM first |
| Suricata capture eats router CPU | Lower forwarding throughput | Off by default on the i3. `lite` profile with BPF filter and `cpu-quota`. CPU and kernel-drop alerts. One-line PR to turn it off. On/off numbers recorded |
| Suricata parses hostile traffic with raw-socket access on the router | Router compromise via a Suricata bug | Detect-only, digest-pinned image with Renovate updates, drops privileges after opening sockets, off when not wanted |
| Suricata image unavailable when enabling | Toggle fails | Reconciler pulls before commit and aborts cleanly. Not needed for bootstrap (default off) |

---

## 12. Open items to confirm during execution

| Item | Resolved in |
|---|---|
| Router interface names (`eth0/1/2`) | Phase 0 live-USB test |
| `reload after` / `reload cancel` / show-scheduled-reload syntax on 08.0.30 | Phase 0 switch baseline |
| Slate AX: endpoint type, AllowedIPs, DNS, whether `wireguard_watchdog` is available | Phase 0 |
| Whether the old WireGuard setup serves DNS at its tunnel address | Phase 0 |
| Backup partition size on HDD-A | Phase 0 Proxmox inventory |
| R720 drive counts per size and boot device | Phase 0 |
| What else lives on the Proxmox host besides WireGuard; which Calix port forwards carry over | Phase 0 |
| Which Orbi is the converted RBS50; which units can be wired | Before Phase 10 |
| Full image inventory and how far bootstrap gets without GitHub/ghcr | Phase 2 rehearsal |
| VolSync behavior with retention disabled on the pinned version | Phase 8 |
| ~~VyOS container syntax and image-pull behaviour on the pinned build~~ | **Resolved in the VM:** tag@digest images pull and commit; NTP admits one IPv4 listen-address; router output needs zone policy; container MACs must be pinned for idempotency |
| How FastIron 08.0.30 shows the default VLAN after `default-vlan-id 999` (its name in running-config), so the rendered config diffs cleanly | Phase 0 switch baseline |
| `ip ssh pub-key-file` import path on 08.0.30 (TFTP or other) | Phase 0 switch baseline |
| Source and pin for an HTTPS-capable `ipxe.efi` in the router's TFTP directory | Phase 5 |
| Whether Cilium sees the Talos link alias (`lan0`) as an interface name; until confirmed, the L2 announcement policy matches `^(en\|eth).*` | Phase 6 |
| ~~Stage A: apply the rendered `set` commands in the live session, then `install image` copying the running config~~ | **Resolved in the VM (D34):** works; the installer's password and console rewrites must be disabled for the installed config to equal the render |
| The `EFI/debian/grub.cfg` fix on the M720q firmware (NVMe boot with the stick still in) | Phase 3, first boot from NVMe |
| Whether reloading ixgbe in the pre-config boot script keeps the interface names on the M720q (VyOS names interfaces after that script runs) | Phase 3, first boot from NVMe |
| Tailscale after a failed start: VyOS's unit hits systemd's start limit and stays `failed` (seen in the VM with a placeholder key). Check whether a boot before WAN is up does the same with the real key; if so, render `restart` / add a reconciler health check that restarts it | Phase 3 |
| Offline router images: a `podman save`/`load` round trip loses the registry digest the config pins; Stage B pulls over WAN for now | Phase 2 rehearsal |
| VyOS container `cpu-quota`/capabilities syntax and image-pull behavior on the pinned rolling build | Phase 2 VM rehearsal |
| Whether AF_PACKET on the 82599 LAN NIC reports VLAN IDs with hardware VLAN stripping on | Phase 6.6 |
| GP1100X identity values and community reports for Calix OLTs | Before buying an XGS-PON stick (Phase 11) |

---

## 13. Revision history

| Version | Date | Change |
|---|---|---|
| v1 | 2026-11-27 | Initial plan |
| v2 | 2026-11-28 | Two rounds of external LLM review, consensus reached. Changes: final switch mgmt path set in Phase 0 + LAN-only SSH entry test; narrow platform flows, router-local policy and Cilium egress policy with negative/DNS tests; hand-written firewall invariants; checkpointed cutover with commit point and 45-min bounded switch window with baseline proof; Slate AX AllowedIPs/DNS/re-resolution prep and a named-service tunnel test; `ap-stock`/`ap-openwrt` port roles; pinned SHA pair + pinned-first Flux handoff; recovery scope; GitHub/ghcr outage rehearsal; `restic copy` replacing rsync; restore drills with HP staging offline (record + file, Immich photo); dedicated HDD-A backup partition; PBS co-installed on the HP host; append-only rest-server, one repo per PVC, HP-local forget/prune; dump-gated DB backups; split cluster/master keys + credential-holder table; push protection; VyOS `save` after confirm; apply-mode gate with reboot test; reboot-safe OpenWrt watchdog; three-number throughput reporting |
| v2.1 | 2026-11-28 | Calix retirement made explicit: fallback only until the commit point, unplugged at commit, optional 7-day shelf soak, then removed |
| v2.2 | 2026-11-29 | D28: Suricata detect-only on the router as a git toggle (default off, `lite`/`full` profiles, §4.5, Phase 6.6). VictoriaLogs added. i7-9700T upgrade path (Phase 11). GP1100X XGS-PON research item |
| v2.5 | 2026-11-29 | Stage A/B router step built and VM-tested (D34): stock ISO + HOMELAB partition, encrypted pre-built render, unattended installer; router apply path, switch planner, vlan-probe, Renovate. D3 now covers the installed system |
| v2.4 | 2026-11-29 | Implementation pass: network renderers, independent firewall-invariant checker, VyOS VM validation, Talos (D30), Flux tree, power reconciler, Phase 0 runbook and tooling. D30-D33 come from what the VM and tooling surfaced |
| v2.3 | 2026-11-29 | D29: all encrypted secrets moved to `homelab-private` (mirrored paths); public repo holds `*.example.yaml` placeholders and rejects SOPS/age files; Flux `secrets` Kustomization from the private repo; key-parity check |
