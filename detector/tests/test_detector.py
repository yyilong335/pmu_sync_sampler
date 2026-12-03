import csv
import json
from pathlib import Path

import numpy as np
import pytest
import torch
from sklearn.preprocessing import StandardScaler

from detector.cloudshield import CounterPredictor, fit_predictor, prediction_errors
from detector.data import (EVENTS, FEATURES, RAW_COLUMNS, SIM_COLUMNS, fingerprint, load_dataset,
                           prepare, read_poc, read_simpoint, sequence_ranges, training_cohort, write_json)
from detector.experiment import evaluate, infer, load_bundle, train
from detector.metrics import calibrate, metrics, threshold_curve
from detector.models import BENIGN_ONLY, MODEL_NAMES, point_scores


def numeric(pid, i, attack=False):
    count = (400 if attack else 40) + i % 11
    return [pid, 3, 52500, count, count // 2, count // 3, i % 3,
            count // 4, count // 5, count // 6, 120, 100, 49000, 3000, 2000,
            "taskset", "/usr/bin/taskset"]


def write_raw(path, rows):
    with path.open("w", newline="") as stream:
        csv.writer(stream, lineterminator="\n").writerows(rows)


def write_sim(path, rows, target=7):
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(SIM_COLUMNS)
        writer.writerows(rows)
    path.with_suffix(".log").write_text("period=50000 on CPU 3\n" + "".join(
        f"slot {i} {e[0]} {e[1]}\n" for i, e in enumerate(EVENTS)) + "bench rc=143\n")
    path.with_suffix(".summary").write_text(f"main pid {target}: user 123456\nstopped at the stop point\n")


@pytest.fixture
def capture_root(tmp_path):
    root = tmp_path / "results"
    pocs = root / "pocs"
    benign = root / "simpoint_round1"
    threads = root / "simpoint_threads"
    for path in (pocs, benign, threads):
        path.mkdir(parents=True)
    event_path = tmp_path / "events.conf"
    event_path.write_text("".join(f"{e[0]} {e[1]}\n" for e in EVENTS))
    runs = [{"name": "calibration"}]
    for run in range(2):
        name, pid = f"poc{run}", 10 + run
        rows = [numeric(pid, i, True) for i in range(120)]
        # An omitted task-interruption row must remain a sequence boundary.
        rows[55][0] = 0
        write_raw(pocs / f"{name}.csv", rows)
        write_raw(pocs / f"{name}.trimmed.csv", [r for r in rows if r[0] == pid])
        runs.append({"name": name, "tids": [pid], "returncode": 0, "reader_returncode": 0,
                     "timed_out": False, "trim": {"trim_exhausted": False},
                     "report": '{"unit":"signal","correct":0,"attempted":4}'})
    write_json(pocs / "MANIFEST.json", {"sampler": {"cpu": 3, "period_ref_cycles": 50000,
               "events_file": str(event_path)}, "runs": runs})
    for run in range(3):
        rows = []
        for i in range(120):
            block = i // 15
            p0 = block * 10000 + (i % 15) * 100
            rows.append([block, block * 10000, block * 10000 + 1500, p0, p0 + 100, 100]
                        + numeric(7, i))
        directory = threads if run == 2 else benign
        write_sim(directory / f"spec{run}.csv", rows)
    return root


@pytest.fixture
def prepared(capture_root, tmp_path):
    path = tmp_path / "prepared"
    prepare(capture_root, path)
    return path


