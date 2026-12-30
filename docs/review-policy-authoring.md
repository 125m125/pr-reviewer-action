# Authoring an AI review policy

This is the permanent guide for creating `.github/ai-review-policy.json`, selected
by the action's `review_policy_file` input. It applies to version 3 specialist
reviews. For converting older configurations, see the
[migration guide](migrations/specialist-session-runtime.md).
The executable schema is [policy.py](../pr_reviewer/specialist_runtime/policy.py).

## Quick start: one owner

Create `.github/ai-review-policy.json` with this complete policy:

```json
{
  "version": 3,
  "components": [
    {
      "id": "repository",
      "paths": ["*"],
      "responsibilities": ["Review changed behavior and its relevant callers and tests"]
    }
  ],
  "publishing": {"allowed_modes": ["review_comment"], "allow_approve": false}
}
```

Keep `review_policy_file: .github/ai-review-policy.json` and begin with
`review_strategy: specialists_evaluate`. Validate locally using the command
below before running the workflow. A small repository needs no boundaries or
recipes initially. Add them when concrete ownership or compatibility questions
justify them, not to enumerate every file.

## Diff scan

Initial specialists receive their assigned diff in chunks by default (`"diff_scan_mode": "chunked"`). The controller groups neighbouring paths, follows longer files across pages and checks that the rendered request leaves room for the response. The specialist calls `advance_scan` with new `investigations` or a brief reason for opening none. Each new question needs a changed `path`, a `question` and a `next_action`. For complex chunks, the specialist can record intermediate work via `update_investigation` before advancing. It can submit another batch for the same chunk with `more: true`. Each batch accepts up to eight updates.

Within a chunk, new receipts and corrections follow the original diff so the model server can reuse its prompt cache. If context is tight, repairs receive just the rejected entries and feedback. Acknowledged chunks remain delivered even when individual questions fail validation. Accepted questions survive, and deep review receives a warning if a repair fails.

Each new chunk replaces the previous diff in the prompt. The same specialist keeps the initial overview, bounded scan notes and investigation records. Retained evidence can be reopened by ID. Acknowledging a chunk records delivery only and grants no obligation coverage. After the scan the specialist gets the full review tools.

During a chunked scan the specialist can group deliberately dismissed changes in `triage`, for example `[{"paths":["P1","P3"],"reason":"Only indentation changed."}]`. Path IDs are local to the current chunk. A file spanning chunks needs a decision in each chunk to count as set aside. Triage is optional and never grants obligation coverage.

The artifact records paths linked to investigations, paths assessed separately through validated component assessments, paths set aside during triage, and unclassified paths. Each path counts once in that order. When normal follow-ups run out and budget remains, the controller can assign one second look per initial assignment for unclassified, unassessed paths with unresolved component obligations. This uses the existing follow-up session limit and respects scan opt-outs. The handoff can summarize these counts and unresolved boundaries when material coverage is incomplete.

Set `"diff_scan_mode": "paginated"` at the policy root to have the specialist request pages with `read_pr_diff`, record questions through `update_investigation` and call `finish_scan`. This is also the fallback when automatic delivery or acknowledgement fails and scan budget remains. Unacknowledged ranges stay unread. A partial scan or a scan that opens no questions needs a short reason.

Initial specialists share the remaining phase time according to the number of queued assignments and available workers. The controller checks the scan budget between turns and reserves roughly half the session time, model turns and tool calls for deep review. A partial scan keeps its unread cursor. Paths explicitly blocked by the sensitive-file guard are recorded in `policy_blocked_paths` and stay uncovered. Transient errors remain retryable.

If a paginated scan pauses early, the controller first resumes that specialist with the scan tools and retained diff cursor. A retry that reads new ranges or advances an investigation can continue within the remaining budget. A stalled retry with unread ranges is recorded as degraded. Once all ranges have been delivered, a stalled specialist gets one turn with only `finish_scan`. If that turn produces no valid receipt, the controller records `controller_completed` and unlocks deep review in the same session. This records diff delivery only. The specialist still needs to verify and report suspected defects.

During the scan, specialists can open and answer a question in one update. Scan checkpoints may leave untouched obligations pending, including when the session compacts. This grants no coverage credit. After the scan, normal obligation accounting resumes. The runtime keeps blocked or exhausted questions open until deep-review tools are available. A different specialist can take an actionable investigation with the relevant retained evidence.

Both `finish_scan` and checkpoints accept up to eight pending changes in `investigation_updates`. Each uses the same arguments as `update_investigation`. The checkpoint field `unresolved` lists obligation handles. If the specialist puts a structured open question there with a changed path and next action, the controller attempts to register it through the same validation and duplicate checks. Free text alone creates no scheduled work.

