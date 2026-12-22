"""Read and set the version variable (APP_VERSION) in an app's .env file.

Same rules as the bash script: the last APP_VERSION line wins when reading;
setting it removes every APP_VERSION line and appends one at the end.
"""

from __future__ import annotations

import re

from .compose_file import TAG


def _pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"^[ \t]*" + re.escape(name) + r"[ \t]*=")


def get_var(text: str, name: str) -> str | None:
    value_re = re.compile(r"^[ \t]*" + re.escape(name) + r"[ \t]*=[ \t]*\"?([^\"\s]*)")
    value = None
    for line in text.splitlines():
        match = value_re.match(line)
        if match:
            value = match.group(1)
    return value


def set_var(text: str, name: str, value: str) -> str:
    if not TAG.match(value):
        raise ValueError(f"refusing to write invalid version {value!r}")
    pattern = _pattern(name)
    lines = [line for line in text.splitlines(keepends=True) if not pattern.match(line)]
    out = "".join(lines)
    # Don't glue the new line onto a last line that has no newline
    if out and not out.endswith("\n"):
        out += "\n"
    return out + f"{name}={value}\n"
