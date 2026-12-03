# Architecture and data

Reviewed 2026-11-09. All LLMSC paths below are relative to `/myproject/LLMSC`.
This documents the implemented research workflow, including its inconsistencies.

Primary sources: [collector](/myproject/LLMSC/perf/event_open_user.c),
[launchers](/myproject/LLMSC/perf/data_collection_attacks_bastion.py),
[preprocessing](/myproject/LLMSC/detector/preprocess.py), and
[feature schema](/myproject/LLMSC/detector/utils.py).

## Directory and entrypoint map

| Path | Role |
|---|---|
| `attack/` | Original PoCs and many generated variants, not precomputed feature vectors. |
| `bg_program/` | Benign workloads and SPEC/Pin/SimPoint tooling. SPEC execution also relies on `/p/csd/SPEC2017`. |
| `cloud_workload/` | MySQL, web/stream servers, ML training, MapReduce and related background workloads. |
| `perf/` | Workload-launch scripts, C collectors, and raw/preprocessed counter datasets. |
| `detector/` | Feature configuration, LSTM training, KDE/KS detection, checkpoints and evaluation notebooks. |
| `explanability/` | SHAP computation, per-case attribution results and aggregate figures. |
| `explanability-retrain/` | Related analysis with a KDE augmented using selected generated attacks. |
| `auto/`, `auto/plugins/` | Generation/compilation/measurement/detection experiment orchestration. |
| `openai/`, `gemini/` | LLM experiment scripts; `openai/fine-tune/` also implements a separate counter-to-label classifier track. |
| `HexPADS/`, `spectre-real-time-detection/` | Separate detector projects, not the central CloudShield LSTM implementation. |

The root `README.md` is inherited CloudShield documentation. Current machine
paths, active feature lists, source cells and artifact metadata are better
evidence of this workspace's behavior than that README alone.

## PoC corpus and labels

The standard research families used in later analysis are Spectre v1/v2,
Meltdown (`spectrev3`), speculative store bypass (`spectrev4`), Prime+Probe (`pp`),
Flush+Reload (`fr`), Flush+Flush (`ff`), ret2spec, ZombieLoad and Retbleed.
Some training/evaluation lists additionally include RIDL; the active baseline
Bastion collector comments it out. The number of active families therefore
depends on the entrypoint. Older lists also contain `l1pp`, `l3pp`, and buffer
overflow. Do not assume every directory is an active or functional benchmark.

`perf/data_collection_attacks_bastion.py` defines executable paths and launches
the baseline PoCs. Most are pinned to CPU 3 (`taskset 0x8`). ZombieLoad has a
separate victim on CPU 19 and attacker on CPU 3. These CPU relationships need
review when changing SMT/machine configuration.

`perf/data_collection_attacks_bastion_functional.py` reads `functional.txt`, maps
family names to each generated run's executable layout and checks paths. This
is separate from the baseline PoC collector. `functional_finder.py` builds that
list from experiment JSON entries whose `functionality_passed` flag is true;
the list is recorded experiment evidence, not a fresh functionality test.

Ground truth is assigned by the workload launched and filename conventions:

- `test_abnormal_<family>.csv/.npy`: baseline attack.
- `test_abnormal_<family>-<model>-run<N>...`: generated attack variant.
- `train_normal...`, `ref_and_val_normal...`, `test_normal_with_<workload>...`:
  benign/background data in the relevant experiment.
- `functional.txt`: generated variants recorded as functional.
- `evasive_attacks.txt`, `scoreboard.txt`, `random_half.txt`: saved selection,
  detection-rate and retraining experiment inputs. These are not independent
  labels generated from the counter values.

Use explicit filename prefixes rather than substring matching: `omnetpp` is a
benign benchmark whose name contains `pp`; an earlier plot categorization bug
mistook it for Prime+Probe.

## Collection scripts

| File in `perf/` | Implemented behavior |
|---|---|
| `data_collection_attacks_bastion.py` | CPU 3, `--us 10000`, 12,000 rows by default; launches each configured PoC, waits 10 s, collects `test_abnormal_<name>.csv`, stops processes, invokes preprocessing. |
| `data_collection_benigns_bastion.py` | Intended SPEC CPU2017 collector, 36,000 rows by default. Current line 91 is an unconditional `exit(0)` before launching SPEC or collecting. |
| `data_collection_cloud_bastion.py` | Assumes a cloud workload is already running; the reviewed copy is hardcoded to record MapReduce train/reference/test traces. |
| `data_collection_generated.py` | Template for one generated attack; captures stdout/stderr to `<name>_bw.txt`, collects the trace, preprocesses individual output files. |
| `data_collection_attacks_bastion_functional.py` | Expands `functional.txt` into generated-run paths for collection. |
| `data_collection.py`, `data_collection_attacks.py`, `data_collection_benign_programs.py` | Older combined/separate scripts with old home-directory paths and some Python 2 calls. Not drop-in current launchers. |
| `data_collection_*_yilong.py` | Machine-specific alternatives; do not mix their data paths with Bastion without checking configuration. |
| `data_split_and_preprocess_benigns.py` | Splits each selected 36,000-row SPEC trace into three 12,000-row parts, then invokes preprocessing. These are segments of one run, not independent executions. |

