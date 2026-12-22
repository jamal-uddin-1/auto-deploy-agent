"""Find and change the image tag of one service in a compose file.

Only the `image:` line of the configured service changes. The rest of the
file (comments, order, quoting, other services) stays byte for byte the same.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")

# Docker's tag grammar
TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")

_SERVICES = re.compile(r"^services\s*:\s*(#.*)?$")
_IMAGE = re.compile(
    r"^(?P<indent>[ \t]*)image[ \t]*:[ \t]*(?P<q>[\"']?)(?P<ref>[^\"'\s#]+)(?P=q)(?P<rest>.*)$"
)


class ComposeError(Exception):
    """The compose file is missing, or not in a shape the agent can edit safely."""


@dataclass(frozen=True)
class ImageLine:
    index: int  # line number, 0-based
    repo: str
    tag: str | None


def find_compose_file(directory: Path) -> Path:
    for name in COMPOSE_NAMES:
        candidate = Path(directory) / name
        if candidate.is_file():
            return candidate
    raise ComposeError(
        f"No compose file found in {directory} (looked for {', '.join(COMPOSE_NAMES)})"
    )


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def split_ref(ref: str) -> tuple[str, str | None]:
    """ "ghcr.io/org/app:1.2.0" -> ("ghcr.io/org/app", "1.2.0"). No tag gives None."""
    if "@" in ref:
        raise ComposeError(f"image {ref} is pinned by digest; the agent only manages tags")
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1 :]
    return ref, None


def find_service_image(text: str, service: str) -> ImageLine:
    lines = text.splitlines()

    services_at = next((i for i, line in enumerate(lines) if _SERVICES.match(line)), None)
    if services_at is None:
        raise ComposeError("no top-level 'services:' key")

    # The first key under services: sets the indentation of service names
    service_indent = None
    service_at = None
    key = re.compile(r"^[ \t]+([\"']?)" + re.escape(service) + r"\1[ \t]*:[ \t]*(#.*)?$")
    for i in range(services_at + 1, len(lines)):
        line = lines[i]
        if not _is_content(line):
            continue
        if _indent(line) == 0:
            break  # next top-level key
        if service_indent is None:
            service_indent = _indent(line)
        if _indent(line) == service_indent and key.match(line):
            service_at = i
            break
    if service_at is None:
        raise ComposeError(f"no service '{service}' under services:")

    # Inside the service block, image: sits at the indentation of its first key
    child_indent = None
    found: ImageLine | None = None
    for i in range(service_at + 1, len(lines)):
        line = lines[i]
        if not _is_content(line):
            continue
        if _indent(line) <= service_indent:
            break
        if child_indent is None:
            child_indent = _indent(line)
        if _indent(line) != child_indent:
            continue
        if re.match(r"^[ \t]*image[ \t]*:", line):
            match = _IMAGE.match(line)
            if not match or "$" in match.group("ref"):
                raise ComposeError(
                    f"line {i + 1}: the image of '{service}' must be a plain "
                    f"'image: <repo>:<tag>' (no variables): {line.strip()}"
                )
            if found is not None:
                raise ComposeError(f"service '{service}' has more than one image: line")
            repo, tag = split_ref(match.group("ref"))
            found = ImageLine(index=i, repo=repo, tag=tag)
    if found is None:
        raise ComposeError(f"service '{service}' has no image: line")
    return found


def current_tag(text: str, service: str, image: str) -> str:
    """The tag the service runs now. The repo must be the configured image."""
    line = find_service_image(text, service)
    if line.repo != image:
        raise ComposeError(
            f"service '{service}' uses image {line.repo}, but the config watches {image}"
        )
    if line.tag is None:
        raise ComposeError(f"service '{service}' image {line.repo} has no tag")
    return line.tag


def set_tag(text: str, service: str, image: str, tag: str) -> str:
    """Return the file text with the service's image tag set to tag."""
    if not TAG.match(tag):
        raise ComposeError(f"refusing to write invalid tag {tag!r}")
    current_tag(text, service, image)  # validates the line and the repo
    line_info = find_service_image(text, service)

    lines = text.splitlines(keepends=True)
    old = lines[line_info.index]
    body = old.rstrip("\r\n")
    ending = old[len(body) :]
    match = _IMAGE.match(body)
    head = re.match(r"^[ \t]*image[ \t]*:[ \t]*", body)  # keeps the original spacing
    assert match is not None and head is not None
    quote = match.group("q")
    new_body = f"{head.group(0)}{quote}{image}:{tag}{quote}{match.group('rest')}"
    lines[line_info.index] = new_body + ending
    new_text = "".join(lines)

    verify(new_text, service, f"{image}:{tag}")
    return new_text


def verify(text: str, service: str, expected_image: str) -> None:
    """Parse the edited file as YAML and check the service has the expected image."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ComposeError(f"edited compose file is not valid YAML: {exc}") from exc
    try:
        actual = data["services"][service]["image"]
    except (KeyError, TypeError) as exc:
        raise ComposeError(f"edited compose file has no image for '{service}'") from exc
    if actual != expected_image:
        raise ComposeError(
            f"edit check failed: '{service}' image is {actual}, expected {expected_image}"
        )
