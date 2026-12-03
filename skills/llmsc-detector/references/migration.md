# Migration contract and findings

Reviewed 2026-11-09. This records migration preparation as of that review.
The user's objective is to retain the attack/benign detection and explainability
research while adopting the synchronous sampler here. The current implementation
is documented in [detector/README.md](../../../detector/README.md).

Primary sources: [event configuration](/myproject/pmu_sync_sampler/events_aegis.conf),
[reader](/myproject/pmu_sync_sampler/textreader.cpp),
[counter handling](/myproject/pmu_sync_sampler/module/intel.c), and
[region filtering](/myproject/pmu_sync_sampler/simpoint_filter.py).

## User decisions for the finite-PoC migration

The follow-up discussion selected all ten baseline PoC families and fixed
attempt counts, rather than retrying until all recovered values are correct.
Four bytes is an example bounded payload for byte-oriented PoCs; bit/channel
and signal demonstrations must report their native units honestly.

Use the existing sampling infrastructure and **one shared calibration for all
programs**, followed by one full-execution collection run per PoC. Apply shared
approximate startup/reporting/exit margins offline. The user rejected per-PoC
second calibration runs and timestamp-based phase instrumentation. Keep results
in memory during attack work and report them after the bounded work finishes.

Use actual core-cycle deltas (`d9`) for a core-cycle trimming coordinate, not
`d10`, which is not a full interval count. Preserve the untrimmed trace and the
chosen head/tail budgets. A shared control estimates common harness/runtime/I/O
cost; it cannot precisely identify each PoC's distinct initialization or exclude
every mixed-phase interval. Do not represent approximate trimming as exact phase
ground truth, or silently lengthen an attack when trimming leaves few samples.

At that review, stop did not publish the final partially filled sample buffer,
and `textreader` processed a stale buffer at EOF. Those capture completeness bugs
were fixed in the checkout reviewed on 2026-12-02, including waiting for stop to
finish publishing before reporting EOF. No migration implementation or hardware
run was performed during the original discussion.

## Existing sampler contract

The reviewed checkout is `rdpmc-microbench`. Verify the branch before applying
these notes; `CLAUDE.md` still calls `kernel-5.15` active in an older paragraph.
The target is CPU 3, period 50,000 REF cycles on this branch, eight GP counters
plus three fixed counters, and a packed 64-byte sample.

`module/intel.c` uses FIXED_CTR2 to trigger PMI, reads counters with RDPMC, and
reloads only FIXED_CTR2 per interrupt. `textreader.cpp` computes modulo-2^32
deltas for `d0..d9`; `d10` is the last FIXED_CTR2 read passed through raw. It is
**not** a full inter-PMI reference-cycle delta. `cyc` is `period +` that driving
counter's earlier read; `handler_entry_ccnt` is its earliest handler read.
These metadata values must not be blindly substituted for legacy ref-cycles.
The comment in `sample_buffer.h` still mentions FIXED_CTR1 for entry timing;
the actual branch implementation reads FIXED_CTR2.

The raw reader output has no header and is:

```text
pid,core,cyc,d0,d1,d2,d3,d4,d5,d6,d7,d8,d9,d10,handler_entry_ccnt,cmdline,exe
```

GP slot meanings come from the event configuration loaded for that run.
`events_aegis.conf` currently configures:

| Reader slot | Configured quantity |
|---|---|
| d0 | MEM_INST_RETIRED.ALL_LOADS |
| d1 | L1D.REPLACEMENT |
| d2 | MEM_INST_RETIRED.ALL_STORES |
| d3 | ICACHE_64B.IFTAG_MISS |
| d4 | BR_INST_RETIRED.ALL_BRANCHES |
| d5 | LONGEST_LAT_CACHE.REFERENCE |
| d6 | LONGEST_LAT_CACHE.MISS |
| d7 | INST_RETIRED.ANY_P, user + kernel |
| d8 | FIXED_CTR0 instructions, user only |
| d9 | FIXED_CTR1 core-cycle delta |
| d10 | Reloaded FIXED_CTR2 late-handler read, not full interval |

GP events include user and kernel activity. `pid` identifies the task interrupted
at sample time; the intervening counts can include a prior task and NMI/handler
work. PID filtering is not equivalent to process-scoped perf counting.
Sequential RDPMC reads are close in time but are still not an atomic snapshot.

`simpoint_run.sh` and `simpoint_filter.py` already select early SPEC instruction
regions using user instruction deltas. The filter adds region/coverage metadata
to its own CSV schema. These region labels are not attack/benign labels.
The filter contains a workaround for `textreader` repeating its last buffer at
EOF; review that behavior in any new consumer rather than training on duplicates.

## What must be specified before adapting the detector

