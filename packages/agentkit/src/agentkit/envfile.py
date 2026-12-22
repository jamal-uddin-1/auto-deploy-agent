"""Read KEY=value files, such as a secrets file, into the environment."""

from __future__ import annotations

import os
from pathlib import Path


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=value lines. Blank lines, comments and `export ` prefixes are allowed."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def load_env_file(path: Path, *, override: bool = False) -> list[str]:
    """Load a KEY=value file into os.environ and return the keys it set.

    A missing or unreadable file sets nothing. Variables already in the
    environment win unless override is true, so systemd's EnvironmentFile
    and this loader can be used together.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, IsADirectoryError):
        return []
    loaded = []
    for key, value in parse_env(text).items():
        if override or key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded
