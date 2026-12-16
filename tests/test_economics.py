from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from shapely.geometry import Point

from app.adapters.agrotender import _table_quote, load_agrotender_prices
from app.adapters.economics_benchmarks import prepare_economic_benchmarks
from app.adapters.prices import filter_exchange_rates, filter_prices, load_prices_csv
from app.domain import (
    ContractPrice, CropHistoryRecord, CropVariant, ExchangeRate, FieldFeatureSnapshot, MarketPrice, RankingParameters,
    RecommendationRequest, RuleSet,
)
from app.features.economics import compute_economics


def inputs():
    crop = CropVariant(id="wheat_winter", name_uk="Пшениця озима", family="cereals",
                       season_type="winter", commodity_spec="grain_class3", parent_crop="wheat")
    request = RecommendationRequest.model_validate({
        "field": {"field_id": "f1", "crs": "EPSG:4326", "geometry": {
            "type": "Polygon", "coordinates": [[[34, 49], [34.01, 49], [34, 49.01], [34, 49]]]}},
        "as_of_date": "2026-09-01", "target_season": {"harvest_year": 2027, "include": ["winter"]},
        "economics": {"costs_per_ha": {"wheat_winter": {"value": 30000}},
                      "expected_yield_t_ha": {"wheat_winter": {"low": 4.5, "base": 5.5, "high": 6.3}}},
    })
    snapshot = FieldFeatureSnapshot(
        snapshot_id="s1", field_id="f1", geom_hash="g", request_hash="r", region="UA-53",
        as_of_date=request.as_of_date, prepared_at=datetime.now(timezone.utc), prices=[market()],
    )
    rules = RuleSet(version="test-reviewed", catalog=[crop], parameters=RankingParameters(
        status="approved", price_stale_days=30, price_max_age_days=90, price_scenario_fraction=.15,
    ))
    return crop, request, snapshot, rules


def market(**updates):
    return MarketPrice.model_validate({
        "price_id": "p1", "crop": "wheat", "commodity_spec": "grain_class3", "price_value": 8500,
        "currency": "UAH", "unit": "t", "price_date": "2026-08-28",
        "published_at": "2026-08-29T06:00:00Z", "location_type": "farm", "region": "UA-53",
        "incoterm": "EXW", "vat_included": False, "source": "test", "source_reliability": "high",
        **updates,
    })


def test_complete_economics_matches_worked_example_and_never_claims_rank_application():
    args = inputs()
    before = deepcopy(args)
    result = compute_economics(*args)
    assert result.complete and not result.applied_to_rank
    assert result.price.low == 7225
    assert result.price.high == 9775
    assert result.revenue_uah_ha.base == 46750
    assert result.margin_uah_ha.base == 16750
    assert result.margin_uah_ha.low == 2512.5
    assert result.transformations and "p1" in " ".join(result.transformations)
    assert args == before


