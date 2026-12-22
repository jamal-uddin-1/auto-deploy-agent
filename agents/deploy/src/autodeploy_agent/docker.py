"""Talk to Docker through the docker CLI.

Every command is a fixed argument list: nothing is passed through a shell,
and values come from the config or from validated version strings.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

# Stopping the old container can take minutes (stop grace period), so be generous
COMPOSE_TIMEOUT = 15 * 60
SHORT_TIMEOUT = 60


class DockerError(Exception):
    """A docker command failed."""


@dataclass(frozen=True)
class ComposeProject:
    directory: Path
    file: Path


class Docker(Protocol):
    def login(self, host: str, username: str, password: str) -> None: ...
    def compose_pull(self, project: ComposeProject, service: str) -> None: ...
    def compose_up(self, project: ComposeProject, service: str) -> None: ...
    def compose_container_id(self, project: ComposeProject, service: str) -> str | None: ...
    def compose_logs(self, project: ComposeProject, service: str, tail: int) -> str: ...
    def compose_config(self, project: ComposeProject) -> dict[str, Any]: ...
    def container_status(self, container_id: str) -> str: ...
    def image_tags(self, image: str) -> list[str]: ...
    def image_remove(self, ref: str) -> bool: ...
    def image_prune(self) -> None: ...


class DockerCLI:
    def __init__(self, docker: str = "docker"):
        self.docker = docker

    def _run(
        self, args: list[str], *, timeout: int, stdin: str | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.docker, *args]
        log.debug("Running %s", " ".join(cmd))
        try:
            result = subprocess.run(
                cmd, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
            )
        except FileNotFoundError as exc:
            raise DockerError(f"'{self.docker}' is not installed or not on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"'{' '.join(args[:3])}' did not finish within {timeout}s") from exc
        if check and result.returncode != 0:
            tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-10:])
            raise DockerError(f"'docker {' '.join(args[:4])}' failed: {tail}")
        return result

    def _compose(self, project: ComposeProject, *args: str) -> list[str]:
        return [
            "compose",
            "--project-directory",
            str(project.directory),
            "-f",
            str(project.file),
            *args,
        ]

    def login(self, host: str, username: str, password: str) -> None:
        self._run(
            ["login", host, "-u", username, "--password-stdin"],
            stdin=password,
            timeout=SHORT_TIMEOUT,
        )

    def compose_pull(self, project: ComposeProject, service: str) -> None:
        self._run(self._compose(project, "pull", service), timeout=COMPOSE_TIMEOUT)

    def compose_up(self, project: ComposeProject, service: str) -> None:
        self._run(self._compose(project, "up", "-d", service), timeout=COMPOSE_TIMEOUT)

    def compose_container_id(self, project: ComposeProject, service: str) -> str | None:
        out = self._run(self._compose(project, "ps", "-q", service), timeout=SHORT_TIMEOUT)
        ids = out.stdout.split()
        return ids[0] if ids else None

    def compose_logs(self, project: ComposeProject, service: str, tail: int) -> str:
        out = self._run(
            self._compose(project, "logs", "--no-color", "--tail", str(tail), service),
            timeout=SHORT_TIMEOUT,
            check=False,
        )
        return (out.stdout + out.stderr).strip()

    def compose_config(self, project: ComposeProject) -> dict[str, Any]:
        out = self._run(self._compose(project, "config", "--format", "json"), timeout=SHORT_TIMEOUT)
        try:
            return json.loads(out.stdout)
        except json.JSONDecodeError as exc:
            raise DockerError("'docker compose config' did not return JSON") from exc

    def container_status(self, container_id: str) -> str:
        fmt = "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}"
        out = self._run(["inspect", "-f", fmt, container_id], timeout=SHORT_TIMEOUT, check=False)
        if out.returncode != 0:
            return "missing"
        return out.stdout.strip() or "missing"

    def image_tags(self, image: str) -> list[str]:
        out = self._run(["image", "ls", "--format", "{{.Tag}}", image], timeout=SHORT_TIMEOUT)
        return [t for t in out.stdout.split() if t and t != "<none>"]

    def image_remove(self, ref: str) -> bool:
        return self._run(["image", "rm", ref], timeout=SHORT_TIMEOUT, check=False).returncode == 0

    def image_prune(self) -> None:
        self._run(["image", "prune", "-f"], timeout=COMPOSE_TIMEOUT, check=False)
