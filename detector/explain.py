"""Exact interventional TreeSHAP for the frozen CART's attack probability."""

import csv
import importlib.metadata
import json
import time
from pathlib import Path

import numpy as np

from .data import FEATURES, fingerprint, load_dataset, write_json
from .experiment import load_bundle


def make_explainer(model, background):
    import shap

    # Independent otherwise defaults to at most 100 background rows in SHAP.
    # Explicitly preserve every row selected for this reference population.
    masker = shap.maskers.Independent(background, max_samples=len(background))
    explainer = shap.TreeExplainer(model, data=masker, model_output="probability",
                                   feature_perturbation="interventional")
    if len(explainer.data) != len(background) or not np.array_equal(explainer.data, background):
        raise ValueError("SHAP changed the requested background dataset")
    return explainer


def attack_values(explainer, values, class_index):
    raw = explainer.shap_values(values, approximate=False, check_additivity=True)
    if isinstance(raw, list):
        result = np.asarray(raw[class_index])
    else:
        raw = np.asarray(raw)
        if raw.ndim != 3:
            raise ValueError(f"unexpected classifier TreeSHAP shape: {raw.shape}")
        result = raw[:, :, class_index]
    if result.shape != values.shape or not np.isfinite(result).all():
        raise ValueError("nonfinite or incorrectly shaped TreeSHAP values")
    return result


def _importance(phi, data, ids, meta):
    absolute = np.abs(phi)
    common = np.asarray(data["common"][ids])
    workload_ids = np.asarray(data["run"][ids])
    workload_means, workloads = [], []
    for run in meta["runs"]:
        mask = workload_ids == run["id"]
        if not mask.any():
            continue
        mean_absolute, mean_signed = absolute[mask].mean(axis=0), phi[mask].mean(axis=0)
        workload_means.append(mean_absolute)
        for j, feature in enumerate(FEATURES):
            workloads.append({"run": run["name"], "label": run["label"],
                              "samples": int(mask.sum()), "common_samples": int((mask & common).sum()),
                              "feature": feature, "mean_abs_shap": float(mean_absolute[j]),
                              "mean_signed_shap": float(mean_signed[j])})
    overall = absolute.mean(axis=0)
    ranking = np.argsort(-overall, kind="stable")
    equal_workload = np.mean(workload_means, axis=0)
    common_mean = absolute[common].mean(axis=0) if common.any() else None
    global_rows = [{"rank": rank + 1, "feature": FEATURES[j],
                    "mean_abs_shap": float(overall[j]),
                    "mean_signed_shap": float(phi[:, j].mean()),
                    "common_mean_abs_shap": float(common_mean[j]) if common_mean is not None else None,
                    "equal_workload_mean_abs_shap": float(equal_workload[j])}
                   for rank, j in enumerate(ranking)]
    return global_rows, workloads


def _write_table(path, rows):
    with Path(path).open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _plots(output, phi, raw_x, global_rows, workload_rows):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import shap

    def save(name):
        for extension in ("png", "pdf"):
            plt.savefig(output / f"{name}.{extension}", dpi=160, bbox_inches="tight")
        plt.close()

    plt.figure(figsize=(8, 4.5))
    ordered = list(reversed(global_rows))
    plt.barh([r["feature"] for r in ordered], [r["mean_abs_shap"] for r in ordered])
    plt.xlabel("Mean absolute SHAP value (attack-probability units)")
    plt.title(f"CART feature importance — all {len(phi):,} test samples")
    plt.tight_layout()
    save("global_importance")

    # All explained rows are supplied; no explanation-row sampling is used.
    # A fixed seed controls plotting jitter, not the exact SHAP computation.
    shap.summary_plot(phi, raw_x, feature_names=FEATURES, plot_type="dot",
                      max_display=len(FEATURES), show=False, rng=np.random.default_rng(42))
    plt.xlabel("SHAP value for attack probability")
    plt.title(f"CART — all {len(phi):,} test samples")
    save("summary")

    names = list(dict.fromkeys(r["run"] for r in workload_rows))
    lookup = {(r["run"], r["feature"]): r["mean_abs_shap"] for r in workload_rows}
    matrix = np.array([[lookup[(name, feature)] for feature in FEATURES] for name in names])
    plt.figure(figsize=(10, max(4, len(names) * 0.26)))
    plt.imshow(matrix, aspect="auto", cmap="viridis")
    plt.xticks(range(7), FEATURES, rotation=35, ha="right")
    plt.yticks(range(len(names)), names, fontsize=7)
    plt.colorbar(label="Mean absolute SHAP value")
    plt.title("CART explanations by workload — sample-level attributions")
    plt.tight_layout()
    save("workloads")


