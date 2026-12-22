from __future__ import annotations

from datetime import datetime

from autodeploy_agent.deployer import Outcome, images_to_remove

from fakes import COMPOSE, ENV, IMAGE, TZ, Env, make_config


def test_up_to_date_changes_nothing(env: Env) -> None:
    result = env.deployer().run()
    assert result.outcome is Outcome.UP_TO_DATE
    assert env.compose.read_text() == COMPOSE
    assert env.env.read_text() == ENV
    assert not [c for c in env.docker.calls if c[0] in ("pull", "up")]


def test_deploys_new_patch_version(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")

    result = env.deployer().run()

    assert result.outcome is Outcome.DEPLOYED, result.message
    assert env.compose_tag() == "1.2.1"
    # Only the api service's line changed; the worker keeps its tag
    assert f"image: {IMAGE}:1.2.0" in env.compose.read_text()
    assert '"   # managed by autodeploy-agent' in env.compose.read_text()
    assert env.env.read_text() == "DB_URL=postgres://user:secret@db/app\nAPP_VERSION=1.2.1\n"
    assert ("pull", "api", "1.2.1") in env.docker.calls
    assert ("up", "api", "1.2.1") in env.docker.calls
    deploy = env.state.recent_deploys("my-api")[0]
    assert (deploy.from_version, deploy.to_version, deploy.result) == ("1.2.0", "1.2.1", "deployed")
    assert deploy.digest and deploy.digest.startswith("sha256:")


def test_keeps_env_file_mode(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")
    env.deployer().run()
    assert env.env.stat().st_mode & 0o777 == 0o640


def test_backups_are_private(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")
    env.deployer().run()
    backup = env.root / "state" / "backups" / "my-api" / "env.1.2.0"
    assert backup.read_text() == ENV
    assert backup.stat().st_mode & 0o777 == 0o600


def test_unhealthy_version_rolls_back(env: Env) -> None:
    env.registry.tags.append("1.3.0")  # never healthy

    result = env.deployer().run()

    assert result.outcome is Outcome.ROLLED_BACK
    assert env.compose.read_text() == COMPOSE
    assert env.env.read_text() == ENV
    assert env.docker.running_tag == "1.2.0"
    assert env.state.is_failed("my-api", "1.3.0")
    assert env.state.recent_deploys("my-api")[0].result == "rolled back"
    [(subject, body)] = env.notifier.sent
    assert subject == "[autodeploy-agent] testhost my-api: rolled back 1.3.0"
    assert "could not connect to database" in body
    assert "clear-failed my-api 1.3.0" in body


def test_failed_pull_rolls_back(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.fail_pull = True
    result = env.deployer().run()
    assert result.outcome is Outcome.ROLLED_BACK
    assert env.compose.read_text() == COMPOSE


def test_failed_version_is_not_retried(env: Env) -> None:
    env.registry.tags.append("1.3.0")
    env.deployer().run()
    env.docker.calls.clear()

    result = env.deployer().run()

    assert result.outcome is Outcome.SKIPPED
    assert not [c for c in env.docker.calls if c[0] in ("pull", "up")]


def test_clear_failed_allows_retry(env: Env) -> None:
    env.registry.tags.append("1.3.0")
    env.deployer().run()
    env.state.clear_failed("my-api", "1.3.0")
    env.docker.healthy.add("1.3.0")
    assert env.deployer().run().outcome is Outcome.DEPLOYED


def test_rollback_failure_is_critical(env: Env) -> None:
    env.registry.tags.append("1.3.0")
    env.docker.healthy.clear()
    result = env.deployer().run()
    assert result.outcome is Outcome.ROLLBACK_FAILED
    assert "ROLLBACK FAILED" in env.notifier.subjects[0]


def test_dry_run_changes_nothing(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    result = env.deployer().run(dry_run=True)
    assert result.outcome is Outcome.DRY_RUN
    assert "1.2.0 -> 1.2.1" in result.message
    assert env.compose.read_text() == COMPOSE
    assert env.env.read_text() == ENV
    assert env.state.recent_deploys("my-api") == []


def test_no_healthcheck_refuses(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.has_healthcheck = False
    result = env.deployer().run()
    assert result.outcome is Outcome.ERROR
    assert "no healthcheck" in result.message
    assert env.compose.read_text() == COMPOSE


def test_major_update_is_held_and_notified_once(env: Env) -> None:
    env.registry.tags.append("2.0.0")
    assert env.deployer().run().outcome is Outcome.HELD
    assert env.deployer().run().outcome is Outcome.HELD
    assert env.compose_tag() == "1.2.0"
    [(subject, body)] = env.notifier.sent
    assert "waiting for approval 2.0.0" in subject
    assert "approve my-api 2.0.0" in body


def test_approved_major_update_deploys(env: Env) -> None:
    env.registry.tags.append("2.0.0")
    env.docker.healthy.add("2.0.0")
    env.deployer().run()
    env.state.approve("my-api", "2.0.0")
    assert env.deployer().run().outcome is Outcome.DEPLOYED
    assert env.state.holds("my-api") == []


def test_deny_window_defers(env: Env) -> None:
    env.config = make_config(env.root, deny_windows=["2026-12-18..2026-12-20"])
    env.registry.tags.append("1.2.1")
    result = env.deployer().run()
    assert result.outcome is Outcome.DEFERRED
    assert "2026-12-21 00:00" in result.message
    assert env.compose_tag() == "1.2.0"


def test_after_deny_window_deploys(env: Env) -> None:
    env.config = make_config(env.root, deny_windows=["Sat-Sun 00:00-24:00"])
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")
    assert env.deployer().run().outcome is Outcome.DEFERRED
    env.clock.now = datetime(2026, 12, 21, 9, 0, tzinfo=TZ)  # Monday
    assert env.deployer().run().outcome is Outcome.DEPLOYED


def test_paused_target_is_skipped(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.state.pause("my-api")
    assert env.deployer().run().outcome is Outcome.SKIPPED
    env.state.resume("my-api")
    env.docker.healthy.add("1.2.1")
    assert env.deployer().run().outcome is Outcome.DEPLOYED


def test_env_version_mismatch_is_fixed(env: Env) -> None:
    env.env.write_text("DB_URL=x\nAPP_VERSION=1.1.0")  # no newline at the end
    result = env.deployer().run()
    assert result.outcome is Outcome.ENV_FIXED
    assert env.env.read_text() == "DB_URL=x\nAPP_VERSION=1.2.0\n"
    assert ("up", "api", "1.2.0") in env.docker.calls


def test_env_version_missing_is_added(env: Env) -> None:
    env.env.write_text("DB_URL=x\n")
    assert env.deployer().run().outcome is Outcome.ENV_FIXED
    assert env.env.read_text() == "DB_URL=x\nAPP_VERSION=1.2.0\n"


def test_non_version_tag_moves_to_a_version(env: Env) -> None:
    env.compose.write_text(COMPOSE.replace(f'"{IMAGE}:1.2.0"', f'"{IMAGE}:latest"'))
    env.docker.healthy.add("1.2.0")
    result = env.deployer().run()
    assert result.outcome is Outcome.DEPLOYED
    assert env.compose_tag() == "1.2.0"


def test_missing_env_file_is_an_error(env: Env) -> None:
    env.env.unlink()
    result = env.deployer().run()
    assert result.outcome is Outcome.ERROR
    assert "No env file" in result.message


def test_registry_outage_alerts_once_then_recovery(env: Env) -> None:
    env.registry.down = True
    for _ in range(5):
        assert env.deployer().run().outcome is Outcome.ERROR
    assert env.notifier.subjects == ["[autodeploy-agent] testhost my-api: registry unreachable"]
    env.registry.down = False
    assert env.deployer().run().outcome is Outcome.UP_TO_DATE
    assert env.notifier.subjects[-1].endswith("registry reachable again")


def test_mail_failure_does_not_stop_rollback(env: Env) -> None:
    env.notifier.broken = True
    env.registry.tags.append("1.3.0")
    assert env.deployer().run().outcome is Outcome.ROLLED_BACK
    assert env.compose.read_text() == COMPOSE


def test_login_used_when_configured(env: Env) -> None:
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")
    env.deployer(login=("bot", "secret-token")).run()
    assert ("login", "ghcr.io", "bot") in env.docker.calls


def test_prunes_old_images_after_deploy(env: Env) -> None:
    env.docker.local_tags = ["1.0.0", "1.1.0", "1.1.1", "1.1.2", "1.1.3", "1.2.0"]
    env.registry.tags.append("1.2.1")
    env.docker.healthy.add("1.2.1")
    env.deployer().run()
    # Running 1.2.1 plus the 4 before it
    assert sorted(env.docker.local_tags) == ["1.1.1", "1.1.2", "1.1.3", "1.2.0", "1.2.1"]


def test_images_to_remove() -> None:
    tags = ["1.0.0", "1.1.0", "1.2.0", "1.3.0", "latest", "1.4.0", "2.0.0"]
    assert images_to_remove(tags, running="1.3.0", keep=2, failed=set()) == ["1.0.0", "1.1.0"]
    assert images_to_remove(tags, running="1.3.0", keep=2, failed={"2.0.0"}) == [
        "1.0.0",
        "1.1.0",
        "2.0.0",
    ]
    assert images_to_remove(tags, running="1.3.0", keep=1, failed=set()) == [
        "1.0.0",
        "1.1.0",
        "1.2.0",
    ]
    # Fewer old versions than keep: nothing removed
    assert (
        images_to_remove(["1.0.0", "1.1.0", "1.2.0"], running="1.2.0", keep=5, failed=set()) == []
    )
    assert images_to_remove(tags, running="latest", keep=1, failed=set()) == []
    # 3 older versions, keep 5: all kept (a negative slice once removed 2 of them)
    three_old = ["1.0.0", "1.1.0", "1.2.0", "1.3.0"]
    assert images_to_remove(three_old, running="1.3.0", keep=5, failed=set()) == []
    assert images_to_remove(three_old, running="1.3.0", keep=3, failed=set()) == ["1.0.0"]


def test_failed_image_is_removed_after_rollback(env: Env) -> None:
    env.registry.tags.append("1.3.0")
    env.deployer().run()
    assert "1.3.0" in env.docker.removed
