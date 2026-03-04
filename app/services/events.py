"""Scheduled matching events.

A small user base rarely fails for lack of users — it fails because those users
are never online at the same time. An event is a recurring weekly window that
concentrates everyone into the same hour and relaxes the match threshold while
it runs, so the queue actually clears.

The window logic is pure (settings dict + a timestamp in, bool out) so it is
cheap to call every matchmaker tick and trivial to unit-test.
"""

from datetime import UTC, datetime

DEFAULTS = {
    "events.weekday": 4,          # Friday
    "events.start_hour_utc": 17,
    "events.duration_minutes": 60,
    "events.threshold_relax": 10,
    "events.title": "⚡ Speed-matching hour",
}


def _int(settings: dict, key: str) -> int:
    try:
        return int(settings.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        return int(DEFAULTS[key])


def title(settings: dict) -> str:
    return str(settings.get("events.title") or DEFAULTS["events.title"])


def start_hour(settings: dict) -> int:
    return _int(settings, "events.start_hour_utc") % 24


def weekday(settings: dict) -> int:
    return _int(settings, "events.weekday") % 7


def threshold_relax(settings: dict) -> float:
    return max(0.0, float(_int(settings, "events.threshold_relax")))


def _minutes_into_day(now: datetime) -> int:
    return now.hour * 60 + now.minute


def is_event_now(settings: dict, now: datetime | None = None) -> bool:
    """True while the weekly window is open.

    Windows that run past midnight are handled by also checking whether the
    *previous* day's window is still running.
    """
    now = now or datetime.now(UTC)
    duration = max(0, _int(settings, "events.duration_minutes"))
    if duration <= 0:
        return False
    start = start_hour(settings) * 60
    day = weekday(settings)
    minute = _minutes_into_day(now)

    if now.weekday() == day and start <= minute < start + duration:
        return True
    # Spill-over past midnight into the following day.
    overflow = (start + duration) - 24 * 60
    return overflow > 0 and now.weekday() == (day + 1) % 7 and minute < overflow


def starts_within(settings: dict, minutes: int, now: datetime | None = None) -> bool:
    """True during the `minutes`-long run-up to the window opening."""
    now = now or datetime.now(UTC)
    if _int(settings, "events.duration_minutes") <= 0 or minutes <= 0:
        return False
    start = start_hour(settings) * 60
    minute = _minutes_into_day(now)

    if now.weekday() == weekday(settings) and start - minutes <= minute < start:
        return True
    # Run-up that begins on the previous calendar day.
    lead_in = minutes - start
    return (
        lead_in > 0
        and now.weekday() == (weekday(settings) - 1) % 7
        and minute >= 24 * 60 - lead_in
    )


def start_time_label(settings: dict) -> str:
    return f"{start_hour(settings):02d}:00"
