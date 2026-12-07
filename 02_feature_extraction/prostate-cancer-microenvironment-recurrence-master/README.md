# Prostate biochemical recurrence WSI inference

An inference pipeline for prostate cancer whole-slide images (WSIs) assumed to be scanned at 20×. It extracts two separate patch sets, computes UNI2-h embeddings from the 224 × 224 patches, runs cancer and gland/stroma segmentation, selects patches with ABMIL attention, applies available biochemical recurrence survival models, and writes review images and tables.

This repository is organized for inference. It contains no training runs, cohort-specific scheduler files, or test outputs. All run products are written to the output directory you pass to the runner.

![Pipeline overview](docs/images/BCR_pipeline.png)

## Pipeline and outputs

```text
20× WSI directory
  ├─ 224 × 224 tissue patches → stain normalization → UNI2-h embeddings
  │    → cancer predictions → ABMIL attention selection
  └─ cancer-positive regions → 1000 × 1000 tiles → gland/stroma masks
       → compartment labels mapped to the 224 patches
                         ↓
          whole/gland/stroma survival risk scores
          and KM curves when outcomes and models are available
```

The output directory contains separate flat patch directories (`patches/224/` and `patches/1000_roi/`), embeddings, prediction tables, compartment masks, low-resolution WSI overlays, refined XML annotations, risk scores, KM plots, logs, and a run manifest. The pipeline does not flatten patches after extraction; the vendored WSITools-based extractor writes each patch set flat from the start.

## Input files

### Whole-slide images

Pass a directory containing WSI files directly (not a directory tree of patient subfolders). Supported extensions are `.svs`, `.ndpi`, `.tif`, and `.tiff`. Each WSI must be at 20× as represented in its level-0 image; this pipeline does not rescale 40× slides into 20×. Slide names can be arbitrary and are treated as metadata identifiers, not as cohort-specific names.

```text
my_input/
├── wsis/
│   ├── case-001.svs
│   └── case-002.ndpi
├── slide_to_patient.csv       # optional; required for multiple slides per patient
└── outcomes.csv               # optional; required for observed-outcome KM curves
```

If there is one WSI per patient and its filename stem is the patient ID, omit `slide_to_patient.csv`; the pipeline will create a mapping in the run output. Otherwise supply a CSV with these exact columns. `slide_id` is the WSI filename without its extension, and `patient_id` is the clinical patient identifier. Use one row per WSI.

```csv
slide_id,patient_id
case-001,P001
case-002,P002
case-002-recut,P002
```

### Clinical outcomes (optional)

For observed-outcome survival analysis, provide one row per patient with these exact columns. `patient_id` must match `patient_id` in the slide map (or the WSI stem when the map is omitted). `time_years` is positive follow-up time in years. `event` is `1` for the event of interest and `0` for censored follow-up.

```csv
patient_id,time_years,event
P001,3.4,1
P002,6.1,0
```

Do not use synthetic outcomes for scientific evaluation. `--synthetic-outcomes` creates explicitly labeled random follow-up/event data solely to check that the plotting path executes; it does not represent clinical results. If outcomes are omitted, the pipeline can still write model risk scores, but it skips KM curves.

## Setup

Use Python 3.10–3.12. Install OpenSlide and a PyTorch/torchvision build appropriate for your machine first. For CUDA, match the PyTorch build to the CUDA runtime on your workstation or HPC image; for CPU-only inference, install the CPU build. Then install the remaining requirements:

```bash
python -m venv .venv
source .venv/bin/activate                 # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
# Install matching torch and torchvision from https://pytorch.org/get-started/locally/
python -m pip install -r requirements.txt
```

