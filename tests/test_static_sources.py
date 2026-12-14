import json

import httpx
import numpy as np
import pytest
from pydantic import ValidationError

from app.adapters.field_productivity import field_percentile, worldcover_tile
from app.adapters.soilgrids import PublicSoil
from app.domain import PersonalizationPolicy, PersonalizationRule
from app.ranking.personalized import recommend_personalized
from test_personalization import field_geometry, policy, synthetic_candidates
from test_ranking import request


def test_soilgrids_thickness_weighted_topsoil_and_validation():
    def respond(req):
        assert req.url.params.get_list("depth") == ["0-5cm", "5-15cm", "15-30cm"]
        def layer(name, values):
            return {"name": name, "depths": [{"label": label, "values": {"mean": value}}
                                             for label, value in zip(["0-5cm", "5-15cm", "15-30cm"], values)]}
        return httpx.Response(200, json={"properties": {"layers": [
            layer("phh2o", [50, 60, 70]), layer("clay", [200, 250, 300]), layer("soc", [300, 200, 100])]}})
    data = PublicSoil(httpx.MockTransport(respond)).collect(field_geometry())
    assert data["soil"]["ph"] == pytest.approx((5.0 * 5 + 6.0 * 10 + 7.0 * 15) / 30, abs=.01)
    assert data["soil"]["clay_pct"] == pytest.approx((20 * 5 + 25 * 10 + 30 * 15) / 30, abs=.01)
    empty = httpx.MockTransport(lambda req: httpx.Response(200, json={"properties": {"layers": []}}))
    with pytest.raises(ValueError, match="NO_DATA"):
        PublicSoil(empty).collect(field_geometry())


def test_productivity_percentile_requires_clear_field_and_enough_cropland():
    ndvi = np.full((40, 40), .5, dtype="float32")
    ndvi[:20] = .8
    inside = np.zeros((40, 40), bool)
    inside[18:22, 18:22] = True
    ndvi[inside] = .7
    valid = np.ones((40, 40), bool)
    result = field_percentile(ndvi, inside, valid)
    assert result["percentile"] == pytest.approx(.5, abs=.02)
    cloudy = valid.copy()
    cloudy[18:21, 18:22] = False
    assert field_percentile(ndvi, inside, cloudy) is None
    assert field_percentile(ndvi, inside, inside | np.zeros_like(valid)) is None
    assert worldcover_tile(25.7, 48.8) == "N48E024" and worldcover_tile(30.5, 50.4) == "N48E030"


def test_static_rules_apply_regardless_of_sowing_and_crop_sensitivity():
    with pytest.raises(ValidationError):
        PersonalizationRule(id="x", crops=["*"], metric="soil.ph", operator="lt", threshold=5,
                            source="s", explanation_uk="x")
    with pytest.raises(ValidationError):
        PersonalizationRule(id="x", crops=["*"], metric="NDMI.mean", operator="lt", threshold=5, static=True,
                            source="s", explanation_uk="x")
    _, snap, bundle = synthetic_candidates(1)
    rule = {"id": "soil", "crops": ["*"], "metric": "soil.ph", "operator": "lt", "threshold": 5.6,
            "full_risk_at": 5.0, "curve": "logistic", "weight": .2, "static": True, "horizon_days": 0,
            "source": "synthetic", "explanation_uk": "Кислий ґрунт."}
    snap.field_signals.policy = policy(rules=[rule])
    # Sowing far outside every weather horizon: soil still applies.
    snap.field_signals.weather["sowing_dates"] = {"crop0": "2027-04-20"}
    snap.field_signals.metrics = {"soil.ph": 5.0}
    acid = recommend_personalized(request(), snap, bundle).results[0]
    snap.field_signals.metrics = {"soil.ph": 6.8}
    neutral = recommend_personalized(request(), snap, bundle).results[0]
    snap.field_signals.metrics = {}
    missing = recommend_personalized(request(), snap, bundle).results[0]
    assert acid.ranking_score.mid < neutral.ranking_score.mid < missing.ranking_score.mid + 1e-9
    assert acid.personalization.assessments[0].outcome == "risk"
    assert missing.personalization.assessments[0].outcome == "not_applicable"


def test_shipped_policy_ph_groups_cover_catalog_once():
    configured = PersonalizationPolicy.model_validate(json.load(open("rules/personalization.json")))
    groups = [rule for rule in configured.rules if rule.metric == "soil.ph"]
    crops = [crop for rule in groups for crop in rule.crops]
    assert len(crops) == len(set(crops)) == 12
    sensitive = next(r for r in groups if "sugar_beet" in r.crops)
    tolerant = next(r for r in groups if "oat" in r.crops)
    assert sensitive.threshold > tolerant.threshold
