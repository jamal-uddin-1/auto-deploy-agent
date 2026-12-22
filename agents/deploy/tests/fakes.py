"""Fakes for Docker, the registry, email and the clock. No test touches a real server."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from agentkit.notify import NotifyError
from autodeploy_agent import compose_file
from autodeploy_agent.alerts import Alerts
from autodeploy_agent.config import Config
from autodeploy_agent.deployer import Deployer
from autodeploy_agent.docker import ComposeProject, DockerError
from autodeploy_agent.registry import RegistryError
from autodeploy_agent.state import State

IMAGE = "ghcr.io/example-org/my-api"

COMPOSE = f"""\
# my app
services:
  api:
    image: "{IMAGE}:1.2.0"   # managed by autodeploy-agent
    env_file: .env
    healthcheck:
      test: ["CMD", "true"]
  worker:
    image: {IMAGE}:1.2.0
"""

ENV = "DB_URL=postgres://user:secret@db/app\nAPP_VERSION=1.2.0\n"

TZ = ZoneInfo("Europe/London")


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class FakeDocker:
    healthy: set[str] = field(default_factory=lambda: {"1.2.0"})
    has_healthcheck: bool = True
    local_tags: list[str] = field(default_factory=list)
    fail_pull: bool = False
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    running_tag: str | None = None
    removed: list[str] = field(default_factory=list)

    def _tag_in_file(self, project: ComposeProject, service: str) -> str | None:
        text = project.file.read_text()
        return compose_file.find_service_image(text, service).tag

    def login(self, host: str, username: str, password: str) -> None:
        self.calls.append(("login", host, username))

    def compose_pull(self, project: ComposeProject, service: str) -> None:
        self.calls.append(("pull", service, self._tag_in_file(project, service)))
        if self.fail_pull:
            raise DockerError("pull failed: manifest unknown")

    def compose_up(self, project: ComposeProject, service: str) -> None:
        tag = self._tag_in_file(project, service)
        self.calls.append(("up", service, tag))
        self.running_tag = tag
        if tag and tag not in self.local_tags:
            self.local_tags.append(tag)

    def compose_container_id(self, project: ComposeProject, service: str) -> str | None:
        return "c1" if self.running_tag else None

    def container_status(self, container_id: str) -> str:
        return "healthy" if self.running_tag in self.healthy else "unhealthy"

    def compose_logs(self, project: ComposeProject, service: str, tail: int) -> str:
        return "api  | Error: could not connect to database"

    def compose_config(self, project: ComposeProject) -> dict[str, Any]:
        svc: dict[str, Any] = {"image": "x"}
        if self.has_healthcheck:
            svc["healthcheck"] = {"test": ["CMD", "true"]}
        return {"services": {"api": svc}}

    def image_tags(self, image: str) -> list[str]:
        return list(self.local_tags)

    def image_remove(self, ref: str) -> bool:
        tag = ref.rpartition(":")[2]
        self.removed.append(tag)
        if tag in self.local_tags:
            self.local_tags.remove(tag)
        return True

    def image_prune(self) -> None:
        self.calls.append(("image-prune",))


@dataclass
class FakeRegistry:
    tags: list[str] = field(default_factory=lambda: ["latest", "1.1.0", "1.2.0"])
    down: bool = False

    def list_tags(self) -> list[str]:
        if self.down:
            raise RegistryError("Could not reach ghcr.io: connection refused")
        return list(self.tags)

    def digest(self, tag: str) -> str | None:
        return f"sha256:{tag.replace('.', '') * 8}"


@dataclass
class FakeNotifier:
    sent: list[tuple[str, str]] = field(default_factory=list)
    broken: bool = False

    def send(self, subject: str, body: str) -> None:
        if self.broken:
            raise NotifyError("smtp down")
        self.sent.append((subject, body))

    @property
    def subjects(self) -> list[str]:
        return [s for s, _ in self.sent]


@dataclass
class Env:
    root: Path
    compose: Path
    env: Path
    config: Config
    docker: FakeDocker
    registry: FakeRegistry
    notifier: FakeNotifier
    clock: FakeClock
    state: State

    def deployer(self, **overrides: Any) -> Deployer:
        target = self.config.targets[0]
        alerts = Alerts(
            self.notifier,
            self.state,
            host="testhost",
            rate_limit=self.config.notify.rate_limit,
            clock=self.clock,
        )
        kwargs: dict[str, Any] = {
            "docker": self.docker,
            "registry": self.registry,
            "state": self.state,
            "alerts": alerts,
            "clock": self.clock,
            "sleep": self.clock.advance,
        }
        kwargs.update(overrides)
        return Deployer(target, **kwargs)

    def compose_tag(self) -> str | None:
        return compose_file.find_service_image(self.compose.read_text(), "api").tag


def make_config(root: Path, **policy: Any) -> Config:
    return Config.model_validate(
        {
            "agent": {"state_dir": str(root / "state"), "secrets_file": None},
            "targets": [
                {
                    "name": "my-api",
                    "source": {"image": IMAGE},
                    "deploy": {"compose_dir": str(root / "app"), "service": "api"},
                    "policy": {"health_timeout": "30s", **policy},
                }
            ],
        }
    )
