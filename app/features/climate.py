"""Day-of-year climate normals and water-balance anomalies.

Absolute P−ET0 is seasonal: negative almost every summer, positive in winter.
Comparing it with the local normal for the same calendar days removes that
seasonality, so a summer analysis is not penalized merely for being summer.
"""
from __future__ import annotations

from datetime import date, timedelta
from math import isfinite

SMOOTH_DAYS = 15
MIN_YEARS = 5


def doy(day: date) -> int:
    """Index 0..365 in a leap-year calendar, so 29 February has its own slot."""
    return date(2000, day.month, day.day).timetuple().tm_yday - 1


def hydrological_year_start(day: date) -> date:
    return date(day.year if day.month >= 10 else day.year - 1, 10, 1)


def normals_from_daily(rows):
    """rows: (iso day, precip, et0). Only complete values count; ±15-day circular smoothing."""
    sums = {"precip": [0.0] * 366, "et0": [0.0] * 366}
    counts = [0] * 366
    years = set()
    for stamp, precip, et0 in rows:
        if precip is None or et0 is None or not (isfinite(precip) and isfinite(et0)) or precip < 0 or et0 < 0:
            continue
        day = date.fromisoformat(stamp[:10])
        index = doy(day)
        sums["precip"][index] += precip
        sums["et0"][index] += et0
        counts[index] += 1
        years.add(day.year)
    if len(years) < MIN_YEARS:
        return None
    result = {}
    for name, values in sums.items():
        smoothed = []
        for index in range(366):
            window = [(index + offset) % 366 for offset in range(-SMOOTH_DAYS, SMOOTH_DAYS + 1)]
            total = sum(values[i] for i in window)
            count = sum(counts[i] for i in window)
            smoothed.append(round(total / count, 4))
        result[name] = smoothed
    return result["precip"], result["et0"], min(years), max(years)


def normal_balance(climate, start: date, end: date) -> float:
    """Normal P−ET0 summed over calendar days start..end inclusive."""
    total, day = 0.0, start
    while day <= end:
        index = doy(day)
        total += climate.precip[index] - climate.et0[index]
        day += timedelta(days=1)
    return total


def water_anomaly(actual: float, normal: float) -> float:
    """Departure of P−ET0 from normal, counted as a deficit only below zero balance.

    In humid places the normal balance is a large surplus that drains away.
    Losing part of that surplus is not water stress: a shortfall cannot exceed
    the actual negative balance. Surpluses above normal are kept unchanged.
    """
    anomaly = actual - normal
    if anomaly < 0:
        anomaly = max(anomaly, min(0.0, actual))
    return anomaly
