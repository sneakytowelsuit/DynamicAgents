# Temporal orchestration (optional)

Layer: demonstration. The spec is in [`spec/`](../spec/).

Selectable by config; the Postgres outbox + sweeper remain the default. This is the learning
implementation promised in DESIGN.md (Phase 3a, "Temporal").

```
approver clicks Approve ──▶ ControlPlane.decide
                              └─ ONE DB transaction: approval=GRANTED  +  outbox row (dedupe "approval:<id>")
                                                             │
                     OutboxRelay (claim SKIP LOCKED) ◀───────┘
                              └─ start ResumeDeliveryWorkflow  id="approval:<id>"   (idempotent)
                              └─ outbox.complete(row)
                                         │
                       Temporal ─ timer until effective_at ─▶ activity deliver_resume
                                         └─ RuntimeClient.invoke(APPROVAL_DECIDED, owner, user_token=None,
                                            request_id="approval:<id>")   retried 1s,2s,4s..5min on Busy/down

runtime creates approval ─▶ (reconcile loop / on_approval_created hook)
                              └─ start ApprovalLifecycleWorkflow id="approval-lifecycle:<id>"
   signals: decided | snoozed(approver, remind_at) | extended(deadline)
   timers : decision deadline -> activity expire_due_approvals (+ "approval_decided: expired" event)
            snooze remind_at  -> activity deliver_reminders (NotificationStore.deliver_due_reminders)
```

## Why the outbox stays the source of truth

The request handler must never call Temporal directly. "Record the decision" and "start the
workflow" are two systems; if the handler writes the DB and then Temporal is down (or the process
dies in between) the approval is granted but nothing resumes; the other order can resume a session
for a decision that rolled back. This is the **dual-write problem**. The fix is the transactional
outbox: the decision and an outbox row commit together, and a **relay** later turns rows into
workflows. The relay is at-least-once (it can crash after starting the workflow but before
`complete`), so starting must be idempotent: workflow id = the outbox `dedupe_key`, started with
`id_conflict_policy=USE_EXISTING` (a duplicate start while running returns the existing run) and
`id_reuse_policy=REJECT_DUPLICATE` (after it finished, `WorkflowAlreadyStartedError`, which the
relay treats as success). Temporal guarantees at most one workflow per id, the runtime
de-duplicates on `request_id="approval:<id>"`, so delivery is effectively exactly-once.

The same principle for signals: they are **hints**. After every wake-up the lifecycle workflow
re-reads the approval through an activity, so a lost `decided`/`extended` signal delays things at
worst. A reconcile loop (`orchestrator.temporal.reconcile_s`) starts a lifecycle workflow for any
REQUESTED approval that lacks one, which is how approvals created by the runtime process (which
knows nothing about Temporal) get covered.

## The workflows (`src/hollow/orchestration/workflows.py`, ~100 lines)

* **ResumeDeliveryWorkflow(session_id, approval_id, decided_by_name, effective_at)**
  Sleeps durably until `effective_at` (scheduled grants), then runs `deliver_resume` with an
  unlimited exponential retry policy. Replaces `OutboxWorker`'s `retry_later` arithmetic. Unknown
  session -> the activity returns `dropped:...` (retrying cannot help).
  *Note:* the outbox hides rows whose `not_before` is in the future, so the relay currently sees a
  scheduled grant only at `effective_at`, and the workflow's own wait is a no-op in practice (it
  is exercised in tests with an immediately-visible row). To make Temporal own the wait end to end,
  `Outbox.claim` would need an option to ignore `not_before`.
* **ApprovalLifecycleWorkflow(approval_id)** One loop: load timing (activity) -> if not
  REQUESTED, finish -> fire due reminders -> expire if the deadline passed -> sleep until the
  nearest of {deadline, next reminder, a signal} with `wait_condition(timeout=...)`. Signals:
  `decided`, `snoozed(Snooze)`, `extended(deadline)`. A new snooze replaces that approver's older
  one (like `ApprovalStore.set_reminder`).
* Activities (`activities.py`) hold *all* I/O: `deliver_resume`, `load_approval_timing`,
  `expire_due_approvals` (the store only has bulk `expire_due(now)`, so it announces every
  approval it expired and reports whether ours was one), `deliver_reminders`.

Orchestrator hooks (`ControlPlane._hook`): `on_approval_created/decided/snoozed/extended`, called
after the DB write, best effort, exceptions logged and swallowed.

## Running it

