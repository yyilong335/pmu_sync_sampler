"""Seven native counter deltas per sample, with capture and sequence provenance."""

import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import numpy as np

EVENTS = [
    ("loads", "0x81d0", "MEM_INST_RETIRED.ALL_LOADS"),
    ("l1d_replacement", "0x0151", "L1D.REPLACEMENT"),
    ("stores", "0x82d0", "MEM_INST_RETIRED.ALL_STORES"),
    ("l1i_miss", "0x0283", "ICACHE_64B.IFTAG_MISS"),
    ("branches", "0x00c4", "BR_INST_RETIRED.ALL_BRANCHES"),
    ("llc_reference", "0x4f2e", "LONGEST_LAT_CACHE.REFERENCE"),
    ("llc_miss", "0x412e", "LONGEST_LAT_CACHE.MISS"),
]
FEATURES = [event[0] for event in EVENTS]
RAW_COLUMNS = ["pid", "core", "cyc"] + [f"d{i}" for i in range(11)] + [
    "handler_entry_ccnt", "cmdline", "exe"]
SIM_COLUMNS = ["slice", "start", "end", "p_prev", "p", "inside"] + RAW_COLUMNS
SPLITS = ("train", "validation", "test")
ARRAYS = ("x", "y", "run", "split", "segment", "common")
SCHEMA_VERSION = 2


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def fingerprint(path):
    path = Path(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return {"path": str(path.resolve()), "bytes": path.stat().st_size,
            "sha256": digest.hexdigest()}


def _numeric(fields, where):
    try:
        values = [int(v) for v in fields[:15]]
    except ValueError as exc:
        raise ValueError(f"{where}: non-integer counter field") from exc
    if len(values) != 15 or min(values) < 0:
        raise ValueError(f"{where}: expected 15 unsigned numeric fields")
    return values


def _underflow(values):
    return any(v >= 2**31 for v in values[3:13])


def read_poc(raw_path, trimmed_path, tids):
    """Reconcile the trimmed view with physical raw rows; never hide PID gaps."""
    raw = Path(raw_path).read_text().splitlines()
    selected = Path(trimmed_path).read_text().splitlines()
    records, cursor, segment, previous = [], 0, -1, None
    rejected = []
    for line_no, line in enumerate(raw, 1):
        values = _numeric(line.split(",", 15), f"{raw_path}:{line_no}")
        if cursor == len(selected) or line != selected[cursor]:
            continue
        cursor += 1
        if _underflow(values):
            # The new reader fixes stale EOF replay. An isolated bad counter
            # delta in a current capture must not discard the valid suffix.
            rejected.append({"source_row": line_no, "reason": "counter delta >= 2**31"})
            previous = None
            continue
        pid, core = values[:2]
        if pid not in tids or core != 3:
            raise ValueError(f"{trimmed_path}: row outside manifest TIDs / CPU 3")
        if previous != (line_no - 1, pid):
            segment += 1
        records.append({"values": values[3:10], "segment": segment,
                        "source_row": line_no, "source_rows": [line_no], "pid": pid,
                        "slices": [], "p_prev": "", "p": "", "inside": ""})
        previous = (line_no, pid)
    if cursor != len(selected):
        raise ValueError(f"{trimmed_path}: not an ordered view of valid raw rows")
    return records, {"raw_rows": len(raw), "trimmed_rows": len(selected),
                     "rejected_rows": rejected,
                     "sequence_evidence": "adjacent raw rows with the same TID"}


def _check_sim_log(log):
    if not re.search(r"period=50000\b", log) or "on CPU 3" not in log:
        raise ValueError("capture log does not establish CPU 3 / period 50000")
    for slot, (_, encoding, _) in enumerate(EVENTS):
        found = re.search(rf"slot\s+{slot}\s+\S+\s+(0x[0-9a-fA-F]+)", log)
        if not found or int(found[1], 16) != int(encoding, 16):
            raise ValueError(f"incompatible or missing event in slot {slot}")
    rc = re.search(r"bench rc=(-?\d+)", log)
    if not rc:
        rc = re.search(r"bench exited first, rc=(-?\d+)", log)
    if not rc or int(rc[1]) not in (0, 143):
        raise ValueError("benchmark did not complete or stop normally")


def read_simpoint(path):
    """Collapse overlap aliases of one PMI, retaining all source-row references."""
    path = Path(path)
    log_path, summary_path = path.with_suffix(".log"), path.with_suffix(".summary")
    log, summary = log_path.read_text(), summary_path.read_text()
    _check_sim_log(log)
    thread = re.search(r"thread=T\.(\d+)", log)
    if thread and int(thread[1]) != 0:
        target = re.search(rf"T\.{thread[1]}\s+tid\s+(\d+)", summary)
    else:
        target = re.search(r"main pid (\d+):", summary)
    if not target:
        raise ValueError("summary does not identify the watched TID")
    target_pid = int(target[1])
    records, seen, duplicates, rejected = [], {}, 0, Counter()
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != SIM_COLUMNS:
            raise ValueError(f"{path}: incompatible SimPoint CSV header")
        previous, segment = None, -1
        total = 0
        for line_no, row in enumerate(reader, 2):
            total += 1
            values = _numeric([row[c] for c in RAW_COLUMNS[:15]], f"{path}:{line_no}")
            p0, p = int(row["p_prev"]), int(row["p"])
            start, end, inside = (int(row[c]) for c in ("start", "end", "inside"))
            if inside != min(p, end) - max(p0, start) or inside <= 0:
                raise ValueError(f"{path}:{line_no}: inconsistent slice overlap")
            if p - p0 != values[11]:
                raise ValueError(f"{path}:{line_no}: instruction-position delta differs from d8")
            if values[0] != target_pid or values[1] != 3 or _underflow(values):
                rejected["non-target TID, CPU, or invalid delta"] += 1
                previous = None
                continue
            key = (values[0], p0, p)
            if key in seen:
                old, old_values = seen[key]
                if values != old_values:
                    raise ValueError(f"{path}:{line_no}: conflicting duplicate PMI")
                old["source_rows"].append(line_no)
                old["slices"].append(row["slice"])
                duplicates += 1
                continue
            # Same-slice instruction continuity is the strongest evidence retained
            # by these CSVs. Zero-user-instruction PMIs may still be absent.
            if previous != (values[0], row["slice"], p0):
                segment += 1
            record = {"values": values[3:10], "segment": segment,
                      "source_row": line_no, "source_rows": [line_no], "pid": values[0],
                      "slices": [row["slice"]], "p_prev": p0, "p": p,
                      "inside": inside}
            records.append(record)
            seen[key] = (record, values)
            previous = (values[0], row["slice"], p)
    missed = re.search(r"missed:\s*([\d,]+)", log)
    return records, {"csv_rows": total, "overlap_aliases_removed": duplicates,
                     "rejected_rows": dict(rejected), "target_tid": target_pid,
                     "coverage_summary": summary,
                     "missed_pmis_reported": int(missed[1].replace(",", "")) if missed else None,
                     "partial_capture": "INPUT ENDED BEFORE THE STOP POINT" in summary,
                     "sequence_evidence": "same slice, same TID, matching p_prev / p; not a PMI serial number",
                     "metadata_sources": [fingerprint(log_path), fingerprint(summary_path)]}


def _split_run(n):
    result = np.full(n, 2, dtype=np.int8)
    result[:n // 3] = 0
    result[n // 3:2 * n // 3] = 1
    return result


def sequence_ranges(data, split=None, label=None):
    """Return contiguous [start,end) ranges, resetting at capture and split boundaries."""
    if not len(data["x"]):
        return []
    cuts = np.flatnonzero(np.r_[True,
        (data["segment"][1:] != data["segment"][:-1]) |
        (data["split"][1:] != data["split"][:-1]) |
        (data["run"][1:] != data["run"][:-1])])
    return [(int(lo), int(hi)) for lo, hi in zip(cuts, np.r_[cuts[1:], len(data["x"])])
            if hi - lo >= 2 and (split is None or data["split"][lo] == split)
            and (label is None or data["y"][lo] == label)]


def prepare(results, output, benign_dirs=None):
    results, output = Path(results).resolve(), Path(output)
    if output.exists():
        raise ValueError(f"output already exists: {output}; use a new dataset directory")
    benign_dirs = benign_dirs or [results / "simpoint_round1", results / "simpoint_threads"]
    manifest_path = results / "pocs" / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text())
    sampler = manifest["sampler"]
    if sampler["cpu"] != 3 or sampler["period_ref_cycles"] != 50000:
        raise ValueError("PoC manifest has an incompatible sampling contract")
    events_path = Path(sampler["events_file"])
    if not events_path.exists():
        events_path = results.parent / "events_aegis.conf"
    encodings = [int(line.split()[1], 16) for line in events_path.read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    if encodings[:7] != [int(e[1], 16) for e in EVENTS]:
        raise ValueError("PoC event file differs from the seven-feature contract")
    captures, excluded = [], []
    for entry in manifest["runs"]:
        name = entry["name"]
        if name == "calibration":
            excluded.append({"run": "poc:calibration", "reason": "harness calibration control"})
            continue
        if (entry.get("timed_out") or entry.get("returncode") != 0
                or entry.get("reader_returncode") != 0 or entry.get("trim", {}).get("trim_exhausted")):
            excluded.append({"run": f"poc:{name}", "reason": "failed capture or exhausted trim",
                             "capture": entry})
            continue
        raw, trimmed = (manifest_path.parent / f"{name}{suffix}.csv" for suffix in ("", ".trimmed"))
        records, audit = read_poc(raw, trimmed, set(entry["tids"]))
        captures.append((f"poc:{name}", 1, trimmed, records,
                         {**audit, "capture": entry, "raw_source": fingerprint(raw)}))
    for directory in benign_dirs:
        directory = Path(directory).resolve()
        if not directory.is_dir():
            raise ValueError(f"missing benign dataset directory: {directory}")
        for path in sorted(directory.glob("*.csv")):
            run = f"{directory.name}:{path.stem}"
            try:
                records, audit = read_simpoint(path)
            except (ValueError, OSError) as exc:
                excluded.append({"run": run, "reason": str(exc), "source": fingerprint(path)})
                continue
            captures.append((run, 0, path, records, audit))
    vectors, rows, labels, run_ids, partitions, segments, runs = [], [], [], [], [], [], []
    segment_base = 0
    for name, label, source, records, audit in captures:
        if not records:
            excluded.append({"run": name, "reason": "no valid samples", "audit": audit})
            continue
        run_id, offset = len(runs), len(vectors)
        split = _split_run(len(records))
        for i, record in enumerate(records):
            vectors.append(record["values"])
            labels.append(label)
            run_ids.append(run_id)
            partitions.append(split[i])
            segments.append(segment_base + record["segment"])
            rows.append({"row_id": offset + i, "sample_id": f"{name}:{record['source_row']}",
                         "run": name, "label": label, "split": SPLITS[split[i]],
                         "source": str(source.resolve()),
                         **{k: record[k] for k in ("source_row", "source_rows", "pid", "slices", "p_prev", "p", "inside")}})
        segment_base += max(r["segment"] for r in records) + 1
        runs.append({"id": run_id, "name": name, "label": label,
                     "start": offset, "end": len(vectors), "samples": len(records),
                     "split_counts": {s: int((split == k).sum()) for k, s in enumerate(SPLITS)},
                     "source": fingerprint(source), "audit": audit})
        print(f"{name}: {len(records)} samples", flush=True)
    data = {"x": np.asarray(vectors, dtype=np.uint32), "y": np.asarray(labels, dtype=np.int8),
            "run": np.asarray(run_ids, dtype=np.int32), "split": np.asarray(partitions, dtype=np.int8),
            "segment": np.asarray(segments, dtype=np.int32)}
    if data["x"].ndim != 2 or data["x"].shape[1] != 7:
        raise ValueError("no usable seven-feature dataset")
    data["common"] = np.zeros(len(vectors), dtype=bool)
    for lo, hi in sequence_ranges(data):
        data["common"][lo + 1:hi] = True
    for split in range(3):
        if set(data["y"][(data["split"] == split) & data["common"]]) != {0, 1}:
            raise ValueError(f"{SPLITS[split]} lacks both classes with temporal context")
    output.mkdir(parents=True)
    for key, value in data.items():
        np.save(output / f"{key}.npy", value, allow_pickle=False)
    with (output / "rows.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]) + ["common_eligible"])
        writer.writeheader()
        for row, common in zip(rows, data["common"]):
            writer.writerow({**row, "source_rows": json.dumps(row["source_rows"]),
                             "slices": json.dumps(row["slices"]), "common_eligible": int(common)})
    for run in runs:
        mask = data["run"] == run["id"]
        run["common_counts"] = {s: int((mask & data["common"] & (data["split"] == i)).sum())
                                for i, s in enumerate(SPLITS)}
    meta = {"schema_version": SCHEMA_VERSION, "features": FEATURES, "events": EVENTS,
            "representation": "native per-record d0..d6 counts; no rates, smoothing, or summaries",
            "sampler": sampler, "poc_manifest": fingerprint(manifest_path),
            "event_file": fingerprint(events_path), "benign_dirs": [str(Path(p).resolve()) for p in benign_dirs],
            "split_policy": "chronological thirds within each execution, before preprocessing",
            "samples": len(vectors), "runs": runs, "excluded": excluded,
            "files": {p.name: fingerprint(p) for p in sorted(output.iterdir()) if p.is_file()},
            "limitations": [
                "Known-workload, same-execution held-out samples; not independent runs or unseen-family evaluation.",
                "PoC labels describe trace origin, not per-PMI leakage ground truth.",
                "SimPoint traces omit other regions and may omit zero-user-instruction PMIs; instruction continuity is not certified PMI adjacency.",
                "Capture-level missed-PMI counts cannot locate each loss; measured counter deltas are retained without fabricating samples.",
                "Counters include user and kernel work on CPU 3; PID filtering is not process-scoped counting.",
                "SimPoint weights and overlap instruction counts are metadata, not extra features or primary metric weights.",
            ]}
    write_json(output / "manifest.json", meta)
    return meta


def load_dataset(path):
    path = Path(path)
    meta = json.loads((path / "manifest.json").read_text())
    if meta.get("schema_version") != SCHEMA_VERSION or meta.get("features") != FEATURES:
        raise ValueError("dataset uses a different feature/schema contract; prepare schema v2")
    data = {name: np.load(path / f"{name}.npy", mmap_mode="r", allow_pickle=False) for name in ARRAYS}
    if data["x"].shape != (meta["samples"], 7) or any(len(a) != len(data["x"]) for a in data.values()):
        raise ValueError("dataset array shapes disagree with manifest")
    for name, recorded in meta["files"].items():
        if fingerprint(path / name)["sha256"] != recorded["sha256"]:
            raise ValueError(f"prepared dataset changed: {name}")
    return data, meta


def training_cohort(data, seed=42):
    """All training PoCs plus up to a matching count of uniformly allocated benign samples."""
    rng = np.random.default_rng(seed)
    attack = np.flatnonzero((data["split"] == 0) & (data["y"] == 1))
    benign = np.flatnonzero((data["split"] == 0) & (data["y"] == 0))
    pools = [rng.permutation(benign[data["run"][benign] == r]) for r in np.unique(data["run"][benign])]
    chosen, position = [], 0
    target = min(len(attack), len(benign))
    while len(chosen) < target:
        for pool in pools:
            if position < len(pool) and len(chosen) < target:
                chosen.append(int(pool[position]))
        position += 1
    return np.sort(np.r_[attack, chosen].astype(np.int64))
