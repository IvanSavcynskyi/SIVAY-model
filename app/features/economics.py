"""Pure, conservative scenario economics; ranking owns applied_to_rank.

MVP supports fixed user contracts and local spot quotes. Forward selection needs
an explicit target harvest month, which the current request contract does not
provide. Bushel conversion and crop aliases require reviewed source data; none
are inferred here. FX records need available_at in addition to the rate date.
"""
from __future__ import annotations

import re
from collections import defaultdict
from statistics import median

from app.adapters.prices import filter_exchange_rates, filter_prices
from app.domain import (
    AgrotenderQuote, ContractPrice, CropCost, CropVariant, EconomicsInput, EconomicsResult, FieldFeatureSnapshot,
    MarketPrice, NormalizedPrice, RecommendationRequest, RuleSet, ScenarioValues,
    as_of_cutoff,
)


def _yield(crop: CropVariant, request: RecommendationRequest,
           snapshot: FieldFeatureSnapshot) -> ScenarioValues | None:
    explicit = request.economics.expected_yield_t_ha.get(crop.id)
    if explicit is not None:
        return explicit.model_copy(update={"source": "user"}, deep=True)
    cutoff = as_of_cutoff(request.as_of_date)
    by_year = {}
    for row in snapshot.history.records:
        exact_crop = row.crop == crop.id or (
            crop.parent_crop is not None and row.crop == crop.parent_crop
            and row.variant in {crop.id, crop.season_type}
        )
        if not (exact_crop and row.reliability == "high" and row.role == "main"
                and row.status == "harvested" and row.yield_t_ha is not None
                and row.season_year <= request.as_of_date.year
                and (row.harvest_date is None or row.harvest_date <= request.as_of_date)
                and (row.available_at is None or row.available_at <= cutoff)):
            continue
        by_year.setdefault(row.season_year, []).append(row)
    # Multiple imported copies cannot turn one observed year into two years.
    usable = [rows[0] for rows in by_year.values()
              if len({row.yield_t_ha for row in rows}) == 1]
    if len(usable) < 2:
        return None
    values = [row.yield_t_ha for row in usable]
    return ScenarioValues(low=min(values), base=median(values), high=max(values),
                          source="field_history:" + ",".join(sorted(
                              row.record_id or str(row.season_year) for row in usable)))


