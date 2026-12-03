#!/usr/bin/env python3
"""Inspect LLMSC source fingerprints and data contracts without running its code."""

import argparse
import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import pickletools
import struct
import zipfile


LLMSC_SOURCES = (
    "README.md",
    "perf/README",
    "perf/utils.py",
    "perf/event_open_user.c",
    "perf/Makefile",
    "perf/data_collection.py",
    "perf/data_collection_attacks_bastion.py",
    "perf/data_collection_attacks_bastion_functional.py",
    "perf/data_collection_benigns_bastion.py",
    "perf/data_collection_cloud_bastion.py",
    "perf/data_collection_generated.py",
    "perf/data_split_and_preprocess_benigns.py",
    "detector/preprocess.py",
    "detector/utils.py",
    "detector/loaddata.py",
    "detector/SeqGenerator.py",
    "detector/detector.py",
    "detector/LSTMAD.py",
    "detector/ADbenchmark.py",
    "detector/pretrain_model.ipynb",
    "detector/pretrain_model_yilong.ipynb",
    "detector/kernel_estimation_RED_none.ipynb",
    "detector/known_attack_detection_none.ipynb",
    "detector/benign_program_detection.ipynb",
    "detector/cloudshield.ipynb",
    "detector/cloudshield-v2.ipynb",
    "detector/cloudshield_usenix.ipynb",
    "detector/cloudshield_shap_analysis.ipynb",
    "detector/cloudshield_single.py",
    "detector/cloudshield_naive.py",
    "explanability/SHAP.py",
    "explanability/shap.ipynb",
    "explanability/streamlined_analyze.py",
    "explanability/further_analyze.py",
    "explanability-retrain/SHAP.py",
    "auto/plugins/data_collection.py",
    "auto/plugins/detection_analysis.py",
    "functional_finder.py",
    "analyze_attack_distribution.py",
    "openai/fine-tune/genjsonl.py",
)

SAMPLER_SOURCES = (
    "CLAUDE.md",
    "events_aegis.conf",
    "module/pmu_api.h",
    "module/sample_buffer.h",
    "module/intel.c",
    "module/pmu_sync_sample_main.c",
    "textreader.cpp",
    "simpoint_filter.py",
    "simpoint_run.sh",
)

ARTIFACTS = (
    "perf/data_bastion/none/10000us/train_normal.npy",
    "perf/data_bastion/none/10000us/ref_and_val_normal.npy",
    "perf/data_bastion/none/10000us/test_normal.npy",
    "perf/data_bastion/none_same_core/10000us/test_abnormal_spectrev1.npy",
    "perf/data_bastion/none_same_core/10000us/test_normal_with_600perlbench_s_part1.npy",
    "perf/data_bastion/none_same_core/10000us/train_normal_with_mltrain.npy",
    "detector/preprocessed_bastion/pred_errors/none/none/test_abnormal_spectrev1.npy",
    "detector/preprocessed_bastion/pred_errors/none/none/test_normal_with_600perlbench_s_part1.npy",
    "detector/preprocessed_bastion/pred_errors/none/none/train_normal_with_mltrain.npy",
    "detector/preprocessed_bastion/attack_kde/none/none/test_abnormal_spectrev1.npy",
    "train.npy",
    "detector/checkpoints/KnownAttackDetectorNone.ckpt",
)

SCHEMA_DIRECTORIES = (
    "perf/data_bastion/none_same_core/10000us",
    "detector/preprocessed_bastion/pred_errors/none/none",
    "detector/preprocessed_bastion/attack_kde/none/none",
)


