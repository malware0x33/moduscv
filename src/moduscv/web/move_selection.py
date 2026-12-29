
from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Mapping


GOOD_FALLBACK_CHANCE = 0.25
GRADE_KEYS = ("Best", "GreatFind", "Excellent", "Brilliant", "Good")
_GRADE_LABELS = {
    "BEST": "Best",
    "GREAT_FIND": "GreatFind",
    "GREAT": "GreatFind",
    "EXCELLENT": "Excellent",
    "BRILLIANT": "Brilliant",
    "GOOD": "Good",
}


def _label(value: str) -> str:
    normalized = value.strip().upper().replace(" ", "_")
    return normalized.removeprefix("MOVE_CLASSIFICATION_")


def sampleGradeWeights(
    ranges: Mapping[str, tuple[int, int]], *,
    rng: random.Random | None = None,
) -> dict[str, int]:
    """Allocate integer weights totalling 100 within every configured range. Randomise allocation order, rejecting invalid grade names or ranges that cannot reach the total."""
    if set(ranges) != set(GRADE_KEYS):
        raise ValueError("grade probabilities need Best, GreatFind, Excellent, Brilliant, and Good")
    if any(type(lo) is not int or type(hi) is not int or not 0 <= lo <= hi <= 100
           for lo, hi in ranges.values()):
        raise ValueError("each grade probability must have integer min and max from 0 to 100")
    if not sum(ranges[key][0] for key in GRADE_KEYS) <= 100 <= sum(
        ranges[key][1] for key in GRADE_KEYS
    ):
        raise ValueError("grade probability ranges must permit a total of 100")

    source = rng if rng is not None else random
    order = list(GRADE_KEYS)
    source.shuffle(order)
    remaining = 100
    sampled: dict[str, int] = {}
    for index, key in enumerate(order):
        rest = order[index + 1:]
        minimum, maximum = ranges[key]
        lower = max(minimum, remaining - sum(ranges[other][1] for other in rest))
        upper = min(maximum, remaining - sum(ranges[other][0] for other in rest))
        sampled[key] = source.randint(lower, upper)
        remaining -= sampled[key]
    assert remaining == 0
    return {key: sampled[key] for key in GRADE_KEYS}


def chooseWeightedClassifiedMove(
    candidates: Iterable[str],
    classifications: Mapping[str, str],
    weights: Mapping[str, int],
    *,
    random_value: Callable[[], float] = random.random,
) -> str | None:
    """Renormalise positive weights across available grades and select the first candidate in the chosen grade. Book or Forced supplies a fallback when no weighted grade qualifies."""
    ordered = tuple(dict.fromkeys(candidates))
    if not ordered or any(move not in classifications for move in ordered):
        return None
    first_by_grade: dict[str, str] = {}
    for move in ordered:
        grade = _GRADE_LABELS.get(_label(classifications[move]))
        if grade is not None:
            first_by_grade.setdefault(grade, move)
    available = tuple(
        (key, first_by_grade[key], weights[key]) for key in GRADE_KEYS
        if key in first_by_grade and weights[key] > 0
    )
    total = sum(weight for _key, _move, weight in available)
    if total:
        roll = random_value() * total
        cumulative = 0
        for _key, move, weight in available:
            cumulative += weight
            if roll < cumulative:
                return move
        return available[-1][1]
    for move in ordered:
        if _label(classifications[move]) in ("BOOK", "FORCED"):
            return move
    return None


def chooseClassifiedMove(
    candidates: Iterable[str],
    classifications: Mapping[str, str],
    *,
    good_chance: float = GOOD_FALLBACK_CHANCE,
    random_value: Callable[[], float] = random.random,
) -> str | None:
    """Require classifications for every candidate, then apply grade priority and candidate order. Book and Forced precede Good, which remains subject to the configured chance."""
    if not 0.0 <= good_chance <= 1.0:
        raise ValueError("good_chance must be between 0 and 1")
    ordered = tuple(dict.fromkeys(candidates))
    if not ordered or any(move not in classifications for move in ordered):
        return None
    grades = {move: _label(classifications[move]) for move in ordered}
    for wanted in ("BEST", "BRILLIANT", "GREAT_FIND", "GREAT", "EXCELLENT"):
        for move in ordered:
            if grades[move] == wanted:
                return move
    # CEE calls many opening moves Book and sole legal replies Forced.
    for move in ordered:
        if grades[move] in ("BOOK", "FORCED"):
            return move
    for move in ordered:
        if grades[move] == "GOOD":
            return move if random_value() < good_chance else None
    return None