def _normalize(
    row: MarketPrice | ContractPrice, request: RecommendationRequest,
    snapshot: FieldFeatureSnapshot, cost: CropCost | None,
) -> tuple[NormalizedPrice | None, bool, list[str]]:
    contract = isinstance(row, ContractPrice)
    econ = request.economics
    value = row.price if contract else row.price_value
    transforms = []
    issues = []
    day = request.as_of_date if contract else row.price_date
    source = "user_contract" if contract else row.source
    currency = (row.currency or econ.currency) if contract else row.currency
    if row.unit == "bu":
        return None, False, ["ECON_BUSHEL_FACTOR_MISSING"]
    if row.unit == "kg":
        value *= 1000
        transforms.append("unit: kg→t; price × 1000")
    else:
        transforms.append("unit: t (unchanged)")
    if currency != econ.currency:
        rates = [rate for rate in filter_exchange_rates(snapshot.exchange_rates, request.as_of_date)
                 if rate.currency == currency and rate.date == day]
        if not rates:
            return None, False, ["ECON_FX_MISSING"]
        latest = max(rate.available_at for rate in rates)
        rates = [rate for rate in rates if rate.available_at == latest]
        if len({rate.rate_to_UAH for rate in rates}) != 1:
            return None, False, ["ECON_FX_AMBIGUOUS"]
        rate = sorted(rates, key=lambda rate: rate.source)[0]
        value *= rate.rate_to_UAH
        transforms.append(f"currency: {currency}→UAH × {rate.rate_to_UAH}; "
                          f"date={rate.date}; source={rate.source}; available_at={rate.available_at.isoformat()}")
    else:
        transforms.append("currency: UAH (unchanged)")
    target_vat = econ.price_basis.vat
    if row.vat_included != (target_vat == "included"):
        if row.vat_rate is None:
            return None, False, ["ECON_VAT_RATE_MISSING"]
        if row.vat_included:
            value /= 1 + row.vat_rate
            transforms.append(f"VAT: included→excluded ÷ {1 + row.vat_rate}")
        else:
            value *= 1 + row.vat_rate
            transforms.append(f"VAT: excluded→included × {1 + row.vat_rate}")
    else:
        transforms.append(f"VAT: {target_vat} (unchanged)")
    basis = row.basis if contract else row.incoterm
    consumed_logistics = False
    if basis != econ.price_basis.incoterm:
        if (econ.price_basis.incoterm != "EXW" or basis not in {"CPT", "FOB", "DAP", "FCA"}
                or cost is None or cost.logistics_per_t <= 0):
            return None, False, ["ECON_BASIS_MISMATCH"]
        if "logistics" in cost.includes:
            return None, False, ["ECON_LOGISTICS_ALREADY_INCLUDED"]
        value -= cost.logistics_per_t
        consumed_logistics = True
        transforms.append(f"basis: {basis}→EXW; price − {cost.logistics_per_t} UAH/t "
                          "user logistics; logistics excluded from additional costs")
    else:
        transforms.append(f"basis: {basis} (unchanged)")
    if value <= 0:
        return None, False, ["ECON_NORMALIZED_PRICE_NONPOSITIVE"]
    notes = []
    if not contract:
        transforms.append(f"market: price_id={row.price_id}; published_at={row.published_at.isoformat()}; "
                          f"available_at={(row.available_at or row.published_at).isoformat()}")
        notes.append("Поточна ціна, не гарантована на час збирання.")
        if row.quality_basis:
            notes.append(f"Якість джерела: {row.quality_basis}; сумісність потребує підтвердження.")
            issues.append("ECON_QUALITY_BASIS_UNVERIFIED")
    return NormalizedPrice(
        base=value, basis=econ.price_basis.incoterm, vat=target_vat, price_date=day,
        age_days=(request.as_of_date - day).days, source=source,
        price_id=None if contract else row.price_id, transformations=transforms, notes=notes,
    ), consumed_logistics, issues


def compute_economics(
    crop: CropVariant, request: RecommendationRequest,
    snapshot: FieldFeatureSnapshot, rules: RuleSet,
) -> EconomicsResult:
    result = _compute_economics(crop, request, snapshot, rules)
    if (result.complete or (result.price and result.price.source == "user_contract")
            or snapshot.demo or snapshot.as_of_date != request.as_of_date
            or not snapshot.region or not (snapshot.region == "UA" or snapshot.region.startswith("UA-"))):
        return result

    cutoff = as_of_cutoff(request.as_of_date)
    by_commodity: dict[str, list[AgrotenderQuote]] = defaultdict(list)
    for quote in snapshot.agrotender_prices:
        if (crop.id in quote.crop_ids and quote.available_at <= cutoff
                and quote.price_date <= request.as_of_date
                and (result.price is None or quote.price_date > result.price.price_date)):
            by_commodity[quote.commodity].append(quote)
    region = snapshot.economics_benchmarks.region if snapshot.economics_benchmarks else snapshot.region
    for commodity in sorted(by_commodity):
        candidates = by_commodity[commodity]
        local = [quote for quote in candidates if quote.region == region]
        scope = local or candidates
        latest = max(quote.price_date for quote in scope)
        result.historical_prices.extend(sorted(
            (quote for quote in scope if quote.price_date == latest),
            key=lambda quote: (quote.region, quote.quote_id),
        ))
    if snapshot.agrotender_scenarios and result.price is None:
        _apply_archive(crop, request, snapshot, result, region)
    return result


def _statistic_scope(source: str | None) -> str | None:
    match = re.search(r"\bUA(?:-\d{2})?\b", source or "")
    return match.group(0) if match else None


