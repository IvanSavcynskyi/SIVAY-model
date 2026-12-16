"""Personalized risk ordering over real GAEZ, without invented yield multipliers."""
from math import floor
from statistics import median

from app.canonical import digest
from app.domain import (Explanation, InputRequest, PersonalizationAssessment,
                        PersonalizationResult, RecommendationResult, SelectedNotRanked,
                        StabilityResult, TraceEvent)
from app.ranking.baseline import recommend_baseline
from app.ranking.sowing import sowing_plan
from app.ranking.weighted import calculate_weighted

ALGORITHM_VERSION = "personalized-2.6.0"
ALIASES = {"pea_dry": "pea", "maize_grain": "maize", "corn": "maize",
           "wheat_durum": "wheat"}


def parent(identifier):
    value = identifier.lower().strip()
    return ALIASES.get(value, value.removesuffix("_winter").removesuffix("_spring"))


def _assessment(identifier, source, outcome, priority, text, **facts):
    return PersonalizationAssessment(rule_id=identifier, source=source, outcome=outcome,
        priority=priority if outcome in {"risk", "unknown"} else 0,
        explanation_uk=text, facts=facts)


def display_points(score):
    """Whole points of 100, rounded half up as clients display them."""
    return floor(score * 100 + .5 + 1e-9)


def _margin_order(candidate):
    margin = candidate.economics.central_margin if candidate.economics else None
    if margin is None:
        return (1, 0)
    return (0, -margin)


def _rotation(crop, req, snap, policy):
    rows = [r for r in snap.history.records if r.status != "planned"
            and r.season_year < req.target_season.harvest_year]
    assessments = []
    if policy.avoid_same_crop_predecessor:
        recent = [r for r in rows if r.role != "cover_crop"
                  and r.season_year == req.target_season.harvest_year - 1]
        if not recent:
            outcome, text = "unknown", "Немає історії попереднього сезону для перевірки повторного посіву."
        else:
            repeated = [r for r in recent if parent(r.crop) == parent(crop.id)]
            outcome = "risk" if repeated else "pass"
            text = ("Ця культура була на полі в попередньому сезоні; знижено її пріоритет."
                    if repeated else "Повторний посів тієї самої культури за наданою історією не виявлено.")
        assessments.append(_assessment("rotation.predecessor", policy.source, outcome, 2, text,
            records=[r.model_dump(mode="json") for r in recent]))
    minimum = policy.min_return_years.get(crop.id, policy.min_return_years.get(parent(crop.id)))
    avoided = policy.avoid_predecessors.get(crop.id, policy.avoid_predecessors.get(parent(crop.id)))
    if avoided:
        recent = [r for r in rows if r.role != "cover_crop"
                  and r.season_year == req.target_season.harvest_year - 1]
        outcome = ("unknown" if not recent else "risk" if any(
            parent(r.crop) in {parent(c) for c in avoided} for r in recent) else "pass")
        assessments.append(_assessment("rotation.farm_predecessors", policy.source, outcome, 2,
            "Перевірка небажаних попередників за правилами господарства: " + outcome + ".",
            avoided_predecessors=avoided, observed_predecessors=[r.crop for r in recent]))
    if minimum:
        recent_years = set(range(req.target_season.harvest_year - minimum + 1,
                                 req.target_season.harvest_year))
        repeated = [r for r in rows if parent(r.crop) == parent(crop.id) and r.season_year in recent_years]
        known_years = {r.season_year for r in rows if r.role == "main"}
        gaps = recent_years - known_years
        if repeated:
            outcome, text = "risk", f"Не витримано заданий інтервал повернення культури: {minimum} років."
        elif gaps:
            outcome, text = "unknown", "Історія неповна для перевірки інтервалу повернення культури."
        else:
            outcome, text = "pass", "За наданою історією інтервал повернення культури витримано."
        assessments.append(_assessment("rotation.return", policy.source, outcome, 3, text,
            min_return_years=minimum, missing_years=sorted(gaps),
            observed_years=sorted({r.season_year for r in repeated})))
    return assessments


