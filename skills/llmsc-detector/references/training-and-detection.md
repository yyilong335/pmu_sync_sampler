# Training and detection

Reviewed 2026-11-09. LLMSC paths are relative to `/myproject/LLMSC`.

Primary sources: [model](/myproject/LLMSC/detector/detector.py),
[training](/myproject/LLMSC/detector/LSTMAD.py),
[configuration](/myproject/LLMSC/detector/utils.py),
[Bastion notebook](/myproject/LLMSC/detector/cloudshield.ipynb), and
[single-case evaluation](/myproject/LLMSC/detector/cloudshield_single.py).

## Distinguish the algorithms

| Component | Learns from | Output and interpretation |
|---|---|---|
| `detector/detector.py::Detector` | Normalized benign sequences via `LSTMAD.train` | Next counter-vector prediction. It has no neural attack/benign classification head. |
| `Detector.predict` | Reference distributions of scalar squared prediction error | KS-test p-values: low p means anomalous, not necessarily a known attack. |
| `kernel_estimation_RED*.ipynb` | Benign reference signed residual vectors | Normality KDE: low log density means anomaly. |
| `known_attack_detection*.ipynb`, later `cloudshield*.ipynb` | Known-PoC signed residual vectors | Attack KDE: high log density means similar to known attacks. |
| `benign_program_detection.ipynb` | Known-benign-program residuals | Benign KDE, optionally combined with attack KDE into four cases. |
| `ADbenchmark.py` | Vectorized benign windows | Isolation Forest, one-class SVM, LOF, PCA baselines; separate from the main LSTM+KDE path. |

The later Bastion CloudShield scripts mostly use the attack-KDE path directly.
Do not describe every experiment as running every historical detection stage.

## LSTM architecture and objective

`detector/detector.py` constructs a PyTorch single-layer `nn.LSTM(F,H)` followed
by `nn.Linear(H,F)`. No softmax, sigmoid, binary cross-entropy or attack label
enters this training objective. The state passed by training/error extraction
is explicitly one layer, matching the implemented model.

For normalized counter vector `z[t]`, the LSTM predicts `z_hat[t+1]` from the
sequence through `z[t]`. `LSTMAD.py::train` minimizes mean squared error between
`pred` and the one-step-shifted truth. The code calls these reconstruction
errors, but it is next-step prediction rather than same-row reconstruction.

`Detector._get_reconstruction_error` resets the LSTM state at the start of a
trace, consumes `seq[:-1]` and returns predictions for `seq[1:]`. It computes
scalar `RE[t] = sum_f((z[t+1,f]-z_hat[t+1,f])**2)` as one return value.
The KDE workflows instead use the other return value to construct the **signed
vector** `e[t,f] = z[t+1,f]-z_hat[t+1,f]`. Do not replace that KDE input with the
scalar squared error or absolute error.

## Training data construction and normalization

`pretrain_model.ipynb` combines benign cloud workloads (ML training, MySQL,
stream server, web server, MapReduce) into a merged dataset. Its training command
is in markdown, not an executed Python training cell. It refers to old
`/home/.../CloudShield` paths. The Yilong copy uses another root/data tree.

Later `cloudshield.ipynb` and its variants assemble benign data under
`perf/data_bastion/none/10000us/`, then document this command, intended from
the detector directory:

```bash
python3 LSTMAD.py --training \
  --data_dir ../perf/data_bastion/none/10000us/ \
  --save_model_name KnownAttackDetectorNone.ckpt \
  --Nhidden 256 --LearningRate 1e-2 --Nbatches 100 --RED_points 20
```

This is historical configuration, not a validated current run recipe. The
checkpoint name `KnownAttackDetectorNone` does not mean that LSTM optimization
uses attack labels; the command still reads `train_normal.npy`.

`LSTMAD.py`, main block:

1. Loads all of `train_normal.npy`.
2. Splits `ref_and_val_normal.npy` sequentially using `(0.1,0.2,0.7)` through
   `loaddata.load_data_split`: first 10% is discarded, next 20% reference,
   final 70% validation. This is not a three-way split of the training file.
