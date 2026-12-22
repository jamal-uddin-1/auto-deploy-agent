from __future__ import annotations

import os
import smtplib
from datetime import timedelta
from pathlib import Path

import pytest

from agentkit.durations import format_duration, parse_duration
from agentkit.envfile import load_env_file, parse_env
from agentkit.notify import NotifyError
from agentkit.notify.email import EmailNotifier, EmailSettings


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90s", 90), ("5m", 300), ("1h30m", 5400), ("2d", 172800), ("180", 180), (45, 45)],
)
def test_parse_duration(text: str | int, seconds: int) -> None:
    assert parse_duration(text) == timedelta(seconds=seconds)


@pytest.mark.parametrize("text", ["", "5x", "m5", "-1", "1h 30q"])
def test_bad_duration(text: str) -> None:
    with pytest.raises(ValueError):
        parse_duration(text)


def test_format_duration() -> None:
    assert format_duration(timedelta(minutes=15)) == "15m"
    assert format_duration(timedelta(seconds=45)) == "45s"
    assert format_duration(timedelta(hours=1, minutes=30)) == "1h30m"


def test_parse_env() -> None:
    text = "# comment\n\nA=1\nexport B = two \nC=\"quoted value\"\nD='x'\nbroken\n"
    assert parse_env(text) == {"A": "1", "B": "two", "C": "quoted value", "D": "x"}


def test_load_env_file_does_not_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AK_EXISTING", "keep")
    monkeypatch.delenv("AK_NEW", raising=False)
    path = tmp_path / "secrets.env"
    path.write_text("AK_EXISTING=replace\nAK_NEW=set\n")
    assert load_env_file(path) == ["AK_NEW"]
    assert os.environ["AK_EXISTING"] == "keep"
    assert os.environ["AK_NEW"] == "set"
    assert load_env_file(tmp_path / "missing.env") == []


class FakeSMTP:
    instances: list[FakeSMTP] = []

    def __init__(self, settings: EmailSettings, fail: bool = False):
        self.settings = settings
        self.fail = fail
        self.actions: list[str] = []
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        self.actions.append("quit")

    def starttls(self, context: object = None) -> None:
        self.actions.append("starttls")

    def login(self, user: str, password: str) -> None:
        if self.fail:
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
        self.actions.append(f"login {user}")

    def send_message(self, msg: object) -> None:
        self.messages.append(msg)


def settings(**kw: object) -> EmailSettings:
    base = {
        "host": "smtp.example.com",
        "port": 587,
        "sender": "agent@example.com",
        "recipients": ("ops@example.com", "dev@example.com"),
        "username": "agent",
        "password": "pw",
    }
    base.update(kw)
    return EmailSettings(**base)  # type: ignore[arg-type]


def test_email_starttls_login_send() -> None:
    FakeSMTP.instances.clear()
    notifier = EmailNotifier(settings(), smtp_factory=FakeSMTP)
    notifier.send("[x] subject", "body text")
    smtp = FakeSMTP.instances[0]
    assert smtp.actions == ["starttls", "login agent", "quit"]
    msg = smtp.messages[0]
    assert msg["Subject"] == "[x] subject"
    assert msg["To"] == "ops@example.com, dev@example.com"
    assert msg.get_content().strip() == "body text"


def test_email_failure_raises_notify_error() -> None:
    notifier = EmailNotifier(settings(), smtp_factory=lambda s: FakeSMTP(s, fail=True))
    with pytest.raises(NotifyError, match="smtp.example.com:587"):
        notifier.send("s", "b")


def test_email_password_not_in_repr() -> None:
    assert "pw" not in repr(settings())