def _rule(rule, crop, req, snap, plan):
    if not any(selector == "*" or selector == crop.id or selector == parent(crop.id)
               for selector in rule.crops):
        return None
    facts = {"metric": rule.metric, "operator": rule.operator, "threshold": rule.threshold,
             "horizon_days": rule.horizon_days, "weight": rule.weight, "full_risk_at": rule.full_risk_at,
             "sowing_date": plan.when.isoformat(), "sowing_date_source": plan.source,
             "curve": rule.shape}
    sensitivity = rule.crop_sensitivity.get(crop.id, rule.crop_sensitivity.get(
        parent(crop.id), rule.crop_sensitivity.get("*", 1)))
    if sensitivity != 1:
        facts["crop_sensitivity"] = sensitivity
    if rule.static:
        value = snap.field_signals.metrics.get(rule.metric)
        facts.update(value=value, sources=snap.field_signals.metric_sources.get(rule.metric, []), static=True)
        if value is None:
            # A property that could not be retrieved is not evidence of a problem.
            return _assessment(rule.id, rule.source, "not_applicable", 0,
                "Немає даних про цю властивість поля; поправка не застосована.", **facts)
        risk = value < rule.threshold if rule.operator == "lt" else value > rule.threshold
        calm = ("Властивість поля сприятлива; поправка мала." if rule.shape == "logistic"
                else f"Умова ризику «{rule.id}» не спрацювала.")
        return _assessment(rule.id, rule.source, "risk" if risk else "pass", rule.priority,
                           rule.explanation_uk if risk else calm, **facts)
    if not plan.year_matches:
        return _assessment(rule.id, rule.source, "unknown", rule.priority,
            "Дата посіву не відповідає цільовому сезону цієї культури; уточніть план посіву.", **facts)
    horizon = min(7, rule.horizon_days) if rule.metric.startswith("forecast.") else rule.horizon_days
    signals = snap.field_signals
    until_sowing = (plan.when - req.as_of_date).days
    metric = rule.metric
    if not 0 <= until_sowing <= horizon:
        historical_horizon = rule.historical_horizon_days
        if metric.startswith(("NDVI.", "NDMI.")):
            metric = "history." + metric
        observed = signals.metric_dates.get(metric)
        lead = (plan.when - observed).days if observed and observed <= req.as_of_date else None
        if (historical_horizon is None or until_sowing < 0 or lead is None
                or lead >= historical_horizon or metric not in signals.metrics):
            return _assessment(rule.id, rule.source, "not_applicable", 0,
                "Умови на поточну дату не поширюються на цей строк посіву.", outside_horizon=True, **facts)
        scale = .25 * min(1, (historical_horizon - lead) / (historical_horizon - horizon))
        facts.update(historical=True, historical_horizon_days=historical_horizon,
                     observed_at=observed.isoformat(), days_from_observation_to_sowing=lead,
                     weight_multiplier=scale)
    if rule.requires_vegetation:
        cover = signals.metrics.get("NDVI.mean")
        if facts.get("historical"):
            ndvi = signals.indices.get("NDVI", {})
            cover = ndvi.get("mean") if ndvi.get("date") == facts["observed_at"] else None
        facts.update(vegetation_ndvi=cover, vegetation_threshold=rule.vegetation_threshold)
        if cover is None:
            return _assessment(rule.id, rule.source, "not_applicable" if facts.get("historical") else "unknown", rule.priority,
                "Потрібен свіжий NDVI для перевірки застосовності індексної поправки.", **facts)
        if cover < rule.vegetation_threshold:
            return _assessment(rule.id, rule.source, "not_applicable", 0,
                "Індексна поправка для рослинності не застосовується за низького рослинного покриву.", **facts)
    value = signals.metrics.get(metric)
    facts.update(value=value, sources=signals.metric_sources.get(metric, []))
    if value is None:
        return _assessment(rule.id, rule.source, "unknown", rule.priority,
            "Для правила немає свіжих даних достатньої якості; пропуск не вважається сприятливими умовами.", **facts)
    risk = value < rule.threshold if rule.operator == "lt" else value > rule.threshold
    residual = rule.shape == "logistic"
    if facts.get("historical"):
        index = rule.metric.split('.')[0]
        text = ("Історичний дефіцит атмосферного зволоження." if metric.startswith("weather.")
                else f"Історично низький {index}." if rule.metric.endswith(".mean")
                else f"Зафіксовано історичне зниження {index} за наявності рослинності.")
        calm = ("Історичний показник сприятливий; застосовано лише малу залишкову поправку."
                if residual else "Історичний показник не вказує на ризик за цим правилом.")
        return _assessment(rule.id, rule.source, "risk" if risk else "pass", rule.priority,
                           text if risk else calm, **facts)
    calm = ("Умови сприятливі; поправка мала й зменшується з покращенням показника."
            if residual else f"Умова ризику «{rule.id}» не спрацювала.")
    return _assessment(rule.id, rule.source, "risk" if risk else "pass", rule.priority,
        rule.explanation_uk if risk else calm, **facts)