Specialists can also open questions inside `propose_obligation_resolution` or a checkpoint's individual `obligation_updates` entries. These nested `investigation_updates` take a `question`, a `next_action`, and an owned changed `path`. The current obligation supplies the target. A single assessed path can supply the path. Nested and top-level entries share the checkpoint's eight-update budget. Edit existing investigations at the top level or through `update_investigation`. Focused coverage corrections cannot create new work.

An investigation can include an optional `line` on its changed `path`, either when opened or in a later update. The reviewer checks that line against the added lines in the PR. An invalid hint leaves the investigation intact. The reviewer can still use a file comment when the correct line is unknown.

At finalization, the critic considers unresolved investigations even when there are no candidate findings. In native review modes it can select distinct, concrete questions for non-blocking verification comments. General coverage limitations remain in the handoff. In comment-only mode, selected questions inform Human focus. Existing high-risk coverage rules still apply. If the critic is unavailable or time runs out, the review retains the investigation records without creating unverified comments automatically.

When a checkpoint contains rejected investigation updates, the specialist gets one focused repair attempt if budget permits. Accepted siblings remain recorded. Failed edits leave the prior investigation state intact, and failed opens create no scheduler work. A brief notice travels with continuation memory. These failures alone do not degrade the review.

The specialist can mark a conclusion as `no_defect`, `suspected_defect`, or `confirmed_defect`. Suspected and confirmed defects stay open for verification and reporting. An admitted candidate linked by `investigation_id` resolves that work. Normal attempt and review budgets still apply.

During the initial diff scan, recording questions counts as progress. During deep review, opening more questions or rewording an assessment alone cannot reset the no-progress check. Specialists should investigate software behavior and keep administrative notes in working memory.

The scheduler can `merge` equivalent open questions owned by one assignment or `dismiss` work that is administrative, already settled or no longer actionable. A merge keeps the survivor's next check and combines evidence, conclusions, paths, obligation links and boundary information. Both decisions retain a reason in the investigation history and leave coverage unchanged. Delegations, candidate verification, controller-required checks and suspected or confirmed defects remain protected.

Specialists submit supported defects through `report_candidate` during deep review or `new_candidates` at a checkpoint. Link applicable obligations using local handles. When a consulted investigation has no matching local obligation, the lead itself provides the link. A rejected candidate can also be retried with empty `related_targets` for the same claim and location if no obligation applies. Neither route grants coverage credit or relaxes evidence requirements.

Specialists should report a supported conditional failure even if its real-world applicability is uncertain. They should name the missing fact in the candidate. A critic can request verification of that fact. A specialist dismissing a concrete concern should explain which evidence rules it out.

During focused verification the specialist can submit one different finding uncovered by that check in `new_candidate`, even when dropping the original. It must cite newly collected evidence and pass normal admission. The critic assesses it independently. Any remaining verification request goes to the reviewer without another automated round.

When a rejected draft still needs evidence after local repairs, the scheduler can assign its proof gap as an investigation. The specialist receives the rejected draft and diagnostic, and can resubmit it, explain why the claim is false, or record what remains unresolved. A malformed field alone does not trigger a research pass. Reworded retries of the same input path can share a research draft when the line, investigation, condition, evidence and consequences agree. This comparison never merges admitted candidates.

A file-only candidate remains eligible for review. The specialist can supply a verified added line immediately with `repair_candidate_line` or later with `added_line` in an active checkpoint update. The controller checks the line against the complete local PR diff. Failed line repairs leave the candidate intact.

A shared symbol, obligation or investigation can cover several defects. Before critic review, automatic consolidation requires the same normalized claim and causal chain within a group. For distinct reports, the critic must explain how a single fix addresses both and cite supporting evidence from each. If a concrete concern depends on an unresolved premise, keep it active and identify the missing fact for verification.

The critic receives the retained text of cited sources when it fits. The controller splits findings into batches before shortening evidence for an oversized individual finding. If the critic supplies a specific `verification_question` and a follow-up slot is available, a fresh specialist can check that premise with the original assignment's read permissions. Each candidate gets at most one verification pass of up to five turns. The controller reserves at least half the remaining finalization time for other work. New evidence is required to dismiss the claim or send it back to the critic. Unresolved questions remain available for human review. The final duplicate check runs after reassessment.

A paginated diff or a set of matched documentation passages can establish facts visible in the supplied text. The reviewer must still account for omitted content before drawing conclusions about the whole source. Interrupted downloads, missing matches and incomplete lines cannot serve as complete proof.

