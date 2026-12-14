"""Ranking by R = 0.6*S + 0.4*M (S suitability, M profit index) after the suitability threshold.

Economics is stubbed: these tests check ordering and flags, not the margin calculation
(test_economics.py covers that).
"""
from datetime import date

import pytest
from pydantic import ValidationError

from app.api.responses import economics_notes_uk, recommendation_response
from app.domain import (CropVariant, EconomicsResult, FieldSignals, NormalizedHistory,
                        NormalizedPrice, PersonalizationPolicy, ScenarioValues)
from app.ranking.personalized import recommend_personalized
from app.rules.models import month_day
from test_ranking import layer, request, rules, snapshot

REAL_IDS = ["barley_spring", "maize_grain", "oat", "pea_dry", "soybean"]
# Margins (UAH/ha) from the reported screenshot; None = no price.
REAL_MARGINS = {"barley_spring": -16140.0, "maize_grain": 43507.0, "oat": None,
                "pea_dry": -27203.0, "soybean": 128501.0}


def fake_economics(margins):
    def compute(crop, req, snap, rule_set):
        margin = margins.get(crop.id)
        if margin is None:
            return EconomicsResult(issues=["ECON_PRICE_MISSING"])
        price = NormalizedPrice(base=8000, basis="test", price_date=date(2026, 8, 28),
                                age_days=4, source="test")
        return EconomicsResult(complete=True, price=price, costs_uah_ha=1000.0,
                               margin_uah_ha=ScenarioValues(low=margin - 1, base=margin, high=margin + 1))
    return compute


def build(monkeypatch, spec, margins=None, signals=None, policy=None, req=None, **snap_kwargs):
    """spec: list of (crop_id, GAEZ value 0..10000 or a dict of layer kwargs)."""
    monkeypatch.setattr("app.ranking.baseline.compute_economics", fake_economics(margins or {}))
    crops, gaez = [], {}
    for index, (crop_id, value) in enumerate(spec):
        code = f"C{index}"
        extra = value if isinstance(value, dict) else {"value": value}
        crops.append(CropVariant(id=crop_id, name_uk=crop_id.replace("_", " ").title(),
                                 family="synthetic", season_type="winter", gaez_code=code, status="demo"))
        gaez[code] = [layer(code=code, **extra)]
    policy = policy or PersonalizationPolicy(version="t", source="test", avoid_same_crop_predecessor=False)
    snap = snapshot(gaez=gaez, field_signals=signals or FieldSignals(policy=policy), **snap_kwargs)
    # No real sowing windows: these tests check ordering, not the sowing calendar.
    bundle = rules(crops).model_copy(update={"sowing_windows": []})
    return req or request(options={"max_results": 50}), snap, bundle


def order(result):
    return [c.crop_variant for c in result.results]


def test_ties_are_broken_by_margin_not_alphabet(monkeypatch):
    req, snap, bundle = build(monkeypatch, [(c, 10000) for c in REAL_IDS], REAL_MARGINS)
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["soybean", "maize_grain", "barley_spring", "pea_dry", "oat"]
    by_id = {c.crop_variant: c for c in result.results}
    assert by_id["soybean"].is_profitable is True and by_id["barley_spring"].is_profitable is False
    assert by_id["oat"].is_profitable is None and by_id["oat"].margin_rank is None
    assert by_id["oat"].missing_price is True and by_id["maize_grain"].missing_price is False
    assert by_id["soybean"].margin_rank == 1 and by_id["maize_grain"].margin_rank == 2
    assert result.primary_ok is True and result.no_profitable_crop is False
    assert result.economics_unknown is False


def test_rating_formula_min_max_normalisation_and_weights(monkeypatch):
    # R = 0.6*S + 0.4*M; M is min-max normalised over crops that have a margin.
    req, snap, bundle = build(monkeypatch, [(c, 10000) for c in REAL_IDS], REAL_MARGINS)
    result = recommend_personalized(req, snap, bundle)
    by_id = {c.crop_variant: c for c in result.results}
    low, high = -27203.0, 128501.0
    for crop_id, margin in REAL_MARGINS.items():
        crop = by_id[crop_id]
        assert crop.suitability_index == pytest.approx(100.0)
        if margin is None:
            assert crop.profit_index is None and crop.rating_index is None
            continue
        expected_m = (margin - low) / (high - low) * 100
        assert crop.profit_index == pytest.approx(expected_m)
        assert crop.rating_index == pytest.approx(0.6 * 100 + 0.4 * expected_m)
    assert by_id["soybean"].rating_index == pytest.approx(100.0)
    assert by_id["pea_dry"].profit_index == pytest.approx(0.0)
    assert result.rating_weights == {"suitability": 0.6, "profit": 0.4}
    response = recommendation_response(result)
    assert response.rating_weights == {"suitability": 0.6, "profit": 0.4}
    assert response.results[0].rating_index == 100.0
    assert response.results[0].suitability_index == 100.0


