# Model and run readiness

## Available inference assets

- The 20x cancer classifier and its expected 224 px UNI2-h embedding input are available.
- The UNI gland-vs-non-gland model checkpoint and architecture definition are available. The generic prediction stage writes binary gland masks; the complement inside sampled cancer ROI tiles is stroma, consistent with the source method.
- `ABMIL_best.pth` is included and wired as the attention checkpoint. The inference loader uses the fixed-split ABMIL format (`embedding_dim`, optional `attention_dim`/`gated`, and `model_state_dict`) and fails with a direct schema error if the file differs.
- The WSITools patch extractor is already flat. There is no flatten stage. Both patch sets are written flat but separately: `patches/224/` and `patches/1000_roi/`.

## Survival bundles

Three survival bundles are included and configured: `survival_whole.joblib`, `gland_top10pct_survival_model.joblib`, and `stroma_top25pct_survival_model.joblib`. The gland and stroma bundles explicitly identify their compartment and selection fraction in saved metadata. The scorer applies each bundle's own global ABMIL rank fraction before aggregating embeddings within the corresponding compartment. It uses the training-fitted scaler, PCA, Cox model, and risk cutoff; it does not fit on the inference cohort.

## Inputs and QC expected before a large run

- WSI level 0 must represent the configured 20x assumption; the ROI extractor checks objective-power metadata when present.
- A `slide_id,patient_id` table is needed when slides should be grouped by patient. Without it, the runner uses one WSI stem as one patient.
- `HF_TOKEN` must be available for gated UNI2-h feature extraction unless the embedding stage is changed to a locally authorized model.
- Review the low-resolution cancer, attention, and gland/stroma overlays; patch/tile counts; compartment overlap fractions; and both Aperio XML outputs for each sample slide before a full dataset run.
- KM plots require observed outcomes with `patient_id,time_years,event`, or the explicitly enabled synthetic software-check option. Synthetic KM output is labeled and must not be used as clinical evidence.
