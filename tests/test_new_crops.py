"""The seven added crops: catalog, commodity mapping and reference economics."""
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from shapely.geometry import Point

from app.adapters.agrotender import TABLE_CROPS
from app.adapters.economics_benchmarks import prepare_economic_benchmarks
from app.domain import AgrotenderQuote
from app.features.economics import compute_economics
from app.rules import load_rule_bundle, load_rules
from test_economics import inputs

NEW_CROPS = {
    "пшениця тверда": "wheat_durum", "просо": "millet", "гречка": "buckwheat", "сорго": "sorghum",
    "тритикале": "triticale", "ріпак ярий": "rapeseed_spring", "гірчиця": "mustard",
}


def test_new_crops_pass_catalog_validation_as_drafts():
    catalog = {crop.id: crop for crop in load_rule_bundle("rules").catalog}
    for crop_id in NEW_CROPS.values():
        assert catalog[crop_id].status == "draft" and catalog[crop_id].gaez_code


@pytest.mark.parametrize("commodity,crop_id", NEW_CROPS.items())
def test_table_commodity_maps_to_one_crop(commodity, crop_id):
    assert TABLE_CROPS[commodity] == (crop_id,)


@pytest.mark.parametrize("region,point", [("UA-46", Point(24.0, 49.7)), ("UA-53", Point(34.5, 49.6))])
@pytest.mark.parametrize("commodity,crop_id", NEW_CROPS.items())
def test_margin_is_computed_on_a_test_field(commodity, crop_id, region, point):
    # The price is synthetic: it checks the calculation, not the market.
    as_of = date(2026, 11, 30)
    quote = AgrotenderQuote(
        quote_id="t1", crop_ids=(crop_id,), commodity=commodity, amount=10000, price_date=date(2026, 11, 20),
        available_at=datetime(2026, 11, 20, tzinfo=timezone.utc), region=region, basis=None, transport=None)
    benchmarks, quotes = prepare_economic_benchmarks(
        Path("rules/economics/benchmarks.json").read_text(encoding="utf-8"),
        Path("rules/economics/ukraine-oblasts.geojson").read_text(encoding="utf-8"),
        as_of, point, "UA", [quote])
    assert benchmarks.region == region
    rules = load_rules("rules")
    crop = next(crop for crop in rules.catalog if crop.id == crop_id)
    _, request, snapshot, _ = inputs()
    request.as_of_date = snapshot.as_of_date = as_of
    request.economics = None
    snapshot.demo = False
    snapshot.region = region
    snapshot.prices = []
    snapshot.history.records = []
    snapshot.economics_benchmarks = benchmarks
    snapshot.agrotender_prices = quotes
    snapshot.agrotender_scenarios = snapshot.agrotender_table = True

    result = compute_economics(crop, request, snapshot, rules)

    assert not {"ECON_PRICE_MISSING", "ECON_YIELD_MISSING", "ECON_COST_MISSING"} & set(result.issues)
    assert result.margin_uah_ha.base == pytest.approx(10000 * result.yield_t_ha.base - result.costs_uah_ha)
