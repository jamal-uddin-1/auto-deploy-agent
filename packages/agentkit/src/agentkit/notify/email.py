"""Send notifications by email over SMTP."""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, Literal

from . import NotifyError

Security = Literal["starttls", "tls", "none"]


@dataclass(frozen=True)
class EmailSettings:
    host: str
    port: int
    sender: str
    recipients: tuple[str, ...]
    security: Security = "starttls"
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    timeout: float = 30.0


SmtpFactory = Callable[[EmailSettings], Any]


def _default_smtp(settings: EmailSettings) -> smtplib.SMTP:
    if settings.security == "tls":
        return smtplib.SMTP_SSL(
            settings.host,
            settings.port,
            timeout=settings.timeout,
            context=ssl.create_default_context(),
        )
    return smtplib.SMTP(settings.host, settings.port, timeout=settings.timeout)


class EmailNotifier:
    def __init__(self, settings: EmailSettings, smtp_factory: SmtpFactory | None = None):
        if not settings.recipients:
            raise ValueError("email needs at least one recipient")
        self.settings = settings
        self._smtp_factory = smtp_factory or _default_smtp

    def build_message(self, subject: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.settings.sender
        msg["To"] = ", ".join(self.settings.recipients)
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.settings.sender.rpartition("@")[2] or None)
        msg.set_content(body)
        return msg

    def send(self, subject: str, body: str) -> None:
        msg = self.build_message(subject, body)
        s = self.settings
        try:
            with self._smtp_factory(s) as smtp:
                if s.security == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
                if s.username:
                    smtp.login(s.username, s.password or "")
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifyError(f"could not send email via {s.host}:{s.port}: {exc}") from exc
