"""Score saved whole/gland/stroma Cox bundles; optionally render KM curves."""
from __future__ import annotations

import argparse
from pathlib import Path

import h5py
import joblib
import numpy as np
import pandas as pd


def load_embeddings(path):
    with h5py.File(path, "r") as h:
        emb_key = "embeddings" if "embeddings" in h else "train_embeddings"
        names_key = "filenames" if "filenames" in h else "file_names"
        names = [v.decode() if isinstance(v, bytes) else str(v) for v in h[names_key][:]]
        # Return a detached array; the HDF5 context closes before scoring.
        embeddings = h[emb_key][:]
        return embeddings, names


def mean_vectors(rows, h5_embeddings):
    metadata, vectors = [], []
    for patient, group in rows.groupby("patient_id", sort=True):
        indices = np.sort(group["embedding_index"].astype(int).unique())
        if not len(indices):
            continue
        vector = h5_embeddings[indices].astype(np.float32).mean(axis=0)
        metadata.append({"patient_id": str(patient), "selected_patches": int(len(indices))})
        vectors.append(vector)
    return pd.DataFrame(metadata), np.asarray(vectors, dtype=np.float32)


def select_attention_fraction(rows, fraction):
    """Select each patient's global ABMIL top fraction, matching training."""
    if not 0 < fraction <= 1:
        raise ValueError(f"Model attention fraction must be in (0, 1], got {fraction}")
    keep_n = np.maximum(
        1,
        np.ceil(rows["patient_patch_count"].astype(int).to_numpy() * fraction).astype(int),
    )
    return rows.loc[rows["attention_rank"].astype(int).to_numpy() <= keep_n].copy()


def load_bundle(bundle_path, flavor, fallback_fraction):
    model = joblib.load(bundle_path)
    fraction = float(model.get("fraction", fallback_fraction))
    if not 0 < fraction <= 1:
        raise ValueError(f"{flavor} model has invalid attention fraction {fraction}")
    expected_compartment = {"glandular": "gland", "stromal": "stroma"}.get(flavor)
    saved_compartment = model.get("compartment")
    if saved_compartment and expected_compartment and saved_compartment != expected_compartment:
        raise ValueError(
            f"{flavor} model identifies compartment={saved_compartment!r}; "
            f"expected {expected_compartment!r}"
        )
    for key in ("scaler", "pca", "retained_components", "cox_model", "risk_cutoff"):
        if key not in model:
            raise KeyError(f"{bundle_path} missing survival bundle field {key!r}")
    return model, fraction


