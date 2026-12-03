# Dataset review — 2026-11-21

This is the schema-v2 dataset prepared from the current captures. The previous review is preserved in `artifacts/legacy_source_20261121.tar.gz`.

Prepared samples: **36,232**, from **54 captures** (9 PoC families and 45 SPEC executions).

| Partition | All benign | All PoC | Common benign | Common PoC |
|---|---:|---:|---:|---:|
| Training | 6084 | 5973 | 5772 | 5962 |
| Validation | 6105 | 5975 | 5781 | 5965 |
| Test | 6118 | 5977 | 5797 | 5966 |

The common population excludes the first target sample at every sequence/partition boundary. All models use the same common validation/test sample IDs. Pointwise models additionally report all scorable test rows.

Sources:

- `results/pocs`: current MANIFEST and matched raw/trimmed captures; no implicit globbing of stale family files.
- `results/simpoint_round1`: 42 benchmark captures.
- `results/simpoint_threads`: diamond_1, marian_1, xz_2.
- Other results directories and the calibration control are excluded from classifier inputs.

Data corrections and retained limitations:

- Three duplicate slice-overlap aliases were collapsed (xalan, palm, pot3d). All source CSV lines are retained in the provenance table.
- One spectrev3/Meltdown row (raw line 165) has an invalid unsigned counter delta. That row is excluded, the sequence is broken, and the valid suffix is retained.
- omnetpp finishes normally with 16/17 regions covered. Its available samples are retained; missing region coverage is recorded.
- nab logs `thread=T.0`; its watched TID is established by the main-PID summary, rather than the non-main-thread table.
- SimPoint rows are full measured counter deltas for intervals overlapping selected regions. They are not per-slice aggregate measurements and are not prorated by overlap.
- Instruction-position continuity cannot certify that every PMI was retained. Zero-user-instruction records and capture losses may be absent; the LSTM is an adaptation to the retained sequences.
- The nine PoC labels mean samples from those PoC captures. Their functional reports are audited separately.
- The chronological same-execution split does not establish generalization to unseen executions, machines, or attack families.

See `artifacts/samples_v2/manifest.json` for source hashes, encodings, per-capture audits, every exclusion, and per-workload split/coverage counts.
