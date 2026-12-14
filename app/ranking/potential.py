"""Field potential from GAEZ attainable yield (RES05-YCX) and its national distribution.

The GAEZ suitability index saturates at 10000 on good land, so many crops tie at
100. Attainable yield keeps resolving differences there: the base score is the
share of Ukrainian cropland where the same crop's attainable yield is lower than
on this field (a percentile in 0..1). It compares the field with other places for
the same crop; it is not a yield forecast and not a probability.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right

from app.domain import Interval

MIN_COVERAGE = .5
FACTOR_BOUNDS = (.5, 2.0)


def percentile(value: float, quantiles: list[float]) -> float:
    """Empirical CDF by linear interpolation between the 101 stored quantiles."""
    if value <= quantiles[0]:
        return 0.0
    if value >= quantiles[-1]:
        return 1.0
    low, high = bisect_left(quantiles, value), bisect_right(quantiles, value)
    if low != high:  # value lies on a plateau of equal quantiles
        return (low + high - 1) / 2 / 100
    lower, upper = quantiles[low - 1], quantiles[low]
    return (low - 1 + (value - lower) / (upper - lower)) / 100


def yield_layer(layers, wsim):
    candidates = [v for v in layers if v.variable.removeprefix("RES05-").removesuffix("30AS") == "YCX"
                  and v.wsim == wsim and v.period == "HP0120" and v.ssp == "HIST"
                  and v.mean_w is not None and v.mean_w > 0 and v.coverage_valid >= MIN_COVERAGE]
    return sorted(candidates, key=lambda v: (-v.native_res_deg, v.layer_code))[0] if candidates else None


def attainable_potential(crop, layers, reference, wsim):
    """Return (percentile interval, attainable yield t/ha interval, layer) or None."""
    if reference is None or reference.wsim != wsim or crop.gaez_code not in reference.crops:
        return None
    national = reference.crops[crop.gaez_code].regions.get("UA")
    layer = yield_layer(layers, wsim)
    if layer is None or national is None or not national.quantiles:
        return None
    cells = [c.value for c in layer.per_cell if c.value is not None and c.value > 0 and c.area_fraction >= .1]
    values = [layer.mean_w, *cells]
    lo = min(values) if layer.coverage_valid >= .8 else 0.0
    yields = Interval(lo=lo / 1000, mid=layer.mean_w / 1000, hi=max(values) / 1000)
    share = Interval(lo=percentile(lo, national.quantiles), mid=percentile(layer.mean_w, national.quantiles),
                     hi=percentile(max(values), national.quantiles))
    return share, yields, layer


def field_yield_factor(crop, snapshot, reference, wsim, scope):
    """Damped ratio of field attainable yield to the mean of the statistic's region.

    factor = (YCX_field / YCX_scope_mean) ** beta, beta fitted across oblasts.
    """
    if (reference is None or reference.yield_elasticity is None or reference.wsim != wsim
            or crop.gaez_code not in reference.crops):
        return None
    stats = reference.crops[crop.gaez_code].regions.get(scope)
    layer = yield_layer(snapshot.gaez.get(crop.gaez_code, []), wsim)
    if stats is None or layer is None:
        return None
    beta = reference.yield_elasticity.beta
    raw = (layer.mean_w / stats.mean) ** beta
    factor = min(FACTOR_BOUNDS[1], max(FACTOR_BOUNDS[0], raw))
    return {"factor": factor, "raw": raw, "beta": beta, "scope": scope, "field_kg_ha": layer.mean_w,
            "scope_mean_kg_ha": stats.mean, "layer": layer.layer_code}
