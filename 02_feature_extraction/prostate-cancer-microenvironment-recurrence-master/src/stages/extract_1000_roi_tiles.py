"""Extract flat 1000 px tiles only in 224-patch cancer-positive regions.

Coordinates in the cancer CSV and output tile index are level-0 WSI pixels.
The input WSI is assumed to be scanned/resampled at 20x. Slide IDs are generic.
"""
from __future__ import annotations

import argparse
import csv
import re
from collections import defaultdict
from pathlib import Path

import openslide
from PIL import Image

IMAGE_EXTS = {".svs", ".ndpi", ".tif", ".tiff"}
COORD_RE = re.compile(r"^(?P<slide>.+)_(?P<x>\d+)_(?P<y>\d+)(?:_[^_]*)?$")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wsi-dir", required=True, type=Path)
    ap.add_argument("--predictions", required=True, type=Path,
                    help="224-patch classifier CSV with filename and probability_class0 columns")
    ap.add_argument("--output-dir", required=True, type=Path)
    ap.add_argument("--tile-index", required=True, type=Path)
    ap.add_argument("--cancer-threshold", type=float, default=0.5)
    ap.add_argument("--tile-size", type=int, default=1000)
    ap.add_argument("--stride", type=int, default=1000)
    ap.add_argument("--patch-size", type=int, default=224)
    ap.add_argument("--assumed-magnification", type=float, default=20.0)
    args = ap.parse_args()
    if args.tile_size != 1000:
        raise ValueError("The supplied UNI compartment checkpoint expects 1000 x 1000 input tiles")
    if args.stride != args.tile_size:
        raise ValueError("ROI tiles must be non-overlapping (stride must equal tile size) for the current overlap mapper")
    if args.stride < 1 or args.patch_size < 1:
        raise ValueError("stride and patch-size must be positive")

    slides = {}
    for p in args.wsi_dir.iterdir():
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            if p.stem in slides:
                raise ValueError(f"Duplicate WSI stem {p.stem!r}; slide IDs must be unique")
            slides[p.stem] = p
    if not slides:
        raise FileNotFoundError(f"No supported WSIs found in {args.wsi_dir}")

    # Cancer-patch origins select a deterministic grid of 1000 px ROI tiles.
    selected = defaultdict(set)
    with args.predictions.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = Path(row["filename"]).stem
            match = COORD_RE.match(name)
            if not match:
                raise ValueError(f"Cannot parse slide/x/y from patch filename {row['filename']!r}")
            probability = float(row["probability_class0"])
            if probability < args.cancer_threshold:
                continue
            slide_id = match.group("slide")
            if slide_id not in slides:
                raise KeyError(f"Prediction references slide {slide_id!r}, absent from WSI directory")
            x, y = int(match.group("x")), int(match.group("y"))
            # Select every grid tile touched by this cancer patch, including edge crossings.
            x0 = (x // args.stride) * args.stride
            y0 = (y // args.stride) * args.stride
            for tx in range(x0, x + args.patch_size, args.stride):
                for ty in range(y0, y + args.patch_size, args.stride):
                    selected[slide_id].add((tx, ty))

    args.output_dir.mkdir(parents=True, exist_ok=True)
    args.tile_index.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for slide_id, coords in sorted(selected.items()):
        slide = openslide.OpenSlide(str(slides[slide_id]))
        slide_width, slide_height = slide.dimensions
        reported = slide.properties.get(openslide.PROPERTY_NAME_OBJECTIVE_POWER)
        if reported:
            found = re.search(r"\d+(?:\.\d+)?", str(reported))
            if found and abs(float(found.group()) - args.assumed_magnification) > 1:
                raise ValueError(f"{slide_id}: objective power {reported} does not match assumed "
                                 f"{args.assumed_magnification}x")
        for x, y in sorted(coords, key=lambda q: (q[1], q[0])):
            rgba = slide.read_region((x, y), 0, (args.tile_size, args.tile_size))
            # Composite edge transparency onto white, preserving the 1 level-0 px : 1 tile px map.
            tile = Image.new("RGB", rgba.size, "white")
            tile.paste(rgba.convert("RGB"), mask=rgba.getchannel("A"))
            name = f"{slide_id}_x{x}_y{y}.png"
            out = args.output_dir / name
            tile.save(out)
            rows.append({"slide_id": slide_id, "tile_name": name, "x": x, "y": y,
                         "tile_size_px": args.tile_size, "level": 0,
                         "slide_width": slide_width, "slide_height": slide_height,
                         "assumed_magnification": args.assumed_magnification,
                         "wsi_path": str(slides[slide_id]), "tile_path": str(out)})
        slide.close()
    with args.tile_index.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else
                                ["slide_id", "tile_name", "x", "y", "tile_size_px", "level",
                                 "slide_width", "slide_height", "assumed_magnification", "wsi_path", "tile_path"])
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} ROI tile(s) from {sum(map(len, selected.values()))} selected coordinates")


if __name__ == "__main__":
    main()
