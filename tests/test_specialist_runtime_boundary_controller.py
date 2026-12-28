from dataclasses import replace
import time

from test_specialist_runtime_controller import _inputs
from pr_reviewer.specialist_runtime.budget import RunDeadline
from pr_reviewer.specialist_runtime.controller import ReviewController, _RunState
from pr_reviewer.specialist_runtime.coverage import CoverageLedger, derive_obligations
from pr_reviewer.specialist_runtime.events import EventJournal
from pr_reviewer.specialist_runtime.evidence import EvidenceStore, EvidenceProvenance
from pr_reviewer.specialist_runtime.investigations import BoundaryCrossing
from pr_reviewer.specialist_runtime.obligation_assessment import ObligationAssessment, ObligationDisposition
from pr_reviewer.specialist_runtime.policy import parse_review_policy
from pr_reviewer.specialist_runtime.types import ObligationStatus, SessionCheckpoint, SessionState
from types import SimpleNamespace


def test_missing_crossing_side_queues_one_question_for_its_component(tmp_path):
    policy = parse_review_policy({
        "version": 3,
        "components": [{"id": "a", "paths": ["a/**"]}, {"id": "b", "paths": ["b/**"]}],
        "boundaries": [{"id": "api", "participants": ["a", "b"], "contract_paths": ["contract.json"],
                        "contract_change_owner": "a", "objective": "Request IDs agree",
                        "endpoint_paths": {"a": ["a/**"], "b": ["b/**"]}}],
    })
    paths = ("a/send.py", "b/read.py")
    inputs = replace(_inputs(tmp_path), policy=policy, changed_files=paths, topology={
        "changed_files": list(paths),
        "components": [{"id": owner, "changed_files": [path]} for owner, path in zip(("a", "b"), paths)],
    })
    obligations = derive_obligations(inputs.topology, {}, policy)
    state = _RunState(
        inputs, EventJournal(), RunDeadline(0, 100, inputs.config.phase_shares), EvidenceStore(),
        obligations=obligations, coverage=CoverageLedger(obligations),
    )
    controller = ReviewController(clock=lambda: 0, artifact_output_root=tmp_path)
    state.assignments = {item.id: item for item in controller._plan(state).assignments}
    owners = {item.owner_component_id: item.id for item in state.assignments.values()}
    # A report-only finalization of the older session cannot displace newer work.
    for sid in ("old", "new", "old"):
        controller._retain_session_result(
            state, owners["a"], sid,
            SimpleNamespace(checkpoint=SessionCheckpoint(sid, SessionState.CHECKPOINT)),
        )
    assert state.session_result_revisions[owners["a"], "old"] < state.session_result_revisions[owners["a"], "new"]
    witness = state.evidence.add_tool_result(
        session_id="a", tool="read_file", arguments={"path": paths[0]},
        result={"status": "ok", "content": "encode(request.id)"},
        provenance=EvidenceProvenance(head_sha=inputs.head_sha),
    )
    state.investigations.open(
        owners["a"], question="Does request identity cross the API?", next_action="Read encoder",
        affected_paths=(paths[0],), evidence_ids=(witness.id,),
        boundary_crossings=(BoundaryCrossing("api", "request.id", "a"),),
    )

    controller._evaluate_boundaries(state)
    controller._evaluate_boundaries(state)
    original, gap = state.investigations.snapshot().investigations
    assert original.status == "open"
    assert gap.owner_assignment_id == owners["b"]
    assert gap.affected_paths == (paths[1],)
    assert "request.id" in gap.question
    assert gap.boundary_crossings == (BoundaryCrossing("api", "request.id", "b"),)
    assert "boundary:api" not in state.investigation_leads

    def retain(path, content):
        return state.evidence.add_tool_result(
            session_id="source", tool="read_file", arguments={"path": path, "start_line": 5},
            result={"status": "ok", "content": content},
            provenance=EvidenceProvenance(head_sha=inputs.head_sha),
        )

    retain("contract.json", '{"other_id":"string"}')
    for participant, path in zip(("a", "b"), paths):
        witness = retain(path, "preserve(other_id)")
        state.investigations.open(
            owners[participant], question="What is the other ID?", next_action="Read its definition",
            affected_paths=(path,), evidence_ids=(witness.id,),
            boundary_crossings=(BoundaryCrossing("api", "other.id", participant),),
        )
    evaluated = []

    def evaluate(request):
        packet = request.context
        evaluated.append(packet["interactions"][0]["interaction"])
        return {"question": packet["question"], "outcome": "supported", "reason": "Both sides preserve the other ID.",
                "evidence_ids": list(packet["source_evidence_ids"])}

    controller.boundary_evaluator = evaluate
    controller._evaluate_boundaries(state)
    controller._evaluate_boundaries(state)
    assert evaluated == ["other.id"]
    assert state.boundary_evaluations["api"].outcome == "insufficient_evidence"