def test_public_benchmarks_use_regional_series_and_keep_archival_freight_reference_only():
    data = Path("rules/economics/benchmarks.json").read_text(encoding="utf-8")
    oblasts = Path("rules/economics/ukraine-oblasts.geojson").read_text(encoding="utf-8")
    archive = Path("examples/agrotender-prices.csv").read_text(encoding="utf-8")
    as_of = date(2026, 11, 30)
    quotes = load_agrotender_prices(archive, as_of)
    references, enriched = prepare_economic_benchmarks(data, oblasts, as_of, Point(34.5, 49.6), "UA", quotes)
    assert references.region == "UA-53"
    assert len(references.costs) == len(references.yields) == 19
    assert references.yields["maize_grain"].source.startswith("Держстат, UA-53")
    assert references.costs["wheat_winter"].value_uah_ha == 30184.8
    same_region = next(row for row in enriched if row.region == "UA-53" and row.transport == "Авто")
    odessa = next(row for row in enriched if row.region == "UA-51" and row.transport == "Авто")
    assert same_region.road_freight.distance_km < odessa.road_freight.distance_km
    assert same_region.road_freight.low_uah_t < odessa.road_freight.low_uah_t
    assert all(row.road_freight is None for row in enriched if row.transport == "Залізниця")

    crop, request, snapshot, rules = inputs()
    request.as_of_date = snapshot.as_of_date = as_of
    snapshot.prices = []
    snapshot.economics_benchmarks = references
    snapshot.agrotender_prices = enriched
    result = compute_economics(crop, request, snapshot, rules)
    assert result.historical_prices and result.benchmark_notes == []
    assert result.price is result.revenue_uah_ha is result.margin_uah_ha is None
    assert result.yield_t_ha.base == request.economics.expected_yield_t_ha[crop.id].base

    request.economics = None
    result = compute_economics(crop, request, snapshot, rules)
    assert result.costs_uah_ha == 30184.8
    assert result.yield_t_ha == references.yields[crop.id]
    assert not result.complete and not result.applied_to_rank

    snapshot.agrotender_scenarios = True
    result = compute_economics(crop, request, snapshot, rules)
    assert result.price.source == "agrotender_archive"
    assert result.price.price_date == date(2023, 12, 1)
    assert result.revenue_uah_ha.base == result.price.base * result.yield_t_ha.base
    assert result.margin_uah_ha.base == result.revenue_uah_ha.base - result.costs_uah_ha
    assert not result.complete and not result.applied_to_rank


def test_barley_uses_dated_regional_agrotender_price_for_margin():
    archive = Path("examples/agrotender-prices.csv").read_text(encoding="utf-8")
    as_of = date(2026, 12, 10)
    assert all("barley_spring" not in quote.crop_ids
               for quote in load_agrotender_prices(archive, date(2026, 12, 9)))
    quotes = load_agrotender_prices(archive, as_of)
    _, request, snapshot, rules = inputs()
    crop = CropVariant(id="barley_spring", name_uk="Ячмінь ярий", family="cereals", season_type="spring")
    request.as_of_date = snapshot.as_of_date = as_of
    request.economics = None
    snapshot.region = "UA-61"
    snapshot.prices = []
    snapshot.agrotender_scenarios = True
    snapshot.economics_benchmarks, snapshot.agrotender_prices = prepare_economic_benchmarks(
        Path("rules/economics/benchmarks.json").read_text(encoding="utf-8"),
        Path("rules/economics/ukraine-oblasts.geojson").read_text(encoding="utf-8"),
        as_of, Point(25.60, 49.55), snapshot.region, quotes)
    result = compute_economics(crop, request, snapshot, rules)
    assert result.price.source == "agrotender_archive" and result.price.price_date == as_of
    assert result.price.base == 6000
    assert result.margin_uah_ha.base == pytest.approx(6000 * result.yield_t_ha.base - result.costs_uah_ha)
    assert not result.complete and not result.applied_to_rank


def test_agrotender_table_mode_respects_cutoff_and_ignores_other_price_inputs():
    _, req, snap, rules = inputs()
    crop = rules.catalog[0]
    req.economics.contract_prices = [ContractPrice(crop=crop.id, price=8000)]
    snap.agrotender_table = True
    snap.agrotender_scenarios = True
    quote = _table_quote({
        "id": 5, "commodity_key": "пшениця 4 клас", "commodity": "Пшениця 4 клас",
        "region_key": "полтавська область", "price_producer": 6800,
        "trade_date": date(2026, 8, 29), "inserted_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
        "basis": "Елеватор", "transport": "Авто",
    })
    snap.agrotender_prices = [quote]
    result = compute_economics(crop, req, snap, rules)
    assert result.price.source == "agrotender_table" and result.price.base == 6800
    assert result.historical_prices[0].basis == "Елеватор"
    assert result.margin_uah_ha.base == pytest.approx(7400)
    assert not result.complete

    snap.agrotender_prices = [quote.model_copy(update={"available_at": datetime(2026, 9, 2, tzinfo=timezone.utc)})]
    missing = compute_economics(crop, req, snap, rules)
    assert missing.price is None and missing.margin_uah_ha is None