def fingerprint(path):
    if not path.is_file():
        return {"exists": False}
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return {"exists": True, "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def array_header(path):
    """Read only the .npy header; never deserialize objects or load array data."""
    with path.open("rb") as stream:
        if stream.read(6) != b"\x93NUMPY":
            raise ValueError(f"Not an NPY file: {path}")
        major, _minor = stream.read(2)
        length_size = 2 if major == 1 else 4
        length_format = "<H" if major == 1 else "<I"
        length = struct.unpack(length_format, stream.read(length_size))[0]
        encoding = "utf-8" if major == 3 else "latin1"
        return ast.literal_eval(stream.read(length).decode(encoding))


def checkpoint_scalars(path):
    """Read scalar pickle instructions statically, without pickle.load/torch."""
    if not zipfile.is_zipfile(path):
        return {"format": "not a PyTorch ZIP checkpoint; not inspected"}
    with zipfile.ZipFile(path) as archive:
        member = next(name for name in archive.namelist() if name.endswith("data.pkl"))
        operations = list(pickletools.genops(archive.read(member)))
    wanted = {"Nfeatures", "input_size", "hidden_size", "num_layers", "th",
              "RED_collection_len", "RED_points"}
    numbers = {"BININT", "BININT1", "BININT2", "INT", "LONG", "LONG1", "LONG4",
               "FLOAT", "BINFLOAT"}
    memo = {"BINPUT", "LONG_BINPUT", "MEMOIZE", "PUT"}
    values = {}
    for index, (operation, argument, _position) in enumerate(operations):
        if operation.name not in {"BINUNICODE", "SHORT_BINUNICODE", "UNICODE"}:
            continue
        if argument not in wanted:
            continue
        for following, value, _ in operations[index + 1:]:
            if following.name in memo:
                continue
            if following.name in numbers:
                values.setdefault(argument, value)
            break
    return values


def inspect(llmsc_root, sampler_root, as_of):
    artifacts = {}
    for relative in ARTIFACTS:
        path = llmsc_root / relative
        entry = fingerprint(path)
        if entry["exists"] and path.suffix == ".npy":
            entry["npy_header"] = array_header(path)
        elif entry["exists"] and path.suffix == ".ckpt":
            entry["static_scalar_metadata"] = checkpoint_scalars(path)
        artifacts[relative] = entry

    schemas = {}
    for relative in SCHEMA_DIRECTORIES:
        directory = llmsc_root / relative
        counts = Counter()
        for path in sorted(directory.glob("*.npy")):
            header = array_header(path)
            counts[(str(header["descr"]), tuple(header["shape"][1:]))] += 1
        schemas[relative] = {
            "exists": directory.is_dir(),
            "schemas": [{"dtype": dtype, "shape_after_time_axis": tail,
                         "file_count": count}
                        for (dtype, tail), count in sorted(counts.items())],
        }

    split_hashes = [artifacts[path].get("sha256") for path in ARTIFACTS[:3]]
    return {
        "as_of": as_of,
        "scope": "Read-only source hashes, NPY headers and static checkpoint scalar metadata; no experiments executed",
        "roots": {"llmsc": str(llmsc_root), "sampler": str(sampler_root)},
        "sources": {
            "llmsc": {name: fingerprint(llmsc_root / name) for name in LLMSC_SOURCES},
            "sampler": {name: fingerprint(sampler_root / name) for name in SAMPLER_SOURCES},
        },
        "representative_artifacts": artifacts,
        "normal_train_ref_test_byte_identical": (
            len(set(split_hashes)) == 1 if all(split_hashes) else None
        ),
        "schema_inventory": schemas,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--llmsc-root", type=Path, default=Path("/myproject/LLMSC"))
    parser.add_argument("--sampler-root", type=Path,
                        default=Path(__file__).resolve().parents[3])
    parser.add_argument("--as-of", help="Optional review date; supplied explicitly, not inferred from host time")
    args = parser.parse_args()
    if not args.llmsc_root.is_dir():
        parser.error(f"LLMSC root does not exist: {args.llmsc_root}")
    if not args.sampler_root.is_dir():
        parser.error(f"Sampler root does not exist: {args.sampler_root}")
    print(json.dumps(inspect(args.llmsc_root.resolve(), args.sampler_root.resolve(),
                             args.as_of), indent=2))


if __name__ == "__main__":
    main()
