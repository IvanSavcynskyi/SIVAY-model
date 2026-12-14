"""Collect field-specific sources at PREPARE, before sealing the snapshot."""
import json
from datetime import datetime

from app.adapters.public_indices import MAX_SENTINEL_AGE_DAYS
from app.canonical import digest
from app.domain import (FieldImageInput, FieldPersonalizationInput, FieldSignals,
                        FieldWeatherInput, PersonalizationPolicy, SatelliteSeries,
                        SourceError, as_of_cutoff)
from app.features.imagery import image_indices
from app.features.personalization import build_index_signals, build_local_weather


def validate_personalization(value, rules):
    from app.ranking.personalized import parent
    identifiers = {c.id for c in rules.catalog} | {parent(c.id) for c in rules.catalog}
    selectors = set(value.sowing_dates)
    if value.policy:
        selectors.update(value.policy.min_return_years)
        selectors.update(value.policy.avoid_predecessors)
        selectors.update(crop for crops in value.policy.avoid_predecessors.values() for crop in crops)
        selectors.update(crop for rule in value.policy.rules for crop in rule.crops if crop != "*")
    unknown = selectors - identifiers
    if unknown:
        raise ValueError("UNKNOWN_POLICY_CROP: " + ", ".join(sorted(unknown)))


def _personalization_inputs(request, imported):
    saved = (FieldPersonalizationInput.model_validate(imported["personalization"]["data"])
             if imported.get("personalization") else None)
    return request.personalization, saved


def _choose_personalization(name, direct, saved):
    for value in (direct, saved):
        if value is not None and name in value.model_fields_set:
            return getattr(value, name)
    return None


def resolve_policy(request, imported, settings):
    return _choose_personalization("policy", *_personalization_inputs(request, imported)) or (
        PersonalizationPolicy.model_validate_json(settings.personalization_policy_path.read_text()))