```
# 1. Temporal dev server (UI on http://localhost:8233; `temporal` is in the dev shell)
temporal server start-dev --db-filename .state/temporal.db --ui-port 8233
# 2. the API with the temporal orchestrator (embeds the worker by default)
HOLLOW_ORCHESTRATOR=temporal hollow-server
#    (or `orchestrator: {kind: temporal}` in hollow.yaml once HollowConfig has the field)
# 3. optional split deployment
HOLLOW_TEMPORAL_EMBED_WORKER=0 HOLLOW_ORCHESTRATOR=temporal hollow-server
hollow-temporal-worker      # needs HOLLOW_DATABASE_URL (Postgres) and HOLLOW_RUNTIME_URL/SECRET
```
`nix run .#dev`: `temporal` and `temporal-worker` are defined in process-compose.yaml but
`disabled: true`; start `temporal` from the TUI and run with `HOLLOW_ORCHESTRATOR=temporal`.
Containers: `docker compose -f compose.yaml -f compose.phase3a.yaml --profile phase3a --profile temporal up`
with `HOLLOW_ORCHESTRATOR=temporal` (image `temporalio/temporal:1.10.1`; the app image must be
built with the `temporal` extra: add it to `EXTRAS` in compose.yaml).

Reminder notifications are durable (`notifications` table, written by the activity through the
stores in one transaction), so an embedded and a standalone worker deliver them identically. The
API process shows them through its own LISTEN connection (`GET /api/notifications/stream`).

## Watching a waiting approval in the UI

Open http://localhost:8233, namespace `default`. Workflows list: `approval-lifecycle:<id>` is
Running while the approval is REQUESTED. Click it: the **History** tab shows `TimerStarted` for
the deadline (and `fireTime` = the deadline), **Pending activities** is empty while it sleeps.
Snooze an approval and a `WorkflowSignaled snoozed` event appears and the timer shortens to the
reminder. Approve a scheduled grant: `approval:<id>` shows a timer until `effective_at`, then
`ActivityTaskScheduled deliver_resume`. Make the runtime return 409 and watch the activity's
attempt count and "next retry in" grow.

## Determinism and versioning for weeks-long workflows

A worker replays the full event history to rebuild workflow state (after restarts, deploys,
cache eviction). Workflow code must therefore produce the **same commands** from the same history.

Rules used here:
1. No I/O, `time`, `random`, `uuid`, env, or global state in workflow code. Use
   `workflow.now()`, `workflow.sleep`, `workflow.wait_condition`, `workflow.uuid4()`, activities.
2. Everything non-deterministic is in activities; results are recorded, never re-executed.
3. Keep workflow code tiny; every extra branch is something to version.
4. Workflow inputs/signals are dataclasses; only **add fields with defaults**, never rename or
   remove (old histories hold old payloads).
5. `hollow.orchestration/__init__.py` imports nothing: the workflow sandbox re-imports it.

Changing a workflow that has running instances (a deadline workflow lives up to 7 days, plus
`effective_at` up to the approval TTL): 
* **Patching.** Wrap the new behaviour: `if workflow.patched("expire-event-v2"): new() else:
  old()`. Replays of old histories take the old branch, new executions the new one. Once every
  workflow started before the patch has finished, replace with `workflow.deprecate_patch(...)` and
  later delete it. Adding/removing/reordering an `execute_activity`/`sleep`/`wait_condition`
  without a patch makes old histories fail with a non-determinism error (the workflow task keeps
  failing and retrying until you fix the code; it does not corrupt anything).
* **Worker Versioning** (Build IDs, `Worker(build_id=..., use_worker_versioning=True)`, or the
  newer Deployments API): pin long workflows to the build they started on and route new ones to
  the new build; old workers drain. Better than patches when changes are large.
* Because every wake-up re-reads the DB, a *safe escape hatch* here is to terminate a lifecycle
  workflow: the reconcile loop restarts it on the new code with fresh state (reminders not yet
  fired would be lost, so prefer patching).
* **Continue-as-new** is unnecessary: a lifecycle workflow records a handful of events per
  signal; if reminders/extensions ever become chatty, call `workflow.continue_as_new` when
  `workflow.info().is_continue_as_new_suggested()`.

## Switching back

Set `orchestrator.kind: outbox` (or unset `HOLLOW_ORCHESTRATOR`) and restart the API. The outbox
rows and approvals are the truth, so nothing is migrated: rows the relay already completed were
handed to Temporal; **let in-flight workflows finish first** (or terminate them and re-enqueue)
since the sweeper takes over expiry/reminders from the DB immediately and the outbox worker only
sees rows the relay had not completed.

## Tests

`tests/orchestration/` runs against a real `temporal server start-dev` started by the fixture on a
random port (the SDK's own test server download cannot run on NixOS). Durations are seconds.
They skip if the `temporal` CLI is absent.
