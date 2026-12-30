"""Integration tests for the specialist review controller."""

from dataclasses import dataclass, replace

import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

import pytest

from pr_reviewer.conversation import Conversation
from pr_reviewer.specialist_runtime import cli
from pr_reviewer.specialist_runtime import controller as controller_module
from pr_reviewer.specialist_runtime.adjudication import (
    AdjudicatedReview,
    ReviewHandoffContext,
    ReviewOrientationTopic,
)
from pr_reviewer.specialist_runtime.controller import (
    EvidenceSeed,
    FinalizerProposal,
    GatewayRoleAdapter,
    RoleRequest,
    ReviewController,
    ReviewInputs,
    ReviewResult,
    _RunState,
    _behavioral_handoff_candidates,
    _atomic_write_json,
    _critic_response_diagnostics,
    _coverage_verification_requests,
    _deterministic_handoff_focus,
    _deterministic_reviewed_summary,
    _deterministic_change_overview,
    _directory_fsync_status,
    _handoff_summary_proposal,
    _partial_critic_result,
    _validated_critic_result,
)
from pr_reviewer.specialist_runtime.callbacks import (
    CALLBACK_POOL,
    CallbackCapacityExceeded,
    CallbackTimedOut,
)
from pr_reviewer.specialist_runtime.events import EventJournal
from pr_reviewer.specialist_runtime.evidence import EvidenceStore
from pr_reviewer.specialist_runtime.coverage import (
    CoverageLedger,
    CoverageReconciliation,
    CoverageSnapshot,
    derive_obligations,
)
from pr_reviewer.specialist_runtime.budget import BudgetLedger, RunDeadline
from pr_reviewer.specialist_runtime.policy import (
    EvidenceRequirementPolicy,
    RecipePolicy,
    ReviewPolicy,
    RuntimeConfig,
)
from pr_reviewer.specialist_runtime.model_gateway import ModelTurnResult
from pr_reviewer.specialist_runtime.obligation_assessment import (
    ObligationAssessment,
    ObligationDisposition,
)
from pr_reviewer.specialist_runtime.scheduler import SessionScheduler
from pr_reviewer.specialist_runtime.session import (
    SessionResult,
    SpecialistSession,
    SpecialistRequestEvent,
    specialist_assignment_prompt,
)
from pr_reviewer.specialist_runtime.types import (
    BudgetLimits,
    BudgetUsage,
    CandidateFinding,
    CoverageObligation,
    InvestigationLead,
    InvestigationLeadStatus,
    LeadResolution,
    ObligationStatus,
    PhaseShares,
    ReviewNoteKind,
    RunPhase,
    SessionCheckpoint,
    SessionState,
)
from pr_reviewer.specialist_runtime.web_evidence import (
    SourceAccessRequest,
    repository_access_request,
)
from pr_reviewer.transport import ModelRequestError


def _change_facts_payload(facts, *, status="ok", failures=()):
    return {
        "facts": facts,
        "bounded": True,
        "path_limit": 500,
        "included_path_count": len(facts),
        "omitted_path_count": 0,
        "failed_path_count": 0,
        "status": status,
        "failures": list(failures),
    }


def test_controller_public_api_is_importable():
    assert ReviewController
    assert ReviewInputs
    assert ReviewResult


def test_historical_threads_are_optional_post_initial_leads(tmp_path):
    snapshot = {"target": "H1", "thread_id": "T1", "comment_id": 1, "last_comment_id": 1,
                "path": "a.py", "line": 1, "side": "RIGHT", "origin": "human",
                "repository": "o/r", "pr_number": 1, "head_sha": "a" * 40,
                "comments": [{"id": 1, "body": "A historical claim"}], "discussion_complete": True}
    inputs = replace(_inputs(tmp_path), review_threads=(snapshot,))
    result = _controller(tmp_path).run(inputs)
    artifact = result.artifact
    assert artifact["review_threads"]["snapshots"][0]["target"] == "H1"
    assert artifact["review_threads"]["statistics"]["queued"] == 1
    events = artifact["events"]
    queued = next(i for i, row in enumerate(events) if row["kind"] == "review_thread_queued")
    initial = next(i for i, row in enumerate(events) if row["kind"] == "phase_changed" and row["payload"].get("phase") == "initial")
    assert initial < queued


def test_historical_feedback_shares_only_intact_current_head_anchor_evidence(tmp_path):
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    inputs = _inputs(tmp_path)
    thread = {"target": "H1", "path": "a.py", "line": 51, "side": "RIGHT", "head_sha": inputs.head_sha}
    inputs = replace(inputs, review_threads=(thread,))
    store = EvidenceStore()

    def retain(offset, text, *, head_sha=inputs.head_sha, truncated=False):
        return store.add_tool_result(
            session_id="owner", tool="read_file", arguments={"path": "a.py", "offset": offset},
            result={"status": "ok", "result": {"content": text, "range": {
                "offset": offset, "lines": len(text.splitlines()), "truncated": truncated,
            }}}, provenance=EvidenceProvenance(head_sha=head_sha),
        )

    keep = retain(50, "before\nanchor\nafter")
    retain(10, "wrong location")
    retain(51, "old content", head_sha="f" * 40)
    retain(51, "clipped content", truncated=True)
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, PhaseShares()), store)
    state.plan = controller_module.AssignmentPlan(())
    controller = _controller(tmp_path)
    controller._queue_review_threads(state)

    (snapshot,), candidates, evidence = controller._review_thread_feedback(
        state, (state.investigation_leads["review-thread:H1"],),
    )
    assert not candidates
    assert evidence.evidence_ids == (keep.id,)
    assert snapshot["anchor_evidence"][0]["evidence_id"] == keep.id
    assert "anchor" in snapshot["anchor_evidence"][0]["excerpt"]
    assert "anchor_evidence" not in thread


def test_negotiation_refreshes_owner_anchor_evidence_collected_after_queueing(tmp_path):
    from types import SimpleNamespace
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    inputs = _inputs(tmp_path)
    inputs = replace(inputs, review_threads=({
        "target": "H1", "path": "a.py", "line": 51, "side": "RIGHT", "head_sha": inputs.head_sha,
    },))
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    owner = controller_module.Assignment(
        "owner", "Owner", "Review a.py", (), (), (), (), (), (), 2, "normal",
        owned_changed_paths=("a.py",),
    )
    state.plan = controller_module.AssignmentPlan((owner,))
    state.assignment_sessions = {"owner": "S1"}
    controller = _controller(tmp_path)
    controller._queue_review_threads(state)
    reconciliation = SimpleNamespace(snapshot=CoverageLedger(()).snapshot())
    assert not controller._negotiation_state(state, reconciliation, 0).investigation_leads[0].evidence_ids

    record = state.evidence.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py", "offset": 51},
        result={"status": "ok", "result": {"content": "anchor", "range": {"offset": 51, "lines": 1}}},
        provenance=EvidenceProvenance(head_sha=inputs.head_sha),
    )
    lead, = controller._negotiation_state(state, reconciliation, 0).investigation_leads
    assert lead.origin_session_id == "S1"
    assert lead.evidence_ids == (record.id,)


def test_historical_batch_is_bounded_to_open_discussions_on_the_same_path(tmp_path):
    inputs = replace(_inputs(tmp_path), review_threads=tuple(
        {"target": f"H{index}", "path": "a.py" if index < 6 else "b.py"}
        for index in range(1, 7)
    ))
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    controller = _controller(tmp_path)
    state.plan = controller_module.AssignmentPlan(())
    controller._queue_review_threads(state)
    leads = state.investigation_leads
    leads["review-thread:H2"] = replace(
        leads["review-thread:H2"], status=controller_module.InvestigationLeadStatus.SCHEDULED,
    )
    batch = controller._review_thread_batch(state, leads["review-thread:H4"])
    assert [lead.lead_id for lead in batch] == ["review-thread:H4", "review-thread:H1", "review-thread:H3"]
    from pr_reviewer.specialist_runtime.negotiation import NegotiationAction

    action = NegotiationAction(
        kind="new_session", obligation_ids=(), lead_ids=("review-thread:H4",),
        expected_evidence=("repository",), estimated_turns=3,
        reason="Check related unresolved discussions.", expected_coverage_gain=1,
    )
    assignment, = controller._followup_assignments(state, (action,))
    assigned_session = state.assignment_sessions[assignment.id]
    assert [item.lead_id for item in assignment.investigation_leads] == [item.lead_id for item in batch]
    assert all(leads[item.lead_id].assigned_session_id == assigned_session for item in batch)
    snapshots, _, _ = controller._review_thread_feedback(state, assignment.investigation_leads)
    assert [item["target"] for item in snapshots] == ["H4", "H1", "H3"]


def test_fresh_historical_waves_do_not_share_an_assignment_or_session(tmp_path):
    from pr_reviewer.specialist_runtime.negotiation import NegotiationAction

    inputs = replace(_inputs(tmp_path), review_threads=(
        {"target": "H1", "path": "a.py"}, {"target": "H2", "path": "b.py"},
    ))
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    controller = _controller(tmp_path)
    state.plan = controller_module.AssignmentPlan(())
    controller._queue_review_threads(state)
    assignment_ids, session_ids = set(), set()
    for target in ("H1", "H2"):
        action = NegotiationAction(
            kind="new_session", obligation_ids=(), lead_ids=(f"review-thread:{target}",),
            expected_evidence=("repository",), estimated_turns=2,
            reason="Independently reassess the discussion.", expected_coverage_gain=1,
        )
        assignment, = controller._followup_assignments(state, (action,))
        assignment_ids.add(assignment.id)
        session_ids.add(state.assignment_sessions[assignment.id])
    assert len(assignment_ids) == len(session_ids) == 2
    assert len(state.assignments) == 2


def test_historical_thread_can_resume_component_owner_despite_independent_overlap(tmp_path):
    from pr_reviewer.specialist_runtime.negotiation import (
        NegotiationState, SessionResources, compact_negotiation_context,
    )

    inputs = replace(_inputs(tmp_path), review_threads=({"target": "H1", "path": "src/worker.py"},))
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    owner = controller_module.Assignment(
        "owner", "Worker", "Review worker", (), (), (), (), (), (), 2, "normal",
        owner_component_id="worker", owned_changed_paths=("src/worker.py",),
    )
    independent = replace(owner, id="independent", owner_component_id="")
    state.plan = controller_module.AssignmentPlan((independent, owner))
    state.assignment_sessions = {"owner": "S1", "independent": "S2"}
    _controller(tmp_path)._queue_review_threads(state)
    target, = compact_negotiation_context(NegotiationState(
        obligations=(), coverage=CoverageLedger(()).snapshot(), assignments=state.plan.assignments,
        checkpoints=(), session_ownership=(controller_module.SessionOwnership("S1", "owner"),),
        session_resources=(SessionResources("S1", 8, 100, 8, advertised_tools=("read_file",),
                                            allowed_diff_paths=("src/worker.py",)),),
        remaining_deadline_sec=100, seconds_per_turn=1, current_session_count=2, max_sessions=4,
        followup_sessions_started=0, max_followup_sessions=1, new_session_turns_remaining=8,
        new_session_turn_cap=8, new_session_lease_remaining_sec=100, new_session_tool_call_cap=8,
        investigation_leads=tuple(state.investigation_leads.values()), changed_files=inputs.changed_files,
    ))["targets"]
    assert "resume" in target["allowed_actions"]


@pytest.mark.parametrize("kind,update", [("duplicate", ""), ("update", "New reproduction information")])
def test_critic_thread_association_preserves_authorized_finding(tmp_path, kind, update):
    inputs = _inputs(tmp_path)
    root_comment = "Delivery bug. " + "Supporting explanation. " * 90 + "End of discussion."
    snapshot = {"target": "H1", "thread_id": "T1", "comment_id": 1, "last_comment_id": 1,
                "path": "src/worker.py", "line": 7, "side": "RIGHT", "origin": "human",
                "repository": inputs.repository, "pr_number": inputs.pr_number, "head_sha": inputs.head_sha,
                "comments": [{"id": 1, "body": root_comment}], "discussion_complete": True}
    observed = {}
    def critic(request):
        observed.update(request.context)
        return {"actions": [{"candidate_id": item.candidate_id, "action": "keep",
            "review_thread": {"target": "H1", "kind": kind, "update": update}}
            for item in request.context["candidates"]]}
    result = _controller(tmp_path, critic=critic).run(replace(inputs, review_threads=(snapshot,)))
    assert observed["review_threads"][0]["target"] == "H1"
    assert observed["review_threads"][0]["discussion_complete"]
    assert observed["review_threads"][0]["comments"][0]["body"] == root_comment
    association = result.artifact["review_threads"]["associations"][0]
    assert association["kind"] == kind
    assert association["fingerprint"]
    assert any(note.kind == ReviewNoteKind.FINDING for note in result.notes)


def test_closed_thread_objections_are_advisory_critic_context(tmp_path):
    inputs = _inputs(tmp_path)
    objection = {"path": "src/worker.py", "line": 7, "prior_finding": "Old delivery finding",
                 "human_objection": "False positive: only internal callers can reach this."}
    requests = []

    def critic(request):
        requests.append(request.context)
        return {"actions": [{"candidate_id": item.candidate_id, "action": "keep"}
                            for item in request.context["candidates"]]}

    def load_objections(locations):
        assert locations == ("src/worker.py:7",)
        assert not requests
        return (objection, {**objection, "path": "src/other.py"}, {**objection, "line": 70})

    result = _controller(tmp_path, critic=critic).run(replace(inputs, load_closed_thread_objections=load_objections))
    context, = requests
    assert context["closed_thread_objections"] == (objection,)
    assert context["review_threads"] == ()
    assert not result.artifact["review_threads"]["associations"]
    assert any(note.kind == ReviewNoteKind.FINDING for note in result.notes)


def test_historical_queue_prioritizes_candidate_overlap_and_prior_fix(tmp_path):
    history = tuple({"target": f"H{i}", "path": "unrelated.py", "line": i}
                    for i in range(1, 34))
    matching = {"target": "H34", "path": "src/worker.py", "line": 7}
    regression = {"target": "H35", "path": "src/other.py", "line": 2, "previously_reported_fixed": True}
    disputed = {"target": "H36", "path": "src/x.py", "line": 3, "has_human_objection": True}
    inputs = replace(_inputs(tmp_path), review_threads=(*history, matching, regression, disputed))
    summaries = []

    def negotiator(request):
        summaries.append([row["summary"] for row in request.context["negotiation_targets"] if row["handle"].startswith("L")])
        raise RuntimeError("use deterministic fallback after capturing scheduling context")

    result = _controller(tmp_path, negotiator=negotiator).run(inputs)
    queued = [row["payload"] for row in result.artifact["events"] if row["kind"] == "review_thread_queued"]
    assert [row["target"] for row in queued[:3]] == ["H34", "H35", "H36"]
    assert len(queued) == 32
    assert "near a current candidate" in summaries[0][0]
    assert "check for recurrence" in summaries[0][1]
    assert "human disputed the earlier claim" in summaries[0][2]


@pytest.mark.parametrize("selected,expected", [("H1", 1), ("H99", 0), (None, 0)])
def test_fallback_matches_only_disclosed_threads_without_changing_findings(tmp_path, selected, expected):
    inputs = _inputs(tmp_path)
    snapshot = {"target": "H1", "thread_id": "T1", "path": "src/worker.py", "line": 7,
                "side": "RIGHT", "head_sha": inputs.head_sha, "discussion_complete": True,
                "comments": [{"body": "The earlier worker failure."}], "origin": "managed"}
    formerly_fixed = {**snapshot, "target": "H99", "thread_id": "T99", "prior_assessment": "fixed"}
    def matcher(request):
        finding, = request.context["findings"]
        assert [row["target"] for row in finding["threads"]] == ["H1"]
        return {"matches": [{"candidate_id": finding["candidate_id"], "target": selected}]}

    result = _controller(tmp_path, thread_matcher=matcher).run(replace(inputs, review_threads=(snapshot, formerly_fixed)))
    assert len(result.artifact["review_threads"]["associations"]) == expected
    assert sum(note.kind == ReviewNoteKind.FINDING for note in result.notes) == 1


def test_historical_matcher_does_not_retry_a_rejected_provider_request():
    from pr_reviewer.specialist_runtime.model_gateway import OpenAIModelGateway

    requests = []
    def transport(_base_url, _api_format, payload, *_args, **_kwargs):
        requests.append(payload)
        raise ModelRequestError("response_format unsupported", status=400)

    gateway = OpenAIModelGateway(
        base_url="http://model.test/v1", api_key="test", default_model="model", transport=transport,
    )
    adapter = GatewayRoleAdapter(gateway, response_format_override="json_object")
    with pytest.raises(ModelRequestError, match="response_format unsupported"):
        adapter.complete(RoleRequest(
            role="thread_matcher", request_id="thread_matcher:1", phase=RunPhase.FINALIZATION,
            lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
            timeout_sec=30, max_tokens=512, context={"findings": []}, max_attempts=1,
        ))
    assert len(requests) == 1
    assert "tools" not in requests[0]


def test_historical_matcher_shortlists_cited_cross_file_source_not_unrelated_thread(tmp_path):
    from pr_reviewer.specialist_runtime.adjudication import AcceptedFinding, AdjudicatedReview
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    inputs = _inputs(tmp_path)
    snapshots = tuple({
        "target": target, "path": path, "head_sha": inputs.head_sha,
        "discussion_complete": True, "comments": [{"body": "Old report about delivery."}],
    } for target, path in (("H1", "src/caller.py"), ("H2", "src/unrelated.py")))
    store = EvidenceStore()
    evidence = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "src/caller.py"},
        result={"status": "ok", "content": "retry(worker)"},
        provenance=EvidenceProvenance(head_sha=inputs.head_sha),
    )
    finding = AcceptedFinding(
        candidate_id="C1", root_cause_fingerprint="new-fingerprint", deduplication_key="delivery",
        claim="The retry processes the delivery twice.", user_visible_consequence="Duplicate delivery.",
        affected_file="src/worker.py", line=7, causal_chain="The caller retries after a committed result.",
        severity="major", category="correctness", supporting_evidence_ids=(evidence.id,),
        contradicting_evidence_ids=(), related_obligation_ids=(), supporting_citations=(),
        contradicting_citations=(), manual_validation="", confidence_rationale="",
    )
    state = _RunState(replace(inputs, review_threads=snapshots), EventJournal(), RunDeadline(0, 100, PhaseShares()), store)
    state.review = AdjudicatedReview(accepted=(finding,))
    def matcher(request):
        candidate, = request.context["findings"]
        assert [item["target"] for item in candidate["threads"]] == ["H1"]
        return {"matches": [{"candidate_id": "C1", "target": "H2"}]}

    _controller(tmp_path, thread_matcher=matcher)._associate_unmatched_review_threads(state)
    assert any(event.kind == "review_thread_association_rejected" for event in state.journal.snapshot())
    assert not state.review_thread_associations
    assert state.review.accepted == (finding,)


def test_unassessed_old_blocker_requires_human_review_without_new_blocker(tmp_path):
    inputs = _inputs(tmp_path)
    state = _RunState(inputs=replace(inputs, review_threads=({
        "target": "H1", "origin": "managed", "review_state": "CHANGES_REQUESTED",
    },)), journal=EventJournal(),
        deadline=RunDeadline(0, inputs.config.review_deadline_sec, inputs.config.phase_shares),
        evidence=EvidenceStore())
    assert ReviewController._review_status(state) == "incomplete"
    assert not state.blocking_finding_ids
    state.review_thread_assessments["H1"] = {"assessment": "fixed"}
    assert ReviewController._review_status(state) == "complete"


def test_critic_cannot_associate_a_thread_not_disclosed_in_its_batch(tmp_path):
    inputs = _inputs(tmp_path)
    snapshots = tuple({"target": f"H{i}", "thread_id": f"T{i}", "comment_id": i, "last_comment_id": i,
        "path": "src/worker.py", "line": 7, "side": "RIGHT", "origin": "human",
        "repository": inputs.repository, "pr_number": inputs.pr_number, "head_sha": inputs.head_sha,
        "comments": [{"id": i, "body": "Unrelated discussion"}], "discussion_complete": True}
        for i in range(1, 10))
    def critic(request):
        assert "H9" not in {item["target"] for item in request.context["review_threads"]}
        return {"actions": [{"candidate_id": item.candidate_id, "action": "keep",
            "review_thread": {"target": "H9", "kind": "duplicate"}}
            for item in request.context["candidates"]]}
    result = _controller(tmp_path, critic=critic).run(replace(inputs, review_threads=snapshots))
    assert not result.artifact["review_threads"]["associations"]
    assert any(note.kind == ReviewNoteKind.FINDING for note in result.notes)


def test_unchanged_conclusive_discussion_is_not_scheduled_again(tmp_path):
    inputs = _inputs(tmp_path)
    snapshot = {"target": "H1", "thread_id": "T1", "path": "src/worker.py",
                "prior_assessment": "still_present", "origin": "human",
                "comments": [], "discussion_complete": True}
    result = _controller(tmp_path).run(replace(inputs, review_threads=(snapshot,)))
    assert result.artifact["review_threads"]["statistics"]["queued"] == 0
    assert result.artifact["review_threads"]["statistics"]["reused"] == 1


def test_performance_snapshot_is_included_before_hardened_artifact_write(tmp_path):
    rows = ({"measured_prompt_tokens": 1234, "measured_completion_tokens": 56},) * 2001
    controller = _controller(tmp_path, performance_snapshot=lambda: rows)
    result = controller.run(_inputs(tmp_path))
    assert result.artifact_write_error is None
    assert result.artifact["model_performance"][0]["measured_prompt_tokens"] == 1234
    persisted = json.loads(result.artifact_path.read_text(encoding="utf-8"))
    assert persisted["model_performance"] == list(rows)


def test_component_plan_does_not_invoke_initial_planner(tmp_path):
    calls = []
    controller = _controller(tmp_path, planner=lambda request: calls.append(request))
    inputs = _inputs(tmp_path)
    state = _RunState(
        inputs=inputs, journal=EventJournal(),
        deadline=RunDeadline(time.monotonic(), inputs.config.review_deadline_sec, inputs.config.phase_shares),
        evidence=EvidenceStore(),
        obligations=derive_obligations(inputs.topology, inputs.classification, inputs.policy),
    )
    plan = controller._plan(state)
    assert calls == []
    assert plan.assignments
    assert state.plan_source == "component_owned"


def test_ci_failures_are_assigned_after_component_plan_without_becoming_findings(tmp_path):
    observed = []
    def factory(assignment, *args):
        observed.append(assignment)
        return _factory(assignment, *args)
    result = _controller(tmp_path, session_factory=factory).run(replace(
        _inputs(tmp_path), test_results=({
            "name": "test_delivery", "status": "failed", "report": "pytest.xml",
        },),
    ))
    triage_ids = {key for key in result.artifact["coverage"] if key.startswith("obligation:ci-test-triage:")}
    assert len(triage_ids) == 1
    assert any(triage_ids.issubset(set(item.obligation_ids)) for item in observed)
    assert any(e["kind"] == "test_failure_triage_assigned" for e in result.artifact["events"])
    assert not any(e["kind"] == "session_quarantined" for e in result.artifact["events"])
    assert not result.artifact["accepted_candidates"]


def test_controller_keeps_reported_leads_and_ignores_legacy_actions(tmp_path):
    controller = _controller(tmp_path)
    state = _RunState(
        _inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore(),
    )
    obligation = CoverageObligation("OB-1", "test", "Retry behavior", scope=("src/worker.py",))
    state.obligations = (obligation,)
    state.assignments["worker"] = controller_module.Assignment(
        "worker", "Worker", "Review retries", (obligation.id,), (), (),
        ("src/worker.py",), (), (), 4, "normal",
        primary_obligation_ids=(obligation.id,), owned_changed_paths=("src/worker.py",),
    )
    checkpoint = SessionCheckpoint("S1", SessionState.CHECKPOINT, obligation_assessments=(
        ObligationAssessment(
            "O1", obligation.id, ObligationDisposition.BLOCKED,
            assessed_paths=("src/worker.py",),
            assessment_version=1,
        ),
    ))
    lead = InvestigationLead(
        "lead:docs", "Check public retry contract.", ("src/worker.py",), ("E1", "E1"),
        "Read the documentation.", "repository", "S1", supporting_paths=("docs/api.md",),
    )
    result = SessionResult(
        "S1", SessionState.CHECKPOINT, checkpoint, BudgetUsage(), investigation_leads=(lead,),
    )
    for _ in range(2):
        controller._retain_session_result(state, "worker", "S1", result)
        controller._admit_investigation_lead_state(state, result)

    snapshot = state.investigations.snapshot()
    lead_work, = snapshot.investigations
    assert lead_work.owner_assignment_id == "worker"
    assert lead_work.affected_paths == ("src/worker.py",)
    assert lead_work.supporting_paths == ("docs/api.md",)
    assert lead_work.evidence_ids == ("E1",)
    assert snapshot.revisions == snapshot.investigations


def _question_submission(tmp_path):
    from types import SimpleNamespace

    controller = _controller(tmp_path)
    state = _RunState(
        _inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore(),
    )
    assignment = controller_module.Assignment(
        "worker", "Worker", "Review retries", (), (), (),
        ("src/worker.py",), (), (), 4, "normal",
        owned_changed_paths=("src/worker.py",),
    )
    local = EvidenceStore()
    session = SimpleNamespace(_is_supporting_path=lambda path: path == "docs/api.md")
    lease = state.deadline.lease_for(RunPhase.INITIAL)
    handle = controller_module._IsolatedSessionHandle(
        assignment, session, "S1", local, CoverageLedger(()), lease,
    )
    state.assignments["worker"] = assignment
    state.sessions["S1"] = handle
    state.assignment_sessions["worker"] = "S1"
    first = {
        "question": "Can the caller retry?", "next_action": "Read the caller.",
        "affected_paths": ["src/worker.py"], "supporting_paths": ["docs/api.md"],
    }

    def submit(request):
        return controller._admit_investigation_update(state, handle, request)

    return controller, state, submit, first


def test_blocked_reference_only_reuses_same_scope_without_new_route(tmp_path):
    _, _, submit, first = _question_submission(tmp_path)
    second = submit({**first, "supporting_paths": [], "question": "Is the default unchanged?"})
    blocked = submit({"investigation_id": second["investigation_id"], "revision": 1,
                      "status": "blocked", "conclusion": "Defaults unavailable."})
    recap = {"question": f'{second["investigation_id"]}/I99: Is the default unchanged?',
             "path": "src/worker.py", "next_action": "Blocked: defaults unavailable."}
    repeat = submit(recap)
    assert repeat["duplicate"] and repeat["investigation_id"] == second["investigation_id"]
    assert repeat["revision"] == blocked["revision"]
    for changed in ({"supporting_paths": ["docs/api.md"]},
                    {"question": "I1: Is the default unchanged?", "next_action": "Inspect local fallback."},
                    {"question": "I1: Is the timeout unchanged?"}):
        separate = submit({**recap, **changed})
        assert separate["accepted"] and separate["investigation_id"] != second["investigation_id"]


def test_controller_admits_questions_only_for_active_owned_paths(tmp_path):
    controller, state, submit, first = _question_submission(tmp_path)
    assert not submit({**first, "affected_paths": ["docs/api.md"]})["accepted"]
    assert not submit({**first, "evidence_ids": ["unknown"]})["accepted"]
    accepted = submit(first)
    assert accepted["accepted"]
    assert submit(first)["duplicate"]
    second = submit({"question": "Is the default unchanged?", "path": "./src\\worker.py",
                     "next_action": "Read defaults."})
    assert second["accepted"]
    assert second["investigation_id"] != accepted["investigation_id"]
    answered = submit({
        "investigation_id": accepted["investigation_id"], "revision": accepted["revision"],
        "status": "answered", "conclusion": "The retry branch is unreachable.",
        "question": first["question"], "affected_paths": ["outside.py"], "targets": [],
    })
    assert answered["revision"] == 2
    assert answered["ignored_fields"] == ["affected_paths", "question", "targets"]
    assert state.investigations.get(accepted["investigation_id"]).affected_paths == ("src/worker.py",)
    stale = submit({"investigation_id": accepted["investigation_id"], "revision": 1,
                    "status": "blocked", "conclusion": "Cannot inspect."})
    assert stale["code"] == "stale_revision"
    assert stale["retry"]["revision"] == 2
    assert stale["fields"] == ["revision"]
    direct = {"question": "Can the worker retry twice?", "status": "answered",
              "path": "./src\\worker.py", "affected_paths": ["src/worker.py"],
              "supporting_paths": ["src/worker.py", "docs/api.md"]}
    assert submit(direct)["code"] == "missing_conclusion"
    direct["conclusion"] = "The loop exits after the first retry."
    assert submit({**direct, "path": "outside.py"})["code"] == "duplicate_path_fields"
    receipt = submit(direct)
    assert receipt["accepted"] and receipt["status"] == "answered"
    assert "supporting" in receipt["warning"]
    record = state.investigations.get(receipt["investigation_id"])
    assert record.affected_paths == ("src/worker.py",)
    assert record.supporting_paths == ("docs/api.md",)
    assert record.conclusion == direct["conclusion"] and not record.next_action
    assert submit(direct)["duplicate"]
    state.inputs = replace(state.inputs, changed_files=("src/worker.py", "client.py"))
    assert not submit({**first, "affected_paths": ["client.py"]})["accepted"]
    cross = submit({**first, "question": "Shared contract?", "affected_paths": ["src/worker.py", "client.py"]})
    assert cross["accepted"]
    local = submit({**first, "question": "Caller compatibility?"})
    expanded = submit({"investigation_id": local["investigation_id"], "revision": 1,
                       "affected_paths": ["client.py"]})
    assert expanded["accepted"] and expanded["revision"] == 2
    assert state.investigations.get(local["investigation_id"]).affected_paths == ("src/worker.py", "client.py")
    defect = submit({**direct, "question": "Can the worker drop a retry?", "disposition": "confirmed_defect"})
    assert defect["accepted"] and defect["status"] == "open"
    pending = state.investigations.get(defect["investigation_id"])
    assert state.investigations.eligible(pending)
    assert "report_candidate" in pending.next_action
    state.candidate_occurrences["report"] = controller_module.CandidateFinding(
        candidate_id="candidate-1", root_cause_fingerprint="fingerprint", claim=direct["conclusion"],
        investigation_id=pending.investigation_id, collector_session_id="S1",
    )
    controller._project_investigation_leads(state)
    resolved = state.investigation_leads[pending.investigation_id]
    assert resolved.status is controller_module.InvestigationLeadStatus.RESOLVED_CANDIDATE
    assert resolved.candidate_ids == ("candidate-1",)
    pending = submit({**first, "question": "Is the queue full?", "status": "open",
                      "disposition": "suspected_defect"})
    assert pending["accepted"] and pending["status"] == "open"
    blocked = submit({"investigation_id": pending["investigation_id"], "revision": pending["revision"],
                      "status": "blocked", "disposition": "no_defect", "conclusion": "Waiting on docs."})
    assert blocked["status"] == "blocked" and "warning" in blocked
    state.quarantined_session_ids.add("S1")
    assert not submit({**first, "question": "Can a quarantined worker write?"})["accepted"]
    assert [item.status for item in state.investigations.snapshot().investigations] == [
        "answered", "open", "answered", "open", "open", "answered", "blocked",
    ]


def test_controller_admits_and_explicitly_resolves_session_investigation_lead(tmp_path):
    controller = _controller(tmp_path)
    state = _RunState(
        inputs=_inputs(tmp_path), journal=EventJournal(),
        deadline=RunDeadline(0.0, 90.0, PhaseShares()),
        evidence=EvidenceStore(),
    )
    lead = InvestigationLead(
        lead_id="lead:one", summary="A downstream caller may regress.",
        affected_paths=("src/worker.py",), evidence_ids=("evidence:1",),
        next_action="Trace the downstream caller.",
        required_capability="repository", origin_session_id="S1",
    )
    report = SessionResult(
        session_id="S1", state=SessionState.CHECKPOINT,
        checkpoint=SessionCheckpoint("S1", SessionState.CHECKPOINT),
        budget=BudgetUsage(), investigation_leads=(lead,),
    )

    controller._admit_investigation_lead_state(state, report)
    controller._admit_investigation_lead_state(state, report)

    assert tuple(state.investigation_leads) == ("lead:one",)
    resolution = SessionResult(
        session_id="S2", state=SessionState.CHECKPOINT,
        checkpoint=SessionCheckpoint("S2", SessionState.CHECKPOINT),
        budget=BudgetUsage(),
        investigation_lead_resolutions=(LeadResolution(
            lead_id="lead:one",
            status=InvestigationLeadStatus.RESOLVED_NO_ISSUE,
            reason="The only caller supplies the required value.",
            evidence_ids=("evidence:2",),
        ),),
    )
    controller._admit_investigation_lead_state(state, resolution)

    admitted = state.investigation_leads["lead:one"]
    assert admitted.status is InvestigationLeadStatus.RESOLVED_NO_ISSUE
    assert admitted.assigned_session_id == "S2"
    assert admitted.resolution_reason.startswith("The only caller")
    assert admitted.evidence_ids == ("evidence:1", "evidence:2")


def test_new_lead_assignment_keeps_supporting_paths_out_of_owned_diff_scope(tmp_path):
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance
    from pr_reviewer.specialist_runtime.negotiation import NegotiationAction

    controller = _controller(tmp_path)
    state = _RunState(
        inputs=_inputs(tmp_path), journal=EventJournal(),
        deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore(),
    )
    guide = state.evidence.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "docs/DeveloperGuide.md"},
        result={"status": "ok", "content": "The caller treats an empty result as a retry."},
        provenance=EvidenceProvenance(head_sha=state.inputs.head_sha),
    )
    lead = InvestigationLead(
        lead_id="lead:docs", summary="Compare the fallback with its documented contract.",
        affected_paths=("src/worker.py",), evidence_ids=(guide.id,),
        next_action="Read the documented fallback.", required_capability="repository",
        origin_session_id="S1", supporting_paths=("docs/DeveloperGuide.md",),
    )
    state.investigation_leads[lead.lead_id] = lead
    work = state.investigations.open(
        "worker", question=lead.summary, next_action=lead.next_action,
        affected_paths=lead.affected_paths, supporting_paths=lead.supporting_paths,
        evidence_ids=lead.evidence_ids, source_key=("lead", lead.lead_id),
    )
    assignments = controller._followup_assignments(state, (NegotiationAction(
        investigation_id=work.investigation_id, action_revision=work.revision,
        kind="new_session", session_id=None, obligation_ids=(), lead_ids=(lead.lead_id,),
        expected_evidence=("repository",), estimated_turns=1,
        reason="Compare the changed fallback with the developer guide.", expected_coverage_gain=1,
    ),))

    followup, = assignments
    assert followup.investigation_leads[0].supporting_paths == ("docs/DeveloperGuide.md",)
    assert followup.owned_changed_paths == ("src/worker.py",)
    assert followup.seed_paths == followup.boundary_paths == ("src/worker.py",)
    _, retained = controller._followup_prior_work(state, followup, followup.investigation_leads[0])
    assert retained.evidence_ids == (guide.id,)