Set `"diff_scan": false` at the top level to skip this phase for the entire review. Set the same field on a component to skip it for that component alone. The review-wide opt-out takes precedence. The scan uses the specialist's existing budget. The review artifact records the scan status and remaining diff paths.

## Owners and shared boundaries

A component is an investigation owner, not a language. Two Java services can be
two owners; multiple languages can be one coherent owner. Shared contracts do
not need an extra specialist by default. When no component owns a changed
contract path, its configured `contract_change_owner` owns that change.
Unmatched changed files enter one `repository-remainder` owner and remain
visible as missing ownership configuration. The planner can divide that work
among specialists using exact paths or literal directories, including directories
outside the planner's abbreviated list. Each group claims
the remaining matches in order. A final `["<remaining>"]` group can collect
leftovers. Above 160 files the planner sees a sample, but the controller
expands groups against every unowned changed path. It keeps one assignment
if a group is empty or the partition is incomplete. Prefer whole directories.
For sampled directories, the controller can reunite unseen leftovers with
their visible siblings. A group object with `paths` and a `rationale` records
a deliberate split. Configured components retain their ownership.

When a planner check spans groups, the scheduler receives one investigation
after the initial scans. A specialist can also list multiple changed sides in
`affected_paths`, including at least one path it owns, and append changed paths
to an open question. The scheduler can assign one independent specialist to
compare those files with relevant prior evidence. This grants no general
coverage credit for either assignment. Configured boundaries remain mandatory
when activated.

The initial change overview stays available alongside optional `specialist_notes`
(up to 800 characters) from `finish_scan` and checkpoints. Scan notes stay fixed.
A later checkpoint replaces only the running notes. Omit the field to retain
the prior value. These notes provide context for follow-ups and finalization.
They cannot satisfy an obligation or serve as evidence.

A boundary activates when a changed path matches `contract_paths` or explicit
`endpoint_paths`; configured relationships alone are orientation. Local checks
start for all configured participants, but unchanged participants do not each
spawn a session: the primary investigation owner can inspect them. A relevant
successful lookup and brief reason can support "not affected"; exhaustive
negative proof is not required.

If a schema-owning component is also a boundary participant, explicitly map its
authoritative schema and generator files in `endpoint_paths`. For example,
`"database": ["movieHRdb-database/src/main/resources/db/changelog/**", "movieHRdb-database/pom.xml"]`
can overlap that boundary's `contract_paths`. Without an endpoint mapping,
participant proof defaults to implementation outside the contract paths; naming
the component as `contract_change_owner` does not override that rule. Do not
substitute another participant's implementation just to satisfy this check.

Local boundary scope contains only changed contracts and that participant's
endpoint matches. Other component behavior remains separate. A fresh bounded,
tools-disabled evaluator compares retained local assessments and actual source
excerpts, not only covered labels. It records supported, insufficient evidence,
or a potential contradiction for the stated question. Missing/truncated evidence
leaves the combined requirement incomplete; targeted leads may be scheduled,
but neither an automatic finding nor a new specialist is implied. New material
evidence invalidates stale support; evaluator costs share current limits.

## movieHRdb-style ownership example

This complete starting example demonstrates application owners and shared
contracts without declaring every generated API as a separate owner. Adapt paths
to the actual generator layout. Sources and publishing authority stay explicit.

```json
{
  "version": 3,
  "components": [
    {"id": "backend", "paths": ["movieHRdb-backend/**"], "responsibilities": ["HTTP and message producers, application behavior"]},
    {"id": "worker", "paths": ["movieHRdb-pythonworker/**"], "responsibilities": ["Message consumers and background persistence"]},
    {"id": "frontend", "paths": ["movieHRdb-frontend/**"], "responsibilities": ["HTTP consumption and reactive state"]},
    {"id": "database", "paths": ["movieHRdb-database/**"], "responsibilities": ["Migrations and database behavior"]},
    {"id": "deployment", "paths": [".github/workflows/**", "ci/**", "movieHRdb-ansible/**"], "responsibilities": ["Build and runtime artifact delivery"]}
  ],
  "boundaries": [
    {
      "id": "http-api", "contract_paths": ["movieHRdb-openapi/**"],
      "participants": ["backend", "frontend"], "contract_change_owner": "backend",
      "objective": "Compare changed HTTP request and response meaning in producers and consumers."
    },
    {
      "id": "worker-messages", "contract_paths": ["movieHRdb-asyncapi/**", "movieHRdb-protobuf-backend/**"],
      "participants": ["backend", "worker"], "contract_change_owner": "backend",
      "endpoint_paths": {"backend": ["movieHRdb-backend/**/messaging/**"], "worker": ["movieHRdb-pythonworker/**/messaging/**"]},
      "objective": "Compare message identity, destination, payload, and failure semantics."
    },
    {
      "id": "persistence", "contract_paths": ["movieHRdb-database/src/main/resources/db/changelog/**"],
      "participants": ["database", "backend", "worker"], "contract_change_owner": "database",
      "objective": "Check changed schema and its actual reads and writes preserve data meaning."
    }
  ],
  "recipes": [
    {
      "id": "reactive-state", "execution": "integrated",
      "match": {"component_ids_any": ["frontend"]},
      "objective": "Check loading termination, cancellation, and stale state.",
      "expected_evidence": ["changed state transitions", "relevant tests"]
    }
  ],
  "publishing": {"allowed_modes": ["review_comment"], "allow_approve": false}
}
```

