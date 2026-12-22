from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from autodeploy_agent.state import State

from fakes import (
    COMPOSE,
    ENV,
    TZ,
    Env,
    FakeClock,
    FakeDocker,
    FakeNotifier,
    FakeRegistry,
    make_config,
)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    app = tmp_path / "app"
    app.mkdir()
    compose = app / "docker-compose.yml"
    compose.write_text(COMPOSE)
    dotenv = app / ".env"
    dotenv.write_text(ENV)
    dotenv.chmod(0o640)
    config = make_config(tmp_path)
    return Env(
        root=tmp_path,
        compose=compose,
        env=dotenv,
        config=config,
        docker=FakeDocker(local_tags=["1.2.0"], running_tag="1.2.0"),
        registry=FakeRegistry(),
        notifier=FakeNotifier(),
        # A Saturday at noon
        clock=FakeClock(datetime(2026, 12, 19, 12, 0, tzinfo=TZ)),
        state=State(tmp_path / "state" / "state.db"),
    )
