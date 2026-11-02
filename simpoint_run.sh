#!/bin/bash
# Early-simpoint PMU collection for SPEC CPU2017/CPU2026, driven by pmu_plan.md.
#
# Adapted from spec_multibench_run.sh. Per benchmark: copy its run directory
# to local disk, arm the sampler (REF-driven, events_aegis.conf, period=50000
# REF cycles), launch the benchmark on CPU 3 exactly as profiled, and pipe
# textreader through simpoint_filter.py, which writes only the samples inside
# the benchmark's slices and exits at its stop point; the benchmark is then
# killed. With --to-end the benchmark runs to completion instead, and the
# summary's P is its total user-mode instruction count (plan section 4).
#
# A benchmark whose plan entry names thread T.N (N > 0) still runs all its
# threads on CPU 3; the sched_process_fork tracepoint (no PMU counter) is
# recorded on CPU 3 so the filter can tell which TID is the Nth thread
# created, and P counts only that thread's user instructions (plan section 6).
#
# The benchmark runs in a private mount namespace where the profiling nodes'
# glibc build (libc6 2.35-0ubuntu3.10) is bind-mounted over bastion's own;
# nothing outside that namespace sees it.
#
# Usage:
#   sudo ./simpoint_run.sh 2017/perl_1 2017/omnetpp
#   sudo ./simpoint_run.sh --to-end 2026/llvm_162 2026/gcc_591
#
# Output (results/simpoint/):
#   <suite>_<bench>.csv       kept samples: slice,start,end,p_prev,p,inside + the textreader row
#   <suite>_<bench>.summary   position, totals, slice coverage
#   <suite>_<bench>.log       per-run trace

set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

PLAN_SRC=/u/kbh8sa/simpoint-scripts/early_simpoints/pmu_plan.md
GLIBC_DIR=/localtmp/kbh8sa/glibc-2.35-0ubuntu3.10
WORK_ROOT=/localtmp/kbh8sa/simpoint_run
TRACE=/sys/kernel/tracing/instances/simpoint
KO="$HERE/module/pmu_sync_sample.ko"
EVENTS_CONF="$HERE/events_aegis.conf"
FILTER="$HERE/simpoint_filter.py"
OUT_DIR="$HERE/results/simpoint"
PLAN="$OUT_DIR/pmu_plan.md"
USER_NAME="${SUDO_USER:-kbh8sa}"

TO_END=""
if [ "${1:-}" = "--to-end" ]; then TO_END="--to-end"; shift; fi

# Runs as $USER_NAME inside the namespace: $1 run-dir copy, $2 binary, $3 args,
# $4 stdin file, $5 LD_LIBRARY_PATH, $6 the plan's library hashes. All of this
# runs off CPU 3; taskset then execs the binary, leaving no wrapper in between.
LAUNCH='
cd "$1" || exit 127
printf "%s\n" "$6" | sha256sum --quiet -c - || { echo "library SHA-256 mismatch" >&2; exit 126; }
ulimit -s unlimited || exit 126
export OMP_NUM_THREADS=1 OMP_THREAD_LIMIT=1 LD_LIBRARY_PATH="$5"
exec < "${4:-/dev/null}"
exec taskset -c 3 "./$2" $3
'

#-----------------------------------------------------------------------
# Preflight (once)
#-----------------------------------------------------------------------
if [ "$EUID" -ne 0 ]; then
    echo "error: must be run as root (insmod/rmmod)" >&2; exit 1
fi
if [ -z "${SUDO_USER:-}" ]; then
    echo "error: SUDO_USER empty -- invoke via 'sudo', not raw root" >&2; exit 1
fi
if [ "$#" -eq 0 ]; then
    echo "usage: sudo ./simpoint_run.sh [--to-end] SUITE/BENCH..." >&2; exit 1
fi
if [ ! -f "$KO" ]; then
    echo "error: missing $KO (build with: cd module && make)" >&2; exit 1
fi
if [ ! -r "$EVENTS_CONF" ]; then
    echo "error: missing $EVENTS_CONF" >&2; exit 1
