#!/usr/bin/env bash
# tools/age-keygen.sh: create, re-wrap and rotate the homelab age identities (PLAN.md §5, D13, D29).
#
# RUN IT YOURSELF, IN A REAL TERMINAL. Do not run it through an AI assistant's
# shell (for example Claude Code's `!` prefix): passphrases and the backup key
# are typed or shown there, and that output ends up in the conversation transcript.
#
# Usage:
#   tools/age-keygen.sh [--out DIR] [--private-repo PATH]                       create all three keys
#   tools/age-keygen.sh --change-passphrase [--out DIR]                          new passphrase, same master key
#   tools/age-keygen.sh --rotate master|cluster --private-repo PATH [--out DIR]  replace a key, re-encrypt the repo
#
#   --out DIR            the encrypted key files
#                        (default: bootstrap/usb/secrets/age/, git-ignored, copied onto the USB by `make usb`)
#   --private-repo PATH  a homelab-private checkout (writes .sops.yaml + recipients/ on create;
#                        re-encrypted in place on rotate)
#
# Create (default mode) produces:
#   DIR/master.key.age     master identity, encrypted with a passphrase you choose (age -p)
#   DIR/cluster.key.age    cluster identity, encrypted to the master and backup recipients
#   DIR/recipients-*.txt   public keys only (not secret)
#   PATH/.sops.yaml        path → recipient rules (if --private-repo is given; otherwise printed)
#   PATH/recipients/       public-key files for `age -R` (if --private-repo is given)
#   The offline backup identity is shown once so you can copy it to paper and your password
#   manager, and you type it back to prove the copy is right. It's never written to disk.
#   The script refuses to overwrite any existing output.
#
# --change-passphrase re-encrypts master.key.age with a new passphrase. The key itself
#   doesn't change, so nothing else needs updating except every copy of master.key.age.
#   Old copies still open with the old passphrase. If the old passphrase OR an old copy
#   may have been exposed, use --rotate master instead.
#
# --rotate master|cluster generates a new key and replaces the old one everywhere:
#   cluster.key.age, .sops.yaml, recipients/, and every *.sops.* and *.age file in the private
#   repo (sops updatekeys + a new data key via sops rotate). homelab-private must have a
#   clean working tree; on any failure it's restored with `git checkout`. Review and commit
#   the result yourself. History still holds old ciphertext the old key can open: if the
#   old key was exposed, also change the credentials themselves.
#
# All plaintext keys live only in a tmpfs directory that's shredded on exit.
set -euo pipefail
umask 077

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OUT_DIR="$REPO_ROOT/bootstrap/usb/secrets/age"
PRIVATE_REPO=""
MODE=create
ROTATE_WHAT=""

die() { echo "error: $*" >&2; exit 1; }
banner() { printf '\n==== %s ====\n\n' "$*"; }
usage() { sed -n '2,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT_DIR="${2:?--out needs a directory}"; shift 2 ;;
    --private-repo) PRIVATE_REPO="${2:?--private-repo needs a path}"; shift 2 ;;
    --change-passphrase) MODE=change-passphrase; shift ;;
    --rotate) MODE=rotate; ROTATE_WHAT="${2:?--rotate needs master or cluster}"; shift 2 ;;
    -h | --help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 1 ;;
  esac
done
[[ "$MODE" != rotate || "$ROTATE_WHAT" == master || "$ROTATE_WHAT" == cluster ]] ||
  die "--rotate takes 'master' or 'cluster' (rotating the backup key isn't supported: generate a new set instead)"
[[ "$MODE" != rotate || -n "$PRIVATE_REPO" ]] || die "--rotate needs --private-repo PATH"

# --- Preconditions -----------------------------------------------------------
NEED=(age age-keygen shred)
[[ "$MODE" == rotate ]] && NEED+=(sops git)
for c in "${NEED[@]}"; do
  command -v "$c" >/dev/null || die "'$c' not found (sudo dnf install age sops git coreutils)"
