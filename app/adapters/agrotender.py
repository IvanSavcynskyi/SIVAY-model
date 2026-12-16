"""Read dated producer quotes from AgroTender exports or the platform table."""
from __future__ import annotations

import csv
import io
from datetime import date
from re import sub

from sqlalchemy import bindparam, create_engine, text
from sqlalchemy.engine import make_url

from app.canonical import digest
from app.domain import AgrotenderQuote, as_of_cutoff

CROPS = {
    "насіння соняшнику": ("sunflower",),
    "кукурудза 3 клас": ("maize_grain",),
    "пшениця 2 клас": ("wheat_winter", "wheat_spring"),
    "пшениця 3 клас": ("wheat_winter", "wheat_spring"),
    "ячмінь": ("barley_spring", "barley_winter"),
}
TABLE_CROPS = {
    **CROPS,
    "ячмінь 3 клас": CROPS["ячмінь"],
    "ячмінь 3 класу": CROPS["ячмінь"],
    "насіння ріпаку": ("rapeseed_winter",),
    "ріпак продовольчий сертифікований iscc": ("rapeseed_winter",),
    "соя": ("soybean",),
    "горох 2 клас": ("pea_dry",),
    "пшениця 4 клас": CROPS["пшениця 3 клас"],
    "жито": ("rye_winter",),
    "овес": ("oat",),
    "буряк цукровий": ("sugar_beet",),
    "пшениця тверда": ("wheat_durum",),
    "просо": ("millet",),
    "гречка": ("buckwheat",),
    "сорго": ("sorghum",),
    "тритикале": ("triticale",),
    "ріпак ярий": ("rapeseed_spring",),
    "гірчиця": ("mustard",),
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

LATEST_PRODUCER_QUOTES = text("""
    WITH relevant AS (
        SELECT id, lower(trim(crop)) AS commodity_key, trim(crop) AS commodity,
               lower(trim(region)) AS region_key, trim(basis_type) AS basis,
               trim(transport) AS transport, trade_date, inserted_at, price_producer,
               dense_rank() OVER (
                   PARTITION BY lower(trim(crop)), lower(trim(region))
                   ORDER BY trade_date DESC
               ) AS date_rank
        FROM public.crop_agrotender
        WHERE trade_date <= :as_of AND inserted_at <= :cutoff
          AND price_producer > 0 AND price_producer < 'Infinity'::double precision
          AND lower(trim(crop)) IN :crops AND lower(trim(region)) IN :regions
    )
    SELECT * FROM relevant WHERE date_rank = 1 ORDER BY id
""").bindparams(bindparam("crops", expanding=True), bindparam("regions", expanding=True))


class AgrotenderTable:
    def __init__(self, database_url: str):
        url = make_url(database_url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("AgroTender table requires a PostgreSQL URL")
        if url.drivername == "postgresql":
            url = url.set(drivername="postgresql+psycopg")
        self.engine = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=1,
                                    pool_timeout=5, connect_args={"connect_timeout": 5})

    def close(self):
        self.engine.dispose()

    def quotes(self, as_of: date) -> list[AgrotenderQuote]:
        with self.engine.begin() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            connection.execute(text("SET LOCAL statement_timeout = '5000ms'"))
            result = connection.execute(LATEST_PRODUCER_QUOTES, {
                "as_of": as_of, "cutoff": as_of_cutoff(as_of), "crops": list(TABLE_CROPS),
                "regions": [variant for name, code in REGIONS.items()
                            for variant in (name, name + " область", code.lower())],
            })
            return [_table_quote(row) for row in result.mappings()]


def _table_quote(row):
    region = sub(r" область$", "", row["region_key"])
    return AgrotenderQuote(
        quote_id=f"agrotender_table_{row['id']}", crop_ids=TABLE_CROPS[row["commodity_key"]],
        commodity=row["commodity"], amount=row["price_producer"], price_date=row["trade_date"],
        available_at=row["inserted_at"], region=REGIONS.get(region, region.upper()),
        basis=row["basis"] or None, transport=row["transport"] or None,
    )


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
