# Migrate to the specialist session runtime

This guide is a self-contained handoff for a repository moving from a single
AI review or a version-1/2 policy to the version-3 component-owned specialist
session runtime. Older policies require explicit migration; there is no legacy
runtime fallback. A policy file is required. Start with the tested
[one-owner quick start](../review-policy-authoring.md#quick-start-one-owner). It applies to OpenAI-compatible endpoints as well as hosted
models. Start with `review_strategy: specialists_evaluate` to inspect the
outputs without publishing; switch to `specialists` once the policy and
provider capacity are understood.

## What changes

Checkpoint output uses available provider-context headroom: approximately two
thirds for the initial checkpoint and one third reserved for a repair, after
instruction and safety overhead. The caps are twice the configured specialist
response-token limit initially and that limit for repair (for example, 16384
and 8192 with an 8192 response limit). Repair admission is recalculated after
the failed response; lifetime budgets and emergency admission still apply.
This does not delay context-pressure checkpoints. Stream diagnostics now use
`incomplete` when the provider stream has no finish reason; that is not proof
of output-token exhaustion.
During exploration, reasoning-only responses marked `length`, `max_tokens`,
`max_output_tokens`, or `incomplete` can receive one continuation without a new
user message. Retained reasoning stays in the assistant history. Context,
no-progress, and lifetime limits still apply; repeated interruption falls back
to checkpoint recovery. Partial content and tool calls retain their existing
validation paths.

- A specialist is now a continuous, bounded session. It retains only the
  review state needed across planning, investigation, bounded follow-up, and
  finalization instead of restarting an unrelated whole-PR review.
- Near the provider context limit, the runtime requests a compact working-memory
  checkpoint and then resumes the same specialist. Tool access is disabled for
  checkpoint and repair turns. It is explicitly re-enabled for exploration.
  Model checkpoints carry working memory and candidate deltas; controller-owned
  coverage and evidence metadata remain authoritative and are not repeated by
  the model.
- Specialists retain concrete defects immediately with `report_candidate` and
  receive short session-local handles (`C1`, `C2`, ...). If later evidence
  disproves a candidate, they use `withdraw_candidate` with the handle and a
  reason. Submission runs a cheap proof preflight; malformed proof is rejected
  immediately with the failed predicate, bounded `repair_hints`, acceptable
  retained evidence IDs/source paths, and a retained lead so the specialist can
  retry while the evidence is still in context. Candidate proof is supplied as
  the structured `consequence_support` object advertised by the tool schema;
  `affected_consumer` selects producer and consumer evidence IDs and lets the
  controller derive canonical paths. Do not add the removed free-form
  `confidence_rationale` input or ask repository
  prompts to invent candidate IDs or repeat full candidate objects in every
  checkpoint.
- Every obligation-resolution proposal also carries a small defect assessment:
  `none_observed`, up to three independently validated `candidate_drafts`, or a
  concrete `needs_followup` lead. This keeps defect recognition next to the
  evidence instead of relying on a late whole-session recall pass. Surviving
  leads are retained through compaction and receive at most one bounded,
  tools-disabled synthesis turn during finalization. Rejected synthesis drafts
  receive one focused tools-disabled repair turn, and both admission attempts
  and their rejection reasons are recorded in the structured artifact.
- `proposed_next_actions` in a checkpoint are temporary working memory for that
  same specialist after compaction. They expire when the controller stops or
  reschedules the session and never become scheduler authority or human-handoff
  prose. For a concrete suspicion outside the current assignment, specialists
  instead use `report_investigation_lead` with retained evidence, affected
  paths, a next investigation step, and the required repository/test/web
  capability. The controller deduplicates and routes the resulting `L#` target;
  an assigned specialist must explicitly produce a candidate, resolve it as no
  issue, or mark it blocked.
- One deterministic assignment owns each affected component's changed behavior;
  integrated recipes add objectives/invariants, and only explicit independent
  reviews intentionally overlap. Related files and generic risks are hints, not
  separate closure jobs. Unmatched files enter a visible repository remainder.
- Group assessments name `assessed_paths` and remaining omissions or behavioral
  gaps. Unread/unassessed scope stays incomplete and schedulable. Local boundary
  checks can finish before the whole component; a fresh bounded evaluator compares
  actual retained source excerpts from participants before supporting a combined
  contract question. Failed comparison preserves local assessments and can create
  targeted leads, never automatic findings.
- Specialists may request one-level delegation of a concrete owned subset.
  Accepted requests join the lead queue; the parent retains substantive work.
  Queued or failed work remains incomplete, and children cannot delegate further.
  Evidence, candidate validation, deadline, and lifetime budgets stay shared.
- Configured ownership determines initial assignments. When changed paths fall
  into the repository remainder, a bounded planner can propose path groups and
  evidence questions for that scope. The existing `specialist_planner_model`,
  `specialist_planner_max_tokens`, and `specialist_planner_max_context_bytes`
  configure both the change summarizer and the remainder planner.
- Web access is controlled by the validated policy's `sources` rules. A changed
  policy or allowlist is not trusted until validation succeeds; an invalid
  policy produces a constrained/degraded result rather than broader access.
- The published handoff is deliberately sparse: it gives a human the verdict,
  a behavioral change overview, what the AI reviewed, and useful human focus.
  In native publishing modes this handoff is the review body, with findings in
  attached review threads and access requests in separate managed comments.
  A successful full replacement minimizes older owned reviews and legacy sticky
  handoffs as outdated without erasing their text or resolving open findings.
  Incremental reviews preserve the previous full review. Explicit `comment`
  mode still uses a sticky handoff. Later policy grants prepend an access-granted
  note to the original access request and minimize it as resolved; the historical
  pending wording is preserved, and no successful retrieval is implied.
- Direct budgets bound the whole run, per-session turns, read-only tool calls,
  recovery, concurrency, and the absolute deadline. The artifact records the
  budget and event accounting, policy result, head SHA, and publication state.
- The GitHub Actions job summary, not the PR handoff, reports aggregate
  specialist-tool availability and outcomes (successful, rejected, deferred,
  errored, and retained evidence). A collapsible policy section shows whether
  search was configured and which documentation hosts/GitHub repositories were
  allowlisted. Tool arguments and queries are never included.
- On GitHub, the action automatically discovers bounded same-head artifacts
  named like JUnit/test-results, parses their JUnit XML, and binds the normalized
  cases to the immutable repository/head. A renderer such as
  `dorny/test-reporter` may publish the same XML to GitHub Checks, but the XML
  must also be uploaded with `actions/upload-artifact` for a later manually
  triggered review workflow to retrieve it. `read_test_results` is advertised
  only when at least one case was parsed. Custom CI can instead supply a
  repository-local normalized JSON manifest with `specialist_test_results_file`.

## Migration inputs

The table is intentionally machine-readable: its defaults must match
[`action.yml`](../../action.yml). “Large multilingual” means a repository with
multiple languages/components and a provider that has been tested at the stated
context window. Keep the recommended sequential baseline until deterministic
replay and provider capacity have been demonstrated.

<!-- specialist-runtime-input-table -->
| Input | Lifecycle | Default | Large multilingual recommendation | Why |
|---|---|---|---|---|
| `review_strategy` | added | `single` | Begin with `specialists_evaluate`, then use `specialists` with `publish_review_comment: "true"` | Evaluate without publishing before enabling the handoff; the strategy alone never publishes. |
| `review_policy_file` | added | `.github/ai-review-policy.json` | Keep the default and commit a version-3 policy | The validated current-head policy selects work and limits sources/publishing. |
| `review_diff_priority_file` | added | `.github/ai-review-diff-priorities.json` | Keep the default; add the file only when project-specific ordering or quotas improve large-diff orientation | Rules only reorder or quota paths already present in the immutable changed-file manifest. Missing or invalid files safely use built-in priorities. |
| `specialist_test_results_file` | added |  | Usually leave empty. On GitHub, the action discovers bounded same-head artifacts whose names contain `junit` or `test-results`. Set an explicit normalized JSON path only for custom CI integration. | Makes actual test outcomes searchable when at least one JUnit case was parsed and provides admissible evidence for behavioral-test claims without allowing arbitrary test execution. |
| `ai_max_tokens` | retained | `8192` | `8192` for the tested local Qwen baseline | Leaves enough room for reasoning-heavy structured roles and checkpoint repair. |
| `specialist_review_deadline_sec` | added | `7200` | `7200` initially; raise only after measured runs need it | This is the absolute run deadline, including finalization and artifact production. |
| `specialist_phase_shares` | added | `{"planning":10,"initial":60,"followup":20,"finalization":10}` | Keep the default before tuning from artifacts | The four percentages must total 100 and prevent one phase consuming the run. |
| `specialist_concurrency` | added | `1` | `1` | Sequential execution is the reproducible baseline; raise only after confirming provider capacity and deterministic replay behavior. |
| `specialist_max_sessions` | added | `8` | `8` | Bounds initial specialist assignments. |
| `specialist_max_followup_sessions` | added | `16` | `2` | Bounds exploration follow-ups. Critic verification has two separate slots. |
| `specialist_max_model_turns_per_session` | added | `64` | `64` | Caps lifetime turns for each logical session, including recovery. |
| `specialist_max_tool_calls_per_session` | added | `128` | `128` | Allows multi-call evidence turns without exhausting tools before the 64-turn lifetime bound; actual calls remain controller-accounted. |
| `specialist_max_total_model_turns` | added | `320` | `320` | Bounds total provider turns across all admitted specialists so raising the session cap does not multiply review cost. |
| `specialist_max_total_tool_calls` | added | `640` | `640` | Bounds total repository calls while preserving the recommended two-tool-calls-per-model-turn ratio. |
| `specialist_remediator_max_evidence_chars` | added | `32000` | `32000` | Bounds cited evidence supplied to each accepted-finding remediation request; increase when remediation needs more source context, independently of the validation diff budget. |
| `specialist_max_recoveries_per_session` | added | `1` | `1` | Allows one bounded reconstruction without endless retrying. |
| `specialist_config_file` | deprecated | `.github/ai-review-specialists.json` | Remove after explicit v3 migration | Not a runtime fallback; `review_policy_file` is required. |
| `specialist_max_initial_passes` | deprecated | `6` | Replace with `specialist_max_sessions: "8"` | Legacy alias, not the current session limit. |
| `specialist_max_followup_passes` | deprecated | `16` | Replace with `specialist_max_followup_sessions: "2"` to preserve the old limit | Legacy alias for exploration follow-ups. |
| `specialist_max_tool_calls_per_pass` | deprecated | `128` | Replace with `specialist_max_tool_calls_per_session: "128"` | Legacy alias; the new limit is lifetime-per-session. |
| `specialist_tool_mode` | retained | `native_loop` | `native_loop` | Uses durable read-only specialist sessions; `packet` is deprecated. |
| `specialist_planner_max_tool_calls` | deprecated | `2` | Remove it; use `specialist_max_tool_calls_per_session` for evidence gathering | No initial assignment-planner call runs; this compatibility input is a no-op. |
| `specialist_planner_max_tokens` | retained | `2048` | `8192` for reasoning-heavy local models | The smaller default is suitable for concise hosted models; Qwen may otherwise spend the response entirely on reasoning before emitting JSON. |
| `specialist_planner_model` | retained |  | Leave blank to inherit `ai_model` initially | Selects the change-summarizer model, not an assignment planner. |
| `specialist_model` | retained |  | Leave blank to inherit `ai_model` initially | A separate worker model is optional after the baseline is stable. |
| `specialist_critic_model` | retained |  | Leave blank to inherit `specialist_model`, then `ai_model` | Avoids introducing a second provider variable during migration. |
| `specialist_aggregator_model` | retained |  | Leave blank to inherit `ai_model` | Candidate ranking is bounded; tune only from artifacts. |
| `specialist_pass_timeout_sec` | retained | `600` | `600` | Bounds an individual model request within the global deadline. |
| `specialist_max_tokens` | retained | `4096` | `8192` for the tested local Qwen baseline | Provides room for bounded structured checkpoints and repairs without changing the lifetime turn limit. |
| `specialist_recovery_max_tokens` | retained | `2048` | `2048` | Bounds the first reconstructed specialist model turn after a recovery. |
| `specialist_delegated_summary_max_tokens` | added |  | Leave blank initially (derives `2 × specialist_max_tokens`) | Lets a one-shot, tools-disabled side-question summarizer reason over a large source; its one repair receives half the derived/configured allowance. |
| `specialist_delegated_summary_max_source_bytes` | added |  | Leave blank initially | Shared across all sources in a delegated summary, not per source. Derives a cap from the real context window after prompt, initial response, repair, and safety reserves; set only when provider measurements justify a tighter ceiling. |
| `specialist_max_conversation_tokens` | retained | `96000` | `60000` for a 75000-token local window | Keeps ordinary transcript pressure below the provider window while preserving checkpoint/output headroom. |
| `specialist_temperature` | retained | `0.0` | `0.0` | Keeps exploration deterministic while replay behavior is established. |
| `model_context_tokens` | retained |  | Set the provider's actual served window; use `75000` for the tested local Qwen configuration | Derives corpus/diff and admission budgets from the real context window. Never copy a model's advertised maximum when the server is configured lower. |
| `specialist_structured_chat_template_kwargs` | added |  | `{"enable_thinking":false}` for llama.cpp-compatible Qwen servers; otherwise leave blank | Applies provider-specific chat-template options only to no-tool structured roles so exploration can retain reasoning while checkpoints spend their output on JSON. Providers that reject unknown request fields must leave it empty. |
| `specialist_checkpoint_reasoning_budget_tokens` | added |  | `256` only for an endpoint verified to enforce `thinking_budget_tokens`, such as the tested ik_llama setup | First eligible checkpoint retains tool schemas and exploration thinking settings for cache reuse, but tool execution remains prohibited. Context admission includes retained schemas and repair reserves; tight-context/emergency requests and repairs use the existing strict no-tool, thinking-disabled settings. This does not cap exploration reasoning. Unknown fields may be silently ignored by other servers, so do not enable without checking enforcement. |
| `system_prompt_file` | retained |  | `.github/ai-review-prompt.md` | Stores repository conventions alongside the code being reviewed. |
| `system_prompt_mode` | changed | `replace` | `append` | Preserves the action-owned specialist protocol and appends repository conventions. |
| `specialist_stream_watchdog` | retained | `true` | `true` | Stops repeated streamed blocks and permits one compact recovery. |
| `specialist_max_truncation_continuations` | deprecated | `2` | Remove it | Durable sessions do not issue truncation-continuation turns; they checkpoint and preserve bounded unknowns instead. |
| `specialist_planner_max_context_bytes` | retained | `` | `60000` | Optional ceiling for the initial summary and remainder planner. Empty uses the model context budget. |
| `specialist_packet_max_bytes` | deprecated | `90000` | Remove it | Packet mode has been removed; durable sessions ignore this compatibility input and warn when it is customized. |
| `publish_review_comment` | retained | `false` | `"true"` when publishing | Enables managed publication for the selected publish mode. |
| `publish_mode` | changed |  | `review_comment` | The empty default is an omission sentinel: `single` resolves to `comment`; specialist strategies resolve to `review_comment`. An explicit `comment` remains authoritative and stays a sticky comment. |
| `inline_findings` | retained | `false` | Keep `false` until line-anchor noise is acceptable | Detailed notes remain the primary evidence surface. |
<!-- /specialist-runtime-input-table -->

The `publish_mode` default is intentionally empty, not `comment`. Do not copy an
older static `comment` default into a specialist workflow: omission means
`review_comment` for `specialists` and `specialists_evaluate`; writing
`publish_mode: comment` deliberately requests the sticky-comment behavior.

### CI test-results manifest

The optional file is JSON and must be bound to the reviewed head. It may contain
either a top-level `tests` array or named `reports`:

```json
{
  "repository": "owner/repository",
  "head_sha": "<40-to-64-hex-head-sha>",
  "reports": [{
    "name": "pytest",
    "workflow": "validate",
    "job": "tests",
    "tests": [{
      "name": "tests.test_notes::test_request_changes",
      "status": "failed",
      "file": "tests/test_notes.py",
      "line": 12,
      "message": "expected REQUEST_CHANGES"
    }]
  }]
}
```

Have the validation workflow write this normalized file (or convert its JUnit
output before the review job) and pass its repository-relative path as the
input. A specialist can then call `read_test_results` with `name_contains` or
`name_regex`, optionally filtering by status and exact `report` name. Use `offset`
and the returned `next_offset` to retrieve further matching cases. Source inspection alone is never
treated as a test execution result.

Failed and errored cases now receive explicit triage after initial planning.
The controller groups them by configured component when a test-file path matches,
otherwise by report, and selects one existing specialist using path/component
overlap, test-review responsibility, then load and a stable ID tie-break. This
does not add specialists or expand repository access boundaries. Scheduling is
bounded to eight groups, with excess groups combined rather than discarded.
Triage distinguishes PR-related failures from unrelated, environmental/flaky, or
unexplained failures; a failed test alone is not a finding. Unresolved triage is
recorded as unknown, not automatically made a blocking defect. No configuration
migration is required; component paths improve ownership when report metadata
includes reliable repository test-file paths.

## Version-1/2 to version-3 mapping

Migrate `.github/ai-review-specialists.json` or the existing policy into
`.github/ai-review-policy.json` before starting the new runtime. Merely changing
the version number is insufficient. Validate with the production parser and
inspect representative ownership/activation cases without an LLM first.
Recipe `execution` now distinguishes integrated guidance from independent verification.

| Old property or behavior | Replacement / recommendation | Why |
|---|---|---|
| `version: 1` or `version: 2` | Set `version: 3` after the changes below. Missing and old policies fail before model calls. | No silent reinterpretation or legacy runtime. |
| `components` | Keep IDs and responsibilities; make paths define actual review owners, not languages or every API schema. | One initial owner per changed component; same-language services remain distinct. |
| Overlapping component paths | Prefer non-overlap; otherwise list all overlapping IDs in `ownership_precedence`, first wins. | Changed files must have one ordinary owner. |
| Shared API/schema components | Declare `boundaries` with `contract_paths`, `participants`, `contract_change_owner`, `objective`, and optional `endpoint_paths`. Keep an actual database/migration owner where appropriate. | Contract-only work has an owner without speculative all-pairs investigations. |
| `recipes` with `execution: coverage` or `dedicated` | Choose `execution: integrated` normally; use `independent` only for deliberate corroboration. | Focus comes from owner work and informed subset delegation, not one extra session per recipe. |
| `expected_evidence` | Suggested evidence only. Move genuinely mandatory proof to conditional `evidence_requirements`. | Avoid one obligation per evidence category without weakening explicit requirements. |
| `match` | Preserve filters carefully. Every populated match group must match; values within a group use `any` semantics. | No broadening from AND to OR; recipes and forcing rules must agree. |
| `coverage_rules` | Retain narrow mandatory triggers and risk tiers. | Important questions stay mandatory, but within owner work. |
| `exclude` | Keep deliberate path/component/lens/recipe exclusions. | Exclusions suppress review work, not security or publishing guards. |
| `generated_artifacts` | Keep `source_of_truth`, `generator_config`, `output_paths`. | These describe available generation evidence, not mandatory absent outputs. |
| Initial planner configuration | Planner model, token, and context inputs bound the change summarizer and remainder planner. The planner gets bounded excerpts from unowned changes and metadata for known components. | Configured ownership stays deterministic. The remainder planner can propose path groups, evidence questions, and advisory component suggestions. |
| Session/turn/tool/deadline configuration | Keep existing measured settings initially; evaluator and delegation use these limits too. | No new budget knobs or free child/evaluator allowance. |
| `sources`, API repository allowlists, verdict and publishing policy | Preserve unchanged unless a separate access/publishing change is intended. | Ownership and hints never grant read or publication authority. |

See the [complete examples and exact matcher semantics](../review-policy-authoring.md),
including a parser-tested movieHRdb-style policy. For downstream agents, deliver
the updated policy, any obsolete prompt instructions removed, validation results,
and remaining unmapped paths. Do not edit credentials or widen source permissions
as part of migration.

When the policy migration itself is in the PR, an automatic run does not trust
new current-branch ownership or source permissions. After inspecting the policy,
use the maintainer-only `ai-review` label (or a manual workflow dispatch) to
authorize a review with it. Until migration is merged, an older base policy may
still produce an explicit migration warning; it must not silently grant access.

## Repository file checklist

Create or review these files in the consuming repository before enabling
`review_strategy: specialists`:

1. `.github/workflows/ai-review.yml`: use a reviewed immutable action pin. The
   tested local baseline below pins
   `125m125/pr-reviewer-action@9091b940f9f64081dcf64070b71f2a3552e36318`.
   Grant `contents: read`
   and `pull-requests: write` for `review_comment`; native modes need the same
   PR-write permission. Check out the PR head with `fetch-depth: 0`.
2. `.github/ai-review-rules.md`: repository-visible standards and constraints.
   It is suitable for conventions, but does not grant web access or replace the
   version-3 policy.
3. `.github/ai-review-specialists.json`: obsolete; translate its components and
   recipes into the required v3 policy, then remove this old file. It is not a
   runtime fallback. Fresh version-3 adopters should not create this file.
4. `.github/ai-review-policy.json`: the version-3 current-head policy. It owns
   component/recipe obligations, allowed documentation sources, generated
   artifacts, and any narrowing publishing/risk policy.
5. `.github/ai-review-prompt.md`: concise repository addendum. Set
   `system_prompt_file` to this path and `system_prompt_mode: append`; do not
   copy the bundled specialist protocol into it.
   Do not redefine checkpoint JSON, candidate IDs, or summarizer schemas here;
   those are action-owned protocols. Repository guidance should describe
   project behavior, trust boundaries, and practical review priorities.
6. `.github/ai-review-diff-priorities.json`: optional project-specific ordering
   for large diffs. Omit it for a small initial test and use built-in ordering,
   or add narrow glob rules when documentation, contracts, configuration, or
   language-specific entry points should be read before normal source. It never
   expands the changed-file boundary.

Example optional priority file:

```json
{
  "rules": [
    {"glob": "docs/**/*.md", "priority": 5, "max_bytes": 40000},
    {"glob": "src/**/*.py", "priority": 15},
    {"glob": "**/*_generated.*", "priority": 90, "max_bytes": 8000}
  ]
}
```

Lower numbers are selected first. Replace the example source glob with the
project's actual source roots. Do not add lockfiles merely to mention them: the
built-in rules already place common lockfiles after normal files.

### Manual re-review safety

The `ai-review` label triggers a human-initiated review. Before applying it,
inspect the PR's changed `.github/ai-review-policy.json` and its `sources`
allowlist (and any linked rules/prompt changes). Current-head policy is
authoritative only after validation; humans must not use a label to bless an
unreviewed policy or source rule change.

## Workflow conversion

### Before: single OpenAI-compatible review

```yaml
name: AI PR Review
on:
  pull_request:
    types: [opened, reopened, synchronize, ready_for_review]

permissions:
  actions: read
  contents: read
  pull-requests: write

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}
      - uses: misospace/pr-reviewer-action@v1
        with:
          github_token: ${{ secrets.GITHUB_TOKEN }}
          ai_base_url: https://api.openai.com/v1
          ai_model: gpt-4.1-mini
          ai_api_key: ${{ secrets.OPENAI_API_KEY }}
          publish_review_comment: "true"
          publish_mode: comment
```

### After: local-Qwen workflow baseline

```yaml
name: AI PR Review
on:
  pull_request:
    # A maintainer explicitly requests a review with the ai-review label.
    types: [labeled]

permissions:
  contents: read
  pull-requests: write

jobs:
  review:
    if: >-
      github.event.label.name == 'ai-review' &&
      github.event.pull_request.draft == false &&
      github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}
      - uses: 125m125/pr-reviewer-action@9091b940f9f64081dcf64070b71f2a3552e36318
        with:
          github_token: ${{ secrets.GITHUB_TOKEN }}
          ai_base_url: ${{ vars.LM_STUDIO_BASE_URL }}
          ai_api_format: openai
          ai_model: qwen/qwen3.6-35b-a3b
          ai_api_key: ${{ secrets.LM_STUDIO_API_KEY }}
          ai_response_format: json_schema
          ai_reasoning_effort: ""
          ai_verdict_reasoning_effort: none
          ai_stream: "true"
          ai_max_tokens: "8192"
          ai_request_timeout_sec: "1200"

          # First run without publishing; switch to specialists after inspecting
          # the structured artifact and model-server logs.
          review_strategy: specialists_evaluate
          review_policy_file: .github/ai-review-policy.json
          review_diff_priority_file: .github/ai-review-diff-priorities.json
          standards_file: .github/ai-review-rules.md
          system_prompt_file: .github/ai-review-prompt.md
          system_prompt_mode: append
          review_scope: full
          model_context_tokens: "75000"
          specialist_review_deadline_sec: "7200"
          specialist_concurrency: "1"
          specialist_max_sessions: "12"
          specialist_max_followup_sessions: "2"
          specialist_max_model_turns_per_session: "64"
          specialist_max_tool_calls_per_session: "128"
          specialist_max_total_model_turns: "320"
          specialist_max_total_tool_calls: "640"
          specialist_remediator_max_evidence_chars: "32000"
          specialist_max_recoveries_per_session: "1"
          specialist_planner_max_tokens: "8192"
          specialist_max_tokens: "8192"
          specialist_pass_timeout_sec: "1200"
          specialist_recovery_max_tokens: "4096"
          specialist_max_conversation_tokens: "60000"
          specialist_structured_chat_template_kwargs: '{"enable_thinking":false}'
          # Optional, only after verifying this endpoint enforces the budget:
          # specialist_checkpoint_reasoning_budget_tokens: "256"
          publish_review_comment: "false"
          publish_mode: review_comment
```

The `75000` context value is the served window of the tested local Qwen setup,
not a universal constant. Replace it with the other provider's real configured
window. After a successful evaluation, change `review_strategy` to `specialists`
and `publish_review_comment` to `"true"`. Raise `specialist_concurrency` only
after confirming provider capacity and deterministic replay behavior.

For large reviews, `specialist_max_sessions: "12"` is a focus ceiling, not a
budget multiplier. The controller groups compatible atomic obligations into
bounded review families and distributes the shared 320-turn/640-tool-call lease
by risk. Keep tool calls above model turns because one native model response can
request multiple related reads. Lower the global pair together when review time
must be reduced; do not reduce only the tool lease or specialists may lose their
main continuation signal.

Specialists can batch up to eight related changed paths with
`read_pr_diff(paths=[...])`; the old single `path` form remains valid. Each path
is retained as separate evidence under one shared response cap. Compacted
evidence recovery now requires an exact controller-provided `target` plus one of
`candidate_support`, `obligation_resolution`, or `contradiction_check`. It is
not a general evidence browsing tool, and repeating the same recovery without a
candidate or obligation state change is rejected as no progress.

Repository source redaction preserves dynamic expressions such as
`{api_token}`, `$TOKEN`, `${TOKEN}`, and `%TOKEN%`. Literal credentials are
still replaced with `[REDACTED_VALUE]`, and artifact metadata labels that as a
controller-applied source redaction rather than application behavior.

## Downstream adaptation checklist

Change these repository-specific values:

1. Select a runner that can reach the configured LM Studio endpoint, and map
   `LM_STUDIO_BASE_URL` and `LM_STUDIO_API_KEY` to that project's trusted
   repository variables/secrets.
2. Replace `model_context_tokens` only when the served model/window differs.
   Use the server's configured value, not the model card maximum.
3. Rewrite `.github/ai-review-policy.json` components, relationships, recipes,
   generated artifacts, and official-documentation `sources` for the project.
   Unknown authors or domains require human review before allowlisting.
4. Rewrite `.github/ai-review-rules.md` and `.github/ai-review-prompt.md` with
   the project's architecture, generated-code boundaries, tests, and review
   priorities. Keep the prompt short and repository-specific.
5. Either omit `.github/ai-review-diff-priorities.json` for the first small PR,
   or replace its example globs with real documentation, configuration, build,
   schema, test, source, generated, and lockfile paths.

Keep these values initially:

- the immutable action SHA, `system_prompt_mode: append`, `review_scope: full`,
  sequential specialist execution, 64 lifetime turns, 128 lifetime tool calls,
  one recovery, and the 8,192-token local-Qwen output ceilings;
- `specialists_evaluate` plus disabled publication for the first run, followed
  by artifact/log inspection before enabling `specialists` publication;
- the manual `ai-review` label gate, current-branch policy review, read-only
  `contents` permission, narrowly scoped `pull-requests: write`, and fork
  exclusion until the trust boundaries have been reviewed for that project.

Do not copy `.github/ai-review-specialists.json` into a fresh version-3 project,
do not broaden source hosts merely because search returned them, and do not
replace the bundled specialist prompt with the repository addendum.

## Policy authoring and evidence requirements

Use the permanent [policy-authoring guide](../review-policy-authoring.md) for
the version-3 schema, complete example, external-repository authorization, and
conditional evidence requirements. The [file-role reference](../file-roles.md)
defines the built-in path heuristics. Keep migration-specific changes from this
guide, but use those references when creating or maintaining repository policy.

During exploration, specialists receive short handles such as `O1` rather than
internal obligation hashes. The controller-local tools
`explain_obligation`, `get_obligation_status`, and
`propose_obligation_resolution` do not consume repository/web tool-call budget.
They use a separate per-session allowance of 32 bookkeeping calls, so a malformed
or repetitive local-tool loop is still bounded.
Repository reads can be targeted with `targets: ["O1"]`; the result remains
neutral evidence until the controller accepts a semantic conclusion.
Each `propose_obligation_resolution` call must also say whether that fresh
evidence produced no defect indicator, one to three candidate drafts, or a
specific lead that needs follow-up. Candidate drafts are accepted or rejected
independently from both the obligation resolution and their sibling drafts.
Repository prompts should explain domain priorities, not reproduce this schema.

Valid dispositions are `covered`, `partially_covered`, `not_applicable`, `exhausted`,
`blocked`, and `unresolved`. Unresolved updates require a concrete remaining action;
the same action can accompany new eligible retained evidence or changed assessed
paths. Saving checkpoint progress does not consume a follow-up attempt allowance:
the scheduler controls further investigation and retires unproductive targets. Tools
are disabled during checkpoint turns, so `obligation_updates` is retained only
as a compact compatibility/emergency fallback; accepted interactive state does
not need to be repeated in checkpoints.

## Reliability corrections for current-runtime adopters

- Accepted findings now receive one bounded, tools-disabled remediation turn.
  The role inherits `specialist_critic_model` and requires no new project input.
  It may produce a controller-validated GitHub suggestion for a small current-
  diff range, general guidance for broader work, or skip. Remediation never
  changes adjudication, verdicts, or degradation state; machine diagnostics are
  retained in the review artifact under `remediation`.
- Candidate IDs are specialist-local handles. Do not assume that a model ID such
  as `c1` is globally unique; the controller scopes collisions before critic
  adjudication and retains the original ID in artifact dispositions.
- Missing mandatory high-risk coverage is reported as an incomplete `notice`,
  not as `request_changes`, when there is no evidence-backed finding. The
  aggregate coverage warning belongs in the handoff; it is not emitted once per
  obligation as a detail note.
- A specialist run with incomplete coverage still publishes its validated
  specialist artifacts and bypasses the generic whole-PR model path. Consumers
  should distinguish `evaluation_status: incomplete` from `degraded` and
  `complete`.
- Checkpoint recovery diagnostics are bounded and structured in the artifact
  event journal. They describe parse/repair status and candidate-retention
  signals; raw model responses are intentionally excluded.
- Context-pressure checkpoints are compact model-owned deltas. The model emits
  working summary, completed steps, candidate updates/new candidates, unknowns,
  and next actions; it must not reproduce the controller's coverage ledger,
  obligation statuses, or evidence metadata. Empty candidate arrays are valid
  and do not imply degradation. A malformed response is repaired once before a
  bounded deterministic projection is used.
- Structurally valid checkpoints are accepted in parts. Durable working memory
  and valid obligation/candidate changes are retained even when another proposed
  change fails controller validation. The controller then requests one small,
  tools-disabled correction containing only the rejected obligation or candidate
  changes; it does not ask the model to regenerate the full checkpoint.
- After that focused correction, the controller appends an authoritative receipt
  with the current pending obligations and active candidate state. Rejected
  obligation resolutions remain unresolved, rejected new candidates remain
  inactive, and rejected withdrawals or supersessions preserve the candidate's
  prior state. The receipt also says whether tools will be re-enabled when the
  durable specialist resumes.
- Coverage is not evidence-seeking at all costs. An unchanged seed file can
  explain a contract but does not automatically cover changed behavior. Closed
  not-applicable/exhausted/blocked obligations remain auditable in the artifact;
  they do not create detail comments or a request-changes verdict without a
  concrete accepted finding.
- A surviving `needs_followup` defect lead is compact controller-owned memory,
  not a verification-request comment. At finalization the runtime performs one
  bounded synthesis over only those leads and their retained evidence. A failed
  or inconclusive synthesis leaves the lead visible in the artifact; it does
  not manufacture a finding or trigger a generic scan of all prior evidence.

## What to expect

| Surface | Expected behavior |
|---|---|
| `review-handoff.md` and PR handoff | A sparse managed comment/native review with the recommendation, change topics, selected coverage boundary, and the outcome—not a repeated list of every finding. `review-handoff.json` is the structured handoff companion. |
| `review-notes.json` | Detailed, resolvable notes including evidence/access requests and normalized findings; use it to investigate or anchor comments. |
| `specialist-review-artifact.json` | Machine-readable schema-versioned run artifact bound to the PR head SHA, with policy validation/result, event/budget accounting, coverage, degradations, and publication readiness. |
| Action outputs | `review_handoff`, `review_notes`, and `specialist_artifact` expose the respective files when specialist mode runs. |
| `specialists_evaluate` | Writes the same artifacts but intentionally does not publish a review. |

## Troubleshooting

The remainder planner's groups must cover every remainder path and fit the
existing session budget. Relevant fallback checks still cover tests, build and
configuration changes, caller compatibility, or data migrations when the
planner cannot propose a plan. Project policy suggestions in detailed review
notes propose component ownership for a tracked package subtree. Maintainers
can apply the suggestion in the configured policy file.

Source-access notes include optional, copyable authorization additions for human
review. Website requests suggest one narrowly scoped `sources` entry in the
configured `review_policy_file`; repository requests suggest an addition to the
workflow's `tool_allowed_gh_api_repos` input. Append rather than replace existing
entries. Website permissions cover the stated path and descendants (including
query variants), while repository permissions are not restricted to one file or
revision. Requests needing the same authorization are consolidated. Sensitive
or redacted URL paths do not receive a copyable website entry. These suggestions
never grant access automatically and are kept out of the sticky handoff.

| Symptom | Check | Resolution |
|---|---|---|
| No specialist review is published | `review_strategy` and `publish_review_comment` | Use `specialists` and `publish_review_comment: "true"`; `specialists_evaluate` is intentionally non-publishing. |
| A specialist review is a sticky comment | `publish_mode` | Omit it for specialist default `review_comment`, or set `review_comment` explicitly. `comment` is an intentional sticky override. |
| Policy/source access is constrained or degraded | `specialist-review-artifact.json` policy/degradation fields | Validate `.github/ai-review-policy.json`; use only known version-3 keys, concrete lowercase HTTPS hosts, and repository-relative paths. |
| Expected recipe did not run | artifact coverage/omitted obligations and recipe `match` | Check every populated match group and exclusions; add an `integrated` or `independent` recipe that matches the changed component/path. |
| Deadline is reached | artifact budget/event accounting | Keep concurrency at `1`, inspect expensive recipes/tool usage, then tune direct budgets or deadline from evidence. |
| Provider overload or nondeterministic results | model logs and repeated artifacts | Keep `specialist_concurrency: "1"`; increase it only after capacity and deterministic replay are confirmed. |
| Native review cannot publish | workflow permissions | Grant `pull-requests: write`; preserve `contents: read` and checkout the PR head. |
| Prompt lost the action protocol | prompt configuration | Use `.github/ai-review-prompt.md` with `system_prompt_mode: append`, not `replace`. |
