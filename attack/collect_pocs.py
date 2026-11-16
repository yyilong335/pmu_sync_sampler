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

# PoCs whose Flush+Reload cut-off must be calibrated before the victim starts.
# Calibrating while a contending victim runs inflates the threshold until every
# line looks cached, which destroys the signal.
THRESHOLD_PINNED = {"zombieload"}

# argv is relative to ATTACK unless absolute. unit is what one attempt is.
# Each argv is sized so the run captures ~2000 PMI samples at period 50,000
# (~41 ms of core time at the pinned 2.4 GHz; one PMI per ~53k REF cycles).
# zombieload stays startup-only: SMT is off on this host, so the PoC exits
# blocked by design and its trace is a short control, not an attack.
RUNS = [
    ("calibration", ["bin/calibration", "--attempts", "4"], "byte", None, 30),
    ("spectrev1", ["bin/spectrev1", "--attempts", "4"], "byte", None, 180),
    ("spectrev2", ["bin/spectrev2", "--attempts", "4", "--max-trials", "300"], "byte", None, 180),
    ("spectrev4", ["bin/spectrev4", "--attempts", "16", "--max-trials", "50"], "byte", None, 120),
    ("spectrev3", ["bin/meltdown", "--attempts", "132"], "byte", None, 180),
    ("pp", ["bin/pp", "--attempts", "4", "--max-trials", "14000"], "bit", None, 180),
    ("fr", ["bin/fr", "--attempts", "4", "--max-trials", "8600"], "bit", None, 180),
    ("ff", ["bin/ff", "--attempts", "4", "--max-trials", "10000"], "bit", None, 180),
    ("ret2spec", ["bin/ret2spec", "--attempts", "4"], "byte", None, 180),
    ("retbleed", ["bin/retbleed", "--attempts", "4"], "signal", None, 180),
    ("zombieload", ["bin/zombieload", "--attempts", "4", "--max-trials", "800"],
     "byte", ["bin/zombieload-victim"], 30),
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
    for name, argv, _unit, victim, _timeout in runs:
        paths = [argv[0]] + (victim or [])
        for path in paths:
            full = Path(path) if path.startswith("/") else ATTACK / path
            if not full.is_file():
                raise SystemExit(f"error: missing {full}")


def victim_cpu():
    """CPU to pin the ZombieLoad victim to.

    MDS needs the victim on a sibling hyperthread of the sampled CPU. This host
    has HT disabled in firmware (only 16 of the MADT's 224 local APICs are
    enabled), so thread_siblings_list is just "3" and no sibling exists. Fall
    back to a different physical core so the run still completes and the PoC's
    own diagnostic explains the failure.
    """
    path = Path(f"/sys/devices/system/cpu/cpu{CPU}/topology/thread_siblings_list")
    if path.is_file():
        for tok in path.read_text().strip().split(","):
            lo = tok.split("-")[0]
            if lo.isdigit() and int(lo) != CPU:
                return int(lo)
    return CPU + 1


def idle_threshold(poc):
    """Run the PoC's --self-test to get its idle Flush+Reload threshold.

    ZombieLoad calibrates the cut-off from a page that is not under attack. Run
    with a contending victim already scheduled, that calibration reads ~380-460
    cycles instead of ~200 and every line then looks cached. Ask for the number
    while the machine is quiet and pass it back in with --threshold.
    """
    argv = poc if poc[0].startswith("/") else str(ATTACK / poc[0])
    r = subprocess.run(" ".join([f"taskset -c {CPU}", argv, "--self-test"]),
                       shell=True, capture_output=True, text=True)
    for line in (r.stdout + r.stderr).splitlines():
        if line.startswith("threshold="):
            return int(line.split("threshold=")[1].split()[0])
    return None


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


def collect_one(name, argv, victim, timeout):
    configure()
    OUT.mkdir(parents=True, exist_ok=True)
    argv = list(argv)
    if name in THRESHOLD_PINNED:
        t = idle_threshold(argv)
        if t:
            argv += ["--threshold", str(t)]
            print(f"    {name}: pinned threshold={t} (measured without the victim)", flush=True)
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
        "victim": None,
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
    victim_proc = None
    if victim:
        vcpu = victim_cpu()
        vcmd = ["taskset", "-c", str(vcpu), str(ATTACK / victim[0])] + victim[1:]
        victim_proc = subprocess.Popen(vcmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        meta["victim"] = vcmd
        meta["victim_cpu"] = vcpu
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
    if victim_proc:
        victim_proc.send_signal(signal.SIGKILL)
        victim_proc.wait()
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
    for name, argv, unit, victim, timeout in runs:
        print(f"--- {name} ---", flush=True)
        try:
            meta = collect_one(name, argv, victim, timeout)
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
