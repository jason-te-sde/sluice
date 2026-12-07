"""The effect pump: runs the kernel's effects against the world under a fenced lease."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from typing import Any, assert_never

from opentelemetry.trace import Span, Tracer

from sluice.approvals.records import ApprovalRegistry
from sluice.approvals.verify import verify_execution
from sluice.core.canon import storable_text
from sluice.core.codec import decode_event, encode_event
from sluice.core.config import KernelConfig
from sluice.core.effects import (
    CallModel,
    CallTool,
    Effect,
    ExecuteAction,
    Finish,
    Notify,
    PrepareActions,
    Reconcile,
    RequestApproval,
    SetTimer,
)
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    EffectDone,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ReconcileResolved,
    TimerFired,
    ToolReturned,
)
from sluice.core.model import Action, ActionState, Outcome
from sluice.core.state import TaskState
from sluice.core.step import fold
from sluice.models.base import ModelAdapter, ModelError
from sluice.otel.tracing import Attribute, effect_span, mark_error, set_attribute
from sluice.store.base import (
    DuplicateEvent,
    EventStore,
    Lease,
    LeaseLost,
    StaleEpoch,
    StoredEvent,
    VersionConflict,
)
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    PrepareError,
    TargetChanged,
    ToolArgsInvalid,
    ToolCallFailed,
    ToolRegistry,
    UnknownTool,
)
from sluice.worker.ports import ApprovalSink, Clock, Hook, NotifySink

LEASE_MARGIN_MS = 1_000
"""Slack around every external write. Before dispatch the lease must have
``execute_timeout_ms + LEASE_MARGIN_MS`` left; the call must start within this long of its
dispatch marker; and ``Absent`` is trusted only once more than this has passed after
the call's timeout."""
MAX_CONFLICT_RETRIES = 10
UNSTORABLE = "could not be stored"
"""Phrase in the text of every result the worker stored in its error form instead."""


def _storable(cls: type[Any], fields: dict[str, Any]) -> tuple[type[Any], dict[str, Any]]:
    """Return the result to append: the given one, or its error form if it cannot be stored.

    A result is storable when it round-trips through the event codec unchanged. Model and
    tool output is untrusted and may carry NaN or lone surrogates, which canonical JSON
    refuses; appending such an event would fail, or poison the log for every later fold.
    """
    probe = cls(event_id="", at=0, **fields)
    try:
        if decode_event(encode_event(probe)) == probe:
            return cls, fields
        problem = "it changes when encoded and decoded"
    except (ValueError, TypeError) as exc:
        problem = storable_text(str(exc))
    match probe:
        case ModelReplied() | ModelFailed():
            reason = f"model reply {UNSTORABLE}: {problem}"
            return ModelFailed, {"effect_id": probe.effect_id, "reason": reason}
        case ToolReturned():
            content = f"tool output {UNSTORABLE}: {problem}"
            return ToolReturned, {"effect_id": probe.effect_id, "ok": False, "content": content}
        case ActionsPrepared() | PrepareFailed():
            reason = f"prepared actions {UNSTORABLE}: {problem}"
            return PrepareFailed, {"effect_id": probe.effect_id, "reason": reason}
        case ActionCommitted() | ActionRejected() | ActionStale() | ActionOutcomeUnknown():
            # Whatever the target said, the log can only record that the outcome is unknown;
            # reconcile then finds out, so nothing is retried on a guess.
            reason = f"outcome {UNSTORABLE}: {problem}"
            return ActionOutcomeUnknown, {"key": probe.key, "reason": reason}
        case ReconcileResolved():
            result = f"reconcile result {UNSTORABLE}: {problem}"
            return ReconcileResolved, {
                "key": probe.key,
                "outcome": Outcome.STILL_UNKNOWN,
                "result": result,
            }
        case _:
            raise ValueError(f"{cls.__name__} cannot be stored: {problem}")


class EventIdConflict(Exception):  # noqa: N818
    """The log holds another event under an id the worker derived for one of its own.

    Worker event ids are predictable, so an event appended from outside under such an id
    must not be taken for the worker's own write. The run stops, its lease is released,
    and the host decides what happens to the task.
    """

    def __init__(self, task_id: str, event_id: str, found: str) -> None:
        """Record the task, the contested id and what holds it."""
        super().__init__(
            f"task {task_id}: event id {event_id!r} is held by {found}, not by the event "
            "this worker appended; the run stopped"
        )
        self.task_id = task_id
        self.event_id = event_id
        self.found = found


