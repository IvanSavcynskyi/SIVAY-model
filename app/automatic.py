"""Bounded public-source refresh before PREPARE; historical replay stays offline."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging

from app.adapters.public_indices import NoUsableSentinelScenes, PublicIndices
from app.adapters.public_weather import PublicWeather
from app.adapters.soilgrids import PublicSoil
from app.adapters.field_productivity import PublicProductivity
from app.domain import SourceError, as_of_cutoff

COLLECTION_VERSION = "public-field-data-1.1.0"
INDICES_COLLECTION_VERSION = "public-sentinel-1.2.0"
STATIC_COLLECTION_VERSION = "public-static-1.0.0"
# Soil and multi-year productivity change slowly; refresh monthly.
STATIC_TTL_SECONDS = 30 * 24 * 3600
logger = logging.getLogger(__name__)
NO_IMAGERY_CODES = {"SENTINEL_NO_VALID_PIXELS", "SENTINEL_NO_SCENES", "SENTINEL_LOW_COVERAGE"}


def source_failed(document):
    data = document["data"] if document else {}
    return bool(data.get("forecast_error") or (data.get("error") and data["error"] not in NO_IMAGERY_CODES))


def refresh_interval(settings, imported):
    interval = min(settings.automatic_weather_ttl_seconds, settings.automatic_indices_ttl_seconds)
    if any(source_failed(imported.get("auto:" + kind)) for kind in ("weather", "indices")):
        interval = min(interval, settings.automatic_error_ttl_seconds)
    return interval


def refresh_automatic(request, geometry, imported, settings, storage, errors, *, policy=None):
    if not settings.automatic_sources_enabled or settings.demo or settings.ranking_profile != "personalized":
        return
    now = datetime.now(timezone.utc)
    # A newly retrieved source cannot establish knowledge on a past date.
    if request.as_of_date != now.date():
        return
    saved = imported.get("personalization", {}).get("data", {}) if imported.get("personalization") else {}
    direct = request.personalization
    own_weather = bool((direct and direct.weather) or saved.get("weather") or imported.get("weather") or settings.weather_path)
    indices = set()
    for name in ("NDVI", "NDMI"):
        if imported.get("satellite:"+name):
            indices.add(name)
    indices.update(row["index"] for row in saved.get("indices", []))
    if direct:
        indices.update(s.index for s in direct.indices)
    for doc in imported.get("images", []):
        bands = doc["data"]["bands"]
        if "NDVI" in bands or {"nir", "red"} <= bands.keys():
            indices.add("NDVI")
        if "NDMI" in bands or {"nir", "swir"} <= bands.keys():
            indices.add("NDMI")
    own_indices = indices == {"NDVI", "NDMI"} or bool(settings.satellite_path)
    if not own_indices and policy is None:
        from app.personalize import resolve_policy
        policy = resolve_policy(request, imported, settings)
    work = {}
    for kind, own, ttl, provider in (
        ("weather", own_weather, settings.automatic_weather_ttl_seconds, PublicWeather),
        ("indices", own_indices, settings.automatic_indices_ttl_seconds, PublicIndices),
        ("soil", False, STATIC_TTL_SECONDS, PublicSoil),
        ("productivity", False, STATIC_TTL_SECONDS, PublicProductivity),
    ):
        if own:
            continue
        key = "auto:"+kind
        cached = imported.get(key)
        options = {"min_valid_fraction": policy.min_valid_fraction} if kind == "indices" else {}
        version = {"indices": INDICES_COLLECTION_VERSION, "soil": STATIC_COLLECTION_VERSION,
                   "productivity": STATIC_COLLECTION_VERSION}.get(kind, COLLECTION_VERSION)
        metadata = {"collection_version": version, "geom_hash": geometry.geom_hash, **options}
        same_geometry = bool(cached and cached["data"].get("geom_hash") == geometry.geom_hash)
        matches = same_geometry and all(cached["data"].get(key) == value for key, value in metadata.items())
        if source_failed(cached):
            ttl = min(ttl, settings.automatic_error_ttl_seconds)
        fresh = matches and (now-datetime.fromisoformat(cached["available_at"].replace("Z", "+00:00"))).total_seconds() < ttl
        if fresh:
            continue
        work[kind] = (provider, cached if same_geometry else None, options, metadata)
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = {kind: executor.submit(provider().collect, geometry, **options,
                                         **({"previous": previous["data"]} if kind == "weather" and previous else {}))
                   for kind, (provider, previous, options, _) in work.items()}
        for kind, future in pending.items():
            _, previous, _, metadata = work[kind]
            try:
                data = future.result()
            except NoUsableSentinelScenes as exc:
                data = {**(previous["data"] if previous else {}), "error": str(exc)}
                logger.info("Sentinel-2 has no usable field observations (%s)", exc)
            except Exception:
                logger.warning("Automatic %s source unavailable", kind, exc_info=True)
                # Optional network sources never remove usable GAEZ or crop
                # history; failures are cached briefly and surfaced explicitly.
                data = dict(previous["data"]) if previous else {}
                data["error"] = "AUTOMATIC_"+kind.upper()+"_UNAVAILABLE"
            data.update(metadata)
            timestamp = datetime.now(timezone.utc)
            doc = {"field_id": request.field.field_id, "available_at": timestamp.isoformat(), "data": data}
            if storage:
                storage.put_source("auto:"+kind, request.field.field_id, doc)
            if timestamp <= as_of_cutoff(request.as_of_date):
                imported["auto:"+kind] = doc
            else:
                errors.append(SourceError(source=kind, code="SOURCE_RETRIEVED_AFTER_CUTOFF",
                                          message="Public source was retrieved after the requested day."))
