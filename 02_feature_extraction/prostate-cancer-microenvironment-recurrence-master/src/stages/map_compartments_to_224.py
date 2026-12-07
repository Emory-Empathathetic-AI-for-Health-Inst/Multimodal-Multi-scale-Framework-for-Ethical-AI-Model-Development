"""Map 1000 px binary gland masks onto cancer-positive 224 px patches."""
from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path

import numpy as np
from PIL import Image

NAME_RE = re.compile(r"^(?P<slide>.+)_(?P<x>\d+)_(?P<y>\d+)(?:_[^_]*)?$")


def read_rows(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--predictions", required=True, type=Path)
    ap.add_argument("--tile-index", required=True, type=Path)
    ap.add_argument("--mask-summary", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--cancer-threshold", type=float, default=0.5)
    ap.add_argument("--compartment-threshold", type=float, default=0.8)
    ap.add_argument("--patch-size", type=int, default=224)
    args = ap.parse_args()

    tile_rows = read_rows(args.tile_index)
    mask_rows = {r["tile_name"]: r for r in read_rows(args.mask_summary)}
    tiles_by_slide = {}
    for row in tile_rows:
        if row["tile_name"] not in mask_rows:
            continue
        row["mask"] = np.asarray(Image.open(mask_rows[row["tile_name"]]["mask_path"]).convert("L")) >= 128
        row["x"], row["y"] = int(row["x"]), int(row["y"])
        row["size"] = int(row["tile_size_px"])
        tiles_by_slide.setdefault(row["slide_id"], []).append(row)

    output_rows = []
    for patch in read_rows(args.predictions):
        prob = float(patch["probability_class0"])
        if prob < args.cancer_threshold:
            continue
        name = Path(patch["filename"]).stem
        match = NAME_RE.match(name)
        if not match:
            raise ValueError(f"Cannot parse slide/x/y from {patch['filename']!r}")
        slide_id, x, y = match.group("slide"), int(match.group("x")), int(match.group("y"))
        gland_pixels = covered_pixels = 0
        for tile in tiles_by_slide.get(slide_id, []):
            tx, ty, size = tile["x"], tile["y"], tile["size"]
            left, top = max(x, tx), max(y, ty)
            valid_right = min(tx + size, int(tile["slide_width"]))
            valid_bottom = min(ty + size, int(tile["slide_height"]))
            right, bottom = min(x + args.patch_size, valid_right), min(y + args.patch_size, valid_bottom)
            if left >= right or top >= bottom:
                continue
            # 20x contract: one model mask pixel maps to one level-0 WSI pixel.
            crop = tile["mask"][top - ty:bottom - ty, left - tx:right - tx]
            covered_pixels += int(crop.size)
            gland_pixels += int(crop.sum())
        patch_area = args.patch_size * args.patch_size
        coverage = covered_pixels / patch_area
        gland_fraction = gland_pixels / patch_area
        stroma_fraction = max(0.0, (covered_pixels - gland_pixels) / patch_area)
        if coverage < args.compartment_threshold:
            label = "unassigned"
        elif gland_fraction >= args.compartment_threshold:
            label = "gland"
        elif stroma_fraction >= args.compartment_threshold:
            label = "stroma"
        else:
            label = "mixed"
        output_rows.append({"slide_id": slide_id, "filename": patch["filename"], "x": x, "y": y,
                            "cancer_probability": prob, "coverage_fraction": coverage,
                            "gland_fraction": gland_fraction, "stroma_fraction": stroma_fraction,
                            "compartment_label": label})

    args.output.parent.mkdir(parents=True, exist_ok=True)
    fields = ["slide_id", "filename", "x", "y", "cancer_probability", "coverage_fraction",
              "gland_fraction", "stroma_fraction", "compartment_label"]
    with args.output.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(output_rows)
    print(f"Wrote compartment labels for {len(output_rows)} cancer-positive 224 patches")


if __name__ == "__main__":
    main()