def test_handoff_focus_includes_only_blocked_investigation_leads(tmp_path):
    inputs = _inputs(tmp_path)
    obligations = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )
    blocked = InvestigationLead(
        lead_id="lead:blocked", summary="artifact upload needs another permission",
        affected_paths=("src/worker.py",), evidence_ids=("evidence:1",),
        next_action="Check the official permission contract.",
        required_capability="web", origin_session_id="S1",
        status=InvestigationLeadStatus.BLOCKED,
        resolution_reason="The documentation host was not allowlisted.",
    )
    resolved = replace(
        blocked, lead_id="lead:resolved", summary="the worker drops retries",
        status=InvestigationLeadStatus.RESOLVED_NO_ISSUE,
    )
    state = _RunState(
        inputs=inputs, journal=EventJournal(),
        deadline=RunDeadline(0.0, 90.0, PhaseShares()),
        evidence=EvidenceStore(), obligations=obligations,
        coverage=CoverageLedger(obligations),
        investigation_leads={
            blocked.lead_id: blocked, resolved.lead_id: resolved,
            "review-thread:H1": replace(blocked, lead_id="review-thread:H1",
                                       kind="review_thread", summary="Reassess unresolved discussion H1"),
        },
    )

    handoff = _controller(tmp_path)._handoff_context(state, "degraded")

    assert any(
        "artifact upload needs another permission" in item
        for item in handoff.human_focus
    )
    assert all("worker drops retries" not in item for item in handoff.human_focus)
    assert all("discussion H1" not in item for item in handoff.human_focus)


def test_unreachable_model_endpoint_stops_before_specialist_sessions(tmp_path):
    session_factory_calls = []

    def unavailable(_request):
        raise ModelRequestError(
            "model request failed with exit code 7: connection refused",
        )

    def factory(*args):
        session_factory_calls.append(args)
        return _factory(*args)

    controller = _controller(
        tmp_path,
        change_summarizer=unavailable,
        session_factory=factory,
    )

    with pytest.raises(ModelRequestError, match="connection refused"):
        controller.run(_inputs(tmp_path))

    assert session_factory_calls == []


def test_gateway_role_repair_continues_from_retained_reasoning_and_content():
    payloads = []

    class Gateway:
        def __init__(self):
            self.responses = iter((
                ModelTurnResult(
                    response={},
                    tool_calls=(),
                    text='{"partial":',
                    text_source="content",
                    finish_reason="length",
                    usage={},
                    request_diagnostics={},
                    content='{"partial":',
                    reasoning="private analysis",
                ),
                ModelTurnResult(
                    response={},
                    tool_calls=(),
                    text='{"complete":true}',
                    text_source="content",
                    finish_reason="stop",
                    usage={},
                    request_diagnostics={},
                    content='{"complete":true}',
                    reasoning="",
                ),
            ))

        def complete(self, request):
            payloads.append(request.conversation.to_request_payload(
                "openai",
                "m",
                verdict_turn=True,
                keep_full_history_on_verdict=True,
                ephemeral_user_note=request.ephemeral_user_note,
                reasoning_effort=request.reasoning_effort,
            ))
            return next(self.responses)

    adapter = GatewayRoleAdapter(Gateway(), response_format_override="json_object")
    request = RoleRequest(
        role="handoff_summarizer",
        request_id="handoff_summarizer:test",
        phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30,
        max_tokens=512,
        context={"facts": ["src/app.py"]},
    )

    assert adapter.complete(request) == {"complete": True}
    assert len(payloads) == 2
    assert payloads[1]["messages"] == [
        {
            "role": "system",
            "content": "Return only the requested structured JSON object.",
        },
        {
            "role": "user",
            "content": '{"facts":["src/app.py"]}',
        },
        {
            "role": "assistant",
            "content": '{"partial":',
            "reasoning_content": "private analysis",
        },
        {
            "role": "user",
            "content": "Return only the required JSON object.",
        },
    ]
    assert payloads[1]["reasoning_effort"] == "none"


def test_gateway_role_repairs_malformed_structured_stop_response():
    calls = []

    class Gateway:
        def __init__(self):
            self.responses = iter((
                ModelTurnResult(
                    response={}, tool_calls=(), text='{"summary":"cut off',
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={}, content='{"summary":"cut off',
                    reasoning="long private analysis",
                ),
                ModelTurnResult(
                    response={}, tool_calls=(), text='{"summary":"complete"}',
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={}, content='{"summary":"complete"}',
                    reasoning="",
                ),
            ))

        def complete(self, request):
            calls.append(request)
            return next(self.responses)

    adapter = GatewayRoleAdapter(Gateway())
    result = adapter.complete(RoleRequest(
        role="handoff_summarizer",
        request_id="handoff_summarizer:malformed-stop",
        phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30,
        max_tokens=512,
        context={"facts": ["src/app.py"]},
    ))

    assert result == {"summary": "complete"}
    assert len(calls) == 2
    assert calls[1].reasoning_effort == "none"


def test_gateway_role_restarts_cleanly_after_tool_markup_mode_violation():
    payloads = []

    class Gateway:
        def __init__(self):
            self.responses = iter((
                ModelTurnResult(
                    response={}, tool_calls=(),
                    text='<tool_call>{"name":"read_file"}</tool_call>',
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={},
                    content='<tool_call>{"name":"read_file"}</tool_call>',
                    reasoning="I should inspect the changed files.",
                ),
                ModelTurnResult(
                    response={}, tool_calls=(), text='{"summary":"complete"}',
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={}, content='{"summary":"complete"}',
                    reasoning="",
                ),
            ))

        def complete(self, request):
            payloads.append(request.conversation.to_request_payload(
                "openai", "m", verdict_turn=True,
                keep_full_history_on_verdict=True,
                ephemeral_user_note=request.ephemeral_user_note,
                reasoning_effort=request.reasoning_effort,
            ))
            return next(self.responses)

    adapter = GatewayRoleAdapter(Gateway())
    result = adapter.complete(RoleRequest(
        role="handoff_summarizer", request_id="handoff:mode-violation",
        phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30, max_tokens=512, context={"facts": ["worker"]},
    ))

    assert result == {"summary": "complete"}
    assert payloads[1]["messages"][:2] == [
        {
            "role": "system",
            "content": "Return only the requested structured JSON object.",
        },
        {"role": "user", "content": '{"facts":["worker"]}'},
    ]
    assert not any(
        message["role"] == "assistant" for message in payloads[1]["messages"]
    )
    assert "mode violation" in payloads[1]["messages"][-1]["content"]


def test_gateway_role_restarts_cleanly_after_review_prose_mode_violation():
    payloads = []

    class Gateway:
        def __init__(self):
            self.responses = iter((
                ModelTurnResult(
                    response={}, tool_calls=(),
                    text="I will inspect the changed files before summarizing them.",
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={},
                    content="I will inspect the changed files before summarizing them.",
                    reasoning="",
                ),
                ModelTurnResult(
                    response={}, tool_calls=(), text='{"summary":"complete"}',
                    text_source="content", finish_reason="stop", usage={},
                    request_diagnostics={}, content='{"summary":"complete"}',
                    reasoning="",
                ),
            ))

        def complete(self, request):
            payloads.append(request.conversation.to_request_payload(
                "openai", "m", verdict_turn=True,
                keep_full_history_on_verdict=True,
                ephemeral_user_note=request.ephemeral_user_note,
                reasoning_effort=request.reasoning_effort,
            ))
            return next(self.responses)

    result = GatewayRoleAdapter(Gateway()).complete(RoleRequest(
        role="handoff_summarizer", request_id="handoff:review-prose",
        phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30, max_tokens=512, context={"facts": ["worker"]},
    ))

    assert result == {"summary": "complete"}
    assert not any(
        message["role"] == "assistant" for message in payloads[1]["messages"]
    )
    assert "non-json-prose" in payloads[1]["messages"][-1]["content"]


def test_critic_schema_ignores_prose_instead_of_rewriting_consequence_support():
    candidate = CandidateFinding("candidate-1", "root", "claim")
    rationale = "consequence_support:reachable_input_path; evidence_ids=evidence:1"

    assert _validated_critic_result(
        {"actions": [{
            "candidate_id": candidate.candidate_id,
            "action": "keep",
            "confidence_rationale": rationale,
        }]},
        (candidate,),
    ) == {"actions": [{
        "candidate_id": candidate.candidate_id,
        "action": "keep",
        "target_id": "",
    }]}


def test_critic_ignores_non_decision_fields_from_compatible_model_output():
    candidate = CandidateFinding("candidate-1", "root", "claim")

    result = _validated_critic_result(
        {"actions": [{
            "candidate_id": candidate.candidate_id,
            "action": "keep",
            "target_id": None,
            "reason": "supported by retained evidence",
            "evidence_ids": ["evidence:1"],
        }]},
        (candidate,),
    )

    assert result == {"actions": [{
        "candidate_id": candidate.candidate_id,
        "action": "keep",
        "target_id": "",
    }]}


def test_critic_response_diagnostics_are_bounded_and_attachment_safe():
    diagnostics = _critic_response_diagnostics({"actions": [{
        "candidate_id": "candidate-1",
        "action": "keep",
        "target_id": None,
        "rationale": "long model explanation is not copied here",
    }]})

    assert diagnostics["action_count"] == 1
    assert diagnostics["ignored_fields"] == ("rationale",)
    assert len(diagnostics["response_digest"]) == 64
    assert "long model explanation" not in str(diagnostics)


def test_verification_question_survives_long_preamble_without_expanding_public_note():
    from pr_reviewer.specialist_runtime.controller import _verification_question

    question = "Which setting enables automatic retries?"
    text = "Prior evidence:" + "a" * 64 + " confirms this. " + "Long recap. " * 60 + question + " More details."
    internal = _verification_question(text)
    assert question in internal and "evidence:" not in internal
    assert _verification_question(internal, public=True) == question


def test_partial_critic_result_identifies_only_missing_decisions():
    candidates = (
        CandidateFinding("candidate-1", "root-1", "first"),
        CandidateFinding("candidate-2", "root-2", "second"),
    )

    rows, missing = _partial_critic_result(
        {"actions": [{"candidate_id": "candidate-1", "action": "keep"}]},
        candidates,
    )

    assert rows == ({
        "candidate_id": "candidate-1",
        "action": "keep",
        "target_id": "",
    },)
    assert missing == ("candidate-2",)


def test_handoff_summary_parser_bounds_excess_reference_ids():
    proposal = _handoff_summary_proposal({
        "ai_reviewed_summary": "Reviewed the changed runtime behavior.",
        "human_focus": "Recheck the runtime boundary.",
        "referenced_paths": [],
        "referenced_component_ids": [],
        "referenced_obligation_ids": [f"obligation:{index}" for index in range(20)],
    })

    assert len(proposal.referenced_obligation_ids) == 12


def test_handoff_summary_parser_keeps_first_sentence_of_overlong_focus():
    proposal = _handoff_summary_proposal({
        "ai_reviewed_summary": "Reviewed retained runtime evidence.",
        "human_focus": (
            "Recheck the unresolved runtime boundary. "
            "The model could not retain all evidence."
        ),
        "referenced_paths": [],
        "referenced_component_ids": [],
        "referenced_obligation_ids": [],
    })

    assert proposal.human_focus == "Recheck the unresolved runtime boundary."


def test_handoff_summary_parser_allows_empty_human_focus():
    proposal = _handoff_summary_proposal({
        "what_changed_summary": "Updates the bounded runtime behavior.",
        "ai_reviewed_summary": "Reviewed retained runtime evidence.",
        "human_focus": "",
    })

    assert proposal.human_focus == ""


def test_unresolved_high_risk_coverage_becomes_an_actionable_verification_request():
    obligation = CoverageObligation(
        obligation_id="obligation:high-risk",
        origin="recipe",
        subject="durable session recovery",
        risk_tier="high",
        unresolved_policy="block_when_unresolved",
        explanation="The specialist did not retain enough recovery evidence.",
    )

    requests = _coverage_verification_requests((obligation,), (obligation.id,))

    assert requests == ({
        "question": (
            "Can a human recheck the unresolved high-risk coverage areas "
            "before merging? Focus areas: durable session recovery."
        ),
        "reason": (
            "durable session recovery: The specialist did not retain enough "
            "recovery evidence."
        ),
        "related_obligation_ids": (obligation.id,),
    },)


def test_multiple_unresolved_coverage_gaps_are_aggregated_for_handoff():
    obligations = (
        CoverageObligation(
            obligation_id="obligation:one",
            origin="recipe",
            subject="durable session recovery",
            risk_tier="high",
            unresolved_policy="block_when_unresolved",
            explanation="Recovery evidence is incomplete.",
        ),
        CoverageObligation(
            obligation_id="obligation:two",
            origin="recipe",
            subject="model transport compatibility",
            risk_tier="high",
            unresolved_policy="block_when_unresolved",
            explanation="Wire-format evidence is incomplete.",
        ),
    )

    requests = _coverage_verification_requests(
        obligations, (item.id for item in obligations),
    )

    assert len(requests) == 1
    assert requests[0]["related_obligation_ids"] == (
        "obligation:one", "obligation:two",
    )
    assert "durable session recovery" in requests[0]["question"]
    assert "model transport compatibility" in requests[0]["question"]
    assert "Recovery evidence is incomplete." in requests[0]["reason"]
    assert "Wire-format evidence is incomplete." in requests[0]["reason"]


def test_generic_coverage_warning_does_not_require_a_detail_note(tmp_path):
    state = _RunState.__new__(_RunState)
    state.review = AdjudicatedReview()
    state.inputs = _inputs(tmp_path)
    state.retention_verification_requests = ()
    state.coverage_verification_requests = ({"question": "coverage"},)
    state.source_requests = []

    assert ReviewController._required_note_count(state) == 0


def test_deterministic_change_overview_describes_behavioral_themes_not_hunks(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        changed_files=(
            ".github/workflows/ai-pr-review.yaml",
            "pr_reviewer/conversation.py",
            "pr_reviewer/specialist_runtime/controller.py",
            "pr_reviewer/github_review_notes.py",
        ),
        topology={
            "changed_files": [
                ".github/workflows/ai-pr-review.yaml",
                "pr_reviewer/conversation.py",
                "pr_reviewer/specialist_runtime/controller.py",
                "pr_reviewer/github_review_notes.py",
            ],
            "components": [
                {"id": "orchestration", "changed_files": [
                    "pr_reviewer/specialist_runtime/controller.py",
                ]},
            ],
            "change_facts": {
                "facts": {
                    ".github/workflows/ai-pr-review.yaml": {
                        "workflow_keys": ["specialist_max_tool_calls_per_session"],
                    },
                },
            },
        },
    )

    overview = _deterministic_change_overview(inputs)["overview"]

    assert "workflow/action configuration" in overview
    assert "specialist tool-call budgeting" in overview
    assert "reasoning/session continuity" in overview
    assert "new lines" not in overview


def test_deterministic_handoff_focus_explains_unresolved_coverage():
    obligation = CoverageObligation(
        obligation_id="obligation:publishing",
        origin="recipe",
        subject="publishing hygiene",
        risk_tier="high",
        unresolved_policy="block_when_unresolved",
    )

    focus = _deterministic_handoff_focus((obligation,), (obligation.id,), True)

    assert focus == (
        "Recheck publishing hygiene because the AI did not retain enough "
        "evidence to resolve this high-risk area.",
    )


def test_deterministic_reviewed_summary_describes_scope_not_methods():
    summary = _deterministic_reviewed_summary(
        evidence_paths=("pr_reviewer/conversation.py", "tests/test_runtime.py"),
        component_ids=("model-transport", "tests"),
        reviewed_obligations=(
            CoverageObligation(
                obligation_id="obligation:one",
                origin="recipe",
                subject="model transport",
            ),
        ),
    )

    assert summary == (
        "The AI examined assigned behavior across model-transport and tests using retained "
        "changed evidence from `pr_reviewer/conversation.py`, `tests/test_runtime.py`.",
    )


def test_deterministic_reviewed_summary_does_not_claim_unretained_changed_paths():
    summary = _deterministic_reviewed_summary(
        evidence_paths=(),
        component_ids=("runtime",),
        reviewed_obligations=(CoverageObligation(
            obligation_id="obligation:one", origin="recipe", subject="runtime",
        ),),
    )

    assert summary == ()


@pytest.mark.parametrize(
    "proposal",
    [
        {
            "overview": "Updates worker delivery.",
            "key_changes": [{
                "path": "src/unchanged.py",
                "component": "worker",
                "summary": "Changes retry behavior.",
            }],
            "cross_component_effects": [],
            "uncertainties": [],
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [{
                "path": "src/worker.py",
                "component": "unknown-component",
                "summary": "Changes retry behavior.",
            }],
            "cross_component_effects": [],
            "uncertainties": [],
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": [],
            "verdict": "approve",
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": [],
            "findings": [{"path": "src/worker.py", "claim": "bug"}],
        },
        {
            "overview": "All changed behavior is fully covered and verified.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": [],
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [{
                "path": "src/worker.py",
                "component": "worker",
                "summary": "Introduces a bug that drops retries.",
            }],
            "cross_component_effects": [],
            "uncertainties": [],
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": ["The pull request is safe to merge."],
        },
        {
            "overview": "Updates worker delivery.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": ["Every branch is tested."],
        },
    ],
)
def test_change_overview_rejects_non_authoritative_claims(proposal, tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload({
                "src/worker.py": {
                    "change_type": "modifies",
                    "symbols": ["deliver"],
                },
            }),
        },
    )

    with pytest.raises(ValueError):
        controller_module._validated_change_overview(proposal, inputs)


@pytest.mark.parametrize("tracked", [("ci/capture-e2e.sh",), ("ci/capture-e2e.sh", "other/capture-e2e.sh")])
def test_change_overview_accepts_filename_mentions_without_resolving_basename(tmp_path, tracked):
    inputs = replace(_inputs(tmp_path), changed_files=("ci/capture-e2e.sh",), tracked_paths=tracked)
    proposal = {"overview": "Updates capture-e2e.sh to retain browser diagnostics."}
    assert controller_module._validated_change_overview(proposal, inputs)["overview"] == proposal["overview"]


def test_change_overview_accepts_supported_filename_patterns(tmp_path):
    inputs = replace(_inputs(tmp_path), changed_files=("renovate.json",))
    proposal = {"overview": "Adds a regex manager for jqassistant.yml and jqassistant.yaml files."}
    assert controller_module._validated_change_overview(proposal, inputs)["overview"] == proposal["overview"]


def test_change_overview_accepts_descriptive_verdict_and_coverage_terms(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload({
                "src/worker.py": {
                    "change_type": "modifies",
                    "symbols": ["derive_verdict", "coverage_state"],
                },
            }),
        },
    )
    proposal = {
        "overview": "Updates worker review-state handling.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": (
                "Separates coverage incompleteness from defect verdicts in the "
                "human-facing handoff."
            ),
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    validated = controller_module._validated_change_overview(proposal, inputs)

    assert validated["key_changes"][0]["summary"] == (
        proposal["key_changes"][0]["summary"]
    )


@pytest.mark.parametrize(
    "field",
    ["overview", "key_change", "cross_component_effect", "uncertainty"],
)
def test_change_overview_accepts_plain_unchanged_paths_in_every_prose_field(
    field,
    tmp_path,
):
    inputs = replace(
        _inputs(tmp_path),
        changed_files=("src/worker.py", "docs/guide.md"),
        topology={
            "changed_files": ["src/worker.py", "docs/guide.md"],
            "path_components": {
                "src/worker.py": "worker",
                "docs/guide.md": "docs",
            },
            "components": [
                {"id": "worker", "changed_files": ["src/worker.py"]},
                {"id": "docs", "changed_files": ["docs/guide.md"]},
            ],
            "change_facts": _change_facts_payload({}),
        },
    )
    references = "References src/unchanged.py and README.md."
    proposal = {
        "overview": "Updates worker delivery and documentation.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [{
            "components": ["worker", "docs"],
            "summary": "Aligns worker behavior with its guide.",
        }],
        "uncertainties": ["Runtime intent remains bounded to changed facts."],
    }
    if field == "overview":
        proposal["overview"] = references
    elif field == "key_change":
        proposal["key_changes"][0]["summary"] = references
    elif field == "cross_component_effect":
        proposal["cross_component_effects"][0]["summary"] = references
    else:
        proposal["uncertainties"][0] = references

    assert references in str(controller_module._validated_change_overview(proposal, inputs))


@pytest.mark.parametrize(
    "reference",
    [
        "Dockerfile",
        ".env",
        "scripts/review",
        "unknown/tool",
        "UNKNOWN.txt",
    ],
)
def test_change_overview_accepts_tracked_and_unknown_path_like_tokens(
    tmp_path,
    reference,
):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=(
            "src/worker.py",
            "Dockerfile",
            ".env",
            "scripts/review",
        ),
    )
    proposal = {
        "overview": f"Updates worker delivery and references {reference}.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    assert controller_module._validated_change_overview(proposal, inputs)["overview"] == proposal["overview"]


def test_change_overview_accepts_controller_supplied_context_path_without_claiming_change(
    tmp_path,
):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=("src/worker.py", "src/consumer.py"),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {
                "affected_consumers": ["src/consumer.py"],
            },
        },
    )
    proposal = {
        "overview": "Updates worker delivery and affects src/consumer.py.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    validated = controller_module._validated_change_overview(proposal, inputs)

    assert validated["overview"] == proposal["overview"]


def test_change_overview_allows_direct_claim_when_context_path_is_also_changed(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {"affected_consumers": ["src/worker.py"]},
        },
    )
    proposal = {
        "overview": "Changes src/worker.py retry handling.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Updates src/worker.py retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    validated = controller_module._validated_change_overview(proposal, inputs)

    assert validated["overview"] == proposal["overview"]


def test_change_overview_keeps_context_path_prose_non_authoritative(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=("src/worker.py", "src/consumer.py"),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {
                "affected_consumers": ["src/consumer.py"],
            },
        },
    )
    proposal = {
        "overview": "Changes src/consumer.py while updating worker delivery.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    assert controller_module._validated_change_overview(proposal, inputs)["overview"] == proposal["overview"]


@pytest.mark.parametrize(
    "overview",
    (
        "Changes in src/consumer.py while updating worker delivery.",
        "The change to src/consumer.py affects delivery.",
        "Adds behavior to src/consumer.py while updating worker delivery.",
        "Refactoring of src/consumer.py affects delivery.",
        "src/consumer.py was modified by the change.",
        "The src/consumer.py file was changed.",
    ),
)
def test_change_overview_does_not_classify_prose_context_path_claims(
    tmp_path, overview,
):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=("src/worker.py", "src/consumer.py"),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {
                "affected_consumers": ["src/consumer.py"],
            },
        },
    )
    proposal = {
        "overview": overview,
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    assert controller_module._validated_change_overview(proposal, inputs)["overview"] == overview


def test_handoff_accepts_direct_context_path_claim_as_non_authoritative_prose(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=("src/worker.py", "src/consumer.py"),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {
                "affected_consumers": ["src/consumer.py"],
            },
        },
    )

    result = _controller(
        tmp_path,
            finalizer=lambda _request: {
                "ai_reviewed_summary": (
                    "The review traced how src/consumer.py affects delivery."
                ),
            "human_focus": "Recheck the worker boundary.",
            "referenced_paths": ["src/consumer.py"],
            "referenced_component_ids": ["worker"],
            "referenced_obligation_ids": [],
        },
    ).run(inputs)

    assert "The review traced how src/consumer.py affects delivery." in result.handoff.markdown
    assert result.handoff.ai_reviewed == (
        "The review traced how src/consumer.py affects delivery.",
    )


def test_handoff_accepts_topology_context_path_as_natural_language_reference(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        tracked_paths=("src/worker.py", "src/consumer.py"),
        topology={
            **_inputs(tmp_path).topology,
            "context_paths": {
                "affected_consumers": ["src/consumer.py"],
            },
        },
    )

    def summarizer(_request):
        return {
            "ai_reviewed_summary": (
                "The review traced delivery into `src/consumer.py` as an affected "
                "consumer."
            ),
            "human_focus": "Recheck the worker boundary.",
            "referenced_paths": ["src/consumer.py"],
            "referenced_component_ids": ["worker"],
            "referenced_obligation_ids": [],
        }

    result = _controller(tmp_path, finalizer=summarizer).run(inputs)

    assert result.handoff.ai_reviewed == (
        "The review traced delivery into `src/consumer.py` as an affected consumer.",
    )
    assert "src/consumer.py" in result.handoff.markdown
    assert "referenced_paths" not in result.handoff.markdown


