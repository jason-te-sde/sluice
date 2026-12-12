# Benchmark protocol

This file fixes how the sluice benchmarks are run. It is committed before any benchmark
is run, so the numbers in `results.md` cannot shape the method. If a method change is
needed after a run, it goes in a later commit with the reason, and the affected
benchmark is rerun in full.

## Rules for every benchmark

- **Machine state.** Before each benchmark, record `uptime` and the five processes with the
  highest CPU use (`ps -Ao pcpu,comm -r | head -6`, executable paths reduced to base names).
- **Load gate.** Start a benchmark only when the 1-minute load average is below 2.0. If it is
  higher, wait 60 s and check again, at most 10 times. After that, run anyway and record the
  load in `results.md`.
- **Database.** A throwaway Postgres 17 cluster from `scripts/pgtest.sh start` (port 55432),
  on the same machine as the benchmark. It is stopped after the last benchmark.
- **No filtering.** Every trial and every sample is kept. A failed trial (a worker that never
  appended within 60 s) is counted and reported, never dropped silently. No run is repeated
  because its numbers look unfavourable.
- **Percentiles.** Nearest rank: the value at rank `ceil(q * n)` of the sorted samples. With
  50 samples, p99 is the largest sample.
- **Reporting.** Every number in `results.md` is copied from the result JSON as measured, with
  the run date, the commit SHA the benchmark ran at and the machine block.
- **Result JSON.** Parameters, raw sample counts, percentiles and an `environment` block
  (Python version, Postgres `server_version`, `platform.platform()`, CPU count, git SHA). No
  file system paths.
- **Seeds.** All randomness (kill points, fault rolls) derives from `--seed`, default 0.

## 1. Recovery time

How long a fresh worker takes to resume a task whose previous worker was killed, as a
function of log length.

- **Log lengths.** L in {10, 100, 1000} events.
- **Pre-building.** For each L, 50 tasks are built through the normal worker path: a `Worker`
  on `PostgresStore` runs a scripted task of read-tool steps (two events each, plus the
  submission) until the log holds exactly L events, then releases its lease. The task is
  not terminal. The kernel configuration is the crash demo's with a larger step budget:
  `execute_timeout_ms=200`, `max_steps=32 + R`, `max_tokens=200_000`, where R = L + 20 is the
  number of scripted read steps. All other values are the kernel defaults.
- **Trial (K = 50 per L).**
  1. Start worker A, a `crashdemo` process, on the pre-built task (lease TTL 1_500 ms, no
     pacing sleeps). Wait for it to print `ready`.
  2. Poll the event count every 2 ms. When it reaches L + k (k seeded, uniform in 1..5), send
     SIGKILL to A. The task is still non-terminal: only read steps remain in the script.
  3. Wait until the lease row's expiry has passed, plus 50 ms.
  4. Record `t_spawn`, then start worker B, a fresh `crashdemo` process on the same task. B
     records the time its lease acquisition returns (`t_lease`) and the time its first
     `PostgresStore.append` returns (`t_append`), all in epoch nanoseconds, and prints them.
     The parent then kills B.
- **Measured.** (a) `t_append - t_spawn`: process start, imports, migration check, replay of
  the log, takeover and the first append. (b) `t_append - t_lease`: replay and the first
  append only. The first append can include one read-tool call to the target (about one
  query).
- **Reported.** p50 and p99 in ms for (a) and (b), per L, with the number of completed and
  failed trials.

## 2. Per-step overhead

The cost of one kernel step and one durable append, with model and tool time at zero.

- **Workload.** One task. 10_000 events after the submission, alternating a `ModelReplied`
  (from a `ScriptedModel` that always proposes one read-tool call) and a `ToolReturned` (from
  a no-op read tool). Each event is produced from the outstanding effect before timing
  starts, so only the two timed operations below are in the numbers. Kernel configuration:
  `max_steps=6_000`, `max_tokens=1_000_000_000`, other values default.
- **Timed per event.** `step(state, event, cfg)`; then `store.append` of that single event
  with `expected_version` and the lease epoch. Total is their sum. Samples are taken with
  `time.perf_counter_ns`.
- **Stores.** `PostgresStore` on the local Postgres 17, and `MemoryStore`. The step time is
  the same code in both; the append time is the difference between them.
- **Reported.** p50 and p99 in microseconds for step, append and total, per store, over all
  10_000 events. There is no warm-up exclusion. The log grows during the run, so both costs
  include any growth with log length.

## 3. Throughput

How many steps one worker advances per second across N concurrent tasks.

- **Tasks.** N in {1, 10, 100}, all created before the clock starts, each running an endless
  scripted sequence of read-tool steps. Kernel configuration: `max_steps=20_000`,
  `max_tokens=1_000_000_000`, other values default.
- **Worker.** One `Worker` on `PostgresStore`, with the default lease TTL. It advances the
  tasks round-robin by one effect per turn (`Worker.run(task, max_effects=1)`: acquire the
  lease, fold the log, handle one effect, append, release).
- **Stop.** After 20_000 steps or 60 s of wall time, whichever comes first. A step is one
  turn that appends one event.
