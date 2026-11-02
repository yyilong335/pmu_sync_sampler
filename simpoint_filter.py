#!/usr/bin/env python3
"""Keep only the PMU samples that fall inside a benchmark's early simpoint slices.

  simpoint_filter.py info PLAN BENCH
      Print BENCH's entry from pmu_plan.md as shell assignments (for simpoint_run.sh).

  textreader | simpoint_filter.py filter PLAN BENCH [--to-end] [--thread N FORKS] > BENCH.csv
      Track the position P (user-mode instructions since exec, summed over every
      CPU-3 sample) and write only the samples whose window [P_prev, P) overlaps a
      slice. Exits once P reaches the stop point; with --to-end it reads until
      textreader ends, so P is the whole run's total (calibration). Summary -> stderr.
      With --thread N, P counts only the user instructions of the benchmark's
      thread T.N, the Nth thread it created; FORKS is the trace_pipe of CPU 3's
      sched_process_fork events, which gives each thread's TID in creation order.

BENCH is a plan heading without '### ', e.g. "2017 perl_1".
"""
import os
import re
import shlex
import sys

INST, INST_ALL = 11, 10   # textreader columns d8 (FIXED_CTR0, user-only) and d7 (slot 7, kernel+user)


def s32(v):
    # textreader prints its last buffer a second time at EOF. Read as signed 32-bit,
    # that copy's first row is negative and the copy sums to zero.
    v = int(v)
    return v - (1 << 32) if v >= 1 << 31 else v


def load(plan, bench):
    text = open(plan).read()
    m = re.search(rf'^### {re.escape(bench)}\n(.*?)(?=^### |\Z)', text, re.M | re.S)
    if not m:
        sys.exit(f'{bench}: not in {plan}')
    sec = m.group(1)

    def field(pat):
        f = re.search(pat, sec)
        return f.group(1) if f else ''

    cmd = field(r'- Command: `([^`]+)`').split(None, 1)
    e = dict(rundir=field(r'- Run directory: `([^`]+)`'),
             bin=cmd[0][2:], args=cmd[1] if len(cmd) > 1 else '',
             stdin=field(r'- Command: `[^`]+` with stdin from `([^`]+)`'),
             sha=field(r'- Binary SHA-256: `([0-9a-f]{64})`'),
             thread=field(r'- Thread: `([^`]+)`'),
             stop=int(field(r'\*\*Stop point: ([\d,]+) user instructions').replace(',', '')))
    e['slices'] = [tuple(int(c.replace(',', '')) for c in row)
                   for row in re.findall(r'^\| ([\d,]+) \| ([\d,]+) \| ([\d,]+) \|', sec, re.M)]
    e['libs'] = re.findall(r'^\| `(/[^`]+)` \| `([0-9a-f]{64})` \|', text, re.M)
    assert e['slices'] and e['slices'][-1][2] == e['stop'], bench
    return e


def info(e):
    libdirs = sorted({p.rsplit('/', 1)[0] for p, _ in e['libs'] if not p.startswith('/usr/')})
    for k, v in [('RUNDIR', e['rundir']), ('BIN', e['bin']), ('ARGS', e['args']),
                 ('STDIN', e['stdin']), ('SHA', e['sha']), ('STOP', e['stop']),
                 ('THREAD', e['thread']), ('LIBDIRS', ':'.join(libdirs)),
                 ('LIBS_SHA256', '\n'.join(f'{h}  {p}' for p, h in e['libs']))]:
        print(f'{k}={shlex.quote(str(v))}')


FORK = re.compile(rb'sched_process_fork: comm=.* pid=\d+ child_comm=.* child_pid=(\d+)')