## Start with the repository, not a catalog of technologies

1. Identify changed-code boundaries: entry points, consumers, persistence,
   generated contracts, build/deployment, and relevant tests.
2. Define a small set of components with real repository paths. Describe actual
   responsibilities and contracts, not everything a component might ever do.
3. Add recipes for recurring, consequential review questions. Begin with
   `execution: "integrated"`; isolate work only when there is a concrete reason.
4. Add narrowly triggered coverage rules only for investigations that must not
   be omitted. Explain why each is mandatory.
5. Add conditional evidence requirements and only the source access needed for
   those investigations. Test applicability before spending model time.

Repository rules/prompt files should supply domain conventions and priorities,
not duplicate the runtime's checkpoint, candidate, or tool schemas.
Model names, budgets, credentials, repository API permissions, and CI artifact
settings belong in the workflow/action inputs, not invented policy fields.

## Schema reference and defaults

Use JSON with `"version": 3` and at least one explicit owner in `components`. A missing policy file or version 1/2 fails before model calls; there is no legacy execution fallback. Omitted
collection sections are empty. Unknown keys are rejected at the top level and
inside the structured sections below; they are not comments or extension points.
Use unique, stable lowercase-hyphenated IDs: identifiers are slug-normalized.
String arrays must contain nonempty strings. Repository paths must be relative,
without drive letters, leading slashes, or `..` segments.

| Section | Supported fields and behavior |
| --- | --- |
| `components[]` | Required `id`; `paths`, `responsibilities`, `related_components`, `contracts`, `invariants` default to empty arrays. Use non-overlapping owner paths, or list all matching IDs in `ownership_precedence`; the first listed owner wins. An actual ambiguous match without that ordering is rejected. Relationships orient review; they are not a request to audit entire dependent components. |
| `ownership_precedence` | Ordered component IDs used only when changed paths overlap. Does not grant access or add work. |
| `boundaries[]` | Required `id`, `contract_paths`, `participants`, `contract_change_owner`, `objective`; optional `endpoint_paths` maps participant IDs to path globs. All participants and the contract-change owner must be declared components; the owner must be a participant. |
| `recipes[]` | Required `id`; `title` defaults to the ID; `objective` defaults to a generic correctness review. Set both explicitly. `execution` defaults to `integrated`; `match` defaults to an empty object; `lenses`, `seed_paths`, `related_paths`, `invariants`, `expected_evidence`, `evidence_requirements` default to empty arrays. `priority`: `critical`, `high`, `normal` (default), or `low`; unknown priorities currently fall back to `normal`. Legacy `source` is accepted but not needed. |
| `coverage_rules[]` | Required `id` and nonempty `required_recipe_ids` referencing existing recipes. Put matching filters directly on the rule, not inside `match`. `risk_tier`: `critical`, `high` (default), `normal`, `low`. `unresolved_policy`: `block_when_unresolved` (default) or `record_unknown`. |
| `recipes[].evidence_requirements[]` | Required `id` (unique within recipe) and `category`; optional `when`, `seed_paths`, `related_paths`. `mode`: `required` (default), `optional`, or `one_of:<group>` with lowercase alphanumeric/hyphen group name. See examples below. |
| `sources[]` | Required concrete lowercase DNS `host`. `schemes` must be `["https"]` (default). `include_subdomains` defaults to `false`. Set it to `true` for dot-delimited descendants within the same registrable domain. Public suffixes, including private suffixes such as `github.io`, cannot grant subdomain access. `path_prefixes` default to empty, allowing the whole host. Specify narrow absolute URL paths. `classification` defaults to `reference`. Optional `max_age_hours` must be a positive integer. |
| `sources[].subdomain_label_pattern` | Optional regex for exactly one extra DNS label. The literal `host` also matches. Use with `include_subdomains: false` or leave that field unset. The pattern is limited to 128 characters and supports lowercase letters, digits, hyphens, character classes, `\d`, and alternation. Each alternative can contain one quantifier, such as `+` or `{1,3}`. |

