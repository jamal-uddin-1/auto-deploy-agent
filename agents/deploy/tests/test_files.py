from __future__ import annotations

import os
from pathlib import Path

import pytest

from autodeploy_agent import compose_file, env_file
from autodeploy_agent.compose_file import ComposeError
from autodeploy_agent.fileio import write_private, write_text_preserving

IMG = "ghcr.io/org/app"


# --- compose file -------------------------------------------------------
@pytest.mark.parametrize(
    "line",
    [
        f"    image: {IMG}:1.0.0",
        f'    image: "{IMG}:1.0.0"',
        f"    image: '{IMG}:1.0.0'",
        f"    image:   {IMG}:1.0.0   # pinned by the agent",
    ],
)
def test_set_tag_keeps_quoting_and_comments(line: str) -> None:
    text = f"services:\n  api:\n{line}\n    restart: always\n"
    new = compose_file.set_tag(text, "api", IMG, "1.1.0")
    assert new == text.replace("1.0.0", "1.1.0")


def test_only_the_named_service_changes() -> None:
    text = (
        "x-common: &common\n  restart: always\n"
        "services:\n"
        f"  worker:\n    image: {IMG}:1.0.0\n"
        f"  api:\n    <<: *common\n    image: {IMG}:1.0.0\n    healthcheck:\n"
        "      test: [CMD, 'true']\n"
        "volumes:\n  data: {}\n"
    )
    new = compose_file.set_tag(text, "api", IMG, "1.1.0")
    assert new.count(f"{IMG}:1.0.0") == 1
    assert new.count(f"{IMG}:1.1.0") == 1
    assert compose_file.current_tag(new, "worker", IMG) == "1.0.0"
    assert compose_file.current_tag(new, "api", IMG) == "1.1.0"


def test_crlf_line_endings_are_kept() -> None:
    text = f"services:\r\n  api:\r\n    image: {IMG}:1.0.0\r\n"
    assert compose_file.set_tag(text, "api", IMG, "1.1.0") == text.replace("1.0.0", "1.1.0")


def test_nested_image_key_is_ignored() -> None:
    text = f"services:\n  api:\n    build:\n      image: something/else:9\n    image: {IMG}:1.0.0\n"
    assert compose_file.current_tag(text, "api", IMG) == "1.0.0"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (f"api:\n  image: {IMG}:1.0.0\n", "services"),
        (f"services:\n  web:\n    image: {IMG}:1.0.0\n", "no service 'api'"),
        ("services:\n  api:\n    build: .\n", "no image"),
        ("services:\n  api:\n    image: ${IMAGE}\n", "no variables"),
        ("services:\n  api:\n    image: other/repo:1.0.0\n", "uses image other/repo"),
        (f"services:\n  api:\n    image: {IMG}@sha256:abc\n", "digest"),
        (f"services:\n  api:\n    image: {IMG}\n", "has no tag"),
    ],
)
def test_refuses_unsafe_shapes(text: str, message: str) -> None:
    with pytest.raises(ComposeError, match=message):
        compose_file.current_tag(text, "api", IMG)


def test_refuses_invalid_tag() -> None:
    text = f"services:\n  api:\n    image: {IMG}:1.0.0\n"
    with pytest.raises(ComposeError, match="invalid tag"):
        compose_file.set_tag(text, "api", IMG, "1.0.0; rm -rf /")


def test_registry_with_port() -> None:
    img = "localhost:5000/app"
    text = f"services:\n  api:\n    image: {img}:2.0.0\n"
    assert compose_file.current_tag(text, "api", img) == "2.0.0"


def test_find_compose_file(tmp_path: Path) -> None:
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    assert compose_file.find_compose_file(tmp_path).name == "compose.yaml"
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    assert compose_file.find_compose_file(tmp_path).name == "docker-compose.yml"
    with pytest.raises(ComposeError):
        compose_file.find_compose_file(tmp_path / "missing")


# --- env file -----------------------------------------------------------
def test_get_var_last_wins_and_quotes() -> None:
    assert env_file.get_var('APP_VERSION=1.0.0\nAPP_VERSION="1.1.0"\n', "APP_VERSION") == "1.1.0"
    assert env_file.get_var("  APP_VERSION = 1.2.0\n", "APP_VERSION") == "1.2.0"
    assert env_file.get_var("OTHER=1\n", "APP_VERSION") is None
    assert env_file.get_var("APP_VERSION_OLD=9\n", "APP_VERSION") is None


def test_set_var_replaces_all_and_appends() -> None:
    text = "A=1\nAPP_VERSION=1.0.0\nB=2\n APP_VERSION=0.9.0\n"
    assert env_file.set_var(text, "APP_VERSION", "1.1.0") == "A=1\nB=2\nAPP_VERSION=1.1.0\n"


def test_set_var_missing_newline_and_empty() -> None:
    assert env_file.set_var("A=1", "APP_VERSION", "1.0.0") == "A=1\nAPP_VERSION=1.0.0\n"
    assert env_file.set_var("", "APP_VERSION", "1.0.0") == "APP_VERSION=1.0.0\n"


def test_set_var_leaves_similar_names() -> None:
    text = "APP_VERSION_OLD=9\n"
    assert env_file.set_var(text, "APP_VERSION", "1.0.0") == text + "APP_VERSION=1.0.0\n"


# --- file writing -------------------------------------------------------
def test_write_preserving_keeps_mode(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("old\n")
    path.chmod(0o600)
    write_text_preserving(path, "new\n")
    assert path.read_text() == "new\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [".env"]  # no temp files left


def test_write_preserving_follows_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.yml"
    real.write_text("a\n")
    link = tmp_path / "docker-compose.yml"
    link.symlink_to(real)
    write_text_preserving(link, "b\n")
    assert link.is_symlink()
    assert real.read_text() == "b\n"


def test_write_private(tmp_path: Path) -> None:
    path = tmp_path / "backups" / "env.1.0.0"
    write_private(path, "SECRET=1\n")
    assert path.stat().st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700
