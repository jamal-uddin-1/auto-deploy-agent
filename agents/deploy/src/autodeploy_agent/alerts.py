"""Send alerts (email) with rate limiting. Sending never blocks or breaks a deploy."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from agentkit.durations import format_duration
from agentkit.notify import Notifier, NotifyError

from .state import State

log = logging.getLogger(__name__)


class Alerts:
    def __init__(
        self,
        notifier: Notifier | None,
        state: State,
        *,
        host: str,
        rate_limit: timedelta,
        clock: Callable[[], datetime],
    ):
        self.notifier = notifier
        self.state = state
        self.host = host
        self.rate_limit = rate_limit
        self.clock = clock

    def subject(self, target: str, event: str, version: str | None) -> str:
        tail = f" {version}" if version else ""
        return f"[autodeploy-agent] {self.host} {target}: {event}{tail}"

    def send(self, target: str, event: str, body: str, *, version: str | None = None) -> bool:
        """Send one alert. Returns True if it was handed to the mail server."""
        subject = self.subject(target, event, version)
        if self.notifier is None:
            log.info("No email configured; not sending: %s", subject)
            return False
        key = (target, event, version or "")
        now = self.clock()
        last = self.state.alert_last_sent(*key)
        if last is not None and now - last < self.rate_limit:
            self.state.alert_suppressed(*key)
            log.info(
                "Not sending '%s': one was sent less than %s ago",
                subject,
                format_duration(self.rate_limit),
            )
            return False
        suppressed = self.state.alert_pending(*key)
        if suppressed:
            body += (
                f"\n\n({suppressed} more alert(s) like this one were not emailed in the"
                f" {format_duration(self.rate_limit)} before this. See the journal.)"
            )
        try:
            self.notifier.send(subject, body)
        except NotifyError as exc:
            log.error("%s", exc)
            return False
        self.state.alert_sent(*key, now)
        log.info("Sent email: %s", subject)
        return True
