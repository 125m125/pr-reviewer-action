<div align="center">

# 🤖 pr-reviewer-action

**AI pull request reviews with any OpenAI- or Anthropic-compatible model — cloud or self-hosted.**

*Point it at your llama.cpp box or your Anthropic key. Either way, every PR gets a real review.*

[![CI](https://github.com/misospace/pr-reviewer-action/actions/workflows/ci.yaml/badge.svg)](https://github.com/misospace/pr-reviewer-action/actions/workflows/ci.yaml)
[![Latest release](https://img.shields.io/github/v/release/misospace/pr-reviewer-action)](https://github.com/misospace/pr-reviewer-action/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**[Quick start](#-quick-start)** · **[How it works](#%EF%B8%8F-how-it-works)** · **[Inputs](#%EF%B8%8F-inputs)** · **[Recipes](#-usage-recipes)** · **[Troubleshooting](#-local-model-troubleshooting)**

</div>

---

The action gathers PR metadata, diff context, linked issue context from PR-closing references, linked sources, optional evidence provider output, optional tool harness output, image digest provenance, basic repository impact/history, and an optional standards file such as `CLAUDE.md`. It returns a structured verdict and markdown review body, and it can publish the result as a sticky comment or a native GitHub review.

## ✨ Highlights

- 🏠 **Local-model-first** — works with ollama, llama.cpp, vLLM, LiteLLM, or any OpenAI/Anthropic-compatible endpoint, with a cloud fallback if you want one
- 🧭 **Deterministic PR classification** — rule-based risk flags and required checklists keep small models focused and honest
- ⚡ **Fast/smart model routing** — boring PRs go to a cheap model, scary ones escalate to a smarter one automatically
- 🔍 **Structured findings** — severity-tagged findings, optional line-anchored inline comments, and a severity-gated verdict policy
- 💸 **Token-saving by design** — unchanged-diff skip, incremental re-reviews, and carry-forward of unresolved findings
- 🛡️ **Safe by default** — approvals off, fork enrichment off, read-only tool allowlists, secret redaction, link sanitization
- 🧰 **Extensible** — repo-defined evidence providers, a bounded read-only tool harness, repo-local rules (`AGENTS.md`/`CLAUDE.md`) and prompt overrides

## 🚀 Quick start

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
    if: ${{ !github.event.pull_request.draft }}
    runs-on: self-hosted
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
          ref: ${{ github.event.pull_request.head.sha }}

      - uses: misospace/pr-reviewer-action@v1
        with:
          github_token: ${{ secrets.GITHUB_TOKEN }}
          ai_base_url: http://llama-server.internal:8080/v1
          ai_model: qwen3-32b
          publish_review_comment: "true"
```

**Requirements:** the repository under review is already checked out; the runner has `gh`, `jq`, `curl`, `git`, and `python3`; the workflow runs on `pull_request` events (or passes explicit `repo` and `pr_number` inputs).

## 📚 Table of contents

- [How it works](#%EF%B8%8F-how-it-works)
- [Platform support](#-platform-support)
- [Review pipeline features](#-review-pipeline-features)
- [Inputs](#%EF%B8%8F-inputs)
- [Outputs](#-outputs)
- [Usage recipes](#-usage-recipes)
- [Publishing & verdicts](#-publishing--verdicts)
- [Routing & escalation](#-routing--escalation)
- [Token-saving with incremental reviews](#-token-saving-with-incremental-reviews)
- [Local model troubleshooting](#-local-model-troubleshooting)
- [Notes](#-notes)
- [Validation](#-validation)
- [Version pinning and releases](#-version-pinning-and-releases)
- [Security](#-security)

## ⚙️ How it works

```mermaid
flowchart LR
    A[Precheck<br/>diff fingerprint] -->|unchanged| Z[Skip review 💤]
    A -->|changed| B[Wait for CI<br/><i>optional</i>]
    B --> C[Collect context<br/>diff · issues · sources · evidence · tools]
    C --> D[Classify PR<br/>rule-based risk flags]
    D --> E[Route & call model<br/>primary / smart / fallback]
    E --> F[Validate & enforce<br/>required checks · findings · carry-forward]
    F --> G[Publish<br/>comment / native review]
```

### Specialist review pipeline

The specialist strategy expands the model step into bounded sessions. The
negotiator is the continuation selector: it runs between the initial and
follow-up waves and may schedule one bounded action at a time.

```mermaid
flowchart TD
    P[Precheck and immutable PR snapshot] --> S[Collect context and deterministic obligations]
    S --> SUM[Change summarizer<br/><small>LLM, bounded structured role</small>]
    SUM --> PLAN[Component owners<br/><small>Deterministic assignments and explicit independent checks</small>]
    PLAN --> W1

    subgraph W1[Initial specialist wave]
        direction TB
        SP1[Specialist session]
        SP2[Specialist session]
        SPN[Specialist session …]
        SP1 --> PF1[report_candidate preflight]
        SP2 --> PF2[report_candidate preflight]
        SPN --> PFN[report_candidate preflight]
        PF1 -->|accepted| EV1[Evidence and candidate state]
        PF2 -->|accepted| EV2[Evidence and candidate state]
        PFN -->|accepted| EVN[Evidence and candidate state]
        PF1 -->|rejected with repair hints| SP1
        PF2 -->|rejected with repair hints| SP2
        PFN -->|rejected with repair hints| SPN
        SP1 -. context pressure / completion .-> CP[Checkpoint and bounded repair]
        SP2 -. context pressure / completion .-> CP
        SPN -. context pressure / completion .-> CP
        CP -->|compact-resume when progress exists| SP1
    end

    W1 --> B[Boundary evaluator<br/><small>LLM compares retained participant evidence when ready</small>]
    B --> N[Negotiator / continuation selector<br/><small>LLM proposal + deterministic validation</small>]
    N -->|resume or consult existing session| W2[Follow-up wave]
    N -->|schedule a gap, lead, or bounded delegation| W2
    N -->|record unknown / no feasible action| F[Finalization]
    W2 --> N

    F --> FIN[Final specialist checkpoints/finalization]
    FIN --> CR[Critic<br/><small>LLM: keep, reject, merge, verify</small>]
    CR --> ADJ[Deterministic adjudicator<br/><small>evidence, consequence, severity, location</small>]
    ADJ --> REM[Remediator<br/><small>LLM: exact suggestion, guidance, or skip</small>]
    REM --> HAND[Handoff summarizer<br/><small>LLM presentation role</small>]
    HAND --> PUB[Publish notes and human handoff]
```

Candidate preflight rejects only the candidate, not the specialist session. The
model receives the exact failed checks as a tool result and can collect better
evidence immediately. If a candidate change is rejected while producing a
checkpoint, checkpoint repair may correct that candidate or leave it as a
bounded next action. A compact-resume checkpoint continues the same session
only when it demonstrates meaningful progress; reworded informal TODOs do not
count as progress. No-progress checkpoints pause instead of restarting exploration.
An accepted checkpoint also pauses when all assigned work has a closed disposition
and no selected follow-up, lead, or correction remains unfinished. Private TODOs
and active findings alone do not keep exploration running; finalization still runs.

Normal compaction keeps one historical snapshot from the preceding valid checkpoint,
the investigation since that boundary, and the complete latest checkpoint exchange.
Older checkpoint requests and repairs are retired only after a new valid checkpoint.
Accepted assessments and candidate status survive; historical private TODOs do not.
If this leaves too little continuation space, the controller reconstructs from the
assignment and one accepted cumulative checkpoint instead of requesting another
model checkpoint. Deferred requests remain listed for retry: already-fetched
results replay without refetching or duplicate penalties, subject to context limits.
Working summaries replace earlier memory rather than accumulating a diary. Update
arrays are deltas: an empty array changes nothing, and each obligation has at most
one update per checkpoint. Valid unfinished updates can also be listed as unresolved;
rejected updates retain their prior accepted state and receive per-target feedback.

Before a stopped session reaches the negotiator (or finalization), one bounded,
tools-disabled pass can record still-pending obligation dispositions without
regenerating the checkpoint. Accepted updates survive rejected siblings; missing
or rejected updates stay pending, with per-target diagnostics in the artifact.
This pass uses the existing lifetime budget and does not run at ordinary
context-pressure compactions. The negotiator can later decide whether that session deserves a
bounded follow-up. The critic does not schedule sessions.

The critic receives only candidate-referenced obligation contracts, without the
expanded repository scope/seed-path lists. Its requests and continuations are
checked against `model_context_tokens`, including output and safety reserves.
If evaluation is unavailable or the estimated request is too large, affected
candidates remain unverified and notes explicitly identify critic unavailability;
this is not an explicit model decision requesting verification.
Large critic inputs are partitioned by serialized size (also reserving space for
decision output), with each candidate's evidence and obligations kept together.
Missing-decision repairs and failures are isolated to their batch. All batches
share the existing finalization deadline; an individually oversized candidate
falls back without blocking the others. After multiple batches, one compact
deduplication pass can only merge already accepted findings under the existing
merge checks. It cannot reject findings or promote unverified candidates. If
even the compact cards exceed the budget, or deduplication fails, accepted
findings are preserved and the skipped/failed deduplication is logged.
The remediator runs only for accepted findings, without tools, and cannot alter
the finding or verdict. Invalid, skipped, or failed remediation is omitted while
the original finding remains publishable.

What it supports:

| | |
|---|---|
| ✅ Self-hosted OpenAI-compatible endpoints | ✅ Native Anthropic-compatible `/messages` endpoints |
| ✅ Cloud OpenAI- or Anthropic-compatible subscriptions | ✅ Optional fallback model/endpoint |
| ✅ Evidence providers for repo-specific checks | ✅ Read-only tool harness (single-round or iterative planning) |
| ✅ Managed PR comment publishing | ✅ Automatic skip when the effective PR diff is unchanged |
| ✅ Linked issue ingestion (`Fixes #123`, `Closes owner/repo#456`) | ✅ Repo-provided rules via `CLAUDE.md`, `AGENTS.md`, or a custom file |
| ✅ Upstream link sanitizer for published reviews | ✅ Incremental re-reviews with carried-forward findings |

## 🖥️ Platform support

The action works on **GitHub** and **Forgejo** (1.4.x). Set `platform: auto` (default) to detect automatically from `GITHUB_SERVER_URL` and `FORGEJO_API_URL`, or set explicitly to `forgejo` / `github`.

| Feature | GitHub | Forgejo |
|---|---|---|
| PR diff, files, metadata | ✅ Full | ✅ Full (REST backend) |
| Managed sticky comment | ✅ Full | ✅ Full |
| Native review comments (`review_comment`) | ✅ Full | ⚠️ Degraded — REST-based; no inline line anchors |
| Native review verdicts (`review_verdict`) | ✅ Full | ⚠️ Degraded — approve/request_changes via REST |
| Cleanup: dismiss stale reviews | ✅ Full | ✅ Full (REST) |
| Cleanup: minimizeComment (hide outdated) | ✅ Full | ❌ Skipped (no GraphQL) |
| Thread resolution (`resolveReviewThread`) | ✅ Full | ❌ Skipped (no GraphQL) |
| Thread follow-up replies (`in_reply_to`) | ✅ Full | ❌ Skipped — suppression-file dedup only |
| CI status check polling | ✅ Full | ✅ Commit-status polling (Forgejo REST) |
| Evidence providers | ✅ Full | ✅ Full |
| Tool harness | ✅ Full | ✅ Full |
| Incremental reviews + carry-forward | ✅ Full | ✅ Full |
| Fast/smart model routing | ✅ Full | ✅ Full |

> **Note:** On Forgejo, features requiring GitHub's GraphQL API (thread resolution, review minimization, thread follow-up replies) are skipped with a clear log line. The core review pipeline and all REST-based features work fully.

## 🧠 Review pipeline features

### 🏷️ Deterministic PR classification

Before invoking the AI model, the action runs a deterministic classification step that analyzes changed file paths, diff content, and linked issue context to produce structured metadata about the PR. This helps smaller/weaker reviewer models stay focused and reduces the chance of being misled by irrelevant context.

The classification is purely rule-based — no model calls are involved. It uses pattern matching on file paths, diff content, and linked issue metadata to determine the PR type and associated risk flags.

**Classification output (injected into the review corpus):**

| Field | Description |
|-------|-------------|
| `pr_kind` | One of: `renovate_digest_only`, `dependency_upgrade`, `app_code`, `k8s_manifest`, `auth_changes`, `public_route_changes`, `file_serving_changes`, `path_handling_changes`, `secret_handling_changes`, `db_or_migration_changes` |
| `risk_flags` | Detected risk indicators such as `linked_security_issue`, `linked_audit_issue`, `linked_priority_p0`, `linked_priority_p1`, `file_serving_changes`, `path_handling_changes`, `auth_changes`, `secret_handling_changes` |
| `changed_files_summary` | List of changed file paths (truncated to 50) |
| `linked_issue_labels` | Labels from linked issues when available |
| `must_check` | Explicit checklist items derived from the classification (e.g., "review auth flow for regression" for `auth_changes`) |

**Default required checks per risk class** (`must_check` is the union of the checks for the `pr_kind` and every detected risk flag — a PR classified as `app_code` that still trips the `auth_changes` flag gets the auth checklist):

| Risk class | Required checks |
|------------|-----------------|
| `renovate_digest_only` | verify no functional changes beyond lockfile hashes |
| `dependency_upgrade` | breaking API changes in updated dependencies; run full test suite after upgrade |
| `k8s_manifest` | validate manifest against target cluster version; resource quota / limit changes |
| `auth_changes` | review auth flow for regression; session token handling |
| `public_route_changes` | route access controls; unintended public endpoints |
| `file_serving_changes` | file path sanitization; directory traversal |
| `path_handling_changes` | path traversal; edge-case paths (null bytes, symlinks) |
| `secret_handling_changes` | secrets not logged/exposed; secret rotation impact |
| `db_or_migration_changes` | migration data-loss risk; test on a copy of production schema |
| `linked_security_issue` / `linked_audit_issue` / `linked_priority_p0`/`p1` | explicitly address the linked issue / verify thoroughly |

These checklists exist to keep weaker local models honest on high-risk PRs: the items are injected into the model's instructions ("address EACH of these"), and the review is then **validated** against them.

### 📋 Required-check completeness validation

After the model returns, the action deterministically checks whether `review_markdown` actually discussed each `must_check` item (shallow keyword matching — it catches reviews that never mentioned a required check, not incorrect discussion). Controlled by `validate_required_checks` (`auto` = validate when must_check is non-empty) and `required_check_validation_mode`:

- `warn` (default): an **Unaddressed required checks** section listing the missing items is appended to the published review, so a human sees exactly what the model skipped. The verdict is not changed.
- `fail`: additionally forces a `request_changes` verdict.
- `metadata_only`: records the result without touching the published review — for downstream automation.

The result is exposed as the `required_checks` output (`complete` / `incomplete` / `none`), written to the run's step summary, and recorded in the managed metadata marker for future runs. Low-risk PRs (empty `must_check`) produce no validation noise.

### 🧼 Upstream link sanitizer

Before publishing, the action runs `scripts/sanitize_review_markdown.py` on the review markdown to neutralize upstream GitHub references (PR URLs, issue URLs, commit URLs, compare URLs, cross-repo `owner/repo#123` references, and bare `#123` references). This prevents GitHub from auto-linking them into the reviewed repository, which would create notification noise and misleading linkbacks to unrelated projects. Sanitization is documented as P0 hygiene in [issue #132](https://github.com/misospace/pr-reviewer-action/issues/132).

## 🎛️ Inputs

Only three inputs are required: `github_token`, `ai_base_url`, and `ai_model`. Everything else has a sensible default. Inputs are grouped by topic below — expand the sections you need.

<details>
<summary><b>Core</b> — token, repo, PR targeting</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `github_token` | GitHub token for PR and API access | Yes | - |
| `repo` | Repository in `owner/name` format | No | current repository |
| `pr_number` | Pull request number | No | current `pull_request` number |

</details>

<details>
<summary><b>Primary model</b> — endpoint, format, sampling, structured output</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `ai_base_url` | Base URL of the primary AI API | Yes | - |
| `ai_api_format` | Primary API request/response format: `openai` or `anthropic` | No | `openai` |
| `ai_model` | Model name for the primary analysis pass | Yes | - |
| `ai_api_key` | Optional API key for the primary AI endpoint. OpenAI format sends `Authorization: Bearer` (a raw token or a value prefixed with `Bearer ` is accepted); Anthropic format sends `x-api-key`. Surrounding whitespace is trimmed. | No | `""` |
| `ai_allow_insecure_tls` | Skip certificate verification for AI model requests, including fallback and routed calls. Only opt in for intentionally trusted self-signed endpoints; prefer adding the certificate or CA to the runner trust store | No | `false` |
| `ai_max_tokens` | Maximum completion tokens for primary and fallback final review calls. Required by Anthropic-compatible APIs. **Reasoning models** (those that emit a thinking channel, e.g. Gemma) need this headroom — too low a cap is spent on reasoning, leaving empty content (`finish_reason=length`) so the verdict JSON fails to parse and the review needlessly escalates; raise to `16000`+ for verbose reasoners | No | `8192` |
| `ai_temperature` | Sampling temperature for the review model. Empty string omits the field (some newer cloud models reject non-default temperature) | No | `0.1` |
| `ai_response_format` | Structured-output mode for OpenAI-compatible endpoints (incl. LiteLLM): `off`, `json_object`, or `json_schema` (enforces the verdict/review_markdown schema). Ignored for `anthropic`. Improves reliability with smaller local models | No | `off` |
| `ai_reasoning_effort` | Optional `reasoning_effort` for OpenAI-compatible calls. Empty omits the field; ignored for `anthropic` | No | `""` |
| `ai_verdict_reasoning_effort` | Optional `reasoning_effort` override for final verdict calls. Empty inherits `ai_reasoning_effort`; ignored for `anthropic` | No | `""` |
| `ai_no_reasoning_effort` | Value to send for specialist requests that deliberately disable reasoning. Set to `off` for endpoints that require that spelling. | No | `"none"` |
| `ai_tokens_param` | Token-limit field name for OpenAI-compatible requests: `max_tokens` or `max_completion_tokens` (newer OpenAI reasoning models). Ignored for `anthropic` | No | `max_tokens` |
| `anthropic_version` | `anthropic-version` header used for Anthropic-compatible requests | No | `2023-06-01` |

</details>

<details>
<summary><b>Specialist reviews</b> — generic topology, model-planned focuses, sequential local inference</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `review_strategy` | `single` preserves the existing path; `specialists_evaluate` runs without publishing; `specialists` enables publication only when `publish_review_comment` is also `true` | No | `single` |
| `review_policy_file` | Required current-branch version-3 owner/boundary policy; old policies require explicit migration | No | `.github/ai-review-policy.json` |
| `specialist_review_deadline_sec` | Absolute specialist run deadline including finalization and artifact production | No | `7200` |
| `specialist_phase_shares` | JSON percentage allocation for planning, initial, follow-up, and finalization; must total 100 | No | `{"planning":10,"initial":60,"followup":20,"finalization":10}` |
| `specialist_concurrency` | Maximum concurrent specialist sessions | No | `1` |
| `specialist_max_sessions` | Maximum initial specialist sessions | No | `8` |
| `specialist_max_followup_sessions` | Maximum new exploration follow-up sessions. Critic verification has two separate sessions per review, subject to the same global time, turn and tool budgets. The artifact records skipped requests as `candidate_verification_skipped` events. | No | `16` |
| `specialist_max_model_turns_per_session` | Lifetime model-turn limit for one logical specialist session | No | `64` |
| `specialist_max_tool_calls_per_session` | Lifetime read-only tool-call limit for one logical specialist session | No | `128` |
| `specialist_max_total_model_turns` | Global model-turn lease shared by all specialist sessions in one review | No | `320` |
| `specialist_max_total_tool_calls` | Global read-only tool-call lease shared by all specialist sessions in one review | No | `640` |
| `specialist_remediator_max_evidence_chars` | Maximum cited-evidence characters supplied to each accepted-finding remediation request | No | `32000` |
| `specialist_max_recoveries_per_session` | Lifetime reconstruction limit for one logical specialist session | No | `1` |
| `specialist_config_file` | Obsolete legacy path; migrate explicitly to version-3 `review_policy_file` | No | `.github/ai-review-specialists.json` |
| `specialist_planner_max_tool_calls` | Deprecated no-op. Planning roles have no tools. Use `specialist_max_tool_calls_per_session` for specialists | No | `2` |
| `specialist_planner_max_tokens` | Completion-token ceiling for the change summarizer and remainder planner | No | `2048` |
| `specialist_max_initial_passes` | Deprecated one-release alias for `specialist_max_sessions` | No | `6` |
| `specialist_max_followup_passes` | Deprecated one-release alias for `specialist_max_followup_sessions` | No | `16` |
| `specialist_max_tool_calls_per_pass` | Deprecated one-release alias for `specialist_max_tool_calls_per_session` | No | `128` |
| `specialist_tool_mode` | `native_loop` uses durable read-only specialist sessions; `packet` is deprecated | No | `native_loop` |
| `specialist_planner_model` | Model for the change summarizer and remainder planner. Empty inherits `ai_model` | No | `""` |
| `specialist_model` | Specialist model; empty inherits `ai_model` | No | `""` |
| `specialist_critic_model` | Critic model; empty inherits `specialist_model`, then `ai_model` | No | `""` |
| `specialist_aggregator_model` | Candidate-ranking model; empty inherits `ai_model` | No | `""` |
| `specialist_pass_timeout_sec` | Per-model-request timeout for specialist strategies | No | `600` |
| `specialist_max_tokens` | Completion-token ceiling for specialist, critic, and aggregator turns | No | `4096` |
| `specialist_recovery_max_tokens` | Completion-token ceiling for the first reconstructed specialist turn after bounded recovery | No | `2048` |
| `specialist_delegated_summary_max_tokens` | Optional completion-token ceiling for `delegate_tool_summary`; empty derives twice `specialist_max_tokens`, with half reserved for its one repair | No | `""` |
| `specialist_delegated_summary_max_source_bytes` | Optional source-byte ceiling for `delegate_tool_summary`; empty derives a context-safe limit after prompt, output, repair, and safety reserves | No | `""` |
| `specialist_max_conversation_tokens` | Approximate transcript ceiling for one specialist conversation; independent of `model_context_tokens` | No | `96000` |
| `specialist_temperature` | Sampling temperature for streamed specialist exploration turns; keep `0.0` for deterministic behavior or experiment with a modest value | No | `0.0` |
| `specialist_stream_watchdog` | Interrupt streamed specialist output after repeated paragraphs/blocks and recover once from compact evidence | No | `true` |
| `specialist_structured_chat_template_kwargs` | Optional JSON `chat_template_kwargs` added only to no-tool specialist structured turns; leave empty unless the provider supports it | No | `""` |
| `specialist_checkpoint_reasoning_budget_tokens` | Opt-in cache-preserving first checkpoint: retains tool schemas/thinking settings and sends nonstandard `thinking_budget_tokens`. Requires server enforcement; tested with ik_llama at `256`. Empty preserves strict checkpoints; `0` requests immediate end of thinking. Repairs remain strict and no checkpoint tool calls execute. | No | `""` |
| `specialist_max_truncation_continuations` | Deprecated no-op; durable sessions checkpoint instead of issuing truncation-continuation turns | No | `2` |
| `specialist_planner_max_context_bytes` | Optional byte ceiling for the initial summary and remainder planner. Empty uses the model context budget. | No | `""` |
| `specialist_packet_max_bytes` | Deprecated no-op; durable sessions do not build packet-mode specialist inputs | No | `90000` |

For an executable version-3 migration, policy example, workflow conversion,
artifact expectations, and troubleshooting, see the
[specialist session runtime migration handoff](docs/migrations/specialist-session-runtime.md).

For a large local-model review, keep `model_context_tokens` set to the model's
actual provider window (for example `262144`) while keeping each specialist's
conversation bounded. A practical baseline is `ai_stream: "true"`,
`specialist_max_tokens: "4096"`, `specialist_recovery_max_tokens: "2048"`, and
`specialist_max_conversation_tokens: "96000"`. The stream watchdog detects
repeated paragraphs or blocks, discards the polluted partial turn, and performs
one compact recovery request instead of continuing the same transcript.

Specialist mode requires an explicit version-3 policy. Start with the
[one-owner quick start](docs/review-policy-authoring.md#quick-start-one-owner),
then add owner components and shared contract boundaries where useful.
Deterministic assignments group changed behavior by owner rather than creating
jobs for every file, inferred edge, or evidence category. Ordinary recipes use
`integrated`; `independent` explicitly requests separate corroboration.
See the [file-role reference](docs/file-roles.md) for supported matching heuristics.

Group assessments retain assessed paths and unresolved gaps. Unmatched paths go
to a visible remainder owner; capacity overflow is incomplete, never silently
covered. Specialists can request bounded one-level subset delegation through
the existing lead queue. The negotiator prioritizes gaps and continuations
within shared budgets. For configured boundaries, a fresh tools-disabled
evaluator compares actual retained participant evidence; local completion does
not itself establish cross-component compatibility. Deterministic adjudication
accepts only evidence-backed, in-scope notes, and the finalizer produces the
sparse human handoff without reopening findings or starting gap conversations.

The configured session, turn, tool, recovery, and deadline limits are literal
ceilings. The job summary reports assignment coverage, model requests, runtime,
and budget accounting. `specialists_evaluate` writes
`specialist-review-artifact.json` and exposes its path as `specialist_artifact`,
but the publish step is unconditionally skipped.

When ordinary specialist evidence tools are available, sessions also expose
`delegate_tool_summary` for a focused side question about a large web page,
remote file, or other reference source. It is not a replacement for direct
changed-code investigation or exact finding locations. The selected tool runs
under its existing guards, the bounded original remains authoritative evidence,
and only a compact summary, controller-extracted excerpts selected by numbered
source ranges, uncertainties, truncation status, and the original evidence ID
enter the specialist conversation. Invalid structured output receives one
focused tools-disabled repair.

Use `tool_requests: [{"tool_name": "read_remote_file", "arguments": {...}}]`
for an ordinary lookup. Focused comparisons may supply up to four tool requests
and up to eight retained `evidence_ids`; evidence-only summaries are also supported.
All inputs share one source budget. Top-level `tool_name`/`arguments` are no
longer accepted. Prefer delegation over manual pagination for narrow reference
questions, such as input compatibility; keep the main investigation direct.

For a narrow question about a large documentation page, website readers accept
optional literal, case-insensitive `search_terms` (1–8 strings, OR matching):

```json
{
  "target": "shell invocation",
  "question": "How are arguments after the command string assigned?",
  "tool_requests": [{
    "tool_name": "web_fetch",
    "arguments": {
      "url": "https://www.gnu.org/software/bash/manual/bash.html",
      "search_terms": ["Invoking Bash", "command_string"]
    }
  }]
}
```

Selectors allow a bounded download of up to 8 MiB but do not increase the
returned-result budget. Matching blocks expand within their heading-defined
section; a parent is included only when all child branches are represented and
it fits. Selection also applies to small pages: unused space does not pull in
unrelated chapters. An explicit HTML anchor can select a section; Markdown
anchor slugs are not guessed. No-match means only no literal match in the
downloaded text, not proof that a behavior is absent.

Results distinguish incomplete downloads from selected excerpts and retain
normalized, redacted **document** line ranges, not HTML or repository lines.
Delegated quotes cannot cross omitted passages. Relevant real links receive
session-scoped result IDs after authorization, usable with
`web_fetch_search_result` even without a search engine. Links are never followed
automatically and do not inherit permission from their parent page. Selectors
are not supported on repository-routed result IDs; use the repository reader's
own parameters instead.

Remote text reads check GitHub file metadata before raw retrieval and reject
files over 8 MiB without downloading their contents. The transfer also enforces
that ceiling, independently of returned excerpts and delegated context budgets.
Binary data and redirects are rejected; smaller line windows do not bypass the
download limit. Large-file remote search is future work.

The helper receives its returned-result byte budget separately from its larger
reasoning/output-token allowance. Oversized optional excerpts may be omitted
with an explicit `omitted_excerpt_count`, preserving the complete answer and
original source reference. Invalid excerpts or an oversized required answer
still require repair; range and size diagnostics are reported together where
detectable. Specialist evidence snapshots preserve the configured source cap.

The specialist job summary (`specialist-review-summary.md`) includes provider-reported
cache and performance statistics, grouped by exploration, delegated summaries,
the first exploration request after delegation, checkpoints (including repairs),
and the first exploration request after a checkpoint with tools re-enabled.
It shows cached/prompt tokens, cache-hit percentage and measurement coverage,
prefill tokens/time/speed, generation speed, and speculative draft acceptance
when available. Rates use summed tokens and time; missing measurements remain
unavailable rather than counting as cache misses. These statistics cover the final
provider response of each completed logical specialist request, not retry costs
or separate controller-role calls. Per-request measurements and categories are
retained under `budgets.request_attempts` in `specialist-review-artifact.json`.
Low cache reuse after a transition helps identify expensive reprocessing but
does not establish whether cache eviction, prompt/template changes, or another
server behavior caused it. No llama-specific request options are required.

For new configurations, start with the permanent
[policy-authoring guide](docs/review-policy-authoring.md): schema/defaults,
matching rules, bounded recipes, access configuration, validation, and a
copyable brief for configuration-generating agents.

`review_policy_file` must contain version 3; missing files and version-1/2
policies fail before model calls. The old `specialist_config_file` is not a
runtime fallback. See the [migration handoff](docs/migrations/specialist-session-runtime.md)
for property-by-property recommendations. Ownership does not widen tool, source,
or publishing authority.

</details>

<details>
<summary><b>Fallback & failure handling</b> — fallback endpoint, retries, failure behavior</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `ai_fallback_base_url` | Optional fallback AI API base URL | No | `""` |
| `ai_fallback_api_format` | Fallback API request/response format; defaults to `ai_api_format` when blank | No | `""` |
| `ai_fallback_model` | Optional fallback model name | No | `""` |
| `ai_fallback_api_key` | Optional API key for the fallback AI endpoint | No | `""` |
| `ai_primary_retries` | Number of retries for the primary model | No | `8` |
| `ai_primary_retry_delay_sec` | Delay between retries in seconds | No | `15` |
| `on_model_failure` | Behavior when primary **and** fallback models fail: `fail` (fail the step) or `notice` (post a visible `request_changes` notice explaining the review could not run — never auto-approves) | No | `fail` |

</details>

<details>
<summary><b>Verdicts & findings</b> — verdict policy, inline comments, required-check validation</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `verdict_policy` | How the final verdict is decided: `model` (the model's own verdict) or `findings_severity_gated` (derived from structured findings: `request_changes` iff any blocker finding; falls back to the model verdict when no findings). Enforcement settings still apply afterwards | No | `model` |
| `inline_findings` | Attach diff-anchorable structured findings as native line-anchored review comments in `review_comment`/`review_verdict` modes. Ignored for `comment` mode | No | `false` |
| `inline_findings_max` | Maximum inline review comments per review when `inline_findings=true` | No | `20` |
| `validate_required_checks` | Validate the final review against the classifier's `must_check` items: `auto` (when must_check is non-empty), `true`, or `false` | No | `auto` |
| `required_check_validation_mode` | Action on unaddressed required checks: `warn` (append a section to the review), `fail` (also force `request_changes`), or `metadata_only` | No | `warn` |

</details>

<details>
<summary><b>Routing & escalation</b> — primary/smart model split and escalation triggers</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `review_routing_mode` | Route reviews between the primary and smart models from the classification: `off` (existing primary/fallback behavior) or `auto` | No | `off` |
| `ai_primary_model` | Model for the primary route in `auto` mode; defaults to `ai_model` | No | `""` |
| `ai_primary_base_url` | Base URL for the primary route model; defaults to `ai_base_url` | No | `""` |
| `ai_primary_api_format` | API format for the primary route model; defaults to `ai_api_format` | No | `""` |
| `ai_primary_api_key` | API key for the primary route model; defaults to `ai_api_key` | No | `""` |
| `ai_smart_model` | Opt-in smarter model for high-risk reviews in `auto` mode. No default — when unset, auto-routing stays on the primary model and never escalates. The fallback model is never an escalation target | No | `""` |
| `ai_smart_base_url` | Base URL for the smart model; defaults to `ai_base_url` | No | `""` |
| `ai_smart_api_format` | API format for the smart model; defaults to `ai_api_format` | No | `""` |
| `ai_smart_api_key` | API key for the smart model; defaults to `ai_api_key` | No | `""` |
| `escalate_on_risk_flags` | Comma-separated `pr_kind`/`risk_flag` names that route to the smart model in `auto` mode | No | security/priority/auth/route/file-serving/path/secret/db list |
| `escalate_on_incomplete_required_checks` | Escalate primary-route reviews with unaddressed required checks to the smart model (`auto` mode) | No | `true` |
| `escalate_on_fast_request_changes` | Escalate primary-route reviews whose verdict is `request_changes` (`auto` mode) | No | `true` |
| `escalate_on_fast_low_confidence` | Escalate low-confidence primary-route reviews (short relative to the diff, or populated Unknowns section) (`auto` mode) | No | `true` |
| `escalate_on_tool_or_evidence_blockers` | Escalate when evidence blockers exist or every executed tool request failed (`auto` mode) | No | `true` |
| `escalate_on_tool_planning_failure` | Escalate when the tool-harness planning call failed (`auto` mode). Off by default: a planning failure degrades the review to no-tools, it does not signal risk | No | `false` |
| `escalate_on_dirty_baseline` | Escalate incremental reviews whose baseline review found issues (`auto` mode) | No | `true` |

</details>

<details>
<summary><b>Publishing</b> — comment vs. native review, approval guardrails, cleanup</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `publish_review_comment` | Publish or update a managed PR comment | No | `false` |
| `publish_mode` | Publish mode for the review verdict. When omitted, `single` uses `comment` and specialist reviews use `review_comment`; explicit `comment` always remains a sticky PR comment. `review_comment` submits a non-blocking native review and `review_verdict` submits approve/request_changes. Native modes require `pull-requests: write` | No | `""` |
| `allow_approve` | If true and publish_mode=review_verdict, the model's approve verdict can be submitted as a native approval. Defaults to false — approval is blocked unless explicitly enabled. WARNING: native approvals can affect branch protection rules and automerge pipelines. | No | `false` |
| `approve_forks` | If true and publish_mode=review_verdict with allow_approve=true, native approvals are also allowed for cross-repository (fork) PRs. Defaults to false — fork PRs are blocked from approval even when allow_approve is set. | No | `false` |
| `cleanup_previous_native_reviews` | Mark previous managed native PR reviews as outdated/superseded before publishing a new native review. Accepted values: `auto` (default, enables cleanup for review_comment and review_verdict modes), `true`, or `false`. Cleanup only targets reviews created by this action carrying the managed marker. Old changes-requested verdicts are preserved unless their concerns have been explicitly reassessed as fixed/disproven; visual cleanup does not resolve inline discussions. See [review-thread reassessment](docs/review-thread-reassessment.md). | No | `auto` |
| `comment_marker` | HTML marker for the managed PR comment | No | `<!-- ai-pr-reviewer -->` |

</details>

<details>
<summary><b>Prompt & standards</b> — system prompt overrides and repo-local rules</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `system_prompt` | Optional system prompt override | No | bundled prompt |
| `system_prompt_file` | File in the reviewed repo to use as the full system prompt | No | `""` |
| `system_prompt_mode` | How a supplied prompt combines with the bundled default: `replace` (verbatim) or `append` (repo addendum on the conditionally-assembled default — no need to copy/re-sync the default) | No | `replace` |
| `standards_file` | Explicit standards file path; takes priority over candidates | No | `""` |
| `standards_file_candidates` | Candidate files checked in order; first found is used | No | `AGENTS.md,agents.md,CLAUDE.md,claude.md,.github/ai-review-rules.md,.github/ai-review-rules.txt` |

</details>

<details>
<summary><b>Context & enrichment budgets</b> — context window sizing, enrichment time limits</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `context_limit_mode` | Context budget mode: `normal` (140k/70k/220k), `low` (80k/40k/120k), `minimal` (40k/20k/60k) | No | `normal` |
| `model_context_tokens` | The model's real context window in tokens (e.g. `8192`, `32768`). When set, corpus/diff/file byte budgets are derived from it (reserving `ai_max_tokens` for output) instead of `context_limit_mode`. Recommended for local models. Empty uses `context_limit_mode` | No | `""` |
| `review_diff_priority_file` | Optional current-branch JSON file that orders and quotas changed diff sections for large PRs | No | `.github/ai-review-diff-priorities.json` |
| `enrichment_budget_sec` | Maximum seconds to spend on enrichment (linked source fetching, release metadata, ghcr.io lookups). Exceeding the budget stops further enrichment. | No | `60` |
| `image_digest_budget_sec` | Maximum seconds to spend on image digest provenance lookups (registry tokens, manifests, revision compares). 0 disables the budget. | No | `60` |
| `allowed_source_hosts` | Comma-separated allowlist for linked URL fetching | No | `github.com,api.github.com,gitlab.com,registry.terraform.io,artifacthub.io` |

</details>

<details>
<summary><b>Evidence providers</b> — repo-defined check commands</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `evidence_providers_file` | Optional JSON file in the reviewed repo defining evidence provider commands | No | `""` |
| `specialist_test_results_file` | Optional repository-local normalized test manifest. When empty on GitHub, bounded same-head artifacts named like JUnit/test-results are discovered and normalized automatically. | No | `""` |
| `specialist_dependency_lookup` | Allow exact-version, read-only dependency inspection for same-repository specialist reviews. Currently requires npm on the runner and reuses its registry, proxy, authentication and cache without installing packages or running scripts. Set to `false` to prevent requested package names from being sent to the configured registry. | No | `true` |
| `evidence_provider_timeout_sec` | Default timeout in seconds for each evidence provider command | No | `30` |
| `evidence_provider_max_output_bytes` | Max stdout or stderr bytes captured per provider command | No | `20000` |
| `evidence_provider_parallelism` | Max evidence provider commands run concurrently (set `1` to force serial execution) | No | `4` |
| `evidence_blocker_enforcement` | Force `request_changes` when any provider reports blocker severity | No | `false` |
| `evidence_enable_for_forks` | Allow evidence providers on cross-repository PRs | No | `false` |

</details>

<details>
<summary><b>Tool harness</b> — read-only model-planned evidence gathering</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `tool_mode` | Tool harness mode: `off` or `native_loop` (the `plan_execute_*` planner modes were removed in 2.0) | No | `off` |
| `tool_max_requests` | Maximum tool requests executed in one harness run (total across the loop) | No | `4` |
| `tool_max_rounds` | Exact planning-turn budget for `tool_mode=native_loop`; tool-only turns use the independent request budget | No | `3` |
| `tool_max_consecutive_no_progress_rounds` | Advanced safety bound: stop exploration after this many consecutive duplicate, malformed, failed, or exhausted-budget rounds and synthesize from existing evidence | No | `2` |
| `tool_max_repeated_call_sets` | Advanced safety bound: stop when the same duplicate-only canonical call set recurs this many times | No | `3` |
| `tool_loop_wall_clock_sec` | Total wall-clock ceiling for native exploration plus terminal synthesis | No | `120` |
| `tool_synthesis_timeout_sec` | Timeout reserved within the total native-loop wall clock for the terminal tools-disabled synthesis turn | No | `60` |
| `tool_synthesis_max_tokens` | Maximum completion tokens for the terminal evidence synthesis memo | No | `2048` |
| `tool_loop_summarize` | When `true`, `native_loop` folds the oldest tool results into a model-generated evidence digest once the conversation outgrows its context budget, instead of blunt-truncating them (costs one extra model call per compaction). Off = truncation. Ignored for other modes | No | `false` |
| `tool_loop_summarize_max_tokens` | Maximum completion tokens for each result-summarization call when `tool_loop_summarize` is enabled | No | `512` |
| `tool_evidence_memory` | Carry the evidence a `native_loop` review gathers across incremental reviews of the same PR: a compact digest of what it read/fetched is stored in the metadata marker and reused by the next incremental review (re-verifying only what the delta touched) instead of re-gathering. On by default; `false` to disable. No effect on full reviews or non-native modes | No | `true` |
| `tool_planning_timeout_sec` | Timeout in seconds for tool harness planning model call | No | `60` |
| `tool_planning_max_context_bytes` | Maximum corpus bytes passed to planning | No | `50000` |
| `tool_planning_max_tokens` | Maximum completion tokens for tool harness planning call | No | `400` |
| `tool_max_response_bytes` | Maximum bytes captured from each tool response | No | `12000` |
| `tool_allowed_gh_api_repos` | Comma-separated owner/repo allowlist for `gh_api` metadata and `read_remote_file` text reads. `read_remote_file` requires an explicitly named other repository; branches/tags resolve to an immutable commit once per session. It rejects both the repository under review and the `*` wildcard. `*` broadens metadata-only `gh_api` access while retaining endpoint guards (empty = current-repo `gh_api` metadata only) | No | `""` |
| `tool_request_timeout_sec` | Timeout in seconds for each tool execution request | No | `20` |
| `search_url` | Search-engine endpoint (e.g. a SearXNG `/search` URL) that enables read-only `web_search` when website or GitHub repository retrieval is available. Approved results are retrieved with `web_fetch_search_result(result_id)`; empty leaves search un-advertised. The model supplies only the query — the host is fixed by this setting. Subject to the same fork gating as the rest of the tool harness | No | `""` |
| `allow_private_search_url` | Explicitly allow the configured `search_url` to use private HTTP(S) endpoints and non-standard ports; intended for trusted self-hosted runners and still subject to fork gating | No | `false` |
| `tool_max_search_results` | Maximum results returned per `web_search` call | No | `5` |
| `tool_failure_enforcement` | Force `request_changes` when tool harness planning fails | No | `false` |
| `tool_min_successful_requests` | Minimum successful tool requests required when `tool_failure_enforcement=true` | No | `0` |
| `tool_enable_for_forks` | Allow tool harness on cross-repository PRs | No | `false` |
| `tool_mcp_servers` | Allowlist of read-only MCP servers for `tool_mode: native_loop`, as a newline/comma list of `name=url`. Read-verb tools are advertised as `mcp__<name>__<tool>`; write-verb tools are refused. Empty = off. Fork-gated like the rest of the harness | No | `""` |
| `tool_mcp_token` | Optional bearer token sent to every configured MCP server | No | `""` |

</details>

<details>
<summary><b>Timeouts & streaming</b> — request/connect timeouts, streaming toggles</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `ai_request_timeout_sec` | Timeout in seconds for the primary model API request (`curl --max-time`) | No | `300` |
| `ai_connect_timeout_sec` | Timeout in seconds for the primary model API connection (`curl --connect-timeout`) | No | `30` |
| `ai_fallback_request_timeout_sec` | Timeout in seconds for the fallback model API request (`curl --max-time`). Defaults to `ai_request_timeout_sec` when blank. | No | `""` |
| `ai_fallback_connect_timeout_sec` | Timeout in seconds for the fallback model API connection (`curl --connect-timeout`). Defaults to `ai_connect_timeout_sec` when blank. | No | `""` |
| `ai_stream` | If true, use streaming responses to avoid timeouts behind proxies with short read timeouts (e.g. Cloudflare 100s edge timer) | No | `"true"` |
| `ai_fallback_stream` | If set, overrides ai_stream for the fallback model; defaults to ai_stream value when blank | No | `""` |

</details>

<details>
<summary><b>Review scope & CI gating</b> — incremental reviews, diff skip, waiting for CI</summary>

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `review_scope` | Controls whether the action reviews the full PR or only changes since the last managed review. Accepted values: `auto` (default, full on first run, incremental on later safe updates), `full` (always full review), `incremental` (delta review, falls back to full if prior metadata unavailable) | No | `auto` |
| `platform` | Target hosting platform for API capability gating and backend selection. `auto` (default) detects from `GITHUB_SERVER_URL` and `FORGEJO_API_URL`: non-github.com hosts or `FORGEJO_API_URL` set resolves to `forgejo`; otherwise `github`. Set `forgejo` or `github` explicitly to override auto-detection. On Forgejo, features requiring GitHub GraphQL (thread resolution, review minimization) degrade gracefully with a log line; the REST backend handles core PR operations. Linked-source enrichment always targets github.com. | No | `auto` |
| `forgejo_api_url` | Base URL for the Forgejo REST backend. Optional on Forgejo Actions runners when `github.server_url` is the Forgejo instance; set it when running from another host or when `GITHUB_SERVER_URL` is unavailable. | No | `""` |
| `forgejo_token` | Optional Forgejo API token. Defaults to `github_token` when blank; set it when the token used for GitHub-compatible operations is not valid for the Forgejo REST API. | No | `""` |
| `skip_if_diff_unchanged` | Skip the LLM review when the current PR patch matches the last managed review fingerprint | No | `true` |
| `force_review` | Bypass the diff-unchanged guard and review even when the fingerprint matches. Set automatically by the `rereview_label`; also drivable from `workflow_dispatch`/`repository_dispatch`. When the last managed review was not clean, a forced re-review runs at **full** scope to re-establish a clean baseline (recovers a PR wedged in *Request changes*) | No | `false` |
| `rereview_label` | Label that, when added to a PR, forces a fresh review (add `labeled` to the workflow's `pull_request` types to enable). Self-authorizing — only write/triage can label. The action clears the label after an accepted attempt, even if it fails, but not on cancellation | No | `ai-review` |
| `ci_status_check` | Wait for all CI checks to reach a terminal state before starting the AI review. Default false — immediate review. | No | `false` |
| `ci_timeout_sec` | Maximum seconds to wait for CI checks to complete when ci_status_check=true. | No | `300` |
| `ci_interval_sec` | Seconds between CI status polls when ci_status_check=true. | No | `15` |
| `ci_skip_on_timeout` | If true, proceed with review after timeout instead of failing. | No | `true` |

</details>

## 📤 Outputs

| Output | Description |
|--------|-------------|
| `verdict` | `approve` or `request_changes` |
| `verdict_source` | `model`, `findings` (per `verdict_policy`), or `carry_forward` (a carried-forward blocker survived an incremental review) |
| `required_checks` | Required-check validation status: `complete`, `incomplete`, or `none` (validation did not run) |
| `review_route` | Model route used: `legacy` (routing off), `primary`, `smart`, or `escalated` |
| `escalation_reason` | Comma-separated escalation trigger names when `review_route` is `escalated` (empty otherwise) |
| `findings` | Normalized structured findings as a JSON array (`[]` when the model produced none) |
| `review_markdown` | Full markdown review body |
| `analysis_engine` | Model and endpoint that produced the final result, annotated with how it was chosen: `— fast route`, `— routed smart (risk match: …)`, `— escalated (…)`, or `— fallback (primary failed)`. Unannotated when routing is off |
| `should_review` | `true` when a new LLM review was run |
| `skip_reason` | Skip reason such as `diff-unchanged` |
| `diff_fingerprint` | Stable fingerprint of the current PR patch |
| `ci_status_skipped` | `true` if CI status check was skipped, `false` if it completed |
| `ci_status_final` | Final CI state (`success`/`failure`) when `ci_status_check` completed |
| `effective_review_scope` | Effective scope used: `full` or `incremental` |
| `previous_head_sha` | Previous head SHA when scope is `incremental` |
| `baseline_clean` | Whether the full-review baseline was clean (for verdict safety) |

## 📖 Usage recipes

### ☁️ Cloud model subscription

```yaml
name: AI PR Review

on:
  pull_request:
    types: [opened, reopened, synchronize, ready_for_review]

permissions:
  contents: read
  pull-requests: write

jobs:
  review:
    if: ${{ !github.event.pull_request.draft }}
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
          ai_model: gpt-4.1
          ai_api_key: ${{ secrets.OPENAI_API_KEY }}
          standards_file: CLAUDE.md
          publish_review_comment: "true"
```

### 🧠 Native Anthropic-compatible endpoint

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.anthropic.com/v1
    ai_api_format: anthropic
    ai_model: claude-sonnet-4-5
    ai_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
    ai_max_tokens: "8192"
    publish_review_comment: "true"
```

When `ai_api_format: anthropic` is set, the action posts to `/messages`, sends the `x-api-key` and `anthropic-version` headers, and parses only Anthropic `text` content blocks. Non-text blocks such as `thinking` are ignored so private reasoning is not copied into PR comments.

### 🛟 With a fallback model

```yaml
- uses: misospace/pr-reviewer-action@v1
  id: review
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    ai_fallback_base_url: https://api.openai.com/v1
    ai_fallback_api_format: openai
    ai_fallback_model: gpt-4.1-mini
    ai_fallback_api_key: ${{ secrets.OPENAI_API_KEY }}
```

### 🚦 Waiting for CI checks

Set `ci_status_check: true` to wait for all CI checks to reach a terminal state before starting the AI review. This ensures the review considers the final CI results rather than running against in-progress checks.

The per-check outcomes (name, status, conclusion) are also folded into the review corpus as a **CI Check Results** section, so the model cites real test/lint results instead of reporting them as "not verifiable". The reviewer never runs your test suite itself — that would mean executing untrusted PR code with the bot's token — it consumes the results your CI already produced in its own sandbox.

```yaml
- uses: misospace/pr-reviewer-action@v1
  id: review
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    ci_status_check: "true"
    ci_timeout_sec: "300"
    ci_interval_sec: "15"
    ci_skip_on_timeout: "true"
```

When `ci_skip_on_timeout: true` (the default), the action proceeds with the review after `ci_timeout_sec` even if checks are still running. Set it to `false` to fail the action on timeout instead. The `ci_status_skipped` and `ci_status_final` outputs indicate whether the CI wait completed and what the final state was.

### 🔁 Forcing a re-review

By default an unchanged PR is not re-reviewed — the precheck skips when the diff + config fingerprint matches the last managed review (`skip_if_diff_unchanged`). You'll want to re-review anyway when something the fingerprint can't see has changed: a model repointed behind a stable alias, updated standards, or a flaky first pass.

**Add the `ai-review` label to a PR and it re-reviews. That's it.** Enable it with a one-word addition to your existing review workflow:

```yaml
on:
  pull_request:
    types: [opened, reopened, synchronize, ready_for_review, labeled]   # ← add `labeled`
```

> **If your workflow uses `concurrency` with `cancel-in-progress: true`** (common), give `labeled`
> events their own group — otherwise an auto-applied label (e.g. Renovate adding labels at PR
> creation) spawns a `labeled` run that cancels the in-flight `opened` review, and the PR goes
> unreviewed:
>
> ```yaml
> concurrency:
>   group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}${{ github.event.action == 'labeled' && format('-label-{0}', github.run_id) || '' }}
>   cancel-in-progress: true
> ```

Nothing else changes. The action detects the label event itself: if the added label is the `rereview_label` (default `ai-review`) it forces a fresh review; any other label is ignored. After precheck accepts the request, the action **removes the label** at the end of the attempt even if analysis or publishing fails, so re-adding it triggers a retry. Cancelled runs leave the label alone. There's no second workflow, no command parsing, and no checkout/authorization dance — labels are inherently maintainer-only (only users with write/triage permission can apply them), and the trigger rides `pull_request`, so there's no privileged-checkout exposure.

Rename the trigger label with the `rereview_label` input if `ai-review` collides with an existing label. This repository's own [`ai-pr-review.yaml`](.github/workflows/ai-pr-review.yaml) uses exactly this wiring.

For non-interactive callers, `force_review: "true"` bypasses the guard directly — useful from a `workflow_dispatch` input or a `repository_dispatch` payload (both already require a write-scoped token to fire).

**Recovering a "stuck" PR.** With `publish_mode: review_verdict`, an incremental review can only approve on top of a *trusted clean full baseline* (verdict safety). So once any full review records issues, later pushes — which are incremental — cannot approve until a clean full review re-establishes the baseline. A forced re-review (the `ai-review` label, `workflow_dispatch`, or `repository_dispatch`) now handles this automatically: when the last managed review was **not clean**, the forced re-review runs at **full** scope so it re-examines the whole PR and can clear the baseline. (A forced re-review on an already-clean baseline stays incremental — there's nothing to reset.) So a PR wedged in *Request changes* after its findings are fixed recovers with a single re-label.

### 🧾 With evidence providers

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    evidence_providers_file: .github/pr-review-providers.json
    evidence_provider_timeout_sec: "30"
    evidence_provider_max_output_bytes: "20000"
    evidence_blocker_enforcement: "true"
```

Example provider config (`.github/pr-review-providers.json`):

```json
{
  "providers": [
    {
      "id": "version-compat",
      "command": ["python3", "scripts/check_version_compat.py"],
      "timeout_sec": 45,
      "max_output_bytes": 15000
    }
  ]
}
```

Provider commands can print plain text, or JSON with fields such as `severity` and `findings`. If `evidence_blocker_enforcement` is `true`, any provider output with blocker severity forces a `request_changes` verdict.

#### Evidence provider execution model

Evidence providers execute in the context of the **checked-out pull request code**. The command runs from the repository root with full access to the PR's working tree, environment variables, and installed tools. This means:

- Provider scripts reference files relative to the PR branch being reviewed, not the base branch.
- Commands have access to all repository files staged or committed in the PR.
- Environment variables set by the GitHub Actions runner (such as `GITHUB_TOKEN`, `HOME`, etc.) are available to provider commands.

**Argv arrays are strongly recommended over shell strings.** When `command` is an array like `["python3", "scripts/check.py"]`, the action invokes the process directly via `subprocess.run` with no shell interpretation. When `command` is a string, it runs through `bash -lc`, which introduces shell injection risks if any part of the command or environment is influenced by untrusted PR content.

#### Cross-repository (fork) behavior

Evidence providers are **disabled by default on cross-repository pull requests** (`evidence_enable_for_forks=false`). This prevents forked PRs from executing arbitrary scripts defined in the destination repository's config. Set `evidence_enable_for_forks: "true"` only when you trust fork contributors or run reviews in an isolated environment.

### 🛠️ With tool harness planning

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    tool_mode: native_loop
    tool_max_requests: "4"
    tool_planning_timeout_sec: "30"
    tool_planning_max_context_bytes: "50000"
    tool_planning_max_tokens: "400"
    tool_max_response_bytes: "12000"
    tool_allowed_gh_api_repos: "siderolabs/kubelet,siderolabs/talos"
    tool_request_timeout_sec: "20"
    tool_failure_enforcement: "true"
    tool_min_successful_requests: "1"
```

In `native_loop` mode the reviewing model uses its provider's native tool-calling API (OpenAI `tool_calls` / Anthropic `tool_use`). The tool schemas are sent with the request and the model holds the conversation: it issues a call, sees the result appended as a real tool-result turn, and decides the next call from what came back — so a chain like "read the machineconfig → extract the platform version → fetch that version's published compatibility matrix" is expressed natively, with each hop conditioned on the previous one's content rather than guessed up front. Each request receives an ephemeral note with the remaining call/turn/no-progress allowance. Successful duplicate calls replay the original bounded result without re-execution or budget charge. `tool_max_requests` is the exact execution cap and `tool_max_rounds` is the exact planning-turn cap; tool-only turns use the request budget and do not consume planning turns. Positive configured values are never clamped or raised automatically. `tool_loop_wall_clock_sec` covers exploration plus a reserved terminal synthesis phase (`tool_synthesis_timeout_sec`, `tool_synthesis_max_tokens`). The effective synthesis reserve is the smaller of the configured synthesis timeout and half the total wall clock, leaving time for both phases; configured and effective values are logged and shown in the step summary. Reaching a call, turn, no-progress, repetition, or exploration-time limit stops tool execution and triggers one tools-disabled, reasoning-enabled evidence synthesis turn before the strict verdict turn. Length-truncated analysis is retained as bounded internal synthesis input instead of restarting with a doubled output budget. Malformed, duplicate, and over-budget calls receive synthetic results but do not count as executions.

For intermediate OpenAI turns only, blank `content` falls back internally to nonblank `reasoning_content`, allowing servers such as LM Studio/Qwen to carry analysis into the next tool turn. Ordinary `content` always wins; Anthropic is unchanged; and final verdict parsing never consumes `reasoning_content`. Fallback reasoning is not copied into review markdown, logs, or action outputs. Streamed reasoning deltas are reassembled with the same boundary.

Before synthesis and verdict, older tool results are compacted while recent evidence remains detailed. The final strict request uses the full review corpus as space permits plus a concise synthesis memo and deterministic evidence ledger, reserving configured verdict-output space under `model_context_tokens`. The step summary and `tool-harness.json` expose configured/effective budgets, turn finish reasons, text sources, call dispositions, remaining allowance, synthesis status, and compaction telemetry. A useful voluntary no-tool analysis can serve as the memo; a blank no-tool turn still degrades safely to the corpus-only review. Loop turns stream by default (`ai_stream`). Supported tools are:

- `gh_api` with a repo-local path like `repos/owner/repo/pulls/123/files`
- `read_file` for files inside the checked-out repository
- `read_remote_file` for UTF-8 text in an explicitly allowlisted *other*
  repository, resolving a branch/tag to an immutable commit SHA; generic `gh_api` does not return file
  contents or Git blobs
- `web_fetch` for allowlisted hosts from `allowed_source_hosts`
- `web_search` and `web_fetch_search_result` for discovery and controller-routed
  retrieval; result IDs recheck website or repository permission independently
- `git_grep` for local repository content search
- `run_command` for a fixed catalog of named read-only commands

`run_command` never executes model-supplied shell text. The planner may only pick a command **name** from the built-in catalog, and the action runs the corresponding fixed argv (no shell involved):

| Command name | Executes |
| --- | --- |
| `git_status_short` | `git status --short` |
| `git_diff_stat` | `git diff --stat HEAD` |
| `git_diff_name_only` | `git diff --name-only HEAD` |

Any other command name is rejected with an error listing the catalog. Output is secret-masked and truncated to `tool_max_response_bytes` like every other tool result.

By default, tool harness execution is skipped on cross-repository PRs unless `tool_enable_for_forks` is set to `true`.

### 📐 Use repo-local review rules

If the destination repo has a `CLAUDE.md`, `claude.md`, `AGENTS.md`, or `.github/ai-review-rules.md`, the action can use that as review policy context.

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.openai.com/v1
    ai_model: gpt-4.1
    ai_api_key: ${{ secrets.OPENAI_API_KEY }}
    standards_file: ""
```

You can also pin a specific rules file:

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.openai.com/v1
    ai_model: gpt-4.1
    ai_api_key: ${{ secrets.OPENAI_API_KEY }}
    standards_file: .github/review-rules.md
```

### 🎯 Issue-first review workflows

If PRs are driven by detailed GitHub issues, include closing references such as `Fixes #40` or `Closes owner/repo#12` in the PR body. The action will fetch those issue bodies and include them in the review corpus so the model can compare the implementation against issue guidance and acceptance criteria.

### ✍️ Use a repo-local prompt file

If a repo wants more than policy context and needs to fully control the reviewer behavior, it can provide a prompt file:

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.openai.com/v1
    ai_model: gpt-4.1
    ai_api_key: ${{ secrets.OPENAI_API_KEY }}
    system_prompt_file: .github/pr-review-prompt.md
```

## 📣 Publishing & verdicts

### 📮 Publish modes

The action supports three publish modes via the `publish_mode` input:

| Mode | Behavior | Branch protection impact |
|------|----------|------------------------|
| 💬 `comment` | Posts a sticky PR comment with `<!-- ai-pr-reviewer -->` markers. The default mode. | 🟢 None — comments are advisory only |
| 📝 `review_comment` | Submits a non-blocking native PR review comment via `gh pr review --comment`. | 🟢 None — review comments don't affect status checks |
| ⚖️ `review_verdict` | Submits a native PR review verdict (`approve` or `request_changes`) via `gh pr review`. Affects branch protection and status checks. | 🔴 Yes — counts as a real review |

If a pending GitHub review blocks native specialist publication and cannot be
resumed for this run, the action leaves that draft alone and publishes the handoff
and findings as a regular PR comment. This fallback does not create a native
verdict or apply inline suggestions; the artifact records `published_fallback`.
With native cleanup enabled and `actions: read`, the publisher first tries to
discard an action-owned pending draft whose originating workflow attempt is
confirmed complete, then retries native publishing once. Drafts without verified
workflow provenance stay untouched.

### 🔑 Permissions per publish mode

Each publish mode requires different GitHub token permissions in your workflow:

| Publish mode | Required permissions | Notes |
|---|---|---|
| `comment` | `contents: read`, `pull-requests: write` | The action posts a managed comment using the existing sticky-comment behavior. `pull-requests: write` is needed for the token to create/edit PR comments. |
| `review_comment` | `contents: read`, `pull-requests: write` | Submits non-blocking native review comments via `gh pr review --comment`. The token must have `pull-requests: write`. |
| `review_verdict` | `contents: read`, `pull-requests: write` | Submits native approve or request-changes verdicts. Requires `pull-requests: write` and may additionally require the **Allow GitHub Actions to create and approve pull requests** setting (see below). |

All modes require `contents: read` for the action to access repository files during review.

### ✅ Native PR review verdicts

When `publish_mode=review_verdict` is set, the action submits a native GitHub PR review (`approve` or `request_changes`) instead of posting a comment. This integrates with branch protection rules and status checks.

**Approval guardrails:**

- `allow_approve` defaults to `false`. The model's approve verdict will be blocked unless this input is explicitly set to `true`.
- `approve_forks` defaults to `false`. Even when `allow_approve=true`, native approvals are blocked for cross-repository (fork) PRs unless this is also set to `true`.
- If evidence provider enforcement or tool harness failure enforcement modified the verdict to `request_changes`, approval is automatically blocked.
- The review body must be non-empty for an approval to be submitted.

> [!WARNING]
> Native approvals can affect branch protection rules and automerge pipelines. Enable `allow_approve` only when you understand the implications for your repository's merge policy.

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.openai.com/v1
    ai_model: gpt-4.1
    ai_api_key: ${{ secrets.OPENAI_API_KEY }}
    publish_mode: review_verdict
    allow_approve: "true"
```

#### Example: full workflow with `publish_mode=review_verdict`

```yaml
name: AI PR Review (native verdicts)

on:
  pull_request:
    types: [opened, reopened, synchronize, ready_for_review]

permissions:
  contents: read
  pull-requests: write

jobs:
  review:
    if: ${{ !github.event.pull_request.draft }}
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
          ai_model: gpt-4.1
          ai_api_key: ${{ secrets.OPENAI_API_KEY }}
          publish_review_comment: "true"
          publish_mode: review_verdict
          allow_approve: "true"
```

> [!NOTE]
> This workflow requires the **Allow GitHub Actions to create and approve pull requests** setting to be enabled for your repository or organization. Without it, native approvals will fail with a 403 error even though `pull-requests: write` is granted.

This configuration allows the AI to submit native approvals when its verdict is `approve`. Fork PRs are still blocked from approval unless `approve_forks` is also set to `"true"`.

#### Why approvals may fail even with `pull-requests: write`

Even when your workflow grants `pull-requests: write`, native PR review verdicts (approve/request-changes) may fail silently or error out because of **GitHub Actions repository settings**:

1. **Allow GitHub Actions to create and approve pull requests** — This organization or repository setting must be enabled for Actions to submit native approvals. Without it, the `gh pr review --approve` command will fail with a 403 error from the GitHub API. You can find this setting under:
   - **Repository**: Settings → Actions → General → "Allow GitHub Actions to create and approve pull requests"
   - **Organization**: Settings → Actions → Organization permissions → "Allow GitHub Actions to create and approve pull requests"

2. **Branch protection rules** — If branch protection requires a review from a specific user or team, the AI's approval may not satisfy that requirement. The PR will still show `request_changes` until the required reviewer approves.

3. **Fork PRs without `approve_forks: true`** — Approvals from fork PRs are blocked by default unless `approve_forks` is explicitly set to `"true"`.

When approval is blocked, the action always submits a `request_changes` verdict with an explanation in the review body rather than failing silently.

### 💬 Non-blocking review comments

When `publish_mode=review_comment` is set, the action submits a non-blocking native PR review comment via `gh pr review --comment`. This gives you a GitHub-native review entry in the PR's conversation thread without affecting branch protection or status checks.

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: https://api.openai.com/v1
    ai_model: gpt-4.1
    ai_api_key: ${{ secrets.OPENAI_API_KEY }}
    publish_mode: review_comment
```

### 🧹 Native review cleanup

When `publish_mode` is set to `review_comment` or `review_verdict`, the action creates a new submitted native PR review on every run. Without cleanup, old AI reviews pile up in the PR timeline and make the conversation noisy.

By default, the action automatically cleans up previous managed native reviews for `review_comment` and `review_verdict` modes. The `cleanup_previous_native_reviews` input controls this behavior:

For **specialist reviews**, the native review body contains the complete human
handoff, reviewed head, scope, and run link; findings remain attached as inline
review comments. There is no additional sticky handoff in native modes. A full
review minimizes earlier owned specialist reviews and legacy sticky handoffs as
outdated **only after the replacement review is confirmed submitted**. Their
original text and finding threads remain intact. Incremental reviews retain the
previous full review instead of implying that a partial review supersedes it.
Retries of the same publication reuse the existing review.

When a later run confirms that an old access request is now authorized by its
effective repository/source policy, it prepends an **access granted** note with
the confirming run and head, then minimizes that comment as resolved. The entire
original request remains unchanged, including its historical pending-access
wording. This confirms authorization only—not successful retrieval or resolution
of the underlying review question. Unrecognized or still-denied requests remain
untouched; absence from a later run's request list is not an authorization grant.

- `auto` (default): enables cleanup for `review_comment` and `review_verdict` modes, disabled for `comment` mode (which already edits one sticky comment in place).
- `true`: always enable cleanup regardless of publish mode.
- `false`: disable cleanup entirely.

For single-model reviews, the existing cleanup process is:

1. Identifies previous managed AI reviews from the current authenticated actor that carry the `<!-- ai-pr-reviewer -->` marker.
2. Dismisses old approval or request-changes verdict reviews when permissions allow, so stale verdicts stop counting toward branch protection.
3. Updates the body of old managed reviews to a compact "Outdated: superseded by a newer automated review." stub.

Old reviews may still exist in the PR timeline, but they are visually minimized and explicitly marked as outdated. Human reviews and unmarked bot reviews are never modified.

Cleanup and dismissal failures produce warnings but do not prevent posting the new review. If you need to grant additional permissions for dismissal:

```yaml
permissions:
  contents: read
  pull-requests: write
```

The `pull-requests: write` permission is required for both posting reviews and dismissing them. On protected branches or stricter repositories, GitHub may require repository admin permissions or explicit review-dismissal settings to be enabled for the app/token.

### 🧩 Structured findings and verdict policy

The model may return an optional `findings` array alongside the verdict — concrete, located issues:

```json
{
  "verdict": "request_changes",
  "review_markdown": "...",
  "findings": [
    {"severity": "blocker", "category": "security", "file": "app/serve.py", "line": 42,
     "message": "Resolved path is not checked against the data root before opening."}
  ]
}
```

Findings are normalized (severities mapped to `blocker`/`major`/`minor`/`info`, malformed entries dropped) and exposed as the `findings` output. **Absence is fine** — weaker local models that only produce `verdict`/`review_markdown` keep exactly the previous behavior.

With `verdict_policy: findings_severity_gated`, the verdict is derived deterministically from the findings instead of trusting the model's headline call: `request_changes` iff any blocker-severity finding exists, otherwise `approve`. When no findings were produced, the model's verdict is used (the `verdict_source` output tells you which path applied). Enforcement settings (`evidence_blocker_enforcement`, tool-failure enforcement) still run afterwards and can force `request_changes`.

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    ai_response_format: json_schema   # schema includes the findings array
    verdict_policy: findings_severity_gated
```

### 📍 Inline review comments from findings

With `inline_findings: "true"` and a native publish mode, findings that carry a `file` + `line` anchoring to the PR diff are attached as **line-anchored review comments**:

- `publish_mode: review_verdict` — the approve/request_changes review itself carries the inline comments (`comments[]` on the reviews API). If GitHub rejects the payload (e.g. an anchor raced a new push), the action falls back to the plain review, so publishing never fails because of inline findings.
- `publish_mode: review_comment` — specialist reviews put the handoff and inline comments in one native `COMMENT` review; single-model reviews retain the existing sticky-summary plus native-inline-review behavior. Managed reviews can be marked superseded by subsequent runs.
- `publish_mode: comment` — ignored.

Anchors are validated against the diff before submission (GitHub only accepts comments on lines present in the diff); findings without a valid anchor stay in the review body. Comment bodies are secret-masked and @-mention-neutralized like all published output, and capped by `inline_findings_max` (default 20).

**Thread lifecycle on re-review.** Each inline comment carries a hidden content fingerprint of its finding. On a later incremental review, the action matches existing review threads by that fingerprint and keeps them alive instead of stacking duplicates:

- A carried finding the model answered with `resolution: resolved` (the same fail-closed rule that drives the verdict) gets its thread **resolved** via the GraphQL `resolveReviewThread` mutation.
- A carried finding that survives (`still_open`, `not_verifiable_from_delta`, or unanswered) gets a short **reply on its existing thread** ("Still open after this push…") instead of a fresh duplicate anchored comment. Replies are stamped with the head SHA, so a re-run on the same push never posts the same follow-up twice, and are capped by `inline_findings_max`.
- A still-open carried finding whose thread no longer exists falls back to a fresh anchored comment as before.

Best-effort throughout: API failures (e.g. read-only tokens on fork PRs) warn and never fail the publish.

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1
    ai_model: qwen3-32b
    publish_mode: review_verdict
    verdict_policy: findings_severity_gated
    inline_findings: "true"
```

## 🧭 Routing & escalation

### ⚡ Fast/smart model routing

With `review_routing_mode: auto`, the deterministic classification decides which model reviews the PR — boring PRs go to a fast/local model, scary ones go straight to a smarter model:

```yaml
- uses: misospace/pr-reviewer-action@v1
  with:
    github_token: ${{ secrets.GITHUB_TOKEN }}
    ai_base_url: http://llama-server.internal:8080/v1   # fast (default = primary)
    ai_model: qwen3-32b
    ai_smart_base_url: https://api.anthropic.com/v1
    ai_smart_api_format: anthropic
    ai_smart_model: claude-sonnet-4-6
    ai_smart_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
    review_routing_mode: auto
```

Routing rules:

- A PR whose `pr_kind` **or** any `risk_flags` entry matches `escalate_on_risk_flags` routes to the **smart** model; everything else routes to the **fast** model.
- The fast config defaults to the primary `ai_*` inputs; the smart config's endpoint/format/key default to those same primary inputs, but the smart **model** is opt-in via `ai_smart_model` and is never the fallback model. If a risky PR is detected but no smart model is configured, the review stays on the fast model (logged, never fails).
- `off` (the default) preserves the existing primary/fallback behavior exactly (`review_route` output reports `legacy`).
- The retry and failure-fallback machinery is unchanged — routing only picks which model it talks to.
- The chosen route appears in the `review_route` output, the step summary, and the managed metadata marker; routing config is part of the precheck fingerprint, so changing it forces a fresh review.

### 🪜 Escalation of insufficient fast reviews

In `auto` mode, a fast review can also be **escalated after the fact**: the action evaluates the raw fast output and re-runs the review on the smart model when any enabled trigger fires:

- `escalate_on_fast_request_changes` — the fast model wants changes; let the smart model confirm or overturn before a human is summoned.
- `escalate_on_incomplete_required_checks` — the fast review never discussed one of the classifier's required checks.
- `escalate_on_fast_low_confidence` — the review is very short or carries a populated "Unknowns or Needs Verification" section. The length floor is diff-aware: a diff of ≤10 changed lines only needs an 80-char review (a correct review of a one-line renovate bump is short — escalating it wastes a smart-model run on exactly the PRs least worth one), while larger diffs keep the 200-char floor.
- `escalate_on_tool_or_evidence_blockers` — evidence providers reported a blocker, or tool requests executed and every one failed.
- `escalate_on_tool_planning_failure` (default **false**) — the harness planning call failed before any tools ran. Off by default because a planning failure means the review proceeded with less evidence (the same situation as `tool_mode: off`), not that the PR is risky; the failure is still recorded in the step summary.
- `escalate_on_dirty_baseline` — this is an incremental review and the previous review found issues; judging whether the delta resolves them is run on the smart model.

Only the **final** review is published. The primary result is kept on the runner as `ai-output.primary.json` for debugging; if the smart model fails, the primary review is published instead (never a failed run because of escalation). `review_route` reports `escalated` and `escalation_reason` lists the trigger names; both also land in the step summary and the managed metadata marker, and the published review's `_Analysis engine:_` line carries the same story in human-readable form (`— routed smart (risk match: …)` vs `— escalated (…)` vs `— fallback (primary failed)`), so you can tell a deliberate smart review from an escalation or an availability fallback at a glance. Worst case is two model calls per review — the unchanged-diff skip and incremental scope keep that bounded.

## 💾 Token-saving with incremental reviews

When `review_scope: auto` (the default), the action performs a full PR review on the first run. On subsequent pushes to the same PR, it attempts an **incremental review** that only analyzes the delta since the last managed review. This can significantly reduce token usage for large PRs with multiple commits.

Key behaviors:

- **First run**: Full PR review (same as before).
- **Later pushes**: Incremental review of only new changes.
- **Fallback**: Automatically falls back to full review when incremental comparison is unsafe (force-push, rebase, base branch change, missing metadata, etc.).
- **Verdict safety**: With `publish_mode: review_verdict`, approvals based on incremental reviews require a trusted clean full-review baseline. If the baseline is dirty, a forced re-review (the `ai-review` label) escalates to full scope to re-establish it — see [Forcing a re-review](#-forcing-a-re-review).
- **Carried-forward findings (cumulative verdict)**: when a review requests changes, its findings are persisted in the managed metadata marker (`open_findings`). The next incremental review receives them as a high-priority corpus section and must answer each with a `resolution`: `resolved`, `still_open`, or `not_verifiable_from_delta`. Findings the model does not convincingly resolve survive into the new review's `findings` output, and a surviving blocker forces `request_changes` (`verdict_source: carry_forward`) — fixing one of three blockers cannot rubber-stamp the other two. The published review lists what this push resolved and what is still open, so the latest review always reflects total PR state (useful since superseded reviews are dismissed and hidden).
- **Cross-run evidence memory (`tool_mode: native_loop`)**: a native_loop review gathers evidence with read-only tools (reading configs, fetching support matrices). A compact digest of that evidence is persisted in the same metadata marker (`evidence_digest`, tagged with the head SHA it was gathered at). The next incremental review receives it as a corpus section and reuses it — re-verifying only what the delta touched — instead of re-running the same reads and fetches. On by default (`tool_evidence_memory`); the framing is fail-safe (prior evidence is context, not ground truth, and may be stale).
- **Header**: incremental reviews are titled `# AI Automated Review (incremental)`.

You can force specific behavior:

```yaml
# Always do full reviews (original behavior)
- uses: misospace/pr-reviewer-action@vX.Y.Z
  with:
    review_scope: full

# Always attempt incremental (falls back safely)
- uses: misospace/pr-reviewer-action@vX.Y.Z
  with:
    review_scope: incremental
```

## Local model competition

For pinned PRs with published ground truth, use the [ReviewBench adapter](docs/evaluations/reviewbench.md).

Use [the example config](examples/competition.json) to benchmark local models on one GitHub pull request, including a closed or merged PR. Install PyYAML in your Python environment and have Git, GitHub CLI, and a Linux Docker engine available. Set `GH_TOKEN` to a read-only token with access to the target PR and any repository data the reviewer needs.

```powershell
python -m pip install PyYAML
python scripts/competition.py examples/competition.local.json
```

Copy the example to `examples/competition.local.json` and update its PR URL and model commands. The runner fetches the PR head and base commits from GitHub inside Docker and creates a fresh checkout for each attempt. The token needs read access to repository contents and pull requests. The runner reads the head commit's `.github/workflows/ai-review.yml` by default. Set `workflow_file` to use another workflow with a single `pr-reviewer-action` step. Its review inputs provide the defaults, then the config's shared `inputs` and each model's `inputs` override them. The runner uses the reviewer code from this checkout and the digest-pinned movieHRdb runtime by default. Set `image` to choose another compatible image.

- Set `inputs.search_url` to the search endpoint reachable inside Docker, or provide the workflow variable through `variables`. The example leaves search unset. For values such as `ai_api_key`, use `{"env": "MY_MODEL_API_KEY"}` to read a credential from the host environment.
- Specialist reviews in competition mode use the policy at the PR head. To select a different policy file within that checkout, set `inputs.review_policy_file` in the shared config or per model. The run records the configured file, and the attempt summary records the effective policy digest and authorization when the specialist artifact is available.
- To trial a policy on an unchanged historical PR, set the top-level `"policy_file": "../my-review-policy.json"`. This host file is resolved relative to the config and replaces `inputs.review_policy_file` for every model in the run. The runner snapshots it once, stages a copy after each pinned checkout, and records the snapshot's SHA-256 in `run.json`.
- For Qwen 4 on ik_llama endpoints that require `off`, set `"ai_no_reasoning_effort": "off"` in that model's `inputs`. Keep `ai_reasoning_effort` set to the desired value for regular turns, such as `high`.
- Set `evidence_providers_file` explicitly in the local config if you trust that file at the PR head and want to run its commands. The other review tools and live enrichment use the workflow settings.
- `ready_url` is probed from the host. `ai_base_url` is used from inside Docker, so use a hostname or address that reaches the host server from your Docker engine. Readiness uses a successful HTTP response and sends no inference request.
- Use a foreground `start` command as an argument list. An optional `stop` argument list runs before advancing to the next model. Without it, the runner terminates the foreground process. Set `cwd` relative to the config to run both commands from a different directory. Set `server_log` relative to that working directory to copy a separate server log after shutdown.
- `attempts` defaults to one. The process stays up between attempts. `startup_timeout_sec` defaults to 300 and `review_timeout_sec` to 10800. For model-to-model comparisons, point any configured specialist, routing, and fallback model inputs at the same model being benchmarked.
- Windows stays awake through the run. Set `shutdown_after_run` to `true` for the one-minute countdown with **Shut down now** and **Cancel**. Closing the window also cancels shutdown. The window appears after the final model is cleaned up, including when some review attempts failed.

Results go under a timestamped directory inside `output_dir`. Start with `summary.json` for attempt status, timing, verdict, and available usage data. `grading/` contains the PR context and reviews keyed by anonymous run ID. Model folders contain console logs, step outputs, and per-attempt workspaces with the checked-out source and full reviewer artifacts. Allow disk space for a checkout per attempt. The container runs the review itself with live enrichment and tools, and omits the action's GitHub publishing stages.

## 🔧 Local model troubleshooting

The action is designed local-model-first (ollama, llama.cpp, vLLM, or anything behind an OpenAI/Anthropic-compatible proxy like LiteLLM). The settings below cover the failure modes that come up most often with self-hosted endpoints.

### 🌐 Base URL examples

`ai_base_url` must point at the **OpenAI-compatible base** (the action appends `/chat/completions`, or `/messages` for `ai_api_format: anthropic`):

```yaml
# ollama on the same runner/host (note the /v1 — ollama's native API is not OpenAI-compatible)
ai_base_url: http://localhost:11434/v1

# ollama on another host on your network
ai_base_url: http://192.168.1.50:11434/v1

# llama.cpp llama-server
ai_base_url: http://llama-server.internal:8080/v1

# vLLM
ai_base_url: http://vllm.internal:8000/v1

# LiteLLM proxy (set ai_api_format to match the route's format; openai is typical)
ai_base_url: http://litellm.internal:4000/v1
```

Self-hosted runners must be able to reach the endpoint — GitHub-hosted runners cannot reach `localhost` or LAN addresses on your network. Leave `ai_api_key` unset if the endpoint is unauthenticated; nothing is sent in that case.

### 📏 Right-size the context budget with `model_context_tokens`

The named `context_limit_mode` budgets assume large cloud-model windows (`normal` is roughly 55–70k tokens of corpus). Local models commonly run 8k–32k windows, and an overflowing prompt fails in confusing ways: the server returns `context length exceeded` (visible in the action log thanks to error-body preservation), or worse, silently truncates the prompt and the model returns malformed or irrelevant JSON.

Set `model_context_tokens` to the window you actually serve the model with (e.g. ollama's `num_ctx`, llama.cpp's `--ctx-size`, vLLM's `--max-model-len`):

```yaml
model_context_tokens: "16384"   # derive corpus/diff/file budgets from the real window
ai_max_tokens: "2048"           # reserved for the model's reply within that window
```

The action reserves `ai_max_tokens` plus prompt headroom and converts the rest to byte budgets conservatively (~3 bytes/token). Check the run's step summary: it shows the active budget and whether the diff/corpus were truncated.

### 🧱 Get reliable JSON out of small models with `ai_response_format`

Small models often wrap their JSON in prose or markdown fences. The parser tolerates a lot, but structured output is more reliable when the server supports it:

```yaml
ai_response_format: json_object   # broad support: ollama, vLLM, llama.cpp server, LiteLLM
# or, where supported (enforces the exact verdict/review_markdown schema):
ai_response_format: json_schema   # vLLM guided decoding, llama.cpp grammars, newer servers
```

If the endpoint rejects the request after enabling this (HTTP 400 mentioning `response_format`), the server does not support that mode — drop back to `json_object` or `off`. Ignored entirely for `ai_api_format: anthropic`.

LM Studio with Qwen 3.6 can keep reasoning enabled during native tool exploration while disabling it only for strict verdict serialization:

```yaml
ai_api_format: openai
ai_response_format: json_schema
ai_reasoning_effort: ""
ai_verdict_reasoning_effort: none
```

### ⏱️ Timeouts, streaming, and retries

- **Slow prompt eval** (big corpus, CPU offload): raise `ai_request_timeout_sec` (default 300). The tool-planning call is non-streaming and has its own `tool_planning_timeout_sec` — raise it too if planning times out.
- **Proxies with idle-read timeouts** (e.g. Cloudflare's ~100s edge timer): keep `ai_stream: "true"` (the default) so bytes flow before the timer fires.
- **Models that reject sampling params**: set `ai_temperature: ""` to omit the field entirely; set `ai_tokens_param: max_completion_tokens` for newer OpenAI reasoning models.
- **Endpoint not always up** (homelab): configure `ai_fallback_base_url`/`ai_fallback_model` (e.g. a small cloud model) or set `on_model_failure: notice` so the PR gets a visible explanation instead of a bare red check.
- **Don't burn 10 minutes on a dead endpoint**: the defaults (`ai_primary_retries: "8"`, 15s delay with backoff, 300s request timeout) are tuned for flaky-but-alive endpoints and can spend ~10 minutes before giving up. If your endpoint is either up or down (typical homelab), use a low-retry profile:

```yaml
ai_primary_retries: "2"
ai_primary_retry_delay_sec: "5"
ai_connect_timeout_sec: "10"
on_model_failure: notice   # visible explanation instead of a long red check
```

### 🩺 Quick symptom table

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `curl transport error (exit 7)` in logs | endpoint unreachable from the runner | check `ai_base_url`, runner network, server is listening |
| HTTP 404 from the endpoint | base URL missing `/v1` (ollama) or wrong `ai_api_format` | use the OpenAI-compatible base path |
| `context length exceeded` in the logged error body | corpus exceeds the served window | set `model_context_tokens` (and/or lower `ai_max_tokens`) |
| Verdict parse failures, retries, then fallback | model wraps JSON in prose | set `ai_response_format: json_object` |
| Reviews time out behind a proxy | idle-read timer on non-streamed response | keep `ai_stream: "true"` |
| HTTP 400 mentioning `temperature` | model rejects non-default sampling | `ai_temperature: ""` |

## 📝 Notes

- **Reserved comment markers**: The managed PR comment uses HTML comment markers for internal metadata. These are reserved and must not appear in model-generated review markdown:
  - `<!-- ai-pr-review-fingerprint:<value> -->` — stable patch + config fingerprint used by the precheck to skip unchanged diffs.
  - `<!-- ai-pr-review-sha:<sha> -->` — PR head SHA used to detect out-of-date reviews.

  The action strips any matching markers from model output before publishing (see `scripts/strip_metadata_markers.py`). The precheck parser reads only the **first** occurrence of each marker for defense in depth.
- `ai_api_format=openai` posts to `/chat/completions` and parses `choices[0].message.content`.
- `ai_api_format=anthropic` posts to `/messages` and parses only `content[]` blocks where `type == "text"`.
- The tool harness planner uses the primary `ai_api_format`; fallback settings apply only to the final review call.
- `system_prompt` takes precedence over `system_prompt_file`.
- `system_prompt_file` takes precedence over the bundled generic prompt.
- With `system_prompt_mode: append`, the supplied prompt does not replace the default — it is appended to the conditionally-assembled bundled default as a repo-specific addendum, so you can add conventions without copying (and re-syncing) the whole default.
- `standards_file` is optional; if blank, the action checks `standards_file_candidates` in order and uses the first file found. `AGENTS.md` is checked first by default, then `CLAUDE.md`, making the action compatible with both Claude Code and non-Claude Code setups.
- By default, the action computes a stable patch fingerprint with `git patch-id --stable` and skips the LLM call when that fingerprint matches the most recent managed review comment. This avoids token spend on rebases and other history-only changes.
- `publish_review_comment` uses `gh pr comment --edit-last --create-if-none`, so the comment is managed by the token identity used in the workflow.
- `context_limit_mode` reduces the amount of PR data sent to the LLM. Use `minimal` for models with very small context windows. This skips nothing but truncates more aggressively.
- Large diffs are rendered through `review_diff_priority_file` when present. The file contains `rules` with `glob` (or `globs`), `priority`, optional `category`, and optional `max_bytes`; lower priorities are selected first. The built-in ordering favors orientation/docs, contracts, configuration, build manifests, schemas, tests, and normal source; lockfiles are deliberately a late tier because they are usually noisy. Rules only reorder or quota paths already present in the authoritative PR diff and cannot grant additional repository or web access. Omitted sections are listed in the changed-file index and marked in the diff.

Example `.github/ai-review-diff-priorities.json`:

```json
{
  "rules": [
    {"glob": "docs/**/*.md", "priority": 5, "max_bytes": 40000},
    {"glob": "src/**/*.py", "priority": 15},
    {"glob": "**/*_generated.*", "priority": 90, "max_bytes": 8000}
  ]
}
```
- `evidence_providers_file` accepts JSON only. It can be either an object with `providers: []` or a top-level provider array.
- Provider `command` accepts either a shell string (executed via `bash -lc`) or an argument array (invoked directly). **Argv arrays are strongly recommended** to avoid shell injection risks. Each provider can override `timeout_sec` and `max_output_bytes`.
- Provider output is appended to the review corpus under an `Evidence Providers` section.
- `tool_mode=native_loop` lets the model gather read-only evidence via native tool calls before producing the verdict (bounded by `tool_max_requests`, `tool_max_rounds`, and `tool_loop_wall_clock_sec`); a model that issues no tool calls degrades to a corpus-only review.
- Tool harness output is appended to the review corpus under `Tool Harness Findings`.
- Tool harness planning treats corpus content as untrusted data and uses strict tool/path/host allowlists with output redaction. The `run_command` tool does not execute arbitrary shell text; it accepts only named read-only command definitions (`git_status_short`, `git_diff_stat`, `git_diff_name_only`) and runs them argv-only without `bash -lc`.
- Evidence providers and tool harness are both disabled by default on cross-repository PRs (`*_enable_for_forks=false`).
- `gh_api` defaults to current-repo metadata only. Use `tool_allowed_gh_api_repos` to allow specific upstream repositories. A specifically named entry also enables `read_remote_file`, which resolves branches/tags once per session, reads UTF-8 text at the resulting immutable commit, and refuses the repository under review. Generic `gh_api` rejects file-content and Git-blob endpoints. `*` broadens metadata access only and never grants remote source-text access. See [search retrieval and revision rules](docs/review-policy-authoring.md#search-results-and-retrieval).
- For local models, reduce `tool_planning_max_context_bytes` and `tool_planning_max_tokens`, and increase `tool_planning_timeout_sec` as needed.
- Set `tool_failure_enforcement=true` to fail closed when tool harness planning fails or when every tool request fails.
- Use `tool_min_successful_requests` (for example `1`) to enforce a minimum successful tool-evidence threshold when the planner attempted tool requests.
- Model requests use `curl -q` so user-level `.curlrc` timeouts do not unexpectedly cancel long-running local model calls.

## ✅ Validation

This repo includes a local smoke test that exercises the action logic against a real GitHub pull request while using a mock OpenAI/Anthropic-compatible API server.

Run it with a specific PR:

```bash
PR_NUMBER=6757 tests/smoke_test.sh
```

Or let it pick the most recent open PR in `misospace/pr-reviewer-action`:

```bash
tests/smoke_test.sh
```

The smoke test validates:

- GitHub PR data collection through `gh`
- review corpus assembly
- OpenAI-compatible `chat/completions` and Anthropic-compatible `messages` response parsing
- output parsing and action output generation

Copyable workflows are included in [`examples/`](examples):

- [`examples/workflow-self-hosted.yml`](examples/workflow-self-hosted.yml)
- [`examples/workflow-cloud.yml`](examples/workflow-cloud.yml)

## 📌 Version pinning and releases

The action is versioned via Git tags (e.g., `v1.2.4`). The examples in this README use `@v1` as a shorthand; in production workflows, pin to a specific version tag or commit SHA for reproducible runs:

```yaml
# Pin to a specific release tag (recommended)
- uses: misospace/pr-reviewer-action@v1.2.4

# Pin to a specific commit (most stable during development)
- uses: misospace/pr-reviewer-action@d1a7753252a7d9d1e999ae53824e5e43587c8130 # v1.2.4
```

### 🔒 Self-review version pinning

This repository's own self-review workflow (`.github/workflows/ai-pr-review.yaml`) pins the action to a specific commit SHA rather than `@v1` or `@main`. This ensures the self-review process uses a known-good, tested version while new changes are developed on `main`. After a release is cut and tagged, the self-review workflow is updated to pin the new tag.

### 🗓️ Release cadence

Releases are cut when features or fixes are ready. The `v1.x.y` scheme follows semver:

- **Patch** (`y`): bug fixes and minor improvements
- **Minor** (`x`): new features, backward-compatible changes
- **Major** (`v1` → `v2`): breaking changes to inputs/outputs or behavior

To stay current, subscribe to [GitHub Releases](https://github.com/misospace/pr-reviewer-action/releases) or enable Renovate to track the `misospace/pr-reviewer-action` dependency.

## 🔐 Security

See [SECURITY.md](SECURITY.md) for the threat model, controls, and operational guidance.

## 📄 License

[MIT](LICENSE)

---

<div align="center">

Built for homelabs and production alike — if this action reviews your PRs well, consider **[starring the repo ⭐](https://github.com/misospace/pr-reviewer-action)**

<sub>[⬆ Back to top](#-pr-reviewer-action)</sub>

</div>
