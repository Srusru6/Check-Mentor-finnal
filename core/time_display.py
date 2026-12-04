"""Display helpers: all user-facing timestamps use China Standard Time.

Storage remains UTC (epoch seconds or ISO-8601 with an explicit offset).  The
web UI, generated homepages and dashboards convert to ``Asia/Shanghai`` when
rendering so administrators see one consistent timezone regardless of where
the server or browser is located.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

CHINA_TZ = ZoneInfo("Asia/Shanghai")


def as_china_datetime(value: Any) -> datetime | None:
    """Parse a stored timestamp and convert it to China Standard Time.

    Accepted forms include epoch seconds, aware/naive ``datetime`` objects,
    ISO-8601 strings with ``Z`` or an offset, and the space-separated form
    used by a few generated artefacts.  Naive values are treated as UTC,
    matching the storage contract.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(CHINA_TZ)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).astimezone(
                CHINA_TZ
            )
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        # A few artefacts use "YYYY-MM-DD HH:MM" without a timezone.
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(CHINA_TZ)


def format_china_time(
    value: Any,
    fmt: str = "%Y-%m-%d %H:%M",
    *,
    fallback: str = "—",
) -> str:
    """Format a stored timestamp in China Standard Time.

    Unparseable non-empty strings are returned unchanged so IDs or already
    localized labels are not silently replaced.
    """
    parsed = as_china_datetime(value)
    if parsed is not None:
        return parsed.strftime(fmt)
    text = str(value or "").strip()
    return text or fallback
