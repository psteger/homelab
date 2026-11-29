"""Handoff (PLAN.md §7.2 step 7, D12): Flux starts pinned to the bootstrap commits; once every
Kustomization is Ready at those commits, move both GitRepositories to `main`.

  homelab handoff --check            report readiness only
  homelab handoff --to-main          patch ref → branch main (refuses unless ready)
  homelab handoff --to-commit SHA    roll the public repo back to a pinned commit

ready() is pure (unit-tested on `kubectl get -o json` output).
"""

from __future__ import annotations

import json
import subprocess
import time

from .config import ConfigError

NS = "flux-system"
REPOS = ("homelab", "homelab-private")


def kubectl(*args: str, input: str | None = None) -> str:
    from .k8s_check import tool
    r = subprocess.run([tool("kubectl"), *args], capture_output=True, text=True, input=input)
    if r.returncode:
        raise ConfigError(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def condition(obj: dict, kind: str = "Ready") -> dict:
    return next((c for c in obj.get("status", {}).get("conditions", []) if c.get("type") == kind), {})


def ready(repos: dict, kustomizations: dict) -> tuple[bool, list[str]]:
    """repos/kustomizations: `kubectl get ... -o json` documents. Ready means every GitRepository
    is Ready, and every Kustomization is Ready with lastAppliedRevision == its source's artifact."""
    problems = []
    rev = {}
    for r in repos.get("items", []):
        name = r["metadata"]["name"]
        rev[name] = r.get("status", {}).get("artifact", {}).get("revision", "")
        if condition(r).get("status") != "True":
            problems.append(f"GitRepository {name} not Ready: {condition(r).get('message', '?')}")
    for k in kustomizations.get("items", []):
        name = k["metadata"]["name"]
        src = k["spec"]["sourceRef"]["name"]
        if condition(k).get("status") != "True":
            problems.append(f"Kustomization {name} not Ready: {condition(k).get('message', '?')}")
        elif src in rev and k.get("status", {}).get("lastAppliedRevision") != rev[src]:
            problems.append(f"Kustomization {name} applied {k['status'].get('lastAppliedRevision')}, source is {rev[src]}")
    return not problems, problems


def state() -> tuple[bool, list[str]]:
    repos = json.loads(kubectl("-n", NS, "get", "gitrepositories", "-o", "json"))
    ks = json.loads(kubectl("-n", NS, "get", "kustomizations", "-o", "json"))
    return ready(repos, ks)


def patch_ref(name: str, ref: dict) -> None:
    body = {"spec": {"ref": {"branch": None, "commit": None, "tag": None, "semver": None, **ref}}}
    kubectl("-n", NS, "patch", "gitrepository", name, "--type", "merge", "-p", json.dumps(body))


def wait_ready(timeout: int = 900, log=print) -> None:
    end = time.time() + timeout
    while True:
        ok, problems = state()
        if ok:
            return
        if time.time() > end:
            raise ConfigError("not Ready after the handoff:\n  " + "\n  ".join(problems))
        log(f"   waiting: {problems[0]}")
        time.sleep(15)


def to_main(log=print) -> None:
    ok, problems = state()
    if not ok:
        raise ConfigError("refusing the handoff, Flux isn't Ready at the pinned commits:\n  " + "\n  ".join(problems))
    for name in REPOS:
        patch_ref(name, {"branch": "main"})
        log(f"   {name}: ref → branch main")
    for name in REPOS:
        kubectl("-n", NS, "annotate", "--overwrite", "gitrepository", name,
                f"reconcile.fluxcd.io/requestedAt={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")
    wait_ready(log=log)
    log("handoff complete: Flux follows main")


def to_commit(sha: str, repo: str = "homelab", log=print) -> None:
    patch_ref(repo, {"commit": sha})
    log(f"   {repo}: ref → commit {sha}")
    wait_ready(log=log)
