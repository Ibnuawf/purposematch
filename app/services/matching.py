"""Compatibility scoring engine.

Pure functions over lightweight candidate dicts so the matchmaker can score
Redis queue entries without DB round-trips, and tests can exercise every rule.

A candidate dict (serialized into the queue entry) looks like:
{
  "user_id": 1, "display_name": "Sam", "reputation": 104, "premium": false,
  "country": "ET", "city": "Addis Ababa", "timezone": "Africa/Addis_Ababa",
  "languages_spoken": ["en", "am"], "languages_learning": ["fr"],
  "age_range": "18-24", "gender": "male", "gender_preference": "any",
  "experience_level": "intermediate",
  "interests": ["python", "chess"], "skills": ["backend"], "goals": ["get a job"],
  "availability": {"mon": ["evening"]},
  "blocked": [5, 9]          # user ids this user blocked or muted
}
"""

from typing import Any

DEFAULT_WEIGHTS: dict[str, float] = {
    "language": 25,
    "learning_language": 20,
    "country": 8,
    "city": 4,
    "timezone": 10,
    "age_range": 8,
    "interests": 15,
    "skills": 8,
    "goals": 8,
    "experience_level": 6,
    "availability": 6,
    "reputation": 10,
}


def _overlap(a: list, b: list) -> float:
    """Jaccard-style overlap in [0, 1]."""
    sa, sb = {str(x).lower() for x in a or []}, {str(x).lower() for x in b or []}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def hard_filters_pass(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Non-negotiable pairing rules: blocks and gender preference."""
    if b["user_id"] in (a.get("blocked") or []) or a["user_id"] in (b.get("blocked") or []):
        return False
    for x, y in ((a, b), (b, a)):
        pref = (x.get("gender_preference") or "any").lower()
        if pref not in ("any", "") and (y.get("gender") or "").lower() != pref:
            return False
    return True


def compatibility(
    a: dict[str, Any], b: dict[str, Any], weights: dict[str, float] | None = None
) -> tuple[float, list[str]]:
    """Return (score 0..100, human-readable reasons)."""
    w = {**DEFAULT_WEIGHTS, **(weights or {})}
    total = sum(v for v in w.values() if v > 0) or 1.0
    earned = 0.0
    reasons: list[str] = []

    spoken = _overlap(a.get("languages_spoken", []), b.get("languages_spoken", []))
    if spoken:
        earned += w["language"] * spoken
        common = set(map(str.lower, a.get("languages_spoken", []))) & set(
            map(str.lower, b.get("languages_spoken", []))
        )
        reasons.append(f"You both speak {', '.join(sorted(common))}")

    # Language exchange: A learns what B speaks (and/or vice-versa)
    exch = max(
        _overlap(a.get("languages_learning", []), b.get("languages_spoken", [])),
        _overlap(b.get("languages_learning", []), a.get("languages_spoken", [])),
    )
    if exch:
        earned += w["learning_language"] * exch
        reasons.append("Great language-exchange fit")

    if a.get("country") and a.get("country") == b.get("country"):
        earned += w["country"]
        reasons.append(f"Both in {a['country']}")
        if a.get("city") and a.get("city") == b.get("city"):
            earned += w["city"]

    if a.get("timezone") and a.get("timezone") == b.get("timezone"):
        earned += w["timezone"]
        reasons.append("Same timezone")

    if a.get("age_range") and a.get("age_range") == b.get("age_range"):
        earned += w["age_range"]
        reasons.append("Similar age")

    interests = _overlap(a.get("interests", []), b.get("interests", []))
    if interests:
        earned += w["interests"] * interests
        common = set(map(str.lower, a.get("interests", []))) & set(
            map(str.lower, b.get("interests", []))
        )
        top = sorted(common)[:3]
        reasons.append(f"Shared interests: {', '.join(top)}")

    skills = _overlap(a.get("skills", []), b.get("skills", []))
    if skills:
        earned += w["skills"] * skills

    goals = _overlap(a.get("goals", []), b.get("goals", []))
    if goals:
        earned += w["goals"] * goals
        reasons.append("Working toward similar goals")

    if a.get("experience_level") and a.get("experience_level") == b.get("experience_level"):
        earned += w["experience_level"]
        reasons.append(f"Both {a['experience_level']}")

    avail = _availability_overlap(a.get("availability") or {}, b.get("availability") or {})
    if avail:
        earned += w["availability"] * avail
        reasons.append("Available at the same times")

    # Reputation proximity: pairing well-behaved users together.
    rep_a, rep_b = a.get("reputation", 100), b.get("reputation", 100)
    rep_score = max(0.0, 1.0 - abs(rep_a - rep_b) / 100.0)
    earned += w["reputation"] * rep_score

    score = round(min(100.0, earned / total * 100.0), 1)
    return score, reasons[:4]


def _availability_overlap(a: dict, b: dict) -> float:
    slots_a = {(d, s) for d, slots in a.items() for s in slots}
    slots_b = {(d, s) for d, slots in b.items() for s in slots}
    if not slots_a or not slots_b:
        return 0.0
    return len(slots_a & slots_b) / min(len(slots_a), len(slots_b))


def dynamic_threshold(
    base: float,
    waited_seconds: float,
    decay_per_30s: float,
    *,
    pool_size: int | None = None,
    thin_pool: int = 0,
    thin_grace: float = 0.0,
) -> float:
    """The longer both users wait, the lower the bar — never below 0.

    The bar exists to avoid settling for a mediocre partner while a better one
    is still choosable. In a thin queue there is nothing better to hold out for:
    the only alternative to this pair is no conversation at all. So once a short
    grace has passed (long enough for a better candidate to turn up), a small
    pool drops the bar entirely instead of making both people wait out the decay.
    """
    if (
        thin_pool
        and pool_size is not None
        and pool_size <= thin_pool
        and waited_seconds >= thin_grace
    ):
        return 0.0
    return max(0.0, base - decay_per_30s * (waited_seconds / 30.0))


def best_pairing(
    candidates: list[dict[str, Any]],
    weights: dict[str, float] | None,
    base_threshold: float,
    decay_per_30s: float,
    now_ts: float,
    *,
    thin_pool: int = 0,
    thin_grace: float = 0.0,
) -> tuple[dict, dict, float, list[str]] | None:
    """Greedy best pair among queue candidates for one category.

    Premium users are considered first (priority queue). Returns the highest
    scoring admissible pair, or None if nothing clears the (decayed) threshold.
    Note the threshold only decides *admissibility* — the pair returned is always
    the highest scoring one, so a lower bar never costs match quality.
    """
    ordered = sorted(
        candidates, key=lambda c: (not c.get("premium", False), c.get("joined_at", now_ts))
    )
    pool_size = len(ordered)
    best: tuple[dict, dict, float, list[str]] | None = None
    for i, a in enumerate(ordered):
        for b in ordered[i + 1 :]:
            if not hard_filters_pass(a, b):
                continue
            score, reasons = compatibility(a, b, weights)
            waited = min(
                now_ts - a.get("joined_at", now_ts), now_ts - b.get("joined_at", now_ts)
            )
            threshold = dynamic_threshold(
                base_threshold, waited, decay_per_30s,
                pool_size=pool_size, thin_pool=thin_pool, thin_grace=thin_grace,
            )
            if score >= threshold and (best is None or score > best[2]):
                best = (a, b, score, reasons)
    return best