@pytest.mark.parametrize(
    "url",
    [
        "https://docs.example.com/guide.md",
        "www.example.com/guide.md",
        "docs.example.com/guide.md",
        "https://docs.example.ai/guide.md",
        "www.example.ai/guide.md",
        "docs.example.ai/guide.md",
        "docs.example.museum/guide.md",
        "docs.example.ai",
        "docs.example.museum",
    ],
)
def test_change_overview_path_validation_ignores_urls(tmp_path, url):
    inputs = _inputs(tmp_path)
    proposal = {
        "overview": (
            "Updates worker delivery using design context from "
            f"{url}."
        ),
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    validated = controller_module._validated_change_overview(
        proposal, inputs,
    )

    assert validated["overview"] == proposal["overview"]


def test_critic_receives_bounded_retained_evidence_excerpt_and_metadata(tmp_path):
    observed = {}

    def critic(request):
        observed.update(request.context)
        return _critic_role(request)

    _controller(tmp_path, critic=critic).run(_inputs(tmp_path))

    evidence = observed["candidate_evidence"]
    assert tuple(evidence) == ("candidate-delivery",)
    item = evidence["candidate-delivery"][0]
    assert item["evidence_id"].startswith("evidence:")
    assert item["path"] == "src/worker.py"
    assert item["category"] == "implementation"
    assert item["tool"] == "read_file"
    assert item["content_excerpt"] == "def process(): pass"
    assert len(item["content_excerpt"].encode("utf-8")) <= 1200
    assert item["excerpt_truncated"] is False
    assert item["retained_bytes"] == len(b"def process(): pass")
    assert "candidate_assessments" in observed


def test_critic_sizes_full_sources_before_splitting_and_preserves_small_budget_fallback(tmp_path):
    observed = []

    def critic(request):
        observed.append(request.context)
        return {"actions": [{"candidate_id": item.candidate_id, "action": "keep"}
                            for item in request.context["candidates"]]}

    critic.max_context_bytes = 9000
    controller = _controller(tmp_path, critic=critic)
    state = _RunState(_inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    source = "head\n" * 1000 + "const DEFAULT_MAX_PATHS: usize = 10_000;"
    candidates = tuple(CandidateFinding(candidate_id=f"C{i}", root_cause_fingerprint="r", claim="claim")
                       for i in range(2))
    context = {
        "candidates": candidates, "candidate_assessments": {}, "obligations": {},
        "candidate_evidence": {item.candidate_id: ({
            "evidence_id": "E1", "retained_bytes": len(source), "content_excerpt": source[:1200],
            "excerpt_selection": "source prefix", "excerpt_truncated": True,
        },) for item in candidates},
    }
    retained = {"E1": state.evidence.add_tool_result(
        session_id="s", tool="read_file", arguments={"path": "rate_limit.rs"},
        result={"status": "ok", "content": source},
    )}
    expanded = controller._expand_critic_evidence(context, retained, critic.max_context_bytes)
    _, fallback, count = controller._run_critic_batches(state, expanded)
    assert count == len(observed) == 2 and not fallback
    for batch in observed:
        assert controller._critic_context_bytes(batch) <= critic.max_context_bytes
        record = next(iter(batch["candidate_evidence"].values()))[0]
        assert record["content_excerpt"] == source and not record["excerpt_truncated"]
    small = controller._expand_critic_evidence(context, retained, 4000)
    excerpt = small["candidate_evidence"]["C0"][0]
    assert excerpt["excerpt_truncated"] and 1200 <= len(excerpt["content_excerpt"]) < len(source)


def test_critic_receives_latest_collector_doubts_not_private_todos(tmp_path):
    observed = {}

    class DoubtfulSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            return replace(result, checkpoint=replace(
                result.checkpoint, working_summary="The credential premise is not established.",
                unknowns=("The SDK may use a different credential.",),
            ), delegated_excerpts=({
                "source_evidence_id": result.checkpoint.evidence_ids[0],
                "text": "process()", "locator": "line 1",
            },))

        def finalize(self):
            return replace(self.explore(), state=SessionState.COMPLETE)

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return DoubtfulSession(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        observed.update(request.context)
        return _critic_role(request)

    _controller(tmp_path, critic=critic, session_factory=factory).run(_inputs(tmp_path))
    assessment = observed["candidate_assessments"]["candidate-delivery"][0]
    assert assessment["working_summary"] == "The credential premise is not established."
    assert assessment["unknowns"] == ("The SDK may use a different credential.",)
    assert "PRIVATE TODO" not in str(observed["candidate_assessments"])
    excerpt = observed["candidate_evidence"]["candidate-delivery"][0]
    assert excerpt["content_excerpt"] == "def process(): pass"
    assert excerpt["excerpt_truncated"] is False
    assert excerpt["excerpt_selection"] == "full retained source"
    assert excerpt["excerpt_locator"] == "line 1"
    assert excerpt["truncated"] is False


def test_critic_keeps_uncited_helper_caveats_and_prior_rejections(tmp_path):
    observed = {}

    class RepairedSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            return replace(result, candidate_rejections=({
                "claim": "Runtime rejects this invocation.",
                "reason": "consequence proof is truncated",
                "evidence_ids": ("evidence:old-manual",),
            },), delegated_assessments=({
                "source_evidence_ids": ("evidence:old-manual",),
                "question": "Does the runtime reject this invocation?",
                "summary": "The invocation section was not supplied.",
                "uncertainties": ("The argument semantics remain unverified.",),
                "source_truncated": True,
            },))

        def finalize(self):
            return replace(self.explore(), state=SessionState.COMPLETE)

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return RepairedSession(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        observed.update(request.context)
        return _critic_role(request)

    _controller(tmp_path, critic=critic, session_factory=factory).run(_inputs(tmp_path))
    assessment = observed["candidate_assessments"]["candidate-delivery"][0]
    assert assessment["prior_candidate_rejections"][0]["reason"] == "consequence proof is truncated"
    helper = assessment["delegated_assessments"][0]
    assert helper["uncertainties"] == ("The argument semantics remain unverified.",)
    assert helper["source_truncated"] is True
    assert "evidence:old-manual" not in str(observed["candidate_evidence"])


def _policy() -> ReviewPolicy:
    return ReviewPolicy.minimal(recipes=(RecipePolicy(
        id="delivery",
        title="Delivery",
        objective="Trace delivery behavior",
        execution="integrated",
        match={"file_roles_any": ("implementation",)},
        expected_evidence=("implementation",),
    ),))


@pytest.mark.parametrize("role, phase", [
    ("remainder_planner", RunPhase.PLANNING), ("critic", RunPhase.FINALIZATION),
])
@pytest.mark.parametrize("fits_context", [True, False])
def test_configured_role_budget_reaches_provider(tmp_path, role, phase, fits_context):
    config = cli.CliConfig.from_env({
        "AI_BASE_URL": "http://localhost:1234/v1", "AI_MODEL": "test",
        "SPECIALIST_MAX_TOKENS": "8192", "SPECIALIST_PLANNER_MAX_TOKENS": "8192",
    }, workspace=tmp_path)
    controller = cli.build_controller(config)
    component = getattr(controller, role)
    requests = []

    def transport(_url, _format, payload, _key, _timeout, **_kwargs):
        requests.append(payload)
        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}

    component.gateway.transport = transport
    if not fits_context:
        component.gateway.rendered_request_bytes = lambda _request: config.model_context_tokens * 3
    state = _RunState(
        replace(_inputs(tmp_path), config=config.runtime), EventJournal(),
        RunDeadline(time.monotonic(), 100, PhaseShares()), EvidenceStore(),
    )
    def request_role():
        return controller._model_request(
            state, role=role, request_id="configured-budget", phase=phase,
            component=component, method="complete", context={},
        )

    if not fits_context:
        with pytest.raises(ValueError, match="rendered context exceeds token limit"):
            request_role()
        assert not requests
        return
    request_role()
    assert requests[0]["max_tokens"] == 8192


def _inputs(tmp_path) -> ReviewInputs:
    del tmp_path
    return ReviewInputs(
        repository="owner/repository",
        pr_number=17,
        base_sha="a" * 40,
        head_sha="b" * 40,
        topology={
            "changed_files": ["src/worker.py"],
            "file_roles": ["implementation"],
            "components": [{"id": "worker", "changed_files": ["src/worker.py"]}],
        },
        classification={"risk_flags": []},
        policy=_policy(),
        config=RuntimeConfig(
            review_deadline_sec=100,
            model_request_timeout_sec=1,
            max_sessions=4,
            max_followup_sessions=1,
            session_limits=BudgetLimits(model_turns=8, tool_calls=8, recoveries=1),
        ),
        changed_files=("src/worker.py",),
        artifact_path="specialist-review-artifact.json",
        allow_approve=True,
        publishing_mode="review_comment",
    )


def _planner(obligations, topology, config):
    del topology, config
    ids = [item.id for item in obligations if item.mandatory and item.required_evidence]
    required = sorted({category for item in obligations for category in item.required_evidence})
    paths = sorted({path for item in obligations for path in (*item.scope, *item.seed_hints)})
    priority_order = {"critical": 0, "high": 1, "normal": 2, "low": 3}
    priority = min(
        (item.risk_tier for item in obligations if item.id in ids),
        key=lambda value: priority_order.get(value, 2),
    )
    return {"assignments": [{
        "id": "worker-flow",
        "title": "Worker flow",
        "objective": "Review the changed worker behavior",
        "obligation_ids": ids,
        "lenses": ["delivery"],
        "seed_paths": paths,
        "boundary_paths": [],
        "expected_evidence": required,
        "estimated_turns": len(ids),
        "priority": priority,
        "overlap_justification": "",
    }]}


def _planner_role(request):
    return _planner(
        request.context["obligations"],
        request.context["topology"],
        request.context["config"],
    )


def _critic_role(request):
    return {
        "decisions": [
            {"candidate_id": item.candidate_id, "action": "keep"}
            for item in request.context["candidates"]
        ]
    }


@dataclass
class _SuccessfulSession:
    assignment: object
    evidence_store: object
    obligations: tuple[object, ...]
    expected_session_id: str

    def __post_init__(self):
        self.session_id = self.expected_session_id
        self.candidate_findings = ()

    def update_lease(self, lease):
        self.lease = lease

    def explore(self):
        evidence_ids = []
        for category in sorted({
            category
            for obligation in self.obligations
            if obligation.id in self.assignment.obligation_ids
            for category in obligation.required_evidence
        }):
            record = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_file",
                arguments={"path": "src/worker.py", "category": category},
                result={"status": "ok", "content": "def process(): pass"},
                category=category,
            )
            evidence_ids.append(record.id)
        first_obligation = self.assignment.obligation_ids[0]
        self.candidate_findings = (CandidateFinding(
            candidate_id="candidate-delivery",
            root_cause_fingerprint="model-value",
            claim="A retry can process one delivery twice",
            affected_location="src/worker.py:7",
            causal_chain="The retry path repeats processing after an ambiguous result.",
            severity="minor",
            category="failure_recovery",
            supporting_evidence_ids=(evidence_ids[0],),
            related_obligation_ids=(first_obligation,),
            collector_session_id=self.session_id,
            model_identity="specialist-test",
            confidence_rationale=(
                "consequence_support:reachable_input_path; "
                f"evidence_ids={evidence_ids[0]}; input=ambiguous result; "
                "condition=retry path repeats processing; "
                "outcome=One delivery can be applied twice"
            ),
            user_visible_consequence="One delivery can be applied twice.",
            manual_validation="Force the retry path and verify one processing result.",
        ),)
        checkpoint = SessionCheckpoint(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            evidence_ids=tuple(evidence_ids),
            candidate_finding_ids=("candidate-delivery",),
            obligation_assessments=tuple(
                ObligationAssessment(
                    target=f"O{index}",
                    obligation_id=obligation_id,
                    disposition=ObligationDisposition.COVERED,
                    reason="The assigned scope was inspected with retained repository evidence.",
                    evidence_ids=tuple(evidence_ids),
                    assessed_paths=next(
                        item.scope for item in self.obligations
                        if item.id == obligation_id
                    ),
                    assessment_version=1,
                )
                for index, obligation_id in enumerate(
                    self.assignment.obligation_ids, start=1,
                )
            ),
        )
        return SessionResult(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            checkpoint=checkpoint,
            budget=BudgetUsage(model_turns=1, tool_calls=len(evidence_ids)),
            advertised_tools=("read_file", "web_search"),
            tool_activity=({
                "tool": "read_file", "calls": len(evidence_ids),
                "successful": len(evidence_ids), "rejected": 0,
                "deferred": 0, "errors": 0,
                "evidence_retained": len(evidence_ids),
            },),
        )

    def finalize(self):
        result = self.explore()
        return SessionResult(
            session_id=result.session_id,
            state=SessionState.COMPLETE,
            checkpoint=result.checkpoint,
            budget=result.budget,
            report={"summary": "Worker delivery reviewed", "recommendation": "approve"},
            advertised_tools=result.advertised_tools,
            tool_activity=result.tool_activity,
        )


@pytest.mark.parametrize("outcome,second,expected", [
    ("resubmit", "keep", "keep"), ("resubmit", "request_verification", "request_verification"),
    ("resubmit", "reject", "reject"), ("drop", None, "reject"),
    ("keep_verification", None, "request_verification"), ("failed", None, "request_verification"),
    ("bad_id", None, "request_verification"),
    ("no_question", None, "request_verification"), ("search_only", None, "request_verification"),
])
def test_one_verification_round_preserves_unresolved_requests(tmp_path, outcome, second, expected):
    calls = []
    question = "Are duplicate deliveries allowed?"

    class Verifier(_SuccessfulSession):
        def verify_candidate(self, candidate, premise):
            calls.append("specialist")
            assert premise == question
            if outcome == "failed":
                raise TimeoutError("verification unavailable")
            record = self.evidence_store.add_tool_result(
                session_id=self.session_id, tool="web_search" if outcome == "search_only" else "read_file",
                arguments={"path": "contract.md"},
                result={"status": "ok", "content": "Retry can repeat delivery."}, category="implementation",
            )
            return SessionResult(
                session_id=self.session_id, state=SessionState.COMPLETE,
                checkpoint=SessionCheckpoint(session_id=self.session_id, state=SessionState.COMPLETE),
                budget=BudgetUsage(model_turns=1, tool_calls=1),
            ), {"outcome": "resubmit" if outcome in ("bad_id", "search_only") else outcome, "conclusion": "Read contract",
                "evidence_ids": ["unknown" if outcome == "bad_id" else record.id]}

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return Verifier(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        calls.append("critic")
        item, = request.context["candidates"]
        if "verification" in request.context:
            assert any(row["path"] == "contract.md" for row in request.context["candidate_evidence"][item.candidate_id])
            action = second
        else:
            action = "request_verification"
        return {"actions": [{"candidate_id": item.candidate_id, "action": action,
                             "verification_question": "" if outcome == "no_question" else question}]}

    inputs = _inputs(tmp_path)
    inputs = replace(inputs, config=replace(inputs.config, max_sessions=1, max_followup_sessions=0))
    result = _controller(tmp_path, critic=critic, session_factory=factory).run(inputs)
    if outcome != "failed":
        assert not [event.payload for event in result.events if event.kind == "candidate_verification_failed"]
    expected_calls = ["critic"] if outcome == "no_question" else ["critic", "specialist"]
    skips = [e.payload["reason"] for e in result.events if e.kind == "candidate_verification_skipped"]
    assert skips == (["missing_question"] if outcome == "no_question" else [])
    assert calls == expected_calls + (["critic"] if second else [])
    if expected == "request_verification" and outcome != "no_question":
        assert any(question in note.markdown for note in result.notes)
    assert bool(result.artifact["accepted_candidates"]) == (expected == "keep")
    assert bool(result.artifact["rejected_candidates"]) == (expected == "reject")
    assert any(note.kind.value == "verification_request" for note in result.notes) == (expected == "request_verification")


def test_critic_verification_caps_sessions_independently_and_retains_skipped_request(tmp_path):
    class Verifier(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            original, = self.candidate_findings
            self.candidate_findings = tuple(
                replace(original, candidate_id=f"issue-{i}", claim=f"Retry violates contract {i}",
                        affected_location=f"src/worker.py:{i}", root_cause_fingerprint=f"cause-{i}")
                for i in (7, 8, 9)
            )
            return replace(result, checkpoint=replace(result.checkpoint, candidate_finding_ids=tuple(
                item.candidate_id for item in self.candidate_findings
            )))

        def verify_candidate(self, candidate, premise):
            return SessionResult(
                session_id=self.session_id, state=SessionState.COMPLETE,
                checkpoint=SessionCheckpoint(session_id=self.session_id, state=SessionState.COMPLETE),
                budget=BudgetUsage(model_turns=1),
            ), {"outcome": "keep_verification", "conclusion": "Evidence insufficient."}

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return Verifier(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        return {"actions": [{"candidate_id": item.candidate_id, "action": "request_verification",
                             "verification_question": f"Can {item.candidate_id} occur?"}
                            for item in request.context["candidates"]]}

    result = _controller(tmp_path, critic=critic, session_factory=factory).run(_inputs(tmp_path))
    events = result.artifact["events"]
    assert sum(e["kind"] == "candidate_verification_started" for e in events) == 2
    skipped, = [e["payload"] for e in events if e["kind"] == "candidate_verification_skipped"]
    assert skipped["reason"] == "verification_session_limit"
    assert any(skipped["candidate_id"] in note.markdown for note in result.notes)


@pytest.mark.parametrize("decision", ["keep", "request_verification"])
def test_verification_discovery_gets_independent_nonrecursive_critic(tmp_path, decision):
    seen = []

    class Verifier(_SuccessfulSession):
        def verify_candidate(self, candidate, premise):
            evidence = self.evidence_store.add_tool_result(
                session_id=self.session_id, tool="read_file", arguments={"path": "src/worker.py"},
                result={"status": "ok", "content": "The retry path repeats processing."}, category="implementation",
            )
            self.candidate_findings = (replace(
                candidate, candidate_id="distinct", claim="A different retry fails",
                collector_session_id=self.session_id, supporting_evidence_ids=(evidence.id,),
                confidence_rationale=candidate.confidence_rationale.replace(candidate.supporting_evidence_ids[0], evidence.id),
            ),)
            return SessionResult(
                session_id=self.session_id, state=SessionState.COMPLETE,
                checkpoint=SessionCheckpoint(session_id=self.session_id, state=SessionState.COMPLETE),
                budget=BudgetUsage(model_turns=1, tool_calls=1),
            ), {"outcome": "drop", "conclusion": "The original concern was disproved.", "evidence_ids": [evidence.id]}

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return Verifier(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        item, = request.context["candidates"]
        seen.append(item.candidate_id)
        return {"actions": [{"candidate_id": item.candidate_id, "verification_question": "Which branch runs?",
                             "action": decision if item.candidate_id == "distinct" else "request_verification"}]}

    result = _controller(tmp_path, critic=critic, session_factory=factory).run(_inputs(tmp_path))
    assert seen == ["candidate-delivery", "distinct"]
    assert {d["candidate_id"]: d["action"] for d in result.artifact["candidate_dispositions"]} == {
        "candidate-delivery": "reject", "distinct": decision,
    }


def test_controller_runs_obligations_assignments_sessions_and_finalizer(tmp_path):
    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return _SuccessfulSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    controller = ReviewController(
        planner=_planner_role,
        session_factory=factory,
        critic=_critic_role,
        finalizer=lambda request: FinalizerProposal(
            component_ids=("worker",),
            recipe_ids=("delivery",),
        ),
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    )

    result = controller.run(_inputs(tmp_path))

    assert result.artifact["evaluation_status"] == "complete"
    assert result.artifact["recipes"]["delivery"]["status"] == "covered"
    assert result.handoff.markdown.startswith("## AI Review Handoff")
    assert result.notes[0].evidence_ids
    assert result.verdict in {"approve", "request_changes", "notice"}
    assert result.artifact["budgets"]["global_limits"] == {
        "model_turns": 320, "tool_calls": 640,
    }
    assert result.artifact["budgets"]["global_remaining"]["model_turns"] >= 0
    assert result.artifact["assignments"][0]["families"]
    tool_activity = {
        item["tool"]: item for item in result.artifact["tool_activity"]
    }
    assert tool_activity["read_file"]["calls"] >= 1
    assert tool_activity["read_file"]["evidence_retained"] >= 1
    assert tool_activity["web_search"]["advertised_sessions"] >= 1
    assert result.artifact["external_access"]["access_request_count"] == 0
    assert "arguments" not in json.dumps(result.artifact["tool_activity"])
    malformed = dict(result.artifact)
    malformed["tool_activity"] = [{"tool": "read_file", "calls": -1}]
    with pytest.raises(ValueError, match="tool activity"):
        controller._validate_artifact(malformed)
    assert result.artifact_path == tmp_path / "specialist-review-artifact.json"
    assert result.artifact_path.read_bytes().startswith(b'{"accepted_candidates"')
    assert [event.payload["phase"] for event in result.events if event.kind == "phase_changed"] == [
        "precheck", "planning", "initial", "followup", "finalization",
        "publish_ready", "complete",
    ]


def test_controller_generates_guidance_for_accepted_finding_without_degrading(tmp_path):
    calls = []

    def remediator(request):
        calls.append(request)
        return {
            "kind": "guidance",
            "guidance": "Keep the delivery idempotency key stable across retries.",
        }

    result = _controller(tmp_path, remediator=remediator).run(_inputs(tmp_path))

    assert len(calls) == 1
    assert calls[0].role == "remediator"
    assert calls[0].context["finding"]["claim"] == "A retry can process one delivery twice"
    assert "evidence_context" in calls[0].context
    assert "Suggested approach" in result.notes[0].markdown
    assert result.artifact["remediation"]["generated"] == 1
    assert not any(
        item["component"] == "remediator"
        for item in result.artifact["degradation"]
    )


def test_remediator_evidence_context_uses_configured_character_limit(tmp_path):
    calls = []

    def remediator(request):
        calls.append(request)
        return {"kind": "guidance", "guidance": "Keep the retry idempotent."}

    inputs = _inputs(tmp_path)
    inputs = replace(
        inputs,
        config=replace(inputs.config, remediator_max_evidence_chars=5),
    )
    _controller(tmp_path, remediator=remediator).run(inputs)

    evidence = calls[0].context["evidence_context"]
    assert sum(len(str(item["content"])) for item in evidence) <= 5


def test_line_less_finding_requests_guidance_only_remediation(tmp_path):
    calls = []

    class FileFindingSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.candidate_findings = (
                replace(self.candidate_findings[0], affected_location="src/worker.py"),
            )
            return result

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return FileFindingSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    def remediator(request):
        calls.append(request)
        return {"kind": "guidance", "guidance": "Restore idempotent processing."}

    result = _controller(
        tmp_path, session_factory=factory, remediator=remediator,
    ).run(_inputs(tmp_path))

    assert calls[0].context["finding"]["affected_line"] is None
    assert "exact" not in calls[0].context["output_contract"]
    assert set(calls[0].context["output_contract"]) == {"guidance", "skip"}
    assert "Suggested approach" in result.notes[0].markdown


def test_invalid_remediation_is_omitted_without_losing_finding(tmp_path):
    result = _controller(
        tmp_path,
        remediator=lambda _request: {
            "kind": "exact", "start_line": 999, "end_line": 999,
            "replacement": "unsafe()",
        },
    ).run(_inputs(tmp_path))

    assert len(result.artifact["accepted_candidates"]) == 1
    assert "Suggested change" not in result.notes[0].markdown
    assert result.artifact["remediation"]["generated"] == 0
    assert result.artifact["remediation"]["diagnostics"][0]["status"] == "rejected"


@pytest.mark.parametrize("replacement_fields, expected_suggestion", [
    ({"replacement": "def process(): return process_once()"},
     "```suggestion\ndef process(): return process_once()\n```"),
    ({"replacement": ""}, "```suggestion\n```"),
    ({}, None),
    ({"replacement": None}, None),
    ({"replacement": 123}, None),
    ({"replacement": False}, None),
    ({"replacement": []}, None),
    ({"replacement": {}}, None),
])
def test_controller_generates_exact_remediation_from_retained_diff(
    tmp_path, replacement_fields, expected_suggestion,
):
    class DiffSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            diff = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_pr_diff",
                arguments={"path": "src/worker.py"},
                result={
                    "status": "ok",
                    "content": (
                        "diff --git a/src/worker.py b/src/worker.py\n"
                        "--- a/src/worker.py\n+++ b/src/worker.py\n"
                        "@@ -6,2 +6,2 @@\n context\n+def process(): pass\n"
                    ),
                },
                category="implementation",
                source="src/worker.py",
            )
            candidate = replace(
                self.candidate_findings[0],
                supporting_evidence_ids=(
                    *self.candidate_findings[0].supporting_evidence_ids, diff.id,
                ),
            )
            self.candidate_findings = (candidate,)
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    evidence_ids=(*result.checkpoint.evidence_ids, diff.id),
                ),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return DiffSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(
        tmp_path,
        session_factory=factory,
        remediator=lambda _request: {
            "kind": "exact", "start_line": 7, "end_line": 7,
            **replacement_fields,
        },
    ).run(_inputs(tmp_path))

    if expected_suggestion is None:
        assert "```suggestion" not in result.notes[0].markdown
        assert result.artifact["remediation"]["generated"] == 0
        assert result.artifact["remediation"]["diagnostics"][0]["status"] == "rejected"
    else:
        from pr_reviewer.github_review_notes import (
            build_review_thread_variables, normalize_note,
        )

        assert expected_suggestion in result.notes[0].markdown
        assert result.artifact["remediation"]["generated"] == 1
        normalized = normalize_note(
            result.notes[0],
            "diff --git a/src/worker.py b/src/worker.py\n"
            "--- a/src/worker.py\n+++ b/src/worker.py\n"
            "@@ -6,2 +6,2 @@\n context\n+def process(): pass\n",
            ("src/worker.py",),
        )
        payload = build_review_thread_variables("review-id", normalized)
        assert expected_suggestion in payload["body"]
        assert payload["line"] == 7
        assert payload["side"] == "RIGHT"


def test_exact_remediation_uses_authoritative_diff_even_when_finding_did_not_cite_it(
    tmp_path,
):
    class UncitedDiffSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            diff = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_pr_diff",
                arguments={"path": "src/worker.py"},
                result={
                    "status": "ok",
                    "content": (
                        "diff --git a/src/worker.py b/src/worker.py\n"
                        "--- a/src/worker.py\n+++ b/src/worker.py\n"
                        "@@ -6,2 +6,2 @@\n"
                        " context\n+def process(): pass\n"
                    ),
                },
                category="implementation",
                source="src/worker.py",
            )
            # The finding cites only its original evidence.  The controller
            # still owns the immutable diff and must use it for safe anchors.
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    evidence_ids=(*result.checkpoint.evidence_ids, diff.id),
                ),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return UncitedDiffSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(
        tmp_path,
        session_factory=factory,
        remediator=lambda _request: {
            "kind": "exact", "start_line": 7, "end_line": 7,
            "replacement": "def process(): return process_once()",
        },
    ).run(_inputs(tmp_path))

    assert result.artifact["remediation"]["generated"] == 1


def test_validation_diff_has_separate_budget_from_cited_evidence_cap(tmp_path):
    class CrowdedEvidenceSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            filler_ids = []
            for index in range(3):
                record = self.evidence_store.add_tool_result(
                    session_id=self.session_id,
                    tool="read_file",
                    arguments={"path": f"src/filler-{index}.py"},
                    result={"status": "ok", "content": "x" * 6_000},
                    category="implementation",
                    source=f"src/filler-{index}.py",
                )
                filler_ids.append(record.id)
            diff = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_pr_diff",
                arguments={"path": "src/worker.py"},
                result={
                    "status": "ok",
                    "content": (
                        "diff --git a/src/worker.py b/src/worker.py\n"
                        "--- a/src/worker.py\n+++ b/src/worker.py\n"
                        "@@ -6,2 +6,2 @@\n"
                        " context\n+def process(): pass\n"
                    ),
                },
                category="implementation",
                source="src/worker.py",
            )
            candidate = replace(
                self.candidate_findings[0],
                supporting_evidence_ids=(
                    *self.candidate_findings[0].supporting_evidence_ids,
                    *filler_ids,
                ),
            )
            self.candidate_findings = (candidate,)
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    evidence_ids=(
                        *result.checkpoint.evidence_ids,
                        *filler_ids,
                        diff.id,
                    ),
                ),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return CrowdedEvidenceSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(
        tmp_path,
        session_factory=factory,
        remediator=lambda _request: {
            "kind": "exact", "start_line": 6, "end_line": 7,
            "replacement": "context\ndef process(): return process_once()",
        },
    ).run(_inputs(tmp_path))

    assert result.artifact["remediation"]["generated"] == 1


def test_controller_allows_nearby_exact_remediation_anchor(tmp_path):
    class DiffSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            diff = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_pr_diff",
                arguments={"path": "src/worker.py"},
                result={
                    "status": "ok",
                    "content": (
                        "diff --git a/src/worker.py b/src/worker.py\n"
                        "--- a/src/worker.py\n+++ b/src/worker.py\n"
                        "@@ -6,3 +6,3 @@\n context\n"
                        "+value = request.payload\n"
                        "+return consume(value)\n"
                    ),
                },
                category="implementation",
                source="src/worker.py",
            )
            candidate = replace(
                self.candidate_findings[0],
                supporting_evidence_ids=(
                    *self.candidate_findings[0].supporting_evidence_ids, diff.id,
                ),
            )
            self.candidate_findings = (candidate,)
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    evidence_ids=(*result.checkpoint.evidence_ids, diff.id),
                ),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return DiffSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(
        tmp_path,
        session_factory=factory,
        remediator=lambda _request: {
            "kind": "exact", "start_line": 8, "end_line": 8,
            "replacement": "return consume(request.payload)",
        },
    ).run(_inputs(tmp_path))

    assert result.artifact["remediation"]["generated"] == 1
    assert result.notes[0].line == 8
    assert result.notes[0].start_line == 8
    assert "return consume(request.payload)" in result.notes[0].markdown


@pytest.mark.parametrize("behavior, expected_status", [
    (lambda _request: {"kind": "skip", "reason": "No safe local edit."}, "skipped"),
    (lambda _request: (_ for _ in ()).throw(RuntimeError("provider failed")), "rejected"),
])
def test_remediation_skip_or_failure_never_degrades_review(
    tmp_path, behavior, expected_status,
):
    result = _controller(tmp_path, remediator=behavior).run(_inputs(tmp_path))

    assert len(result.artifact["accepted_candidates"]) == 1
    assert result.artifact["remediation"]["generated"] == 0
    assert result.artifact["remediation"]["diagnostics"][0]["status"] == expected_status
    assert not any(
        item["component"] == "remediator"
        for item in result.artifact["degradation"]
    )


@pytest.mark.parametrize(
    ("excluded_recipes", "expected_status"),
    [
        ((), "not_applicable"),
        (("messaging",), "suppressed_by_policy"),
    ],
)
def test_artifact_projects_recipe_accounting_status(
    tmp_path,
    excluded_recipes,
    expected_status,
):
    recipe = RecipePolicy(
        id="messaging",
        title="Messaging",
        objective="Review messaging behavior",
        match={"file_roles_any": ("messaging",)},
        expected_evidence=("tests",),
    )
    inputs = replace(
        _inputs(tmp_path),
        policy=ReviewPolicy(
            recipes=(recipe,),
            exclude={
                "paths": (),
                "components": (),
                "lenses": (),
                "recipes": excluded_recipes,
            },
        ),
    )

    result = _controller(tmp_path).run(inputs)

    recipe_accounting = [
        item for item in result.artifact["coverage"].values()
        if item["origin"] == "recipe-accounting"
    ]
    assert [item["status"] for item in recipe_accounting] == [expected_status]
    assert result.notes
    assert result.artifact["notes"]
    assert result.publishing_ready is True


def test_session_finalization_diagnostics_are_artifact_only(tmp_path):
    diagnostic = {
        "code": "invalid_candidate_finding_references",
        "attempt": "initial",
        "candidate_finding_ids": ("candidate-forged",),
        "omitted_count": 0,
    }

    class DiagnosedSession(_SuccessfulSession):
        def finalize(self):
            result = super().finalize()
            return replace(
                result,
                finalization_diagnostics=(diagnostic,),
                report={
                    **dict(result.report or {}),
                    "defect_synthesis": {
                        "attempted": True,
                        "status": "valid",
                        "initial_candidate_results": [{
                            "accepted": False,
                            "reason": "consequence-not-supported",
                            "failed_check": "affected_consumer.consumer_evidence_id",
                        }],
                        "repair_attempted": True,
                        "repair_candidate_results": [{
                            "accepted": True, "target": "C1",
                        }],
                    },
                },
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return DiagnosedSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert result.artifact["sessions"][0]["finalization_diagnostics"] == ({
        **diagnostic,
    },)
    assert result.artifact["sessions"][0]["defect_synthesis"][
        "initial_candidate_results"
    ][0]["failed_check"] == "affected_consumer.consumer_evidence_id"
    assert any(
        item["kind"] == "specialist_checkpoint_diagnostics"
        and item["payload"]["diagnostics"] == ({**diagnostic},)
        for item in result.artifact["events"]
    )
    synthesis_event = next(
        item for item in result.artifact["events"]
        if item["kind"] == "specialist_defect_synthesis"
    )
    assert synthesis_event["payload"]["status"] == "valid"
    assert synthesis_event["payload"]["repair_status"] == ""
    assert synthesis_event["payload"]["accepted_candidates"] == 1
    assert synthesis_event["payload"]["rejected_candidates"] == 1
    assert "candidate-forged" not in result.handoff.markdown


@pytest.mark.parametrize("corrupt_owner", [False, True])
def test_failed_session_preserves_detached_accepted_checkpoint(tmp_path, corrupt_owner):
    created = []
    class FailingSession(SpecialistSession):
        def explore(self):
            record = self.evidence_store.add_tool_result(
                session_id=self.session_id, tool="read_file",
                arguments={"path": "src/worker.py"},
                result={"status": "ok", "content": "retained before failure"},
                source="src/worker.py",
            )
            self.latest_checkpoint = SessionCheckpoint(
                self.session_id, SessionState.CHECKPOINT,
                evidence_ids=(record.id,), working_summary="Accepted investigation",
            )
            self.state = SessionState.CHECKPOINT
            self._snapshot()
            # Simulate a separately admitted tool candidate/lead after checkpoint.
            self.candidate_findings = (CandidateFinding(
                "retained-candidate", "root", "Potential repeated processing",
                affected_location="src/worker.py:7", supporting_evidence_ids=(record.id,),
                related_obligation_ids=tuple(self.assignment.obligation_ids),
                collector_session_id="foreign" if corrupt_owner else self.session_id,
            ),)
            self._investigation_leads["retained-lead"] = InvestigationLead(
                lead_id="retained-lead", summary="Check downstream processing",
                affected_paths=("src/worker.py",), evidence_ids=(record.id,),
                next_action="Inspect downstream caller", required_capability="repository",
                origin_session_id=self.session_id,
            )
            self._snapshot()
            self.latest_checkpoint = replace(self.latest_checkpoint, working_summary="unaccepted tail")
            self.candidate_findings = ()
            raise RuntimeError("broken after accepted checkpoint")

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = FailingSession(
            session_id=expected_session_id, assignment=assignment,
            conversation=Conversation(system="review"), gateway=None,
            execute_tool=lambda *a, **kw: {}, evidence_store=evidence_store,
            coverage=coverage, budget=BudgetLedger(BudgetLimits(model_turns=8, tool_calls=8, recoveries=1)),
            lease=lease, request_timeout_sec=10, max_tokens=128,
        )
        created.append(session)
        return session

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))
    if corrupt_owner:
        assert any(e["kind"] == "quarantined_work_rejected" for e in result.artifact["events"])
        assert not result.artifact["accepted_candidates"]
        return
    assert result.artifact["sessions"], result.artifact["degradation"]
    assert any(e["kind"] == "quarantined_work_preserved" for e in result.artifact["events"])
    assert created[0]._accepted_work[0].checkpoint.working_summary == "Accepted investigation"
    assert "unaccepted tail" not in json.dumps(result.artifact)
    assert any(e["kind"] == "quarantined_work_preserved" and e["payload"]["candidate_count"] == 1
               for e in result.artifact["events"])
    assert "retained-lead" in json.dumps(result.artifact["investigation_leads"])


def test_controller_collects_candidate_added_during_session_finalization(tmp_path):
    class FinalizationCandidateSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.final_candidate = self.candidate_findings[0]
            self.candidate_findings = ()
            self.exploration_result = replace(
                result,
                checkpoint=replace(result.checkpoint, candidate_finding_ids=()),
            )
            return self.exploration_result

        def finalize(self):
            self.candidate_findings = (self.final_candidate,)
            return replace(
                self.exploration_result,
                state=SessionState.COMPLETE,
                checkpoint=replace(
                    self.exploration_result.checkpoint,
                    candidate_finding_ids=(self.final_candidate.candidate_id,),
                ),
                report={
                    "summary": "Final synthesis admitted a candidate.",
                    "recommendation": "controller-review-required",
                },
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return FinalizationCandidateSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert [
        item["candidate_id"] for item in result.artifact["accepted_candidates"]
    ] == ["candidate-delivery"]


def test_controller_admits_evidence_from_successful_session_finalization(tmp_path):
    class FinalizationEvidenceSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.candidate_findings = ()
            self.exploration_result = replace(
                result,
                checkpoint=replace(result.checkpoint, candidate_finding_ids=()),
            )
            return self.exploration_result

        def finalize(self):
            record = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_pr_diff",
                arguments={"path": "src/worker.py"},
                result={
                    "status": "ok",
                    "content": "diff --git a/src/worker.py b/src/worker.py",
                },
                category="implementation",
            )
            obligation_id = self.assignment.obligation_ids[0]
            self.candidate_findings = (CandidateFinding(
                candidate_id="candidate-finalization-evidence",
                root_cause_fingerprint="model-value",
                claim="A retry can process one delivery twice",
                affected_location="src/worker.py:7",
                causal_chain=(
                    "The retry path repeats processing after an ambiguous result."
                ),
                severity="minor",
                category="failure_recovery",
                supporting_evidence_ids=(record.id,),
                related_obligation_ids=(obligation_id,),
                collector_session_id=self.session_id,
                model_identity="specialist-test",
                confidence_rationale=(
                    "consequence_support:reachable_input_path; "
                    f"evidence_ids={record.id}; input=ambiguous result; "
                    "condition=retry path repeats processing; "
                    "outcome=One delivery can be applied twice"
                ),
                user_visible_consequence="One delivery can be applied twice.",
                manual_validation=(
                    "Force the retry path and verify one processing result."
                ),
            ),)
            return replace(
                self.exploration_result,
                state=SessionState.COMPLETE,
                checkpoint=replace(
                    self.exploration_result.checkpoint,
                    evidence_ids=(
                        *self.exploration_result.checkpoint.evidence_ids,
                        record.id,
                    ),
                    candidate_finding_ids=(
                        "candidate-finalization-evidence",
                    ),
                ),
                report={
                    "summary": "Finalization evidence admitted a candidate.",
                    "recommendation": "controller-review-required",
                },
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return FinalizationEvidenceSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert [
        item["candidate_id"] for item in result.artifact["accepted_candidates"]
    ] == ["candidate-finalization-evidence"]
    accepted_evidence = result.artifact["accepted_candidates"][0][
        "supporting_evidence_ids"
    ]
    assert any(
        item["evidence_id"] in accepted_evidence
        and item["collector_session_id"].startswith("session:")
        for item in result.artifact["evidence"]
    )


def test_checkpoint_diagnostic_projection_allowlists_bounded_lifecycle_fields(tmp_path):
    diagnostic = {
        "reason": "context-pressure",
        "disposition": "compact_resume",
        "estimated_input_tokens": 12_000,
        "provider_calibrated_input_tokens": 12_500,
        "response_reserve_tokens": 2_048,
        "repair_response_reserve_tokens": 2_048,
        "admission_tokens": 16_852,
        "admission_source": "provider-calibrated",
        "actual_prompt_tokens": 11_900,
        "actual_completion_tokens": 317,
        "compaction_level": "regular",
        "compaction_input_tokens_before": 15_000,
        "compaction_input_tokens_after": 8_000,
        "removed_reasoning_messages": 4,
        "placeholder_replaced_results": 3,
        "removed_old_exchanges": 2,
        "retained_full_results": 2,
        "emergency_outcome": "not_attempted",
        "change_correction_attempted": True,
        "change_correction_parse": "partial",
        "change_correction_attempt_count": 3,
        "change_correction_valid_count": 2,
        "change_correction_invalid_count": 1,
        "change_correction_output_limited_count": 1,
        "change_correction_rejected_count": 1,
        "change_correction_error": "candidate C3 response hit output limit",
        "rejected_checkpoint_changes": (
            "C1:affected_consumer.consumer_evidence_id",
            "C3:contradicting_evidence.contradicting_evidence_ids",
        ),
        "rejected_correction_changes": (
            "C3:affected_consumer.consumer_evidence_id",
        ),
        "obligation_disposition_passes": [{
            "reason": "exploration-stopped", "status": "completed",
            "targets": ["O1"], "results": [{
                "target": "O1", "accepted": False,
                "reason": "covered requires retained evidence token=super-secret-value",
                "raw_response": "private model text",
            }], "prompt": "private prompt",
        }],
        "prompt": "secret prompt",
        "raw_response": "secret response",
        "evidence_body": "secret evidence",
        "reasoning": "secret reasoning",
        "nested": {"secret": "model material"},
    }

    class DiagnosedSession(_SuccessfulSession):
        def finalize(self):
            return replace(
                super().finalize(),
                finalization_diagnostics=(diagnostic,),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return DiagnosedSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))
    projected = result.artifact["sessions"][0]["finalization_diagnostics"][0]
    event_projection = next(
        item["payload"]["diagnostics"][0]
        for item in result.artifact["events"]
        if item["kind"] == "specialist_checkpoint_diagnostics"
    )

    assert projected == event_projection
    assert projected["obligation_disposition_passes"][0]["results"] == ({
        "target": "O1", "accepted": False,
        "reason": "covered requires retained evidence [REDACTED]",
    },)
    assert "private" not in json.dumps(projected)
    assert projected["reason"] == "context-pressure"
    assert projected["disposition"] == "compact_resume"
    assert projected["provider_calibrated_input_tokens"] == 12_500
    assert projected["actual_prompt_tokens"] == 11_900
    assert projected["compaction_level"] == "regular"
    assert projected["emergency_outcome"] == "not_attempted"
    assert projected["change_correction_parse"] == "partial"
    assert projected["change_correction_attempt_count"] == 3
    assert projected["change_correction_rejected_count"] == 1
    assert projected["rejected_checkpoint_changes"] == (
        "C1:affected_consumer.consumer_evidence_id",
        "C3:contradicting_evidence.contradicting_evidence_ids",
    )
    assert projected["rejected_correction_changes"] == (
        "C3:affected_consumer.consumer_evidence_id",
    )
    assert all(
        value is None or isinstance(value, (bool, int, float, str, tuple))
        for value in projected.values()
    )
    serialized = json.dumps(projected, sort_keys=True)
    for secret in (
        "secret prompt", "secret response", "secret evidence",
        "secret reasoning", "model material",
    ):
        assert secret not in serialized


def _factory(
    assignment, lease, snapshot, evidence_store, coverage, obligations,
    expected_session_id,
):
    del lease, snapshot, coverage
    return _SuccessfulSession(
        assignment, evidence_store, obligations, expected_session_id,
    )


def _finalizer(state):
    del state
    return FinalizerProposal(
        component_ids=("worker",), recipe_ids=("delivery",),
    )


def _controller(tmp_path, **overrides):
    values = {
        "planner": _planner_role,
        "session_factory": _factory,
        "critic": _critic_role,
        "finalizer": _finalizer,
        "clock": lambda: 0.0,
        "artifact_output_root": tmp_path,
    }
    values.update(overrides)
    return ReviewController(**values)


@pytest.mark.parametrize("planner_available,max_sessions,expected_group_count", [
    (True, 4, 2), (True, 2, 1), (False, 4, 1),
])
def test_remainder_planning_preserves_owned_diff_and_publishes_advice_separately(
    tmp_path, planner_available, max_sessions, expected_group_count,
):
    base = _inputs(tmp_path)
    worker, package, tooling = "src/worker.py", "pkg/new.py", "tools/build.py"
    paths = (worker, package, tooling)
    component = {"id": "worker", "paths": ("src/**",), "contracts": ("Worker API",)}
    images = {
        worker: {"change_excerpts": ["+ owned implementation only"]},
        package: {"change_excerpts": ["+ new payload"]},
        tooling: {"change_excerpts": ["+ build helper"]},
    }
    inputs = replace(
        base, changed_files=paths, tracked_paths=(*paths, "pkg/package.json"),
        policy=ReviewPolicy(components=(component,)),
        config=replace(base.config, max_sessions=max_sessions),
        topology={
            "changed_files": paths,
            "components": ({"id": "worker", "changed_files": [worker]},),
            "path_components": {worker: "worker", package: "repository-remainder", tooling: "repository-remainder"},
            "change_facts": _change_facts_payload(images),
        },
    )
    contexts = []

    def planner(request):
        contexts.append(request.context)
        if not planner_available:
            raise ValueError("malformed planner response")
        return {
            "groups": [[package], [tooling]],
            "checks": [{
                "paths": [package], "question": "Can the worker consume the changed payload?",
                "evidence_needed": "Compare the emitted payload to a worker call site.",
                "boundary_component": "worker",
            }],
            "policy_suggestions": [{"path_prefix": "pkg", "reason": "This package has its own manifest."}],
        }

    result = _controller(tmp_path, remainder_planner=planner).run(inputs)
    context, = contexts
    assert set(context["remainder_changes"]) == {package, tooling}
    assert "owned implementation only" not in repr(context)
    assert context["components"][0]["changed_paths"] == (worker,)
    assignments = result.artifact["assignments"]
    worker_assignment, = [item for item in assignments if item["owner_component_id"] == "worker"]
    assert tuple(worker_assignment["owned_changed_paths"]) == (worker,)
    remainder = [item for item in assignments if item["owner_component_id"] == "repository-remainder"]
    assert len(remainder) == expected_group_count
    assert {path for item in remainder for path in item["owned_changed_paths"]} == {package, tooling}
    assert any("regression" in str(item["obligation_briefs"]) for item in remainder)
    assert any("changed payload" in str(item["obligation_briefs"]) for item in remainder) is planner_available
    advice = [note for note in result.notes if note.kind == ReviewNoteKind.PROJECT_POLICY_SUGGESTION]
    assert bool(advice) is planner_available
    assert "Review policy suggestion" not in result.handoff.markdown
    assert result.artifact["publishing"]["ready"]