def test_missing_margin_never_beats_calculated_one(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {"alpha": None, "beta": -5.0})
    assert order(recommend_personalized(req, snap, bundle)) == ["beta", "alpha"]


def test_zero_margin_is_a_known_margin(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {"alpha": None, "beta": 0.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["beta", "alpha"]
    assert result.results[0].is_profitable is False and result.results[0].margin_rank == 1


def test_unknown_economics_is_not_reported_as_unprofitable(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {})
    result = recommend_personalized(req, snap, bundle)
    assert result.economics_unknown is True and result.no_profitable_crop is False
    assert result.primary_ok is False
    response = recommendation_response(result)
    assert "не прибуткова" not in response.verdict
    assert response.economics_unknown is True and response.no_profitable_crop is False
    assert all(c.is_profitable is None for c in response.results)


def test_all_known_negative_means_no_profitable_crop(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {"alpha": -1.0, "beta": -2.0})
    result = recommend_personalized(req, snap, bundle)
    assert result.no_profitable_crop is True and result.primary_ok is False
    assert result.economics_unknown is False
    assert "жодна з оцінених культур не прибуткова" in recommendation_response(result).verdict


def test_profit_can_outweigh_a_small_suitability_gap_and_suitability_can_outweigh_profit(monkeypatch):
    # S=90 at a loss vs S=80 at a profit: M = 0 / 100, R = 54 / 88.
    req, snap, bundle = build(monkeypatch, [("alpha", 9000), ("beta", 8000)], {"alpha": -100.0, "beta": 100.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["beta", "alpha"]
    assert [round(c.rating_index, 1) for c in result.results] == [88.0, 54.0]
    assert result.primary_ok is True
    # a: S=100, M=90 → R=96; b: S=70, M=100 → R=82; c: S=70, M=0 → R=42.
    req, snap, bundle = build(monkeypatch, [("a", 10000), ("b", 7000), ("c", 7000)],
                              {"a": 90.0, "b": 100.0, "c": 0.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["a", "b", "c"]
    assert [round(c.rating_index, 1) for c in result.results] == [96.0, 82.0, 42.0]


def test_verdict_names_first_profitable_when_top_of_rating_is_a_loss(monkeypatch):
    # alpha: S=100 at a loss (R=60); beta is profitable but below the threshold, so it stays after alpha.
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 4000)], {"alpha": -100.0, "beta": 100.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["alpha", "beta"]
    assert result.primary_ok is False and result.no_profitable_crop is False
    verdict = recommendation_response(result).verdict
    assert "Перша в рейтингу — Alpha" in verdict and "Beta" in verdict


def test_profit_index_edge_cases(monkeypatch):
    # a single profitable crop
    req, snap, bundle = build(monkeypatch, [("alpha", 10000)], {"alpha": 500.0})
    assert recommend_personalized(req, snap, bundle).results[0].profit_index == 100.0
    # equal positive margins
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {"alpha": 7.0, "beta": 7.0})
    assert [c.profit_index for c in recommend_personalized(req, snap, bundle).results] == [100.0, 100.0]
    # no profitable crop: the least-bad loss must not get M = 100
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 10000)], {"alpha": -1.0, "beta": -50.0})
    result = recommend_personalized(req, snap, bundle)
    assert [c.profit_index for c in result.results] == [0.0, 0.0]
    assert [c.rating_index for c in result.results] == [pytest.approx(60.0)] * 2
    # no margins at all: M and R unknown, S still set
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 9000)], {})
    result = recommend_personalized(req, snap, bundle)
    assert [c.profit_index for c in result.results] == [None, None]
    assert [c.rating_index for c in result.results] == [None, None]
    assert order(result) == ["alpha", "beta"] and result.results[0].suitability_index == 100.0
    assert recommendation_response(result).results[0].rating_index is None


def test_profit_weight_is_configurable(monkeypatch):
    margins = {"alpha": -100.0, "beta": 100.0}
    spec = [("alpha", 9000), ("beta", 8000)]
    zero = PersonalizationPolicy(version="t", source="s", avoid_same_crop_predecessor=False, profit_weight=0)
    req, snap, bundle = build(monkeypatch, spec, margins, policy=zero)
    assert order(recommend_personalized(req, snap, bundle)) == ["alpha", "beta"]
    full = PersonalizationPolicy(version="t", source="s", avoid_same_crop_predecessor=False, profit_weight=1)
    req, snap, bundle = build(monkeypatch, spec, margins, policy=full)
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["beta", "alpha"] and result.rating_weights == {"suitability": 0.0, "profit": 1.0}