done
[[ -t 0 && -t 1 ]] || die "needs an interactive terminal. Run it yourself, not through an assistant's shell or a pipe."

TMPBASE=""
for d in "${XDG_RUNTIME_DIR:-}" /dev/shm; do
  if [[ -n "$d" && -d "$d" && -w "$d" && "$(stat -f -c %T "$d")" == tmpfs ]]; then TMPBASE="$d"; break; fi
done
[[ -n "$TMPBASE" ]] || die "no writable tmpfs found (\$XDG_RUNTIME_DIR or /dev/shm); refusing to put plaintext keys on disk"

if [[ -n "$PRIVATE_REPO" ]]; then
  [[ -d "$PRIVATE_REPO/.git" ]] || die "$PRIVATE_REPO is not a git checkout"
  PRIVATE_REPO=$(cd "$PRIVATE_REPO" && pwd)
fi

# --- Workspace and cleanup ---------------------------------------------------
WORK=$(mktemp -d -p "$TMPBASE" homelab-age.XXXXXXXX)
CREATED=()       # files removed if the run doesn't finish
RESTORE_REPO=0   # 1 = `git checkout` the private repo if the run doesn't finish
SUCCESS=0
cleanup() {
  if [[ -d "${WORK:-}" ]]; then
    find "$WORK" -type f -exec shred -u {} + 2>/dev/null || true
    rm -rf "$WORK"
  fi
  if [[ "$SUCCESS" -ne 1 ]]; then
    if [[ ${#CREATED[@]} -gt 0 ]]; then
      echo "Removing partial output: ${CREATED[*]}" >&2
      rm -f "${CREATED[@]}"
    fi
    if [[ "$RESTORE_REPO" -eq 1 ]]; then
      echo "Restoring $PRIVATE_REPO to its last commit (it was clean when the run started)." >&2
      git -C "$PRIVATE_REPO" checkout -q -- . || true
    fi
  fi
}
trap cleanup EXIT
trap 'echo; echo "aborted" >&2; exit 130' INT TERM HUP

declare -A PUB
NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# --- Shared helpers ----------------------------------------------------------

# Encrypt a key file with a new passphrase, then make the user prove it decrypts.
# $1 = plaintext key file, $2 = output path
encrypt_with_passphrase() {
  local key="$1" out="$2" ok=0
  cat <<'EOF'
You'll type this passphrase every time you boot from the USB stick.
Use a long passphrase you will remember (several random words works well).
If you forget it, the offline backup key is the only way back in.
EOF
  echo
  age -p -a -o "$out" "$key"
  CREATED+=("$out")
  echo
  echo "Now decrypt it once with the NEW passphrase to prove it works."
  for _ in 1 2 3; do
    if age -d "$out" | cmp -s - "$key"; then ok=1; break; fi
    echo "That didn't decrypt the master key. Try again."
  done
  [[ "$ok" -eq 1 ]] || die "could not verify the new passphrase. Nothing was changed; run the script again."
  echo "New passphrase verified."
}

# Decrypt the existing master key into $WORK/master.old.key (asks for the current passphrase).
unlock_master() {
  [[ -f "$OUT_DIR/master.key.age" ]] || die "$OUT_DIR/master.key.age not found"
  echo "Enter your CURRENT master passphrase."
  local ok=0
  for _ in 1 2 3; do
    if age -d -o "$WORK/master.old.key" "$OUT_DIR/master.key.age"; then ok=1; break; fi
    echo "Wrong passphrase. Try again."
  done
  [[ "$ok" -eq 1 ]] || die "couldn't unlock the master key"
  grep -q '^AGE-SECRET-KEY-[1]' "$WORK/master.old.key" || die "master.key.age didn't contain an age identity"
}

write_recipients() { # $1=file, rest=key names
  local f="$1"; shift
  { echo "# homelab age recipients ($*), generated $NOW. Public keys only."
    for k in "$@"; do echo "# $k"; echo "${PUB[$k]}"; done; } >"$f"
  chmod 0644 "$f"
}

# Read a public key by name ("# name" line followed by the key) from a recipients file.
read_recipient() { awk -v n="# $2" '$0 == n { getline; print; exit }' "$1"; }

# --- Mode: create ------------------------------------------------------------
do_create() {
  local outputs=("$OUT_DIR/master.key.age" "$OUT_DIR/cluster.key.age" "$OUT_DIR/recipients-all.txt" "$OUT_DIR/recipients-recovery.txt")
  [[ -n "$PRIVATE_REPO" ]] && outputs+=("$PRIVATE_REPO/.sops.yaml" "$PRIVATE_REPO/recipients/all.txt" "$PRIVATE_REPO/recipients/recovery.txt")
  local f
  for f in "${outputs[@]}"; do
    [[ ! -e "$f" ]] || die "$f already exists. Refusing to overwrite a possibly real key. To change the passphrase use --change-passphrase; to replace a key use --rotate."
  done
  mkdir -p "$OUT_DIR"

  local k
  for k in master cluster backup; do
    age-keygen -o "$WORK/$k.key" 2>/dev/null
    PUB[$k]=$(age-keygen -y "$WORK/$k.key")
  done

  banner "Step 1/4: master key passphrase"
  encrypt_with_passphrase "$WORK/master.key" "$OUT_DIR/master.key.age"

  banner "Step 2/4: cluster key"
  age -a -r "${PUB[master]}" -r "${PUB[backup]}" -o "$OUT_DIR/cluster.key.age" "$WORK/cluster.key"
  CREATED+=("$OUT_DIR/cluster.key.age")
  age -d -i "$WORK/master.key" "$OUT_DIR/cluster.key.age" | cmp -s - "$WORK/cluster.key" || die "cluster key doesn't decrypt with the master key"
  age -d -i "$WORK/backup.key" "$OUT_DIR/cluster.key.age" | cmp -s - "$WORK/cluster.key" || die "cluster key doesn't decrypt with the backup key"
  echo "Cluster key encrypted to the master and backup keys, and verified with both."

  show_backup_key

  banner "Step 4/4: public keys and .sops.yaml"
  write_recipients "$OUT_DIR/recipients-all.txt" cluster master backup
  CREATED+=("$OUT_DIR/recipients-all.txt")
  write_recipients "$OUT_DIR/recipients-recovery.txt" master backup
  CREATED+=("$OUT_DIR/recipients-recovery.txt")

  gen_sops_yaml >"$WORK/sops.yaml"
  selftest_sops_yaml "$WORK/sops.yaml"

  if [[ -n "$PRIVATE_REPO" ]]; then
    cp "$WORK/sops.yaml" "$PRIVATE_REPO/.sops.yaml"
    chmod 0644 "$PRIVATE_REPO/.sops.yaml"
    CREATED+=("$PRIVATE_REPO/.sops.yaml")
    mkdir -p "$PRIVATE_REPO/recipients"
    install -m 0644 "$OUT_DIR/recipients-all.txt" "$PRIVATE_REPO/recipients/all.txt"
    CREATED+=("$PRIVATE_REPO/recipients/all.txt")
    install -m 0644 "$OUT_DIR/recipients-recovery.txt" "$PRIVATE_REPO/recipients/recovery.txt"
    CREATED+=("$PRIVATE_REPO/recipients/recovery.txt")
    echo "Wrote $PRIVATE_REPO/.sops.yaml and $PRIVATE_REPO/recipients/{all,recovery}.txt"
  else
    echo "Put this in homelab-private/.sops.yaml:"
    echo
    cat "$WORK/sops.yaml"
  fi

  SUCCESS=1
  banner "Done"
  cat <<EOF
Encrypted keys and public recipients are in:
  $OUT_DIR

Next steps:
  1. Keep the paper copy of the backup key somewhere safe and offline.
  2. Commit the new .sops.yaml and recipients/ in homelab-private (they hold public keys only).
  3. Build the USB (make -C bootstrap/usb usb) so master.key.age and cluster.key.age land on it.
  4. Also keep a copy of master.key.age off the USB (it's passphrase-encrypted, so a second
     USB stick or your password manager is fine).
  5. For raw files (not YAML/JSON), encrypt with:  age -a -R <recipients file> -o FILE.age FILE
     using recipients-recovery.txt unless the cluster needs the file.
EOF
}

show_backup_key() {
  local secret_line verified=0 qr typed again
  secret_line=$(grep -E '^AGE-SECRET-KEY-[1]' "$WORK/backup.key")
  clear_screen() { printf '\033[3J\033[H\033[2J'; }
  while [[ "$verified" -ne 1 ]]; do
    clear_screen
    banner "Step 3/4: offline backup key"
    cat <<'EOF'
Copy this onto PAPER and into your PASSWORD MANAGER, exactly as shown.
It decrypts everything, and it's your way back if the USB stick or the
passphrase is lost. It is not saved anywhere and won't be shown again.
EOF
    echo
    echo "  public key : ${PUB[backup]}"
    echo "  SECRET KEY : $secret_line"
    echo
    if command -v qrencode >/dev/null; then
      read -r -p "Also show it as a QR code (to photograph into a password manager)? [y/N] " qr
      [[ "$qr" =~ ^[Yy] ]] && qrencode -t ansiutf8 "$secret_line"
    fi
    read -r -p "Press Enter once it's recorded in both places... " _
    clear_screen
    banner "Step 3/4: verify your copy"
    for _ in 1 2 3; do
      read -r -s -p "Type or paste the SECRET KEY from your copy (input hidden): " typed
      echo
      typed=$(printf '%s' "$typed" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')
      if [[ "$typed" == "$secret_line" ]]; then verified=1; break; fi
      echo "Doesn't match. Check for confused characters (0/O, 1/I/L, 5/S, 8/B)."
    done
    typed=""
    if [[ "$verified" -ne 1 ]]; then
      read -r -p "Show the key again? [Y/n] " again
      [[ "$again" =~ ^[Nn] ]] && die "backup key not verified. Nothing was kept; run the script again."
    fi
  done
  echo "Backup key copy verified."
}

CLUSTER_PATHS='(^|/)(kubernetes|network|power|talos|inventory|people)/'
gen_sops_yaml() {
  local all="${PUB[cluster]},${PUB[master]},${PUB[backup]}" recovery="${PUB[master]},${PUB[backup]}"
  cat <<EOF
# Generated by homelab/tools/age-keygen.sh at $NOW. Policy: PLAN.md §5 and D29.
# Recipients:
#   cluster ${PUB[cluster]}
#   master  ${PUB[master]}
#   backup  ${PUB[backup]}
# The first matching rule wins.
creation_rules:
  # Kubernetes Secret manifests: encrypt only data/stringData, so names stay readable.
  - path_regex: (^|/)kubernetes/secrets/.+\.sops\.ya?ml$
    encrypted_regex: ^(data|stringData)$
    age: $all

  # Paths the cluster runs or renders from: cluster + master + backup.
  - path_regex: ${CLUSTER_PATHS}.+\.sops\.(ya?ml|json)$
    age: $all

  # Everything else (proxmox/, pbs/, recovery/, inventory-dumps/, ...): recovery-only, never the cluster.
  - path_regex: .*
    age: $recovery
EOF
}

# Encrypt sample files with sops against a .sops.yaml and check the recipient counts.
selftest_sops_yaml() {
  local cfg="$1"
  if ! command -v sops >/dev/null; then
    echo "(sops not installed: skipped the .sops.yaml self-test)"
    return
  fi
  local T="$WORK/selftest"
  rm -rf "$T"; mkdir -p "$T"
  cp "$cfg" "$T/.sops.yaml"
  check_rule() { # $1=path  $2=expected recipient count  $3=k8s Secret?
    local p="$1" want="$2" out n
    mkdir -p "$T/$(dirname "$p")"
    if [[ "${3:-}" == k8s ]]; then
      printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: selftest\nstringData:\n  k: v\n' >"$T/$p"
    else
      printf 'k: v\n' >"$T/$p"
    fi
    out=$(cd "$T" && sops encrypt "$p") || die "self-test: sops couldn't encrypt $p"
    n=$(grep -c 'recipient: age1' <<<"$out" || true)
    [[ "$n" -eq "$want" ]] || die "self-test: $p got $n recipients, expected $want"
    if [[ "${3:-}" == k8s ]]; then
      # sops re-indents its output, so allow any indentation.
      grep -q '^[[:space:]]\+name: selftest$' <<<"$out" || die "self-test: Secret metadata got encrypted"
      grep -q '^[[:space:]]\+k: ENC\[' <<<"$out" || die "self-test: Secret stringData not encrypted"
    fi
    echo "  ok  $p → $want recipients"
  }
  echo "Self-testing .sops.yaml rules with sops:"
  check_rule kubernetes/secrets/default/app.sops.yaml 3 k8s
  check_rule network/vyos/secrets.sops.yaml 3
  check_rule talos/talsecret.sops.yaml 3
  check_rule power/secrets.sops.yaml 3
  check_rule recovery/pbs.sops.yaml 2
  check_rule proxmox/root.sops.yaml 2
  check_rule inventory-dumps/calix.sops.yaml 2
  echo
}

# --- Mode: change passphrase -------------------------------------------------
do_change_passphrase() {
  banner "Change master passphrase"
  unlock_master
  echo
  echo "Now choose the NEW passphrase."
  encrypt_with_passphrase "$WORK/master.old.key" "$OUT_DIR/master.key.age.new"
  mv -f "$OUT_DIR/master.key.age.new" "$OUT_DIR/master.key.age"
  CREATED=()
  SUCCESS=1
  banner "Done"
  cat <<EOF
$OUT_DIR/master.key.age now uses the new passphrase. The key itself is unchanged,
so .sops.yaml, cluster.key.age and every encrypted file stay as they are.

Now replace EVERY other copy of master.key.age (the USB stick: make -C bootstrap/usb usb-refresh
or copy the file; the off-USB copy). Old copies still open with the old passphrase.
If the old passphrase or an old copy may have been exposed, run --rotate master instead.
EOF
}

# --- Mode: rotate ------------------------------------------------------------
do_rotate() {
  local what="$ROTATE_WHAT" f
  banner "Rotate the $what key"
  for f in "$OUT_DIR/master.key.age" "$OUT_DIR/cluster.key.age" "$OUT_DIR/recipients-all.txt" "$PRIVATE_REPO/.sops.yaml"; do
    [[ -f "$f" ]] || die "$f not found"
  done
  [[ -z "$(git -C "$PRIVATE_REPO" status --porcelain)" ]] ||
    die "$PRIVATE_REPO has uncommitted changes or untracked files. Commit or stash them first, so a failed rotation can be undone cleanly."

  unlock_master
  PUB[master]=$(age-keygen -y "$WORK/master.old.key")
  age -d -i "$WORK/master.old.key" -o "$WORK/cluster.old.key" "$OUT_DIR/cluster.key.age"
  PUB[cluster]=$(age-keygen -y "$WORK/cluster.old.key")
  PUB[backup]=$(read_recipient "$OUT_DIR/recipients-all.txt" backup)
  [[ "${PUB[backup]}" == age1* ]] || die "couldn't read the backup public key from $OUT_DIR/recipients-all.txt"
  grep -qF "${PUB[$what]}" "$PRIVATE_REPO/.sops.yaml" ||
    die "the current $what public key isn't in $PRIVATE_REPO/.sops.yaml. Is this the right repo and key set?"

  local old_pub="${PUB[$what]}" new_key="$WORK/$what.new.key"
  age-keygen -o "$new_key" 2>/dev/null
  PUB[$what]=$(age-keygen -y "$new_key")
  local master_key cluster_key
  if [[ "$what" == master ]]; then master_key="$new_key"; cluster_key="$WORK/cluster.old.key"
  else master_key="$WORK/master.old.key"; cluster_key="$new_key"; fi

  # 1. New key files, written as *.new and moved into place only at the end.
  if [[ "$what" == master ]]; then
    banner "Passphrase for the NEW master key"
    encrypt_with_passphrase "$master_key" "$OUT_DIR/master.key.age.new"
  fi
  age -a -r "${PUB[master]}" -r "${PUB[backup]}" -o "$OUT_DIR/cluster.key.age.new" "$cluster_key"
  CREATED+=("$OUT_DIR/cluster.key.age.new")
  age -d -i "$master_key" "$OUT_DIR/cluster.key.age.new" | cmp -s - "$cluster_key" || die "new cluster.key.age doesn't decrypt with the master key"

  # 2. Private repo: .sops.yaml, recipients, then every encrypted file.
  RESTORE_REPO=1
  local esc_old esc_new
  esc_old=$(printf '%s' "$old_pub" | sed 's/[]\/$*.^[]/\\&/g')
  esc_new=$(printf '%s' "${PUB[$what]}" | sed 's/[\/&]/\\&/g')
  sed -i "s/$esc_old/$esc_new/g; 1a # Rotated the $what key at $NOW." "$PRIVATE_REPO/.sops.yaml"
  grep -qF "$old_pub" "$PRIVATE_REPO/.sops.yaml" && die "old $what key still present in .sops.yaml"
  selftest_sops_yaml "$PRIVATE_REPO/.sops.yaml"
  mkdir -p "$PRIVATE_REPO/recipients"
  write_recipients "$PRIVATE_REPO/recipients/all.txt" cluster master backup
  write_recipients "$PRIVATE_REPO/recipients/recovery.txt" master backup

  # sops needs an identity that can open every file: the old master key (a recipient of
  # everything) plus the new key, so updatekeys/rotate work in any order.
  cat "$WORK/master.old.key" "$new_key" >"$WORK/sops-identities.txt"
  export SOPS_AGE_KEY_FILE="$WORK/sops-identities.txt"
  local n_sops=0 n_rot=0 n_age=0 before after
  while IFS= read -r -d '' f; do
    [[ "$f" == .sops.yaml ]] && continue
    n_sops=$((n_sops + 1))
    before=$(sha256sum "$PRIVATE_REPO/$f")
    (cd "$PRIVATE_REPO" && sops updatekeys -y "$f" >/dev/null 2>&1) || die "sops updatekeys failed on $f"
    after=$(sha256sum "$PRIVATE_REPO/$f")
    if [[ "$before" != "$after" || "$what" == master ]]; then
      # New data key, so the old key can't open the new version even though it opened the old one.
      (cd "$PRIVATE_REPO" && sops rotate -i "$f" >/dev/null 2>&1) || die "sops rotate failed on $f"
      n_rot=$((n_rot + 1))
    fi
    echo "  ok  $f"
  done < <(git -C "$PRIVATE_REPO" ls-files -z -- '*.sops.yaml' '*.sops.yml' '*.sops.json')

  # Raw age files: re-encrypt to the recipient set their path implies.
  local rset
  while IFS= read -r -d '' f; do
    rset=recovery
    [[ "$f" =~ $CLUSTER_PATHS ]] && rset=all
    [[ "$what" == cluster && "$rset" == recovery ]] && continue   # cluster key never had these
    age -d -i "$WORK/master.old.key" -o "$WORK/raw.tmp" "$PRIVATE_REPO/$f" || die "couldn't decrypt $f with the master key"
    age -a -R "$PRIVATE_REPO/recipients/$rset.txt" -o "$PRIVATE_REPO/$f" "$WORK/raw.tmp"
    shred -u "$WORK/raw.tmp"
    n_age=$((n_age + 1))
    echo "  ok  $f ($rset)"
  done < <(git -C "$PRIVATE_REPO" ls-files -z -- '*.age')

  # 3. Verify: every file opens with the new master key alone, cluster-path files also with
  #    the cluster key alone, and nothing in the repo still names the old key.
  echo "Verifying every re-encrypted file with the new keys:"
  while IFS= read -r -d '' f; do
    [[ "$f" == .sops.yaml ]] && continue
    case "$f" in
      *.age) age -d -i "$master_key" "$PRIVATE_REPO/$f" >/dev/null || die "verify: $f doesn't open with the master key" ;;
      *) (cd "$PRIVATE_REPO" && SOPS_AGE_KEY_FILE="$master_key" sops decrypt "$f" >/dev/null 2>&1) || die "verify: $f doesn't open with the master key" ;;
    esac
    if [[ "$f" =~ $CLUSTER_PATHS ]]; then
      case "$f" in
        *.age) age -d -i "$cluster_key" "$PRIVATE_REPO/$f" >/dev/null || die "verify: $f doesn't open with the cluster key" ;;
        *) (cd "$PRIVATE_REPO" && SOPS_AGE_KEY_FILE="$cluster_key" sops decrypt "$f" >/dev/null 2>&1) || die "verify: $f doesn't open with the cluster key" ;;
      esac
    fi
  done < <(git -C "$PRIVATE_REPO" ls-files -z -- '*.sops.yaml' '*.sops.yml' '*.sops.json' '*.age')
  unset SOPS_AGE_KEY_FILE
  echo "  all files verified"

  if git -C "$PRIVATE_REPO" grep -qF "$old_pub" -- . 2>/dev/null; then
    die "the old $what public key still appears in the repo: $(git -C "$PRIVATE_REPO" grep -lF "$old_pub" -- . | tr '\n' ' ')"
  fi

  # 4. Move the new key files into place.
  [[ "$what" == master ]] && mv -f "$OUT_DIR/master.key.age.new" "$OUT_DIR/master.key.age"
  mv -f "$OUT_DIR/cluster.key.age.new" "$OUT_DIR/cluster.key.age"
  write_recipients "$OUT_DIR/recipients-all.txt" cluster master backup
  write_recipients "$OUT_DIR/recipients-recovery.txt" master backup
  CREATED=()
  SUCCESS=1

  banner "Done"
  cat <<EOF
Rotated the $what key: $n_sops SOPS file(s) re-keyed ($n_rot with a new data key), $n_age raw .age file(s) re-encrypted.

Next steps:
  1. Review and commit in $PRIVATE_REPO:  git -C $PRIVATE_REPO diff --stat
  2. Rebuild the USB (make -C bootstrap/usb usb) and replace the off-USB copy of master.key.age.
EOF
  if [[ "$what" == cluster ]]; then
    cat <<'EOF'
  3. If the cluster exists, replace its sops-age Secret, then let Flux reconcile:
       age -d bootstrap/usb/secrets/age/master.key.age > /dev/shm/m && \
       age -d -i /dev/shm/m bootstrap/usb/secrets/age/cluster.key.age | \
         kubectl -n flux-system create secret generic sops-age --from-file=age.agekey=/dev/stdin \
           --dry-run=client -o yaml | kubectl apply -f - ; shred -u /dev/shm/m
EOF
  fi
  cat <<'EOF'
Git history still holds the old ciphertext, which the old key can open. If the old key
was exposed, change the credentials themselves too.
EOF
}

case "$MODE" in
  create) do_create ;;
  change-passphrase) do_change_passphrase ;;
  rotate) do_rotate ;;
esac
