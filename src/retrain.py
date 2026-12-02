"""T-1: retrain the vessel detector against a frozen, scene-level test split.

Settings live in configs/retrain.yaml; colab/t-1_retrain.ipynb drives it:

    cfg = retrain.load("configs/retrain.yaml")
    plan = retrain.Plan(cfg)            # freezes the test split, finds tiles
    retrain.run_grid(plan)              # E0..E7, resumable, results to Drive

The test set is the 20 scenes / 55 tiles that §6b reported on (they were also
its validation set, so its numbers were slightly optimistic). Here they are
test only: validation is re-drawn from the training scenes, and every
"keep the best setting" decision is made on validation, never on test.
"""
import json
import os
import random
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from src.model_select import partition
from src.train import NAMES, scene_of

REGIONS = ("skagen", "oman", "laconia")


def load(path):
    return yaml.safe_load(Path(path).read_text())


# ---------- split ----------------------------------------------------------

def old_val_scenes(scenes, frac, seed):
    """The scenes train.build_dataset held out (same sorted list, same rng call)."""
    scenes = sorted(scenes)
    return set(random.Random(seed).sample(scenes, max(1, round(len(scenes) * frac))))


def split(images, test_scenes, exclude, val_frac, seed):
    """Scene-level train/val/test; `exclude` scenes never enter train or val."""
    keep = [p for p in images if scene_of(p.stem) in test_scenes or scene_of(p.stem) not in exclude]
    return partition(keep, test_scenes, val_frac=val_frac, seed=seed)


def check_no_leak(parts):
    s = {k: {scene_of(Path(p).stem) for p in v} for k, v in parts.items()}
    bad = (s["train"] & s["test"]) | (s["val"] & s["test"]) | (s["train"] & s["val"])
    assert not bad, f"scenes in two splits: {sorted(bad)[:5]}"


# ---------- labels and channels --------------------------------------------

def rot90_lines(lines, k):
    """YOLO label lines after np.rot90(img, k) (counter-clockwise quarter turns)."""
    out = []
    for ln in lines:
        c, x, y, w, h = ln.split()
        x, y, w, h = map(float, (x, y, w, h))
        for _ in range(k % 4):
            x, y, w, h = y, 1 - x, h, w
        out.append(f"{c} {x:.6f} {y:.6f} {w:.6f} {h:.6f}")
    return out


def three_channel(vv, vh, ch):
    """uint8 HxWx3: VV dB, VH dB, VV-VH dB, each clipped to fixed config ranges.

    dB of uncalibrated GRD DN (20 log10 DN): fixed clips keep one scale for every
    scene, unlike the per-tile percentile stretch of the 1-channel tiles.
    """
    db = lambda a: 20 * np.log10(np.maximum(a.astype("float32"), 1))
    v, h = db(vv), db(vh)
    s = lambda x, lo, hi: np.clip((x - lo) / (hi - lo) * 255, 0, 255)
    img = np.dstack([s(v, *ch["vv_db"]), s(h, *ch["vh_db"]), s(v - h, *ch["ratio_db"])]).astype("uint8")
    img[vv == 0] = 0                                   # off-swath stays black
    return img


def stretch(img):
    """The 1-channel tile stretch of autolabel.tile_scene (p1-p99 of valid pixels)."""
    v = img[img > 0]
    lo, hi = np.percentile(v, [1, 99]) if v.size else (0, 1)
    return np.clip((img.astype("float32") - lo) / max(hi - lo, 1) * 255, 0, 255).astype("uint8")


# ---------- scenes ---------------------------------------------------------

def items_by_id(ids):
    import requests
    from src import plan
    r = requests.post(f"{plan.STAC}/search", timeout=90,
                      json={"collections": ["sentinel-1-grd"], "ids": list(ids), "limit": len(ids)})
    r.raise_for_status()
    return {f["id"]: f for f in r.json()["features"]}


