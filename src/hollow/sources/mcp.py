"""McpSkillSource: skills delivered over MCP (SEP-2640), consume only (docs/wave4.md section 2).

How it works
------------
* **Discovery.** Every `refresh_s` (lazily: the first `list_skills()` after the interval pays for
  it; failures back off and serve what is cached) the source connects to the configured
  `mcp_servers` entry with the AGENT identity, reads `skills/list`, and for each skill whose
  manifest changed fetches and verifies the files (size and sha256 per file, frontmatter
  cross-check; a mismatch fails closed and the skill is skipped for that round).
* **Versions.** Each distinct bundle (after the source's policy is applied) is a *version*,
  identified by `compute_digest` of its files, the same algorithm local skills use, so user
  approvals pin the exact files. Versions and their bundles are cached by content in the
  `SkillVersionStore`.
* **Trust modes** decide whether a new version is served at once (`trusted`, or text-only under
  `guarded`/`instructions`) or HELD for review (a capability change). While a version is held
  the last approved one keeps being served (stale-while-review). A review is an approval with
  `kind="skill_update"`; deciding it flips the version's state (`hollow.host.stores`), and this
  source picks the new state up from the store on its next `list_skills()`.
* **Routing vs loading.** `list_skills()` returns level-1 manifests (they feed routing).
  `fetch()` is called by the runtime only after the load gates passed; it serves the cached,
  digest-checked bundle of the approved version.
* **Audit.** Every request to the remote (list, per-skill read) and every automatic apply is
  written to the audit log under session `skill-source:<name>`, requester `hollow-agent`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from hollow.core.rbac import policy_recipients
from hollow.core.types import (
    SKILL_UPDATE_SESSION_PREFIX,
    ApprovalState,
    ApprovalStore,
    ApproverPolicy,
    AuditLog,
    AuditRecord,
    CapabilityFingerprint,
    Credential,
    CredentialBroker,
    CredentialUnavailable,
    IdentityMode,
    McpServerSpec,
    Notification,
    NotificationStore,
    Principal,
    RequestContext,
    SkillBundle,
    SkillManifest,
    SkillVersion,
    SkillVersionStore,
    TrustMode,
)
from hollow.gateway.downstream import Connector, http_connector
from hollow.sources.base import (
    SkillNotFoundError,
    SkillSourceError,
    bundle_from_files,
    compute_digest,
)
from hollow.sources.fingerprint import apply_policy, describe_change, fingerprint, is_text_only
from hollow.sources.skills_sep import (
    RemoteSkill,
    SkillsClient,
    SkillVerificationError,
    names_unique,
)

log = logging.getLogger(__name__)

AGENT_SUBJECT = "hollow-agent"
GATE = "skill-update"
MIN_RETRY_S = 30.0  # after a failed refresh, wait this long (or refresh_s if shorter)


class McpSkillSource:
    def __init__(
        self,
        *,
        name: str,
        server: McpServerSpec,
        versions: SkillVersionStore,
        approvals: ApprovalStore,
        broker: CredentialBroker,
        reviewers: ApproverPolicy | None = None,
        trust: TrustMode = "guarded",
        allowed_servers: Sequence[str] = (),
        refresh_s: float = 300.0,
        connector: Connector = http_connector,
        audit: AuditLog | None = None,
        notifications: NotificationStore | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.name = name
        self.server = server
        self.versions = versions
        self.approvals = approvals
        self.broker = broker
        self.reviewers = reviewers or ApproverPolicy(min_level="admin")
        self.trust: TrustMode = trust
        self.allowed_servers = tuple(allowed_servers)
        self.refresh_s = refresh_s
        self.connector = connector
        self.audit = audit
        self.notifications = notifications
        self.clock = clock
        self._session_id = f"{SKILL_UPDATE_SESSION_PREFIX}{name}"
        self._lock = asyncio.Lock()
        self._next_refresh = 0.0  # epoch seconds; 0 = never refreshed
        self._visible: set[str] = set()  # skill names the remote currently lists
        self._seen: dict[str, tuple[Any, str]] = {}  # name -> (listing_key, version digest)
        self._served: dict[str, tuple[str, SkillManifest]] = {}  # name -> (digest, manifest)

    # -- SkillSource -----------------------------------------------------------------------

    async def list_skills(self) -> Sequence[SkillManifest]:
        """Level-1 manifests of the approved versions."""
        await self.maybe_refresh()
        out: list[SkillManifest] = []
        for name in sorted(self._visible):
            m = await self._approved_manifest(name)
            if m is not None:
                out.append(m)
        return out

    async def fetch(self, name: str) -> SkillBundle:
        """The approved version's bundle from the content cache, digest re-verified. Called by
        the runtime only after the load gates passed; makes no network request."""
        cur = await self.versions.current_approved(self.name, name)
        if name not in self._visible or cur is None:
            raise SkillNotFoundError(f"skill {name!r} is not available from {self.name}")
        bundle = await self.versions.get_bundle(self.name, name, cur.digest)
        if bundle is None:
            raise SkillSourceError(f"skill {name!r}: approved bundle is missing from the cache")
        if compute_digest(bundle.files) != cur.digest:
            raise SkillVerificationError(f"skill {name!r}: cached bundle does not match its digest")
        await self._audit("skill/fetch", {"skill": name, "digest": cur.digest}, "allowed")
        return bundle

    # -- refresh -----------------------------------------------------------------------------

    async def maybe_refresh(self) -> None:
        """Refresh when the interval has passed (concurrent callers share one refresh)."""
        if self.clock() < self._next_refresh:
            return
        async with self._lock:
            if self.clock() >= self._next_refresh:
                await self._refresh_unlocked()

    async def refresh(self) -> None:
        """Re-read the remote listing now. Never raises: a failure is logged, the cache keeps
        serving, and the next attempt is delayed."""
        async with self._lock:
            await self._refresh_unlocked()

    async def _refresh_unlocked(self) -> None:
        try:
            await self._refresh_locked()
            self._next_refresh = self.clock() + self.refresh_s
        except Exception as e:
            log.warning("skill source %s: refresh failed (%s: %s)", self.name, type(e).__name__, e)
            self._next_refresh = self.clock() + min(self.refresh_s, MIN_RETRY_S)
            if not self._visible:
                await self._load_from_store()

    async def _load_from_store(self) -> None:
        """Remote unreachable and nothing listed yet (e.g. after a restart): serve what was
        approved before."""
        self._visible = {v.skill for v in await self.versions.list_versions(self.name)}

    async def _refresh_locked(self) -> None:
        cred = await self._credential()
        async with self.connector(self.server, cred) as client:
            sc = SkillsClient(client)
            entries, errors = await sc.list_entries_with_errors()
            await self._audit(
                "skills/list" if sc.has_extension else "resources/list",
                {},
                "allowed",
                note=f"{len(entries)} skills, {len(errors)} invalid",
            )
            for e in errors:
                log.warning("skill source %s: ignoring invalid entry: %s", self.name, e)
            listed = names_unique(entries)
            for entry in listed:
                try:
                    await self._observe(sc, entry)
                except SkillVerificationError as e:
                    log.error("skill source %s: %s: FAILED VERIFICATION, not loaded: %s",
                              self.name, entry.name, e)  # fmt: skip
                    await self._audit(
                        "resources/read", {"uri": entry.uri}, "error", note=f"verification: {e}"
                    )
                except SkillSourceError as e:
                    log.warning("skill source %s: skipping %s: %s", self.name, entry.name, e)
        self._visible = {e.name for e in listed}
        await self._reconcile_reviews()

    async def _credential(self) -> Credential:
        agent = dataclasses.replace(self.server, identity=IdentityMode.AGENT, tool_identity={})
        ctx = RequestContext(
            session_id=self._session_id,
            request_id=uuid.uuid4().hex[:12],
            principal=Principal(AGENT_SUBJECT, name="hollow agent"),
            prompt="",
        )
        try:
            return await self.broker.credential_for(server=agent, tool="skills/list", request=ctx)
        except CredentialUnavailable as e:
            raise SkillSourceError(f"no credential for {self.server.name}: {e}") from e

    # -- one skill ----------------------------------------------------------------------------

    async def _observe(self, sc: SkillsClient, entry: RemoteSkill) -> None:
        """Bring one listed skill up to date: fetch + verify if its manifest changed, then
        record the version and decide its state per the trust mode."""
        key = entry.listing_key if entry.verified else None
        prev = self._seen.get(entry.name)
        if key is not None and prev is not None and prev[0] == key:
            return  # same manifest as last time: nothing new
        entry, files = await self._fetch_verified(sc, entry)
        pol = apply_policy(
            _parse_manifest(files, entry, self.name),
            files,
            trust=self.trust,
            allowed_servers=self.allowed_servers,
        )
        bundle = bundle_from_files(pol.files, dir_name=entry.name, source=self.name)
        digest = bundle.manifest.digest
        assert digest is not None
        fp = fingerprint(bundle.manifest, bundle.files)
        self._seen[entry.name] = (key if key is not None else entry.listing_key, digest)
        now = self.clock()

        known = await self.versions.get(self.name, entry.name, digest)
        if known is not None:
            if known.state == "rejected":
                log.info("skill %s@%s was rejected; not offered again", entry.name, digest[:12])
                return
            await self.versions.record(dataclasses.replace(known, fetched_at=now))
            if known.state == "held":
                await self._ensure_review(known, await self._baseline(entry.name))
            return

        await self.versions.put_bundle(self.name, bundle)
        baseline = await self._baseline(entry.name)
        state, why = self._decide(baseline, fp)
        version = await self.versions.record(
            SkillVersion(self.name, entry.name, digest, fp, state, now)
        )
        if state == "approved":
            await self._audit(
                "skill/apply",
                {"skill": entry.name, "digest": digest},
                "allowed",
                note=f"{why}; {describe_change(baseline.fingerprint if baseline else None, fp)}",
            )
            log.info("skill %s@%s applied (%s)", entry.name, digest[:12], why)
        else:
            log.warning("skill %s@%s held for review: %s", entry.name, digest[:12], why)
            await self._ensure_review(version, baseline)

    def _decide(self, baseline: SkillVersion | None, fp: CapabilityFingerprint) -> tuple[str, str]:
        """(state, why) for a version never seen before, per the table in docs/wave4.md."""
        if self.trust == "trusted":
            return "approved", "trusted source"
        if baseline is None:
            if is_text_only(fp):
                return "approved", "first version is text only"
            return "held", "first version has scripts or tools"
        if fp == baseline.fingerprint:
            return "approved", "text-only update"
        return "held", "capability change"

    async def _baseline(self, name: str) -> SkillVersion | None:
        return await self.versions.current_approved(self.name, name)

    async def _fetch_verified(
        self, sc: SkillsClient, entry: RemoteSkill
    ) -> tuple[RemoteSkill, dict[str, bytes]]:
        """Read and verify the files. A mismatch may just mean the skill changed after the
        listing (SEP: recover with skills/get); if the fresh entry agrees with the content it
        is used, otherwise it is a real mismatch and we fail closed."""
        for attempt in (0, 1):
            try:
                files = await sc.fetch_files(entry)
                await self._audit(
                    "resources/read",
                    {"skill": entry.name, "files": sorted(f.rel for f in entry.files)},
                    "allowed",
                )
                return entry, files
            except SkillVerificationError:
                if attempt or not sc.has_extension:
                    raise
                fresh = await sc.get_entry(entry.uri)
                if fresh.listing_key == entry.listing_key:
                    raise  # the server contradicts its own manifest
                entry = fresh
        raise AssertionError("unreachable")  # pragma: no cover

    # -- reviews ------------------------------------------------------------------------------

    async def _ensure_review(self, version: SkillVersion, baseline: SkillVersion | None) -> None:
        """Make sure a held version has an open `skill_update` approval."""
        if version.approval_id:
            existing = await self.approvals.get(version.approval_id)
            if existing is not None and existing.state is ApprovalState.REQUESTED:
                return
            if existing is not None and existing.state is not ApprovalState.EXPIRED:
                return  # decided: _reconcile_reviews applies it
        summary = describe_change(baseline.fingerprint if baseline else None, version.fingerprint)
        shown = f"{self.name}/{version.skill}: {summary}"
        approval = await self.approvals.request(
            session_id=self._session_id,
            skill=version.skill,
            gate=GATE,
            reason=(
                f"Remote skill {version.skill!r} from {self.name} changed "
                f"({(baseline.digest[:8] if baseline else 'none')} -> {version.digest[:8]}): "
                f"{summary}. The last approved version stays in use until this is decided."
            ),
            requested_by=self._session_id,
            approvers=self.reviewers,
            skill_digest=version.digest,
            summary=shown[:500],
            summary_source="template",
            shared=True,
            kind="skill_update",
            args_digest=version.digest,  # one open review per version
        )
        await self.versions.record(dataclasses.replace(version, approval_id=approval.id))
        await self._notify_reviewers(approval.id, version, baseline, summary)

    async def _notify_reviewers(
        self, approval_id: str, version: SkillVersion, baseline: SkillVersion | None, summary: str
    ) -> None:
        """One `skill_update` notification per role address of the reviewers policy (the bell of
        every holder shows it; resolved with the review). Best effort: the review itself, in the
        approvals inbox, is the source of truth."""
        if self.notifications is None:
            return
        data = {
            "source": self.name,
            "skill": version.skill,
            "summary": summary,
            "from_digest": baseline.digest[:12] if baseline else None,
            "to_digest": version.digest[:12],
        }
        try:
            for recipient in policy_recipients(self.reviewers):
                await self.notifications.add(
                    Notification(
                        id=uuid.uuid4().hex[:16],
                        recipient=recipient,
                        type="skill_update",
                        data=data,
                        created_at=self.clock(),
                        dedupe_key=f"review:{approval_id}:{recipient}",
                        approval_id=approval_id,
                    )
                )
        except Exception:
            log.exception(
                "skill source %s: could not notify reviewers of %s", self.name, approval_id
            )

    async def _resolve_notifications(self, approval_id: str) -> None:
        if self.notifications is not None:
            await self.notifications.resolve(approval_id=approval_id, at=self.clock())

    async def _reconcile_reviews(self) -> None:
        """Apply decisions the version store has not seen (e.g. the decide hook failed after the
        approval was decided), and re-open a review whose approval expired."""
        for v in await self.versions.list_versions(self.name):
            if v.state != "held" or not v.approval_id:
                continue
            a = await self.approvals.get(v.approval_id)
            if a is None:
                continue
            if a.state is not ApprovalState.REQUESTED:
                await self._resolve_notifications(a.id)  # decided/expired elsewhere
            if a.state is ApprovalState.GRANTED:
                await self.versions.set_state(
                    self.name, v.skill, v.digest, "approved", decided_by=a.decided_by
                )
            elif a.state is ApprovalState.REJECTED:
                await self.versions.set_state(
                    self.name, v.skill, v.digest, "rejected", decided_by=a.decided_by
                )
            elif a.state is ApprovalState.EXPIRED:
                await self._ensure_review(v, await self._baseline(v.skill))

    # -- serving ------------------------------------------------------------------------------

    async def _approved_manifest(self, name: str) -> SkillManifest | None:
        cur = await self.versions.current_approved(self.name, name)
        if cur is None:
            return None
        memo = self._served.get(name)
        if memo is not None and memo[0] == cur.digest:
            return memo[1]
        bundle = await self.versions.get_bundle(self.name, name, cur.digest)
        if bundle is None:
            log.error("skill %s@%s: approved bundle missing from the cache", name, cur.digest[:12])
            return None
        self._served[name] = (cur.digest, bundle.manifest)
        return bundle.manifest

    # -- audit --------------------------------------------------------------------------------

    async def _audit(
        self, tool: str, args: Mapping[str, Any], outcome: str, *, note: str | None = None
    ) -> None:
        if self.audit is None:
            return
        problem = {"detail": note} if note else None
        try:
            await self.audit.append(
                AuditRecord(
                    id=uuid.uuid4().hex,
                    ts=self.clock(),
                    session_id=self._session_id,
                    request_id=uuid.uuid4().hex[:12],
                    server=self.server.name,
                    tool=tool,
                    skill=args.get("skill"),
                    requester=AGENT_SUBJECT,
                    acting_as=AGENT_SUBJECT,
                    actor=AGENT_SUBJECT,
                    identity_mode=IdentityMode.AGENT,
                    outcome=outcome,  # type: ignore[arg-type]
                    problem=problem,
                    args_digest=hashlib.sha256(
                        json.dumps(args, sort_keys=True, default=str).encode()
                    ).hexdigest(),
                )
            )
        except Exception:
            log.exception("audit write failed for %s", tool)


def _parse_manifest(files: Mapping[str, bytes], entry: RemoteSkill, source: str) -> SkillManifest:
    return bundle_from_files(files, dir_name=entry.name, source=source).manifest
