# Historical pilot — superseded

These results predate the seven-native-feature, sample-level pipeline. They are
retained as historical output and must not be compared as current results.
See `artifacts/detectors_v2/REPORT.md` for the current experiment.

# Initial comparison — 2026-11-10

This is one preselected group split (seed 42), using the default preparation
settings and up to 30 neural training epochs. It is an initial comparison on
the existing collection, with the limitations in [the dataset review](DATASET_REVIEW.md).
No hyperparameters or thresholds were selected using the test set.

| Algorithm | Test class/run-balanced window accuracy | Test class/run-balanced FPR | Test class/run-balanced FNR | Correct execution decisions |
|---|---:|---:|---:|---:|
| Logistic regression | 99.21% | 1.17% | 0.41% | 6 / 6 |
| Decision tree, depth ≤ 4 | 99.66% | 0.68% | 0.00% | 6 / 6 |
| Random forest | 98.88% | 2.25% | 0.00% | 6 / 6 |
| MLP | 72.89% | 0.10% | 54.13% | 5 / 6 |
| LSTM classifier | 74.50% | 0.59% | 50.41% | 5 / 6 |

The accuracy column is **balanced accuracy with equal execution weight within
each class**. FPR is false alarms on benign windows; FNR is missed attack
windows. Execution decisions use the mean window score and a separately
validation-calibrated threshold. These figures have different units and should
not be compared as if there were thousands of independent executions.

The held-out attack families are Flush+Flush (121 windows) and Meltdown (one
window). The held-out benign workloads are lbm, mcf, roms, and xalan (256
windows each). Meltdown alone supplies half of the attack-class weight in the
class/run-balanced window calculation. Both neural models missed that
execution. This makes their balanced results much lower despite high window
ROC AUC; the thresholds were kept as calibrated on validation data.

Training attack families are Flush+Reload, ret2spec, and Spectre v2. Validation
attack families are Prime+Probe and Spectre v1. The exact SPEC assignments and
all group memberships are saved in `artifacts/baseline/splits.json`.

The MLP and LSTM each stopped after epoch 17 and restored epoch 12, their
minimum-validation-loss checkpoint. Artifacts record the actual architectures,
scalers, thresholds, source and dataset hashes, package versions, scores,
confusion matrices, and training history.

Use the shallow decision tree first for a readable explanation study, then
compare its attributions with the forest. The current numbers do not establish
that either tree algorithm is generally superior: there are only two held-out
attack families, one has one usable window, and PoC/SPEC batch differences
remain. Collecting independent, interleaved repeats with the same sampler build
and event configuration is necessary for a stronger assessment.
