
from __future__ import annotations

import random


def sampleRange(lo_ms: int, hi_ms: int) -> int:
    if hi_ms <= lo_ms:
        return lo_ms
    return random.randint(lo_ms, hi_ms)


def gaussClamped(mu_ms: int, sigma_ms: int, lo_ms: int, hi_ms: int) -> int:
    """Sample a Gaussian delay within the supplied limits. Reversed or equal limits return the mean without applying either limit."""
    if hi_ms <= lo_ms:
        return mu_ms
    return int(min(max(random.gauss(mu_ms, sigma_ms), lo_ms), hi_ms))