def test_threshold_uses_mid_not_lo_so_partial_coverage_is_not_dropped(monkeypatch):
    # Partial cell coverage zeroes lo, but mid stays 1.0: the crop must stay eligible.
    req, snap, bundle = build(monkeypatch,
        [("alpha", {"value": 10000, "coverage_valid": .6}), ("beta", 10000)],
        {"alpha": 10.0, "beta": -10.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["alpha", "beta"]
    assert result.results[0].agro_score.lo == 0 and result.results[0].agro_score.mid == 1


def test_below_threshold_crop_is_ranked_last_but_kept(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("low_but_rich", 3000), ("high_but_poor", 9000)],
                              {"low_but_rich": 999999.0, "high_but_poor": -5.0})
    result = recommend_personalized(req, snap, bundle)
    assert order(result) == ["high_but_poor", "low_but_rich"]
    assert [c.rank for c in result.results] == [1, 2]


def test_all_crops_are_ranked_and_max_results_limits_only_the_default_view(monkeypatch):
    ids = [f"crop{i}" for i in range(7)]
    spec = [(c, 10000) for c in ids]
    margins = {c: float(i) for i, c in enumerate(ids)}
    req, snap, bundle = build(monkeypatch, spec, margins, req=request())  # default max_results = 5
    default = recommend_personalized(req, snap, bundle)
    assert len(default.results) == 5 and default.rank_total == 7
    req, snap, bundle = build(monkeypatch, spec, margins)  # max_results = 50
    full = recommend_personalized(req, snap, bundle)
    assert order(full) == list(reversed(ids))
    assert [c.rank for c in full.results] == list(range(1, 8)) and full.rank_total == 7
    assert [c.margin_rank for c in full.results] == list(range(1, 8))


def test_selected_crop_outside_top_is_returned_with_its_real_rank(monkeypatch):
    ids = [f"crop{i}" for i in range(7)]
    margins = {c: float(i) for i, c in enumerate(ids)}  # crop0 has the worst margin, so it ranks 7th
    req, snap, bundle = build(monkeypatch, [(c, 10000) for c in ids], margins,
                              req=request(compare_crops=["crop0"]))
    result = recommend_personalized(req, snap, bundle)
    assert len(result.results) == 6
    chosen = result.results[-1]
    assert chosen.crop_variant == "crop0" and chosen.rank == 7 and chosen.is_selected
    assert sum(c.is_selected for c in result.results) == 1
    assert result.rank_total == 7 and not result.selected_not_ranked
    assert recommendation_response(result).results[-1].rank == 7


def test_selected_crop_can_be_chosen_by_parent_name(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("barley_spring", 10000), ("maize_grain", 10000)],
                              {"barley_spring": 1.0, "maize_grain": 2.0}, req=request(compare_crops=["maize"]))
    flags = {c.crop_variant: c.is_selected for c in recommend_personalized(req, snap, bundle).results}
    assert flags == {"barley_spring": False, "maize_grain": True}


def test_selected_but_unranked_crops_get_a_reason(monkeypatch):
    monkeypatch.setattr("app.ranking.baseline.compute_economics", fake_economics({}))
    no_gaez = CropVariant(id="millet", name_uk="Просо", family="synthetic", season_type="winter", status="demo")
    ranked = CropVariant(id="alpha", name_uk="Альфа", family="synthetic", season_type="winter",
                         gaez_code="C0", status="demo")
    policy = PersonalizationPolicy(version="t", source="test", avoid_same_crop_predecessor=False)
    snap = snapshot(gaez={"C0": [layer(code="C0", value=10000)]}, field_signals=FieldSignals(policy=policy))
    req = request(compare_crops=["millet", "durum_wheat", "alpha"])
    result = recommend_personalized(req, snap, rules([ranked, no_gaez]))
    reasons = {item.crop_id: item for item in result.selected_not_ranked}
    assert set(reasons) == {"millet", "durum_wheat"}
    assert reasons["millet"].reason == "Для цієї культури немає шару GAEZ."
    assert reasons["millet"].name_uk == "Просо"
    assert reasons["durum_wheat"].reason == "Модель поки не оцінює цю культуру."
    assert reasons["durum_wheat"].name_uk is None
    assert [c.crop_variant for c in result.results] == ["alpha"]
    assert recommendation_response(result).selected_not_ranked == result.selected_not_ranked