def test_native_seven_features_and_source_ids(prepared, capture_root):
    data, meta = load_dataset(prepared)
    assert data["x"].shape == (598, 7)
    assert meta["features"] == FEATURES and len(FEATURES) == 7
    assert data["x"].dtype == np.uint32
    assert data["x"][0].tolist() == numeric(10, 0, True)[3:10]
    with (prepared / "rows.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert len({r["sample_id"] for r in rows}) == len(rows)
    assert set(r["split"] for r in rows) == {"train", "validation", "test"}
    assert len(meta["runs"]) == 5
    # Functional status is audited, not silently reinterpreted as a benign label.
    assert meta["runs"][0]["audit"]["capture"]["report"].find('"correct":0') > 0
    assert meta["excluded"][0]["run"] == "poc:calibration"
    assert all(r["source"]["sha256"] for r in meta["runs"])


def test_sequences_reset_at_raw_gaps_slices_and_partitions(prepared):
    data, _ = load_dataset(prepared)
    expected = np.zeros(len(data["x"]), bool)
    for lo, hi in sequence_ranges(data):
        assert np.unique(data["run"][lo:hi]).size == 1
        assert np.unique(data["split"][lo:hi]).size == 1
        assert np.unique(data["segment"][lo:hi]).size == 1
        expected[lo + 1:hi] = True
    assert np.array_equal(expected, data["common"])
    assert data["segment"][54] != data["segment"][55]
    for run in np.unique(data["run"]):
        split = data["split"][data["run"] == run]
        assert (np.diff(split) >= 0).all()


def test_overlap_alias_is_one_sample_with_all_source_rows(tmp_path):
    path = tmp_path / "spec.csv"
    a, b = numeric(7, 1), numeric(7, 2)
    write_sim(path, [[0, 0, 150, 100, 200, 50] + a,
                     [1, 150, 300, 100, 200, 50] + a,
                     [1, 150, 300, 200, 300, 100] + b])
    rows, audit = read_simpoint(path)
    assert len(rows) == 2 and audit["overlap_aliases_removed"] == 1
    assert rows[0]["source_rows"] == [2, 3]
    assert rows[0]["slices"] == ["0", "1"]
    assert rows[1]["segment"] != rows[0]["segment"]


def test_trimmed_rows_must_match_raw_order_and_preserve_gaps(tmp_path):
    rows = [numeric(7, i) for i in range(8)]
    raw, trimmed = tmp_path / "raw.csv", tmp_path / "trim.csv"
    write_raw(raw, rows)
    write_raw(trimmed, rows[:3] + rows[5:])
    records, _ = read_poc(raw, trimmed, {7})
    assert [r["source_row"] for r in records] == [1, 2, 3, 6, 7, 8]
    assert records[2]["segment"] != records[3]["segment"]
    write_raw(trimmed, rows[5:] + rows[:3])
    with pytest.raises(ValueError, match="ordered view"):
        read_poc(raw, trimmed, {7})


def test_raw_eof_underflow_is_not_trained(tmp_path):
    rows = [numeric(7, i) for i in range(5)]
    raw, trim = tmp_path / "raw.csv", tmp_path / "trim.csv"
    stale = numeric(7, 99)
    stale[3] = 2**32 - 50
    write_raw(raw, rows + [stale] + rows)
    write_raw(trim, rows)
    records, audit = read_poc(raw, trim, {7})
    assert len(records) == 5


def test_isolated_bad_delta_does_not_discard_valid_suffix(tmp_path):
    rows = [numeric(7, i) for i in range(8)]
    rows[3][6] = 2**32 - 50
    raw, trim = tmp_path / "raw.csv", tmp_path / "trim.csv"
    write_raw(raw, rows)
    write_raw(trim, rows)
    records, audit = read_poc(raw, trim, {7})
    assert [r["source_row"] for r in records] == [1, 2, 3, 5, 6, 7, 8]
    assert audit["rejected_rows"][0]["source_row"] == 4
    assert records[2]["segment"] != records[3]["segment"]


def test_simpoint_rejects_incompatible_event_and_tracks_partial_coverage(tmp_path):
    p = tmp_path / "spec.csv"
    write_sim(p, [[0, 0, 1000, 0, 100, 100] + numeric(7, 0)])
    p.with_suffix(".summary").write_text("main pid 7: user 100\nINPUT ENDED BEFORE THE STOP POINT\n")
    _, audit = read_simpoint(p)
    assert audit["partial_capture"]
    p.with_suffix(".log").write_text(p.with_suffix(".log").read_text().replace("0x81d0", "0x1234"))
    with pytest.raises(ValueError, match="slot 0"):
        read_simpoint(p)


def test_thread_zero_log_uses_main_pid_summary(tmp_path):
    p = tmp_path / "nab.csv"
    write_sim(p, [[0, 0, 1000, 0, 100, 100] + numeric(7, 0)])
    log = p.with_suffix(".log")
    log.write_text(log.read_text() + "thread=T.0\n")
    records, audit = read_simpoint(p)
    assert len(records) == 1 and audit["target_tid"] == 7


def test_cohort_is_unique_training_only_and_keeps_all_attacks(prepared):
    data, _ = load_dataset(prepared)
    ids = training_cohort(data)
    assert len(ids) == len(np.unique(ids))
    assert (data["split"][ids] == 0).all()
    assert set(ids[data["y"][ids] == 1]) == set(np.flatnonzero((data["split"] == 0) & (data["y"] == 1)))
    assert (data["y"][ids] == 0).sum() == (data["y"][ids] == 1).sum()
    assert np.array_equal(ids, training_cohort(data))


@pytest.mark.parametrize("scores", [np.ones(6), np.arange(6), -np.arange(6), np.array([0, 0, 1, 1, 1, 1])])
def test_thresholds_are_finite_even_without_exact_equality(scores):
    y = np.array([0, 0, 0, 1, 1, 1])
    selected = calibrate(y, scores)
    assert np.isfinite(selected["primary"])
    actual = metrics(y, scores, selected["primary"])
    assert actual["fpr"] == pytest.approx(selected["validation_fpr"])
    assert actual["fnr"] == pytest.approx(selected["validation_fnr"])
    curve = threshold_curve(y, scores)
    assert abs(actual["fpr"] - actual["fnr"]) == pytest.approx(np.min(abs(curve["fpr"] - curve["fnr"])))


def test_auc_does_not_depend_on_operating_threshold():
    y, s = np.array([0, 0, 1, 1]), np.array([0.1, 0.3, 0.2, 0.9])
    a, b = metrics(y, s, 0.15), metrics(y, s, 0.8)
    assert a["roc_auc"] == b["roc_auc"]
    assert a["f1"] != b["f1"]
    assert metrics(np.zeros(3, int), np.arange(3), 1)["roc_auc"] is None


def test_cloudshield_errors_align_with_target_and_keep_state_between_chunks(prepared):
    data, _ = load_dataset(prepared)
    scaler = StandardScaler().fit(data["x"][data["split"] == 0])
    torch.set_num_threads(1)
    bundle = {"model": CounterPredictor(hidden=4), "scaler": scaler}
    a = prediction_errors(bundle, data, chunk_size=1)
    b = prediction_errors(bundle, data, chunk_size=13)
    assert np.array_equal(np.isfinite(a).all(axis=1), data["common"])
    assert np.allclose(a, b, atol=1e-6, equal_nan=True)
    lo, hi = sequence_ranges(data)[0]
    with torch.no_grad():
        prediction, _ = bundle["model"](torch.tensor(scaler.transform(data["x"][lo:lo + 1])[None], dtype=torch.float32))
    expected = scaler.transform(data["x"][lo + 1:lo + 2])[0] - prediction[0, 0].numpy()
    assert np.allclose(a[lo + 1], expected)


def test_lstm_optimization_never_uses_attack_features(prepared):
    data, _ = load_dataset(prepared)
    first, _ = fit_predictor(data, seed=3, epochs=1, threads=1, hidden=4)
    changed = {k: np.array(v) for k, v in data.items()}
    changed["x"][(changed["split"] == 0) & (changed["y"] == 1)] *= 100
    second, _ = fit_predictor(changed, seed=3, epochs=1, threads=1, hidden=4)
    for key, value in first["model"].state_dict().items():
        assert torch.equal(value, second["model"].state_dict()[key])
    assert (data["y"][first["fit_ids"]] == 0).all()
    assert (data["y"][first["kde_fit_ids"]] == 1).all()


def test_prepared_hashes_detect_mutation(prepared):
    with (prepared / "x.npy").open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="changed"):
        load_dataset(prepared)