def region_box(region):
    from src import config, hunt
    return config.bbox() if region == "skagen" else hunt.REGIONS[region]


def vh_like(vv_tif, item, out):
    """VH warped onto the exact grid of an existing VV GeoTIFF."""
    import rasterio
    from rasterio.vrt import WarpedVRT
    from rasterio.enums import Resampling
    from src import fetch_s1
    out = Path(out)
    if out.exists():
        return out
    with rasterio.open(vv_tif) as ref, rasterio.open(fetch_s1.sign(item["assets"]["vh"]["href"])) as src:
        with WarpedVRT(src, crs=ref.crs, transform=ref.transform, width=ref.width, height=ref.height,
                       resampling=Resampling.bilinear) as vrt:
            data = vrt.read(1)
        prof = ref.profile | {"compress": "deflate"}
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", **prof) as dst:
        dst.write(data, 1)
    return out


# ---------- plan: tiles per setting -----------------------------------------

class Plan:
    """Freezes the test split and builds (cached) datasets for each setting."""

    def __init__(self, cfg):
        self.cfg, P = cfg, cfg["paths"]
        self.root = Path(P["root"])
        self.root.mkdir(parents=True, exist_ok=True)
        self.base = Path(P["tiles_multi"])
        imgs = [p for p in sorted((self.base / "images").glob("*.png"))
                if (self.base / "labels" / f"{p.stem}.txt").exists()]
        self.base_images = imgs
        self.test_scenes = old_val_scenes({scene_of(p.stem) for p in imgs},
                                          cfg["split"]["old_val_frac"], cfg["seed"])
        n_test = sum(scene_of(p.stem) in self.test_scenes for p in imgs)
        if n_test != cfg["split"]["expect_test_tiles"]:
            raise RuntimeError(f"re-drawn test split has {n_test} tiles, §6b had "
                               f"{cfg['split']['expect_test_tiles']}: the tile folder changed, stop")
        self.hunted = {r: set(pd.read_csv(Path(P["old_root"]) / f"hunt_{r}" / "all_checked.csv").scene)
                       for r in ("oman", "laconia")}
        self.exclude = set(self.test_scenes)
        for f in cfg["split"].get("exclude_scene_files", []):
            if Path(f).exists():
                self.exclude |= {f"{i}_vv" for i in pd.read_csv(f).item_id}
        (self.root / "frozen_test_scenes.json").write_text(json.dumps(sorted(self.test_scenes), indent=1))

    def region(self, scene):
        for r, s in self.hunted.items():
            if scene in s:
                return r
        return "skagen"

    # -- tile sources --
    def clean_skagen(self):
        """E1: non-test Skagen scenes relabelled with AIS-sized boxes and the gap filter."""
        out = self.root / "tiles_clean"
        if (out / "DONE").exists():
            return out
        from src import autolabel, fetch_s1
        scenes = sorted({scene_of(p.stem) for p in self.base_images
                         if self.region(scene_of(p.stem)) == "skagen"} - self.exclude)
        items = items_by_id([s.removesuffix("_vv") for s in scenes])
        ev = autolabel.LABELS / "sts_events_7d_at_sea.csv"
        events = pd.read_csv(ev, parse_dates=["start", "end"]) if ev.exists() else None
        L = self.cfg["labels"]
        for s in scenes:
            try:
                tif = fetch_s1.fetch(items[s.removesuffix("_vv")], box=region_box("skagen"),
                                     out_dir=self.root / "scenes")
                b = autolabel.label_scene(tif, events, box=region_box("skagen"),
                                          use_ais_box=L["ais_box"], max_gap_s=L["max_gap_s"])
                if len(b):
                    autolabel.tile_scene(tif, b, out_dir=out)
            except Exception as e:
                print(f"   {s[:40]} relabel skipped: {type(e).__name__}: {e}")
        (out / "DONE").touch()
        return out

    def scaled(self, clean):
        """E2: extra Skagen dates (DMA AIS) and all Oman/Laconia hunt scenes, never test."""
        out = self.root / f"tiles_scaled{'_clean' if clean else ''}"
        if (out / "DONE").exists():
            return out
        from src import autolabel, pseudo
        S, L = self.cfg["scaling"], self.cfg["labels"]
        kw = {"use_ais_box": L["ais_box"], "max_gap_s": L["max_gap_s"]} if clean else {}
        sk = S["skagen"]
        autolabel.label_many(sk["start"], sk["end"], box=region_box("skagen"), max_scenes=sk["max_scenes"],
                             out_dir=out, exclude={s.removesuffix("_vv") for s in self.exclude}, **kw)
        for r in ("oman", "laconia"):
            pseudo.build(regions=(r,), root=Path(self.cfg["paths"]["old_root"]), out_dir=out,
                         max_tiles=S[r]["max_tiles"], exclude=self.exclude)
        (out / "DONE").touch()
        return out

    def three_ch(self, images):
        """E3: a 3-channel copy of each tile, from VV and VH of its scene."""
        import rasterio
        from PIL import Image
        from src import fetch_s1
        out = self.root / "tiles_3ch" / "images"
        out.mkdir(parents=True, exist_ok=True)
        todo = [p for p in images if not (out / p.name).exists()]
        by_scene = {}
        for p in todo:
            by_scene.setdefault(scene_of(p.stem), []).append(p)
        items = items_by_id([s.removesuffix("_vv") for s in by_scene]) if by_scene else {}
        for s, ps in by_scene.items():
            try:
                it = items[s.removesuffix("_vv")]
                vv = fetch_s1.fetch(it, box=region_box(self.region(s)), out_dir=self.root / "scenes")
                vh = vh_like(vv, it, self.root / "scenes" / f"{s.removesuffix('_vv')}_vh.tif")
                with rasterio.open(vv) as a, rasterio.open(vh) as b:
                    for p in ps:
                        top, left = map(int, p.stem.rsplit("_", 2)[1:])
                        w = rasterio.windows.Window(left, top, 1024, 1024)
                        v = a.read(1, window=w)
                        # the re-fetched VV must be the grid the tile was cut from
                        old = np.asarray(Image.open(p))
                        old = old if old.ndim == 2 else old[..., 0]
                        if np.corrcoef(stretch(v).ravel(), old.ravel())[0, 1] < 0.95:
                            raise RuntimeError(f"{p.name}: re-fetched VV does not match the tile")
                        Image.fromarray(three_channel(v, b.read(1, window=w), self.cfg["channels"])).save(out / p.name)
            except Exception as e:
                print(f"   {s[:40]} 3-channel skipped: {type(e).__name__}: {e}")
        return out

    def dataset(self, st):
        """YOLO dataset for one setting (labels, data, channels). Cached by name."""
        rot = self.cfg["train"]["aug"][st["aug"]]["rot90_copies"]
        key = f"ds_{st['labels']}_{st['data']}_{st['channels']}{'_rot90' if rot else ''}"
        # local disk: Drive cannot hold symlinks and is slow to train from; rebuilt in
        # seconds after a disconnect, while tile sources and runs stay on Drive
        out = Path(self.cfg["paths"]["datasets"]) / key
        if (out / "data.yaml").exists():
            return out / "data.yaml"
        clean = st["labels"] == "clean"
        srcs = []                                      # (image path, label path)
        cleaned = self.clean_skagen() if clean else None
        cleaned_scenes = {scene_of(p.stem) for p in (cleaned / "images").glob("*.png")} if clean else set()
        for p in self.base_images:
            s = scene_of(p.stem)
            if clean and s in cleaned_scenes and s not in self.test_scenes:
                continue                               # replaced by the cleaned version
            srcs.append((p, self.base / "labels" / f"{p.stem}.txt"))
        extra = [cleaned] if clean else []
        if st["data"] == "scaled":
            extra.append(self.scaled(clean))
        names = {p.name for p, _ in srcs}
        for d in extra:
            for p in sorted((d / "images").glob("*.png")):
                if p.name not in names and (d / "labels" / f"{p.stem}.txt").exists():
                    srcs.append((p, d / "labels" / f"{p.stem}.txt"))
                    names.add(p.name)
        imgs = [p for p, _ in srcs]
        lab = {p: l for p, l in srcs}
        parts = split(imgs, self.test_scenes, self.exclude, self.cfg["split"]["val_frac"], self.cfg["seed"])
        check_no_leak(parts)
        if st["channels"] == "vvvh":
            ch = self.three_ch(imgs)
            swap = lambda p: ch / p.name
            parts = {k: [p for p in v if swap(p).exists()] for k, v in parts.items()}
        else:
            swap = lambda p: p
        from PIL import Image
        for split_name, ps in parts.items():
            (out / split_name / "images").mkdir(parents=True, exist_ok=True)
            (out / split_name / "labels").mkdir(parents=True, exist_ok=True)
            for p in ps:
                lines = lab[p].read_text().split("\n")
                lines = [ln for ln in lines if ln.strip()]
                dst = out / split_name / "images" / p.name
                if not dst.exists():
                    shutil.copy(swap(p), dst)
                (out / split_name / "labels" / f"{p.stem}.txt").write_text("\n".join(lines) + "\n")
                if split_name == "train" and rot:
                    img = np.asarray(Image.open(swap(p)))
                    for k in (1, 2, 3):
                        Image.fromarray(np.ascontiguousarray(np.rot90(img, k))).save(
                            out / "train" / "images" / f"{p.stem}_r{k}.png")
                        (out / "train" / "labels" / f"{p.stem}_r{k}.txt").write_text(
                            "\n".join(rot90_lines(lines, k)) + "\n")
        (out / "data.yaml").write_text(yaml.safe_dump({
            "path": str(out), "train": "train/images", "val": "val/images", "test": "test/images",
            "names": {i: n for i, n in enumerate(NAMES)}}))
        (out / "scenes.json").write_text(json.dumps(
            {k: sorted({scene_of(p.stem) for p in v}) for k, v in parts.items()}, indent=1))
        print(key, {k: len(v) for k, v in parts.items()}, "tiles (train before rot90 copies)")
        return out / "data.yaml"