For versioned Angular Material docs, use a literal host and a separate label pattern.

```json
{"host":"material.angular.dev","subdomain_label_pattern":"v[0-9]+","path_prefixes":["/components"]}
```

This allows `material.angular.dev/components` and
`v21.material.angular.dev/components`. The match stays within the host's
registrable domain and applies the same HTTPS and path checks.
| `generated_artifacts[]` | Required `id`; `source_of_truth`, `generator_config`, `output_paths` are repository-path arrays. Describe how outputs are produced; listing an output does not make an absent build artifact available to tools. |
| `verdict_policy` | `blocker_requires_request_changes` and `require_evidence_for_findings` default to true and cannot be disabled. Findings marked `pre_existing` remain visible but are excluded from severity gating unless `block_pre_existing` is true. Defects made worse by the change follow normal severity rules. `blocking_severities` defaults to `["blocker", "major"]` and must be a nonempty subset of those values. `request_changes_severities` is a fallback alias; use the canonical field. `high_risk_tiers` defaults to `["critical", "high"]` and must be a nonempty subset of those values. |
| `publishing` | `allowed_modes` is a nonempty array of `comment`, `review_comment`, or `review_verdict`; parser default is `["review_verdict"]`. Set it explicitly to match the workflow. `allow_approve` defaults to false; policy permission alone does not override other approval safeguards. |
| `exclude` | `paths`, `components`, `lenses`, `recipes` default to empty arrays. Exclusions are deliberate coverage suppression, not a remedy for an overly broad trigger. |

An incomplete high-risk investigation is a coverage limitation, not proof of a
defect. Do not equate `block_when_unresolved` with an automatic finding or a
published changes-requested review.

## Matching and scope

Supported filters are `paths_any`, `component_ids_any`, `risk_flags_any`, and
`file_roles_any`. Values within a group are alternatives (OR); all supplied
groups must match (AND). An explicit empty array cannot match. An empty recipe
`match` matches all reviews, whereas a coverage rule without any filter does not
match. Avoid both when you mean a narrow trigger.

Matching uses aggregate review topology and changed paths: a path filter and a
role filter need not match the same file. Component IDs refer to configured owners or the visible `repository-remainder` fallback. File roles are fixed path heuristics, documented in the
[file-role reference](file-roles.md); arbitrary role strings are not new roles.
Risk flags come from [the deterministic classifier](../pr_reviewer/classifier.py);
check real classification output rather than inventing flag names.
Integrated guidance is then matched against each owner's changed paths and roles;
a match elsewhere in the repository does not require every owner to perform it.

Policy path patterns use Python `fnmatchcase`, not gitignore rules:
case-sensitive, `*` can match slashes, `?` matches one character, and brackets
define character classes. There is no special zero-directory `**/` behavior.
For example, `**/pom.xml` does not match root `pom.xml`; list both when needed.
Negated gitignore patterns do not work; use explicit exclusions.

`seed_paths` suggest where to begin and `related_paths` identify useful supporting
code. Neither independently triggers a recipe or grants external access.
Avoid huge seed lists: point to the contract, relevant implementation/caller,
and focused tests.

## Recipes, required coverage, and cost

| Execution | Meaning | When to choose |
| --- | --- | --- |
| `integrated` | Adds objectives, invariants, and evidence guidance to affected owner work. | Default for contracts, state transitions, and tests. |
| `independent` | Requires independent verification and preserves an independent assignment boundary. | A narrow critical boundary warrants additional independent scrutiny; expect overlap and extra cost. |

These are scheduling constraints, not unlimited budgets or guarantees of
completion. Many independent recipes can consume capacity before
ordinary changed-code investigation.

One initial assignment owns each affected component's changed paths. A group assessment
names assessed paths and remaining gaps; a read or a covered status alone does not
complete the whole inventory. Unassessed paths and unresolved behavior remain
schedulable. `expected_evidence` is guidance; explicit `evidence_requirements`
are checked within the question rather than creating one job per category.
Failed tests do not automatically raise an assignment's scheduling priority.

There is no initial planner model call. Specialists can request one-level subset
delegation using `request_delegation`. The controller admits only feasible owned
work while leaving substantive work with the parent; accepted work is queued
with other leads, not guaranteed immediate execution. Children cannot delegate.
Unscheduled owners/delegations remain incomplete. The negotiator schedules gaps
and useful continuations within the existing shared limits, not a fixed round count.