MAX_RANKED = 50  # RankedCrop.rank / RecommendationResult.results limit

NOT_RANKED_REASONS_UK = {
    "SOWING_WINDOW_CLOSED": "Посівне вікно для цієї культури завершилося.",
    "TARGET_SOWING_YEAR_PASSED": "Рік посіву для заданого сезону вже минув.",
    "NOT_IN_GAEZ_CATALOG": "Для цієї культури немає шару GAEZ.",
    "GAEZ_NO_COVERAGE": "Немає даних GAEZ для розташування поля.",
    "GAEZ_ZERO_SUITABILITY": "Придатність за GAEZ нульова.",
    "USER_CONSTRAINT": "Культуру виключено обмеженням користувача.",
}


def _matches(selector, crop_id):
    return selector == crop_id or parent(selector) == parent(crop_id)


def _rate(candidates, score_of, margin_of, profit_weight):
    """Set S, M and R = (1 - w)*S + w*M (all 0-100) on every candidate.

    M = (P - P_min) / (P_max - P_min) * 100 over crops that have a margin. Edge cases:
    - no margins at all: M and R are None;
    - no profitable crop (P_max <= 0): M = 0, otherwise the least-bad loss would score 100;
    - P_max == P_min > 0: M = 100.
    A crop without a margin keeps S, but its M and R are None and it ranks after rated crops.
    """
    margins = {c.crop_variant: margin_of(c) for c in candidates}
    known = [m for m in margins.values() if m is not None]
    low, high = (min(known), max(known)) if known else (None, None)
    for candidate in candidates:
        margin = margins[candidate.crop_variant]
        suitability = score_of(candidate).mid * 100
        if margin is None:
            profit = rating = None
        else:
            if high <= 0:
                profit = 0.0
            elif high == low:
                profit = 100.0
            else:
                profit = (margin - low) / (high - low) * 100
            rating = (1 - profit_weight) * suitability + profit_weight * profit
        candidate.suitability_index, candidate.profit_index, candidate.rating_index = suitability, profit, rating


def _annotate(candidates, req, rules, score_of, margin_of):
    """Fill UI helper fields: suitability and margin ranks, profitability, applied-adjustment flags."""
    selected = list(req.compare_crops)
    by_suitability = sorted(candidates, key=lambda c: (-score_of(c).mid, -score_of(c).lo, c.crop_variant))
    with_margin = sorted((c for c in candidates if margin_of(c) is not None),
                         key=lambda c: (-margin_of(c), c.crop_variant))
    suitability_rank = {c.crop_variant: i for i, c in enumerate(by_suitability, 1)}
    margin_rank = {c.crop_variant: i for i, c in enumerate(with_margin, 1)}
    for candidate in candidates:
        margin = margin_of(candidate)
        eco = candidate.economics
        issues = list(dict.fromkeys(eco.issues)) if eco else []
        candidate.suitability_rank = suitability_rank[candidate.crop_variant]
        candidate.margin_rank = margin_rank.get(candidate.crop_variant)
        candidate.is_profitable = None if margin is None else margin > 0
        candidate.missing_price = eco is None or eco.price is None or "ECON_PRICE_MISSING" in issues
        candidate.economics_issues = issues
        weighted = candidate.personalization.weighted
        candidate.weather_applied = bool(weighted and any(
            c.outcome in {"risk", "pass"} and c.weight > 0 for c in weighted.contributions))
        candidate.rotation_applied = any(
            a.rule_id.startswith("rotation.") and a.outcome in {"risk", "pass"}
            for a in candidate.personalization.assessments)
        candidate.saturated = candidate.gaez.suitability_index.mid >= 100.0 - 1e-9
        candidate.is_selected = any(_matches(sel, candidate.crop_variant) for sel in selected)


def _selected_not_ranked(req, rules, result, candidates):
    """Selected crops that got no rank, each with a Ukrainian reason."""
    ranked = {c.crop_variant for c in candidates} or {c.crop_variant for c in result.results}
    reasons = {}
    for item in result.not_evaluated:
        reasons.setdefault(item.crop_variant, item.reason)
    for item in result.below_threshold:
        reasons.setdefault(item.crop_variant, item.reason)
    for item in result.excluded:
        reasons.setdefault(item.crop_variant, "USER_CONSTRAINT" if item.gate == "USER_CONSTRAINT" else item.text)
    missing = []
    for selector in dict.fromkeys(req.compare_crops):
        variants = [v for v in rules.catalog if _matches(selector, v.id)]
        if not variants:
            missing.append(SelectedNotRanked(crop_id=selector,
                reason="Модель поки не оцінює цю культуру."))
            continue
        if any(v.id in ranked for v in variants):
            continue
        variant = variants[0]
        code = next((reasons[v.id] for v in variants if v.id in reasons), None)
        text = NOT_RANKED_REASONS_UK.get(code, code if code and " " in code else None)
        missing.append(SelectedNotRanked(crop_id=variant.id, name_uk=variant.name_uk,
            reason=text or "Культуру не оцінено за наявними даними."))
    return missing


