"""Fit/calibrate first; evaluate frozen artifacts separately on held-out samples."""

import csv
import importlib.metadata
import json
import resource
import time
from pathlib import Path

import joblib
import numpy as np
import torch
from sklearn.metrics import roc_auc_score
from threadpoolctl import threadpool_limits

from .cloudshield import CounterPredictor, fit_kde, fit_predictor, kde_scores, prediction_errors
from .data import FEATURES, SCHEMA_VERSION, SPLITS, fingerprint, load_dataset, training_cohort, write_json
from .metrics import calibrate, metrics, plot_curves, save_curves
from .models import FeedForward, MODEL_NAMES, SOURCES, configurations, fit_candidate, point_scores


def save_bundle(bundle, directory):
    directory = Path(directory)
    state = dict(bundle)
    if bundle["name"] in ("mlp", "cloudshield"):
        torch.save(bundle["model"].state_dict(), directory / "weights.pt")
        del state["model"]
    joblib.dump(state, directory / "model.joblib")


def load_bundle(directory):
    directory = Path(directory)
    bundle = joblib.load(directory / "model.joblib")
    if bundle.get("schema_version") != SCHEMA_VERSION or bundle.get("features") != FEATURES:
        raise ValueError("saved detector uses an incompatible schema or feature order")
    if bundle["name"] in ("mlp", "cloudshield"):
        cls = FeedForward if bundle["name"] == "mlp" else CounterPredictor
        model = cls(hidden=bundle["params"]["hidden"])
        model.load_state_dict(torch.load(directory / "weights.pt", map_location="cpu", weights_only=True))
        model.eval()
        bundle["model"] = model
    return bundle


def _predict_split(bundle, data, split, chunk_size=4096):
    scores = np.full(len(data["x"]), np.nan)
    if bundle["name"] == "cloudshield":
        return kde_scores(bundle, prediction_errors(bundle, data, split=split), chunk_size)
    ids = np.flatnonzero(data["split"] == split)
    for start in range(0, len(ids), chunk_size):
        part = ids[start:start + chunk_size]
        scores[part] = point_scores(bundle, data["x"][part], chunk_size)
    return scores


def write_predictions(path, data, meta, ids, scores, threshold):
    row_path = Path(meta["dataset_path"]) / "rows.csv"
    with row_path.open(newline="") as stream:
        provenance = list(csv.DictReader(stream))
    with Path(path).open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["row_id", "sample_id", "run", "split", "source_row", "true_label",
                         "attack_score", "predicted_label", "common_eligible"])
        for i in ids:
            row = provenance[i]
            writer.writerow([int(i), row["sample_id"], row["run"], row["split"], row["source_row"],
                             int(data["y"][i]), float(scores[i]), int(scores[i] >= threshold),
                             int(data["common"][i])])


def _methodology(meta, seed, epochs, threads):
    return {"schema_version": SCHEMA_VERSION, "features": FEATURES,
            "dataset_manifest": fingerprint(Path(meta["dataset_path"]) / "manifest.json"),
            "seed": seed, "epochs_budget": epochs, "threads": threads,
            "model_selection": "maximum validation ROC-AUC; grid order breaks ties; neural checkpoint uses validation loss",
            "threshold_selection": "closest validation FPR/FNR; max-F1 threshold saved separately",
            "primary_population": "common eligible test sample IDs; no run-level classification threshold",
            "cohort_policy": "all PoC training samples plus up to the same count of benign rows, round-robin across workloads, without replacement",
            "versions": {name: importlib.metadata.version(name) for name in
                         ("numpy", "scipy", "scikit-learn", "torch", "joblib", "matplotlib")},
            "source_files": {p.name: fingerprint(p) for p in Path(__file__).parent.glob("*.py")},
            "limitations": meta["limitations"]}


