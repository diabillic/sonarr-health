"""Notifications: Discord embeds, or any Apprise URL as markdown (see notice.py)."""

from __future__ import annotations

import logging

from .bus import push_alert
from .findings import Finding
from .notice import Outbox, digest
from .state import State

log = logging.getLogger(__name__)

AUTHOR = "Sonarr agent"


class Notifier:
    def __init__(self, urls: list[str], renotify_hours: int, state: State, dry_run: bool = False,
                 bot_url: str = "", bot_token: str = "", author: str = AUTHOR, agent_id: str = "sonarr"):
        self.renotify_hours = renotify_hours
        self.state = state
        self.dry_run = dry_run  # dry-run "would fix" lines repeat each cycle, so dedupe them too
        self.bot_url, self.bot_token = bot_url, bot_token  # Discord bot first, Apprise as fallback
        self.author, self.agent_id = author, agent_id
        self.outbox = Outbox(urls)
        # From a digest that wasn't delivered: fixes and the diagnosis, which no later cycle finds again.
        # Open issues come back by themselves.
        self.unsent: list[Finding] = []
        self.unsent_diagnosis: str | None = None

    def send(self, findings: list[Finding], diagnosis: str | None = None) -> None:
        """Send one digest per cycle. Fixes always go out; open issues repeat only every renotify_hours.
        Nothing counts as sent until it's delivered."""
        keys = {f.key for f in findings}
        findings = findings + [f for f in self.unsent if f.key not in keys]
        diagnosis = diagnosis or self.unsent_diagnosis
        fresh = [
            f for f in findings
            if (f.resolved and not self.dry_run) or not self.state.within("notified", f.key, self.renotify_hours)
        ]
        if not fresh and not diagnosis:
            return

        msg = digest(self.author, fresh, diagnosis=diagnosis,
                     footer="Dry run: nothing is changed" if self.dry_run else "",
                     fixed_heading="🧪 Would fix (dry run)" if self.dry_run else "✅ Fixed")
        body = msg.markdown()
        log.info("%s\n%s", msg.title, body)
        bot_ok = bool(self.bot_url and push_alert(self.bot_url, self.bot_token, self.agent_id, msg.title, body, fresh,
                                                     diagnosis))
        if bot_ok:
            delivered = True
        elif self.bot_url:  # bot failed: only a real fallback target counts, not "no targets"
            delivered = len(self.outbox) > 0 and self.outbox.send(msg)
        else:
            delivered = self.outbox.send(msg)
        if not delivered:
            self.unsent, self.unsent_diagnosis = [f for f in fresh if f.resolved], diagnosis
            return
        self.unsent, self.unsent_diagnosis = [], None
        for f in fresh:
            self.state.mark("notified", f.key)