A matching coverage rule can **force** its required recipe even if the recipe's
own `match` would not select it. Keep their triggers consistent. For example,
forcing a delivery recipe for every `backend/**` edit also forces it for backend
documentation. Use known messaging paths or a justified additional
`file_roles_any: ["messaging"]` filter instead.

Write invariants that can be checked for the matched change: “retry cannot repeat
the same persistent side effect,” not “the whole backend is correct.” Do not
require generated output when only generator inputs are available. Prefer
conditional requirements over long unconditional `expected_evidence` lists.
Use `record_unknown` where incomplete coverage should be recorded without imposing
blocking coverage requirements; do not lower a real security requirement merely
to make a run green.

## Validate before a model run

From a checkout of pr-reviewer-action, use its Python environment to parse the
target JSON through the production parser (no model or network needed):

```python
import json
from pathlib import Path
from pr_reviewer.specialist_runtime.policy import parse_review_policy

path = Path("/absolute/path/to/target/.github/ai-review-policy.json")
policy = parse_review_policy(json.loads(path.read_text(encoding="utf-8")))
print(f"Valid v{policy.version}: {len(policy.recipes)} recipes")
```

Both `parse_review_policy` and `load_review_policy` validate v3; the loader rejects a missing policy with quick-start guidance.
Successful parsing does not prove glob applicability, available evidence, or
sensible workload.

Prepare a small applicability table for representative changes: documentation
only, one implementation change, one contract change, one workflow change, and
one unrelated component. Record expected matching recipes, forced recipes, and
required evidence. Check positive **and negative** cases. For exact automated
checks, use the existing [coverage tests](../tests/test_specialist_runtime_coverage.py)
as examples. Then run `specialists_evaluate` on a small representative PR and
inspect the artifact/Action summary for assignments, obligations, suppression,
test reports, and tool availability. That mode still consumes model calls but
does not publish.

## Brief for a configuration-generating agent

Copy this with the repository path and action revision you intend to use:

> Inspect this repository and generate or update its version-3 AI review policy.
> Read the pinned review action's policy-authoring guide and file-role reference;
> do not infer schema fields or role meanings from their names.
> Preserve existing user changes. Identify actual components, contracts, test
> locations, generators, and build/deployment boundaries. Use a small number of
> targeted integrated recipes and conditional evidence. Model owners by repository responsibilities, not language; declare shared contract boundaries separately.
> Explain why every mandatory coverage rule and independent recipe is
> needed. Check that forcing rules do not broaden a recipe unintentionally.
> Do not require unavailable generated output or assume every test can run.
> Propose narrow official-source permissions separately; never grant broad
> website/repository access silently. Keep workflow inputs and repository
> guidance separate from policy and do not reproduce runtime model schemas.
> Validate the JSON with the action's production parser and check representative
> positive/negative applicability cases. Deliver the policy changes, necessary
> workflow/rules changes, rationale, unresolved assumptions, and validation
> results. Do not commit or push unless requested.

## Complete version-3 policy example

This JSON uses only fields accepted by the version-3 parser. Every populated
recipe `match` group must match; values within a group are alternatives. The
recipes show ordinary `integrated` guidance and explicit `independent` verification.

