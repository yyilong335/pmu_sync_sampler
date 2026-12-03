"""Sample-level metrics and finite validation-selected operating thresholds."""

import csv
from pathlib import Path

import numpy as np
from sklearn.metrics import (accuracy_score, average_precision_score, balanced_accuracy_score,
                             confusion_matrix, f1_score, precision_recall_curve,
                             precision_score, recall_score, roc_auc_score, roc_curve)


def threshold_curve(y, scores):
    y, scores = np.asarray(y), np.asarray(scores, dtype=float)
    if set(y) != {0, 1} or not np.isfinite(scores).all():
        raise ValueError("threshold selection requires both classes and finite scores")
    fpr, tpr, thresholds = roc_curve(y, scores, drop_intermediate=False)
    thresholds[~np.isfinite(thresholds)] = np.nextafter(scores.max(), np.inf)
    fnr = 1 - tpr
    positives, negatives = (y == 1).sum(), (y == 0).sum()
    tp, fp = tpr * positives, fpr * negatives
    denominator = 2 * tp + fp + positives - tp
    f1 = np.divide(2 * tp, denominator, out=np.zeros_like(tp), where=denominator > 0)
    return {"threshold": thresholds, "fpr": fpr, "fnr": fnr, "tpr": tpr, "f1": f1}


def calibrate(y, scores):
    curve = threshold_curve(y, scores)
    delta = np.abs(curve["fpr"] - curve["fnr"])
    candidates = np.flatnonzero(np.isclose(delta, delta.min(), rtol=0, atol=1e-12))
    error = (curve["fpr"] + curve["fnr"]) / 2
    candidates = candidates[np.isclose(error[candidates], error[candidates].min(), rtol=0, atol=1e-12)]
    equal_idx = candidates[np.argmax(curve["threshold"][candidates])]
    best_f1 = np.flatnonzero(np.isclose(curve["f1"], curve["f1"].max(), rtol=0, atol=1e-12))
    f1_idx = best_f1[np.argmax(curve["threshold"][best_f1])]
    return {"rule": "validation closest FPR/FNR; ties: lower balanced error, then higher threshold",
            "primary": float(curve["threshold"][equal_idx]),
            "validation_fpr": float(curve["fpr"][equal_idx]),
            "validation_fnr": float(curve["fnr"][equal_idx]),
            "exact_equal_error": bool(np.isclose(delta[equal_idx], 0, rtol=0, atol=1e-12)),
            "max_f1_reference": float(curve["threshold"][f1_idx])}


def metrics(y, scores, threshold):
    y, scores = np.asarray(y), np.asarray(scores, dtype=float)
    if not np.isfinite(scores).all() or not np.isfinite(threshold):
        raise ValueError("metrics require finite scores and threshold")
    pred = (scores >= threshold).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    two_classes = set(y) == {0, 1}
    return {"samples": len(y), "attack_samples": int((y == 1).sum()),
            "benign_samples": int((y == 0).sum()), "threshold": float(threshold),
            "tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp),
            "accuracy": float(accuracy_score(y, pred)) if len(y) else None,
            "balanced_accuracy": float(balanced_accuracy_score(y, pred)) if two_classes else None,
            "precision": float(precision_score(y, pred, zero_division=0)) if len(y) else None,
            "recall": float(recall_score(y, pred, zero_division=0)) if tp + fn else None,
            "f1": float(f1_score(y, pred, zero_division=0)) if len(y) else None,
            "macro_f1": float(f1_score(y, pred, labels=[0, 1], average="macro", zero_division=0)) if len(y) else None,
            "fpr": float(fp / (tn + fp)) if tn + fp else None,
            "fnr": float(fn / (tp + fn)) if tp + fn else None,
            "roc_auc": float(roc_auc_score(y, scores)) if two_classes else None,
            "average_precision": float(average_precision_score(y, scores)) if two_classes else None}


def _table(path, columns):
    with Path(path).open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(zip(*columns.values()))


def save_curves(directory, prefix, y, scores):
    directory = Path(directory)
    curve = threshold_curve(y, scores)
    _table(directory / f"{prefix}_thresholds.csv", curve)
    precision, recall, thresholds = precision_recall_curve(y, scores)
    _table(directory / f"{prefix}_precision_recall.csv",
           {"precision": precision, "recall": recall, "threshold": list(thresholds) + [""]})


def plot_curves(directory, validation_y, validation_scores, test_y, test_scores, thresholds):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 3, figsize=(13, 3.8))
    for label, y, scores in (("Validation", validation_y, validation_scores), ("Test", test_y, test_scores)):
        curve = threshold_curve(y, scores)
        axes[0].plot(curve["fpr"], curve["tpr"], label=f"{label}: AUC={roc_auc_score(y, scores):.3f}")
        operating = metrics(y, scores, thresholds["primary"])
        axes[0].scatter(operating["fpr"], 1 - operating["fnr"], s=30,
                        label=f"{label}: frozen threshold")
        precision, recall, _ = precision_recall_curve(y, scores)
        axes[1].plot(recall, precision, label=f"{label}: AP={average_precision_score(y, scores):.3f}")
    curve = threshold_curve(validation_y, validation_scores)
    for key in ("f1", "fpr", "fnr"):
        axes[2].plot(curve["threshold"], curve[key], label=key.upper())
    axes[2].axvline(thresholds["primary"], color="k", linestyle="--", label="Selected threshold")
    axes[2].axvline(thresholds["max_f1_reference"], color="grey", linestyle=":", label="Max-F1 reference")
    axes[0].set(xlabel="False-positive rate", ylabel="True-positive rate", title="ROC")
    axes[1].set(xlabel="Recall", ylabel="Precision", title="Precision–recall")
    axes[2].set(xlabel="Validation score threshold", ylabel="Rate", title="Operating points")
    # KDE log densities can have long negative tails. Keep the operating region
    # readable without dropping any candidate thresholds from the figure/CSV.
    axes[2].set_xscale("symlog", linthresh=1.0)
    for ax in axes:
        ax.legend(fontsize="small")
        ax.grid(alpha=0.2)
    fig.tight_layout()
    for extension in ("png", "pdf"):
        fig.savefig(Path(directory) / f"curves.{extension}", dpi=160)
    plt.close(fig)