def recommend_personalized(req, snap, rules):
    plans = {crop.id: sowing_plan(crop, req, snap, rules, parent(crop.id)) for crop in rules.catalog}
    result = recommend_baseline(req, snap, rules, sowing_plans=plans)
    policy = snap.field_signals.policy
    if policy is None or not result.results:
        result.selected_not_ranked = _selected_not_ranked(req, rules, result, [])
        return _version_result(result, req, snap, rules, policy)
    candidates, trace = [], result.trace
    for variant in rules.catalog:
        # Evaluate every eligible candidate before truncating to five; otherwise
        # a previously sixth crop could never replace a risky top-five crop.
        single_rules = rules.model_copy(update={"catalog": [variant]})
        single = recommend_baseline(req, snap, single_rules, sowing_plans=plans)
        if not single.results:
            continue
        candidate = single.results[0]
        plan = plans[variant.id]
        assessments = _rotation(variant, req, snap, policy)
        assessments += [assessment for rule in policy.rules
                        if (assessment := _rule(rule, variant, req, snap, plan)) is not None]
        priority = max((a.priority for a in assessments), default=0)
        weighted = calculate_weighted(candidate.agro_score, assessments, policy)
        candidate.ranking_score = weighted.final_score
        candidate.personalization = PersonalizationResult(policy_version=policy.version,
            policy_status=policy.status, risk_priority=priority, assessments=assessments,
            ranking_method="rotation_then_weighted_score", weighted=weighted,
            metrics=snap.field_signals.metrics, sources=snap.field_signals.metric_sources,
            evidence={"sowing": {"date": plan.when.isoformat(), "source": plan.source,
                                 "year_matches": plan.year_matches},
                      "indices": snap.field_signals.indices, "images": snap.field_signals.images,
                      "weather": snap.field_signals.weather, "issues": snap.field_signals.issues})
        identifier = "personalize:" + variant.id
        trace.append(TraceEvent(id=identifier, code="PERSONALIZATION", crop=variant.id,
            params=candidate.personalization.model_dump(mode="json"),
            source_refs=sorted({s for sources in snap.field_signals.metric_sources.values() for s in sources})))
        candidate.reasons = [Explanation(text="Персоналізація за даними поля.", trace_event_id=identifier)]
        candidate.limitations = []
        candidate.stability = StabilityResult(p_top5=0, rank_range=(1, max(1, len(rules.catalog))),
            rank_median=None, label="unavailable", main_driver="personalization_not_calibrated")
        candidate.data_quality.issues += ["PERSONALIZATION_NOT_FIELD_VALIDATED", *snap.field_signals.issues]
        candidates.append(candidate)
    min_suitability = policy.suitability_min

    def score_of(candidate):
        return candidate.ranking_score or candidate.agro_score

    def margin_of(candidate):
        # Use the base margin whenever present, regardless of economics.complete:
        # benchmark economics has complete=False but is what the user sees.
        eco = candidate.economics
        return eco.margin_uah_ha.base if eco is not None and eco.margin_uah_ha is not None else None

    # M and R depend on the whole candidate set, so compute them before sorting.
    _rate(candidates, score_of, margin_of, policy.profit_weight)

    def head(candidate):
        # Only confirmed rotation conflicts outrank the rating. Missing crop
        # history is the same unknown for every crop, so it must not demote
        # crops that merely have more rotation rules (sunflower's return gap).
        risks = [a for a in candidate.personalization.assessments
                 if a.rule_id.startswith("rotation.") and a.outcome == "risk"]
        return (max((a.priority for a in risks), default=0), len(risks),
                score_of(candidate).mid < min_suitability)

    def order(candidate):
        # Rotation, then below-threshold crops last, then R (unrated after
        # rated); equal R is broken by margin, then by suitability.
        rating, score = candidate.rating_index, score_of(candidate)
        return (*head(candidate), rating is None, -(rating if rating is not None else 0.0),
                *_margin_order(candidate), -score.mid, -score.lo, candidate.crop_variant)

    def tier_key(candidate):
        # Tied: same rotation/threshold and same displayed rating (or, without a
        # margin, same displayed suitability).
        rating = candidate.rating_index
        return (*head(candidate), round(rating, 1) if rating is not None
                else ("S", display_points(score_of(candidate).mid)))

    candidates.sort(key=order)
    candidates = candidates[:MAX_RANKED]
    _annotate(candidates, req, rules, score_of, margin_of)
    for candidate in candidates:
        if candidate.economics and candidate.economics.central_margin is not None:
            candidate.economics.applied_to_rank = candidate.rating_index is not None
    endpoint_ranks = []
    for endpoint in ("lo", "mid", "hi"):
        ordered = sorted(candidates, key=lambda c: (*head(c)[:2],
            -getattr(c.ranking_score, endpoint), -c.ranking_score.mid, *_margin_order(c),
            -c.ranking_score.lo, c.crop_variant))
        endpoint_ranks.append({c.crop_variant: rank for rank, c in enumerate(ordered, 1)})
    previous, tier = None, 0
    for rank, candidate in enumerate(candidates, 1):
        key = tier_key(candidate)
        if key != previous:
            previous, tier = key, tier + 1
        candidate.rank, candidate.tier = rank, tier
        positions = [ranks[candidate.crop_variant] for ranks in endpoint_ranks]
        candidate.stability = StabilityResult(p_top5=sum(p <= 5 for p in positions) / 3,
            rank_range=(min(positions), max(positions)), rank_median=median(positions),
            label="unavailable", main_driver="fixed_policy_weighted_endpoints_only", scenarios_evaluated=3)
    # Top-N plus selected crops outside it, keeping their true ranks.
    result.results = [c for i, c in enumerate(candidates) if i < req.options.max_results or c.is_selected]
    result.trace = trace
    result.mode = "LIMITED" if result.results else "ABSTAIN"
    margins = [m for m in (margin_of(c) for c in candidates) if m is not None]
    result.rank_total = len(candidates)
    result.economics_unknown = bool(candidates) and not margins
    result.no_profitable_crop = bool(margins) and not any(m > 0 for m in margins)
    result.primary_ok = bool(result.results) and result.results[0].is_profitable is True
    result.selected_not_ranked = _selected_not_ranked(req, rules, result, candidates)
    result.rating_weights = {"suitability": round(1 - policy.profit_weight, 4),
                             "profit": policy.profit_weight}
    metric_names = snap.field_signals.metrics
    result.data_quality.by_source.update(
        field_indices="medium" if any(k.startswith(("NDVI.", "NDMI.")) for k in metric_names) else "missing",
        imagery="medium" if snap.field_signals.images else "missing",
        local_weather="medium" if any(k.startswith(("weather.", "forecast.")) for k in metric_names) else "missing")
    needed = {(item.field, item.why) for item in result.requests_for_input}
    if not snap.history.records:
        needed.add(("crop_history", "Додайте історію культур за попередні роки для перевірки сівозміни."))
    if not policy.rules:
        needed.add(("personalization.policy.rules",
            "Додайте правила господарства для впливу NDVI/NDMI та локальної погоди; універсальних порогів немає."))
    for candidate in result.results:
        plan = plans[candidate.crop_variant]
        for assessment in candidate.personalization.assessments:
            if assessment.outcome == "unknown":
                field = "crop_history" if assessment.rule_id.startswith("rotation.") else (
                    "personalization.sowing_dates" if not plan.year_matches else assessment.facts["metric"])
                needed.add((field, assessment.explanation_uk))
    result.requests_for_input = [InputRequest(field=field, why=why) for field, why in sorted(needed)]
    result.provenance.price_ids = sorted({crop.economics.price.price_id for crop in result.results
        if crop.economics and crop.economics.price and crop.economics.price.price_id})
    return _version_result(result, req, snap, rules, policy)


def _version_result(result, req, snap, rules, policy):
    result.provenance.algorithm_version = ALGORITHM_VERSION
    if policy:
        result.provenance.rules_version += "+" + policy.version + "+" + digest(policy.model_dump(mode="json"))[:12]
    result.recommendation_id = "rec_" + digest({"algorithm": ALGORITHM_VERSION,
        "request": req.model_dump(mode="json"), "snapshot": snap.model_dump(mode="json"),
        "rules": rules.model_dump(mode="json")})[:32]
    return RecommendationResult.model_validate(result.model_dump())
