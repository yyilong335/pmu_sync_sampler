# Sample-level attack/benign detectors

The detector consumes **seven native counter deltas per retained PMI record**.
Every scorable test sample receives an attack score and a binary label (`0` benign,
`1` attack). Workload tables summarize these sample decisions; they do not assign
one class to a whole execution.

## Run

From the repository root, using Python 3.10 or later:

```bash
python3 -m pip install -r detector/requirements.txt
python3 -m detector prepare
python3 -m detector train
python3 -m detector evaluate
python3 -m pytest detector/tests -q
```

`prepare` defaults to `results/pocs/MANIFEST.json`, `results/simpoint_round1`, and
`results/simpoint_threads`. It does not silently include older `multibench`,
calibration, microbenchmark, or stability captures. Override benign directories
with `--benign-dirs DIR [DIR ...]`.

The default prepared dataset is `detector/artifacts/samples_v2`; the experiment is
`detector/artifacts/detectors_v2`. Preparation/training refuse to overwrite an
existing destination. Use `--output` for a new experiment and pass matching
`--data` / `--experiment` paths to subsequent commands. Training defaults to seed
42, two CPU threads, and at most 30 neural epochs with validation early stopping.
The `--models` option selects any subset of the eleven names below.

```bash
python3 -m detector predict --experiment detector/artifacts/detectors_v2 \
  --data detector/artifacts/samples_v2 --model cloudshield \
  --output /tmp/cloudshield_predictions.csv
```

`train` fits and calibrates using training and validation data only. `evaluate`
loads those frozen artifacts and scores the test partition. Re-running evaluation
recomputes reports with the existing thresholds; it does not refit or recalibrate.
`predict` preserves the saved threshold and emits a coverage sidecar.

## Data contract

| Feature | Raw slot | Encoding | Meaning |
|---|---|---|---|
| loads | d0 | 0x81D0 | MEM_INST_RETIRED.ALL_LOADS |
| l1d_replacement | d1 | 0x0151 | L1D.REPLACEMENT, not demand-load misses |
| stores | d2 | 0x82D0 | MEM_INST_RETIRED.ALL_STORES |
| l1i_miss | d3 | 0x0283 | ICACHE_64B.IFTAG_MISS |
| branches | d4 | 0x00C4 | BR_INST_RETIRED.ALL_BRANCHES |
| llc_reference | d5 | 0x4F2E | LONGEST_LAT_CACHE.REFERENCE |
| llc_miss | d6 | 0x412E | LONGEST_LAT_CACHE.MISS |

CPU 3 and the configured 50,000-reference-cycle period are checked against capture
metadata. The GP events include user and kernel work. PID filtering does not make
the measurement process-scoped. `d7`, `d8`, `d9`, `d10`, PID, region identifiers,
instruction positions, and executable strings are not classifier features.
There is no cycle-rate conversion, smoothing, temporal concatenation, per-window
summary, fabricated padding sample, or dataset retention cap.

PoC trimmed rows are matched to physical raw CSV rows. Invalid large counter
deltas are excluded individually and break sequences; the valid suffix remains.
Failed captures and exhausted trims are excluded with reasons. Functional PoC
reports remain in the audit, independently of the trace-origin label.

The SimPoint schema prepends `slice,start,end,p_prev,p,inside` to the raw reader
schema. Event encodings and the watched TID are validated from each log/summary.
One PMI overlapping multiple slices is stored once, with all CSV-line and slice
aliases retained. Counts are not prorated by `inside`; primary classification
metrics do not use SimPoint cluster weights. Partial region coverage and reported
missed PMIs are retained in the audit.

Each execution is split chronologically at `floor(N/3)` and `floor(2N/3)` before
preprocessing. This is a known-workload, same-execution protocol, not an evaluation
of independent runs or unseen families. Standardization is fitted on each model's
training inputs only.

## Detector methods and adaptations

| Name | Fit and score |
|---|---|
| knn | Labelled samples; attack fraction among neighbours |
| decision_tree | Labelled samples; CART leaf attack proportion |
| svm | Labelled samples; SVM signed margin |
| logistic | Labelled samples; attack-class probability |
| perceptron | Labelled samples; linear perceptron margin |
| mlp | Labelled samples; one hidden layer of 32 ReLU units and a binary output |
| isolation_forest | Benign samples; negative normality score |
| one_class_svm | Benign samples; negative normality score |
| lof | Benign samples; negative novelty score (`novelty=True`) |
| pca | Benign samples; standardized-space reconstruction MSE |
| cloudshield | Benign next-vector LSTM; signed errors; known-attack Gaussian KDE |