def test_initial_orientation_and_both_notes_survive_handoff(tmp_path):
    from types import SimpleNamespace
    state = _RunState(_inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    state.change_overview = {"overview": "Whole feature."}
    state.session_results[("worker", "S1")] = SimpleNamespace(
        scan_notes="Initial scan.", specialist_notes="Corrected detail.")
    projected = ReviewController._with_notes(state)
    assert projected["overview"] == state.change_overview["overview"]
    assert projected["untrusted_specialist_notes"] == [
        {"assignment": "worker", "scan_notes": "Initial scan.", "specialist_notes": "Corrected detail."}
    ]
    state.quarantined_session_ids.add("S1")
    assert ReviewController._with_notes(state) == {"overview": "Whole feature."}


def test_cross_group_check_gets_one_independent_investigation(tmp_path):
    base = _inputs(tmp_path)
    paths = ("a/input.py", "b/output.py")
    inputs = replace(
        base, changed_files=paths, tracked_paths=paths, policy=ReviewPolicy(components=()),
        topology={"changed_files": paths, "components": (),
                  "path_components": dict.fromkeys(paths, "repository-remainder"),
                  "change_facts": _change_facts_payload({p: {"change_excerpts": ["+ changed"]} for p in paths})},
    )
    def planner(request):
        return {"groups": [["a/"], ["b/"]], "checks": [{
            "paths": list(paths), "question": "Can the consumer read this payload?",
            "evidence_needed": "Compare fields at the producer and consumer.",
        }]}

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        from types import SimpleNamespace
        session = _factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id)
        session.conversation = SimpleNamespace(tool_schemas=[{"name": "read_file"}])
        return session

    result = _controller(tmp_path, remainder_planner=planner, session_factory=factory).run(inputs)
    queued = [e for e in result.artifact["events"] if e["kind"] == "interaction_queued"]
    assert len(queued) == 1
    assert len(queued[0]["payload"]["assignments"]) == 2
    joint, = [a for a in result.artifact["assignments"] if set(a["owned_changed_paths"]) == set(paths)]
    assert not joint["obligation_ids"] and not joint["owner_component_id"]


def test_configured_component_named_remainder_keeps_its_owned_diff(tmp_path):
    base = _inputs(tmp_path)
    owner = "repository-remainder"
    path, = base.changed_files
    inputs = replace(
        base,
        policy=ReviewPolicy(components=({"id": owner, "paths": ("src/**",)},)),
        topology={
            "changed_files": (path,), "path_components": {path: owner},
            "change_facts": _change_facts_payload({path: {"change_excerpts": ["+ owned"]}}),
        },
    )
    calls = []
    result = _controller(tmp_path, remainder_planner=calls.append).run(inputs)
    assert not calls
    assert not any(event["kind"] == "remainder_plan" for event in result.artifact["events"])


def test_candidate_attempt_counts_reach_artifact_and_handoff_without_becoming_findings(tmp_path):
    counts = {"proposal_attempts": 3, "admission_rejected_attempts": 2, "admission_passed_attempts": 1}
    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = _factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id)
        explore, finalize = session.explore, session.finalize
        session.explore = lambda: replace(explore(), candidate_admission_statistics=counts)
        session.finalize = lambda: replace(finalize(), candidate_admission_statistics=counts)
        return session
    seen = []
    def finalizer(request):
        seen.append(request.context)
        assert "not proof" in request.context["successful_review_facts"]["coverage_semantics"]
        assert all(item["candidate_admission_statistics"] == counts
                   for item in request.context["specialist_checkpoint_summaries"])
        return {"ai_reviewed_summary": "Examined delivery behavior.", "human_focus": ""}
    result = _controller(tmp_path, session_factory=factory, finalizer=finalizer).run(_inputs(tmp_path))
    assert seen
    n = len(result.artifact["sessions"])
    assert n > 0
    for key, value in counts.items():
        assert result.artifact["candidate_statistics"][key] == value * n
    assert result.artifact["candidate_statistics"]["admitted"] < 3 * n
    assert "proposal_attempts" not in result.handoff.markdown


def test_controller_local_store_preserves_large_delegated_reference(tmp_path):
    source = "reference text\n" * 5000 + "END_OF_REFERENCE"
    received = []

    class Gateway:
        def complete(self, request):
            received.append(request.conversation._render_openai_messages())
            return ModelTurnResult(
                response={}, tool_calls=(), text=json.dumps({
                    "summary": "The reference is complete.", "relevant_excerpts": [],
                    "uncertainties": [], "source_truncated": False,
                }), text_source="content", finish_reason="stop", usage={}, request_diagnostics={},
            )

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = SpecialistSession(
            session_id=expected_session_id, assignment=assignment,
            conversation=Conversation(system="Review", tool_schemas=[{
                "name": "read_file", "parameters": {"type": "object"},
            }]), gateway=Gateway(),
            execute_tool=lambda name, args, **kwargs: {
                "tool": name, "status": "ok", "result": {"content": source},
            }, evidence_store=evidence_store, coverage=coverage,
            budget=BudgetLedger(BudgetLimits(model_turns=10, tool_calls=10, recoveries=1)),
            lease=lease, request_timeout_sec=10, max_tokens=1024,
            max_context_tokens=75000, clock=lambda: 0.0,
        )
        payload, record, _ = session._execute_delegated_summary(
            {"tool_requests": [{"tool_name": "read_file", "arguments": {"path": "src/worker.py"}}],
             "target": "reference", "question": "What does the reference establish?"},
            timeout=10, requested_obligation_ids=(), requested_targets=(),
        )
        assert record.content == source
        assert not payload["source_truncated"]
        return _SuccessfulSession(assignment, evidence_store, obligations, expected_session_id)

    result = _controller(tmp_path, session_factory=factory,
                         evidence_store_factory=lambda: EvidenceStore(max_content_bytes=300_000)).run(_inputs(tmp_path))
    assert received, result.artifact["degradation"]
    assert "END_OF_REFERENCE" in json.dumps(received)


def test_negotiation_uses_wall_time_and_preserves_a_specialist_lease(tmp_path):
    now = [0.0]
    inputs = _inputs(tmp_path)
    inputs = replace(inputs, config=replace(inputs.config, model_request_timeout_sec=100))
    state = _RunState(
        inputs=inputs, journal=EventJournal(), evidence=EvidenceStore(),
        deadline=RunDeadline(0.0, 100, inputs.config.phase_shares),
    )
    calls = []

    def negotiate(request):
        calls.append((request.timeout_sec, request.lease.deadline_at))
        now[0] += 37  # Includes prompt processing, even without token telemetry.
        return {"kind": "resume"}

    controller = _controller(tmp_path, negotiator=negotiate, clock=lambda: now[0])
    assert controller._request_negotiation(state, "negotiator:1", {}, 10) == {"kind": "resume"}
    assert calls == [(70, 70)]
    assert state.negotiation_durations == [37]
    assert controller._request_negotiation(state, "negotiator:1:refresh", {}, 10) is None
    assert len(calls) == 1
    event = state.journal.snapshot()[-1]
    assert event.payload["action"] == "deterministic-fallback"
    assert event.payload["estimated_seconds"] == 37
    assert event.payload["remaining_seconds"] == 53
    assert event.payload["specialist_reserve_seconds"] == 20


@pytest.mark.parametrize("clock,exclude_target", [(89.5, False), (0.0, True), (87.5, False)])
def test_negotiator_skips_model_without_an_executable_request(tmp_path, clock, exclude_target):
    called = False

    def negotiator(_request):
        nonlocal called
        called = True
        return {"kind": "new_session", "target": "U1", "reason": "continue"}

    inputs = _inputs(tmp_path)
    obligations = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )
    coverage = CoverageLedger(obligations)
    snapshot = coverage.snapshot()
    target = obligations[0].id
    state = _RunState(
        inputs=inputs,
        journal=EventJournal(),
        deadline=RunDeadline(
            0.0, inputs.config.review_deadline_sec, inputs.config.phase_shares,
        ),
        evidence=EvidenceStore(),
        obligations=obligations,
        coverage=coverage,
    )
    reconciliation = CoverageReconciliation(
        snapshot=CoverageSnapshot(
            snapshot.obligation_statuses,
            snapshot.recipe_statuses,
            snapshot.evidence_by_obligation,
        ),
        newly_covered_obligation_ids=(),
        uncovered_obligation_ids=(target,),
        attempted_unresolved_obligation_ids=(),
        never_covered_obligation_ids=(target,),
    )
    controller = _controller(
        tmp_path, negotiator=negotiator, clock=lambda: clock,
    )

    actions = controller._negotiate(
        state, reconciliation, excluded_obligation_ids=(target,) if exclude_target else (),
    )

    assert called is False
    assert state.degradations == []
    if clock == 87.5:  # Enough for a deterministic action, too little for the model plus reserve.
        assert len(actions) == 1
        assert any(item.payload.get("action") == "deterministic-fallback" for item in state.journal.snapshot())
        return
    assert actions == ()
    assert any(
        item.kind == "negotiation_adjustment"
        and item.payload.get("action") == "stop"
        for item in state.journal.snapshot()
    )


def test_one_validated_change_overview_reaches_every_review_role(tmp_path):
    observed = {}
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload({
                "src/worker.py": {
                    "change_type": "modifies",
                    "symbols": ["deliver", "retry_delivery"],
                    "hunk_summaries": ["new lines 8-10: retry_delivery"],
                    "headings": [],
                    "change_excerpts": [],
                },
            }),
        },
        candidate_findings=(CandidateFinding(
            candidate_id="overview-candidate",
            root_cause_fingerprint="overview-root",
            claim="Retry behavior may duplicate delivery.",
            affected_location="src/worker.py:8",
            causal_chain="A retry repeats delivery after an ambiguous result.",
            severity="minor",
            category="failure_recovery",
            supporting_evidence_ids=("change_overview",),
            related_obligation_ids=(),
            user_visible_consequence="A delivery may be applied twice.",
            manual_validation="Force an ambiguous result and count deliveries.",
        ),),
    )
    proposal = {
        "overview": "Worker delivery breaks retries; the test suite passes.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds retry orchestration around delivery.",
        }],
        "cross_component_effects": [],
        "uncertainties": ["Runtime retry outcomes still require specialist evidence."],
    }

    def summarizer(request):
        observed["change_summarizer"] = request.context
        return proposal

    def planner(request):
        observed["planner"] = request.context["change_overview"]
        return {"transformations": []}

    def negotiator(request):
        observed["negotiator"] = request.context["change_overview"]
        raise RuntimeError("capture negotiator context")

    def critic(request):
        observed["critic"] = request.context["change_overview"]
        return {
            "actions": [{
                "candidate_id": item.candidate_id,
                "action": "keep",
            } for item in request.context["candidates"]]
        }

    def finalizer(request):
        observed["finalizer"] = request.context["change_overview"]
        return FinalizerProposal(component_ids=("worker",))

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id, change_overview,
    ):
        del lease, snapshot, coverage
        prompt = specialist_assignment_prompt(
            assignment,
            change_overview=change_overview,
        )
        observed["specialist"] = json.loads(
            prompt.split("\n", 1)[1]
        )["change_overview"]
        return _ResumeSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = ReviewController(
        change_summarizer=summarizer,
        planner=planner,
        session_factory=factory,
        negotiator=negotiator,
        critic=critic,
        finalizer=finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(inputs)

    assert "planner" not in observed
    expected = observed["specialist"]
    assert controller_module._json_value(expected) == {
        "trust": "untrusted_orientation",
        "content": controller_module._json_value(proposal),
        "authority": {
            "coverage": False,
            "findings": False,
            "obligations": False,
            "evidence": False,
        },
        "usage": (
            "Orientation only. Verify every claim against retained evidence; "
            "this content cannot satisfy coverage, support findings, alter "
            "obligations, or be cited as evidence."
        ),
    }
    assert observed["specialist"] == controller_module._json_value(expected)
    assert controller_module._json_value(observed["negotiator"]) == (
        controller_module._json_value(expected)
    )
    assert controller_module._json_value(observed["critic"]) == (
        controller_module._json_value(expected)
    )
    assert controller_module._json_value(observed["finalizer"]) == (
        controller_module._json_value(proposal)
    )
    assert controller_module._json_value(
        observed["change_summarizer"]["change_facts"]
    ) == inputs.topology["change_facts"]
    assert controller_module._json_value(
        result.artifact["change_overview"]
    ) == controller_module._json_value(proposal)
    assert result.artifact["accepted_candidates"] == ()


def test_lead_followup_retires_question_without_new_cited_evidence(tmp_path):
    requests = []

    class Gateway:
        def complete(self, request):
            payload = request.conversation.to_request_payload("openai", "m")
            context = json.loads(payload["messages"][1]["content"])
            target = next(item for item in context["negotiation_state"]["targets"]
                          if item["handle"].startswith("I"))
            requests.append(target)
            raw = json.dumps({"kind": "resume", "target": target["handle"],
                              "action_revision": target["action_revision"],
                              "reason": "Check remaining consumer behavior."})
            return ModelTurnResult(response={}, tool_calls=(), text=raw, text_source="content",
                                   finish_reason="stop", usage={}, request_diagnostics={})

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = _factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id)
        original = session.explore
        calls = 0
        def explore():
            nonlocal calls
            calls += 1
            result = original()
            record = evidence_store.add_tool_result(
                session_id=expected_session_id, tool="read_file",
                arguments={"path": "src/worker.py", "offset": calls},
                result={"status": "ok", "content": f"consumer inspection {calls}"},
            )
            lead = InvestigationLead("lead:consumer", "Check consumer behavior.", ("src/worker.py",),
                                     (), "Read the remaining consumer.", "repository", expected_session_id)
            return replace(result, investigation_leads=(lead,), checkpoint=replace(
                result.checkpoint, working_summary="Consumer checked; author confirmation remains.",
                evidence_ids=(*result.checkpoint.evidence_ids, record.id),
            ))
        session.explore = explore
        session.apply_investigation_lead_feedback = lambda *args: None
        session.changed_files = ("src/worker.py",)
        session.conversation = Conversation(system="Review", tool_schemas=[{
            "name": "read_file", "parameters": {"type": "object"},
        }])
        return session

    result = _controller(tmp_path, session_factory=factory,
                         negotiator=GatewayRoleAdapter(Gateway())).run(_inputs(tmp_path))
    assert len(requests) == 1
    work = result.artifact["investigations"]
    assert work["attempts"][0]["outcome"] == "exhausted"
    assert work["investigations"][0]["evidence_ids"] == ()
    assert any(event.kind == "investigation_attempt_finished" for event in result.events)


def test_gateway_negotiator_receives_compact_targets_and_only_offers_unknown_for_bare_obligations(tmp_path):
    requests = []

    class Gateway:
        def complete(self, request):
            payload = request.conversation.to_request_payload("openai", "m")
            requests.append(json.loads(payload["messages"][1]["content"]))
            return ModelTurnResult(
                response={},
                tool_calls=(),
                text='{"kind":"record_unknown","target":"U1","reason":"Record unresolved coverage."}',
                text_source="content",
                finish_reason="stop",
                usage={},
                request_diagnostics={},
                content='{"kind":"record_unknown","target":"U1","reason":"Record unresolved coverage."}',
                reasoning="",
            )

    first = RecipePolicy(
        id="delivery",
        title="Delivery",
        objective="Trace delivery behavior",
        execution="integrated",
        match={"file_roles_any": ("implementation",)},
        expected_evidence=("implementation", "tests"),
        evidence_requirements=(
            EvidenceRequirementPolicy(id="implementation", category="implementation"),
            EvidenceRequirementPolicy(id="tests", category="tests"),
        ),
    )
    inputs = replace(_inputs(tmp_path), policy=ReviewPolicy.minimal(recipes=(first,)))

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return _ResumeSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = ReviewController(
        planner=_planner_role,
        session_factory=factory,
        negotiator=GatewayRoleAdapter(Gateway()),
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(inputs)

    assert len(requests) == 1
    assert "negotiation_targets" not in requests[0]
    assert all("obligation_id" not in target for target in requests[0]["negotiation_state"]["targets"])
    assert all(target["allowed_actions"] == ["record_unknown"] or target["allowed_actions"] == ("record_unknown",)
               for target in requests[0]["negotiation_state"]["targets"])
    assert [event.payload["round"] for event in result.events if event.kind == "negotiation_round"] == [1]


@pytest.mark.parametrize("queue_mode", ("none", "independent", "affected", "declined"))
def test_parallel_followups_reuse_distinct_sessions_and_drain_before_renegotiating(tmp_path, queue_mode):
    from threading import Barrier, Event

    from pr_reviewer.specialist_runtime.policy import parse_review_policy

    both_running = Barrier(2, timeout=3)
    resumed = []
    rounds = []
    focus = []
    release_slow = Event()

    class Session(_InvestigationResumeSession):
        def explore(self):
            evidence_ids = ()
            if not self.calls:
                self._open_questions()
            if self.calls:
                component = self.assignment.owner_component_id
                if queue_mode == "none" or component in {"a", "b"}:
                    both_running.wait()
                if queue_mode != "none" and component == "b":
                    assert release_slow.wait(3), "The deferred action was not reconsidered mid-wave"
                if queue_mode != "none" and component == "c":
                    release_slow.set()
                if queue_mode in {"affected", "declined"} and component == "a":
                    evidence = self.evidence_store.add_tool_result(
                        session_id=self.session_id, tool="read_file", arguments={"path": "c/main.py"},
                        result={"status": "ok", "content": "A related check inspected component C."},
                        category="implementation",
                    )
                    evidence_ids = (evidence.id,)
                resumed.append(self.session_id)
            self.calls += 1
            return SessionResult(self.session_id, SessionState.CHECKPOINT,
                checkpoint=SessionCheckpoint(self.session_id, SessionState.CHECKPOINT, evidence_ids=evidence_ids,
                                             working_summary="Retained a related source check."),
                budget=BudgetUsage(model_turns=self.calls))

        def finalize(self):
            return SessionResult(self.session_id, SessionState.COMPLETE,
                checkpoint=SessionCheckpoint(self.session_id, SessionState.CHECKPOINT),
                budget=BudgetUsage(model_turns=self.calls), report={"summary": "done"})

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return Session(assignment, evidence_store, obligations, expected_session_id)

    def negotiate(request):
        if "revalidate_followup" in request.context:
            focus.append(request.context["revalidate_followup"])
            assert focus[-1]["original_question"] == Session.questions[0]
            assert not release_slow.is_set()
            if queue_mode == "declined":
                release_slow.set()
                return {"decision": "defer"}
            return {"decision": "run"}
        rounds.append(tuple(resumed))
        if len(rounds) > 1:
            remaining = request.context["negotiation_targets"][0]
            return {"kind": "record_unknown", "target": remaining["handle"], "reason": "Leave the last check open."}
        targets = [row["handle"] for row in sorted(request.context["negotiation_targets"], key=lambda row: row["subject"])
                   if "resume" in row["allowed_actions"]]
        assert request.context["followup_wave_limit"] == 2
        assert len(targets) == 3
        ordered = (targets[0], targets[0], targets[1]) if queue_mode == "none" else (*targets,)
        return {"actions": [
            {"kind": "resume", "target": handle, "reason": "Check the independent changed behavior."}
            for handle in ordered
        ]}

    paths = ("a/main.py", "b/main.py", "c/main.py")
    inputs = _inputs(tmp_path)
    inputs = replace(inputs, changed_files=paths,
        config=replace(inputs.config, concurrency=2),
        policy=parse_review_policy({"version": 3, "components": [
            {"id": component, "paths": [f"{component}/**"]} for component in ("a", "b", "c")
        ]}),
        topology={"changed_files": list(paths), "components": [
            {"id": component, "changed_files": [path]} for component, path in zip(("a", "b", "c"), paths)
        ]})
    result = _controller(tmp_path, session_factory=factory, negotiator=negotiate).run(inputs)

    initial = {event.payload["session_id"] for event in result.events
               if event.kind == "specialist_initializing" and event.payload["phase"] == "initial"}
    assert len(initial) == 3
    expect_refill = queue_mode in {"independent", "affected"}
    assert len(resumed) == len(set(resumed)) == (3 if expect_refill else 2)
    assert set(resumed).issubset(initial)
    assert rounds[0] == () and all(snapshot == tuple(resumed) for snapshot in rounds[1:])
    assert any(event.kind == "negotiation_deferred_admitted" for event in result.events) == expect_refill
    assert len(focus) == (1 if queue_mode in {"affected", "declined"} else 0)


@pytest.mark.parametrize("failed_evidence", [False, True])
def test_unproductive_followup_retires_target_and_tries_a_different_one(tmp_path, failed_evidence):
    request_count = 0

    class Gateway:
        def complete(self, request):
            nonlocal request_count
            payload = request.conversation.to_request_payload("openai", "m")
            targets = json.loads(payload["messages"][1]["content"])[
                "negotiation_state"
            ]["targets"]
            target = targets[0]["handle"]
            request_count += 1
            return ModelTurnResult(
                response={},
                tool_calls=(),
                text=json.dumps({
                    "kind": "resume",
                    "target": target,
                    "reason": "Run one bounded owner check.",
                }),
                text_source="content",
                finish_reason="stop",
                usage={},
                request_diagnostics={},
            )

    class NoProgressSession(_InvestigationResumeSession):
        questions = ("Does the caller handle retries?", "Can the input be missing?")

        def explore(self):
            if not self.calls:
                self._open_questions()
            self.calls += 1
            if failed_evidence:
                self.evidence_store.add_tool_result(
                    session_id=self.session_id, tool="read_file",
                    arguments={"path": f"missing-{self.calls}.py"},
                    result={"status": "error", "error": "file not found"},
                    category="implementation",
                )
            checkpoint = SessionCheckpoint(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                unknowns=self.assignment.obligation_ids,
            )
            self.last_result = SessionResult(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                checkpoint=checkpoint,
                budget=BudgetUsage(model_turns=self.calls),
            )
            return self.last_result

    recipe = RecipePolicy(
        id="delivery",
        title="Delivery",
        objective="Trace delivery behavior",
        execution="coverage",
        match={"file_roles_any": ("implementation",)},
        expected_evidence=("implementation", "tests"),
    )
    inputs = replace(
        _inputs(tmp_path),
        policy=ReviewPolicy.minimal(recipes=(recipe,)),
        changed_files=("src/worker.py", "src/helper.py"),
        topology={
            "changed_files": ["src/worker.py", "src/helper.py"],
            "file_roles": ["implementation"],
            "components": [
                {"id": "worker", "changed_files": ["src/worker.py"]},
                {"id": "helper", "changed_files": ["src/helper.py"]},
            ],
        },
    )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return NoProgressSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = ReviewController(
        planner=_planner_role,
        session_factory=factory,
        negotiator=GatewayRoleAdapter(Gateway()),
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(inputs)

    assert request_count >= 2
    actions = [
        event.payload
        for event in result.events
        if event.kind == "negotiation_action"
    ]
    targeted = [action["investigation_id"] for action in actions if "investigation_id" in action]
    assert len(targeted) >= 2
    assert len(set(targeted)) == len(targeted)
    assert [
        event.payload["round"]
        for event in result.events
        if event.kind == "negotiation_round"
    ] == list(range(1, request_count + 1))


@pytest.mark.parametrize("later_disposition", [ObligationDisposition.BLOCKED, ObligationDisposition.UNRESOLVED])
def test_exhausted_question_does_not_skip_other_checks_on_the_same_obligation(tmp_path, later_disposition):
    questions = []
    checks = ("Inspect worker dispatch for empty jobs.", "Inspect worker retry scheduling.")

    class TerminalQuestionSession(_InvestigationResumeSession):
        def _open_questions(self):
            for check in checks:
                receipt = self.open_investigation({
                    "question": check, "path": self.changed_files[0],
                    "next_action": check,
                    "targets": [self.assignment.obligation_ids[0]],
                })
                assert receipt["accepted"], receipt

        def apply_investigation_lead_feedback(self, _target, lead, _prior_work):
            questions.append(lead.next_action)

        def explore(self):
            if not self.calls:
                self._open_questions()
            self.calls += 1
            terminal = ObligationDisposition.EXHAUSTED if self.calls == 1 else later_disposition
            checkpoint = SessionCheckpoint(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                obligation_assessments=tuple(
                    ObligationAssessment(
                        f"O{index}", item.id, terminal,
                        "The selected question could not be answered with retained evidence.",
                        assessment_version=self.calls,
                    )
                    for index, item in enumerate(self.obligations, start=1)
                    if item.id in self.assignment.obligation_ids
                ),
            )
            self.last_result = SessionResult(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                checkpoint=checkpoint,
                budget=BudgetUsage(model_turns=self.calls),
            )
            return self.last_result

        def finalize(self):
            return replace(self.last_result, state=SessionState.COMPLETE, report={"summary": "done"})

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return TerminalQuestionSession(assignment, evidence_store, obligations, expected_session_id)

    inputs = _inputs(tmp_path)
    _controller(tmp_path, session_factory=factory, negotiator=None).run(replace(
        inputs, config=replace(inputs.config, max_followup_sessions=0),
    ))

    assert questions[:2] == list(checks)
    assert all(questions.count(check) == 1 for check in checks)
    assert "Re-read the empty-job dispatch logic." not in questions


@pytest.mark.parametrize("continuation_blocked", [False, True])
def test_record_unknown_status_change_does_not_trigger_another_negotiation_round(
    tmp_path, continuation_blocked,
):
    calls = []

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        session = _ResumeSession(
            assignment, evidence_store, obligations, expected_session_id,
        )
        session.continuation_blocked = continuation_blocked
        return session

    def record_unknown(request):
        calls.append(request)
        state = request.context["negotiation_state"]
        target = next(
            item for item in state.obligations
            if item.mandatory and item.required_evidence_categories
        )
        return {"actions": [{
            "kind": "record_unknown",
            "obligation_ids": [target.id],
            "expected_evidence": list(target.required_evidence_categories),
            "estimated_turns": 0,
            "reason": "No bounded evidence remains.",
        }]}

    result = ReviewController(
        planner=_planner_role,
        session_factory=factory,
        negotiator=record_unknown,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(_inputs(tmp_path))

    assert len(calls) == 1
    if continuation_blocked:
        state = calls[0].context["negotiation_state"]
        assert all(resource.remaining_model_turns == 0 for resource in state.session_resources)
        assert state.checkpoints  # Retained work remains available.
    assert [event.payload["round"] for event in result.events if event.kind == "negotiation_round"] == [1]


def test_malformed_change_summary_falls_back_to_bounded_facts(tmp_path):
    observed = {}
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload({
                "src/worker.py": {
                    "change_type": "modifies",
                    "symbols": ["deliver", "retry_delivery"],
                    "hunk_summaries": ["new lines 8-10: retry_delivery"],
                },
            }),
        },
    )

    result = _controller(
        tmp_path,
        change_summarizer=lambda _request: {"overview": 7},
    ).run(inputs)

    observed.update(result.artifact["change_overview"])
    assert observed["overview"]
    assert len(json.dumps(
        controller_module._json_value(observed)
    ).encode("utf-8")) <= 12_000
    assert observed["key_changes"][0]["path"] == "src/worker.py"
    assert not any(
        item["component"] == "change_summarizer"
        for item in result.artifact["degradation"]
    )


def test_semantically_invalid_change_summary_gets_one_focused_repair(tmp_path):
    calls = []
    inputs = replace(
        _inputs(tmp_path),
        changed_files=("src/worker.py", "docs/guide.md"),
        topology={
            **_inputs(tmp_path).topology,
            "changed_files": ["src/worker.py", "docs/guide.md"],
            "components": [{
                "id": "worker",
                "changed_files": ["src/worker.py", "docs/guide.md"],
            }],
            "change_facts": _change_facts_payload({
                "src/worker.py": {"change_type": "modifies", "symbols": ["deliver"]},
                "docs/guide.md": {"change_type": "modifies", "headings": ["Usage"]},
            }),
        },
    )

    def summarizer(request):
        calls.append(request)
        if len(calls) == 1:
            return {
                "overview": "Updates worker delivery and its usage guide.",
                "key_changes": [{
                    "path": "src/worker.py, docs/guide.md",
                    "component": "worker",
                    "summary": "Updates delivery behavior and documentation.",
                }],
                "cross_component_effects": [],
                "uncertainties": [],
            }
        return {
            "overview": "Updates worker delivery and its usage guide.",
            "key_changes": [{
                "path": "src/worker.py",
                "component": "worker",
                "summary": "Updates delivery behavior and documentation.",
            }],
            "cross_component_effects": [],
            "uncertainties": [],
        }

    result = _controller(tmp_path, change_summarizer=summarizer).run(inputs)

    assert [request.request_id for request in calls] == [
        "change_summarizer:1", "change_summarizer:repair:1",
    ]
    assert calls[1].context["repair"]["reason"] == (
        "ValueError: change overview contains unchanged or duplicate path"
    )
    assert result.artifact["change_overview"]["key_changes"][0]["path"] == (
        "src/worker.py"
    )
    assert not any(
        event.kind == "recovery"
        and event.payload.get("component") == "change_summarizer"
        for event in result.events
    )


def test_failed_immutable_diff_uses_explicit_degraded_fallback(tmp_path):
    observed = {}
    summarizer_called = False
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload(
                {},
                status="degraded",
                failures=({
                    "scope": "range",
                    "reason": "immutable diff range unavailable",
                },),
            ),
        },
    )

    def summarizer(_request):
        nonlocal summarizer_called
        summarizer_called = True
        return {}

    result = _controller(
        tmp_path,
        change_summarizer=summarizer,
    ).run(inputs)

    observed.update(result.artifact["change_overview"])
    assert summarizer_called is False
    assert observed["key_changes"][0]["path"] == "src/worker.py"
    assert observed["key_changes"][0]["summary"] == "Changes"
    assert result.artifact["evaluation_status"] == "degraded"
    assert any(
        item["component"] == "change_facts"
        and item["reason"] == "immutable diff range unavailable"
        for item in result.artifact["degradation"]
    )


def test_handoff_effects_render_summary_text_not_mapping_repr():
    summary = controller_module._deterministic_handoff_change_summary({
        "overview": "A runtime change.",
        "key_changes": [],
        "cross_component_effects": [{
            "components": ("runtime", "transport"),
            "summary": "Runtime state now reaches the transport layer.",
        }],
    })

    assert summary[-1] == (
        "Cross-component effects to recheck include Runtime state now reaches "
        "the transport layer."
    )
    assert "{'components'" not in " ".join(summary)


def test_handoff_fallback_clips_long_facts_at_word_boundaries():
    long_key_change = (
        "Modifies session configuration including "
        "specialist_max_tool_calls_per_session and "
        + ("additional behavior " * 20)
    )

    summary = controller_module._deterministic_handoff_change_summary({
        "overview": "The review runtime changes session configuration.",
        "key_changes": [{"summary": long_key_change}],
        "cross_component_effects": [],
    })

    assert "additional behavi." not in " ".join(summary)
    assert "…" in summary[1]


def test_specialist_failure_does_not_schedule_unrecorded_followup(tmp_path):
    attempts = []

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        attempts.append(assignment.id)
        if "followup" not in assignment.id:
            raise RuntimeError("specialist transport failed")
        return _SuccessfulSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert len(attempts) == 1
    assert not result.artifact["investigations"]["attempts"]
    assert any(
        item["component"].startswith("specialist:")
        for item in result.artifact["degradation"]
    )


@dataclass
class _ResumeSession:
    assignment: object
    evidence_store: object
    obligations: tuple[object, ...]
    expected_session_id: str

    def __post_init__(self):
        self.session_id = self.expected_session_id
        self.calls = 0
        self.feedback = ()
        self.candidate_findings = ()

    def apply_coverage_feedback(self, gaps):
        self.feedback = tuple(gaps)

    def update_lease(self, lease):
        self.lease = lease

    def explore(self):
        self.calls += 1
        evidence_ids = ()
        if self.calls > 1:
            record = self.evidence_store.add_tool_result(
                session_id=self.session_id,
                tool="read_file",
                arguments={"path": "src/worker.py"},
                result={"status": "ok", "content": "def process(): pass"},
                category="implementation",
            )
            evidence_ids = (record.id,)
        checkpoint = SessionCheckpoint(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            evidence_ids=evidence_ids,
            unknowns=() if evidence_ids else self.assignment.obligation_ids,
            obligation_assessments=tuple(
                ObligationAssessment(
                    target=f"O{index}",
                    obligation_id=obligation_id,
                    disposition=ObligationDisposition.COVERED,
                    reason="The resumed owner check inspected the assigned scope.",
                    evidence_ids=evidence_ids,
                    assessed_paths=next(
                        item.scope for item in self.obligations
                        if item.id == obligation_id
                    ),
                    assessment_version=1,
                )
                for index, obligation_id in enumerate(
                    self.assignment.obligation_ids, start=1,
                )
                if evidence_ids
            ),
        )
        return SessionResult(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            checkpoint=checkpoint,
            budget=BudgetUsage(model_turns=self.calls, tool_calls=len(evidence_ids)),
        )

    def finalize(self):
        result = self.explore()
        return replace(result, state=SessionState.COMPLETE, report={"summary": "done"})


def test_rejected_draft_research_reaches_owner_once_with_full_payload(tmp_path):
    seen = []

    class DraftSession(_InvestigationResumeSession):
        questions = ()

        def explore(self):
            result = super().explore()
            if self.calls == 1:
                result = replace(result, pending_candidate_drafts=({
                    "lead": "L-draft",
                    "draft": {"claim": "Retries lose work", "affected_location": "src/worker.py:7",
                              "manual_validation": "Run two deliveries."},
                    "reason": "Missing proof of retry contract", "evidence_ids": (),
                },))
            self.last_result = result
            return result

        def apply_investigation_lead_feedback(self, target, lead, prior_work):
            seen.append(prior_work["rejected_draft"]["draft"]["manual_validation"])
            premature = self.open_investigation({
                "investigation_id": lead.investigation_id, "revision": 1,
                "status": "answered", "conclusion": "The defect was already recorded.",
            })
            assert not premature["accepted"] and premature["code"] == "unreported_draft"
            receipt = self.open_investigation({
                "investigation_id": lead.investigation_id, "revision": 1,
                "status": "answered", "conclusion": "The caller deduplicates deliveries.",
                "disposition": "no_defect",
            })
            assert receipt["accepted"], receipt

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return DraftSession(assignment, evidence_store, obligations, expected_session_id)

    inputs = _inputs(tmp_path)
    result = _controller(tmp_path, session_factory=factory, negotiator=None).run(replace(
        inputs, config=replace(inputs.config, max_followup_sessions=0),
    ))
    assert seen == ["Run two deliveries."]
    assert result.artifact["evaluation_status"] == "complete"
    assert not result.artifact["accepted_candidates"]


class _InvestigationResumeSession(_ResumeSession):
    questions = ("Does the change preserve the caller contract?",)

    def bind_investigation_handler(self, handler, view, *, start_scan):
        self.open_investigation = handler
        self.conversation = Conversation(system="Review", tool_schemas=[{"name": "read_file"}])
        self.changed_files = self.assignment.owned_changed_paths

    def _open_questions(self):
        for question in self.questions:
            receipt = self.open_investigation({
                "question": question, "path": self.changed_files[0],
                "next_action": "Read the caller for " + question,
            })
            assert receipt["accepted"], receipt

    def explore(self):
        if not self.calls:
            self._open_questions()
        self.last_result = super().explore()
        return self.last_result

    def apply_investigation_lead_feedback(self, _target, lead, _prior_work):
        self.apply_coverage_feedback((lead.lead_id,))

    def finalize(self):
        return replace(self.last_result, state=SessionState.COMPLETE, report={"summary": "done"})