The gated UNI2-h encoder is downloaded from Hugging Face on first embedding run. Request access to [`MahmoodLab/UNI2-h`](https://huggingface.co/MahmoodLab/UNI2-h), then pass your read token as a quoted command-line argument: `--HF-token "hf_your_read_token"`. Do not put the token in the JSON config or commit it.

The modified WSITools code used by patch extraction is included under `src/wsitools/` and imported directly; you do not need to clone or separately install WSITools. Its upstream source and citation are identified below.

## Configure and run

1. Copy `configs/pipeline.example.json` to a new config file, for example `configs/my_run.json`.
2. Set `input.wsi_dir` to the WSI directory. Set `input.slide_map_csv` and `input.outcomes_csv` to CSV paths, or leave them `null` when not applicable.
3. The example config wires all three survival models: whole patch, gland (`top10pct`), and stroma (`top25pct`). The survival scorer reads each bundle's saved fraction and applies that global ABMIL rank fraction before filtering patches to the relevant compartment.
4. Set an output directory outside this repository.

Paths in the JSON config are resolved relative to the config file. Copying the example into `configs/` preserves its model and normalization-reference paths. The example input path is a placeholder and must be changed.

Linux / HPC:

```bash
python run_pipeline.py \
  --config configs/my_run.json \
  --output-dir /path/to/results/my-run
```

Pass the Hugging Face token in quotes as an argument to `run_pipeline.py`:

```bash
python run_pipeline.py \
  --config configs/my_run.json \
  --output-dir /path/to/results/my-run \
  --HF-token "hf_your_read_token"
```

The runner also accepts the lowercase alias `--hf-token`. Keep the token private; command-line text may be saved in shell or notebook history.

Windows PowerShell:

```powershell
python run_pipeline.py `
  --config configs/my_run.json `
  --output-dir "D:\bcr-results\my-run"
```

### Local Windows PC with an NVIDIA GPU

Copy the example config to `configs/pc_run.json` and replace the WSI, clinical CSV, and output paths with paths on your PC. JSON accepts Windows paths with forward slashes, including spaces. Keep the config inside `configs/` so its relative model and reference paths continue to resolve.

Example settings for a workstation with 20 physical CPU cores and an NVIDIA RTX 4000 Ada (20 GB VRAM) are 4 extraction processes × 4 threads, 8 normalization workers, and embedding batch size 4. Batch size 4 is a cautious starting point when other applications are using GPU memory; try 8 only when enough VRAM is free.

Run from the project folder in PowerShell:

```powershell
python -u run_pipeline.py `
  --config configs/pc_run.json `
  --output-dir "C:/path/to/results" `
  --HF-token "hf_your_read_token"
```

The same options can be used from a Jupyter notebook with `!python -u run_pipeline.py ...`. Do not post the token in notebooks, chat, or shared logs. A notebook command can be saved in its history; use `--hf-token-file` or a Hugging Face login for repeated runs.

The output path can be anywhere writable. The runner sends stage logs, patches, embeddings, intermediate tables, masks, overlays, annotations, and survival results there, not into the repository. An explicit output directory is recommended for every run.

For a partial run, `--start-at` and `--stop-after` accept: `extract`, `normalize`, `embed`, `classify`, `roi_tiles`, `compartments`, `map_compartments`, `attention`, `visualize`, or `survival`. For example, `--stop-after normalize` extracts and normalizes the 224 patches without embedding. Use a fresh output directory when regenerating patches; the runner avoids normalizing the same patches twice.

Embedding writes resumable progress to `embeddings/224.h5.partial`. If a run is interrupted during embedding, restart with the same config and output directory using `--start-at embed`; completed embedding batches will be reused.

To exercise the KM plotting path with generated test outcomes, add `--synthetic-outcomes` and use a separate test output directory. Synthetic plots and the generated outcome CSV are labeled as software-check data.

## Configuration and checkpoints

`configs/pipeline.example.json` documents the available options, including 20× assumption, patch sizes and strides, tissue and cancer thresholds, attention fractions, CPU workers, batch sizes, and model paths. The whole-patch and stromal survival bundles use the global top 25% ABMIL patches; the gland bundle uses the global top 10%. The pipeline uses two distinct patch resolutions: 224 × 224 for embeddings/cancer/attention and 1000 × 1000 for gland/stroma inference.

The UNI2-h encoder checkpoint is fetched from Hugging Face and cached outside the repository. The gland/stroma segmentation checkpoint is distributed as a GitHub Release asset:

| Checkpoint | Download | Save to |
| --- | --- | --- |
| WSI tumor microenvironment gland/stroma segmentation | [`uni_best_model.pth`](https://github.com/Emory-Empathathetic-AI-for-Health-Inst/Multimodal-Multi-scale-Framework-for-Ethical-AI-Model-Development/releases/download/PCa-wsi-tme-checkpoints-v1.0.0/uni_best_model.pth) | `models/uni_best_model.pth` |

Download it from the project root. Windows PowerShell:

```powershell
Invoke-WebRequest `
  -Uri "https://github.com/Emory-Empathathetic-AI-for-Health-Inst/Multimodal-Multi-scale-Framework-for-Ethical-AI-Model-Development/releases/download/PCa-wsi-tme-checkpoints-v1.0.0/uni_best_model.pth" `
  -OutFile "models/uni_best_model.pth"
```

Linux, macOS, or HPC:

```bash
curl -L \
  "https://github.com/Emory-Empathathetic-AI-for-Health-Inst/Multimodal-Multi-scale-Framework-for-Ethical-AI-Model-Development/releases/download/PCa-wsi-tme-checkpoints-v1.0.0/uni_best_model.pth" \
  -o models/uni_best_model.pth
```

Keep the exact filename and destination; the example config expects `models/uni_best_model.pth`.

The survival scorer expects an outcomes CSV with columns `patient_id,time_years,event`. If your file uses `time`, rename that header only when its values are already in years. Convert month values to years before generating KM plots.

## WSITools attribution

This project includes a modified snapshot of [WSITools by Jun Jiang](https://github.com/smujiang/WSITools), used for WSI tissue detection and patch extraction. Please cite the upstream project as:

> Jiang, Jun. “Whole slide image pre-processing tools for deep learning tasks.” GitHub repository, 2019. https://github.com/smujiang/WSITools

