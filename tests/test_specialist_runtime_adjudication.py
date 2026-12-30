from __future__ import annotations

from dataclasses import replace

import pytest

from pr_reviewer.specialist_runtime.adjudication import (
    AdjudicatedReview,
    ReviewHandoffContext,
    ReviewOrientationTopic,
    adjudicate_candidates,
    apply_runtime_verdict_policy,
    build_review_handoff,
    build_review_notes,
    consolidate_candidates,
    concise_finding_text,
    project_review_handoff,
)
from pr_reviewer.specialist_runtime.evidence import EvidenceStore
from pr_reviewer.specialist_runtime.types import (
    CandidateFinding,
    CoverageObligation,
    ReviewNoteKind,
    FindingRemediation,
)


CHANGED_FILES = ("src/store.py",)


def test_project_policy_suggestions_are_bounded_unanchored_advice():
    from pr_reviewer.github_review_notes import normalize_note

    notes = build_review_notes(
        AdjudicatedReview(), EvidenceStore(), obligations={}, changed_files=(
            "packages/store/src/store.py", "packages/store-old/src/app.py",
            "components/web/main.py", "components/api/main.py", "components/worker/main.py",
        ),
        policy_file=".github/custom-policy.json",
        project_policy_suggestions=(
            {"path_prefix": "../packages", "reason": "Not repository relative"},
            {"path_prefix": "packages/*", "reason": "Only literal directory paths are accepted"},
            {"path_prefix": "components/we", "reason": "Only descendant paths match"},
            {"path_prefix": "packages/store", "reason": "Own manifest <script> and token=private"},
            {"path_prefix": "packages/store", "reason": "Duplicate should be ignored"},
            {"path_prefix": "components/web", "reason": "Web component"},
            {"path_prefix": "components/api", "reason": "API component"},
            {"path_prefix": "components/worker", "reason": "Fourth valid suggestion"},
        ),
    )
    assert len(notes) == 3
    assert all(note.kind is ReviewNoteKind.PROJECT_POLICY_SUGGESTION for note in notes)
    assert all(not note.file and not note.severity for note in notes)
    store = next(note for note in notes if "packages/store/**" in note.markdown)
    assert ".github/custom-policy.json" in store.markdown
    assert "Own manifest &lt;script&gt;" in store.markdown
    assert "token=private" not in store.markdown
    assert "Duplicate should be ignored" not in store.markdown
    assert all("components/worker/**" not in note.markdown for note in notes)
    published = normalize_note(store)
    assert published.kind is store.kind and published.fingerprint == store.fingerprint
    assert published.anchor is None and not published.actionable


@pytest.mark.parametrize("contradiction", [False, True])
def test_search_discovery_cannot_support_finding_even_when_critic_keeps_it(contradiction):
    store, source_id = _store()
    search = store.add_tool_result(
        session_id="session-1", tool="web_search", arguments={"query": "artifact permissions"},
        result={"status": "ok", "content": {
            "kind": "search_discovery", "evidentiary": False,
            "approved": [{"url": "https://docs.github.com/en/rest/orgs/artifact-metadata",
                          "snippet": "Artifact metadata repository permissions (write)"}],
        }},
    )
    candidate = _candidate(
        evidence_ids=(source_id,) if contradiction else (source_id, search.id),
        contradicting_ids=(search.id,) if contradiction else (),
    )
    result = _adjudicate((candidate,), {"actions": [
        {"candidate_id": candidate.candidate_id, "action": "keep"},
    ]}, store)
    assert not result.accepted
    assert result.dispositions[0].reason == "discovery-only-evidence"


def _obligation(
    obligation_id: str = "obligation-1",
    *,
    category: str = "implementation",
    scope: tuple[str, ...] = ("src/store.py",),
    risk_tier: str = "normal",
    unresolved_policy: str = "record_unknown",
) -> CoverageObligation:
    return CoverageObligation(
        obligation_id=obligation_id,
        origin="topology",
        subject="store behavior",
        required_evidence_categories=(category,),
        satisfaction_predicates=("recorded_evidence",),
        risk_tier=risk_tier,
        unresolved_policy=unresolved_policy,
        scope=scope,
        mandatory=True,
    )


def _obligations(*items: CoverageObligation) -> dict[str, CoverageObligation]:
    values = items or (_obligation(),)
    return {item.id: item for item in values}


def _candidate(
    candidate_id: str = "candidate-1",
    *,
    claim: str = "A retry can duplicate the write",
    location: str = "src/store.py:41",
    category: str = "database",
    evidence_ids: tuple[str, ...] = (),
    contradicting_ids: tuple[str, ...] = (),
    obligation_ids: tuple[str, ...] = ("obligation-1",),
    severity: str = "major",
    causal_chain: str = "The retry repeats a write after an ambiguous response.",
    consequence: str = "A user action can be persisted twice.",
    manual_validation: str = "Force an ambiguous retry and verify exactly one write is persisted.",
    confidence_rationale: str | None = None,
) -> CandidateFinding:
    rationale = confidence_rationale or (
        "consequence_support:reachable_input_path; "
        f"evidence_ids={','.join(evidence_ids)}; "
        "input=ambiguous response; condition=retry repeats a write; "
        "outcome=A user action can be persisted twice"
    )
    return CandidateFinding(
        candidate_id=candidate_id,
        root_cause_fingerprint="model-controlled-value",
        claim=claim,
        affected_location=location,
        causal_chain=causal_chain,
        severity=severity,
        category=category,
        supporting_evidence_ids=evidence_ids,
        contradicting_evidence_ids=contradicting_ids,
        related_obligation_ids=obligation_ids,
        collector_session_id="session-1",
        model_identity="specialist-model",
        confidence_rationale=rationale,
        user_visible_consequence=consequence,
        manual_validation=manual_validation,
    )


def _store(*, status: str = "ok") -> tuple[EvidenceStore, str]:
    store = EvidenceStore()
    record = store.add_tool_result(
        session_id="session-1",
        tool="read_file",
        arguments={"path": "src/store.py"},
        result={"status": status, "content": "write_with_retry()"},
        category="implementation",
    )
    return store, record.id


def test_reader_text_omits_internal_submission_note_without_stripping_code_identifiers():
    from pr_reviewer.specialist_runtime.adjudication import concise_finding_text

    claim = "Switching loses state (see C1 and I11)."
    note = " (Same defect as active candidate C1; filed here to link investigation I11 per lead instruction.)"
    assert concise_finding_text(claim + note) == claim


