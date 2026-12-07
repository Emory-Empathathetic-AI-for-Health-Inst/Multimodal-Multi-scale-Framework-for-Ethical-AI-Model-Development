"""Run the config-driven WSI inference workflow and retain every stage output."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.pipeline.config import config_path, load_config

ROOT = Path(__file__).resolve().parent
STAGES = ["extract", "normalize", "embed", "classify", "roi_tiles", "compartments",
          "map_compartments", "attention", "visualize", "survival"]


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--output-dir", type=Path, default=None,
                    help="Override run.output_dir in the config; relative paths resolve from the current directory")
    ap.add_argument("--start-at", choices=STAGES, default="extract")
    ap.add_argument("--stop-after", choices=STAGES, default="survival")
    ap.add_argument("--synthetic-outcomes", action="store_true",
                    help="Write explicitly synthetic follow-up/event data and KM plots for software checks")
    token_group = ap.add_mutually_exclusive_group()
    token_group.add_argument("--hf-token", "--HF-token", dest="hf_token", default=None,
                             help="Hugging Face read token (prefer --hf-token-file to avoid exposing it in process arguments)")
    token_group.add_argument("--hf-token-file", type=Path, default=None,
                             help="Read the Hugging Face token from a protected text file")
    args = ap.parse_args()
    cfg = load_config(args.config)
    i0, i1 = STAGES.index(args.start_at), STAGES.index(args.stop_after)
    if i0 > i1:
        raise ValueError("--start-at must not follow --stop-after")

    wsi_dir = config_path(cfg, cfg["input"]["wsi_dir"])
    slide_map = config_path(cfg, cfg["input"].get("slide_map_csv"))
    out = (args.output_dir.expanduser().resolve() if args.output_dir
           else config_path(cfg, cfg["run"]["output_dir"]))
    model = {k: config_path(cfg, v) for k, v in cfg["models"].items()}
    ref = config_path(cfg, cfg["normalization"]["reference_patch"])
    if not wsi_dir.is_dir():
        raise NotADirectoryError(wsi_dir)
    if slide_map and not slide_map.is_file():
        raise FileNotFoundError(slide_map)
    if not ref.is_file():
        raise FileNotFoundError(ref)

    # Two distinct patch sets are maintained for each slide.
    p224 = out / "patches" / "224"
    p1000 = out / "patches" / "1000_roi"
    embeddings = out / "embeddings" / "224.h5"
    cancer_csv = out / "cancer" / "patch_predictions.csv"
    tile_index = out / "compartments" / "tile_index.csv"
    mask_dir = out / "compartments" / "masks"
    mask_summary = out / "compartments" / "mask_summary.csv"
    label_csv = out / "compartments" / "overlap_224.csv"
    attention_csv = out / "attention" / "patch_attention.csv"
    qc_dir = out / "qc_and_annotations"
    survival_dir = out / "survival"
    for d in [out, out / "logs", out / "metadata"]:
        d.mkdir(parents=True, exist_ok=True)
    if slide_map is None:
        # One WSI per patient is a useful default. Supply slide_map_csv when
        # multiple slides belong to one patient or IDs differ from filenames.
        slide_map = out / "metadata" / "slide_to_patient.csv"
        import csv
        image_exts = {".svs", ".ndpi", ".tif", ".tiff"}
        slides = sorted(p.stem for p in wsi_dir.iterdir() if p.is_file() and p.suffix.lower() in image_exts)
        if not slides:
            raise FileNotFoundError(f"No supported WSIs found in {wsi_dir}")
        with slide_map.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["slide_id", "patient_id"])
            writer.writerows((slide, slide) for slide in slides)

    py = sys.executable
    stages = {
        "extract": [py, str(ROOT / "src/segmentation/preprocessing/extract_patches.py"),
                    "--wsi-dir", str(wsi_dir), "--output-dir", str(p224),
                    "--patch-size", str(cfg["patches"]["tissue_patch_size"]),
                    "--stride", str(cfg["patches"]["tissue_stride"]),
                    "--processes", str(cfg["patches"].get("processes", 4)),
                    "--threads-per-process",
                    str(cfg["patches"].get("threads_per_process", 4)),
                    "--tissue-threshold", str(cfg["patches"]["tissue_threshold"]),
                    "--min-tissue-area", str(cfg["patches"]["min_tissue_area"])],
        "normalize": [py, str(ROOT / "src/segmentation/preprocessing/normalize_stains.py"),
                      "--data-dir", str(p224), "--reference-patch", str(ref),
                      "--batch-size", str(cfg.get("normalization", {}).get("batch_size", 8)),
                      "--workers", str(cfg.get("normalization", {}).get("workers", 4)),
                      "--compress-level",
                      str(cfg.get("normalization", {}).get("compress_level", 0))],
        "embed": [py, str(ROOT / "src/segmentation/inference/extract_features.py"),
                  "--data_dir", str(p224), "--output_path", str(embeddings),
                  "--batch_size", str(cfg["embedding"].get("batch_size", 16)),
                  "--num_workers", str(cfg["embedding"].get("num_workers", 0))],
        "classify": [py, str(ROOT / "src/segmentation/inference/classify_h5.py"),
                     "--h5", str(embeddings), "--model", str(model["cancer_classifier"]),
                     "--output", str(cancer_csv)],
        "roi_tiles": [py, str(ROOT / "src/stages/extract_1000_roi_tiles.py"),
                      "--wsi-dir", str(wsi_dir), "--predictions", str(cancer_csv),
                      "--output-dir", str(p1000), "--tile-index", str(tile_index),
                      "--cancer-threshold", str(cfg["patches"]["cancer_probability_threshold"]),
                      "--tile-size", str(cfg["patches"]["roi_tile_size"]),
                      "--stride", str(cfg["patches"]["roi_stride"]),
                      "--patch-size", str(cfg["patches"]["tissue_patch_size"]),
                      "--assumed-magnification", str(cfg["input"]["assumed_magnification"])],
        "compartments": [py, str(ROOT / "src/stages/predict_gland_stroma.py"),
                         "--tiles", str(p1000), "--checkpoint", str(model["compartment_checkpoint"]),
                         "--output-dir", str(mask_dir), "--summary", str(mask_summary)],
        "map_compartments": [py, str(ROOT / "src/stages/map_compartments_to_224.py"),
                             "--predictions", str(cancer_csv), "--tile-index", str(tile_index),
                             "--mask-summary", str(mask_summary), "--output", str(label_csv),
                             "--cancer-threshold", str(cfg["patches"]["cancer_probability_threshold"]),
                             "--compartment-threshold", str(cfg["patches"]["compartment_fraction_threshold"])],
        "attention": [py, str(ROOT / "src/stages/score_abmil_attention.py"),
                      "--embeddings", str(embeddings), "--checkpoint", str(model["abmil_checkpoint"]),
                      "--predictions", str(cancer_csv), "--slide-map", str(slide_map),
                      "--output", str(attention_csv), "--cancer-threshold",
                      str(cfg["patches"]["cancer_probability_threshold"]), "--top-fraction",
                      str(cfg["patches"]["attention_fraction"])],
        "visualize": [py, str(ROOT / "src/stages/render_wsi_intermediates.py"),
                      "--wsi-dir", str(wsi_dir), "--cancer-predictions", str(cancer_csv),
                      "--attention", str(attention_csv), "--tile-index", str(tile_index),
                      "--mask-summary", str(mask_summary), "--output-dir", str(qc_dir),
                      "--cancer-threshold", str(cfg["patches"]["cancer_probability_threshold"]),
                      "--patch-size", str(cfg["patches"]["tissue_patch_size"]),
                      "--patch-stride", str(cfg["patches"]["tissue_stride"])],
    }
    manifest_path = out / "pipeline_manifest.json"
    config_sha256 = hashlib.sha256(args.config.read_bytes()).hexdigest()
    manifest = {"created_at": now(), "config": str(Path(args.config).resolve()),
                "config_sha256": config_sha256, "output_dir": str(out),
                "wsi_dir": str(wsi_dir), "assumed_magnification": cfg["input"]["assumed_magnification"],
                "slide_map_csv": str(slide_map),
                "patch_sets": {"224": str(p224), "1000_roi": str(p1000)}, "stages": {}}
    if manifest_path.is_file():
        previous_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        same_run = (
            previous_manifest.get("config_sha256") == config_sha256
            and previous_manifest.get("output_dir") == str(out)
            and previous_manifest.get("wsi_dir") == str(wsi_dir)
        )
        if same_run:
            manifest["created_at"] = previous_manifest.get("created_at", manifest["created_at"])
            manifest["stages"] = previous_manifest.get("stages", {})
    out_env = os.environ.copy()
    token_env = cfg["embedding"].get("hf_token_env", "HF_TOKEN")
    hf_token = args.hf_token
    if args.hf_token_file:
        try:
            hf_token = args.hf_token_file.expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise FileNotFoundError(f"Could not read Hugging Face token file: {args.hf_token_file}") from exc
        if not hf_token:
            raise ValueError(f"Hugging Face token file is empty: {args.hf_token_file}")
    if not hf_token:
        hf_token = out_env.get(token_env)
    if not hf_token and "embed" in STAGES[i0:i1 + 1]:
        try:
            from huggingface_hub import get_token
            hf_token = get_token()
        except ImportError:
            hf_token = None
        if not hf_token:
            raise EnvironmentError(
                f"Set {token_env} or authenticate with `hf auth login` before UNI2-h feature extraction"
            )
    if hf_token:
        # Pass credentials only through the child environment; never write them
        # to the run config, command log, or manifest.
        out_env["HF_TOKEN"] = hf_token
    # Reuse a model cache already downloaded under this run directory when the
    # caller has not explicitly selected a shared Hugging Face cache.
    run_hf_home = out / "hf-cache"
    cached_uni = run_hf_home / "hub" / "models--MahmoodLab--UNI2-h"
    if not out_env.get("HF_HOME") and cached_uni.is_dir():
        out_env["HF_HOME"] = str(run_hf_home)
    # Register the Windows conda DLL bootstrap for every child stage so users
    # do not need to set PYTHONPATH manually when launching the pipeline.
    bootstrap = str(ROOT / "runtime")
    inherited_pythonpath = out_env.get("PYTHONPATH")
    out_env["PYTHONPATH"] = os.pathsep.join(
        [bootstrap] + ([inherited_pythonpath] if inherited_pythonpath else [])
    )

    for stage in STAGES[i0:i1 + 1]:
        stage_directories = {
            "extract": [p224],
            "embed": [embeddings.parent],
            "classify": [cancer_csv.parent],
            "roi_tiles": [p1000, tile_index.parent],
            "compartments": [mask_dir, mask_summary.parent],
            "map_compartments": [label_csv.parent],
            "attention": [attention_csv.parent],
            "visualize": [qc_dir],
            "survival": [survival_dir],
        }
        for directory in stage_directories.get(stage, []):
            directory.mkdir(parents=True, exist_ok=True)
        normalization_marker = out / "metadata" / "normalization.json"
        if stage == "normalize" and normalization_marker.is_file():
            previous = json.loads(normalization_marker.read_text(encoding="utf-8"))
            if previous.get("reference_patch") == str(ref):
                manifest["stages"][stage] = {"status": "skipped", "reason": "patches already normalized with this reference"}
                print("[normalize] already complete; skipping to avoid normalizing the same patches twice")
                continue
            raise RuntimeError("Patches were previously normalized with another reference. Start from extract to recreate raw patches.")
        if stage == "survival":
            if not model.get("survival_whole") or not model["survival_whole"].is_file():
                manifest["stages"][stage] = {"status": "skipped", "reason":
                    "the whole-patch survival joblib path must be configured"}
                print("[survival] skipped: configure the whole-patch survival model")
                continue
            command = [py, str(ROOT / "src/stages/score_survival_and_km.py"),
                       "--embeddings", str(embeddings), "--attention", str(attention_csv),
                       "--compartments", str(label_csv), "--whole-model", str(model["survival_whole"]),
                       "--output-dir", str(survival_dir), "--attention-fraction",
                       str(cfg["patches"]["attention_fraction"])]
            for flavor in ("gland", "stroma"):
                path = model.get(f"survival_{flavor}")
                if path and path.is_file():
                    command.extend([f"--{flavor}-model", str(path)])
                elif path:
                    raise FileNotFoundError(path)
                else:
                    print(f"[survival] {flavor} model not configured; that flavor will be skipped")
            outcomes = config_path(cfg, cfg["input"].get("outcomes_csv"))
            if outcomes:
                command.extend(["--outcomes", str(outcomes)])
            if args.synthetic_outcomes or cfg.get("survival", {}).get("synthetic_outcomes"):
                command.extend(["--synthetic-outcomes", "--synthetic-seed",
                                str(cfg.get("survival", {}).get("synthetic_seed", 2026))])
        else:
            command = stages[stage]
        manifest["stages"][stage] = {"status": "running", "started_at": now(), "command": command}
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        with (out / "logs" / f"{stage}.stdout.log").open("a", encoding="utf-8") as stdout, \
             (out / "logs" / f"{stage}.stderr.log").open("a", encoding="utf-8") as stderr:
            result = subprocess.run(command, cwd=ROOT, env=out_env, stdout=stdout, stderr=stderr)
        manifest["stages"][stage].update({"status": "complete" if result.returncode == 0 else "failed",
                                          "exit_code": result.returncode, "finished_at": now()})
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if result.returncode:
            raise RuntimeError(f"Stage {stage!r} failed; see {out / 'logs' / (stage + '.stderr.log')}")
        if stage == "extract" and normalization_marker.exists():
            normalization_marker.unlink()
        if stage == "normalize":
            normalization_marker.write_text(json.dumps({"reference_patch": str(ref), "completed_at": now()}, indent=2), encoding="utf-8")
        print(f"[{stage}] complete")
    manifest["finished_at"] = now()
    if i1 < len(STAGES) - 1:
        manifest["status"] = f"partial_after_{STAGES[i1]}"
    else:
        manifest["status"] = "complete_with_skips" if any(
            entry.get("status") == "skipped" for entry in manifest["stages"].values()
        ) else "complete"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Outputs: {out}")


if __name__ == "__main__":
    main()