| Contract dimension | Legacy LLMSC | Migration decision |
|---|---|---|
| Observation scope | CPU-wide perf, user/kernel enabled | Define scope and handling of scheduling/other tasks; do not infer process isolation from PID. |
| Sampling cadence | Nine sequential perf measurement batches per row, requested `--us` label | Define actual PMI interval/overhead and temporal meaning; a row count is not the old duration. |
| Features | 11 selected legacy columns from a 35-column trace | Establish named features and actual raw encodings; select new model width/order deliberately. |
| Software events | Slot 31 labeled context switch, with questionable legacy encoding | Decide a separate measured source or remove the feature and retrain; no invented zeros. |
| Counts and privileges | Legacy generic perf events; some aliases/unsupported slots | Validate raw-event semantics and user/kernel policy. Equal labels are not guaranteed equal measurements. |
| Representation | Smoothed per-batch counts and wall-clock timestamp | Decide counts/rates/normalization and reliable interval metadata; never use d10 as full-window REF count by assumption. |
| Temporal processing | Centered 50-row smoothing and one-step LSTM | Choose smoothing/window lengths in meaningful time/cycle units and streaming/offline mode. |
| Labels and cohorts | Run-controlled names plus functional/generated selections | Track run/family/workload/machine/config explicitly, with separate calibration/test membership. |
| Fit artifacts | LSTM + its scaler; in-memory KDE; threshold; SHAP background | Refit or explicitly validate all affected parts together under the new measurement contract. |

The new sampler's 11 counters are not the old detector's 11 features. The old
vector contains DTLB/BPU aliases and a software-labeled column; the new vector
contains LLC events, multiple instruction scopes and timing metadata.
Similarly, `L1D.REPLACEMENT` must not be assumed to equal a demand-load-miss
event merely because an existing comment calls both an L1D miss.

## Evidence-backed issues to carry forward

1. **Current split leakage.** The three normal split arrays are byte-identical.
   `cloudshield.ipynb` copies full training inputs to train/reference/test;
   `cloudshield-v2.ipynb` contains a different sliced implementation. Which
   historical variant trained the checkpoint remains unproven.
2. **Mixed cached features.** Saved signed residuals include both 11 and 13
   columns under the same directory. Whole-directory cache loading can combine
   incompatible experiments. Feature lists have also changed event meanings.
3. **Inconsistent classifier variants.** KDE bandwidths 0.01/0.1, hardcoded
   versus calculated thresholds, and cohort/slice choices differ. Some SHAP
   sections refit a classifier different from the preceding evaluation.
4. **EER fallback.** The current helper can return infinity when its tight
   equal-error tolerance finds no point. Preserve the finding, not that behavior
   as a migration default.
5. **Shared intermediate outputs.** Scripts overwrite root `train.npy`, residuals
   and score arrays; even the retraining analysis shares those paths.
6. **Collection readiness.** The Bastion benign launcher has `exit(0)` before
   measurement, a missing comma concatenates two SPEC names, some dry runs
   reference undefined names, older launchers use stale paths/Python 2, and
   commands passed to `Popen(cmd.split())` contain literal `&` arguments.
   Read the chosen launcher before treating it as a runnable recipe.
7. **Legacy backend reliability.** Unsupported perf events are not recorded
   robustly, event 31 is misconfigured relative to its label, the row timestamp
   precedes its final subwindow, and interval labels do not define exact timing.
8. **Temporal dependence and leakage.** Centered smoothing spans nearby rows;
   row splits from one run are correlated, SPEC parts are the same execution,
   and concatenated training workloads lack boundary-aware subsequence sampling.
9. **Metric meaning.** Per-row attack fractions, generated-program success rates,
   explanation-sample rates, and held-out program accuracy have different units.

## Sensible migration boundary

Preserve LLMSC's corpus/family naming, the intentional detector algorithms and
their comparisons, and the ability to explain decisions. Introduce a separately
versioned measurement dataset with explicit feature/interval/run manifests,
then connect that dataset to training, calibration, testing and explanation.

Split by independent executions/workloads/families as appropriate before
cross-sample transformations; keep sequence boundaries and unknown-family
evaluation explicit. Fit normalization only on training data, select thresholds
on calibration data, and assess final test data afterward. Save feature names,
encodings, privilege policy, sampling configuration, preprocessing settings,
split identifiers, LSTM/scaler, KDE fit provenance, threshold and SHAP background
with each new experiment. These are migration requirements derived from the
observed coupling, not authorization to implement them during the knowledge task.

Keep the sampler's established single-CPU/period/ABI/handler-order constraints
unless the user asks to change them. This review does not require changing any
driver, running an exploit, recollecting traces or replacing existing results.