fi
for f in libc.so.6 ld-linux-x86-64.so.2 libm.so.6 libmvec.so.1; do
    if [ ! -f "$GLIBC_DIR/$f" ]; then
        echo "error: missing $GLIBC_DIR/$f" >&2; exit 1
    fi
done
if [ "$(cat /proc/sys/kernel/nmi_watchdog 2>/dev/null)" = "1" ]; then
    echo "error: nmi_watchdog=1 -- run prepare_for_benchmarking.sh first" >&2; exit 1
fi
if command -v virsh >/dev/null 2>&1; then
    if [ -n "$(virsh list --name 2>/dev/null | sed '/^$/d')" ]; then
        echo "error: KVM guest running -- shut down before sampling" >&2; exit 1
    fi
fi
KO_VMAG=$(modinfo "$KO" | awk '/^vermagic:/ {print $2}')
if [ "$KO_VMAG" != "$(uname -r)" ]; then
    echo "error: .ko vermagic $KO_VMAG != running kernel $(uname -r) -- rebuild" >&2; exit 1
fi

mkdir -p "$OUT_DIR"
# The plan is readable only by $USER_NAME (root is squashed on NFS).
runuser -u "$USER_NAME" -- cat "$PLAN_SRC" > "$PLAN" || { echo "error: cannot read $PLAN_SRC" >&2; exit 1; }