```json
{
  "version": 3,
  "components": [
    {
      "id": "api",
      "paths": ["services/api/**", "openapi/**"],
      "responsibilities": ["HTTP API and schema"],
      "related_components": ["worker"],
      "contracts": ["OpenAPI request and response compatibility"],
      "invariants": ["authenticated callers cannot cross tenant boundaries"]
    },
    {
      "id": "worker",
      "paths": ["services/worker/**"],
      "responsibilities": ["asynchronous delivery"],
      "related_components": ["api"],
      "contracts": ["durable event payloads"],
      "invariants": ["retries do not create duplicate effects"]
    }
  ],
  "recipes": [
    {
      "id": "api-coverage",
      "title": "API compatibility coverage",
      "objective": "Trace schema, authorization, and consumer compatibility.",
      "execution": "integrated",
      "match": {"component_ids_any": ["api"]},
      "lenses": ["authorization", "backward-compatibility"],
      "seed_paths": ["services/api/**"],
      "related_paths": ["openapi/**", "tests/api/**"],
      "invariants": ["tenant boundary is preserved"],
      "expected_evidence": ["changed endpoint and contract tests"],
      "priority": "high"
    },
    {
      "id": "generated-client",
      "title": "Generated client integrity",
      "objective": "Verify the generator inputs and committed generated output agree.",
      "execution": "integrated",
      "match": {"paths_any": ["openapi/**", "clients/generated/**"]},
      "lenses": ["generated-artifact"],
      "seed_paths": ["openapi/openapi.yaml"],
      "related_paths": ["clients/generated/**", "scripts/generate-client.sh"],
      "invariants": ["generated client follows the OpenAPI source"],
      "expected_evidence": ["source specification and generated diff"],
      "priority": "normal"
    },
    {
      "id": "worker-delivery",
      "title": "Worker delivery independence",
      "objective": "Independently examine retry and acknowledgement behavior.",
      "execution": "independent",
      "match": {"component_ids_any": ["worker"]},
      "lenses": ["retry", "idempotency"],
      "seed_paths": ["services/worker/**"],
      "related_paths": ["tests/worker/**"],
      "invariants": ["retries do not create duplicate effects"],
      "expected_evidence": ["failure path and worker tests"],
      "priority": "high"
    }
  ],
  "coverage_rules": [
    {"id": "auth-risk", "risk_flags_any": ["auth_changes"], "required_recipe_ids": ["api-coverage"]}
  ],
  "sources": [
    {
      "host": "platform.openai.com",
      "include_subdomains": false,
      "path_prefixes": ["/docs"],
      "classification": "official-documentation",
      "max_age_hours": 720,
      "schemes": ["https"]
    },
    {
      "host": "docs.python.org",
      "include_subdomains": false,
      "path_prefixes": ["/3"],
      "classification": "official-documentation",
      "schemes": ["https"]
    }
  ],
  "generated_artifacts": [
    {
      "id": "openapi-client",
      "source_of_truth": ["openapi/openapi.yaml"],
      "generator_config": ["scripts/generate-client.sh"],
      "output_paths": ["clients/generated/**"]
    }
  ],
  "verdict_policy": {
    "blocker_requires_request_changes": true,
    "require_evidence_for_findings": true
  },
  "publishing": {
    "allowed_modes": ["review_comment"],
    "allow_approve": false
  },
  "exclude": {"paths": ["vendor/**"], "components": [], "lenses": [], "recipes": []}
}
```

The official-documentation rules above are examples, not a broad web permit.
Use concrete lowercase DNS hosts, HTTPS only, and narrow path prefixes. Keep
policy changes in the PR diff so a reviewer can audit them before a manual
re-review label is applied.

### Authorize external GitHub repositories separately

The review policy `sources` list controls ordinary HTTPS discovery and fetches;
it does not authorize GitHub repository tools. `gh_api` defaults to metadata for
the repository under review. If a changed workflow pins an action or other
dependency from another repository, explicitly list only the reviewed remote
repositories:

```yaml
tool_allowed_gh_api_repos: "125m125/pr-reviewer-action"
```

Do not use `*` unless unrestricted repository metadata access is an intentional
trust decision. A specifically named repository entry permits safe read-only
metadata through `gh_api` and UTF-8 source text through `read_remote_file`;
the wildcard never grants source-text access. The latter accepts a branch, tag,
or immutable commit SHA, rejects the repository currently under review, and rejects
binary content. Generic `gh_api` rejects repository-content and Git-blob
endpoints so base64 payloads never enter the model as accidental source text.
Remote text retrieval uses raw GitHub content after checking metadata size;
files over 8 MiB are rejected before content download, with a transfer cap as
a second guard. This limit is separate from model-context/excerpt limits and
cannot be bypassed with pagination. There is no base64 fallback.
Use `read_file` or `read_pr_diff` for the current repository. Response byte caps,
deadlines, and session tool-call budgets remain enforced. Granting an entry does
not preload that repository, its history, or its full diff into model context.

When a specialist requests a repository that is not listed, the runtime does not
fetch it. Instead it records a typed repository-access request containing the
repository, exact API endpoint and revision when available, related obligation,
controller-derived purpose, optional bounded specialist context, and the denial
reason. The sticky handoff shows only the number of open requests; the detailed
request lives in the structured artifact and, for review publishing modes, a
resolvable general note. A human can then review the repository/authors and add
the narrow allowlist entry on the current branch before manually rerunning the
review.

### Search results and retrieval

Every approved search result advertises `web_fetch_search_result(result_id)`.
Safe results missing authorization also receive an ID, with `fetch_allowed=false`.
Selecting one materially necessary authoritative result records an access request
without fetching its content. IDs never grant access; unsafe or unsupported
resources instead report `fetch_method=unavailable` and have no retrieval ID.
Safe URLs, repository names, resource identifiers and file revisions remain
visible for orientation, not as alternative retrieval instructions. Opaque URLs
remain hidden. Search snippets are discovery metadata, not proof.

