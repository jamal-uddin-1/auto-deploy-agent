"""Deploy rules. Plain code: every deploy and restart goes through here.

Phase 1 has only these fixed rules. From phase 2, the LLM's decisions are
checked by the same functions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal, Protocol

from .versions import Bump

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

Action = Literal["deploy", "defer", "hold", "skip"]


class Window(Protocol):
    def active(self, now: datetime) -> bool: ...

    def ends(self, now: datetime) -> datetime: ...


@dataclass(frozen=True)
class DateWindow:
    """Whole days, both ends included: "2027-01-10..2027-01-24"."""

    start: date
    end: date
    spec: str

    def active(self, now: datetime) -> bool:
        return self.start <= now.date() <= self.end

    def ends(self, now: datetime) -> datetime:
        return datetime.combine(self.end + timedelta(days=1), time(0), tzinfo=now.tzinfo)


@dataclass(frozen=True)
class WeeklyWindow:
    """Days of the week and a time span: "Mon-Fri 08:00-17:00". May cross midnight."""

    days: frozenset[int]
    start: int  # minutes after midnight
    end: int  # minutes after midnight, 1440 = 24:00
    spec: str

    @property
    def overnight(self) -> bool:
        return self.end <= self.start

    def active(self, now: datetime) -> bool:
        minute = now.hour * 60 + now.minute
        day = now.weekday()
        if not self.overnight:
            return day in self.days and self.start <= minute < self.end
        return (day in self.days and minute >= self.start) or (
            (day - 1) % 7 in self.days and minute < self.end
        )

    def ends(self, now: datetime) -> datetime:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        minute = now.hour * 60 + now.minute
        if self.overnight and minute >= self.start:
            return midnight + timedelta(days=1, minutes=self.end)
        return midnight + timedelta(minutes=self.end)


def _parse_minutes(text: str, spec: str) -> int:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if not match:
        raise ValueError(f"bad time '{text}' in window '{spec}'")
    hours, minutes = int(match.group(1)), int(match.group(2))
    if minutes > 59 or hours > 24 or (hours == 24 and minutes):
        raise ValueError(f"bad time '{text}' in window '{spec}'")
    return hours * 60 + minutes


def _parse_days(text: str, spec: str) -> frozenset[int]:
    days: set[int] = set()
    for part in text.lower().split(","):
        first, _, last = part.partition("-")
        try:
            a = DAYS.index(first[:3])
            b = DAYS.index(last[:3]) if last else a
        except ValueError as exc:
            raise ValueError(f"bad day '{part}' in window '{spec}' (use Mon..Sun)") from exc
        day = a
        while True:
            days.add(day)
            if day == b:
                break
            day = (day + 1) % 7
    return frozenset(days)


def parse_window(spec: str) -> Window:
    text = spec.strip()
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?", text)
    if match:
        try:
            start = date.fromisoformat(match.group(1))
            end = date.fromisoformat(match.group(2) or match.group(1))
        except ValueError as exc:
            raise ValueError(f"bad date in window '{spec}'") from exc
        if end < start:
            raise ValueError(f"window '{spec}' ends before it starts")
        return DateWindow(start, end, spec)
    match = re.fullmatch(r"([A-Za-z,\-]+)\s+(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", text)
    if match:
        start = _parse_minutes(match.group(2), spec)
        end = _parse_minutes(match.group(3), spec)
        if start == end:
            raise ValueError(f"window '{spec}' is empty")
        return WeeklyWindow(_parse_days(match.group(1), spec), start, end, spec)
    raise ValueError(
        f"unknown window '{spec}': use 'YYYY-MM-DD', 'YYYY-MM-DD..YYYY-MM-DD' "
        "or days and times like 'Mon-Fri 08:00-17:00'"
    )


def blocked_until(windows: Iterable[Window], now: datetime) -> datetime | None:
    """If now is inside a deny window, when the agent may act again; else None.

    Windows that touch or overlap are followed through, so "Mon-Fri 00:00-24:00"
    ends on Saturday 00:00, not Tuesday.
    """
    windows = list(windows)
    moment = now
    for _ in range(64):
        active = [w for w in windows if w.active(moment)]
        if not active:
            return None if moment == now else moment
        moment = max(w.ends(moment) for w in active)
    return moment


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    until: datetime | None = None


@dataclass(frozen=True)
class Facts:
    """What policy needs to know about one new version."""

    version: str
    bump: Bump
    failed: bool = False
    approved: bool = False
    paused: bool = False


def decide_deploy(
    facts: Facts, *, allow_bumps: Sequence[str], windows: Sequence[Window], now: datetime
) -> Decision:
    if facts.paused:
        return Decision("skip", "updates for this target are paused")
    if facts.failed:
        return Decision(
            "skip", f"{facts.version} failed its health check before; clear it to retry"
        )
    if facts.bump != "initial" and facts.bump not in allow_bumps and not facts.approved:
        return Decision(
            "hold",
            f"{facts.version} is a {facts.bump} update; policy allows {', '.join(allow_bumps)}."
            " It needs approval",
        )
    until = blocked_until(windows, now)
    if until is not None:
        return Decision("defer", "inside a deny window", until)
    return Decision("deploy", f"{facts.bump} update allowed by policy")


def decide_restart(*, paused: bool, windows: Sequence[Window], now: datetime) -> Decision:
    """For actions that restart the container without a new version."""
    if paused:
        return Decision("skip", "updates for this target are paused")
    until = blocked_until(windows, now)
    if until is not None:
        return Decision("defer", "inside a deny window", until)
    return Decision("deploy", "restart allowed")
