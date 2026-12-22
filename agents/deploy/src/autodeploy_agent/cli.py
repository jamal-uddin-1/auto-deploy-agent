"""Command line: autodeploy-agent <command>."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from agentkit.envfile import load_env_file
from agentkit.logs import setup_logging
from agentkit.notify import NotifyError

from . import __version__, compose_file, env_file
from .config import DEFAULT_CONFIG, Config, ConfigError, load_config
from .docker import ComposeProject, DockerError
from .fileio import read_text
from .service import Agent, AlreadyRunning, instance_lock
from .versions import is_version

log = logging.getLogger("autodeploy_agent")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="autodeploy-agent",
        description="Watches container registries and deploys new versions to Docker Compose.",
    )
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"default {DEFAULT_CONFIG}")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="run as a service: check every poll_interval")

    check = sub.add_parser("check", help="check once now, and deploy if allowed")
    check.add_argument("--dry-run", action="store_true", help="only print what it would do")
    check.add_argument("--target", help="only this target")

    sub.add_parser("status", help="show each target's version, health and state")
    sub.add_parser("validate", help="check the config file and exit")

    for name, help_text in [
        ("approve", "allow a held version (for example a major update)"),
        ("clear-failed", "allow a version that failed its health check to be tried again"),
    ]:
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("target")
        cmd.add_argument("version")

    for name, help_text in [
        ("pause", "stop deploying to a target"),
        ("resume", "deploy to a paused target again"),
    ]:
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("target")

    sub.add_parser("notify-test", help="send a test email")
    return p


def _load(path: Path) -> Config:
    config = load_config(path)
    if config.agent.secrets_file:
        load_env_file(config.agent.secrets_file)
    return config


def _version_arg(version: str) -> str:
    if not is_version(version):
        raise ConfigError(f"'{version}' is not a version like 1.2.3")
    return version


def cmd_status(agent: Agent) -> int:
    for t in agent.config.targets:
        print(f"{t.name}  ({t.source.image}, service '{t.deploy.service}')")
        try:
            file = t.deploy.compose_file or compose_file.find_compose_file(t.deploy.directory)
            tag = compose_file.current_tag(read_text(file), t.deploy.service, t.source.image)
            print(f"  compose file : {file} -> {tag}")
            if t.deploy.version_var:
                env_path = t.deploy.resolved_env_file
                value = env_file.get_var(read_text(env_path), t.deploy.version_var)
                print(f"  {t.deploy.version_var:<13}: {value or '(not set)'}")
            try:
                project = ComposeProject(t.deploy.directory, Path(file))
                cid = agent.docker.compose_container_id(project, t.deploy.service)
                health = agent.docker.container_status(cid) if cid else "not running"
            except DockerError as exc:
                health = f"unknown ({exc})"
            print(f"  container    : {health}")
        except (compose_file.ComposeError, OSError) as exc:
            print(f"  error        : {exc}")
        st = agent.state
        print(f"  paused       : {'yes' if st.is_paused(t.name) else 'no'}")
        failed = st.failed_versions(t.name)
        print(f"  failed       : {', '.join(failed) if failed else '-'}")
        for version, reason in st.holds(t.name):
            print(f"  held         : {version} ({reason})")
        for d in st.recent_deploys(t.name, 3):
            print(
                f"  deploy #{d.id:<4} : {d.from_version} -> {d.to_version}"
                f" {d.result} ({d.started_at})"
            )
        print()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    setup_logging(verbose=args.verbose)
    try:
        config = _load(args.config)
        if args.command == "validate":
            print(f"{args.config}: OK, {len(config.targets)} target(s).")
            return 0
        agent = Agent(config, require_email=args.command in ("run", "check", "notify-test"))

        if args.command == "run":
            agent.run_forever()
            return 0
        if args.command == "check":
            with instance_lock(config.agent.state_dir):
                results = agent.run_once(dry_run=args.dry_run, only=args.target)
            return 1 if any(r.outcome.failed for r in results) else 0
        if args.command == "status":
            return cmd_status(agent)

        if args.command in ("approve", "clear-failed", "pause", "resume"):
            config.target(args.target)  # must exist
        if args.command == "approve":
            agent.state.approve(args.target, _version_arg(args.version))
            print(f"Approved {args.target} {args.version}. It deploys at the next check.")
        elif args.command == "clear-failed":
            if agent.state.clear_failed(args.target, _version_arg(args.version)):
                print(f"Cleared {args.version}. It will be tried again at the next check.")
            else:
                print(f"{args.version} was not marked as failed for {args.target}.")
        elif args.command == "pause":
            agent.state.pause(args.target)
            print(f"Paused {args.target}.")
        elif args.command == "resume":
            print(
                f"Resumed {args.target}."
                if agent.state.resume(args.target)
                else f"{args.target} was not paused."
            )
        elif args.command == "notify-test":
            if agent.notifier is None:
                print("No email is configured (notify.email in the config).")
                return 1
            agent.notifier.send(
                agent.alerts.subject("test", "test email", None),
                "This is a test email from autodeploy-agent. Email alerts work.",
            )
            print("Test email sent.")
        return 0
    except AlreadyRunning as exc:
        print(exc)
        return 0
    except (ConfigError, NotifyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except PermissionError as exc:
        print(f"error: {exc}. Run it with sudo.", file=sys.stderr)
        return 2
