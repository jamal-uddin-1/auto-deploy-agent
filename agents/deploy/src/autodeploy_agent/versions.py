"""Plain x.y.z versions, the only tags the agent deploys."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

Bump = Literal["major", "minor", "patch", "initial"]


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, text: str | None) -> Version | None:
        """Parse "1.2.3". Anything else (latest, 1.2.3-rc1, v1.2.3) gives None."""
        if text is None:
            return None
        match = SEMVER.match(text)
        if not match:
            return None
        return cls(*(int(part) for part in match.groups()))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


def is_version(text: str | None) -> bool:
    return Version.parse(text) is not None


def latest(tags: Iterable[str]) -> Version | None:
    """Highest plain x.y.z tag. "latest" and pre-releases are ignored."""
    versions = [v for v in (Version.parse(t) for t in tags) if v is not None]
    return max(versions, default=None)


def bump_kind(current: Version | None, new: Version) -> Bump:
    """How big the step from current to new is.

    "initial" means the current tag is not a version (for example "latest"):
    the agent always moves such a target to a real version, as the bash
    script did.
    """
    if current is None:
        return "initial"
    if new.major != current.major:
        return "major"
    if new.minor != current.minor:
        return "minor"
    return "patch"