3. Selects `utils.FeatureSelect.feature_list` in order for all three arrays.
4. Computes per-feature mean/std over the training array and stores them in
   `Detector`. Every array is standardized with those values and epsilon `1e-8`.

`SeqGenerator.next(BatchSize,SubseqLen)` chooses uniformly random contiguous
subsequence starts, with replacement, and returns `[time,batch,feature]`.
It has no run-boundary awareness. Concatenating unrelated workloads can create
artificial cross-workload transitions inside a training subsequence.

## Optimizer, batching and checkpoint contents

The documented command overrides hidden width to 256; CLI default is 64.
Relevant CLI defaults in `detector/utils.py::create_parser`:

| Parameter | Value |
|---|---:|
| Training batches (`Nbatches`) | 100 |
| Batch size | 16 |
| Subsequence length | 5000 |
| Chunk length | 500 |
| Learning rate | 0.01 |
| Adam epsilon | 0.001 |
| LR halving interval | 10 batches |
| RED collection length | 1 |
| RED points | 100, overridden to 20 in notebook commands |
| KS p threshold | 0.05 |

`LSTMAD.train` uses Adam with `amsgrad=True` hardcoded, irrespective of the
separately parsed flag. Each batch uses independently sampled train and validation
subsequences. Training performs updates per chunk and detaches hidden state
between chunks (truncated backpropagation through time). Its strict condition
`t + ChunkSize + 1 < SubseqLen` leaves a suffix unused (nine chunks for 5000/500).
Validation logs loss without optimizer updates. There is no early stopping or
selection of a best-validation checkpoint; the last model is saved.

After optimization, the model stores normalized reference sequences and builds
reference error distributions, then `torch.save`s the entire `Detector` object.
Thus checkpoints depend on Python module/class names and include scaler and
RED state; they are not simply an architecture-independent tensor dictionary.
Fine-tune mode loads an existing object and retains its existing normalization.

Static inspection of `KnownAttackDetectorNone.ckpt` in the reviewed workspace
confirmed input width 11, hidden width 256, one layer, RED collection length 1,
RED points 20, and p threshold 0.05. Static metadata does not prove which
historical source, feature meaning or data split produced those weights.

## Historical RED / KS path

`Detector.collect_ref_RED` sums scalar squared errors in groups of
`RED_collection_len`, forming arrays of `RED_points`; it collects up to five
reference modalities per reference sequence. `Detector.predict` forms sliding
test REDs, compares each against reference modalities with `scipy.stats.ks_2samp`,
and takes the largest p-value. It assigns anomaly label 1 when `p < th`, normal
0 otherwise. `LSTMAD` turns p-values into `-log10(p+1e-300)` for ROC metrics.
This path still contains the obsolete `time.clock()` calls; its existence does
not imply a current Python runtime successfully executes it.

## KDE fitting, calibration and evaluation

### Early normality KDE

`kernel_estimation_RED_none.ipynb` loads an anomaly LSTM checkpoint, writes
signed residuals, samples 1000 benign-reference residuals with replacement,
and fits `sklearn.neighbors.KernelDensity(kernel='gaussian',bandwidth=0.5)`.
`score_samples` returns **log density**. Low density indicates anomaly.
Log density is not a probability; positive scores are possible and are not an
error in themselves.
Percentile-threshold exploration and hardcoded thresholds coexist; the reviewed
percentile code uses 20 despite an older 10-percent comment.

### Later Bastion attack KDE

`cloudshield.ipynb`, `cloudshield_usenix.ipynb`, `cloudshield_single.py` and
`explanability/SHAP.py` follow this shared pattern, with variant differences:

1. Load smoothed traces from `perf/data_bastion/none_same_core/10000us/`.
2. Select the ordered features, standardize with the saved LSTM, compute signed
   residual vectors, save to
   `detector/preprocessed_bastion/pred_errors/none/none/<case>.npy`.
3. For each configured baseline PoC, restrict residuals to `[:5000]`, sample
   1000 rows with replacement (`np.random.randint`) and concatenate them.
   Fit one Gaussian KDE across families; it is a binary attack-likeness density,
   not a multiclass family classifier. Many scripts save this matrix as root
   `train.npy` and refit KDE in memory rather than loading a persisted KDE.
