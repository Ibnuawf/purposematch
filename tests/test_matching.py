"""Unit tests for the pure compatibility engine."""

import time

from app.services.matching import (
    best_pairing,
    compatibility,
    dynamic_threshold,
    hard_filters_pass,
)


def make(uid: int, **overrides) -> dict:
    base = {
        "user_id": uid,
        "tg_id": 1000 + uid,
        "display_name": f"u{uid}",
        "reputation": 100,
        "premium": False,
        "country": "ET",
        "city": "Addis Ababa",
        "timezone": "Africa/Addis_Ababa",
        "languages_spoken": ["english"],
        "languages_learning": [],
        "age_range": "18-24",
        "gender": "male",
        "gender_preference": "any",
        "experience_level": "intermediate",
        "interests": ["python"],
        "skills": [],
        "goals": [],
        "availability": {},
        "blocked": [],
        "joined_at": time.time(),
    }
    base.update(overrides)
    return base


class TestHardFilters:
    def test_blocked_users_never_match(self):
        a, b = make(1, blocked=[2]), make(2)
        assert not hard_filters_pass(a, b)
        assert not hard_filters_pass(b, a)  # symmetric

    def test_gender_preference_is_a_hard_filter(self):
        a = make(1, gender_preference="female")
        b = make(2, gender="male")
        assert not hard_filters_pass(a, b)
        c = make(3, gender="female")
        assert hard_filters_pass(a, c)

    def test_any_preference_matches_everyone(self):
        assert hard_filters_pass(make(1), make(2, gender=None))


class TestCompatibility:
    def test_identical_profiles_score_high(self):
        score, reasons = compatibility(make(1), make(2))
        assert score > 60
        assert any("speak" in r for r in reasons)

    def test_no_overlap_scores_low(self):
        a = make(1)
        b = make(
            2, country="JP", city="Tokyo", timezone="Asia/Tokyo",
            languages_spoken=["japanese"], age_range="35-44",
            interests=["origami"], experience_level="beginner",
        )
        score_low, _ = compatibility(a, b)
        score_high, _ = compatibility(a, make(3))
        assert score_low < score_high

    def test_language_exchange_bonus(self):
        a = make(1, languages_spoken=["english"], languages_learning=["french"])
        b = make(2, languages_spoken=["french"], languages_learning=["english"])
        _, reasons = compatibility(a, b)
        assert any("exchange" in r.lower() for r in reasons)

    def test_custom_weights_change_outcome(self):
        a, b = make(1), make(2)
        default, _ = compatibility(a, b)
        boosted, _ = compatibility(a, b, weights={"language": 100})
        assert boosted != default

    def test_score_bounded_0_100(self):
        score, _ = compatibility(make(1), make(2))
        assert 0 <= score <= 100


class TestThreshold:
    def test_decays_with_wait(self):
        assert dynamic_threshold(30, 0, 8) == 30
        assert dynamic_threshold(30, 60, 8) == 14
        assert dynamic_threshold(30, 600, 8) == 0  # never negative


class TestBestPairing:
    def test_pairs_compatible_users(self):
        now = time.time()
        result = best_pairing([make(1), make(2)], None, 10, 8, now)
        assert result is not None
        a, b, score, reasons = result
        assert {a["user_id"], b["user_id"]} == {1, 2}

    def test_respects_threshold(self):
        now = time.time()
        a = make(1, joined_at=now)
        b = make(
            2, joined_at=now, country=None, city=None, timezone=None,
            languages_spoken=["klingon"], age_range=None, interests=[],
            experience_level=None,
        )
        assert best_pairing([a, b], None, 95, 0, now) is None

    def test_blocked_pair_is_never_returned(self):
        now = time.time()
        assert best_pairing([make(1, blocked=[2]), make(2)], None, 0, 0, now) is None

    def test_premium_considered_first(self):
        now = time.time()
        users = [make(1), make(2), make(3, premium=True)]
        result = best_pairing(users, None, 0, 0, now)
        assert result is not None
        ids = {result[0]["user_id"], result[1]["user_id"]}
        assert 3 in ids  # premium user included in the first admissible pair
