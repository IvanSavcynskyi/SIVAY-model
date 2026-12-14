"""Small public responses; the complete calculation stays in storage."""
from datetime import date
from typing import Literal

from pydantic import Field

from app.domain import Model, RankedCrop, RecommendationResult


class CropEconomicsResponse(Model):
    price_uah_t: float | None
    price_date: date | None
    yield_t_field: float | None
    revenue_uah_field: float | None
    costs_uah_field: float | None
    margin_uah_field: float | None
    loss_probability: float | None = Field(default=None, exclude_if=lambda value: value is None, description=(
        "Частка сценаріїв ціни й урожаю з від'ємною маржею; сценарна оцінка, не калібрований прогноз."))
    margin_p10_uah_field: float | None = Field(default=None, exclude_if=lambda value: value is None)
    margin_p90_uah_field: float | None = Field(default=None, exclude_if=lambda value: value is None)


class CropResponse(Model):
    rank: int = Field(ge=1, le=5)
    crop_id: str
    name_uk: str
    score: float = Field(description="Центральна оцінка mid у шкалі 0–1, не ймовірність урожаю.")
    score_explanation: str
    economics: CropEconomicsResponse


class RecommendationResponse(Model):
    recommendation_id: str
    snapshot_id: str
    status: Literal["ok", "limited", "needs_input", "abstain", "error"]
    verdict: str
    as_of_date: date
    demo: bool
    results: list[CropResponse] = Field(max_length=5)
    warnings: list[str]


def _economics(value, field_area_ha):
    if value is None:
        return CropEconomicsResponse(price_uah_t=None, price_date=None, yield_t_field=None,
                                     revenue_uah_field=None, costs_uah_field=None, margin_uah_field=None)

    def total(per_ha):
        return per_ha * field_area_ha if per_ha is not None and field_area_ha is not None else None

    return CropEconomicsResponse(
        price_uah_t=value.price.base if value.price else None,
        price_date=value.price.price_date if value.price else None,
        yield_t_field=total(value.yield_t_ha.base if value.yield_t_ha else None),
        revenue_uah_field=total(value.revenue_uah_ha.base if value.revenue_uah_ha else None),
        costs_uah_field=total(value.costs_uah_ha),
        margin_uah_field=total(value.margin_uah_ha.base if value.margin_uah_ha else None),
        loss_probability=value.loss_probability,
        margin_p10_uah_field=total(value.margin_p10_uah_ha),
        margin_p90_uah_field=total(value.margin_p90_uah_ha),
    )