class Worker:
    """Runs one task's effects while holding a fenced lease.

    The worker never repeats a write whose outcome is unknown, never calls the
    outside world after its lease is lost, and renews the lease (requiring enough
    time left) before every external write.
    """

    def __init__(
        self,
        *,
        worker_id: str,
        store: EventStore,
        cfg: KernelConfig,
        model: ModelAdapter,
        tools: ToolRegistry,
        approvals: ApprovalRegistry,
        authorize: Callable[[str, Action], bool],
        approval_sink: ApprovalSink,
        notify_sink: NotifySink,
        clock: Clock,
        lease_ttl_ms: int = 30_000,
        model_retry_attempts: int = 3,
        tracer: Tracer | None = None,
        hook: Hook | None = None,
        fold_fn: Callable[[str, Iterable[Event], KernelConfig], TaskState] = fold,
    ) -> None:
        """Create a worker.

        Args:
            worker_id: Identity written into leases.
            store: Event store holding the tasks.
            cfg: Kernel configuration.
            model: Model adapter for CallModel effects.
            tools: Registry of read and write tools.
            approvals: Registry checked before every write.
            authorize: Whether an approver may run an action's tool.
            approval_sink: Receives approval requests.
            notify_sink: Receives notifications and final results.
            clock: Time source.
            lease_ttl_ms: Lease lifetime, renewed every loop iteration.
            model_retry_attempts: Retries after a transient model error (so up to
                one more call than this); there is no sleep between them.
            tracer: Emits GenAI spans when given.
            hook: Called at named points; used by tests to crash or pause a worker.
            fold_fn: Replaces the kernel fold; tests use it to run flawed kernels.

        Raises:
            ValueError: ``lease_ttl_ms`` is shorter than ``cfg.execute_timeout_ms`` plus
                ``LEASE_MARGIN_MS``, so the worker could never dispatch a write.
        """
        if lease_ttl_ms < cfg.execute_timeout_ms + LEASE_MARGIN_MS:
            raise ValueError(
                f"lease_ttl_ms={lease_ttl_ms} is shorter than "
                f"execute_timeout_ms={cfg.execute_timeout_ms} plus the "
                f"{LEASE_MARGIN_MS} ms lease margin; the worker could never dispatch a write"
            )
        self._worker_id = worker_id
        self._store = store
        self._cfg = cfg
        self._model = model
        self._tools = tools
        self._approvals = approvals
        self._authorize = authorize
        self._approval_sink = approval_sink
        self._notify_sink = notify_sink
        self._clock = clock
        self._ttl = lease_ttl_ms
        self._retries = model_retry_attempts
        self._tracer = tracer
        self._hook = hook
        self._fold = fold_fn
        self._lease: Lease | None = None
        self._history: list[StoredEvent] = []
        self.last_state: TaskState = TaskState.initial("")

    def run(self, task_id: str, *, max_effects: int = 10_000) -> TaskState:
        """Pump effects until nothing is runnable, the lease is lost or the budget ends.

        If the run fails with an exception the lease is released before the exception
        propagates, so another worker need not wait for it to expire. A ``BaseException``
        that is not an ``Exception`` (the simulator's stand-in for SIGKILL) leaves it held.

        Args:
            task_id: The task to work on.
            max_effects: Upper bound on loop iterations.

        Returns:
            The state as of the worker's last fold or append.
        """
        lease = self._store.acquire_lease(
            task_id, self._worker_id, now_ms=self._clock.now_ms(), ttl_ms=self._ttl
        )
        if lease is None:
            return self._refold(task_id)
        self._lease = lease
        try:
            self._loop(task_id, max_effects)
        except (StaleEpoch, LeaseLost):
            return self.last_state
        except Exception:
            # Keep the original error: a failure to release must not replace it.
            with contextlib.suppress(Exception):
                self._store.release_lease(self._held())
            raise
        self._store.release_lease(self._held())
        return self.last_state

    def _held(self) -> Lease:
        assert self._lease is not None
        return self._lease

    def _fire(self, point: str) -> None:
        if self._hook is not None:
            self._hook(point, self)

    def _renew(self) -> Lease:
        self._lease = self._store.renew_lease(
            self._held(), now_ms=self._clock.now_ms(), ttl_ms=self._ttl
        )
        return self._lease

    def _refold(self, task_id: str) -> TaskState:
        self._history = self._store.read(task_id)
        events = [se.event for se in self._history]
        self.last_state = self._fold(task_id, events, self._cfg)
        return self.last_state

    def _loop(self, task_id: str, max_effects: int) -> None:
        sent: set[str] = set()
        for _ in range(max_effects):
            self._renew()
            state = self._refold(task_id)
            effect = self._pick(state, sent)
            if effect is None or self._handle(effect, state, sent):
                return

    def _pick(self, state: TaskState, sent: set[str]) -> Effect | None:
        now = self._clock.now_ms()
        for effect in state.outstanding.values():
            if isinstance(effect, SetTimer) and effect.fire_at > now:
                continue
            if isinstance(effect, RequestApproval) and effect.effect_id in sent:
                continue
            return effect
        return None

    def _emit(
        self, state: TaskState, eid: str, cls: type[Any], /, *, retry: bool = True, **fields: Any
    ) -> Event | None:
        """Append one event; return it once it is in the log, or None.

        A result that would not survive the event codec is replaced by the matching
        error result first (see ``_storable``). On a version conflict the log is re-folded.
        If the effect is gone, or `retry` is off, give up; otherwise the same result is
        appended at the new version. An id that is already taken counts as appended only
        when it holds this worker's own event (see ``_confirm_own``).

        Raises:
            EventIdConflict: The id is taken by another event.
        """
        cls, fields = _storable(cls, fields)
        epoch = self._held().epoch
        current = state
        for _ in range(MAX_CONFLICT_RETRIES):
            event: Event = cls(
                event_id=f"{eid}/{cls.__name__}/{epoch}", at=self._clock.now_ms(), **fields
            )
            self._fire("before_append")
            try:
                self._store.append(
                    state.task_id, [event], expected_version=current.version, epoch=epoch
                )
            except DuplicateEvent:
                # The copy in the log is the one later steps must use (a marker's `at`
                # times the call), so it replaces the event built here.
                event = self._confirm_own(state.task_id, event, epoch)
            except VersionConflict:
                current = self._refold(state.task_id)
                if eid not in current.outstanding or not retry:
                    return None
                continue
            self._refold(state.task_id)
            self._fire("after_append")
            return event
        return None

    def _confirm_own(self, task_id: str, event: Event, epoch: int) -> Event:
        """Accept a taken id only when the stored event is this worker's own, and return it.

        It is when it was appended at this lease's epoch and equals ``event`` apart from
        ``at``: a worker that emits a result again builds a new timestamp for it. An event
        appended from outside carries epoch -1, so it can never pass.

        Returns:
            The stored event, whose ``at`` is the one the log holds.

        Raises:
            EventIdConflict: Another event holds the id.
        """
        stored = next(
            (se for se in self._store.read(task_id) if se.event.event_id == event.event_id), None
        )
        if stored is None:
            raise EventIdConflict(task_id, event.event_id, "no event the store would return")
        if stored.epoch == epoch and replace(stored.event, at=event.at) == event:
            return stored.event
        found = f"a {type(stored.event).__name__} appended at epoch {stored.epoch}"
        raise EventIdConflict(task_id, event.event_id, found)

    def _span_spec(self, state: TaskState, effect: Effect) -> tuple[str, dict[str, Attribute]]:
        attrs: dict[str, Attribute] = {
            "sluice.task_id": state.task_id,
            "sluice.effect_id": effect.effect_id,
            "sluice.effect": type(effect).__name__,
            "sluice.epoch": self._held().epoch,
        }
        match effect:
            case CallModel():
                attrs["gen_ai.operation.name"] = "chat"
                attrs["gen_ai.provider.name"] = self._model.provider
                attrs["gen_ai.request.model"] = effect.model
                return f"chat {effect.model}", attrs
            case CallTool():
                attrs["gen_ai.operation.name"] = "execute_tool"
                attrs["gen_ai.tool.name"] = effect.call.tool
                attrs["gen_ai.tool.call.id"] = effect.call.call_id
                return f"execute_tool {effect.call.tool}", attrs
            case ExecuteAction() | Reconcile():
                attrs["gen_ai.operation.name"] = "execute_tool"
                attrs["gen_ai.tool.name"] = effect.action.tool
                attrs["gen_ai.tool.call.id"] = effect.action.call_id
                attrs["sluice.idempotency_key"] = effect.key
                return f"execute_tool {effect.action.tool}", attrs
            case _:
                return f"sluice.{type(effect).__name__}", attrs

    def _handle(self, effect: Effect, state: TaskState, sent: set[str]) -> bool:
        """Perform one effect; return True when the run must stop."""
        name, attrs = self._span_spec(state, effect)
        with effect_span(self._tracer, name, attrs) as span:
            match effect:
                case CallModel():
                    self._call_model(effect, state, span)
                case CallTool():
                    self._call_tool(effect, state, span)
                case PrepareActions():
                    self._prepare(effect, state, span)
                case RequestApproval():
                    self._approval_sink.request(state.task_id, effect)
                    sent.add(effect.effect_id)
                case ExecuteAction():
                    return self._execute(effect, state, span)
                case Reconcile():
                    self._reconcile(effect, state, span)
                case SetTimer():
                    self._emit(state, effect.effect_id, TimerFired, timer_id=effect.timer_id)
                case Notify() | Finish():
                    self._notify_sink.notify(state.task_id, effect)
                    self._emit(state, effect.effect_id, EffectDone, effect_id=effect.effect_id)
                case _:
                    assert_never(effect)
        return False

    def _call_model(self, effect: CallModel, state: TaskState, span: Span | None) -> None:
        retries = 0
        while True:
            try:
                reply = self._model.complete(
                    effect.model, effect.system, effect.messages, effect.tools
                )
                break
            except ModelError as exc:
                if exc.transient and retries < self._retries:
                    retries += 1
                    continue
                mark_error(span, "model call failed")
                self._emit(
                    state,
                    effect.effect_id,
                    ModelFailed,
                    effect_id=effect.effect_id,
                    reason=f"model error: {exc}",
                )
                return
        set_attribute(span, "gen_ai.usage.input_tokens", reply.input_tokens)
        set_attribute(span, "gen_ai.usage.output_tokens", reply.output_tokens)
        self._emit(
            state,
            effect.effect_id,
            ModelReplied,
            effect_id=effect.effect_id,
            text=reply.text,
            tool_calls=reply.tool_calls,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            raw=reply.raw,
        )

    def _call_tool(self, effect: CallTool, state: TaskState, span: Span | None) -> None:
        ok = True
        try:
            content = self._tools.call_read(effect.call)
        except ToolArgsInvalid as exc:
            ok, content = False, f"invalid arguments: {exc}"
        except UnknownTool as exc:
            ok, content = False, f"unknown tool: {exc}"
        except ToolCallFailed as exc:
            ok, content = False, f"tool failed: {exc.message}"
        if not ok:
            mark_error(span, "tool call failed")
        self._emit(
            state,
            effect.effect_id,
            ToolReturned,
            effect_id=effect.effect_id,
            ok=ok,
            content=content,
        )

    def _prepare(self, effect: PrepareActions, state: TaskState, span: Span | None) -> None:
        try:
            actions = self._tools.prepare(effect.calls)
        except PrepareError as exc:
            mark_error(span, "prepare failed")
            self._emit(
                state,
                effect.effect_id,
                PrepareFailed,
                effect_id=effect.effect_id,
                reason=str(exc),
            )
            return
        self._emit(
            state, effect.effect_id, ActionsPrepared, effect_id=effect.effect_id, actions=actions
        )

    def _execute(self, effect: ExecuteAction, state: TaskState, span: Span | None) -> bool:
        """Dispatch one approved write; return True when the run must stop."""
        eid = effect.effect_id
        # The log `state` was folded from; the marker below is appended at its version, so
        # nothing can land between this read and the marker.
        history = self._history
        if (
            effect.index < len(state.action_states)
            and state.action_states[effect.index] is ActionState.DISPATCHED
        ):
            self._outcome(span, "unknown")
            self._emit(
                state,
                eid,
                ActionOutcomeUnknown,
                key=effect.key,
                reason="dispatched without a recorded outcome",
            )
            return False
        reason = self._verify(effect, self._clock.now_ms(), history)
        if reason is not None:
            self._outcome(span, "rejected")
            self._emit(
                state, eid, ActionRejected, key=effect.key, reason=f"approval invalid: {reason}"
            )
            return False
        lease = self._renew()
        if lease.expires_at - self._clock.now_ms() < self._cfg.execute_timeout_ms + LEASE_MARGIN_MS:
            self._outcome(span, "lease_too_short")
            return True
        self._fire("before_dispatch")
        marker = self._emit(
            state,
            eid,
            ActionDispatched,
            retry=False,
            key=effect.key,
            approval_id=effect.approval_id,
            index=effect.index,
        )
        if marker is None:
            return False
        self._fire("after_dispatch")
        refusal = self._refuse_call(effect, marker.at, history)
        if refusal is not None:
            # The action stays DISPATCHED: the next pass records it as unknown and
            # reconciles it, so a call that starts too late is never made at all.
            self._outcome(span, refusal)
            return True
        # Nothing between the clock check in _refuse_call and the call may block.
        cls: type[Any]
        fields: dict[str, Any]
        try:
            result = self._tools.execute(effect.action, effect.key)
            cls, fields, outcome = ActionCommitted, {"result": result}, "committed"
        except TargetChanged as exc:
            cls, fields, outcome = ActionStale, {"current_version": exc.current_version}, "stale"
        except ActionRefused as exc:
            cls, fields, outcome = ActionRejected, {"reason": exc.reason}, "refused"
        except OutcomeUnknown as exc:
            cls, fields, outcome = ActionOutcomeUnknown, {"reason": exc.reason}, "unknown"
        except Exception as exc:
            reason_text = f"unexpected error: {type(exc).__name__}"
            cls, fields, outcome = ActionOutcomeUnknown, {"reason": reason_text}, "unknown"
        self._outcome(span, outcome)
        self._fire("after_execute")
        self._emit(self.last_state, eid, cls, key=effect.key, **fields)
        return False

    def _verify(
        self, effect: ExecuteAction, now_ms: int, history: Sequence[StoredEvent]
    ) -> str | None:
        """Say why the approval does not cover ``effect`` at ``now_ms``, or None if it does.

        ``history`` is the log as read before this call's dispatch marker.
        """
        return verify_execution(
            registry=self._approvals,
            cfg=self._cfg,
            effect=effect,
            now_ms=now_ms,
            authorize=self._authorize,
            history=history,
        )

    def _refuse_call(
        self, effect: ExecuteAction, dispatched_at: int, history: Sequence[StoredEvent]
    ) -> str | None:
        """Say why the call must not start after the marker written at ``dispatched_at``.

        First the approval is checked again as of the marker, since a pause before the
        marker may have outlasted it. That check reads the approval registry, so it may
        stall; the clock check therefore comes last, with no I/O between it and the call.
        ``Absent`` is trusted only after ``dispatched_at + execute_timeout_ms +
        LEASE_MARGIN_MS``, so the call must start within ``LEASE_MARGIN_MS`` of the marker,
        and the lease must outlast the call's whole timeout.

        Returns:
            The span outcome naming the refusal, or None when the call may start.
        """
        if self._verify(effect, dispatched_at, history) is not None:
            return "approval_invalid_at_dispatch"
        now = self._clock.now_ms()
        if (
            now - dispatched_at > LEASE_MARGIN_MS
            or now + self._cfg.execute_timeout_ms > self._held().expires_at
        ):
            return "dispatch_window_missed"
        return None

    def _outcome(self, span: Span | None, outcome: str) -> None:
        set_attribute(span, "sluice.outcome", outcome)
        if outcome != "committed":
            mark_error(span, outcome)

    def _reconcile(self, effect: Reconcile, state: TaskState, span: Span | None) -> None:
        now = self._clock.now_ms()
        result_text = ""
        try:
            found = self._tools.reconcile(
                effect.action, effect.key, since_dispatch_ms=now - effect.dispatched_at
            )
        except Exception:
            outcome = Outcome.STILL_UNKNOWN
        else:
            if isinstance(found, Committed):
                outcome, result_text = Outcome.COMMITTED, found.result
            elif isinstance(found, Absent) and now > effect.dispatched_at + (
                self._cfg.execute_timeout_ms + LEASE_MARGIN_MS
            ):
                outcome = Outcome.ABSENT
            else:
                outcome = Outcome.STILL_UNKNOWN
        set_attribute(span, "sluice.outcome", outcome.value)
        self._emit(
            state,
            effect.effect_id,
            ReconcileResolved,
            key=effect.key,
            outcome=outcome,
            result=result_text,
        )
