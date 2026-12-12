// Demo policies for the AuthZEN PDP (src/hollow_demo/pdp, port 8302). Edit this file and the next
// evaluation uses it: policies are re-read on every request.
//
// hollow (the PEP) sends:   subject  User::"<principal>"  with attrs  roles: Set<String> (expanded
//                                    by the RBAC hierarchy) and level: String, from trusted context
//                           action   Action::"<mapping action name>" (hollow.yaml authzen_mappings)
//                           resource <Type>::"<id>"
//                           context  the mapped arguments, plus session_id, stage, agent, and the
//                                    approval facts below
//
// Approval is an INPUT to a fresh evaluation, never a bypass. After an approver grants a request,
// hollow calls again with context.approval; the PDP verifies its signed state and exposes only the
// verified facts: approval_verified (bool), approval_scope ("call"/"tool"), approval_min_level
// (the level an approver of this request had to hold). Without a verified approval they are false/"".
//
// Cedar forbids by default, and an error while evaluating a condition (for example a missing
// argument) skips that policy, so every mistake lands on deny.

// SOFT rule, an approval can lift it. Closing stale tickets: anyone for 30 days or more, a
// manager always, anyone else only with a verified approval for exactly this call from an
// approver at manager level or above.
@id("close-stale.permit")
permit (principal, action == Action::"close_stale_tickets", resource)
when {
  context.older_than_days >= 30 ||
  principal.roles.contains("manager") ||
  (context.approval_verified &&
   context.approval_scope == "call" &&
   ["manager", "director", "admin"].contains(context.approval_min_level))
};

// HARD rule, nothing lifts it: tickets younger than a day are never bulk-closed, not for a manager
// and not with an approval. forbid beats every permit in Cedar.
@id("close-stale.hard-floor")
forbid (principal, action == Action::"close_stale_tickets", resource)
when { context.older_than_days < 1 };

// A denial is "requestable" (AuthZEN access-request profile) when the subject may ask for
// approval: the PDP asks Cedar the same question about the pseudo-action "request:<action>".
// The annotations become the user-facing reason and the template the approval workflow sees.
// Not requestable for the hard rule (older_than_days < 1), so no approval is ever offered there.
@id("close-stale.request")
@template("manager_approval")
@reason_user("Closing tickets younger than 30 days needs a manager's approval.")
permit (principal, action == Action::"request:close_stale_tickets", resource)
when { principal.roles.contains("user") && context.older_than_days >= 1 };
