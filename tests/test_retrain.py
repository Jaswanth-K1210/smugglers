"""T-1 retraining: channels, label cleaning, the frozen scene split, review round trip."""
import sys
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src import autolabel, retrain, train

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import export_review_set as review  # noqa: E402

CH = {"vv_db": [20, 60], "vh_db": [10, 50], "ratio_db": [0, 20]}


def test_three_channel_fixed_clip_and_nodata():
    vv = np.array([[0, 100, 1000]], "uint16")        # 40 dB, 60 dB
    vh = np.array([[0, 10, 1000]], "uint16")          # 20 dB, 60 dB
    img = retrain.three_channel(vv, vh, CH)
    assert img.shape == (1, 3, 3) and img.dtype == np.uint8
    assert img[0, 0].tolist() == [0, 0, 0]                          # off-swath stays black
    assert img[0, 1].tolist() == [127, 63, 255]                     # VV 40, VH 20, ratio 20 dB
    assert img[0, 2].tolist() == [255, 255, 0]                      # clipped; ratio 0 dB


def test_rot90_labels_follow_the_image():
    img = np.zeros((100, 100), "uint8")
    img[10:20, 60:90] = 255                                          # box x 60-90, y 10-20
    line = "0 0.750000 0.150000 0.300000 0.100000"
    for k in (1, 2, 3):
        r = np.rot90(img, k)
        ys, xs = np.where(r)
        want = ((xs.min() + xs.max() + 1) / 200, (ys.min() + ys.max() + 1) / 200,
                (xs.max() - xs.min() + 1) / 100, (ys.max() - ys.min() + 1) / 100)
        got = tuple(map(float, retrain.rot90_lines([line], k)[0].split()[1:]))
        assert np.allclose(got, want, atol=1e-6), (k, got, want)


def test_ais_box_from_length_width_heading():
    # 200 m x 30 m at 10 m pixels; blob centred on (100, 100)
    assert autolabel.ais_box(95, 95, 105, 105, 200, 30, 0, None, 0, 10) == (90, 98, 110, 102)    # north-south
    assert autolabel.ais_box(95, 95, 105, 105, 200, 30, 90, None, 0, 10) == (98, 90, 102, 110)   # east-west
    assert autolabel.ais_box(95, 95, 105, 105, 200, 30, 511, 90, 5, 10) == (98, 90, 102, 110)    # no heading: COG
    assert autolabel.ais_box(95, 95, 105, 105, 200, 30, 511, 90, 0.2, 10) is None               # moored, no direction
    assert autolabel.ais_box(95, 95, 105, 105, 200, float("nan"), 0, None, 0, 10) is None


def test_gap_filter_drops_long_interpolations(monkeypatch, tmp_path):
    fixes = pd.DataFrame([{"mmsi": 1, "lat": 57.5, "lon": 10.5, "sog": 0, "name": "a", "ship_type": "x",
                           "length": 100, "gap_s": 3000}])
    monkeypatch.setattr(autolabel, "ais_at", lambda *a, **k: fixes)
    monkeypatch.setattr(autolabel, "scene_time", lambda tif: pd.Timestamp("2026-07-01"))
    assert autolabel.label_scene(tmp_path / "x.tif", max_gap_s=1200).empty


def tiles(tmp_path, scenes, per=3):
    d = tmp_path / "tiles"
    (d / "images").mkdir(parents=True)
    (d / "labels").mkdir()
    for s in scenes:
        for i in range(per):
            (d / "images" / f"{s}_{i * 1024}_0.png").write_bytes(b"x")
            (d / "labels" / f"{s}_{i * 1024}_0.txt").write_text("0 0.5 0.5 0.1 0.1\n")
    return d


def test_frozen_test_is_the_old_validation_split(tmp_path):
    scenes = [f"S1A_IW_GRDH_{i:02d}_vv" for i in range(20)]
    d = tiles(tmp_path, scenes)
    train.build_dataset(tiles=d, out=tmp_path / "ds", val_frac=0.25, seed=0)
    old = {train.scene_of(p.stem) for p in (tmp_path / "ds" / "val" / "images").glob("*.png")}
    assert retrain.old_val_scenes(set(scenes), 0.25, 0) == old


def test_split_is_by_scene_and_respects_exclusions(tmp_path):
    scenes = [f"S1A_IW_GRDH_{i:02d}_vv" for i in range(12)]
    imgs = sorted((tiles(tmp_path, scenes) / "images").glob("*.png"))
    test, excl = {scenes[0], scenes[1]}, {scenes[0], scenes[2]}
    parts = retrain.split(imgs, test, excl, val_frac=0.25, seed=0)
    retrain.check_no_leak(parts)
    seen = {k: {train.scene_of(p.stem) for p in v} for k, v in parts.items()}
    assert seen["test"] == test                          # excluded test scenes still test
    assert scenes[2] not in seen["train"] | seen["val"]
    bad = {"train": parts["train"], "val": parts["val"], "test": parts["train"][:1]}
    with pytest.raises(AssertionError):
        retrain.check_no_leak(bad)


def test_review_round_trip(tmp_path):
    d = tmp_path / "test"
    (d / "images").mkdir(parents=True)
    (d / "labels").mkdir()
    (d / "images" / "t1.png").write_bytes(b"png")
    (d / "labels" / "t1.txt").write_text("0 0.500000 0.500000 0.100000 0.100000\n")
    preds = {"t1.png": [(0.5, 0.5, 0.1, 0.1), (0.2, 0.2, 0.05, 0.05)]}   # one covered, one new
    review.export(d, tmp_path / "r.zip", preds)
    with zipfile.ZipFile(tmp_path / "r.zip") as z:
        lines = z.read("obj_train_data/t1.txt").decode().strip().split("\n")
    assert [l.split()[0] for l in lines] == ["0", "2"]
    with pytest.raises(ValueError, match="check"):
        review.import_(tmp_path / "r.zip", tmp_path / "verified")
    # the reviewer turns the check box into a vessel; CVAT may reorder class names
    with zipfile.ZipFile(tmp_path / "done.zip", "w") as z:
        z.writestr("obj.names", "check\nvessel\nsts\n")
        z.writestr("obj_train_data/t1.txt", "1 0.5 0.5 0.1 0.1\n1 0.2 0.2 0.05 0.05\n")
        z.writestr("obj_train_data/t1.png", b"png")
    assert review.import_(tmp_path / "done.zip", tmp_path / "verified") == 1
    assert review.read(tmp_path / "verified" / "labels" / "t1.txt")[1][0] == 0
    assert (tmp_path / "verified" / "images" / "t1.png").read_bytes() == b"png"


def test_match_counts_tp_fp_fn():
    gt = [(0, 0, 10, 10), (50, 50, 60, 60)]
    pred = [(1, 1, 10, 10, 0.9), (100, 100, 110, 110, 0.8)]
    assert retrain.match(pred, gt, 0.3) == (1, 1, 1)