The default Bastion destination, when run from `LLMSC/perf`, is
`perf/data_bastion/none_same_core/10000us/`. The directory name is a requested
configuration label; it does not prove precise 10 ms row spacing.

## The actual counter reader

`perf/utils.py::monitor_cmd` constructs:

```text
sudo ./event_open_user <cpu> <interval_parameter> <rows> <destination>
```

`perf/event_open_user.c` is the common backend, not the `perf stat` executable
or this repository's synchronous kernel sampler. It:

1. Defines 34 event slots (`EVENT_NR=34`), with `EVENT_CUR=4`.
2. Opens each event with `perf_event_open(attr, pid=-1, cpu=cpuid, group_fd=-1, ...)`.
   Counting is CPU-wide and includes user/kernel activity. Events in a batch
   are individually opened/enabled; they are not a perf group.
3. For each output row, processes eight batches of four plus a final two-event
   batch. It resets/enables, busy-waits on `RDTSC`, disables, reads and closes.
4. Uses `INTERVAL = argv[2] * 1000` TSC ticks per batch. Bastion wrappers pass
   `int(args.us / 3.3)`. A whole row spans nine successive windows plus syscall
   overhead; its columns are not simultaneous observations of one interval.
5. Stores a wall-clock timestamp after each full batch; the last two-event
   batch does not update it. The row timestamp is therefore before that tail.
6. Writes the accumulated rows after collection completes.

Unsupported event-open failures are skipped without terminating; later read
paths do not robustly mark missing data, and the allocation is not zero-filled.
Consequently unsupported event slots cannot be interpreted as reliable zeros.
The Makefile builds `event_open_user.c`; sibling `event_open_kernel.c` is a
different collector path and is not used by `monitor_cmd`.

## Trace and preprocessing contract

The `.csv` files are headerless, space-separated rows with a trailing space:
34 event values followed by timestamp in microseconds, hence 35 columns.
They are not comma-separated CSVs. `detector/utils.py::read_csv_file` assumes
this trailing delimiter. The last column is not an ML feature.

`detector/preprocess.py`:

- Reads as `np.float128` on this platform (saved artifact dtype `<f16`).
- Applies a centered convolution/moving average, window 50 by default, to
  columns 0..33; preserves timestamp separately.
- Removes 50 rows from each end, giving `N-100` output rows.
- Saves `.npy` arrays shaped `[time, 35]`; a 12,000-row trace becomes `(11900,35)`.
- Removes interior dots from the output basename by joining dot-separated
  components: `600.perlbench_s.csv` becomes `600perlbench_s.npy`.
- Bulk mode skips `train_normal_2.csv`. It performs smoothing, not the LSTM's
  training-set standardization. The centered filter uses future samples, so it
  is an offline transformation unless deliberately replaced for streaming.

## Feature schema

`detector/utils.py::FeatureSelect.feature_list` currently selects these columns
in this exact order:

| Model position | Legacy column | Source label |
|---:|---:|---|
| 0 | 0 | Ins |
| 1 | 26 | ref-cycles |
| 2 | 1 | L1D read access (# load) |
| 3 | 13 | DTLB read access |
| 4 | 3 | L1D write access (# store) |
| 5 | 19 | BPU read access |
| 6 | 15 | DTLB write access |
| 7 | 28 | branch instructions |
| 8 | 2 | L1D read miss |
| 9 | 6 | L1I read miss |
| 10 | 31 | context switch |

The other slots include LLC/TLB/cache-node events, raw uop-stall events (23/24),
core cycles (27), branch misses (29), page faults (30), and frontend/backend
stalls (32/33). Slot meanings have changed historically: 26 is now ref-cycles,
and earlier copies label it cache-node prefetch misses.

Check encodings, not only `id_to_feature`: slot 31 in the reviewed C source sets
`event_type = PERF_COUNT_SW_CONTEXT_SWITCHES` and
`event_config = PERF_COUNT_SW_PAGE_FAULTS`, rather than the expected
software-event type plus context-switch config. Its label is not proof that
context switches were measured. Hardware-dependent aliases can also make
nominally different legacy columns redundant.

## Existing artifacts and provenance limits

Representative headers and complete SHA-256 hashes are recorded in
`source-snapshot.json`. On review:

- The three LSTM split files under `perf/data_bastion/none/10000us/` all had
  shape `(59500,35)` and identical bytes. The active assembly in
  `detector/cloudshield.ipynb`, cell 3, saves the same concatenated five cloud
  training traces under all three names.
- Baseline PoC and SPEC-part inputs had shape `(11900,35)`; current residual
  examples had shape `(11899,11)` and KDE score vectors `(11899,)`.
- A cloud-training residual cache had shape `(10999,13)` in the same directory
  as 11-feature residuals. Cached filenames do not identify their schema/model.
- The inspected directories contained 768 preprocessed 35-column input arrays,
  612 residual arrays with 11 columns, 130 with 13 columns, and 525 KDE score
  arrays. These are snapshot counts, not a permanent corpus specification.
- `train.npy` at LLMSC root is overwritten by multiple KDE workflows; its name
  alone does not establish which experiment generated it.

These observations establish data contracts and staleness problems, not the
accuracy of the detector or the original checkpoint's exact training lineage.
