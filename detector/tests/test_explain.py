import csv
import json

import numpy as np
import pytest

from detector.data import FEATURES, fingerprint, load_dataset
from detector.experiment import load_bundle, train
from detector.explain import attack_values, explain, make_explainer
from test_detector import capture_root, prepared


def test_full_background_and_all_test_explanations_reconstruct_saved_tree(prepared, tmp_path):
    experiment = tmp_path / "experiment"
    train(prepared, experiment, names=("decision_tree",), epochs=1, threads=1)
    model_path = experiment / "decision_tree" / "model.joblib"
    before = fingerprint(model_path)["sha256"]
    output = explain(experiment, chunk_size=19)
    audit = json.loads((output / "explanation.json").read_text())
    data, meta = load_dataset(prepared)
    bundle = load_bundle(model_path.parent)
    background_ids = np.load(output / "background_ids.npy")
    test_ids = np.load(output / "test_ids.npy")
    phi = np.load(output / "shap_values.npy")
    assert len(background_ids) > 100  # Detect Independent's otherwise-silent default cap.
    assert np.array_equal(background_ids, bundle["fit_ids"])
    assert audit["actual_background_size"] == len(background_ids)
    assert (data["split"][background_ids] == 0).all()
    assert np.array_equal(test_ids, np.flatnonzero(data["split"] == 2))
    assert audit["explained_samples"] > audit["common_samples"]
    scores = bundle["model"].predict_proba(bundle["scaler"].transform(data["x"][test_ids]))[:, 1]
    assert phi.shape == (len(test_ids), len(FEATURES))
    assert np.allclose(phi.sum(axis=1) + audit["base_probability"], scores, atol=1e-6, rtol=0)
    assert before == fingerprint(model_path)["sha256"]
    assert audit["approximate"] is False
    assert audit["background_sampling"] == "none"
    with (output / "samples.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == len(test_ids)
    assert np.array_equal([int(r["predicted_label"]) for r in rows], scores >= bundle["thresholds"]["primary"])
    assert len({r["sample_id"] for r in rows}) == len(rows)
    with (output / "global_importance.csv").open() as stream:
        importance = list(csv.DictReader(stream))
    for row in importance:
        j = FEATURES.index(row["feature"])
        assert float(row["mean_abs_shap"]) == pytest.approx(np.abs(phi[:, j]).mean())
        assert float(row["mean_signed_shap"]) == pytest.approx(phi[:, j].mean())
    for name in ("global_importance", "summary", "workloads"):
        assert (output / f"{name}.png").is_file()
        assert (output / f"{name}.pdf").is_file()
    with pytest.raises(ValueError, match="already exists"):
        explain(experiment)


def test_exact_values_agree_when_test_chunk_size_changes(prepared, tmp_path):
    experiment = tmp_path / "experiment"
    train(prepared, experiment, names=("decision_tree",), epochs=1, threads=1)
    bundle = load_bundle(experiment / "decision_tree")
    data, _ = load_dataset(prepared)
    ids = np.flatnonzero(data["split"] == 2)[:17]
    background = bundle["scaler"].transform(data["x"][bundle["fit_ids"]])
    values = bundle["scaler"].transform(data["x"][ids])
    explainer = make_explainer(bundle["model"], background)
    full = attack_values(explainer, values, 1)
    chunks = np.concatenate([attack_values(explainer, part, 1) for part in np.array_split(values, 4)])
    assert np.allclose(full, chunks, atol=1e-12, rtol=0)


def test_optional_background_subsample_is_explicit_and_training_only(prepared, tmp_path):
    experiment = tmp_path / "experiment"
    train(prepared, experiment, names=("decision_tree",), epochs=1, threads=1)
    data, _ = load_dataset(prepared)
    output = explain(experiment, background_size=25, test_population="common", seed=7)
    audit = json.loads((output / "explanation.json").read_text())
    background = np.load(output / "background_ids.npy")
    assert len(background) == len(set(background)) == audit["actual_background_size"] == 25
    assert audit["background_sampling"] == "uniform without replacement"
    assert (data["split"][background] == 0).all()
    assert audit["explained_samples"] == int(((data["split"] == 2) & data["common"]).sum())
    with pytest.raises(ValueError, match="exceeds"):
        explain(experiment, output=tmp_path / "oversized", background_size=100000)


def test_explanation_rejects_a_different_prepared_dataset(prepared, tmp_path):
    experiment = tmp_path / "experiment"
    train(prepared, experiment, names=("decision_tree",), epochs=1, threads=1)
    manifest = prepared / "manifest.json"
    value = json.loads(manifest.read_text())
    value["extra_note"] = "modified metadata"
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="differs from the frozen"):
        explain(experiment)
