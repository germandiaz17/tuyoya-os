"""Optional quiet hours for automatic customer messages (Bogotá time). Off by default."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def is_quiet(now: datetime, tz: str, before_hour: int, after_hour: int) -> bool:
    local = now.astimezone(ZoneInfo(tz))
    return local.hour < before_hour or local.hour >= after_hour


def next_send_time(now: datetime, tz: str, before_hour: int, after_hour: int) -> datetime:
    """Return `now` if sending is allowed, otherwise the next 7:00 local time."""
    if not is_quiet(now, tz, before_hour, after_hour):
        return now
    local = now.astimezone(ZoneInfo(tz))
    start = local.replace(hour=before_hour, minute=0, second=0, microsecond=0)
    if local.hour >= after_hour:
        start += timedelta(days=1)
    return start
