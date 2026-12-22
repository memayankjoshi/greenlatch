"""The last quota reading each host reported. In the home folder, because all projects share it.

Readings come only from what a host prints during a normal run; nothing here asks a provider.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

# Windows that stop every model. A per-model one (seven_day_opus) must not block the others.
SHARED = ("five_hour", "seven_day")


def _path() -> Path:
    return Path.home() / ".greenlatch" / "quota.json"


def load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(host: str, reading: dict) -> None:
    # shortcut: no lock, the last writer wins; add one when a second host reports its quota.
    path = _path()
    temp = path.with_suffix(f".{secrets.token_hex(8)}")
    try:
        path.parent.mkdir(exist_ok=True)
        text = json.dumps({**load(), host: {**reading, "seen": time.time()}})
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    except OSError:  # a lost reading must not cost the user the run
        temp.unlink(missing_ok=True)


def used_up_until(host: str) -> float | None:
    until = (load().get(host) or {}).get("blocked_until")
    return until if until and until > time.time() else None


def when(moment: float) -> str:
    return f"{datetime.fromtimestamp(moment):%a %d %b %H:%M}"


def _number(value) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def from_claude(info) -> dict | None:
    """A reading from Claude Code's `rate_limit_event`. Older versions report a single window."""
    if not isinstance(info, dict):
        return None
    name, resets = info.get("rateLimitType"), _number(info.get("resetsAt"))
    found = info.get("unifiedWindows")
    windows = {
        key: [_number(row.get("utilization")), row["resetsAt"]]
        for key, row in (found if isinstance(found, dict) else {name: info}).items()
        if isinstance(key, str) and isinstance(row, dict) and _number(row.get("resetsAt"))
    }
    blocked = info.get("status") == "rejected" and name in SHARED
    if not windows and not (blocked and resets):
        return None
    return {"windows": windows, "blocked_until": resets if blocked else None}
