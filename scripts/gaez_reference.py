"""Build national/oblast reference statistics for GAEZ attainable yield (RES05-YCX).

The reference lets the model express a field's attainable yield as a percentile
of the same crop on Ukrainian cropland (national quantiles 0..100),
and scale oblast/national yield statistics to the field. Only cells with a
positive attainable yield are counted; -9 is NoData and -1/0 mark water or
land without current cropland.

    .venv/bin/python scripts/gaez_reference.py --root data/gaez --wsim HRLM \
        --oblasts rules/economics/ukraine-oblasts.geojson --output rules/gaez_reference.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import rasterio
from rasterio.mask import mask
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

from app.adapters.gaez_store import GaezStore


def _stats(src, geometries):
    data, _ = mask(src, [mapping(g) for g in geometries], crop=True, filled=False)
    values = data[0].compressed()
    values = values[np.isfinite(values) & (values > 0)]
    if values.size == 0:
        return None
    return {"mean": round(float(values.mean()), 1), "n_cells": int(values.size),
            "quantiles": [round(float(q), 1) for q in np.percentile(values, range(101))]}


# Catalog crops whose oblast series in rules/economics/benchmarks.json can be
# compared with the GAEZ crop of the same name.
STAT_CROPS = {"maize_grain": "MZE", "oat": "OAT", "soybean": "SOY", "sunflower": "SFL",
              "rye_winter": "RYE", "sugar_beet": "SUB", "rapeseed_winter": "RSD"}


def calibrate(crops, benchmarks_path):
    """Elasticity of observed oblast yields to GAEZ attainable yield.

    log(Y_oblast / Y_UA) = beta * log(YCX_oblast / YCX_UA), fitted through the
    origin over all oblast x crop pairs. Observed yields vary less than the
    potential, so beta < 1 damps the field adjustment of statistical yields.
    """
    stats = json.loads(Path(benchmarks_path).read_text())["yields_centners_ha"]
    x, y = [], []
    for crop, code in STAT_CROPS.items():
        national = stats.get("UA", {}).get(crop)
        if not national or code not in crops:
            continue
        reference = crops[code]["regions"]
        for region, rows in stats.items():
            if region == "UA" or crop not in rows or region not in reference:
                continue
            x.append(np.log(reference[region]["mean"] / reference["UA"]["mean"]))
            y.append(np.log(np.mean(list(rows[crop].values())) / np.mean(list(national.values()))))
    x, y = np.array(x), np.array(y)
    return {"beta": round(float(x @ y / (x @ x)), 3), "n_pairs": int(x.size),
            "correlation": round(float(np.corrcoef(x, y)[0, 1]), 3),
            "method": "log-log through origin; oblast means of Derzhstat yields vs GAEZ RES05-YCX oblast means",
            "source": str(benchmarks_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="data/gaez")
    parser.add_argument("--wsim", default="HRLM")
    parser.add_argument("--oblasts", default="rules/economics/ukraine-oblasts.geojson")
    parser.add_argument("--output", default="rules/gaez_reference.json")
    parser.add_argument("--benchmarks", default="rules/economics/benchmarks.json")
    args = parser.parse_args()
    store = GaezStore(args.root)
    oblasts = {feature["properties"]["shapeISO"]: shape(feature["geometry"])
               for feature in json.loads(Path(args.oblasts).read_text())["features"]}
    country = unary_union(list(oblasts.values()))
    crops = {}
    for layer in sorted(store.layers.values(), key=lambda value: value.crop_code):
        if layer.variable.removeprefix("RES05-") != "YCX" or layer.wsim != args.wsim:
            continue
        with rasterio.open(Path(args.root) / layer.path) as src:
            regions = {"UA": _stats(src, [country])}
            for code, geometry in sorted(oblasts.items()):
                stats = _stats(src, [geometry])
                if stats:
                    stats.pop("quantiles")
                regions[code] = stats
        crops[layer.crop_code] = {"layer_code": layer.layer_code, "sha256": layer.sha256,
                                  "regions": {k: v for k, v in regions.items() if v}}
    payload = {"version": "gaez-ycx-reference-1", "variable": "RES05-YCX", "wsim": args.wsim,
               "unit": "kg_dw_ha", "period": "HP0120",
               "source": "FAO/IIASA GAEZ v5 RES05-YCX (average attainable yield of current cropland), "
                         "statistics over Ukrainian ADM1 boundaries (geoBoundaries); cells with yield > 0.",
               "crops": crops, "yield_elasticity": calibrate(crops, args.benchmarks)}
    Path(args.output).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    print(json.dumps(payload["yield_elasticity"]))


if __name__ == "__main__":
    main()