def test_boundary_followup_includes_lead_causal_path_outside_participant_scope(tmp_path):
    from pr_reviewer.specialist_runtime.negotiation import NegotiationAction
    from pr_reviewer.specialist_runtime.types import CoverageObligation, InvestigationLead

    inputs = replace(_inputs(tmp_path), changed_files=("action.yml", "scripts/redact.py"))
    obligation = CoverageObligation(
        obligation_id="boundary-participant", origin="test", subject="model transport",
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("recorded_evidence",),
        scope=("scripts/redact.py",), seed_hints=("scripts/redact.py",),
        boundary_id="action-runtime-inputs", participant_id="model-transport",
    )
    lead = InvestigationLead(
        lead_id="boundary:action-runtime-inputs", summary="Input wiring may regress.",
        affected_paths=("action.yml",), evidence_ids=(),
        next_action="Inspect the changed action input.", required_capability="repository",
        origin_session_id="boundary-evaluator",
    )
    state = _RunState(
        inputs, EventJournal(),
        RunDeadline(time.monotonic(), inputs.config.review_deadline_sec, inputs.config.phase_shares),
        EvidenceStore(), obligations=(obligation,), coverage=CoverageLedger((obligation,)),
        investigation_leads={lead.lead_id: lead},
    )
    controller = ReviewController(artifact_output_root=tmp_path)
    work = state.investigations.open(
        "", question=lead.summary, next_action=lead.next_action,
        affected_paths=lead.affected_paths, evidence_ids=lead.evidence_ids,
        source_key=("lead", lead.lead_id),
    )
    action = NegotiationAction(
        investigation_id=work.investigation_id, action_revision=work.revision,
        kind="new_session", obligation_ids=(), lead_ids=(lead.lead_id,),
        expected_evidence=("repository",), estimated_turns=1,
        reason="Existing sessions cannot inspect the causal path.", expected_coverage_gain=1,
    )

    assignment, = controller._followup_assignments(state, (action,))

    assert "action.yml" in assignment.boundary_paths
    assert set(assignment.owned_changed_paths) == {"action.yml", "scripts/redact.py"}
    assert assignment.model_turn_limit <= inputs.config.session_limits.model_turns
    assert assignment.tool_call_limit <= inputs.config.session_limits.tool_calls


def test_negotiation_projects_session_scope_not_mutable_assignment_scope(tmp_path):
    from pr_reviewer.specialist_runtime.budget import SessionLease
    from pr_reviewer.specialist_runtime.coverage import SessionOwnership
    from pr_reviewer.specialist_runtime.types import BudgetUsage, RunPhase

    inputs = _inputs(tmp_path)
    state = _RunState(
        inputs, EventJournal(),
        RunDeadline(0.0, inputs.config.review_deadline_sec, inputs.config.phase_shares),
        EvidenceStore(),
        obligations=derive_obligations(inputs.topology, inputs.classification, inputs.policy),
    )
    controller = ReviewController(artifact_output_root=tmp_path, clock=lambda: 0.0)
    assignment = controller._plan(state).assignments[0]
    state.assignments[assignment.id] = replace(assignment, boundary_paths=("action.yml",))
    state.ownership["S1"] = SessionOwnership(
        "S1", assignment.id, primary_obligation_ids=assignment.primary_obligation_ids,
        secondary_obligation_ids=tuple(
            item for item in assignment.obligation_ids
            if item not in assignment.primary_obligation_ids
        ),
    )
    state.sessions["S1"] = SimpleNamespace(
        session=SimpleNamespace(changed_files=("scripts/redact.py",)),
        evidence=EvidenceStore(), lease=SessionLease(RunPhase.FOLLOWUP, 100.0),
    )
    state.session_results[(assignment.id, "S1")] = SimpleNamespace(
        checkpoint=SessionCheckpoint("S1", SessionState.CHECKPOINT), budget=BudgetUsage(),
    )

    negotiation = controller._negotiation_state(
        state, SimpleNamespace(snapshot=CoverageLedger(state.obligations).snapshot()), 0,
    )

    assert negotiation.session_resources[0].allowed_diff_paths == ("scripts/redact.py",)
    assert negotiation.changed_files == inputs.changed_files


