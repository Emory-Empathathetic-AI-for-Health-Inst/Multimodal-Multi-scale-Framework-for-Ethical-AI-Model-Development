"""Run the supplied UNI gland-vs-non-gland checkpoint on 1000 px ROI tiles."""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torchvision.transforms import ToTensor

MODEL_DEFINITIONS = Path(__file__).resolve().parents[1] / "models"
sys.path.insert(0, str(MODEL_DEFINITIONS))
from uni_model_defs import load_model_for_inference  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tiles", required=True, type=Path)
    ap.add_argument("--checkpoint", required=True, type=Path)
    ap.add_argument("--output-dir", required=True, type=Path)
    ap.add_argument("--summary", required=True, type=Path)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = ap.parse_args()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu") if args.device == "auto" else torch.device(args.device)
    if device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA was requested but is unavailable")
    if not args.checkpoint.is_file():
        raise FileNotFoundError(args.checkpoint)
    paths = sorted(p for p in args.tiles.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".tif", ".tiff"})
    if not paths:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        with args.summary.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["tile_name", "mask_path", "gland_fraction", "stroma_fraction", "status"])
            w.writeheader()
        print("No cancer ROI tiles were selected; wrote an empty mask summary.")
        return
    args.output_dir.mkdir(parents=True, exist_ok=True)
    model = load_model_for_inference(str(args.checkpoint), device, uni_model_path=None)
    model.eval()
    rows = []
    with torch.inference_mode():
        for i, path in enumerate(paths, 1):
            with Image.open(path) as im:
                im = im.convert("RGB")
                if im.size != (1000, 1000):
                    raise ValueError(f"{path.name}: expected 1000x1000, got {im.size}")
                logits = model(ToTensor()(im).unsqueeze(0).to(device))
                prob = torch.sigmoid(logits)[0, 0].cpu().numpy()
            # In the supplied model, positive pixels are gland; complement is the
            # binary stroma class used by the original XML/compartment workflow.
            mask = (prob >= args.threshold).astype(np.uint8) * 255
            out = args.output_dir / f"{path.stem}_gland_mask.png"
            Image.fromarray(mask).save(out)
            rows.append({"tile_name": path.name, "mask_path": str(out),
                         "gland_fraction": float(np.mean(mask > 0)),
                         "stroma_fraction": float(np.mean(mask == 0)), "status": "complete"})
            if i % 100 == 0 or i == len(paths):
                print(f"[{i}/{len(paths)}] compartment masks complete", flush=True)
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    with args.summary.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    main()
