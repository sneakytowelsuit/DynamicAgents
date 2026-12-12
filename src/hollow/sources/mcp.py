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
* **Trust modes** decide whether a new version is served at once or HELD for review. `strict`
  (the default, SEP-2640) holds EVERY new version, first sight included, and revokes the prior
  approval of the skill: it is not served until a reviewer approves the new version. The opt-in
  deviations: `guarded` and `instructions` apply text-only updates and hold capability changes
  while the last approved version keeps being served (stale-while-review); `trusted` applies
  everything except a widened `allowed-tools`/server grant. A review is an approval with
  `kind="skill_update"`; deciding it flips the version's state (`hollow.host.stores`), and this
  source picks the new state up from the store on its next `list_skills()`.
* **Origin.** Served manifests and materialized SKILL.md carry the server label
  (`hollow.sources.origin`), so a model and the UI can tell them from local skills.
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
from hollow.sources.origin import tag_manifest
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
        trust: TrustMode = "strict",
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
        # files stay byte-exact (digest); the manifest carries the origin tag for `materialize`
        return dataclasses.replace(bundle, manifest=tag_manifest(bundle.manifest, self.server.name))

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
            if len(listed) < len(entries):
                dupes = sorted({e.name for e in entries} - {e.name for e in listed})
                # SEP: names are labels; hollow keys skills by name, so the first entry per name
                # is kept. Not silent: logged and audited.
                log.warning(
                    "skill source %s: several entries share a name; kept the first of each: %s",
                    self.name, ", ".join(dupes),
                )  # fmt: skip
                await self._audit(
                    "skills/list", {}, "allowed", note=f"name collision, first kept: {dupes}"
                )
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
            known = await self.versions.record(dataclasses.replace(known, fetched_at=now))
            if known.state == "revoked":  # offered again after a newer version superseded it
                await self._settle(known, fp, await self._baseline(entry.name), fresh=True)
            elif known.state == "held":
                await self._hold(known, await self._baseline(entry.name))
            return

        await self.versions.put_bundle(self.name, bundle)
        baseline = await self._baseline(entry.name)
        state, _ = self._decide(baseline, fp)
        version = await self.versions.record(
            SkillVersion(self.name, entry.name, digest, fp, state, now)
        )
        await self._settle(version, fp, baseline)

    async def _settle(
        self,
        version: SkillVersion,
        fp: CapabilityFingerprint,
        baseline: SkillVersion | None,
        *,
        fresh: bool = False,
    ) -> None:
        """Apply the trust decision to `version` (just recorded, or a revoked one offered again;
        `fresh`: its earlier, now void approval must not be reused, so a new review opens)."""
        state, why = self._decide(baseline, fp)
        if version.state != state:
            version = await self.versions.set_state(self.name, version.skill, version.digest, state)
        if state == "approved":
            await self._audit(
                "skill/apply",
                {"skill": version.skill, "digest": version.digest},
                "allowed",
                note=f"{why}; {describe_change(baseline.fingerprint if baseline else None, fp)}",
            )
            log.info("skill %s@%s applied (%s)", version.skill, version.digest[:12], why)
        else:
            log.warning("skill %s@%s held for review: %s", version.skill, version.digest[:12], why)
            await self._hold(version, baseline, fresh=fresh)

    async def _hold(
        self, version: SkillVersion, baseline: SkillVersion | None, *, fresh: bool = False
    ) -> None:
        """A held version: open its review and, under `strict`, revoke what it supersedes."""
        if self.trust == "strict":
            await self._revoke_approved(version.skill, keep=version.digest)
        await self._ensure_review(version, baseline or await self._diff_base(version), fresh=fresh)

    async def _revoke_approved(self, skill: str, *, keep: str) -> None:
        """SEP-2640 content-bound approval: a different file set or digest revokes the prior
        approval, so nothing of the skill is served until the new version is approved."""
        for v in await self.versions.list_versions(self.name, skill):
            if v.state == "approved" and v.digest != keep:
                await self.versions.set_state(self.name, skill, v.digest, "revoked")
                await self._audit(
                    "skill/revoke",
                    {"skill": skill, "digest": v.digest},
                    "allowed",
                    note=f"superseded by {keep[:12]}, which awaits review",
                )
                log.warning("skill %s@%s: approval revoked (strict)", skill, v.digest[:12])

    async def _diff_base(self, version: SkillVersion) -> SkillVersion | None:
        """What a reviewer's diff compares against: the approved version, or, once strict
        revoked it, the most recent version that was."""
        cur = await self._baseline(version.skill)
        if cur is not None and cur.digest != version.digest:
            return cur
        older = [
            v
            for v in await self.versions.list_versions(self.name, version.skill)
            if v.state == "revoked" and v.digest != version.digest
        ]
        return older[-1] if older else None

    def _decide(self, baseline: SkillVersion | None, fp: CapabilityFingerprint) -> tuple[str, str]:
        """(state, why) for a version being decided, per the table in docs/mcp-skills.md."""
        if self.trust == "strict":
            if baseline is None:
                return "held", "first sight: approval required before any grant applies"
            return "held", "file set or digest changed: the prior approval is revoked"
        if self.trust == "trusted":
            old_tools = baseline.fingerprint.allowed_tools if baseline else frozenset()
            old_servers = baseline.fingerprint.mcp_servers if baseline else frozenset()
            if fp.allowed_tools - old_tools or fp.mcp_servers - old_servers:
                return "held", "grants new allowed-tools or servers: approval required"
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

    async def _ensure_review(
        self, version: SkillVersion, baseline: SkillVersion | None, *, fresh: bool = False
    ) -> None:
        """Make sure a held version has an open `skill_update` approval. `fresh` ignores the
        version's earlier approval (a revoked version offered again needs a new decision)."""
        if version.approval_id and not fresh:
            existing = await self.approvals.get(version.approval_id)
            if existing is not None and existing.state is ApprovalState.REQUESTED:
                return
            if existing is not None and existing.state is not ApprovalState.EXPIRED:
                return  # decided: _reconcile_reviews applies it
        summary = describe_change(baseline.fingerprint if baseline else None, version.fingerprint)
        grant = sorted(version.fingerprint.allowed_tools)
        if self.trust == "strict":
            meanwhile = (
                "Its previous approval is revoked: the skill is not served until this is decided."
            )
            if grant:
                meanwhile += f" Approving also grants allowed-tools: {', '.join(grant)}."
        else:
            meanwhile = "The last approved version stays in use until this is decided."
        shown = f"{self.name}/{version.skill}: {summary}"
        approval = await self.approvals.request(
            session_id=self._session_id,
            skill=version.skill,
            gate=GATE,
            reason=(
                f"Remote skill {version.skill!r} from {self.name} changed "
                f"({(baseline.digest[:8] if baseline else 'none')} -> {version.digest[:8]}): "
                f"{summary}. {meanwhile}"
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
                await self._ensure_review(
                    v, await self._baseline(v.skill) or await self._diff_base(v)
                )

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
        tagged = tag_manifest(bundle.manifest, self.server.name)
        self._served[name] = (cur.digest, tagged)
        return tagged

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