def test_boundary_evaluator_uses_sources_and_does_not_repeat_unchanged_inputs(tmp_path, monkeypatch):
    policy = parse_review_policy({
        "version": 3,
        "components": [{"id": "a", "paths": ["a/**"]}, {"id": "b", "paths": ["b/**"]}],
        "boundaries": [{"id": "api", "contract_paths": ["contract.json"], "participants": ["a", "b"], "contract_change_owner": "a", "objective": "Request IDs agree", "endpoint_paths": {"a": ["a/**"], "b": ["b/**"]}}],
    })
    inputs = replace(_inputs(tmp_path), policy=policy, topology={
        "changed_files": ["contract.json", "a/endpoint.py", "a/types.py"],
        "components": [{"id": "a", "changed_files": ["a/endpoint.py", "a/types.py"]}, {"id": "b", "changed_files": []}],
        "change_facts": {"facts": {
            "contract.json": {"change_excerpts": ['+ "id": "string"']},
            "a/endpoint.py": {"hunk_summaries": ["changed hunk at new-file line 4"],
                              "change_excerpts": ["+ request_id = payload.id"]},
        }},
    }, changed_files=("contract.json", "a/endpoint.py", "a/types.py"))
    obligations = derive_obligations(inputs.topology, {}, policy)
    for item in obligations:
        if item.boundary_id == "api":
            assert "Contract: contract.json" in item.boundary_change_scope
            assert "Endpoint a: a/endpoint.py" in item.boundary_change_scope
            assert "+ request_id = payload.id" in item.boundary_change_scope
            assert "Endpoint b: no matching changed path" in item.boundary_change_scope
    store = EvidenceStore()
    contract = store.add_tool_result(session_id="S1", tool="read_file", arguments={"path": "contract.json"}, result={"status": "ok", "content": '{"id":"string"}'}, provenance=EvidenceProvenance(head_sha=inputs.head_sha))
    assessments = []
    for item in obligations:
        if not item.participant_id:
            continue
        record = store.add_tool_result(session_id="S1", tool="read_file", arguments={"path": f"{item.participant_id}/endpoint.py"}, result={"status": "ok", "content": "request_id = payload.id"}, provenance=EvidenceProvenance(head_sha=inputs.head_sha))
        assessments.append(ObligationAssessment(item.id, item.id, ObligationDisposition.COVERED, "Endpoint preserves the string request identity.", (record.id, contract.id), assessed_paths=item.scope, assessment_version=1))
    state = _RunState(inputs, EventJournal(), RunDeadline(time.monotonic(), inputs.config.review_deadline_sec, inputs.config.phase_shares), store, obligations=obligations, coverage=CoverageLedger(obligations))
    state.session_results[("A", "S1")] = SimpleNamespace(checkpoint=SessionCheckpoint("S1", SessionState.CHECKPOINT, obligation_assessments=tuple(assessments)))
    requests = []
    def evaluate(request):
        requests.append(request)
        packet = request.context
        assert "+ request_id = payload.id" in packet["change_scope"]
        assert any("request_id" in source["content"] for source in packet["evidence"])
        return {"question": packet["question"], "outcome": "supported", "reason": "Both endpoints preserve the contract identity.", "evidence_ids": list(packet["source_evidence_ids"]), "missing_fact": "", "suggested_investigation": ""}
    controller = ReviewController(boundary_evaluator=evaluate, artifact_output_root=tmp_path)
    controller._evaluate_boundaries(state)
    controller._evaluate_boundaries(state)
    assert len(requests) == 1
    assert state.boundary_model_turns == 1
    combined = next(item for item in obligations if item.evaluator_owned)
    assert state.coverage.obligation_statuses()[combined.id] is ObligationStatus.COVERED
    assert state.investigation_leads == {}

    # A complete packet with a malformed citation needs a citation repair,
    # not another repository investigation.
    state.boundary_evaluations.clear()
    repairs = []

    def wrong_citation(request):
        packet = request.context
        repairs.append(packet)
        return {"question": packet["question"], "outcome": "supported",
                "reason": "Both endpoints preserve the contract identity.",
                "evidence_ids": [contract.id, *packet["participant_evidence_ids"]["b"]]}

    ReviewController(boundary_evaluator=wrong_citation, artifact_output_root=tmp_path)._evaluate_boundaries(state)
    assert len(repairs) == 2
    assert repairs[1]["repair"]["missing_groups"] == ("participant:a",)
    assert repairs[1]["repair"]["allowed_handles"]["participant:a"] == repairs[0]["participant_evidence_ids"]["a"]
    assert state.boundary_evaluations["api"].outcome == "insufficient_evidence"
    assert state.boundary_evaluations["api"].followup_kind == "none"
    assert state.investigation_leads == {}

    # The evidence can settle the comparison without settling the author's
    # intent. A prior lead for this boundary must stop being schedulable.
    from pr_reviewer.specialist_runtime.types import InvestigationLead, InvestigationLeadStatus

    lead_id = "boundary:api"
    state.investigation_leads[lead_id] = InvestigationLead(
        lead_id=lead_id, summary="Check identifier routing.", affected_paths=("contract.json",),
        evidence_ids=(), next_action="Check whether translation is intentional.",
        required_capability="repository", origin_session_id="boundary-evaluator",
    )
    state.boundary_evaluations.clear()
    def mismatch(request):
        packet = request.context
        return {"question": packet["question"], "outcome": "incompatible",
                "reason": "The endpoints use different identifiers.",
                "evidence_ids": list(packet["source_evidence_ids"]),
                "missing_fact": "Whether the discrepancy was intended.",
                "suggested_investigation": "", "followup_kind": "maintainer_decision"}
    mismatch_controller = ReviewController(boundary_evaluator=mismatch, artifact_output_root=tmp_path)
    mismatch_controller._evaluate_boundaries(state)
    assert state.boundary_evaluations["api"].outcome == "incompatible"
    assert state.investigation_leads[lead_id].status is InvestigationLeadStatus.BLOCKED
    assert state.coverage.obligation_statuses()[combined.id] is ObligationStatus.UNRESOLVED

    # A separate observable question should still be schedulable.
    state.boundary_evaluations.clear()
    def mismatch_with_gap(request):
        return {**mismatch(request), "followup_kind": "repository_evidence",
                "missing_fact": "Whether the legacy caller normalizes numeric identifiers.",
                "suggested_investigation": "Read a/legacy.py for identifier normalization."}
    ReviewController(boundary_evaluator=mismatch_with_gap, artifact_output_root=tmp_path)._evaluate_boundaries(state)
    assert state.boundary_evaluations["api"].outcome == "incompatible"
    assert state.investigation_leads[lead_id].status is InvestigationLeadStatus.OPEN
    assert state.investigation_leads[lead_id].next_action == "Read a/legacy.py for identifier normalization."
    from pr_reviewer.specialist_runtime.negotiation import compact_negotiation_context

    def negotiation_context(started):
        negotiation_state = replace(state, session_results={})
        negotiation_state.investigations = state.investigations
        return compact_negotiation_context(controller._negotiation_state(
            negotiation_state, SimpleNamespace(snapshot=state.coverage.snapshot()), started,
        ))

    lead_targets = [row for row in negotiation_context(0)["targets"]
                    if row["handle"].startswith("I")]
    assert "+ request_id = payload.id" in lead_targets[0]["boundary_change_scope"]

    state.investigation_leads[lead_id] = replace(
        state.investigation_leads[lead_id],
        status=InvestigationLeadStatus.RESOLVED_NO_ISSUE,
        resolution_reason="The legacy caller never receives the unnormalized ID.",
    )
    record = state.investigations.get(state.investigation_leads[lead_id].investigation_id)
    state.investigations.update(
        record.owner_assignment_id, record.investigation_id, record.revision,
        status="answered", conclusion="The legacy caller never receives the unnormalized ID.",
    )
    reopened = replace(
        assessments[0], disposition=ObligationDisposition.PARTIALLY_COVERED,
        assessed_paths=("a/endpoint.py", "contract.json"), omitted_paths=("a/types.py",),
        next_actions=("Check legacy caller normalization again.",),
        next_actions_consumed=True, assessment_version=2,
    )
    state.session_results[("A", "S1")] = SimpleNamespace(checkpoint=SessionCheckpoint("S1", SessionState.CHECKPOINT, obligation_assessments=(reopened, *assessments[1:])))
    controller._evaluate_boundaries(state)
    assert len(requests) == 1
    assert state.coverage.obligation_statuses()[combined.id] is ObligationStatus.UNRESOLVED
    failure = state.boundary_evaluations["api"]
    assert "missing usable source evidence for participant" not in failure.reason
    assert "assessment remains incomplete" in failure.reason
    lead = state.investigation_leads[lead_id]
    assert lead.status is InvestigationLeadStatus.OPEN
    target = next(row for row in negotiation_context(1)["targets"]
                  if row["handle"].startswith("I"))
    assert "legacy caller never receives" in target["last_conclusion"]
    assert "a/types.py" in target["next_actions"][0]
    assert "normalization again" not in target["next_actions"][0]

    assignment = controller._plan(state).assignments[0]
    prior, _ = controller._followup_prior_work(state, assignment, lead)
    assert prior["missing_question"] == target["next_actions"][0]
    assert prior["prior_hypothesis_resolution"] == target["last_conclusion"]
    partial = next(item for item in prior["assessments"] if item["obligation_id"] == reopened.obligation_id)
    assert partial["disposition"] == "partially_covered"
    assert partial["omitted_paths"] == ["a/types.py"]
    assert "next_actions" not in partial

    from pr_reviewer.specialist_runtime import controller as controller_module
    state.investigation_leads[lead_id] = replace(
        state.investigation_leads[lead_id], status=InvestigationLeadStatus.BLOCKED,
    )
    record = state.investigations.get(state.investigation_leads[lead_id].investigation_id)
    state.investigations.update(
        record.owner_assignment_id, record.investigation_id, record.revision,
        status="blocked", conclusion="No new source was available.",
    )
    build_context = controller_module.build_boundary_context

    def changed_input(*args, **kwargs):
        return {**build_context(*args, **kwargs), "input_fingerprint": "different-input"}

    monkeypatch.setattr(controller_module, "build_boundary_context", changed_input)
    controller._evaluate_boundaries(state)
    assert state.investigation_leads[lead_id].status is InvestigationLeadStatus.BLOCKED
    assert state.coverage.obligation_statuses()[combined.id] is ObligationStatus.UNRESOLVED

    def distinct_question(*args, **kwargs):
        return {**changed_input(*args, **kwargs), "input_fingerprint": "new-question",
                "suggested_investigation": "Check encoding of numeric request identifiers."}

    monkeypatch.setattr(controller_module, "build_boundary_context", distinct_question)
    before = state.investigations.snapshot().investigations
    controller._evaluate_boundaries(state, phase=controller_module.RunPhase.FINALIZATION)
    assert state.investigations.snapshot().investigations == before
    assert controller._boundary_checks(state)
    state.boundary_evaluations.clear()
    controller._evaluate_boundaries(state)
    assert state.investigation_leads[lead_id].status is InvestigationLeadStatus.OPEN

    # Reusing the same packet at cutoff must settle the pending lead too.
    turns = state.boundary_model_turns
    controller._evaluate_boundaries(state, phase=controller_module.RunPhase.FINALIZATION)
    assert state.boundary_model_turns == turns
    assert state.investigation_leads[lead_id].status is InvestigationLeadStatus.BLOCKED
    assert controller._boundary_checks(state)
