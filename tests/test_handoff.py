"""Handoff readiness (PLAN.md §7.2 step 7)."""

from homelab.handoff import ready


def repo(name, rev, ok=True):
    return {"metadata": {"name": name}, "status": {"artifact": {"revision": rev},
            "conditions": [{"type": "Ready", "status": "True" if ok else "False", "message": "m"}]}}


def ks(name, src, applied, ok=True):
    return {"metadata": {"name": name}, "spec": {"sourceRef": {"name": src}},
            "status": {"lastAppliedRevision": applied,
                       "conditions": [{"type": "Ready", "status": "True" if ok else "False", "message": "m"}]}}


R = {"items": [repo("homelab", "main@sha1:aaa"), repo("homelab-private", "main@sha1:bbb")]}


def test_ready_when_all_applied_at_source_revision():
    k = {"items": [ks("infra-configs", "homelab", "main@sha1:aaa"), ks("secrets", "homelab-private", "main@sha1:bbb"),
                   ks("crds", "gateway-api", "v1.6.3@sha1:ccc")]}
    assert ready(R, k) == (True, [])


def test_not_ready_if_a_kustomization_lags_its_source():
    k = {"items": [ks("infra-configs", "homelab", "main@sha1:old")]}
    ok, problems = ready(R, k)
    assert not ok and "applied main@sha1:old" in problems[0]


def test_not_ready_if_anything_unhealthy():
    k = {"items": [ks("apps", "homelab", "main@sha1:aaa", ok=False)]}
    assert not ready(R, k)[0]
    assert not ready({"items": [repo("homelab", "x", ok=False)]}, {"items": []})[0]