def test_without_costs_revenue_remains_informational():
    crop, request, snapshot, rules = inputs()
    request.economics.costs_per_ha.clear()
    result = compute_economics(crop, request, snapshot, rules)
    assert result.revenue_uah_ha.base == 46750
    assert result.margin_uah_ha is None
    assert not result.complete and not result.applied_to_rank
    assert "ECON_COST_MISSING" in result.issues


def test_fixed_contract_wins_over_market_and_needs_no_scenario_policy():
    crop, request, snapshot, rules = inputs()
    request.economics.contract_prices = [ContractPrice(crop=crop.id, price=9000)]
    rules.parameters.status = "draft"
    result = compute_economics(crop, request, snapshot, rules)
    assert result.complete
    assert result.price.low == result.price.base == result.price.high == 9000
    assert result.price.source == "user_contract"


@pytest.mark.parametrize("change,expected", [
    ({"unit": "bu"}, "ECON_BUSHEL_FACTOR_MISSING"),
    ({"vat_included": True}, "ECON_VAT_RATE_MISSING"),
    ({"currency": "USD"}, "ECON_FX_MISSING"),
    ({"incoterm": "CPT"}, "ECON_BASIS_MISMATCH"),
    ({"crop": "unrelated"}, "ECON_PRICE_MISSING"),
    ({"commodity_spec": "feed"}, "ECON_PRICE_MISSING"),
    ({"region": "UA-30"}, "ECON_PRICE_MISSING"),
    ({"delivery_period": "2027-07"}, "ECON_PRICE_MISSING"),
])
def test_missing_physical_or_commodity_assumptions_are_not_guessed(change, expected):
    crop, request, snapshot, rules = inputs()
    snapshot.prices = [market(**change)]
    result = compute_economics(crop, request, snapshot, rules)
    assert expected in result.issues
    assert not result.complete


def test_unit_fx_vat_and_basis_transformation_and_logistics_counted_once():
    crop, request, snapshot, rules = inputs()
    snapshot.prices = [market(price_value=.3, currency="USD", unit="kg", vat_included=True,
                             vat_rate=.2, incoterm="CPT")]
    snapshot.exchange_rates = [ExchangeRate(
        date=date(2026, 8, 28), currency="USD", rate_to_UAH=40, source="test-fx",
        available_at=datetime(2026, 8, 28, 10, tzinfo=timezone.utc),
    )]
    request.economics.costs_per_ha[crop.id].logistics_per_t = 1000
    request.economics.costs_per_ha[crop.id].drying_per_t = 100
    result = compute_economics(crop, request, snapshot, rules)
    assert result.complete
    assert result.price.base == 9000  # .3/kg * 1000 * 40 / 1.2 - 1000
    assert result.costs_uah_ha == 30550  # logistics already reflected in EXW price
    assert result.margin_uah_ha.base == 18950
    assert "test-fx" in " ".join(result.transformations)


def test_embedded_costs_are_not_added_twice_and_ambiguous_basis_conversion_is_rejected():
    crop, request, snapshot, rules = inputs()
    cost = request.economics.costs_per_ha[crop.id]
    cost.includes = ["drying", "logistics"]
    cost.logistics_per_t = 1000
    cost.drying_per_t = 100
    assert compute_economics(crop, request, snapshot, rules).costs_uah_ha == 30000
    snapshot.prices = [market(incoterm="CPT")]
    result = compute_economics(crop, request, snapshot, rules)
    assert "ECON_LOGISTICS_ALREADY_INCLUDED" in result.issues
    assert not result.complete


def test_freshness_and_unapproved_scenario_policies():
    crop, request, snapshot, rules = inputs()
    snapshot.prices = [market(price_date="2026-07-20", published_at="2026-07-20T12:00:00Z")]
    result = compute_economics(crop, request, snapshot, rules)
    assert result.price.low == 8500 * .7
    assert result.price.high == 8500 * 1.3
    assert "ECON_PRICE_STALE" in result.issues
    snapshot.prices = [market(price_date="2026-05-01", published_at="2026-05-01T12:00:00Z")]
    assert "ECON_PRICE_TOO_OLD" in compute_economics(crop, request, snapshot, rules).issues
    snapshot.prices = [market()]
    rules.parameters.price_scenario_fraction = None
    result = compute_economics(crop, request, snapshot, rules)
    assert result.price.base == 8500 and result.price.low is None
    assert not result.complete and "ECON_PRICE_SCENARIOS_UNAPPROVED" in result.issues
    rules.parameters.status = "draft"
    assert "ECON_FRESHNESS_POLICY_UNAPPROVED" in compute_economics(crop, request, snapshot, rules).issues


