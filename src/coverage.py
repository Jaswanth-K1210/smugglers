"""Sentinel-1 IW passes per region per month (free coverage), and a cost table to fill.

    python -m src.coverage 2025 results/coverage.json
"""
import json
import sys
from pathlib import Path

import pandas as pd

from src import config, hunt, plan

COMMERCIAL = [  # fill price and source from published price lists; never estimated here
    {"sensor": "Sentinel-1 IW GRD (10 m)", "price_per_scene_usd": 0, "source": "Copernicus free and open data policy"},
    {"sensor": "Commercial sub-metre SAR (e.g. Capella, Umbra)", "price_per_scene_usd": None, "source": None},
]


def boxes():
    return {"skagen": config.bbox(), **hunt.REGIONS, "gibraltar": config.GIBRALTAR_BOX}


def monthly(year, box):
    items = plan.stac_search(f"{year}-01-01", f"{year}-12-31", box, limit=1000, pages=20)
    t = pd.to_datetime([i["properties"]["datetime"] for i in items if plan.overlap(i, box) >= 0.3])
    return {m: int((t.month == m).sum()) for m in range(1, 13)}


if __name__ == "__main__":
    year, out = sys.argv[1], Path(sys.argv[2])
    res = {"year": int(year), "min_overlap": 0.3,
           "passes_per_month": {r: monthly(year, b) for r, b in boxes().items()},
           "cost_table": COMMERCIAL}
    res["passes_per_year"] = {r: sum(v.values()) for r, v in res["passes_per_month"].items()}
    out.write_text(json.dumps(res, indent=1))
    print(json.dumps(res["passes_per_year"]))