# ---------- train / evaluate -----------------------------------------------

def model_name(st):
    return f"yolo26{st['size']}-p2.yaml" if st["p2"] else f"yolo26{st['size']}.pt"


def train_one(st, data_yaml, run_dir, cfg):
    """Train, or resume from last.pt after a disconnect; DONE marks a finished run."""
    from ultralytics import YOLO
    run_dir = Path(run_dir)
    best, last = run_dir / "weights" / "best.pt", run_dir / "weights" / "last.pt"
    if (run_dir / "DONE").exists():
        return best
    T = cfg["train"]
    if last.exists():
        YOLO(str(last)).train(resume=True)
    else:
        m = YOLO(model_name(st))
        if st["p2"]:                                   # P2 ships as a yaml only: start from n/s/m weights
            m = m.load(f"yolo26{st['size']}.pt")
        if st.get("init"):                             # E7: start from the xView3-pretrained weights
            m = m.load(st["init"])
        m.train(data=str(data_yaml), epochs=T["epochs"], imgsz=st["imgsz"], batch=T["batch"],
                patience=T["patience"], seed=cfg["seed"], deterministic=True,
                project=str(run_dir.parent), name=run_dir.name, exist_ok=True, plots=False,
                **T["aug"][st["aug"]]["args"])
    (run_dir / "DONE").touch()
    return best


