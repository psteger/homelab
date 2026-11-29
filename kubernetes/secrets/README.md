# Secret schemas only

Flux applies the REAL secrets from `homelab-private/kubernetes/secrets/` (SOPS-encrypted,
D29). The `*.example.yaml` files here mirror those paths with placeholder values: CI uses
them, and `homelab check parity` compares keys against the real ones.
