"""Threshold ablations on cached detections (all_checked.csv): no detector re-run.

Each row changes one setting from the default and recounts STS candidates by tier,
and how many sit on an AIS-unmatched detection. AIS identity counting and GFW
encounters are left out: they need GFW, and they do not change with geometry.

    python -m src.ablate /content/drive/MyDrive/darksts/hunt_oman results/ablations_oman.csv
"""
import sys
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pandas as pd

from src import dark_sts, hunt

GRID = {
    "one_hull": [True, False],
    "PAIR_M": [300, 400, 500, 600, 800],
    "RAFTED_M": [100, 125, 150, 200],
    "SPLIT_M": [0, 100, 150, 200, 250],
    "conf": [0.25, 0.4, 0.5, 0.6],
    "wide_q": [0.95, 0.98, 0.99, 0.995],
}
DEFAULT = {"one_hull": True, "PAIR_M": hunt.PAIR_M, "RAFTED_M": hunt.RAFTED_M,
           "SPLIT_M": hunt.SPLIT_M, "conf": hunt.VESSEL_CONF, "wide_q": 0.99}


@contextmanager
def setting(name, value):
    """Temporarily change one hunt constant (or switch the one-hull rule off)."""
    if name == "one_hull":
        keep, attr = hunt.one_hull, "one_hull"
        new = keep if value else (lambda *a, **k: False)
    else:
        keep, attr, new = getattr(hunt, name), name, value
    setattr(hunt, attr, new)
    try:
        yield
    finally:
        setattr(hunt, attr, keep)


def count(res, conf, wide_q):
    """STS candidates by tier for one setting, from detections with hull_m/beam_m."""
    r = res[(res.cls == "sts") | (res.conf >= conf)]
    r, _ = hunt.mark_wide(r, q=wide_q)
    c = hunt.sts_candidates(r)
    out = {"detections": len(r), "candidates": len(c)}
    if c.empty:
        return out | {f"tier_{t}": 0 for t in "ABC"} | {"on_unmatched": 0}
    c["tier"] = hunt.tiers(c.evidence)
    un = r[r.category == dark_sts.AIS_UNMATCHED]
    c["on_unmatched"] = [bool(len(un[un.scene == x.scene]))
                         and (hunt.near(x.lat, x.lon, un[un.scene == x.scene].lat,
                                        un[un.scene == x.scene].lon) <= hunt.RAFTED_M).any()
                         for _, x in c.iterrows()]
    return out | {f"tier_{t}": int((c.tier == t).sum()) for t in "ABC"} | \
        {"on_unmatched": int(c.on_unmatched.sum())}


def sweep(res, grid=GRID):
    rows = [{"param": "default", "value": "", **count(res, DEFAULT["conf"], DEFAULT["wide_q"])}]
    for name, values in grid.items():
        for v in values:
            if v == DEFAULT[name]:
                continue
            kw = {"conf": DEFAULT["conf"], "wide_q": DEFAULT["wide_q"]}
            if name in kw:
                kw[name] = v
                rows.append({"param": name, "value": v, **count(res, **kw)})
            else:
                with setting(name, v):
                    rows.append({"param": name, "value": v, **count(res, **kw)})
            print(rows[-1])
    return pd.DataFrame(rows)


if __name__ == "__main__":
    hunt_dir, out = Path(sys.argv[1]), Path(sys.argv[2])
    res = pd.read_csv(hunt_dir / "all_checked.csv", parse_dates=["time"])
    region = hunt_dir.name.replace("hunt_", "")
    res["tif"] = res.tif.map({t: str(hunt.scene_tif(t, region, hunt_dir.parent)) for t in res.tif.unique()})
    if "hull_m" not in res:
        res = hunt.hull_shape(res)
    out.parent.mkdir(parents=True, exist_ok=True)
    sweep(res).to_csv(out, index=False)
    print(f"saved {out}")