def scores(weights, data_yaml, split_name, imgsz):
    """Vessel-class mAP50, mAP50-95, P, R on one split."""
    from ultralytics import YOLO
    r = YOLO(str(weights)).val(data=str(data_yaml), split=split_name, imgsz=imgsz, batch=8,
                               plots=False, verbose=False)
    idx = list(r.box.ap_class_index)
    if 0 not in idx:
        return {"mAP50": None, "mAP50_95": None, "precision": None, "recall": None}
    p, rec, ap50, ap = r.box.class_result(idx.index(0))
    return {"mAP50": round(float(ap50), 3), "mAP50_95": round(float(ap), 3),
            "precision": round(float(p), 3), "recall": round(float(rec), 3)}


def per_region(plan, weights, data_yaml, imgsz, split_name="test"):
    """Scores overall and per region, on subsets of one split."""
    d = Path(data_yaml).parent
    rows = {"all": scores(weights, data_yaml, split_name, imgsz)}
    imgs = sorted((d / split_name / "images").glob("*.png"))
    for r in REGIONS:
        sub = [p for p in imgs if plan.region(scene_of(p.stem)) == r]
        if not sub:
            continue
        s = d / f"sub_{split_name}_{r}"
        shutil.rmtree(s, ignore_errors=True)
        for kind in ("images", "labels"):
            (s / kind).mkdir(parents=True)
        for p in sub:
            shutil.copy(p, s / "images" / p.name)
            shutil.copy(d / split_name / "labels" / f"{p.stem}.txt", s / "labels" / f"{p.stem}.txt")
        y = s / "data.yaml"
        y.write_text(yaml.safe_dump({"path": str(s), "train": "images", "val": "images",
                                     "names": {i: n for i, n in enumerate(NAMES)}}))
        rows[r] = scores(weights, y, "val", imgsz) | {"tiles": len(sub)}
    return rows


