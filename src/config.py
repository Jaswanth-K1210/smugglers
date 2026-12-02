"""Shared config: secrets and the area of interest, both from .env."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA = ROOT / "data"
CDSE_CLIENT_ID = os.getenv("CDSE_CLIENT_ID", "")
CDSE_CLIENT_SECRET = os.getenv("CDSE_CLIENT_SECRET", "")
GFW_API_TOKEN = os.getenv("GFW_API_TOKEN", "")


def bbox():
    """(min_lon, min_lat, max_lon, max_lat) from AOI_BBOX."""
    raw = os.getenv("AOI_BBOX", "")
    if not raw:
        raise RuntimeError("AOI_BBOX not set in .env (see .env.example)")
    lo_lon, lo_lat, hi_lon, hi_lat = (float(v) for v in raw.split(","))
    assert lo_lon < hi_lon and lo_lat < hi_lat, f"AOI_BBOX corners reversed: {raw}"
    return lo_lon, lo_lat, hi_lon, hi_lat


# STS evaluation against GFW encounter events (src/sts_eval.py, T1)
EVAL_RADIUS_M = 1000        # an event counts as found if a candidate lies this close
EVAL_PAD_MIN = 0            # event window padding around the radar pass time
EVAL_WINDOW_M = 3000        # half-width of the image window read around each point
EVAL_CONTROLS_PER_SCENE = 5 # control points (no encounter in progress) per matched pass
# Over-wide cutoffs for windows with no AIS: Oman p99 beams after the sidelobe fix
# (RESULTS §4g, 92/124/137 m), borrowed because a window has too few matched ships.
EVAL_WIDE_CUT_M = {(0, 200): 92.0, (200, 280): 124.0, (280, 10_000): 137.0}

# Vessel size checks (src/size_check.py, T2)
SIZE_MISMATCH_TOL = 0.30    # |SAR hull - AIS length| / AIS length above this is a mismatch
# Proxy only: AIS carriage is set by gross tonnage and ship type (SOLAS: >= 300 GT on
# international voyages), not length. 100 m matches the paper's reporting cut.
CARRIAGE_PROXY_LEN_M = 100
SIZE_BINS_M = [0, 50, 100, 150, 200, 250, 400]

# Coverage study (src/coverage.py, T8); Gibraltar = Bay of Algeciras / Strait anchorages
GIBRALTAR_BOX = (-5.60, 35.90, -5.20, 36.25)