@pytest.mark.parametrize("line,basis,expected", [(44, True, 1), (44, False, 2), (43, True, 2), (60, True, 2)])
def test_nearby_merge_requires_two_confirmed_anchors_and_critic_proof(line, basis, expected):
    store = EvidenceStore(added_lines={"src/store.py": frozenset({41, 44, 60})})
    ids = [store.add_tool_result(
        session_id=f"session-{i}", tool="read_file", arguments={"path": "src/store.py", "offset": i},
        result={"status": "ok", "content": f"write_with_retry({i})"}, category="implementation",
    ).id for i in (1, 2)]
    source = _candidate("source", claim="An ambiguous response repeats persistence",
                        location=f"src/store.py:{line}", evidence_ids=(ids[0],))
    target = _candidate("target", evidence_ids=(ids[1],))
    merge = {"candidate_id": "source", "action": "merge", "target_id": "target"}
    if basis:
        merge["merge_basis"] = {"same_fix": "Deduplicate retried writes by request key.",
                                "source_evidence_id": ids[0], "target_evidence_id": ids[1]}
    result = _adjudicate((source, target), {"decisions": [
        {"candidate_id": "target", "action": "keep"}, merge,
    ]}, store)
    assert len(result.accepted) == expected


@pytest.mark.parametrize("reason,expected", [("Same function.", 2), ("Replace both break sites in the loop.", 1)])
def test_distant_same_file_merge_needs_shared_expression_and_specific_fix(reason, expected):
    store = EvidenceStore(added_lines={"src/store.py": frozenset({41, 410})})
    ids = [store.add_tool_result(
        session_id=f"s{i}", tool="read_file", arguments={"path": "src/store.py", "offset": i},
        result={"status": "ok", "content": f"for item in items: break # {i}"}, category="implementation",
    ).id for i in (1, 2)]
    candidates = [_candidate(name, claim=f"{name} uses `break` in `for item in items` and skips later writes",
                             location=f"src/store.py:{line}", evidence_ids=(eid,))
                  for name, line, eid in zip(("source", "target"), (410, 41), ids)]
    result = _adjudicate(candidates, {"decisions": [
        {"candidate_id": "target", "action": "keep"},
        {"candidate_id": "source", "action": "merge", "target_id": "target",
         "merge_basis": {"same_fix": reason, "source_evidence_id": ids[0], "target_evidence_id": ids[1]}},
    ]}, store)
    assert len(result.accepted) == expected


def test_cross_batch_dedup_can_only_merge_previously_accepted_findings():
    from pr_reviewer.specialist_runtime.adjudication import merge_accepted_findings

    store, evidence_id = _store()
    candidates = (
        _candidate("C1", evidence_ids=(evidence_id,), claim="A retry duplicates a write"),
        _candidate("C2", evidence_ids=(evidence_id,), claim="An ambiguous response repeats persistence"),
        _candidate("C3", evidence_ids=(evidence_id,), claim="An unsupported concern"),
    )
    before = _adjudicate(candidates, {"actions": [
        {"candidate_id": "C1", "action": "keep"},
        {"candidate_id": "C2", "action": "keep"},
        {"candidate_id": "C3", "action": "request_verification"},
    ]}, store)
    assert len(before.accepted) == 2
    after = merge_accepted_findings(before, {"actions": [
        {"candidate_id": "C1", "action": "reject"},
        {"candidate_id": "C3", "action": "merge", "target_id": "C1"},
        {"candidate_id": "C2", "action": "merge", "target_id": "C1",
         "merge_basis": {"same_fix": "Make the retry idempotent.",
                         "source_evidence_id": evidence_id, "target_evidence_id": evidence_id}},
    ]}, store)
    assert [item.candidate_id for item in after.accepted] == ["C1"]
    assert set(after.accepted[0].contributor_candidate_ids) == {"C1", "C2"}
    assert after.verification_requests == before.verification_requests
    assert not after.rejected


def _adjudicate(
    candidates: tuple[CandidateFinding, ...],
    decisions: object,
    store: EvidenceStore,
    *,
    obligations: dict[str, CoverageObligation] | None = None,
) -> AdjudicatedReview:
    return adjudicate_candidates(
        candidates,
        decisions,
        store,
        obligations=obligations or _obligations(),
        changed_files=CHANGED_FILES,
    )


@pytest.mark.parametrize("cross_batch", [False, True])
@pytest.mark.parametrize("basis_kind,expected", [("valid", 1), ("missing", 2), ("swapped", 2)])
def test_cross_file_merge_requires_a_same_fix_and_retained_evidence_on_both_sides(
    cross_batch, basis_kind, expected,
):
    from pr_reviewer.specialist_runtime.adjudication import merge_accepted_findings

    store, target_id = _store()
    source_id = store.add_tool_result(session_id="session-2", tool="read_pr_diff",
        arguments={"path": "src/consumer.py"}, category="implementation",
        result={"status": "ok", "content": "@@ -41 +41 @@\n-old\n+write_with_retry()"}).id
    target = _candidate("target", location="src/store.py", evidence_ids=(target_id,))
    source = _candidate("source", location="src/consumer.py:41", evidence_ids=(source_id,))
    merge = {"candidate_id": "source", "action": "merge", "target_id": "target"}
    if basis_kind != "missing":
        merge["merge_basis"] = {
            "same_fix": "Make the retry idempotent in the writer so the consumer cannot persist an action twice.",
            "source_evidence_id": source_id if basis_kind == "valid" else target_id,
            "target_evidence_id": target_id if basis_kind == "valid" else source_id,
        }
    keep = {"candidate_id": "target", "action": "keep"}
    before = adjudicate_candidates((source, target), {"actions": [
        keep, {"candidate_id": "source", "action": "keep"} if cross_batch else merge,
    ]}, store, obligations=_obligations(), changed_files=("src/store.py", "src/consumer.py"))
    after = merge_accepted_findings(before, {"actions": [merge]}, store) if cross_batch else before
    assert len(after.accepted) == expected
    if expected == 1:
        assert after.accepted[0].affected_file == "src/store.py"
        assert after.accepted[0].line is None  # Never borrow a line from the other file.
        assert set(after.accepted[0].supporting_evidence_ids) == {source_id, target_id}
        disposition = next(item for item in after.dispositions if item.candidate_id == "source")
        assert disposition.merge_basis == merge["merge_basis"]


