"""Numeric helpers (legacy Python 2 code)."""


def average(values):
    """Integer average, rounded down (relies on Python 2 int division)."""
    if not values:
        raise ValueError, "average() of empty sequence"
    return sum(values) / len(values)


def percent(part, whole):
    return part * 100 / whole


def histogram(values, buckets=4):
    lo, hi = min(values), max(values)
    width = max(1, (hi - lo + buckets) / buckets)
    result = [0] * buckets
    for v in values:
        result[min((v - lo) / width, buckets - 1)] += 1
    return result
