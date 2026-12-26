"""Daily quiet windows: times when the services this agent checks are expected to be down.

QUIET_WINDOWS is a comma-separated list of HH:MM-HH:MM in the machine's local time, e.g. "05:00-05:30" while a
nightly backup stops containers. Check cycles are skipped inside a window, so whatever is still wrong
afterwards is reported by the first cycle after it.
"""

from __future__ import annotations

import os
import re
from datetime import datetime

NAME = "QUIET_WINDOWS"


def windows(raw: str | None = None) -> list[tuple[int, int]]:
    """"05:00-05:30,23:50-00:20" -> [(300, 330), (1430, 20)]: minutes after midnight, end exclusive."""
    out = []
    for part in (os.environ.get(NAME, "") if raw is None else raw).split(","):
        if not part.strip():
            continue
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)", part.strip())
        if not m:
            raise SystemExit(f"{NAME}: {part.strip()!r} is not HH:MM-HH:MM")
        h1, m1, h2, m2 = map(int, m.groups())
        out.append((h1 * 60 + m1, h2 * 60 + m2))
    return out


def active(spans: list[tuple[int, int]], now: datetime | None = None) -> bool:
    now = now or datetime.now()
    m = now.hour * 60 + now.minute
    return any(a <= m < b if a <= b else m >= a or m < b for a, b in spans)
