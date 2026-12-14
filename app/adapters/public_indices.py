"""Public Sentinel-2 STAC/COG field windows; never download an entire tile."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import math
import time
from urllib.parse import urlsplit

import httpx
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.io import MemoryFile
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window, from_bounds, transform as window_transform
from pyproj import Transformer
from shapely import transform
from shapely.geometry import shape

from app.adapters.public_weather import fetch_json
from app.domain import FieldImageInput
from app.features.imagery import image_indices, MAX_WINDOW_PIXELS

ASSET_HOSTS = {"sentinel-cogs.s3.us-west-2.amazonaws.com",
               "e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com"}


MAX_SENTINEL_AGE_DAYS = 90
MAX_SCENES_PER_SCAN = 8
GDAL_OPTIONS = dict(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_TIMEOUT="15",
                    GDAL_HTTP_CONNECTTIMEOUT="10", GDAL_HTTP_MAX_RETRY="1",
                    CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif")
SCAN_PARALLEL = 4


class NoUsableSentinelScenes(ValueError):
    """A successful search with no scenes or no clear index pixels."""


class PublicIndices:
    def __init__(self, transport=None, opener=rasterio.open, clock=lambda: datetime.now(timezone.utc)):
        self.transport, self.opener, self.clock = transport, opener, clock

    def collect(self, geometry, *, min_valid_fraction=.8):
        now = self.clock().astimezone(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        recent_start = today - timedelta(days=30)
        recent, rejected, last_error, empty_scenes = self._scan(
            geometry, recent_start, now, min_valid_fraction, target=3)
        fallback_error = None
        low_coverage = False
        if not any(scene[0][0] >= min_valid_fraction for scene in recent.values()):
            try:
                older, older_rejected, older_error, older_empty = self._scan(
                    geometry, today - timedelta(days=MAX_SENTINEL_AGE_DAYS),
                    recent_start - timedelta(microseconds=1), min_valid_fraction, target=2)
            except (httpx.HTTPError, ValueError):
                if not recent:
                    raise
                fallback_error = "SENTINEL_FALLBACK_UNAVAILABLE"
            else:
                rejected.extend(older_rejected)
                empty_scenes += older_empty
                last_error = older_error or last_error
                for day, scene in older.items():
                    if scene[0][0] >= min_valid_fraction:
                        scene[1]["seasonal_fallback"] = True
                        recent[day] = scene
                    else:
                        low_coverage = True
        if not recent:
            if low_coverage:
                raise NoUsableSentinelScenes("SENTINEL_LOW_COVERAGE")
            if last_error is None:
                raise NoUsableSentinelScenes("SENTINEL_NO_VALID_PIXELS" if empty_scenes else "SENTINEL_NO_SCENES")
            raise ValueError("NO_USABLE_SENTINEL_SCENES: " + last_error)
        # Overlapping tiles from one pass must not masquerade as a trend.
        selected = sorted(recent.items(), key=lambda entry: (
            entry[1][0][0] >= min_valid_fraction, entry[0]), reverse=True)[:3]
        scenes = [value[1] for _, value in selected]
        series = [s.model_dump(mode="json") for _, value in selected for s in value[2]]
        return {"indices": series, "images": scenes, "rejected_scenes": rejected,
                "retrieved_at": self.clock().astimezone(timezone.utc).isoformat(),
                **({"error": fallback_error} if fallback_error else {})}

    def _scan(self, geometry, start, end, min_valid_fraction, *, target):
        document = fetch_json("POST", "https://earth-search.aws.element84.com/v1/search", transport=self.transport,
            payload={"collections": ["sentinel-2-c1-l2a"], "intersects": geometry.geojson,
                "datetime": f"{start.isoformat()}/{end.isoformat()}",
                "limit": 30, "sortby": [{"field": "properties.datetime", "direction": "desc"}]})
        by_day, rejected, last_error, empty_scenes = {}, [], None, 0
        features = document.get("features")
        if not isinstance(features, list):
            raise ValueError("INVALID_STAC_RESPONSE")
        if target > 1:
            # Give distinct dates a chance before reading alternate overlapping tiles.
            dates = {}
            for item in features[:30]:
                dates.setdefault(str(item.get("properties", {}).get("datetime", ""))[:10], []).append(item)
            features = [items[position] for position in range(max((len(v) for v in dates.values()), default=0))
                        for items in dates.values() if position < len(items)]
        # Eligible scenes in priority order; at most 8 are read per scan.
        eligible, seen_ids = [], set()
        for item in features[:30]:
            try:
                scene_id = item["id"]
                acquired = datetime.fromisoformat(item["properties"]["datetime"].replace("Z", "+00:00"))
                if (scene_id in seen_ids or not start <= acquired <= end
                        or not shape(item["geometry"]).intersects(geometry.geometry)):
                    continue
                seen_ids.add(scene_id)
                eligible.append((item, acquired))
            except (KeyError, ValueError, TypeError, AttributeError):
                rejected.append(item.get("id", "unknown") if isinstance(item, dict) else "unknown")
        started, position, reads = time.monotonic(), 0, 0
        # Remote COG windows dominate the time; scenes are read in parallel
        # batches and merged in priority order, so results stay deterministic.
        while position < len(eligible) and reads < MAX_SCENES_PER_SCAN:
            if (sum(value[0][0] >= min_valid_fraction for value in by_day.values()) >= target
                    or time.monotonic() - started > 60):
                break
            batch = []
            while position < len(eligible) and len(batch) < min(SCAN_PARALLEL, MAX_SCENES_PER_SCAN - reads):
                item, acquired = eligible[position]
                position += 1
                day = acquired.date()
                if day in by_day and by_day[day][0][0] >= min_valid_fraction:
                    continue
                batch.append((item, acquired))
            reads += len(batch)
            with ThreadPoolExecutor(max_workers=SCAN_PARALLEL) as executor:
                outcomes = list(executor.map(lambda job: self._read_scene(*job, geometry), batch))
            for (item, acquired), (outcome, value) in zip(batch, outcomes):
                day = acquired.date()
                if outcome == "error":
                    rejected.append(item.get("id", "unknown"))
                    if value == "IMAGE_HAS_NO_VALID_INDEX_PIXELS":
                        empty_scenes += 1
                    else:
                        last_error = value
                    continue
                coverage, metadata, entries = value
                if day not in by_day or coverage > by_day[day][0]:
                    by_day[day] = (coverage, metadata, entries)
        return by_day, rejected, last_error, empty_scenes

    def _read_scene(self, item, acquired, geometry):
        try:
            image = self._window_image(item, geometry, acquired)
            entries, metadata = image_indices(image, geometry)
        except (KeyError, ValueError, OSError, rasterio.errors.RasterioError) as exc:
            return "error", str(exc)
        metadata.update(stac_item_id=item["id"], collection="sentinel-2-c1-l2a",
            resampling="average_reflectance_nearest_quality_on_native_SWIR_grid",
            source="Earth Search / Sentinel-2 L2A")
        fractions = [series.observations[0].valid_pixel_fraction for series in entries]
        coverage = (min(fractions) if len(entries) == 2 else 0, max(fractions))
        return "ok", (coverage, metadata, entries)

    def _window_image(self, item, geometry, acquired):
        assets = item["assets"]
        names = ("red", "nir", "swir16", "scl")
        for name in names:
            parts = urlsplit(assets[name]["href"])
            if parts.scheme != "https" or parts.hostname not in ASSET_HOSTS or parts.username or parts.password or parts.query:
                raise ValueError("UNTRUSTED_SENTINEL_ASSET")
        # Disable directory listings and retries to bound remote access to COG
        # windows. QA uses nearest-neighbor; reflectance is averaged onto SWIR's
        # native 20m grid, preserving NDMI's actual spatial resolution.
        with rasterio.Env(**GDAL_OPTIONS), ExitStack() as stack:
            reference = stack.enter_context(self.opener(assets["swir16"]["href"]))
            if reference.crs is None or reference.transform.b or reference.transform.d:
                raise ValueError("INVALID_SENTINEL_GRID")
            projector = Transformer.from_crs(4326, reference.crs, always_xy=True)
            geom = transform(geometry.geometry, lambda xy: np.column_stack(projector.transform(xy[:, 0], xy[:, 1])))
            from shapely.geometry import box
            intersection = geom.intersection(box(*reference.bounds))
            if intersection.is_empty or intersection.area <= 0:
                raise ValueError("SENTINEL_WINDOW_OUTSIDE_TILE")
            win = from_bounds(*intersection.bounds, transform=reference.transform)
            col0, row0 = max(0, math.floor(win.col_off)), max(0, math.floor(win.row_off))
            col1, row1 = min(reference.width, math.ceil(win.col_off+win.width)), min(reference.height, math.ceil(win.row_off+win.height))
            width, height = col1-col0, row1-row0
            if width*height > MAX_WINDOW_PIXELS or width < 1 or height < 1:
                raise ValueError("SENTINEL_FIELD_WINDOW_TOO_LARGE")
            target = window_transform(Window(col0, row0, width, height), reference.transform)
            def read_band(name):
                # GDAL options are thread-local; each band reader sets its own.
                with rasterio.Env(**GDAL_OPTIONS), ExitStack() as band_stack:
                    src = reference if name == "swir16" else band_stack.enter_context(
                        self.opener(assets[name]["href"]))
                    with WarpedVRT(src, crs=reference.crs, transform=target, width=width, height=height,
                        src_nodata=src.nodata if src.nodata is not None else 0, nodata=-9999,
                        dtype="float32", resampling=Resampling.nearest if name == "scl" else Resampling.average) as vrt:
                        values = vrt.read(1, masked=True).astype("float32")
                if name != "scl":
                    radiometry = assets[name].get("raster:bands", [{}])[0]
                    if "scale" not in radiometry:
                        raise ValueError("SENTINEL_RADIOMETRY_UNAVAILABLE")
                    values = values*float(radiometry["scale"])+float(radiometry.get("offset", 0))
                return values.filled(-9999)
            with ThreadPoolExecutor(max_workers=len(names)) as executor:
                bands = list(executor.map(read_band, names))
            with MemoryFile() as memory:
                with memory.open(driver="GTiff", width=width, height=height, count=4, dtype="float32",
                    crs=reference.crs, transform=target, nodata=-9999, compress="deflate") as dst:
                    dst.write(np.stack(bands))
                data = base64.b64encode(memory.read()).decode()
        return FieldImageInput(image_id=item["id"], data_base64=data, acquired_at=acquired,
            available_at=self.clock().astimezone(timezone.utc), sensor="Sentinel-2 L2A C1",
            processing_version="public-s2-common-swir-grid-v1", bands={"red": 1, "nir": 2, "swir": 3, "quality": 4},
            scale=1, clear_values=[4, 5])
