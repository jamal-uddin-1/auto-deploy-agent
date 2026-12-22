"""Build the agent from its config and run it: one pass, or forever as a service."""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from agentkit.notify import Notifier
from agentkit.notify.email import EmailNotifier, EmailSettings

from .alerts import Alerts
from .config import Config, ConfigError, EmailConfig, TargetConfig
from .deployer import Deployer, Outcome, Result
from .docker import Docker, DockerCLI
from .registry import Registry, RegistryClient
from .state import State

log = logging.getLogger(__name__)

LEGACY_FAILED_FILE = "failed-versions"


class AlreadyRunning(Exception):
    pass


@contextmanager
def instance_lock(state_dir: Path) -> Iterator[None]:
    """One agent at a time per state dir: a deploy can take minutes."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(state_dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunning("Another agent run is in progress. Skipping.") from exc
        yield
    finally:
        os.close(fd)


def email_notifier(cfg: EmailConfig) -> EmailNotifier:
    def env(name: str | None) -> str | None:
        if name is None:
            return None
        value = os.environ.get(name)
        if not value:
            raise ConfigError(f"{name} is not set (needed for email)")
        return value

    return EmailNotifier(
        EmailSettings(
            host=cfg.smtp_host,
            port=cfg.smtp_port,
            sender=cfg.sender,
            recipients=tuple(cfg.to),
            security=cfg.security,
            username=env(cfg.username_env),
            password=env(cfg.password_env),
        )
    )


class Agent:
    def __init__(
        self,
        config: Config,
        *,
        docker: Docker | None = None,
        notifier: Notifier | None = None,
        registry_factory: Callable[[TargetConfig], Registry] | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
        host: str | None = None,
        require_email: bool = True,
    ):
        self.config = config
        self.state_dir = config.agent.state_dir
        self.state = State(self.state_dir / "state.db")
        self.docker = docker or DockerCLI()
        if notifier is None and config.notify.email is not None:
            try:
                notifier = email_notifier(config.notify.email)
            except ConfigError:
                # Admin commands (status, approve, ...) work without the SMTP login
                if require_email:
                    raise
        self.notifier = notifier
        self._registry_factory = registry_factory
        self._http: httpx.Client | None = None
        tz = ZoneInfo(config.agent.timezone) if config.agent.timezone else None
        self.clock = clock or (lambda: datetime.now(tz).astimezone(tz))
        self._stop = threading.Event()
        self.sleep = sleep
        self.host = host or socket.gethostname()
        self.alerts = Alerts(
            notifier,
            self.state,
            host=self.host,
            rate_limit=config.notify.rate_limit,
            clock=self.clock,
        )
        self._import_legacy_state()

    def _import_legacy_state(self) -> None:
        legacy = self.state_dir / LEGACY_FAILED_FILE
        if not legacy.is_file():
            return
        if len(self.config.targets) != 1:
            log.warning(
                "Found %s from the bash script, but there is more than one target. "
                "Add its versions with clear-failed/... by hand.",
                legacy,
            )
            return
        target = self.config.targets[0].name
        count = self.state.import_legacy_failed(legacy, target)
        legacy.rename(legacy.with_name(LEGACY_FAILED_FILE + ".imported"))
        log.info("Imported %d failed version(s) for %s from the bash script.", count, target)

    def registry_for(self, target: TargetConfig) -> Registry:
        if self._registry_factory:
            return self._registry_factory(target)
        if self._http is None:
            self._http = httpx.Client(timeout=30.0, follow_redirects=True)
        user, token = self.config.registry_login(target.source.image)
        scheme = "http" if target.source.plain_http else "https"
        return RegistryClient(target.source.image, user, token, http=self._http, scheme=scheme)

    def deployer(self, target: TargetConfig) -> Deployer:
        return Deployer(
            target,
            docker=self.docker,
            registry=self.registry_for(target),
            state=self.state,
            alerts=self.alerts,
            login=self.config.registry_login(target.source.image),
            clock=self.clock,
            sleep=self.sleep or self._interruptible_sleep,
            on_success_alert=self.config.notify.on_success,
            registry_alert_after=self.config.agent.registry_alert_after,
        )

    def _interruptible_sleep(self, seconds: float) -> None:
        # Health waits keep going during shutdown: a deploy is finished or
        # rolled back, never left half done
        threading.Event().wait(seconds)

    def run_once(self, *, dry_run: bool = False, only: str | None = None) -> list[Result]:
        targets = [self.config.target(only)] if only else self.config.targets
        results = []
        for target in targets:
            if self._stop.is_set():
                break
            try:
                results.append(self.deployer(target).run(dry_run=dry_run))
            except ConfigError as exc:
                log.error("[%s] %s", target.name, exc)
                results.append(Result(target.name, Outcome.ERROR, str(exc)))
            except Exception as exc:  # one broken target must not stop the others
                log.exception("[%s] unexpected error", target.name)
                results.append(Result(target.name, Outcome.ERROR, f"unexpected error: {exc}"))
        return results

    def stop(self, *_: object) -> None:
        if not self._stop.is_set():
            log.info("Stopping after the current step.")
        self._stop.set()

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        interval = self.config.agent.poll_interval.total_seconds()
        log.info(
            "autodeploy-agent watching %d target(s) every %ds.", len(self.config.targets), interval
        )
        with instance_lock(self.state_dir):
            while not self._stop.is_set():
                self.run_once()
                self._stop.wait(interval)
        log.info("Stopped.")
