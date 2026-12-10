"""Plain dataclasses that cross the workflow/activity boundary (Temporal JSON-encodes them).

Kept free of heavy imports so the workflow sandbox can load this module cheaply. Rules of thumb
for anything stored in workflow history for weeks: add fields only with defaults, never rename
or remove one, and keep payloads small (ids, not objects).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ResumeInput:
    session_id: str
    approval_id: str
    decided_by_name: str | None = None
    effective_at: float | None = None  # epoch seconds; do not deliver before this


@dataclass
class ApprovalTiming:
    state: str  # ApprovalState value
    deadline: float | None  # decision_deadline (falls back to expires_at), epoch seconds


@dataclass
class LifecycleInput:
    approval_id: str


@dataclass
class Snooze:
    approver: str
    remind_at: float


# Activity names (strings, so the workflow module never imports activity code).
DELIVER_RESUME = "deliver_resume"
LOAD_TIMING = "load_approval_timing"
EXPIRE_DUE = "expire_due_approvals"
DELIVER_REMINDERS = "deliver_reminders"


# Workflow ids. The delivery id IS the outbox dedupe_key (`approval:<id>`).
def delivery_id(approval_id: str) -> str:
    return f"approval:{approval_id}"


def lifecycle_id(approval_id: str) -> str:
    return f"approval-lifecycle:{approval_id}"