class Forks:
    """Threads created on CPU 3, read from a trace_pipe: tnum maps TID -> SDE thread number.

    trace_pipe consumes events without pausing the trace (opening the trace file would),
    and a fork event is readable once traced, i.e. before the new thread runs."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self.tnum, self.rest, self.n = {}, b'', 0

    def drain(self):
        while True:
            try:
                b = os.read(self.fd, 1 << 16)
            except BlockingIOError:
                break
            if not b:
                break
            self.rest += b
        *lines, self.rest = self.rest.split(b'\n')
        for m in filter(None, map(FORK.search, lines)):
            self.n += 1
            self.tnum[m.group(1)] = self.n


def run_filter(e, to_end, thread=0, forks=None):
    slices, stop = e['slices'], e['stop']
    out = sys.stdout.buffer
    out.write(b'slice,start,end,p_prev,p,inside,pid,core,cyc,d0,d1,d2,d3,d4,d5,d6,d7,d8,d9,d10,'
              b'handler_entry_ccnt,cmdline,exe\n')
    p = p_all = rows = k = 0
    by_pid, kept, covered = {}, [0] * len(slices), [0] * len(slices)
    fk = Forks(forks) if thread else None
    tnum = fk.tnum if thread else {}
    owner = None
    for line in sys.stdin.buffer:
        f = line.split(b',', 15)
        rows += 1
        d, d_all = s32(f[INST]), s32(f[INST_ALL])
        key = f[0]
        if thread:
            # Per-thread sums would not cancel textreader's duplicated last buffer.
            if d < 0 or d_all < 0:
                break
            # Idle (pid 0) and kernel threads (no cmdline or exe) run no user code:
            # their windows' user instructions belong to the last user thread seen.
            if f[0] != b'0' and f[15].strip() != b',':
                owner = f[0]
                if owner not in tnum:
                    # A thread's fork event is traced before it runs, so its TID is
                    # readable by now; a TID the benchmark did not create is its main thread.
                    fk.drain()
                    tnum.setdefault(owner, 0)
            key = owner
        p_all += d_all
        u = by_pid.setdefault(key, [0, 0])
        u[0] += d
        u[1] += d_all
        if thread and (owner is None or tnum[owner] != thread):
            continue
        p0, p = p, p + d
        if d > 0:
            while k < len(slices) and slices[k][2] <= p0:
                k += 1
            j = k
            while j < len(slices) and slices[j][1] < p:
                n, s, end = slices[j]
                inside = min(p, end) - max(p0, s)
                if inside > 0:
                    out.write(b'%d,%d,%d,%d,%d,%d,' % (n, s, end, p0, p, inside) + line)
                    kept[j] += 1
                    covered[j] += inside
                j += 1
        if p >= stop and not to_end:
            break
    out.flush()

    full = sum(c == end - s for c, (_, s, end) in zip(covered, slices))
    w = sys.stderr.write
    w(f'samples read:         {rows:,}\n')
    w(f'P (user INST, d8):    {p:,}   stop point {stop:,}   P - stop {p - stop:+,}\n')
    w(f'kernel+user INST, d7: {p_all:,} (all samples, incl. idle loop)\n')
    if thread:
        fk.drain()
        w(f'P counts thread T.{thread} only. User INST per thread (idle and kernel-thread '
          f'samples credited to the last user thread):\n')
        for tid, n in sorted(tnum.items(), key=lambda t: t[1]):
            w(f'  T.{n:<3} tid {tid.decode():>8}   user {by_pid.get(tid, [0])[0]:,}\n')
        w(f'  before any user thread: {by_pid.get(None, [0])[0]:,}\n')
        if sum(n == 0 for n in tnum.values()) > 1:
            w('  WARNING: several TIDs missing from the fork trace were all taken as T.0\n')
    else:
        main = max(by_pid, key=lambda q: by_pid[q][0]) if by_pid else b'-'
        mu, ma = by_pid.get(main, [0, 0])
        w(f'main pid {main.decode()}:        user {mu:,}   kernel+user {ma:,}'
          + (f'   kernel share {(ma - mu) / ma:.4%}\n' if ma else '   (slot 7 not programmed?)\n'))
        w(f'user INST elsewhere:  pid 0 {by_pid.get(b"0", [0])[0]:,}; other pids '
          f'{sum(v[0] for q, v in by_pid.items() if q not in (main, b"0")):,}\n')
    w(f'slices fully covered: {full} of {len(slices)}; rows kept {sum(kept):,}\n')
    for (n, s, end), r, c in zip(slices, kept, covered):
        if c != end - s:
            w(f'  slice {n:,} [{s:,}, {end:,}): {c:,} of {end - s:,} instructions in {r} rows\n')
    w('stopped at the stop point\n' if p >= stop and not to_end else
      'read to end of input\n' if to_end else 'INPUT ENDED BEFORE THE STOP POINT\n')


if __name__ == '__main__':
    if len(sys.argv) < 4 or sys.argv[1] not in ('info', 'filter'):
        sys.exit(__doc__)
    entry = load(sys.argv[2], sys.argv[3])
    if sys.argv[1] == 'info':
        info(entry)
    else:
        opts = sys.argv[4:]
        t = opts.index('--thread') if '--thread' in opts else None
        run_filter(entry, '--to-end' in opts,
                   int(opts[t + 1]) if t is not None else 0, opts[t + 2] if t is not None else None)