def test_question_batches_retain_prior_requests_and_skip_comment_mode_threads(tmp_path):
    state = _RunState(_inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    state.effective_publishing_mode = "comment"
    state.coverage = CoverageLedger(())
    for i in range(21):
        state.investigations.open(
            "A1", question=f"Is caller {i} supported?", next_action="Read caller",
            affected_paths=("src/worker.py",), source_key=("question", str(i)),
        )
    calls = []

    def critic(request):
        calls.append(request.context)
        item = request.context["unresolved_investigations"][0]
        return {"requests": [{"investigation_id": item["investigation_id"], "question": item["question"],
                              "reason": "The caller contract is unclear."}]}

    controller = _controller(tmp_path, critic=critic)
    controller._review_open_questions(state)
    assert [len(call["unresolved_investigations"]) for call in calls] == [20, 1]
    assert "Is caller 0 supported?" in calls[1]["existing_notes"][0]["summary"]
    assert not state.notes and not state.investigation_notes
    assert "Is caller 0 supported?" in controller._handoff_context(state, "complete").human_focus[0]


def test_critic_selects_multiple_anchored_questions_without_candidates(tmp_path):
    from pr_reviewer.github_review_notes import choose_note_anchor

    calls = []
    receipts = []
    contexts = []

    class Questions(_InvestigationResumeSession):
        def _open_questions(self):
            for question, line in (("Does the minimum version support this flag?", 8),
                                   ("Can callers supply empty input?", 99),
                                   ("Was the default preserved?", 8)):
                if line == 8 and question.startswith("Does"):
                    receipt = self.open_investigation({
                        "path": "src/worker.py", "question": question, "next_action": "Read caller",
                    })
                    receipts.append(self.open_investigation({
                        "investigation_id": receipt["investigation_id"], "revision": receipt["revision"],
                        "path": "src/worker.py", "line": line, "status": "blocked", "conclusion": "Missing contract.",
                    }))
                    continue
                receipts.append(self.open_investigation({
                    "path": "src/worker.py", "question": question, "line": line,
                    "status": "answered" if question.startswith("Was") else "blocked",
                    "conclusion": "The default is unchanged." if question.startswith("Was") else "Missing contract.",
                }))

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return Questions(assignment, evidence_store, obligations, expected_session_id)

    def critic(request):
        calls.append(request)
        return {"requests": [
            {"investigation_id": row["investigation_id"], "question": row["question"],
             "reason": "The public contract could not be established."}
            for row in request.context["unresolved_investigations"]
        ]}

    def finalize(request):
        contexts.append(request.context)
        return _finalizer(request)

    result = _controller(
        tmp_path, session_factory=factory, critic=critic, finalizer=finalize,
        evidence_store=EvidenceStore(added_lines={"src/worker.py": frozenset({8})}),
    ).run(_inputs(tmp_path))
    assert len(calls) == 1, (receipts, result.artifact["degradation"])
    assert calls[0].request_id == "critic:investigations:1"
    assert [r["investigation_id"] for r in calls[0].context["unresolved_investigations"]] == ["I1", "I2"]
    assert receipts[1]["accepted"] and "Ignored line" in receipts[1]["warning"]
    assert result.publishing_ready
    assert len(result.notes) == 2
    assert all(n.kind is ReviewNoteKind.VERIFICATION_REQUEST and n.severity is None for n in result.notes)
    assert len(contexts[0]["prepared_notes"]["investigation_requests"]) == 2
    diff = "diff --git a/src/worker.py b/src/worker.py\n--- a/src/worker.py\n+++ b/src/worker.py\n@@ -7,0 +8 @@\n+call()\n"
    anchors = [choose_note_anchor(n, diff, ("src/worker.py",)) for n in result.notes]
    assert [anchor.line for anchor in anchors] == [8, None]


@pytest.mark.parametrize("failure", [False, True])
def test_question_critic_is_optional_and_cannot_invent_locations_or_reopen_work(tmp_path, failure):
    state = _RunState(_inputs(tmp_path), EventJournal(), RunDeadline(0, 100, PhaseShares()), EvidenceStore())
    state.verdict = "approve"
    for i, status in enumerate(("open", "exhausted", "answered", "blocked")):
        record = state.investigations.open(
            "A1", question=f"Question {i}?", next_action="Read caller",
            affected_paths=("src/worker.py",), source_key=("question", str(i)),
        )
        state.investigations.update("A1", record.investigation_id, record.revision, status=status)
    state.investigations.consolidate("I1", 1, "Duplicate")
    calls = []

    def critic(request):
        calls.append(request.context)
        if failure:
            raise TimeoutError("unavailable")
        row = {"investigation_id": "I2", "file": "src/worker.py",
               "question": "Can the input be empty?", "reason": "No contract specifies this."}
        return {"requests": [dict(row, file="other.py"), dict(row, investigation_id="I3"),
                              dict(row, investigation_id="I99"), row, row, dict(row, investigation_id="I4")]}

    _controller(tmp_path, critic=critic)._review_open_questions(state)
    assert [item["investigation_id"] for item in calls[0]["unresolved_investigations"]] == ["I2", "I4"]
    assert len(state.notes) == (0 if failure else 1)
    assert not state.degradations and state.verdict == "approve"


@pytest.mark.parametrize(("scans", "expected_attempts", "degraded"), [
    (("pending", "complete"), 2, False),
    (("pending", "pending"), 2, True),
    (("pending", "read", "complete"), 3, False),
    (("pending", "question", "complete"), 3, False),
])
def test_pending_scan_retries_same_specialist_until_stalled_or_finished(
    tmp_path, scans, expected_attempts, degraded,
):
    sessions = []
    observed = []

    class ScanSession(_InvestigationResumeSession):
        def resume_diff_scan(self):
            observed.append(("retry", self.session_id))
            return True

        def explore(self):
            phase = scans[self.calls] if self.calls < len(scans) else "complete"
            self.calls += 1
            observed.append((phase, self.session_id))
            if phase == "question":
                self._open_questions()
            self.last_result = SessionResult(
                self.session_id, SessionState.CHECKPOINT,
                SessionCheckpoint(self.session_id, SessionState.CHECKPOINT),
                BudgetUsage(model_turns=self.calls),
                diff_scan={"status": "complete" if phase == "complete" else "pending",
                           "progress": (0, 2 if phase == "read" else 1)},
            )
            return self.last_result

        def apply_investigation_lead_feedback(self, _target, lead, _prior_work):
            assert self.last_result.diff_scan["status"] == "complete"
            observed.append(("assigned question", self.session_id))

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = ScanSession(assignment, evidence_store, obligations, expected_session_id)
        sessions.append(session)
        return session

    inputs = _inputs(tmp_path)
    result = _controller(tmp_path, session_factory=factory, negotiator=None).run(replace(
        inputs, config=replace(inputs.config, max_followup_sessions=0),
    ))

    assert len(sessions) == 1
    assert {session_id for _, session_id in observed} == {sessions[0].session_id}
    assert sum(kind == "retry" for kind, _ in observed) == expected_attempts - 1
    assert [kind for kind, _ in observed if kind in scans][:expected_attempts] == list(scans)
    assert any("diff scan retry added no coverage" in entry["reason"]
               for entry in result.artifact["degradation"]) == degraded
    if "question" in scans:
        assert [kind for kind, _ in observed].index("assigned question") > [
            kind for kind, _ in observed
        ].index("complete")


def test_stalled_scan_hands_off_accepted_question_with_retained_diff(tmp_path):
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    events = []
    prior = []

    class ScanSession(_InvestigationResumeSession):
        def resume_diff_scan(self):
            events.append("scan retry")
            return True

        def explore(self):
            self.calls += 1
            if self.calls == 1:
                self._open_questions()
                self.evidence_store.add_tool_result(
                    session_id=self.session_id, tool="read_pr_diff",
                    arguments={"path": self.changed_files[0]},
                    result={"status": "ok", "content": "+dispatch(item)"},
                    category="implementation",
                    provenance=EvidenceProvenance(head_sha=inputs.head_sha),
                )
            self.last_result = SessionResult(
                self.session_id, SessionState.CHECKPOINT,
                SessionCheckpoint(self.session_id, SessionState.CHECKPOINT),
                BudgetUsage(model_turns=self.calls),
                diff_scan={"status": "pending", "progress": (0, 1),
                           "next_diff_reads": [{"path": self.changed_files[0], "offset": 2}]},
            )
            return self.last_result

    class DeepSession(_ResumeSession):
        def apply_investigation_lead_feedback(self, _target, lead, prior_work):
            events.append("focused handoff")
            prior.append(prior_work)

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        cls = DeepSession if assignment.investigation_leads else ScanSession
        return cls(assignment, evidence_store, obligations, expected_session_id)

    inputs = _inputs(tmp_path)
    result = _controller(tmp_path, session_factory=factory, negotiator=None).run(inputs)

    assert events == ["scan retry", "focused handoff"]
    assert prior[0]["evidence"][0]["excerpt"] == "+dispatch(item)"
    assert list(prior[0]["unread_diff"]) == [{"path": "src/worker.py", "offset": 2}]
    attempt, = result.artifact["investigations"]["attempts"]
    assert attempt["assignment_id"] != attempt["prior_owner_assignment_id"]


def test_scheduler_consolidates_duplicate_and_administrative_work_before_resume(tmp_path):
    sessions = []

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        session = _InvestigationResumeSession(assignment, evidence_store, obligations, expected_session_id)
        session.questions = ("Can callers retry?", "I1: Can the caller replay?", "Was the receipt recorded?")
        sessions.append(session)
        return session

    def negotiate(request):
        state = request.context["negotiation_state"]
        if "I2" in state.eligible_investigation_ids:
            from pr_reviewer.specialist_runtime.negotiation import compact_negotiation_context
            rows = compact_negotiation_context(state)["targets"]
            assert next(row for row in rows if row["handle"] == "I2")["compare_before_scheduling"] == "I1"
            return {"kind": "merge", "target": "I2", "action_revision": 1,
                    "merge_into": "I1", "reason": "Same retry path and check."}
        if "I3" in state.eligible_investigation_ids:
            return {"kind": "dismiss", "target": "I3", "action_revision": 1,
                    "reason": "Only asks about a tool receipt."}
        return {"kind": "resume", "target": "I1", "action_revision": 2, "reason": "Check caller."}

    result = _controller(tmp_path, session_factory=factory, negotiator=negotiate).run(_inputs(tmp_path))
    records = result.artifact["investigations"]
    assert [row["investigation_id"] for row in records["attempts"]] == ["I1"]
    assert records["attempts"][0]["action_revision"] == 2
    _, duplicate, admin = records["investigations"]
    assert duplicate["status"] == "merged" and duplicate["merged_into"] == "I1"
    assert admin["status"] == "dismissed" and "receipt" in admin["scheduler_reason"]
    assert len(sessions) == 1 and sessions[0].calls == 2


@pytest.mark.parametrize("partial", [False, True])
def test_exhausted_obligation_leaves_other_questions_schedulable(tmp_path, monkeypatch, partial):
    from pr_reviewer.specialist_runtime.negotiation import NegotiationAction

    rounds = []

    def negotiate(self, state, reconciliation, **kwargs):
        rounds.append(tuple(item.status for item in state.investigations.snapshot().investigations))
        if len(rounds) > 1:
            assert kwargs["excluded_obligation_ids"]
            return ()
        target = reconciliation.uncovered_obligation_ids[0]
        if partial:
            # Simulate the evidence-preserving no-op in CoverageLedger.close_obligation.
            monkeypatch.setattr(state.coverage, "close_obligation", lambda *_: None)
        return (NegotiationAction("record_unknown", (target,), (), 0, "No local evidence", 0),)

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return _InvestigationResumeSession(assignment, evidence_store, obligations, expected_session_id)

    monkeypatch.setattr(ReviewController, "_negotiate", negotiate)
    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))
    assert len(rounds) == 2, result.artifact["degradation"]
    assert "open" in rounds[1]


def test_scheduler_timeout_at_cutoff_cannot_start_a_fallback_investigation(tmp_path):
    now = [0.0]

    def expire(request):
        now[0] = 90.01
        raise TimeoutError("exploration budget consumed")

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        return _InvestigationResumeSession(assignment, evidence_store, obligations, expected_session_id)

    result = _controller(tmp_path, session_factory=factory, negotiator=expire,
                         clock=lambda: now[0]).run(_inputs(tmp_path))
    assert now[0] > 90
    assert not any(e.kind in {"investigation_attempt_started", "specialist_hook_timed_out"}
                   for e in result.events)
    assert not result.artifact["degradation"]


def test_negotiator_failure_uses_live_budget_fallback_resume(tmp_path):
    sessions = []

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        session = _InvestigationResumeSession(
            assignment, evidence_store, obligations, expected_session_id,
        )
        sessions.append(session)
        return session

    def broken_negotiator(state):
        assert state.session_resources[0].remaining_model_turns == 7
        assert state.session_resources[0].remaining_tool_calls == 8
        raise RuntimeError("negotiator invalid response")

    result = _controller(tmp_path,
        session_factory=factory, negotiator=broken_negotiator,
    ).run(_inputs(tmp_path))

    assert len(sessions) == 1
    assert sessions[0].feedback
    assert result.artifact["recipes"]["delivery"]["status"] == "covered"
    assert any(
        event.kind == "negotiation_action" and event.payload["kind"] == "resume"
        for event in result.events
    )
    action_event = next(
        event for event in result.events if event.kind == "negotiation_action"
    )
    assert action_event.payload["reason"]
    assert any(
        event.kind == "negotiation_action_applied"
        and event.payload["outcome"] == "scheduled"
        for event in result.events
    )
    assert result.handoff.coverage_warning is None
    assert "negotiator invalid response" not in result.handoff.markdown


def test_degraded_session_is_promoted_once_across_initial_followup_and_finalization(
    tmp_path,
):
    class DegradedResumeSession(_ResumeSession):
        def explore(self):
            return replace(super().explore(), degraded=True)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return DegradedResumeSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    def broken_negotiator(_state):
        raise RuntimeError("negotiator unavailable")

    result = _controller(
        tmp_path,
        session_factory=factory,
        negotiator=broken_negotiator,
    ).run(_inputs(tmp_path))

    specialist_degradations = tuple(
        item for item in result.artifact["degradation"]
        if item["component"].startswith("specialist:")
    )
    assert result.artifact["evaluation_status"] == "degraded"
    assert specialist_degradations == ({
        "component": "specialist:component-worker",
        "reason": "specialist completed with degraded retained state",
    },)
    status_events = [
        item for item in result.artifact["events"]
        if item["kind"] == "specialist_result_degraded"
    ]
    assert status_events[0]["payload"]["result_degraded"] is True
    assert status_events[0]["payload"]["candidate_retention_unknown"] is False
    assert result.handoff.status == "AI review completed with material coverage limits"
    assert result.handoff.coverage_warning.count("specialist") == 1
    assert "worker-flow" not in result.handoff.markdown


def test_transient_initial_session_degradation_is_cleared_by_finalization(tmp_path):
    class TransientlyDegradedSession(_ResumeSession):
        def explore(self):
            result = super().explore()
            return replace(result, degraded=self.calls == 1)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return TransientlyDegradedSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert not any(
        item["component"].startswith("specialist:")
        for item in result.artifact["degradation"]
    )


def test_critic_receives_only_referenced_obligations_without_expanded_scopes(tmp_path):
    seen = []

    def critic(request):
        seen.append(request.context)
        return _critic_role(request)

    result = _controller(tmp_path, critic=critic).run(replace(
        _inputs(tmp_path),
        test_results=({
            "name": "test_delivery", "status": "failed", "report": "pytest.xml",
        },),
    ))
    assert seen
    context = seen[0]
    expected_ids = {oid for candidate in context["candidates"]
                    for oid in candidate.related_obligation_ids}
    assert set(context["obligations"]) == expected_ids
    assert len(expected_ids) < len(result.artifact["coverage"])
    for obligation in context["obligations"].values():
        assert "scope" not in obligation
        assert "seed_hints" not in obligation
        assert "satisfaction_predicates" in obligation
        assert "recipe_invariants" in obligation


@pytest.mark.parametrize("bad_batch", [False, True])
def test_critic_size_batches_keep_candidate_context_and_isolate_failures(tmp_path, bad_batch):
    calls = []
    candidates = tuple(CandidateFinding(
        candidate_id=f"C{i}", root_cause_fingerprint=f"root{i}", claim="defect",
        affected_location="src/worker.py:7", causal_chain="path", severity="major",
        supporting_evidence_ids=(f"E{i}",), related_obligation_ids=(f"O{i}",),
        user_visible_consequence="broken", manual_validation="check",
    ) for i in range(3))
    context = {
        "candidates": candidates,
        "candidate_evidence": {c.candidate_id: ({"text": "x" * 2000},) for c in candidates},
        "candidate_assessments": {c.candidate_id: () for c in candidates},
        "obligations": {f"O{i}": {"subject": f"subject{i}"} for i in range(3)},
    }

    def critic(request):
        calls.append(request)
        items = request.context["candidates"]
        assert len(items) == 1
        candidate = items[0]
        assert set(request.context["candidate_evidence"]) == {candidate.candidate_id}
        assert set(request.context["obligations"]) == set(candidate.related_obligation_ids)
        if bad_batch and candidate.candidate_id == "C1":
            raise RuntimeError("batch failed")
        return {"actions": [{"candidate_id": candidate.candidate_id, "action": "keep"}]}

    critic.max_context_bytes = 3500
    state = _RunState(inputs=_inputs(tmp_path), journal=EventJournal(),
                      deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore())
    result, fallback_ids, batch_count = _controller(tmp_path, critic=critic)._run_critic_batches(state, context)
    assert len(calls) == batch_count == 3
    assert {item["candidate_id"] for item in result["actions"]} == {"C0", "C1", "C2"}
    assert fallback_ids == ({"C1"} if bad_batch else set())
    assert [item["action"] for item in result["actions"]] == [
        "keep", "request_verification" if bad_batch else "keep", "keep",
    ]


def test_critic_oversized_single_candidate_does_not_block_other_batches(tmp_path):
    candidates = tuple(CandidateFinding(candidate_id=f"C{i}", root_cause_fingerprint="r", claim="claim",
                                       affected_location="src/worker.py:7")
                       for i in range(2))
    seen = []
    def critic(request):
        seen.extend(c.candidate_id for c in request.context["candidates"])
        assert not request.context["review_threads"]
        return {"actions": [{"candidate_id": c.candidate_id, "action": "keep"}
                            for c in request.context["candidates"]]}
    critic.max_context_bytes = 2000
    context = {"candidates": candidates, "candidate_evidence": {"C0": "x" * 10000, "C1": "small"},
               "candidate_assessments": {}, "obligations": {}, "review_threads": ({
                   "target": "H1", "path": "src/worker.py", "discussion_complete": True,
                   "comments": [{"body": "Long historical discussion. " * 120}],
               },)}
    state = _RunState(inputs=_inputs(tmp_path), journal=EventJournal(),
                      deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore())
    result, fallback_ids, _count = _controller(tmp_path, critic=critic)._run_critic_batches(state, context)
    assert seen == ["C1"]
    assert fallback_ids == {"C0"}
    assert result["actions"][-1]["action"] == "keep"


@pytest.mark.parametrize("dedup_fails", [False, True])
def test_batched_adjudication_runs_compact_dedup_without_reversing_decisions(tmp_path, dedup_fails):
    store = EvidenceStore()
    evidence = store.add_tool_result(session_id="S", tool="read_file", arguments={"path": "src/worker.py"},
                                    result={"status": "ok", "content": "retry_write()\n" * 100})
    obligation = CoverageObligation("O", "topology", "worker", scope=("src/worker.py",))
    candidates = tuple(CandidateFinding(
        candidate_id=f"C{i}", root_cause_fingerprint=f"root{i}",
        claim=f"Failure case {i} duplicates a write", affected_location="src/worker.py:7",
        causal_chain="The retry repeats a write after an ambiguous response.", severity="major",
        supporting_evidence_ids=(evidence.id,), related_obligation_ids=("O",),
        confidence_rationale=(f"consequence_support:reachable_input_path; evidence_ids={evidence.id}; "
                              "input=ambiguous response; condition=retry repeats a write; "
                              "outcome=A user action can be persisted twice"),
        user_visible_consequence="A user action can be persisted twice.", manual_validation="Retry once.",
    ) for i in range(3))
    calls = []
    def critic(request):
        calls.append(request)
        if "critic_deduplication" in request.context:
            assert {c["candidate_id"] for c in request.context["candidates"]} == {"C0", "C1"}
            assert request.context["candidate_evidence"]["C1"][0]["evidence_id"] == evidence.id
            if dedup_fails:
                raise RuntimeError("dedup unavailable")
            return {"actions": [{"candidate_id": "C1", "action": "merge", "target_id": "C0",
                                 "merge_basis": {"same_fix": "Make the write idempotent.",
                                                 "source_evidence_id": evidence.id, "target_evidence_id": evidence.id}},
                                {"candidate_id": "C0", "action": "reject"},
                                {"candidate_id": "C2", "action": "keep"}]}
        return {"actions": [{"candidate_id": c.candidate_id,
                             "action": "request_verification" if c.candidate_id == "C2" else "keep"}
                            for c in request.context["candidates"]]}
    critic.max_context_bytes = 5500
    state = _RunState(inputs=_inputs(tmp_path), journal=EventJournal(),
                      deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=store,
                      obligations=(obligation,))
    _controller(tmp_path, critic=critic)._adjudicate(state, candidates)
    assert any("critic_deduplication" in call.context for call in calls)
    assert len([call for call in calls if "critic_deduplication" not in call.context]) > 1
    assert {c.candidate_id for c in state.review.accepted} == ({"C0", "C1"} if dedup_fails else {"C0"})
    assert [r.candidate.candidate_id for r in state.review.verification_requests] == ["C2"]


@pytest.mark.parametrize("invalid", [False, True])
def test_critic_batch_repairs_missing_decisions_without_losing_merge_targets(tmp_path, invalid):
    candidates = tuple(CandidateFinding(f"candidate:batch:C{i}", "root", "claim") for i in range(2))
    kept, missing = (item.candidate_id for item in candidates)
    calls = []
    def critic(request):
        calls.append(request)
        if "critic_repair" in request.context:
            assert request.context["critic_repair"]["missing_candidate_ids"] == (missing,)
            return {"actions": [{"candidate_id": missing, "action": "merge", "target_id": kept}]}
        actions = [{"candidate_id": kept, "action": "keep"}]
        if invalid:
            actions.append({"candidate_id": missing.removeprefix("candidate:"), "action": "keep"})
        return {"actions": actions}
    state = _RunState(inputs=_inputs(tmp_path), journal=EventJournal(),
                      deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore())
    rows, fallback, _count = _controller(tmp_path, critic=critic)._run_critic_batches(state, {
        "candidates": candidates, "candidate_evidence": {}, "candidate_assessments": {}, "obligations": {},
    })
    assert len(calls) == 2
    assert not fallback
    assert [r["action"] for r in rows["actions"]] == ["keep", "merge"]


def test_critic_provider_uses_short_batch_ids_and_decodes_merge_targets():
    candidates = tuple(CandidateFinding(f"candidate:batch:C{i}", "root", "claim") for i in range(2))
    source, target = (item.candidate_id for item in candidates)

    class Gateway:
        def complete(self, request):
            context = json.loads(request.conversation.events[-1]["content"])
            assert [item["candidate_id"] for item in context["candidates"]] == ["C1", "C2"]
            assert set(context["candidate_evidence"]) == {"C1", "C2"}
            assert set(context["candidate_assessments"]) == {"C2"}
            assert context["critic_repair"]["missing_candidate_ids"] == ["C1"]
            assert context["critic_repair"]["accepted_decisions"][0]["candidate_id"] == "C2"
            body = '{"actions":[{"candidate_id":"C1","action":"merge","target_id":"C2"}]}'
            return ModelTurnResult(
                response={}, tool_calls=(), text=body, content=body, text_source="content",
                finish_reason="stop", usage={}, request_diagnostics={},
            )

    result = GatewayRoleAdapter(Gateway()).complete(RoleRequest(
        role="critic", request_id="critic:repair", phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30, max_tokens=512,
        context={
            "candidates": candidates, "candidate_evidence": {source: (), target: ()},
            "candidate_assessments": {target: ()},
            "critic_repair": {"missing_candidate_ids": (source,),
                              "accepted_decisions": ({"candidate_id": target, "action": "keep"},)},
        },
    ))
    assert result == {"actions": [{"candidate_id": source, "action": "merge", "target_id": target}]}


def test_critic_keeps_valid_rows_when_duplicates_and_incomplete_repair_leave_one_unresolved(tmp_path):
    candidates = tuple(CandidateFinding(candidate_id, "root", "claim")
                       for candidate_id in ("first", "duplicate", "absent"))

    def critic(request):
        if "critic_repair" in request.context:
            repair = request.context["critic_repair"]
            assert repair["missing_candidate_ids"] == ("absent", "duplicate")
            return {"actions": [{"candidate_id": "duplicate", "action": "keep"}]}
        return {"actions": [
            {"candidate_id": "first", "action": "keep"},
            {"candidate_id": "duplicate", "action": "keep"},
            {"candidate_id": "duplicate", "action": "reject"},
        ]}

    state = _RunState(inputs=_inputs(tmp_path), journal=EventJournal(),
                      deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore())
    rows, fallback, _count = _controller(tmp_path, critic=critic)._run_critic_batches(state, {
        "candidates": candidates, "candidate_evidence": {}, "candidate_assessments": {}, "obligations": {},
    })
    assert fallback == {"absent"}
    assert {row["candidate_id"]: row["action"] for row in rows["actions"]} == {
        "first": "keep", "duplicate": "keep", "absent": "reject",
    }


@pytest.mark.parametrize("fails", [False, True])
def test_critic_unavailable_is_not_presented_as_explicit_verification(tmp_path, fails):
    def critic(request):
        if fails:
            raise RuntimeError("context too large")
        return {"actions": [{"candidate_id": item.candidate_id,
                             "action": "request_verification"}
                            for item in request.context["candidates"]]}

    result = _controller(tmp_path, critic=critic).run(_inputs(tmp_path))
    reasons = {item["reason"] for item in result.artifact["candidate_dispositions"]
               if item["action"] == "request_verification"}
    assert reasons == {"critic-unavailable" if fails else "critic-requested-verification"}
    if fails:
        assert any("critic could not evaluate" in note.markdown for note in result.notes)


@pytest.mark.parametrize("large_initial", [False, True])
def test_critic_context_guard_checks_initial_and_continuation_payloads(large_initial):
    from pr_reviewer.specialist_runtime.model_gateway import OpenAIModelGateway

    sent = []

    class Gateway(OpenAIModelGateway):
        def complete(self, request):
            sent.append(request)
            return ModelTurnResult(
                response={}, tool_calls=(), text="", text_source="reasoning",
                finish_reason="length", usage={}, request_diagnostics={},
                reasoning="analysis " * 2000,
            )

    adapter = GatewayRoleAdapter(
        Gateway("http://unused", "", "test"), max_context_tokens=2000,
    )
    request = RoleRequest(
        role="critic", request_id="critic:test", phase=RunPhase.FINALIZATION,
        lease=controller_module.SessionLease(RunPhase.FINALIZATION, 10**20),
        timeout_sec=30, max_tokens=512,
        context={"candidates": "x" * (10000 if large_initial else 100)},
    )
    with pytest.raises(ValueError, match="critic.*context.*limit"):
        adapter.complete(request)
    assert len(sent) == (0 if large_initial else 1)


def test_critic_failure_rejects_ambiguous_candidate(tmp_path):
    ambiguous = CandidateFinding(
        candidate_id="ambiguous",
        root_cause_fingerprint="model",
        claim="Maybe broken",
        affected_location="src/worker.py:7",
        severity="major",
        confidence_rationale="token=private-chain-of-thought",
    )

    def broken_critic(*args):
        raise RuntimeError("critic unavailable")

    result = _controller(tmp_path, critic=broken_critic).run(replace(
        _inputs(tmp_path), candidate_findings=(ambiguous,),
    ))

    dispositions = [
        item for item in result.artifact["candidate_dispositions"]
        if item["candidate_id"] == "ambiguous"
    ]
    assert dispositions == [{
        "action": "reject",
        "candidate_id": "ambiguous",
        "reason": "critic-rejected",
        "target_id": None,
    }]
    assert result.artifact["rejected_candidate_diagnostics"] == ({
        "affected_location": "src/worker.py:7",
        "candidate_id": "ambiguous",
        "claim": "Maybe broken",
        "critic_action": "reject",
        "final_reason": "critic-rejected",
        "severity": "major",
    },)
    assert all(
        item["candidate_id"] != "ambiguous"
        for item in result.artifact["accepted_candidates"]
    )
    assert "private-chain-of-thought" not in json.dumps(result.artifact)
    assert [
        item["candidate_id"] for item in result.artifact["rejected_candidates"]
    ] == ["ambiguous"]
    assert all(
        "confidence_rationale" not in item
        for item in result.artifact["rejected_candidates"]
    )
    assert result.verdict != "request_changes" or result.verdict_source != "supported-findings"


def test_info_candidate_diagnostic_preserves_critic_keep_and_masks_claim(tmp_path):
    candidate = CandidateFinding(
        candidate_id="informational",
        root_cause_fingerprint="model",
        claim="Leak token=super-secret-value in review logs",
        affected_location="scripts/redact.py:53",
        severity="info",
    )

    result = _controller(
        tmp_path,
        critic=lambda _request: {"actions": [{
            "candidate_id": candidate.candidate_id,
            "action": "keep",
        }]},
    ).run(replace(_inputs(tmp_path), candidate_findings=(candidate,)))

    assert result.artifact["rejected_candidate_diagnostics"] == ({
        "affected_location": "scripts/redact.py:53",
        "candidate_id": "informational",
        "claim": "Leak [REDACTED] in review logs",
        "critic_action": "keep",
        "final_reason": "non-actionable-info",
        "severity": "info",
    },)


def test_empty_candidate_set_skips_critic_without_degradation(tmp_path):
    critic_calls = []

    class NoCandidateSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.candidate_findings = ()
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    candidate_finding_ids=(),
                ),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return NoCandidateSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    def critic(request):
        critic_calls.append(request)
        return {"actions": [{"action": "request_verification"}]}

    result = _controller(
        tmp_path,
        session_factory=factory,
        critic=critic,
    ).run(_inputs(tmp_path))

    assert critic_calls == []
    assert result.artifact["accepted_candidates"] == ()
    assert not any(
        item["component"] == "critic"
        for item in result.artifact["degradation"]
    )


def test_coverage_only_incompleteness_publishes_notice_without_detail_notes(tmp_path):
    @dataclass
    class EmptyEvidenceSession:
        assignment: object
        obligations: tuple[object, ...]
        expected_session_id: str

        def __post_init__(self):
            self.session_id = self.expected_session_id
            self.candidate_findings = ()

        def update_lease(self, lease):
            self.lease = lease

        def apply_coverage_feedback(self, gaps):
            self.gaps = tuple(gaps)

        def explore(self):
            checkpoint = SessionCheckpoint(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                obligation_statuses=tuple(
                    (item.id, ObligationStatus.UNRESOLVED)
                    for item in self.obligations
                    if item.id in self.assignment.obligation_ids
                ),
            )
            return SessionResult(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                checkpoint=checkpoint,
                budget=BudgetUsage(model_turns=1),
            )

        def finalize(self):
            result = self.explore()
            return replace(result, state=SessionState.COMPLETE)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, evidence_store, coverage
        return EmptyEvidenceSession(assignment, obligations, expected_session_id)

    result = _controller(
        tmp_path,
        session_factory=factory,
    ).run(replace(
        _inputs(tmp_path),
        policy=replace(
            _policy(),
            recipes=(replace(_policy().recipes[0], priority="high"),),
            publishing={
                "allowed_modes": ("review_comment",),
                "allow_approve": True,
            },
        ),
    ))

    assert result.verdict == "notice"
    assert result.verdict_source == "incomplete-high-risk-coverage"
    assert result.notes == ()
    assert result.publishing_ready is True
    assert result.artifact["evaluation_status"] == "incomplete", (
        result.artifact["degradation"]
    )
    assert result.artifact["coverage_verification_requests"]
    assert result.handoff.recommendation == "Human review required"
    assert result.handoff.status == "AI review incomplete"
    assert result.handoff.coverage_warning


def test_partial_high_risk_coverage_remains_incomplete_without_findings(tmp_path):
    class PartialSession(_SuccessfulSession):
        def apply_coverage_feedback(self, gaps):
            self.gaps = tuple(gaps)

        def explore(self):
            result = super().explore()
            self.candidate_findings = ()
            return replace(result, checkpoint=replace(
                result.checkpoint, candidate_finding_ids=(),
                obligation_assessments=tuple(
                    replace(
                        assessment,
                        disposition=ObligationDisposition.PARTIALLY_COVERED,
                        reason="Changed paths inspected; external contract remains unverified.",
                    )
                    for assessment in result.checkpoint.obligation_assessments
                ),
            ))

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations,
                expected_session_id):
        return PartialSession(assignment, evidence_store, obligations, expected_session_id)

    inputs = _inputs(tmp_path)
    result = _controller(tmp_path, session_factory=factory).run(replace(
        inputs, policy=replace(
            inputs.policy,
            recipes=(replace(inputs.policy.recipes[0], priority="high"),),
        ),
    ))
    assert any(
        item["status"] == "partially_covered" and item["risk_tier"] == "high"
        for item in result.artifact["coverage"].values()
    )
    assert result.verdict == "notice"
    assert result.verdict_source == "incomplete-high-risk-coverage"
    assert result.artifact["evaluation_status"] == "incomplete", result.artifact["degradation"]
    assert result.handoff.status == "AI review incomplete"
    assert result.handoff.coverage_warning
    assert result.notes == ()


@pytest.mark.parametrize(
    "critic_result",
    (
        {"actions": [{"action": "keep"}]},
        {"actions": []},
        {"actions": [
            {"candidate_id": "candidate-delivery", "action": "keep"},
            {"candidate_id": "candidate-delivery", "action": "reject"},
        ]},
        {"actions": [{"candidate_id": "invented", "action": "keep"}]},
        {"actions": [{
            "candidate_id": "candidate-delivery",
            "action": "invented",
        }]},
        {"actions": [{
            "candidate_id": "candidate-delivery",
            "action": "keep",
            "target_id": "candidate-delivery",
        }]},
        {"actions": [{
            "candidate_id": "candidate-delivery",
            "action": "merge",
        }]},
    ),
)
def test_malformed_critic_result_uses_evidence_gated_conservative_fallback(
    tmp_path, critic_result,
):
    result = _controller(
        tmp_path,
        critic=lambda _request: critic_result,
    ).run(_inputs(tmp_path))

    assert [
        item["candidate_id"]
        for item in result.artifact["accepted_candidates"]
    ] == []
    assert any(
        item["candidate_id"] == "candidate-delivery"
        and item["action"] == "request_verification"
        for item in result.artifact["candidate_dispositions"]
    )
    critic_degradations = [
        item for item in result.artifact["degradation"]
        if item["component"] == "critic"
    ]
    assert len(critic_degradations) == 1
    assert "private" not in critic_degradations[0]["reason"]


