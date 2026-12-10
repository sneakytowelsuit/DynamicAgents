# Approvals v2: re-request, scheduling, standing approvals, private summaries

These are the decisions the user made on 2026-12-10. This file is the build spec for the
"approvals v2" wave.

## 1. Re-request after rejection (initiated by the requester)

* A rejection belongs to **one approval**, not to a skill for the whole session.
* A rejected card offers **"Request again"** with an optional justification that approvers see.
  `POST /api/approvals/{id}/rerequest {justification?}` is allowed for the requester only. It
  creates a **new** approval with `supersedes = <old id>`.
* Decisions are **immutable**, because the audit trail depends on it. Approvers do not reverse
  a rejection; the requester asks again.
* **Spam limits** (config `approvals`): `rerequest_cooldown_s` (default 300) and
  `max_rerequests` per (session, skill, gate) (default 3). Going over either limit returns a
  409 problem with `retry_after_s` where it applies.
* The agent may *suggest* asking again, but it cannot do it on its own. The denial carries
  `can_rerequest` and `rerequest_after` so the UI and the model can say what is possible.
* While the latest approval for a key is REJECTED, the gate keeps returning DENY, as it does
  today. Once the user re-requests, the newest approval is REQUESTED, so the gate returns
  PENDING.

## 2. Time-delayed approval

* **Approve now, effective later.** The decision carries an optional `effective_at`. A GRANTED
  approval with `effective_at > now` behaves as **PENDING**: a new problem type,
  `approval-scheduled`, says "takes effect at …". The resume message is put in the outbox with
  `not_before = effective_at`, so the session continues automatically at that time. The grant's
  validity (`approval_ttl_s`) starts at `effective_at`.
* **Decide later (snooze).** An approver sets a personal reminder, `remind_at`, for each
  approval. When it is due it becomes a **durable notification** for that approver (table
    `notifications`, see `docs/wave4.md` section 1): the store claims the due reminder rows and
    inserts the notifications in one transaction (`FOR UPDATE SKIP LOCKED`, dedupe key
    `reminder:<approval>:<approver>:<remind_at>`), so the outbox sweeper, the API or a standalone
    Temporal worker can all deliver it and a restart loses nothing. Approvals that are no longer
    REQUESTED are skipped.
  * **Where it shows up:** the header bell, pushed live over `GET /api/notifications/stream`
    (SSE, only the caller's own, `Last-Event-ID` resumes). `GET /api/notifications?unread=1`
    lists, `POST /api/notifications/read {ids?}` marks read (never deletes), and
    `DELETE /api/notifications` is kept as "mark all read".
  * **Role recipients:** a notification's `recipient` may also be `role:<name>` (skill-update
    reviews, `docs/mcp-skills.md`); read state is then per viewer. See `docs/wave4.md` section 1.
  * **Resolution:** when the approval is decided, expires or is superseded by a re-request, its
    notifications get `resolved_at` and disappear from the default list.
  * **TTL warning:** if `remind_at` is after the request's decision deadline, the UI warns and
    offers **"extend deadline"**. Any eligible approver may extend it, and the extension is
    recorded.
* **Two different expiries.** The contract needs both:
  * `decision_deadline`: how long a REQUESTED approval waits for a decision. When it passes,
    the approval becomes EXPIRED.
  * `expires_at`: how long a GRANTED approval stays valid after it takes effect.

## 3. Standing approvals ("approve all requests from user A for X time")

* `StandingApproval{id, requester, gate, skill?, created_by, starts_at, ends_at, revoked_at?, note}`.
* **Creating one:** the creator must satisfy the gate's `ApproverPolicy`. `allow_self` applies,
  so a requester cannot create a standing approval for themselves unless the gate allows
  self-approval.
* **Effect:** when an ASK gate would open a request, the engine first looks for an active
  standing approval that matches requester, gate and skill. If one exists, the approval is
  created **already GRANTED**, with `decided_by = created_by` and
  `via_standing = <standing id>`. It is still a real Approval row, so the audit trail stays
  complete. Requests that started before the standing approval are not affected.
* **UI:**
  * In the inbox: "Approve, and auto-approve this user's requests for this gate for [1h / 8h /
    1d / custom]".
  * A **Standing approvals** page that lists active ones (who, gate, until, created by) with
    **Revoke**.
* **API:** `POST/GET /api/standing-approvals`, and `DELETE /api/standing-approvals/{id}` to
  revoke. Only the creator or an admin may revoke.

## 4. Privacy: approvers never see the raw prompt

* The control plane **stops exposing** `prompt_excerpt`, and the triggering prompt is not
  stored for approvers. The prompt stays in the session's event log, which only the owner can
  read.
* **Summary.** When an approval is created, a **Summarizer** (a harness-agnostic protocol in
  core; default is Haiku through the router's provider-auto logic, API key or CLI) writes 1–2
  sentences describing the *intended action*. It gets the prompt plus the skill, gate and
  reason, with strict instructions: no personal data, no credentials, no content details, and
  never quote the prompt. If the summarizer fails, a template is used: "Requests use of skill
  X (gate Y): <reason>".
* **The requester controls it.** The approval carries `summary`, `summary_source`
  (model|requester|template) and `shared` (bool).
  * With `approvals.summary_review: required` (the default), the requester sees exactly what
    approvers would see, can edit it, and clicks **Send to approvers**. Until then the approval
    is not in any approver's inbox.
  * With `optional`, it is shared at once and stays editable until it is decided.
* **What approvers see:** summary, requester name, skill, gate, reason, the requester's
  justification, the deadline, and any chain of re-requests. They never see the prompt.
