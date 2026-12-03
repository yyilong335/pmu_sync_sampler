---
name: llmsc-detector
description: Understand and work with the local LLMSC CloudShield counter-based attack/benign detector, its training data and SHAP analysis, and its future migration to pmu_sync_sampler. Use for this research workflow, not unrelated classifiers or generic PMU development.
---

# LLMSC detector knowledge

## Objective and provenance

The user wants to classify PoC attacks and benign programs from performance
counter traces, retain explainability, and later migrate the measurement layer
from `/myproject/LLMSC/perf` to `/myproject/pmu_sync_sampler`.

This knowledge was reviewed on **2026-11-09** against local source, notebook
source cells, representative array headers/hashes, and static checkpoint metadata.
The original experiments were not rerun. LLMSC has no root Git repository; do not
infer a model's training provenance from its filename or a notebook's old output.
The saved [snapshot](references/source-snapshot.json) identifies the reviewed
files and artifacts. Treat it as historical evidence when the sources change.

Checkout update, **2026-12-02**: the separate seven-feature sampler pipeline now
exists in [detector/README.md](../../detector/README.md), including training,
evaluation, and CART TreeSHAP. The references below document the historical LLMSC
workflow and migration planning. The sampler now publishes its final queued and
partial buffers on stop, and `textreader` checks `fread` before processing a
buffer; the capture bugs recorded in the migration notes are no longer pending.

## Essential model of the project

```text
attack/ + bg_program/ + cloud_workload/
  -> perf/ Python orchestration -> event_open_user.c -> counter trace
  -> detector/preprocess.py -> smoothed [time, 35] .npy
  -> ordered feature selection + training-set standardization
  -> LSTM next-vector prediction -> signed per-feature prediction errors
  -> Gaussian KDE + calibrated threshold -> attack/benign decisions
  -> explanability/SHAP.py -> SHAP on the KDE decision in error space
```

- The detector directory is named **`detector/`**. The existing explainability
  directories are spelled **`explanability/`** and `explanability-retrain/`.
- The main neural model is a single-layer LSTM with a linear prediction head,
  trained on benign sequences by next-step mean squared error. The attack KDE
  is separately fitted on residual vectors from known PoCs. This is not a
  single supervised neural binary classifier.
- Distinguish the historical normal-anomaly KDE/KS paths, the benign-program
  KDE, and the later Bastion attack-KDE workflow. They use different score
  directions, calibration data, and sometimes different features/bandwidths.
- The reviewed checkpoint has 11 input features and 256 hidden units. The
  current ordered feature indices are `[0,26,1,13,3,19,15,28,2,6,31]`.
  Positional indices and event labels are insufficient to establish compatibility
  with a new sampler; verify encodings, privilege scope, intervals, and ordering.
- Existing train/reference/test artifacts are identical, some residual caches
  have a different feature width, and notebook variants disagree. Preserve these
  as known findings rather than treating old metrics as independent validation.
- SHAP usually explains thresholded attack-KDE outputs on signed residuals.
  A positive attribution increases the attack decision relative to its background;
  it is not a causal effect of changing a raw hardware counter.

## Read the relevant reference

| Task | Reference |
|---|---|
| Locate workloads, collectors, trace schemas, artifacts, and labels | [Architecture and data](references/architecture-and-data.md) |
| Train/reproduce a model, interpret scores, choose the correct notebook variant | [Training and detection](references/training-and-detection.md) |
| Explain classifications or inspect the retraining/analysis variants | [Explainability and related workflows](references/explainability.md) |
| Adapt this research to synchronous PMI sampling | [Migration contract and findings](references/migration.md) |

For current artifact shapes, source fingerprints, and checkpoint scalar metadata,
run the read-only inspector:

```bash
python3 skills/llmsc-detector/scripts/inspect_sources.py --as-of YYYY-MM-DD
```

It uses only the Python standard library, does not import LLMSC code, and does
not unpickle a checkpoint. Compare its JSON output to the saved snapshot. It
checks selected sources and data contracts, not model accuracy or runtime health.

## Applying this knowledge

When implementing a later migration, make the selected reference experiment and
feature schema explicit. Recollect/reprocess training, calibration, and test data
under the new sampling contract; fit the scaler, LSTM, KDE, threshold, and SHAP
background accordingly. Keep independent runs/workloads separated before smoothing
or constructing temporal sequences. Do not silently reuse historical checkpoints,
thresholds, cached residuals, or filenames as evidence of compatibility.

The knowledge task does not itself request migration, kernel changes, running
PoCs, or expensive training. Follow the user's current task scope when proceeding.
