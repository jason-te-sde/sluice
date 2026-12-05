# Benchmark results

Measured with the method in [`protocol.md`](protocol.md). Every number below is copied from the JSON in `results/` as measured, unrounded. No completed run was filtered or repeated.

## Environment

| Item | Value |
| --- | --- |
| python | 3.12.14 |
| postgres | 17.10 (Homebrew) |
| platform | macOS-27.2.1-arm64-arm-64bit |
| cpu_count | 8 |
| git_sha | 1b6eee79aff7a4f4c6511bc2ed204a946655eed0, 46995aadc32c30768f1b842f4b7fba06f8e6e718 |

| Benchmark | Started (UTC) | Commit |
| --- | --- | --- |
| recovery | 2026-12-05T01:24:31+00:00 | 46995aadc32c30768f1b842f4b7fba06f8e6e718 |
| step_overhead | 2026-12-04T19:19:06+00:00 | 1b6eee79aff7a4f4c6511bc2ed204a946655eed0 |
| throughput | 2026-12-04T19:20:38+00:00 | 1b6eee79aff7a4f4c6511bc2ed204a946655eed0 |
| drill | 2026-12-04T19:37:37+00:00 | 1b6eee79aff7a4f4c6511bc2ed204a946655eed0 |

## 1. Recovery time

Milliseconds. (a) spawn to first append; (b) lease acquired to first append. p99 over 50 trials is the largest trial.

| Log events | Trials done / failed | (a) p50 | (a) p99 | (b) p50 | (b) p99 |
| --- | --- | --- | --- | --- | --- |
| 10 | 50 / 0 | 236.601 | 513.398 | 8.666 | 11.328 |
| 100 | 50 / 0 | 237.264 | 255.16 | 11.604 | 14.277 |
| 1000 | 50 / 0 | 267.284 | 292.86 | 35.907 | 43.177 |

Machine state before the run:

```
date_utc: 2026-12-05T01:24:31Z
waits: 3 x 60s
17:24  up 12 days, 19:11, 1 user, load averages: 1.79 2.11 1.87
%CPU COMM
30.9 (desktop app)
29.4 WindowServer
10.7 WindowManager
9.9 (desktop app)
8.6 (desktop app)
after:
18:04  up 12 days, 19:51, 1 user, load averages: 1.64 2.48 2.45
```

## 2. Per-step overhead

Microseconds, 10_000 events per store. Step is the same code in both stores.

| Store | Operation | n | p50 | p99 |
| --- | --- | --- | --- | --- |
| Postgres 17 | step | 10000 | 51.167 | 89.959 |
| Postgres 17 | append | 10000 | 2866.166 | 5381.875 |
| Postgres 17 | step + append | 10000 | 2916.0 | 5446.708 |
| MemoryStore | step | 10000 | 39.375 | 77.375 |
| MemoryStore | append | 10000 | 67.292 | 155.875 |
| MemoryStore | step + append | 10000 | 106.334 | 228.708 |

Machine state before the run:

```
date_utc: 2026-12-04T19:19:05Z
waits: 10 x 60s
11:19  up 12 days, 13:06, 1 user, load averages: 2.05 2.87 3.66
%CPU COMM
4.6 (desktop app)
2.5 (command-line process)
2.1 com.apple.DriverKit-AppleBCMWLAN
2.0 (desktop app)
1.7 (command-line process)
after:
11:19  up 12 days, 13:06, 1 user, load averages: 2.46 2.87 3.63
```

## 3. Throughput

One worker, Postgres, round-robin by one effect per turn. Turn latency in ms.

| Tasks | Steps | Elapsed (s) | Steps/s | Stopped by | Turn p50 | Turn p99 | Events in log / expected |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1212 | 60.01323445793241 | 20.195545381737055 | time | 48.701583 | 89.962417 | 1213 / 1213 |
| 10 | 2723 | 60.00640316598583 | 45.37849056654527 | time | 21.659875 | 31.856958 | 2733 / 2733 |
| 100 | 3613 | 60.01170099992305 | 60.2049257028164 | time | 15.92725 | 29.272334 | 3713 / 3713 |

Machine state before the run:

```
date_utc: 2026-12-04T19:20:38Z
waits: 1 x 60s
11:20  up 12 days, 13:07, 1 user, load averages: 1.79 2.60 3.47
%CPU COMM
5.6 searchpartyuseragent
2.9 com.apple.DriverKit-AppleBCMWLAN
2.7 (desktop app)
2.6 (desktop app)
2.5 searchpartyd
after:
11:23  up 12 days, 13:10, 1 user, load averages: 4.34 3.07 3.48
```

## 4. Crash drill

200 SIGKILLs at seeded random times (50 to 400 ms after start), three-action plans, `TIMEOUT_AFTER_COMMIT` rate 0.1, `TIMEOUT_BEFORE_COMMIT` rate 0.05.

| Measure | Value |
| --- | --- |
| Trials | 200 |
| Trials failed | 0 |
| Workers already finished when killed | 0 |
| Tasks DONE | 200 |
| Tasks not DONE (by status) | {} |
| Total commits | 600 |
| Duplicate commits | 0 |
| Commits without a dispatched key | 0 |
| Reconcile resolutions in task logs | 207 |

Machine state before the run:

```
date_utc: 2026-12-04T19:37:37Z
waits: 2 x 60s
11:37  up 12 days, 13:24, 1 user, load averages: 1.62 2.71 3.29
%CPU COMM
56.2 launchd
53.4 (desktop app)
53.2 (desktop app)
10.8 spotlightknowledged.updater
3.5 WindowServer
after:
11:46  up 12 days, 13:33, 1 user, load averages: 1.98 2.25 2.77
```

## Method notes

- The benchmarks first ran in the order step overhead, throughput, recovery, crash drill, each after the load gate in the protocol. The first two recovery attempts aborted (see below), so the recovery run reported here was made last, after the crash drill and after the log-building fix. A machine block shows the load when it started; "waits" is the number of 60 s waits the gate used. Where the load stayed at or above 2.0 after 10 waits (step overhead), the run went ahead and the load is as shown.
- Deviation from the protocol: the crash drill's worker B had a 150 s limit (`WAIT_S` in `drill.py`), not 60 s. It had no effect: every worker B in the 200 trials exited with status 0 well inside either limit.
- Deviation from the protocol: Postgres was started and stopped around each run of the benchmark script: one cluster served the first pass over all four benchmarks, and each recovery re-run used a fresh cluster. The final recovery run therefore ran on a different cluster from the other three results.
- Step overhead, throughput and the crash drill ran at commit `1b6eee7`; recovery ran at `46995aa`. The commits between them change only how recovery builds its logs (one task at a time instead of four processes, because four processes exhausted local TCP ports: the store opens a connection per operation). Two earlier recovery attempts aborted while building logs with that error and produced no numbers.
- Recovery logs are built before the trials of a length start, outside the timed window.
- Recovery (a) includes about 230 ms of process start and imports; (b) is replay plus the first append. The step counts in throughput match the events in the database for every task count.
- A p99 over 50 samples is the largest sample. The recovery (a) p99 of 513.398 ms at 10 events is one slow trial, kept.
- In the machine-state blocks, process names other than system services are generalized ("desktop app", "command-line process"). The %CPU and load figures are as recorded.
- The worker's execute window changed after these measurements: the call must now start within 1_000 ms of its dispatch marker, and `Absent` is trusted only after `dispatched_at + execute_timeout_ms + 1_000`. The timed parts of recovery, step overhead and throughput dispatch no write, so that path does not touch their numbers. The crash drill does dispatch writes; it will be re-run on the next measurement pass. Separately, the worker now encodes and decodes each result event once before appending it; recovery and throughput run through the worker, and that cost was not in the measured runs.

## How to reproduce

```
scripts/pgtest.sh start
uv run sluice bench recovery      --dsn "$(scripts/pgtest.sh dsn)" --out results/recovery.json
uv run sluice bench step_overhead --dsn "$(scripts/pgtest.sh dsn)" --out results/step_overhead.json
uv run sluice bench throughput    --dsn "$(scripts/pgtest.sh dsn)" --out results/throughput.json
uv run sluice bench drill         --dsn "$(scripts/pgtest.sh dsn)" --out results/drill.json
scripts/pgtest.sh stop
```