The controller chooses the authorized website or GitHub repository reader and
rechecks permission when retrieving. Website rules do not grant repository
permission, and repository permission does not enable generic web fetch. A
configured search endpoint plus repository access can enable search even without
website rules. Fork restrictions still apply. Approval means retrieval may be
attempted; it does not establish that a resource exists or that the token can
access it. A 404 is not an allowlist denial.

Repository routing supports public GitHub repository roots, issue/PR details,
full-SHA commits, release listings and tags, supported issue/review-comment anchors, and source
files. API equivalents and immutable raw-file links are supported. File line
anchors select the requested range (at most 400 lines); unknown anchors and
query semantics are rejected rather than silently ignored. Nested URL path
escapes and commit-history URLs are also unsupported. Symbolic `blob`/raw URLs
have ambiguous ref/path boundaries and are not guessed: use the direct
`read_remote_file` tool with separate `repository`, `ref`, and `path` fields,
or a contents API URL with an explicit `?ref=`. Public GitHub URLs never route
to a Forgejo repository with the same name; ordinary web retrieval requires its
own explicit source rule.

Symbolic file revisions resolve only on retrieval, not during search. Successful
resolutions are cached per session/repository/ref, and all file reads use the
resolved immutable SHA. Results include `requested_ref` and `resolved_sha`; use
the latter for subsequent pages or files of that version. For a dependency
pinned to `v2.4.1` when search found `main`, directly request that tag instead.
New targets receive independent authorization; result-ID calls cannot override
the URL, repository, path, endpoint, or revision.

## Make evidence requirements conditional

`expected_evidence` remains supported, but every entry is unconditional once its
recipe runs. Use it only when every matched change genuinely requires every
listed category. For broad components or risk rules, prefer
`evidence_requirements`:

```json
{
  "id": "runtime-delivery",
  "title": "Runtime delivery",
  "objective": "Trace changed build and delivery behavior.",
  "execution": "integrated",
  "match": {"component_ids_any": ["review-infrastructure"]},
  "evidence_requirements": [
    {
      "id": "workflow",
      "category": "workflow or deployment",
      "when": {"paths_any": [".github/workflows/**", "ci/**"]},
      "mode": "required"
    },
    {
      "id": "build-manifest",
      "category": "build manifest",
      "when": {
        "paths_any": [
          "pom.xml", "**/pom.xml", "package.json", "**/package.json",
          "build.gradle", "**/build.gradle", "build.gradle.kts",
          "**/build.gradle.kts"
        ]
      },
      "seed_paths": ["pom.xml", "**/pom.xml", "package.json", "**/package.json"],
      "mode": "required"
    },
    {
      "id": "artifact-proof",
      "category": "generated output",
      "when": {"file_roles_any": ["generated"]},
      "mode": "optional"
    }
  ]
}
```

Every populated `when` group must match; values within one group use `any`
semantics. The permanent [file-role reference](file-roles.md) documents all
`file_roles_any` values, exact detection rules, and limitations.
A coverage rule may force the recipe and raise its risk tier, but it
does not bypass a requirement's `when`. Modes are `required`, `optional`, and
`one_of:<group>`; one matching evidence category satisfies a `one_of` group.

For source-backed requirements, `category` can be a human-readable label such
as `workflow or deployment`. The controller checks cited, eligible retained
source reads against the requirement's `seed_paths`/`related_paths`; when those
are absent, recognizable file-role labels use changed paths of that role
(`workflow` maps to `deployment`, `tests` to `test`, `generated output` to
`generated`; `or` combines alternatives). Reading an unrelated file does not
satisfy it. For other custom labels, supply explicit source paths. `when` only
activates the requirement; it does not turn implementation code into test
evidence. Requirements without source selectors continue to use retained
evidence categories (for example `test-result`).
Prefer explicit requirement-level selectors for repository-specific layouts;
recipe-level hints do not select evidence for an individual requirement. For
example, an Ansible folder with a project-name prefix need not classify as
`deployment`, so select its sources explicitly:

```json
{
  "id": "delivery-source",
  "category": "workflow or deployment",
  "when": {"paths_any": ["ci/**", ".github/workflows/**", "movieHRdb-ansible/**"]},
  "seed_paths": ["ci/**", ".github/workflows/**", "movieHRdb-ansible/**"],
  "mode": "required"
}
```

When a human-readable label containing whitespace has no explicit or inferred
source selectors, unmet coverage reports `Policy configuration blocked` instead
of repeatedly requesting more collection. Coverage remains incomplete until the
policy is corrected. Optional requirements remain optional; a `one_of` group
still accepts another satisfiable alternative. Exact retained-evidence categories
such as `test-result` keep their category-based behavior.
This checks evidence availability, not the truth of the specialist's conclusion.
