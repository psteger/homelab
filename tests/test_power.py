"""R720 power reconciler decisions (PLAN.md §8.4)."""

from datetime import datetime, timedelta, timezone

import pytest

from homelab.config import ConfigError
from homelab.power import decide, parse_duration, window_starts

UTC = timezone.utc
CFG = {"mode": "schedule", "schedule": [{"start": "Sun 02:00", "max_on": "6h"}], "off": {"hard_off_after": "10m"}}
SUN_0205 = datetime(2026, 11, 29, 2, 5, tzinfo=UTC)          # 2026-11-29 is a Sunday


def run(cfg, steps, state=None):
    """steps: [(datetime, power)] → list of actions, final state."""
    st, actions = dict(state or {}), []
    for now, power in steps:
        d = decide(cfg, now, power, st)
        actions.append(d.action)
        st = d.state
    return actions, st


def test_window_math():
    start, prev = window_starts("Sun 02:00", SUN_0205)
    assert start == datetime(2026, 11, 29, 2, 0, tzinfo=UTC) and prev == start - timedelta(days=7)
    start, _ = window_starts("Sun 02:00", datetime(2026, 11, 29, 1, 59, tzinfo=UTC))
    assert start == datetime(2026, 11, 22, 2, 0, tzinfo=UTC)


def test_powers_on_once_per_window_and_not_again_after_self_poweroff():
    t = SUN_0205
    actions, _ = run(CFG, [(t, "off"), (t + timedelta(minutes=5), "on"),
                           (t + timedelta(hours=2), "off"),            # job done, R720 powered itself off
                           (t + timedelta(hours=2, minutes=5), "off")])
    assert actions == ["on", "none", "none", "none"]


def test_next_week_powers_on_again():
    actions, st = run(CFG, [(SUN_0205, "off"), (SUN_0205 + timedelta(hours=1), "off")])
    actions2, _ = run(CFG, [(SUN_0205 + timedelta(days=7), "off")], st)
    assert actions == ["on", "none"] and actions2 == ["on"]


def test_max_on_safety_soft_off_then_no_repeat():
    t = SUN_0205
    actions, _ = run(CFG, [(t, "off"), (t + timedelta(minutes=5), "on"),
                           (t + timedelta(hours=6, minutes=6), "on"),
                           (t + timedelta(hours=6, minutes=11), "on")])
    assert actions == ["on", "none", "soft", "none"]


def test_manual_power_on_outside_window_gets_soft_off_after_max_on():
    tue = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    actions, _ = run(CFG, [(tue, "on"), (tue + timedelta(hours=5), "on"), (tue + timedelta(hours=6), "on")])
    assert actions == ["none", "none", "soft"]


def test_outside_window_off_stays_off():
    actions, _ = run(CFG, [(datetime(2026, 12, 2, 12, 0, tzinfo=UTC), "off")])
    assert actions == ["none"]


def test_mode_on_never_powers_off():
    cfg = dict(CFG, mode="on")
    t = SUN_0205
    actions, _ = run(cfg, [(t, "off"), (t + timedelta(hours=1), "on"), (t + timedelta(hours=30), "on")])
    assert actions == ["on", "none", "none"]


def test_mode_off_soft_then_hard():
    cfg = dict(CFG, mode="off")
    t = SUN_0205
    actions, _ = run(cfg, [(t, "on"), (t + timedelta(minutes=5), "on"), (t + timedelta(minutes=11), "on"),
                           (t + timedelta(minutes=12), "off")])
    assert actions == ["soft", "none", "hard", "none"]


def test_bad_config():
    with pytest.raises(ConfigError):
        parse_duration("6 hours")
    with pytest.raises(ConfigError):
        window_starts("Sunday 2am", SUN_0205)