def explain(experiment, dataset=None, output=None, background_size=None,
            test_population="all", chunk_size=256, seed=42):
    if chunk_size < 1 or (background_size is not None and background_size < 1):
        raise ValueError("chunk-size and requested background-size must be positive")
    if test_population not in ("all", "common"):
        raise ValueError("test population must be all or common")
    experiment = Path(experiment)
    config = json.loads((experiment / "experiment.json").read_text())
    dataset = Path(dataset or config["dataset"])
    output = Path(output) if output is not None else experiment / "decision_tree" / "treeshap"
    if output.exists():
        raise ValueError(f"explanation output already exists: {output}; use a new output directory")
    data, meta = load_dataset(dataset)
    dataset_hash = fingerprint(dataset / "manifest.json")
    if dataset_hash["sha256"] != config["dataset_manifest"]["sha256"]:
        raise ValueError("explanation dataset differs from the frozen experiment")
    model_path = experiment / "decision_tree" / "model.joblib"
    model_hash = fingerprint(model_path)
    bundle = load_bundle(model_path.parent)
    if bundle["name"] != "decision_tree":
        raise ValueError("this explainer supports the actual trained CART only")
    fit_ids = np.asarray(bundle["fit_ids"], dtype=np.int64)
    if (not len(fit_ids) or len(np.unique(fit_ids)) != len(fit_ids)
            or (fit_ids < 0).any() or (fit_ids >= len(data["x"])).any()
            or (data["split"][fit_ids] != 0).any()):
        raise ValueError("CART fitting IDs are not a unique training-only population")
    fit_file = model_path.parent / "fit_ids.npy"
    if not np.array_equal(np.load(fit_file, allow_pickle=False), fit_ids):
        raise ValueError("saved fitting IDs disagree with the CART artifact")
    if background_size is not None and background_size > len(fit_ids):
        raise ValueError("requested background-size exceeds the actual CART fitting population")
    background_ids = fit_ids
    if background_size is not None and background_size < len(fit_ids):
        background_ids = np.sort(np.random.default_rng(seed).choice(fit_ids, background_size, replace=False))
    test_mask = data["split"] == 2
    if test_population == "common":
        test_mask &= data["common"]
    test_ids = np.flatnonzero(test_mask)
    if not len(test_ids):
        raise ValueError("no test samples selected for explanation")
    scaler, model = bundle["scaler"], bundle["model"]
    class_index = int(np.flatnonzero(model.classes_ == 1)[0])
    background = scaler.transform(data["x"][background_ids])
    print(f"TreeSHAP: {len(background_ids):,} training background rows; "
          f"{len(test_ids):,} test samples; approximate=False", flush=True)
    start = time.perf_counter()
    explainer = make_explainer(model, background)
    base = float(np.asarray(explainer.expected_value)[class_index])
    background_mean = float(model.predict_proba(background)[:, class_index].mean())
    if not np.isclose(base, background_mean, atol=1e-10, rtol=0):
        raise ValueError("TreeSHAP baseline differs from the requested background mean probability")
    output.mkdir(parents=True)
    np.save(output / "background_ids.npy", background_ids)
    np.save(output / "test_ids.npy", test_ids)
    phi = np.lib.format.open_memmap(output / "shap_values.npy", mode="w+", dtype=np.float64,
                                   shape=(len(test_ids), len(FEATURES)))
    scores = np.empty(len(test_ids))
    maximum_error = 0.0
    for offset in range(0, len(test_ids), chunk_size):
        selected = test_ids[offset:offset + chunk_size]
        values = scaler.transform(data["x"][selected])
        part = attack_values(explainer, values, class_index)
        predicted = model.predict_proba(values)[:, class_index]
        error = float(np.max(np.abs(base + part.sum(axis=1) - predicted)))
        maximum_error = max(maximum_error, error)
        if error > 1e-6:
            raise ValueError(f"TreeSHAP probability additivity failed: {error}")
        phi[offset:offset + len(selected)] = part
        scores[offset:offset + len(selected)] = predicted
        print(f"  Explained {offset + len(selected):,}/{len(test_ids):,} samples", flush=True)
    phi.flush()
    compute_seconds = time.perf_counter() - start
    score_file = model_path.parent / "test_scores.npy"
    saved_score_error = None
    if score_file.exists():
        saved = np.load(score_file, mmap_mode="r", allow_pickle=False)[test_ids]
        saved_score_error = float(np.max(np.abs(saved - scores)))
        if not np.isfinite(saved_score_error) or saved_score_error > 1e-12:
            raise ValueError("explained CART scores differ from the saved held-out predictions")
    threshold = bundle["thresholds"]["primary"]
    predicted_labels = (scores >= threshold).astype(int)
    with (dataset / "rows.csv").open(newline="") as stream:
        provenance = list(csv.DictReader(stream))
    sample_fields = ["row_id", "sample_id", "run", "source_row", "true_label", "predicted_label",
                     "outcome", "common_eligible", "attack_probability", "base_probability", "threshold"]
    sample_fields += FEATURES + [f"shap__{name}" for name in FEATURES]
    with (output / "samples.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=sample_fields)
        writer.writeheader()
        for row, idx in enumerate(test_ids):
            truth, predicted = int(data["y"][idx]), int(predicted_labels[row])
            info = provenance[idx]
            writer.writerow({"row_id": int(idx), "sample_id": info["sample_id"], "run": info["run"],
                             "source_row": info["source_row"], "true_label": truth,
                             "predicted_label": predicted,
                             "outcome": {(0, 0): "TN", (0, 1): "FP", (1, 0): "FN", (1, 1): "TP"}[(truth, predicted)],
                             "common_eligible": int(data["common"][idx]),
                             "attack_probability": float(scores[row]), "base_probability": base,
                             "threshold": threshold,
                             **dict(zip(FEATURES, map(int, data["x"][idx]))),
                             **{f"shap__{name}": float(phi[row, j]) for j, name in enumerate(FEATURES)}})
    global_rows, workloads = _importance(phi, data, test_ids, meta)
    _write_table(output / "global_importance.csv", global_rows)
    _write_table(output / "workloads.csv", workloads)
    _plots(output, phi, np.asarray(data["x"][test_ids]), global_rows, workloads)
    if fingerprint(model_path)["sha256"] != model_hash["sha256"]:
        raise ValueError("saved classifier changed during explanation")
    report = {"model": "decision_tree", "features": FEATURES,
              "explained_output": "attack-class predict_proba, before thresholding",
              "feature_perturbation": "interventional", "approximate": False,
              "nsamples": "not applicable to exact TreeExplainer",
              "background_population": "actual CART fitting cohort; training rows only",
              "background_pool_size": len(fit_ids), "requested_background_size": background_size,
              "actual_background_size": len(explainer.data),
              "background_sampling": "none" if len(background_ids) == len(fit_ids) else "uniform without replacement",
              "test_population": test_population, "explained_samples": len(test_ids),
              "common_samples": int(data["common"][test_ids].sum()),
              "all_test_samples": int((data["split"] == 2).sum()),
              "base_probability": base, "background_mean_probability": background_mean,
              "threshold": threshold, "max_additivity_error": maximum_error,
              "saved_prediction_max_error": saved_score_error,
              "compute_seconds": compute_seconds, "seed": seed,
              "tree": {"nodes": int(model.tree_.node_count), "leaves": int(model.get_n_leaves()),
                       "depth": int(model.get_depth())},
              "versions": {name: importlib.metadata.version(name) for name in ("shap", "numpy", "scikit-learn")},
              "dataset_manifest": dataset_hash, "model_artifact": model_hash,
              "explanation_source": fingerprint(__file__),
              "files": {p.name: fingerprint(p) for p in output.iterdir() if p.is_file()}}
    write_json(output / "explanation.json", report)
    _report(output, report, global_rows)
    if (experiment / "test_summary.json").exists():
        from .experiment import _write_report
        results = json.loads((experiment / "test_summary.json").read_text())
        _write_report(experiment, config, meta, results)
    print(f"Saved {len(test_ids):,} exact TreeSHAP explanations to {output}", flush=True)
    return output


def _report(output, report, global_rows):
    lines = ["# CART TreeSHAP explanation", "",
             f"Explained **{report['explained_samples']:,} test samples** using **{report['actual_background_size']:,} training background rows**.", "",
             "The explained function is the frozen CART's attack probability. The saved scaler is applied to the same seven native counter features; plotted feature values remain native counts.", "",
             f"Background: {report['background_population']}. Sampling: {report['background_sampling']}. "
             f"Common benchmark subset: {report['common_samples']:,} samples.", "",
             f"Baseline attack probability: {report['base_probability']:.8g}. "
             f"Frozen classification threshold: {report['threshold']:.8g}.", "",
             "Exact interventional TreeSHAP is used with `approximate=False`; no KernelExplainer `nsamples` budget applies. The Independent masker's maximum is explicitly set to the requested background size, preventing its default background subsampling.", "",
             f"Maximum probability reconstruction error: {report['max_additivity_error']:.3g}. "
             f"TreeSHAP construction and computation: {report['compute_seconds']:.2f} seconds.", "",
             "| Rank | Counter | Mean absolute SHAP | Mean signed SHAP |", "|---|---|---:|---:|"]
    for row in global_rows:
        lines.append(f"| {row['rank']} | {row['feature']} | {row['mean_abs_shap']:.6f} | {row['mean_signed_shap']:.6f} |")
    lines += ["", "## Interpretation", "",
              "- Positive contributions raise the attack probability relative to this background; negative contributions lower it. Values add to a probability, not a thresholded label.",
              "- Rankings use mean absolute SHAP. Signed means are reported separately because opposing contributions can cancel.",
              "- `global_importance.csv` also reports the common test subset and an equal-workload mean, separately from the sample-weighted mean.",
              "- All requested test rows are explained. Chunk size controls memory and progress reporting, not the number of explained rows.",
              "- Exactness is relative to this empirical background and the interventional definition. It does not resolve correlated-counter assumptions or establish causal attack mechanisms.",
              "- These are explanations of the actual CART, not a surrogate explanation of the other detectors. Existing same-execution split and trace-label limitations still apply.",
              "- Original model scores determine binary predictions; tiny numerical reconstruction error must not change labels at an exact threshold boundary.", "",
              "## Files", "",
              "`samples.csv` contains every sample's source ID, native counts, probability, label, outcome and seven SHAP values. "
              "`shap_values.npy` is ordered by `test_ids.npy`; `background_ids.npy` records every reference row. "
              "`explanation.json` records hashes, configuration, timing, coverage and numerical checks. "
              "Global, summary and workload plots are available as PNG and PDF.", ""]
    (output / "REPORT.md").write_text("\n".join(lines))
