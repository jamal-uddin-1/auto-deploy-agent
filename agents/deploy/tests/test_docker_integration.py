"""End-to-end test against a real Docker daemon. Opt-in: uv run pytest -m docker

Starts a throwaway registry and compose project with unique names, deploys a
good version, then a broken one, and checks the rollback. Everything it
creates is removed at the end. Needs network access once, to pull registry:2
and alpine.
"""

from __future__ import annotations

import subprocess
import textwrap
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from autodeploy_agent.config import Config
from autodeploy_agent.deployer import Outcome
from autodeploy_agent.service import Agent

from fakes import FakeNotifier

pytestmark = pytest.mark.docker


def sh(*args: str, cwd: Path | None = None, input: str | None = None) -> str:
    result = subprocess.run(
        args, cwd=cwd, input=input, capture_output=True, text=True, timeout=600, check=False
    )
    if result.returncode != 0:
        raise AssertionError(f"{' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
    return result.stdout.strip()


@pytest.fixture
def registry() -> Iterator[str]:
    name = f"ada-test-registry-{uuid.uuid4().hex[:8]}"
    sh("docker", "run", "-d", "--name", name, "-p", "127.0.0.1::5000", "registry:2")
    try:
        port = sh("docker", "port", name, "5000/tcp").rsplit(":", 1)[1]
        yield f"localhost:{port}"
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, check=False)


def push(image: str, tag: str, *, healthy: bool, workdir: Path) -> None:
    ok = "touch /ok && " if healthy else ""
    (workdir / "Dockerfile").write_text(
        f'FROM alpine:3.20\nCMD ["sh", "-c", "{ok}exec sleep 3600"]\n'
    )
    sh("docker", "build", "-q", "-t", f"{image}:{tag}", ".", cwd=workdir)
    sh("docker", "push", "-q", f"{image}:{tag}")


def test_deploy_then_rollback(tmp_path: Path, registry: str) -> None:
    project = f"ada-test-{uuid.uuid4().hex[:8]}"
    image = f"{registry}/ada-test/app"
    build = tmp_path / "build"
    build.mkdir()
    app = tmp_path / "app"
    app.mkdir()
    compose = app / "compose.yaml"
    compose.write_text(
        textwrap.dedent(
            f"""\
            name: {project}
            services:
              api:
                image: {image}:1.0.0
                env_file: .env
                stop_grace_period: 1s
                healthcheck:
                  test: ["CMD", "test", "-f", "/ok"]
                  interval: 1s
                  timeout: 1s
                  retries: 2
                  start_period: 1s
            """
        )
    )
    (app / ".env").write_text("APP_VERSION=1.0.0\n")
    config = Config.model_validate(
        {
            "agent": {"state_dir": str(tmp_path / "state"), "secrets_file": None},
            "targets": [
                {
                    "name": "app",
                    "source": {"image": image, "plain_http": True},
                    "deploy": {"compose_dir": str(app), "service": "api"},
                    "policy": {"health_timeout": "40s", "keep_images": 2},
                }
            ],
        }
    )
    notifier = FakeNotifier()
    try:
        push(image, "1.0.0", healthy=True, workdir=build)
        sh("docker", "compose", "up", "-d", "--wait", cwd=app)
        agent = Agent(config, notifier=notifier, host="test")

        [result] = agent.run_once()
        assert result.outcome is Outcome.UP_TO_DATE, result.message

        push(image, "1.1.0", healthy=True, workdir=build)
        [result] = agent.run_once()
        assert result.outcome is Outcome.DEPLOYED, result.message
        assert f"image: {image}:1.1.0" in compose.read_text()
        assert (app / ".env").read_text() == "APP_VERSION=1.1.0\n"

        push(image, "1.2.0", healthy=False, workdir=build)
        [result] = agent.run_once()
        assert result.outcome is Outcome.ROLLED_BACK, result.message
        assert f"image: {image}:1.1.0" in compose.read_text()
        assert (app / ".env").read_text() == "APP_VERSION=1.1.0\n"
        assert notifier.subjects == ["[autodeploy-agent] test app: rolled back 1.2.0"]
        running = sh("docker", "compose", "ps", "--format", "{{.Image}} {{.Health}}", cwd=app)
        assert running == f"{image}:1.1.0 healthy"
        # Pruning after the rollback kept 2 versions (1.1.0 running, 1.0.0
        # before it) and removed the failed 1.2.0
        local = sh("docker", "image", "ls", "--format", "{{.Tag}}", image).split()
        assert sorted(local) == ["1.0.0", "1.1.0"]

        # The broken version is not tried again
        [result] = agent.run_once()
        assert result.outcome is Outcome.SKIPPED

    finally:
        subprocess.run(
            ["docker", "compose", "down", "-v", "--timeout", "1"],
            cwd=app,
            capture_output=True,
            check=False,
        )
        for tag in ("1.0.0", "1.1.0", "1.2.0"):
            subprocess.run(
                ["docker", "image", "rm", "-f", f"{image}:{tag}"], capture_output=True, check=False
            )
