from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from autodeploy_agent import cli
from autodeploy_agent.alerts import Alerts
from autodeploy_agent.config import ConfigError, load_config
from autodeploy_agent.service import Agent, AlreadyRunning, instance_lock
from autodeploy_agent.state import State

from fakes import COMPOSE, ENV, FakeNotifier


def write_config(tmp_path: Path, extra: str = "") -> Path:
    app = tmp_path / "app"
    app.mkdir(exist_ok=True)
    (app / "docker-compose.yml").write_text(COMPOSE)
    (app / ".env").write_text(ENV)
    path = tmp_path / "config.yaml"
    path.write_text(
        textwrap.dedent(
            f"""\
            agent:
              state_dir: {tmp_path / "state"}
              secrets_file: {tmp_path / "secrets.env"}
            registries:
              ghcr.io:
                user_env: TEST_GHCR_USER
                token_env: TEST_GHCR_TOKEN
            targets:
              - name: my-api
                source:
                  image: ghcr.io/example-org/my-api
                deploy:
                  compose_dir: {app}
                  service: api
                policy:
                  deny_windows: ["Mon-Fri 08:00-17:00"]
            """
        )
        + extra
    )
    return path


def test_load_example_config() -> None:
    example = Path(__file__).parents[1] / "deploy" / "config.example.yaml"
    config = load_config(example)
    assert config.targets[0].name == "my-api"
    assert config.notify.email is not None
    assert config.notify.email.sender == "autodeploy-agent@example.com"


def test_config_errors_are_readable(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(
        "targets:\n  - name: Bad Name\n    source: {image: 'Ghcr.io/x:1'}\n"
        "    deploy: {service: api}\n    policy: {deny_windows: [nope]}\n"
    )
    with pytest.raises(ConfigError) as info:
        load_config(path)
    message = str(info.value)
    assert "targets.0.name" in message
    assert "targets.0.source.image" in message
    assert "compose_dir" in message
    assert "unknown window 'nope'" in message


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path, "typo_key: 1\n")
    with pytest.raises(ConfigError, match="typo_key"):
        load_config(path)


def test_registry_login_from_secrets_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_GHCR_USER", raising=False)
    monkeypatch.delenv("TEST_GHCR_TOKEN", raising=False)
    path = write_config(tmp_path)
    (tmp_path / "secrets.env").write_text("TEST_GHCR_USER=bot\nTEST_GHCR_TOKEN='ghp_x'\n")
    config = cli._load(path)
    assert config.registry_login("ghcr.io/example-org/my-api") == ("bot", "ghp_x")
    assert config.registry_login("docker.io/library/nginx") == (None, None)


def test_missing_secret_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_GHCR_USER", raising=False)
    monkeypatch.delenv("TEST_GHCR_TOKEN", raising=False)
    config = load_config(write_config(tmp_path))
    with pytest.raises(ConfigError, match="TEST_GHCR_USER, TEST_GHCR_TOKEN not set"):
        config.registry_login("ghcr.io/example-org/my-api")


def test_cli_validate_approve_pause(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_config(tmp_path))
    assert cli.main(["--config", path, "validate"]) == 0
    assert cli.main(["--config", path, "approve", "my-api", "2.0.0"]) == 0
    assert cli.main(["--config", path, "pause", "my-api"]) == 0
    state = State(tmp_path / "state" / "state.db")
    assert state.is_approved("my-api", "2.0.0")
    assert state.is_paused("my-api")
    assert cli.main(["--config", path, "resume", "my-api"]) == 0
    assert not state.is_paused("my-api")
    assert cli.main(["--config", path, "approve", "nope", "2.0.0"]) == 2
    assert cli.main(["--config", path, "approve", "my-api", "latest"]) == 2
    assert "not a version" in capsys.readouterr().err


def test_legacy_failed_versions_are_imported(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "failed-versions").write_text("1.3.0\n1.4.0\n")
    agent = Agent(config, notifier=FakeNotifier())
    assert agent.state.failed_versions("my-api") == ["1.3.0", "1.4.0"]
    assert (state_dir / "failed-versions.imported").exists()


def test_instance_lock(tmp_path: Path) -> None:
    with instance_lock(tmp_path), pytest.raises(AlreadyRunning), instance_lock(tmp_path):
        pass


def test_alert_rate_limit(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 12, 22, 12, 0, tzinfo=UTC)]
    notifier = FakeNotifier()
    alerts = Alerts(
        notifier,
        State(tmp_path / "s.db"),
        host="h",
        rate_limit=timedelta(minutes=15),
        clock=lambda: now[0],
    )
    assert alerts.send("t", "rolled back", "first", version="1.0.0")
    assert not alerts.send("t", "rolled back", "again", version="1.0.0")
    assert alerts.send("t", "rolled back", "other version", version="1.1.0")
    now[0] += timedelta(minutes=16)
    assert alerts.send("t", "rolled back", "later", version="1.0.0")
    assert "1 more alert(s)" in notifier.sent[-1][1]