def train(dataset, output, names=MODEL_NAMES, seed=42, epochs=30, threads=2):
    if epochs < 1 or threads < 1 or not names or len(set(names)) != len(names):
        raise ValueError("epochs/threads must be positive and models must be distinct")
    if any(n not in MODEL_NAMES for n in names):
        raise ValueError("unknown detector")
    output = Path(output)
    if output.exists():
        raise ValueError(f"experiment already exists: {output}; use a new directory")
    data, meta = load_dataset(dataset)
    meta = {**meta, "dataset_path": str(Path(dataset).resolve())}
    cohort = training_cohort(data, seed)
    val_ids = np.flatnonzero((data["split"] == 1) & data["common"])
    output.mkdir(parents=True)
    np.save(output / "training_cohort.npy", cohort)
    manifest = _methodology(meta, seed, epochs, threads)
    manifest.update({"models": list(names), "cohort_counts": {
        "attack": int((data["y"][cohort] == 1).sum()),
        "benign": int((data["y"][cohort] == 0).sum())}, "dataset": meta["dataset_path"]})
    write_json(output / "experiment.json", manifest)
    results = {}
    with threadpool_limits(limits=threads):
        for name in names:
            print(f"Fitting {name}", flush=True)
            start = time.perf_counter()
            candidates, best, best_auc, selected_scores = [], None, -np.inf, None
            if name == "cloudshield":
                predictor, attack_errors = fit_predictor(data, seed, epochs, threads)
                validation_errors = prediction_errors(predictor, data, split=1)
                iterator = (({"bandwidth": b}, fit_kde(predictor, attack_errors, b))
                            for b in (0.01, 0.1, 0.5, 1.0))
            else:
                iterator = ((params, fit_candidate(name, params, data, cohort, val_ids,
                                                   seed, epochs, threads))
                            for params in configurations(name))
            for params, bundle in iterator:
                scores = (kde_scores(bundle, validation_errors)[val_ids] if name == "cloudshield"
                          else point_scores(bundle, data["x"][val_ids]))
                if not np.isfinite(scores).all():
                    raise ValueError(f"{name}: missing validation scores on common sample IDs")
                auc = float(roc_auc_score(data["y"][val_ids], scores))
                candidates.append({"params": bundle["params"], "validation_roc_auc": auc})
                if best is None or auc > best_auc + 1e-12:
                    best, best_auc, selected_scores = bundle, auc, scores
            thresholds = calibrate(data["y"][val_ids], selected_scores)
            best.update({"thresholds": thresholds, "features": FEATURES,
                         "schema_version": SCHEMA_VERSION, "source_method": SOURCES[name]})
            directory = output / name
            directory.mkdir()
            save_bundle(best, directory)
            np.save(directory / "fit_ids.npy", best["fit_ids"])
            if "kde_fit_ids" in best:
                np.save(directory / "kde_fit_ids.npy", best["kde_fit_ids"])
            validation_scores = np.full(len(data["x"]), np.nan)
            validation_scores[val_ids] = selected_scores
            np.save(directory / "validation_scores.npy", validation_scores)
            write_predictions(directory / "validation_predictions.csv", data, meta, val_ids,
                              validation_scores, thresholds["primary"])
            save_curves(directory, "validation", data["y"][val_ids], selected_scores)
            report = {"name": name, "source_method": SOURCES[name], "params": best["params"],
                      "candidates": candidates, "thresholds": thresholds,
                      "fit_samples": len(best["fit_ids"]),
                      "kde_fit_samples": len(best.get("kde_fit_ids", [])),
                      "history": best["history"],
                      "training_and_selection_seconds": time.perf_counter() - start,
                      "process_peak_rss_kib_so_far": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      "validation": metrics(data["y"][val_ids], selected_scores, thresholds["primary"]),
                      "test_evaluated": False}
            write_json(directory / "fit.json", report)
            results[name] = report
            print(f"  validation AUC={best_auc:.4f}; threshold={thresholds['primary']:.6g}", flush=True)
    write_json(output / "training_summary.json", results)
    return results


