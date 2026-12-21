"""Bounded token buckets for the single-process deployment."""

import math
from collections import OrderedDict
from time import monotonic

from fastapi import HTTPException

_buckets = OrderedDict()


def limit(scope, identity, burst, per_second):
    key = (scope, identity)
    t = monotonic()
    left, previous = _buckets.pop(key, (burst, t))
    left = min(burst, left + (t - previous) * per_second)
    if left < 1:
        _buckets[key] = (left, t)
        wait = math.ceil((1 - left) / per_second)
        raise HTTPException(
            429, "Rate limit exceeded", headers={"Retry-After": str(wait)}
        )
    _buckets[key] = (left - 1, t)
    if len(_buckets) > 20000:
        _buckets.popitem(last=False)