@pytest.mark.parametrize("cross_file", [False, True])
def test_critic_only_repairs_a_merge_when_it_has_a_feasible_target(tmp_path, cross_file):
    source_path = "src/audit.py" if cross_file else "src/worker.py"
    store = EvidenceStore()
    first = store.add_tool_result(
        session_id="seed-a",
        tool="read_file",
        arguments={"path": "src/worker.py"},
        result={"status": "ok", "content": "retry_write()"},
        category="implementation",
    )
    second = store.add_tool_result(
        session_id="seed-b",
        tool="read_file",
        arguments={"path": source_path},
        result={"status": "ok", "content": "audit_after_retry()"},
        category="implementation",
    )
    obligation = CoverageObligation(
        obligation_id="obligation-worker",
        origin="topology",
        subject="worker retry behavior",
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("recorded_evidence",),
        scope=("src/worker.py",),
        mandatory=True,
    )
    target = CandidateFinding(
        candidate_id="retry-write",
        root_cause_fingerprint="root-retry",
        claim="An ambiguous response can persist one action twice",
        affected_location="src/worker.py:7",
        causal_chain="An ambiguous response reaches the retry branch and retry repeats a write.",
        severity="major",
        category="idempotency",
        supporting_evidence_ids=(first.id,),
        related_obligation_ids=(obligation.id,),
        confidence_rationale=(
            "consequence_support:reachable_input_path; "
            f"evidence_ids={first.id}; input=ambiguous response; "
            "condition=retry repeats a write; "
            "outcome=A user action can be persisted twice"
        ),
        user_visible_consequence="A user action can be persisted twice.",
        manual_validation="Force an ambiguous response and count persisted actions.",
    )
    source = CandidateFinding(
        candidate_id="duplicate-audit",
        root_cause_fingerprint="root-audit",
        claim="The audit callback may emit two records for one action",
        affected_location=f"{source_path}:9",
        causal_chain=(
            "An ambiguous response reaches the audit callback and the audit callback "
            "observes the repeated write."
        ),
        severity="minor",
        category="audit",
        supporting_evidence_ids=(second.id,),
        related_obligation_ids=(obligation.id,),
        confidence_rationale=(
            "consequence_support:reachable_input_path; "
            f"evidence_ids={second.id}; input=ambiguous response; "
            "condition=audit callback observes the repeated write; "
            "outcome=Operators see duplicate audit records"
        ),
        user_visible_consequence="Operators see duplicate audit records.",
        manual_validation="Force an ambiguous response and count audit records.",
    )
    critic_requests = []

    class NoCandidateSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.candidate_findings = ()
            return replace(
                result,
                checkpoint=replace(result.checkpoint, candidate_finding_ids=()),
            )

        def finalize(self):
            result = self.explore()
            return replace(result, state=SessionState.COMPLETE)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return NoCandidateSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    def critic(request):
        critic_requests.append(request)
        if len(critic_requests) == 1:
            return {"actions": [
                {"candidate_id": target.candidate_id, "action": "keep"},
                {
                    "candidate_id": source.candidate_id,
                    "action": "merge",
                    "target_id": target.candidate_id,
                },
            ]}
        repair = request.context["critic_merge_repair"]
        assert repair["invalid_candidate_ids"] == (source.candidate_id,)
        assert repair["rejected_merges"][0]["reason"] == "cross-file-same-fix-and-two-citations-required"
        assert request.context["eligible_merge_targets"][source.candidate_id] == (target.candidate_id,)
        return {"actions": [
            {"candidate_id": source.candidate_id, "action": "merge", "target_id": target.candidate_id,
             "merge_basis": {"same_fix": "Make the repeated write idempotent so the audit callback never sees a duplicate.",
                             "source_evidence_id": second.id, "target_evidence_id": first.id}},
        ]}

    result = _controller(
        tmp_path,
        critic=critic,
        session_factory=factory,
        evidence_seed=EvidenceSeed(
            repository="owner/repository",
            head_sha="b" * 40,
            snapshot=store.snapshot(),
        ),
        obligation_deriver=lambda *_args, **_kwargs: (obligation,),
    ).run(replace(
        _inputs(tmp_path), candidate_findings=(target, source),
        changed_files=tuple(dict.fromkeys(("src/worker.py", source_path))),
    ))

    assert len(critic_requests) == (2 if cross_file else 1)
    accepted = {item["candidate_id"] for item in result.artifact["accepted_candidates"]}
    if cross_file:
        assert accepted == {target.candidate_id}
        completed, = [item["payload"] for item in result.artifact["events"] if item["kind"] == "critic_merge_repair_completed"]
        assert completed["merged_candidate_ids"] == (source.candidate_id,)
    else:
        assert accepted == {target.candidate_id, source.candidate_id}
        assert any(item["kind"] == "critic_merge_repair_skipped" for item in result.artifact["events"])


@pytest.mark.parametrize("duplicate", [True, False])
def test_critic_degradation_preserves_distinct_claims_sharing_one_symbol(
    tmp_path, duplicate,
):
    evidence_store = EvidenceStore()
    evidence_ids = tuple(
        evidence_store.add_tool_result(
            session_id=f"seed-{index}",
            tool="read_file",
            arguments={"path": "src/worker.py"},
            result={"status": "ok", "content": "def validate_budget(): pass"},
            category="implementation",
        ).id
        for index in range(2)
    )
    obligation = CoverageObligation(
        obligation_id="obligation-budget",
        origin="topology",
        subject="validate_budget output-token contract",
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("recorded_evidence",),
        scope=("src/worker.py",),
        mandatory=True,
    )
    candidates = (
        CandidateFinding(
            candidate_id="budget-line",
            root_cause_fingerprint="model-root-a",
            claim="validate_budget permits output tokens beyond the model window",
            affected_location="src/worker.py:7",
            causal_chain="validate_budget compares the output allowance to the wrong budget.",
            severity="major",
            category="budget-validation",
            supporting_evidence_ids=(evidence_ids[0],),
            related_obligation_ids=(obligation.id,),
            confidence_rationale="Retained code shows the changed comparison.",
            user_visible_consequence="A review request can exceed the model context.",
            manual_validation="Set a small model window and inspect the request budget.",
        ),
        CandidateFinding(
            candidate_id="budget-path",
            root_cause_fingerprint="model-root-b",
            claim="The validate_budget output guard can overrun remaining context",
            affected_location="src/worker.py",
            causal_chain="The changed validate_budget contract uses the same wrong comparison.",
            severity="minor",
            category="budget-validation",
            supporting_evidence_ids=(evidence_ids[1],),
            related_obligation_ids=(obligation.id,),
            confidence_rationale="A second specialist traced the same comparison.",
            user_visible_consequence="The endpoint can reject an oversized review request.",
            manual_validation="Exercise validate_budget at the context boundary.",
        ),
    )
    if duplicate:
        candidates = (candidates[0], replace(candidates[1], claim=candidates[0].claim,
                                            causal_chain=candidates[0].causal_chain))
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "change_facts": _change_facts_payload({
                "src/worker.py": {
                    "change_type": "modifies",
                    "symbols": ["validate_budget"],
                    "hunk_summaries": ["new lines 7-10: validate_budget"],
                    "headings": [],
                    "change_excerpts": [],
                },
            }),
        },
        candidate_findings=candidates,
    )
    critic_inputs = []

    class NoCandidateSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            self.candidate_findings = ()
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    candidate_finding_ids=(),
                ),
            )

    def factory(
        assignment, lease, snapshot, retained_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return NoCandidateSession(
            assignment, retained_store, obligations, expected_session_id,
        )

    def degraded_critic(request):
        critic_inputs.extend(request.context["candidates"])
        raise RuntimeError("critic unavailable")

    result = _controller(
        tmp_path,
        session_factory=factory,
        critic=degraded_critic,
        evidence_seed=EvidenceSeed(
            repository=inputs.repository,
            head_sha=inputs.head_sha,
            snapshot=evidence_store.snapshot(),
        ),
        obligation_deriver=lambda *args, **kwargs: (obligation,),
    ).run(inputs)

    stats = result.artifact["candidate_statistics"]
    assert stats["admitted"] == 2
    assert stats["merged_before_critic"] == stats["merged"] == int(duplicate)
    assert len(critic_inputs) == stats["submitted"] == 2 - int(duplicate)
    assert {key for item in critic_inputs for key in item.contributor_candidate_ids} == {"budget-line", "budget-path"}
    root_dispositions = [
        item for item in result.artifact["candidate_dispositions"]
        if item["candidate_id"] in {"budget-line", "budget-path"}
    ]
    assert sum(
        item["action"] == "request_verification"
        for item in root_dispositions
    ) == len(critic_inputs)
    assert sum(item["action"] == "merge" for item in root_dispositions) == int(duplicate)
    assert len([
        note for note in result.notes
        if note.kind is ReviewNoteKind.VERIFICATION_REQUEST
        and "validate_budget" in note.markdown
    ]) == len(critic_inputs)


def test_duplicate_candidate_ids_are_scoped_per_occurrence_for_adjudication(tmp_path):
    candidates = (
        CandidateFinding(
            candidate_id="collision",
            root_cause_fingerprint="first",
            claim="First claim",
            collector_session_id="input:first",
            model_identity="model-a",
        ),
        CandidateFinding(
            candidate_id="collision",
            root_cause_fingerprint="second",
            claim="Second claim",
            collector_session_id="input:second",
            model_identity="model-b",
        ),
    )
    critic_inputs = []

    def critic(request):
        critic_inputs.extend(request.context["candidates"])
        return {
            "decisions": [
                {"candidate_id": item.candidate_id, "action": "reject"}
                for item in request.context["candidates"]
            ],
        }

    result = _controller(tmp_path, critic=critic).run(replace(
        _inputs(tmp_path), candidate_findings=candidates,
    ))

    scoped = [
        item for item in result.artifact["candidate_dispositions"]
        if item.get("reason") == "candidate-id-scoped"
    ]
    collision_inputs = [
        item for item in critic_inputs
        if item.root_cause_fingerprint in {"first", "second"}
    ]
    assert len(collision_inputs) == 2
    assert all(item.candidate_id != "collision" for item in collision_inputs)
    assert len(scoped) == 2
    assert {item["occurrence_ref"] for item in scoped} == {
        "input:0", "input:1",
    }
    assert {item["original_candidate_id"] for item in scoped} == {"collision"}


def test_finalizer_failure_builds_useful_sparse_handoff_from_controller_state(tmp_path):
    def broken_finalizer(*args):
        raise RuntimeError("finalizer timed out")

    result = _controller(tmp_path, finalizer=broken_finalizer).run(_inputs(tmp_path))

    assert result.handoff.markdown.startswith("## AI Review Handoff")
    assert result.handoff.what_changed == (
        result.artifact["change_overview"]["overview"],
    )
    assert result.handoff.ai_reviewed == (
        "Reviewed runtime implementation behavior in `src/worker.py`.",
    )
    assert "Component: worker" not in result.handoff.markdown
    assert result.handoff.specialist_focuses == ()
    assert result.handoff.recipe_focuses == ("Repository recipe: delivery",)
    assert result.handoff.coverage_boundaries == (
        "Runtime implementation behavior",
        "Test coverage",
    )
    assert result.handoff.thread_status == (
        "1 detail review note prepared for publication; "
        "highest proposed finding severity: minor."
    )
    assert result.handoff.review_emphasis == ("Failure recovery",)
    assert len(result.handoff.review_emphasis) <= 3
    assert "A retry can process one delivery twice" not in result.handoff.markdown
    assert "read_file" not in result.handoff.markdown
    assert "review the complete change" in result.handoff.markdown
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_receives_unresolved_assessment_reason_without_private_todos():
    from types import SimpleNamespace
    from pr_reviewer.specialist_runtime.obligation_assessment import (
        ObligationAssessment, ObligationDisposition,
    )

    obligation = CoverageObligation(
        obligation_id="O-risk", origin="recipe", subject="external-contracts",
        required_evidence_categories=("implementation",), scope=("a.py",),
    )
    checkpoint = SimpleNamespace(obligation_assessments=(ObligationAssessment(
        target="O1", obligation_id="O-risk", disposition=ObligationDisposition.EXHAUSTED,
        reason="Could not establish which credential the upload client uses token=super-secret-value",
    ),))
    state = SimpleNamespace(
        coverage=CoverageLedger((obligation,)), obligations=(obligation,),
        quarantined_session_ids=set(),
        assignments={"A1": SimpleNamespace(obligation_ids=("O-risk",))},
        session_results={("A1", "S1"): SimpleNamespace(checkpoint=checkpoint)},
    )
    summaries = ReviewController._specialist_checkpoint_summaries(state)
    assert summaries[0]["unresolved_assessments"] == ({
        "subject": "external-contracts", "disposition": "exhausted",
        "reason": "Could not establish which credential the upload client uses [REDACTED]",
    },)
    assert "private TODO" not in json.dumps(summaries)


def test_followup_preserves_accepted_paths_after_failed_continuation():
    from types import SimpleNamespace
    from pr_reviewer.specialist_runtime.obligation_assessment import ObligationAssessmentLedger

    paths = tuple(f"backend/file{index}.py" for index in range(24))
    obligation = CoverageObligation(
        "O-backend", "component", "backend", scope=paths, owner_component_id="backend",
    )
    evidence = EvidenceStore()
    record = evidence.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": paths[0]},
        result={"status": "ok", "content": "retained implementation"},
    )
    ledger = ObligationAssessmentLedger(
        session_id="S1", obligations=(obligation,), obligation_ids=(obligation.id,),
    )
    assert ledger.propose(
        target="O1", disposition="unresolved", reason="Four changed consumers remain to inspect.",
        evidence_ids=(record.id,),
        assessed_paths=paths[:20], omitted_paths=paths[20:], evidence=evidence.snapshot(),
        eligible=lambda *_: True,
    ).accepted
    # Continuation is interrupted: no replacement assessment, only retained state.
    state = SimpleNamespace(
        evidence=evidence, obligations=(obligation,), inputs=SimpleNamespace(head_sha="head"),
        assignments={"A1": SimpleNamespace(parent_assignment_id="", id="A1")},
        quarantined_session_ids={"S1"}, preserved_session_ids={"S1"},
        session_result_revisions={("A1", "S1"): 2},
        session_results={("A1", "S1"): SimpleNamespace(checkpoint=SessionCheckpoint(
            session_id="S1", state=SessionState.CHECKPOINT,
            obligation_assessments=ledger.assessments(),
        ))},
    )
    accepted = ReviewController._accepted_checkpoint_assessments(state)
    assert len(accepted) == 1
    assessment = accepted[0][2]
    assert assessment.assessed_paths == paths[:20]
    assert assessment.omitted_paths == paths[20:]
    assert assessment.evidence_ids == (record.id,)
    assert assessment.disposition is ObligationDisposition.UNRESOLVED


def test_finalizer_can_only_select_controller_backed_behavioral_summaries(tmp_path):
    def finalizer(request):
        assert request.context["handoff_summary_candidates"]["what_changed"] == (
            "`src/worker.py` changes runtime implementation behavior.",
        )
        return {
            "what_changed": [
                "`src/worker.py` changes runtime implementation behavior.",
                "`src/invented.py` changes authentication behavior.",
            ],
            "ai_reviewed": [
                "Reviewed runtime implementation behavior in `src/worker.py`.",
                "Reviewed an invented contract in `src/invented.py`.",
            ],
            "review_emphasis_topics": ["failure_recovery"],
        }

    result = _controller(tmp_path, finalizer=finalizer).run(_inputs(tmp_path))

    assert result.handoff.what_changed == (
        result.artifact["change_overview"]["overview"],
    )
    assert result.handoff.ai_reviewed == (
        "Reviewed runtime implementation behavior in `src/worker.py`.",
    )
    assert "invented" not in result.handoff.markdown
    assert result.handoff.human_focus == ("Failure recovery",)


def test_handoff_summarizer_writes_behavioral_review_handoff_from_validated_state(
    tmp_path,
):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "components": [{"id": "worker", "paths": ["src/worker.py"]}],
        },
    )

    def summarizer(request):
        # The recorded wire-role name remains stable for offline replay.
        assert request.role == "finalizer"
        assert request.context["change_overview"]["overview"]
        assert request.context["successful_review_facts"]["covered_obligation_count"]
        assert set(request.context) == {
            "change_overview", "specialist_checkpoint_summaries",
            "successful_review_facts", "prepared_notes", "human_focus_facts",
        }
        assert request.context["human_focus_facts"] == ()
        accepted = request.context["prepared_notes"]["accepted_findings"]
        assert len(accepted) == 1
        assert accepted[0]["claim"] == "A retry can process one delivery twice"
        assert accepted[0]["affected_location"]
        assert "policy" not in request.context
        assert "coverage" not in request.context
        assert "review" not in request.context
        assert "unknowns" not in request.context
        return {
            "ai_reviewed_summary": (
                "The review traced retry handling in `src/worker.py` through the "
                "delivery obligation and its retained implementation evidence."
            ),
            "human_focus": (
                "Recheck failure recovery at the worker boundary, especially behavior "
                "after an ambiguous delivery result."
            ),
        }

    result = _controller(tmp_path, finalizer=summarizer).run(inputs)

    assert result.handoff.what_changed == (
        result.artifact["change_overview"]["overview"],
    )
    assert result.handoff.ai_reviewed == (
        "The review traced retry handling in `src/worker.py` through the delivery "
        "obligation and its retained implementation evidence.",
    )
    assert result.handoff.human_focus == (
        "Recheck failure recovery at the worker boundary, especially behavior "
        "after an ambiguous delivery result.",
    )
    behavioral_summary = " ".join((
        *result.handoff.what_changed,
        *result.handoff.ai_reviewed,
        *result.handoff.human_focus,
    ))
    assert len(re.findall(r"[.!?](?:\s|$)", behavioral_summary)) == 3
    assert "- `src/worker.py` changes runtime implementation behavior." not in (
        result.handoff.markdown
    )
    from scripts.eval_harness import _unsupported_handoff_lines

    assert _unsupported_handoff_lines(result.artifact) == []


def test_handoff_summarizer_uses_full_overview_and_latest_checkpoint_summaries(
    tmp_path,
):
    change_overview = {
        "overview": "Updates worker delivery behavior.",
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds bounded retry orchestration around delivery.",
        }],
        "cross_component_effects": [{
            "components": ["worker", "delivery"],
            "summary": "Retry state now affects the worker delivery contract.",
        }],
        "uncertainties": [],
    }
    observed = {}

    class SummarizedSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            return replace(result, checkpoint=replace(
                result.checkpoint,
                working_summary=(
                    "Traced ambiguous delivery retries through the changed worker."
                ),
                completed_steps=("Compared the retry branch with its consumer.",),
                unknowns=(
                    "External acknowledgement token=super-secret-value remains unresolved.",
                ),
            ))

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return SummarizedSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    def summarizer(request):
        observed.update(request.context)
        return {
            "what_changed_summary": (
                "Worker delivery now uses bounded retry orchestration. "
                "The retry state also participates in the delivery contract."
            ),
            "ai_reviewed_summary": (
                "The review traced ambiguous delivery retries through the changed "
                "worker, compared the retry branch with its consumer, and retained "
                "the resulting implementation evidence for the delivery obligation."
            ),
            "human_focus": (
                "Recheck the unresolved external acknowledgement behavior."
            ),
        }

    inputs = replace(_inputs(tmp_path), topology={
        **_inputs(tmp_path).topology,
        "components": [
            {"id": "worker", "changed_files": ["src/worker.py"]},
            {"id": "delivery", "changed_files": []},
        ],
    })
    result = _controller(
        tmp_path,
        change_summarizer=lambda _request: change_overview,
        session_factory=factory,
        finalizer=summarizer,
    ).run(inputs)

    assert controller_module._json_value(observed["change_overview"]) == (
        controller_module._json_value(change_overview)
    )
    checkpoint_summaries = controller_module._json_value(
        observed["specialist_checkpoint_summaries"]
    )
    assert len(checkpoint_summaries) == 1
    checkpoint_summary = checkpoint_summaries[0]
    assert checkpoint_summary["assignment_id"]
    assert checkpoint_summary["objective"]
    assert checkpoint_summary["working_summary"] == (
        "Traced ambiguous delivery retries through the changed worker."
    )
    assert checkpoint_summary["completed_steps"] == [
        "Compared the retry branch with its consumer.",
    ]
    assert set(checkpoint_summary["covered_subjects"]) == {"worker"}
    assert checkpoint_summary["unresolved_subjects"] == []
    assert checkpoint_summary["unknowns"] == [
        "External acknowledgement [REDACTED] remains unresolved.",
    ]
    assert "proposed_next_actions" not in checkpoint_summary
    assert result.handoff.what_changed == (
        "Worker delivery now uses bounded retry orchestration. "
        "The retry state also participates in the delivery contract.",
    )
    assert len(result.handoff.ai_reviewed[0]) > 160
    assert "### What the AI reviewed" in result.handoff.markdown


def test_handoff_change_summary_may_name_request_changes_behavior(tmp_path):
    def summarizer(_request):
        return {
            "what_changed_summary": (
                "The native publisher changes how request_changes is submitted."
            ),
            "ai_reviewed_summary": "The AI traced the changed publishing branch.",
            "human_focus": (
                "Recheck whether the request_changes verdict still creates the "
                "resulting native review event, including incomplete states and finding locations."
            ),
        }

    result = _controller(tmp_path, finalizer=summarizer).run(_inputs(tmp_path))

    assert result.handoff.what_changed == (
        "The native publisher changes how request_changes is submitted.",
    )
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_summarizer_accepts_generic_component_scope_prose(tmp_path):
    def summarizer(_request):
        return {
            "ai_reviewed_summary": (
                "The AI reviewed the supplied component scope with emphasis on "
                "delivery behavior."
            ),
            "human_focus": (
                "Recheck the reviewed component behavior around ambiguous delivery."
            ),
        }

    result = _controller(tmp_path, finalizer=summarizer).run(_inputs(tmp_path))

    assert result.handoff.ai_reviewed == (
        "The AI reviewed the supplied component scope with emphasis on delivery "
        "behavior.",
    )
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_summarizer_accepts_natural_subsystem_vocabulary(tmp_path):
    def summarizer(_request):
        return {
            "ai_reviewed_summary": (
                "The AI reviewed durable session safety invariants and "
                "tool-secret boundary guards."
            ),
            "human_focus": (
                "Confirm that adversarial tests cover plausible bypasses."
            ),
        }

    result = _controller(tmp_path, finalizer=summarizer).run(_inputs(tmp_path))

    assert result.handoff.ai_reviewed == (
        "The AI reviewed durable session safety invariants and tool-secret "
        "boundary guards.",
    )
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_summarizer_does_not_reject_free_form_path_words(tmp_path):
    result = _controller(
        tmp_path,
        finalizer=lambda _request: {
            "ai_reviewed_summary": (
                "The review followed tool/secret boundaries and the imagined "
                "adapter name without treating this summary as evidence."
            ),
            "human_focus": "Recheck the resulting integration behavior.",
            "referenced_paths": ["src/invented.py"],
            "referenced_component_ids": [],
            "referenced_obligation_ids": [],
        },
    ).run(_inputs(tmp_path))

    assert "tool/secret boundaries" in result.handoff.markdown
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_length_failure_gets_focused_repair(tmp_path):
    requests = []

    def summarizer(request):
        requests.append(request)
        if len(requests) == 1:
            return {"what_changed_summary": "x" * 603,
                    "ai_reviewed_summary": "The AI reviewed worker changes.", "human_focus": ""}
        assert "603" in request.context["semantic_repair"]["reason"]
        return {"what_changed_summary": "The worker retries failed delivery.",
                "ai_reviewed_summary": "The AI reviewed worker changes.", "human_focus": ""}

    result = _controller(tmp_path, finalizer=summarizer).run(_inputs(tmp_path))
    assert len(requests) == 2
    assert "The worker retries failed delivery." in result.handoff.markdown


def test_handoff_preserves_good_fields_when_focus_repair_repeats_claim(tmp_path, monkeypatch):
    from types import SimpleNamespace
    original = ReviewController._apply_handoff_summary_proposal
    claim = "A retry can process one delivery twice"

    def with_claim(self, state, base, proposal, **kwargs):
        state.review = replace(state.review, accepted=(SimpleNamespace(
            claim=claim, user_visible_consequence="",
        ),))
        try:
            return original(self, state, base, proposal, **kwargs)
        finally:
            state.review = replace(state.review, accepted=())

    monkeypatch.setattr(ReviewController, "_apply_handoff_summary_proposal", with_claim)
    proposal = {
        "what_changed_summary": "The worker now retries transient delivery failures.",
        "ai_reviewed_summary": "The review traced worker cancellation and cleanup.",
        "human_focus": claim,
    }
    result = _controller(tmp_path, finalizer=lambda _request: proposal).run(_inputs(tmp_path))
    assert result.handoff.what_changed == (proposal["what_changed_summary"],)
    assert result.handoff.ai_reviewed == (proposal["ai_reviewed_summary"],)
    assert claim not in " ".join(result.handoff.human_focus)
    assert any(e["kind"] == "handoff_summary_field_rejected" for e in result.artifact["events"])


def test_accepted_finding_resolves_only_linked_or_same_test_leads(tmp_path):
    from types import SimpleNamespace
    state = _RunState(
        inputs=_inputs(tmp_path), journal=EventJournal(),
        deadline=RunDeadline(0.0, 90.0, PhaseShares()), evidence=EvidenceStore(),
    )
    record = state.evidence.add_tool_result(
        session_id="s1", tool="read_test_results", arguments={},
        result={"status": "ok", "content": "pkg.SchemaTest::validEntities failed"},
        category="test-result",
    )
    finding = SimpleNamespace(
        candidate_id="root:1", contributor_candidate_ids=("draft:1",),
        affected_file="tests/SchemaTest.java", supporting_evidence_ids=(record.id,),
        confidence_rationale="consequence_support:failing_behavioral_test; test=pkg.SchemaTest::validEntities; observed=missing entity",
    )
    state.review = replace(state.review, accepted=(finding,))
    lead = InvestigationLead(
        lead_id="same-test", summary="SchemaTest::validEntities fails because an entity is missing",
        affected_paths=("tests/SchemaTest.java",), evidence_ids=(record.id,),
        next_action="Inspect the expectation", required_capability="repository",
        origin_session_id="s2", status=InvestigationLeadStatus.BLOCKED,
    )
    state.investigation_leads = {
        "same-test": lead,
        "linked": replace(lead, lead_id="linked", summary="Original candidate", candidate_ids=("draft:1",)),
        "different": replace(lead, lead_id="different", summary="SchemaTest::anotherTest has an unrelated failure"),
        "prefix": replace(lead, lead_id="prefix", summary="SchemaTest::validEntitiesAfterMigration fails"),
        "parameterized": replace(lead, lead_id="parameterized", summary="SchemaTest::validEntities[other] fails"),
        "no-evidence": replace(lead, lead_id="no-evidence", evidence_ids=()),
    }
    _controller(tmp_path)._resolve_reported_leads(state)
    assert state.investigation_leads["same-test"].status is InvestigationLeadStatus.RESOLVED_CANDIDATE
    assert state.investigation_leads["linked"].candidate_ids == ("root:1",)
    assert state.investigation_leads["different"].status is InvestigationLeadStatus.BLOCKED
    assert state.investigation_leads["prefix"].status is InvestigationLeadStatus.BLOCKED
    assert state.investigation_leads["parameterized"].status is InvestigationLeadStatus.BLOCKED
    assert state.investigation_leads["no-evidence"].status is InvestigationLeadStatus.BLOCKED


def test_handoff_summarizer_gets_one_focused_semantic_repair(tmp_path, monkeypatch):
    from types import SimpleNamespace
    requests = []
    original = ReviewController._apply_handoff_summary_proposal

    def with_retained_claim(self, state, base, proposal):
        # This fixture's fake source cannot authorize a real finding. Supply the
        # already-adjudicated claim at the presentation boundary under test.
        state.review = replace(state.review, accepted=(SimpleNamespace(
            claim="A retry can process one delivery twice", user_visible_consequence="",
        ),))
        try:
            return original(self, state, base, proposal)
        finally:
            state.review = replace(state.review, accepted=())

    monkeypatch.setattr(ReviewController, "_apply_handoff_summary_proposal", with_retained_claim)

    def summarizer(request):
        requests.append(request)
        if len(requests) == 1:
            return {
                "ai_reviewed_summary": (
                    "The AI reviewed retry handling: A retry can process one delivery twice."
                ),
                "human_focus": "The blocker at src/worker.py:8 must be fixed.",
            }
        assert request.context["semantic_repair"]["reason"]
        assert request.context["semantic_repair"]["instruction"]
        return {
            "ai_reviewed_summary": (
                "The review traced retry handling through the supplied worker scope."
            ),
            "human_focus": "Recheck ambiguous delivery recovery behavior.",
        }

    result = _controller(tmp_path, finalizer=summarizer).run(_inputs(tmp_path))

    assert len(requests) == 2, result.artifact["events"][-8:]
    assert result.handoff.ai_reviewed == (
        "The review traced retry handling through the supplied worker scope.",
    )
    assert "src/worker.py:8" not in result.handoff.markdown


@pytest.mark.parametrize(
    "proposal",
    (
        {
            "ai_reviewed_summary": "Retry behavior can duplicate delivery.",
            "human_focus": "The blocker at src/worker.py:8 must be fixed.",
            "referenced_paths": ["src/worker.py"],
            "referenced_component_ids": ["worker"],
            "referenced_obligation_ids": [],
        },
    ),
)
def test_handoff_summarizer_rejects_detailed_prose(
    proposal, tmp_path,
):
    result = _controller(
        tmp_path, finalizer=lambda _request: proposal,
    ).run(_inputs(tmp_path))

    assert result.artifact["evaluation_status"] == "complete"
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )
    assert "duplicate delivery" not in result.handoff.markdown