def score_bundle(bundle_path, model, meta, vectors, flavor, expected_fraction):
    if meta.empty:
        raise ValueError(f"No patient vectors were available for {flavor}")
    if "fraction" in model and abs(float(model["fraction"]) - expected_fraction) > 1e-8:
        raise ValueError(f"{flavor} model expects attention fraction {model['fraction']}; configured fraction is {expected_fraction}")
    scaled = model["scaler"].transform(vectors)
    components = int(model["retained_components"])
    pcs = model["pca"].transform(scaled)[:, :components]
    feature_names = model.get("feature_names") or model.get("features")
    if not feature_names or len(feature_names) != pcs.shape[1]:
        raise ValueError(f"Feature-name count does not match retained PCs in {bundle_path}")
    risk = model["cox_model"].predict_partial_hazard(pd.DataFrame(pcs, columns=feature_names)).to_numpy().ravel()
    cutoff = float(model["risk_cutoff"])
    out = meta.copy()
    out["flavor"] = flavor
    out["cox_risk"] = risk
    out["risk_cutoff"] = cutoff
    out["risk_group"] = np.where(risk >= cutoff, "High risk", "Low risk")
    out["model_path"] = str(bundle_path)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--embeddings", required=True, type=Path)
    ap.add_argument("--attention", required=True, type=Path)
    ap.add_argument("--compartments", required=True, type=Path)
    ap.add_argument("--whole-model", required=True, type=Path)
    ap.add_argument("--gland-model", type=Path, default=None)
    ap.add_argument("--stroma-model", type=Path, default=None)
    ap.add_argument("--output-dir", required=True, type=Path)
    ap.add_argument("--outcomes", type=Path, default=None,
                    help="CSV columns: patient_id,time_years,event")
    ap.add_argument("--synthetic-outcomes", action="store_true",
                    help="Generate explicitly synthetic follow-up/events for a software-only KM smoke run")
    ap.add_argument("--synthetic-seed", type=int, default=2026)
    ap.add_argument("--attention-fraction", type=float, default=0.25)
    args = ap.parse_args()
    if args.outcomes and args.synthetic_outcomes:
        raise ValueError("Choose either real outcomes or --synthetic-outcomes, not both")

    attention = pd.read_csv(args.attention, dtype={"patient_id": str})
    if attention.empty:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(columns=["patient_id", "selected_patches", "flavor", "cox_risk",
                              "risk_cutoff", "risk_group", "model_path"]).to_csv(
                                  args.output_dir / "patient_risk_scores.csv", index=False)
        print("No selected cancer patches; risk scoring and KM plots are not applicable.")
        return
    labels = pd.read_csv(args.compartments)
    attention = attention.merge(
        labels[["filename", "compartment_label"]],
        on="filename", how="left", validate="one_to_one",
    )
    if attention["compartment_label"].isna().any():
        raise ValueError("Some cancer-positive patches have no compartment assignment")
    h5_emb, names = load_embeddings(args.embeddings)
    if len(names) != len(h5_emb):
        raise ValueError("Embedding filename count differs from embedding row count")
    valid_indices = set(attention["embedding_index"].astype(int))
    if max(valid_indices, default=-1) >= len(h5_emb):
        raise IndexError("Attention table has embedding indices outside the HDF5 file")

    whole_model, whole_fraction = load_bundle(args.whole_model, "whole_patch", args.attention_fraction)
    whole_rows = select_attention_fraction(attention, whole_fraction)
    whole_meta, whole_vec = mean_vectors(whole_rows, h5_emb)
    risk_frames = [score_bundle(
        args.whole_model, whole_model, whole_meta, whole_vec, "whole_patch", whole_fraction
    )]
    if args.gland_model:
        gland_model, gland_fraction = load_bundle(args.gland_model, "glandular", args.attention_fraction)
        gland_rows = select_attention_fraction(attention, gland_fraction)
        gland_rows = gland_rows[gland_rows.compartment_label.eq("gland")]
        gland_meta, gland_vec = mean_vectors(gland_rows, h5_emb)
        if gland_meta.empty:
            print("No gland-assigned attention-selected patches; glandular model skipped.")
        else:
            risk_frames.append(score_bundle(
                args.gland_model, gland_model, gland_meta, gland_vec,
                "glandular", gland_fraction,
            ))
    else:
        print("No gland survival model configured; glandular scoring skipped.")
    if args.stroma_model:
        stroma_model, stroma_fraction = load_bundle(args.stroma_model, "stromal", args.attention_fraction)
        stroma_rows = select_attention_fraction(attention, stroma_fraction)
        stroma_rows = stroma_rows[stroma_rows.compartment_label.eq("stroma")]
        stroma_meta, stroma_vec = mean_vectors(stroma_rows, h5_emb)
        if stroma_meta.empty:
            print("No stroma-assigned attention-selected patches; stromal model skipped.")
        else:
            risk_frames.append(score_bundle(
                args.stroma_model, stroma_model, stroma_meta, stroma_vec,
                "stromal", stroma_fraction,
            ))
    else:
        print("No stroma survival model configured; stromal scoring skipped.")
    risks = pd.concat(risk_frames, ignore_index=True)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    risks.to_csv(args.output_dir / "patient_risk_scores.csv", index=False)
    if args.outcomes:
        outcomes = pd.read_csv(args.outcomes, dtype={"patient_id": str})
        required = {"patient_id", "time_years", "event"}
        if not required.issubset(outcomes.columns):
            raise ValueError(f"Outcomes CSV must contain {sorted(required)}")
        outcomes["patient_id"] = outcomes.patient_id.astype(str)
        if outcomes.patient_id.duplicated().any():
            raise ValueError("Outcomes CSV must contain one row per patient_id")
        outcomes["time_years"] = pd.to_numeric(outcomes["time_years"], errors="raise")
        outcomes["event"] = pd.to_numeric(outcomes["event"], errors="raise").astype(int)
        if not outcomes["event"].isin([0, 1]).all() or (outcomes["time_years"] <= 0).any():
            raise ValueError("Follow-up must be positive and event must be 0 or 1")
        outcomes["synthetic_outcomes"] = False
    elif args.synthetic_outcomes:
        ids = sorted(risks.patient_id.astype(str).unique())
        rng = np.random.default_rng(args.synthetic_seed)
        events = rng.binomial(1, 0.35, len(ids)).astype(int)
        # Keep a two-or-more patient software check capable of exercising both
        # event and censoring paths; these remain explicitly synthetic outcomes.
        if len(events) >= 2 and events.sum() in (0, len(events)):
            events[0], events[1] = 0, 1
        outcomes = pd.DataFrame({"patient_id": ids,
                                 "time_years": rng.uniform(0.25, 10.0, len(ids)),
                                 "event": events,
                                 "synthetic_outcomes": True})
        outcomes.to_csv(args.output_dir / "SYNTHETIC_outcomes_for_software_check.csv", index=False)
    else:
        print("No outcomes supplied: risk scores saved; KM plots skipped.")
        return

    from lifelines import KaplanMeierFitter
    from lifelines.statistics import logrank_test
    from lifelines.utils import concordance_index
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    for flavor, group in risks.groupby("flavor"):
        d = group.merge(outcomes, on="patient_id", how="inner")
        d = d.dropna(subset=["time_years", "event", "cox_risk", "risk_group"])
        d = d[d.time_years > 0]
        if d.empty:
            continue
        low, high = d.risk_group.eq("Low risk"), d.risk_group.eq("High risk")
        fig, ax = plt.subplots(figsize=(8, 6))
        pvalue = np.nan
        if low.any() and high.any():
            km_low, km_high = KaplanMeierFitter(label=f"Low risk (n={int(low.sum())})"), KaplanMeierFitter(label=f"High risk (n={int(high.sum())})")
            km_low.fit(d.loc[low, "time_years"], d.loc[low, "event"])
            km_high.fit(d.loc[high, "time_years"], d.loc[high, "event"])
            km_low.plot_survival_function(ax=ax, ci_show=True, show_censors=True)
            km_high.plot_survival_function(ax=ax, ci_show=True, show_censors=True)
            pvalue = logrank_test(d.loc[high, "time_years"], d.loc[low, "time_years"],
                                  event_observed_A=d.loc[high, "event"], event_observed_B=d.loc[low, "event"]).p_value
        else:
            # Small runs can fall on one side of the trained risk cutoff. Plot
            # the valid overall KM curve instead of saving an empty axes panel.
            km_all = KaplanMeierFitter(label=f"All patients (n={len(d)})")
            km_all.fit(d["time_years"], d["event"])
            km_all.plot_survival_function(ax=ax, ci_show=True, show_censors=True)
        ci = np.nan
        if len(d) > 1 and d.event.nunique() > 1:
            ci = concordance_index(d.time_years, -d.cox_risk, d.event)
        label = "SYNTHETIC OUTCOMES — software check only" if bool(d.synthetic_outcomes.any()) else "Observed outcomes"
        ax.set(title=f"{flavor}: BCR-free survival ({label})", xlabel="Years", ylabel="Survival probability", ylim=(0, 1.05))
        ax.text(0.98, 0.05, f"N={len(d)} | events={int(d.event.sum())}\nC-index={ci:.3f}\nLog-rank p={pvalue:.4g}" if np.isfinite(pvalue)
                else f"N={len(d)} | events={int(d.event.sum())}\nC-index={ci:.3f}\nLog-rank p=NA",
                transform=ax.transAxes, ha="right", va="bottom")
        ax.grid(alpha=0.2)
        fig.tight_layout()
        fig.savefig(args.output_dir / f"KM_{flavor}.png", dpi=200)
        plt.close(fig)


if __name__ == "__main__":
    main()