def verified_yaml(plan, channels):
    """data.yaml for the hand-checked test tiles, if tools/export_review_set.py imported any."""
    v = Path(plan.cfg["paths"]["verified"])
    if not (v / "images").exists() or not any((v / "images").glob("*.png")):
        return None
    if channels == "vvvh":
        ch = plan.three_ch(sorted((v / "images").glob("*.png")))
        d = v.parent / "verified_3ch"
        for kind in ("images", "labels"):
            (d / kind).mkdir(parents=True, exist_ok=True)
        for p in (v / "images").glob("*.png"):
            if (ch / p.name).exists() and not (d / "images" / p.name).exists():
                shutil.copy(ch / p.name, d / "images" / p.name)
                shutil.copy(v / "labels" / f"{p.stem}.txt", d / "labels" / f"{p.stem}.txt")
        v = d
    y = v / "data.yaml"
    y.write_text(yaml.safe_dump({"path": str(v), "train": "images", "val": "images",
                                 "names": {i: n for i, n in enumerate(NAMES)}}))
    return y


def provenance(cfg):
    import ultralytics
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        commit = None
    return {"git_commit": commit, "ultralytics": ultralytics.__version__, "config": cfg}


def run_grid(plan, only=None):
    """E0..E7 in order; each step starts from the best validation setting so far.

    Results append to <root>/retrain_results.json/.csv; finished experiments are
    read back, not retrained, so the cell can be re-run after a disconnect.
    """
    cfg, root = plan.cfg, plan.root
    out_json = root / "retrain_results.json"
    done = json.loads(out_json.read_text()) if out_json.exists() else {"runs": []}
    done.update(provenance(cfg))
    finished = {r["id"]: r for r in done["runs"]}
    best = {"size": "n", "p2": False, "labels": "auto", "data": "base", "channels": "vv",
            "imgsz": cfg["train"]["imgsz"], "aug": "old"}
    best_val = -1.0
    for exp in cfg["experiments"]:
        if only and exp["id"] not in only:
            continue
        st = dict(best)
        for k in ("size", "p2", "imgsz", "channels", "aug"):
            if k in exp:
                st[k] = exp[k]
        if exp.get("labels"):
            st["labels"] = exp["labels"]
        if exp.get("data"):
            st["data"] = exp["data"]
        if exp.get("xview3"):
            xy = Path(cfg["paths"]["xview3_yolo"]) / "data.yaml"
            if not xy.exists():
                print(f"{exp['id']}: skipped, no xView3 YOLO data at {xy}")
                continue
            if st["channels"] != "vv":
                print(f"{exp['id']}: skipped, xView3 pretraining here is VV-only")
                continue
            pre = train_one({**st}, xy, root / "runs" / f"{exp['id']}_xview3_pretrain", cfg)
            st["init"] = str(pre)
        if exp["id"] in finished:
            row = finished[exp["id"]]
        else:
            try:
                data = plan.dataset(st)
                w = train_one(st, data, root / "runs" / exp["id"], cfg)
                row = {"id": exp["id"], "note": exp["note"], "setting": st, "weights": str(w),
                       "val": scores(w, data, "val", st["imgsz"]),
                       "test_auto": per_region(plan, w, data, st["imgsz"]),
                       "scenes": json.loads((Path(data).parent / "scenes.json").read_text())}
                vy = verified_yaml(plan, st["channels"])
                row["test_verified"] = scores(w, vy, "val", st["imgsz"]) if vy else None
            except Exception as e:                     # one failed experiment must not lose the rest
                row = {"id": exp["id"], "note": exp["note"], "setting": st,
                       "error": f"{type(e).__name__}: {e}"}
            done["runs"] = [r for r in done["runs"] if r["id"] != exp["id"]] + [row]
            out_json.write_text(json.dumps(done, indent=1, default=str))
            write_csv(done, root / "retrain_results.csv")
        v = (row.get("val") or {}).get("mAP50")
        if v is not None and v > best_val:
            best_val, best = v, {k: row["setting"][k] for k in best}
            done["best"] = {"id": row["id"], "weights": row["weights"], "val_mAP50": v}
            out_json.write_text(json.dumps(done, indent=1, default=str))
        print(f"{exp['id']} {exp['note']}: val {v}  test {(row.get('test_auto') or {}).get('all')}")
    return done


