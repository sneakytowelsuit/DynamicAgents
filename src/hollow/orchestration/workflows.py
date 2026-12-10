"""Temporal workflows. READ THIS FILE FIRST when learning the design.

Workflow code is replayed from its event history whenever a worker picks it up (after a
restart, a deploy, or a cache eviction), so it must be *deterministic*: same history in, same
commands out. Consequences you can see below:
  * no network/DB/clock/random in workflow code. Time comes from `workflow.now()`, sleeping is
    `workflow.sleep` / `wait_condition(timeout=...)` (durable server-side timers);
  * ALL I/O lives in activities (activities.py), which are retried by the server and whose
    results are recorded in history, so replay never re-executes them;
  * keep the code small: the less logic in a workflow, the less there is to version.
See docs/temporal.md for the versioning rules (workflow.patched) for weeks-long workflows.
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from hollow.orchestration.models import (
        DELIVER_REMINDERS,
        DELIVER_RESUME,
        EXPIRE_DUE,
        LOAD_TIMING,
        ApprovalTiming,
        LifecycleInput,
        ResumeInput,
        Snooze,
    )

# Delivery keeps trying "forever" (the platform may be down or the session Busy): exponential
# backoff 1s, 2s, 4s ... capped at 5 min. This replaces OutboxWorker's retry_later() arithmetic.
DELIVERY_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # 0 = unlimited
)
SHORT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1), maximum_interval=timedelta(minutes=1)
)


@workflow.defn
class ResumeDeliveryWorkflow:
    """Deliver one approval's resume turn to the session's runtime, exactly once in effect.

    workflow id = the outbox dedupe key (`approval:<id>`), so starting it twice is a no-op.
    """

    @workflow.run
    async def run(self, inp: ResumeInput) -> str:
        # A scheduled grant: sleep durably until it takes effect (visible in the UI as a timer).
        if inp.effective_at is not None:
            wait = inp.effective_at - workflow.now().timestamp()
            if wait > 0:
                await workflow.sleep(wait)
        # The activity calls RuntimeClient.invoke(request_id="approval:<id>"), which the runtime
        # de-duplicates, so even an at-least-once activity retry is safe.
        return await workflow.execute_activity(
            DELIVER_RESUME,
            inp,
            result_type=str,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=DELIVERY_RETRY,
        )


@workflow.defn
class ApprovalLifecycleWorkflow:
    """One per REQUESTED approval: owns its decision-deadline timer and approvers' reminders.

    Signals are *hints* (the database is the truth): after every wake-up the workflow re-reads
    the approval's state/deadline through an activity, so a lost signal only delays work.
    """

    def __init__(self) -> None:
        self._decided = False
        self._deadline: float | None = None  # last deadline we know of
        self._reminders: dict[str, float] = {}  # approver -> remind_at
        self._poke = False  # set by any signal to wake the loop

    # -- signals -------------------------------------------------------------------------
    @workflow.signal
    def decided(self) -> None:
        self._decided = True
        self._poke = True

    @workflow.signal
    def snoozed(self, s: Snooze) -> None:
        self._reminders[s.approver] = s.remind_at  # a new snooze replaces the approver's old one
        self._poke = True

    @workflow.signal
    def extended(self, deadline: float) -> None:
        self._deadline = deadline
        self._poke = True

    # -- main loop -----------------------------------------------------------------------
    @workflow.run
    async def run(self, inp: LifecycleInput) -> str:
        while True:
            timing: ApprovalTiming = await workflow.execute_activity(
                LOAD_TIMING, inp.approval_id, result_type=ApprovalTiming,
                start_to_close_timeout=timedelta(seconds=30), retry_policy=SHORT_RETRY,
            )  # fmt: skip
            if self._decided or timing.state != "requested":
                return timing.state  # decided/expired elsewhere: nothing left to time
            if timing.deadline is not None:  # DB wins if it is later (extension we missed)
                self._deadline = max(self._deadline or 0.0, timing.deadline)

            now = workflow.now().timestamp()
            due = [a for a, t in self._reminders.items() if t <= now]
            if due:  # raise the reminder(s); the activity consumes the due DB rows
                for a in due:
                    del self._reminders[a]
                await workflow.execute_activity(
                    DELIVER_REMINDERS, start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=SHORT_RETRY,
                )  # fmt: skip
                continue
            if self._deadline is not None and self._deadline <= now:
                expired: bool = await workflow.execute_activity(
                    EXPIRE_DUE, inp.approval_id, result_type=bool,
                    start_to_close_timeout=timedelta(seconds=30), retry_policy=SHORT_RETRY,
                )  # fmt: skip
                if not expired:  # store said "not due yet" (clock skew / extension): don't spin
                    await workflow.sleep(1)
                continue  # re-read state: next pass sees EXPIRED and returns

            # Sleep until the nearest of: deadline, next reminder, or a signal.
            wakes = list(self._reminders.values()) + ([self._deadline] if self._deadline else [])
            timeout = (min(wakes) - now) if wakes else None  # None: wait for a signal forever
            self._poke = False
            try:
                await workflow.wait_condition(lambda: self._poke, timeout=timeout)
            except TimeoutError:
                pass  # timer fired: loop and act on it