The pointwise estimators use scikit-learn; MLP and LSTM use PyTorch. The algorithm
roster comes from the [2019 SoK, Section VII-B](https://www3.cs.stonybrook.edu/~mikepo/papers/hpc.sp19.pdf),
[PerSpectron, Sections V–VII](https://arxiv.org/html/2610.07691v1),
[Depoix–Altmeyer](https://www.cs.hs-rm.de/~kaiser/events/wamos2018/wamos18-proceedings.pdf#page=83),
[HPCache, Section 4](https://digital.library.adelaide.edu.au/server/api/core/bitstreams/1bb6bcf1-b660-4b34-91e7-bd469932ca25/content),
and [CloudShield's standalone comparisons](https://arxiv.org/pdf/2108.08977).
These are documented adaptations to this sampler, not full-system reproductions:

- The 2019 SoK uses Weka J48/IBk/SMO and four-PMI input vectors. This experiment
  uses individual samples. CART is supported by PerSpectron's comparison.
- The software perceptron does not reproduce PerSpectron's simulated hardware,
  selected internal signals, or binary feature encoding.
- The NN architecture adapts the small feedforward method to seven inputs.
- PCA uses reconstruction MSE; it is not a bit-for-bit PyOD PCA score reproduction.
- No standalone supervised LSTM classifier is included.

### CloudShield / LLMSC

The implementation follows the local LLMSC known-attack path documented in
`skills/llmsc-detector/references/training-and-detection.md`. A single-layer LSTM
with 256 hidden units and a seven-output linear head predicts the next standardized
counter vector. Benign-only mean squared error trains this predictor. The residual
is `e[t] = z[t] - predicted_z[t]`, retaining all seven signed components. A Gaussian
KDE fitted on training PoC residuals supplies the attack-likeness log density.

This omits the cloud-service normality gate and pause/recollection procedure. It
does not reuse legacy checkpoints, thresholds, residual caches, or scalers.

Training uses all available benign training sequences, shuffled in batches of 16,
with masked variable-length sequences and truncated backpropagation in chunks of
128 samples. State carries between chunks within a sequence and resets between
sequences. Adam uses learning rate 0.001, AMSGrad, gradient clipping at 5, and
patience 5; the best benign validation-MSE checkpoint is retained. These optimizer
and batching settings are explicit adaptations to the short retained regions.

Inference carries state within each retained sequence. Every execution, partition,
slice change, PID change, raw-row gap, or instruction-position gap resets state.
The score belongs to the predicted **target** sample; the first sample of each
sequence has no next-step prediction and is excluded from common evaluation.
SimPoint CSVs do not have original PMI serial numbers: even matching instruction
positions cannot rule out omitted zero-user-instruction PMIs or locate all capture
losses. The audit and experiment report state that temporal limitation.

## Fitting, selection, and thresholds

Pointwise models share a deterministic training cohort: all training PoC rows,
plus up to an equal number of benign rows, allocated round-robin across workloads
without replacement. If fewer benign rows exist, all are retained and the actual
imbalance is reported. Benign-only estimators fit the benign portion. CloudShield
instead retains contiguous benign sequences; its actual fitting IDs and the
training attack IDs used for KDE are saved separately. Validation/test are never
subsampled to balance classes.

The declared validation search is:

- kNN: 3, 5, 11 neighbours.
- CART: depths 4, 8, unlimited, with minimum leaf size 2.
- SVM: linear/RBF, C=1, gamma=scale.
- Logistic: C=0.1, 1, 10.
- Perceptron: L2 alpha=0.0001, 0.001; at most 1000 iterations.
- MLP: hidden width 32, Adam learning rate 0.001, batches of 128, patience 5.
- Isolation Forest: 1000 trees, sklearn's automatic per-tree sample size.
- One-class SVM: RBF, nu=0.01, 0.1, gamma=scale.
- LOF: 20, 500 neighbours, limited to available benign training neighbours.
- PCA: 1, 3, 5, 6 retained components, limited by training rank.
- Attack KDE: Gaussian bandwidth 0.01, 0.1, 0.5, 1.0 in standardized residual space.

Maximum validation ROC-AUC selects the configuration; grid order breaks ties.
Neural checkpoint selection uses validation BCE (MLP) or benign MSE (LSTM).
The primary threshold minimizes the validation difference between FPR and FNR,
then balanced error, then prefers the higher threshold. Report actual rates if
exact equality is unavailable; there is no infinite-threshold fallback. A separate
maximum-validation-F1 reference threshold is frozen at the same time. Neither
threshold is fitted on test data. ROC-AUC is computed from scores across thresholds
and does not change when an operating threshold changes.

## Artifacts and reporting

The prepared dataset has checksummed `.npy` arrays, `rows.csv`, and `manifest.json`.
`rows.csv` maps each stable sample ID to source CSV line(s), workload, partition,
watched TID and slice aliases. Array loading uses memory mapping and validates
prepared-file hashes. Schema-v1 pilot artifacts are rejected.

An experiment records source hashes, package versions, settings, fitting IDs,
candidate results, validation curves, neural histories and reloadable model state.
`evaluate` writes per-detector:

- `test_predictions.csv`: scorable samples with score, label, source ID and common
  eligibility; no-context samples are counted in the coverage report.
- `test.json`: F1, macro F1, precision, recall, confusion counts, FPR/FNR, ROC-AUC
  and average precision, plus the separately frozen maximum-F1 reference result.
- `workloads.csv`: per-workload sample error rates and coverage.
- Validation/test ROC and precision–recall CSVs, threshold curves, and PNG/PDF plots.
- `REPORT.md` and `test_summary.json` in the experiment root.

All primary comparisons use the same context-eligible test IDs, regardless of
which model is selected. Pointwise all-scorable results are supplementary. Workload
summaries include mean FPR across benign workloads and mean FNR across PoCs; ROC-AUC
and AP are null for single-class subsets. Consecutive samples are correlated, so
sample counts are not independent repetitions. Offline scoring throughput is not
online attack-detection latency or evidence of detection before leakage.

## CART TreeSHAP

```bash
python3 -m detector explain
```

This explains the saved CART's **attack-class probability**, using exact
interventional TreeSHAP (`approximate=False`). No model, scaler or classification
threshold is refitted. By default it uses every row in the CART's actual fitting
cohort as background and explains every held-out test sample. The current dataset
has 11,946 fitting rows and 12,095 test rows, including the 11,763 common benchmark
rows. The output records common eligibility so both populations can be analysed.

Default output: `artifacts/detectors_v2/decision_tree/treeshap`. Use `--output`
for a new explanation run; an existing directory is never overwritten.
`--test-population common` restricts explanation to the shared benchmark test
population. `--background-size N` explicitly samples N fitting rows without
replacement; omitting it retains the complete fitting cohort. `--chunk-size`
controls computation batches, not explanation coverage.

Three different quantities must be distinguished:

| Quantity | Meaning | This implementation |
|---|---|---|
| Background size | Reference rows used to integrate missing features | Whole CART fitting cohort by default |
| Explained rows | Predictions receiving an attribution vector | Whole test partition by default |
| KernelExplainer `nsamples` | Feature-subset/model-evaluation budget per explained prediction | Not applicable to exact TreeExplainer |

SHAP's Independent masker defaults to at most 100 background rows. We explicitly
set `max_samples` to the selected background size and verify the internal rows,
preventing silent background subsampling. A complete background removes this
subsampling approximation relative to the chosen fitting population, but does not
resolve dependence assumptions between correlated hardware counters. A larger
background is not inherently a better reference population; benign-only and
class-balanced backgrounds answer different questions. Interventional runtime
increases with background size.

The original LLMSC script used KernelExplainer on thresholded KDE predictions in
signed-error space, sampled explanation rows, and called `nsamples=50`. That is
different from explaining the CART's probability on all test counter samples.

Outputs include all seven SHAP values per test sample, native feature values,
source sample IDs, probabilities, labels and confusion outcomes in `samples.csv`;
memory-mappable values in `shap_values.npy`; exact `test_ids.npy` and
`background_ids.npy`; global and per-workload importance CSVs; and PNG/PDF summary,
importance and workload figures. `explanation.json` records provenance and verifies
that the expected value equals the selected background's mean model probability,
that attributions reconstruct every explained probability, and that scores agree
with existing held-out predictions when available. Global rankings use mean
absolute SHAP; signed means, common-test rankings and equal-workload averages are
reported separately. These are model attributions, not causal hardware effects.

The earlier source was preserved in
`artifacts/legacy_source_20261121.tar.gz`; older `artifacts/dataset`,
`artifacts/baseline`, and `BASELINE.md` refer to the previous pilot contract.