def write_csv(done, path):
    rows = []
    for r in done["runs"]:
        for region, s in (r.get("test_auto") or {}).items():
            rows.append({"id": r["id"], "note": r["note"], "split": "test_auto", "region": region,
                         **{k: s.get(k) for k in ("mAP50", "mAP50_95", "precision", "recall")}})
        if r.get("test_verified"):
            rows.append({"id": r["id"], "note": r["note"], "split": "test_verified", "region": "all",
                         **r["test_verified"]})
        if r.get("error"):
            rows.append({"id": r["id"], "note": r["note"], "split": "error", "region": r["error"]})
    pd.DataFrame(rows).to_csv(path, index=False)


# ---------- sliced inference (SAHI) on full test scenes ---------------------

def match(pred, gt, iou_min):
    """Greedy one-to-one matching of xyxy boxes; returns (tp, fp, fn)."""
    def iou(a, b):
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - ix * iy
        return ix * iy / u if u > 0 else 0.0
    used, tp = set(), 0
    for p in sorted(pred, key=lambda p: -p[4]):
        cand = [(iou(p, g), j) for j, g in enumerate(gt) if j not in used]
        if cand:
            v, j = max(cand)
            if v >= iou_min:
                used.add(j)
                tp += 1
    return tp, len(pred) - tp, len(gt) - tp


