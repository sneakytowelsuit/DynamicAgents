"""Orchestration of the time-based approval duties (delivery retries, not_before, deadlines,
reminders). `outbox` = polling loops (default); `temporal` = Temporal workflows. See
docs/temporal.md.

Deliberately NO imports here: Temporal's workflow sandbox imports `hollow.orchestration.models`
(and so this package), and anything heavy pulled in from here would be re-imported inside the
sandbox for every workflow. Import from the submodules (config, base, factory, ...)."""