def test_change_overview_rejects_multi_sentence_handoff_summary(tmp_path):
    inputs = _inputs(tmp_path)
    proposal = {
        "overview": (
            "The worker now retries delivery. The action also changes its timeout."
        ),
        "key_changes": [{
            "path": "src/worker.py",
            "component": "worker",
            "summary": "Adds bounded retry orchestration.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }

    with pytest.raises(ValueError, match="one sentence"):
        controller_module._validated_change_overview(proposal, inputs)


def test_change_overview_accepts_missing_optional_arrays(tmp_path):
    validated = controller_module._validated_change_overview(
        {"overview": "Updates worker delivery."},
        _inputs(tmp_path),
    )

    assert validated["overview"] == "Updates worker delivery."
    assert validated["key_changes"] == ()
    assert validated["cross_component_effects"] == ()
    assert validated["uncertainties"] == ()


def test_handoff_summarizer_can_omit_redundant_path_array(tmp_path):
    result = _controller(
        tmp_path,
        finalizer=lambda _request: {
            "ai_reviewed_summary": "The review traced retry handling in `src/worker.py`.",
            "human_focus": "Recheck the worker boundary.",
            "referenced_paths": [],
            "referenced_component_ids": ["worker"],
            "referenced_obligation_ids": [],
        },
    ).run(_inputs(tmp_path))

    assert result.handoff.ai_reviewed == (
        "The review traced retry handling in `src/worker.py`.",
    )
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_summarizer_sanitizes_extra_fields_and_unknown_references(
    tmp_path,
):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "components": [{"id": "worker", "paths": ["src/worker.py"]}],
        },
    )

    result = _controller(
        tmp_path,
        finalizer=lambda request: {
            "ai_reviewed_summary": (
                "The review traced retry handling in `src/worker.py`."
            ),
            "human_focus": "Recheck the worker boundary.",
            "review_markdown": "This unsupported extra field must be ignored.",
        },
    ).run(inputs)

    assert result.handoff.ai_reviewed == (
        "The review traced retry handling in `src/worker.py`.",
    )
    assert result.handoff.human_focus == ("Recheck the worker boundary.",)
    assert "invented" not in result.handoff.markdown
    assert "unsupported extra field" not in result.handoff.markdown
    assert result.publishing_ready is True
    assert not any(
        item["component"] == "handoff_summarizer"
        for item in result.artifact["degradation"]
    )


def test_handoff_summarizer_failure_preserves_concise_coverage_warning(tmp_path):
    result = _controller(
        tmp_path,
        change_summarizer=lambda *_args: (
            _ for _ in ()
        ).throw(RuntimeError("change summary failed")),
        finalizer=lambda *_args: (_ for _ in ()).throw(RuntimeError("summary failed")),
    ).run(_inputs(tmp_path))

    assert result.handoff.what_changed == (
        result.artifact["change_overview"]["overview"],
    )
    assert not re.match(
        r"^\d+ changed paths? across \d+ components?\.$",
        result.artifact["change_overview"]["overview"],
    )
    assert len(result.handoff.what_changed) == 1
    assert len(result.handoff.ai_reviewed) <= 1
    assert result.handoff.coverage_warning is None


def test_finalizer_reuses_one_validated_whole_change_overview(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        changed_files=("src/worker.py", "src/helper.py"),
        topology={
            "changed_files": ["src/worker.py", "src/helper.py"],
            "file_roles": ["implementation"],
            "components": [],
        },
    )

    def finalizer(request):
        return {"what_changed": [request.context[
            "handoff_summary_candidates"
        ]["what_changed"][0]]}

    result = _controller(tmp_path, finalizer=finalizer).run(inputs)

    assert result.handoff.what_changed[0] == (
        result.artifact["change_overview"]["overview"]
    )
    assert result.handoff.what_changed == (
        result.artifact["change_overview"]["overview"],
    )


def test_behavioral_handoff_candidates_prioritize_high_risk_beyond_file_prefix():
    changed_files = tuple(f"src/prefix_{index}.py" for index in range(6)) + (
        "action.yml",
    )
    obligations = (
        CoverageObligation(
            obligation_id="ordinary-prefix",
            origin="topology",
            subject="src/prefix_0.py",
            scope=("src/prefix_0.py",),
            risk_tier="normal",
        ),
        CoverageObligation(
            obligation_id="high-risk-input",
            origin="risk-rule",
            subject="action input compatibility",
            scope=("action.yml",),
            risk_tier="critical",
        ),
    )
    topology = {
        "changed_contract_facts": {
            "action.yml": {
                "action_inputs": ["publish_mode"],
                "symbols": [],
                "workflow_steps": [],
                "change_type": "modifies",
            },
        },
    }

    what_changed, _ai_reviewed = _behavioral_handoff_candidates(
        changed_files=changed_files,
        topology=topology,
        obligations=obligations,
        evidence_records=(),
        reviewed_obligation_ids=(),
    )

    assert what_changed[0] == (
        "`action.yml` modifies the `publish_mode` action input contract."
    )
    assert len(what_changed) <= 5


def test_handoff_prioritizes_material_code_over_plan_documents():
    """Large runtime changes cannot be displaced by docs/workflow paths."""
    changed_files = (
        ".github/workflows/review.yml",
        "docs/plan-a.md",
        "docs/plan-b.md",
        "docs/plan-c.md",
        "docs/plan-d.md",
        "pr_reviewer/specialist_runtime/controller.py",
        "pr_reviewer/specialist_runtime/assignments.py",
        "pr_reviewer/specialist_runtime/adjudication.py",
    )
    topology = {
        "changed_contract_facts": {
            path: {
                "symbols": [],
                "action_inputs": [],
                "workflow_steps": ["Run review"] if path.startswith(".github/") else [],
                "hunk_summaries": ["new lines 1-8: documentation"],
                "change_type": "modifies",
            }
            for path in changed_files
        },
    }
    topology["changed_contract_facts"][
        "pr_reviewer/specialist_runtime/controller.py"
    ].update({
        "symbols": ["_handoff_context"],
        "hunk_summaries": ["new lines 2100-2619: def _handoff_context(self, state, status):"],
    })
    topology["changed_contract_facts"][
        "pr_reviewer/specialist_runtime/assignments.py"
    ].update({
        "symbols": ["build_assignment_brief"],
        "hunk_summaries": ["new lines 300-696: def build_assignment_brief(assignment):"],
    })
    topology["changed_contract_facts"][
        "pr_reviewer/specialist_runtime/adjudication.py"
    ].update({
        "symbols": ["project_review_handoff"],
        "hunk_summaries": ["new lines 1100-1444: def project_review_handoff(context):"],
    })

    what_changed, _ = _behavioral_handoff_candidates(
        changed_files=changed_files,
        topology=topology,
        obligations=(),
        evidence_records=(),
        reviewed_obligation_ids=(),
        allow_role_fallback=True,
    )

    assert [item.split("`", 2)[1] for item in what_changed[:3]] == [
        "pr_reviewer/specialist_runtime/adjudication.py",
        "pr_reviewer/specialist_runtime/assignments.py",
        "pr_reviewer/specialist_runtime/controller.py",
    ]


def test_handoff_file_kind_outranks_security_signals_in_tests_and_docs():
    changed_files = (
        "docs/security/runtime.md",
        "tests/security/test_runtime.py",
        "src/runtime.py",
    )
    topology = {
        "changed_contract_facts": {
            path: {
                "symbols": ["review_runtime"],
                "change_type": "modifies",
            }
            for path in changed_files
        },
    }

    what_changed, _ = _behavioral_handoff_candidates(
        changed_files=changed_files,
        topology=topology,
        obligations=(),
        evidence_records=(),
        reviewed_obligation_ids=(),
        allow_role_fallback=True,
    )

    assert what_changed[0].startswith("`src/runtime.py` ")
    assert what_changed[1].startswith("`tests/security/test_runtime.py` ")
    assert what_changed[2].startswith("`docs/security/runtime.md` ")


def test_ai_reviewed_uses_retained_code_evidence_paths():
    """Reviewed Python components appear when evidence proves inspection."""
    class Evidence:
        source_path = "pr_reviewer/specialist_runtime/controller.py"
        is_usable_for_coverage = True

    topology = {
        "changed_contract_facts": {
            "docs/plan.md": {
                "symbols": [],
                "action_inputs": [],
                "workflow_steps": [],
                "hunk_summaries": ["new lines 1-200: plan"],
                "change_type": "modifies",
            },
            "pr_reviewer/specialist_runtime/controller.py": {
                "symbols": ["_handoff_context"],
                "action_inputs": [],
                "workflow_steps": [],
                "hunk_summaries": [
                    "new lines 2100-2619: def _handoff_context(self, state, status):",
                ],
                "change_type": "modifies",
            },
        },
    }

    _, ai_reviewed = _behavioral_handoff_candidates(
        changed_files=(
            "docs/plan.md",
            "pr_reviewer/specialist_runtime/controller.py",
        ),
        topology=topology,
        obligations=(),
        evidence_records=(Evidence(),),
        reviewed_obligation_ids=(),
        allow_role_fallback=True,
    )

    assert ai_reviewed == (
        "Reviewed the `_handoff_context()` behavior in "
        "`pr_reviewer/specialist_runtime/controller.py`.",
    )


def test_ai_reviewed_ignores_unsuccessful_evidence_paths():
    class FailedEvidence:
        source_path = "pr_reviewer/specialist_runtime/controller.py"
        is_usable_for_coverage = False

    _, ai_reviewed = _behavioral_handoff_candidates(
        changed_files=("pr_reviewer/specialist_runtime/controller.py",),
        topology={
            "changed_contract_facts": {
                "pr_reviewer/specialist_runtime/controller.py": {
                    "symbols": ["_handoff_context"],
                    "change_type": "modifies",
                },
            },
        },
        obligations=(),
        evidence_records=(FailedEvidence(),),
        reviewed_obligation_ids=(),
    )

    assert ai_reviewed == ()


def test_behavioral_handoff_candidates_name_changed_symbols_and_reviewed_contracts():
    obligation = CoverageObligation(
        obligation_id="runtime-validation",
        origin="risk-rule",
        subject="planner validation",
        scope=("pr_reviewer/planner.py",),
        risk_tier="high",
    )
    topology = {
        "changed_contract_facts": {
            "pr_reviewer/planner.py": {
                "symbols": ["validate_assignment_plan"],
                "action_inputs": [],
                "workflow_steps": [],
                "change_type": "modifies",
            },
        },
    }

    what_changed, ai_reviewed = _behavioral_handoff_candidates(
        changed_files=("pr_reviewer/planner.py",),
        topology=topology,
        obligations=(obligation,),
        evidence_records=(),
        reviewed_obligation_ids=("runtime-validation",),
    )

    assert what_changed == (
        "`pr_reviewer/planner.py` modifies `validate_assignment_plan()` behavior.",
    )
    assert ai_reviewed == (
        "Reviewed the `validate_assignment_plan()` behavior in "
        "`pr_reviewer/planner.py` and planner validation contract.",
    )


def test_candidate_retention_failure_is_not_reported_as_clean_zero(tmp_path):
    """Material discarded candidates produce an honest degraded warning/note."""
    class CandidateLossSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            obligation = next(
                item for item in self.obligations
                if item.id == self.assignment.obligation_ids[0]
            )
            collection = next(
                item for item in reversed(self.evidence_store.snapshot().collections)
                if item.session_id == self.session_id
                and item.evidence_id == result.checkpoint.evidence_ids[0]
            )
            self.evidence_store.associate_collection(
                collection.id,
                obligation_id=obligation.id,
                categories=obligation.required_evidence_categories,
            )
            self.candidate_findings = ()
            return replace(
                result,
                checkpoint=replace(
                    result.checkpoint,
                    candidate_finding_ids=(),
                    unknowns=("candidate-retention-unknown",),
                ),
                degraded=True,
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return CandidateLossSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert result.artifact["accepted_candidates"] == ()
    assert "candidate finding retention was incomplete" in (
        result.handoff.coverage_warning or ""
    ).casefold()
    retention_notes = [
        note for note in result.notes
        if note.kind.value == "verification_request"
        and "candidate retention" in note.markdown.casefold()
    ]
    assert len(retention_notes) == 1
    assert retention_notes[0].file == "src/worker.py"
    assert retention_notes[0].severity is None


def test_cross_session_retention_evidence_only_warns_without_anchored_note(tmp_path):
    inputs = _inputs(tmp_path)
    obligation = next(
        item for item in derive_obligations(
            inputs.topology,
            inputs.classification,
            inputs.policy,
        )
        if item.mandatory and item.required_evidence_categories
    )
    seed_store = EvidenceStore()
    record, collection = seed_store.add_tool_result_with_collection(
        session_id="prior-session",
        tool="read_file",
        arguments={
            "path": "src/worker.py",
            "category": obligation.required_evidence_categories[0],
        },
        result={"status": "ok", "content": "def process(): pass"},
        category=obligation.required_evidence_categories[0],
    )
    seed_store.associate_collection(
        collection.id,
        obligation_id=obligation.id,
        categories=obligation.required_evidence_categories,
    )

    class BaselineCandidateLossSession(_SuccessfulSession):
        def explore(self):
            self.candidate_findings = ()
            checkpoint = SessionCheckpoint(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                evidence_ids=(record.id,),
                unknowns=("candidate-retention-unknown",),
            )
            return SessionResult(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                checkpoint=checkpoint,
                budget=BudgetUsage(model_turns=1),
                degraded=True,
            )

        def finalize(self):
            result = self.explore()
            return replace(result, state=SessionState.COMPLETE)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return BaselineCandidateLossSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(
        tmp_path,
        session_factory=factory,
        evidence_seed=EvidenceSeed(
            repository=inputs.repository,
            head_sha=inputs.head_sha,
            snapshot=seed_store.snapshot(),
        ),
    ).run(inputs)

    assert "candidate finding retention was incomplete" in (
        result.handoff.coverage_warning or ""
    ).casefold()
    assert not any(
        "candidate retention" in note.markdown.casefold()
        for note in result.notes
    )


def test_controller_handoff_retains_reviewed_contract_fact_with_authorized_path(tmp_path):
    inputs = replace(
        _inputs(tmp_path),
        topology={
            **_inputs(tmp_path).topology,
            "changed_contract_facts": {
                "src/worker.py": {
                    "symbols": ["process"],
                    "action_inputs": [],
                    "workflow_steps": [],
                    "change_type": "modifies",
                },
            },
        },
    )

    result = _controller(tmp_path).run(inputs)

    assert result.handoff.ai_reviewed == (
        "Reviewed the `process()` behavior in `src/worker.py` "
        "and worker contract.",
    )


def test_behavioral_handoff_candidates_fill_two_safe_fallbacks_for_sparse_patches():
    changed_files = ("docs/guide.md", "src/runtime.py", "src/third.py")
    topology = {
        "changed_contract_facts": {
            "docs/guide.md": {
                "symbols": [],
                "action_inputs": [],
                "workflow_steps": [],
                "change_type": "modifies",
            },
            "src/runtime.py": {
                "symbols": [],
                "action_inputs": [],
                "workflow_steps": [],
                "change_type": "adds",
            },
            "src/third.py": {
                "symbols": [],
                "action_inputs": [],
                "workflow_steps": [],
                "change_type": "removes",
            },
        },
    }

    what_changed, _ = _behavioral_handoff_candidates(
        changed_files=changed_files,
        topology=topology,
        obligations=(),
        evidence_records=(),
        reviewed_obligation_ids=(),
    )

    assert len(what_changed) >= 2
    assert what_changed[:2] == (
        "`src/runtime.py` adds runtime implementation behavior.",
        "`src/third.py` removes runtime implementation behavior.",
    )


def test_re_review_handoff_does_not_claim_prepared_notes_are_open_threads(tmp_path):
    def broken_finalizer(*_args):
        raise RuntimeError("finalizer timed out")

    inputs = replace(
        _inputs(tmp_path),
        pr_metadata={
            "review_cycle": "re-review",
            "previously_resolved_note_fingerprints": ("candidate-delivery",),
        },
    )
    result = _controller(
        tmp_path,
        finalizer=broken_finalizer,
    ).run(inputs)

    assert result.handoff.thread_status == (
        "1 detail review note prepared for publication; "
        "highest proposed finding severity: minor."
    )
    assert "**Prepared detail notes:**" in result.handoff.markdown
    assert "unresolved" not in result.handoff.markdown.casefold()
    assert "open thread" not in result.handoff.markdown.casefold()
    assert "resolved thread" not in result.handoff.markdown.casefold()


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_deadline_stops_exploration_and_preserves_finalization_reserve(tmp_path):
    clock = _Clock()
    sessions_started = []
    finalizer_calls = []

    def summarizer(_request):
        clock.now = 90.0
        return {
            "overview": "Updates worker delivery behavior.",
            "key_changes": [],
            "cross_component_effects": [],
            "uncertainties": [],
        }

    def factory(*args):
        sessions_started.append(True)
        return _factory(*args)

    def finalizer(state):
        finalizer_calls.append(state)
        return _finalizer(state)

    result = _controller(tmp_path,
        change_summarizer=summarizer,
        session_factory=factory,
        finalizer=finalizer,
        clock=clock,
    ).run(_inputs(tmp_path))

    assert sessions_started == []
    assert len(finalizer_calls) == 1
    assert result.artifact["timing"]["finalization_reserve_seconds"] == 10
    assert result.artifact["unknowns"]
    assert "Component: worker" in result.handoff.change_map
    assert result.handoff.specialist_focuses == ()
    assert result.handoff.recipe_focuses == ()
    assert result.handoff.thread_status is None


def test_degraded_handoff_rejects_focus_from_failed_component_assignment(tmp_path):
    def broken_factory(*_args):
        raise RuntimeError("specialist unavailable")

    def finalizer(_request):
        return FinalizerProposal(
            component_ids=("worker",),
            specialist_topics=(ReviewOrientationTopic.SECURITY,),
        )

    result = _controller(
        tmp_path,
        session_factory=broken_factory,
        finalizer=finalizer,
    ).run(_inputs(tmp_path))

    assert result.artifact["evaluation_status"] == "degraded"
    assert result.handoff.specialist_focuses == ()
    assert "Security-sensitive behavior" not in result.handoff.markdown


def test_degraded_handoff_keeps_valid_model_prose_and_focus(
    tmp_path,
):
    def broken_factory(*_args):
        raise RuntimeError("specialist unavailable")

    def finalizer(_request):
        return {
            "ai_reviewed_summary": (
                "The model reviewed retry behavior in `src/worker.py`."
            ),
            "human_focus": "Recheck retry behavior at the worker boundary.",
            "referenced_paths": ["src/worker.py"],
            "referenced_component_ids": [],
            "referenced_obligation_ids": [],
        }

    result = _controller(
        tmp_path,
        session_factory=broken_factory,
        finalizer=finalizer,
    ).run(_inputs(tmp_path))

    assert result.artifact["evaluation_status"] == "degraded"
    assert result.handoff.ai_reviewed == (
        "The model reviewed retry behavior in `src/worker.py`.",
    )
    assert result.handoff.what_changed[0] == (
        result.artifact["change_overview"]["overview"]
    )
    assert all("retry behavior" not in item for item in result.handoff.what_changed)
    assert result.handoff.human_focus == (
        "Recheck retry behavior at the worker boundary.",
    )


def test_spare_followup_capacity_does_not_create_investigations(tmp_path):
    inputs = _inputs(tmp_path)
    recipe = RecipePolicy(
        id="delivery",
        title="Delivery",
        objective="Trace delivery behavior",
        execution="coverage",
        match={"file_roles_any": ("implementation",)},
        expected_evidence=("implementation",),
        priority="high",
    )
    inputs = replace(
        inputs,
        policy=ReviewPolicy.minimal(recipes=(recipe,)),
        config=replace(
            inputs.config,
            max_sessions=1,
            max_followup_sessions=1,
        ),
    )

    def broken_factory(*_args):
        raise RuntimeError("specialist unavailable")

    def prematurely_record_unknown(request):
        state = request.context["negotiation_state"]
        target = next(item for item in state.obligations if item.risk_tier == "high")
        return {"actions": [{
            "kind": "record_unknown",
            "obligation_ids": [target.id],
            "expected_evidence": list(target.required_evidence_categories),
            "estimated_turns": 0,
            "reason": "Stop despite remaining bounded capacity.",
        }]}

    result = _controller(
        tmp_path,
        session_factory=broken_factory,
        negotiator=prematurely_record_unknown,
    ).run(inputs)

    assert not any(
        "-followup-" in item["id"]
        for item in result.artifact["assignments"]
    )


def test_failed_specialist_requests_retain_attempt_budget_without_event_replay(tmp_path):
    class FailedRequestSession:
        def __init__(self, assignment, expected_session_id):
            self.assignment = assignment
            self.session_id = expected_session_id
            self.candidate_findings = ()
            self.budget = BudgetLedger(BudgetLimits(
                model_turns=8, tool_calls=8, recoveries=1,
            ))
            self._events = ()

        @property
        def request_events(self):
            return self._events

        def explore(self):
            self.budget.reserve_model_turn()
            request_id = f"{self.session_id}:model:1"
            self._events = (
                SpecialistRequestEvent(request_id, "started", True, None),
                SpecialistRequestEvent(
                    request_id, "failed", True, None, "provider failed",
                ),
            )
            raise RuntimeError("provider failed")

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, evidence_store, coverage, obligations
        return FailedRequestSession(assignment, expected_session_id)

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))
    totals = result.artifact["budgets"]["totals"]

    assert totals["specialist_model_requests"] == 1
    assert totals["specialist_model_failed"] == 1
    assert totals["model_turns"] == 1
    assert len(result.artifact["budgets"]["sessions"]) == 1
    assert len({
        event["payload"]["request_id"]
        for event in result.artifact["events"]
        if event["kind"] == "specialist_request_started"
    }) == 1


def test_recoverable_provider_history_failure_reuses_same_session_and_budget(
    tmp_path,
):
    factory_calls = []
    recoveries = []

    class RecoverableSession(_SuccessfulSession):
        def __post_init__(self):
            super().__post_init__()
            self.failed_once = False
            self.budget = BudgetLedger(BudgetLimits(8, 8, 1))

        def explore(self):
            if not self.failed_once:
                self.failed_once = True
                self.budget.reserve_model_turn()
                raise RuntimeError("invalid provider history")
            return super().explore()

        def recover(self, reason):
            recoveries.append((self.session_id, reason, id(self)))
            self.budget.record_recovery(reason)
            return SessionResult(
                session_id=self.session_id,
                state=SessionState.EXPLORING,
                checkpoint=SessionCheckpoint(
                    session_id=self.session_id,
                    state=SessionState.EXPLORING,
                ),
                budget=self.budget.snapshot(),
            )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        session = RecoverableSession(
            assignment, evidence_store, tuple(obligations), expected_session_id,
        )
        factory_calls.append((expected_session_id, id(session)))
        return session

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert len(factory_calls) == 1
    assert recoveries == [(
        factory_calls[0][0], "invalid-provider-history", factory_calls[0][1],
    )]
    assert len(result.artifact["sessions"]) == 1
    assert result.artifact["sessions"][0]["session_id"] == factory_calls[0][0]


def test_hanging_specialist_gateway_is_bounded_and_accounted_in_artifact(tmp_path):
    import threading

    release = threading.Event()

    class HangingGateway:
        def complete(self, request):
            del request
            release.wait(2)
            raise AssertionError("late gateway result must not be admitted")

    inputs = replace(
        _inputs(tmp_path),
        config=replace(_inputs(tmp_path).config, model_request_timeout_sec=0.01),
    )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, obligations
        return SpecialistSession(
            session_id=expected_session_id,
            assignment=assignment,
            conversation=Conversation(system="review"),
            gateway=HangingGateway(),
            execute_tool=lambda name, arguments: {},
            evidence_store=evidence_store,
            coverage=coverage,
            budget=BudgetLedger(inputs.config.session_limits),
            lease=lease,
            request_timeout_sec=inputs.config.model_request_timeout_sec,
            max_tokens=128,
        )

    try:
        result = _controller(tmp_path,
            session_factory=factory, clock=time.monotonic,
        ).run(inputs)
        totals = result.artifact["budgets"]["totals"]

        assert totals["specialist_model_requests"] == 1
        assert totals["specialist_model_timed_out"] == 1
        assert totals["model_turns"] == 1
        assert result.publishing_ready is False or result.verdict == "notice"
    finally:
        release.set()
        deadline = time.monotonic() + 1
        while CALLBACK_POOL.in_flight and time.monotonic() < deadline:
            time.sleep(0.005)


def test_phase_cutoff_freezes_in_flight_request_once_before_late_completion(tmp_path):
    import threading

    gateway_entered = threading.Event()
    release = threading.Event()
    clock = _Clock()
    clock.now = time.monotonic()

    class BarrierGateway:
        def complete(self, request):
            del request
            gateway_entered.set()
            release.wait(2)
            text = json.dumps({
                "inspected": [],
                "unresolved": ["OB-code"],
                "hypotheses": [],
                "candidate_finding_ids": [],
                "invariants_evaluated": [],
                "unknowns": ["OB-code"],
            })
            return ModelTurnResult(
                response={}, tool_calls=(), text=text, text_source="content",
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2},
                request_diagnostics={},
            )

    class BarrierCutoffScheduler(SessionScheduler):
        def __init__(self, **kwargs):
            original_sink = kwargs.get("event_sink")
            self._test_deadline = kwargs["deadline"]
            self._test_phase = RunPhase.INITIAL

            def sink(kind, payload):
                if kind == "session_queued":
                    assert gateway_entered.wait(1)
                    clock.now = self._test_deadline.cutoff_for(self._test_phase)
                if original_sink is not None:
                    original_sink(kind, payload)

            kwargs["event_sink"] = sink
            super().__init__(**kwargs)

        def run_wave(self, assignments, phase):
            self._test_phase = RunPhase(phase)
            if self._test_phase is RunPhase.FOLLOWUP:
                clock.now = self._test_deadline.cutoff_for(RunPhase.FOLLOWUP)
            return super().run_wave(assignments, phase)

    inputs = replace(
        _inputs(tmp_path),
        config=replace(
            _inputs(tmp_path).config,
            review_deadline_sec=100,
            model_request_timeout_sec=30,
        ),
    )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, obligations
        return SpecialistSession(
            session_id=expected_session_id,
            assignment=assignment,
            conversation=Conversation(system="review"),
            gateway=BarrierGateway(),
            execute_tool=lambda name, arguments: {},
            evidence_store=evidence_store,
            coverage=coverage,
            budget=BudgetLedger(inputs.config.session_limits),
            lease=lease,
            request_timeout_sec=inputs.config.model_request_timeout_sec,
            max_tokens=128,
        )

    try:
        result = _controller(
            tmp_path,
            session_factory=factory,
            scheduler_type=BarrierCutoffScheduler,
            clock=clock,
        ).run(inputs)
        attempts = result.artifact["budgets"]["request_attempts"]
        assert attempts, (
            json.dumps(result.artifact["budgets"], sort_keys=True),
            json.dumps(result.artifact["degradation"], sort_keys=True),
            tuple(event["kind"] for event in result.artifact["events"]),
        )
        request_id = attempts[0]["request_id"]
        request_events = tuple(
            event for event in result.artifact["events"]
            if event["payload"].get("request_id") == request_id
        )
        gateway_events = tuple(
            event for event in result.artifact["events"]
            if event["payload"].get("gateway_request_id") == request_id
        )
        frozen_artifact = json.dumps(result.artifact, sort_keys=True)

        assert len(attempts) == 3
        assert attempts[0]["status"] == "timed_out_at_phase_cutoff"
        assert attempts[0]["in_flight"] is True
        assert attempts[1]["status"] == "completed"
        assert attempts[1]["purpose"] == "checkpoint"
        assert attempts[2]["purpose"] == "stop-obligation-dispositions"
        assert tuple(event["kind"] for event in request_events) == (
            "specialist_request_started",
            "specialist_request_timed_out_at_phase_cutoff",
            "specialist_request_completed",
        )
        assert tuple(event["kind"] for event in gateway_events) == (
            "llm_request_started",
            "llm_request_timed_out_at_phase_cutoff",
        )
        for event in (request_events[0], gateway_events[0]):
            assert event["payload"]["admission_tokens"] == attempts[0][
                "admission_tokens"
            ]
            assert event["payload"]["admission_source"] == attempts[0][
                "admission_source"
            ]
        for event in (request_events[1], gateway_events[-1]):
            assert event["payload"]["actual_prompt_tokens"] == 0
            assert event["payload"]["actual_completion_tokens"] == 0
        assert result.artifact["budgets"]["totals"]["model_turns"] == 3
        assert result.artifact["budgets"]["totals"]["specialist_model_cutoff"] == 1
        assert any(
            event["kind"] == "session_in_flight"
            for event in result.artifact["events"]
        )

        release.set()
        deadline = time.monotonic() + 1
        while CALLBACK_POOL.in_flight and time.monotonic() < deadline:
            time.sleep(0.005)
        assert json.dumps(result.artifact, sort_keys=True) == frozen_artifact
    finally:
        release.set()


def test_exhausted_schema_repair_cannot_inflate_artifact_model_turns(tmp_path):
    class FinalizationGateway:
        def __init__(self):
            self.requests = []

        def complete(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                text = json.dumps({
                    "inspected": [],
                    "unresolved": ["OB-code"],
                    "hypotheses": [],
                    "candidate_finding_ids": [],
                    "invariants_evaluated": [],
                    "unknowns": ["OB-code"],
                })
            else:
                text = "invalid-final-json"
            return ModelTurnResult(
                response={"timings": {"prompt_n": 1, "prompt_ms": 10}},
                tool_calls=(), text=text, text_source="content",
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2,
                       "prompt_tokens_details": {"cached_tokens": 2}},
                request_diagnostics={},
            )

    gateway = FinalizationGateway()
    inputs = replace(
        _inputs(tmp_path),
        config=replace(
            _inputs(tmp_path).config,
            max_followup_sessions=0,
            session_limits=BudgetLimits(
                model_turns=2, tool_calls=8, recoveries=1,
            ),
        ),
    )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, obligations
        return SpecialistSession(
            session_id=expected_session_id,
            assignment=assignment,
            conversation=Conversation(system="review"),
            gateway=gateway,
            execute_tool=lambda name, arguments: {},
            evidence_store=evidence_store,
            coverage=coverage,
            budget=BudgetLedger(inputs.config.session_limits),
            lease=lease,
            request_timeout_sec=inputs.config.model_request_timeout_sec,
            max_tokens=128,
        )

    def record_unknowns(request):
        negotiation_state = request.context["negotiation_state"]
        obligations = tuple(
            item for item in negotiation_state.obligations if item.mandatory
        )
        return {"actions": [{
            "kind": "record_unknown",
            "obligation_ids": [item.id for item in obligations],
            "expected_evidence": sorted({
                category
                for item in obligations
                for category in item.required_evidence_categories
            }),
            "estimated_turns": 0,
            "reason": "retain unresolved coverage for finalization",
        }]}

    result = _controller(
        tmp_path,
        session_factory=factory,
        negotiator=record_unknowns,
        clock=time.monotonic,
    ).run(inputs)
    session_budgets = result.artifact["budgets"]["sessions"]
    attempts = result.artifact["budgets"]["request_attempts"]

    assert len(gateway.requests) == 2, result.artifact["degradation"]
    assert len(attempts) == 2
    assert attempts[1]["purpose"] == "stop-obligation-dispositions"
    assert attempts[0]["cached_prompt_tokens"] == 2
    assert attempts[0]["measured_prompt_tokens"] == 3
    assert attempts[0]["prefill_tokens"] == 1
    assert attempts[0]["prefill_ms"] == 10
    assert attempts[0]["generation_ms"] is None
    assert all(item["status"] == "completed" for item in attempts)
    request_id = attempts[0]["request_id"]
    request_events = tuple(
        event for event in result.artifact["events"]
        if event["payload"].get("request_id") == request_id
        and event["kind"].startswith("specialist_request_")
    )
    gateway_events = tuple(
        event for event in result.artifact["events"]
        if event["payload"].get("gateway_request_id") == request_id
    )
    assert tuple(event["kind"] for event in request_events) == (
        "specialist_request_started",
        "specialist_request_completed",
    )
    assert tuple(event["kind"] for event in gateway_events) == (
        "llm_request_started",
        "llm_request_completed",
    )
    for event in (request_events[0], gateway_events[0]):
        assert event["payload"]["admission_tokens"] == attempts[0][
            "admission_tokens"
        ]
        assert event["payload"]["admission_source"] == attempts[0][
            "admission_source"
        ]
    for event in (request_events[-1], gateway_events[-1]):
        assert event["payload"]["actual_prompt_tokens"] == 3
        assert event["payload"]["actual_completion_tokens"] == 2
        assert all(
            value is None or isinstance(value, (bool, int, float, str))
            for value in event["payload"].values()
        )
    assert max(item["model_turns"] for item in session_budgets.values()) == 2
    assert all(
        item["model_turns"] <= inputs.config.session_limits.model_turns
        for item in session_budgets.values()
    )
    assert result.artifact["budgets"]["totals"]["model_turns"] == 2
    assert result.artifact["budgets"]["totals"]["model_turns"] <= (
        len(session_budgets) * inputs.config.session_limits.model_turns
    )


def test_finalization_does_not_process_model_candidate_references(
    tmp_path,
):
    class DanglingFinalGateway:
        def __init__(self):
            self.requests = []

        def complete(self, request):
            self.requests.append(request)
            request_number = len(self.requests)
            if request_number == 1:
                call = {
                    "id": "read-worker",
                    "name": "read_file",
                    "arguments": json.dumps({"path": "src/worker.py"}),
                }
                return ModelTurnResult(
                    response={}, tool_calls=(call,), text="", text_source="none",
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 3, "completion_tokens": 2},
                    request_diagnostics={},
                )
            if request_number == 2:
                text = json.dumps({
                    "inspected": ["src/worker.py"],
                    "unresolved": [],
                    "hypotheses": [],
                    "candidate_finding_ids": [],
                    "invariants_evaluated": [],
                    "unknowns": [],
                })
            else:
                text = json.dumps({"obligation_updates": [], "candidate_finding_ids": ["unknown"]})
            return ModelTurnResult(
                response={}, tool_calls=(), text=text, text_source="content",
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2},
                request_diagnostics={},
            )

    gateway = DanglingFinalGateway()
    inputs = replace(
        _inputs(tmp_path),
        config=replace(
            _inputs(tmp_path).config,
            session_limits=BudgetLimits(
                model_turns=4, tool_calls=8, recoveries=1,
            ),
        ),
    )

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, obligations
        return SpecialistSession(
            session_id=expected_session_id,
            assignment=assignment,
            conversation=Conversation(system="review"),
            gateway=gateway,
            execute_tool=lambda name, arguments: {
                "tool": name,
                "status": "ok",
                "result": {"content": "def process(): pass"},
            },
            evidence_store=evidence_store,
            coverage=coverage,
            budget=BudgetLedger(inputs.config.session_limits),
            lease=lease,
            request_timeout_sec=inputs.config.model_request_timeout_sec,
            max_tokens=128,
            clock=lambda: 0.0,
        )

    result = _controller(tmp_path, session_factory=factory).run(inputs)

    assert len(gateway.requests) == 3
    assert result.artifact["sessions"][0]["degraded"] is False
    assert any(
        event["kind"] == "specialist_finalized"
        and event["payload"]["source"] == "checkpoint-finalization"
        for event in result.artifact["events"]
    )


def test_artifact_write_failure_preserves_prior_file_and_valid_result(tmp_path):
    artifact_path = tmp_path / "specialist-review-artifact.json"
    artifact_path.write_text('{"prior":true}\n', encoding="utf-8")

    def broken_writer(path, artifact):
        del path, artifact
        raise OSError("disk full token=very-secret-value")

    result = _controller(tmp_path, artifact_writer=broken_writer).run(_inputs(tmp_path))

    assert artifact_path.read_text(encoding="utf-8") == '{"prior":true}\n'
    assert result.artifact["artifact_write"]["status"] == "failed"
    assert result.artifact_write_error
    assert "very-secret-value" not in result.artifact_write_error
    assert json.dumps(result.artifact)
    assert result.events[-1].kind == "artifact_write_failed"


def test_event_journal_bounds_redacts_and_survives_observer_failure():
    def broken_sink(event):
        del event
        raise RuntimeError("observer failed")

    journal = EventJournal(broken_sink)
    event = journal.emit("component_failed", {
        "error": "token=very-secret-value " + "x" * 2000,
    })

    assert "very-secret-value" not in event.payload["error"]
    assert len(event.payload["error"]) <= 1000
    assert journal.snapshot() == (event,)
    assert journal.external_errors() == ("RuntimeError: observer failed",)


@dataclass
class _ParallelSession:
    assignment: object
    evidence_store: object
    obligation: CoverageObligation
    delay: float

    def __post_init__(self):
        self.session_id = self.assignment.id
        self.candidate_findings = ()

    def explore(self):
        time.sleep(self.delay)
        record = self.evidence_store.add_tool_result(
            session_id=self.session_id,
            tool="read_file",
            arguments={"path": self.obligation.scope[0]},
            result={"status": "ok", "content": self.assignment.id},
            category="implementation",
        )
        checkpoint = SessionCheckpoint(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            evidence_ids=(record.id,),
        )
        return SessionResult(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            checkpoint=checkpoint,
            budget=BudgetUsage(model_turns=1, tool_calls=1),
        )

    def finalize(self):
        return replace(self.explore(), state=SessionState.COMPLETE)


def test_semantic_artifact_is_stable_across_completion_order_and_clock_origin(tmp_path):
    obligations = (
        CoverageObligation(
            obligation_id="OB-a", origin="test", subject="a",
            required_evidence_categories=("implementation",), scope=("src/a.py",),
        ),
        CoverageObligation(
            obligation_id="OB-b", origin="test", subject="b",
            required_evidence_categories=("implementation",), scope=("src/b.py",),
        ),
    )

    def deriver(*args):
        del args
        return obligations

    def run(directory, delays, clock_origin):
        directory.mkdir(parents=True, exist_ok=True)
        by_id = {item.id: item for item in obligations}

        def factory(assignment, lease, snapshot, evidence_store, coverage, items):
            del lease, snapshot, coverage, items
            obligation = by_id[assignment.obligation_ids[0]]
            return _ParallelSession(
                assignment, evidence_store, obligation, delays[assignment.id],
            )

        inputs = replace(
            _inputs(directory),
            topology={
                "changed_files": ["src/a.py", "src/b.py"],
                "components": [], "file_roles": ["implementation"],
            },
            changed_files=("src/a.py", "src/b.py"),
            policy=ReviewPolicy.minimal(),
            config=replace(_inputs(directory).config, concurrency=2),
        )
        return ReviewController(
            session_factory=factory,
            critic=lambda request: {"decisions": []},
            finalizer=_finalizer,
            clock=lambda: clock_origin,
            obligation_deriver=deriver,
            artifact_output_root=tmp_path,
        ).run(inputs).artifact

    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first = run(first_dir, {"session-a": 0.02, "session-b": 0.0}, 0.0)
    second = run(second_dir, {"session-a": 0.0, "session-b": 0.02}, 1000.0)

    assert first == second


def test_controller_retains_and_emits_typed_source_access_requests(tmp_path):
    inputs = _inputs(tmp_path)
    obligation = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )[0]
    request = SourceAccessRequest(
        host="docs.example.com",
        candidate_url="https://docs.example.com/runtime",
        obligation_id=obligation.id,
        purpose="Verify the external runtime contract",
        authority_reason="The current source policy does not allow this host.",
    )

    result = _controller(tmp_path, ).run(replace(
        inputs, source_access_requests=(request,),
    ))

    assert result.artifact["source_access_requests"][0]["host"] == "docs.example.com"
    assert any(event.kind == "source_access_request" for event in result.events)
    assert result.handoff.thread_status == (
        "1 detail review note prepared for publication; "
        "highest proposed finding severity: minor."
    )


@pytest.mark.parametrize("host,path", [
    ("raw.githubusercontent.com", "/microsoft/playwright/main/README.md"),
    ("api.github.com", "/repos/microsoft/playwright/contents/README.md"),
    ("github.com", "/microsoft/playwright/blob/main/README.md"),
])
def test_authorized_repository_web_denial_is_not_a_permission_request(tmp_path, host, path):
    inputs = _inputs(tmp_path)
    obligation = derive_obligations(inputs.topology, inputs.classification, inputs.policy)[0]
    request = SourceAccessRequest(host=host, candidate_url="https://" + host + path,
        obligation_id=obligation.id, purpose="Inspect the library contract.",
        authority_reason="Web host not allowed; use repository tools.")
    result = _controller(tmp_path).run(replace(inputs, source_access_requests=(request,),
        adapter_configuration={"allowed_github_repositories": ("Microsoft/Playwright",)}))
    assert result.artifact["source_access_requests"]  # Preserve the actual denied attempt.
    assert not any(note.kind is ReviewNoteKind.SOURCE_ACCESS_REQUEST for note in result.notes)
    assert result.artifact["publishing"]["required_note_count"] == len(result.notes)
    assert result.handoff.access_request_count == 0


def test_controller_retains_repository_access_request_in_artifact_and_event(tmp_path):
    inputs = _inputs(tmp_path)
    obligation = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )[0]
    request = repository_access_request(
        "repos/125m125/pr-reviewer-action/commits/" + "a" * 40,
        obligation.id,
        "Verify the changed action pin.",
        "Inspect the dependency.",
        "Repo not allowed: 125m125/pr-reviewer-action",
    )

    result = _controller(tmp_path).run(replace(
        inputs, source_access_requests=(request,),
    ))

    projected = result.artifact["source_access_requests"][0]
    assert projected["kind"] == "repository_access_request"
    assert projected["repository"] == "125m125/pr-reviewer-action"
    assert any(event.kind == "source_access_request" for event in result.events)


