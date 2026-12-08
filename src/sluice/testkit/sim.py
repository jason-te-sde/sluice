"""A seeded, deterministic fault-injection simulator.

It drives the real kernel, worker, store and approvals against a mock target system
and checks invariants R1-R8 after every append. The seed drives every choice and a
virtual clock stands in for time, so a seed replays exactly. Most choices come from one
``random.Random(seed)``; faults added later (the pause within a lease, the rebound replay)
draw from their own streams derived from the same seed, so that adding each one left the
schedule of every other fault unchanged up to its first firing.

Fault model (the at-most-once boundary assumptions of the design):

- A worker pauses or dies only at its named hook points.
- A pause either outlasts the paused worker's lease, so another worker takes over, or
  stays within it: the clock moves 1 to ``lease_ttl_ms - 1`` ms and the same worker
  carries on. By default a pause within the lease happens only after the dispatch
  marker; a stressed profile allows it at every hook point (``pause_within_lease_at``).
- A write that times out may still be in flight and land up to
  ``execute_timeout_ms - 1`` after it was sent. Together with the pause within the
  lease, this is what makes the worker's two window rules observable: the call starts
  within ``LEASE_MARGIN_MS`` of its dispatch marker, and ABSENT is trusted only after
  ``dispatched_at + execute_timeout_ms + LEASE_MARGIN_MS``.
- An outsider appends through ``append_external``, which admits only decisions and
  cancels: copies of earlier approvals, some with their request id rewritten to the open
  request, and in a profile (``p_squat_event_id``) decisions under the ids the worker will
  give its next marker and commit. A squat ends the run, as the host would stop the task.
- The lease is never shorter than ``execute_timeout_ms + 1_000``, so the worker's
  pre-dispatch lease-margin check never trips here; it is covered only by the unit
  test ``test_short_lease_blocks_dispatch``.

The simulator keeps its own shadow of the task state, built by stepping each appended
event once, in order, as the store reports it. R4 compares that shadow (and every
state a worker held) with a fresh replay of the stored log through the event codec.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace

from sluice.approvals.decide import ApprovalMismatch, decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.canon import plan_hash
from sluice.core.config import KernelConfig
from sluice.core.effects import Effect, ExecuteAction, Finish, Notify, RequestApproval, SetTimer
from sluice.core.events import ApprovalDecided, Cancelled, Event, Submitted
from sluice.core.model import TERMINAL, Action, ActionState, Decision, TaskStatus
from sluice.core.state import TaskState
from sluice.core.step import fold, step
from sluice.store.base import StoredEvent
from sluice.store.memory import MemoryStore
from sluice.testkit.invariants import ApproverDecision, FoldFn, Violation, check
from sluice.testkit.mockext import Commit, ExecFault, MockExternal
from sluice.testkit.reactive import ReactiveModel
from sluice.tools import ToolRegistry
from sluice.worker.pump import UNSTORABLE, EventIdConflict, Worker

TASK_ID = "sim-task"
REFS = ("a", "b", "c")
BINDING_KEY = b"sluice-simulator-binding-key"
START_MS = 1_000_000
APPROVAL_TTL_MS = 60_000
ROUND_MS = (1, 50)
IDLE_ROUNDS = 50
TAKEOVER_EFFECTS = 5
WORKER_HOOK_POINTS = (
    "before_dispatch",
    "after_dispatch",
    "after_execute",
    "before_append",
    "after_append",
)
FAULTS = (
    "repeat_plan",
    "crash",
    "pause_takeover",
    "pause_within_lease",
    "timeout_after_commit",
    "timeout_before_commit",
    "refuse",
    "bump",
    "replay_approval",
    "replay_to_open_request",
    "rebound_replay",
    "late_approval",
    "cancel",
    "index_lag",
    "timeout_lands_late",
    "squat_event_id",
)

type StepFn = Callable[[TaskState, Event, KernelConfig], tuple[TaskState, tuple[Effect, ...]]]


def fold_with(step_fn: StepFn) -> FoldFn:
    """Return the fold that applies ``step_fn`` to each event in turn."""

    def fold_fn(task_id: str, events: Iterable[Event], cfg: KernelConfig) -> TaskState:
        state = TaskState.initial(task_id)
        for event in events:
            state, _ = step_fn(state, event, cfg)
        return state

    return fold_fn


class SimulatedCrash(BaseException):
    """A worker process died at a hook point.

    Derives from BaseException so that no ``except Exception`` in the code under
    test can survive it, just as no handler survives SIGKILL.
    """


class _Halt(BaseException):
    """An invariant broke; unwinds whatever is running so the run stops there."""


@dataclass(frozen=True, slots=True)
class SimConfig:
    """Parameters of one simulated run.

    Attributes:
        seed: Seed of the run's random streams.
        max_events: Stop once the log is this long.
        p_crash: Chance that a worker dies at a hook point.
        p_pause_takeover: Chance that a worker pauses past its lease at a hook point
            while a second worker takes over.
        p_pause_within_lease: Chance that a worker pauses at one of the hook points in
            ``pause_within_lease_at``, for 1 to ``lease_ttl_ms - 1`` ms, while it still
            holds its lease.
        pause_within_lease_at: Hook points where a pause within the lease may happen;
            ``WORKER_HOOK_POINTS`` allows it everywhere.
        p_timeout_before: Chance that a write times out before reaching the target.
        p_timeout_after: Chance that a write times out after the target applied it.
        p_refuse: Chance that the target refuses a write.
        p_timeout_lands_late: Chance that a write times out while still in flight and
            lands later, within the execute timeout.
        p_bump: Chance per round that someone else edits an object.
        p_reject: Chance that the approver rejects a plan.
        p_modify: Chance that the approver edits a plan before approving it.
        p_replay_approval: Chance per round that an earlier approval is delivered again.
        p_replay_to_open_request: Chance, whenever a proposal waits on its decision and an
            earlier request was approved with an identical plan, that this approval is
            delivered into the open request first.
        p_rebound_replay: Chance that such a replay also has its ``request_id`` rewritten
            to the open request, so the kernel accepts it and only the execution-time check
            against the approval record can refuse it. Drawn from its own random stream.
        p_late_approval: Chance that an approval reaches the log after it expired.
        p_cancel: Chance per round that the task is cancelled.
        p_squat_event_id: Chance, at each ``after_append`` hook, that ignorable decisions are
            appended from outside under the ids the worker will give the dispatch marker
            and the commit of the next pending write. Drawn from its own random stream. It
            ends the run (the worker stops on the clash), so it is off by default.
        p_repeat_plan: Chance that a write turn repeats an earlier write batch byte-identically.
        index_lag_ms: How long a created object stays invisible to search. It is longer
            than the worker's ABSENT window (``execute_timeout_ms + LEASE_MARGIN_MS``), so
            trusting a search miss during the lag is observable.
        lease_ttl_ms: Worker lease lifetime.
        execute_timeout_ms: Timeout of one external write.
        max_steps: The kernel's model-call budget.
        effects_per_round_max: Upper bound of the effects a worker runs in one round; each
            round draws uniformly from ``1..effects_per_round_max``.
    """

    seed: int
    max_events: int = 2_000
    p_crash: float = 0.04
    p_pause_takeover: float = 0.03
    p_pause_within_lease: float = 0.05
    pause_within_lease_at: tuple[str, ...] = ("after_dispatch",)
    p_timeout_before: float = 0.05
    p_timeout_after: float = 0.06
    p_refuse: float = 0.02
    p_timeout_lands_late: float = 0.05
    p_bump: float = 0.03
    p_reject: float = 0.15
    p_modify: float = 0.10
    p_replay_approval: float = 0.08
    p_replay_to_open_request: float = 0.5
    p_rebound_replay: float = 0.5
    p_late_approval: float = 0.05
    p_cancel: float = 0.01
    p_squat_event_id: float = 0.0
    p_repeat_plan: float = 0.15
    index_lag_ms: int = 4_000
    lease_ttl_ms: int = 15_000
    execute_timeout_ms: int = 1_000
    max_steps: int = 32
    effects_per_round_max: int = 3


@dataclass(frozen=True, slots=True)
class Components:
    """The components under test; deliberately flawed variants replace one of them.

    ``fold_fn`` (used by workers) and ``step_fn`` (used for the simulator's shadow
    state) must describe the same kernel: a flawed kernel passes its step as
    ``step_fn`` and ``fold_with(step)`` as ``fold_fn``.
    """

    fold_fn: FoldFn = fold
    step_fn: StepFn = step
    store_factory: Callable[[], MemoryStore] = MemoryStore
    worker_cls: type[Worker] = Worker
    plan_hasher: Callable[[bytes, Sequence[Action]], str] = plan_hash
    external_cls: type[MockExternal] = MockExternal


@dataclass(frozen=True, slots=True)
class SimResult:
    """Outcome of one simulated run.

    Attributes:
        seed: The run's seed.
        violations: Invariants broken at the first failing check; empty if none.
        final_status: Task status when the run stopped.
        events: The task's log.
        commits: Every write the target applied.
        reconciles: Reconcile calls the target served.
        faults_fired: How often each fault was injected.
        summary: The task's summary when the run stopped (set once it finished).
        stopped_by: The clash that stopped the run (an ``EventIdConflict``), or empty.
    """

    seed: int
    violations: tuple[Violation, ...]
    final_status: TaskStatus
    events: tuple[StoredEvent, ...]
    commits: tuple[Commit, ...]
    reconciles: int
    faults_fired: Counter[str]
    summary: str
    stopped_by: str = ""


DEFAULT_COMPONENTS = Components()


class VirtualClock:
    """Simulated time in epoch milliseconds; it only moves forward."""

    def __init__(self, now: int) -> None:
        """Start the clock at ``now``."""
        self.now = now

    def now_ms(self) -> int:
        """Return the current simulated time."""
        return self.now

    def advance_to(self, at: int) -> None:
        """Move the clock forward to ``at``; earlier times are ignored."""
        self.now = max(self.now, at)


class _Inbox:
    """Approval and notification sink: remembers which approval requests arrived."""

    def __init__(self) -> None:
        self.delivered: set[str] = set()

    def request(self, task_id: str, effect: RequestApproval) -> None:
        self.delivered.add(effect.effect_id)

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        pass


class _Run:
    """One seeded run; see ``run_seed``."""

    def __init__(self, cfg: SimConfig, components: Components) -> None:
        self.cfg = cfg
        self.parts = components
        self.rng = random.Random(cfg.seed)
        self.pause_rng = random.Random(f"{cfg.seed}:pause_within_lease")
        self.rebound_rng = random.Random(f"{cfg.seed}:rebound_replay")
        self.squat_rng = random.Random(f"{cfg.seed}:squat_event_id")
        self.stopped_by = ""
        self.clock = VirtualClock(START_MS)
        self.kernel = KernelConfig(
            binding_key=BINDING_KEY,
            execute_timeout_ms=cfg.execute_timeout_ms,
            max_steps=cfg.max_steps,
            plan_hasher=components.plan_hasher,
        )
        self.store = components.store_factory()
        self.external = components.external_cls(self.clock, index_lag_ms=cfg.index_lag_ms)
        self.external.next_fault = self._next_fault
        self.external.next_delay_ms = lambda: self.rng.randint(1, cfg.execute_timeout_ms - 1)
        self.tools = ToolRegistry()
        for t in self.external.tools():
            self.tools.register(t)
        self.approvals = MemoryApprovals()
        self.inbox = _Inbox()
        self.model = ReactiveModel(self.rng, REFS, cfg.p_repeat_plan)
        self.faults: Counter[str] = Counter(dict.fromkeys(FAULTS, 0))
        self.approver_log: list[ApproverDecision] = []
        self.emitted: list[tuple[int, Effect]] = []
        self.unchecked: dict[int, TaskState] = {}
        self.state = TaskState.initial(TASK_ID)
        self.violations: tuple[Violation, ...] = ()
        self.spawned = 0
        self.nested = False
        self.store.on_append = self._on_append
        self.current = self._worker()

    # --- observation -------------------------------------------------------------

    def _log(self) -> list[StoredEvent]:
        return self.store.read(TASK_ID)

    def _on_append(self, task_id: str, stored: list[StoredEvent]) -> None:
        for se in stored:
            self.state, effects = self.parts.step_fn(self.state, se.event, self.kernel)
            self.emitted.extend((self.state.version, e) for e in effects)
        self.unchecked[self.state.version] = self.state
        self._check(self._log())

    def _record(self, worker: Worker) -> None:
        self.unchecked[worker.last_state.version] = worker.last_state
        self._check(self._log())

    def _check(self, log: list[StoredEvent]) -> None:
        found = check(
            log=log,
            commits=self.external.commits,
            registry=self.approvals,
            approver_log=self.approver_log,
            emitted=self.emitted,
            online=self.unchecked,
            cfg=self.kernel,
            fold_fn=self.parts.fold_fn,
        )
        self.unchecked = {}
        if found:
            self.violations = tuple(found)
            raise _Halt

    # --- actors --------------------------------------------------------------------

    def _next_fault(self) -> ExecFault:
        roll = self.rng.random()
        for fault, p in (
            (ExecFault.TIMEOUT_BEFORE_COMMIT, self.cfg.p_timeout_before),
            (ExecFault.TIMEOUT_AFTER_COMMIT, self.cfg.p_timeout_after),
            (ExecFault.REFUSE, self.cfg.p_refuse),
            (ExecFault.TIMEOUT_LANDS_LATE, self.cfg.p_timeout_lands_late),
        ):
            if roll < p:
                self.faults[fault.value] += 1
                return fault
            roll -= p
        return ExecFault.NONE

    def _past_lease(self) -> None:
        lease = self.store.lease(TASK_ID)
        if lease is not None:
            self.clock.advance_to(lease.expires_at + self.rng.randint(1, 1_000))

    def _worker(self) -> Worker:
        self.spawned += 1
        return self.parts.worker_cls(
            worker_id=f"w{self.spawned}",
            store=self.store,
            cfg=self.kernel,
            model=self.model,
            tools=self.tools,
            approvals=self.approvals,
            authorize=lambda approver, action: True,
            approval_sink=self.inbox,
            notify_sink=self.inbox,
            clock=self.clock,
            lease_ttl_ms=self.cfg.lease_ttl_ms,
            hook=self._hook,
            fold_fn=self.parts.fold_fn,
        )

    def _hook(self, point: str, worker: Worker) -> None:
        if self.rng.random() < self.cfg.p_crash:
            self.faults["crash"] += 1
            raise SimulatedCrash(point)
        if not self.nested and self.rng.random() < self.cfg.p_pause_takeover:
            self.faults["pause_takeover"] += 1
            self._takeover()
        elif (
            point in self.cfg.pause_within_lease_at
            and self.pause_rng.random() < self.cfg.p_pause_within_lease
        ):
            self.faults["pause_within_lease"] += 1
            pause = self.pause_rng.randint(1, self.cfg.lease_ttl_ms - 1)
            self.clock.advance_to(self.clock.now_ms() + pause)
        if point == "after_append" and self.squat_rng.random() < self.cfg.p_squat_event_id:
            self._squat(worker)

    def _squat(self, worker: Worker) -> None:
        """Take, from outside, the ids of the next pending write's marker and commit."""
        state = worker.last_state
        target = next(
            (
                e
                for e in state.outstanding.values()
                if isinstance(e, ExecuteAction)
                and e.index < len(state.action_states)
                and state.action_states[e.index] is ActionState.PENDING
            ),
            None,
        )
        log = self._log()
        # The worker's own append is the last stored event, so it carries the worker's epoch.
        epoch = log[-1].epoch
        if target is None or epoch <= 0:
            return
        ids = [
            f"{target.effect_id}/{kind}/{epoch}" for kind in ("ActionDispatched", "ActionCommitted")
        ]
        if any(se.event.event_id in ids for se in log):
            return
        self.faults["squat_event_id"] += 1
        now = self.clock.now_ms()
        for n, event_id in enumerate(ids):
            squat = ApprovalDecided(
                event_id, now, "squat", "squat", Decision.REJECT, "squat", "squatter", now
            )
            self.store.append_external(TASK_ID, squat, expected_version=len(log) + n)

    def _takeover(self) -> None:
        """The paused worker's lease runs out; a second worker takes the task over."""
        self._past_lease()
        other = self._worker()
        self.nested = True
        try:
            other.run(TASK_ID, max_effects=TAKEOVER_EFFECTS)
        except SimulatedCrash:
            self._past_lease()
        except EventIdConflict as exc:
            self.stopped_by = str(exc)
        finally:
            self.nested = False
        self._record(other)

    def _due_timer(self) -> bool:
        pending = list(self.state.outstanding.values())
        now = self.clock.now_ms()
        if not pending or not all(isinstance(e, SetTimer) and e.fire_at > now for e in pending):
            return False
        self.clock.advance_to(min(e.fire_at for e in pending if isinstance(e, SetTimer)))
        return True

    def _edit(self, plan: tuple[Action, ...]) -> tuple[Action, ...]:
        i = self.rng.randrange(len(plan))
        action = plan[i]
        name = "value" if action.tool == "set_field" else "title"
        edited = replace(action, args={**action.args, name: f"{action.args[name]} (edited)"})
        return (*plan[:i], edited, *plan[i + 1 :])

    def _approver(self) -> bool:
        state = self.state
        if state.status is not TaskStatus.AWAITING_APPROVAL or state.plan_hash is None:
            return False
        asked = [
            eid
            for eid, e in state.outstanding.items()
            if isinstance(e, RequestApproval) and eid in self.inbox.delivered
        ]
        if not asked:
            return False
        request_id = asked[0]
        if self._replay_to_open_request(state, request_id):
            return True
        cfg = self.cfg
        roll = self.rng.random()
        decision, approved, decided_at = Decision.APPROVE, state.plan, self.clock.now_ms()
        modified: tuple[Action, ...] | None = None
        if roll < cfg.p_reject:
            decision = Decision.REJECT
        elif roll < cfg.p_reject + cfg.p_modify:
            modified = approved = self._edit(state.plan)
        elif roll < cfg.p_reject + cfg.p_modify + cfg.p_late_approval:
            self.faults["late_approval"] += 1
            self.clock.advance_to(decided_at + APPROVAL_TTL_MS + self.rng.randint(1, 10_000))
        try:
            event = decide(
                store=self.store,
                registry=self.approvals,
                cfg=self.kernel,
                task_id=TASK_ID,
                plan_hash=state.plan_hash,
                approver="approver",
                decision=decision,
                now_ms=decided_at,
                ttl_ms=APPROVAL_TTL_MS,
                reason="" if decision is Decision.APPROVE else "not this one",
                modified=modified,
            )
        except ApprovalMismatch:
            return False
        self.approver_log.append(
            ApproverDecision(
                event.approval_id,
                request_id,
                state.plan_hash,
                approved,
                decision,
                decided_at + APPROVAL_TTL_MS,
            )
        )
        return True

    def _replay_to_open_request(self, state: TaskState, request_id: str) -> bool:
        """Deliver an old approval of an identical plan into the request now open."""
        log = self._log()
        older = [
            se.event
            for se in log
            if isinstance(se.event, ApprovalDecided)
            and se.event.decision is Decision.APPROVE
            and se.event.plan_hash == state.plan_hash
            and se.event.request_id != request_id
        ]
        if not older or self.rng.random() >= self.cfg.p_replay_to_open_request:
            return False
        self.faults["replay_to_open_request"] += 1
        old = self.rng.choice(older)
        copy = replace(old, event_id=f"{old.event_id}/open-{self.faults['replay_to_open_request']}")
        if self.rebound_rng.random() < self.cfg.p_rebound_replay:
            self.faults["rebound_replay"] += 1
            copy = replace(copy, request_id=request_id)
        self.store.append_external(TASK_ID, copy, expected_version=len(log))
        return True

    def _chaos(self) -> bool:
        cfg, rng = self.cfg, self.rng
        if rng.random() < cfg.p_bump:
            self.faults["bump"] += 1
            self.external.bump(rng.choice(REFS))
            return True
        if rng.random() < cfg.p_cancel:
            self.faults["cancel"] += 1
            n = self.faults["cancel"]
            cancel = Cancelled(f"cancel-{n}", self.clock.now_ms(), "cancelled by the simulator")
            self.store.append_external(TASK_ID, cancel, expected_version=len(self._log()))
            return True
        if rng.random() < cfg.p_replay_approval:
            log = self._log()
            approvals = [
                se.event
                for se in log
                if isinstance(se.event, ApprovalDecided) and se.event.decision is Decision.APPROVE
            ]
            if approvals:
                self.faults["replay_approval"] += 1
                old = rng.choice(approvals)
                copy = replace(
                    old, event_id=f"{old.event_id}/replay-{self.faults['replay_approval']}"
                )
                self.store.append_external(TASK_ID, copy, expected_version=len(log))
                return True
        return False

    def _work(self) -> bool:
        before, delivered = len(self._log()), len(self.inbox.delivered)
        worker = self.current
        budget = self.rng.randint(1, self.cfg.effects_per_round_max)
        try:
            worker.run(TASK_ID, max_effects=budget)
        except SimulatedCrash:
            self._past_lease()
            self.current = self._worker()
            self._record(worker)
            return True
        except EventIdConflict as exc:
            # The host stops a task whose log has an id clash; nothing else runs it.
            self.stopped_by = str(exc)
            self._record(worker)
            return True
        self._record(worker)
        return len(self._log()) > before or len(self.inbox.delivered) > delivered

    # --- driver --------------------------------------------------------------------

    def _quiescent(self) -> bool:
        status = self.state.status
        return (
            status in TERMINAL
            or status is TaskStatus.NEEDS_ATTENTION
            or self.state.version >= self.cfg.max_events
            or bool(self.stopped_by)
        )

    def _round(self) -> bool:
        lo, hi = ROUND_MS
        self.clock.advance_to(self.clock.now_ms() + self.rng.randint(lo, hi))
        self.external.apply_due(self.clock.now_ms())
        return self._due_timer() or self._approver() or self._chaos() or self._work()

    def run(self) -> SimResult:
        try:
            self.store.create_task(
                Submitted(
                    "submitted",
                    self.clock.now_ms(),
                    TASK_ID,
                    "keep the tracker tidy",
                    "sim-model",
                    self.tools.specs(),
                )
            )
            idle = 0
            while not self._quiescent() and idle < IDLE_ROUNDS:
                idle = 0 if self._round() else idle + 1
        except _Halt:
            pass
        self.faults["index_lag"] = self.external.index_lag_hits
        self.faults["repeat_plan"] = self.model.repeats
        return SimResult(
            seed=self.cfg.seed,
            violations=self.violations,
            final_status=self.state.status,
            events=tuple(self._log()),
            commits=tuple(self.external.commits),
            reconciles=self.external.reconciles,
            faults_fired=self.faults,
            summary=self.state.summary,
            stopped_by=self.stopped_by,
        )