def _adjust_to_field(crop, request, snapshot, rules, result):
    """Scale a regional yield statistic by the field's GAEZ attainable-yield contrast.

    The exponent is the cross-oblast elasticity stored with the GAEZ reference;
    the field's personalization penalties are ranking indices, not yield losses,
    and are deliberately not applied here.
    """
    from app.ranking.potential import field_yield_factor
    wsim = ("H" if request.management.input_level == "high" else "L") + (
        "I" if request.management.irrigation == "irrigated" else "R") + "LM"
    scope = _statistic_scope(result.yield_t_ha.source)
    details = field_yield_factor(crop, snapshot, rules.gaez_reference, wsim, scope) if scope else None
    if details is None:
        return
    factor = details["factor"]
    base = result.yield_t_ha
    result.yield_t_ha = ScenarioValues(low=base.low * factor, base=base.base * factor, high=base.high * factor,
                                       source=f"{base.source}; × {factor:.2f} GAEZ поле/{scope}")
    result.yield_field_factor = details
    result.benchmark_notes.append(
        f"Урожайність статистики {scope} скориговано на поле ×{factor:.2f}: досяжна врожайність GAEZ "
        f"поля {details['field_kg_ha'] / 1000:.1f} т/га проти {details['scope_mean_kg_ha'] / 1000:.1f} т/га "
        f"в середньому для {scope}, з еластичністю {details['beta']:.2f}.")


def _crop_cost(crop_id, request, snapshot):
    explicit = request.economics.costs_per_ha.get(crop_id) if request.economics else None
    if explicit is None and (snapshot.economics_benchmarks or snapshot.agrotender_scenarios):
        explicit = snapshot.costs_per_ha.get(crop_id)
    benchmark = snapshot.economics_benchmarks.costs.get(crop_id) if snapshot.economics_benchmarks else None
    return (explicit, None) if explicit is not None else (
        CropCost(value=benchmark.value_uah_ha) if benchmark else None, benchmark)


