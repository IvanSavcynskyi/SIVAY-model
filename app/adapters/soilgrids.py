"""Topsoil properties at the field centroid from ISRIC SoilGrids 2.0 (250 m).

One REST query returns pH(H2O), clay and soil organic carbon for 0–5, 5–15 and
15–30 cm; the model uses thickness-weighted 0–30 cm means. SoilGrids is a
statistical prediction, not a field soil test: farm lab results should replace it.
"""
from datetime import datetime, timezone

from app.adapters.public_weather import fetch_json

URL = "https://rest.isric.org/soilgrids/v2.0/properties/query"
DEPTHS = {"0-5cm": 5, "5-15cm": 10, "15-30cm": 15}
# SoilGrids stores integers: pH×10, clay g/kg, SOC dg/kg.
PROPERTIES = {"phh2o": ("ph", 10), "clay": ("clay_pct", 10), "soc": ("soc_g_kg", 10)}


class PublicSoil:
    def __init__(self, transport=None, clock=lambda: datetime.now(timezone.utc)):
        self.transport, self.clock = transport, clock

    def collect(self, geometry):
        point = geometry.geometry.centroid
        params = [("lon", round(point.x, 5)), ("lat", round(point.y, 5)), ("value", "mean")]
        params += [("property", name) for name in PROPERTIES] + [("depth", depth) for depth in DEPTHS]
        document = fetch_json("GET", URL, transport=self.transport, params=params, timeout=40)
        layers = document.get("properties", {}).get("layers", [])
        soil = {}
        for layer in layers:
            name = layer.get("name")
            if name not in PROPERTIES:
                continue
            key, divisor = PROPERTIES[name]
            total = weight = 0
            for depth in layer.get("depths", []):
                thickness = DEPTHS.get(depth.get("label"))
                value = depth.get("values", {}).get("mean")
                if thickness and value is not None:
                    total += value / divisor * thickness
                    weight += thickness
            if weight == sum(DEPTHS.values()):
                soil[key] = round(total / weight, 2)
        if "ph" not in soil:
            raise ValueError("SOILGRIDS_NO_DATA")
        if not 3 <= soil["ph"] <= 10:
            raise ValueError("SOILGRIDS_INVALID_PH")
        return {"soil": soil | {"depth": "0-30cm"}, "provider": "ISRIC SoilGrids 2.0",
                "latitude": point.y, "longitude": point.x,
                "retrieved_at": self.clock().astimezone(timezone.utc).isoformat()}