def test_all_detectors_train_reload_and_evaluate_without_test_calibration(prepared, tmp_path):
    experiment = tmp_path / "experiment"
    reports = train(prepared, experiment, epochs=2, threads=1)
    data, meta = load_dataset(prepared)
    assert set(reports) == set(MODEL_NAMES)
    assert not list(experiment.glob("*/test*.json"))
    val = np.flatnonzero((data["split"] == 1) & data["common"])
    frozen = {}
    for name in MODEL_NAMES:
        bundle = load_bundle(experiment / name)
        ids = bundle["fit_ids"]
        assert (data["split"][ids] == 0).all()
        if name in BENIGN_ONLY or name == "cloudshield":
            assert (data["y"][ids] == 0).all()
        assert np.allclose(bundle["scaler"].mean_, data["x"][ids].mean(axis=0))
        if name != "cloudshield":
            scores = point_scores(bundle, data["x"][val])
            assert np.allclose(scores, np.load(experiment / name / "validation_scores.npy")[val])
        frozen[name] = fingerprint(experiment / name / "model.joblib")["sha256"]
    results = evaluate(experiment, threads=1)
    assert len({r["primary_common_samples"]["samples"] for r in results.values()}) == 1
    assert (experiment / "REPORT.md").is_file()
    for name, result in results.items():
        assert frozen[name] == fingerprint(experiment / name / "model.joblib")["sha256"]
        assert result["primary_common_samples"]["samples"] == sum(r["common_counts"]["test"] for r in meta["runs"])
        assert (experiment / name / "curves.pdf").is_file()
        assert np.isfinite(result["primary_common_samples"]["roc_auc"])
    infer(experiment, prepared, "cloudshield", tmp_path / "inference.csv")
    assert json.loads((tmp_path / "inference.coverage.json").read_text())["no_context"] > 0
    with pytest.raises(ValueError, match="already exists"):
        train(prepared, experiment, epochs=1)