def test_future_data_is_filtered_even_when_supplied_directly_in_snapshot():
    crop, request, snapshot, rules = inputs()
    for change in [
        {"price_date": "2026-09-02"},
        {"published_at": "2026-09-02T00:00:00Z"},
        {"available_at": "2026-09-02T00:00:00Z"},
    ]:
        snapshot.prices = [market(**change)]
        assert not compute_economics(crop, request, snapshot, rules).complete
    future_fx = ExchangeRate(date=date(2026, 8, 28), currency="USD", rate_to_UAH=40,
                             source="test", available_at="2026-09-02T00:00:00Z")
    assert filter_exchange_rates([future_fx], request.as_of_date) == []
    assert filter_exchange_rates([future_fx.model_copy(update={"available_at": None})], request.as_of_date) == []
    assert filter_prices([market()], datetime(2026, 8, 29, 5, tzinfo=timezone.utc)) == []


def test_user_yields_override_history_and_two_distinct_reliable_years_are_required():
    crop, request, snapshot, rules = inputs()
    snapshot.history.records = [
        CropHistoryRecord(record_id=str(year), crop=crop.id, season_year=year,
                          status="harvested", reliability="high", yield_t_ha=value)
        for year, value in [(2024, 2), (2025, 4)]
    ]
    result = compute_economics(crop, request, snapshot, rules)
    assert result.yield_t_ha.base == 5.5 and result.yield_t_ha.source == "user"
    request.economics.expected_yield_t_ha.clear()
    result = compute_economics(crop, request, snapshot, rules)
    assert result.yield_t_ha.low == 2 and result.yield_t_ha.base == 3 and result.yield_t_ha.high == 4
    snapshot.history.records[1].reliability = "low"
    assert "ECON_YIELD_MISSING" in compute_economics(crop, request, snapshot, rules).issues


def test_no_yield_is_derived_from_gaez_or_from_current_crop():
    crop, request, snapshot, rules = inputs()
    request.economics.expected_yield_t_ha.clear()
    snapshot.history.records = []
    assert not compute_economics(crop, request, snapshot, rules).complete


def test_price_csv_is_validated_and_filters_after_publication(tmp_path):
    row = market().model_dump(mode="json")
    import csv
    path = tmp_path / "prices.csv"
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    assert [item.price_id for item in load_prices_csv(path, date(2026, 9, 1))] == ["p1"]
    assert load_prices_csv(path, date(2026, 8, 28)) == []
    with path.open("a", newline="") as handle:
        csv.DictWriter(handle, fieldnames=list(row)).writerow(row)
    with pytest.raises(ValueError, match="Duplicate price_id"):
        load_prices_csv(path, date(2026, 9, 1))


def _quote(identifier, amount, region, day, commodity="Пшениця 3 клас", freight=None, basis="Порт"):
    from app.domain import AgrotenderQuote, RoadFreightEstimate
    data = dict(quote_id=identifier, crop_ids=("wheat_spring",), commodity=commodity, amount=amount,
                price_date=day, available_at=datetime(2026, 12, 10, tzinfo=timezone.utc), region=region,
                basis=basis, transport="Авто")
    if freight is not None:
        data["road_freight"] = RoadFreightEstimate(low_uah_t=freight, high_uah_t=freight, distance_km=100,
                                                   destination=region, source="synthetic")
    return AgrotenderQuote(**data)


