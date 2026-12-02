"""Vessel size from the image (hunt.hull_shape) checked against AIS-reported length.

    python -m src.size_check data/labels data/sar_raw results/size_validation.json
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio

from src import config, hunt


def flags(res, tol=config.SIZE_MISMATCH_TOL, carriage_m=config.CARRIAGE_PROXY_LEN_M):
    """size_mismatch (needs ais_length) and below_carriage_threshold, on hull_m."""
    out = res.copy()
    ais = out["ais_length"] if "ais_length" in out else pd.Series(np.nan, index=out.index)
    out["size_mismatch"] = ((out.hull_m - ais).abs() / ais > tol).fillna(False)
    out["below_carriage_threshold"] = out.hull_m < carriage_m
    return out


def validate(m, bins=config.SIZE_BINS_M):
    """MAE / MAPE of hull_m against ais_length, overall and by AIS length bin."""
    m = m.dropna(subset=["hull_m", "ais_length"])
    err = m.hull_m - m.ais_length

    def stats(e, a):
        return {"n": int(len(e)), "mae_m": round(float(e.abs().mean()), 1) if len(e) else None,
                "bias_m": round(float(e.mean()), 1) if len(e) else None,
                "mape": round(float((e.abs() / a).mean()), 3) if len(e) else None}
    by = {}
    for lo, hi in zip(bins[:-1], bins[1:]):
        k = (m.ais_length >= lo) & (m.ais_length < hi)
        by[f"{lo}-{hi}"] = stats(err[k], m.ais_length[k])
    return {"overall": stats(err, m.ais_length), "by_ais_length_m": by,
            "mismatch_rate": round(float(flags(m).size_mismatch.mean()), 3) if len(m) else None}


def from_labels(labels_dir, scenes_dir):
    """AIS-matched label boxes -> detections at the box centre with ais_length, then hull_shape."""
    rows = []
    for f in sorted(Path(labels_dir).glob("*_boxes.csv")):
        d = pd.read_csv(f)
        d = d[(d.cls == "vessel") & d.ais_length.notna()]
        tif = Path(scenes_dir) / f"{d.scene.iloc[0]}.tif" if len(d) else None
        if tif is None or not tif.exists():
            continue
        with rasterio.open(tif) as s:
            for _, r in d.iterrows():
                x, y = s.transform * ((r.c0 + r.c1) / 2, (r.r0 + r.r1) / 2)
                rows.append({"tif": str(tif), "x": x, "y": y, "mmsi": r.mmsi,
                             "ais_length": r.ais_length, "box_len_m": r.box_len_m})
    return hunt.hull_shape(pd.DataFrame(rows))


if __name__ == "__main__":
    labels, scenes, out = sys.argv[1:4]
    m = from_labels(labels, scenes)
    v = validate(m)
    v["source"] = f"{labels}: AIS-matched label boxes; lengths 0.5-2x AIS only (label filter)"
    Path(out).write_text(json.dumps(v, indent=1))
    print(json.dumps(v, indent=1))
