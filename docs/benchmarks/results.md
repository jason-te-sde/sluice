# Benchmark results

Measured with the method in [`protocol.md`](protocol.md). Every number below is copied from the JSON in `results/` as measured, unrounded. No completed run was filtered or repeated.

There are two passes. Sections 1 to 4 are the first pass, on an Apple M2. The [Linux pass](#linux-digitalocean-c-4) ran on a DigitalOcean c-4 Droplet at `995a046` (v0.1.0), after the worker fixes in the last method note, and adds a recovery row against a managed PostgreSQL, a 5,000-seed simulator soak and a live model contract test.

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
- The worker's execute window changed after these measurements: the call must now start within 1_000 ms of its dispatch marker, and `Absent` is trusted only after `dispatched_at + execute_timeout_ms + 1_000`. The timed parts of recovery, step overhead and throughput dispatch no write, so that path does not touch their numbers. The crash drill does dispatch writes; it was re-run at `995a046` in the [Linux pass](#linux-digitalocean-c-4). Separately, the worker now encodes and decodes each result event once before appending it; recovery and throughput run through the worker, and that cost was not in the measured runs.

## Linux (DigitalOcean c-4)

The second pass: the same protocol and commands, at `995a046` (v0.1.0), on a DigitalOcean CPU-Optimized Droplet. The result JSON is in `results/linux-do-c4/`.

| Item | Value |
| --- | --- |
| machine | DigitalOcean CPU-Optimized Droplet `c-4`: 4 dedicated vCPUs, 8 GB, region sfo2 |
| cpu | Intel Xeon Platinum 8168 @ 2.70GHz, KVM guest, 1 thread per core |
| os | Ubuntu 24.04.5 LTS, kernel 6.8.0-149-generic |
| python | 3.12.14 |
| postgres | 17.12 (Ubuntu 17.12-1.pgdg24.04+1), from `scripts/pgtest.sh` on the same machine |
| platform | Linux-6.8.0-149-generic-x86_64-with-glibc2.39 |
| cpu_count | 4 |
| git_sha | 995a0461997964afa518f3eeb0ec5b11a701fd97 |

| Benchmark | Started (UTC) | Commit |
| --- | --- | --- |
| drill | 2026-12-05T22:19:13+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |
| recovery | 2026-12-05T22:29:57+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |
| step_overhead | 2026-12-05T23:56:06+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |
| throughput | 2026-12-05T23:57:26+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |
| simulator soak, 5,000 seeds | 2026-12-06T00:00:27+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |
| recovery, managed PostgreSQL | 2026-12-06T00:21:42+00:00 | 995a0461997964afa518f3eeb0ec5b11a701fd97 |

### Crash drill (Linux)

The same drill as section 4, now with the current worker: the execute window timed from the call, the approval re-check after the marker and the clock-only check last.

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
| Reconcile resolutions in task logs | 205 |

### Recovery time (Linux)

Milliseconds. (a) spawn to first append; (b) lease acquired to first append. p99 over 50 trials is the largest trial.

| Log events | Trials done / failed | (a) p50 | (a) p99 | (b) p50 | (b) p99 |
| --- | --- | --- | --- | --- | --- |
| 10 | 50 / 0 | 313.946987 | 339.904689 | 21.521696 | 31.661678 |
| 100 | 50 / 0 | 319.443361 | 354.108927 | 26.980826 | 34.035337 |
| 1000 | 50 / 0 | 391.783437 | 420.730115 | 83.026301 | 90.061801 |

### Recovery time with a managed PostgreSQL (Linux)

Worker processes on the same c-4; the database is a DigitalOcean Managed PostgreSQL cluster (PostgreSQL 17.12, `db-s-1vcpu-1gb`: one node, 1 vCPU, 1 GB, region sfo2), reached over the VPC private network with TLS (`sslmode=require`). The store opens a new TLS connection for every operation. This row departs from the protocol's "Database" rule on purpose: the database is not on the benchmark machine.

Milliseconds, as in the local table. The result JSON is `results/linux-do-c4/recovery-managed-pg.json`.

| Log events | Trials done / failed | (a) p50 | (a) p99 | (b) p50 | (b) p99 |
| --- | --- | --- | --- | --- | --- |
| 10 | 50 / 0 | 494.887317 | 646.380584 | 86.403822 | 178.964265 |
| 100 | 50 / 0 | 498.730147 | 650.23074 | 96.163288 | 206.886712 |
| 1000 | 50 / 0 | 577.731294 | 712.284141 | 160.832007 | 215.778597 |

Against the local cluster on the same Droplet, (b) p50 is higher by 64.882126 ms at 10 events, 69.182462 ms at 100 and 77.805706 ms at 1,000. That is of the order of the connection cost in the probe described in the method notes below (p50 41.096 ms per connection to the managed cluster, 4.520 ms locally), with at least two store operations between the lease and the first append. The run took 11_020 s, most of it building the 1,000-event logs before their trials.

### Per-step overhead (Linux)

Microseconds, 10_000 events per store. Step is the same code in both stores.

| Store | Operation | n | p50 | p99 |
| --- | --- | --- | --- | --- |
| Postgres 17 | step | 10000 | 166.507 | 362.491 |
| Postgres 17 | append | 10000 | 7346.518 | 8760.248 |
| Postgres 17 | step + append | 10000 | 7509.716 | 8951.097 |
| MemoryStore | step | 10000 | 86.094 | 177.016 |
| MemoryStore | append | 10000 | 139.958 | 578.262 |
| MemoryStore | step + append | 10000 | 227.027 | 734.698 |

### Throughput (Linux)

One worker, Postgres, round-robin by one effect per turn. Turn latency in ms.

| Tasks | Steps | Elapsed (s) | Steps/s | Stopped by | Turn p50 | Turn p99 | Events in log / expected |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 736 | 60.07915067800059 | 12.250506068979833 | time | 82.336431 | 126.949469 | 737 / 737 |
| 10 | 1290 | 60.03758896799991 | 21.486539052851892 | time | 46.847736 | 59.784546 | 1300 / 1300 |
| 100 | 1538 | 60.00608610600011 | 25.63073347731994 | time | 38.692178 | 45.527611 | 1638 / 1638 |

### Simulator soak (Linux)

`SLUICE_SOAK_SEEDS=5000 uv run pytest tests/sim -m soak -q` runs the four soak tests in `tests/sim/test_soak.py`: seeds 0 to 4,999 in the default fault profile, which must break none of R1 to R8 (checked after every append); 50 seeds with a 4-step budget and 200 seeds with a pause at every worker hook point, under the same rule; and 50 seeds that must fire every fault kind.

| Measure | Value |
| --- | --- |
| Tests | 4 passed, 56 deselected |
| Wall time | 1273.56 s |

The output is in `results/linux-do-c4/soak.txt`.

### Live model contract test

`tests/live` run against DigitalOcean serverless inference (`https://inference.do-ai.run/v1`) through `OpenAICompatAdapter`, model `deepseek-v4-flash-0731`, on 2026-12-05 at 22:11 UTC, from the Apple M2. The test asks for a tool call, checks that the model calls `get_time`, sends back a tool result and checks that the final answer is not empty.

| Test | Result |
| --- | --- |
| `test_openai_compat_tool_loop` | passed |
| `test_anthropic_tool_loop` | skipped (no Anthropic key in that run) |

### Machine state (Linux)

Crash drill:

```
date_utc: 2026-12-05T22:19:12Z
waits: 0 x 60s
 22:19:12 up 1 min,  1 user,  load average: 0.87, 0.28, 0.10
%CPU COMMAND
12.0 postgres
 5.8 systemd
 5.7 apt-get
 0.5 dbus-daemon
 0.5 sshd
after:
 22:29:57 up 12 min,  3 users,  load average: 0.70, 0.61, 0.37
```

Recovery:

```
date_utc: 2026-12-05T22:29:57Z
waits: 0 x 60s
 22:29:57 up 12 min,  3 users,  load average: 0.70, 0.61, 0.37
%CPU COMMAND
 2.7 postgres
 0.9 systemd
 0.1 rcu_preempt
 0.0 dbus-daemon
 0.0 systemd-journal
after:
 23:56:06 up  1:38,  4 users,  load average: 0.57, 0.86, 0.99
```

Per-step overhead:

```
date_utc: 2026-12-05T23:56:06Z
waits: 0 x 60s
 23:56:06 up  1:38,  4 users,  load average: 0.57, 0.86, 0.99
%CPU COMMAND
 3.5 postgres
 0.1 rcu_preempt
 0.1 systemd
 0.1 fwupd
 0.0 kworker/0:2-events
after:
 23:57:25 up  1:39,  3 users,  load average: 1.17, 1.00, 1.03
```

Throughput:

```
date_utc: 2026-12-05T23:57:25Z
waits: 0 x 60s
 23:57:25 up  1:39,  3 users,  load average: 1.17, 1.00, 1.03
%CPU COMMAND
 3.5 postgres
 0.1 rcu_preempt
 0.1 systemd
 0.1 fwupd
 0.0 kworker/3:2-mm_percpu_wq
after:
 00:00:27 up  1:42,  3 users,  load average: 1.10, 1.08, 1.06
```

Simulator soak:

```
date_utc: 2026-12-06T00:00:27Z
waits: 0 x 60s
 00:00:27 up  1:42,  3 users,  load average: 1.10, 1.08, 1.06
%CPU COMMAND
 3.6 postgres
 0.1 rcu_preempt
 0.1 systemd
 0.0 fwupd
 0.0 kworker/3:2-events
after:
 00:21:41 up  2:04,  2 users,  load average: 1.00, 1.00, 1.00
```

Recovery, managed PostgreSQL:

```
date_utc: 2026-12-06T00:21:41Z
waits: 0 x 60s
 00:21:41 up  2:04,  2 users,  load average: 1.00, 1.00, 1.00
%CPU COMMAND
 0.1 rcu_preempt
 0.0 systemd
 0.0 kworker/1:2-events
 0.0 fwupd
 0.0 kworker/1:1-events
after:
 03:25:21 up  5:07,  2 users,  load average: 0.57, 0.54, 0.55
```

Supplementary per-step overhead at `1b6eee7` (see the method notes):

```
date_utc: 2026-12-06T03:25:44Z
waits: 0 x 60s
 03:25:44 up  5:08,  1 user,  load average: 0.41, 0.51, 0.54
%CPU COMMAND
 8.0 postgres
 1.0 systemd-resolve
 0.1 rcu_preempt
 0.0 systemd
 0.0 kworker/1:2-events
after:
 03:27:22 up  5:09,  2 users,  load average: 0.94, 0.66, 0.59
```

### Method notes (Linux)

- Order: crash drill first, because it is the benchmark whose path the worker fixes changed, then recovery, per-step overhead, throughput, the soak and the managed-PostgreSQL recovery, one at a time. Every run started on the first load check (0 waits). One Postgres cluster from `scripts/pgtest.sh` served the four local benchmarks, as the protocol says; it was stopped before the soak, which uses no database.
- Setup: Postgres 17 from the PostgreSQL apt repository, with the packaged cluster stopped and disabled; Python 3.12.14 installed by uv; `uv sync --locked`; the benchmarks ran as a non-root user. Automatic apt updates were stopped before the runs. The `apt-get` entry in the crash drill's machine-state block is the last setup step.
- Deviation from the protocol: on Linux the machine-state command is `ps -Ao pcpu,comm --sort=-pcpu | head -6`, because procps reads `-r` as "running processes only", not "sort by CPU". `%CPU` is the process's average over its lifetime, as on macOS. Process names on the Droplet are system services and are shown unchanged.
- Every timing in this pass is higher than in the Apple M2 pass. To separate the machine from the code, the per-step benchmark also ran at `1b6eee7`, the commit of the M2 per-step run, on the same Droplet right after the managed-PostgreSQL run, with a fresh `scripts/pgtest.sh` cluster (`results/linux-do-c4/supplementary/step_overhead-1b6eee7.json`):

  | Store | Operation | n | p50 | p99 |
  | --- | --- | --- | --- | --- |
  | Postgres 17 | step | 10000 | 168.651 | 373.256 |
  | Postgres 17 | append | 10000 | 8885.375 | 18827.592 |
  | Postgres 17 | step + append | 10000 | 9064.26 | 18971.433 |
  | MemoryStore | step | 10000 | 87.185 | 178.255 |
  | MemoryStore | append | 10000 | 140.67 | 301.838 |
  | MemoryStore | step + append | 10000 | 227.528 | 464.204 |

  The kernel step costs the same at both commits on this machine (p50 168.651 against 166.507 µs in the Postgres run, 87.185 against 86.094 µs in the MemoryStore run) and two to three times its cost on the M2 (51.167 and 39.375 µs). The step's gap to the M2 therefore comes from the machine, not from the code changes between the commits. Recovery and throughput also include the worker's per-event encode and decode added after the M2 runs (last note of the first pass); this run does not separate that cost.
- The driver's 2-hour time limit around the recovery run was lifted while it was still building logs (outside the timed window), because an estimate put the finish close to the limit; the run finished on its own in 86 minutes. The managed-PostgreSQL run had a 10-hour limit.
- Before the managed-PostgreSQL run, two probes ran on the same Droplet while the local recovery was building logs (not part of the protocol): opening a connection and running `SELECT 1`, 20 times each, took p50 41.096 ms against the managed cluster and p50 4.520 ms against the local cluster; building one 100-event recovery log took 16.9 s against the managed cluster and 3.9 s locally. The probe's task is still in the managed database; the recovery run builds its own tasks under new ids.
- Recovery (a) on Linux includes about 300 ms of process start and imports.

## Linux at v0.2.0 (DigitalOcean c-4)

The third pass: the crash drill and recovery again, at `49c3066` (v0.2.0), which changes the worker's dispatch and reconcile path (external appends, grant reuse and event-id squats; see the changelog). The benchmark code is the same as at v0.1.0. Same protocol, same Droplet size and region, a new Droplet. The result JSON is in `results/linux-do-c4-v0.2.0/`.

| Item | Value |
| --- | --- |
| machine | DigitalOcean CPU-Optimized Droplet `c-4`: 4 dedicated vCPUs, 8 GB, region sfo2 |
| cpu | Intel Xeon Platinum 8280 @ 2.70GHz, KVM guest, 1 thread per core |
| os | Ubuntu 24.04.5 LTS, kernel 6.8.0-149-generic |
| python | 3.12.14 |
| postgres | 17.12 (Ubuntu 17.12-1.pgdg24.04+1), from `scripts/pgtest.sh` on the same machine |
| platform | Linux-6.8.0-149-generic-x86_64-with-glibc2.39 |
| cpu_count | 4 |
| git_sha | 49c3066b759bea7eaa9619297d694002fbe0fd3a |

The CPU model differs from the v0.1.0 pass (Xeon Platinum 8168): the Droplet size is the same, but the host it landed on is not.

| Benchmark | Started (UTC) | Commit |
| --- | --- | --- |
| drill | 2026-12-08T09:39:38+00:00 | 49c3066b759bea7eaa9619297d694002fbe0fd3a |
| recovery | 2026-12-08T09:49:38+00:00 | 49c3066b759bea7eaa9619297d694002fbe0fd3a |
| drill, managed PostgreSQL | 2026-12-08T11:07:11+00:00 | 49c3066b759bea7eaa9619297d694002fbe0fd3a |
| recovery, managed PostgreSQL | 2026-12-08T11:23:27+00:00 | 49c3066b759bea7eaa9619297d694002fbe0fd3a |
| crash-drill soak, 108 runs (interrupted) | 2026-12-08T14:35:26Z | 49c3066b759bea7eaa9619297d694002fbe0fd3a |

### Crash drill (v0.2.0)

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
| Reconcile resolutions in task logs | 223 |

Every worker B exited with status 0. The kill delay was p50 224.435 ms and p99 397.200 ms over the 200 trials.

### Recovery time (v0.2.0)

Milliseconds. (a) spawn to first append; (b) lease acquired to first append. p99 over 50 trials is the largest trial.

| Log events | Trials done / failed | (a) p50 | (a) p99 | (b) p50 | (b) p99 |
| --- | --- | --- | --- | --- | --- |
| 10 | 50 / 0 | 278.857452 | 290.030842 | 15.360924 | 20.603068 |
| 100 | 50 / 0 | 283.193681 | 297.669686 | 20.248634 | 25.228108 |
| 1000 | 50 / 0 | 349.6631 | 358.894583 | 72.718127 | 77.582181 |

Every figure is lower than in the v0.1.0 pass, for example (b) p50 15.361 against 21.522 ms at 10 events and 72.718 against 83.026 ms at 1,000. The two passes ran on different CPU models, so this table does not show whether the code or the host made the difference. The run took 4_653 s.

### Crash drill with a managed PostgreSQL (v0.2.0)

The same drill with both the event store and the drill's target tables in a DigitalOcean Managed PostgreSQL cluster (PostgreSQL 17.12, `db-s-1vcpu-1gb`: one node, 1 vCPU, 1 GB, region sfo2), reached over the VPC private network with TLS (`sslmode=require`), as in the [managed-PostgreSQL recovery row](#recovery-time-with-a-managed-postgresql-linux) of the v0.1.0 pass. The workers ran on the c-4. This departs from the protocol's "Database" rule on purpose. The result JSON is `results/linux-do-c4-v0.2.0/drill-managed-pg.json`.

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
| Reconcile resolutions in task logs | 127 |

Every worker B exited with status 0. The seed is the same as in the local run, and so are the kill delays (p50 224.435 ms, p99 397.200 ms). There were fewer reconcile resolutions than locally (127 against 223). A likely reason, not measured here: every store operation costs about 40 ms more against the managed cluster, so worker A had dispatched fewer writes by the time it was killed. The result JSON does not record how far worker A got. The run took 976 s.

### Recovery time with a managed PostgreSQL (v0.2.0)

The same cluster and connection as the drill above. Milliseconds, as in the local table. The result JSON is `results/linux-do-c4-v0.2.0/recovery-managed-pg.json`.

| Log events | Trials done / failed | (a) p50 | (a) p99 | (b) p50 | (b) p99 |
| --- | --- | --- | --- | --- | --- |
| 10 | 50 / 0 | 481.745262 | 678.199806 | 98.39413 | 203.205949 |
| 100 | 50 / 0 | 485.991314 | 926.998034 | 100.270455 | 274.049907 |
| 1000 | 50 / 0 | 568.92203 | 841.429402 | 166.97772 | 260.844367 |

Against the local cluster on the same Droplet, (b) p50 is higher by 83.033 ms at 10 events, 80.022 ms at 100 and 94.260 ms at 1,000. Unlike the local table, (b) p50 is a little higher than in the v0.1.0 managed run (98.394 against 86.404 ms at 10 events, 166.978 against 160.832 ms at 1,000); that run used another cluster of the same size. The run took 11_519 s, most of it building the 1,000-event logs before their trials.

### Crash-drill soak (v0.2.0, interrupted)

Section 5 of the protocol on the same Droplet and local cluster, started right after the managed-PostgreSQL recovery. It was planned for 72 hours. After 18.6 hours the cloud account was locked by the provider and the Droplet was powered off, so the soak stopped there. The stop rule never fired. The 108 runs completed before the lock are reported in full below. The result files are `results/linux-do-c4-v0.2.0/soak-runs.csv` (one row per run), `soak-summary.json` (the totals) and `soak-runs.jsonl.gz` (every run's full JSON).

| Measure | Value |
| --- | --- |
| Runs (seeds 1 to 108) | 108, all clean |
| Trials (SIGKILLs) | 21600 |
| Trials failed | 0 |
| Workers already finished when killed | 0 |
| Tasks DONE | 21600 |
| Tasks not DONE (by status) | {} |
| Total commits | 64800 |
| Duplicate commits | 0 |
| Commits without a dispatched key | 0 |
| Worker B exits other than 0 | 0 |
| Runs that hit the limit or failed | 0 |
| Reconcile resolutions in task logs | 23753 |
| Run duration p50 / max (s) | 619 / 675 |

- Span: seed 1 started 2026-12-08T14:35:26Z; seed 108 started 2026-12-09T09:00:54Z and took 617 s. The span is 18 h 35 min, and the sum of the run durations is 66_942 s.
- Seed 109 started at 09:11:11Z and was still running when the Droplet was powered off. Its log is empty and it has no result, so it is not counted.
- All 21_600 task ids are distinct. Every run used the section 4 parameters (200 trials, 50 to 400 ms kill window, fault rates 0.1 and 0.05, lease 1_500 ms, `execute_timeout_ms` 200). The kill delay over all trials was p50 223.670 ms, minimum 50.011 ms and maximum 399.969 ms.
- The 1-minute load at the start of a run was at most 1.091.
- After the lock, the Droplet was powered on once for about four minutes, the soak directory was copied off it, and the Droplet was destroyed. Nothing else was run.

### Machine state (v0.2.0)

Crash drill:

```
date_utc: 2026-12-08T09:39:37Z
waits: 0 x 60s
 09:39:37 up 1 min,  1 user,  load average: 0.55, 0.19, 0.07
%CPU COMMAND
 5.5 postgres
 5.0 systemd
 0.6 systemd
 0.5 dbus-daemon
 0.2 migration/1
after:
 09:49:38 up 11 min,  2 users,  load average: 0.43, 0.48, 0.29
```

Recovery:

```
date_utc: 2026-12-08T09:49:38Z
waits: 0 x 60s
 09:49:38 up 11 min,  2 users,  load average: 0.43, 0.48, 0.29
%CPU COMMAND
 2.4 postgres
 0.7 systemd
 0.1 rcu_preempt
 0.0 dbus-daemon
 0.0 migration/1
after:
 11:07:11 up  1:29,  1 user,  load average: 0.60, 0.95, 1.04
```

Crash drill, managed PostgreSQL:

```
date_utc: 2026-12-08T11:07:11Z
waits: 0 x 60s
 11:07:11 up  1:29,  1 user,  load average: 0.60, 0.95, 1.04
%CPU COMMAND
 0.1 rcu_preempt
 0.1 fwupd
 0.1 systemd
 0.0 kworker/1:0-events
 0.0 kworker/3:0-events
after:
 11:23:27 up  1:45,  1 user,  load average: 0.06, 0.17, 0.45
```

Recovery, managed PostgreSQL:

```
date_utc: 2026-12-08T11:23:27Z
waits: 0 x 60s
 11:23:27 up  1:45,  1 user,  load average: 0.06, 0.17, 0.45
%CPU COMMAND
 0.1 systemd-resolve
 0.1 rcu_preempt
 0.0 systemd
 0.0 fwupd
 0.0 kworker/2:2-cgroup_free
after:
 14:35:26 up  4:57,  1 user,  load average: 0.40, 0.44, 0.45
```

### Method notes (v0.2.0)

- Order: crash drill, then recovery, on one Postgres cluster from `scripts/pgtest.sh`, which was stopped afterwards; then the crash drill and recovery against the managed cluster, which was deleted afterwards. All started on the first load check (0 waits). Setup and the machine-state command are as in the [Linux pass](#method-notes-linux).
- The driver ran the local recovery with a 2-hour limit and the managed one with a 10-hour limit; both finished on their own.
- Deviations in the soak: it was cut short by the account lock, at 18.6 of the planned 72 hours. Also, the load gate that section 5 calls for before the first run was not run, and there is no machine-state block for the soak: the driver started the soak script directly after the managed recovery. The managed recovery's closing state block, taken at the same moment, shows a 1-minute load of 0.40, and seed 1 recorded 0.398 at its start, both well under the gate's 2.0.
- Section 6 of the protocol, a same-machine comparison of v0.1.0 and v0.2.0, was started on a second c-4 on 2026-12-09 at 09:06Z. The same account lock stopped it during its first block. That Droplet was destroyed without being powered on again, so the comparison produced no figures. Whether the code or the host lowered recovery at v0.2.0 is still open.

## How to reproduce

```
scripts/pgtest.sh start
uv run sluice bench recovery      --dsn "$(scripts/pgtest.sh dsn)" --out results/recovery.json
uv run sluice bench step_overhead --dsn "$(scripts/pgtest.sh dsn)" --out results/step_overhead.json
uv run sluice bench throughput    --dsn "$(scripts/pgtest.sh dsn)" --out results/throughput.json
uv run sluice bench drill         --dsn "$(scripts/pgtest.sh dsn)" --out results/drill.json
scripts/pgtest.sh stop
```
