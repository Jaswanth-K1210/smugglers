"""Hand-check test tiles in CVAT, then import them back as the verified test split.

Export writes a CVAT "YOLO 1.1" zip: each tile with its AIS labels (vessel / sts)
plus every model detection that no label covers, as class `check`. In CVAT you
fix boxes, and turn each `check` box into `vessel` (a real unlabelled ship) or
delete it. Import refuses a zip that still has `check` boxes.

    python tools/export_review_set.py export <dataset>/test review.zip --weights best.pt --n 40
    python tools/export_review_set.py import review_done.zip /content/drive/MyDrive/opensts/verified
"""
import argparse
import random
import shutil
import sys
import zipfile
from pathlib import Path

NAMES = ["vessel", "sts", "check"]
CHECK = 2


def iou(a, b):
    """IoU of two (x, y, w, h) normalised boxes."""
    ax0, ay0, ax1, ay1 = a[0] - a[2] / 2, a[1] - a[3] / 2, a[0] + a[2] / 2, a[1] + a[3] / 2
    bx0, by0, bx1, by1 = b[0] - b[2] / 2, b[1] - b[3] / 2, b[0] + b[2] / 2, b[1] + b[3] / 2
    ix, iy = max(0, min(ax1, bx1) - max(ax0, bx0)), max(0, min(ay1, by1) - max(ay0, by0))
    u = a[2] * a[3] + b[2] * b[3] - ix * iy
    return ix * iy / u if u > 0 else 0.0


def read(txt):
    return [(int(l.split()[0]), *map(float, l.split()[1:])) for l in Path(txt).read_text().split("\n") if l.strip()]


def predict(weights, images, conf=0.25):
    """{tile name: [(x, y, w, h), ...]} of vessel detections, normalised."""
    from ultralytics import YOLO
    m, out = YOLO(str(weights)), {}
    for p in images:
        r = m.predict(str(p), conf=conf, verbose=False)[0]
        out[p.name] = [tuple(b.xywhn[0].tolist()) for b in r.boxes if int(b.cls[0]) == 0]
    return out


def export(split_dir, out_zip, preds=None, n=40, seed=0, iou_min=0.3):
    split_dir = Path(split_dir)
    images = sorted((split_dir / "images").glob("*.png"))
    images = sorted(random.Random(seed).sample(images, min(n, len(images))))
    with zipfile.ZipFile(out_zip, "w") as z:
        z.writestr("obj.names", "\n".join(NAMES) + "\n")
        z.writestr("obj.data", f"classes = {len(NAMES)}\nnames = obj.names\ntrain = train.txt\n")
        z.writestr("train.txt", "".join(f"obj_train_data/{p.name}\n" for p in images))
        for p in images:
            labels = read(split_dir / "labels" / f"{p.stem}.txt")
            extra = [(CHECK, *b) for b in (preds or {}).get(p.name, [])
                     if all(iou(b, l[1:]) < iou_min for l in labels)]
            z.write(p.resolve(), f"obj_train_data/{p.name}")
            z.writestr(f"obj_train_data/{p.stem}.txt",
                       "".join(f"{c} {x:.6f} {y:.6f} {w:.6f} {h:.6f}\n" for c, x, y, w, h in labels + extra))
    return [p.name for p in images]


def import_(zip_path, verified_dir):
    verified_dir = Path(verified_dir)
    with zipfile.ZipFile(zip_path) as z:
        names = [l for l in z.read("obj.names").decode().split("\n") if l.strip()]
        txts = [f for f in z.namelist() if f.endswith(".txt") and "obj_train_data/" in f]
        left = [f for f in txts if any(names[int(l.split()[0])] == "check"
                                       for l in z.read(f).decode().split("\n") if l.strip())]
        if left:
            raise ValueError(f"{len(left)} tile(s) still have 'check' boxes, e.g. {left[0]}")
        for kind in ("images", "labels"):
            (verified_dir / kind).mkdir(parents=True, exist_ok=True)
        for f in txts:
            stem = Path(f).stem
            lines = [l for l in z.read(f).decode().split("\n") if l.strip()]
            # write by our class order, whatever order CVAT exported the names in
            out = [f"{NAMES.index(names[int(l.split()[0])])} {' '.join(l.split()[1:])}" for l in lines]
            (verified_dir / "labels" / f"{stem}.txt").write_text("\n".join(out) + "\n")
            img = next(n for n in z.namelist() if n.startswith("obj_train_data/") and Path(n).stem == stem
                       and not n.endswith(".txt"))
            with z.open(img) as src, open(verified_dir / "images" / Path(img).name, "wb") as dst:
                shutil.copyfileobj(src, dst)
    return len(txts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["export", "import"])
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--weights")
    ap.add_argument("--n", type=int, default=40)
    a = ap.parse_args()
    if a.cmd == "export":
        imgs = sorted((Path(a.src) / "images").glob("*.png"))
        names = export(a.src, a.dst, predict(a.weights, imgs) if a.weights else None, n=a.n)
        print(f"{len(names)} tiles -> {a.dst}")
    else:
        print(f"{import_(a.src, a.dst)} verified tiles -> {a.dst}")
    sys.exit(0)
