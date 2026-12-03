# Explainability and related workflows

Reviewed 2026-11-09. Paths below are relative to `/myproject/LLMSC`.

Primary sources: [SHAP computation](/myproject/LLMSC/explanability/SHAP.py),
[aggregate analysis](/myproject/LLMSC/explanability/streamlined_analyze.py), and
[KDE retraining variant](/myproject/LLMSC/explanability-retrain/SHAP.py).

## What SHAP explains

The main offline implementation is `explanability/SHAP.py`; `shap.ipynb` is a
related notebook version. It imports the detector modules, loads the LSTM,
computes signed prediction errors, fits an attack KDE and calibrates a threshold
using much of the same workflow as the classification notebooks.

Its model wrapper is effectively:

```python
def predict_attack_binary(errors):
    return (kde.score_samples(errors) > threshold).astype(float)
```

It constructs `shap.KernelExplainer` on this wrapper. The SHAP input is an
individual signed residual vector, **not the raw counter vector or the LSTM's
temporal input**. Feature names have `RE_` prefixes to identify that space.
The LSTM has already produced those residuals before explanation begins.

For this binary output, signed SHAP values describe changes in the 0/1 attack
decision relative to the background expectation. Positive pushes toward attack,
negative toward benign. They do not identify a causal intervention on hardware
activity, and replacing the wrapper with continuous KDE scores would explain
a different output.

## Sampling, background and outputs

In the reviewed `SHAP.py`:

- The attack KDE uses bandwidth 0.01 and ten original attack families; RIDL is
  commented. `functional.txt` adds generated variants to the cases explained.
- Despite a comment saying normal-only background, the actual background mixes
  one residual sampled per listed benign trace and five per listed original
  attack trace (intended 50 benign plus 50 attack points). Verify the lists and
  missing artifacts before assuming exact counts.
- It samples 20 residual rows per case, without replacement where sufficient
  rows exist, then calls `explainer.shap_values(..., nsamples=50)`.
- Mean feature attribution is `shap_values.mean(axis=0)`, a **signed mean**.
  It is not mean absolute SHAP; opposing contributions can cancel.
- It writes `explanability/shap_results/<case>_results.txt` plus feature bar charts.
  Text includes analyzed sample count, attack-prediction rate, feature count,
  and an `ALL FEATURES SORTED BY IMPORTANCE` section.
- The printed detection rate here is from the randomly sampled explanation
  rows. It can differ from `[8000:]` detector evaluation or an entire-trace rate.

The summary script `streamlined_analyze.py` reads these result files and
generates original-attack/benign heatmaps, evasive top/bottom groups, feature
boxplots and correlations. `further_analyze.py` provides the larger analysis
set, uses `scoreboard.txt` for detection-rate associations when available,
and studies the sum of signed mean SHAP values against detection rates.
With a fixed binary wrapper/background, such a sum is tied to the explained
output relative to its expectation; correlation is not independent causal
validation of a counter feature.

The supporting Markdown documents record plot fixes: alphabetic feature labels,
stable original-family order, exclusion of benign `omnetpp` from `pp` grouping,
and use of raw signed SHAP sums in some figures. Some older display labels
still reflect historical event meanings (especially slot 26); use actual
current feature/encoding manifests for new plots.

Other notebook sections experiment with continuous `kde.score_samples` wrappers
and a gradient-based LSTM explainer (`detector/cloudshield_shap_analysis.ipynb`).
They do not explain the same function as the main thresholded-KDE workflow.
The `_usenix` notebook can evaluate KDE at bandwidth 0.1 and later refit it at
0.01 for SHAP, so the explanation and reported classifier need not match.

## What the retraining directory changes

`explanability-retrain/SHAP.py` differs from the main script by:

1. Loading `random_half.txt` as additional generated attack case names.
2. Adding those cases to the KDE fit data and attack calibration cohorts.
3. Sampling 200 rather than 1000 residual rows per fit case.
4. Writing final SHAP results to `explanability-retrain/shap_results`.

It loads the same `KnownAttackDetectorNone.ckpt`; there is no LSTM training
call in this script. Here "retrain" means augmenting/refitting the attack KDE,
not evidence of retraining the recurrent network. It still writes intermediate
residuals, KDE scores and root `train.npy` to shared locations, so the two
analysis tracks can overwrite each other's intermediate artifacts.

## How automation and explainability connect

`auto/pipeline_multi_llm.py` and versioned pipeline scripts orchestrate code
generation, compilation, counter collection, CloudShield scoring and sometimes
SHAP feedback. Some later scripts use plugins under `auto/plugins/`.

`auto/plugins/data_collection.py` creates per-iteration variants of
`perf/data_collection_generated.py`, then runs collection on CPU 3 with
`--us 10000 --n_readings 12000 --bg_program none_same_core`.
`auto/plugins/detection_analysis.py` creates a per-iteration
`cloudshield_single.py` variant, substitutes the generated case name, and parses
its detection rate. That plugin's current path explicitly omits SHAP; other
versioned pipelines inject their own explanation/feature-history code.
Its appended summary scores the whole trace, which can differ from the template's
tail-only evaluation. Do not compare rates without identifying their slice.

Keep PoC functionality and classifier detection separate in research records:
a program recorded as functional is a different claim from being classified as
attack, and a low detector score does not prove the program is benign.

## Separate LLM classification track

`openai/fine-tune/genjsonl.py` samples smoothed counter rows, formats the chosen
features as text and creates labeled examples (`A` attack, `B` benign) for a
fine-tuned LLM. It rounds counter values and shuffles examples.
`gentestbatch*.py` prepares/evaluates classification batches, with its own
feature lists, row sampling, model identifiers and file-voting thresholds.
This is separate from LSTM prediction plus KDE, and must have its own data
split/provenance if included in a later comparison.

`/myproject/Aegis` contains shared/changed copies of several fine-tuning and
SimPoint scripts, with some remaining LLMSC data references. The newer Aegis
measurement/normalized-CSV schema is also distinct from the legacy 35-column
LLMSC arrays. Neither equal vector width nor shared file names establishes
interchangeability between these tracks.
