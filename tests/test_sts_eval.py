"""STS evaluation: events match a pass only when in progress and inside its footprint;
controls avoid live encounters; recall counts a candidate within the radius."""
import pandas as pd
from shapely.geometry import box

from src import sts_eval

T = pd.Timestamp("2025-05-08 16:53")
DEG = 1 / 111_000


def enc(lat, lon, start, end, id_="e"):
    return {"id": id_, "lat": lat, "lon": lon, "start": pd.Timestamp(start), "end": pd.Timestamp(end),
            "mmsi_a": "1", "mmsi_b": "2"}


PS = pd.DataFrame([{"item_id": "p1", "time": T, "geometry": box(10, 57, 11, 58), "item": {}}])


def test_match_needs_time_and_footprint():
    e = pd.DataFrame([enc(57.5, 10.5, "2025-05-08 10:00", "2025-05-08 20:00", "in"),
                      enc(57.5, 10.5, "2025-05-08 18:00", "2025-05-08 20:00", "later"),
                      enc(56.5, 10.5, "2025-05-08 10:00", "2025-05-08 20:00", "outside")])
    assert sts_eval.match(e, PS).id.tolist() == ["in"]
    assert set(sts_eval.match(e, PS, pad_min=90).id) == {"in", "later"}


def test_controls_avoid_live_encounters():
    e = pd.DataFrame([enc(57.5, 10.5, "2025-05-08 10:00", "2025-05-08 20:00", "live"),
                      enc(57.5 + 500 * DEG, 10.5, "2025-04-01", "2025-04-02", "near_live"),
                      enc(57.8, 10.8, "2025-04-01", "2025-04-02", "quiet")])
    gt = sts_eval.match(e, PS)
    c = sts_eval.controls(e, PS, gt, n=5)
    assert c[["lat", "lon"]].values.tolist() == [[57.8, 10.8]]


def test_score_and_summary():
    pts = pd.DataFrame([{"lat": 57.5, "lon": 10.5, "item_id": "p1"},
                        {"lat": 57.7, "lon": 10.5, "item_id": "p1"},
                        {"lat": 57.5, "lon": 10.5, "item_id": "p2"}])      # other pass: no candidate
    cands = pd.DataFrame([{"lat": 57.5 + 600 * DEG, "lon": 10.5, "item_id": "p1", "tier": "B", "evidence": "pair"},
                          {"lat": 57.7 + 1500 * DEG, "lon": 10.5, "item_id": "p1", "tier": "A", "evidence": "rafted"}])
    s = sts_eval.score(pts, cands, radius_m=1000)
    assert s.found.tolist() == [True, False, False] and s.tier.tolist()[0] == "B"
    out = sts_eval.summary(s, s.iloc[1:])
    assert out["events"]["found"] == 1 and out["events"]["by_tier"]["B"] == 1
    assert out["controls"]["rate"] == 0.0


def test_size_flags_and_validation():
    from src import size_check
    m = pd.DataFrame({"hull_m": [100, 200, 40], "ais_length": [100, 120, float("nan")]})
    f = size_check.flags(m, tol=0.3, carriage_m=50)
    assert f.size_mismatch.tolist() == [False, True, False]
    assert f.below_carriage_threshold.tolist() == [False, False, True]
    v = size_check.validate(m, bins=[0, 150, 400])
    assert v["overall"]["n"] == 2 and v["overall"]["mae_m"] == 40.0
    assert v["by_ais_length_m"]["0-150"]["n"] == 2


def test_ablation_switches_restore_and_count():
    from src import ablate, hunt, dark_sts
    keep = hunt.one_hull, hunt.PAIR_M
    with ablate.setting("PAIR_M", 123):
        assert hunt.PAIR_M == 123
    with ablate.setting("one_hull", False):
        assert hunt.one_hull() is False
    assert (hunt.one_hull, hunt.PAIR_M) == keep
    T = pd.Timestamp("2026-08-23")
    det = lambda lat, cat: {"scene": "a", "lat": lat, "lon": 56.6, "x": 0.0, "y": 0.0, "conf": 0.9,
                            "length_m": 200, "hull_m": 200, "beam_m": 40.0, "cls": "vessel",
                            "time": T, "tif": "t.tif", "category": cat}
    res = pd.DataFrame([det(25.0, dark_sts.AIS_UNMATCHED), det(25.0 + 300 / 111_000, "AIS_VISIBLE")])
    with ablate.setting("one_hull", False):
        c = ablate.count(res, conf=0.4, wide_q=0.99)
    assert (c["candidates"], c["tier_B"], c["on_unmatched"]) == (1, 1, 0)   # unmatched hull 150 m off centre


def test_merged_hull_counts_lone_blobs():
    d = pd.DataFrame([
        {"kind": "event", "point": 0, "dist_m": 100, "beam_m": 80.0, "hull_m": 200.0, "wide": False},
        {"kind": "event", "point": 1, "dist_m": 100, "beam_m": 40.0, "hull_m": 200.0, "wide": False},
        {"kind": "event", "point": 1, "dist_m": 300, "beam_m": 40.0, "hull_m": 200.0, "wide": False},
        {"kind": "control", "point": 2, "dist_m": 50, "beam_m": 30.0, "hull_m": 150.0, "wide": False},
        {"kind": "control", "point": 3, "dist_m": 5000, "beam_m": 99.0, "hull_m": 150.0, "wide": True}])
    m = sts_eval.merged_hull(d, radius_m=1000)
    assert m["event"]["points_with_one_detection"] == 1 and m["event"]["median_beam_m"] == 80.0
    assert m["control"]["points_with_one_detection"] == 1 and m["control"]["flagged_wide"] == 0
    assert m["control"]["points_total"] == 2
