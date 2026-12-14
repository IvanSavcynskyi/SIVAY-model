from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.domain import CellValue, GaezFieldValue, GaezYieldReference
from app.ranking.potential import attainable_potential, field_yield_factor, percentile
from app.rules import load_rules

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def layer(variable, value, cells=(), coverage=1.0, wsim="HRLM"):
    return GaezFieldValue(layer_code=f"L.{variable}", variable=variable,
        unit="index_0_10000" if variable.endswith("SUX") else "kg_dw_ha", crop_code="BRL", wsim=wsim,
        native_res_deg=1/12, field_area_ha=50, cell_area_ha_mean=6000, field_to_cell_ratio=.01,
        coverage_valid=coverage, n_cells=max(1, len(cells)), mean_w=value,
        per_cell=[CellValue(value=v, area_fraction=.5) for v in cells],
        source_sha256="0" * 64, retrieved_at=NOW, available_at=NOW)


def reference(beta=.78):
    return GaezYieldReference.model_validate({
        "version": "t", "variable": "RES05-YCX", "wsim": "HRLM", "unit": "kg_dw_ha", "period": "HP0120",
        "source": "synthetic", "yield_elasticity": {"beta": beta, "n_pairs": 10, "correlation": .7,
                                                   "method": "t", "source": "t"},
        "crops": {"BRL": {"layer_code": "L", "sha256": "0", "regions": {
            "UA": {"mean": 5000, "n_cells": 100, "quantiles": [1000 + 80 * i for i in range(101)]},
            "UA-61": {"mean": 8000, "n_cells": 10}}}}})


def test_percentile_interpolates_and_saturates_only_at_the_national_extremes():
    quantiles = [float(i) for i in range(101)]
    assert percentile(-5, quantiles) == 0 and percentile(500, quantiles) == 1
    assert percentile(42.5, quantiles) == pytest.approx(.425)
    assert percentile(5, [0.0] * 10 + [5.0] * 11 + [float(i) for i in range(6, 86)]) == pytest.approx(.15)


def test_attainable_yield_resolves_crops_with_saturated_suitability():
    crop = SimpleNamespace(gaez_code="BRL")
    high = attainable_potential(crop, [layer("RES05-SUX", 10000), layer("RES05-YCX", 8200, [8000, 8400])],
                                reference(), "HRLM")
    low = attainable_potential(crop, [layer("RES05-SUX", 10000), layer("RES05-YCX", 5000)], reference(), "HRLM")
    assert high[0].mid == pytest.approx(.9) and low[0].mid == pytest.approx(.5)
    assert high[0].lo < high[0].mid < high[0].hi and high[1].mid == pytest.approx(8.2)
    assert attainable_potential(crop, [layer("RES05-YCX", 8200)], reference(), "LRLM") is None
    assert attainable_potential(crop, [layer("RES05-YCX", 8200, coverage=.3)], reference(), "HRLM") is None
    partial = attainable_potential(crop, [layer("RES05-YCX", 8200, coverage=.6)], reference(), "HRLM")
    assert partial[0].lo == 0


def test_statistical_yield_factor_uses_scope_mean_and_damped_elasticity():
    crop = SimpleNamespace(gaez_code="BRL")
    snap = SimpleNamespace(gaez={"BRL": [layer("RES05-YCX", 8500)]})
    national = field_yield_factor(crop, snap, reference(), "HRLM", "UA")
    assert national["factor"] == pytest.approx((8500 / 5000) ** .78)
    oblast = field_yield_factor(crop, snap, reference(), "HRLM", "UA-61")
    assert oblast["factor"] == pytest.approx((8500 / 8000) ** .78)
    capped = field_yield_factor(crop, SimpleNamespace(gaez={"BRL": [layer("RES05-YCX", 50000)]}),
                                reference(beta=1), "HRLM", "UA")
    assert capped["factor"] == 2.0
    assert field_yield_factor(crop, snap, reference(), "HRLM", "UA-05") is None


def test_shipped_reference_is_calibrated_and_covers_the_catalog():
    rules = load_rules("rules")
    ref = rules.gaez_reference
    assert ref is not None and 0 < ref.yield_elasticity.beta < 1 and ref.yield_elasticity.n_pairs >= 100
    assert {crop.gaez_code for crop in rules.catalog} <= set(ref.crops)