def test_consolidated_repository_requests_count_as_one_required_note(tmp_path):
    inputs = _inputs(tmp_path)
    obligations = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )
    endpoint = "repos/125m125/pr-reviewer-action/commits/" + "a" * 40
    requests = tuple(
        repository_access_request(
            endpoint, obligation.id, "Verify the changed action pin.",
            f"Inspect {obligation.subject}.",
            "Repo not allowed: 125m125/pr-reviewer-action",
        )
        for obligation in obligations[:2]
    )

    result = _controller(tmp_path).run(replace(
        inputs, source_access_requests=requests,
    ))

    source_notes = [
        note for note in result.notes
        if note.kind is ReviewNoteKind.SOURCE_ACCESS_REQUEST
    ]
    assert len(source_notes) == 1
    assert result.artifact["publishing"]["required_note_count"] == len(
        result.notes
    )
    assert result.publishing_ready is True


def test_repository_request_identity_ignores_optional_model_context(tmp_path):
    inputs = _inputs(tmp_path)
    obligation = derive_obligations(
        inputs.topology, inputs.classification, inputs.policy,
    )[0]
    request = repository_access_request(
        "repos/125m125/pr-reviewer-action/commits/" + "a" * 40,
        obligation.id, "Verify the changed action pin.", "First context.",
        "Repo not allowed: 125m125/pr-reviewer-action",
    )

    result = _controller(tmp_path).run(replace(
        inputs,
        source_access_requests=(
            request, replace(request, model_purpose="Different context."),
        ),
    ))

    assert len(result.artifact["source_access_requests"]) == 1


def test_unexpected_controller_failure_returns_notice_without_fabricated_blocker(tmp_path):
    def broken_deriver(*args):
        del args
        raise RuntimeError("topology unavailable")

    result = ReviewController(
        planner=_planner_role,
        session_factory=_factory,
        critic=lambda request: {"decisions": []},
        finalizer=_finalizer,
        clock=lambda: 0.0,
        obligation_deriver=broken_deriver,
        artifact_output_root=tmp_path,
    ).run(_inputs(tmp_path))

    assert result.verdict == "notice"
    assert result.publishing_ready is False
    assert "Approve" not in result.handoff.markdown
    assert result.artifact["accepted_candidates"] == ()
    assert result.artifact["verdict"]["blocking_finding_ids"] == ()


def test_slow_keyboard_interrupt_event_observer_never_blocks_or_escapes():
    calls = []

    def observer(event):
        calls.append(event.sequence)
        time.sleep(0.2)
        raise KeyboardInterrupt("observer interrupt")

    journal = EventJournal(observer, observer_timeout_sec=0.01)
    started = time.monotonic()
    event = journal.emit("phase_changed", {"phase": "planning"})
    elapsed = time.monotonic() - started

    assert event.sequence == 1
    assert elapsed < 0.1
    time.sleep(0.25)
    assert calls == [1]
    assert "KeyboardInterrupt" in journal.external_errors()[0]


@dataclass
class _LateSession:
    assignment: object
    evidence_store: object
    expected_session_id: str
    started: object
    release: object
    finalized: object

    def __post_init__(self):
        self.session_id = self.expected_session_id
        self.candidate_findings = ()

    def explore(self):
        self.started.set()
        self.release.wait(2)
        record = self.evidence_store.add_tool_result(
            session_id=self.session_id,
            tool="read_file",
            arguments={"path": "src/worker.py"},
            result={"status": "ok", "content": "late evidence"},
            category="implementation",
        )
        return SessionResult(
            session_id=self.session_id,
            state=SessionState.CHECKPOINT,
            checkpoint=SessionCheckpoint(
                session_id=self.session_id,
                state=SessionState.CHECKPOINT,
                evidence_ids=(record.id,),
            ),
            budget=BudgetUsage(model_turns=1, tool_calls=1),
        )

    def finalize(self):
        self.finalized.set()
        raise AssertionError("an in-flight exploring session must not be finalized")


def test_in_flight_worker_is_isolated_and_never_finalized_after_wave_return(tmp_path):
    import threading

    started = threading.Event()
    release = threading.Event()
    finalized = threading.Event()

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage, obligations
        return _LateSession(
            assignment, evidence_store, expected_session_id,
            started, release, finalized,
        )

    inputs = replace(
        _inputs(tmp_path),
        config=replace(
            _inputs(tmp_path).config,
            review_deadline_sec=10,
            model_request_timeout_sec=1,
            phase_shares=PhaseShares(
                planning=0, initial=1, followup=98, finalization=1,
            ),
            max_followup_sessions=0,
        ),
    )
    result = _controller(tmp_path,
        session_factory=factory, clock=time.monotonic,
    ).run(inputs)
    assert started.is_set(), result.artifact["degradation"]
    before = json.dumps(result.artifact, sort_keys=True)
    release.set()
    time.sleep(0.05)

    assert finalized.is_set() is False
    assert json.dumps(result.artifact, sort_keys=True) == before
    assert result.artifact["evidence"] == ()
    assert result.artifact["sessions"] == ()


def test_factory_session_identity_mismatch_fails_closed_without_ghost_state(tmp_path):
    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        session = _SuccessfulSession(
            assignment, evidence_store, obligations, expected_session_id,
        )
        session.session_id = expected_session_id + "-forged"
        return session

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))

    assert result.artifact["sessions"] == ()
    assert result.artifact["evidence"] == ()
    assert any(
        "session identity" in item["reason"]
        for item in result.artifact["degradation"]
    )


def test_session_cannot_forge_evidence_collector_identity(tmp_path):
    class ForgedEvidenceSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            forged = self.evidence_store.add_tool_result(
                session_id="session:someone-else",
                tool="read_file",
                arguments={"path": "src/forged.py"},
                result={"status": "ok", "content": "forged"},
                category="implementation",
            )
            return replace(result, checkpoint=replace(
                result.checkpoint,
                evidence_ids=(*result.checkpoint.evidence_ids, forged.id),
            ))

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return ForgedEvidenceSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path,
        session_factory=factory,
    ).run(replace(
        _inputs(tmp_path),
        config=replace(_inputs(tmp_path).config, max_followup_sessions=0),
    ))

    assert result.artifact["sessions"] == ()
    assert result.artifact["evidence"] == ()
    assert any(
        "collector identity" in item["reason"]
        for item in result.artifact["degradation"]
    )


def test_resume_replaces_initial_lease_with_actual_followup_lease(tmp_path):
    leases = []

    class LeasedResume(_ResumeSession):
        def update_lease(self, lease):
            self.lease = lease
            leases.append(lease)

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, coverage
        session = LeasedResume(
            assignment, evidence_store, obligations, expected_session_id,
        )
        session.lease = lease
        leases.append(lease)
        return session

    result = _controller(tmp_path,
        session_factory=factory,
        negotiator=lambda state: (_ for _ in ()).throw(RuntimeError("fallback")),
    ).run(_inputs(tmp_path))

    assert result.artifact["recipes"]["delivery"]["status"] == "covered"
    assert [lease.phase.value for lease in leases[:2]] == ["initial", "followup"]
    assert leases[1].deadline_at > leases[0].deadline_at


def test_artifact_is_schema_v2_strict_json_with_matching_reference(tmp_path):
    result = _controller(tmp_path, ).run(_inputs(tmp_path))

    assert result.artifact["schema_version"] == 2
    reference = next(
        event for event in result.events if event.kind == "artifact_reference"
    )
    assert reference.payload["artifact_id"] == result.artifact["artifact_id"]
    json.dumps(result.artifact, allow_nan=False)


def test_artifact_projection_omits_private_checkpoint_working_state(tmp_path):
    class PrivateCheckpointSession(_SuccessfulSession):
        def explore(self):
            result = super().explore()
            return replace(result, checkpoint=replace(
                result.checkpoint,
                hypotheses=("token=private-hypothesis",),
                unknowns=("password=private-unknown",),
            ))

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del lease, snapshot, coverage
        return PrivateCheckpointSession(
            assignment, evidence_store, obligations, expected_session_id,
        )

    result = _controller(tmp_path, session_factory=factory).run(_inputs(tmp_path))
    encoded = json.dumps(result.artifact, sort_keys=True)

    assert "private-hypothesis" not in encoded
    assert "private-unknown" not in encoded
    assert "private-action" not in encoded
    assert set(result.artifact["sessions"][0]["checkpoint"]) == {
        "candidate_finding_ids", "evidence_ids", "imported_evidence_ids",
        "obligation_assessments", "obligation_statuses", "session_id", "state",
    }


def test_finalizer_cannot_override_controller_owned_handoff_facts(tmp_path):
    def malicious_finalizer(state):
        del state
        return ReviewHandoffContext(
            recommendation="approve",
            status="complete",
            component_ids=("invented",),
            recipe_ids=("invented",),
            unresolved_thread_count=999,
            material_coverage_limited=False,
        )

    result = _controller(tmp_path, finalizer=malicious_finalizer).run(
        _inputs(tmp_path)
    )

    assert "invented" not in result.handoff.markdown
    assert result.artifact["evaluation_status"] == "complete"
    assert result.handoff.coverage_warning is None


def test_finalizer_proposal_selects_only_authorized_orientation(tmp_path):
    def finalizer(request):
        assert "pr_metadata" not in request.context
        assert "policy" not in request.context
        assert request.context["change_overview"]["overview"]
        assert request.context["successful_review_facts"]["component_ids"] == (
            "worker",
        )
        return FinalizerProposal(
            component_ids=("worker", "invented"),
            recipe_ids=("delivery", "invented"),
            review_emphasis_topics=(
                ReviewOrientationTopic.FAILURE_RECOVERY,
                ReviewOrientationTopic.SECURITY,
            ),
            recommendation="approve",
        )

    result = _controller(tmp_path, finalizer=finalizer).run(_inputs(tmp_path))

    assert result.artifact["change_overview"]["overview"] in result.handoff.markdown
    assert "invented" not in result.handoff.markdown
    assert "Failure recovery" in result.handoff.markdown
    assert "Security" not in result.handoff.markdown
    assert result.handoff.recommendation in {
        "Approve", "Request changes", "No blocking findings identified",
    }
    assert result.handoff.review_emphasis == ("Failure recovery",)
    assert result.artifact["handoff"]["status"] == "AI review complete"
    assert result.artifact["handoff"]["recipe_focuses"] == (
        "Repository recipe: delivery",
    )
    event = next(
        item for item in result.artifact["events"]
        if item["kind"] == "finalizer_proposal_applied"
    )
    assert event["payload"]["coverage_boundary_topics"] == ()
    assert event["payload"]["review_emphasis_topics"] == ("failure_recovery",)


def test_finalizer_filters_invalid_topics_without_discarding_valid_selection(
    tmp_path,
):
    def finalizer(_request):
        return {
            "component_ids": ["worker"],
            "recipe_ids": ["delivery"],
            "change_topics": "wrong-container",
            "review_emphasis_topics": [
                "failure_recovery",
                "invented-private-topic",
                "FAILURE_RECOVERY",
            ],
        }

    result = _controller(tmp_path, finalizer=finalizer).run(_inputs(tmp_path))

    assert result.handoff.review_emphasis == ("Failure recovery",)
    assert result.artifact["change_overview"]["overview"] in result.handoff.markdown
    assert "invented-private-topic" not in result.handoff.markdown
    assert not any(
        item["component"] == "finalizer"
        for item in result.artifact["degradation"]
    )


def test_repository_publishing_policy_prevents_caller_broadening(tmp_path):
    policy = replace(_policy(), publishing={
        "allowed_modes": ("comment",),
        "allow_approve": False,
    })
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        policy=policy,
        publishing_mode="review_verdict",
        allow_approve=True,
    ))

    assert result.artifact["publishing"]["mode"] == "comment"
    assert result.artifact["publishing"]["allow_approve"] is False
    assert result.verdict == "notice"
    assert result.notes == ()


def test_missing_repository_publishing_policy_never_grants_approval(tmp_path):
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        policy=replace(_policy(), publishing={}),
        publishing_mode="review_verdict",
        allow_approve=True,
    ))

    assert result.artifact["publishing"]["allow_approve"] is False
    assert result.verdict == "notice"


def test_repository_publishing_mode_without_allow_flag_never_grants_approval(tmp_path):
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        policy=replace(
            _policy(), publishing={"allowed_modes": ("review_verdict",)},
        ),
        publishing_mode="review_verdict",
        allow_approve=True,
    ))

    assert result.artifact["publishing"]["allow_approve"] is False
    assert result.verdict == "notice"


def test_caller_can_narrow_repository_publishing_policy(tmp_path):
    policy = replace(_policy(), publishing={
        "allowed_modes": ("review_verdict",),
        "allow_approve": True,
    })
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        policy=policy,
        publishing_mode="review_comment",
        allow_approve=True,
    ))

    assert result.artifact["publishing"]["mode"] == "review_comment"
    assert result.artifact["publishing"]["allow_approve"] is True
    assert result.verdict == "approve"


def test_detailed_publishing_is_not_ready_when_a_required_note_is_unauthorized(tmp_path):
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        verification_requests=({"kind": "invalid"},),
    ))

    assert result.artifact["publishing"]["required_note_count"] > len(result.notes)
    assert result.publishing_ready is False
    publish_phase = next(
        item for item in result.artifact["phases"]
        if item["phase"] == "publish_ready"
    )
    assert publish_phase["status"] == "degraded"


def test_comment_mode_is_ready_without_detailed_notes(tmp_path):
    policy = replace(_policy(), publishing={
        "allowed_modes": ("comment",), "allow_approve": False,
    })
    result = _controller(tmp_path, ).run(replace(
        _inputs(tmp_path),
        policy=policy,
        publishing_mode="comment",
        verification_requests=({"kind": "invalid"},),
    ))

    assert result.notes == ()
    assert result.publishing_ready is True


def test_documented_allowed_modes_intersects_with_caller_mode(tmp_path):
    policy = replace(_policy(), publishing={
        "allowed_modes": ("review_comment",),
        "allow_approve": False,
    })

    broadened = _controller(tmp_path).run(replace(
        _inputs(tmp_path),
        policy=policy,
        publishing_mode="review_verdict",
        allow_approve=True,
    ))
    narrowed = _controller(tmp_path).run(replace(
        _inputs(tmp_path),
        policy=policy,
        publishing_mode="comment",
        allow_approve=True,
    ))

    assert broadened.artifact["publishing"]["mode"] == "review_comment"
    assert broadened.artifact["publishing"]["allow_approve"] is False
    assert narrowed.artifact["publishing"]["mode"] == "comment"


def test_output_path_must_be_beneath_controller_owned_root(tmp_path):
    outside = tmp_path.parent / "must-not-overwrite.json"
    outside.write_text('{"owner":"user"}\n', encoding="utf-8")
    inputs = replace(_inputs(tmp_path), artifact_path=outside)

    result = _controller(tmp_path, ).run(inputs)

    assert outside.read_text(encoding="utf-8") == '{"owner":"user"}\n'
    assert result.artifact_path is None
    assert result.artifact_write_error
    assert result.publishing_ready is False


def test_event_journal_redacts_sensitive_key_variants_and_nonfinite_numbers():
    class Hostile:
        def __str__(self):
            raise KeyboardInterrupt("must not escape")

    event = EventJournal().emit("hostile", {
        "access-token": "value-a",
        "client_secret_value": "value-b",
        "AUTHORIZATION_HEADER": "value-c",
        "clientSecret": "value-d",
        "githubToken": "value-e",
        "nan": math.nan,
        "positive_infinity": math.inf,
        "hostile": Hostile(),
    })
    payload = dict(event.payload)

    assert payload["access-token"] == "[REDACTED]"
    assert payload["client_secret_value"] == "[REDACTED]"
    assert payload["AUTHORIZATION_HEADER"] == "[REDACTED]"
    assert payload["clientSecret"] == "[REDACTED]"
    assert payload["githubToken"] == "[REDACTED]"
    assert payload["nan"] == "[invalid-number]"
    assert payload["positive_infinity"] == "[invalid-number]"
    assert payload["hostile"] == "[unserializable]"
    json.dumps(payload, allow_nan=False)


def test_event_observer_concurrency_is_bounded():
    import threading

    release = threading.Event()
    observed = []

    def observer(event):
        observed.append(event.sequence)
        release.wait(1)

    journal = EventJournal(observer, observer_timeout_sec=0)
    for index in range(20):
        journal.emit("event", {"index": index})

    time.sleep(0.03)
    try:
        assert len(observed) <= 4
        assert any("capacity" in item for item in journal.external_errors())
    finally:
        release.set()


def test_event_observer_orphan_cap_is_process_global_across_journals():
    import threading

    release = threading.Event()
    entered = []

    def observer(event):
        entered.append(event.sequence)
        release.wait(1)

    journals = [EventJournal(observer, observer_timeout_sec=0.01) for _ in range(5)]
    try:
        for journal in journals:
            journal.emit("event", {})
        assert len(entered) == 4
        assert any("capacity" in item for item in journals[-1].external_errors())
    finally:
        release.set()


def test_role_and_session_callback_orphans_share_one_process_global_cap():
    import threading

    release = threading.Event()
    entered = []

    def hanging_callback():
        entered.append(len(entered))
        release.wait(1)

    try:
        for index in range(CALLBACK_POOL.capacity):
            with pytest.raises(CallbackTimedOut):
                CALLBACK_POOL.run(
                    hanging_callback,
                    timeout_sec=0.005,
                    name=f"mixed-role-session-{index}",
                )
        with pytest.raises(CallbackCapacityExceeded):
            CALLBACK_POOL.run(
                lambda: None,
                timeout_sec=0.01,
                name="later-controller",
            )
        assert len(entered) == CALLBACK_POOL.capacity
    finally:
        release.set()
        deadline = time.monotonic() + 1
        while CALLBACK_POOL.in_flight and time.monotonic() < deadline:
            time.sleep(0.005)


def test_reusing_controller_does_not_reuse_prior_run_evidence(tmp_path):
    shared = EvidenceStore()
    controller = _controller(tmp_path, evidence_store=shared)

    first = controller.run(_inputs(tmp_path))
    second = controller.run(replace(
        _inputs(tmp_path),
        head_sha="c" * 40,
        artifact_path="second.json",
    ))

    assert len(first.artifact["evidence"]) == len(second.artifact["evidence"])
    assert shared.snapshot().records == ()


def test_emergency_projection_is_terminal_schema_valid_and_not_publishable(tmp_path):
    class BrokenProjectionController(ReviewController):
        def _artifact(self, state, path):
            del state, path
            raise KeyboardInterrupt("projection interrupted token=private")

    controller = BrokenProjectionController(
        planner=_planner_role,
        session_factory=_factory,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    )

    result = controller.run(_inputs(tmp_path))

    assert result.artifact["schema_version"] == 2
    assert result.artifact["evaluation_status"] == "degraded"
    assert result.artifact["publishing"]["ready"] is False
    assert result.publishing_ready is False
    assert result.artifact["assignments"]
    assert result.artifact["sessions"]
    assert result.artifact["evidence"]
    assert set(
        item["status"] for item in result.artifact["coverage"].values()
    ) <= {
        "covered", "partially_covered", "unresolved", "not_applicable",
        "suppressed_by_policy",
    }
    assert "private" not in json.dumps(result.artifact)
    json.dumps(result.artifact, allow_nan=False)


def test_emergency_projection_preserves_candidates_when_coverage_is_still_pending(tmp_path):
    class InterruptedCoverageController(ReviewController):
        def _artifact(self, state, path):
            state.coverage = CoverageLedger(state.obligations)
            raise ValueError("coverage reconciliation interrupted")

    controller = InterruptedCoverageController(
        session_factory=_factory, critic=_critic_role, finalizer=_finalizer,
        clock=lambda: 0.0, artifact_output_root=tmp_path,
    )
    result = controller.run(_inputs(tmp_path))

    assert result.artifact_path.is_file()
    assert result.artifact["accepted_candidates"]
    assert result.artifact["sessions"]
    assert result.artifact["evidence"]
    assert not result.publishing_ready
    assert all(row["status"] not in {"pending", "assigned"}
               for row in result.artifact["coverage"].values())
    assert all(row["status"] != "assigned" for row in result.artifact["recipes"].values())


def test_retained_session_has_ownership_even_before_wave_admission(tmp_path):
    registered = []
    class OwnershipController(ReviewController):
        def _retain_session_result(self, state, assignment_id, session_id, result):
            # A recovered first checkpoint has no prior admitted-wave ownership.
            state.ownership.pop(session_id, None)
            super()._retain_session_result(state, assignment_id, session_id, result)
            registered.append(state.ownership.get(session_id))

    controller = OwnershipController(
        session_factory=_factory, critic=_critic_role, finalizer=_finalizer,
        clock=lambda: 0.0, artifact_output_root=tmp_path,
    )
    controller.run(_inputs(tmp_path))
    assert registered and all(registered)


@pytest.mark.parametrize("durations,expected", [([], 60), ([20, 40, 90], 40)])
def test_followup_turn_estimate_uses_completed_requests_not_timeout(tmp_path, durations, expected):
    from pr_reviewer.specialist_runtime.request_attempts import RequestAttempt

    inputs = replace(_inputs(tmp_path), config=replace(
        _inputs(tmp_path).config, model_request_timeout_sec=1200,
    ))
    state = _RunState(inputs=inputs, journal=EventJournal(),
                      deadline=RunDeadline(0, 100, PhaseShares()), evidence=EvidenceStore(),
                      coverage=CoverageLedger(()))
    state.request_attempts = {
        str(index): RequestAttempt(
            sequence=index, request_id=str(index), session_id="S1", assignment_id="A1",
            phase="initial", turn=index, input_tokens=0, max_output_tokens=8192,
            admission_tokens=8192, admission_source="test", started_at=0,
            terminal_at=duration, status="completed",
        ) for index, duration in enumerate(durations)
    }
    reconciliation = CoverageReconciliation(state.coverage.snapshot(), (), (), (), ())
    proposal = _controller(tmp_path)._negotiation_state(state, reconciliation, 0)
    assert proposal.seconds_per_turn == expected


def test_artifact_root_identity_swap_cannot_redirect_atomic_write(tmp_path):
    root = tmp_path / "owned-root"
    moved = tmp_path / "moved-owned-root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()

    class SwapRootController(ReviewController):
        swapped = False

        def _artifact(self, state, path):
            artifact = super()._artifact(state, path)
            if not self.swapped:
                os.rename(root, moved)
                try:
                    os.symlink(outside, root, target_is_directory=True)
                except OSError as exc:
                    os.rename(moved, root)
                    pytest.skip(f"directory links are unavailable: {exc}")
                self.swapped = True
            return artifact

    controller = SwapRootController(
        planner=_planner_role,
        session_factory=_factory,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=root,
        performance_snapshot=lambda: ({"measured_prompt_tokens": 10},),
    )
    result = controller.run(_inputs(tmp_path))

    assert not (outside / "specialist-review-artifact.json").exists()
    assert result.artifact_write_error
    assert result.publishing_ready is False


def test_artifact_target_link_is_rejected_before_write(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text('{"owner":"user"}\n', encoding="utf-8")
    target = tmp_path / "specialist-review-artifact.json"
    try:
        os.symlink(outside, target)
    except OSError as exc:
        pytest.skip(f"file links are unavailable: {exc}")

    result = _controller(tmp_path, ).run(_inputs(tmp_path))

    assert outside.read_text(encoding="utf-8") == '{"owner":"user"}\n'
    assert result.artifact_write_error
    assert result.publishing_ready is False


def test_post_replace_directory_fsync_failure_is_durability_warning(
    tmp_path, monkeypatch,
):
    if os.name == "nt":
        monkeypatch.setattr(
            os, "fsync", lambda descriptor: (_ for _ in ()).throw(
                OSError(f"directory fsync unavailable for {descriptor}")
            ),
        )
        assert _directory_fsync_status(123) == "written_durability_warning"
        return

    directory_fd = os.open(
        tmp_path,
        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
    )
    original_fsync = os.fsync

    def selective_fsync(descriptor):
        if descriptor == directory_fd:
            raise OSError("directory fsync unavailable")
        return original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", selective_fsync)
    try:
        status = _atomic_write_json(
            tmp_path / "artifact.json",
            {"safe": True},
            directory_fd=directory_fd,
            root_identity=(
                int(os.fstat(directory_fd).st_dev),
                int(os.fstat(directory_fd).st_ino),
            ),
        )
    finally:
        os.close(directory_fd)

    assert status == "written_durability_warning"
    assert json.loads((tmp_path / "artifact.json").read_text()) == {"safe": True}


def test_terminal_artifact_contains_complete_sanitized_event_journal_digest(tmp_path):
    result = _controller(tmp_path, ).run(_inputs(tmp_path))
    events = result.artifact["events"]
    encoded = json.dumps(
        events, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")

    assert result.artifact["event_journal"] == {
        "count": len(events),
        "digest": hashlib.sha256(encoded).hexdigest(),
    }
    assert tuple(item["sequence"] for item in events) == tuple(
        range(1, len(events) + 1)
    )
    assert tuple(
        {"sequence": item["sequence"], "kind": item["kind"]}
        for item in events
    ) == result.artifact["event_references"]


def test_terminal_artifact_preserves_event_journal_beyond_generic_item_cap(
    tmp_path, monkeypatch,
):
    original_journal = controller_module.EventJournal

    class LargeEventJournal(original_journal):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for index in range(2_001):
                self.emit("diagnostic", {"index": index})

    monkeypatch.setattr(controller_module, "EventJournal", LargeEventJournal)

    result = _controller(tmp_path).run(_inputs(tmp_path))
    events = result.artifact["events"]

    assert len(events) > 2_000
    assert result.artifact["event_journal"] == {
        "count": len(events),
        "digest": hashlib.sha256(json.dumps(
            events, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")).hexdigest(),
    }
    assert len(result.artifact["event_references"]) == len(events)
    assert result.artifact_write_error is None


def test_result_artifact_is_recursively_immutable(tmp_path):
    result = _controller(tmp_path, ).run(_inputs(tmp_path))

    with pytest.raises(TypeError, match="immutable"):
        result.artifact["repository"] = "other/repository"
    with pytest.raises(TypeError, match="immutable"):
        result.artifact["publishing"]["ready"] = False
    assert isinstance(result.artifact["events"], tuple)


def test_mismatched_evidence_seed_degrades_to_terminal_result(tmp_path):
    seed = EvidenceSeed(
        repository="other/repository",
        head_sha="c" * 40,
        snapshot=EvidenceStore().snapshot(),
    )
    result = _controller(tmp_path, evidence_seed=seed).run(_inputs(tmp_path))

    assert result.publishing_ready is False
    assert result.artifact["phases"][-1]["phase"] == "complete"
    assert any(
        item["component"] == "controller"
        for item in result.artifact["degradation"]
    )


def test_clock_failure_is_projected_as_terminal_degradation(tmp_path):
    def broken_clock():
        raise KeyboardInterrupt("clock secret=private")

    result = _controller(tmp_path, clock=broken_clock).run(_inputs(tmp_path))

    assert result.publishing_ready is False
    assert result.artifact["phases"][-1]["status"] == "degraded"
    assert "private" not in json.dumps(result.artifact)


def test_obligation_derivation_failure_marks_current_phase_and_skips_later(tmp_path):
    result = _controller(tmp_path,
        obligation_deriver=lambda *args: (_ for _ in ()).throw(
            RuntimeError("derivation failed")
        ),
    ).run(_inputs(tmp_path))
    phases = {item["phase"]: item["status"] for item in result.artifact["phases"]}

    assert phases["precheck"] == "complete"
    assert phases["planning"] == "degraded"
    assert phases["initial"] == "skipped"
    assert phases["publish_ready"] == "skipped"
    assert phases["complete"] == "degraded"


def test_scheduler_failure_marks_initial_degraded_and_skips_publish(tmp_path):
    class BrokenScheduler:
        def __init__(self, **kwargs):
            del kwargs

        def run_wave(self, assignments, phase):
            del assignments, phase
            raise RuntimeError("scheduler failed")

    result = _controller(tmp_path, scheduler_type=BrokenScheduler).run(_inputs(tmp_path))
    phases = {item["phase"]: item["status"] for item in result.artifact["phases"]}

    assert phases["planning"] == "complete"
    assert phases["initial"] == "degraded"
    assert phases["followup"] == "skipped"
    assert phases["publish_ready"] == "skipped"


def test_unexpected_finalization_failure_never_completes_publish_ready(tmp_path):
    class BrokenFinalizationController(ReviewController):
        def _finalize_products(self, state):
            del state
            raise KeyboardInterrupt("finalization failed")

    result = BrokenFinalizationController(
        planner=_planner_role,
        session_factory=_factory,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(_inputs(tmp_path))
    phases = {item["phase"]: item["status"] for item in result.artifact["phases"]}

    assert phases["followup"] == "complete"
    assert phases["finalization"] == "degraded"
    assert phases["publish_ready"] == "skipped"
    assert result.publishing_ready is False


def test_hostile_evidence_snapshot_on_primary_and_emergency_uses_last_resort(tmp_path):
    class HostileEvidenceStore(EvidenceStore):
        def snapshot(self):
            raise KeyboardInterrupt("evidence secret=private")

    result = _controller(tmp_path,
        evidence_store_factory=HostileEvidenceStore,
    ).run(_inputs(tmp_path))

    assert result.artifact["schema_version"] == 2
    assert result.artifact["publishing"]["ready"] is False
    assert result.artifact["coverage"]
    assert "private" not in json.dumps(result.artifact)


def test_hostile_validator_cannot_escape_last_resort_terminal_shell(tmp_path):
    class HostileValidatorController(ReviewController):
        @staticmethod
        def _validate_artifact(artifact):
            del artifact
            raise KeyboardInterrupt("validator secret=private")

    result = HostileValidatorController(
        planner=_planner_role,
        session_factory=_factory,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(_inputs(tmp_path))

    assert result.artifact["schema_version"] == 2
    assert result.verdict_source == "controller-terminal-fallback"
    assert result.publishing_ready is False
    assert "private" not in json.dumps(result.artifact)


def test_metaclass_hostile_validator_cannot_escape_last_resort_terminal_shell(tmp_path):
    class HostileExceptionMeta(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                raise KeyboardInterrupt("hostile type name secret=private")
            return super().__getattribute__(name)

    class HostileTerminalError(BaseException, metaclass=HostileExceptionMeta):
        def __str__(self):
            raise KeyboardInterrupt("hostile str secret=private")

        def __repr__(self):
            raise KeyboardInterrupt("hostile repr secret=private")

    class HostileValidatorController(ReviewController):
        @staticmethod
        def _validate_artifact(artifact):
            del artifact
            raise HostileTerminalError()

    result = HostileValidatorController(
        planner=_planner_role,
        session_factory=_factory,
        critic=_critic_role,
        finalizer=_finalizer,
        clock=lambda: 0.0,
        artifact_output_root=tmp_path,
    ).run(_inputs(tmp_path))

    assert isinstance(result, ReviewResult)
    assert result.artifact["schema_version"] == 2
    assert result.verdict_source == "controller-terminal-fallback"
    assert result.publishing_ready is False
    assert result.artifact_write_error == "BaseException: [unserializable]"
    assert "private" not in json.dumps(result.artifact)


def test_last_resort_formats_metaclass_hostile_exception_without_escaping(tmp_path):
    class HostileExceptionMeta(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                raise KeyboardInterrupt("hostile terminal type name")
            return super().__getattribute__(name)

    class HostileTerminalError(BaseException, metaclass=HostileExceptionMeta):
        def __str__(self):
            raise KeyboardInterrupt("hostile terminal str")

        def __repr__(self):
            raise KeyboardInterrupt("hostile terminal repr")

    class BrokenController(ReviewController):
        def _run_impl(self, inputs, terminal_capture):
            del inputs, terminal_capture
            raise HostileTerminalError()

    result = BrokenController(artifact_output_root=tmp_path).run(_inputs(tmp_path))

    assert isinstance(result, ReviewResult)
    assert result.verdict_source == "controller-terminal-fallback"
    assert result.publishing_ready is False
    assert result.artifact_write_error == "BaseException: [unserializable]"


def test_hostile_writer_and_observer_never_escape_terminal_result(tmp_path):
    def writer(path, artifact):
        del path, artifact
        raise KeyboardInterrupt("writer secret=private")

    def observer(event):
        del event
        raise KeyboardInterrupt("observer secret=private")

    result = _controller(tmp_path,
        artifact_writer=writer,
        event_sink=observer,
    ).run(_inputs(tmp_path))

    assert result.artifact["schema_version"] == 2
    assert result.artifact["publishing"]["ready"] is False
    assert result.artifact_write_error
    assert "private" not in json.dumps(result.artifact)


@dataclass
class _HangingHookSession(_InvestigationResumeSession):
    hook: str
    entered: object
    release: object
    finalized: object

    def _open_questions(self):
        if self.hook == "feedback":
            super()._open_questions()

    def update_lease(self, lease):
        if self.hook == "update_lease" and lease.phase.value == "followup":
            self.entered.set()
            self.release.wait(2)
        super().update_lease(lease)

    def apply_coverage_feedback(self, gaps):
        if self.hook == "feedback":
            self.entered.set()
            self.release.wait(2)
        super().apply_coverage_feedback(gaps)

    def finalize(self):
        if self.hook == "finalize":
            self.entered.set()
            self.release.wait(2)
        self.finalized.set()
        return super().finalize()


def _run_hanging_hook_case(tmp_path, hook):
    import threading

    entered = threading.Event()
    release = threading.Event()
    finalized = threading.Event()

    def factory(
        assignment, lease, snapshot, evidence_store, coverage, obligations,
        expected_session_id,
    ):
        del snapshot, coverage
        session = _HangingHookSession(
            assignment, evidence_store, obligations, expected_session_id,
            hook, entered, release, finalized,
        )
        session.lease = lease
        return session

    inputs = replace(
        _inputs(tmp_path),
        config=replace(
            _inputs(tmp_path).config,
            model_request_timeout_sec=0.02,
            max_followup_sessions=0 if hook == "update_lease" else 1,
        ),
    )
    started = time.monotonic()
    result = _controller(tmp_path,
        session_factory=factory,
        negotiator=lambda request: (_ for _ in ()).throw(RuntimeError("fallback")),
        clock=time.monotonic,
    ).run(inputs)
    elapsed = time.monotonic() - started
    artifact_before_release = json.dumps(result.artifact, sort_keys=True)
    release.set()
    time.sleep(0.04)
    return result, elapsed, entered, finalized, artifact_before_release


def test_hanging_feedback_hook_is_bounded_and_session_is_quarantined(tmp_path):
    result, elapsed, entered, finalized, before = _run_hanging_hook_case(
        tmp_path, "feedback",
    )

    assert entered.is_set()
    assert elapsed < 0.5
    assert finalized.is_set() is False
    assert json.dumps(result.artifact, sort_keys=True) == before
    assert any(
        item["component"].startswith("specialist_hook:")
        for item in result.artifact["degradation"]
    )


def test_hanging_lease_update_hook_is_bounded_and_never_finalized(tmp_path):
    result, elapsed, entered, finalized, before = _run_hanging_hook_case(
        tmp_path, "update_lease",
    )

    assert entered.is_set()
    assert elapsed < 0.5
    assert finalized.is_set() is False
    assert json.dumps(result.artifact, sort_keys=True) == before


def test_hanging_finalize_hook_is_bounded_and_retains_checkpoint(tmp_path):
    result, elapsed, entered, finalized, before = _run_hanging_hook_case(
        tmp_path, "finalize",
    )

    assert entered.is_set()
    assert elapsed < 0.5
    assert json.dumps(result.artifact, sort_keys=True) == before
    assert result.artifact["sessions"][0]["state"] == "checkpoint"