def prepare_signals(request, geometry, imported, settings, errors, *, policy=None):
    direct, saved = _personalization_inputs(request, imported)
    def choose(name):
        return _choose_personalization(name, direct, saved)

    policy = policy or resolve_policy(request, imported, settings)
    signals = FieldSignals(policy=policy)
    signals_context = choose("sowing_dates") or {}
    signals.weather["sowing_dates"] = {k: v.isoformat() for k, v in signals_context.items()}
    entries = {}
    automatic_series = []
    for kind in ("weather", "indices"):
        doc = imported.get("auto:"+kind)
        if doc and doc["data"].get("geom_hash") == geometry.geom_hash:
            data = doc["data"]
            if data.get("error") or data.get("forecast_error"):
                code = data.get("error") or data["forecast_error"]
                message = {
                    "SENTINEL_NO_VALID_PIXELS": "Sentinel-2 scenes contain no usable index pixels for this field.",
                    "SENTINEL_LOW_COVERAGE": "Sentinel-2 scenes do not meet the field coverage threshold.",
                    "SENTINEL_NO_SCENES": "No Sentinel-2 scenes cover the field in the search period.",
                    "SENTINEL_FALLBACK_UNAVAILABLE": "Could not complete the seasonal Sentinel-2 search.",
                }.get(code, "Public source is partially or fully unavailable.")
                errors.append(SourceError(source=kind, code=code, message=message))
                signals.issues.append(code)
            if kind == "indices":
                for row in data.get("indices", []):
                    series = SatelliteSeries.model_validate(row)
                    recent = [obs for obs in series.observations
                              if (request.as_of_date - obs.date).days <= MAX_SENTINEL_AGE_DAYS]
                    if recent:
                        automatic_series.append((series.model_copy(update={"observations": recent}),
                                                 "auto-indices:"+digest(doc)))
                signals.images += [image for image in data.get("images", [])
                    if (request.as_of_date - datetime.fromisoformat(image["acquired_at"]).date()).days
                    <= MAX_SENTINEL_AGE_DAYS]
    for index in ("NDVI", "NDMI"):
        doc = imported.get(f"satellite:{index}")
        if doc:
            entries[index] = (SatelliteSeries.model_validate(doc["data"]), "indices:" + digest(doc))
    if settings.satellite_path:
        try:
            doc = json.loads(settings.satellite_path.read_text())
            if doc.get("field_id") == request.field.field_id:
                series = SatelliteSeries.model_validate(doc["series"])
                entries[series.index] = (series, "indices-file:" + digest(doc))
        except (OSError, ValueError, KeyError) as exc:
            errors.append(SourceError(source="satellite", code="IMPORT_ERROR", message=str(exc)))
    for value in (saved, direct):
        if value:
            for series in value.indices:
                entries[series.index] = (series, "indices-request:" + digest(series.model_dump(mode="json")))
    all_entries = automatic_series + list(entries.values())
    cutoff = as_of_cutoff(request.as_of_date)
    for doc in imported.get("images", []):
        image = FieldImageInput.model_validate(doc["data"])
        if image.available_at > cutoff or image.acquired_at > cutoff:
            signals.issues.append("IMAGE_TEMPORAL_REJECTED")
            continue
        try:
            series, metadata = image_indices(image, geometry)
            signals.images.append(metadata)
            all_entries.extend((item, "image:" + metadata["sha256"]) for item in series)
        except (OSError, ValueError) as exc:
            signals.issues.append("IMAGE_PROCESSING_FAILED")
            errors.append(SourceError(source="imagery", code="IMAGE_PROCESSING_FAILED", message=str(exc)))
    # Explicit platform indices win over image-derived statistics on the same day.
    all_entries.sort(key=lambda entry: not entry[1].startswith("image:"))
    build_index_signals(all_entries, request.as_of_date, policy, signals)
    data, source = choose("weather"), None
    if data is not None:
        source = "weather-request:" + digest(data.model_dump(mode="json"))
    elif imported.get("weather"):
        doc = imported["weather"]
        data, source = FieldWeatherInput.model_validate(doc["data"]), "weather:" + digest(doc)
    elif settings.weather_path:
        try:
            doc = json.loads(settings.weather_path.read_text())
            data, source = FieldWeatherInput.model_validate(doc), "weather-file:" + digest(doc)
        except (OSError, ValueError, KeyError) as exc:
            errors.append(SourceError(source="weather", code="IMPORT_ERROR", message=str(exc)))
    elif imported.get("auto:weather"):
        doc = imported["auto:weather"]
        if doc["data"].get("geom_hash") == geometry.geom_hash and doc["data"].get("weather"):
            data = FieldWeatherInput.model_validate(doc["data"]["weather"])
            source = "auto-weather:"+digest(doc)
    if data is not None:
        try:
            build_local_weather(data, geometry, request.as_of_date, policy, signals, source)
        except ValueError as exc:
            signals.issues.append(str(exc))
            errors.append(SourceError(source="weather", code="LOCAL_WEATHER_INVALID", message=str(exc)))
    for kind, metric, key in (("soil", "soil.ph", ("soil", "ph")),
                              ("productivity", "field.productivity", ("productivity",))):
        doc = imported.get("auto:" + kind)
        if not doc or doc["data"].get("geom_hash") != geometry.geom_hash:
            continue
        value = doc["data"]
        for part in key:
            value = value.get(part) if isinstance(value, dict) else None
        if doc["data"].get("error"):
            signals.issues.append(doc["data"]["error"])
        if isinstance(value, (int, float)):
            source = f"auto-{kind}:" + digest(doc)
            signals.metrics[metric] = float(value)
            signals.metric_dates[metric] = datetime.fromisoformat(doc["available_at"].replace("Z", "+00:00")).date()
            signals.metric_sources[metric] = [source]
            signals.source_availability[source] = datetime.fromisoformat(doc["available_at"].replace("Z", "+00:00"))
            if kind == "soil":
                signals.weather["soil"] = doc["data"]["soil"]
            else:
                signals.weather["productivity_seasons"] = doc["data"].get("seasons", [])
    for kind in ("personalization", "weather", "satellite:NDVI", "satellite:NDMI", "auto:weather", "auto:indices",
                 "auto:soil", "auto:productivity"):
        if imported.get(kind):
            doc = imported[kind]
            signals.source_availability["ingestion:" + digest(doc)] = datetime.fromisoformat(
                doc["available_at"].replace("Z", "+00:00"))
    for doc in imported.get("images", []):
        signals.source_availability["ingestion:" + digest(doc)] = datetime.fromisoformat(
            doc["available_at"].replace("Z", "+00:00"))
    # Preserve planting plans alongside the immutable evidence, independent of source.
    signals.weather["sowing_dates"] = {k: v.isoformat() for k, v in signals_context.items()}
    signals.issues = sorted(set(signals.issues))
    return signals