def _score_explanation(crop: RankedCrop) -> str:
    gaez = crop.gaez
    if gaez.base_method == "attainable_yield_percentile" and gaez.yield_percentile and gaez.attainable_yield_t_ha:
        base = (f"Потенціал поля для культури — {gaez.yield_percentile.mid * 100:.0f} зі 100: досяжна "
                f"врожайність GAEZ {gaez.attainable_yield_t_ha.mid:.1f} т/га сухої маси, вища, ніж на "
                f"{gaez.yield_percentile.mid * 100:.0f}% ріллі України. Придатність GAEZ — "
                f"{gaez.suitability_index.mid:.0f} зі 100.")
    else:
        base = f"Придатність GAEZ — {gaez.suitability_index.mid:.1f} зі 100."
    personal = crop.personalization
    if not personal:
        reasons = [base]
        if crop.rotation.rules_fired:
            reasons.append("Враховано сівозміну.")
        if crop.weather.signal not in {"unknown", "disabled", "not_applicable"}:
            reasons.append("Враховано погодні умови посіву.")
        return " ".join(reasons)

    reasons = [base]
    sowing = personal.evidence.get("sowing")
    if sowing and sowing["year_matches"] and sowing["source"] != "provided":
        day = date.fromisoformat(sowing["date"]).strftime("%d.%m.%Y")
        reasons.append(f"Розрахункова дата посіву — {day}.")
    conditions = [item for item in personal.assessments if not item.rule_id.startswith("rotation.")]
    weighted = personal.weighted
    if conditions and all(item.outcome == "not_applicable" for item in conditions):
        reasons.append("Поточні погодні й супутникові поправки поза горизонтом оцінки."
                       if all(item.facts.get("outside_horizon") for item in conditions)
                       else "До цього бала поточні поправки не застосовані.")
    elif weighted and weighted.multiplier.mid < 1:
        score = f"Після поправок — {weighted.final_score.mid * 100:.1f} зі 100."
        reasons.append(score if weighted.complete else
                       score + " Бал враховує невизначеність умов посіву.")
        historical_risks = [item.explanation_uk for item in conditions
                            if item.outcome == "risk" and item.facts.get("historical")]
        if historical_risks:
            reasons.append("Враховано слабку історичну поправку. " + " ".join(historical_risks))
    elif any(item.outcome == "pass" and item.facts.get("weight", 0) > 0
             and not item.facts.get("historical") for item in conditions):
        reasons.append("За перевіреними умовами близького посіву бал збережено.")
    elif any(item.outcome == "pass" and item.facts.get("historical") for item in conditions):
        reasons.append("За перевіреними історичними умовами бал збережено.")
    risks = [item.explanation_uk for item in personal.assessments
             if item.outcome == "risk" and item.rule_id.startswith("rotation.")]
    return " ".join([*reasons, *risks[:1]])


def _warnings(result: RecommendationResult) -> list[str]:
    warnings = ["Демонстраційні дані."] if result.provenance.demo else []
    if result.status == "error":
        return [*warnings, "Не вдалося сформувати рекомендацію."]

    excluded_reasons = {item.reason for item in [*result.not_evaluated, *result.below_threshold]}
    if "SOWING_WINDOW_CLOSED" in excluded_reasons:
        seasons = {event.params.get("season") for event in result.trace if event.code == "SOWING_WINDOW_CLOSED"}
        if result.results:
            warnings.append("Посівне вікно для озимих завершилося." if seasons == {"winter"} else
                            "Для частини запитаних культур посівне вікно завершилося.")
        else:
            warnings.append("Посівне вікно для запитаних культур завершилося.")
    if not result.results:
        causes = {
            "TARGET_SOWING_YEAR_PASSED": "Рік посіву для заданого сезону вже минув; уточніть сезон.",
            "GAEZ_NO_COVERAGE": "Немає даних GAEZ для заданих умов.",
            "NOT_IN_GAEZ_CATALOG": "Для частини культур немає відповідних даних у каталозі GAEZ.",
            "GAEZ_ZERO_SUITABILITY": "Оцінені культури мають нульову придатність за GAEZ.",
        }
        warnings.extend(message for reason, message in causes.items() if reason in excluded_reasons)
        if any(event.code == "REGION_NOT_SUPPORTED" for event in result.trace):
            warnings.append("Розташування поля поза підтримуваним регіоном.")
        if result.excluded:
            warnings.extend(dict.fromkeys(item.text for item in result.excluded))
        if result.mode == "NEEDS_INPUT":
            warnings.extend(dict.fromkeys(item.why for item in result.requests_for_input))
        return warnings or ["За заданих умов немає кандидатів."]

    quality = result.data_quality.by_source
    if quality.get("history") in {"low", "missing"} or any(
        item.field.startswith("crop_history") for item in result.requests_for_input
    ):
        warnings.append("Історії культур недостатньо для повної перевірки сівозміни.")

    assessments = [item for crop in result.results if crop.personalization
                   for item in crop.personalization.assessments]
    if any(item.field == "personalization.sowing_dates" for item in result.requests_for_input):
        warnings.append("Перевірте, чи вказана дата посіву відповідає року врожаю та сезону.")
    else:
        missing = {item.facts.get("metric", "").split(".")[0] for item in assessments
                   if item.outcome == "unknown" and item.facts.get("weight", 0) > 0}
        sources = []
        if missing & {"weather", "forecast"}:
            sources.append("погоди")
        if missing & {"NDVI", "NDMI"}:
            sources.append("NDVI/NDMI")
        if sources:
            warnings.append(f"Для близького посіву бракує даних {' та '.join(sources)}.")

    if any({"GAEZ_FALLBACK_ALL_LAND", "GAEZ_PARTIAL_COVERAGE"} & set(crop.data_quality.issues)
           for crop in result.results):
        warnings.append("Для частини культур дані GAEZ мають обмежене покриття або взяті з резервного шару.")

    economics = [crop.economics for crop in result.results if crop.economics]
    if any(error.source == "agrotender" and error.code == "PRICE_TABLE_UNAVAILABLE"
           for error in result.provenance.source_errors):
        warnings.append("Таблиця котирувань AgroTender тимчасово недоступна.")
    elif any(value.price and value.price.source == "agrotender_table" for value in economics):
        warnings.append("Економічні оцінки використовують датовані котирування AgroTender. Перевірте умови закупівлі.")
    elif any(value.price and value.price.source == "agrotender_archive" for value in economics):
        warnings.append("Частина економічних оцінок спирається на архівні ціни AgroTender. Перевірте ціни й одиниці.")
    elif any("ECON_PRICE_STALE" in value.issues for value in economics):
        warnings.append("Частина цін застаріла. Уточніть ціни для економічної оцінки.")
    elif any(not value.complete and (value.price or value.yield_t_ha or value.costs_uah_ha is not None)
             for value in economics):
        warnings.append("Економіка попередня через неповні дані або довідкові оцінки.")
    return warnings