- **Reported.** Steps, elapsed seconds, steps per second and which limit ended the run,
  per N. Also the p50 and p99 turn latency in ms. The event count in the database is checked
  against the step count.

## 4. Crash drill

Whether SIGKILLs at random times ever cause a write to be applied twice.

- **Trials.** K = 200. Each trial is its own task with a three-action plan (`set_field`,
  `set_field`, `create_object`) and is run by `crashdemo` with a Postgres-backed target
  (`PgExternal`): `TIMEOUT_AFTER_COMMIT` rate 0.1 (the write commits, then the call times
  out) and `TIMEOUT_BEFORE_COMMIT` rate 0.05 (the call times out before the write). The
  target's commit table has no unique key, so a second execution stays visible. Lease TTL
  1_500 ms, `execute_timeout_ms=200`, kernel defaults otherwise, 20 ms pacing before every
  append.
- **Trial steps.** Start worker A. After `ready`, wait a seeded random 50 to 400 ms, send
  SIGKILL. Wait for the lease to expire (plus 50 ms). Start worker B on the same task and
  let it run to completion (60 s limit). Trials run one at a time; the target's tables are
  emptied before the first trial.
- **Reported.** Duplicate commits (the same idempotency key committed more than once; the
  target is 0), total commits, commits not matching any dispatched key, reconcile
  resolutions recorded in the task logs, tasks DONE, tasks killed before they were DONE, and
  tasks not DONE at the end.
- **Stop rule.** Any duplicate commit means the benchmark has found a bug. The result is not
  published as a number: the seed and task are recorded, and the defect is debugged and fixed
  at its root first.

## 5. Crash-drill soak

Whether 72 hours of crash drills, run back to back on one machine, ever apply a write twice or
leave a task stuck. Added after the first four benchmarks had been published, and committed
before the first soak run.

- **Runs.** The crash drill of section 4, unchanged: 200 trials per run with the same kill
  window, fault rates, lease and timeouts. Runs follow each other with `--seed 1`,
  `--seed 2`, and so on, on one Postgres cluster from `scripts/pgtest.sh` on the same
  machine. Each run empties the target's tables when it starts, so duplicates are counted
  within a run. Task ids are unique across runs.
- **Duration.** 72 hours from the start of the first run. A new run starts only while at
  least 15 minutes remain, and the last run is allowed to finish.
- **Limits.** Each run has a 30-minute limit; a normal run takes about 11 minutes on a
  4-vCPU machine. A run that hits the limit, or exits without writing its result, is
  recorded as stalled or failed, and the soak goes on with the next seed. Three such runs in
  a row stop the soak.
- **Stop rule.** A run that reports a duplicate commit stops the soak, as in section 4. The
  database is kept for debugging, the seed is recorded, and the defect is fixed at its root
  before any number is published.
- **Load.** The load gate runs once, before the first run. The 1-minute load average is
  recorded at the start of every run.
- **Reported.** The number of runs, trials and SIGKILLs; duplicate commits; commits without
  a dispatched key; tasks DONE, and tasks not DONE by status; failed trials (a worker A that
  never printed `ready`, or a worker B that did not finish within its limit); worker B
  exits other than 0; runs that hit the limit or failed; reconcile resolutions; and the
  p50 and maximum run duration. Totals are sums over all runs, and nothing is left out.
- **Result files.** One CSV row per run, a summary JSON, and the full JSON of every run
  compressed into one file.

## 6. Same-machine version comparison

Whether a release changed recovery time, per-step overhead or throughput, with the machine
held fixed. Added after the v0.2.0 pass, which ran on a different CPU model from the v0.1.0
pass, and committed before the first comparison run.

- **Versions.** v0.1.0 (`995a046`) and v0.2.0 (`49c3066`), each in its own checkout on one
  machine. The benchmark code and `scripts/pgtest.sh` are the same in both.
- **Blocks.** Three blocks, in the order v0.1.0, v0.2.0, v0.1.0. Each block starts a fresh
  cluster from `scripts/pgtest.sh`, runs sections 2, 3 and 1 in that order, and stops the
  cluster, which deletes its data. The second v0.1.0 block shows how far the machine drifts
  between blocks.
- **Load.** The load gate runs before every benchmark, and machine state is recorded as for
  any benchmark.
- **Reported.** Every figure of every block as measured. The v0.2.0 figure is set against
  both v0.1.0 figures. A difference no larger than the gap between the two v0.1.0 blocks is
  reported as no measurable change, not as a speed-up or a slowdown.

## How to reproduce

```
scripts/pgtest.sh start
uv run sluice bench recovery      --dsn "$(scripts/pgtest.sh dsn)" --out results/recovery.json
uv run sluice bench step_overhead --dsn "$(scripts/pgtest.sh dsn)" --out results/step_overhead.json
uv run sluice bench throughput    --dsn "$(scripts/pgtest.sh dsn)" --out results/throughput.json
uv run sluice bench drill         --dsn "$(scripts/pgtest.sh dsn)" --out results/drill.json
scripts/pgtest.sh stop
```
