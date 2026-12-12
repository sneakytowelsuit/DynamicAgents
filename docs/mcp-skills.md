# Skills over MCP (SEP-2640): operator guide

Layer: reference implementation (the demo skills server section is demonstration). The spec is in [`spec/`](../spec/).

hollow can consume skills from an MCP server that implements
[SEP-2640](https://modelcontextprotocol.io/seps/2640-skills-extension). The spec of record for
the behaviour is `docs/wave4.md` section 2; this page is how to run and operate it.

```
skills server ──skills/list, skills/get, resources/read──▶ McpSkillSource ─▶ routing (level 1)
 (SEP-2640)        agent identity, audited                    │                 load gates ─▶ fetch()
                                                              ▼
                                         SkillVersionStore: bundles by content + review state
                                                              │ held version
                                                              ▼
                                         approval kind=skill_update ─▶ approver inbox (admins)
```

## Configure a source

```yaml
mcp_servers:
  - name: skill-registry              # URL override: HOLLOW_MCP_SKILL_REGISTRY_URL. Not `skills`:
                                      # that name is the gateway's built-in skill-tools server
    url: http://localhost:8301/mcp
    identity: agent                   # listing involves no user: the hollow-agent identity

skills:
  - type: local
    path: skills
  - type: mcp
    server: skill-registry            # an mcp_servers name
    name: demo-skills                 # SkillSource.name (default "mcp:<server>")
    trust: strict                     # strict (default) | guarded | trusted | instructions
    refresh_s: 300                    # how often skills/list is re-read
    allowed_servers: [tickets]        # servers its skills may reference; the rest are dropped
    reviewers: { roles: [], min_level: admin, allow_self: false }   # the default
```

Put `type: local` sources first and set `on_conflict: first` if a remote server must never be able
to shadow (or, with the default `on_conflict: error`, break the listing by colliding with) a local
skill name.

## What the source does

* **Discovery.** `skills/list` (paginated) when the server declares
  `capabilities.extensions["io.modelcontextprotocol/skills"]`; otherwise `resources/list`
  filtered to `skill://.../SKILL.md` and sibling resources (no server digests, so those skills are
  trusted on first fetch and re-read every refresh). Refresh is **lazy**: the first
  `list_skills()` after `refresh_s` re-reads the remote; a failure is logged, backs off
  `min(refresh_s, 30 s)` and the cache keeps serving. This needs no background task or lifecycle
  in either the API or the runtime process, and the cost is one round trip for whichever request
  happens to come first after the interval.
* **Verification.** For a new or changed skill every file is read and checked against the
  manifest: byte length, sha256, and the `SKILL.md` frontmatter against the listing. If that
  fails after one `skills/get` retry (the skill may simply have changed since the listing), the
  skill is skipped for that round and the error is logged and audited. Nothing unverified is
  cached or served.
* **Versions.** The bundle after policy is applied is a *version*, identified by `compute_digest`
  of its files (the algorithm local skills use). `SkillManifest.digest` is that value, so user
  approvals stay pinned to exact files and an update invalidates them as for any edited skill.
  Every version is cached by content in the `SkillVersionStore`.
* **Routing vs loading.** `list_skills()` returns the level-1 manifests of the *approved*
  versions (they feed routing). `fetch()` is called by the runtime after the load gates passed; it
  serves the cached bundle of the approved version and re-verifies its digest. It makes no network
  request.
* **Origin.** The model and the UI can tell a remote skill from a local one: the listing
  description is prefixed `[MCP skill from server '<label>']` (the label is the `mcp_servers` name,
  not the server's own `serverInfo.name`), the manifest carries `metadata.hollow-origin`, and the
  `SKILL.md` that is materialized for the harness gets the same prefix plus an "Origin: MCP server"
  untrusted-content banner. The cached bundle and its digest are untouched. `/api/skills` returns
  `source` and `origin`.
* **Audit.** Every remote request (`skills/list`, `resources/read`) and every automatic apply is an
  audit record under session `skill-source:<name>`, requester `hollow-agent`.

## Trust modes

`strict` is the default and the SEP-2640 behaviour; the rest are opt-in and are deviations from
the standard (see [Deviations](#deviations)).

| Mode | First sight | Text-only change | Capability change | While a change is held |
|---|---|---|---|---|
| `strict` (default) | **held** | **held** | **held** | **the skill is unavailable** (prior approval revoked) |
| `guarded` | text-only: applied; scripts, tools, servers, per-tool gates: held | applied | **held** | the last approved version keeps serving |
| `trusted` | applied, unless it grants `allowed-tools` or servers (then held) | applied | applied, unless it widens the grant (then held) | as `guarded` |
| `instructions` | scripts, `allowed-tools` and servers stripped, then as `guarded` | applied | as `guarded` | as `guarded` |

### strict: what the standard says and what hollow does

The normative text (ext-skills `specification/beta/skills.mdx`, "Security Considerations"):

> When a host persists any per-skill user approval, it **MUST** be bound to the entry's `resources`
> set (every `uri` and `digest`) observed at the moment of approval. If a subsequent entry for that
> skill, from `skills/list` or `skills/get`, advertises a different set, whether a file was
> rotated, added, or removed, the host **MUST** treat the prior approval as revoked and re-prompt
> before loading or executing.

> the Agent Skills `allowed-tools` field **MUST** be ignored for MCP-origin skills unless the user
> has explicitly approved that grant for that skill.

hollow's `strict` mode:

* **Any difference** in the skill's file set or any file's content gives a new version digest
  (`compute_digest` over the files after policy), and that new version is **held**. A text-only
  edit counts.
* **Stale-serving is not allowed.** "Treat the prior approval as revoked ... before loading or
  executing" means the old approval no longer authorises anything: loading the old content, or
  letting its `allowed-tools` apply, would be acting on a revoked approval. So when the new version
  is held, every earlier approved version of the skill is marked `revoked`, `list_skills()` stops
  offering it, `fetch()` refuses it, and it comes back only when a reviewer approves a version.
  (`guarded` and the others keep the stale-while-review behaviour, which is exactly what the
  standard does not allow.) Choice made from the text: the spec contains no "keep serving the old
  version" allowance, and "re-prompt before loading" applies to the skill, not to the new bytes.
* **First sight is held** (text-only included), so `allowed-tools` is applied for no skill nobody
  approved. The review summary lists every tool being granted ("adds tool ...") and the review's
  reason says "Approving also grants allowed-tools: ...". That makes approving it the explicit
  approval "of that grant for that skill".
* A *revoked* version the remote offers again (the remote rolled back) is held again with a new
  review: its old approval is void.
* A **rejected** version is never offered again. The skill stays unavailable until a different
  version is approved.
* "The user" is the source's `reviewers` (admins by default), who act for the deployment. That
  is the closest a multi-user server gets to "the user"; see Deviations.

A *capability change* (the diff the reviewer reads) is any difference in the fingerprint:
allowed tools, MCP servers, required gates, on-deny, per-tool gates (`hollow-tool-requires`) and
scripts (path and sha256; a script is anything under `scripts/`, any `.py/.sh/.js/...` file, or a
`#!` file). Adding, removing or changing any of them counts, including removing a gate or widening
`allowed-tools`. Under `strict` it only matters for the summary; everything is held.

## Policy cannot get weaker

* `allowed-tools` entries `mcp__<server>__...` and `hollow-mcp` servers outside `allowed_servers`
  are dropped (logged). With no `allowed_servers`, a remote skill reaches no MCP server. A skill's
  own script tools (`mcp__skills__<skill>__<script>`) are kept while its scripts exist.
* When something is dropped, `SKILL.md`'s frontmatter is rewritten without it, so the harness
  cannot see it either. The digest is computed after policy.
* `trust: instructions` removes every script (and so every typed tool backed by one), every
  `allowed-tools` entry and every `hollow-mcp` server: it never grants anything.
* The `hooks` frontmatter field is always removed from a remote skill (declarative execution is
  never honored).

## Reviews

A held version opens an approval: `kind="skill_update"`, `session_id="skill-source:<source>"`,
`skill`, `gate="skill-update"`, `skill_digest=<new digest>`, `summary` = the capability diff
("adds tool X; script Y changed; removes gate Z"), `shared=True`, requested by the source. It
appears in the normal approver inbox as a *Skill update* card (source, skill, old to new digest,
diff, Approve / Reject). It has no session: deciding it enqueues **no** resume and emits no
session events, and every resume path (outbox worker, Temporal relay and activity) refuses
`kind != "gate"`. Scheduling, auto-approve and "request again" do not apply.

* **Approve:** the version becomes approved and the new baseline; the source serves it on its next
  `list_skills()` (it reads the state from the store, so this also works across the API and
  runtime processes).
* **Reject:** the digest is rejected and never offered again, even if the remote keeps serving that
  exact content or the source restarts. Different content is a new version with a new review.
* **Reviewers are `SourceConfig.reviewers`:** admin only by default (`min_level: admin`). Per-source
  delegation is only configuration:

  ```yaml
  - type: mcp
    server: skill-registry
    reviewers: { roles: [skill-reviewer], min_level: null }   # only holders of that role
    # reviewers: { roles: [skill-reviewer], min_level: admin } # that role OR admins
  ```

  The role comes from the IdP like any approver role. The requester is the source itself, so
  `allow_self` has nobody to apply to.
* **Reviewers are notified.** Opening a review adds one `skill_update` notification per role in
  the reviewers policy (`role:<r>` for each role, plus `role:<min_level>`, which level expansion
  extends to every higher level; so the default reaches every admin). Dedupe key
  `review:<approval_id>:<recipient>`; `data = {source, skill, summary, from_digest, to_digest}`
  (digests shortened to 12 characters). It shows in the bell ("Skill update held for review:
  source/skill" plus the diff) and links to Approvals. It is resolved when the review is decided or
  expires: by `ControlPlane.decide`, by `decide_and_enqueue`, and, if the approval was decided some
  other way, by the source's next reconcile. A holder of two policy roles sees two notifications.
  Decided reviews stay in the approvals inbox's non-"requested" views for eligible reviewers.
* Stale-while-review (`guarded`, `trusted`, `instructions` only): while a version is held the
  baseline stays in `list_skills()` and `fetch()`. Under `strict` nothing is served meanwhile (the
  baseline is `revoked`), the card says "the skill is not offered until approved", and its diff is
  against the version that was revoked. If a first version is held, the skill is not offered.

## Demo

`src/hollow_demo/skills_server` serves `demo/remote-skills/` (a directory per skill) over streamable
HTTP on port 8301: `style-guide` (text-only) and `text-stats` (a script with a typed tool,
`scripts/word_stats.py` + `word_stats.tool.json`, the existing convention). It re-reads the directory
on every request, so editing a file publishes a new version.

* Nix: `nix run .#dev` starts it as the `skills` process. Containers: the `skills` service in
  `compose.phase3a.yaml` (the directory is bind-mounted read-only). CLI: `hollow-skills`
  (`SKILLS_DIR`, `SKILLS_PORT`, `SKILLS_AUTH=jwt|none`, `SKILLS_AUDIENCE`). In `jwt` mode it
  validates the agent's Keycloak token; the demo uses audience `tickets-mcp`, which the agent token
  already has, so no realm change.
* `hollow.yaml` has the source (`trust: strict`, `allowed_servers: [tickets]`).

Try it: with the stack up (strict), **nothing** is offered at first sight: `style-guide` and
`text-stats` both wait in the inbox (an admin such as erin sees two *Skill update* cards, and
`text-stats`' says "adds tool mcp__skills__text_stats__word_stats ... Approving also grants
allowed-tools"). Approve both and they are offered. Then append a line to
`demo/remote-skills/style-guide/SKILL.md`: under `strict` that text-only change is **held** too
(a new review opens and `style-guide` disappears from the listing until approved; with
`trust: guarded` it would have applied automatically). Change
`demo/remote-skills/text-stats/scripts/word_stats.py` likewise: a review shows "script
scripts/word_stats.py changed", `text-stats` is unavailable (the old script no longer runs, its
approval is revoked), and after an admin approves it the new version is served.

## SEP-2640 conformance notes

Implemented (client): capability negotiation; `skills/list` with pagination; `skills/get`
(used to recover from a stale listing); `resources/read` of text and blob contents; manifest
validation (a complete `resources` array including `SKILL.md`, every URI under the skill root, the
last path segment equals `frontmatter.name`, 512 files / 16 MiB limits, `sha256:` + 64 lowercase hex,
sizes); per-file size and digest verification; frontmatter cross-check; fallback to
`resources/list` filtered to `skill://` for servers that do not declare the extension.

Also implemented: origin tagging, `hooks` frontmatter ignored, content-bound approval (strict),
reads of `SKILL.md` that hollow itself did not route through its loader confer nothing (the model
has no `resources/read` surface over this server; a bare read returns bytes and changes no state),
name collisions in one listing are logged and audited.

Chosen or skipped, and unclear points:

* **Listing fetches content.** The SEP's host sketch says the registry step must not fetch files.
  hollow needs a bundle digest (compute_digest) for routing and approvals, and the capability
  fingerprint, so it fetches and caches the files of a *new or changed* skill at refresh time
  (an unchanged manifest costs nothing). Nothing is activated, parsed beyond the frontmatter, or
  shown to a model until the load gates pass.
* `"resources": "dynamic"` skills are refused: they offer no integrity, so an approval cannot pin
  them (the SEP lets a host decline them).
* Skills are keyed by `frontmatter.name`; a second entry with the same name in one listing is
  ignored (the SEP says names are not unique, but hollow's skill namespace is by name). The server
  identity is part of the key through the source name.
* Nested skills are not activated separately; their files are supporting files of the enclosing
  skill (they are covered by its `resources`).
* Skipped: `resources/directory/read` (the manifest already lists every file), `ttlMs`/`cacheScope`
  caching hints (hollow refreshes on `refresh_s`), `subscriptions`/list-changed notifications.
* The SEP does not say what a client should do when `skills/list` is partial or a skill vanishes.
  hollow stops offering a skill the listing no longer contains; its versions stay in the store and it
  returns if the remote lists it again.
* Signing (trusting a publisher key instead of a source) is out of scope. The seam is
  `McpSkillSource._decide`, the single place that turns "new version" into approved or held; a
  signature check would be one more input there.

## Deviations

Everything below departs from SEP-2640 on purpose, or is not done yet. `strict` (the default) has
only the ones marked "all modes". (A later pass folds this into `docs/mcp-compliance.md`.)

**Opt-in trust modes**

* `guarded` is a Chrome-extension-style, escalation-only review: a change that adds no capability
  applies without anyone seeing it, and a held change leaves the last approved version serving.
  That violates "a different `resources` set ... MUST be treated as revoked and re-prompt"
  (content-bound approval) for every text-only edit, and again for stale-serving. It does comply
  with the `allowed-tools` MUST: every grant is approved (first sight holds anything with tools,
  and any widening is a change), only by a reviewer rather than a per-user prompt.
* `trusted` is operator-level pre-approval of the source: the operator's `trust: trusted` is
  approval for the *source*, not "that grant for that skill", so on its own it would violate the
  `allowed-tools` MUST. hollow therefore does not auto-grant: a version that adds `allowed-tools`
  entries or `hollow-mcp` servers beyond the last approved version (or on first sight) is held for
  review like in `guarded`. Everything else (text, scripts, narrowing) applies without approval,
  which violates content-bound approval and the "no implicit local execution without per-skill
  approval" MUST for scripts (they are still sandboxed and gated by hollow, but no one approved
  that skill's code). Use it only for servers you operate.
* `instructions` never grants tools (all `allowed-tools`, `hollow-mcp` servers and scripts are
  stripped, so a skill is instructions only), which satisfies the `allowed-tools` MUST trivially.
  Like `guarded` it applies text-only changes without approval (content-bound approval deviation).

**All modes**

* **"The user" is a reviewer.** Approval is per deployment: an admin (or the configured
  `reviewers`) approves for everyone, not each end user separately.
* **Files are fetched at listing time.** SEP-2640 says hosts "MUST NOT retrieve a skill's files
  ahead of need, whether on connection, on listing, or at approval". hollow fetches and verifies
  the files of a new or changed skill at refresh, because its bundle digest, the capability diff
  and the policy rewrite need the bytes. Nothing is put in front of the model before approval and
  loading. Fixing this means a manifest-based version identity (digest of the `resources` set) and
  fetch-on-load, which is a larger change.
* **Approval is bound to the bundle after policy.** The version digest is `compute_digest` of the
  files hollow serves (after `allowed_servers` and `hooks` are applied), not of the remote
  `resources` set. A remote change that policy erases entirely (for example only adding a dropped
  server) gives the same version and no re-prompt; any other change to the file set does.
* **Materialization.** hollow writes the approved files to `<workspace>/<skills_subdir>/<name>/`
  for its harness. The spec wants the path to encode the server identity, wants cached content
  excluded from filesystem-skill discovery paths, and wants immutable or re-verified cached bytes.
  The harness needs a normal skill directory, so the path carries the name only; the
  `SKILL.md` carries the origin banner instead, the cache (`SkillVersionStore`) lives in the
  database and `fetch()` re-verifies the digest on every access, and the directory is per-session
  and rewritten each turn.
* **Identity is `(source, name)`.** The spec keys skills by (server identity, URI). hollow keys by
  source name and skill name; the first entry of a duplicate name in one listing is kept, the rest
  are dropped with a log and an audit record (the spec wants collisions disambiguated and
  surfaced). Same-named skills across sources follow `on_conflict` (use `first` with local sources
  first so a remote skill cannot shadow a local one; `error` refuses the collision loudly).
* **Nested skills** are supporting files only, never activated separately.
* **`"resources": "dynamic"`** skills are declined (the spec allows it).
* `resources/directory/read`, `ttlMs`/`cacheScope` and list-changed notifications are not used.