#-----------------------------------------------------------------------
# run_one <suite/bench>
#-----------------------------------------------------------------------
run_one() {
    local name="${1/\// }" bench="${1/\//_}"
    local entry RUNDIR BIN ARGS STDIN SHA STOP THREAD LIBDIRS LIBS_SHA256
    entry="$(python3 "$FILTER" info "$PLAN" "$name")" || { echo "unknown bench: $1"; return 1; }
    eval "$entry"
    local tnum="${THREAD#T.}" thread_opts=""

    local work="$WORK_ROOT/$bench"
    local csv="$OUT_DIR/$bench.csv" sum="$OUT_DIR/$bench.summary"
    local log="$OUT_DIR/$bench.log" tr_err="$OUT_DIR/$bench.tr.err"
    : > "$csv"; : > "$sum"; : > "$log"; : > "$tr_err"

    {
    echo "=== $name starting at $(date -Iseconds) ==="
    echo "rundir=$RUNDIR"
    echo "command=./$BIN $ARGS${STDIN:+ < $STDIN}"
    echo "stop=$STOP mode=${TO_END:-stop at stop point} thread=$THREAD"

    echo "--- copy run directory to $work, check binary SHA-256 ---"
    if ! runuser -u "$USER_NAME" -- bash -c '
            rm -rf "$2" && mkdir -p "$2" && cp -a "$1/." "$2/" && cd "$2" &&
            echo "$3  $4" | sha256sum -c -
         ' _ "$RUNDIR" "$work" "$SHA" "$BIN"; then
        echo "copy or SHA-256 check failed -- skipping"; return 1
    fi

    # --- drop OS caches: aligned with Aegis's collector methodology ---
    echo "--- drop caches ---"
    sync
    echo 3 > /proc/sys/vm/drop_caches

    lsmod | grep -q '^pmu_sync_sample ' && rmmod pmu_sync_sample
    dmesg -C

    echo "--- insmod ---"
    insmod "$KO" || { echo "insmod failed"; return 1; }

    echo "--- configure events (aegis) period=50000 ---"
    echo 50000 > /sys/sync_pmu/period
    local slot=0
    while read -r ev enc _rest; do
        case "$ev" in ''|\#*) continue ;; esac
        [ "$slot" -ge 8 ] && continue
        local enc_dec=$((enc))
        echo "$enc_dec" > /sys/sync_pmu/$slot
        printf '  slot %d  %-18s 0x%04X\n' "$slot" "$ev" "$enc_dec"
        slot=$((slot + 1))
    done < "$EVENTS_CONF"
    while [ "$slot" -lt 8 ]; do
        echo 0 > /sys/sync_pmu/$slot
        slot=$((slot + 1))
    done

    if [ "$tnum" != 0 ]; then
        echo "--- record thread creation on CPU 3 (sched_process_fork) ---"
        [ -d "$TRACE" ] && rmdir "$TRACE"
        mkdir "$TRACE" && echo 1 > "$TRACE/events/sched/sched_process_fork/enable" ||
            { echo "tracing setup failed"; return 1; }
        thread_opts="--thread $tnum $TRACE/per_cpu/cpu3/trace_pipe"
    fi

    echo "--- launch textreader | simpoint_filter ---"
    "$HERE/textreader" 2> "$tr_err" |
        python3 "$FILTER" filter "$PLAN" "$name" $TO_END $thread_opts > "$csv" 2> "$sum" &
    local filter_pid=$!

    echo "--- arm sampler (status=1) ---"
    echo 1 > /sys/sync_pmu/status

    echo "--- launch $name on CPU 3 as $USER_NAME, glibc 3.10 namespace ---"
    # /sw is automounted; mount it here, where the automounter can, so the
    # namespace (slave: it receives our mounts) starts with it present.
    ls "$LIBDIRS" > /dev/null
    local t0 t1 which rc
    t0=$(date +%s)
    unshare -m --propagation slave bash -c '
        for f in libc.so.6 ld-linux-x86-64.so.2 libm.so.6 libmvec.so.1; do
            mount --bind "$1/$f" "/usr/lib/x86_64-linux-gnu/$f" || exit 125
        done
        shift
        exec runuser -u "$1" -- bash -c "$2" _ "${@:3}"
    ' _ "$GLIBC_DIR" "$USER_NAME" "$LAUNCH" "$work" "$BIN" "$ARGS" "$STDIN" "$LIBDIRS" "$LIBS_SHA256" \
        > "$OUT_DIR/$bench.stdout" 2> "$OUT_DIR/$bench.stderr" &
    local bench_pid=$!
    echo "bench pid=$bench_pid"

    wait -n -p which "$bench_pid" "$filter_pid"
    rc=$?
    if [ "$which" = "$bench_pid" ]; then
        echo "bench exited first, rc=$rc"
        # The module hands textreader only full buffers (63 samples). Stay
        # armed ~5,000 idle PMIs so the benchmark's last samples get through.
        sleep 0.1
    else
        echo "filter exited (stop point reached), rc=$rc -- killing bench"
        kill -TERM "$bench_pid" 2>/dev/null
        wait "$bench_pid"
        rc=$?
        echo "bench rc=$rc (143 = SIGTERM, expected)"
    fi
    t1=$(date +%s)
    echo "wall=$((t1-t0))s"

    echo "--- stop sampler ---"
    echo 0 > /sys/sync_pmu/status
    wait
    if [ "$tnum" != 0 ]; then
        echo 0 > "$TRACE/events/sched/sched_process_fork/enable"
        rmdir "$TRACE"
    fi

    echo "--- results ---"
    echo "missed: $(cat /sys/sync_pmu/missed 2>/dev/null || echo -1)"
    cat "$sum"
    echo "bench stderr (tail):"; tail -3 "$OUT_DIR/$bench.stderr"

    echo "--- dmesg tail ---"
    dmesg | tail -5

    rmmod pmu_sync_sample && echo "rmmod ok"
    runuser -u "$USER_NAME" -- rm -rf "$work"
    echo "=== $name done at $(date -Iseconds) ==="
    } 2>&1 | tee -a "$log"

    chown "$USER_NAME:" "$OUT_DIR/$bench".* 2>/dev/null || true
    return 0
}

#-----------------------------------------------------------------------
# main
#-----------------------------------------------------------------------
for b in "$@"; do
    echo
    echo "############ $b ############"
    run_one "$b" || true
done

chown "$USER_NAME:" "$OUT_DIR" "$PLAN" 2>/dev/null || true
echo "=== ALL DONE. results: $OUT_DIR ==="