def evaluate(experiment, dataset=None, threads=2, chunk_size=4096):
    experiment = Path(experiment)
    config = json.loads((experiment / "experiment.json").read_text())
    dataset = Path(dataset or config["dataset"])
    data, meta = load_dataset(dataset)
    if fingerprint(dataset / "manifest.json")["sha256"] != config["dataset_manifest"]["sha256"]:
        raise ValueError("evaluation dataset differs from the frozen experiment")
    meta = {**meta, "dataset_path": str(dataset.resolve())}
    ids = np.flatnonzero((data["split"] == 2) & data["common"])
    val_ids = np.flatnonzero((data["split"] == 1) & data["common"])
    results = {}
    torch.set_num_threads(threads)
    with threadpool_limits(limits=threads):
        for name in config["models"]:
            print(f"Evaluating {name}", flush=True)
            directory = experiment / name
            bundle = load_bundle(directory)
            start = time.perf_counter()
            scores = _predict_split(bundle, data, 2, chunk_size)
            elapsed = time.perf_counter() - start
            if not np.isfinite(scores[ids]).all():
                raise ValueError(f"{name}: missing test scores on common sample IDs")
            threshold = bundle["thresholds"]["primary"]
            all_ids = np.flatnonzero((data["split"] == 2) & np.isfinite(scores))
            per_run = []
            for run in meta["runs"]:
                subset = ids[data["run"][ids] == run["id"]]
                row = metrics(data["y"][subset], scores[subset], threshold)
                per_run.append({"run": run["name"], "label": run["label"], **row,
                                "total_test_samples": run["split_counts"]["test"],
                                "context_excluded": run["split_counts"]["test"] - len(subset)})
            mean_fpr = [r["fpr"] for r in per_run if r["label"] == 0 and r["fpr"] is not None]
            mean_fnr = [r["fnr"] for r in per_run if r["label"] == 1 and r["fnr"] is not None]
            result = {"name": name, "primary_common_samples": metrics(data["y"][ids], scores[ids], threshold),
                      "all_scorable_test_samples": metrics(data["y"][all_ids], scores[all_ids], threshold),
                      "max_f1_validation_threshold_reference": metrics(data["y"][ids], scores[ids],
                                                                       bundle["thresholds"]["max_f1_reference"]),
                      "equal_workload_mean_fpr": float(np.mean(mean_fpr)),
                      "equal_workload_mean_fnr": float(np.mean(mean_fnr)),
                      "coverage": {"total_test_samples": int((data["split"] == 2).sum()),
                                   "common_samples": len(ids), "scorable_samples": len(all_ids)},
                      "scoring_seconds": elapsed, "scorable_samples_per_second": len(all_ids) / elapsed,
                      "per_workload": per_run}
            np.save(directory / "test_scores.npy", scores)
            write_predictions(directory / "test_predictions.csv", data, meta, all_ids, scores, threshold)
            write_json(directory / "test.json", result)
            with (directory / "workloads.csv").open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(per_run[0]))
                writer.writeheader()
                writer.writerows(per_run)
            save_curves(directory, "test", data["y"][ids], scores[ids])
            val_scores = np.load(directory / "validation_scores.npy")[val_ids]
            plot_curves(directory, data["y"][val_ids], val_scores, data["y"][ids], scores[ids], bundle["thresholds"])
            results[name] = result
            print(f"  test F1={result['primary_common_samples']['f1']:.4f}, AUC={result['primary_common_samples']['roc_auc']:.4f}", flush=True)
    write_json(experiment / "test_summary.json", results)
    _write_report(experiment, config, meta, results)
    return results


def _write_report(experiment, config, meta, results):
    lines = ["# Sample-level detector experiment", "", f"Dataset: {config['dataset']}", "",
             f"Seven native features: {', '.join(FEATURES)}.", "",
             "Primary predictions use a validation-selected closest-equal-error threshold. "
             "All models use the same eligible test rows. No workload-level classification threshold is fitted.", "",
             "| Detector | Test samples | F1 | ROC-AUC | AP | FPR | FNR |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, result in results.items():
        m = result["primary_common_samples"]
        lines.append(f"| {name} | {m['samples']} | {m['f1']:.4f} | {m['roc_auc']:.4f} | "
                     f"{m['average_precision']:.4f} | {m['fpr']:.4f} | {m['fnr']:.4f} |")
    lines += ["", "## Interpretation and limits", ""]
    lines += [f"- {item}" for item in meta["limitations"]]
    lines += ["- CloudShield is the LLMSC known-attack LSTM/residual/KDE path, with seven new inputs. It does not reproduce the full two-stage cloud-service system.",
              "- Candidate settings are adaptations selected by validation ROC-AUC; these numbers are not directly comparable with published results on other hardware/features.",
              "- Workload CSVs summarize sample decisions. Their sample counts are not independent execution repetitions.",
              "- CART explanations use the frozen model and scaler, through `python3 -m detector explain`.", ""]
    explanation = experiment / "decision_tree" / "treeshap" / "REPORT.md"
    if explanation.exists():
        lines += ["## CART explainability", "", "[TreeSHAP report](decision_tree/treeshap/REPORT.md)", ""]
    (experiment / "REPORT.md").write_text("\n".join(lines))


def infer(experiment, dataset, name, output, chunk_size=4096):
    data, meta = load_dataset(dataset)
    meta = {**meta, "dataset_path": str(Path(dataset).resolve())}
    bundle = load_bundle(Path(experiment) / name)
    scores = np.full(len(data["x"]), np.nan)
    for split in range(len(SPLITS)):
        part = _predict_split(bundle, data, split, chunk_size)
        valid = np.isfinite(part)
        scores[valid] = part[valid]
    ids = np.flatnonzero(np.isfinite(scores))
    output = Path(output)
    if output.exists():
        raise ValueError(f"prediction output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    write_predictions(output, data, meta, ids, scores, bundle["thresholds"]["primary"])
    write_json(output.with_suffix(".coverage.json"), {"total": len(scores), "scored": len(ids),
               "no_context": int((~np.isfinite(scores)).sum()), "dataset_manifest": fingerprint(Path(dataset) / "manifest.json")})