def sliced_eval(plan, weights, data_yaml, channels):
    """SAHI over the region of each test scene that its test tiles cover.

    Scored only inside test-tile footprints (ships outside are unlabelled), vessel
    class, P/R at IoU >= cfg.sliced.iou_match. 1-channel input is stretched over the
    whole crop, not per tile, so it is an approximation of the training input.
    """
    import rasterio
    from sahi import AutoDetectionModel
    from sahi.predict import get_sliced_prediction
    from src import fetch_s1
    S = plan.cfg["sliced"]
    d = Path(data_yaml).parent
    model = AutoDetectionModel.from_pretrained(model_type="ultralytics", model_path=str(weights),
                                               confidence_threshold=S["conf"], device="cuda:0")
    tiles = sorted((d / "test" / "images").glob("*.png"))
    by_scene = {}
    for p in tiles:
        by_scene.setdefault(scene_of(p.stem), []).append(p)
    items = items_by_id([s.removesuffix("_vv") for s in by_scene])
    tot = {"tp": 0, "fp": 0, "fn": 0}
    for s, ps in by_scene.items():
        it = items[s.removesuffix("_vv")]
        vv_tif = fetch_s1.fetch(it, box=region_box(plan.region(s)), out_dir=plan.root / "scenes")
        offs = [tuple(map(int, p.stem.rsplit("_", 2)[1:])) for p in ps]
        r0, c0 = min(o[0] for o in offs), min(o[1] for o in offs)
        r1, c1 = max(o[0] for o in offs) + 1024, max(o[1] for o in offs) + 1024
        win = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
        with rasterio.open(vv_tif) as a:
            vv = a.read(1, window=win)
        if channels == "vvvh":
            vh_tif = vh_like(vv_tif, it, plan.root / "scenes" / f"{s.removesuffix('_vv')}_vh.tif")
            with rasterio.open(vh_tif) as b:
                img = three_channel(vv, b.read(1, window=win), plan.cfg["channels"])
        else:
            img = np.repeat(stretch(vv)[:, :, None], 3, axis=2)
        res = get_sliced_prediction(img, model, slice_height=S["slice"], slice_width=S["slice"],
                                    overlap_height_ratio=S["overlap"], overlap_width_ratio=S["overlap"],
                                    verbose=0)
        pred = [(*o.bbox.to_xyxy(), o.score.value) for o in res.object_prediction_list if o.category.id == 0]
        for p, (top, left) in zip(ps, offs):
            x0, y0 = left - c0, top - r0
            inside = [q for q in pred if x0 <= (q[0] + q[2]) / 2 < x0 + 1024 and y0 <= (q[1] + q[3]) / 2 < y0 + 1024]
            gt = []
            for ln in (d / "test" / "labels" / f"{p.stem}.txt").read_text().split("\n"):
                if ln.strip() and ln.split()[0] == "0":
                    _, x, y, w, h = map(float, ln.split())
                    gt.append((x0 + (x - w / 2) * 1024, y0 + (y - h / 2) * 1024,
                               x0 + (x + w / 2) * 1024, y0 + (y + h / 2) * 1024))
            tp, fp, fn = match(inside, gt, S["iou_match"])
            tot["tp"] += tp; tot["fp"] += fp; tot["fn"] += fn
    P = tot["tp"] / max(tot["tp"] + tot["fp"], 1)
    R = tot["tp"] / max(tot["tp"] + tot["fn"], 1)
    return tot | {"precision": round(P, 3), "recall": round(R, 3), "scenes": len(by_scene),
                  "iou_match": S["iou_match"], "conf": S["conf"]}


def plan_printout(cfg):
    """Experiment list with a rough A100 time each (epochs x minutes per epoch)."""
    E, m = cfg["train"]["epochs"], cfg["minutes_per_epoch_a100"]
    rows = []
    for e in cfg["experiments"]:
        size = e.get("size", "n")
        t = E * m[f"yolo26{size}"] * (4 if e.get("aug", "sar") == "sar" else 1)
        t *= 2 if e.get("data") == "scaled" else 1
        t *= (1280 / 1024) ** 2 if e.get("imgsz") == 1280 else 1
        t *= 1.5 if e.get("p2") else 1
        rows.append({"id": e["id"], "note": e["note"], "approx_min": round(t)})
    return pd.DataFrame(rows)