def _apply_archive(crop, request, snapshot, result, region):
    rates = filter_exchange_rates(snapshot.exchange_rates, request.as_of_date)
    comparable = []
    for quote in result.historical_prices:
        amount = quote.amount * (1000 if quote.unit == "kg" else 1)
        if quote.currency not in {None, "UAH"}:
            matching = [rate for rate in rates if rate.currency == quote.currency and rate.date == quote.price_date]
            if not matching:
                continue
            latest = max(rate.available_at for rate in matching)
            values = {rate.rate_to_UAH for rate in matching if rate.available_at == latest}
            if len(values) != 1:
                continue
            amount *= values.pop()
        comparable.append((amount, quote))
    if not comparable:
        return
    candidates = [item for item in comparable if item[1].region == region] or comparable
    date = max(quote.price_date for _, quote in candidates)
    candidates = sorted((item for item in candidates if item[1].price_date == date),
                        key=lambda item: (item[0], item[1].quote_id))
    amount, quote = candidates[(len(candidates) - 1) // 2]
    result.price = NormalizedPrice(
        base=amount, low=amount, high=amount, basis=quote.basis or "unknown", vat="unknown",
        price_date=date, age_days=(request.as_of_date - date).days, price_id=quote.quote_id,
        source="agrotender_table" if snapshot.agrotender_table else "agrotender_archive",
    )
    if "ECON_PRICE_MISSING" in result.issues:
        result.issues.remove("ECON_PRICE_MISSING")
    result.issues.append("ECON_AGROTENDER_TABLE" if snapshot.agrotender_table else "ECON_AGROTENDER_ARCHIVE")
    assumptions = []
    if quote.currency is None:
        assumptions.append("валюту умовно прийнято за грн")
    if quote.unit is None:
        assumptions.append("одиницю умовно прийнято за тонну")
    if not quote.basis:
        assumptions.append("базис поставки невідомий")
    assumptions.append("ПДВ не уточнено")
    result.benchmark_notes.append(
        f"Довідкова ціна AgroTender за {date} ({quote.commodity}, {quote.region}). "
        f"Виручка й маржа, коли доступні, є довідковими. Припущення: {', '.join(assumptions)}."
    )
    cost, benchmark = _crop_cost(crop.id, request, snapshot)
    if cost and quote.road_freight and (quote.basis or "").upper() != "EXW":
        if not cost.logistics_per_t and "logistics" not in cost.includes:
            freight = quote.road_freight
            logistics = (freight.low_uah_t + freight.high_uah_t) / 2
            cost = cost.model_copy(update={"logistics_per_t": logistics})
            result.benchmark_notes.append(f"У витратах враховано орієнтовну автодоставку "
                                          f"до {quote.region} за {logistics:g} грн/т.")
    _apply_price_totals(result, cost, benchmark, consumed_logistics=False)


def _compute_economics(
    crop: CropVariant, request: RecommendationRequest,
    snapshot: FieldFeatureSnapshot, rules: RuleSet,
) -> EconomicsResult:
    """Use only cutoff-safe observations and explicit/reviewed numeric assumptions."""
    result = EconomicsResult()
    benchmarks = snapshot.economics_benchmarks
    if request.economics is None and benchmarks is None and not snapshot.agrotender_scenarios:
        result.issues.append("ECON_INPUT_MISSING")
        return result
    if snapshot.as_of_date != request.as_of_date:
        result.issues.append("ECON_SNAPSHOT_AS_OF_MISMATCH")
        return result
    if request.economics is None:
        request = request.model_copy(update={"economics": EconomicsInput()})
    econ = request.economics
    cost, benchmark_cost = _crop_cost(crop.id, request, snapshot)
    result.yield_t_ha = _yield(crop, request, snapshot)
    if benchmarks:
        if result.yield_t_ha is None and crop.id in benchmarks.yields:
            result.yield_t_ha = benchmarks.yields[crop.id]
            result.benchmark_notes.append(f"Урожайність — орієнтир за статистикою ({result.yield_t_ha.source}).")
            _adjust_to_field(crop, request, snapshot, rules, result)
        if benchmark_cost:
            result.costs_uah_ha = cost.value
            result.benchmark_notes.append(f"Виробничі витрати — орієнтир ({benchmark_cost.source}).")
    if result.yield_t_ha is None:
        result.issues.append("ECON_YIELD_MISSING")
    else:
        result.transformations.append(f"yield_t_ha: source={result.yield_t_ha.source}; "
                                      f"{result.yield_t_ha.low}/{result.yield_t_ha.base}/{result.yield_t_ha.high}")
    if cost is None:
        result.issues.append("ECON_COST_MISSING")
    if snapshot.agrotender_table:
        result.issues.append("ECON_PRICE_MISSING")
        return result
    params = rules.parameters
    reviewed = params.status == "approved" or (rules.demo and params.status == "demo")
    contracts = [row for row in econ.contract_prices if row.crop == crop.id and (
        row.available_at is None or row.available_at <= as_of_cutoff(request.as_of_date))]
    contract = bool(contracts)
    consumed_logistics = False
    if contracts:
        if len({row.model_dump_json() for row in contracts}) > 1:
            result.issues.append("ECON_CONTRACT_AMBIGUOUS")
            return result
        result.price, consumed_logistics, issues = _normalize(contracts[0], request, snapshot, cost)
        result.issues.extend(issues)
    else:
        region = benchmarks.region if benchmarks else snapshot.region
        rows = [row for row in filter_prices(snapshot.prices, request.as_of_date)
                if row.crop in {crop.id, crop.parent_crop}
                and crop.commodity_spec is not None and row.commodity_spec == crop.commodity_spec
                and region is not None
                and (row.region == region or (row.region == "UA" and
                     (region == "UA" or region.startswith("UA-"))))
                and row.delivery_period in {None, "spot"}]
        if not rows:
            result.issues.append("ECON_PRICE_MISSING")
        elif (not reviewed or params.price_max_age_days is None
              or params.price_stale_days is None
              or params.price_stale_days > params.price_max_age_days):
            result.issues.append("ECON_FRESHNESS_POLICY_UNAPPROVED")
            # A quote can be displayed with its date without judging freshness.
            # It never receives scenarios or economic ranking eligibility.
            rows.sort(key=lambda row: (-row.price_date.toordinal(), -row.published_at.timestamp(), row.price_id))
            for row in rows:
                price, _, issues = _normalize(row, request, snapshot, cost)
                if price is not None:
                    result.price = price
                    result.issues.extend(issues)
                    result.transformations.extend(price.transformations)
                    price.notes.append("Довідкова ціна: політика свіжості не затверджена; у рейтингу не використовується.")
                    break
            return result
        else:
            rows.sort(key=lambda row: (-row.price_date.toordinal(), -row.published_at.timestamp(), row.price_id))
            rejected = []
            for row in rows:
                if (request.as_of_date - row.price_date).days > params.price_max_age_days:
                    rejected.append("ECON_PRICE_TOO_OLD")
                    continue
                price, consumed, issues = _normalize(row, request, snapshot, cost)
                if price is not None:
                    result.price = price
                    consumed_logistics = consumed
                    result.issues.extend(issues)
                    break
                rejected.extend(issues)
            if result.price is None:
                result.issues.extend(sorted(set(rejected)))
    if result.price is None:
        return result
    price = result.price
    if contract:
        price.low = price.high = price.base
        price.transformations.append("scenario: fixed user contract; low=base=high")
    elif not reviewed or params.price_scenario_fraction is None:
        result.issues.append("ECON_PRICE_SCENARIOS_UNAPPROVED")
    else:
        width = params.price_scenario_fraction
        if price.age_days > params.price_stale_days:
            width *= 2
            result.issues.append("ECON_PRICE_STALE")
            price.notes.append("Застаріла ціна: умовний діапазон розширено вдвічі.")
        if width >= 1:
            result.issues.append("ECON_PRICE_SCENARIOS_INVALID")
        else:
            price.low, price.high = price.base * (1 - width), price.base * (1 + width)
            price.notes.append("Умовний конфігурований діапазон ціни; не прогноз.")
            price.transformations.append(f"scenario: base × (1 ± {width}); "
                                         f"rules={rules.version}; source={params.source.ref}; "
                                         f"status={params.status}")
    result.transformations.extend(price.transformations)
    _apply_price_totals(result, cost, benchmark_cost, consumed_logistics)
    return result


def _apply_price_totals(result, cost, benchmark_cost, consumed_logistics):
    price = result.price
    if price.low is None or price.high is None or result.yield_t_ha is None:
        return
    yields = result.yield_t_ha
    revenue = {name: getattr(price, name)
               * getattr(yields, name) for name in ("low", "base", "high")}
    result.revenue_uah_ha = ScenarioValues(**revenue)
    result.transformations.append("revenue scenarios: price_s UAH/t × yield_s t/ha")
    if cost is None:
        return
    drying = 0 if "drying" in cost.includes else cost.drying_per_t
    logistics = 0 if consumed_logistics or "logistics" in cost.includes else cost.logistics_per_t
    variable = drying + logistics
    costs = {name: cost.value + variable * getattr(yields, name) for name in revenue}
    margins = {name: revenue[name] - costs[name] for name in revenue}
    if price.source in {"agrotender_archive", "agrotender_table"}:
        margins["low"], margins["high"] = min(margins.values()), max(margins.values())
    elif not margins["low"] <= margins["base"] <= margins["high"]:
        result.issues.append("ECON_SCENARIO_ORDER_INVALID")
        return
    result.costs_uah_ha = costs["base"]
    result.margin_uah_ha = ScenarioValues(**margins)
    result.transformations.append(
        f"cost_s: {'benchmark' if benchmark_cost else 'user'} "
        f"{cost.value} UAH/ha + yield_s × ({drying} drying + {logistics} logistics) UAH/t; "
        f"includes={cost.includes}; costs(low/base/high)={costs['low']}/{costs['base']}/{costs['high']}")
    result.transformations.append("margin scenarios: revenue_s − cost_s; not profit")
    result.complete = not result.benchmark_notes
