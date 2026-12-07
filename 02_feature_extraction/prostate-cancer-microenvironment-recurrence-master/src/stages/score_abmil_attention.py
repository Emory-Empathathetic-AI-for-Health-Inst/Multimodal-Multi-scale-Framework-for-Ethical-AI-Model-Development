"""Compute per-patient ABMIL attention from UNI2-h patch embeddings."""
from __future__ import annotations

import argparse
import csv
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

import h5py
import numpy as np
import pandas as pd
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from models.abmil_compat import ABMILCompat  # noqa: E402

NAME_RE = re.compile(r"^(?P<slide>.+)_(?P<x>\d+)_(?P<y>\d+)(?:_[^_]*)?$")


def text(value):
    return value.decode("utf-8") if isinstance(value, (bytes, np.bytes_)) else str(value)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--embeddings", required=True, type=Path)
    ap.add_argument("--checkpoint", required=True, type=Path)
    ap.add_argument("--predictions", required=True, type=Path)
    ap.add_argument("--slide-map", required=True, type=Path,
                    help="CSV with slide_id,patient_id columns")
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--cancer-threshold", type=float, default=0.5)
    ap.add_argument("--top-fraction", type=float, default=0.25)
    ap.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = ap.parse_args()
    if not 0 < args.top_fraction <= 1:
        raise ValueError("top-fraction must be in (0, 1]")
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu") if args.device == "auto" else torch.device(args.device)
    if device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA was requested but is unavailable")

    slide_map = pd.read_csv(args.slide_map, dtype=str)
    required = {"slide_id", "patient_id"}
    if not required.issubset(slide_map.columns):
        raise ValueError(f"slide-map must have columns {sorted(required)}")
    if slide_map["slide_id"].duplicated().any():
        raise ValueError("Each slide_id must map to exactly one patient_id")
    patient_for_slide = dict(zip(slide_map.slide_id, slide_map.patient_id))

    predictions = pd.read_csv(args.predictions)
    cancers = {}
    for row in predictions.itertuples(index=False):
        cancers[Path(row.filename).name] = float(row.probability_class0)

    checkpoint = torch.load(args.checkpoint, map_location=device, weights_only=False)
    if "model_state_dict" not in checkpoint or "embedding_dim" not in checkpoint:
        raise KeyError("ABMIL checkpoint must contain model_state_dict and embedding_dim")
    dim = int(checkpoint["embedding_dim"])
    att_dim = int(checkpoint.get("attention_dim", 64))
    gated = bool(checkpoint.get("gated", True))
    if checkpoint.get("selection_rule") not in (None, "min_validation_loss"):
        raise ValueError(f"Unexpected ABMIL checkpoint selection rule: {checkpoint['selection_rule']}")
    if att_dim != 64:
        raise ValueError(f"Expected the supplied 64-d attention model; checkpoint has {att_dim}")
    model = ABMILCompat(in_shape=(dim,), att_dim=att_dim, gated=gated).to(device)
    model.load_state_dict(checkpoint["model_state_dict"])
    model.eval()

    with h5py.File(args.embeddings, "r") as h5:
        emb_key = "embeddings" if "embeddings" in h5 else "train_embeddings"
        name_key = "filenames" if "filenames" in h5 else "file_names"
        embeddings, names = h5[emb_key], h5[name_key]
        bags = defaultdict(list)
        metadata = {}
        for i, raw in enumerate(names):
            filename = text(raw)
            base = Path(filename).name
            if cancers.get(base, -1.0) < args.cancer_threshold:
                continue
            match = NAME_RE.match(Path(base).stem)
            if not match:
                raise ValueError(f"Cannot parse slide ID from embedding filename {filename!r}")
            slide = match.group("slide")
            patient = patient_for_slide.get(slide)
            if patient is None:
                raise KeyError(f"No patient mapping for slide {slide!r}")
            bags[patient].append((i, slide, filename))
        if not bags:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(columns=["patient_id", "slide_id", "filename", "x", "y", "embedding_index",
                                  "attention_score", "attention_rank", "patient_patch_count",
                                  "selected_top_fraction"]).to_csv(args.output, index=False)
            print("No cancer-positive embeddings matched the patient map; wrote empty attention table.")
            return
        out_rows = []
        with torch.inference_mode():
            for patient, items in sorted(bags.items()):
                indices = np.asarray([item[0] for item in items], dtype=np.int64)
                x = torch.as_tensor(embeddings[indices].astype(np.float32), device=device).unsqueeze(0)
                mask = torch.ones((1, len(indices)), dtype=torch.bool, device=device)
                output = model(x, mask=mask, return_att=True)
                raw_attention = output[1].reshape(-1)
                if raw_attention.numel() != len(items):
                    raise RuntimeError(f"ABMIL returned {raw_attention.numel()} attention values for {len(items)} patches")
                scores = torch.softmax(raw_attention, dim=0).cpu().numpy()
                order = np.argsort(-scores, kind="stable")
                ranks = np.empty(len(order), dtype=int)
                ranks[order] = np.arange(1, len(order) + 1)
                keep_n = max(1, math.ceil(len(items) * args.top_fraction))
                for j, (_, slide, filename) in enumerate(items):
                    location = NAME_RE.match(Path(filename).stem)
                    out_rows.append({"patient_id": patient, "slide_id": slide, "filename": filename,
                                     "x": int(location.group("x")), "y": int(location.group("y")),
                                     "embedding_index": int(indices[j]), "attention_score": float(scores[j]),
                                     "attention_rank": int(ranks[j]), "patient_patch_count": len(items),
                                     "selected_top_fraction": int(ranks[j] <= keep_n)})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(out_rows).to_csv(args.output, index=False)
    print(f"Wrote {len(out_rows)} patch attention records for {len(bags)} patient(s)")


if __name__ == "__main__":
    main()