@pytest.mark.parametrize(
    ("path", "anchor_field", "anchor", "category", "first_claim", "second_claim"),
    (
        (
            "scripts/sections/config.sh",
            "symbols",
            "validate_budget",
            "budget-validation",
            "validate_budget accepts an output budget larger than the model window",
            "The validate_budget guard does not cap output tokens to the context window",
        ),
        (
            ".github/workflows/ai-pr-review.yaml",
            "workflow_keys",
            "pull_request_target",
            "workflow-trigger",
            "pull_request_target runs the reviewer with target-repository privileges",
            "The pull_request_target trigger exposes the privileged review path",
        ),
        (
            "pr_reviewer/specialist_runtime/adjudication.py",
            "symbols",
            "_consequence_support_reason",
            "rationale-format",
            "_consequence_support_reason rejects a valid confidence_rationale layout",
            "A supported confidence_rationale is misparsed by _consequence_support_reason",
        ),
        (
            "pr_reviewer/specialist_runtime/adjudication.py",
            "symbols",
            "_exact_changed_location",
            "location-normalization",
            "_exact_changed_location rejects normalized changed paths",
            "Changed-path normalization is lost at _exact_changed_location",
        ),
    ),
)
def test_shared_anchor_leaves_paraphrases_for_critic(
    path,
    anchor_field,
    anchor,
    category,
    first_claim,
    second_claim,
):
    candidates = (
        _candidate(
            "specialist-a",
            claim=first_claim,
            location=f"{path}:41",
            category=category,
            evidence_ids=("evidence:a",),
            causal_chain=f"{anchor} applies the changed contract incorrectly.",
        ),
        _candidate(
            "specialist-b",
            claim=second_claim,
            location=path,
            category=category,
            evidence_ids=("evidence:b",),
            causal_chain=f"The changed {anchor} contract takes the same faulty branch.",
        ),
    )

    result = consolidate_candidates(
        candidates,
        changed_files=(path,),
        change_facts={path: {anchor_field: (anchor,)}},
        obligations=_obligations(),
        valid_evidence_ids=("evidence:a", "evidence:b"),
    )

    assert {item.claim for item in result.candidates} == {first_claim, second_claim}
    assert len({item.controller_root_fingerprint for item in result.candidates}) == 2
    assert not result.dispositions


@pytest.mark.parametrize("cross_batch", [False, True])
def test_shared_helper_and_evidence_do_not_collapse_independent_defects(cross_batch):
    from pr_reviewer.specialist_runtime.adjudication import merge_accepted_findings

    store, eid = _store()
    candidates = tuple(replace(
        _candidate(key, location=f"src/store.py:{line}", claim=claim, evidence_ids=(eid,),
                   causal_chain=f"The retry repeats a write after an ambiguous response. persist_once {cause}."),
        investigation_id="I8",
    ) for key, line, claim, cause in (
        ("C1", 41, "A missing transaction repeats the write", "runs before commit"),
        ("C2", 48, "An expired retry key repeats the write", "receives an expired key"),
    ))
    result = consolidate_candidates(
        candidates, changed_files=CHANGED_FILES, change_facts={"src/store.py": {"symbols": ("persist_once",)}},
        obligations=_obligations(), evidence=store,
    )
    assert len(result.candidates) == 2
    assert len({c.root_cause_fingerprint for c in result.candidates}) == 2
    assert not result.dispositions
    merge = {"candidate_id": "C2", "action": "merge", "target_id": "C1"}
    review = _adjudicate(result.candidates, [
        {"candidate_id": "C1", "action": "keep"},
        {"candidate_id": "C2", "action": "keep"} if cross_batch else merge,
    ], store)
    if cross_batch:
        review = merge_accepted_findings(review, [merge], store)
    assert {item.line for item in review.accepted} == {41, 48}
    assert len({item.root_cause_fingerprint for item in review.accepted}) == 2