4. Save each trace's KDE log scores under
   `detector/preprocessed_bastion/attack_kde/none/none/`.
5. Calibrate a threshold using labeled benign and baseline-PoC scores at
   `[5000:8000]`. The filenames often start with `test_` even though these
   slices are calibration/training inputs. File prefixes alone do not define
   an evaluation split.
6. Evaluate the tail `[8000:]`: predict attack if `score > threshold`, benign
   if `score <= threshold`. Reports generally show fractions of rows per trace,
   not one independent decision per program or one global accuracy number.

The EER helper first computes the closest FPR/FNR point, then overwrites its
threshold with infinity and searches for `abs(FPR-FNR)<1e-4`, choosing the smallest
qualifying threshold. If no point qualifies it returns infinity, silently making
finite scores all benign. This is a concrete implementation issue, not a sound
default for a future detector. Threshold calibration must be separate from final
test evaluation; smoothing and same-run temporal dependence also matter.

### Variant differences that must be preserved explicitly

| Entrypoint | KDE bandwidth | Important difference |
|---|---:|---|
| `cloudshield.ipynb` | 0.01 | Assembly cell 3 copies entire five-cloud training concatenation to all three LSTM splits; uses calculated EER threshold. |
| `cloudshield-v2.ipynb` | 0.01 | Assembly cell 5 has explicit per-source `[:6000]`, `[6000:8000]`, `[8000:10000]` splits; later evaluation hardcodes threshold 30 despite computing EER. |
| `cloudshield_usenix.ipynb` | 0.1 | Older experiment variant; full-data split duplication remains; later SHAP section refits KDE with bandwidth 0.01. |
| `cloudshield_single.py` | 0.1 | Computes fresh residuals/scores for `test_abnormal_spectrev1llm` only, relies on cached baseline/benign artifacts for fit/calibration; SHAP block is commented. |
| `cloudshield_naive.py` | 0.01 | Related scripted variant; do not assume the single-script bandwidth or case lists. |
| `explanability/SHAP.py` | 0.01 | Uses ten baseline families (RIDL commented), recalibrates and computes attributions. |

Generated-cohort notebooks (`cloudshield_gpt`, `gemini`, `both`, `rand`, `adhoc`,
`prompts` and their `_usenix` copies) vary cohort selection, sampling, fit data
and calibration. `cloudshield_noins` is an experimental variant whose name is
not sufficient to establish active feature selection. Read its current source.
Notebook stdout values belong to earlier runs and are not portable thresholds.

## Benign-program KDE and four-case decision

`benign_program_detection.ipynb` uses merged-model residuals. It samples 1000
residuals from the first 5000 rows of each selected known-benign workload (GPG,
bzip2, gcc, mcf, milc, namd, gobmk), fits Gaussian KDE with bandwidth 0.1, and
explores calibration on later training slices. In that density, **high** means
benign-likeness. A later combined section uses hardcoded benign/attack thresholds
of -14 rather than automatically adopting every calculated threshold.

| Attack KDE above threshold | Benign KDE above threshold | Stored case |
|---|---|---|
| Yes | Yes | 1: both models match |
| Yes | No | 2: known attack match |
| No | Yes | 3: benign match only |
| No | No | 4: neither match |

The implemented binary alarm treats cases 1, 2 and 4 as attack-like; case 3 alone
is benign. A consecutive-window helper requires all cases in the window to be
different from 3 to alarm; the active loop uses window size 1. Majority-vote
code exists but its invocation is commented. This is distinct from the later
attack-KDE-only per-row decision.

## Measured findings vs inferred provenance

The saved LSTM split arrays are currently byte-identical `(59500,35)` files.
That verifies overlap in the current artifacts; it does not establish which
split policy was used when the existing checkpoint was optimized. Likewise,
mixed-width residual caches mean reusing them can mix experiments even when
filenames match. A migration should create explicit run/split manifests and
new artifact namespaces rather than inheriting those ambiguities.