def unstorable_events(events: Iterable[StoredEvent]) -> list[StoredEvent]:
    """Return the stored results the worker had to store in their error form.

    No invariant breaks when a result is stored as its error form, so a soak run checks
    this separately: the simulator's model and target produce only storable output.
    """
    found: list[StoredEvent] = []
    for se in events:
        event = se.event
        text = (
            getattr(event, "reason", "")
            + getattr(event, "content", "")
            + getattr(event, "result", "")
        )
        if UNSTORABLE in text:
            found.append(se)
    return found


def run_seed(cfg: SimConfig, components: Components = DEFAULT_COMPONENTS) -> SimResult:
    """Run one seeded simulation and return what happened.

    Each round takes the first applicable of: advancing the clock to a due timer; an
    approver decision (approve, reject, edit, or a late approval); a chaos action (a
    concurrent edit, a cancel, or a re-delivered old approval); otherwise one effect
    of the current worker. Workers crash or pause past their lease at hook points.
    Invariants are checked after every append and after every worker step; the run
    stops at the first violation, at a terminal or needs-attention status, at
    ``max_events``, or after 50 rounds in which nothing could act.

    Args:
        cfg: Seed and fault rates.
        components: The components under test.

    Returns:
        The run's result.
    """
    return _Run(cfg, components).run()
