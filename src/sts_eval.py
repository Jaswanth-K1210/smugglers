"""STS ground truth from GFW encounter events at Sentinel-1 pass times, and event recall.

GFW encounters have AIS on for both ships, so recall here measures whether a
two-ship meeting is *visible* to OpenSTS at 10 m, not whether it finds AIS-silent STS.
Control points (spots where encounters happen, at passes with none in progress)
give the chance rate: in a crowded anchorage a candidate can sit near any point.

    python -m src.sts_eval groundtruth skagen 2025-01-01 2026-01-01   # CPU, here
    python -m src.sts_eval evaluate skagen 2025-01-01 2026-01-01 best.pt scenes/   # Colab
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from src import config, fetch_s1, hunt


def passes(start, end, box):
    """Sentinel-1 IW passes over the box: id, time, footprint, and the STAC item."""
    from shapely.geometry import shape
    from src import plan
    items = plan.stac_search(start, end, box, limit=1000, pages=20)   # a year is > 1 page
    return pd.DataFrame([{"item_id": i["id"], "item": i, "geometry": shape(i["geometry"]),
                          "time": pd.Timestamp(i["properties"]["datetime"]).tz_localize(None)}
                         for i in items if i.get("geometry")])


def match(enc, ps, pad_min=config.EVAL_PAD_MIN):
    """Encounters in progress at a pass and inside its footprint, one row per (event, pass)."""
    from shapely.geometry import Point
    pad = pd.Timedelta(minutes=pad_min)
    rows = []
    for _, p in ps.iterrows():
        on = enc[(enc.start - pad <= p.time) & (p.time <= enc.end + pad)]
        for _, e in on.iterrows():
            if p.geometry.contains(Point(e.lon, e.lat)):
                rows.append({**e.to_dict(), "item_id": p.item_id, "acq_time": p.time})
    return pd.DataFrame(rows, columns=list(enc.columns) + ["item_id", "acq_time"])


def controls(enc, ps, gt, n=config.EVAL_CONTROLS_PER_SCENE, radius_m=config.EVAL_RADIUS_M, seed=0):
    """Per matched pass, positions of other encounters with nothing in progress near them then."""
    from shapely.geometry import Point
    rng, rows = np.random.default_rng(seed), []
    spots = enc.drop_duplicates(["lat", "lon"])
    for item_id, g in gt.groupby("item_id"):
        p = ps[ps.item_id == item_id].iloc[0]
        live = enc[(enc.start <= p.time) & (p.time <= enc.end)]
        ok = [i for i, s in spots.iterrows()
              if p.geometry.contains(Point(s.lon, s.lat))
              and (live.empty or (hunt.near(s.lat, s.lon, live.lat, live.lon) > 2 * radius_m).all())]
        for i in rng.permutation(ok)[:n]:
            rows.append({"lat": spots.at[i, "lat"], "lon": spots.at[i, "lon"],
                         "item_id": item_id, "acq_time": p.time})
    return pd.DataFrame(rows, columns=["lat", "lon", "item_id", "acq_time"])


def score(points, cands, radius_m=config.EVAL_RADIUS_M):
    """Per point (lat, lon, item_id): found?, and the tier/evidence of the nearest candidate."""
    out = points.copy()
    found, tier, ev = [], [], []
    for _, p in points.iterrows():
        c = cands[cands.item_id == p.item_id] if len(cands) else cands
        d = hunt.near(p.lat, p.lon, c.lat, c.lon) if len(c) else np.array([])
        hit = bool(len(d)) and d.min() <= radius_m
        found.append(hit)
        tier.append(c.tier.iloc[int(np.argmin(d))] if hit else None)
        ev.append(c.evidence.iloc[int(np.argmin(d))] if hit else None)
    out["found"], out["tier"], out["evidence"] = found, tier, ev
    return out


def summary(gt_scored, ctrl_scored):
    """Recall on events vs. hit rate on controls, overall and by tier."""
    def block(s):
        return {"n": len(s), "found": int(s.found.sum()),
                "rate": round(float(s.found.mean()), 3) if len(s) else None,
                "by_tier": {t: int((s.tier == t).sum()) for t in "ABC"}}
    return {"events": block(gt_scored), "controls": block(ctrl_scored),
            "radius_m": config.EVAL_RADIUS_M, "pad_min": config.EVAL_PAD_MIN,
            "note": "GFW encounters have AIS on for both ships: this measures whether a "
                    "meeting is visible at 10 m, not AIS-silent STS detection."}


def window_candidates(item, lat, lon, weights, out_dir, half_m=config.EVAL_WINDOW_M):
    """(STS candidates, detections) in a window around one point of one pass (needs ultralytics)."""
    from src.filters import clean_detections
    from src.run_pipeline import detect
    dlat = half_m / 111_000
    dlon = dlat / max(np.cos(np.radians(lat)), 1e-6)
    box = (lon - dlon, lat - dlat, lon + dlon, lat + dlat)
    tif = fetch_s1.fetch(item, box=box, out_dir=Path(out_dir) / f"{lat:.4f}_{lon:.4f}")
    d = detect(tif, weights, conf=hunt.STS_CONF)
    d = d[(d.cls == "sts") | (d.conf >= hunt.VESSEL_CONF)] if len(d) else d
    empty = pd.DataFrame(columns=["lat", "lon", "tier", "evidence"])
    if d.empty:
        return empty, d
    d["tif"] = str(tif)
    d = hunt.dedupe(clean_detections(d))
    d, _ = hunt.mark_wide(hunt.hull_shape(d), cut=config.EVAL_WIDE_CUT_M)
    c = hunt.sts_candidates(d)
    if c.empty:
        return empty, d
    c["tier"] = hunt.tiers(c.evidence)
    return c, d


def merged_hull(dets, radius_m=config.EVAL_RADIUS_M):
    """T3: at events where only ONE detection lies within the radius (the two hulls fused
    at 10 m), how does that blob compare with lone detections at control points?
    Counts and medians only: too few fused events to fit or score a classifier."""
    d = dets[dets.dist_m <= radius_m]
    n = d.groupby(["kind", "point"]).size()
    lone = d.set_index(["kind", "point"]).loc[n[n == 1].index].reset_index()
    out = {"radius_m": radius_m}
    for kind in ("event", "control"):
        k = lone[lone.kind == kind]
        out[kind] = {"points_with_one_detection": int(len(k)),
                     "points_total": int(dets[dets.kind == kind].point.nunique()),
                     "median_beam_m": None if k.beam_m.isna().all() else round(float(k.beam_m.median()), 1),
                     "median_beam_over_hull": None if k.empty else
                         round(float((k.beam_m / k.hull_m).median()), 3),
                     "flagged_wide": int(k.wide.sum()) if "wide" in k else 0}
    return out


def evaluate(results_dir, weights, out_dir, start, end, box):
    """Run the detector around every event and control point; write sts_eval.json."""
    results_dir = Path(results_dir)
    gt = pd.read_csv(results_dir / "sts_groundtruth.csv", parse_dates=["acq_time"])
    ctrl = pd.read_csv(results_dir / "sts_controls.csv", parse_dates=["acq_time"])
    ps = passes(start, end, box).set_index("item_id")
    cands, dets = [], []
    pts = pd.concat([gt[["lat", "lon", "item_id"]].assign(kind="event"),
                     ctrl[["lat", "lon", "item_id"]].assign(kind="control")])
    pts = pts.drop_duplicates(["lat", "lon", "item_id"]).reset_index(drop=True)
    for n, p in pts.iterrows():
        try:
            c, d = window_candidates(ps.at[p.item_id, "item"], p.lat, p.lon, weights, out_dir)
            c["item_id"] = p.item_id
            cands.append(c[["lat", "lon", "tier", "evidence", "item_id"]])
            if len(d):
                dets.append(d.assign(kind=p.kind, point=n, item_id=p.item_id,
                                     dist_m=hunt.near(p.lat, p.lon, d.lat, d.lon)))
            print(f"[{n + 1}/{len(pts)}] {p.kind}: {len(d)} detections, {len(c)} candidates")
        except Exception as e:
            print(f"[{n + 1}/{len(pts)}] skipped: {type(e).__name__}: {e}")
    cands = pd.concat(cands, ignore_index=True) if cands else \
        pd.DataFrame(columns=["lat", "lon", "tier", "evidence", "item_id"])
    g, k = score(gt, cands), score(ctrl, cands)
    g.to_csv(results_dir / "sts_eval_events.csv", index=False)
    k.to_csv(results_dir / "sts_eval_controls.csv", index=False)
    s = summary(g, k)
    if dets:
        dets = pd.concat(dets, ignore_index=True)
        dets.drop(columns=["tif"]).to_csv(results_dir / "sts_eval_detections.csv", index=False)
        mh = merged_hull(dets)
        (results_dir / "merged_hull_eval.json").write_text(json.dumps(mh, indent=1))
        s["merged_hull"] = mh
    (results_dir / "sts_eval.json").write_text(json.dumps(s, indent=1))
    print(json.dumps(s, indent=1))
    return s


REGION_BOX = {"skagen": config.bbox, **{k: (lambda v=v: v) for k, v in hunt.REGIONS.items()}}

if __name__ == "__main__":
    cmd, region, start, end = sys.argv[1:5]
    box = REGION_BOX[region]()
    out = Path("results")
    if cmd == "groundtruth":
        enc = hunt.gfw_encounters(start, end, box)
        # GFW lists each encounter once per vessel (ids '<event>.1', '<event>.2')
        enc = enc.assign(id=enc.id.str.split(".").str[0]).drop_duplicates("id")
        ps = passes(start, end, box)
        gt = match(enc, ps)
        ctrl = controls(enc, ps, gt)
        out.mkdir(exist_ok=True)
        enc.to_csv(out / f"gfw_encounters_{region}.csv", index=False)
        gt.to_csv(out / "sts_groundtruth.csv", index=False)
        ctrl.to_csv(out / "sts_controls.csv", index=False)
        print(f"{len(enc)} encounters, {len(ps)} passes, {len(gt)} events in progress at a pass "
              f"({gt.id.nunique() if len(gt) else 0} distinct), {len(ctrl)} control points")
    elif cmd == "evaluate":
        evaluate(out, sys.argv[5], sys.argv[6], start, end, box)
