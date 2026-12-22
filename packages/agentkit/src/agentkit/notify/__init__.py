"""Notifications: a common interface, and an email implementation in agentkit.notify.email."""

from __future__ import annotations

import logging
from typing import Protocol

log = logging.getLogger(__name__)


class NotifyError(Exception):
    """A notification could not be delivered."""


class Notifier(Protocol):
    def send(self, subject: str, body: str) -> None:
        """Deliver one message. Raises NotifyError on failure."""


class LogNotifier:
    """Writes notifications to the log only. Used when no email is configured."""

    def send(self, subject: str, body: str) -> None:
        log.info("Notification: %s", subject)
