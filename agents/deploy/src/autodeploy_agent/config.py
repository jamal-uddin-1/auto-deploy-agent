"""The agent's config file (/etc/autodeploy-agent/config.yaml). No secrets in it."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from agentkit.durations import parse_duration

from .policy import Window, parse_window
from .registry import split_image

DEFAULT_CONFIG = Path("/etc/autodeploy-agent/config.yaml")

Duration = Annotated[timedelta, BeforeValidator(parse_duration)]


class ConfigError(Exception):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RegistryAuth(_Strict):
    """Names of the environment variables that hold the login, not the login itself."""

    user_env: str
    token_env: str


class EmailConfig(_Strict):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    smtp_host: str
    smtp_port: int = 587
    security: Literal["starttls", "tls", "none"] = "starttls"
    username_env: str | None = None
    password_env: str | None = None
    sender: str = Field(alias="from")
    to: list[str] = Field(min_length=1)


class NotifyConfig(_Strict):
    email: EmailConfig | None = None
    on_success: bool = False
    rate_limit: Duration = timedelta(minutes=15)


class SourceConfig(_Strict):
    type: Literal["registry"] = "registry"
    image: str
    tags: Literal["semver"] = "semver"
    # Only for a registry on this machine (localhost), which has no TLS
    plain_http: bool = False

    @field_validator("image")
    @classmethod
    def _image(cls, value: str) -> str:
        if value != value.lower() or "@" in value or ":" in value.rpartition("/")[2]:
            raise ValueError(
                "image must be a lowercase repository without tag or digest, "
                "for example ghcr.io/your-org/your-app"
            )
        return value

    @model_validator(mode="after")
    def _plain_http_local_only(self) -> SourceConfig:
        host = split_image(self.image)[0].split(":")[0]
        if self.plain_http and host not in ("localhost", "127.0.0.1"):
            raise ValueError("plain_http is only allowed for a registry on localhost")
        return self


class DeployConfig(_Strict):
    compose_dir: Path | None = None
    compose_file: Path | None = None
    service: str
    env_file: Path | None = None
    version_var: str | None = "APP_VERSION"

    @model_validator(mode="after")
    def _paths(self) -> DeployConfig:
        if self.compose_dir is None and self.compose_file is None:
            raise ValueError("set compose_dir or compose_file")
        return self

    @property
    def directory(self) -> Path:
        assert self.compose_dir or self.compose_file
        return self.compose_dir or self.compose_file.parent  # type: ignore[union-attr]

    @property
    def resolved_env_file(self) -> Path:
        return self.env_file or self.directory / ".env"


class PolicyConfig(_Strict):
    allow_bumps: list[Literal["patch", "minor", "major"]] = ["patch", "minor"]
    deny_windows: list[str] = []
    health_timeout: Duration = timedelta(seconds=180)
    keep_images: int = Field(5, ge=1)

    @field_validator("deny_windows")
    @classmethod
    def _windows(cls, value: list[str]) -> list[str]:
        for spec in value:
            parse_window(spec)
        return value

    @property
    def windows(self) -> list[Window]:
        return [parse_window(spec) for spec in self.deny_windows]


class TargetConfig(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    source: SourceConfig
    deploy: DeployConfig
    policy: PolicyConfig = PolicyConfig()


class AgentConfig(_Strict):
    poll_interval: Duration = timedelta(minutes=5)
    state_dir: Path = Path("/var/lib/autodeploy-agent")
    timezone: str | None = None
    secrets_file: Path | None = Path("/etc/autodeploy-agent/secrets.env")
    registry_alert_after: int = Field(3, ge=1)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"unknown timezone '{value}'") from exc
        return value


class Config(_Strict):
    agent: AgentConfig = AgentConfig()
    # Read from phase 2 on; accepted now so one config file works across phases
    llm: dict[str, Any] | None = None
    registries: dict[str, RegistryAuth] = {}
    notify: NotifyConfig = NotifyConfig()
    targets: list[TargetConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Config:
        names = [t.name for t in self.targets]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(f"target names must be unique: {', '.join(dupes)}")
        return self

    def target(self, name: str) -> TargetConfig:
        for t in self.targets:
            if t.name == name:
                return t
        raise ConfigError(
            f"no target named '{name}' (have: {', '.join(t.name for t in self.targets)})"
        )

    def registry_login(self, image: str) -> tuple[str | None, str | None]:
        """(user, token) for the image's registry from the environment, or (None, None)."""
        host, _ = split_image(image)
        auth = self.registries.get(host)
        if auth is None:
            return None, None
        user = os.environ.get(auth.user_env)
        token = os.environ.get(auth.token_env)
        missing = [n for n, v in ((auth.user_env, user), (auth.token_env, token)) if not v]
        if missing:
            raise ConfigError(f"{', '.join(missing)} not set (needed for {host})")
        return user, token


def _format_errors(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        where = ".".join(str(p) for p in err["loc"])
        lines.append(f"  {where}: {re.sub(r'^Value error, ', '', err['msg'])}")
    return "\n".join(lines)


def load_config(path: Path) -> Config:
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file {path} not found") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config file {path} must be a mapping")
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"config file {path} has errors:\n{_format_errors(exc)}") from exc