def _verdict(result: RecommendationResult, status: str) -> str:
    if status == "error":
        return "Розрахунок завершився помилкою."
    if not result.results:
        return ("Для рекомендації потрібне уточнення даних." if status == "needs_input"
                else "У заданому сезоні й за вибраних обмежень кандидатів немає.")
    best = result.results[0]
    if best.personalization:
        tied = [crop for crop in result.results if crop.tier == best.tier]
        if len(tied) > 1:
            names = ", ".join(crop.name_uk for crop in tied)
            verdict = f"Однакова агрономічна оцінка — {names}."
            priced = [(crop.economics.central_margin, crop.name_uk) for crop in tied
                      if crop.economics and crop.economics.central_margin is not None]
            if priced:
                margin, name = max(priced, key=lambda item: item[0])
                if margin > 0:
                    verdict += f" Найвища розрахована маржа серед цих культур — {name}."
                elif margin == 0:
                    verdict += " Найвища розрахована маржа дорівнює нулю."
                else:
                    verdict += " Для культур із розрахованою маржею вона від’ємна."
            return verdict
    if status == "limited":
        return f"Перший кандидат для розгляду — {best.name_uk}."
    return f"Найвища позиція в рейтингу — {best.name_uk}."


def recommendation_response(result: RecommendationResult,
                            field_area_ha: float | None = None) -> RecommendationResponse:
    """Project POST, GET and replay identically without changing the stored result."""
    status = result.status
    if status == "ok":
        status = {"LIMITED": "limited", "NEEDS_INPUT": "needs_input",
                  "ABSTAIN": "abstain"}.get(result.mode, "ok")
    return RecommendationResponse(
        recommendation_id=result.recommendation_id, snapshot_id=result.provenance.snapshot_id,
        status=status, verdict=_verdict(result, status), as_of_date=result.as_of_date,
        demo=result.provenance.demo,
        results=[CropResponse(
            rank=crop.rank, crop_id=crop.crop_variant, name_uk=crop.name_uk,
            score=(crop.ranking_score or crop.agro_score).mid,
            score_explanation=_score_explanation(crop),
            economics=_economics(crop.economics, field_area_ha),
        ) for crop in result.results],
        warnings=_warnings(result),
    )
