"""Import producer quotes from a crop_agrotender CSV export."""
from __future__ import annotations

import csv
import io
from datetime import date

from app.canonical import digest
from app.domain import AgrotenderQuote, as_of_cutoff

CROPS = {
    "насіння соняшнику": ("sunflower",),
    "кукурудза 3 клас": ("maize_grain",),
    "пшениця 2 клас": ("wheat_winter", "wheat_spring"),
    "пшениця 3 клас": ("wheat_winter", "wheat_spring"),
    "ячмінь": ("barley_spring", "barley_winter"),
}
REGIONS = {
    "вінницька": "UA-05", "волинська": "UA-07", "дніпропетровська": "UA-12",
    "донецька": "UA-14", "житомирська": "UA-18", "закарпатська": "UA-21",
    "запорізька": "UA-23", "івано-франківська": "UA-26", "київська": "UA-32",
    "кіровоградська": "UA-35", "луганська": "UA-09", "львівська": "UA-46",
    "миколаївська": "UA-48", "одеська": "UA-51", "полтавська": "UA-53",
    "рівненська": "UA-56", "сумська": "UA-59", "тернопільська": "UA-61",
    "харківська": "UA-63", "херсонська": "UA-65", "хмельницька": "UA-68",
    "черкаська": "UA-71", "чернівецька": "UA-77", "чернігівська": "UA-74",
}
COLUMNS = {"trade_date", "trade_time", "buyer", "crop", "basis_type",
           "price_producer", "region", "transport", "available_at"}


def load_agrotender_prices(content: str, as_of: date) -> list[AgrotenderQuote]:
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
    if not COLUMNS.issubset(reader.fieldnames or []):
        raise ValueError("Agrotender CSV header is missing required columns")
    quotes: dict[str, AgrotenderQuote] = {}
    cutoff = as_of_cutoff(as_of)
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"Agrotender CSV line {reader.line_num}: invalid column count")
        row = {key: value.strip() for key, value in row.items()}
        try:
            commodity = row["crop"]
            region = row["region"].casefold().removesuffix(" область")
            region_code = region.upper() if region.upper() in REGIONS.values() else REGIONS[region]
            buyer = row["buyer"]
            if not buyer:
                raise ValueError("buyer is required")
            quote = AgrotenderQuote(
                quote_id="agrotender_" + digest({
                    key: row.get(key) or None for key in sorted(
                        (COLUMNS - {"available_at"}) | {"currency", "unit"})
                })[:24],
                crop_ids=CROPS[commodity.casefold()],
                commodity=commodity,
                amount=float(row["price_producer"].replace(",", ".")),
                currency=row.get("currency") or None, unit=row.get("unit") or None,
                price_date=row["trade_date"], available_at=row["available_at"],
                region=region_code, basis=row["basis_type"] or None,
                transport=row["transport"] or None,
            )
            if quote.price_date > quote.available_at.date():
                raise ValueError("trade_date is after available_at")
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Agrotender CSV line {reader.line_num}: {exc}") from exc
        if quote.price_date <= as_of and quote.available_at <= cutoff:
            previous = quotes.get(quote.quote_id)
            if previous is None or quote.available_at < previous.available_at:
                quotes[quote.quote_id] = quote
    return sorted(quotes.values(), key=lambda quote: quote.quote_id)