def test_saturated_flag_marks_gaez_index_100(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000), ("beta", 9000)], {})
    flags = {c.crop_variant: c.saturated for c in recommend_personalized(req, snap, bundle).results}
    assert flags == {"alpha": True, "beta": False}


def test_rotation_and_weather_flags_follow_personalization_not_baseline_stubs(monkeypatch):
    spec = [("alpha", 10000)]
    # History plus the predecessor check enabled: rotation was really assessed.
    policy = PersonalizationPolicy(version="t", source="test", avoid_same_crop_predecessor=True)
    req, snap, bundle = build(monkeypatch, spec, {}, policy=policy)
    crop = recommend_personalized(req, snap, bundle).results[0]
    assert crop.rotation_applied is True and crop.weather_applied is False
    # Empty history: the check is "unknown", so nothing was applied.
    empty = NormalizedHistory(records=[], quality="high", occupied=False)
    req, snap, bundle = build(monkeypatch, spec, {}, policy=policy, history=empty)
    assert recommend_personalized(req, snap, bundle).results[0].rotation_applied is False
    # A weather/index rule with data: the adjustment was really applied.
    rule = {"id": "ndmi", "crops": ["alpha"], "metric": "NDMI.mean", "operator": "lt", "threshold": .1,
            "source": "synthetic", "explanation_uk": "Низький NDMI."}
    weather_policy = PersonalizationPolicy.model_validate({
        "version": "t", "source": "test", "avoid_same_crop_predecessor": False, "rules": [rule]})
    signals = FieldSignals(policy=weather_policy, metrics={"NDMI.mean": -.2},
                           metric_dates={"NDMI.mean": date(2026, 9, 1)}, metric_sources={"NDMI.mean": ["platform"]},
                           weather={"sowing_dates": {"alpha": "2026-09-05"}})
    req, snap, bundle = build(monkeypatch, spec, {}, signals=signals)
    crop = recommend_personalized(req, snap, bundle).results[0]
    assert crop.weather_applied is True and crop.ranking_score.mid < 1


def test_economics_codes_are_translated_with_a_neutral_fallback():
    assert economics_notes_uk(["ECON_PRICE_STALE", "ECON_PRICE_TOO_OLD", "ECON_PRICE_MISSING"]) == [
        "Ціна застаріла", "Немає ринкової ціни"]
    assert economics_notes_uk(["ECON_SOMETHING_NEW"]) == ["Економічні дані неповні"]


def test_benchmark_margin_is_flagged_preliminary(monkeypatch):
    req, snap, bundle = build(monkeypatch, [("alpha", 10000)], {"alpha": 5.0})
    result = recommend_personalized(req, snap, bundle)
    result.results[0].economics.complete = False  # benchmark economics: margin present but not "complete"
    assert recommendation_response(result).results[0].economics_preliminary is True


def test_result_is_deterministic_and_hash_covers_new_request_field(monkeypatch):
    req, snap, bundle = build(monkeypatch, [(c, 10000) for c in REAL_IDS], REAL_MARGINS)
    first = recommend_personalized(req, snap, bundle)
    assert first.model_dump_json() == recommend_personalized(req, snap, bundle).model_dump_json()
    chosen = req.model_copy(update={"compare_crops": ["oat"]})
    assert recommend_personalized(chosen, snap, bundle).recommendation_id != first.recommendation_id


def test_month_day_accepts_leap_day_and_rejects_impossible_dates():
    assert month_day("02-29") == "02-29"
    for bad in ("02-30", "13-01", "2-9", "04-31"):
        with pytest.raises(ValueError):
            month_day(bad)


def test_policy_thresholds_are_validated_and_shipped_policy_loads():
    with pytest.raises(ValidationError):
        PersonalizationPolicy(version="t", source="s", profit_weight=1.2)
    with pytest.raises(ValidationError):
        PersonalizationPolicy(version="t", source="s", suitability_min=1.5)
    shipped = PersonalizationPolicy.model_validate_json(
        open("rules/personalization.json", encoding="utf-8").read())
    assert shipped.suitability_min == 0.3 and shipped.profit_weight == 0.4


def test_every_economics_code_in_the_model_has_a_ukrainian_label():
    import re
    from pathlib import Path
    from app.api.responses import ECON_ISSUES_UK
    codes = {code for path in Path("app").rglob("*.py")
             for code in re.findall(r'"(ECON_[A-Z_]+)"', path.read_text(encoding="utf-8"))}
    assert codes - set(ECON_ISSUES_UK) == set()