def test_controller_root_merge_retains_precise_location_valid_evidence_obligations_and_severity():
    implementation = _obligation("obligation-implementation")
    contract = _obligation("obligation-contract")
    first = _candidate(
        "budget-a",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:41",
        category="budget-validation",
        evidence_ids=("evidence:a", "missing:evidence"),
        obligation_ids=(implementation.id,),
        severity="minor",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    second = _candidate(
        "budget-b",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py",
        category="budget-validation",
        evidence_ids=("evidence:b",),
        contradicting_ids=("evidence:contradiction", "missing:contradiction"),
        obligation_ids=(contract.id,),
        severity="major",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (second, first),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(implementation, contract),
        valid_evidence_ids=(
            "evidence:a",
            "evidence:b",
            "evidence:contradiction",
        ),
    )

    assert len(result.candidates) == 1
    merged = result.candidates[0]
    assert merged.candidate_id == "budget-a"
    assert merged.affected_location == "src/store.py:41"
    assert merged.supporting_evidence_ids == ("evidence:a", "evidence:b")
    assert merged.contradicting_evidence_ids == ("evidence:contradiction",)
    assert merged.related_obligation_ids == (
        "obligation-contract",
        "obligation-implementation",
    )
    assert merged.severity == "major"
    assert merged.root_cause_fingerprint.startswith("root:")


def test_controller_root_merge_prefers_evidence_backed_changed_line():
    store, evidence_id = _store()
    diff = store.add_tool_result(
        session_id="session-1",
        tool="read_pr_diff",
        arguments={"path": "src/store.py"},
        result={
            "status": "ok",
            "content": (
                "diff --git a/src/store.py b/src/store.py\n"
                "--- a/src/store.py\n+++ b/src/store.py\n"
                "@@ -40,3 +40,3 @@\n context\n"
                "+return validate_budget(remaining)\n"
                " context\n"
            ),
        },
        category="implementation",
        source="src/store.py",
    )
    wrong = _candidate(
        "budget-a",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:42",
        category="budget-validation",
        evidence_ids=(evidence_id, diff.id),
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    correct = _candidate(
        "budget-b",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:41",
        category="budget-validation",
        evidence_ids=(evidence_id, diff.id),
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (wrong, correct),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(),
        evidence=store,
    )

    assert len(result.candidates) == 1
    assert result.candidates[0].affected_location == "src/store.py:41"


def test_controller_line_confirmation_reads_wrapped_executor_patch():
    store, evidence_id = _store()
    diff = store.add_tool_result(
        session_id="session-1",
        tool="read_pr_diff",
        arguments={"path": "src/store.py"},
        result={
            "status": "ok",
            "result": {
                "path": "src/store.py",
                "patch": (
                    "diff --git a/src/store.py b/src/store.py\n"
                    "--- a/src/store.py\n+++ b/src/store.py\n"
                    "@@ -40 +40 @@\n-old\n+new\n"
                ),
                "range": None,
            },
        },
        category="implementation",
        source="src/store.py",
    )
    candidate = _candidate(
        "wrapped-diff", location="src/store.py:40",
        evidence_ids=(evidence_id, diff.id),
    )

    result = consolidate_candidates(
        (candidate,), changed_files=CHANGED_FILES,
        change_facts={}, obligations=_obligations(), evidence=store,
    )

    assert result.candidates[0].affected_location == "src/store.py:40"


def test_unparseable_diff_does_not_disprove_submitted_line():
    store, evidence_id = _store()
    diff = store.add_tool_result(
        session_id="session-1", tool="read_pr_diff",
        arguments={"path": "src/store.py"},
        result={"status": "ok", "content": "diff unavailable"},
        category="implementation", source="src/store.py",
    )
    candidate = _candidate(
        "unparseable-diff", location="src/store.py:41",
        evidence_ids=(evidence_id, diff.id),
    )

    result = consolidate_candidates(
        (candidate,), changed_files=CHANGED_FILES,
        change_facts={}, obligations=_obligations(), evidence=store,
    )

    assert result.candidates[0].affected_location == "src/store.py:41"


def test_unsupported_duplicate_cannot_supply_a_more_precise_location():
    store, evidence_id = _store()
    supported = _candidate(
        "supported",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py",
        category="budget-validation",
        evidence_ids=(evidence_id,),
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    unsupported = _candidate(
        "unsupported",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:1",
        category="budget-validation",
        evidence_ids=("missing:evidence",),
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (unsupported, supported),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(),
        evidence=store,
    )

    assert result.candidates[0].affected_location == "src/store.py"


def test_obligation_irrelevant_evidence_cannot_promote_merged_severity():
    store = EvidenceStore()
    supporting = store.add_tool_result(
        session_id="session-1",
        tool="read_file",
        arguments={"path": "src/store.py"},
        result={"status": "ok", "content": "validate_budget()"},
        category="implementation",
    )
    unrelated = store.add_tool_result(
        session_id="session-2",
        tool="read_file",
        arguments={"path": "README.md"},
        result={"status": "ok", "content": "budget documentation"},
        category="documentation",
    )
    supported = _candidate(
        "supported",
        claim="validate_budget permits an oversized output allowance",
        category="budget-validation",
        evidence_ids=(supporting.id,),
        severity="minor",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    unsupported_blocker = _candidate(
        "unsupported-blocker",
        claim="validate_budget permits an oversized output allowance",
        category="budget-validation",
        evidence_ids=(unrelated.id,),
        severity="blocker",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (unsupported_blocker, supported),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(),
        evidence=store,
    )

    assert result.candidates[0].severity == "minor"


def test_shared_valid_evidence_cannot_launder_location_or_severity():
    store, evidence_id = _store()
    first = _candidate(
        "candidate-a",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:41",
        category="budget-validation",
        evidence_ids=(evidence_id,),
        severity="minor",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    hostile_duplicate = _candidate(
        "candidate-b",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:1",
        category="budget-validation",
        evidence_ids=(evidence_id,),
        severity="blocker",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (first, hostile_duplicate),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(),
        evidence=store,
    )

    assert result.candidates[0].affected_location == "src/store.py"
    assert result.candidates[0].severity == "minor"


def test_unique_unrelated_evidence_cannot_unlock_shared_support_donation():
    store, shared_id = _store()
    unrelated = store.add_tool_result(
        session_id="session-2",
        tool="read_file",
        arguments={"path": "README.md"},
        result={"status": "ok", "content": "budget documentation"},
        category="documentation",
    )
    first = _candidate(
        "candidate-a",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:41",
        category="budget-validation",
        evidence_ids=(shared_id,),
        severity="minor",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )
    hostile_duplicate = _candidate(
        "candidate-b",
        claim="validate_budget permits an oversized output allowance",
        location="src/store.py:1",
        category="budget-validation",
        evidence_ids=(shared_id, unrelated.id),
        severity="blocker",
        causal_chain="validate_budget compares the wrong remaining-token value.",
    )

    result = consolidate_candidates(
        (first, hostile_duplicate),
        changed_files=CHANGED_FILES,
        change_facts={"src/store.py": {"symbols": ("validate_budget",)}},
        obligations=_obligations(),
        evidence=store,
    )

    assert result.candidates[0].affected_location == "src/store.py"
    assert result.candidates[0].severity == "minor"


def test_critic_cannot_publish_candidate_without_retained_evidence():
    candidate = _candidate(evidence_ids=("MISSING",))

    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, EvidenceStore())

    assert review.accepted == ()
    assert review.verification_requests[0].reason == "missing-retained-evidence"


def test_authorized_merge_source_is_kept_when_target_is_not_authoritative():
    store, evidence_id = _store()
    target = _candidate(
        "candidate-target",
        evidence_ids=(evidence_id, "MISSING"),
    )
    source = _candidate("candidate-source", evidence_ids=(evidence_id,))

    review = _adjudicate(
        (target, source),
        {"actions": [
            {"candidate_id": target.candidate_id, "action": "keep"},
            {
                "candidate_id": source.candidate_id,
                "action": "merge",
                "target_id": target.candidate_id,
            },
        ]},
        store,
    )

    assert [item.candidate_id for item in review.accepted] == [source.candidate_id]
    assert [item.candidate.candidate_id for item in review.verification_requests] == [
        target.candidate_id,
    ]
    source_disposition = next(
        item for item in review.dispositions
        if item.candidate_id == source.candidate_id
    )
    assert source_disposition.action == "keep"
    assert source_disposition.reason == "invalid-merge-target-kept"
    assert source_disposition.target_id == target.candidate_id


def test_fingerprint_normalizes_file_category_claim_and_ignores_line():
    store, evidence_id = _store()
    first = _candidate(evidence_ids=(evidence_id,))
    equivalent = replace(
        first,
        candidate_id="candidate-2",
        claim="  A RETRY can duplicate   the write ",
        affected_location="src/store.py:99",
        category="Database",
        causal_chain="  THE retry repeats a write after an ambiguous response. ",
    )

    first_review = _adjudicate((first,), {first.candidate_id: "keep"}, store)
    second_review = _adjudicate((equivalent,), {equivalent.candidate_id: "keep"}, store)

    assert first_review.accepted[0].root_cause_fingerprint == second_review.accepted[0].root_cause_fingerprint
    assert first_review.accepted[0].affected_file == "src/store.py"
    assert second_review.accepted[0].line == 99


def test_full_diff_overrides_retained_last_page_through_critic_and_publication():
    store, evidence_id = _store()
    store.add_tool_result(
        session_id="session-1", tool="read_pr_diff", arguments={"path": "src/store.py"},
        result={"status": "ok", "result": {"patch": "@@ -685,0 +686 @@\n+later\n"}},
        category="implementation", source="src/store.py",
    )
    store = EvidenceStore.from_snapshot(replace(
        store.snapshot(), added_lines={"src/store.py": frozenset({396, 686})},
    ))
    for location, expected in (("src/store.py:396", 396), ("src/store.py:397", None),
                               ("src/store.py", None)):
        candidate = _candidate(evidence_ids=(evidence_id,), location=location)
        review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)
        assert review.accepted[0].line == expected
        notes = build_review_notes(
            review, store, "review_comment", obligations=_obligations(), changed_files=CHANGED_FILES,
        )
        assert notes[0].line == expected


def test_non_exact_candidate_location_stays_general_without_inferred_anchor():
    store, evidence_id = _store()
    candidate = _candidate(
        evidence_ids=(evidence_id,),
        location="./src\\store.py:41",
    )

    review = _adjudicate(
        (candidate,), {candidate.candidate_id: "keep"}, store,
    )
    notes = build_review_notes(
        review,
        store,
        "review_comment",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert review.accepted == ()
    assert len(notes) == 1
    assert notes[0].kind is ReviewNoteKind.VERIFICATION_REQUEST
    assert notes[0].file is None
    assert notes[0].line is None


def test_critic_action_vocabulary_is_closed():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,))

    review = _adjudicate(
        (candidate,), [{"candidate_id": candidate.candidate_id, "action": "rewrite"}], store
    )

    assert review.accepted == ()
    assert review.rejected[0].reason == "invalid-critic-action"


def test_critic_cannot_request_verification_that_github_review_lines_may_be_zero_based():
    candidate = _candidate(
        claim=(
            "The `_exact_changed_location` function rejects line 0. If a system "
            "uses zero-based locations, this will be treated as invalid."
        ),
        causal_chain=(
            "The concern assumes GitHub review comments may accept zero-based "
            "diff locations."
        ),
        consequence="A valid GitHub inline review comment could be discarded.",
        manual_validation="Check whether the GitHub review API accepts line 0.",
    )

    review = _adjudicate(
        (candidate,),
        {candidate.candidate_id: "request_verification"},
        EvidenceStore(),
    )

    assert review.verification_requests == ()
    assert review.rejected[0].reason == "deterministic-platform-contradiction"


def test_authorization_failure_cannot_publish_zero_based_github_line_hypothesis():
    candidate = _candidate(
        claim="GitHub review comment lines might be zero-based",
        location="src/store.py:0",
        causal_chain="GitHub may accept line 0 for a review comment location.",
        consequence="A valid inline review comment could be discarded.",
        manual_validation="Check whether the GitHub review API accepts line 0.",
    )

    review = _adjudicate(
        (candidate,),
        {candidate.candidate_id: "keep"},
        EvidenceStore(),
    )

    assert review.verification_requests == ()
    assert review.rejected[0].reason == "deterministic-platform-contradiction"


def test_raw_candidate_verification_cannot_publish_zero_based_github_line_hypothesis():
    candidate = _candidate(
        claim="GitHub review comment lines might be zero-based",
        location="src/store.py:0",
        causal_chain="GitHub may accept line 0 for a review comment location.",
        manual_validation="Check whether the GitHub review API accepts line 0.",
    )
    review = AdjudicatedReview(verification_requests=(candidate,))

    notes = build_review_notes(
        review,
        EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert notes == ()


def test_defensive_revalidation_cannot_publish_zero_based_github_line_hypothesis():
    store, evidence_id = _store()
    candidate = _candidate(
        claim="GitHub review comment lines might be zero-based",
        causal_chain="GitHub may accept line 0 for a review comment location.",
        evidence_ids=(evidence_id,),
        confidence_rationale=(
            "consequence_support:reachable_input_path; "
            f"evidence_ids={evidence_id}; input=line 0; "
            "condition=GitHub may accept line 0; "
            "outcome=A user action can be persisted twice"
        ),
        manual_validation="Check whether the GitHub review API accepts line 0.",
    )
    accepted = _adjudicate(
        (candidate,),
        {candidate.candidate_id: "keep"},
        store,
    ).accepted[0]
    review = AdjudicatedReview(accepted=(replace(accepted, line=0),))

    notes = build_review_notes(
        review,
        store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert notes == ()


def test_critic_preserves_genuine_github_diff_side_location_ambiguity():
    candidate = _candidate(
        claim="The requested line exists on both sides of the GitHub diff",
        causal_chain=(
            "The candidate names a changed line but retained evidence does not identify "
            "whether the old or new side is intended."
        ),
        consequence="The review comment could attach to the wrong side of the diff.",
        manual_validation="Inspect the patch and select LEFT or RIGHT for the location.",
    )

    review = _adjudicate(
        (candidate,),
        {candidate.candidate_id: "request_verification"},
        EvidenceStore(),
    )

    assert review.rejected == ()
    assert review.verification_requests[0].reason == "critic-requested-verification"


def test_high_risk_unresolved_controller_obligation_blocks_by_policy():
    obligation = _obligation(
        "obligation-high-risk",
        risk_tier="high",
        unresolved_policy="block_when_unresolved",
    )
    store = EvidenceStore()

    result = apply_runtime_verdict_policy(
        model_verdict="approve",
        review=AdjudicatedReview(),
        unresolved=(obligation,),
        allow_approve=True,
        evidence=store,
        obligations=_obligations(obligation),
        changed_files=CHANGED_FILES,
    )

    assert result.verdict == "notice"
    assert result.source == "incomplete-high-risk-coverage"
    assert result.blocking_obligation_ids == (obligation.id,)


def test_lower_risk_gap_is_unknown_and_does_not_invent_a_finding():
    obligation = _obligation("obligation-normal")

    result = apply_runtime_verdict_policy(
        model_verdict="approve",
        review=AdjudicatedReview(),
        unresolved=(obligation,),
        allow_approve=True,
        evidence=EvidenceStore(),
        obligations=_obligations(obligation),
        changed_files=CHANGED_FILES,
    )

    assert result.verdict == "approve"
    assert result.unknown_obligation_ids == (obligation.id,)
    assert result.blocking_finding_ids == ()


def test_merge_preserves_retained_provenance_contradictions_and_highest_severity():
    store, first_evidence_id = _store()
    second = store.add_tool_result(
        session_id="session-2",
        tool="read_file",
        arguments={"path": "src/store.py"},
        result={"status": "ok", "content": "retry introduced here"},
        category="implementation",
    )
    contradiction = store.add_tool_result(
        session_id="session-3",
        tool="read_file",
        arguments={"path": "src/store.py"},
        result={"status": "ok", "content": "test claims retry is idempotent"},
        category="tests",
    )
    target = _candidate("candidate-a", evidence_ids=(first_evidence_id,), severity="minor")
    merged = _candidate(
        "candidate-b",
        evidence_ids=(second.id,),
        contradicting_ids=(contradiction.id,),
        severity="major",
    )
    review = _adjudicate(
        (merged, target),
        (
            {"candidate_id": target.candidate_id, "action": "keep"},
            {"candidate_id": merged.candidate_id, "action": "merge", "target_id": target.candidate_id},
        ),
        store,
    )

    assert len(review.accepted) == 1
    finding = review.accepted[0]
    assert finding.candidate_id == target.candidate_id
    assert finding.supporting_evidence_ids == tuple(sorted((first_evidence_id, second.id)))
    assert finding.contradicting_evidence_ids == (contradiction.id,)
    assert finding.severity == "major"
    assert finding.contributor_candidate_ids == ("candidate-a", "candidate-b")


def test_merge_prefers_evidence_backed_changed_line_over_representative_line():
    store, first_evidence_id = _store()
    diff = store.add_tool_result(
        session_id="session-1",
        tool="read_pr_diff",
        arguments={"path": "src/store.py"},
        result={
            "status": "ok",
            "content": (
                "diff --git a/src/store.py b/src/store.py\n"
                "--- a/src/store.py\n+++ b/src/store.py\n"
                "@@ -40,3 +40,3 @@\n context\n"
                "+return persist_once(record)\n"
                " context\n"
            ),
        },
        category="implementation",
        source="src/store.py",
    )
    wrong_target = _candidate(
        "candidate-a", location="src/store.py:42",
        evidence_ids=(first_evidence_id, diff.id),
    )
    correct_source = _candidate(
        "candidate-b", location="src/store.py:41",
        evidence_ids=(first_evidence_id, diff.id),
    )

    review = _adjudicate(
        (wrong_target, correct_source),
        (
            {"candidate_id": wrong_target.candidate_id, "action": "keep"},
            {
                "candidate_id": correct_source.candidate_id,
                "action": "merge",
                "target_id": wrong_target.candidate_id,
            },
        ),
        store,
    )

    assert len(review.accepted) == 1
    assert review.accepted[0].candidate_id == wrong_target.candidate_id
    assert review.accepted[0].line == 41


def test_merge_cannot_launder_missing_evidence():
    store, evidence_id = _store()
    target = _candidate("candidate-a", evidence_ids=(evidence_id,))
    merged = _candidate("candidate-b", evidence_ids=("MISSING",))

    review = _adjudicate(
        (target, merged),
        (
            {"candidate_id": target.candidate_id, "action": "keep"},
            {"candidate_id": merged.candidate_id, "action": "merge", "target_id": target.candidate_id},
        ),
        store,
    )

    assert tuple(item.candidate_id for item in review.accepted) == (target.candidate_id,)
    assert review.verification_requests[0].candidate.candidate_id == merged.candidate_id


@pytest.mark.parametrize("cross_batch", [False, True])
@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("paged", [False, True])
def test_critic_can_merge_independent_proofs_at_confirmed_changed_line(cross_batch, confirmed, paged):
    from pr_reviewer.specialist_runtime.adjudication import merge_accepted_findings

    store, first = _store()
    second = store.add_tool_result(
        session_id="session-2", tool="read_pr_diff" if paged else "read_file",
        arguments={"path": "src/store.py", "start_line": 40},
        result={"status": "ok", "result": {
            "patch": "+retry repeats write_with_retry()\n",
            "range": {"offset": 1, "lines": 1, "returned_lines": 1,
                      "next_offset": 2, "truncated": True, "has_more": True},
        }} if paged else {"status": "ok", "content": "retry repeats write_with_retry()"},
        category="implementation",
    ).id
    if confirmed:
        store.add_tool_result(
            session_id="session-1", tool="read_pr_diff",
            arguments={"path": "src/store.py"},
            result={"status": "ok", "content": (
                "diff --git a/src/store.py b/src/store.py\n"
                "--- a/src/store.py\n+++ b/src/store.py\n"
                "@@ -41 +41 @@\n-old()\n+write_with_retry()\n"
            )}, category="implementation",
        )
    candidates = (
        replace(_candidate("C1", evidence_ids=(first,)), root_cause_fingerprint="root-a"),
        replace(_candidate("C2", evidence_ids=(second,),
                           claim="An ambiguous response causes repeated persistence",
                           causal_chain="A retry repeats a write after the response is lost."),
                root_cause_fingerprint="root-b"),
    )
    keep = {"candidate_id": "C1", "action": "keep"}
    merge = {"candidate_id": "C2", "action": "merge", "target_id": "C1",
             "merge_basis": {"same_fix": "Deduplicate retried writes by request key.",
                             "source_evidence_id": second, "target_evidence_id": first}}
    review = _adjudicate(candidates, (keep, {"candidate_id": "C2", "action": "keep"}
                                     if cross_batch else merge), store)
    if cross_batch:
        assert len(review.accepted) == 2  # Same changed line alone is not deduplication.
        review = merge_accepted_findings(review, (merge,), store)
    assert len(review.accepted) == (1 if confirmed else 2)
    if confirmed:
        assert set(review.accepted[0].contributor_candidate_ids) == {"C1", "C2"}


def test_handoff_is_sparse_and_uses_only_genuine_structured_theme():
    store, evidence_id = _store()
    findings = (
        _candidate("db-1", evidence_ids=(evidence_id,), claim="DB connection leak"),
        _candidate("db-2", evidence_ids=(evidence_id,), claim="Transaction retries duplicate writes"),
    )
    review = _adjudicate(findings, {item.candidate_id: "keep" for item in findings}, store)
    context = ReviewHandoffContext(
        recommendation="request_changes",
        status="complete",
        change_topics=(ReviewOrientationTopic.DATABASE,),
        component_ids=("store",),
        specialist_topics=(ReviewOrientationTopic.DATABASE,),
        recipe_ids=("transaction-boundaries",),
        coverage_boundary_topics=(ReviewOrientationTopic.TEST_COVERAGE,),
        review_emphasis_topics=(
            ReviewOrientationTopic.DATABASE,
            ReviewOrientationTopic.FAILURE_RECOVERY,
            ReviewOrientationTopic.CROSS_COMPONENT_CONTRACTS,
            ReviewOrientationTopic.SECURITY,
        ),
    )

    handoff = build_review_handoff(
        context,
        review=review,
        evidence=store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert "DB connection leak" not in handoff.markdown
    assert "Transaction retries duplicate writes" not in handoff.markdown
    assert handoff.finding_theme == "database"
    assert len(handoff.review_emphasis) == 3
    assert "review the complete change" in handoff.markdown
    assert "Source access requests" not in handoff.markdown


def test_handoff_renders_concise_behavioral_sections_without_component_inventory():
    handoff = build_review_handoff(
        ReviewHandoffContext(
            what_changed=(
                "`src/store.py` changes database persistence behavior.",
                "`src/store.py` changes database persistence behavior.",
            ),
            ai_reviewed=(
                "Reviewed database persistence behavior in `src/store.py`.",
            ),
            component_ids=("store",),
            review_emphasis_topics=(
                ReviewOrientationTopic.DATABASE,
                ReviewOrientationTopic.FAILURE_RECOVERY,
                ReviewOrientationTopic.CROSS_COMPONENT_CONTRACTS,
                ReviewOrientationTopic.SECURITY,
            ),
        ),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert "### What changed" in handoff.markdown
    assert "### What the AI reviewed" in handoff.markdown
    assert "### Human focus" in handoff.markdown
    assert handoff.what_changed == (
        "`src/store.py` changes database persistence behavior.",
    )
    assert handoff.ai_reviewed == (
        "Reviewed database persistence behavior in `src/store.py`.",
    )
    assert len(handoff.human_focus) == 3
    assert "Component: store" not in handoff.markdown
    assert "### Change map" not in handoff.markdown
    assert "### AI focus and coverage" not in handoff.markdown


def test_handoff_drops_behavioral_summaries_without_an_authorized_changed_path():
    handoff = build_review_handoff(
        ReviewHandoffContext(
            what_changed=(
                "`src/store.py` changes database persistence behavior.",
                "`src/invented.py` changes authorization behavior.",
                "A path-free behavioral claim.",
            ),
            ai_reviewed=(
                "Reviewed retry behavior using evidence:evidence-forged.",
                "Reviewed persistence behavior in `src/store.py`.",
            ),
        ),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert handoff.what_changed == (
        "`src/store.py` changes database persistence behavior.",
    )
    assert handoff.ai_reviewed == (
        "Reviewed persistence behavior in `src/store.py`.",
    )
    assert "invented.py" not in handoff.markdown
    assert "path-free" not in handoff.markdown
    assert "evidence-forged" not in handoff.markdown


def test_handoff_caps_behavioral_summary_count_and_length():
    changed_files = tuple(f"src/module-{index}.py" for index in range(7))
    summaries = (
        "`src/module-0.py` " + ("x" * 145),
    ) + tuple(
        f"`{path}` changes runtime implementation behavior."
        for path in changed_files
    )
    handoff = build_review_handoff(
        ReviewHandoffContext(what_changed=summaries),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=changed_files,
    )

    assert len(handoff.what_changed) == 5
    assert all(len(item) <= 160 for item in handoff.what_changed)


def test_handoff_keeps_a_validated_overview_when_it_exceeds_detail_summary_limit():
    overview = (
        "This change updates orchestration, model transport, specialist runtime, "
        "publishing, and regression tests; it changes session budgets, reasoning "
        "continuity, candidate retention, and sticky handoff reconciliation. "
        "The bounded summary deliberately carries the cross-component behavioral "
        "themes needed by a human reviewer without copying individual findings."
    )
    handoff = build_review_handoff(
        ReviewHandoffContext(
            what_changed=(overview,),
            what_changed_is_validated_overview=True,
        ),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert handoff.what_changed == (overview,)


def test_handoff_compactly_names_distinct_degraded_stages_without_details():
    handoff = build_review_handoff(
        ReviewHandoffContext(
            status="degraded",
            material_coverage_limited=True,
            degraded_stages=(
                "planner",
                "negotiator",
                "planner",
                "specialist_hook:private-session-id:private-hook-id",
            ),
        ),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert handoff.coverage_warning == (
        "Material evidence or session coverage is incomplete. "
        "Affected stages: negotiator, planner, specialist."
    )
    assert handoff.markdown.count("planner") == 1
    assert "private-session-id" not in handoff.markdown
    assert "private-hook-id" not in handoff.markdown
    assert "exception" not in handoff.markdown.lower()


def test_handoff_prepared_note_status_omits_severity_without_a_material_finding():
    handoff = build_review_handoff(
        ReviewHandoffContext(
            unresolved_thread_count=2,
            highest_thread_severity=None,
        ),
        review=AdjudicatedReview(),
        evidence=EvidenceStore(),
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert handoff.thread_status == "2 detail review notes prepared for publication."
    assert "**Prepared detail notes:**" in handoff.markdown
    assert "highest proposed finding severity" not in handoff.markdown
    assert "unresolved" not in handoff.markdown.casefold()
    assert "thread status" not in handoff.markdown.casefold()


def test_disparate_or_generic_findings_do_not_get_artificial_theme():
    store, evidence_id = _store()
    disparate = (
        _candidate("auth", evidence_ids=(evidence_id,), category="authorization"),
        _candidate("cache", evidence_ids=(evidence_id,), category="caching"),
    )
    generic = tuple(replace(item, category="correctness") for item in disparate)
    for candidates in (disparate, generic):
        review = _adjudicate(candidates, {item.candidate_id: "keep" for item in candidates}, store)
        handoff = build_review_handoff(
            ReviewHandoffContext(),
            review=review,
            evidence=store,
            obligations=_obligations(),
            changed_files=CHANGED_FILES,
        )
        assert handoff.finding_theme is None


def test_review_comment_builds_typed_detailed_finding_note():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,))
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    notes = build_review_notes(
        review,
        store,
        "review_comment",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert len(notes) == 1
    note = notes[0]
    assert note.kind is ReviewNoteKind.FINDING
    assert note.fingerprint == review.accepted[0].root_cause_fingerprint
    assert note.related_obligation_ids == ("obligation-1",)
    assert note.file == "src/store.py"
    assert note.line == 41
    assert "Evidence checked" in note.markdown
    assert "evidence:" not in note.markdown
    assert "content hash" not in note.markdown
    assert "Suggested validation" in note.markdown
    assert "A user action can be persisted twice" in note.markdown
    assert "Force an ambiguous retry" in note.markdown


def test_finding_note_groups_machine_citations_into_human_evidence_summary():
    store, implementation_id = _store()
    diff = store.add_tool_result(
        session_id="session-1", tool="read_pr_diff",
        arguments={"path": "src/store.py"},
        result={"status": "ok", "content": "- old\n+ new"},
        category="implementation", source="src/store.py",
    )
    test_code = store.add_tool_result(
        session_id="session-1", tool="read_file",
        arguments={"path": "tests/test_store.py"},
        result={"status": "ok", "content": "assert exactly_one_write"},
        category="tests", source="tests/test_store.py",
    )
    test_result = store.add_tool_result(
        session_id="session-1", tool="ci_test_results",
        arguments={"name_contains": "exactly_one_write"},
        result={"status": "ok", "content": "failed: expected one write"},
        category="test-result", source="retained-tool-result",
    )
    candidate = _candidate(evidence_ids=(
        implementation_id, diff.id, test_code.id, test_result.id,
    ))
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    note = build_review_notes(
        review, store, "review_comment",
        obligations=_obligations(), changed_files=CHANGED_FILES,
    )[0]

    assert "**Evidence checked:**" in note.markdown
    assert (
        "- Changed implementation and PR diff: <code>src/store.py</code>"
        in note.markdown
    )
    assert "- Related test code: <code>tests/test_store.py</code>" in note.markdown
    assert "- CI test result retained." in note.markdown
    assert implementation_id not in note.markdown
    assert diff.id not in note.markdown
    assert "content hash" not in note.markdown


def test_finding_note_renders_validated_exact_remediation_as_suggestion():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,))
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)
    finding = review.accepted[0]

    note = build_review_notes(
        review, store, "review_comment",
        obligations=_obligations(), changed_files=CHANGED_FILES,
        remediations={finding.root_cause_fingerprint: FindingRemediation(
            kind="exact",
            replacement="return persist_once(record)",
            start_line=41,
            end_line=41,
        )},
    )[0]

    assert "**Suggested change:**" in note.markdown
    assert "```suggestion\nreturn persist_once(record)\n```" in note.markdown
    assert note.start_line == 41


def test_long_finding_prose_prefers_sentences_then_words_and_marks_omissions():
    assert concise_finding_text("A short fix.") == "A short fix."
    assert concise_finding_text("Fix the config. Rearrange the file.", 21) == "Fix the config.…"
    assert concise_finding_text("Move this setting above the handler", 14) == "Move this…"
    assert len(concise_finding_text("x" * 1500)) == 1000


def test_finding_note_renders_guidance_without_machine_diagnostics():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,))
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)
    finding = review.accepted[0]

    note = build_review_notes(
        review, store, "review_comment",
        obligations=_obligations(), changed_files=CHANGED_FILES,
        remediations={finding.root_cause_fingerprint: FindingRemediation(
            kind="guidance",
            guidance="Preserve the idempotency key across the retry boundary.",
        )},
    )[0]

    assert "**Suggested approach:**" in note.markdown
    assert "Preserve the idempotency key" in note.markdown


def test_missing_structured_consequence_or_validation_downgrades_to_verification():
    store, evidence_id = _store()
    complete = _candidate(evidence_ids=(evidence_id,))
    candidates = (
        replace(complete, candidate_id="missing-consequence", user_visible_consequence=""),
        replace(complete, candidate_id="missing-validation", manual_validation=""),
    )

    review = _adjudicate(candidates, {item.candidate_id: "keep" for item in candidates}, store)

    assert review.accepted == ()
    assert tuple(item.reason for item in review.verification_requests) == (
        "missing-required-finding-detail", "missing-required-finding-detail",
    )


def test_candidate_evidence_need_not_match_obligation_coverage_category():
    store, evidence_id = _store()
    obligation = _obligation(category="tests")
    candidate = _candidate(evidence_ids=(evidence_id,))

    review = _adjudicate(
        (candidate,), {candidate.candidate_id: "keep"}, store,
        obligations=_obligations(obligation),
    )

    assert tuple(item.candidate_id for item in review.accepted) == (
        candidate.candidate_id,
    )


def test_comment_mode_does_not_move_detailed_findings_into_handoff_or_notes():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,))
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    notes = build_review_notes(
        review,
        store,
        "comment",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )
    handoff = build_review_handoff(
        ReviewHandoffContext(),
        review=review,
        evidence=store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert notes == ()
    assert candidate.claim not in handoff.markdown


def test_unanchored_keep_becomes_typed_verification_request_note():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,), location="")
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    assert review.accepted == ()
    notes = build_review_notes(
        review,
        store,
        "review_verdict",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert len(notes) == 1
    assert notes[0].kind is ReviewNoteKind.VERIFICATION_REQUEST
    assert notes[0].file is None
    assert "Why human input is needed" in notes[0].markdown


def test_exact_changed_file_without_line_stays_file_anchored():
    store, evidence_id = _store()
    candidate = _candidate(
        evidence_ids=(evidence_id,),
        location="src/store.py",
    )
    review = _adjudicate(
        (candidate,), {candidate.candidate_id: "keep"}, store,
    )

    notes = build_review_notes(
        review,
        store,
        "review_comment",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert len(review.accepted) == 1
    assert len(notes) == 1
    assert notes[0].kind is ReviewNoteKind.FINDING
    assert notes[0].file == "src/store.py"
    assert notes[0].line is None


@pytest.mark.parametrize("location", ("src/store.py:41-45", "src/store.py:save"))
def test_changed_location_ranges_and_symbols_keep_file_anchor(location):
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,), location=location)
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    notes = build_review_notes(
        review,
        store,
        "review_comment",
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert len(notes) == 1
    assert notes[0].kind is ReviewNoteKind.FINDING
    assert notes[0].file == "src/store.py"
    assert notes[0].line is None


@pytest.mark.parametrize("severity", ["major", "blocker"])
def test_pre_existing_defects_stay_visible_and_do_not_block_by_default(severity):
    from pr_reviewer.specialist_runtime.controller import _partial_critic_result
    from pr_reviewer.specialist_runtime.policy import parse_review_policy

    store, evidence_id = _store()
    candidate = replace(_candidate(evidence_ids=(evidence_id,), severity=severity), change_relationship="introduced")
    decision = {"candidate_id": candidate.candidate_id, "action": "keep", "change_relationship": "pre_existing"}
    rows, missing = _partial_critic_result({"actions": [decision]}, (candidate,))
    assert not missing
    review = _adjudicate((candidate,), {"actions": rows}, store)
    assert review.accepted[0].change_relationship == "pre_existing"
    notes = build_review_notes(review, store, "review_comment", obligations=_obligations(), changed_files=CHANGED_FILES)
    assert "Pre-existing issue" in notes[0].markdown
    kwargs = dict(model_verdict="approve", unresolved=(), allow_approve=True, evidence=store,
                  obligations=_obligations(), changed_files=CHANGED_FILES)
    assert apply_runtime_verdict_policy(review=review, **kwargs).verdict == "approve"
    policy = parse_review_policy({"version": 3, "verdict_policy": {"block_pre_existing": True}})
    assert apply_runtime_verdict_policy(review=review, policy=policy.verdict_policy, **kwargs).verdict == "request_changes"
    with pytest.raises(ValueError, match="block_pre_existing"):
        parse_review_policy({"version": 3, "verdict_policy": {"block_pre_existing": "true"}})
    for relationship in ("exacerbated", "introduced", "uncertain"):
        changed = replace(candidate, change_relationship=relationship)
        result = _adjudicate((changed,), {changed.candidate_id: "keep"}, store)
        assert apply_runtime_verdict_policy(review=result, **kwargs).verdict == "request_changes"


def test_runtime_supported_severity_policy_and_approval_gate():
    store, evidence_id = _store()
    candidate = _candidate(evidence_ids=(evidence_id,), severity="major")
    review = _adjudicate((candidate,), {candidate.candidate_id: "keep"}, store)

    default_result = apply_runtime_verdict_policy(
        model_verdict="approve",
        review=review,
        unresolved=(),
        allow_approve=True,
        evidence=store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )
    configured_result = apply_runtime_verdict_policy(
        model_verdict="request_changes",
        review=review,
        unresolved=(),
        allow_approve=True,
        evidence=store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
        policy={"blocking_severities": ("blocker",)},
    )
    disabled_result = apply_runtime_verdict_policy(
        model_verdict="approve",
        review=AdjudicatedReview(),
        unresolved=(),
        allow_approve=False,
        evidence=store,
        obligations=_obligations(),
        changed_files=CHANGED_FILES,
    )

    assert default_result.verdict == "request_changes"
    assert default_result.source == "supported-findings"
    assert configured_result.verdict == "approve"
    assert disabled_result.verdict == "notice"
    assert disabled_result.source == "approval-disabled"


def test_clean_approval_disabled_handoff_is_not_a_negative_recommendation():
    handoff = project_review_handoff(
        ReviewHandoffContext(
            recommendation="no_blocking_findings", status="complete",
            ai_reviewed=("The AI examined runtime behavior in `src/worker.py`.",),
            context_paths=("src/worker.py",),
        ),
        finding_categories=(), forbidden_detail_roots=(), obligations={},
        changed_files=("src/worker.py",),
    )

    assert handoff.recommendation == "No blocking findings identified"
    assert "Request changes" not in handoff.markdown


def test_set_inputs_are_canonicalized_for_deterministic_output():
    store, evidence_id = _store()
    candidates = {
        _candidate("candidate-b", evidence_ids=(evidence_id,), claim="Second claim"),
        _candidate("candidate-a", evidence_ids=(evidence_id,), claim="First claim"),
    }
    decisions = {item.candidate_id: "keep" for item in candidates}

    review = adjudicate_candidates(
        candidates,
        decisions,
        store,
        obligations=_obligations(),
        changed_files={"src/store.py"},
    )

    assert tuple(item.candidate_id for item in review.accepted) == ("candidate-a", "candidate-b")
