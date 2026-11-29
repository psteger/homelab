"""Key parity between public *.example.yaml placeholders and the real private files (PLAN.md §6, D29).

* Secrets (X.example.yaml ↔ private X.sops.yaml): key sets must match exactly, recursively.
  CI renders with the example, so a key missing from it would hide a template error,
  and a key missing from the real file would break the real render.
* Overrides / inventory (identifying, partial by design): every key used in the private
  file must exist in the example (catches typos that would silently do nothing).
"""

from __future__ import annotations

from pathlib import Path

from .config import PUBLIC_ROOT, load_yaml


def encrypted_keys(path: Path) -> dict:
    """SOPS keeps YAML keys in plaintext; return the document minus its `sops:` block.
    Key parity therefore needs no decryption (and no master key)."""
    doc = load_yaml(path)
    doc.pop("sops", None)
    return doc

PARTIAL = {"network/overrides.example.yaml": "network/overrides.yaml",
           "inventory/hosts.example.yaml": "inventory/hosts.yaml"}


def key_paths(d, prefix="") -> set[str]:
    out = set()
    if isinstance(d, dict):
        for k, v in d.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            out.add(p)
            out |= key_paths(v, p)
    return out


def pairs(public: Path) -> list[tuple[str, str, str]]:
    """(example rel path, private rel path, kind) for every *.example.yaml."""
    out = []
    for ex in sorted(public.rglob("*.example.yaml")):
        if any(part.startswith(".") for part in ex.relative_to(public).parts):
            continue
        rel = str(ex.relative_to(public))
        if rel in PARTIAL:
            out.append((rel, PARTIAL[rel], "partial"))
        else:
            out.append((rel, rel.replace(".example.yaml", ".sops.yaml"), "secret"))
    return out


def check(private: Path, public: Path = PUBLIC_ROOT, decrypt=encrypted_keys) -> tuple[list[str], list[str]]:
    """Return (errors, notes)."""
    errors, notes = [], []
    for ex_rel, priv_rel, kind in pairs(public):
        priv = private / priv_rel
        if not priv.exists():
            notes.append(f"not created yet: {priv_rel} (schema: {ex_rel})")
            continue
        ex = load_yaml(public / ex_rel)
        if kind == "secret":
            real = decrypt(priv)
            a, b = key_paths(ex), key_paths(real)
            for k in sorted(a - b):
                errors.append(f"{priv_rel}: missing key {k} (present in {ex_rel})")
            for k in sorted(b - a):
                errors.append(f"{ex_rel}: missing key {k} (present in {priv_rel}); add a placeholder")
        else:
            real = load_yaml(priv)
            top_ex = set(ex) if isinstance(ex, dict) else set()
            for k in sorted(set(real) - top_ex):
                errors.append(f"{priv_rel}: unknown top-level key {k!r} (not in {ex_rel})")
            if priv_rel == "inventory/hosts.yaml":
                for h, spec in (real.get("hosts") or {}).items():
                    for req in ("vlan", "mac"):
                        if req not in (spec or {}):
                            errors.append(f"{priv_rel}: host {h} has no {req}")
    return errors, notes
