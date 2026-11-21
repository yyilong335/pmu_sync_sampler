#!/usr/bin/env python3
"""Collect one synchronous-PMU trace per bounded baseline PoC.

One shared calibration run, then one full execution of each family.
Raw textreader output is kept. A trimmed view drops a shared head and
tail measured from the calibration run's core-cycle deltas (column d9).
That split is half and half of one undifferentiated control trace; it is
an approximate harness margin, not phase ground truth.

The old LLMSC detector is not applied. Its 11 features are a different
event set, and the checkpoint has to be refit on traces from this sampler.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ATTACK = ROOT / "attack"
OUT = ROOT / "results" / "pocs"
KO = ROOT / "module" / "pmu_sync_sample.ko"
EVENTS = ROOT / "events_aegis.conf"
READER = ROOT / "textreader"
PERIOD = 50000
CPU = 3
D9 = 12

# argv is relative to ATTACK unless absolute. unit is what one attempt is.
# Every attack trace leaks 4 bytes' worth of material: byte-oriented
# families request 4 bytes, the bit families (pp/fr/ff) request 32 bits,
# and retbleed keeps its native 4 signals (a signal is a one-bit
# demonstration, not secret material). Budgets are sized so each trimmed
# trace lands ~2000 PMI samples at period 50,000 (~41 ms of core time at
# the pinned 2.4 GHz; one PMI per ~53k REF cycles); the bit families keep
# their old total iteration count (attempts x per-bit iters), so the
# per-bit budget is 1/8. ret2spec's leak loop exits on convergence with no
# budget knob, so it lands ~1700 samples at 4 attempts.
RUNS = [
    ("calibration", ["bin/calibration", "--attempts", "4"], "byte", 30),
    ("spectrev1", ["bin/spectrev1", "--attempts", "4"], "byte", 180),
    ("spectrev2", ["bin/spectrev2", "--attempts", "4", "--max-trials", "61"], "byte", 180),
    ("spectrev4", ["bin/spectrev4", "--attempts", "4", "--max-trials", "175"], "byte", 120),
    ("spectrev3", ["bin/meltdown", "--attempts", "4", "--max-trials", "40"], "byte", 180),
    ("pp", ["bin/pp", "--attempts", "32", "--max-trials", "1750"], "bit", 180),
    ("fr", ["bin/fr", "--attempts", "32", "--max-trials", "1075"], "bit", 180),
    ("ff", ["bin/ff", "--attempts", "32", "--max-trials", "1250"], "bit", 180),
    ("ret2spec", ["bin/ret2spec", "--attempts", "4"], "byte", 180),
    ("retbleed", ["bin/retbleed", "--attempts", "4"], "signal", 180),
]


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=False, text=True, **kwargs)


def require_root():
    if os.geteuid() != 0:
        raise SystemExit("error: run as root (sudo attack/collect_pocs.py)")
    if not os.environ.get("SUDO_USER"):
        raise SystemExit("error: invoke via sudo so results can be given back to the user")


def choose_runs(names):
    by_name = {item[0]: item for item in RUNS}
    missing = [name for name in names if name not in by_name]
    if missing:
        raise SystemExit("unknown run: " + ", ".join(missing))
    if not names:
        return RUNS
    return [by_name[name] for name in names]


def preflight(runs):
    watchdog = Path("/proc/sys/kernel/nmi_watchdog")
    if watchdog.is_file() and watchdog.read_text().strip() == "1":
        raise SystemExit("error: nmi_watchdog=1; run prepare_for_benchmarking.sh first")
    if not KO.is_file():
        raise SystemExit(f"error: missing {KO}")
    vermagic = run(["modinfo", str(KO)], capture_output=True).stdout
    token = ""
    for line in vermagic.splitlines():
        if line.startswith("vermagic:"):
            token = line.split()[1]
    kernel = os.uname().release
    if token != kernel:
        raise SystemExit(f"error: module vermagic {token} != {kernel}; rebuild the module")
    if not READER.is_file() or not os.access(READER, os.X_OK):
        raise SystemExit(f"error: missing {READER}; run make textreader")
    for name, argv, _unit, _timeout in runs:
        full = Path(argv[0]) if argv[0].startswith("/") else ATTACK / argv[0]
        if not full.is_file():
            raise SystemExit(f"error: missing {full}")


def configure():
    run(["rmmod", "pmu_sync_sample"], capture_output=True)
    loaded = run(["insmod", str(KO)], capture_output=True)
    if loaded.returncode != 0:
        raise SystemExit(f"insmod failed: {loaded.stderr.strip()}")
    Path("/sys/sync_pmu/period").write_text(str(PERIOD) + "\n")
    slot = 0
    for line in EVENTS.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2 or slot >= 8:
            continue
        Path(f"/sys/sync_pmu/{slot}").write_text(str(int(parts[1], 0)) + "\n")
        slot += 1
    while slot < 8:
        Path(f"/sys/sync_pmu/{slot}").write_text("0\n")
        slot += 1


def stop_module():
    status = Path("/sys/sync_pmu/status")
    if status.exists():
        status.write_text("0\n")
    run(["rmmod", "pmu_sync_sample"], capture_output=True)


def snapshot_tids(pid, found):
    found.add(pid)
    task = Path(f"/proc/{pid}/task")
    if not task.is_dir():
        return
    for entry in task.iterdir():
        if entry.name.isdigit():
            found.add(int(entry.name))


def collect_one(name, argv, timeout):
    configure()
    OUT.mkdir(parents=True, exist_ok=True)
    argv = list(argv)
    csv_path = OUT / f"{name}.csv"
    stdout_path = OUT / f"{name}.stdout"
    stderr_path = OUT / f"{name}.stderr"
    reader_err = OUT / f"{name}.reader.err"
    cmd = [str(ATTACK / argv[0] if not argv[0].startswith("/") else argv[0])] + argv[1:]
    if not argv[0].startswith("/"):
        cmd[0] = str(ATTACK / argv[0])

    meta = {
        "name": name,
        "command": cmd,
        "timeout_s": timeout,
        "timed_out": False,
        "tids": [],
    }
    reader = subprocess.Popen(
        [str(READER)], stdout=open(csv_path, "w"), stderr=open(reader_err, "w"))
    time.sleep(0.2)
    if reader.poll() is not None:
        stop_module()
        err = reader_err.read_text(errors="replace").strip() if reader_err.exists() else ""
        raise RuntimeError(f"textreader exited early ({reader.returncode}): {err}")
    Path("/sys/sync_pmu/status").write_text("1\n")
    proc = subprocess.Popen(
        ["taskset", "-c", str(CPU), *cmd],
        stdout=open(stdout_path, "w"), stderr=open(stderr_path, "w"))
    tids = set()
    deadline = time.time() + timeout
    while proc.poll() is None:
        snapshot_tids(proc.pid, tids)
        if time.time() > deadline:
            meta["timed_out"] = True
            proc.send_signal(signal.SIGKILL)
            break
        time.sleep(0.01)
    proc.wait()
    snapshot_tids(proc.pid, tids)
    meta["returncode"] = proc.returncode
    meta["tids"] = sorted(tids)
    Path("/sys/sync_pmu/status").write_text("0\n")
    try:
        reader.wait(timeout=5)
    except subprocess.TimeoutExpired:
        reader.send_signal(signal.SIGKILL)
        reader.wait()
    meta["reader_returncode"] = reader.returncode
    stop_module()
    report = stdout_path.read_text(errors="replace").strip().splitlines()
    meta["report"] = report[-1] if report else ""
    return meta


def load_rows(path):
    rows = []
    if not path.is_file():
        return rows
    for line in path.read_text(errors="replace").splitlines():
        parts = line.split(",")
        if len(parts) < 15:
            continue
        try:
            int(parts[0])
            int(parts[D9])
        except ValueError:
            continue
        rows.append((line, parts))
    return rows


def window_d9(rows, tids):
    hit = [i for i, (_line, parts) in enumerate(rows) if int(parts[0]) in tids]
    if not hit:
        return None
    total = 0
    for line, parts in rows[hit[0]:hit[-1] + 1]:
        total += int(parts[D9])
    return hit[0], hit[-1], total


def trim_rows(rows, tids, head, tail):
    span = window_d9(rows, tids)
    if span is None:
        return [], {"program_samples": 0, "trim_exhausted": True, "reason": "no samples for the recorded tids"}
    lo, hi, total = span
    window = rows[lo:hi + 1]
    start = 0
    acc = 0
    while start < len(window) and acc < head:
        acc += int(window[start][1][D9])
        start += 1
    end = len(window)
    acc = 0
    while end > start and acc < tail:
        end -= 1
        acc += int(window[end][1][D9])
    kept = [row for row in window[start:end] if int(row[1][0]) in tids]
    info = {
        "program_samples": sum(1 for row in window if int(row[1][0]) in tids),
        "window_samples": len(window),
        "window_d9": total,
        "kept_samples": len(kept),
        "trim_exhausted": start >= end,
    }
    if info["trim_exhausted"]:
        info["reason"] = "shared head+tail margin covers the whole run; raw trace kept, attack not extended"
        kept = []
    return kept, info


def main():
    runs = choose_runs(sys.argv[1:])
    require_root()
    preflight(runs)
    OUT.mkdir(parents=True, exist_ok=True)
    records = []
    for name, argv, unit, timeout in runs:
        print(f"--- {name} ---", flush=True)
        try:
            meta = collect_one(name, argv, timeout)
        except Exception as exc:
            stop_module()
            meta = {"name": name, "error": str(exc)}
        meta["unit"] = unit
        records.append(meta)
        print(meta.get("report") or meta.get("error"), flush=True)

    manifest_path = OUT / "MANIFEST.json"
    old = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    cal = next((r for r in records if r["name"] == "calibration"), None)
    if cal is not None:
        cal_rows = load_rows(OUT / "calibration.csv")
        span = window_d9(cal_rows, set(cal.get("tids") or []))
        if span is None:
            head = tail = 0
            cal_note = "calibration produced no samples for its pid; margins are zero"
        else:
            _lo, _hi, total = span
            head = total // 2
            tail = total - head
            cal_note = (
                "head and tail are each half of the calibration run's d9 sum; "
                "the control has no phase marker, so this is not a measured boundary"
            )
    else:
        span = None
        previous = old.get("calibration") or {}
        head = previous.get("head_d9", 0)
        tail = previous.get("tail_d9", 0)
        cal_note = previous.get("note", "reused the previous calibration margins")
    for rec in records:
        rows = load_rows(OUT / f"{rec['name']}.csv")
        rec["raw_rows"] = len(rows)
        if rec["name"] == "calibration":
            rec["trim"] = {"role": "control", "d9": 0 if span is None else span[2]}
            continue
        kept, info = trim_rows(rows, set(rec.get("tids") or []), head, tail)
        trimmed = OUT / f"{rec['name']}.trimmed.csv"
        trimmed.write_text("".join(line + "\n" for line, _parts in kept))
        rec["trim"] = info

    by_name = {rec["name"]: rec for rec in old.get("runs", [])}
    order = [rec["name"] for rec in old.get("runs", [])]
    for rec in records:
        by_name[rec["name"]] = rec
        if rec["name"] not in order:
            order.append(rec["name"])
    manifest = {
        "sampler": {
            "branch_expected": "rdpmc-microbench",
            "cpu": CPU,
            "period_ref_cycles": PERIOD,
            "events_file": str(EVENTS),
            "columns": [
                "pid", "core", "cyc",
                "d0_loads", "d1_l1d_replacement", "d2_stores", "d3_l1i_miss",
                "d4_branches", "d5_llc_reference", "d6_llc_miss",
                "d7_inst_user_kernel", "d8_inst_user", "d9_core_cycles",
                "d10_fixed2_late_read_not_interval", "handler_entry_ccnt",
                "cmdline", "exe",
            ],
            "not_legacy_features": (
                "These 11 counters are not the LLMSC detector's 11 columns. "
                "Do not score them with the saved LSTM, scaler, KDE, or threshold."
            ),
        },
        "calibration": {
            "head_d9": head,
            "tail_d9": tail,
            "note": cal_note,
        },
        "runs": [by_name[name] for name in order],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    user = os.environ.get("SUDO_USER")
    if user:
        run(["chown", "-R", f"{user}:", str(OUT)])
    print(f"wrote {OUT / 'MANIFEST.json'}")
    print(f"calibration head_d9={head} tail_d9={tail}")


if __name__ == "__main__":
    main()
