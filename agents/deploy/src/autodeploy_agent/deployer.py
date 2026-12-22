"""One check-and-deploy pass for one target.

Mirrors legacy/autodeploy-agent.sh step for step, plus policy (allowed bumps,
deny windows, approvals, pause) and alerts. Health check and rollback are
plain code and never wait on anything else.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from . import compose_file, env_file
from .alerts import Alerts
from .compose_file import ComposeError
from .config import ConfigError, TargetConfig
from .docker import ComposeProject, Docker, DockerError
from .fileio import read_text, write_private, write_text_preserving
from .policy import Facts, decide_deploy, decide_restart
from .registry import Registry, RegistryError, split_image
from .state import State
from .versions import Version, bump_kind, is_version, latest

log = logging.getLogger(__name__)

HEALTH_POLL_SECONDS = 5
LOG_TAIL = 50


class Outcome(StrEnum):
    UP_TO_DATE = "up to date"
    ENV_FIXED = "version variable fixed"
    DEPLOYED = "deployed"
    DRY_RUN = "dry run"
    SKIPPED = "skipped"
    HELD = "held"
    DEFERRED = "deferred"
    ROLLED_BACK = "rolled back"
    ROLLBACK_FAILED = "rollback failed"
    ERROR = "error"

    @property
    def failed(self) -> bool:
        return self in (Outcome.ROLLED_BACK, Outcome.ROLLBACK_FAILED, Outcome.ERROR)


@dataclass(frozen=True)
class Result:
    target: str
    outcome: Outcome
    message: str
    version: str | None = None


class _Stop(Exception):
    def __init__(self, result: Result):
        self.result = result


class Deployer:
    def __init__(
        self,
        target: TargetConfig,
        *,
        docker: Docker,
        registry: Registry,
        state: State,
        alerts: Alerts,
        login: tuple[str | None, str | None] = (None, None),
        clock: Callable[[], datetime],
        sleep: Callable[[float], None] = time.sleep,
        on_success_alert: bool = False,
        registry_alert_after: int = 3,
    ):
        self.t = target
        self.docker = docker
        self.registry = registry
        self.state = state
        self.alerts = alerts
        self.login = login
        self.clock = clock
        self.sleep = sleep
        self.on_success_alert = on_success_alert
        self.registry_alert_after = registry_alert_after

    # --- helpers --------------------------------------------------------
    def _say(self, message: str, *, level: int = logging.INFO) -> None:
        log.log(level, "[%s] %s", self.t.name, message)

    def _result(self, outcome: Outcome, message: str, version: str | None = None) -> Result:
        level = logging.ERROR if outcome.failed else logging.INFO
        self._say(message, level=level)
        return Result(self.t.name, outcome, message, version)

    def _project(self) -> ComposeProject:
        d = self.t.deploy
        file = d.compose_file or compose_file.find_compose_file(d.directory)
        if not Path(file).is_file():
            raise ComposeError(f"No compose file at {file}")
        return ComposeProject(directory=d.directory, file=Path(file))

    def _wait_healthy(self, project: ComposeProject) -> tuple[bool, str]:
        timeout = self.t.policy.health_timeout.total_seconds()
        waited = 0.0
        status = "missing"
        while waited < timeout:
            cid = self.docker.compose_container_id(project, self.t.deploy.service)
            status = self.docker.container_status(cid) if cid else "missing"
            if status == "healthy":
                return True, status
            self.sleep(HEALTH_POLL_SECONDS)
            waited += HEALTH_POLL_SECONDS
        self._say(f"Container status after {int(timeout)}s: {status}", level=logging.WARNING)
        return False, status

    def _latest(self) -> Version:
        """Highest version in the registry, with outage alerts."""
        name = self.t.name
        try:
            tags = self.registry.list_tags()
        except RegistryError as exc:
            count = self.state.counter(name, "registry_failures") + 1
            self.state.set_counter(name, "registry_failures", count)
            if count == self.registry_alert_after:
                self.alerts.send(
                    name,
                    "registry unreachable",
                    f"The last {count} checks of {self.t.source.image} failed.\n\n"
                    f"Last error: {exc}\n\nThe agent keeps trying and will email again "
                    "when it can reach the registry.",
                )
            raise _Stop(self._result(Outcome.ERROR, str(exc))) from exc
        failures = self.state.counter(name, "registry_failures")
        if failures:
            if failures >= self.registry_alert_after:
                self.alerts.send(
                    name,
                    "registry reachable again",
                    f"{self.t.source.image} answers again after {failures} failed checks.",
                )
            self.state.set_counter(name, "registry_failures", 0)
        found = latest(tags)
        if found is None:
            raise _Stop(
                self._result(Outcome.ERROR, f"No version tags found for {self.t.source.image}")
            )
        return found

    # --- the pass -------------------------------------------------------
    def run(self, *, dry_run: bool = False) -> Result:
        try:
            return self._run(dry_run=dry_run)
        except _Stop as stop:
            return stop.result
        except (ComposeError, ConfigError, DockerError, OSError, ValueError) as exc:
            return self._result(Outcome.ERROR, str(exc))

    def _run(self, *, dry_run: bool) -> Result:
        t = self.t
        image = t.source.image
        service = t.deploy.service
        var = t.deploy.version_var
        env_path = t.deploy.resolved_env_file
        project = self._project()

        if var and not env_path.is_file():
            return self._result(
                Outcome.ERROR, f"No env file at {env_path}. Set deploy.env_file to the app's .env."
            )

        compose_text = read_text(project.file)
        current = compose_file.current_tag(compose_text, service, image)
        newest = self._latest()
        newest_s = str(newest)
        current_v = Version.parse(current)
        paused = self.state.is_paused(t.name)
        now = self.clock()

        # Already on the newest version (or newer)
        if current_v is not None and not newest > current_v:
            env_text = read_text(env_path) if var else None
            env_current = env_file.get_var(env_text, var) if var and env_text is not None else None
            if not var or env_current == current:
                self._say(f"Up to date ({current}).")
                self._prune(current, dry_run=dry_run)
                return Result(t.name, Outcome.UP_TO_DATE, f"Up to date ({current}).", current)
            return self._fix_env(
                project, current, env_current, dry_run=dry_run, paused=paused, now=now
            )

        if self.state.is_failed(t.name, newest_s):
            # The bash script never got to remove failed images in this case
            self._prune(current, dry_run=dry_run)
            return self._result(
                Outcome.SKIPPED,
                f"{newest_s} failed its health check before. Skipping it. "
                f"Run 'autodeploy-agent clear-failed {t.name} {newest_s}' to retry.",
                newest_s,
            )

        decision = decide_deploy(
            Facts(
                version=newest_s,
                bump=bump_kind(current_v, newest),
                approved=self.state.is_approved(t.name, newest_s),
                paused=paused,
            ),
            allow_bumps=t.policy.allow_bumps,
            windows=t.policy.windows,
            now=now,
        )
        if decision.action == "skip":
            return self._result(
                Outcome.SKIPPED, f"Not updating to {newest_s}: {decision.reason}.", newest_s
            )
        if decision.action == "defer":
            until = decision.until.strftime("%Y-%m-%d %H:%M") if decision.until else "later"
            return self._result(
                Outcome.DEFERRED, f"{newest_s} waits until {until} ({decision.reason}).", newest_s
            )
        if decision.action == "hold":
            if not dry_run and self.state.record_hold(t.name, newest_s, decision.reason):
                self.alerts.send(
                    t.name,
                    "waiting for approval",
                    f"{image}:{newest_s} is available. {current} is running.\n\n"
                    f"{decision.reason}.\n\nTo deploy it, run on {self.alerts.host}:\n\n"
                    f"  sudo autodeploy-agent approve {t.name} {newest_s}\n",
                    version=newest_s,
                )
            return self._result(Outcome.HELD, f"Holding {newest_s}: {decision.reason}.", newest_s)

        # Without a healthcheck the container never reports "healthy" and
        # every update would roll back
        config = self.docker.compose_config(project)
        svc = (config.get("services") or {}).get(service) or {}
        health = svc.get("healthcheck")
        if not health or health.get("disable"):
            return self._result(
                Outcome.ERROR,
                f"{project.file} has no healthcheck for '{service}'. "
                "Add one: the agent needs it to know whether a version works.",
            )

        self._say(f"Updating {current} -> {newest_s} ({project.file})")
        if dry_run:
            return Result(
                t.name, Outcome.DRY_RUN, f"DRY RUN: would update {current} -> {newest_s}.", newest_s
            )
        return self._deploy(project, compose_text, current, newest_s)

    # --- env-only fix ---------------------------------------------------
    def _fix_env(
        self,
        project: ComposeProject,
        current: str,
        env_current: str | None,
        *,
        dry_run: bool,
        paused: bool,
        now: datetime,
    ) -> Result:
        t = self.t
        var = t.deploy.version_var
        assert var
        env_path = t.deploy.resolved_env_file
        self._say(
            f"Image is up to date ({current}), but {var} in {env_path} is "
            f"'{env_current or ''}'. Setting it to {current}."
        )
        decision = decide_restart(paused=paused, windows=t.policy.windows, now=now)
        if decision.action == "skip":
            return self._result(Outcome.SKIPPED, f"Not restarting: {decision.reason}.")
        if decision.action == "defer":
            until = decision.until.strftime("%Y-%m-%d %H:%M") if decision.until else "later"
            return self._result(
                Outcome.DEFERRED, f"Restart waits until {until} ({decision.reason})."
            )
        if dry_run:
            return Result(t.name, Outcome.DRY_RUN, f"DRY RUN: would set {var}={current}.", current)
        write_text_preserving(env_path, env_file.set_var(read_text(env_path), var, current))
        self.docker.compose_up(project, t.deploy.service)
        healthy, status = self._wait_healthy(project)
        if healthy:
            self._prune(current, dry_run=False)
            return self._result(Outcome.ENV_FIXED, f"{var} set to {current}.", current)
        message = f"Container is not healthy ({status}) after setting {var}. Check the server."
        self.alerts.send(t.name, "not healthy", message, version=current)
        return self._result(Outcome.ERROR, message, current)

    # --- deploy and rollback --------------------------------------------
    def _deploy(self, project: ComposeProject, compose_text: str, current: str, new: str) -> Result:
        t = self.t
        var = t.deploy.version_var
        env_path = t.deploy.resolved_env_file
        env_text = read_text(env_path) if var else None

        digest = self.registry.digest(new)
        user, token = self.login
        if user and token:
            host, _ = split_image(t.source.image)
            self.docker.login(host, user, token)

        backups = self.state.path.parent / "backups" / t.name
        write_private(backups / f"{project.file.name}.{current}", compose_text)
        if env_text is not None:
            # The env file holds secrets: its copy is readable by its owner only
            write_private(backups / f"env.{current}", env_text)

        deploy_id = self.state.start_deploy(t.name, current, new, digest)
        try:
            write_text_preserving(
                project.file,
                compose_file.set_tag(compose_text, t.deploy.service, t.source.image, new),
            )
            if var and env_text is not None:
                write_text_preserving(env_path, env_file.set_var(env_text, var, new))
            self.docker.compose_pull(project, t.deploy.service)
            self.docker.compose_up(project, t.deploy.service)
            healthy, status = self._wait_healthy(project)
            problem = None if healthy else f"container status {status}"
        except (DockerError, ComposeError, OSError, ValueError) as exc:
            healthy, problem = False, str(exc)

        if healthy:
            self.docker.image_prune()
            self.state.finish_deploy(deploy_id, "deployed")
            if self.on_success_alert:
                self.alerts.send(t.name, "deployed", f"{current} -> {new} is healthy.", version=new)
            self._prune(new, dry_run=False)
            return self._result(Outcome.DEPLOYED, f"Deployed {new}.", new)

        return self._rollback(project, compose_text, env_text, current, new, problem, deploy_id)

    def _rollback(
        self,
        project: ComposeProject,
        compose_text: str,
        env_text: str | None,
        current: str,
        new: str,
        problem: str | None,
        deploy_id: int,
    ) -> Result:
        t = self.t
        self._say(
            f"{new} did not become healthy ({problem}). Rolling back to {current}.",
            level=logging.ERROR,
        )
        try:
            logs = self.docker.compose_logs(project, t.deploy.service, LOG_TAIL)
        except DockerError as exc:
            logs = f"(could not read logs: {exc})"
        for line in logs.splitlines():
            self._say(f"  {line}", level=logging.WARNING)
        self.state.add_failed(t.name, new)

        rollback_ok, status = False, "not started"
        try:
            write_text_preserving(project.file, compose_text)
            if env_text is not None:
                write_text_preserving(t.deploy.resolved_env_file, env_text)
            self.docker.compose_up(project, t.deploy.service)
            rollback_ok, status = self._wait_healthy(project)
        except (DockerError, OSError) as exc:
            status = str(exc)

        details = (
            f"{t.source.image}:{new} did not become healthy: {problem}.\n"
            f"It is marked as failed and won't be tried again until you run:\n"
            f"  sudo autodeploy-agent clear-failed {t.name} {new}\n\n"
            f"Last {LOG_TAIL} log lines of '{t.deploy.service}':\n\n{logs}\n"
        )
        if rollback_ok:
            self.state.finish_deploy(deploy_id, "rolled back", problem)
            self._prune(current, dry_run=False)
            self.alerts.send(
                t.name, "rolled back", f"Rolled back to {current}.\n\n{details}", version=new
            )
            return self._result(Outcome.ROLLED_BACK, f"Rolled back to {current}.", new)
        self.state.finish_deploy(deploy_id, "rollback failed", f"{problem}; rollback: {status}")
        self.alerts.send(
            t.name,
            "ROLLBACK FAILED",
            f"The rollback to {current} is not healthy either ({status}). "
            f"Check the server now.\n\n{details}",
            version=new,
        )
        return self._result(
            Outcome.ROLLBACK_FAILED,
            f"Rollback to {current} is not healthy either ({status}). Check the server.",
            new,
        )

    # --- image pruning --------------------------------------------------
    def _prune(self, running: str, *, dry_run: bool) -> None:
        if not is_version(running):
            return
        try:
            tags = self.docker.image_tags(self.t.source.image)
        except DockerError as exc:
            self._say(f"Could not list local images: {exc}", level=logging.WARNING)
            return
        old = images_to_remove(
            tags,
            running=running,
            keep=self.t.policy.keep_images,
            failed=set(self.state.failed_versions(self.t.name)),
        )
        if not old:
            return
        if dry_run:
            self._say(f"DRY RUN: would remove old images: {' '.join(old)}")
            return
        for version in old:
            if self.docker.image_remove(f"{self.t.source.image}:{version}"):
                self._say(f"Removed old image {version}.")
            else:
                self._say(f"Could not remove old image {version}. A container may still use it.")


def images_to_remove(tags: list[str], *, running: str, keep: int, failed: set[str]) -> list[str]:
    """Local versions to delete.

    Keeps the running version and the keep - 1 versions before it. Newer
    versions are removed only if they failed their health check.
    """
    run_v = Version.parse(running)
    if run_v is None:
        return []
    versions = sorted({v for v in (Version.parse(t) for t in tags) if v is not None})
    older = [v for v in versions if v < run_v]
    keep_older = keep - 1
    remove = older[: max(0, len(older) - keep_older)]
    remove += [v for v in versions if v > run_v and str(v) in failed]
    return [str(v) for v in remove]
