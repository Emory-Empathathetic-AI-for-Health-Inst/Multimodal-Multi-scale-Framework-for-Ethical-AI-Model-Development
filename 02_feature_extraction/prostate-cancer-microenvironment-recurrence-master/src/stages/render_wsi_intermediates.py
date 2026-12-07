"""Render per-WSI low-resolution overlays and Aperio XML annotations."""
from __future__ import annotations

import argparse
import csv
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np
import openslide
import pandas as pd
from PIL import Image, ImageDraw

NAME_RE = re.compile(r"^(?P<slide>.+)_(?P<x>\d+)_(?P<y>\d+)(?:_[^_]*)?$")
WSI_EXTS = {".svs", ".ndpi", ".tif", ".tiff"}


def aperio_color(rgb):
    r, g, b = rgb
    return str(int(r + (g << 8) + (b << 16)))


def write_xml(path, groups):
    root = ET.Element("Annotations")
    for ann_id, (name, rgb, polygons) in enumerate(groups, 1):
        if not polygons:
            continue
        ann = ET.SubElement(root, "Annotation", {"Id": str(ann_id), "Name": name,
            "ReadOnly": "0", "NameReadOnly": "0", "LineColorReadOnly": "0",
            "Incremental": "0", "Type": "4", "LineColor": aperio_color(rgb),
            "Visible": "1", "Selected": "0", "MarkupImagePath": "", "MacroName": ""})
        attrs = ET.SubElement(ann, "Attributes")
        ET.SubElement(attrs, "Attribute", {"Name": "", "Id": "0", "Value": ""})
        regions = ET.SubElement(ET.SubElement(ann, "Regions"), "RegionAttributeHeaders")
        for ident, label in [(9999, "Region"), (9997, "Length"), (9996, "Area"), (9998, "Text")]:
            ET.SubElement(regions, "AttributeHeader", {"Id": str(ident), "Name": label, "ColumnWidth": "-1"})
        region_id = 1
        for pts in polygons:
            if len(pts) < 3:
                continue
            reg = ET.SubElement(ann.find("Regions"), "Region", {"Id": str(region_id), "Type": "0",
                "Zoom": "1", "Selected": "0", "ImageFocus": "-1", "Length": "0", "Area": "0",
                "LengthMicrons": "0", "AreaMicrons": "0", "Text": "", "NegativeROA": "0",
                "InputRegionId": "0", "Analyze": "1", "DisplayId": str(region_id)})
            vertices = ET.SubElement(reg, "Vertices")
            for x, y in pts:
                ET.SubElement(vertices, "Vertex", {"X": f"{x:.2f}", "Y": f"{y:.2f}", "Z": "0"})
            region_id += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def contour_polygons(mask, ox, oy, min_area=500):
    contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for contour in contours:
        if cv2.contourArea(contour) < min_area:
            continue
        contour = cv2.approxPolyDP(contour, 1.5, True).reshape(-1, 2)
        if len(contour) >= 3:
            out.append([(float(x + ox), float(y + oy)) for x, y in contour])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wsi-dir", required=True, type=Path)
    ap.add_argument("--cancer-predictions", required=True, type=Path)
    ap.add_argument("--attention", required=True, type=Path)
    ap.add_argument("--tile-index", required=True, type=Path)
    ap.add_argument("--mask-summary", required=True, type=Path)
    ap.add_argument("--output-dir", required=True, type=Path)
    ap.add_argument("--cancer-threshold", type=float, default=0.5)
    ap.add_argument("--patch-size", type=int, default=224)
    ap.add_argument("--patch-stride", type=int, default=224)
    ap.add_argument("--thumbnail-max-side", type=int, default=1800)
    args = ap.parse_args()
    slides = {p.stem: p for p in args.wsi_dir.iterdir() if p.is_file() and p.suffix.lower() in WSI_EXTS}
    if len(slides) != sum(1 for p in args.wsi_dir.iterdir() if p.is_file() and p.suffix.lower() in WSI_EXTS):
        raise ValueError("WSI stems must be unique")
    cancer_rows = pd.read_csv(args.cancer_predictions)
    att = pd.read_csv(args.attention)
    masks = {r["tile_name"]: r["mask_path"] for r in csv.DictReader(args.mask_summary.open(encoding="utf-8-sig"))}
    tiles = list(csv.DictReader(args.tile_index.open(encoding="utf-8-sig")))
    by_slide_cancer, by_slide_att, by_slide_tiles = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in cancer_rows.to_dict("records"):
        if float(row["probability_class0"]) < args.cancer_threshold:
            continue
        m = NAME_RE.match(Path(row["filename"]).stem)
        if m:
            by_slide_cancer[m["slide"]].append((int(m["x"]), int(m["y"]), float(row["probability_class0"])))
    for row in att.to_dict("records"):
        m = NAME_RE.match(Path(row["filename"]).stem)
        if m:
            by_slide_att[m["slide"]].append((int(m["x"]), int(m["y"]), float(row["attention_score"])))
    for row in tiles:
        if row["tile_name"] in masks:
            row["mask"] = np.asarray(Image.open(masks[row["tile_name"]]).convert("L")) >= 128
            by_slide_tiles[row["slide_id"]].append(row)

    for slide_id, slide_path in slides.items():
        slide = openslide.OpenSlide(str(slide_path))
        w, h = slide.dimensions
        scale = min(args.thumbnail_max_side / max(w, h), 1.0)
        thumb_size = (max(1, round(w * scale)), max(1, round(h * scale)))
        base = slide.get_thumbnail(thumb_size).convert("RGB")
        qc_dir = args.output_dir / "qc" / slide_id
        ann_dir = args.output_dir / "annotations"
        qc_dir.mkdir(parents=True, exist_ok=True)
        base.save(qc_dir / "thumbnail.png")

        # Cancer patch grid is spatially closed before XML export.
        cancer = by_slide_cancer.get(slide_id, [])
        cancer_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(cancer_layer)
        if cancer:
            min_gx = min(x for x, _, _ in cancer) // args.patch_stride
            min_gy = min(y for _, y, _ in cancer) // args.patch_stride
            max_gx = max(x for x, _, _ in cancer) // args.patch_stride
            max_gy = max(y for _, y, _ in cancer) // args.patch_stride
            grid = np.zeros((max_gy - min_gy + 3, max_gx - min_gx + 3), np.uint8)
        else:
            min_gx = min_gy = 0
            grid = np.zeros((1, 1), np.uint8)
        for x, y, prob in cancer:
            gx, gy = x // args.patch_stride - min_gx, y // args.patch_stride - min_gy
            grid[gy, gx] = 1
            x0, y0 = round(x * scale), round(y * scale)
            x1, y1 = round((x + args.patch_size) * scale), round((y + args.patch_size) * scale)
            draw.rectangle((x0, y0, x1, y1), fill=(230, 40, 40, 65))
        cancer_image = Image.alpha_composite(base.convert("RGBA"), cancer_layer).convert("RGB")
        cancer_image.save(qc_dir / "cancer_segmentation_lowres.png")
        binary_mask = Image.new("L", base.size, 0)
        binary_draw = ImageDraw.Draw(binary_mask)
        for x, y, _ in cancer:
            binary_draw.rectangle((round(x * scale), round(y * scale),
                                   round((x + args.patch_size) * scale),
                                   round((y + args.patch_size) * scale)), fill=255)
        binary_mask.save(qc_dir / "cancer_mask_lowres.png")
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        pad = 3
        padded_grid = cv2.copyMakeBorder(grid, pad, pad, pad, pad,
                                         cv2.BORDER_CONSTANT, value=0)
        closed = cv2.morphologyEx(padded_grid, cv2.MORPH_CLOSE, kernel)
        refined = closed[pad:pad + grid.shape[0], pad:pad + grid.shape[1]]
        # Emit exact patch-cell rectangles. This keeps isolated positive patches
        # as valid polygons (a contour around a single grid cell has zero area).
        polys = []
        for gy, gx in np.argwhere(refined > 0):
            x0, y0 = (int(gx) + min_gx) * args.patch_stride, (int(gy) + min_gy) * args.patch_stride
            x1, y1 = x0 + args.patch_size, y0 + args.patch_size
            polys.append([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        write_xml(ann_dir / f"{slide_id}_cancer_refined.xml", [("Cancer", (255, 0, 0), polys)])

        # Attention overlay uses the patient-normalized ABMIL scores.
        att_rows = by_slide_att.get(slide_id, [])
        att_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        att_draw = ImageDraw.Draw(att_layer)
        max_score = max((a[2] for a in att_rows), default=1.0) or 1.0
        for x, y, score in att_rows:
            intensity = max(0.0, min(1.0, score / max_score))
            color = (round(255 * intensity), 35, round(255 * (1 - intensity)), 185)
            x0, y0 = round(x * scale), round(y * scale)
            x1, y1 = round((x + args.patch_size) * scale), round((y + args.patch_size) * scale)
            att_draw.rectangle((x0, y0, x1, y1), fill=color)
        Image.alpha_composite(base.convert("RGBA"), att_layer).convert("RGB").save(qc_dir / "attention_map_lowres.png")

        gland_polys, stroma_polys = [], []
        comp_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        pixels = comp_layer.load()
        for tile in by_slide_tiles.get(slide_id, []):
            x, y, size = int(tile["x"]), int(tile["y"]), int(tile["tile_size_px"])
            mask = tile["mask"]
            gland_polys.extend(contour_polygons(mask, x, y))
            stroma_polys.extend(contour_polygons(~mask, x, y))
            x0, y0 = max(0, round(x * scale)), max(0, round(y * scale))
            x1, y1 = min(base.width, round((x + size) * scale)), min(base.height, round((y + size) * scale))
            if x0 >= x1 or y0 >= y1:
                continue
            small = Image.fromarray(mask.astype(np.uint8) * 255).resize((x1 - x0, y1 - y0), Image.Resampling.NEAREST)
            arr = np.asarray(small) > 0
            region = np.zeros((y1 - y0, x1 - x0, 4), dtype=np.uint8)
            region[arr] = (0, 190, 50, 110)
            region[~arr] = (30, 120, 255, 75)
            comp_layer.paste(Image.fromarray(region), (x0, y0))
        comp_layer.save(qc_dir / "gland_stroma_mask_lowres.png")
        Image.alpha_composite(base.convert("RGBA"), comp_layer).convert("RGB").save(qc_dir / "gland_stroma_segmentation_lowres.png")
        write_xml(ann_dir / f"{slide_id}_compartments.xml", [
            ("Gland", (0, 170, 0), gland_polys), ("Stroma", (30, 144, 255), stroma_polys)])
        slide.close()
        print(f"Rendered QC and annotations for {slide_id}")


if __name__ == "__main__":
    main()
