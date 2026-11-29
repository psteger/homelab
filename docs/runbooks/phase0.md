# Phase 0 runbook: preparation and inventory

Hands-on steps for PLAN.md Phase 0, in a sensible order. Everything identifying goes in
`homelab-private`; anything secret is SOPS/age-encrypted there. `PRIV=~/source/homelab-private`.

Already done: repos, push protection (public), age keys, `.sops.yaml`, pre-commit.

## 1. Domain and Cloudflare token

1. Buy the domain in Cloudflare Registrar.
2. Cloudflare → My Profile → API Tokens → *Create token* → template **Edit zone DNS**,
   zone resources = only this zone.
3. `tools/with-master-key.sh sops edit $PRIV/network/vyos/secrets.sops.yaml` → set `cloudflare_api_token`.
4. Set `domain:` in `$PRIV/network/overrides.yaml` (copy the shape from
   `network/overrides.example.yaml` if the file doesn't exist yet).

## 2. Calix inventory (it's the live router until cutover)

From its web UI (192.168.1.1), record:

| What | Where it goes |
|---|---|
| Port forwards | `$PRIV/network/overrides.yaml` → `port_forwards:` (targets must move to the servers VLAN) |
| DHCP reservations you care about | `$PRIV/inventory/hosts.yaml` (shape: `inventory/hosts.example.yaml`) |
| WAN MAC | `$PRIV/network/overrides.yaml` → a **commented** `# wan: { mac: ... }` (fallback only) |
| Where the status page shows the WAN IP | a note in `$PRIV/inventory/notes.md` (needed for rollback) |

## 3. Slate AX (GL-AXT1800)

1. In its WireGuard client: record endpoint, AllowedIPs, DNS → `$PRIV/inventory/notes.md`.
2. If the endpoint is a raw IP: create `vpn.<domain>` (A record, 60 s TTL) at the current
   IP, switch the Slate to the hostname.
3. Add `10.10.0.0/16` to AllowedIPs next to `192.168.1.0/24`.
4. Check `wireguard_watchdog` is in its cron (`crontab -l` over SSH). If not, add
   `* * * * * /usr/bin/wireguard_watchdog`. Test: change the DNS record, wait, confirm the
   tunnel follows.
5. Put its public key in `$PRIV/network/overrides.yaml` → `wireguard.peers.slate-ax`.

## 4. Proxmox inventory (one command)

```sh
cd ~/source/homelab
tools/inventory/proxmox-dump.sh root@<hp-ip>
git -C $PRIV add inventory-dumps && git -C $PRIV commit -m "Proxmox inventory" && git -C $PRIV push
```

It prints a plaintext summary (guests, storage, what's on each disk) and writes an
age-encrypted tarball. Check in the summary that **only media** lives on the HDDs.

Then copy the **old WireGuard server private key** into the router secrets
(it's in the dump under `etc/wireguard/`, or read it on the VM):
`tools/with-master-key.sh sops edit $PRIV/network/vyos/secrets.sops.yaml` → `wireguard_private_key`.
Also set `wireguard.address` in `overrides.yaml` to the old server tunnel address.

## 5. R720

- Update iDRAC, BIOS and Lifecycle Controller. Change the iDRAC password.
- iDRAC → Network → **IPMI over LAN: enabled**.
- Crossflash the PERC H710 to IT mode (or fit an HBA).
- BIOS: AC power recovery **off**.
- Record drive sizes/counts and the boot device in `$PRIV/inventory/notes.md`.
- iDRAC MAC → `$PRIV/inventory/hosts.yaml` as `r720-idrac` (vlan: mgmt).
- IPMI user/password → `tools/with-master-key.sh sops edit $PRIV/power/secrets.sops.yaml` (`ipmi_user`, `ipmi_password`; the file already exists with TODOs).

## 6. Switch baseline (serial console, ~5 min LAN outage for the reboot)

Console: 9600 8N1. Log the session to a file so the capture is easy:
`screen -L -Logfile icx.log /dev/ttyUSB0 9600`

1. `show version`: confirm the **router image** and **08.0.30** (update first if not).
2. **Capture the pre-cutover config:** `skip-page-display` then `show running-config`.
   Encrypt the log straight into the private repo, then delete the plaintext:
   ```sh
   age -a -R $PRIV/recipients/recovery.txt -o $PRIV/inventory-dumps/icx-pre-cutover.txt.age icx.log && shred -u icx.log
   ```
3. Paste the baseline: `uv run homelab render switch-baseline --examples`
   (10.10.10.2 on VLAN 10 tagged on 1/3/1; VLAN 1 keeps serving the Calix LAN).
4. SSH key: put your workstation's public key in a file on a TFTP server reachable from the
   switch's current IP, then `ip ssh pub-key-file tftp <tftp-ip> <file>`.
   (`sudo dnf install tftp-server`, files in `/var/lib/tftpboot`.)
   Confirm `ssh` with the key works from the old LAN, then `ip ssh password-authentication no`.
5. Confirm these commands exist on this firmware and note their exact output:
   `reload after 00:10:00`, the command that shows a scheduled reload, `reload cancel`.
6. `write memory`, then `reload` once and confirm the config survived.
7. Record the **real port map**: which port each device is cabled to. Edit `ports:` in
   `network/switch/icx6610.yaml` (public, non-identifying) and run
   `uv run homelab render switch --examples` to see the result.

## 7. Mini PCs (×3)

BIOS: boot order **NVMe → UEFI PXE**, power on after AC loss, Wake-on-LAN on, Secure Boot off.
Record each NIC MAC → `$PRIV/inventory/hosts.yaml` as `talos-1/2/3` (vlan: servers).

## 8. M720q live-USB test (~10 min WAN outage)

1. BIOS: AC power recovery on.
2. Write the pinned ISO to a spare USB stick
   (`bootstrap/usb/vyos.lock` has the URL and sha256; `sudo dd if=<iso> of=/dev/sdX bs=4M conv=fsync`).
3. Boot it, log in `vyos`/`vyos`. Move the ONT cable to the SFP+ module.
4. ```
   show interfaces
   sudo dmesg | grep -i -E 'ixgbe|sfp'
   ```
   If the module is rejected: `sudo modprobe -r ixgbe && sudo modprobe ixgbe allow_unsupported_sfp=1`.
5. ```
   configure
   set interfaces ethernet ethX address dhcp
   commit
   exit
   show interfaces ethernet ethX
   sudo ethtool -m ethX | grep -i temp
   ```
   Confirm a **public** IP lease.
6. Record which `ethN` is SFP+ #1 (WAN), SFP+ #2 (LAN) and the onboard port. If they aren't
   eth1/eth2/eth0, edit `interfaces:` in `network/vyos/values.yaml`.
7. Move the ONT cable back to the Calix.

## 9. Remaining secrets

- **Tailscale auth key:** admin console → Settings → Keys → *Generate auth key*
  (reusable: no; pre-approved: yes; tag: `tag:router`).
  `tools/with-master-key.sh sops edit $PRIV/network/vyos/secrets.sops.yaml` → `tailscale_authkey`.

## 10. Check

Anything that decrypts secrets runs under `tools/with-master-key.sh` (one passphrase prompt,
key held in tmpfs only for that command). `sops edit` works the same way:
`tools/with-master-key.sh sops edit $PRIV/network/vyos/secrets.sops.yaml`.

```sh
cd ~/source/homelab
uv run homelab check parity                                  # no key needed: keys only
tools/with-master-key.sh uv run homelab check all            # real render + firewall invariants; lists any TODO left
tools/with-master-key.sh uv run --group dev python tools/vyos-vm-test.py --private $PRIV   # real config committed in a VM
```