def test_archive_price_uses_standard_class_best_netback_and_harvest_seasonality():
    from app.rules import load_rules
    _, req, snap, rules = inputs()
    crop = CropVariant(id="wheat_spring", name_uk="Пшениця яра", family="cereals", season_type="spring")
    req.economics = None
    req.as_of_date = snap.as_of_date = date(2026, 12, 10)
    snap.region, snap.prices, snap.agrotender_scenarios = "UA-61", [], True
    snap.agrotender_prices = [
        _quote("port", 7400, "UA-51", date(2026, 12, 9), freight=1800),       # netback 5600
        _quote("near", 6900, "UA-68", date(2026, 12, 8), freight=300),        # netback 6600: best buyer
        _quote("stale", 9000, "UA-68", date(2026, 11, 20), freight=300),      # superseded by newer UA-68 day
        _quote("class2", 8000, "UA-68", date(2026, 12, 8), "Пшениця 2 клас", freight=300),  # not standard
    ]
    plain = compute_economics(crop, req, snap, rules)
    assert plain.price.price_id == "near" and plain.price.base == 6900
    seasonal_rules = rules.model_copy(update={"price_seasonality": load_rules("rules").price_seasonality})
    adjusted = compute_economics(crop, req, snap, seasonal_rules)
    index = seasonal_rules.price_seasonality.crops["wheat"].index
    assert adjusted.price.base == pytest.approx(6900 * (index[6] + index[7]) / 2 / index[11])
    assert any("місяців збирання" in note for note in adjusted.benchmark_notes)


def test_archive_quotes_older_than_a_year_are_rejected_and_old_ones_flagged():
    _, req, snap, rules = inputs()
    crop = CropVariant(id="wheat_spring", name_uk="Пшениця яра", family="cereals", season_type="spring")
    req.economics = None
    req.as_of_date = snap.as_of_date = date(2026, 12, 10)
    snap.region, snap.prices, snap.agrotender_scenarios = "UA-61", [], True
    snap.agrotender_table = True
    snap.agrotender_prices = [_quote("year_old", 9000, "UA-68", date(2025, 12, 1), freight=300)]
    old = compute_economics(crop, req, snap, rules)
    assert old.price is None and "ECON_PRICE_TOO_OLD" in old.issues
    snap.agrotender_prices = [_quote("june", 9000, "UA-68", date(2026, 6, 10), freight=300)]
    stale = compute_economics(crop, req, snap, rules)
    assert stale.price.price_id == "june" and "ECON_PRICE_STALE" in stale.issues
    assert any("днів тому" in note for note in stale.benchmark_notes)


def test_loss_probability_follows_margin_and_is_deterministic():
    from app.domain import EconomicsResult, NormalizedPrice, ScenarioValues
    from app.features.economics import _loss_risk
    crop = CropVariant(id="wheat_spring", name_uk="Пшениця яра", family="cereals", season_type="spring")

    def result(price):
        value = EconomicsResult(
            price=NormalizedPrice(base=price, low=price, high=price, basis="x", vat="unknown",
                                  price_date=date(2026, 12, 1), age_days=9, source="agrotender_table"),
            yield_t_ha=ScenarioValues(low=4, base=5, high=6), costs_uah_ha=30000)
        value.revenue_uah_ha = ScenarioValues(low=price * 4, base=price * 5, high=price * 6)
        value.margin_uah_ha = ScenarioValues(low=price * 4 - 30000, base=price * 5 - 30000, high=price * 6 - 30000)
        _loss_risk(crop, value, None)
        return value

    cheap, fair, rich = result(5000), result(6000), result(9000)
    assert cheap.loss_probability > fair.loss_probability > rich.loss_probability
    assert .3 < fair.loss_probability < .7 and rich.loss_probability < .15
    assert fair.margin_p10_uah_ha < 0 < fair.margin_p90_uah_ha
    assert result(6000).loss_probability == fair.loss_probability
    # An older quote carries unobserved market moves: wider price risk.
    aged = result(6000)
    aged.price.age_days = 240
    _loss_risk(crop, aged, None)
    assert aged.risk_assumptions["price_log_sd"] > fair.risk_assumptions["price_log_sd"]
