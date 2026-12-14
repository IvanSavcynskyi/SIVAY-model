"""Seasonal price index from the AgroTender producer table (read-only).

For each standard commodity: monthly median price -> ratio to the mean of the
available months within ±6 months (removes level and trend) -> per calendar
month, median ratio across years (needs >= 2 years) -> normalised to mean 1,
missing months interpolated circularly. The model converts a dated quote into
an expected harvest-time price: quote × mean(S[harvest months]) / S[quote month].
This describes typical seasonality 2023 onward; it is not a price forecast.

    docker exec -i sivay-api-1 python - < scripts/price_seasonality.py > rules/economics/price_seasonality.json
"""
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from statistics import mean, median

from sqlalchemy import create_engine, text

STANDARD = {
    "wheat": ["пшениця 3 клас"], "barley": ["ячмінь 3 клас", "ячмінь 3 класу"],
    "maize_grain": ["кукурудза 3 клас"], "sunflower": ["насіння соняшнику"], "soybean": ["соя"],
    "pea_dry": ["горох 2 клас"], "rapeseed": ["насіння ріпаку", "ріпак продовольчий сертифікований iscc"],
}
HARVEST_MONTHS = {"wheat": [7, 8], "barley": [7, 8], "rye": [7, 8], "oat": [7, 8], "pea_dry": [7, 8],
                  "rapeseed": [7], "maize_grain": [10, 11], "sunflower": [9, 10], "soybean": [9, 10]}


def seasonal_index(monthly):
    """monthly: {(year, month): price} -> 12 indices or None."""
    keys = sorted(monthly)
    ordinal = {k: k[0] * 12 + k[1] - 1 for k in keys}
    ratios = defaultdict(list)
    for key in keys:
        window = [monthly[k] for k in keys if abs(ordinal[k] - ordinal[key]) <= 6]
        if len(window) >= 6:
            ratios[key[1]].append(monthly[key] / mean(window))
    raw = {m: median(v) for m, v in ratios.items() if len({k[0] for k in keys if k[1] == m}) >= 2 and len(v) >= 2}
    if len(raw) < 8:
        return None, raw
    months = sorted(raw)
    filled = {}
    for m in range(1, 13):
        if m in raw:
            filled[m] = raw[m]
            continue
        before = max((x for x in months if x < m), default=months[-1])
        after = min((x for x in months if x > m), default=months[0])
        span = (after - before) % 12 or 12
        filled[m] = raw[before] + (raw[after] - raw[before]) * ((m - before) % 12) / span
    scale = mean(filled.values())
    return [round(filled[m] / scale, 4) for m in range(1, 13)], raw


def horizon_log_sd(monthly, low=6, high=10):
    """Spread of log price change over 6–10 months: price uncertainty to harvest."""
    from math import log
    keys = sorted(monthly)
    ordinal = {k: k[0] * 12 + k[1] - 1 for k in keys}
    changes = [log(monthly[b] / monthly[a]) for a in keys for b in keys
               if low <= ordinal[b] - ordinal[a] <= high]
    if len(changes) < 10:
        return None
    centre = mean(changes)
    return round((sum((c - centre) ** 2 for c in changes) / (len(changes) - 1)) ** .5, 4)


def main():
    from app.config import Settings
    engine = create_engine(Settings().agrotender_database_url.get_secret_value())
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        rows = connection.execute(text("""
            SELECT lower(trim(crop)) AS k, trade_date, price_producer FROM public.crop_agrotender
            WHERE price_producer > 0 AND price_producer < 'Infinity'::double precision""")).all()
    by_key = defaultdict(lambda: defaultdict(list))
    for key, day, price in rows:
        by_key[key][(day.year, day.month)].append(price)
    crops, last = {}, date.min
    for crop, names in STANDARD.items():
        monthly = defaultdict(list)
        for name in names:
            for month, prices in by_key.get(name, {}).items():
                monthly[month].extend(prices)
        series = {k: median(v) for k, v in monthly.items()}
        index, raw = seasonal_index(series)
        last = max([last, *(date(y, m, 1) for y, m in series)])
        crops[crop] = {"commodities": names, "months_observed": len(series),
                       "years": sorted({y for y, _ in series}), "index": index,
                       "harvest_months": HARVEST_MONTHS[crop], "log_sd_6_10m": horizon_log_sd(series)}
    print(json.dumps({"version": "agrotender-seasonality-1", "source": "SIVAY Platform crop_agrotender (AgroTender producer quotes)",
                      "method": "median monthly price / mean of months within ±6; median across years (>=2); normalised; circular interpolation",
                      "data_through": last.isoformat(), "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "harvest_months": HARVEST_MONTHS, "crops": crops}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
