from dataclasses import replace
from types import SimpleNamespace

import pytest

from pr_reviewer.specialist_runtime.adjudication import (
    AdjudicatedReview, ReviewHandoffContext, build_review_handoff,
)
from pr_reviewer.specialist_runtime.budget import RunDeadline
from pr_reviewer.specialist_runtime.controller import ReviewController, _RunState
from pr_reviewer.specialist_runtime.coverage import derive_obligations
from pr_reviewer.specialist_runtime.events import EventJournal
from pr_reviewer.specialist_runtime.evidence import EvidenceStore
from pr_reviewer.specialist_runtime.policy import parse_review_policy
from pr_reviewer.specialist_runtime.types import ObligationStatus
from test_specialist_runtime_controller import _inputs
from test_specialist_runtime_session import chunk_page, chunk_session, tool_call_response


@pytest.mark.parametrize("both", [True, False])
def test_triage_only_counts_complete_files(both):
    def execute(name, args):
        offset = args["offset"]
        return {"status": "ok", "result": chunk_page(args["path"], offset, offset < 3, 9000)}

    group = {"paths": ["P1", "outside.py"], "reason": "Indentation only"}
    session = chunk_session([
        tool_call_response("advance_scan", {"triage": [group]}),
        tool_call_response("advance_scan", {"reason": "Acknowledged", "triage": [group] if both else []}),
    ], execute, pr_changed_files=("a.py",), max_context_tokens=10000)
    session._run_chunk_scan()
    assert session._scan_outcome["chunks"] == 2
    assert "triage" not in session._investigation_checkpoint_context()["diff_scan"]
    assert session._scan_report()["triage"] == ({"a.py": ["Indentation only"]} if both else {})


def test_second_scan_is_scoped_budgeted_once_and_reported(tmp_path):
    files = ("src/a.py", "src/b.py", "src/c.py")
    inputs = replace(_inputs(tmp_path), changed_files=files,
                     topology={"changed_files": list(files), "components": [
                         {"id": "worker", "changed_files": list(files)}]},
                     policy=parse_review_policy({"version": 3, "components": [
                         {"id": "worker", "paths": ["src/**"]}]}))
    state = _RunState(inputs, EventJournal(), RunDeadline(0, 100, inputs.config.phase_shares),
                      EvidenceStore(), obligations=derive_obligations(inputs.topology, {}, inputs.policy))
    controller = ReviewController(clock=lambda: 0, artifact_output_root=tmp_path)
    state.plan = controller._plan(state)
    original, = state.plan.assignments
    state.assignments[original.id] = original
    state.session_results[original.id, "S"] = SimpleNamespace(
        diff_scan={"scanned_paths": files, "triage": {files[1]: ["Comments only"]}})
    state.investigations.open(original.id, question="Can callers retry?", next_action="Read caller",
                              affected_paths=(files[0],))
    gaps = set(original.obligation_ids)
    assert not controller._rediscovery_wave(state, set())
    state.admitted_specialist_model_turns = inputs.config.max_total_model_turns - 1
    assert not controller._rediscovery_wave(state, gaps)
    state.admitted_specialist_model_turns = 0
    second, = controller._rediscovery_wave(state, gaps)
    assert second.owned_changed_paths == (files[2],)
    assert "Comments only" in second.objective and "Can callers retry?" in second.objective
    assert not controller._rediscovery_wave(state, gaps)
    state.boundary_evaluations["api"] = SimpleNamespace(outcome="insufficient_evidence")
    detail = controller._coverage_detail(state)
    assert "1 linked to investigations, 1 set aside, 1 unclassified" in detail
    handoff = build_review_handoff(
        ReviewHandoffContext(status="incomplete", material_coverage_limited=True, coverage_detail=detail),
        review=AdjudicatedReview(), evidence=state.evidence, obligations={}, changed_files=files,
    )
    assert handoff.coverage_warning == detail
    assert "api" in detail

    target = second.obligation_ids[0]
    state.unknowns.append({"obligation_id": target, "remaining_question": "Verify generator availability."})
    state.boundary_evaluations["api"] = SimpleNamespace(outcome="supported")
    snapshot = SimpleNamespace(obligation_statuses=((target, ObligationStatus.EXHAUSTED),))
    facts = controller._final_coverage_facts(state, snapshot)["final_coverage_facts"]
    assert facts["supported_boundaries"] == ("api",)
    assert facts["remaining_checks"][0]["reason"] == "Verify generator availability."
    snapshot.obligation_statuses = ((target, ObligationStatus.COVERED),)
    assert not controller._final_coverage_facts(state, snapshot)["final_coverage_facts"]["remaining_checks"]


def test_followup_loop_reopens_only_unclassified_diff_after_negotiation(tmp_path):
    from test_specialist_runtime_controller import _controller, _factory

    observed = []

    def factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id):
        observed.append(assignment)
        session = _factory(assignment, lease, snapshot, evidence_store, coverage, obligations, expected_session_id)
        if "scan-rediscovery" not in assignment.lenses:
            original = session.explore

            def explore():
                result = original()
                session.candidate_findings = ()
                return replace(result, diff_scan={"scanned_paths": ["src/worker.py"], "triage": {}},
                               checkpoint=replace(result.checkpoint, candidate_finding_ids=(),
                                                  obligation_assessments=()))
            session.explore = explore
            finalize = session.finalize
            session.finalize = lambda: replace(finalize(), diff_scan={"scanned_paths": ["src/worker.py"]})
        return session

    inputs = replace(_inputs(tmp_path), policy=parse_review_policy({
        "version": 3, "components": [{"id": "worker", "paths": ["src/**"]}]}))
    controller = _controller(tmp_path, session_factory=factory)
    result = controller.run(inputs)
    assert not result.artifact["degradation"]
    assert len(observed) == 2
    assert observed[-1].lenses == ("scan-rediscovery",)
    assert observed[-1].owned_changed_paths == ("src/worker.py",)
    assert any(e["kind"] == "scan_rediscovery" for e in result.artifact["events"])
    assert result.artifact["coverage"][observed[-1].obligation_ids[0]]["status"] == "covered"
    row = result.artifact["scan_classification"][observed[0].id]
    assert row["assessed_without_investigation"] == ("src/worker.py",)
    assert not row["unclassified"]
