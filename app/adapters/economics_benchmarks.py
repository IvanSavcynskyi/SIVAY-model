"""Resolve public economic benchmarks for a field without network calls."""
from datetime import date
from functools import lru_cache
from statistics import median

from pydantic import Field
from pyproj import Geod
from shapely import make_valid
from shapely.geometry import shape

from app.domain import (
    AgrotenderQuote, BenchmarkCost, EconomicsBenchmarks, Model, RoadFreightEstimate, ScenarioValues,
)

GEOD = Geod(ellps="WGS84")
ROAD_DISTANCE_FACTOR = 1.25


class RoadTariffs(Model):
    available_on: date
    source: str
    anchors_km_low_high: list[tuple[int, int, int]] = Field(min_length=2)


class YieldEstimate(ScenarioValues):
    """A yield that is not a statistical series; ``source`` says where it comes from."""

    available_on: date


class BenchmarkDataset(Model):
    yield_available_on: dict[str, date]
    yields_centners_ha: dict[str, dict[str, dict[int, float]]]
    costs: dict[str, BenchmarkCost]
    road_freight: RoadTariffs
    yield_estimates: dict[str, YieldEstimate] = Field(default_factory=dict)


@lru_cache(maxsize=2)
def _oblasts(geojson: str):
    import json

    return {
        feature["properties"]["shapeISO"]: (
            feature["properties"]["shapeName"], make_valid(shape(feature["geometry"])),
        )
        for feature in json.loads(geojson)["features"]
    }


def _road_quote(quote: AgrotenderQuote, origin, destination, tariffs: RoadTariffs) -> RoadFreightEstimate:
    name, boundary = destination
    point = boundary.representative_point()
    _, _, meters = GEOD.inv(origin.x, origin.y, point.x, point.y)
    distance = round(meters * ROAD_DISTANCE_FACTOR / 1000)
    anchors = tariffs.anchors_km_low_high
    low, high = anchors[0][1:]
    if distance > anchors[-1][0]:
        end, last_low, last_high = anchors[-1]
        low, high = last_low * distance / end, last_high * distance / end
    else:
        for (start, low_start, high_start), (end, low_end, high_end) in zip(anchors, anchors[1:]):
            if start < distance <= end:
                position = (distance - start) / (end - start)
                low = low_start + position * (low_end - low_start)
                high = high_start + position * (high_end - high_start)
                break
    return RoadFreightEstimate(distance_km=distance, low_uah_t=round(low), high_uah_t=round(high),
                               destination=f"{quote.region} ({name})", source=tariffs.source)


def prepare_economic_benchmarks(
    data: str, geojson: str, as_of: date, geometry, region: str, quotes: list[AgrotenderQuote],
) -> tuple[EconomicsBenchmarks, list[AgrotenderQuote]]:
    dataset = BenchmarkDataset.model_validate_json(data)
    oblasts = _oblasts(geojson)
    origin = geometry.representative_point()
    if region == "UA":
        matches = [code for code, (_, geom) in oblasts.items() if geom.covers(origin)]
        if len(matches) == 1:
            region = matches[0]
    yields: dict[str, ScenarioValues] = {}
    for scope in dict.fromkeys((region, "UA")):
        for crop, series in dataset.yields_centners_ha.get(scope, {}).items():
            observations = {}
            for year, value in sorted(series.items()):
                availability = "peas" if crop == "pea_dry" else "national" if scope == "UA" else str(year)
                if dataset.yield_available_on[availability] <= as_of and year <= as_of.year and value > 0:
                    observations[year] = value / 10
            if crop not in yields and len(observations) >= 2:
                values = list(observations.values())
                source = "Держстат" if crop != "pea_dry" else "Ковшова, табл. 1.1"
                yields[crop] = ScenarioValues(low=min(values), base=median(values), high=max(values),
                                              source=f"{source}, {scope}, {min(observations)}–{max(observations)}")
    for crop, estimate in dataset.yield_estimates.items():
        if crop not in yields and estimate.available_on <= as_of:
            yields[crop] = ScenarioValues(low=estimate.low, base=estimate.base, high=estimate.high,
                                          source=estimate.source)
    costs = {crop: cost for crop, cost in dataset.costs.items() if cost.available_on <= as_of}
    if dataset.road_freight.available_on <= as_of:
        freight_by_region: dict[str, RoadFreightEstimate] = {}
        enriched = []
        for quote in quotes:
            if (quote.transport or "").casefold() == "авто" and quote.region in oblasts:
                if quote.region not in freight_by_region:
                    freight_by_region[quote.region] = _road_quote(quote, origin, oblasts[quote.region],
                                                                 dataset.road_freight)
                quote = quote.model_copy(update={"road_freight": freight_by_region[quote.region]})
            enriched.append(quote)
        quotes = enriched
    return EconomicsBenchmarks(region=region, yields=yields, costs=costs), quotes
