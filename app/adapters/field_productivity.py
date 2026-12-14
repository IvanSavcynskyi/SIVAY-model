"""Multi-year relative productivity of a field from Sentinel-2 peak-season NDVI.

For each of the last five seasons, the clearest early-summer scene (1 June – 5 July,
before most cereal harvests) is read over the field and a 3 km ring. Field mean
NDVI is compared with cropland pixels in the ring on the same scene, so the sensor,
atmosphere and weather of that day cancel out. Cropland comes from ESA WorldCover
2021 (class 40); clouds and shadows are removed with the Sentinel-2 SCL band.

The result is the median over seasons of the share of surrounding cropland with
lower NDVI than the field (0..1). Crops differ by season, so one year says little;
the median over several years describes the field. It is not a yield estimate.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timezone
from statistics import median
from urllib.parse import urlsplit

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window, from_bounds, transform as window_transform
from shapely import transform as shapely_transform
from shapely.geometry import box, mapping

from app.adapters.public_indices import ASSET_HOSTS
from app.adapters.public_weather import fetch_json

STAC = "https://earth-search.aws.element84.com/v1/search"
WORLDCOVER = ("https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/"
              "ESA_WorldCover_10m_2021_v200_{tile}_Map.tif")
RING_M = 3000
GRID_M = 20
SEASONS = 5
MIN_FIELD_VALID = .6
MIN_RING_PIXELS = 400
MIN_SEASONS = 2
TIME_BUDGET_S = 120


def worldcover_tile(lon: float, lat: float) -> str:
    south, west = math.floor(lat / 3) * 3, math.floor(lon / 3) * 3
    return f"{'N' if south >= 0 else 'S'}{abs(south):02d}{'E' if west >= 0 else 'W'}{abs(west):03d}"


def field_percentile(ndvi, field_mask, valid):
    """Share of valid ring cropland pixels whose NDVI is below the field mean."""
    field = valid & field_mask
    ring = valid & ~field_mask
    if field_mask.sum() == 0 or field.sum() / field_mask.sum() < MIN_FIELD_VALID or ring.sum() < MIN_RING_PIXELS:
        return None
    mean = float(ndvi[field].mean())
    return {"field_ndvi": round(mean, 4), "ring_pixels": int(ring.sum()),
            "ring_median_ndvi": round(float(np.median(ndvi[ring])), 4),
            "percentile": round(float((ndvi[ring] < mean).mean()), 4)}


class PublicProductivity:
    def __init__(self, transport=None, opener=rasterio.open, clock=lambda: datetime.now(timezone.utc)):
        self.transport, self.opener, self.clock = transport, opener, clock

    def collect(self, geometry):
        today = self.clock().date()
        started = time.monotonic()
        seasons = []
        last_complete = today.year - (1 if today < date(today.year, 7, 6) else 0)
        for year in range(last_complete, last_complete - SEASONS, -1):
            if time.monotonic() - started > TIME_BUDGET_S:
                break
            season = self._season(geometry, year)
            if season:
                seasons.append(season)
        usable = [s["percentile"] for s in seasons if s.get("percentile") is not None]
        return {"seasons": seasons, "productivity": round(median(usable), 4) if len(usable) >= MIN_SEASONS else None,
                "method": "median over seasons of field NDVI percentile among WorldCover cropland within 3 km",
                "retrieved_at": self.clock().astimezone(timezone.utc).isoformat()}

    def _season(self, geometry, year):
        document = fetch_json("POST", STAC, transport=self.transport, payload={
            "collections": ["sentinel-2-c1-l2a"], "intersects": geometry.geojson,
            "datetime": f"{year}-06-01T00:00:00Z/{year}-07-05T23:59:59Z", "limit": 20,
            "query": {"eo:cloud_cover": {"lt": 30}},
            "sortby": [{"field": "properties.eo:cloud_cover", "direction": "asc"}]})
        for item in (document.get("features") or [])[:3]:
            try:
                result = self._scene(item, geometry)
            except (KeyError, ValueError, OSError, rasterio.errors.RasterioError):
                continue
            if result:
                return {"year": year, "date": item["properties"]["datetime"][:10], "scene": item["id"], **result}
        return {"year": year, "percentile": None}

    def _scene(self, item, geometry):
        assets = item["assets"]
        for name in ("red", "nir", "scl"):
            parts = urlsplit(assets[name]["href"])
            if parts.scheme != "https" or parts.hostname not in ASSET_HOSTS or parts.query:
                raise ValueError("UNTRUSTED_SENTINEL_ASSET")
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_TIMEOUT="15",
                          GDAL_HTTP_CONNECTTIMEOUT="10", GDAL_HTTP_MAX_RETRY="1",
                          CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif"):
            with self.opener(assets["scl"]["href"]) as reference:
                crs = reference.crs
                to_utm = Transformer.from_crs(4326, crs, always_xy=True)
                field = shapely_transform(geometry.geometry,
                                          lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))
                area = field.buffer(RING_M).intersection(box(*reference.bounds))
                if area.is_empty or not area.contains(field.centroid):
                    raise ValueError("FIELD_OUTSIDE_TILE")
                minx, miny, maxx, maxy = area.bounds
                width, height = math.ceil((maxx - minx) / GRID_M), math.ceil((maxy - miny) / GRID_M)
                target = rasterio.transform.from_origin(minx, maxy, GRID_M, GRID_M)
                scl = self._read(reference, crs, target, width, height, Resampling.nearest)
            bands = {}
            for name in ("red", "nir"):
                with self.opener(assets[name]["href"]) as src:
                    values = self._read(src, crs, target, width, height, Resampling.average)
                radiometry = assets[name].get("raster:bands", [{}])[0]
                bands[name] = values * float(radiometry["scale"]) + float(radiometry.get("offset", 0))
            lon, lat = geometry.geometry.centroid.x, geometry.geometry.centroid.y
            with self.opener(WORLDCOVER.format(tile=worldcover_tile(lon, lat))) as cover_src:
                cover = self._read(cover_src, crs, target, width, height, Resampling.mode)
        red, nir = bands["red"], bands["nir"]
        with np.errstate(divide="ignore", invalid="ignore"):
            ndvi = (nir - red) / (nir + red)
        valid = (np.isin(scl, [4, 5]) & (cover == 40) & np.isfinite(ndvi) & (red > 0) & (nir > 0))
        inside = ~geometry_mask([mapping(field)], out_shape=(height, width), transform=target, all_touched=False)
        # The field itself need not be mapped as cropland in 2021; only its clouds matter.
        field_valid = np.isin(scl, [4, 5]) & np.isfinite(ndvi) & (red > 0) & (nir > 0)
        return field_percentile(ndvi, inside, np.where(inside, field_valid, valid))

    @staticmethod
    def _read(src, crs, target, width, height, resampling):
        with WarpedVRT(src, crs=crs, transform=target, width=width, height=height,
                       src_nodata=src.nodata, nodata=0, resampling=resampling, dtype="float32") as vrt:
            return vrt.read(1).astype("float32")
