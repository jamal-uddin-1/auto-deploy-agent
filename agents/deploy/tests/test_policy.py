from __future__ import annotations

from datetime import datetime

import pytest

from autodeploy_agent.policy import Facts, blocked_until, decide_deploy, parse_window
from autodeploy_agent.versions import Version, bump_kind, latest

from fakes import TZ


def at(y: int, m: int, d: int, hh: int = 12, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


# 2026-12-21 is a Monday
MON = at(2026, 12, 21)


def test_versions() -> None:
    assert latest(["latest", "1.2.0", "1.10.0", "1.9.9", "2.0.0-rc1", "v3.0.0"]) == Version(
        1, 10, 0
    )
    assert latest(["latest"]) is None
    assert bump_kind(Version(1, 2, 3), Version(1, 2, 4)) == "patch"
    assert bump_kind(Version(1, 2, 3), Version(1, 3, 0)) == "minor"
    assert bump_kind(Version(1, 2, 3), Version(2, 0, 0)) == "major"
    assert bump_kind(None, Version(1, 0, 0)) == "initial"


def test_date_window() -> None:
    w = parse_window("2027-01-10..2027-01-24")
    assert w.active(at(2027, 1, 10, 0, 0))
    assert w.active(at(2027, 1, 24, 23, 59))
    assert not w.active(at(2027, 1, 25, 0, 0))
    assert blocked_until([w], at(2027, 1, 15)) == at(2027, 1, 25, 0, 0)


def test_single_date() -> None:
    w = parse_window("2027-01-10")
    assert w.active(at(2027, 1, 10))
    assert not w.active(at(2027, 1, 11))


def test_weekly_window() -> None:
    w = parse_window("Mon-Fri 08:00-17:00")
    assert w.active(MON.replace(hour=8))
    assert not w.active(MON.replace(hour=17))
    assert not w.active(at(2026, 12, 19))  # Saturday
    assert blocked_until([w], MON.replace(hour=9)) == MON.replace(hour=17)
    assert blocked_until([w], MON.replace(hour=18)) is None


def test_overnight_window() -> None:
    w = parse_window("Fri 22:00-06:00")
    fri = at(2026, 12, 25, 23, 0)
    sat_early = at(2026, 12, 26, 5, 0)
    assert w.active(fri)
    assert w.active(sat_early)
    assert not w.active(at(2026, 12, 26, 6, 0))
    assert blocked_until([w], fri) == at(2026, 12, 26, 6, 0)


def test_adjacent_windows_are_followed() -> None:
    w = parse_window("Mon-Fri 00:00-24:00")
    assert blocked_until([w], MON) == at(2026, 12, 26, 0, 0)  # Saturday


def test_day_lists_and_wrapping_ranges() -> None:
    w = parse_window("Sat-Mon 10:00-11:00")
    assert w.active(at(2026, 12, 19, 10, 30))  # Saturday
    assert w.active(MON.replace(hour=10, minute=30))
    assert not w.active(at(2026, 12, 22, 10, 30))  # Tuesday
    w2 = parse_window("mon,wed 10:00-11:00")
    assert w2.active(at(2026, 12, 23, 10, 30))  # Wednesday


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "tomorrow",
        "Mon 25:00-26:00",
        "Mon 10:00-10:00",
        "Xyz 10:00-11:00",
        "2027-01-24..2027-01-10",
        "2027-02-30",
    ],
)
def test_bad_windows(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_window(spec)


def decide(windows: tuple[str, ...] = (), **facts: object) -> str:
    base: dict[str, object] = {"version": "1.3.0", "bump": "minor", **facts}
    return decide_deploy(
        Facts(**base),  # type: ignore[arg-type]
        allow_bumps=["patch", "minor"],
        windows=[parse_window(s) for s in windows],
        now=MON,
    ).action


def test_decisions() -> None:
    assert decide() == "deploy"
    assert decide(bump="major") == "hold"
    assert decide(bump="major", approved=True) == "deploy"
    assert decide(bump="initial") == "deploy"
    assert decide(failed=True) == "skip"
    assert decide(failed=True, approved=True) == "skip"
    assert decide(paused=True) == "skip"
    assert decide(windows=("Mon 00:00-24:00",)) == "defer"
    assert decide(bump="major", approved=True, windows=("Mon 00:00-24:00",)) == "defer"
