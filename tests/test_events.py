"""Scheduled-event windows: pure date maths, so every edge is cheap to pin down."""

from datetime import UTC, datetime

from app.services import events

# Friday 17:00 UTC for one hour.
FRIDAY = {
    "events.weekday": 4,
    "events.start_hour_utc": 17,
    "events.duration_minutes": 60,
    "events.threshold_relax": 10,
    "events.title": "⚡ Speed-matching hour",
}


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A datetime in the week of 2026-07-20 (Monday), `day` as weekday()."""
    return datetime(2026, 7, 20 + day, hour, minute, tzinfo=UTC)


class TestIsEventNow:
    def test_open_during_the_window(self):
        assert events.is_event_now(FRIDAY, at(4, 17, 30))

    def test_open_exactly_at_the_start(self):
        assert events.is_event_now(FRIDAY, at(4, 17, 0))

    def test_closed_exactly_at_the_end(self):
        assert not events.is_event_now(FRIDAY, at(4, 18, 0))

    def test_closed_before_the_start(self):
        assert not events.is_event_now(FRIDAY, at(4, 16, 59))

    def test_closed_on_other_days(self):
        for day in (0, 1, 2, 3, 5, 6):
            assert not events.is_event_now(FRIDAY, at(day, 17, 30))

    def test_zero_duration_disables_events(self):
        settings = {**FRIDAY, "events.duration_minutes": 0}
        assert not events.is_event_now(settings, at(4, 17, 30))

    def test_window_spilling_past_midnight_stays_open(self):
        settings = {**FRIDAY, "events.start_hour_utc": 23, "events.duration_minutes": 120}
        assert events.is_event_now(settings, at(4, 23, 30))   # Friday night
        assert events.is_event_now(settings, at(5, 0, 30))    # Saturday morning
        assert not events.is_event_now(settings, at(5, 1, 0))  # window closed

    def test_garbage_settings_fall_back_to_defaults(self):
        settings = {**FRIDAY, "events.duration_minutes": "not a number"}
        assert events.is_event_now(settings, at(4, 17, 30))


class TestStartsWithin:
    def test_true_during_the_run_up(self):
        assert events.starts_within(FRIDAY, 60, at(4, 16, 30))

    def test_false_before_the_run_up(self):
        assert not events.starts_within(FRIDAY, 60, at(4, 15, 59))

    def test_false_once_it_has_started(self):
        assert not events.starts_within(FRIDAY, 60, at(4, 17, 0))

    def test_run_up_can_begin_the_previous_day(self):
        settings = {**FRIDAY, "events.start_hour_utc": 0}
        assert events.starts_within(settings, 60, at(3, 23, 30))   # Thursday night
        assert not events.starts_within(settings, 60, at(3, 22, 30))


class TestReadings:
    def test_threshold_relax_is_never_negative(self):
        assert events.threshold_relax({**FRIDAY, "events.threshold_relax": -5}) == 0.0

    def test_threshold_relax_reads_the_setting(self):
        assert events.threshold_relax({**FRIDAY, "events.threshold_relax": 25}) == 25.0

    def test_title_falls_back_when_blank(self):
        assert events.title({**FRIDAY, "events.title": ""}) == "⚡ Speed-matching hour"

    def test_start_label_is_padded(self):
        assert events.start_time_label({**FRIDAY, "events.start_hour_utc": 9}) == "09:00"
