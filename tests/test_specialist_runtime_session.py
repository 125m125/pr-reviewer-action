import json
import threading
import time
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from pr_reviewer.conversation import Conversation
from pr_reviewer.specialist_runtime.adjudication import adjudicate_candidates
from pr_reviewer.specialist_runtime.budget import (
    BudgetExhausted,
    BudgetLedger,
    SessionLease,
)
from pr_reviewer.specialist_runtime.assignments import Assignment, ObligationBrief
from pr_reviewer.specialist_runtime.callbacks import CALLBACK_POOL
from pr_reviewer.specialist_runtime.coverage import CoverageLedger
from pr_reviewer.specialist_runtime.evidence import (
    EvidenceRecord,
    EvidenceStore,
    canonical_evidence_key,
)
from pr_reviewer.specialist_runtime.obligation_assessment import (
    ObligationAssessmentLedger,
)
from pr_reviewer.specialist_runtime.model_gateway import (
    ModelTurnResult,
    OpenAIModelGateway,
    is_context_limit_error,
)
from pr_reviewer.specialist_runtime.request_attempts import RequestAttemptJournal
from pr_reviewer.specialist_runtime.session import (
    COMPACTED_EVIDENCE_TOOL_NAME,
    DELEGATE_TOOL_SUMMARY_NAME,
    CheckpointDisposition,
    TEST_RESULTS_TOOL_NAME,
    SpecialistSession,
    _candidate_retention_signal,
    _resolve_retained_evidence_id,
    _rewrite_rationale_evidence_ids,
    specialist_assignment_prompt,
)
from pr_reviewer.specialist_runtime.types import (
    BudgetLimits,
    CoverageObligation,
    InvestigationLead,
    InvestigationLeadStatus,
    RunPhase,
    SessionCheckpoint,
    SessionState,
    SpecialistAssignment,
)
from pr_reviewer.transport import ModelRequestError


@pytest.mark.parametrize(
    "message, body",
    (
        ("provider rejected context_length_exceeded", ""),
        ("provider rejected request", '{"error":"Context Size is too large"}'),
        ("Maximum Context reached", ""),
        ("provider rejected request", '{"message":"PROMPT TOO LONG"}'),
        ("Too Many Tokens for this model", ""),
    ),
)
def test_context_limit_error_classifies_only_approved_provider_signals(
    message, body,
):
    error = ModelRequestError(message, status=400, body=body)

    assert is_context_limit_error(error) is True


def test_context_limit_error_rejects_unrelated_http_500():
    error = ModelRequestError(
        "model provider rejected request with HTTP 500",
        status=500,
        body='{"error":"internal server error"}',
    )

    assert is_context_limit_error(error) is False


@pytest.mark.parametrize(
    "error",
    (
        ModelRequestError("prompt too long", timeout=True),
        ModelRequestError("prompt too long", status=401, body="too many tokens"),
        TimeoutError("prompt too long"),
        CancelledError("maximum context"),
    ),
)
def test_context_limit_error_does_not_reclassify_timeout_auth_or_cancellation(error):
    assert is_context_limit_error(error) is False


def tool_call_response(name, arguments, call_id=None):
    call_id = call_id or f"call-{name}-{arguments.get('path', 'value')}"
    call = {"id": call_id, "name": name, "arguments": json.dumps(arguments)}
    return ModelTurnResult(
        response={}, tool_calls=(call,), text="", text_source="none",
        finish_reason="tool_calls", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def reachable_consequence_support(
    *, input="changed state", condition="state reaches invalid branch",
    outcome="operation returns the wrong state",
):
    return {
        "kind": "reachable_input_path",
        "input": input,
        "condition": condition,
        "outcome": outcome,
    }


def checkpoint_response(*, inspected, unresolved, **overrides):
    payload = {
        "inspected": inspected,
        "unresolved": unresolved,
        "hypotheses": [],
        "candidate_updates": [],
        "new_candidates": [],
        "invariants_evaluated": [],
        "unknowns": unresolved,
        "proposed_next_actions": (
            ["Inspect the remaining obligation with retained repository evidence."]
            if unresolved else []
        ),
        "working_summary": "The checkpoint retains the current working state.",
        "completed_steps": ["Reviewed the assigned checkpoint scope."],
    }
    payload.update(overrides)
    text = json.dumps(payload)
    return ModelTurnResult(
        response={}, tool_calls=(), text=text, text_source="content",
        finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def candidate_checkpoint_response(candidate_ids):
    executor_result = {
        "tool": "read_file",
        "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    text = json.dumps({
        "inspected": ["a.py"],
        "unresolved": ["OB-tests"],
        "candidate_updates": [],
        "new_candidates": [{
            "candidate_id": candidate_id,
            "root_cause_fingerprint": f"root:{candidate_id}",
            "claim": f"The changed branch exposes issue {candidate_id}.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch.",
            "severity": "major",
            "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "related_obligation_ids": ["OB-code"],
            "consequence_support": reachable_consequence_support(),
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the state transition test.",
        } for candidate_id in candidate_ids],
        "unknowns": ["OB-tests"],
        "proposed_next_actions": [
            "Inspect the remaining behavioral test obligation.",
        ],
        "working_summary": "The candidate checkpoint retains the working state.",
        "completed_steps": ["Collected and assessed the candidate evidence."],
    })
    return ModelTurnResult(
        response={}, tool_calls=(), text=text, text_source="content",
        finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def candidate_update_checkpoint_response(*, updates=(), new_candidates=(), unresolved=("OB-tests",)):
    """Build the compact lifecycle checkpoint shape used by new protocol tests."""
    text = json.dumps({
        "inspected": [],
        "unresolved": list(unresolved),
        "candidate_updates": list(updates),
        "new_candidates": list(new_candidates),
        "unknowns": list(unresolved),
        "proposed_next_actions": (
            ["Inspect the remaining behavioral test obligation."]
            if unresolved else []
        ),
        "working_summary": "The candidate lifecycle state remains cumulative.",
        "completed_steps": ["Reviewed the active candidate lifecycle updates."],
    })
    return ModelTurnResult(
        response={}, tool_calls=(), text=text, text_source="content",
        finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def test_shortened_evidence_ids_are_expanded_only_when_unambiguous():
    retained = {
        "evidence:abcdef0123456789": object(),
        "evidence:fedcba9876543210": object(),
    }

    assert (
        _resolve_retained_evidence_id("evidence:abcdef01...", retained)
        == "evidence:abcdef0123456789"
    )
    assert _resolve_retained_evidence_id("evidence:abc...", retained) is None
    assert _rewrite_rationale_evidence_ids(
        "consequence_support:reachable_input_path; evidence_ids=evidence:abcdef01...",
        retained,
    ).endswith("evidence_ids=evidence:abcdef0123456789")


def test_validated_compaction_registers_replaced_results_for_bounded_retrieval():
    session = make_session(
        ScriptedGateway([
            checkpoint_response(inspected=["0.py"], unresolved=["OB-tests"]),
        ]),
        max_context_tokens=100_000,
    )
    records = [
        seed_successful_tool_exchange(
            session,
            call_id=f"call-{index}",
            path=f"{index}.py",
            content="important-tail\n" + (str(index) * 5_000),
        )
        for index in range(3)
    ]

    session.request_checkpoint("context-pressure", disposition="compact_resume")

    record = records[0]
    assert record.id in session._compacted_evidence
    assert any(
        event.get("epoch_continuation") and record.id in event["content"]
        for event in session.conversation.events
    )


def test_compacted_evidence_reader_is_strict_and_deduplicated():
    session = make_session(ScriptedGateway([]))
    record, _collection = session.evidence_store.add_tool_result_with_collection(
        session_id=session.session_id,
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "content": "retained source"},
    )
    session._compacted_evidence[record.id] = record

    first = {
        "id": "read-1",
        "name": COMPACTED_EVIDENCE_TOOL_NAME,
        "arguments": json.dumps({
            "evidence_id": record.id, "target": "OB-code",
            "purpose": "obligation_resolution", "offset": 0, "limit": 100,
        }),
    }
    assert session._execute_calls((first,)) is True
    assert "retained source" in session.conversation.events[-1]["content"]
    assert session.budget.snapshot().tool_calls == 0
    assert session._tool_call_evidence_ids["read-1"] == record.id

    repeated = {
        **first,
        "id": "read-2",
        "arguments": json.dumps({
            "evidence_id": record.id, "target": "OB-code",
            "purpose": "obligation_resolution", "offset": 5, "limit": 10,
        }),
    }
    assert session._execute_calls((repeated,)) is False
    assert "replayed_compacted" in session.conversation.events[-1]["content"]
    assert session.budget.snapshot().no_progress_streak == 0

    rejected = {
        "id": "read-3",
        "name": COMPACTED_EVIDENCE_TOOL_NAME,
        "arguments": json.dumps({
            "evidence_id": "evidence:not-compacted", "target": "OB-code",
            "purpose": "obligation_resolution",
        }),
    }
    session._execute_calls((rejected,))
    assert "not marked as compacted" in session.conversation.events[-1]["content"]


@pytest.mark.parametrize("budget,single_page", [(12_000, True), (3_000, False)])
def test_compacted_evidence_uses_normal_result_budget(budget, single_page):
    session = make_session(ScriptedGateway([]), max_tool_result_bytes=budget)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": ('é"\\' * 1_040) + ("tail" * 260)},
    )
    session._compacted_evidence[record.id] = record
    offset = 0
    recovered = ""
    for index in range(4):
        call = {
            "id": f"page-{index}", "name": COMPACTED_EVIDENCE_TOOL_NAME,
            "arguments": json.dumps({
                "evidence_id": record.id, "target": "OB-code",
                "purpose": "obligation_resolution", "offset": offset,
            }),
        }
        assert session._execute_calls((call,))
        body = session.conversation.events[-1]["content"]
        assert len(body.encode("utf-8")) <= budget
        page = json.loads(body)
        assert page["offset"] == offset
        recovered += page["content"]
        offset = page["next_offset"]
        if offset is None:
            break
        assert offset == len(recovered)
    assert recovered == record.content
    assert (index == 0) == single_page


def test_compacted_evidence_pages_make_progress_without_replaying_delivered_ranges():
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "a" * 8_000 + "tail"},
    )
    session._compacted_evidence[record.id] = record

    def read(offset, limit=4_000):
        progressed = session._execute_calls(({
            "id": f"read-{offset}-{limit}", "name": COMPACTED_EVIDENCE_TOOL_NAME,
            "arguments": json.dumps({
                "evidence_id": record.id, "target": "OB-code",
                "purpose": "obligation_resolution", "offset": offset, "limit": limit,
            }),
        },))
        return progressed, json.loads(session.conversation.events[-1]["content"])

    progressed, first = read(0)
    assert progressed
    assert first["content"] == record.content[:4_000]
    assert first["next_offset"] == 4_000
    progressed, second = read(first["next_offset"])
    assert progressed
    assert second["content"] == record.content[4_000:8_000]
    assert second["next_offset"] == 8_000
    assert second["limit"] == 4_000
    # A range spanning two delivered pages is still a duplicate.
    progressed, duplicate = read(2_000)
    assert not progressed
    assert duplicate["replayed_compacted"]
    assert session._compacted_evidence_reads == 2
    progressed, last = read(8_000)
    assert progressed
    assert last["content"] == record.content[8_000:]
    assert last["next_offset"] is None
    assert not last["truncated"]
    progressed, empty = read(len(record.content))
    assert not progressed
    assert empty["next_offset"] is None
    assert session._compacted_evidence_reads == 3
    assert session.budget.snapshot().tool_calls == 0
    assert session.budget.snapshot().no_progress_streak == 0

    # Compaction permits recovery again, but does not reset the read budget.
    session._compacted_evidence_generation += 1
    assert read(0)[0]
    progressed, exhausted = read(4_000)
    assert not progressed
    assert exhausted["error"] == "compacted evidence read budget exhausted"


@pytest.mark.parametrize(("first_offset", "expected_offset", "expected_end", "next_offset"), [
    (0, 1_000, 4_000, 4_000),
    (1_000, 0, 1_000, 2_000),
])
def test_compacted_evidence_partial_overlap_returns_only_unread_content(
    first_offset, expected_offset, expected_end, next_offset,
):
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "a" * 5_000},
    )
    session._compacted_evidence[record.id] = record
    arguments = {
        "evidence_id": record.id, "target": "OB-code",
        "purpose": "obligation_resolution",
    }
    session._read_compacted_evidence({**arguments, "offset": first_offset, "limit": 1_000})

    page = session._read_compacted_evidence({**arguments, "offset": 0, "limit": 4_000})

    assert page["offset"] == expected_offset
    assert page["content"] == record.content[expected_offset:expected_end]
    assert page["next_offset"] == next_offset
    assert session._compacted_evidence_reads == 2


def test_exploration_continues_through_fresh_compacted_pages_and_one_duplicate():
    gateway = ScriptedGateway([])
    session = make_session(gateway)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "a" * 5_000},
    )
    session._compacted_evidence[record.id] = record
    gateway.responses = [
        tool_call_response(COMPACTED_EVIDENCE_TOOL_NAME, {
            "evidence_id": record.id, "target": "OB-code",
            "purpose": "obligation_resolution", "offset": offset, "limit": 4_000,
        }, call_id=f"page-{index}")
        for index, offset in enumerate((0, 4_000, 4_000))
    ] + [checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])]
    session.budget.record_no_progress()

    result = session.explore()

    assert not result.degraded
    assert len(gateway.requests) == 4
    assert all(request.tools_enabled for request in gateway.requests)
    assert session._compacted_evidence_reads == 2


def test_compacted_evidence_requires_authorized_target_and_purpose():
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "retained"},
    )
    session._compacted_evidence[record.id] = record

    missing = session._read_compacted_evidence({"evidence_id": record.id})
    unknown = session._read_compacted_evidence({
        "evidence_id": record.id, "target": "invented",
        "purpose": "candidate_support",
    })

    assert missing["status"] == "error"
    assert unknown["status"] == "error"


def test_test_results_tool_materializes_only_matching_indexed_cases_as_evidence():
    indexed = ({
        "name": "tests.test_notes::test_request_changes",
        "status": "failed", "file": "tests/test_notes.py", "line": 12,
        "message": "expected REQUEST_CHANGES",
        "report": "pytest.xml", "workflow": "validate", "job": "pytest",
    }, {
        "name": "tests.test_notes::test_comment",
        "status": "passed", "file": "tests/test_notes.py", "line": 20,
        "message": "", "report": "pytest.xml",
        "workflow": "validate", "job": "pytest",
    })
    session = make_session(
        ScriptedGateway([]),
        test_results=indexed,
    )
    assert session.test_results is indexed
    assert session.evidence_store.snapshot().records == ()

    session._execute_calls(({
        "id": "tests-1",
        "name": TEST_RESULTS_TOOL_NAME,
        "arguments": json.dumps({"name_contains": "request_changes"}),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["status"] == "ok"
    assert result["count"] == 1
    assert result["tests"][0]["name"].endswith("test_request_changes")
    evidence_id = result["tests"][0]["evidence_id"]
    records = session.evidence_store.snapshot().records
    assert [record.id for record in records] == [evidence_id]
    assert records[0].category == "test-result"


def test_test_results_tool_is_not_advertised_without_seeded_cases():
    session = make_session(ScriptedGateway([]))

    assert TEST_RESULTS_TOOL_NAME not in {
        schema["name"] for schema in session.conversation.tool_schemas
    }


@pytest.mark.parametrize("suffix", ["x" * 150, '字\\"\n' * 60])
def test_test_result_byte_pagination_delivers_complete_records_without_skipping(suffix):
    tests = tuple({
        "name": f"test_{i}_{suffix}", "status": "failed" if i == 23 else "passed",
        "report": "module/" * 35 + "pytest.xml", "message": "",
    } for i in range(24))
    session = make_session(ScriptedGateway([]), test_results=tests, max_tool_result_bytes=2_000)
    offset, received = 0, []
    for page_number in range(24):
        session._execute_calls(({
            "id": f"tests-{page_number}", "name": TEST_RESULTS_TOOL_NAME,
            "arguments": json.dumps({"name_contains": "test_", "max_results": 50, "offset": offset}),
        },))
        event = session.conversation.events[-1]
        page = json.loads(event["content"])
        assert len(event["content"].encode("utf-8")) <= 2_000
        assert page["count"] == len(page["tests"]) > 0
        assert page["total_matches"] == 24
        received.extend(page["tests"])
        assert len(session.evidence_store.snapshot().records) == len(received)
        if page["next_offset"] is None:
            assert page["truncated"] is False
            break
        assert page["truncated"] is True
        assert page["next_offset"] == offset + page["count"]
        offset = page["next_offset"]
    assert [item["name"] for item in received] == [item["name"] for item in tests]
    assert received[-1]["status"] == "failed"
    assert len({item["evidence_id"] for item in received}) == 24


def test_oversized_test_result_is_explicitly_shortened_without_blocking_next_page():
    message = 'Failure "details" 字\n' * 300
    tests = ({"name": "test_large", "status": "failed", "message": message},
             {"name": "test_small", "status": "passed"})
    session = make_session(ScriptedGateway([]), test_results=tests, max_tool_result_bytes=1_000)
    session._execute_calls(({
        "id": "large-test", "name": TEST_RESULTS_TOOL_NAME,
        "arguments": json.dumps({"name_contains": "test_", "max_results": 50}),
    },))
    page = json.loads(session.conversation.events[-1]["content"])
    assert page["count"] == 1
    assert page["total_matches"] == 2
    assert page["next_offset"] == 1
    first = page["tests"][0]
    assert first["name"] == "test_large"
    assert first["status"] == "failed"
    assert first["truncated_fields"] == ["message"]
    assert message.startswith(first["message"])
    assert session.test_results[0]["message"] == message
    evidence = session.evidence_store.snapshot().get(first["evidence_id"])
    assert json.loads(evidence.content)["test"]["message"] == message
    next_page = session._read_test_results({"name_contains": "test_", "offset": 1})
    assert next_page["tests"][0]["name"] == "test_small"
    assert next_page["next_offset"] is None


def test_oversized_test_result_omits_paths_instead_of_presenting_partial_paths():
    test = {"name": "test_large_paths", "status": "passed",
            "file": "nested/" * 200 + "test.py", "report": "reports/" * 200 + "junit.xml"}
    session = make_session(ScriptedGateway([]), test_results=(test,), max_tool_result_bytes=500)
    session._execute_calls(({
        "id": "large-paths", "name": TEST_RESULTS_TOOL_NAME,
        "arguments": json.dumps({"name_contains": "test_"}),
    },))
    content = session.conversation.events[-1]["content"]
    page = json.loads(content)
    assert len(content.encode("utf-8")) <= 500
    assert page["count"] == page["total_matches"] == 1
    assert page["next_offset"] is None
    item = page["tests"][0]
    assert item["file"] == item["report"] == ""
    assert set(item["truncated_fields"]) == {"file", "report"}
    retained = json.loads(session.evidence_store.snapshot().get(item["evidence_id"]).content)
    assert retained["test"] == test


def test_test_result_page_reports_an_impossibly_small_budget_without_retaining_cases():
    session = make_session(ScriptedGateway([]),
                           test_results=({"name": "test_large", "status": "failed"},),
                           max_tool_result_bytes=200)
    session._execute_calls(({
        "id": "tiny-budget", "name": TEST_RESULTS_TOOL_NAME,
        "arguments": json.dumps({"name_contains": "test_"}),
    },))
    page = json.loads(session.conversation.events[-1]["content"])
    assert page["status"] == "error"
    assert "byte limit too small" in page["error"]
    assert session.evidence_store.snapshot().records == ()


@pytest.mark.parametrize("query", [
    {"name_contains": "absent"}, {"name_contains": "test_", "offset": 20},
])
def test_empty_test_result_page_does_not_offer_a_nonadvancing_offset(query):
    session = make_session(ScriptedGateway([]),
                           test_results=({"name": "test_one", "status": "passed"},),
                           max_tool_result_bytes=200)
    page = session._read_test_results(query)
    assert page["tests"] == []
    assert page["count"] == 0
    assert page["truncated"] is False
    assert page["next_offset"] is None


def test_empty_test_result_page_reports_a_budget_too_small_for_its_envelope():
    session = make_session(ScriptedGateway([]),
                           test_results=({"name": "test_one", "status": "passed"},),
                           max_tool_result_bytes=100)
    session._execute_calls(({
        "id": "tiny-empty-page", "name": TEST_RESULTS_TOOL_NAME,
        "arguments": json.dumps({"name_contains": "absent"}),
    },))
    content = session.conversation.events[-1]["content"]
    assert len(content.encode("utf-8")) <= 100
    page = json.loads(content)
    assert page["status"] == "error"
    assert "byte limit too small" in page["error"]


def test_context_pressure_defers_tool_calls_without_charging_or_deduplicating():
    session = make_session(ScriptedGateway([]), tool_calls=4)
    session._checkpoint_pressure_due = lambda *args, **kwargs: True
    call = {
        "id": "deferred-read",
        "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    }

    progressed = session._execute_calls((call,))

    payload = json.loads(session.conversation.events[-1]["content"])
    assert progressed is False
    assert payload == {
        "status": "deferred",
        "reason": "checkpoint_required",
        "retry_after_compaction": True,
    }
    assert session.budget.snapshot().tool_calls == 0
    assert session._successful_requests == {}
    assert session._tool_calls_deferred_for_checkpoint is True


def test_candidate_admission_rejects_the_same_consequence_gap_as_adjudication():
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id,
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "content": "changed implementation"},
        category="implementation",
        source="a.py",
    )

    payload, admitted = session._admit_candidate({
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches the invalid branch.",
        "severity": "major",
        "category": "correctness",
        "supporting_evidence_ids": [record.id],
        "contradicting_evidence_ids": [],
        "related_targets": ["O1"],
        "consequence_support": {
            "kind": "reachable_input_path",
            "input": "request timeout",
            "outcome": "The operation returns the wrong state",
        },
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    })

    assert admitted is False
    assert payload["failed_check"] == "reachable_input_path.condition"
    assert any("input, condition, and outcome" in hint for hint in payload["repair_hints"])


@pytest.mark.parametrize("nested", [False, True])
def test_affected_consumer_support_uses_evidence_ids_and_derives_paths(nested):
    obligations = (CoverageObligation(
        obligation_id="OB-redaction", origin="test", subject="source redaction",
        required_evidence_categories=("implementation",),
        scope=("scripts/redact.py", "pr_reviewer/tool_executors.py"),
    ),)
    assignment = SpecialistAssignment(
        assignment_id="assignment-redaction", objective="Review source redaction",
        primary_obligation_ids=("OB-redaction",), seed_paths=("scripts/redact.py",),
    )
    session = make_session(
        ScriptedGateway([]), obligations=obligations, assignment=assignment,
    )
    producer = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file",
        arguments={"path": "scripts/redact.py"},
        result={"status": "ok", "content": "password was removed from the key regex"},
        category="implementation", source="scripts/redact.py",
    )
    consumer = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file",
        arguments={"path": "pr_reviewer/tool_executors.py"},
        result={"status": "ok", "content": "return mask_source_secrets(content)"},
        category="implementation", source="pr_reviewer/tool_executors.py",
    )

    pair = {"producer_evidence_id": producer.id, "consumer_evidence_id": consumer.id}
    payload, admitted = session._admit_candidate({
        "claim": "Literal password assignments are no longer redacted.",
        "affected_location": "scripts/redact.py:40",
        "causal_chain": "The source redactor feeds tool output without matching password keys.",
        "severity": "major", "category": "security",
        "supporting_evidence_ids": [producer.id, consumer.id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "consequence_support": {
            "kind": "affected_consumer",
            **({"affected_consumer": pair} if nested else pair),
        },
        ("consequence" if nested else "user_visible_consequence"): "Literal passwords reach the review model unredacted.",
        "manual_validation": "Read a source fixture containing password=secret.",
    })

    assert admitted is True
    assert payload == {"accepted": True, "target": "C1"}
    rationale = session.candidate_findings[0].confidence_rationale
    assert "producer=scripts/redact.py" in rationale
    assert "consumer=pr_reviewer/tool_executors.py" in rationale
    assert "outcome=Literal passwords reach the review model unredacted." in rationale


@pytest.mark.parametrize("checkpoint", [False, True])
def test_behavioral_invariant_repair_retires_only_matching_rejection_lead(checkpoint):
    obligations = (
        CoverageObligation(
            obligation_id="OB-code", origin="component", subject="runtime",
            scope=("a.py",), satisfaction_predicates=("recorded_evidence",),
            recipe_invariants=("The operation preserves the requested state.",),
        ),
        CoverageObligation(obligation_id="OB-tests", origin="test", subject="tests"),
    )
    session = make_session(ScriptedGateway([]), obligations=obligations)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "return wrong_state"},
        category="implementation", source="a.py",
    )
    draft = {
        "claim": "The operation returns the wrong state.", "affected_location": "a.py:4",
        "causal_chain": "The changed branch returns the wrong state.", "severity": "major",
        "supporting_evidence_ids": [record.id], "related_targets": ["O1"],
        "user_visible_consequence": "The requested state is lost.",
        "manual_validation": "Check the returned state.",
        "consequence_support": {"kind": "violated_invariant", "obligation_target": "O1",
                                "contract": "invariant_index:9", "violation": "Wrong state is returned."},
    }
    feedback, accepted = session._admit_candidate(draft)
    assert not accepted
    assert "The operation preserves the requested state." in " ".join(feedback["repair_hints"])
    session._admit_candidate({**draft, "claim": "A different concern."})
    assert len(session._defect_leads) == 2
    repaired = {**draft, "consequence_support": {
        **draft["consequence_support"], "contract": "invariant_index:0",
    }}
    if checkpoint:
        rejected = session._retain_checkpoint_candidates(
            {"new_candidates": [{**repaired, "candidate_id": "fixed"}]},
            {record.id: record}, {"OB-code", "OB-tests"}, account_rejections=True,
        )
        assert not rejected
        assert len(session.candidate_findings) == 1
    else:
        _, accepted = session._admit_candidate(repaired)
        assert accepted  # Includes the same consequence authorization used at final adjudication.
    assert len(session._defect_leads) == 1
    assert "A different concern." in session._defect_leads[0]["summary"]
    session._admit_candidate(draft)
    assert len(session._defect_leads) == 1


def test_candidate_rejection_identifies_acceptable_evidence_and_failed_predicate():
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "content": "changed implementation"},
        category="implementation", source="a.py",
    )

    payload, admitted = session._admit_candidate({
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches the invalid branch.",
        "severity": "major", "category": "correctness",
        "supporting_evidence_ids": [record.id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "consequence_support": {
            "kind": "affected_consumer",
            "producer_evidence_id": record.id,
            "consumer_evidence_id": "evidence:not-retained",
            "outcome": "The operation returns the wrong state.",
        },
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    })

    assert admitted is False
    assert payload["failed_check"] == "affected_consumer.consumer_evidence_id"
    assert payload["acceptable_evidence"] == [{
        "evidence_id": record.id, "source_path": "a.py",
    }]
    assert any(record.id in hint and "a.py" in hint for hint in payload["repair_hints"])


def test_candidate_repair_includes_pathless_tests_not_truncated_proof():
    session = make_session(ScriptedGateway([]))
    test = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="ci_test_results", arguments={"name": "test_cursor"},
        result={"status": "ok", "content": "test_cursor failed: expected 2, got 3"},
        category="test-result", source="retained-tool-result",
    )
    pom = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "pom.xml"},
        result={"status": "ok", "content": "<project>"}, category="implementation", source="pom.xml",
    )
    pom = replace(pom, truncated=True)
    diagnostic = session._candidate_rejection_diagnostic(
        "consequence-not-supported", retained={test.id: test, pom.id: pom}, lead="",
        candidate={"supporting_evidence_ids": [test.id, pom.id]},
    )
    assert [item["evidence_id"] for item in diagnostic["acceptable_evidence"]] == [test.id]
    assert diagnostic["acceptable_evidence"][0]["test_name"] == "test_cursor"
    assert any(pom.id in hint and "truncated" in hint for hint in diagnostic["repair_hints"])
    assert any("pom.xml" in hint and "offset" in hint for hint in diagnostic["repair_hints"])


@pytest.mark.parametrize("field", ["claim", "title", "description"])
def test_checkpoint_admits_nested_candidate_drafts_without_shape_repair(field):
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-nested", "name": "read_file", "arguments": json.dumps({"path": "a.py"}),
    },))
    raw = json.loads(candidate_checkpoint_response(["nested-defect"]).text)
    draft = raw["new_candidates"][0]
    original_claim = draft.pop("claim")
    draft[field] = original_claim
    if field != "title":
        draft["title"] = "Brief heading"
    assert not _candidate_retention_signal(json.dumps(raw)).missing_claims
    assert not _candidate_retention_signal(json.dumps(raw)).unidentified_shapes
    raw["new_candidates"] = []
    raw["obligation_updates"] = [{
        "target": "O1", "disposition": "covered", "reason": "Implementation inspected.",
        "evidence_ids": draft["supporting_evidence_ids"], "next_actions": [],
        "defect_assessment": {"result": "candidates", "summary": "Defect identified.",
                              "candidate_drafts": [draft]},
    }]
    assert session._checkpoint_from_text(json.dumps(raw)) is not None
    assert len(session.candidate_findings) == 1
    assert session.candidate_findings[0].claim == original_claim
    raw["new_candidates"] = [draft]
    assert session._checkpoint_from_text(json.dumps(raw)) is not None
    assert len(session.candidate_findings) == 1
    assert not session.gateway.requests
    invalid = dict(draft, candidate_id="invalid-nested")
    invalid.pop("severity")
    raw["obligation_updates"][0]["defect_assessment"]["candidate_drafts"] = [invalid]
    assert session._checkpoint_from_text(json.dumps(raw)) is not None
    assert len(session.candidate_findings) == 1
    assert len(session._last_checkpoint_rejections) == 1
    assert "severity" in session._last_checkpoint_rejections[0].reason


def test_completed_followup_checkpoint_does_not_resume_stale_actions():
    response = checkpoint_response(
        inspected=[], unresolved=[], obligation_updates=[{
            "target": "O2", "disposition": "blocked", "reason": "Needs author confirmation.",
            "evidence_ids": [], "next_actions": [],
        }],
    )
    session = make_session(ScriptedGateway([response]))
    for target in session.obligation_assessments.handles():
        session.obligation_assessments.propose(
            target=target, disposition="unresolved", reason="Consumer inspection remains.",
            evidence_ids=(), next_actions=("Read the consumer.",), evidence=session.evidence_store.snapshot(),
            eligible=lambda record, obligation: True,
        )
    session.apply_coverage_feedback(["OB-tests"])
    result = session._checkpoint_and_resume("context-pressure")
    assert not result.degraded
    assert len(session.gateway.requests) == 1
    assert not session._last_checkpoint_should_resume


@pytest.mark.parametrize("pending_lead", (False, True))
def test_completed_assignment_checkpoint_only_resumes_for_selected_unfinished_lead(pending_lead):
    done = checkpoint_response(
        inspected=[], unresolved=[], proposed_next_actions=["An obsolete private todo"],
        unknowns=["A documented external limitation"],
        obligation_updates=[{
            "target": target, "disposition": "blocked", "reason": "Requires unavailable runtime access.",
            "evidence_ids": [], "next_actions": [],
        } for target in ("O1", "O2")],
    )
    gateway = ScriptedGateway([done, done] if pending_lead else [done])
    session = make_session(gateway, max_context_tokens=100_000)
    if pending_lead:
        session._assigned_investigation_lead_ids.add("selected-lead")
    result = session._checkpoint_and_resume("context-pressure")
    assert not result.degraded
    assert [request.tools_enabled for request in gateway.requests] == (
        [False, True] if pending_lead else [False]
    )
    assert session._last_checkpoint_should_resume is pending_lead


@pytest.mark.parametrize("correction_kind", ("invalid", "rejected", "omitted", "tool_call"))
def test_completion_guard_preserves_rejected_correction_work(correction_kind):
    rejected = {"target": "O1", "disposition": "covered", "reason": "Everything works.",
                "evidence_ids": [], "next_actions": []}
    correction = {
        "invalid": invalid_response("not-json"),
        "rejected": invalid_response(json.dumps({"obligation_updates": [rejected]})),
        "omitted": invalid_response('{"obligation_updates": []}'),
        "tool_call": tool_call_response("read_file", {"path": "a.py"}, call_id="forbidden-correction-read"),
    }[correction_kind]
    session = make_session(ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=[], obligation_updates=[rejected]), correction,
    ]), max_context_tokens=100_000)
    for target in ("O1", "O2"):
        assert session.obligation_assessments.propose(
            target=target, disposition="blocked", reason="Runtime access is unavailable.",
            evidence_ids=(), next_actions=(), evidence=session.evidence_store.snapshot(),
            eligible=lambda *_: True,
        ).accepted
    result = session.request_checkpoint("context-pressure", disposition="compact_resume")
    assert not result.degraded
    assert session._last_checkpoint_should_resume
    assert "resume_skipped" not in result.finalization_diagnostics[-1]
    assert result.finalization_diagnostics[-1]["compaction_level"] == "regular"
    assert not session.conversation.open_tool_call_ids()
    assert not any(event.get("kind") == "assistant_tool_calls" for event in session.conversation.events)


@pytest.mark.parametrize("explored", (False, True))
def test_compaction_only_completes_partial_followup_after_exploration(explored):
    session = make_session(ScriptedGateway([]), max_context_tokens=100_000)
    record = session.evidence_store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "tests/test_a.py"},
        result={"status": "ok", "content": "test source, execution provenance still unknown"},
        category="tests",
    )
    partial = checkpoint_response(inspected=[], unresolved=["OB-code"], obligation_updates=[{
        "target": "O2", "disposition": "partially_covered", "reason": "Provenance still needs checking.",
        "evidence_ids": [record.id], "next_actions": ["Check the test report provenance."],
    }])
    done = checkpoint_response(inspected=[], unresolved=["OB-code"], obligation_updates=[{
        "target": "O2", "disposition": "blocked", "reason": "No retained report has provenance metadata.",
        "evidence_ids": [], "next_actions": [],
    }])
    session.gateway.responses = [partial, partial, done] if explored else [partial, done]
    assert session.obligation_assessments.propose(
        target="O2", disposition="partially_covered", reason="Provenance still needs checking.",
        evidence_ids=(record.id,), next_actions=("Check the test report provenance.",),
        evidence=session.evidence_store.snapshot(), eligible=lambda *_: True,
    ).accepted
    session.apply_coverage_feedback(["OB-tests"])
    if explored:
        # A legitimate conclusion can use retained evidence without any tool call.
        session.explore()
    result = session._checkpoint_and_resume("context-pressure")
    assert not result.degraded
    if explored:
        assert [request.tools_enabled for request in session.gateway.requests] == [True, False]
        assert not session._last_checkpoint_should_resume
        return
    assert [request.tools_enabled for request in session.gateway.requests] == [False, True]
    continuation = json.loads(session.gateway.requests[1].messages)[-1]["content"]
    assert "already recorded" not in continuation
    assert "first investigate" in continuation
    assert "Check the test report provenance." not in continuation


def test_prefill_incompatibility_is_shared_between_sessions_not_gateways():
    error = ModelRequestError("provider rejected request", status=500,
                             body="Assistant response prefill is incompatible with enable_thinking.")
    done = checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])
    gateway = ScriptedGateway([error, done, done])
    first, second = make_session(gateway), make_session(gateway)
    for session in (first, second):
        session.conversation.add_assistant_turn(reasoning="Continue investigation", content="Partial", calls=())
        session.explore()
    assert json.loads(gateway.requests[2].messages)[-1]["role"] == "user"
    other_gateway = ScriptedGateway([done])
    other = make_session(other_gateway)
    other.conversation.add_assistant_turn(reasoning="Continue investigation", content="Partial", calls=())
    other.explore()
    assert json.loads(other_gateway.requests[0].messages)[-1]["role"] == "assistant"


@pytest.mark.parametrize("proof,expected", [
    ({"kind": "violated_invariant", "obligation_target": "O1", "contract": "permissions must suffice", "violation": "wrong result"}, "exact selector"),
    ({"kind": "violated_invariant", "obligation_target": "O1", "contract": "predicate_index:99", "violation": "wrong result"}, "available for O1"),
    ({"kind": "violated_invariant", "obligation_target": "O99", "contract": "subject", "violation": "wrong result"}, "related assigned"),
    ({"kind": "failing_behavioral_test", "test": "test_state", "observed": "failed"}, "CI execution record"),
    ({"kind": "affected_consumer", "producer_evidence_id": "bad", "consumer_evidence_id": "bad"}, "exact supporting_evidence_id"),
    ({"kind": "contradicting_evidence", "conflict": "opposite results"}, "contradicts"),
    ({"kind": "reachable_input_path", "input": "unrelated request", "condition": "timeout expires", "outcome": "network unavailable"}, "shared terms"),
    ({"kind": "invented"}, "use one of"),
])
def test_proof_rejections_explain_actual_repair_in_tool_and_checkpoint_paths(proof, expected):
    session = make_session(ScriptedGateway([]))
    records = [session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": path},
        result={"status": "ok", "content": "implementation"}, category="implementation", source=path,
    ) for path in ("a.py", "tests/test_a.py")]
    draft = {
        "claim": "Changed branch returns the wrong state.", "affected_location": "a.py:4",
        "causal_chain": "Changed state reaches the invalid branch.", "severity": "major",
        "supporting_evidence_ids": [records[0].id], "contradicting_evidence_ids": [records[1].id],
        "related_targets": ["O1"], "consequence_support": proof,
        "user_visible_consequence": "Operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    feedback, accepted = session._admit_candidate(draft)
    assert not accepted
    assert expected in " ".join(feedback["repair_hints"])
    checkpoint_draft = {**draft, "candidate_id": "draft-1", "related_obligation_ids": ["O1"]}
    checkpoint_draft.pop("related_targets")
    candidate, reason = session._candidate_from_checkpoint(
        checkpoint_draft, retained={r.id: r for r in records}, assigned={"OB-code", "OB-tests"},
    )
    assert candidate is None
    assert expected in reason
    assert session._snapshot().candidate_admission_statistics == {
        "proposal_attempts": 2, "admission_rejected_attempts": 2, "admission_passed_attempts": 0,
    }


@pytest.mark.parametrize("severity,expected", [("low", "minor"), ("medium", "minor"), ("high", "major")])
def test_complete_paginated_diff_is_usable_for_local_candidate_proof(severity, expected):
    session = make_session(ScriptedGateway([]))
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_pr_diff", arguments={"path": "a.py"},
        result={"status": "ok", "result": {
            "patch": "+changed state reaches invalid branch\n",
            "range": {"offset": 1, "lines": 1, "returned_lines": 1,
                      "next_offset": 2, "truncated": True, "has_more": True},
        }},
        category="implementation", source="a.py",
    )
    feedback, accepted = session._admit_candidate({
        "claim": "Changed branch returns the wrong state.", "affected_location": "a.py:4",
        "causal_chain": "Changed state reaches the invalid branch.", "severity": severity,
        "supporting_evidence_ids": [record.id], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "Operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    })
    assert accepted, feedback
    assert session.candidate_findings[0].severity == expected
    from pr_reviewer.specialist_runtime.adjudication import merge_evidence_options
    assert merge_evidence_options(session.candidate_findings[0], {record.id: record}) == (record.id,)
    assert not merge_evidence_options(session.candidate_findings[0], {record.id: replace(record, source_range=None)})


@pytest.mark.parametrize("line,expected", [(4, "a.py:4"), (5, "a.py"), (True, "a.py"), (None, "a.py")])
def test_optional_anchor_repair_preserves_full_candidate(line, expected):
    session = make_session(ScriptedGateway([]))
    session.evidence_store = EvidenceStore(added_lines={"a.py": frozenset({1, 4})})
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "changed state reaches invalid branch"},
        category="implementation", source="a.py",
    )
    feedback, accepted = session._admit_candidate({
        "claim": "Changed branch returns the wrong state.", "affected_location": "a.py",
        "causal_chain": "Changed state reaches the invalid branch.", "severity": "major",
        "supporting_evidence_ids": [record.id], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "Operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    })
    assert accepted and "added_line" in feedback["anchor_hint"]
    assert feedback["added_lines"] == [1, 4]
    assert "changed example" in feedback["anchor_hint"]
    original, = session.candidate_findings
    response = candidate_update_checkpoint_response(updates=[
        {"candidate_id": "C1", "status": "active", "added_line": line},
    ])
    assert session._checkpoint_from_text(response.text, require_complete_pending=False)
    assert session.candidate_findings == (replace(original, affected_location=expected),)
    assert "repair_candidate_line" in feedback["anchor_hint"]
    for index, value in enumerate((5, 4, 1)):
        turn = tool_call_response("repair_candidate_line", {"target": "C1", "added_line": value}, f"fix{index}")
        session.conversation.add_assistant_turn(reasoning="", content="", calls=turn.tool_calls)
        session._execute_calls(turn.tool_calls)
    assert session.candidate_findings == (replace(original, affected_location="a.py:4"),)


@pytest.mark.parametrize("repair", ["none", "valid", "malformed", "different"])
def test_verification_can_drop_original_and_report_a_different_supported_failure(repair):
    gateway = ScriptedGateway([])
    session = make_session(gateway, tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    record = seed_successful_tool_exchange(session, call_id="verification", path="a.py", content="contents:a.py")
    draft = json.loads(candidate_checkpoint_response(["new"]).text)["new_candidates"][0]
    for key in ("candidate_id", "root_cause_fingerprint", "related_obligation_ids"):
        draft.pop(key)
    draft["supporting_evidence_ids"] = [record.id]
    submitted = draft if repair == "none" else {**draft, "consequence_support": {"supported": True}}
    gateway.responses.append(invalid_response(json.dumps({
        "outcome": "drop", "conclusion": "The original branch is unreachable.",
        "evidence_ids": [record.id], "new_candidate": submitted,
    })))
    if repair != "none":
        fixed = {**draft, "claim": "Unrelated" if repair == "different" else draft["claim"]}
        gateway.responses.append(invalid_response("bad" if repair == "malformed" else json.dumps(fixed)))
    result, decision = session.verify_candidate(SimpleNamespace(
        claim="Wrong value", affected_location="a.py:4", causal_chain="Missing check",
        user_visible_consequence="Wrong state", supporting_evidence_ids=(), related_obligation_ids=("OB-code",),
    ), "Can the branch run?")
    assert decision["outcome"] == "drop"
    assert len(gateway.requests) == (1 if repair == "none" else 2)
    if repair != "none":
        assert not gateway.requests[-1].tools_enabled
    diagnostic = result.report["defect_synthesis"]
    if repair in ("malformed", "different"):
        assert diagnostic["status"] == "unreported"
        assert diagnostic["claim"] == draft["claim"]
        assert not session.candidate_findings
        return
    assert diagnostic["status"] == ("accepted" if repair == "none" else "repaired")
    finding, = session.candidate_findings
    assert finding.claim == draft["claim"] and finding.related_obligation_ids == ("OB-code",)
    assert result.advertised_tools == ("read_file",)


def test_supplementary_candidate_text_is_preserved_without_replacing_proof():
    session = make_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(session, call_id="extras", path="a.py", content="contents:a.py")
    draft = json.loads(candidate_checkpoint_response(["extra"]).text)["new_candidates"][0]
    draft.update(trigger="Retry", expected="One change", actual="Two changes",
                 remediation="Guard the write", supporting_evidence_ids=[record.id])
    draft["consequence_support"].pop("kind")
    receipt, admitted = session._admit_candidate({**draft, "causal_chain": ""})
    assert not admitted and "Unreported" in receipt["report_status"]
    assert not session._admit_candidate({**draft, "consequence_support": {"actual": "Two changes"}})[1]
    assert session._admit_candidate(draft)[1]
    finding, = session.candidate_findings
    assert "Guard the write" in finding.manual_validation
    assert "Two changes" in finding.manual_validation


def test_verification_can_read_past_five_turns_and_repairs_textual_tool_call():
    gateway = ScriptedGateway([
        *(tool_call_response("read_file", {"path": f"module{i}.py"}) for i in range(6)),
        invalid_response("<tool_call>read_file</tool_call>"),
        invalid_response('{"outcome":"keep_verification","conclusion":"Missing contract","evidence_ids":[]}'),
    ])
    session = make_session(gateway, model_turns=8, tool_calls=10,
                           tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    result, decision = session.verify_candidate(SimpleNamespace(
        claim="Wrong value", affected_location="a.py:4", causal_chain="Missing check",
        user_visible_consequence="Wrong state", supporting_evidence_ids=(),
    ), "Is the input validated?")
    assert result.budget.tool_calls == 6
    assert decision["conclusion"] == "Missing contract"
    assert "Tools are disabled" in gateway.requests[-1].messages


def test_verification_pass_only_uses_read_tools():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        invalid_response('{"outcome":"keep_verification","conclusion":"Inconclusive","evidence_ids":[]}'),
    ])
    session = make_session(gateway, tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    result, decision = session.verify_candidate(SimpleNamespace(
        claim="Wrong value", affected_location="a.py:4", causal_chain="Missing check",
        user_visible_consequence="Wrong state", supporting_evidence_ids=(),
    ), "Is the input validated?")
    assert decision["outcome"] == "keep_verification"
    assert result.advertised_tools == ("read_file",)
    assert result.budget.tool_calls == 1
    assert "Is the input validated?" in gateway.requests[0].messages
    assert "contents:a.py" in gateway.requests[1].messages


def test_truncated_proof_is_identified_instead_of_generic_authorization_failure():
    session = make_session(ScriptedGateway([]))
    session.evidence_store = EvidenceStore(max_content_bytes=100)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "content": "implementation " * 1000},
        category="implementation", source="a.py",
    )
    assert record.truncated
    feedback, accepted = session._admit_candidate({
        "claim": "Changed branch returns the wrong state.", "affected_location": "a.py:4",
        "causal_chain": "Changed state reaches the invalid branch.", "severity": "major",
        "supporting_evidence_ids": [record.id], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "Operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    })
    assert not accepted
    assert feedback["failed_check"] == "consequence_support.evidence_completeness"
    assert any(record.id in hint and "complete bounded excerpt" in hint for hint in feedback["repair_hints"])
    assert "narrower complete excerpt" in str(feedback["repair_hints"])
    pending, = session._snapshot().pending_candidate_drafts
    assert pending["draft"]["manual_validation"] == "Run the state transition test."
    assert pending["evidence_ids"] == (record.id,)
    session.retire_research_drafts((pending["lead"],))
    assert not session._snapshot().pending_candidate_drafts
    session._synthesize_defect_leads()
    assert not session.gateway.requests
    rejection = session._snapshot().candidate_rejections[0]
    assert rejection["claim"] == "Changed branch returns the wrong state."
    assert rejection["evidence_ids"] == (record.id,)
    assert "evidence_completeness" in rejection["reason"]


def test_search_proof_rejection_tells_specialist_to_fetch_source():
    session = make_session(ScriptedGateway([]))
    records = [session.evidence_store.add_tool_result(
        session_id=session.session_id, tool=tool, arguments={"path": "a.py"},
        result={"status": "ok", "content": "implementation"}, source="a.py",
    ) for tool in ("read_file", "web_search")]
    draft = {
        "claim": "Changed branch returns the wrong state.", "affected_location": "a.py:4",
        "causal_chain": "Changed state reaches the invalid branch.", "severity": "major",
        "supporting_evidence_ids": [r.id for r in records], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "Operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    feedback, accepted = session._admit_candidate(draft)
    assert not accepted
    assert "fetch" in " ".join(feedback["repair_hints"])
    checkpoint_draft = {**draft, "candidate_id": "draft-1", "related_obligation_ids": ["O1"]}
    checkpoint_draft.pop("related_targets")
    candidate, reason = session._candidate_from_checkpoint(
        checkpoint_draft,
        retained={r.id: r for r in records}, assigned={"OB-code", "OB-tests"},
    )
    assert candidate is None
    assert "discovery-only-evidence" in reason


def test_delegation_rejects_old_single_source_format():
    session = make_session(ScriptedGateway([]))
    result, _, _ = session._execute_delegated_summary(
        {"tool_name": "read_file", "arguments": {"path": "a.py"},
         "target": "inputs", "question": "Which inputs exist?"},
        timeout=10, requested_obligation_ids=(), requested_targets=(),
    )
    assert "tool_requests" in result["error"]


def test_reworded_checkpoint_does_not_count_as_semantic_progress():
    session = make_session(ScriptedGateway([]))
    first = SessionCheckpoint(
        session_id=session.session_id, state=SessionState.CHECKPOINT,
        working_summary="Checked delivery behavior.", completed_steps=("Read a.py",),
        proposed_next_actions=("Inspect the consumer",),
    )
    second = replace(
        first, working_summary="Delivery behavior was checked in detail.",
        completed_steps=("Inspected a.py",),
        proposed_next_actions=("Read the downstream consumer next",),
    )

    assert session._checkpoint_progress_fingerprint(first) == (
        session._checkpoint_progress_fingerprint(second)
    )


def test_stop_disposition_pass_keeps_checkpoint_and_accepts_valid_siblings():
    gateway = ScriptedGateway([invalid_response(json.dumps({
        "obligation_updates": [
            {"target": "O1", "disposition": "blocked", "reason": "Source unavailable",
             "evidence_ids": [], "next_actions": []},
            {"target": "O2", "disposition": "covered", "reason": "Looks fine",
             "evidence_ids": [], "next_actions": []},
        ],
    }))])
    session = make_session(gateway)
    checkpoint = session._checkpoint_from_text(json.dumps({
        "unresolved": ["O1", "O2"], "obligation_updates": [],
        "working_summary": "Checked the changed behavior.",
        "completed_steps": ["Read the changed implementation"],
        "proposed_next_actions": ["Check the missing source"],
    }))
    assert checkpoint is not None
    session.latest_checkpoint = session._last_valid_checkpoint = checkpoint

    session.settle_for_scheduling()
    # A scheduler retry that cannot start exploration must not buy another
    # accounting attempt during finalization.
    lease = session.lease
    session.lease = SessionLease(RunPhase.FOLLOWUP, deadline_at=0.0)
    with pytest.raises(TimeoutError):
        session.explore()
    session.lease = lease
    session._settle_pending_obligations("completion")

    assert len(gateway.requests) == 1
    assert gateway.requests[0].tools_enabled is False
    assert session.obligation_assessments.assessment("O1").disposition.value == "blocked"
    assert session.obligation_assessments.assessment("O2").disposition.value == "pending"
    assert session.latest_checkpoint.working_summary == checkpoint.working_summary
    assert session.latest_checkpoint.completed_steps == checkpoint.completed_steps
    assert session.latest_checkpoint.evidence_ids == checkpoint.evidence_ids
    assert session.latest_checkpoint.candidate_finding_ids == checkpoint.candidate_finding_ids
    diagnostic = session._disposition_pass_diagnostics[-1]
    assert diagnostic["results"][0]["accepted"] is True
    assert "evidence" in diagnostic["results"][1]["reason"]
    assert gateway.requests[0].response_schema["required"] == ["obligation_updates"]


@pytest.mark.parametrize("operation", ["checkpoint", "accounting"])
def test_unadmitted_structured_prompt_does_not_pollute_history(operation):
    gateway = ScriptedGateway([])
    session = make_session(gateway, max_context_tokens=100)
    session._last_valid_checkpoint = session.latest_checkpoint
    before = list(session.conversation.events)
    if operation == "checkpoint":
        session.request_checkpoint("interrupted-exploration")
    else:
        session._settle_pending_obligations("completion")
    assert not gateway.requests
    assert session.conversation.events == before


def test_accounting_batches_large_scopes_without_repeating_path_catalogs():
    obligations = tuple(CoverageObligation(
        obligation_id=f"OB-{i}", origin="test", subject=f"behavior {i}",
        scope=tuple(f"src/long/component/path/module{j}.py" for j in range(200)),
        seed_hints=tuple(f"tests/module{j}.py" for j in range(200)),
    ) for i in range(6))
    assignment = SpecialistAssignment(
        assignment_id="large", objective="Review behavior",
        primary_obligation_ids=tuple(o.id for o in obligations),
    )
    def respond(targets):
        return invalid_response(json.dumps({"obligation_updates": [
            {"target": t, "disposition": "blocked", "reason": "Required source unavailable",
             "evidence_ids": [], "next_actions": []} for t in targets
        ]}))
    gateway = ScriptedGateway([respond(["O1", "O2", "O3", "O4"]), respond(["O5", "O6"])])
    session = make_session(gateway, obligations=obligations, assignment=assignment)
    session._last_valid_checkpoint = session.latest_checkpoint
    session._settle_pending_obligations("completion")
    assert len(gateway.requests) == 2
    assert all(a.disposition.value == "blocked" for a in session.obligation_assessments.assessments())


def test_failed_checkpoint_defers_accounting_until_checkpoint_recovery():
    gateway = ScriptedGateway([TimeoutError("phase cutoff")])
    session = make_session(gateway)
    session._last_valid_checkpoint = session.latest_checkpoint
    session.request_checkpoint("context-pressure")
    session.settle_for_scheduling()
    assert len(gateway.requests) == 1
    assert not session._disposition_pass_diagnostics


@pytest.mark.parametrize("remaining_turns", [1, 2])
def test_final_accounting_survives_cutoff_without_exceeding_session_cap(remaining_turns):
    disposition = invalid_response(json.dumps({"obligation_updates": [
        {"target": "O1", "disposition": "blocked", "reason": "Source unavailable",
         "evidence_ids": [], "next_actions": []},
    ]}))
    gateway = ScriptedGateway(
        ([TimeoutError("initial phase cutoff")] if remaining_turns == 2 else [])
        + [disposition],
    )
    session = make_session(gateway, model_turns=32)
    checkpoint = session._checkpoint_from_text(json.dumps({
        "unresolved": ["O1", "O2"], "obligation_updates": [],
        "working_summary": "Retained substantive behavioral checks.",
        "completed_steps": ["Checked changed contracts"],
        "proposed_next_actions": ["Check the missing source"],
    }))
    assert checkpoint is not None
    session.latest_checkpoint = session._last_valid_checkpoint = checkpoint
    for _ in range(32 - remaining_turns):
        session.budget.reserve_model_turn()

    session.settle_for_scheduling()
    assert session.budget.remaining_model_turns() == 1
    assert session.obligation_assessments.assessment("O1").disposition.value == "pending"
    if remaining_turns == 2:
        session.mark_exploration_interrupted()
    session.lease = SessionLease(RunPhase.FINALIZATION, time.monotonic() + 60)
    result = session.finalize()

    assert session.finalize() is result
    assert result.budget.model_turns == 32
    assert session.obligation_assessments.assessment("O1").disposition.value == "blocked"
    assert session.obligation_assessments.assessment("O2").disposition.value == "pending"
    assert result.checkpoint.working_summary == checkpoint.working_summary
    assert len(gateway.requests) == remaining_turns
    assert all(request.response_schema["required"] == ["obligation_updates"]
               and not request.tools_enabled for request in gateway.requests)


@pytest.mark.parametrize("failure", ["timeout", "global-limit", "session-limit"])
def test_final_accounting_retry_is_bounded_and_keeps_unassessed_work_pending(failure):
    gateway = ScriptedGateway([TimeoutError("phase cutoff"), TimeoutError("final cutoff")])
    session = make_session(gateway)
    session._last_valid_checkpoint = session.latest_checkpoint
    global_budget = BudgetLedger(BudgetLimits(model_turns=1, tool_calls=1, recoveries=1))
    if failure == "global-limit":
        session.bind_global_budget_admission_handler(
            lambda kind, count: global_budget.reserve_model_turn(),
        )
    session.settle_for_scheduling()
    session.mark_exploration_interrupted()
    if failure == "session-limit":
        while session.budget.remaining_model_turns():
            session.budget.reserve_model_turn()
    result = session.finalize()

    assert session.finalize() is result
    assert len(gateway.requests) == (2 if failure == "timeout" else 1)
    assert all(item.disposition.value == "pending"
               for item in session.obligation_assessments.assessments())
    assert session._disposition_pass_diagnostics[-1]["status"] == "unavailable"
    if failure == "global-limit":
        assert global_budget.snapshot().model_turns == 1
        assert result.budget.model_turns == 1


def test_accounting_timeout_does_not_skip_recovery_of_later_interrupted_exploration():
    gateway = ScriptedGateway([
        TimeoutError("accounting cutoff"), TimeoutError("exploration cutoff"),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway)
    session._last_valid_checkpoint = session.latest_checkpoint
    session.settle_for_scheduling()
    with pytest.raises(TimeoutError, match="exploration cutoff"):
        session.explore()
    session.mark_exploration_interrupted()
    session.finalize()

    assert len(gateway.requests) == 3
    assert gateway.requests[-1].messages_contain("Checkpoint reason: interrupted-exploration.")


def test_stop_disposition_prompt_supplies_changed_scope_not_reference_paths():
    obligation = CoverageObligation(
        obligation_id="OB-code", origin="component", subject="publishing",
        scope=("a.py",), seed_hints=("tests/test_a.py", "other/**"),
    )
    gateway = ScriptedGateway([invalid_response('{"obligation_updates":[]}')])
    session = make_session(gateway, obligations=(obligation,))
    session._settle_obligation_batch("exploration-stopped", ["O1"])
    prompt = next(event["content"] for event in session.conversation.events
                  if event.get("kind") == "user" and "pending_obligations" in event.get("content", ""))
    packet = json.loads(prompt[prompt.index('{'):])
    assert packet["pending_obligations"][0]["owned_changed_paths"] == ["a.py"]
    assert packet["pending_obligations"][0]["owned_changed_path_count"] == 1
    assert "unchanged" in packet["response_schema"]["properties"]["obligation_updates"]["items"]["properties"]["omitted_paths"]["description"]


def test_invalid_stop_disposition_response_preserves_checkpoint():
    gateway = ScriptedGateway([invalid_response("<tool_call>")])
    session = make_session(gateway)
    checkpoint = replace(session.latest_checkpoint, working_summary="Retain this memory")
    session.latest_checkpoint = session._last_valid_checkpoint = checkpoint

    session._settle_pending_obligations("completion")

    assert session.latest_checkpoint is checkpoint
    assert all(item.disposition.value == "pending"
               for item in session.obligation_assessments.assessments())
    assert session._disposition_pass_diagnostics[-1]["status"] == "invalid"


def test_stop_disposition_pass_preserves_retained_candidates_and_evidence():
    session, gateway = _session_with_retained_candidate([
        invalid_response(json.dumps({"obligation_updates": [
            {"target": "O2", "disposition": "blocked", "reason": "Test source unavailable",
             "evidence_ids": [], "next_actions": []},
        ]})),
    ])
    previous = session.latest_checkpoint
    candidates = session.candidate_findings
    session.latest_checkpoint = replace(previous, unknowns=(*previous.unknowns, "retained-warning"))

    result = session.settle_for_scheduling()
    session.finalize()

    assert len(gateway.requests) == 3
    assert result.checkpoint.candidate_finding_ids == previous.candidate_finding_ids
    assert result.checkpoint.evidence_ids == previous.evidence_ids
    assert session.candidate_findings == candidates
    assert "retained-warning" in result.checkpoint.unknowns
    assert result.checkpoint.working_summary == previous.working_summary
    assert session.obligation_assessments.assessment("O2").disposition.value == "blocked"


def test_compaction_without_valid_checkpoint_keeps_assistant_analysis():
    session = make_session(ScriptedGateway([]), max_context_tokens=1_000)
    session.conversation.add_assistant_text("old conclusion: " + ("x" * 5_000))
    session.conversation.add_assistant_text("new conclusion: " + ("y" * 5_000))
    before = json.loads(json.dumps(session.conversation.events))

    session._compact_conversation()

    assert session.conversation.events == before


@dataclass(frozen=True)
class RecordedRequest:
    messages: str
    tools_enabled: bool
    deadline_at: float | None
    max_tokens: int
    ephemeral_user_note: str | None
    reasoning_effort: str | None
    response_schema: dict | None
    thinking_budget_tokens: int | None = None

    def messages_contain(self, value):
        return value in self.messages


class ScriptedGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, request):
        self.requests.append(RecordedRequest(
            messages=json.dumps(request.conversation._render_openai_messages()),
            tools_enabled=request.tools_enabled,
            deadline_at=request.deadline_at,
            max_tokens=request.max_tokens,
            ephemeral_user_note=request.ephemeral_user_note,
            reasoning_effort=request.reasoning_effort,
            response_schema=request.response_schema,
            thinking_budget_tokens=getattr(request, "thinking_budget_tokens", None),
        ))
        assert self.responses, "model called more times than scripted"
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class EstimatingGateway(ScriptedGateway):
    def __init__(self, responses, *, rendered_bytes, usages=()):
        super().__init__(responses)
        self.rendered_bytes = rendered_bytes
        self.usages = list(usages)
        self.rendered_requests = []

    def rendered_request_bytes(self, request):
        self.rendered_requests.append(request)
        return self.rendered_bytes

    def complete(self, request):
        response = super().complete(request)
        if self.usages:
            response = replace(response, usage=self.usages.pop(0))
        return response


def final_response(
    summary="reviewed", recommendation="approve", candidate_finding_ids=None,
):
    text = json.dumps({
        "summary": summary,
        "recommendation": recommendation,
        "candidate_finding_ids": candidate_finding_ids or [],
        "evidence_ids": [],
        "unknowns": [],
    })
    return ModelTurnResult(
        response={}, tool_calls=(), text=text, text_source="content",
        finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def invalid_response(text="not-json"):
    return ModelTurnResult(
        response={}, tool_calls=(), text=text, text_source="content",
        finish_reason="stop", usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )


def reasoning_only_response(value):
    reasoning = json.dumps(value) if not isinstance(value, str) else value
    return ModelTurnResult(
        response={},
        tool_calls=(),
        text=reasoning,
        text_source="reasoning_fallback",
        finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
        content="",
        reasoning=reasoning,
    )


def test_review_threads_are_hidden_until_explicitly_assigned():
    session = make_session([])
    assert "assess_review_thread" not in {item["name"] for item in session.conversation.tool_schemas}
    session.apply_review_thread_feedback(({
        "target": "H1", "path": "a.py", "line": 1, "thread_id": "T1",
        "head_sha": "a" * 40, "comments": [{"body": "A historical claim"}],
        "discussion_complete": True,
    },), ())
    assert "assess_review_thread" in {item["name"] for item in session.conversation.tool_schemas}
    assert "A historical claim" in str(session.conversation.events)
    assert "review_thread_state" in session._cumulative_checkpoint_payload()["latest_checkpoint"]


def test_historical_reassessment_asks_for_material_corrections_even_if_reviewer_replied_last():
    session = make_session([])
    session.apply_review_thread_feedback(({
        "target": "H1", "path": "a.py", "line": 1, "thread_id": "T1",
        "head_sha": "a" * 40, "comments": [{"body": "A historical claim"}],
        "discussion_complete": True,
    },))
    prompt = session.conversation.events[-1]["content"]
    assert "materially changes your previous answer" in prompt
    assert "even if you were the last to reply" in prompt
    assert "Leave update empty if you have nothing substantive to add" in prompt


@pytest.mark.parametrize("via_anchor", [False, True])
def test_historical_retrieval_only_opens_shared_evidence_for_current_thread(via_anchor):
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    session = make_session([], repository_head_sha="a" * 40)
    def retain(path, content):
        return session.evidence_store.add_tool_result(
            session_id=session.session_id, tool="read_file", arguments={"path": path},
            result={"status": "ok", "result": {"content": content}},
            provenance=EvidenceProvenance(head_sha="a" * 40),
        )

    shared = retain("a.py", "relevant current source")
    unrelated = retain("secret.py", "unrelated history")
    session._compacted_evidence[unrelated.id] = unrelated
    current = {"target": "H1", "path": "a.py"}
    candidates = ()
    if via_anchor:
        current["anchor_evidence"] = [{"evidence_id": shared.id, "excerpt": "relevant current source"}]
    else:
        candidates = ({"candidate_id": "candidate:reference:C1", "evidence_ids": [shared.id]},)
    session.apply_review_thread_feedback((current, {"target": "H2", "path": "a.py"}), candidates)

    def retrieve(target, evidence_id):
        return session._read_compacted_evidence({
            "target": target, "purpose": "contradiction_check", "evidence_id": evidence_id,
        })

    assert retrieve("H1", shared.id).get("content") == "relevant current source"
    assert retrieve("H1", unrelated.id)["status"] == "error"
    assert retrieve("H2", shared.id)["status"] == "error"
    assert retrieve("candidate:reference:C1", shared.id)["status"] == "error"
    args = {"target": "H1", "purpose": "contradiction_check", "evidence_id": shared.id}
    from pr_reviewer.tool_loop import native_tool_request_key
    key = native_tool_request_key("read_compacted_evidence", args)
    session._deferred_tool_results[key] = ({
        "content": json.dumps({"status": "ok", "content": "stale historical result"}),
        "is_error": False,
    }, shared.id)
    session.apply_coverage_feedback(("other work",))
    assert retrieve("H1", shared.id)["status"] == "error"
    call = tool_call_response("read_compacted_evidence", args)
    session.conversation.add_assistant_turn(calls=call.tool_calls)
    assert not session._execute_calls(call.tool_calls)
    assert "stale historical result" not in str(session.conversation.events)


def test_tool_admitted_thread_assessment_survives_failed_checkpoint():
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance
    session = make_session([], repository_head_sha="a" * 40)
    session.apply_review_thread_feedback(({
        "target": "H1", "path": "a.py", "line": 1, "thread_id": "T1",
        "head_sha": "a" * 40, "comments": [{"body": "Possible bug"}],
        "discussion_complete": True,
    },), ())
    record = session.evidence_store.add_tool_result(session_id=session.session_id,
        tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "fixed()"}},
        provenance=EvidenceProvenance(head_sha="a" * 40))
    result = tool_call_response("assess_review_thread", {"target": "H1", "assessment": "fixed",
        "reason": "Verified corrected current source", "evidence_ids": [record.id]})
    assert session._execute_calls(result.tool_calls)
    assert session._checkpoint_from_text("not json") is None
    assert session._snapshot().review_thread_assessments[0]["assessment"] == "fixed"


def test_related_thread_assessments_finish_without_a_model_checkpoint():
    from pr_reviewer.specialist_runtime.callbacks import freeze_callback_value

    first, last = [
        tool_call_response("assess_review_thread", {
            "target": target, "assessment": "unverified", "reason": "No decisive evidence",
            "evidence_ids": [],
        }, call_id=target)
        for target in ("H1", "H2")
    ]
    trailing = tool_call_response("read_file", {"path": "a.py"}, call_id="trailing-read")
    gateway = ScriptedGateway([first, replace(last, tool_calls=last.tool_calls + trailing.tool_calls)])
    executed = []
    session = make_session(gateway, execute_tool=lambda *args, **kwargs: executed.append(args))
    session.apply_review_thread_feedback(freeze_callback_value(tuple({
        "target": target, "path": "a.py", "line": 1,
        "comments": [{"body": f"Discussion {target}"}],
    } for target in ("H1", "H2"))))
    result = session.explore()
    assert [row["target"] for row in result.review_thread_assessments] == ["H1", "H2"]
    assert len(gateway.requests) == 2
    assert "Discussion H2" in gateway.requests[1].messages
    session.settle_for_scheduling()
    session.finalize()
    assert len(gateway.requests) == 2
    assert len(session._accepted_work[0].review_thread_assessments) == 2
    assert not executed
    assert "review_thread_batch_complete" in str(session.conversation.events)


@pytest.mark.parametrize("limit", ["context", "tool_result"])
def test_historical_assessment_commits_before_reserving_next_discussion(monkeypatch, limit):
    checkpoint = checkpoint_response(inspected=[], unresolved=[])
    second = tool_call_response("assess_review_thread", {
        "target": "H2", "assessment": "unverified", "reason": "No decisive evidence", "evidence_ids": [],
    }, call_id="H2")
    gateway = ScriptedGateway([checkpoint, second])
    session = make_session(gateway, obligations=(), max_context_tokens=100_000, max_tool_result_bytes=1024)
    session.apply_review_thread_feedback((
        {"target": "H1", "path": "a.py"}, {"target": "H2", "path": "a.py",
                                          "comments": [{"body": "large next discussion\n" + "source context\n" * 100}]},
    ))
    turn = tool_call_response("assess_review_thread", {
        "target": "H1", "assessment": "unverified", "reason": "No decisive evidence", "evidence_ids": [],
    })
    calls = turn.tool_calls
    if limit == "context":
        calls = tool_call_response("read_file", {"path": "a.py"}).tool_calls + calls
    session.conversation.add_assistant_turn(calls=calls)
    with monkeypatch.context() as pressure:
        pressure.setattr(session, "_checkpoint_pressure_due", lambda **kwargs: limit == "context")
        assert session._execute_calls(calls)
    if limit == "context":
        assert json.loads(session.conversation.events[-2]["content"])["status"] == "deferred"
    assert session._snapshot().review_thread_assessments[0]["target"] == "H1"
    result = session.conversation.events[-1]["content"]
    assert '"status": "accepted"' in result and "large next discussion" not in result
    assert session._tool_calls_deferred_for_checkpoint
    assert not session._deferred_tool_results
    session._tool_calls_deferred_for_checkpoint = False
    resumed = session._checkpoint_and_resume("deferred-tool-result-growth")
    assert [row["target"] for row in resumed.review_thread_assessments] == ["H1", "H2"]
    assert "large next discussion" in gateway.requests[1].messages


def test_historical_assessment_can_still_be_submitted_in_checkpoint_fallback():
    checkpoint = checkpoint_response(inspected=[], unresolved=[], review_thread_assessments=[{
        "target": "H1", "assessment": "unverified", "reason": "Need more evidence",
        "evidence_ids": [],
    }])
    gateway = ScriptedGateway([replace(checkpoint, text="I could not verify the claim."), checkpoint])
    session = make_session(gateway, obligations=())
    session.apply_review_thread_feedback(({"target": "H1", "path": "a.py"},))
    result = session.explore()
    assert [item["assessment"] for item in result.review_thread_assessments] == ["unverified"]
    assert len(gateway.requests) == 2


def make_session(
    gateway, *, tool_calls=4, model_turns=8, recoveries=1,
    execute_tool=None, lease=None, assignment=None, obligations=None,
    budget_limits=None, max_tokens=1024,
    request_timeout_sec=30.0, max_context_tokens=24_000,
    recovery_max_tokens=None, clock=time.monotonic, test_results=(),
    tool_schemas=None, delegated_summary_max_tokens=None,
    delegated_summary_max_source_bytes=None, max_tool_result_bytes=12_000,
    repository_head_sha="", pr_changed_files=None, is_supporting_path=None,
):
    obligations = obligations or (
        CoverageObligation(
            obligation_id="OB-code", origin="test", subject="a.py",
            required_evidence_categories=("implementation",), scope=("a.py",),
        ),
        CoverageObligation(
            obligation_id="OB-tests", origin="test", subject="tests/test_a.py",
            required_evidence_categories=("tests",), scope=("tests/test_a.py",),
        ),
    )
    assignment = assignment or SpecialistAssignment(
        assignment_id="assignment-1", objective="Review the assigned behavior",
        primary_obligation_ids=("OB-code", "OB-tests"), seed_paths=("a.py",),
    )
    conversation = (
        Conversation(system="Gather evidence and checkpoint progress.")
        if tool_schemas is None
        else Conversation(
            system="Gather evidence and checkpoint progress.",
            tool_schemas=list(tool_schemas),
        )
    )
    lease = lease or SessionLease(RunPhase.FOLLOWUP, time.monotonic() + 60.0)

    if execute_tool is None:
        def execute_tool(name, arguments):
            path = arguments.get("path", "")
            return {"tool": name, "status": "ok", "result": {"content": f"contents:{path}"}}

    return SpecialistSession(
        session_id="S1", assignment=assignment, conversation=conversation,
        gateway=gateway, execute_tool=execute_tool, evidence_store=EvidenceStore(),
        coverage=CoverageLedger(obligations),
        budget=BudgetLedger(budget_limits or BudgetLimits(
            model_turns=model_turns, tool_calls=tool_calls, recoveries=recoveries,
        )),
        lease=lease, request_timeout_sec=request_timeout_sec, max_tokens=max_tokens,
        max_context_tokens=max_context_tokens,
        recovery_max_tokens=recovery_max_tokens or max_tokens,
        max_tool_result_bytes=max_tool_result_bytes,
        delegated_summary_max_tokens=delegated_summary_max_tokens,
        delegated_summary_max_source_bytes=delegated_summary_max_source_bytes,
        test_results=test_results,
        test_results_repository="owner/repository",
        test_results_head_sha="b" * 40,
        repository_head_sha=repository_head_sha,
        pr_changed_files=pr_changed_files,
        is_supporting_path=is_supporting_path,
        clock=clock,
    )


@pytest.mark.parametrize("inventory,expected", [(("other.py",), True), ((), False), (None, None)])
def test_read_change_status_uses_full_pr_inventory(inventory, expected):
    session = make_session(
        ScriptedGateway([]), pr_changed_files=inventory,
        execute_tool=lambda *_: {"status": "ok", "result": {"content": "partial line",
            "range": {"offset": 1, "lines": 1, "truncated": True}}},
    )
    session._execute_calls(({"id": "call", "name": "read_file", "arguments": '{"path":"other.py"}'},))
    result = json.loads(session.conversation.events[-1]["content"])
    assert result["changed"] is expected


def make_component_group_session(gateway):
    paths = ("backend/a.py", "backend/b.py")
    obligation = CoverageObligation(
        obligation_id="OB-backend", origin="component", subject="backend",
        required_evidence_categories=("implementation",), scope=paths,
        explanation="Review backend request handling.",
        recipe_objective="Preserve request identity across handlers.",
        recipe_invariants=("Validated identity reaches every handler.",),
        owner_component_id="backend",
    )
    assignment = SpecialistAssignment(
        assignment_id="assignment-backend", objective="Review backend behavior",
        primary_obligation_ids=(obligation.id,), owner_component_id="backend",
        owned_changed_paths=paths, seed_paths=paths,
        permitted_boundaries=("contracts/request.json",),
    )
    return make_session(
        gateway, assignment=assignment, obligations=(obligation,),
        max_context_tokens=100_000,
    )


def test_deferred_remote_read_replays_content_after_purpose_and_target_change():
    session = make_session(ScriptedGateway([]))
    arguments = {"repository": "owner/other", "path": "a.py", "ref": "a" * 40,
                 "offset": 258, "limit": 200, "purpose": "original question", "targets": ["O1"]}
    session._checkpoint_pressure_due = lambda **kw: not kw.get("reserve_tool_result", False)
    session._execute_calls(({"id": "first", "name": "read_remote_file",
                             "arguments": json.dumps(arguments)},))
    assert json.loads(session.conversation.events[-1]["content"])["result_retained"] is True

    session._checkpoint_pressure_due = lambda **kw: False
    session._tool_calls_deferred_for_checkpoint = False
    # Validation still runs before returning the cached evidence.
    session._execute_calls(({"id": "invalid", "name": "read_remote_file",
                             "arguments": json.dumps({**arguments, "targets": ["O999"]})},))
    assert "unassigned" in json.loads(session.conversation.events[-1]["content"])["error"]
    before = session.budget.snapshot()
    session._execute_calls(({"id": "retry", "name": "read_remote_file",
                             "arguments": json.dumps({**arguments, "purpose": "reworded question",
                                                      "targets": ["O2"]})},))
    result = json.loads(session.conversation.events[-1]["content"])
    assert result["content"] == "contents:a.py"
    assert result["eligible_targets"] == ["O2"]
    assert session.conversation.events[-1]["metadata"]["eligible_targets"] == "O2"
    assert session.budget.snapshot().tool_calls == before.tool_calls
    assert session.budget.snapshot().tool_rejections == before.tool_rejections
    assert not session._deferred_tool_results


@pytest.mark.parametrize("fetched", [False, True])
def test_checkpoint_only_reconstruction_retains_pending_requests_and_replay(fetched):
    gateway = ScriptedGateway([checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])])
    session = make_session(gateway, max_context_tokens=100_000)
    arguments = {"repository": "owner/other", "ref": "a" * 40, "path": "a.py",
                 "purpose": "original question", "targets": ["O1"]}
    session._checkpoint_pressure_due = lambda **kw: fetched != kw.get("reserve_tool_result", False)
    call = {"id": "pending-read", "name": "read_remote_file", "arguments": json.dumps(arguments)}
    session.conversation.add_assistant_turn(calls=[call])
    session._execute_calls((call,))
    session._checkpoint_pressure_due = lambda **kw: False
    session.request_checkpoint("controller-request", disposition="pause")
    session.apply_coverage_feedback(["OB-code"])
    before = session.budget.snapshot()

    assert session._reconstruct_from_valid_checkpoint(preserve_recent_exchanges=False)
    snapshot = next(json.loads(e["content"]) for e in session.conversation.events
                    if e["kind"] == "assistant_text")
    pending = snapshot["pending_tool_requests"]
    assert len(pending) == 1
    assert pending[0]["tool_name"] == "read_remote_file"
    assert pending[0]["arguments"]["path"] == "a.py"
    assert pending[0]["result_retained"] is fetched
    assert not any(e["kind"] in {"assistant_tool_calls", "tool_result"}
                   for e in session.conversation.events)
    assert "Coverage feedback." not in json.dumps(session.conversation.events)
    assert 'controller-selected gaps: ["O1"]' in session.conversation.events[-1]["content"]

    retry = {"id": "retry", "name": "read_remote_file", "arguments": json.dumps({
        **arguments, "purpose": "worded differently", "targets": ["O2"],
    })}
    session.conversation.add_assistant_turn(calls=[retry])
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls((retry,))
    assert json.loads(session.conversation.events[-1]["content"])["content"] == "contents:a.py"
    assert session.budget.snapshot().tool_calls == before.tool_calls + (0 if fetched else 1)
    assert session.budget.snapshot().tool_rejections == before.tool_rejections
    assert not session._deferred_tool_results
    assert session._reconstruct_from_valid_checkpoint(preserve_recent_exchanges=False)
    snapshot = next(json.loads(e["content"]) for e in session.conversation.events
                    if e["kind"] == "assistant_text")
    assert snapshot["pending_tool_requests"] == []


def test_followup_reconstructs_accepted_checkpoint_before_asking_for_another():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    session.conversation.add_user("obsolete continuation " + "stale " * 15_000)
    session.apply_coverage_feedback(["OB-tests"])
    session.max_context_tokens = 16_000
    session.explore()
    assert gateway.requests[1].tools_enabled is True
    assert "obsolete continuation" not in gateway.requests[1].messages
    assert "cumulative_checkpoint" in gateway.requests[1].messages


def test_large_compaction_projection_reconstructs_without_another_model_turn():
    gateway = ScriptedGateway([checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])])
    session = make_session(gateway, max_context_tokens=100_000)
    record = seed_successful_tool_exchange(session, call_id="source", path="a.py",
        content="retained implementation " + "line\n" * 12_000)
    session.conversation.add_user("Previous checkpoint contract: " + "owned/path.py " * 6_000)
    session.request_checkpoint("controller-request", disposition="pause")
    before_checkpoint = session.latest_checkpoint
    before_budget = session.budget.snapshot()
    session.max_context_tokens = 16_000

    session._compact_validated_epoch()

    assert len(gateway.requests) == 1
    assert session.budget.snapshot() == before_budget
    assert session.latest_checkpoint.working_summary == before_checkpoint.working_summary
    assert record.id in session._compacted_evidence
    assert not session._checkpoint_pressure_due()
    assert not any(e["kind"] == "tool_result" for e in session.conversation.events)
    diagnostic = session._finalization_diagnostics[-1]
    assert diagnostic["compaction_level"] == "checkpoint_reconstruction"
    assert diagnostic["compaction_input_tokens_after"] < diagnostic["compaction_input_tokens_before"]


@pytest.mark.parametrize("fetched", [False, True])
def test_delivered_deferred_error_is_no_longer_pending(fetched):
    session = make_session(ScriptedGateway([]), execute_tool=lambda *args: {
        "status": "error", "result": {"error": "remote request timed out"},
    })
    session._checkpoint_pressure_due = lambda **kw: fetched != kw.get("reserve_tool_result", False)
    args = {"repository": "owner/other", "path": "a.py", "ref": "a" * 40}
    session._execute_calls(({"id": "first", "name": "read_remote_file", "arguments": json.dumps(args)},))
    assert session._pending_tool_requests
    session._checkpoint_pressure_due = lambda **kw: False
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls(({"id": "retry", "name": "read_remote_file", "arguments": json.dumps(args)},))
    assert "timed out" in session.conversation.events[-1]["content"]
    assert session.budget.snapshot().tool_calls == 1
    assert not session._deferred_tool_results
    assert not session._pending_tool_requests


def test_truncated_deferred_result_preserves_metadata_through_repeated_deferral():
    session = make_session(
        ScriptedGateway([]), max_tool_result_bytes=1000,
        execute_tool=lambda name, args: {
            "tool": name, "status": "ok", "result": {"content": "x" * 2000},
        },
    )
    arguments = {"endpoint": "repos/owner/other/releases", "targets": ["O1"]}
    session._checkpoint_pressure_due = lambda **kw: not kw.get("reserve_tool_result", False)
    for call_id, target in (("first", "O1"), ("second", "O2")):
        session._tool_calls_deferred_for_checkpoint = False
        session._execute_calls(({"id": call_id, "name": "gh_api",
                                 "arguments": json.dumps({**arguments, "targets": [target]})},))
        cached, evidence_id = next(iter(session._deferred_tool_results.values()))
        assert cached["metadata"]["truncated"] == "true"
        assert cached["metadata"]["evidence_id"] == evidence_id
        assert cached["metadata"]["eligible_targets"] == target
    session._checkpoint_pressure_due = lambda **kw: False
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls(({"id": "third", "name": "gh_api",
                             "arguments": json.dumps(arguments)},))
    metadata = session.conversation.events[-1]["metadata"]
    assert metadata["truncated"] == "true"
    assert metadata["evidence_id"] == evidence_id
    assert metadata["eligible_targets"] == "O1"
    assert session.budget.snapshot().tool_calls == 1


def test_deferred_read_can_be_deferred_again_without_becoming_a_duplicate():
    session = make_session(ScriptedGateway([]))
    arguments = {"path": "a.py", "targets": ["O1"]}
    session._checkpoint_pressure_due = lambda **kw: not kw.get("reserve_tool_result", False)
    for call_id, targets in (("first", ["O1"]), ("second", ["O2"])):
        session._tool_calls_deferred_for_checkpoint = False
        session._execute_calls(({"id": call_id, "name": "read_file",
                                 "arguments": json.dumps({**arguments, "targets": targets})},))
        assert json.loads(session.conversation.events[-1]["content"])["status"] == "deferred"
    session._checkpoint_pressure_due = lambda **kw: False
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls(({"id": "third", "name": "read_file", "arguments": json.dumps(arguments)},))
    assert json.loads(session.conversation.events[-1]["content"])["content"] == "contents:a.py"
    assert session.budget.snapshot().tool_calls == 1
    assert session.budget.snapshot().tool_rejections == 0


@pytest.mark.parametrize("multiple", [False, True])
def test_delegating_retained_file_preserves_original_source_coordinates(multiple):
    gateway = ScriptedGateway([delegated_summary_response(start_line=2 if not multiple else 3,
                                                         end_line=2 if not multiple else 3)])
    session = make_session(gateway, tool_schemas=[{"name": "read_remote_file", "parameters": {"type": "object"}}])
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_remote_file",
        arguments={"repository": "owner/other", "path": "a.py", "ref": "a" * 40,
                   "offset": 258, "limit": 3},
        result={"status": "ok", "result": {"content": "preface\nfeature=true\ntail\n",
                "range": {"offset": 258, "lines": 3, "total_lines": 900,
                          "has_more": True, "truncated": True, "next_offset": 261}}},
    )
    ids = [record.id]
    if multiple:
        other = session.evidence_store.add_tool_result(
            session_id=session.session_id, tool="read_file", arguments={"path": "b.py"},
            result={"status": "ok", "result": {"content": "other\n"}},
        )
        ids.append(other.id)
    session._execute_calls(({"id": "summary", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({"evidence_ids": ids, "target": "feature", "question": "Is it enabled?"})},))
    prompt = json.loads(json.loads(gateway.requests[0].messages)[0]["content"])
    metadata = prompt["source_metadata"]
    source_range = metadata["sources"][0]["range"] if multiple else metadata["range"]
    assert source_range == {"offset": 258, "lines": 3, "total_lines": 900,
                            "has_more": True, "truncated": True, "next_offset": 261}
    result = json.loads(session.conversation.events[-1]["content"])
    assert result["relevant_excerpts"][0]["text"] == "feature=true"
    assert result["relevant_excerpts"][0]["source_start_line"] == 259
    assert result["relevant_excerpts"][0]["source_end_line"] == 259
    assert result["source_metadata"] == metadata
    assert session.budget.snapshot().tool_calls == 0


def test_partial_remote_read_gets_one_optional_delegation_hint_per_source():
    def execute(name, arguments, **kwargs):
        return {"tool": name, "status": "ok", "result": {
            "content": "one\ntwo\n", "repository": "owner/other", "path": arguments["path"],
            "resolved_sha": "a" * 40, "range": {"offset": arguments.get("offset", 1),
                "lines": 2, "total_lines": 1000, "has_more": True, "truncated": True}}}
    session = make_session(ScriptedGateway([]), execute_tool=execute,
        tool_schemas=[{"name": "read_remote_file", "parameters": {"type": "object"}}])
    arguments = {"repository": "owner/other", "ref": "main", "path": "README.md"}
    for call_id, path, offset, expected in (("first", "README.md", 1, True),
            ("next", "README.md", 3, False), ("other", "action.yml", 1, True)):
        session._execute_calls(({"id": call_id, "name": "read_remote_file",
            "arguments": json.dumps({**arguments, "path": path, "offset": offset})},))
        result = json.loads(session.conversation.events[-1]["content"])
        assert bool(result.get("delegation_hint")) is expected
        assert result["content"] == "one\ntwo\n"
        # Losing transcript messages (as at compaction) must not reset the hint.
        session.conversation.events.clear()


@pytest.mark.parametrize("available,partial,status", [(False, True, "ok"), (True, False, "ok"), (True, True, "error")])
def test_delegation_hint_requires_available_tool_and_successful_partial_read(available, partial, status):
    session = make_session(ScriptedGateway([]),
        tool_schemas=[{"name": "read_remote_file", "parameters": {"type": "object"}}] if available else [],
        execute_tool=lambda name, arguments, **kw: {"tool": name, "status": status, "result": {
            "content": "source", "repository": "owner/other", "path": "a.py", "resolved_sha": "a" * 40,
            "range": {"offset": 1, "lines": 1, "has_more": partial, "truncated": partial}}})
    session._execute_calls(({"id": "read", "name": "read_remote_file", "arguments": json.dumps({
        "repository": "owner/other", "path": "a.py", "ref": "a" * 40})},))
    assert "delegation_hint" not in json.loads(session.conversation.events[-1]["content"])


def test_remote_source_already_delegated_does_not_get_a_paging_hint():
    gateway = ScriptedGateway([delegated_summary_response()])
    session = make_session(gateway, tool_schemas=[{"name": "read_remote_file", "parameters": {"type": "object"}}],
        execute_tool=lambda name, arguments, **kw: {"tool": name, "status": "ok", "result": {
            "content": "preface\nfeature=true\ntail", "repository": "owner/other", "path": "a.py",
            "resolved_sha": "a" * 40, "range": {"offset": 1, "lines": 3, "has_more": True}}})
    arguments = {"repository": "owner/other", "path": "a.py", "ref": "main"}
    session._execute_calls(({"id": "summary", "name": DELEGATE_TOOL_SUMMARY_NAME, "arguments": json.dumps({
        "target": "feature", "question": "Is it enabled?",
        "tool_requests": [{"tool_name": "read_remote_file", "arguments": arguments}]})},))
    assert "delegation_hint" not in gateway.requests[0].messages
    session._execute_calls(({"id": "direct", "name": "read_remote_file",
                             "arguments": json.dumps({**arguments, "offset": 4})},))
    assert "delegation_hint" not in json.loads(session.conversation.events[-1]["content"])


def test_changed_read_window_does_not_replay_a_different_deferred_slice():
    session = make_session(ScriptedGateway([]), execute_tool=lambda name, arguments: {
        "tool": name, "status": "ok", "result": {"content": str(arguments["offset"])}})
    session._checkpoint_pressure_due = lambda **kw: not kw.get("reserve_tool_result", False)
    session._execute_calls(({"id": "first", "name": "read_file", "arguments": '{"path":"a.py","offset":1}'},))
    session._checkpoint_pressure_due = lambda **kw: False
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls(({"id": "next", "name": "read_file", "arguments": '{"path":"a.py","offset":20}'},))
    assert json.loads(session.conversation.events[-1]["content"])["content"] == "20"
    assert session.budget.snapshot().tool_calls == 2


def delegated_summary_response(
    *, start_line=2, end_line=2, summary="The feature is enabled.",
):
    return ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "summary": summary,
            "relevant_excerpts": [{
                "start_line": start_line,
                "end_line": end_line,
                "relevance": "Directly answers the focused question.",
            }],
            "uncertainties": [],
            "source_truncated": False,
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 30, "completion_tokens": 10},
        request_diagnostics={},
    )


def test_empty_delegated_read_skips_model_and_preserves_omission():
    from pr_reviewer.line_windows import source_budget_result
    gateway = ScriptedGateway([])
    session = make_session(gateway, execute_tool=lambda name, args, **kw: {
        'status': 'error', 'result': source_budget_result({'content': '', 'range': {
            'offset': 1, 'lines': 0, 'total_lines': 1, 'next_offset': 2,
            'has_more': True, 'truncated': True, 'omitted_lines': [1],
            'omission_reason': 'line exceeds output byte limit',
        }}, 12000)}, tool_schemas=[{'name': 'read_file', 'parameters': {'type': 'object'}}])
    session._execute_calls(({'id': 'empty-source', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'target': 'source', 'question': 'Find relevant information',
            'tool_requests': [{'tool_name': 'read_file', 'arguments': {'path': 'a.py'}}]})},))
    payload = json.loads(session.conversation.events[-1]['content'])
    assert gateway.requests == []
    assert payload['error'] == 'No requested sources could be retrieved'
    assert payload['source_failures'][0]['range']['omitted_lines'] == [1]
    assert payload['source_failures'][0]['range']['next_offset'] is None
    assert 'git_grep' in payload['source_failures'][0]['hint']
    assert not session._delegated_summary_cache


def test_delegated_summary_keeps_readable_source_when_another_is_empty():
    gateway = ScriptedGateway([delegated_summary_response(start_line=1, end_line=1)])
    session = make_session(gateway, execute_tool=lambda name, args, **kw: {
        'status': 'ok', 'result': {'content': '' if args['path'] == 'empty.py' else 'feature=true'}},
        tool_schemas=[{'name': 'read_file', 'parameters': {'type': 'object'}}])
    session._execute_calls(({'id': 'partial', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'target': 'feature', 'question': 'Is it enabled?',
            'tool_requests': [{'tool_name': 'read_file', 'arguments': {'path': path}}
                              for path in ['empty.py', 'a.py']]})},))
    payload = json.loads(session.conversation.events[-1]['content'])
    assert len(gateway.requests) == 1
    assert payload['status'] == 'ok'
    assert payload['source_incomplete'] is True
    assert payload['source_metadata']['source_failures'][0]['source_path'] == 'empty.py'


def test_delegated_comparison_combines_retained_evidence_and_multiple_reads():
    gateway = ScriptedGateway([invalid_response(json.dumps({
        "summary": "Inputs agree.", "relevant_excerpts": [],
        "uncertainties": [], "source_truncated": False,
    }))])
    calls = []
    def execute(name, arguments, **kwargs):
        calls.append(arguments["path"])
        return {"status": "ok", "content": arguments["path"] + "\n" + "x" * 2000}
    session = make_session(gateway, execute_tool=execute,
        delegated_summary_max_source_bytes=1200,
        tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    existing = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "workflow.yml"},
        result={"status": "ok", "content": "with: input_a"},
    )
    session._execute_calls(({"id": "compare", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({"target": "inputs", "question": "Compare declarations",
            "evidence_ids": [existing.id], "tool_requests": [
                {"tool_name": "read_file", "arguments": {"path": "first.yml"}},
                {"tool_name": "read_file", "arguments": {"path": "second.yml"}},
            ]})},))
    assert calls == ["first.yml", "second.yml"]
    assert session.budget.snapshot().tool_calls == 2
    payload = json.loads(session.conversation.events[-1]["content"])
    assert payload["status"] == "ok"
    assert len(payload["sources"]) == 3
    assert payload["source_truncated"] is True
    assert all(item["supplied_bytes"] > 0 for item in payload["sources"])
    assert sum(item["supplied_bytes"] for item in payload["sources"]) <= 1200
    assert "with: input_a" in gateway.requests[0].messages
    assert "first.yml" in gateway.requests[0].messages
    assert "second.yml" in gateway.requests[0].messages


@pytest.mark.parametrize("paths", [
    ["missing.py", "a.py"], ["a.py", "missing.py"],
])
@pytest.mark.parametrize("invalid_first", [False, True])
def test_partial_delegation_summarizes_success_and_keeps_failure_visible(paths, invalid_first):
    responses = [delegated_summary_response(start_line=1, end_line=1)]
    if invalid_first:
        responses.insert(0, invalid_response(json.dumps({
            "summary": "Partial answer", "relevant_excerpts": [],
            "uncertainties": None, "source_truncated": False,
        })))
    gateway = ScriptedGateway(responses)
    def execute(name, arguments, **kwargs):
        if arguments["path"] == "missing.py":
            return {"status": "error", "error": "404 Not Found"}
        return {"status": "ok", "content": "retained source\n"}
    session = make_session(gateway, execute_tool=execute)
    session._execute_calls(({
        "id": "partial", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({"target": "contract", "question": "Compare sources",
            "tool_requests": [{"tool_name": "read_file", "arguments": {"path": path}}
                              for path in paths]}),
    },))
    payload = json.loads(session.conversation.events[-1]["content"])
    assert payload["status"] == "ok"
    assert payload["source_incomplete"] is True
    failure = payload["source_metadata"]["source_failures"][0]
    assert failure["request_index"] == paths.index("missing.py") + 1
    assert failure["source_path"] == "missing.py"
    assert "404" in failure["error"]
    prompt = json.loads(json.loads(gateway.requests[0].messages)[-1]["content"])
    assert prompt["source_metadata"]["source_failures"] == [failure]
    assert "404" not in prompt["numbered_source"]
    assert "retained source" in prompt["numbered_source"]
    assert payload["relevant_excerpts"][0]["text"] == "retained source"
    assert "incomplete" in payload["uncertainties"][0].lower()
    assert session._snapshot().delegated_assessments[0]["uncertainties"]
    assert len(session.evidence_store.snapshot().records) == 2
    assert session.budget.snapshot().tool_calls == 2


def test_all_failed_delegated_sources_return_each_failure_without_model_call():
    gateway = ScriptedGateway([])
    session = make_session(gateway, execute_tool=lambda *args, **kwargs: {
        "status": "error", "error": "404 Not Found",
    })
    payload, _, _ = session._execute_delegated_summary({
        "target": "contract", "question": "Compare sources",
        "tool_requests": [{"tool_name": "read_file", "arguments": {"path": path}}
                          for path in ("missing.py", "other.py")],
    }, timeout=1, requested_obligation_ids=(), requested_targets=())
    assert payload["error"]
    assert [item["source_path"] for item in payload["source_failures"]] == ["missing.py", "other.py"]
    assert not gateway.requests


def test_partial_delegation_identifies_failed_url_without_exposing_credentials():
    gateway = ScriptedGateway([delegated_summary_response(start_line=1, end_line=1)])
    def execute(name, arguments, **kwargs):
        if name == "web_fetch":
            return {"status": "error", "error": "source denied"}
        return {"status": "ok", "content": "available reference\n"}
    session = make_session(gateway, execute_tool=execute)
    audit = []
    session._tool_audit = lambda _session, tool, _args, outcome, **delivery: audit.append((tool, outcome, delivery))
    payload, _, _ = session._execute_delegated_summary({
        "target": "contract", "question": "Compare sources",
        "tool_requests": [
            {"tool_name": "web_fetch", "arguments": {"url": "https://docs.example.com/manual?token=private-token-value"}},
            {"tool_name": "read_file", "arguments": {"path": "a.py"}},
        ],
    }, timeout=1, requested_obligation_ids=(), requested_targets=())
    failure = payload["source_metadata"]["source_failures"][0]
    assert "https://docs.example.com/manual" in failure["source_identity"]
    assert "https://docs.example.com/manual" in gateway.requests[0].messages
    assert "private-token-value" not in gateway.requests[0].messages
    assert "private-token-value" not in json.dumps(payload)
    assert audit == [
        ("web_fetch", "error", {"stage": "delegated_source", "returned_content": False}),
        ("read_file", "ok", {"stage": "delegated_source", "returned_content": False}),
        ("read_file", "successful", {"stage": "delegated_model", "returned_content": True}),
    ]


@pytest.mark.parametrize("budget,expected_matches", [(12_000, 2), (6_000, 1), (4_000, 0)])
def test_direct_web_passages_use_configured_session_result_budget(budget, expected_matches):
    content = "first " + "a" * 4400 + "\nsecond " + "b" * 4400
    selection = {
        "excerpted": False, "matched_lines": 2, "returned_matches": 2,
        "omitted_matches": 0, "limitations": [], "passages": [
            {"start_line": 1, "end_line": 1, "source_start_line": 1, "source_end_line": 1, "matched_lines": 1},
            {"start_line": 2, "end_line": 2, "source_start_line": 2, "source_end_line": 2, "matched_lines": 1},
        ],
    }
    session = make_session(ScriptedGateway([]), max_tool_result_bytes=budget,
        execute_tool=lambda *args, **kwargs: {"status": "ok", "result": {
            "content": content, "selection": selection, "truncated": False,
        }})
    session._execute_calls(({"id": "web", "name": "web_fetch", "arguments": json.dumps({
        "url": "https://example.com/manual", "search_terms": ["first", "second"],
    })},))
    body = session.conversation.events[-1]["content"]
    payload = json.loads(body)
    assert len(body.encode("utf-8")) <= budget
    assert payload["selection"]["returned_matches"] == expected_matches
    assert ("second" in payload["content"]) == (expected_matches == 2)


def test_evidence_only_delegation_preserves_quote_source_and_costs_no_tool_calls():
    gateway = ScriptedGateway([delegated_summary_response(start_line=3, end_line=3)])
    session = make_session(gateway, tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    records = [session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": name},
        result={"status": "ok", "content": text},
    ) for name, text in [("a.py", "preamble\nfeature=true\n"), ("b.py", "consumer\n")]]
    assert session._execute_calls(({
        "id": "summary", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({"target": "feature", "question": "Compare feature use",
                                 "evidence_ids": [r.id for r in records]}),
    },))
    payload = json.loads(session.conversation.events[-1]["content"])
    quote = payload["relevant_excerpts"][0]
    assert quote["text"] == "feature=true"
    assert quote["source_evidence_id"] == records[0].id
    assert quote["locator"] == "lines 2-2"
    assert session.budget.snapshot().tool_calls == 0
    assert session._snapshot().delegated_excerpts[0]["text"] == "feature=true"


def test_delegated_caveat_survives_without_quote_for_critic_context():
    session = make_session(ScriptedGateway([invalid_response(json.dumps({
        "summary": "The invocation section is missing.", "relevant_excerpts": [],
        "uncertainties": ["Cannot settle argument semantics."], "source_truncated": True,
    }))]), tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file", arguments={"path": "manual.md"},
        result={"status": "ok", "content": "unrelated documentation"},
    )
    session._execute_calls(({
        "id": "summary", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({"target": "invocation", "question": "Which argument becomes zero?",
                                 "evidence_ids": [record.id]}),
    },))
    result = session._snapshot()
    assert not result.delegated_excerpts
    assert result.delegated_assessments[0]["source_evidence_ids"] == (record.id,)
    assert result.delegated_assessments[0]["uncertainties"] == ("Cannot settle argument semantics.",)


@pytest.mark.parametrize("extra", [
    {"evidence_ids": ["evidence:not-retained"]},
    {"tool_requests": [{"tool_name": "not-advertised", "arguments": {}}]},
    {"tool_requests": [{"tool_name": "read_file", "arguments": {"targets": ["O1"]}}]},
    {"tool_requests": [{"tool_name": "read_file", "arguments": {}}] * 5},
])
def test_delegated_sources_are_validated_before_fetch_or_model_call(extra):
    gateway = ScriptedGateway([])
    def execute(*args, **kwargs):
        pytest.fail("invalid source request must not execute")
    session = make_session(gateway, execute_tool=execute,
        tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    payload, _, _ = session._execute_delegated_summary(
        {"target": "contract", "question": "Compare", **extra}, timeout=1,
        requested_obligation_ids=(), requested_targets=(),
    )
    assert payload.get("error")
    assert not gateway.requests


@pytest.mark.parametrize("source_range", (
    {"offset": 1, "lines": 3, "total_lines": 3, "has_more": False, "truncated": False},
    {"offset": 800, "lines": 3, "total_lines": 1440, "has_more": True, "truncated": True},
))
@pytest.mark.parametrize("source_limit", (None, 80))
def test_delegated_summary_retains_raw_source_but_returns_only_focused_result(source_range, source_limit):
    gateway = ScriptedGateway([delegated_summary_response()])
    executor_calls = []

    def execute(name, arguments, **kwargs):
        executor_calls.append((name, arguments, kwargs))
        return {
            "tool": name, "status": "ok",
            "result": {
                "content": "irrelevant preface\nfeature=true\nirrelevant tail" + " filler" * 20,
                "range": source_range,
            },
        }

    session = make_session(
        gateway, execute_tool=execute, max_tokens=1024,
        delegated_summary_max_source_bytes=source_limit,
        tool_schemas=[{
            "name": "read_file", "description": "read",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"},
            }, "required": ["path"], "additionalProperties": False},
        }],
    )
    assert DELEGATE_TOOL_SUMMARY_NAME in {
        item["name"] for item in session.conversation.tool_schemas
    }
    description = next(
        item["description"] for item in session.conversation.tool_schemas
        if item["name"] == DELEGATE_TOOL_SUMMARY_NAME
    )
    assert "exact relevant source excerpts" in description.split(". ", 1)[0]
    assert "exact input names, defaults, permission requirements" in description
    assert "no prior fetch is required" in description

    progressed = session._execute_calls(({
        "id": "delegate-1", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
            "target": "feature toggle",
            "question": "Is the feature enabled?",
        }),
    },))

    visible = json.loads(session.conversation.events[-1]["content"])
    records = session.evidence_store.snapshot().records
    assert progressed is True
    assert executor_calls[0][0:2] == ("read_file", {"path": "a.py"})
    if source_limit is None:
        assert executor_calls[0][2]["max_response_bytes"] > 12_000
    else:
        assert executor_calls[0][2]["max_response_bytes"] == 80
    assert gateway.requests[0].tools_enabled is False
    assert gateway.requests[0].max_tokens == 2048
    assert gateway.requests[0].messages_contain("irrelevant preface")
    assert gateway.requests[0].messages_contain("L000002|feature=true")
    prompt = json.loads(json.loads(gateway.requests[0].messages)[0]["content"])
    assert prompt["source_metadata"]["range"] == source_range
    assert prompt["source_metadata"]["source_truncated"] == source_range["truncated"]
    assert prompt["source_metadata"]["prompt_truncated"] == (source_limit is not None)
    assert visible["source_metadata"] == prompt["source_metadata"]
    assert visible["summary"] == "The feature is enabled."
    assert visible["relevant_excerpts"][0]["text"] == "feature=true"
    assert visible["relevant_excerpts"][0]["locator"] == "line 2"
    assert visible["source_evidence_id"] == records[0].id
    assert "irrelevant preface" not in session.conversation.events[-1]["content"]
    assert records[0].content.startswith("irrelevant preface")
    assert session.budget.snapshot().tool_calls == 1
    assert session.budget.snapshot().model_turns == 1


@pytest.mark.parametrize("outcome", ["retry-succeeds", "still-too-large", "repair-overflows", "stream-overflows"])
def test_delegated_summary_repackages_when_provider_rejects_context(outcome):
    source = "feature=true\n" + "{/-/[] sample}\n" * 800
    requests = []
    done = delegated_summary_response(start_line=1, end_line=1).text

    def transport(_url, _api_format, payload, _key, _timeout, **_kwargs):
        requests.append(payload)
        attempt = len(requests)
        if outcome == "still-too-large" or attempt == (2 if outcome == "repair-overflows" else 1):
            if outcome == "stream-overflows":
                assert payload["stream"]
                return {"error": {"type": "exceed_context_size_error"}}
            raise ModelRequestError(
                "provider rejected request", status=400,
                body='{"error":{"type":"exceed_context_size_error"}}',
            )
        return {"choices": [{"message": {"content": "invalid" if attempt == 1 else done},
                             "finish_reason": "stop"}]}

    gateway = OpenAIModelGateway(base_url="http://model/v1", api_key="", default_model="qwen4",
                                 transport=transport)
    session = make_session(gateway, tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}],
                           execute_tool=lambda *args, **kwargs: {"status": "ok", "result": {"content": source}})
    session.stream = outcome == "stream-overflows"
    payload, record, _ = session._execute_delegated_summary(
        {"tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
         "target": "feature", "question": "Is it enabled?"},
        timeout=10, requested_obligation_ids=(), requested_targets=(),
    )
    assert len(requests) == (3 if outcome == "repair-overflows" else 2)
    def summary_prompt(request):
        return json.loads(next(message["content"] for message in request["messages"] if message["role"] == "user"))

    original, repacked = map(summary_prompt, (requests[0], requests[-1]))
    assert len(repacked["numbered_source"]) < len(original["numbered_source"])
    assert not original["source_metadata"]["prompt_truncated"]
    assert repacked["source_metadata"]["prompt_truncated"]
    assert all("response_format" in item for item in requests)
    assert payload["source_evidence_id"] == record.id
    assert payload["source_truncated"] is True
    assert record.content == source
    if outcome == "still-too-large":
        assert "context" in payload["error"]
        assert len(json.dumps(payload)) < 1000
    else:
        assert payload["status"] == "ok"
        assert payload["source_metadata"]["prompt_truncated"] is True
        assert payload["relevant_excerpts"][0]["text"] == "feature=true"


def test_delegated_web_summary_preserves_upstream_truncation():
    gateway = ScriptedGateway([delegated_summary_response()])
    session = make_session(
        gateway,
        execute_tool=lambda name, arguments, **kwargs: {
            "tool": name, "status": "ok",
            "result": {"content": "preface\nfeature=true\n", "truncated": True},
        },
        tool_schemas=[{"name": "web_fetch", "parameters": {"type": "object"}}],
    )
    session._execute_calls(({
        "id": "summary", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "target": "feature", "question": "Is the feature enabled?",
            "tool_requests": [{"tool_name": "web_fetch", "arguments": {
                "url": "https://docs.example.com/manual",
            }}],
        }),
    },))
    prompt = json.loads(json.loads(gateway.requests[0].messages)[0]["content"])
    visible = json.loads(session.conversation.events[-1]["content"])
    assert prompt["source_metadata"]["source_truncated"] is True
    assert prompt["source_metadata"]["prompt_truncated"] is False
    assert visible["source_truncated"] is True
    assert visible["source_metadata"] == prompt["source_metadata"]


def test_delegated_quotes_cannot_cross_passage_gap():
    selection = {'document_hash': 'a' * 64, 'excerpted': True, 'download_truncated': False,
        'passages': [
            {'start_line': 1, 'end_line': 1, 'source_start_line': 10, 'source_end_line': 10},
            {'start_line': 3, 'end_line': 3, 'source_start_line': 40, 'source_end_line': 40}],
        'limitations': []}
    gateway = ScriptedGateway([delegated_summary_response(start_line=1, end_line=3),
        delegated_summary_response(start_line=3, end_line=3)])
    session = make_session(gateway,
        execute_tool=lambda name, arguments, **kwargs: {'tool': name, 'status': 'ok', 'result': {
            'content': 'first\n[... omitted source lines ...]\nlast', 'truncated': True, 'selection': selection}},
        tool_schemas=[{'name': 'web_fetch', 'parameters': {'type': 'object'}}])
    session._execute_calls(({'id': 'summary', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'target': 'question', 'question': 'What is stated?',
            'tool_requests': [{'tool_name': 'web_fetch', 'arguments': {'url': 'https://example.com/doc'}}]})},))
    assert len(gateway.requests) == 2
    prompt = json.loads(json.loads(gateway.requests[0].messages)[0]['content'])
    assert prompt['source_metadata']['selection'] == selection
    visible = json.loads(session.conversation.events[-1]['content'])
    quote = visible['relevant_excerpts'][0]
    assert quote['text'] == 'last'
    assert quote['source_start_line'] == quote['source_end_line'] == 40


def test_delegated_summary_does_not_repeat_unquoted_passage_maps():
    selection = {'document_hash': 'a' * 64, 'excerpted': True,
        'download_truncated': False, 'limitations': [],
        'passages': [{'start_line': i, 'end_line': i, 'source_start_line': i * 10,
                     'source_end_line': i * 10, 'matched_lines': 1} for i in range(1, 121)]}
    gateway = ScriptedGateway([delegated_summary_response(start_line=1, end_line=1)])
    session = make_session(gateway,
        execute_tool=lambda name, arguments, **kwargs: {'tool': name, 'status': 'ok', 'result': {
            'content': '\n'.join(['fact'] * 120), 'truncated': True, 'selection': selection}},
        tool_schemas=[{'name': 'web_fetch', 'parameters': {'type': 'object'}}])
    session._execute_calls(({'id': 'summary', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'target': 'question', 'question': 'What is stated?',
            'tool_requests': [{'tool_name': 'web_fetch', 'arguments': {'url': 'https://example.com/doc'}}]})},))
    visible = json.loads(session.conversation.events[-1]['content'])
    assert visible['status'] == 'ok'
    assert len(gateway.requests) == 1
    assert 'passages' not in visible['source_metadata']['selection']
    assert visible['relevant_excerpts'][0]['source_start_line'] == 10


def test_selected_web_metadata_survives_direct_feedback_and_multi_source_delegate():
    selection = {'document_hash': 'c' * 64, 'excerpted': True, 'download_truncated': False,
        'passages': [{'start_line': 1, 'end_line': 1, 'source_start_line': 90, 'source_end_line': 90}],
        'limitations': []}
    gateway = ScriptedGateway([delegated_summary_response(start_line=4, end_line=4)])
    def execute(name, args, **kwargs):
        return {'tool': name, 'status': 'ok', 'result': {'content': 'web fact',
            'selection': selection, 'truncated': True,
            'navigation': [{'result_id': 'chapter', 'fetch_allowed': True}]}}
    session = make_session(gateway, execute_tool=execute,
        tool_schemas=[{'name': 'web_fetch', 'parameters': {'type': 'object'}}])
    session._execute_calls(({'id': 'web', 'name': 'web_fetch', 'arguments': json.dumps({'url': 'https://example.com'})},))
    visible = json.loads(session.conversation.events[-1]['content'])
    assert visible['selection'] == selection
    assert visible['navigation'][0]['result_id'] == 'chapter'
    web_id = visible['evidence_id']
    plain = session.evidence_store.add_tool_result(session_id=session.session_id,
        tool='read_file', arguments={'path': 'a.py'}, result={'status': 'ok', 'content': 'plain fact'})
    session._execute_calls(({'id': 'delegated', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'evidence_ids': [plain.id, web_id], 'target': 'facts', 'question': 'Compare facts'})},))
    visible = json.loads(session.conversation.events[-1]['content'])
    assert visible['source_truncated']
    assert visible['relevant_excerpts'][0]['source_start_line'] == 90
    assert visible['relevant_excerpts'][0]['source_evidence_id'] == web_id


def test_real_fetch_navigation_and_delegated_quote_round_trip(tmp_path):
    from pr_reviewer.tool_executors import execute_tool_request
    from pr_reviewer.specialist_runtime.web_evidence import SecureFetcher, SourcePolicy, SearchResultRegistry, HttpResponse
    policy = SourcePolicy.from_hosts(['docs.example.com'])
    registry = SearchResultRegistry()
    requests = []
    class Transport:
        def request(self, request):
            requests.append(request)
            if request.url.endswith('/chapter'):
                body = b'<h2>Chapter</h2><p>needle exact statement</p>'
            else:
                body = ('<h2>Unrelated</h2><p>' + 'filler ' * 10_000 +
                    '</p><h2>Useful</h2><p>needle <a href="/chapter">focused chapter</a></p>').encode()
            return HttpResponse(200, {'content-type': 'text/html'}, body)
    fetcher = SecureFetcher(policy, transport=Transport(), resolver=lambda *_: ['93.184.216.34'], max_bytes=32_000)
    def execute(name, args, **kwargs):
        return execute_tool_request(name, args, tmp_path, (), 'org/current', (),
            kwargs.get('max_response_bytes', 4000), 10, source_policy=policy,
            secure_fetcher=fetcher, search_result_registry=registry)
    gateway = ScriptedGateway([delegated_summary_response(start_line=3, end_line=3)])
    session = make_session(gateway, execute_tool=execute,
        tool_schemas=[{'name': name, 'parameters': {'type': 'object'}}
            for name in ['web_fetch', 'web_fetch_search_result']])
    session._execute_calls(({'id': 'first', 'name': 'web_fetch', 'arguments': json.dumps({
        'url': 'https://docs.example.com/manual', 'search_terms': ['needle']})},))
    visible = json.loads(session.conversation.events[-1]['content'])
    assert visible['selection']['excerpted']
    assert len(requests) == 1
    result_id = visible['navigation'][0]['result_id']
    session._execute_calls(({'id': 'delegate', 'name': DELEGATE_TOOL_SUMMARY_NAME,
        'arguments': json.dumps({'target': 'contract', 'question': 'What does the chapter state?',
            'tool_requests': [{'tool_name': 'web_fetch_search_result', 'arguments': {
                'result_id': result_id, 'search_terms': ['needle']}}]})},))
    assert len(requests) == 2
    visible = json.loads(session.conversation.events[-1]['content'])
    quote = visible['relevant_excerpts'][0]
    assert quote['text'] == 'needle exact statement'
    assert quote['source_start_line'] == quote['source_end_line'] == 3
    assert len(quote['document_hash']) == 64



@pytest.mark.parametrize("wrong_id", [False, True])
def test_delegated_summary_alias_preserves_verified_source_and_repairs_conflicts(wrong_id):
    selection = {"start_line": 1, "end_line": 1, "explanation": "Declaration"}
    if wrong_id:
        selection["source_evidence_id"] = "evidence:unknown"
    gateway = ScriptedGateway([
        invalid_response(json.dumps({"summary": "Enabled", "excerpts": [selection]})),
        delegated_summary_response(start_line=1, end_line=1),
    ])
    session = make_session(gateway, tool_schemas=[{"name": "read_file"}])
    session._execute_calls(({
        "id": "delegate", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
            "target": "feature toggle", "question": "Is it enabled?",
        }),
    },))
    assert len(gateway.requests) == 1 + wrong_id
    prompt = session._delegated_summary_conversation(target="test", question="Check?", source_evidence_id="E1", source="")
    assert "relevant_excerpts" in prompt.system
    if wrong_id:
        assert "source ID conflicts" in gateway.requests[1].messages
    visible = json.loads(session.conversation.events[-1]["content"])
    assert visible["source_truncated"] is False
    assert visible["relevant_excerpts"][0]["text"] == "contents:a.py"


def test_delegated_summary_repairs_an_invalid_source_range_once():
    gateway = ScriptedGateway([
        delegated_summary_response(start_line=99, end_line=99),
        delegated_summary_response(start_line=1, end_line=1),
    ])
    session = make_session(
        gateway, max_tokens=1024,
        tool_schemas=[{
            "name": "read_file", "description": "read",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"},
            }, "required": ["path"], "additionalProperties": False},
        }],
        execute_tool=lambda name, arguments, **kwargs: {
            "tool": name, "status": "ok",
            "result": {"content": "feature=true"},
        },
    )

    session._execute_calls(({
        "id": "delegate-1", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
            "target": "feature toggle", "question": "Is it enabled?",
        }),
    },))

    assert [request.max_tokens for request in gateway.requests] == [2048, 1024]
    assert gateway.requests[1].messages_contain('\\"start_line\\": 99')
    assert gateway.requests[1].messages_contain("99-99")
    assert gateway.requests[1].messages_contain("1-1")
    visible = json.loads(session.conversation.events[-1]["content"])
    assert visible["relevant_excerpts"][0]["text"] == "feature=true"


def test_delegated_excerpt_repair_reports_inclusive_count_and_keeps_valid_boundary():
    source = "\n".join(f"line {i}" for i in range(1, 401))
    parsed, error = SpecialistSession._validated_delegated_summary(
        delegated_summary_response(start_line=360, end_line=400).text, source,
    )
    assert parsed is None
    assert "360-400 contains 41 lines" in error
    assert "maximum 40" in error
    parsed, error = SpecialistSession._validated_delegated_summary(
        delegated_summary_response(start_line=361, end_line=400).text, source,
    )
    assert not error
    assert parsed["relevant_excerpts"][0]["text"].startswith("line 361\n")


def test_delegated_summary_extracts_multiline_text_with_source_line_endings():
    gateway = ScriptedGateway([
        delegated_summary_response(start_line=2, end_line=3),
    ])
    session = make_session(
        gateway, max_tokens=1024,
        tool_schemas=[{
            "name": "read_file", "description": "read",
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string"},
            }, "required": ["path"], "additionalProperties": False},
        }],
        execute_tool=lambda name, arguments, **kwargs: {
            "tool": name, "status": "ok",
            "result": {"content": 'heading\r\nvalue="a\\b"\r\nnext=true\r\ntail'},
        },
    )

    session._execute_calls(({
        "id": "delegate-1", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
            "target": "escaped value", "question": "What is configured?",
        }),
    },))

    visible = json.loads(session.conversation.events[-1]["content"])
    assert visible["relevant_excerpts"][0] == {
        "text": 'value=\"a\\b\"\r\nnext=true',
        "locator": "lines 2-3",
        "relevance": "Directly answers the focused question.",
    }


def test_delegated_summary_rejects_recursive_or_state_changing_inner_tools():
    session = make_session(
        ScriptedGateway([]),
        tool_schemas=[{
            "name": "read_file", "description": "read",
            "parameters": {"type": "object", "properties": {},
                           "additionalProperties": False},
        }],
    )

    session._execute_calls(({
        "id": "delegate-1", "name": DELEGATE_TOOL_SUMMARY_NAME,
        "arguments": json.dumps({
            "tool_requests": [{"tool_name": DELEGATE_TOOL_SUMMARY_NAME, "arguments": {}}],
            "target": "state", "question": "Summarize it",
        }),
    },))

    visible = json.loads(session.conversation.events[-1]["content"])
    assert "read-only evidence tool" in visible["error"]
    assert session.budget.snapshot().tool_calls == 0


@pytest.mark.parametrize("invalid_first", (False, True))
def test_delegated_summary_preserves_answer_when_optional_quotes_overflow(invalid_first):
    source = "header\n" + "é" * 1500 + "\ntail"
    responses = [delegated_summary_response()]
    if invalid_first:
        responses.insert(0, delegated_summary_response(start_line=999, end_line=999))
    gateway = ScriptedGateway(responses)
    session = make_session(
        gateway, max_tokens=1024, max_tool_result_bytes=1000,
        tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}],
        execute_tool=lambda name, args, **kwargs: {
            "tool": name, "status": "ok", "result": {"content": source},
        },
    )
    payload, record, _ = session._execute_delegated_summary(
        {"tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
         "target": "feature", "question": "Is it enabled?"},
        timeout=10, requested_obligation_ids=(), requested_targets=(),
    )
    assert payload["status"] == "ok"
    assert payload["summary"] == "The feature is enabled."
    assert payload["relevant_excerpts"] == []
    assert payload["omitted_excerpt_count"] == 1
    assert payload["source_evidence_id"] == record.id
    assert record.content == source
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= 1000
    assert len(gateway.requests) == (2 if invalid_first else 1)


def test_delegated_summary_repairs_range_and_required_body_size_together():
    gateway = ScriptedGateway([
        delegated_summary_response(start_line=360, end_line=400, summary="é" * 1200),
        delegated_summary_response(start_line=1, end_line=1),
    ])
    session = make_session(
        gateway, max_tokens=1024, max_tool_result_bytes=1000,
        tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}],
        execute_tool=lambda name, args, **kwargs: {
            "tool": name, "status": "ok", "result": {"content": "x\n" * 400},
        },
    )
    payload, _, _ = session._execute_delegated_summary(
        {"tool_requests": [{"tool_name": "read_file", "arguments": {"path": "a.py"}}],
         "target": "feature", "question": "Is it enabled?"},
        timeout=10, requested_obligation_ids=(), requested_targets=(),
    )
    assert payload["status"] == "ok"
    initial = json.loads(json.loads(gateway.requests[0].messages)[0]["content"])
    assert initial["result_budget_bytes"] == 1000
    repair = json.loads(gateway.requests[1].messages)[-1]["content"]
    assert "360-400 contains 41" in repair
    assert "1000 bytes" in repair
    assert "exceeds" in repair
    assert "reduce by at least" in repair


def test_specialist_protocol_requires_falsifying_changed_behavior_first():
    assignment = SpecialistAssignment(
        assignment_id="assignment-1", objective="Review the assigned behavior",
        primary_obligation_ids=("OB-code",), seed_paths=("a.py",),
    )

    prompt = specialist_assignment_prompt(assignment)

    assert "attempt to falsify the changed behavior" in prompt
    assert "before resolving an obligation" in prompt


def seed_successful_tool_exchange(
    session, *, call_id, path, content, reasoning="private analysis",
):
    result = {"status": "ok", "content": content}
    record, _collection = session.evidence_store.add_tool_result_with_collection(
        session_id=session.session_id,
        tool="read_file",
        arguments={"path": path},
        result=result,
    )
    session._tool_call_evidence_ids[call_id] = record.id
    session.conversation.add_assistant_turn(
        reasoning=reasoning,
        calls=[{
            "id": call_id,
            "name": "read_file",
            "arguments": json.dumps({"path": path}),
        }],
    )
    session.conversation.add_tool_result(
        call_id,
        {
            "evidence_id": record.id,
            "status": record.status,
            "content": record.content,
        },
    )
    return record


def test_obligation_state_tools_use_short_handles_without_repository_budget():
    session = make_session(ScriptedGateway([]))
    tool_names = {item["name"] for item in session.conversation.tool_schemas}
    before = session.budget.snapshot().tool_calls

    progressed = session._execute_calls(({
        "id": "explain-1", "name": "explain_obligation",
        "arguments": json.dumps({"target": "O1"}),
    },))

    assert {
        "explain_obligation", "get_obligation_status",
        "propose_obligation_resolution",
    }.issubset(tool_names)
    assert progressed is True
    assert session.budget.snapshot().tool_calls == before
    assert '"target": "O1"' in session.conversation.events[-1]["content"]
    assert "OB-code" not in session.conversation.events[-1]["content"]


def test_obligation_resolution_schema_requires_bounded_candidate_assessment():
    session = make_session(ScriptedGateway([]))
    schema = next(
        item["parameters"] for item in session.conversation.tool_schemas
        if item["name"] == "propose_obligation_resolution"
    )

    assessment = schema["properties"]["defect_assessment"]

    assert "defect_assessment" in schema["required"]
    assert assessment["properties"]["result"]["enum"] == [
        "none_observed", "candidates", "needs_followup",
    ]
    assert assessment["properties"]["candidate_drafts"]["maxItems"] == 3


def test_concrete_candidate_schema_excludes_non_actionable_info_severity():
    session = make_session(ScriptedGateway([]))
    schema = next(
        item["parameters"] for item in session.conversation.tool_schemas
        if item["name"] == "report_candidate"
    )

    assert schema["properties"]["severity"]["enum"] == [
        "minor", "major", "blocker",
    ]
    assert "confidence_rationale" not in schema["properties"]
    support = schema["properties"]["consequence_support"]
    assert support["properties"]["kind"]["enum"] == [
        "reachable_input_path", "failing_behavioral_test",
        "violated_invariant", "affected_consumer", "contradicting_evidence",
    ]


def test_investigation_lead_tool_is_bounded_and_resolution_is_assignment_scoped():
    ordinary = make_session(ScriptedGateway([]))
    ordinary_tools = {
        item["name"]: item["parameters"]
        for item in ordinary.conversation.tool_schemas
    }

    assert "report_investigation_lead" in ordinary_tools
    assert "resolve_investigation_lead" not in ordinary_tools
    lead_tool = next(item for item in ordinary.conversation.tool_schemas
                     if item["name"] == "report_investigation_lead")
    assert "checkpoint" not in lead_tool["description"].casefold()
    report_schema = ordinary_tools["report_investigation_lead"]
    assert report_schema["properties"]["evidence_ids"]["maxItems"] == 8
    assert report_schema["properties"]["affected_paths"]["maxItems"] == 8
    assert report_schema["properties"]["required_capability"]["enum"] == [
        "none", "repository", "tests", "web",
    ]

    assignment = SpecialistAssignment(
        assignment_id="lead-assignment",
        objective="Investigate the routed lead",
        investigation_leads=(InvestigationLead(
            lead_id="lead:abc123",
            summary="A caller may rely on the changed fallback.",
            affected_paths=("a.py",),
            evidence_ids=(),
            next_action="Trace the affected caller.",
            required_capability="repository",
            origin_session_id="S0",
        ),),
    )
    assigned = make_session(ScriptedGateway([]), assignment=assignment)
    assigned_tools = {item["name"] for item in assigned.conversation.tool_schemas}

    assert "resolve_investigation_lead" in assigned_tools
    prompt = json.loads(assigned._assignment_prompt().split("\n", 1)[1])
    assert prompt["investigation_lead_targets"] == [{
        "target": "L1",
        "summary": "A caller may rely on the changed fallback.",
        "affected_paths": ["a.py"],
        "evidence_ids": [],
        "next_action": "Trace the affected caller.",
        "required_capability": "repository",
    }]


@pytest.mark.parametrize("capability", ["repository", "none"])
def test_report_investigation_lead_retains_evidence_and_deduplicates(capability):
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-lead", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    arguments = {
        "summary": "The changed fallback may be relied on by another component.",
        "affected_paths": ["a.py"],
        "evidence_ids": [evidence_id],
        "next_action": "Trace consumers of the changed fallback.",
        "required_capability": capability,
    }

    first_progress = session._execute_calls(({
        "id": "lead-1", "name": "report_investigation_lead",
        "arguments": json.dumps(arguments),
    },))
    first = json.loads(session.conversation.events[-1]["content"])
    second_progress = session._execute_calls(({
        "id": "lead-2", "name": "report_investigation_lead",
        "arguments": json.dumps(arguments),
    },))
    second = json.loads(session.conversation.events[-1]["content"])

    assert first_progress is True
    assert first == {"accepted": True, "target": "L1", "duplicate": False}
    assert second_progress is False
    assert second == {"accepted": True, "target": "L1", "duplicate": True}
    result = session._snapshot()
    assert len(result.investigation_leads) == 1
    assert result.investigation_leads[0].evidence_ids == (evidence_id,)


@pytest.mark.parametrize("next_action", ["None.", "None. Review is complete.", "N/A", "No further investigation required."])
def test_completion_message_is_not_an_investigation_lead_or_progress(next_action):
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-lead", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    progressed = session._execute_calls(({
        "id": "done-lead", "name": "report_investigation_lead",
        "arguments": json.dumps({"summary": "Review complete, no further leads.",
            "next_action": next_action, "required_capability": "none",
            "evidence_ids": [evidence_id]}),
    },))
    assert progressed is False
    response = json.loads(session.conversation.events[-1]["content"])
    assert response["accepted"] is False
    assert "checkpoint" not in response["reason"].casefold()
    assert session._snapshot().investigation_leads == ()


def test_report_investigation_lead_rejects_unretained_evidence_and_unscoped_path():
    session = make_session(ScriptedGateway([]))

    progressed = session._execute_calls(({
        "id": "lead-invalid", "name": "report_investigation_lead",
        "arguments": json.dumps({
            "summary": "An unrelated path might have a problem.",
            "affected_paths": ["outside.py"],
            "evidence_ids": ["evidence:missing"],
            "next_action": "Inspect the unrelated path.",
            "required_capability": "repository",
        }),
    },))

    assert progressed is False
    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is False
    assert "retained evidence" in result["reason"]
    assert session._snapshot().investigation_leads == ()


@pytest.mark.parametrize("affected_paths,supporting_paths,accepted,normalized", [
    (["a.py"], ["docs/DeveloperGuide.md"], True, False),
    (["a.py", "docs/DeveloperGuide.md"], [], True, True),
    (["docs/DeveloperGuide.md"], ["a.py"], True, True),
    (["a.py"], ["a.py", "docs/DeveloperGuide.md"], True, True),
    ([], ["docs/DeveloperGuide.md"], False, False),
    (["a.py"], ["docs/Unknown.md"], False, False),
    (["a.py", "docs/Unknown.md"], [], False, False),
    (["a.py"], ["../docs/DeveloperGuide.md"], False, False),
    (["a.py"], ["/docs/DeveloperGuide.md"], False, False),
    (["a.py"], ["outside.py"], False, False),
])
def test_investigation_lead_supporting_paths_require_a_changed_anchor_and_readable_context(
    affected_paths, supporting_paths, accepted, normalized,
):
    session = make_session(
        ScriptedGateway([]), pr_changed_files=("a.py", "tests/test_a.py", "outside.py"),
        is_supporting_path=lambda path: path in {"docs/DeveloperGuide.md", "outside.py"},
    )
    session._execute_calls(({
        "id": "read-anchor", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "lead", "name": "report_investigation_lead",
        "arguments": json.dumps({
            "summary": "The changed fallback may contradict the documented contract.",
            "affected_paths": affected_paths,
            "supporting_paths": supporting_paths,
            "evidence_ids": [evidence_id],
            "next_action": "Read the documented fallback contract.",
            "required_capability": "repository",
        }),
    },))

    receipt = json.loads(session.conversation.events[-1]["content"])
    assert receipt["accepted"] is accepted
    leads = session._snapshot().investigation_leads
    if not accepted:
        assert leads == ()
        return
    assert leads[0].affected_paths == ("a.py",)
    assert leads[0].supporting_paths == ("docs/DeveloperGuide.md",)
    if normalized:
        assert receipt["warnings"]
        assert receipt["affected_paths"] == ["a.py"]
        assert receipt["supporting_paths"] == ["docs/DeveloperGuide.md"]
    assigned = make_session(ScriptedGateway([]), assignment=SpecialistAssignment(
        assignment_id="followup", objective="Check documented fallback",
        investigation_leads=leads, owned_changed_paths=("a.py",),
    ))
    prompt = json.loads(assigned._assignment_prompt().split("\n", 1)[1])
    assert prompt["investigation_lead_targets"][0]["supporting_paths"] == [
        "docs/DeveloperGuide.md",
    ]
    assert assigned.changed_files == ("a.py", "tests/test_a.py")
    session.apply_investigation_lead_feedback("L1", leads[0])
    feedback = session.conversation.events[-1]["content"].split("Lead: ", 1)[1]
    assert json.JSONDecoder().raw_decode(feedback)[0]["supporting_paths"] == [
        "docs/DeveloperGuide.md",
    ]


def test_assigned_investigation_lead_can_be_explicitly_resolved():
    lead = InvestigationLead(
        lead_id="lead:abc123",
        summary="The changed fallback may be relied on elsewhere.",
        affected_paths=("a.py",), evidence_ids=(),
        next_action="Trace the caller.", required_capability="repository",
        origin_session_id="S0",
    )
    assignment = SpecialistAssignment(
        assignment_id="lead-assignment", objective="Investigate routed lead",
        investigation_leads=(lead,),
    )
    session = make_session(ScriptedGateway([]), assignment=assignment)

    progressed = session._execute_calls(({
        "id": "resolve-lead", "name": "resolve_investigation_lead",
        "arguments": json.dumps({
            "target": "L1", "status": "resolved_no_issue",
            "reason": "The only caller supplies the required fallback explicitly.",
            "evidence_ids": [],
        }),
    },))

    assert progressed is True
    assert json.loads(session.conversation.events[-1]["content"]) == {
        "accepted": True, "target": "L1", "status": "resolved_no_issue",
    }
    resolution = session._snapshot().investigation_lead_resolutions[0]
    assert resolution.lead_id == "lead:abc123"
    assert resolution.status is InvestigationLeadStatus.RESOLVED_NO_ISSUE


@pytest.mark.parametrize("mode", ["no_issue", "blocked", "candidate", "candidate_repair", "mixed"])
def test_lead_followup_finishes_only_after_reported_work_is_saved(mode):
    lead = InvestigationLead(
        lead_id="lead:followup", summary="The changed branch may fail.",
        affected_paths=("a.py",), evidence_ids=(),
        next_action="Check the changed branch.", required_capability="repository",
        origin_session_id="S0",
    )
    gateway = ScriptedGateway([])
    session = make_session(gateway, assignment=SpecialistAssignment(
        assignment_id="lead-only", objective="Investigate the lead",
        seed_paths=("a.py",), investigation_leads=(lead,),
        primary_obligation_ids=("OB-code",) if mode == "mixed" else (),
    ))
    evidence = seed_successful_tool_exchange(
        session, call_id="lead-read", path="a.py", content="return wrong_state",
    )
    has_candidate = mode in {"candidate", "candidate_repair"}
    no_issue = tool_call_response("resolve_investigation_lead", {
        "target": "L1", "status": "blocked" if mode == "blocked" else "resolved_no_issue",
        "reason": "The caller supplies a fallback.", "evidence_ids": [evidence.id],
    }, call_id="resolve")
    if has_candidate:
        candidate = {
            "claim": "The changed branch returns the wrong state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
            "severity": "major", "category": "correctness",
            "supporting_evidence_ids": [evidence.id],
            "contradicting_evidence_ids": [],
            "related_targets": [],
            "consequence_support": reachable_consequence_support(),
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the changed state-transition test.",
        }
        submission = tool_call_response("report_candidate", candidate, call_id="finding")
        if mode == "candidate":
            # A trailing "no issue" call must not replace an admitted finding.
            submission = replace(submission, tool_calls=submission.tool_calls + no_issue.tool_calls)
        if mode == "candidate_repair":
            invalid = tool_call_response(
                "report_candidate", {**candidate, "severity": ""}, call_id="invalid",
            )
            gateway.responses.append(replace(no_issue, tool_calls=no_issue.tool_calls + invalid.tool_calls))
    else:
        submission = no_issue
    gateway.responses.extend([submission, checkpoint_response(inspected=[], unresolved=[])])

    result = session.explore()
    if mode != "mixed":
        session.settle_for_scheduling()
        result = session.finalize()

    resolution, = result.investigation_lead_resolutions
    expected_status = (
        "resolved_candidate" if has_candidate else "blocked" if mode == "blocked" else "resolved_no_issue"
    )
    assert resolution.status.value == expected_status
    assert resolution.evidence_ids == (evidence.id,)
    assert resolution.candidate_ids == result.checkpoint.candidate_finding_ids
    assert len(result.checkpoint.candidate_finding_ids) == has_candidate
    assert len(gateway.requests) == (2 if mode in {"mixed", "candidate_repair"} else 1)
    if mode == "mixed":
        assert result.checkpoint.working_summary == "The checkpoint retains the current working state."
        assert "without a final checkpoint" not in gateway.requests[0].messages
    else:
        assert "without a final checkpoint" in gateway.requests[0].messages
    if has_candidate:
        review = adjudicate_candidates(
            session.candidate_findings,
            {"decisions": [{"candidate_id": resolution.candidate_ids[0], "action": "keep"}]},
            session.evidence_store,
            obligations={},
            changed_files=("a.py",),
        )
        finding, = review.accepted
        assert finding.investigation_lead_id == lead.lead_id


@pytest.mark.parametrize("consult", [False, True])
def test_candidate_resolves_the_selected_investigation_lead(consult):
    lead = InvestigationLead(
        lead_id="lead:candidate", summary="The changed branch may fail.",
        affected_paths=("a.py",), evidence_ids=(),
        next_action="Prove the changed consequence.", required_capability="repository",
        origin_session_id="S0",
    )
    assignment = SpecialistAssignment(
        assignment_id="lead-assignment", objective="Investigate routed lead",
        primary_obligation_ids=("OB-code",), investigation_leads=(lead,),
    )
    session = make_session(ScriptedGateway([]), assignment=assignment)
    if consult:
        from pr_reviewer.specialist_runtime.investigations import InvestigationLedger

        ledger = InvestigationLedger("head")
        investigation = ledger.open(
            assignment.assignment_id, question="Can the caller observe invalid state?",
            next_action="Inspect caller", affected_paths=("a.py",), obligation_ids=("OB-tests",),
        )
        session.bind_investigation_handler(lambda _request: {}, lambda: ledger.snapshot().investigations)
        lead = replace(lead, lead_id="lead:consult", investigation_id=investigation.investigation_id)
        session.apply_investigation_lead_feedback("L2", lead)
        assert "no matching local obligation" in session.conversation.events[-1]["content"]
    session._execute_calls(({
        "id": "read-lead-candidate", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["L2" if consult else "L1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]

    session._execute_calls(({
        "id": "report-lead-candidate", "name": "report_candidate",
        "arguments": json.dumps({
            "claim": "The changed branch returns the wrong state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
            "severity": "major", "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "contradicting_evidence_ids": [], "related_targets": [] if consult else ["O1"],
            "consequence_support": reachable_consequence_support(),
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the changed state-transition test.",
        }),
    },))

    resolution = session._snapshot().investigation_lead_resolutions[0]
    assert resolution.lead_id == lead.lead_id
    if consult:
        assert session.candidate_findings[0].investigation_id == investigation.investigation_id
        assert not session.candidate_findings[0].related_obligation_ids
    assert resolution.status is InvestigationLeadStatus.RESOLVED_CANDIDATE
    assert resolution.candidate_ids == (session.candidate_findings[0].candidate_id,)


def test_investigation_lead_feedback_authorizes_targeted_tools_and_evidence_recovery():
    session = make_session(ScriptedGateway([]))
    lead = InvestigationLead(
        lead_id="lead:later", summary="A later controller lead.",
        affected_paths=("a.py",), evidence_ids=(),
        next_action="Inspect its consumer.", required_capability="repository",
        origin_session_id="S0",
    )

    session.apply_investigation_lead_feedback("L7", lead)
    progressed = session._execute_calls(({
        "id": "read-lead-target", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["L7"]}),
    },))

    assert progressed is True
    assert "resolve_investigation_lead" in {
        item["name"] for item in session.conversation.tool_schemas
    }
    assert "A later controller lead" in session.conversation.events[-2]["content"]
    record = seed_successful_tool_exchange(
        session, call_id="old-lead-read", path="a.py", content="old evidence",
    )
    session._compacted_evidence[record.id] = record
    recovered = session._read_compacted_evidence({
        "evidence_id": record.id, "target": "L7",
        "purpose": "contradiction_check", "offset": 0, "limit": 100,
    })
    assert recovered["status"] == "ok"


def test_followup_prior_work_exposes_only_selected_retained_evidence():
    session = make_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(
        session, call_id="prior-read", path="a.py", content="retained implementation",
    )
    lead = InvestigationLead(
        lead_id="lead:followup", summary="Check the remaining consumer.",
        affected_paths=("a.py",), evidence_ids=(), next_action="Trace the consumer.",
        required_capability="repository", origin_session_id="S0",
    )
    prior_work = {
        "missing_question": "Does the consumer preserve the value?",
        "evidence": [{"evidence_id": record.id, "excerpt": "retained"}],
    }
    from pr_reviewer.specialist_runtime.callbacks import freeze_callback_value
    session.apply_investigation_lead_feedback(
        *freeze_callback_value(("L7", lead, prior_work)),
    )
    feedback = session.conversation.events[-1]["content"]
    assert "Does the consumer preserve the value?" in feedback
    assert "not authoritative" in feedback
    recovered = session._read_compacted_evidence({
        "evidence_id": record.id, "target": "L7", "purpose": "contradiction_check",
    })
    assert recovered["content"] == "retained implementation"
    assert session.session_id in session.evidence_store.lookup_canonical(record.id).imported_by
    assert session._read_compacted_evidence({
        "evidence_id": record.id, "target": "L7", "purpose": "contradiction_check",
    })["replayed_compacted"] is True


def test_test_result_report_filter_and_pagination_retain_distinct_evidence():
    session = make_session([])
    session.test_results = (
        {"name": "other", "status": "failed", "report": "other.xml"},
        {"name": "first", "status": "failed", "report": "suite.xml"},
        {"name": "second", "status": "failed", "report": "suite.xml"},
        {"name": "passed", "status": "passed", "report": "suite.xml"},
    )
    query = {"name_regex": ".*", "status": "failed", "report": "suite.xml", "max_results": 1}
    first = session._read_test_results(query)
    second = session._read_test_results({**query, "offset": first["next_offset"]})
    assert first["total_matches"] == 2
    assert [t["name"] for t in first["tests"]] == ["first"]
    assert [t["name"] for t in second["tests"]] == ["second"]
    assert first["tests"][0]["evidence_id"] != second["tests"][0]["evidence_id"]
    assert second["next_offset"] is None
    assert second["truncated"] is False


def test_session_snapshot_projects_tool_activity_without_arguments():
    session = make_session(ScriptedGateway([]))
    calls = (
        {
            "id": "tool-ok", "name": "read_file",
            "arguments": json.dumps({"path": "a.py"}),
        },
        {
            "id": "tool-rejected", "name": "withdraw_candidate",
            "arguments": json.dumps({"target": "C9", "reason": "Not ours."}),
        },
        {
            "id": "tool-error", "name": "git_grep", "arguments": "{",
        },
    )
    session.conversation.add_assistant_turn(calls=calls)
    session._execute_calls(calls)

    result = session._snapshot()
    activity = {item["tool"]: item for item in result.tool_activity}

    assert "read_file" in result.advertised_tools
    assert activity["read_file"] == {
        "tool": "read_file", "calls": 1, "successful": 1,
        "rejected": 0, "deferred": 0, "errors": 0,
        "evidence_retained": 1,
    }
    assert activity["withdraw_candidate"]["rejected"] == 1
    assert activity["git_grep"]["errors"] == 1
    assert "arguments" not in json.dumps(result.tool_activity)


def test_tool_activity_records_every_deferred_call_before_compaction(monkeypatch):
    session = make_session(ScriptedGateway([]))
    monkeypatch.setattr(
        session, "_checkpoint_pressure_due", lambda **_kwargs: True,
    )
    calls = (
        {"id": "first", "name": "read_file", "arguments": "{}"},
        {"id": "second", "name": "git_grep", "arguments": "{}"},
    )

    session._execute_calls(calls)
    activity = {item["tool"]: item for item in session._tool_activity_snapshot()}

    assert activity["read_file"]["deferred"] == 1
    assert activity["git_grep"]["deferred"] == 1


def test_missing_defect_assessment_cannot_resolve_obligation():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-before-unassessed-resolution", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]

    session._execute_calls(({
        "id": "unassessed-resolution", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "The changed implementation was inspected.",
            "evidence_ids": [evidence_id], "next_actions": [],
        }),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is False
    assert result["reason"] == "missing or invalid defect_assessment"
    assert session.obligation_assessments.assessment("O1").disposition.value == "pending"


def test_later_assessment_supersedes_one_lead_without_reusing_its_handle():
    session = make_session(ScriptedGateway([]))
    base = {"candidate_drafts": [], "summary": "Inspect the changed consequence."}

    session._process_defect_assessment(
        target="O1", arguments={"defect_assessment": {
            **base, "result": "needs_followup",
        }}, evidence_ids=(),
    )
    assert [item["lead"] for item in session._defect_leads] == ["L1"]

    session._process_defect_assessment(
        target="O1", arguments={"defect_assessment": {
            **base, "result": "none_observed",
        }}, evidence_ids=(),
    )
    assert session._defect_leads == []

    session._process_defect_assessment(
        target="O1", arguments={"defect_assessment": {
            **base, "result": "needs_followup",
        }}, evidence_ids=(),
    )
    assert [item["lead"] for item in session._defect_leads] == ["L2"]


def test_obligation_resolution_accepts_valid_candidate_siblings_independently():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-candidate-drafts", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    valid = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major", "category": "correctness",
        "supporting_evidence_ids": [evidence_id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the changed state-transition test.",
    }
    invalid = dict(valid)
    invalid.pop("user_visible_consequence")

    checkpoint_candidate, reason = session._validate_candidate_from_checkpoint(
        valid,
        retained={record.id: record for record in session.evidence_store.snapshot().records},
        assigned={"OB-code", "OB-tests"},
    )
    assert checkpoint_candidate is not None, reason
    assert checkpoint_candidate.related_obligation_ids == ("OB-code",)

    session._execute_calls(({
        "id": "resolve-with-drafts", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "The assigned implementation was inspected.",
            "evidence_ids": [evidence_id], "next_actions": [],
            "defect_assessment": {
                "result": "candidates", "summary": "One concrete defect found.",
                "candidate_drafts": [valid, invalid],
            },
        }),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is True
    assert [item["accepted"] for item in result["candidate_results"]] == [True, False]
    assert len(session.candidate_findings) == 1
    model_payload = session._model_candidate_payload(session.candidate_findings[0])
    assert model_payload["related_targets"] == ["O1"]
    assert "related_obligation_ids" not in model_payload

    # Reusing the retained candidate must not invent another investigation lead.
    assessment = {"defect_assessment": {
        "result": "candidates", "summary": "The retained candidate describes the defect.",
        "candidate_drafts": [],
    }}
    payload, _ = session._process_defect_assessment(
        target="O1", arguments={"defect_assessment": {
            **assessment["defect_assessment"], "result": "needs_followup",
        }}, evidence_ids=(evidence_id,),
    )
    assert payload["defect_assessment"]["lead_retained"] is True
    payload, progressed = session._process_defect_assessment(
        target="O1", arguments=assessment, evidence_ids=(evidence_id,),
    )
    assert payload["defect_assessment"]["lead_retained"] is False
    assert progressed is False
    assert len(session.candidate_findings) == 1
    assert not any(item["target"] == "O1" for item in session._defect_leads)

    payload, _ = session._process_defect_assessment(
        target="O1", arguments={"defect_assessment": {
            **assessment["defect_assessment"], "candidate_drafts": [invalid],
        }}, evidence_ids=(evidence_id,),
    )
    assert payload["defect_assessment"]["lead_retained"] is True

    payload, _ = session._process_defect_assessment(
        target="O2", arguments=assessment, evidence_ids=(evidence_id,),
    )
    assert payload["defect_assessment"]["lead_retained"] is True

    session._execute_candidate_tool("withdraw", "withdraw_candidate", {
        "target": "C1", "reason": "Subsequent evidence disproved the claim.",
        "evidence_ids": [evidence_id],
    })
    payload, _ = session._process_defect_assessment(
        target="O1", arguments=assessment, evidence_ids=(evidence_id,),
    )
    assert payload["defect_assessment"]["lead_retained"] is True


def test_candidate_draft_survives_rejected_obligation_resolution():
    session = make_session(ScriptedGateway([]))
    session._process_defect_assessment(
        target="O2", arguments={"defect_assessment": {
            "result": "needs_followup",
            "summary": "A separate O2 defect lead still needs investigation.",
            "candidate_drafts": [],
        }}, evidence_ids=(),
    )
    session._execute_calls(({
        "id": "read-independent-candidate", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    draft = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major", "category": "correctness",
        "supporting_evidence_ids": [evidence_id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the changed state-transition test.",
    }

    session._execute_calls(({
        "id": "reject-obligation-keep-candidate",
        "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O2", "disposition": "covered",
            "reason": "The tests were allegedly covered.",
            "evidence_ids": [evidence_id], "next_actions": [],
            "defect_assessment": {
                "result": "candidates", "summary": "A separate defect was found.",
                "candidate_drafts": [draft],
            },
        }),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is False
    assert result["candidate_results"] == [{"accepted": True, "target": "C1"}]
    assert tuple(item.claim for item in session.candidate_findings) == (
        "The changed branch returns the wrong state.",
    )
    assert [item["target"] for item in session._defect_leads] == ["O2"]


def test_followup_defect_lead_survives_memory_and_gets_one_final_synthesis_turn():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-defect-lead", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    final_candidate = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major", "category": "correctness",
        "supporting_evidence_ids": [evidence_id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(),
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the changed state-transition test.",
    }
    gateway = ScriptedGateway([ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "candidate_drafts": [final_candidate], "dismissed_leads": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 10, "completion_tokens": 20},
        request_diagnostics={},
    )])
    session.gateway = gateway
    session._execute_calls(({
        "id": "retain-defect-lead", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "The assigned implementation was inspected.",
            "evidence_ids": [evidence_id], "next_actions": [],
            "defect_assessment": {
                "result": "needs_followup",
                "summary": "The return-state consequence needs one synthesis pass.",
                "candidate_drafts": [],
            },
        }),
    },))

    assert session._model_checkpoint_memory()["defect_leads"]

    result = session.finalize()

    assert len(gateway.requests) == 1
    assert gateway.requests[0].tools_enabled is False
    assert tuple(item.claim for item in session.candidate_findings) == (
        "The changed branch returns the wrong state.",
    )
    assert result.report["candidate_finding_ids"]


def test_synthesis_recovers_checkpoint_drafts_but_does_not_infer_dismissals():
    gateway = ScriptedGateway([candidate_checkpoint_response(["recovered"])])
    session = make_session(gateway)
    session._execute_calls(({
        "id": "read-synthesis", "name": "read_file", "arguments": json.dumps({"path": "a.py"}),
    },))
    session._defect_leads = [{"lead": "L1", "target": "O2", "summary": "Check caller", "evidence_ids": []}]
    session._synthesize_defect_leads()
    assert gateway.requests[0].messages_contain("dismissed_leads")
    assert len(session.candidate_findings) == 1
    assert session._defect_leads[0]["lead"] == "L1"


def test_final_synthesis_repairs_rejected_candidates_once_with_tools_disabled():
    session = make_session(ScriptedGateway([]), model_turns=4)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "content": "changed implementation"},
        category="implementation", source="a.py",
    )
    base = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches the invalid branch.",
        "severity": "major", "category": "correctness",
        "supporting_evidence_ids": [record.id],
        "contradicting_evidence_ids": [], "related_targets": ["O1"],
        "user_visible_consequence": "The operation returns the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    rejected = {**base, "consequence_support": {
        "kind": "affected_consumer",
        "producer_evidence_id": record.id,
        "consumer_evidence_id": "evidence:not-retained",
        "outcome": "The operation returns the wrong state.",
    }}
    repaired = {**base, "consequence_support": {
        "kind": "reachable_input_path",
        "input": "changed state",
        "condition": "invalid branch",
        "outcome": "The operation returns the wrong state.",
    }}
    gateway = ScriptedGateway([
        ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps({
                "candidate_drafts": [rejected], "dismissed_leads": [],
            }), text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            request_diagnostics={},
        ),
        ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps({
                "candidate_drafts": [repaired],
            }), text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            request_diagnostics={},
        ),
    ])
    session.gateway = gateway
    session._defect_leads = [{
        "lead": "L1", "target": "O1", "summary": "Wrong-state lead",
        "evidence_ids": [record.id],
    }]

    session._synthesize_defect_leads()

    assert len(gateway.requests) == 2
    assert all(request.tools_enabled is False for request in gateway.requests)
    assert gateway.requests[1].messages_contain(
        "affected_consumer.consumer_evidence_id"
    )
    assert len(session.candidate_findings) == 1
    diagnostic = session._defect_synthesis_diagnostic
    assert diagnostic["repair_attempted"] is True
    assert diagnostic["initial_candidate_results"][0]["accepted"] is False
    assert diagnostic["repair_candidate_results"] == [
        {"accepted": True, "target": "C1"},
    ]


def test_final_synthesis_repairs_rejected_candidates_independently():
    session = make_session(ScriptedGateway([]), model_turns=6)
    record = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "content": "changed implementation"},
        category="implementation", source="a.py",
    )

    def draft(claim):
        return {
            "claim": claim,
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches the invalid branch.",
            "severity": "major", "category": "correctness",
            "supporting_evidence_ids": [record.id],
            "contradicting_evidence_ids": [], "related_targets": ["O1"],
            "consequence_support": {
                "kind": "affected_consumer",
                "producer_evidence_id": record.id,
                "consumer_evidence_id": "evidence:not-retained",
            },
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the state transition test.",
        }

    first = draft("First rejected defect.")
    second = draft("Second rejected defect.")
    repaired = {
        **first,
        "consequence_support": {
            "kind": "reachable_input_path",
            "input": "changed state", "condition": "invalid branch",
            "outcome": "The operation returns the wrong state.",
        },
    }
    gateway = ScriptedGateway([
        ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps({
                "candidate_drafts": [first, second], "dismissed_leads": [],
            }), text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            request_diagnostics={},
        ),
        ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps({
                "candidate_drafts": [repaired],
            }), text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            request_diagnostics={},
        ),
        ModelTurnResult(
            response={}, tool_calls=(), text='{"candidate_drafts":[',
            text_source="content", finish_reason="length",
            usage={"prompt_tokens": 10, "completion_tokens": 2_048},
            request_diagnostics={},
        ),
    ])
    session.gateway = gateway
    session._defect_leads = [{
        "lead": "L1", "target": "O1", "summary": "Wrong-state leads",
        "evidence_ids": [record.id],
    }]

    session._synthesize_defect_leads()

    assert len(gateway.requests) == 3
    first_repair = json.loads(gateway.requests[1].messages)[-1]["content"]
    second_repair = json.loads(gateway.requests[2].messages)[-1]["content"]
    assert "First rejected defect" in first_repair
    assert "Second rejected defect" not in first_repair
    assert "Second rejected defect" in second_repair
    assert "First rejected defect" not in second_repair
    assert tuple(item.claim for item in session.candidate_findings) == (
        "First rejected defect.",
    )
    diagnostic = session._defect_synthesis_diagnostic
    assert diagnostic["repair_status"] == "partial"
    assert diagnostic["repair_attempts"][0]["status"] == "valid"
    assert diagnostic["repair_attempts"][1]["status"] == "output_limit"


@pytest.mark.parametrize("pressure", [False, True])
def test_candidate_tools_report_and_withdraw_with_short_session_handles(tmp_path, monkeypatch, pressure):
    from pr_reviewer.tool_executors import read_file

    (tmp_path / "a.py").write_text(
        "def changed(state):\n    if state:\n        state = 'wrong'\n    return state\n# tail\n",
        encoding="utf-8",
    )
    session = make_session(ScriptedGateway([]), execute_tool=lambda name, arguments, **kwargs: {
        "tool": name, "status": "ok", "result": read_file(
            arguments["path"], tmp_path, offset=arguments["offset"], limit=arguments["limit"],
        ),
    })
    tool_names = {item["name"] for item in session.conversation.tool_schemas}
    before = session.budget.snapshot().tool_calls
    session._execute_calls(({
        "id": "read-candidate", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "offset": 1, "limit": 4, "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]

    report_calls = ({
        "id": "report-1", "name": "report_candidate",
        "arguments": json.dumps({
            "claim": "The changed branch returns the wrong state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
            "severity": "major",
            "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "contradicting_evidence_ids": [],
            "related_targets": ["O1"],
            "consequence_support": reachable_consequence_support(),
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the changed state-transition test.",
        }),
    },)
    with monkeypatch.context() as scoped:
        if pressure:
            scoped.setattr(session, "_checkpoint_pressure_due", lambda **kwargs: True)
        progressed = session._execute_calls(report_calls)

    report = json.loads(session.conversation.events[-1]["content"])
    assert {"report_candidate", "withdraw_candidate"}.issubset(tool_names)
    assert progressed is True
    assert report == {"accepted": True, "target": "C1"}
    assert len(session.candidate_findings) == 1
    candidate_id = session.candidate_findings[0].candidate_id
    assert candidate_id != "C1"
    assert session.budget.snapshot().tool_calls == before + 1
    if pressure:
        assert session._accepted_work[0].checkpoint.candidate_finding_ids == (candidate_id,)
        assert not session._deferred_tool_results
        session._tool_calls_deferred_for_checkpoint = False

    progressed = session._execute_calls(({
        "id": "withdraw-1", "name": "withdraw_candidate",
        "arguments": json.dumps({
            "target": "C1",
            "reason": "The later consumer evidence disproves reachability.",
            "evidence_ids": [evidence_id],
        }),
    },))

    withdrawal = json.loads(session.conversation.events[-1]["content"])
    assert progressed is True
    assert withdrawal == {"accepted": True, "target": "C1", "status": "withdrawn"}
    assert session.candidate_findings == ()
    payload = session._cumulative_checkpoint_payload()
    assert payload["candidate_statuses"] == {"C1": "withdrawn"}
    assert payload["candidate_withdrawals"]["C1"]["reason"].startswith(
        "The later consumer evidence"
    )


def test_withdraw_candidate_rejects_unknown_or_foreign_handle():
    session = make_session(ScriptedGateway([]))

    progressed = session._execute_calls(({
        "id": "withdraw-unknown", "name": "withdraw_candidate",
        "arguments": json.dumps({"target": "C9", "reason": "Not this session."}),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert progressed is False
    assert result == {
        "accepted": False,
        "target": "C9",
        "reason": "unknown candidate target",
    }


def test_specialist_assignment_exposes_controller_obligation_handles():
    assignment = SpecialistAssignment(
        assignment_id="assignment-1",
        objective="Review the assigned behavior",
        primary_obligation_ids=("OB-code", "OB-tests"),
        seed_paths=("a.py",),
    )

    prompt = specialist_assignment_prompt(assignment)
    payload = json.loads(prompt.split("\n", 1)[1])

    assert payload["obligation_targets"] == [
        {"target": "O1"},
        {"target": "O2"},
    ]
    assert "OB-code" not in prompt
    assert "compatibility fallback" not in prompt
    assert "Use the short target handles" in payload["obligation_protocol"]


def test_component_assignment_prompt_exposes_group_context_without_per_file_jobs():
    assignment = Assignment(
        id="assignment-backend", title="Backend", objective="Review backend behavior",
        obligation_ids=("OB-backend",), recipe_ids=("identity",),
        lenses=("correctness",), seed_paths=("contracts/request.json",),
        boundary_paths=("contracts/request.json",),
        expected_evidence=("implementation",), estimated_turns=2,
        priority="high", owner_component_id="backend",
        owned_changed_paths=("backend/a.py", "backend/b.py"),
        obligation_briefs=(ObligationBrief(
            obligation_id="OB-backend", subject="backend",
            explanation="Review backend request handling.", risk_tier="high",
            required_evidence=("implementation",), satisfaction_predicates=(),
            scope=("backend/a.py", "backend/b.py"),
            recipe_objective="Preserve request identity across handlers.",
            recipe_invariants=("Validated identity reaches every handler.",),
            evidence_hints=("consumer tests",),
        ),),
    )

    payload = json.loads(specialist_assignment_prompt(assignment).split("\n", 1)[1])

    assert payload["group_context"] == {
        "boundary_hints": ["contracts/request.json"],
        "evidence_hints": ["consumer tests"],
        "invariants": ["Validated identity reaches every handler."],
        "objective": "Review backend behavior",
        "owner_component_id": "backend",
        "owned_changed_paths": ["backend/a.py", "backend/b.py"],
        "recipe_objectives": ["Preserve request identity across handlers."],
    }
    assert len(payload["obligation_targets"]) == 1


def test_delegated_remainder_check_scope_matches_the_child_owned_paths():
    obligation = CoverageObligation(
        "check", "remainder-check", "Where is the new behavior tested?",
        owner_component_id="repository-remainder", scope=("a.py", "b.py"),
        required_evidence_categories=("implementation",),
    )
    child = SpecialistAssignment(
        assignment_id="child", objective="Review the delegated behavior",
        primary_obligation_ids=(obligation.id,), owner_component_id="repository-remainder",
        owned_changed_paths=("b.py",), parent_assignment_id="parent",
    )
    session = make_session(ScriptedGateway([]), assignment=child, obligations=(obligation,))
    (scoped,) = session._session_obligations()
    assert scoped.scope == ("b.py",)


def test_boundary_followup_prompt_does_not_claim_other_obligations_paths():
    assignment = SpecialistAssignment(
        assignment_id="publishing-followup", objective="Check publication boundary",
        primary_obligation_ids=("boundary",),
        permitted_boundaries=("publishing.py",),
    )
    obligations = tuple(CoverageObligation(
        obligation_id=key, origin="component", subject=key,
        owner_component_id=key, scope=(path,), seed_hints=(hint,),
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("recorded_evidence",),
        risk_tier="normal", unresolved_policy="record_unknown",
    ) for key, path, hint in (
        ("boundary", "publishing.py", "contracts.py"),
        ("other", "redact.py", "unrelated.py"),
    ))
    payload = json.loads(specialist_assignment_prompt(
        assignment, obligations=obligations,
    ).split("\n", 1)[1])
    assert payload["group_context"]["owned_changed_paths"] == ["publishing.py"]
    assert payload["permitted_boundaries"] == ["publishing.py", "contracts.py"]
    assert len(payload["obligation_briefs"]) == 1


def test_group_assessment_fields_and_partial_disposition_are_in_tool_and_checkpoint_schemas():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["O1"]),
    ])
    session = make_component_group_session(gateway)
    initial_payload = json.loads(
        session.conversation.events[0]["content"].split("\n", 1)[1]
    )
    assert initial_payload["group_context"]["recipe_objectives"] == [
        "Preserve request identity across handlers."
    ]
    assert initial_payload["group_context"]["invariants"] == [
        "Validated identity reaches every handler."
    ]
    tool_schema = next(
        item["parameters"] for item in session.conversation.tool_schemas
        if item["name"] == "propose_obligation_resolution"
    )

    assert "partially_covered" in tool_schema["properties"]["disposition"]["enum"]
    assert {"assessed_paths", "omitted_paths"} <= set(tool_schema["required"])
    assert "actual observed behavior" in tool_schema["properties"]["reason"][
        "description"
    ]

    session.request_checkpoint()
    checkpoint_item = gateway.requests[0].response_schema[
        "properties"
    ]["obligation_updates"]["items"]
    assert "partially_covered" in checkpoint_item["properties"]["disposition"]["enum"]
    assert {"assessed_paths", "omitted_paths"} <= set(checkpoint_item["required"])
    assert "actual observed behavior" in checkpoint_item["properties"]["reason"][
        "description"
    ]


def test_tool_and_checkpoint_group_updates_return_identical_validation_feedback():
    tool_session = make_component_group_session(ScriptedGateway([]))
    update = {
        "target": "O1", "disposition": "partially_covered",
        "reason": "The handler behavior was assessed.",
        "assessed_paths": ["backend/a.py"],
        "omitted_paths": ["backend/a.py"],
        "evidence_ids": [], "next_actions": ["Recheck backend/a.py."],
    }
    tool_session._execute_calls(({
        "id": "group-update", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            **update,
            "defect_assessment": {
                "result": "none_observed", "summary": "No concrete defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))
    tool_feedback = json.loads(tool_session.conversation.events[-1]["content"])

    checkpoint_session = make_component_group_session(ScriptedGateway([]))
    checkpoint = checkpoint_session._checkpoint_from_text(json.dumps({
        "unresolved": [], "obligation_updates": [update],
        "candidate_updates": [], "new_candidates": [],
        "unknowns": [], "proposed_next_actions": [],
    }))

    assert checkpoint is not None
    assert tool_feedback["accepted"] is False
    assert checkpoint_session._last_checkpoint_rejections[0].reason == tool_feedback["reason"]


@pytest.mark.parametrize("checkpoint", [True, False])
def test_obligation_can_open_a_question_with_inferred_target_and_path(checkpoint):
    session = make_session(ScriptedGateway([]))
    opened = []

    def handle(request):
        opened.append(request)
        return {"accepted": True, "investigation_id": "I1", "revision": 1}

    session.bind_investigation_handler(handle, lambda: ())
    question = {"question": "Does the real caller accept this?", "next_action": "Read caller"}
    update = {
        "target": "O1", "disposition": "unresolved", "reason": "Caller contract is unclear.",
        "assessed_paths": ["a.py"], "omitted_paths": [], "evidence_ids": [],
        "investigation_updates": [question, {"investigation_id": "I2", "status": "answered"}],
    }
    if checkpoint:
        body = json.loads(checkpoint_response(inspected=[], unresolved=["O2"]).content)
        body["obligation_updates"] = [update]
        assert session._checkpoint_from_text(json.dumps(body)) is not None
    else:
        update["defect_assessment"] = {"result": "needs_followup", "summary": "Check caller", "candidate_drafts": []}
        session._execute_calls(({"id": "question", "name": "propose_obligation_resolution",
                                 "arguments": json.dumps(update)},))
    assert opened == [{**question, "path": "a.py", "targets": ["OB-code"]}]
    receipt = session.conversation.events[-1]["content"]
    assert "invalid_update" in receipt and "I1" in receipt


def test_candidate_repair_distinguishes_changed_but_unowned_location():
    session = make_session(ScriptedGateway([]), pr_changed_files=("a.py", "other.py"))
    feedback = session._candidate_rejection_diagnostic(
        "missing-changed-causal-file", retained={}, lead="",
        candidate={"affected_location": "other.py:4"},
    )
    assert "outside your assignment" in feedback["repair_hints"][0]


def test_tool_and_checkpoint_accept_partial_coverage_without_an_investigation():
    def seed_partial(session):
        session._execute_calls(({
            "id": "read-backend-a", "name": "read_file",
            "arguments": json.dumps({"path": "backend/a.py", "targets": ["O1"]}),
        },))
        evidence_id = json.loads(session.conversation.events[-1]["content"])[
            "evidence_id"
        ]
        session._execute_calls(({
            "id": "accept-backend-a", "name": "propose_obligation_resolution",
            "arguments": json.dumps({
                "target": "O1", "disposition": "partially_covered",
                "reason": "The first handler preserves validated identity.",
                "assessed_paths": ["backend/a.py"], "omitted_paths": [],
                "evidence_ids": [evidence_id],
                "next_actions": ["Inspect backend/b.py."],
                "defect_assessment": {
                    "result": "none_observed",
                    "summary": "No concrete defect observed.",
                    "candidate_drafts": [],
                },
            }),
        },))
        return evidence_id, session.obligation_assessments.assessment("O1")

    update = {
        "target": "O1", "disposition": "partially_covered",
        "reason": "Both handlers were inspected but a behavioral gap remains.",
        "assessed_paths": ["backend/b.py"], "omitted_paths": [],
        "next_actions": [],
    }
    tool_session = make_component_group_session(ScriptedGateway([]))
    tool_evidence_id, tool_before = seed_partial(tool_session)
    tool_session._execute_calls(({
        "id": "invalid-partial", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            **update, "evidence_ids": [tool_evidence_id],
            "defect_assessment": {
                "result": "none_observed", "summary": "A gap remains.",
                "candidate_drafts": [],
            },
        }),
    },))
    tool_feedback = json.loads(tool_session.conversation.events[-1]["content"])

    checkpoint_session = make_component_group_session(ScriptedGateway([]))
    checkpoint_evidence_id, checkpoint_before = seed_partial(checkpoint_session)
    checkpoint = checkpoint_session._checkpoint_from_text(json.dumps({
        "unresolved": [],
        "obligation_updates": [{
            **update, "evidence_ids": [checkpoint_evidence_id],
        }],
        "candidate_updates": [], "new_candidates": [],
        "unknowns": [], "proposed_next_actions": [],
    }))

    assert checkpoint is not None
    assert tool_feedback["accepted"] is True
    assert not checkpoint_session._last_checkpoint_rejections
    for before, session in (
        (tool_before, tool_session),
        (checkpoint_before, checkpoint_session),
    ):
        after = session.obligation_assessments.assessment("O1")
        assert after.disposition.value == "partially_covered"
        assert after.next_actions == ()
        assert after.assessed_paths == ("backend/a.py", "backend/b.py")
        assert after.assessment_version == before.assessment_version + 1


def test_partial_group_assessment_survives_checkpoint_compaction_and_reconstruction():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["O1"]),
    ])
    session = make_component_group_session(gateway)
    session._execute_calls(({
        "id": "read-backend-a", "name": "read_file",
        "arguments": json.dumps({"path": "backend/a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "assess-backend-a", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "partially_covered",
            "reason": "The first handler preserves validated request identity.",
            "assessed_paths": ["backend/a.py"], "omitted_paths": [],
            "evidence_ids": [evidence_id],
            "next_actions": ["Inspect backend/b.py retry behavior."],
            "defect_assessment": {
                "result": "none_observed", "summary": "No concrete defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))
    accepted = session.obligation_assessments.assessment("O1")

    session.request_checkpoint("context-pressure", disposition="compact_resume")

    retained = session.obligation_assessments.assessment("O1")
    assert retained.evidence_ids == accepted.evidence_ids
    assert retained.assessed_paths == ("backend/a.py",)
    assert retained.omitted_paths == ("backend/b.py",)
    assert retained.assessment_version == 1
    payload = session._cumulative_checkpoint_payload()["latest_checkpoint"]
    assert payload["obligation_assessments"][0]["assessed_paths"] == ["backend/a.py"]
    assert session._model_checkpoint_memory()["obligation_assessments"][0][
        "assessment_version"
    ] == 1
    checkpoint_prompt = json.loads(gateway.requests[0].messages)[-1]["content"]
    assert "No obligations are pending; return empty" not in checkpoint_prompt
    assert "backend/b.py" in checkpoint_prompt

    session.obligation_assessments = ObligationAssessmentLedger(
        session_id=session.session_id, obligations=session.coverage.obligations(),
        obligation_ids=("OB-backend",),
    )
    assert session._reconstruct_from_valid_checkpoint() is True
    restored = session.obligation_assessments.assessment("O1")
    assert restored.evidence_ids == accepted.evidence_ids
    assert restored.assessed_paths == accepted.assessed_paths


def test_local_repository_evidence_gets_head_provenance_but_remote_and_web_do_not():
    head_sha = "a" * 40
    session = make_session(ScriptedGateway([]), repository_head_sha=head_sha)
    for call_id, tool, arguments in (
        ("local", "read_file", {"path": "a.py"}),
        ("remote", "read_remote_file", {
            "repository": "other/repo", "ref": "b" * 40, "path": "a.py",
        }),
        ("web", "web_fetch", {"url": "https://example.com/docs"}),
    ):
        session._execute_calls(({
            "id": call_id, "name": tool, "arguments": json.dumps(arguments),
        },))

    records = {record.tool: record for record in session.evidence_store.snapshot().records}
    assert records["read_file"].provenance.head_sha == head_sha
    assert records["read_file"].provenance.source_classification == "repository-source"
    assert records["read_remote_file"].provenance.head_sha is None
    assert records["web_fetch"].provenance.head_sha is None


def test_delegated_local_repository_source_gets_the_same_head_provenance():
    head_sha = "c" * 40
    session = make_session(ScriptedGateway([]), repository_head_sha=head_sha)

    _result, record, _collection = session._fetch_delegated_source(
        {
            "tool_name": "read_file",
            "arguments": {"path": "a.py"},
            "target": "O1",
            "question": "What behavior does the handler implement?",
        },
        timeout=10,
        requested_obligation_ids=("OB-code",),
        requested_targets=("O1",),
    )

    assert record is not None
    assert record.provenance.head_sha == head_sha
    assert record.provenance.source_classification == "repository-source"


@pytest.mark.parametrize("disposition", [CheckpointDisposition.COMPACT_RESUME, CheckpointDisposition.PAUSE])
def test_scan_checkpoint_leaves_untouched_obligations_pending_until_deep_review(disposition):
    gateway = ScriptedGateway([checkpoint_response(
        inspected=[], unresolved=[], obligation_updates=[], candidate_updates=[], new_candidates=[],
        working_summary="Scan still in progress.", completed_steps=["Read the first page."],
    )])
    session = make_session(gateway, pr_changed_files=("a.py",), tool_schemas=[{"name": "read_pr_diff"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)
    result = session.request_checkpoint("deferred-tool-result-growth", disposition=disposition)
    assert not result.degraded and len(gateway.requests) == 1
    assert "leave untouched obligations pending" in gateway.requests[0].messages
    assert all(x.disposition.value == "pending" for x in session.obligation_assessments.assessments())
    assert session._scan_pending()
    session._scan_outcome = {"status": "partial"}
    assert session._checkpoint_from_text('{"unresolved":[],"obligation_updates":[]}') is None


def test_checkpoint_repairs_only_missing_obligation_dispositions():
    session = make_session(ScriptedGateway([
        checkpoint_response(
            inspected=[], unresolved=[],
            obligation_updates=[], candidate_updates=[], new_candidates=[],
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ]))

    result = session.request_checkpoint("checkpoint-retention-reserve")

    assert result.degraded is False
    repair_prompt = next(
        event["content"] for event in session.conversation.events
        if event.get("kind") == "user" and "Repair the previous checkpoint" in event["content"]
    )
    assert "Missing obligation decisions: O1, O2" in repair_prompt
    assert '"pending_obligations"' in repair_prompt
    assert '"target": "O1"' in repair_prompt
    assert '"target": "O2"' in repair_prompt


def test_checkpoint_repairs_partially_declared_pending_obligations():
    session = make_session(ScriptedGateway([
        checkpoint_response(
            inspected=[], unresolved=["OB-code"],
            obligation_updates=[], candidate_updates=[], new_candidates=[],
        ),
        checkpoint_response(
            inspected=[], unresolved=["OB-code", "OB-tests"],
            obligation_updates=[], candidate_updates=[], new_candidates=[],
        ),
    ]))

    result = session.request_checkpoint("checkpoint-retention-reserve")

    assert result.degraded is False
    repair_prompt = next(
        event["content"] for event in session.conversation.events
        if event.get("kind") == "user" and "Repair the previous checkpoint" in event["content"]
    )
    assert "Missing obligation decisions: O2" in repair_prompt


def test_checkpoint_normalizes_safe_obligation_update_aliases_and_defaults():
    session = make_session(ScriptedGateway([]))
    payload = {
        "unresolved": [],
        "obligation_updates": [
            {"target": "O1", "status": "blocked", "notes": "Needs a consumer trace."},
            {"target": "O2", "disposition": "blocked", "conclusion": "Tests remain unread."},
        ],
        "candidate_updates": [],
        "new_candidates": [],
        "unknowns": [],
    }

    checkpoint = session._checkpoint_from_text(json.dumps(payload))

    assert checkpoint is not None
    assessments = session.obligation_assessments.assessments()
    assert [item.disposition.value for item in assessments] == ["blocked", "blocked"]
    assert assessments[0].reason == "Needs a consumer trace."
    assert assessments[0].evidence_ids == ()
    assert assessments[0].next_actions == ()


def test_checkpoint_records_precise_rejection_for_invalid_update():
    session = make_session(ScriptedGateway([]))
    payload = {
        "unresolved": ["O2"],
        "obligation_updates": [{"target": "O1", "status": "maybe"}],
        "candidate_updates": [], "new_candidates": [], "unknowns": [],
        "proposed_next_actions": ["Inspect the remaining test obligation."],
    }

    assert session._checkpoint_from_text(json.dumps(payload)) is not None
    assert tuple(
        (item.target, item.reason)
        for item in session._last_checkpoint_rejections
    ) == (("O1", "invalid disposition"),)


def test_checkpoint_schema_can_account_for_large_combined_assignment():
    obligations = tuple(
        CoverageObligation(
            obligation_id=f"OB-{index}", origin="test", subject=f"src/{index}.py",
            required_evidence_categories=("implementation",),
            scope=(f"src/{index}.py",),
        )
        for index in range(16)
    )
    assignment = SpecialistAssignment(
        assignment_id="large-assignment",
        objective="Review the combined behavior",
        primary_obligation_ids=tuple(item.id for item in obligations),
    )
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=[], unresolved=[item.id for item in obligations],
        ),
    ])
    session = make_session(
        gateway, assignment=assignment, obligations=obligations,
    )

    session.request_checkpoint("checkpoint-retention-reserve")

    schema = gateway.requests[0].response_schema
    assert schema["properties"]["obligation_updates"]["maxItems"] >= 16


def test_resolution_accepts_owned_full_id_and_stringified_array_arguments():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    read_result = json.loads(session.conversation.events[-1]["content"])

    session._execute_calls(({
        "id": "resolve-1", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "OB-code",
            "disposition": "covered",
            "reason": "The changed implementation preserves the contract.",
            "evidence_ids": json.dumps([read_result["evidence_id"]]),
            "next_actions": "[]",
            "defect_assessment": {
                "result": "none_observed", "summary": "No defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))

    proposal = json.loads(session.conversation.events[-1]["content"])
    assert proposal == {
        "accepted": True,
        "target": "O1",
        "disposition": "covered",
        "reason": "accepted",
        "eligible_evidence_ids": [read_result["evidence_id"]],
        "ignored_supplemental_evidence_ids": [],
        "assessed_paths": [],
        "omitted_paths": [],
        "assessment_version": 1,
        "candidate_results": [],
        "defect_assessment": {
            "result": "none_observed", "lead_retained": False,
        },
    }


def test_repeated_identical_obligation_rejection_pauses_instead_of_compacting():
    rejected = tool_call_response(
        "propose_obligation_resolution",
        {
            "target": "not-assigned",
            "disposition": "covered",
            "reason": "The implementation was inspected.",
            "evidence_ids": [],
            "next_actions": [],
            "defect_assessment": {
                "result": "none_observed", "summary": "No defect observed.",
                "candidate_drafts": [],
            },
        },
        call_id="reject-1",
    )
    rejected_again = replace(
        rejected,
        tool_calls=({**rejected.tool_calls[0], "id": "reject-2"},),
    )
    gateway = ScriptedGateway([
        rejected,
        rejected_again,
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, model_turns=6)

    result = session.explore()

    assert len(gateway.requests) == 3
    assert result.state.value == "checkpoint"
    assert session._finalization_diagnostics[-1]["reason"] == (
        "repeated-obligation-rejection"
    )
    assert session._finalization_diagnostics[-1]["disposition"] == "pause"


def test_targeted_read_retains_neutral_evidence_until_resolution_is_accepted():
    session = make_session(ScriptedGateway([]))
    read = {
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    }

    session._execute_calls((read,))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["coverage_effect"] == "neutral_evidence_retained"
    assert result["eligible_targets"] == ["O1"]
    assert session.coverage.obligation_statuses()["OB-code"].value == "pending"

    session._execute_calls(({
        "id": "resolve-1", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "The changed implementation preserves the contract.",
            "evidence_ids": [result["evidence_id"]], "next_actions": [],
            "defect_assessment": {
                "result": "none_observed", "summary": "No defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))

    proposal = json.loads(session.conversation.events[-1]["content"])
    assert proposal["accepted"] is True
    assert session.coverage.obligation_statuses()["OB-code"].value == "pending"
    assert session.obligation_assessments.assessment("O1").disposition.value == "covered"


def test_untargeted_read_is_not_associated_with_every_current_gap():
    session = make_session(ScriptedGateway([]))

    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["eligible_targets"] == []
    assert session.evidence_store.snapshot().associations == ()


def test_resolution_can_bind_untargeted_retained_evidence_when_scope_matches():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])[
        "evidence_id"
    ]

    session._execute_calls(({
        "id": "resolve-1", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "The retained implementation matches the assigned scope.",
            "evidence_ids": [evidence_id], "next_actions": [],
            "defect_assessment": {
                "result": "none_observed", "summary": "No defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))

    proposal = json.loads(session.conversation.events[-1]["content"])
    assert proposal["accepted"] is True
    assert session.obligation_assessments.assessment("O1").disposition.value == (
        "covered"
    )
    assert session.evidence_store.snapshot().associations_for(
        evidence_id, "OB-code",
    )


def test_resolution_does_not_bind_untargeted_evidence_outside_scope():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "tests/test_a.py"}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])[
        "evidence_id"
    ]

    session._execute_calls(({
        "id": "resolve-1", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1", "disposition": "covered",
            "reason": "Unrelated retained evidence should not prove the implementation.",
            "evidence_ids": [evidence_id], "next_actions": [],
            "defect_assessment": {
                "result": "none_observed", "summary": "No defect observed.",
                "candidate_drafts": [],
            },
        }),
    },))

    proposal = json.loads(session.conversation.events[-1]["content"])
    assert proposal["accepted"] is False
    assert proposal["reason"] == "supported work requires eligible retained evidence"
    assert not session.evidence_store.snapshot().associations_for(
        evidence_id, "OB-code",
    )


def test_duplicate_targeted_read_reports_target_metadata_without_new_budget():
    session = make_session(ScriptedGateway([]))
    before = session.budget.snapshot().tool_calls
    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    },))
    session._execute_calls(({
        "id": "read-2", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["replayed_duplicate"] is True
    assert result["eligible_targets"] == ["O1"]
    assert result["coverage_effect"] == "neutral_evidence_retained"
    assert session.budget.snapshot().tool_calls == before + 1


def test_obligation_state_tools_have_a_separate_bounded_allowance():
    session = make_session(ScriptedGateway([]))

    for index in range(session.OBLIGATION_LOCAL_TOOL_CALL_LIMIT + 1):
        session._execute_calls(({
            "id": f"explain-{index}", "name": "explain_obligation",
            "arguments": json.dumps({"target": "O1"}),
        },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is False
    assert "allowance exhausted" in result["reason"]


def test_checkpoint_obligation_update_uses_same_resolution_validator():
    executor_result = {
        "tool": "read_file", "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py", "targets": ["O1"]}),
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            obligation_updates=[{
                "target": "O1", "disposition": "covered",
                "reason": "The changed implementation preserves the contract.",
                "evidence_ids": [evidence_id], "next_actions": [],
            }],
        ),
    ])
    session = make_session(gateway)

    result = session.explore()

    assessment = result.checkpoint.obligation_assessments[0]
    assert assessment.disposition.value == "covered"
    assert "OB-code" not in result.checkpoint.unknowns


def test_checkpoint_resolution_associates_direct_evidence_and_ignores_supplement():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-direct", "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    },))
    direct_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "read-test", "name": "read_file",
        "arguments": json.dumps({"path": "tests/test_a.py"}),
    },))
    supplemental_id = json.loads(session.conversation.events[-1]["content"])[
        "evidence_id"
    ]

    checkpoint = session._checkpoint_from_text(json.dumps({
        "unresolved": ["OB-tests"],
        "obligation_updates": [{
            "target": "O1", "disposition": "covered",
            "reason": "The changed implementation preserves the contract.",
            "evidence_ids": [direct_id, supplemental_id], "next_actions": [],
        }],
        "candidate_updates": [],
        "new_candidates": [],
        "proposed_next_actions": ["Inspect the remaining test obligation."],
    }))

    assert checkpoint is not None
    assessment = session.obligation_assessments.assessment("O1")
    assert assessment.disposition.value == "covered"
    assert assessment.evidence_ids == (direct_id,)
    assert session._last_checkpoint_evidence_receipts == ({
        "target": "O1",
        "eligible_evidence_ids": (direct_id,),
        "ignored_supplemental_evidence_ids": (supplemental_id,),
    },)


def test_checkpoint_request_reports_ignored_supplemental_evidence_to_specialist():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-direct", "name": "read_file",
        "arguments": json.dumps({"path": "a.py"}),
    },))
    direct_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "read-test", "name": "read_file",
        "arguments": json.dumps({"path": "tests/test_a.py"}),
    },))
    supplemental_id = json.loads(session.conversation.events[-1]["content"])[
        "evidence_id"
    ]
    session.gateway = ScriptedGateway([checkpoint_response(
        inspected=["a.py", "tests/test_a.py"],
        unresolved=["OB-tests"],
        obligation_updates=[{
            "target": "O1", "disposition": "covered",
            "reason": "The changed implementation preserves the contract.",
            "evidence_ids": [direct_id, supplemental_id], "next_actions": [],
        }],
    )])

    session.request_checkpoint()

    receipts = [
        event["content"] for event in session.conversation.events
        if event["kind"] == "user"
        and str(event["content"]).startswith("Checkpoint evidence receipt")
    ]
    assert len(receipts) == 1
    assert direct_id in receipts[0]
    assert supplemental_id in receipts[0]


def test_invalid_checkpoint_obligation_batch_rolls_back_earlier_updates():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-1", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    payload = {
        "unresolved": ["OB-tests"],
        "obligation_updates": [{
            "target": "O1", "disposition": "covered", "reason": "Covered.",
            "evidence_ids": [evidence_id], "next_actions": [],
        }, {
            "target": "O99", "disposition": "blocked", "reason": "Unknown.",
            "evidence_ids": [], "next_actions": [],
        }],
    }

    checkpoint = session._checkpoint_from_text(json.dumps(payload))

    assert checkpoint is None
    assert session.obligation_assessments.assessment("O1").disposition.value == "pending"


def test_provider_prompt_usage_calibrates_next_same_mode_admission():
    gateway = EstimatingGateway(
        [
            checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
            checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        ],
        rendered_bytes=32_000,
        usages=(
            {"prompt_tokens": 12_000, "completion_tokens": 100},
            {"prompt_tokens": 8_000, "completion_tokens": 80},
        ),
    )
    session = make_session(gateway, max_context_tokens=20_000)
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    session.request_checkpoint("controller-request")
    session.request_checkpoint("controller-request")
    estimate = session._estimate_admission(
        tools_enabled=False, max_tokens=2_048,
    )

    assert estimate.source == "provider-usage-delta"
    assert 8_000 <= estimate.input_tokens < 12_000
    assert session._admission_calibration["structured"].last_completion_tokens == 80
    terminal = attempts.close_since(0)[-1]
    assert terminal.admission_source == "provider-usage-delta"
    assert terminal.actual_prompt_tokens == 8_000
    assert terminal.actual_completion_tokens == 80


@pytest.mark.parametrize("streamed", (False, True))
def test_provider_performance_reaches_attempts_and_checkpoint_resume_report(streamed):
    from dataclasses import asdict
    from pr_reviewer.sse_reassembler import reassemble_sse
    from pr_reviewer.specialist_runtime.performance import performance_summary

    response = {
        "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 20,
                  "prompt_tokens_details": {"cached_tokens": 900}},
        "timings": {"prompt_n": 100, "prompt_ms": 250, "predicted_n": 20,
                    "predicted_ms": 1000, "draft_n": 30, "draft_n_accepted": 15},
    }
    if streamed:
        response = reassemble_sse(
            'data: {"choices":[{"delta":{"content":"{}"}}]}\n'
            + "data: " + json.dumps({**response, "choices": []}) + "\ndata: [DONE]", "openai",
        )
    gateway = OpenAIModelGateway(
        base_url="http://model/v1", api_key="", default_model="local",
        transport=lambda *_args, **_kwargs: response,
    )
    session = make_session(gateway)
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")
    for purpose, tools in (("exploration", True), ("checkpoint", False), ("exploration", True)):
        session._request(tools_enabled=tools, schema=None, purpose=purpose)
    rows = [asdict(item) for item in attempts.close_since(0)]
    assert [row["performance_category"] for row in rows] == [
        "exploration", "checkpoint", "checkpoint-resume",
    ]
    assert rows[-1]["cached_prompt_tokens"] == 900
    assert rows[-1]["prefill_tokens"] == 100
    assert rows[-1]["prefill_ms"] == 250
    report = "\n".join(performance_summary(rows))
    assert "Checkpoint resumes | 1 | 90.0% (1/1)" in report
    assert "400.0 (1/1) | 20.0 (1/1) | 50.0%" in report
    assert rows[-1]["measured_completion_tokens"] == 20


@pytest.mark.parametrize("usage", (
    {},
    {"prompt_tokens": 0, "completion_tokens": 0},
    {"prompt_tokens": -10, "completion_tokens": -2},
    {"prompt_tokens": "12000", "completion_tokens": "100"},
))
def test_rendered_admission_falls_back_without_valid_provider_usage(usage):
    gateway = EstimatingGateway(
        [checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])],
        rendered_bytes=12_001,
        usages=(usage,),
    )
    session = make_session(gateway, max_context_tokens=20_000)

    session.request_checkpoint("controller-request")
    estimate = session._estimate_admission(
        tools_enabled=True, max_tokens=2_048,
    )

    assert estimate.source == "rendered-fallback"
    assert estimate.input_tokens == 4_001
    assert estimate.admission_tokens == 4_001 + 2_048 + 256


def test_provider_calibration_carries_from_structured_to_tools_mode():
    gateway = EstimatingGateway(
        [checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])],
        rendered_bytes=32_000,
        usages=({"prompt_tokens": 12_000, "completion_tokens": 100},),
    )
    session = make_session(gateway, max_context_tokens=20_000)

    session.request_checkpoint("controller-request")
    structured = session._estimate_admission(
        tools_enabled=False, max_tokens=2_048,
    )
    tools = session._estimate_admission(
        tools_enabled=True, max_tokens=2_048,
    )

    assert structured.source == "provider-usage-delta"
    assert tools.source == "provider-usage-delta"
    assert tools.input_tokens >= 12_000


def test_usage_anchor_estimates_only_new_content_and_ignores_helper_usage():
    class SizedGateway(EstimatingGateway):
        def rendered_request_bytes(self, request):
            return 20_000 + len(json.dumps(request.conversation.events).encode("utf-8"))

    gateway = SizedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=[], unresolved=[]),
    ], rendered_bytes=0, usages=(
        {"prompt_tokens": 10_000, "completion_tokens": 100},
        {"prompt_tokens": 60_000, "completion_tokens": 4_000},
    ))
    session = make_session(gateway, max_context_tokens=100_000)
    turn = session._request(tools_enabled=True, schema=None, purpose="exploration")
    session.conversation.add_assistant_turn(reasoning=turn.reasoning, content=turn.content,
                                          calls=turn.tool_calls)
    baseline = session._estimate_admission(tools_enabled=True, max_tokens=2_048)
    assert baseline.input_tokens == 10_116
    session.conversation.add_tool_result(turn.tool_calls[0]["id"], {"content": "x" * 3_000})
    before_helper = session._estimate_admission(tools_enabled=False, max_tokens=2_048)
    assert 10_116 < before_helper.input_tokens < 13_000
    helper = Conversation(system="Isolated source summary")
    helper.add_user("Large unrelated source")
    session._request(tools_enabled=False, schema=None, purpose="delegated-tool-summary",
                     conversation=helper)
    after_helper = session._estimate_admission(tools_enabled=False, max_tokens=2_048)
    assert after_helper.input_tokens == before_helper.input_tokens
    # Compaction changes old content; its old actual-token anchor is no longer valid.
    session.conversation.events[0] = {"kind": "user", "content": "compacted"}
    assert session._estimate_admission(tools_enabled=False, max_tokens=2_048).source != "provider-usage-delta"


def test_actual_tool_prompt_usage_replaces_full_history_byte_fallback_for_checkpoint():
    gateway = EstimatingGateway(
        [checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])],
        rendered_bytes=190_000,
        usages=({"prompt_tokens": 46_459, "completion_tokens": 58},),
    )
    session = make_session(gateway, max_context_tokens=80_056)

    session._request(
        tools_enabled=True, schema=None, purpose="exploration",
    )
    gateway.rendered_bytes = 194_161
    estimate = session._estimate_admission(
        tools_enabled=False, max_tokens=8_192,
    )

    assert estimate.source == "provider-usage-delta"
    assert estimate.input_tokens < 52_000
    assert estimate.input_tokens < 64_721


def test_fractional_provider_usage_is_rounded_up_for_calibration():
    gateway = EstimatingGateway(
        [checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])],
        rendered_bytes=32_000,
        usages=({"prompt_tokens": 12_000.5, "completion_tokens": 100.25},),
    )
    session = make_session(gateway, max_context_tokens=20_000)

    session.request_checkpoint("controller-request")

    calibration = session._admission_calibration["structured"]
    assert calibration.last_prompt_tokens == 12_001
    assert calibration.last_completion_tokens == 101


def test_model_gateway_exception_still_charges_reserved_turn():
    gateway = ScriptedGateway([RuntimeError("provider unavailable")])
    session = make_session(gateway)
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    with pytest.raises(RuntimeError, match="provider unavailable"):
        session.explore()

    assert session.budget.snapshot().model_turns == 1
    assert len(gateway.requests) == 1
    assert tuple(item.status for item in session._request_events) == (
        "started", "failed",
    )
    assert session._request_events[0].request_id == session._request_events[1].request_id
    terminal = attempts.close_since(0)[0]
    assert terminal.admission_tokens > terminal.input_tokens
    assert terminal.actual_prompt_tokens == 0
    assert terminal.actual_completion_tokens == 0


def test_emergency_checkpoint_recovers_one_exploration_context_error():
    provider_error = ModelRequestError(
        "provider rejected request with HTTP 400: "
        "api_key=super-secret context_length_exceeded",
        status=400,
        body='{"code":"context_length_exceeded"}',
    )
    gateway = ScriptedGateway([
        provider_error,
        checkpoint_response(
            inspected=["0.py", "1.py", "2.py"],
            unresolved=["OB-tests"],
            working_summary="Recovered the accepted exploration state.",
            proposed_next_actions=["Continue with the remaining test obligation."],
        ),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    records = [
        seed_successful_tool_exchange(
            session,
            call_id=f"accepted-{index}",
            path=f"{index}.py",
            content=f"accepted evidence {index}",
        )
        for index in range(3)
    ]
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    result = session.explore()

    assert result.state.value == "checkpoint"
    assert result.degraded is False
    assert len(gateway.requests) == 2
    assert [request.tools_enabled for request in gateway.requests] == [True, False]
    assert gateway.requests[1].max_tokens == min(session.checkpoint_max_tokens, 2_048)
    assert gateway.requests[1].reasoning_effort == "none"
    first_messages = json.loads(gateway.requests[0].messages)
    emergency_messages = json.loads(gateway.requests[1].messages)
    assert emergency_messages[:-1] == first_messages
    assert "Checkpoint reason: provider-context-limit." in emergency_messages[-1]["content"]
    assert session._checkpoint_spans[-1].compacted is True
    assert records[0].id in session._compacted_evidence
    terminal_attempts = attempts.close_since(0)
    assert [attempt.status for attempt in terminal_attempts] == ["failed", "completed"]
    assert "context_length_exceeded" in terminal_attempts[0].error
    assert "super-secret" not in terminal_attempts[0].error
    assert result.budget.model_turns == 2
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["disposition"] == "compact_resume"
    assert diagnostic["compaction_level"] == "emergency"
    assert diagnostic["emergency_outcome"] == "checkpoint_succeeded"


@pytest.mark.parametrize("linked,repair", [(False, False), (True, False), (True, True)])
def test_report_candidate_can_link_a_question_without_changing_proof_admission(linked, repair):
    from pr_reviewer.specialist_runtime.investigations import InvestigationLedger

    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_file"}])
    ledger = InvestigationLedger("head")
    work = ledger.open(session.assignment.assignment_id, question="How does the state escape?",
                       next_action="Read caller", affected_paths=("a.py",))
    session.bind_investigation_handler(lambda _request: {}, lambda: ledger.snapshot().investigations)
    record = seed_successful_tool_exchange(session, call_id="read-state", path="a.py",
                                           content="The changed branch returns the wrong state.")
    draft = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major", "supporting_evidence_ids": [record.id], "related_targets": ["O1"],
        "consequence_support": reachable_consequence_support(outcome="The caller receives the wrong state."),
        "user_visible_consequence": "The caller receives the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    if linked:
        draft["investigation_id"] = work.investigation_id
        draft["change_relationship"] = "pre_existing"
    if repair:
        draft["related_targets"] = []
        receipt, accepted = session._admit_candidate(draft)
        assert not accepted and receipt["eligible_targets"] == ["O1", "O2"]
        assert "none applies" in " ".join(receipt["repair_hints"])
        assert not session._admit_candidate({**draft, "affected_location": "a.py:6"})[1]
        assert not session._admit_candidate({**draft, "related_targets": ["O99"]})[1]
        assert not session._admit_candidate({**draft, "consequence_support": {}})[1]
    _, accepted = session._admit_candidate(draft)
    assert accepted
    if repair:
        assert session.candidate_findings[0].related_obligation_ids == ()
        assert session.candidate_findings[0].investigation_lead_id == receipt["lead"]
    assert session.candidate_findings[0].change_relationship == ("pre_existing" if linked else "uncertain")
    assert session.candidate_findings[0].investigation_id == (work.investigation_id if linked else "")
    assert ledger.get(work.investigation_id).status == "open"


def test_rejected_report_gets_one_more_turn_at_no_progress_limit():
    gateway = ScriptedGateway([
        tool_call_response("report_candidate", {"claim": "Incomplete draft"}, call_id="first"),
        tool_call_response("report_candidate", {"claim": "Incomplete draft"}, call_id="second"),
        checkpoint_response(inspected=[], unresolved=["O1", "O2"]),
    ])
    session = make_session(gateway, tool_schemas=[{"name": "read_file"}])
    session.max_no_progress_streak = 1
    session.explore()
    assert [turn.tools_enabled for turn in gateway.requests[:3]] == [True, True, False]
    assert "retry the rejected report_candidate" in gateway.requests[1].messages
    assert "You may not resume" in gateway.requests[2].messages


def test_repeated_draft_repairs_share_research_only_for_the_same_failure():
    session = make_session(ScriptedGateway([]))
    records = [seed_successful_tool_exchange(session, call_id=path, path=path, content=path)
               for path in ("a.py", "b.py")]
    retained = {r.id: r for r in records}
    draft = {
        "claim": "Switching the active workspace before saving loses all pending edits in the outgoing workspace.",
        "affected_location": "a.py:4", "supporting_evidence_ids": list(retained),
        "user_visible_consequence": "The user loses pending changes when switching workspaces.",
        "consequence_support": reachable_consequence_support(),
    }
    reason = "invalid proof; failed_check=consequence_support.evidence_completeness; truncated source"
    first = session._candidate_rejection(draft, reason, retained)
    revised = {**draft, "claim": draft["claim"].replace("all pending", "pending")}
    second = session._candidate_rejection(revised, reason + " 2", retained)
    assert first["lead"] != second["lead"]
    assert "same proof check" in second["repair_hints"][0]
    pending, = session._snapshot().pending_candidate_drafts
    assert pending["lead"] == second["lead"]
    assert pending["draft"] == revised
    for change in (
        {"affected_location": "a.py:5"},
        {"user_visible_consequence": "The window freezes and no longer accepts input."},
        {"consequence_support": {**draft["consequence_support"], "condition": "unrelated event"}},
    ):
        # Different original wording avoids the exact retry fast path.
        session._candidate_rejection({**draft, **change}, reason, retained)
        assert second["lead"] in {item["lead"] for item in session._snapshot().pending_candidate_drafts}


def test_report_candidate_rejection_returns_repair_hints_and_retains_lead():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read-candidate", "name": "read_file",
        "arguments": json.dumps({"path": "a.py", "targets": ["O1"]}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "report-invalid", "name": "report_candidate",
        "arguments": json.dumps({
            "claim": "The changed branch returns the wrong state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
            "severity": "major", "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "contradicting_evidence_ids": [], "related_targets": ["O1"],
            "consequence_support": {"kind": "reachable_input_path"},
            "user_visible_consequence": "The operation returns the wrong state.",
            "manual_validation": "Run the state transition test.",
        }),
    },))

    result = json.loads(session.conversation.events[-1]["content"])
    assert result["accepted"] is False
    assert result["retryable"] is True
    assert result["failed_check"] == "reachable_input_path.input"
    assert result["lead"].startswith("L-candidate-")
    assert session._model_checkpoint_memory()["defect_leads"]


def test_emergency_checkpoint_context_error_stops_without_a_third_request():
    gateway = ScriptedGateway([
        ModelRequestError("prompt too long", status=400),
        ModelRequestError("maximum context exceeded", status=400),
    ])
    session = make_session(gateway, max_context_tokens=100_000)

    result = session.explore()

    assert len(gateway.requests) == 2
    assert [request.tools_enabled for request in gateway.requests] == [True, False]
    assert result.state.value == "checkpoint"
    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns
    assert result.budget.model_turns == 2
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["compaction_level"] == "none"
    assert diagnostic["emergency_outcome"] == "failed_no_checkpoint"


def test_emergency_checkpoint_context_error_uses_two_physical_provider_calls():
    physical_payloads = []

    def counting_transport(base_url, api_format, payload, api_key, timeout_sec):
        physical_payloads.append(payload)
        raise ModelRequestError(
            "model provider rejected request: context_length_exceeded",
            status=400,
            body='{"code":"context_length_exceeded"}',
        )

    gateway = OpenAIModelGateway(
        base_url="http://provider.test/v1",
        api_key="test-key",
        default_model="test-model",
        transport=counting_transport,
    )
    session = make_session(gateway, max_context_tokens=100_000)
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    result = session.explore()

    assert len(physical_payloads) == 2
    assert "tools" in physical_payloads[0]
    assert "tools" not in physical_payloads[1]
    assert "response_format" in physical_payloads[1]
    assert result.degraded is True
    assert result.budget.model_turns == 2
    assert [attempt.status for attempt in attempts.close_since(0)] == [
        "failed", "failed",
    ]


def test_invalid_emergency_checkpoint_does_not_request_repair():
    gateway = ScriptedGateway([
        ModelRequestError("prompt too long", status=400),
        invalid_response("not a valid checkpoint"),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)

    result = session.explore()

    assert len(gateway.requests) == 2
    assert [request.tools_enabled for request in gateway.requests] == [True, False]
    assert result.state.value == "checkpoint"
    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns
    assert result.budget.model_turns == 2


def test_rejected_emergency_checkpoint_rolls_back_all_tentative_state():
    rejected_candidate = (
        '{"new_candidates":[{"candidate_id":"phantom-candidate",'
        '"claim":"rejected emergency output"}]}'
    )
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"],
            unresolved=["OB-tests"],
            working_summary="Prior validated state.",
        ),
        ModelRequestError("prompt too long", status=400),
        invalid_response(rejected_candidate),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")
    session.request_checkpoint("controller-request", disposition="pause")
    prior_signal = session._candidate_retention_signal

    emergency_result = session.explore()

    assert session._candidate_retention_signal == prior_signal
    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert "phantom-candidate" not in transcript
    assert "rejected emergency output" not in transcript
    assert "Checkpoint reason: provider-context-limit." not in transcript
    emergency_diagnostic = emergency_result.finalization_diagnostics[-1]
    assert emergency_diagnostic["initial_parse"] == "invalid"
    assert emergency_diagnostic["fallback_projection"] is False
    assert emergency_diagnostic["retention_unknown"] is False
    failed_exploration = attempts.close_since(0)[1]
    assert failed_exploration.purpose == "exploration"
    assert failed_exploration.status == "failed"
    assert "prompt too long" in failed_exploration.error

    later_result = session.request_checkpoint("controller-request")

    assert later_result.degraded is False
    assert len(gateway.requests) == 4
    assert [attempt.purpose for attempt in attempts.close_since(0)] == [
        "checkpoint", "exploration", "checkpoint", "checkpoint",
    ]


def test_retention_losing_emergency_without_prior_reports_projected_fallback():
    candidate_turn = tool_call_response(
        "read_file", {"path": "a.py"}, call_id="candidate-before-pressure",
    )
    candidate_turn = ModelTurnResult(**{
        **candidate_turn.__dict__,
        "text": (
                '{"new_candidates":[{"candidate_id":"candidate-unretained",'
            '"claim":"material candidate before context pressure"}]}'
        ),
        "text_source": "content",
    })
    gateway = ScriptedGateway([
        candidate_turn,
        ModelRequestError("maximum context exceeded", status=400),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)

    result = session.explore()

    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns
    assert len(gateway.requests) == 3
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["reason"] == "provider-context-limit"
    assert diagnostic["initial_parse"] == "valid"
    assert diagnostic["repair_attempted"] is False
    assert diagnostic["repair_parse"] == "not_attempted"
    assert diagnostic["fallback_projection"] is True
    assert diagnostic["retention_unknown"] is True


def test_failed_emergency_checkpoint_reconstructs_previous_valid_checkpoint():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"],
            unresolved=["OB-tests"],
            working_summary="Prior validated state.",
        ),
        ModelRequestError("too many tokens", status=400),
        ModelRequestError("context size exceeded", status=400),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    previous_checkpoint = session.latest_checkpoint

    result = session.explore()

    assert len(gateway.requests) == 3
    assert [request.tools_enabled for request in gateway.requests] == [
        False, True, False,
    ]
    assert result.state.value == "checkpoint"
    assert result.degraded is False
    assert result.checkpoint == previous_checkpoint
    assert any(
        event.get("emergency_reconstruction")
        for event in session.conversation.events
    )
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["compaction_level"] == "emergency_reconstruction"
    assert diagnostic["emergency_outcome"] == "fallback_reconstructed"
    assert diagnostic["compaction_input_tokens_before"] > 0
    assert diagnostic["compaction_input_tokens_after"] > 0
    assert not session.continuation_blocked
    assert session.finalize().degraded is False


def test_rejected_emergency_projection_does_not_poison_prior_checkpoint_finalization():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            working_summary="Prior validated state.",
        ),
        ModelRequestError("too many tokens", status=400),
        invalid_response("not a checkpoint"),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")

    recovered = session.explore()

    assert recovered.degraded is False
    assert session.finalize().degraded is False


def test_emergency_checkpoint_guard_is_session_lifetime():
    gateway = ScriptedGateway([
        ModelRequestError("prompt too long", status=400),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        ModelRequestError("too many tokens", status=400),
    ])
    session = make_session(gateway, max_context_tokens=100_000)

    first = session.explore()
    second = session.explore()

    assert first.degraded is False
    assert second.state.value == "checkpoint"
    assert len(gateway.requests) == 3
    assert [request.tools_enabled for request in gateway.requests] == [
        True, False, True,
    ]


def test_session_result_reports_each_actual_request_transition_once():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        invalid_response('{"obligation_updates":[]}'),
    ])
    session = make_session(gateway)

    checkpoint = session.explore()
    final = session.finalize()
    repeated = session.finalize()

    assert tuple(item.status for item in checkpoint.request_events) == (
        "started", "completed",
    )
    assert tuple(item.status for item in final.request_events) == (
        "started", "completed", "started", "completed",
    )
    assert repeated.request_events == final.request_events
    request_pairs = {}
    for event in final.request_events:
        request_pairs.setdefault(event.request_id, []).append(event.status)
    assert tuple(request_pairs.values()) == (["started", "completed"],) * 2


def test_exploration_budget_is_enforced_without_wire_budget_notes():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=[]),
    ])
    session = make_session(gateway, model_turns=4, tool_calls=4)

    session.explore()

    first, second = gateway.requests
    assert first.ephemeral_user_note is None
    assert second.ephemeral_user_note is None
    assert "Exploration budget before this turn" not in json.dumps(session.conversation.events)


def test_invalid_exploration_stop_forces_checkpoint_before_later_finalization():
    gateway = ScriptedGateway([
        invalid_response("plain-text conclusion"),
        invalid_response("I still need to inspect the external contract."),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
        invalid_response('{"obligation_updates":[]}'),
    ])
    session = make_session(gateway)

    checkpoint = session.explore()
    final = session.finalize()

    assert checkpoint.state.value == "checkpoint"
    assert final.state.value == "complete"
    assert [request.tools_enabled for request in gateway.requests] == [True, True, False, False]
    assert gateway.requests[1].messages_contain(
        "Call the next required tool now, or return a checkpoint"
    )
    assert gateway.requests[2].messages_contain("Checkpoint requested (not a final report)")


def test_length_cutoff_gets_one_tools_enabled_continuation_before_checkpoint():
    cutoff = invalid_response("I need to inspect the downstream caller next.")
    cutoff = ModelTurnResult(**{
        **cutoff.__dict__, "finish_reason": "length",
    })
    gateway = ScriptedGateway([
        cutoff,
        invalid_response("No tool call was emitted."),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])

    result = make_session(gateway).explore()

    assert result.degraded is False
    assert [request.tools_enabled for request in gateway.requests] == [True, True, False]
    assert gateway.requests[1].messages_contain(
        "previous exploration response reached its output limit"
    )


def test_finalization_closes_from_valid_checkpoint_without_model_call():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=[], obligation_updates=[
            {"target": target, "disposition": "blocked", "reason": "Source unavailable",
             "evidence_ids": [], "next_actions": []} for target in ("O1", "O2")
        ]),
    ])
    session = make_session(gateway)

    session.explore()
    result = session.finalize()

    assert result.degraded is False
    assert result.report["source"] == "checkpoint-finalization"
    assert len(gateway.requests) == 1


@pytest.mark.parametrize("is_timeout", [True, False])
def test_settled_transport_timeout_preserves_checkpoint_for_finalization(is_timeout):
    class Gateway(ScriptedGateway):
        fail = False

        def complete(self, request):
            if self.fail:
                self.fail = False
                raise ModelRequestError("transport failure", timeout=is_timeout)
            return super().complete(request)

    gateway = Gateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        invalid_response('{"obligation_updates":[]}'),
    ])
    session = make_session(gateway)
    first = session.request_checkpoint("test-pause")
    gateway.fail = True
    if not is_timeout:
        with pytest.raises(ModelRequestError):
            session.explore()
        return
    stopped = session.explore()
    assert stopped.checkpoint == first.checkpoint
    assert stopped.state is SessionState.CHECKPOINT
    result = session.finalize()
    assert result.state is SessionState.COMPLETE
    assert gateway.requests[1].tools_enabled is False
    assert gateway.requests[1].messages_contain("interrupted-exploration")


def test_finalization_recovers_checkpoint_after_interrupted_exploration():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        invalid_response('{"obligation_updates":[]}'),
    ])
    session = make_session(gateway)
    session.mark_exploration_interrupted()

    result = session.finalize()

    assert result.state is SessionState.COMPLETE
    assert result.report["source"] == "checkpoint-finalization"
    assert len(gateway.requests) == 2
    assert gateway.requests[0].tools_enabled is False
    assert gateway.requests[0].messages_contain("interrupted-exploration")


def test_checkpoint_derives_candidate_ids_from_candidate_objects():
    response = candidate_checkpoint_response(["candidate-code"])
    payload = json.loads(response.text)
    payload.pop("candidate_finding_ids", None)
    response = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps(payload),
        text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    session = make_session(ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        response,
    ]))

    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)


def test_checkpoint_repairs_candidate_missing_actionable_severity():
    invalid = json.loads(candidate_checkpoint_response(("candidate-code",)).text)
    invalid["new_candidates"][0].pop("severity")
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps(invalid),
            text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 3, "completion_tokens": 2},
            request_diagnostics={},
        ),
        candidate_checkpoint_response(("candidate-code",)),
    ])
    session = make_session(gateway)

    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert session.candidate_findings[0].severity == "major"
    repair_prompts = [
        event["content"] for event in session.conversation.events
        if event.get("kind") == "user"
        and "Repair the previous checkpoint" in event.get("content", "")
    ]
    assert repair_prompts
    assert "severity" in repair_prompts[-1]


def test_active_short_handle_in_checkpoint_accounts_for_retained_candidate():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        candidate_checkpoint_response(("candidate-code",)),
        candidate_update_checkpoint_response(updates=[
            {"candidate_id": "C1", "status": "active", "reason": "Confirmed the finding."},
        ]),
    ])
    session = make_session(gateway)
    session.explore()
    assert session._candidate_target("candidate-code") == "C1"
    session.apply_coverage_feedback(["OB-tests"])
    result = session.request_checkpoint("model-stopped-without-valid-checkpoint")
    assert not result.degraded
    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns
    assert "C2" not in session._accounted_candidate_ids()
    assert len(gateway.requests) == 3


@pytest.mark.parametrize("thinking_budget", [None, 256])
def test_checkpoint_carries_forward_candidates_when_update_arrays_are_empty(thinking_budget):
    """Unchanged candidates remain active without replaying their full objects."""
    initial = candidate_checkpoint_response(("candidate-code",))
    second = candidate_update_checkpoint_response(updates=(), new_candidates=())
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        second,
    ])
    session = make_session(gateway, model_turns=4)

    first = session.explore()
    session.checkpoint_reasoning_budget_tokens = thinking_budget
    session.apply_coverage_feedback(["OB-tests"])
    second_result = session.request_checkpoint("controller-request")

    assert first.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert second_result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert second_result.degraded is False
    assert gateway.requests[-1].thinking_budget_tokens == thinking_budget


def test_checkpoint_retains_bounded_cumulative_working_state():
    """Recovery working state survives checkpoint parsing within hard bounds."""
    gateway = ScriptedGateway([checkpoint_response(
        inspected=["a.py"],
        unresolved=["OB-tests"],
        working_summary=(
            "The input reaches the controller through config validation. "
            + "x" * 2_000
        ),
        completed_steps=[
            "Compared action input and config fallback; values agree.",
            *[f"step-{index}: " + "y" * 600 for index in range(12)],
        ],
        hypotheses=[
            "Recovery authorization still needs a boundary test.",
            *[f"hypothesis-{index}" for index in range(12)],
        ],
        invariants_evaluated=[
            "Lifetime budget is not reset by follow-up.",
        ],
        proposed_next_actions=[
            "Inspect the recovery authorization test.",
        ],
    )])

    result = make_session(gateway).request_checkpoint("controller-request")

    assert result.checkpoint.working_summary.startswith("The input reaches")
    assert len(result.checkpoint.working_summary) == 2_000
    assert result.checkpoint.completed_steps == (
        "Compared action input and config fallback; values agree.",
        ("step-0: " + "y" * 492),
        ("step-1: " + "y" * 492),
        ("step-2: " + "y" * 492),
        ("step-3: " + "y" * 492),
        ("step-4: " + "y" * 492),
        ("step-5: " + "y" * 492),
        ("step-6: " + "y" * 492),
        ("step-7: " + "y" * 492),
        ("step-8: " + "y" * 492),
        ("step-9: " + "y" * 492),
        ("step-10: " + "y" * 491),
    )
    assert result.checkpoint.hypotheses == (
        "Recovery authorization still needs a boundary test.",
        *[f"hypothesis-{index}" for index in range(11)],
    )
    assert result.checkpoint.invariants_evaluated == (
        "Lifetime budget is not reset by follow-up.",
    )
    assert result.checkpoint.proposed_next_actions == ()


def test_cumulative_checkpoint_payload_materializes_omitted_candidates():
    """Reconstruction gets controller-owned state without candidate replay."""
    initial = candidate_checkpoint_response(("candidate-code",))
    updated = candidate_update_checkpoint_response(
        updates=(), new_candidates=(),
    )
    updated_payload = json.loads(updated.text)
    updated_payload.update({
        "working_summary": "The retained candidate still needs a boundary test.",
        "completed_steps": ["Collected implementation evidence for a.py."],
        "hypotheses": ["The candidate remains reachable."],
        "invariants_evaluated": ["Coverage evidence remains retained."],
        "proposed_next_actions": ["Inspect the boundary test."],
    })
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        ModelTurnResult(**{**updated.__dict__, "text": json.dumps(updated_payload)}),
    ])
    session = make_session(gateway, model_turns=4)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    session.request_checkpoint("controller-request")
    payload = session._cumulative_checkpoint_payload()

    assert payload["latest_checkpoint"]["working_summary"] == (
        "The retained candidate still needs a boundary test."
    )
    assert payload["latest_checkpoint"]["completed_steps"] == [
        "Collected implementation evidence for a.py.",
    ]
    assert payload["active_candidates"][0]["candidate_id"] == "C1"
    assert payload["candidate_statuses"] == {"C1": "active"}
    assert payload["latest_checkpoint"]["evidence_ids"]
    assert payload["coverage"]["obligation_statuses"]["O1"] == "pending"
    assert "OB-code" not in json.dumps(payload["coverage"])
    assert all("obligation_id" not in item for item in payload["latest_checkpoint"]["obligation_assessments"])
    feedback = [event["content"] for event in session.conversation.events
                if event.get("kind") == "user" and event.get("content", "").startswith("Coverage feedback.")]
    assert feedback and "O2" in feedback[-1] and "OB-tests" not in feedback[-1]
    assert payload["evidence_metadata"][0]["id"].startswith("evidence:")
    assert "content" not in payload["evidence_metadata"][0]


def test_sparse_checkpoint_preserves_prior_cumulative_working_state():
    """Omitting optional working fields cannot erase continuation memory."""
    initial = checkpoint_response(
        inspected=[],
        unresolved=["OB-tests"],
        working_summary="The controller input was validated.",
        completed_steps=["Compared action input and config fallback."],
        hypotheses=["The fallback remains reachable."],
        invariants_evaluated=["Lifetime budget is cumulative."],
        proposed_next_actions=["Inspect the authorization boundary."],
    )
    sparse_payload = json.loads(checkpoint_response(
        inspected=[], unresolved=["OB-tests"],
    ).text)
    for field in (
        "working_summary", "completed_steps", "hypotheses",
        "invariants_evaluated", "proposed_next_actions",
    ):
        sparse_payload.pop(field, None)
    sparse = ModelTurnResult(**{
        **initial.__dict__, "text": json.dumps(sparse_payload),
    })
    session = make_session(ScriptedGateway([initial, sparse]), model_turns=4)

    first = session.request_checkpoint("controller-request")
    second = session.request_checkpoint("controller-request")

    assert second.checkpoint.working_summary == first.checkpoint.working_summary
    assert second.checkpoint.completed_steps == first.checkpoint.completed_steps
    assert second.checkpoint.hypotheses == first.checkpoint.hypotheses
    assert second.checkpoint.invariants_evaluated == first.checkpoint.invariants_evaluated
    assert second.checkpoint.proposed_next_actions == first.checkpoint.proposed_next_actions


def test_invalid_late_checkpoint_and_recovery_preserve_prior_working_state():
    """An invalid late checkpoint pauses on the prior validated state."""
    initial = checkpoint_response(
        inspected=[],
        unresolved=["OB-tests"],
        working_summary="The controller input was validated.",
        completed_steps=["Compared action input and config fallback."],
        hypotheses=["The fallback remains reachable."],
        invariants_evaluated=["Lifetime budget is cumulative."],
        proposed_next_actions=["Inspect the authorization boundary."],
    )
    session = make_session(ScriptedGateway([
        initial,
        invalid_response(),
        invalid_response(),
    ]), model_turns=4)

    first = session.request_checkpoint("controller-request")
    fallback = session.request_checkpoint("controller-request")
    session.recover("repetitive-transcript")

    assert fallback.degraded is False
    assert fallback.finalization_diagnostics[-1]["retained_prior_checkpoint"] is True
    assert fallback.checkpoint.working_summary == first.checkpoint.working_summary
    assert fallback.checkpoint.completed_steps == first.checkpoint.completed_steps
    assert fallback.checkpoint.hypotheses == first.checkpoint.hypotheses
    assert fallback.checkpoint.invariants_evaluated == first.checkpoint.invariants_evaluated
    assert fallback.checkpoint.proposed_next_actions == first.checkpoint.proposed_next_actions
    assert "The controller input was validated." in json.dumps(session.conversation.events)


def test_checkpoint_withdraws_known_candidate_only_with_explicit_update():
    """Omission does not withdraw a candidate; an explicit update does."""
    initial = candidate_checkpoint_response(("candidate-code",))
    withdrawn = candidate_update_checkpoint_response(updates=({
        "candidate_id": "candidate-code",
        "status": "withdrawn",
        "reason": "The suspected path is unreachable.",
        "evidence_ids": [],
    },))
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        withdrawn,
    ])
    session = make_session(gateway, model_turns=4)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ()
    assert session.candidate_findings == ()
    assert result.degraded is False


def test_checkpoint_accepts_new_candidates_separately_from_updates():
    """New candidates use the dedicated array and become active state."""
    initial = candidate_update_checkpoint_response()
    candidate_payload = json.loads(candidate_checkpoint_response(("candidate-new",)).text)
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        ModelTurnResult(**{
            **initial.__dict__,
            "text": json.dumps({
                "inspected": ["a.py"],
                "unresolved": ["OB-tests"],
                "candidate_updates": [],
                "new_candidates": candidate_payload["new_candidates"],
                "unknowns": ["OB-tests"],
                "proposed_next_actions": [
                    "Inspect the remaining behavioral test obligation.",
                ],
            }),
        }),
    ])
    session = make_session(gateway, model_turns=5)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-new",)
    assert result.degraded is False


def test_checkpoint_prompt_contains_compact_active_candidate_register():
    """Checkpoint requests expose short handles instead of requiring full replay."""
    gateway = ScriptedGateway([
        candidate_update_checkpoint_response(),
    ])
    session = make_session(gateway)

    session.request_checkpoint("controller-request")

    prompt = gateway.requests[0].messages
    assert "candidate_updates" in prompt
    assert "new_candidates" in prompt
    assert "Active candidates" in prompt


def test_followup_checkpoint_requires_selected_unresolved_outcome():
    session = make_session(ScriptedGateway([]))
    for target in session.obligation_assessments.handles():
        session.obligation_assessments.propose(
            target=target, disposition="unresolved", reason="Consumer inspection remains.",
            evidence_ids=(), next_actions=("Read the consumer.",), evidence=session.evidence_store.snapshot(),
            eligible=lambda record, obligation: True,
        )
    session.apply_coverage_feedback(["OB-tests"])
    prompt = session._checkpoint_obligation_contract()
    contract = json.JSONDecoder().raw_decode(prompt.split(": ", 1)[1])[0]
    assert [item["target"] for item in contract["pending_obligations"]] == ["O2"]
    assert "return empty obligation_updates" not in prompt
    omitted = session._checkpoint_from_text(json.dumps({
        "unresolved": [], "obligation_updates": [], "new_candidates": [],
        "candidate_updates": [], "working_summary": "The tests were checked.",
        "completed_steps": ["Read the failing tests."],
    }))
    assert omitted is None
    assert "Missing obligation decisions: O2" in session._last_checkpoint_validation_error
    recorded = session._checkpoint_from_text(json.dumps({
        "unresolved": [], "new_candidates": [], "candidate_updates": [],
        "obligation_updates": [{"target": "O2", "disposition": "blocked",
                                "reason": "Author confirmation is the only remaining action.",
                                "evidence_ids": [], "next_actions": []}],
        "working_summary": "The tests were checked.", "completed_steps": ["Read the failing tests."],
    }))
    assert recorded is not None
    assert session.obligation_assessments.assessment("O2").disposition.value == "blocked"
    assert not session._assessment_needs_followup_outcome(session.obligation_assessments.assessment("O2"))


def test_checkpoint_prompt_lists_controller_owned_obligation_state():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway)
    session._execute_calls(({
        "id": "resolve-1", "name": "propose_obligation_resolution",
        "arguments": json.dumps({
            "target": "O1",
            "disposition": "unresolved",
            "reason": "A consumer trace is still required.",
            "evidence_ids": [],
            "next_actions": ["Trace the changed producer into its consumer."],
            "defect_assessment": {
                "result": "needs_followup",
                "summary": "The consumer consequence still needs investigation.",
                "candidate_drafts": [],
            },
        }),
    },))

    session.request_checkpoint("controller-request")

    prompt = json.loads(gateway.requests[0].messages)[-1]["content"]
    assert '"pending_obligations": [' in prompt
    assert '"required_evidence": ["tests"]' in prompt
    assert '"target": "O2"' in prompt
    assert '"subject": "tests/test_a.py", "target": "O2"' in prompt
    assert '"accepted_obligations": [{"disposition": "unresolved", ' in prompt
    assert '"target": "O1"' in prompt
    assert '"disposition":"not_applicable"' in prompt
    assert '"state"' not in prompt


def test_checkpoint_generation_schema_omits_legacy_candidate_findings():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway)

    session.request_checkpoint("controller-request")

    schema = gateway.requests[0].response_schema
    assert "candidate_findings" not in schema["properties"]
    assert "new_candidates" in schema["properties"]
    prompt = json.loads(gateway.requests[0].messages)[-1]["content"]
    assert 'legacy "candidate_findings"' not in prompt


def test_checkpoint_parser_drops_unadvertised_candidate_findings():
    session = make_session(ScriptedGateway([]))
    payload = {
        "unresolved": ["OB-code", "OB-tests"],
        "candidate_findings": [],
        "candidate_updates": [],
        "new_candidates": [],
        "unknowns": [],
        "proposed_next_actions": [
            "Inspect the remaining implementation and test obligations.",
        ],
    }

    checkpoint = session._checkpoint_from_text(json.dumps(payload))

    assert checkpoint is not None
    assert "candidate_findings" in session._last_checkpoint_dropped_keys


def test_checkpoint_partially_accepts_obligations_and_repairs_only_rejections():
    initial = checkpoint_response(
        inspected=[], unresolved=[],
        obligation_updates=[
            {
                "target": "O1", "disposition": "covered",
                "reason": "Claimed without eligible evidence.",
                "evidence_ids": [], "next_actions": [],
            },
            {
                "target": "O2", "disposition": "blocked",
                "reason": "The required external fixture is unavailable.",
                "evidence_ids": [], "next_actions": [],
            },
        ],
        candidate_updates=[], new_candidates=[], unknowns=[],
        working_summary="The implementation and tests were inspected.",
        completed_steps=["Inspected both assigned paths."],
        proposed_next_actions=[],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": ["O1"],
            "obligation_updates": [],
            "candidate_updates": [],
            "new_candidates": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([initial, correction])
    session = make_session(gateway)

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert result.finalization_diagnostics[-1]["change_correction_parse"] == "valid"
    assert result.checkpoint.working_summary == "The implementation and tests were inspected."
    assessments = session.obligation_assessments.assessments()
    assert assessments[0].disposition.value == "pending"
    assert assessments[1].disposition.value == "blocked"
    assert len(gateway.requests) == 2
    correction_request = gateway.requests[1]
    assert set(correction_request.response_schema["properties"]) == {
        "unresolved", "obligation_updates", "candidate_updates", "new_candidates",
    }
    correction_prompt = json.loads(correction_request.messages)[-1]["content"]
    assert "Checkpoint memory accepted" in correction_prompt
    assert "O1 rejected: supported work requires retained evidence" in correction_prompt
    assert "O2 rejected" not in correction_prompt
    receipt = session.conversation.events[-1]["content"]
    assert "Correction result" in receipt
    assert "O1 remains unresolved" in receipt
    assert "O2" in receipt and "blocked" in receipt


def test_boundary_checkpoint_repairs_only_citations_without_reinvestigation():
    from pr_reviewer.specialist_runtime.evidence import EvidenceProvenance

    gateway = ScriptedGateway([])
    head = "a" * 40
    obligation = CoverageObligation("OB-api", "boundary-participant", "consumer",
        required_evidence_categories=("tool-result",), boundary_id="api",
        participant_id="consumer", boundary_endpoint_paths=("a.py",), seed_hints=("a.py",))
    session = make_session(gateway, repository_head_sha=head, obligations=(obligation,),
        assignment=SpecialistAssignment("api", "Check consumer behavior", primary_obligation_ids=(obligation.id,)))
    good = session.evidence_store.add_tool_result(session_id="S1", tool="read_file",
        arguments={"path": "a.py"}, result={"status": "ok", "content": "accept(request.id)"},
        provenance=EvidenceProvenance(head_sha=head))
    bad = session.evidence_store.add_tool_result(session_id="S1", tool="read_file",
        arguments={"path": "a.py", "limit": 100}, result={"status": "ok", "content": "partial", "truncated": True},
        provenance=EvidenceProvenance(head_sha=head))
    reason = "The consumer still accepts the request identity."
    gateway.responses = [
        checkpoint_response(inspected=[], unresolved=[], obligation_updates=[{
            "target": "O1", "disposition": "covered", "reason": reason, "evidence_ids": [bad.id],
            "next_actions": [],
        }]),
        invalid_response(json.dumps({
            "unresolved": [], "candidate_updates": [], "new_candidates": [],
            "obligation_updates": [{"target": "O1", "evidence_ids": [good.id]}],
        })),
    ]

    result = session.request_checkpoint("controller-request")

    assert len(gateway.requests) == 2
    prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    assert bad.id in prompt and good.id in prompt
    assessment, = result.checkpoint.obligation_assessments
    assert assessment.disposition.value == "covered"
    assert assessment.reason == reason and assessment.evidence_ids == (good.id,)


def test_focused_unresolved_correction_preserves_existing_coverage_and_scope():
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    },))
    original = session._checkpoint_from_text(checkpoint_response(
        inspected=["a.py"], unresolved=["O2"],
    ).text)
    assert original is not None
    session.latest_checkpoint = replace(original, proposed_next_actions=())
    before = session.coverage.snapshot()
    correction = json.dumps({"unresolved": ["O1"], "obligation_updates": [],
                             "candidate_updates": [], "new_candidates": []})
    assert session._checkpoint_from_text(
        correction, require_complete_pending=False, allowed_obligation_targets={"O2"},
    ) is not None
    result = session._checkpoint_from_text(
        correction, require_complete_pending=False, allowed_obligation_targets={"O1"},
    )
    assert result is not None
    assert session.coverage.snapshot() == before
    session._checkpoint_from_text(json.dumps({
        "unresolved": [], "new_candidates": [], "candidate_updates": [],
        "obligation_updates": [{"target": "O1", "disposition": "blocked",
                                "reason": "Missing input", "evidence_ids": [], "next_actions": []}],
    }), require_complete_pending=False, allowed_obligation_targets=set())
    assert session.coverage.snapshot() == before
    assert session.obligation_assessments.assessment("O1").disposition.value == "pending"
    assert session._checkpoint_from_text(correction) is None


@pytest.mark.parametrize("model_turns", [2, 8])
def test_checkpoint_repairs_only_obligation_declared_updated_and_unresolved(model_turns):
    initial = checkpoint_response(
        inspected=[], unresolved=["O1"],
        obligation_updates=[
            {
                "target": "O1", "disposition": "covered",
                "reason": "The implementation was inspected.",
                "evidence_ids": [], "next_actions": [],
            },
            {
                "target": "O2", "disposition": "blocked",
                "reason": "The external fixture is unavailable.",
                "evidence_ids": [], "next_actions": ["Obtain the fixture."],
            },
        ],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": ["O1"], "obligation_updates": [],
            "candidate_updates": [], "new_candidates": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([initial, correction])
    session = make_session(gateway, model_turns=model_turns)

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert session.obligation_assessments.assessment("O2").disposition.value == "blocked"
    if model_turns == 2:
        assert len(gateway.requests) == 1
        assert session.budget.remaining_model_turns() == 1
        return
    assert len(gateway.requests) == 2
    correction_prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    assert (
        "O1 rejected: target appears in both unresolved and obligation_updates"
        in correction_prompt
    )
    assert "O2 rejected" not in correction_prompt


@pytest.mark.parametrize("disposition", ("partially_covered", "unresolved"))
def test_checkpoint_accepts_valid_unfinished_overlap_without_repair(disposition):
    session = make_component_group_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(
        session, call_id="source", path="backend/a.py", content="request validation",
    )
    session.gateway.responses = [checkpoint_response(
        inspected=[], unresolved=["O1"], proposed_next_actions=[],
        obligation_updates=[{
            "target": "O1", "disposition": disposition,
            "reason": "Checked the request entry; consumer still needs inspection.",
            "assessed_paths": ["backend/a.py"], "evidence_ids": [record.id],
            "next_actions": ["Inspect backend/b.py for request identity propagation."],
        }],
    )]

    result = session.request_checkpoint("controller-request")

    assert not result.degraded
    assert len(session.gateway.requests) == 1
    assert not session._last_checkpoint_rejections
    assert session.obligation_assessments.assessment("O1").disposition.value == disposition
    assert session.obligation_assessments.assessment("O1").assessed_paths == ("backend/a.py",)


def test_checkpoint_duplicate_canonical_updates_do_not_mutate_assessment():
    session = make_component_group_session(ScriptedGateway([]))
    before = session.obligation_assessments.assessment("O1")
    result = session._checkpoint_from_text(checkpoint_response(
        inspected=[], unresolved=[], obligation_updates=[
            {"target": target, "disposition": "blocked", "reason": "Missing repository access."}
            for target in ("O1", "OB-backend")
        ],
    ).text)

    assert result is not None
    assert session.obligation_assessments.assessment("O1") == before
    assert session._last_checkpoint_rejections
    assert all("multiple updates" in item.reason for item in session._last_checkpoint_rejections)


@pytest.mark.parametrize("correction_kind", ("accepted", "rejected", "omitted"))
def test_obligation_correction_receipt_distinguishes_new_acceptance_from_retention(correction_kind):
    session = make_component_group_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(
        session, call_id="source", path="backend/a.py", content="request validation",
    )
    update = {
        "target": "O1", "disposition": "partially_covered",
        "reason": "Checked the request entry; consumer still needs inspection.",
        "assessed_paths": ["backend/a.py"], "evidence_ids": [record.id],
        "next_actions": ["Inspect backend/b.py for request identity propagation."],
    }
    session.latest_checkpoint = session._checkpoint_from_text(checkpoint_response(
        inspected=[], unresolved=[], obligation_updates=[update],
    ).text)
    before = session.obligation_assessments.assessment("O1")
    bad = {**update, "evidence_ids": []}
    correction_update = {**update, "reason": "Additional source review confirms the remaining consumer check."}
    if correction_kind == "rejected":
        correction_update = bad
    session.gateway.responses = [
        checkpoint_response(inspected=[], unresolved=[], obligation_updates=[bad]),
        invalid_response(json.dumps({
            "unresolved": [], "candidate_updates": [], "new_candidates": [],
            "obligation_updates": [] if correction_kind == "omitted" else [correction_update],
        })),
    ]

    session.request_checkpoint("controller-request")

    receipt = session.conversation.events[-1]["content"]
    after = session.obligation_assessments.assessment("O1")
    if correction_kind == "accepted":
        assert "O1 correction accepted" in receipt
        assert after.assessment_version > before.assessment_version
    else:
        assert "previous assessment retained" in receipt
        assert "correction accepted" not in receipt
        assert replace(after, attempts=before.attempts) == before
        if correction_kind == "rejected":
            assert "supported work requires retained evidence" in receipt


def test_checkpoint_ignores_legacy_actions_and_still_requires_coverage_evidence():
    initial = checkpoint_response(
        inspected=[], unresolved=["O2"],
        obligation_updates=[{
            "target": "O1", "disposition": "covered",
            "reason": "The implementation was inspected.",
            "evidence_ids": [],
            "next_actions": ["Verify the remaining external contract."],
        }],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": ["O1"], "obligation_updates": [],
            "candidate_updates": [], "new_candidates": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([initial, correction])

    result = make_session(gateway).request_checkpoint("controller-request")

    assert result.degraded is False
    correction_prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    assert (
        "O1 rejected: supported work requires retained evidence" in correction_prompt
    )


@pytest.mark.parametrize("attempted_sibling_update", [False, True])
def test_checkpoint_partially_accepts_candidates_and_repairs_only_rejected_draft(attempted_sibling_update):
    session = make_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(
        session, call_id="candidate-evidence", path="a.py",
        content="The changed branch returns the wrong state.",
    )
    base_candidate = {
        "candidate_id": "candidate-good",
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major",
        "supporting_evidence_ids": [record.id],
        "related_obligation_ids": ["O1"],
        "consequence_support": reachable_consequence_support(
            outcome="caller receives the wrong state",
        ),
        "user_visible_consequence": "The caller receives the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    rejected_candidate = {**base_candidate, "candidate_id": "candidate-bad"}
    rejected_candidate.pop("user_visible_consequence")
    initial = checkpoint_response(
        inspected=[], unresolved=["OB-code"],
        obligation_updates=[{
            "target": "O2", "disposition": "blocked",
            "reason": "The external fixture is unavailable.",
            "evidence_ids": [], "next_actions": ["Obtain the fixture."],
        }], candidate_updates=[],
        new_candidates=[base_candidate, rejected_candidate], unknowns=[],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": [], "obligation_updates": [],
            "candidate_updates": (
                [{"candidate_id": "candidate-good", "status": "withdrawn"}]
                if attempted_sibling_update else []
            ), "new_candidates": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([initial, correction])
    session.gateway = gateway

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert tuple(item.candidate_id for item in session.candidate_findings) == (
        "candidate-good",
    )
    assert session.candidate_findings[0].related_obligation_ids == ("OB-code",)
    assert session.obligation_assessments.assessment("O2").disposition.value == "blocked"
    assert len(gateway.requests) == 2
    correction_prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    assert "candidate-bad rejected" in correction_prompt
    assert "missing required candidate fields: user_visible_consequence" in correction_prompt
    assert '"failed_check": "candidate.user_visible_consequence"' in correction_prompt
    assert record.id in correction_prompt
    assert "candidate-good rejected" not in correction_prompt
    assert any(
        "candidate-bad" in str(event.get("content") or "")
        for event in session.conversation.events
    )


@pytest.mark.parametrize("available_output", [3200, 8192])
def test_checkpoint_repairs_each_rejected_candidate_in_a_focused_turn(available_output, monkeypatch):
    session = make_session(ScriptedGateway([]), model_turns=5, max_tokens=8192)
    record = seed_successful_tool_exchange(
        session, call_id="candidate-evidence", path="a.py",
        content="The changed branch returns the wrong state.",
    )
    base = {
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major",
        "supporting_evidence_ids": [record.id],
        "related_obligation_ids": ["O1"],
        "consequence_support": reachable_consequence_support(
            outcome="caller receives the wrong state",
        ),
        "manual_validation": "Run the state transition test.",
    }
    rejected_one = {
        **base, "candidate_id": "candidate-one",
        "consequence": "The caller receives the wrong state.",
        "affected_consumer": "The state transition caller.",
        "consequence_support": {"type": "test_gap", "test": "state transition test"},
    }
    rejected_two = {**base, "candidate_id": "candidate-two"}
    corrected_one = {
        **base, "candidate_id": "candidate-one",
        "user_visible_consequence": "The caller receives the wrong state.",
    }
    corrected_two = {
        **rejected_two,
        "claim": "The changed branch returns a stale state.",
        "user_visible_consequence": "The caller receives a stale state.",
    }
    initial = checkpoint_response(
        inspected=[], unresolved=["OB-code", "OB-tests"],
        obligation_updates=[], candidate_updates=[],
        new_candidates=[rejected_one, rejected_two], unknowns=[],
    )

    def correction(candidate):
        return ModelTurnResult(
            response={}, tool_calls=(), text=json.dumps({
                "unresolved": [], "obligation_updates": [],
                "candidate_updates": [], "new_candidates": [candidate],
            }), text_source="content", finish_reason="stop",
            usage={"prompt_tokens": 3, "completion_tokens": 2},
            request_diagnostics={},
        )

    gateway = ScriptedGateway([
        initial, correction(corrected_one), correction(corrected_two),
    ])
    session.gateway = gateway
    estimate_admission = session._estimate_admission

    def estimate_with_pressure(**kwargs):
        estimate = estimate_admission(**kwargs)
        if "Rejected draft:" not in session.conversation.events[-1].get("content", ""):
            return estimate
        input_tokens = session.max_context_tokens - session.wire_safety_tokens - available_output
        return replace(
            estimate, input_tokens=input_tokens,
            admission_tokens=input_tokens + estimate.response_tokens + estimate.safety_tokens,
        )

    monkeypatch.setattr(session, "_estimate_admission", estimate_with_pressure)

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert len(gateway.requests) == 3
    assert [request.max_tokens for request in gateway.requests[1:]] == [available_output, available_output]
    first_prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    second_prompt = json.loads(gateway.requests[2].messages)[-1]["content"]
    assert "candidate-one rejected" in first_prompt
    assert "candidate-two rejected" not in first_prompt
    assert "candidate-two rejected" in second_prompt
    assert "candidate-one rejected" not in second_prompt
    assert '"type": "test_gap"' in first_prompt
    assert 'Unsupported fields: affected_consumer, consequence' in first_prompt
    assert "failing_behavioral_test" in first_prompt
    assert {item.candidate_id for item in session.candidate_findings} == {
        "candidate-one", "candidate-two",
    }
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["change_correction_attempt_count"] == 2
    assert diagnostic["change_correction_valid_count"] == 2
    assert diagnostic["change_correction_parse"] == "valid"


def test_repeated_new_questions_trigger_deep_review_no_progress_checkpoint():
    from pr_reviewer.specialist_runtime.investigations import InvestigationLedger

    gateway = ScriptedGateway([
        tool_call_response("update_investigation", {"question": question, "path": "a.py",
                           "next_action": "Check caller"}, question)
        for question in ("first", "second")
    ] + [checkpoint_response(inspected=[], unresolved=["O1", "O2"])])
    session = make_session(gateway, tool_schemas=[{"name": "read_file"}])
    ledger = InvestigationLedger("head")

    def submit(request):
        item = ledger.open("A1", question=request["question"], affected_paths=("a.py",),
                           next_action=request["next_action"])
        return {"accepted": True, "investigation_id": item.investigation_id, "revision": 1}

    session.bind_investigation_handler(submit, lambda: ledger.snapshot().investigations)
    before = session._checkpoint_progress_fingerprint(session.latest_checkpoint)
    result = session.explore()
    assert len(ledger.snapshot().investigations) == 2
    assert result.finalization_diagnostics[0]["reason"] == "no-progress-guard"
    assert before == session._checkpoint_progress_fingerprint(session.latest_checkpoint)
    ledger.update("A1", "I1", 1, status="answered", conclusion="Caller handles it.")
    assert before != session._checkpoint_progress_fingerprint(session.latest_checkpoint)


def test_investigation_updates_reappear_after_checkpoint_reconstruction():
    from pr_reviewer.specialist_runtime.investigations import InvestigationLedger

    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_file"}])
    ledger = InvestigationLedger("head")
    owner = session.assignment.assignment_id

    def update(arguments):
        record = ledger.update(
            owner, arguments["investigation_id"], arguments["revision"],
            status=arguments["status"], conclusion=arguments["conclusion"],
        )
        return {"accepted": True, "investigation_id": record.investigation_id,
                "revision": record.revision}

    session.bind_investigation_handler(update, lambda: ledger.snapshot().investigations)
    assert any(item["name"] == "update_investigation" for item in session.conversation.tool_schemas)
    checkpoint = checkpoint_response(
        inspected=[], unresolved=["O1", "O2"], working_summary="The retry path changed.",
        completed_steps=["Read the changed branch."],
    )
    session.gateway = ScriptedGateway([checkpoint])
    session.request_checkpoint("context-pressure", disposition=CheckpointDisposition.COMPACT_RESUME)
    first = ledger.open(owner, question="Can callers retry?", next_action="Read caller",
                        affected_paths=("a.py",))
    second = ledger.open(owner, question="Does it preserve the default?", next_action="Read default",
                         affected_paths=("a.py",))
    session._execute_calls(({
        "id": "answer", "name": "update_investigation",
        "arguments": json.dumps({"investigation_id": first.investigation_id, "revision": first.revision,
                                 "status": "answered", "conclusion": "The caller rejects retries."}),
    },))
    assert session._checkpoint_from_text("{") is None
    assert session._reconstruct_from_valid_checkpoint(preserve_recent_exchanges=False)
    memory = session._model_checkpoint_memory()["investigations"]
    assert [(item["investigation_id"], item["status"]) for item in memory] == [
        (second.investigation_id, "open"), (first.investigation_id, "answered"),
    ]
    assert "Read caller" not in json.dumps(memory)
    assert "The caller rejects retries." in json.dumps(session.conversation.events)


def chunk_session(replies, execute, *, handler=lambda _: {"accepted": True}, **kwargs):
    session = make_session(ScriptedGateway(replies), execute_tool=execute, tool_calls=24,
                           tool_schemas=[{"name": "read_pr_diff"}, {"name": "read_file"}], **kwargs)
    session.bind_investigation_handler(handler, lambda: (), start_scan=True, scan_mode="chunked")
    return session


def chunk_page(path, offset=1, more=False, size=1):
    return {"path": path, "status": "ok", "patch": f"+chunk{offset}" + "x" * size + "\n",
            "range": {"offset": offset, "lines": 1, "returned_lines": 1, "has_more": more}}


def test_chunk_scan_executor_to_deep_review(monkeypatch, tmp_path):
    import io
    from pr_reviewer import tool_executors

    class FakeProcess:
        def __init__(self, args, **kwargs):
            path = args[-1]
            self.stdout = io.BytesIO((f"diff --git a/{path} b/{path}\n@@ -1 +1 @@\n-old\n+new\n").encode())

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(tool_executors.subprocess, "Popen", FakeProcess)
    allowed = ("a.py", "tests/test_a.py")

    def execute(name, args, *, max_response_bytes, timeout_sec, deadline_at):
        return tool_executors.execute_tool_request(
            name, args, str(tmp_path), set(), "", (), max_response_bytes, timeout_sec,
            base_sha="1" * 40, head_sha="2" * 40, allowed_diff_paths=allowed, deadline_at=deadline_at,
        )

    session = chunk_session([
        tool_call_response("advance_scan", {"reason": "The caller and test agree."}),
        checkpoint_response(inspected=[], unresolved=["OB-code","OB-tests"]),
    ], execute)
    catalogs = []
    complete = session.gateway.complete

    def capture(request):
        catalogs.append({item["name"] for item in request.conversation.tool_schemas})
        return complete(request)

    session.gateway.complete = capture
    session.explore()
    assert catalogs[0] == {"advance_scan", "update_investigation"}
    assert "read_file" in catalogs[1] and "advance_scan" not in catalogs[1]
    assert session._scan_outcome["status"] == "complete"
    assert {record.source_path for record in session._compacted_evidence.values()} == set(allowed)
    assert "new" in session.gateway.requests[0].messages
    assert "The caller and test agree" in session.gateway.requests[1].messages


def test_chunk_scan_reserves_deep_review_when_more_questions_pending():
    def execute(name, args):
        return {"status": "ok", "result": chunk_page("a.py")}

    session = chunk_session([
        tool_call_response("advance_scan", {"more": True, "investigation_updates": [{"question": question}]})
        for question in ("first", "second", "third")
    ], execute, pr_changed_files=("a.py",), model_turns=6)
    session._run_chunk_scan()
    assert session._scan_outcome["status"] == "partial"
    assert session._scan_outcome["remaining_path_count"] == 1
    assert session.budget.remaining_model_turns() == 3


def test_chunk_scan_intermediate_update_preserves_cached_prefix():
    update = {"question": "Can switching lose edits?", "path": "a.py", "next_action": "Read cleanup."}
    seen = []
    session = chunk_session([
        tool_call_response("update_investigation", update),
        tool_call_response("advance_scan", {"investigations": [
            dict(update, question="Does cleanup run on exit?")]}),
    ], lambda *_: {"status": "ok", "result": chunk_page("a.py")},
        handler=lambda args: seen.append(args) or {"accepted": True, "investigation_id": "I1", "revision": 1},
        pr_changed_files=("a.py",))
    session._run_chunk_scan()
    first, second = [json.loads(r.messages) for r in session.gateway.requests]
    assert second[:len(first)] == first
    assert second[-1]["role"] == "tool"
    assert len(seen) == 2
    assert session._scan_outcome["status"] == "complete"


def test_chunk_scan_compact_repair_keeps_feedback_without_diff(monkeypatch):
    def admit(args):
        return {"accepted": "question" in args, "reason": "provide question"}

    session = chunk_session([
        tool_call_response("advance_scan", {"investigations": [{"path": "a.py"}]}),
        tool_call_response("advance_scan", {"investigations": [
            {"path": "a.py", "question": "Can switching lose edits?", "next_action": "Read cleanup."}]}),
    ], lambda *_: {"status": "ok", "result": chunk_page("a.py")},
        handler=admit, pr_changed_files=("a.py",))
    monkeypatch.setattr(session, "_chunk_fits", lambda prompt, **kw: len(prompt.events) == 1)
    session._run_chunk_scan()
    first, repair = session.gateway.requests
    assert "+chunk1" in first.messages and "+chunk1" not in repair.messages
    assert "provide question" in repair.messages
    assert session._scan_outcome["dropped_updates"] == 0


def test_chunk_scan_failed_question_repair_does_not_invalidate_delivery():
    session = chunk_session([
        tool_call_response("advance_scan", {"investigations": [{"path": "a.py"}]}),
        invalid_response(),
    ], lambda *_: {"status": "ok", "result": chunk_page("a.py")},
        handler=lambda args: {"accepted": False, "reason": "missing question"}, pr_changed_files=("a.py",))
    session._run_chunk_scan()
    assert session._scan_outcome["status"] == "complete"
    assert session._scan_outcome["dropped_updates"] == 1
    assert "scan_warning" in session.conversation.events[0]["content"]
    assert not session._scan_remaining()


def test_chunk_scan_keeps_evidence_and_notes_and_drops_consumed_patch():
    def execute(name, args):
        assert name == "read_pr_diff"
        offset = args["offset"]
        return {"status": "ok", "result": chunk_page(args["path"], offset, offset < 3, 9000)}

    session = chunk_session([
        tool_call_response("advance_scan", {"reason": "first section settled"}),
        tool_call_response("advance_scan", {"reason": "last section settled"}),
    ], execute, pr_changed_files=("a.py",), max_context_tokens=10000)
    session._run_chunk_scan()
    assert session._scan_outcome["status"] == "complete"
    assert session._scan_outcome["chunks"] == 2
    assert len(session._compacted_evidence) == 3
    first, second = session.gateway.requests
    assert "+chunk1" in first.messages and "+chunk1" not in second.messages
    assert "first section settled" in second.messages and "+chunk3" in second.messages
    assert "+chunk" not in str(session.conversation.events)
    assert "last section settled" in session.scan_notes
    assert not session._scan_remaining()
    assert "read_file" in {tool["name"] for tool in session.conversation.tool_schemas}


def test_chunk_scan_batch_preserves_block_and_retries_only_rejected():
    calls = []

    def execute(name, args):
        assert set(args["paths"]) == {"a.py", "tests/test_a.py"}
        return {"status": "error", "result": {"patches": [
            chunk_page("a.py"), chunk_page("other.py"),
            {"path": "tests/test_a.py", "status": "error", "policy_blocked": True},
        ]}}

    def handler(request):
        calls.append(request["question"])
        return {"accepted": request["question"] != "bad", "reason": "fix question"}

    session = chunk_session([
        tool_call_response("advance_scan", {"investigation_updates": [{"question": "first"}, {"question": "bad"}]}),
        tool_call_response("advance_scan", {"investigation_updates": [{"question": "fixed"}]}),
    ], execute, handler=handler)
    session._run_chunk_scan()
    assert calls == ["first", "bad", "fixed"]
    assert session._scan_outcome["status"] == "partial"
    assert session._scan_outcome["policy_blocked_paths"] == ["tests/test_a.py"]
    assert len(session._compacted_evidence) == 1
    assert "fix question" in session.gateway.requests[-1].messages


@pytest.mark.parametrize("bad_range", [True, False])
def test_chunk_scan_falls_back_without_credit_for_missing_or_unacknowledged_page(bad_range):
    def execute(name, args):
        page = chunk_page("a.py")
        if bad_range:
            page["range"]["omitted_lines"] = [1]
        return {"status": "ok", "result": page}

    session = chunk_session([invalid_response(), invalid_response()], execute, pr_changed_files=("a.py",))
    session._run_chunk_scan()
    assert session._scan_pending()
    assert session._scan_remaining() == [{"path": "a.py", "offset": 1}]
    assert len(session.gateway.requests) == (0 if bad_range else 2)
    assert not session._compacted_evidence


def test_finish_scan_unlocks_deep_tools_in_the_same_session():
    def execute(_name, args):
        return {"status": "ok", "result": {"path": "a.py", "patch": "+new\n", "range": {
            "offset": args.get("offset", 1), "lines": 1, "has_more": args.get("offset", 1) == 1,
        }}}

    session = make_session(ScriptedGateway([]), execute_tool=execute, tool_calls=12, pr_changed_files=("a.py",),
                           tool_schemas=[{"name": "read_pr_diff"}, {"name": "read_file"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)

    def tools_now():
        request = session._renderable_request(tools_enabled=True, schema=None, max_tokens=1024)
        return {schema["name"] for schema in request.conversation.tool_schemas}

    def call(name, args, suffix):
        session._execute_calls(({"id": f"call-{suffix}", "name": name, "arguments": json.dumps(args)},))
        return json.loads(session.conversation.events[-1]["content"])

    assert tools_now() == {"read_pr_diff", "update_investigation", "finish_scan"}
    assert not call("read_file", {"path": "a.py"}, 1)["accepted"]
    assert not call("finish_scan", {"status": "complete", "reason": "No material questions."}, 2)["accepted"]
    call("read_pr_diff", {"path": "a.py"}, 3)
    assert not call("finish_scan", {"status": "complete", "reason": "No material questions."}, 4)["accepted"]
    assert session.resume_diff_scan()
    assert tools_now() == {"read_pr_diff", "update_investigation", "finish_scan"}
    assert '"offset": 2' in session.conversation.events[-1]["content"]
    call("read_pr_diff", {"path": "a.py", "offset": 2}, 5)
    assert not call("finish_scan", {"status": "complete"}, 6)["accepted"]
    assert call("finish_scan", {"status": "complete", "reason": "The diff settles the caller contract.",
                                "specialist_notes": "Caller contract changed."}, 7)["accepted"]
    session._checkpoint_from_text('{"unresolved":[],"specialist_notes":"Correction to caller."}')
    session._checkpoint_from_text('{"unresolved":[],"specialist_notes":42}')
    memory = session._cumulative_checkpoint_payload()
    assert memory["scan_notes"] == "Caller contract changed."
    assert memory["specialist_notes"] == "Correction to caller."
    assert "read_file" in tools_now() and "finish_scan" not in tools_now()


@pytest.mark.parametrize("reply,automatic", [
    (tool_call_response("finish_scan", {"status": "complete", "reason": "No questions."}), False),
    (tool_call_response("finish_scan", {"status": "complete"}), True),
    (tool_call_response("read_file", {"path": "a.py"}), True),
    (invalid_response(), True),
])
def test_stalled_complete_scan_gets_one_finish_turn_then_deep_review(reply, automatic):
    catalogs = []

    class CatalogGateway(ScriptedGateway):
        def complete(self, request):
            catalogs.append({item["name"] for item in request.conversation.tool_schemas})
            return super().complete(request)

    gateway = CatalogGateway([
        reply,
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["O1", "O2"]),
    ])
    session = make_session(gateway, tool_calls=12, pr_changed_files=("a.py",),
                           tool_schemas=[{"name": "read_pr_diff"}, {"name": "read_file"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)
    session._scan_windows[("a.py", 3)] = {(1, 4, True)}
    assert session.resume_diff_scan()
    result = session.explore()
    assert not result.degraded
    assert catalogs[0] == {"finish_scan"}
    assert "read_file" in catalogs[1] and "finish_scan" not in catalogs[1]
    assert result.diff_scan["status"] == "complete"
    assert result.diff_scan.get("controller_completed", False) is automatic
    assert "report_candidate" in json.dumps(session.conversation.events)
    if reply.tool_calls and reply.tool_calls[0]["name"] == "read_file":
        assert "finish_scan_only" in json.dumps(session.conversation.events)


@pytest.mark.parametrize("status", ["blocked", "exhausted"])
def test_scan_defers_closure_until_deep_tools_available(status):
    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_pr_diff"}],
                           pr_changed_files=("a.py",))
    applied = []

    def update(request):
        applied.append(request)
        return {"accepted": True, "status": request["status"]}

    session.bind_investigation_handler(update, lambda: (), start_scan=True)
    request = {"investigation_id": "I1", "revision": 1, "status": status, "conclusion": "Need caller."}
    assert "finish_scan" in session._apply_investigation_update(request)["warning"]
    assert applied == [{"investigation_id": "I1", "revision": 1, "status": "open"}]
    session._scan_outcome = {"status": "complete"}
    assert session._apply_investigation_update(request)["status"] == status
    assert applied[-1] == request


def test_finish_scan_accepts_questions_inline_and_reports_independent_errors():
    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_pr_diff"}],
                           pr_changed_files=("a.py",))
    records = []

    def update(request):
        records.append(SimpleNamespace(investigation_id="I1"))
        return {"accepted": True, "investigation_id": "I1"}

    session.bind_investigation_handler(update, lambda: records, start_scan=True)
    session._scan_windows[("a.py", 3)] = {(1, 4, True)}
    question = {"question": "Can the caller retry?", "path": "a.py", "next_action": "Read caller"}
    assert not session._finish_scan("bad", {"status": "complete", "investigation_updates": [question, None]})
    assert session._scan_pending() and len(records) == 1
    assert session._finish_scan("ok", {"status": "complete"})
    assert session._scan_outcome["investigation_ids"] == ["I1"]


def test_exploration_continues_with_deep_tools_after_a_partial_scan():
    class CatalogGateway(ScriptedGateway):
        def complete(self, request):
            catalogs.append({item["name"] for item in request.conversation.tool_schemas})
            return super().complete(request)

    catalogs = []
    gateway = CatalogGateway([
        tool_call_response("finish_scan", {"status": "partial", "reason": "The diff is too large for this lease."}),
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["O1", "O2"]),
    ])
    session = make_session(gateway, tool_schemas=[{"name": "read_pr_diff"}, {"name": "read_file"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)

    result = session.explore()

    assert not result.degraded
    assert catalogs[0] == {"read_pr_diff", "update_investigation", "finish_scan"}
    assert {"read_pr_diff", "update_investigation", "read_file", "report_candidate"} <= catalogs[1]
    assert "finish_scan" not in catalogs[1]
    assert result.diff_scan["status"] == "partial"
    assert result.diff_scan["remaining_path_count"] > 0


@pytest.mark.parametrize("batch", [False, True])
def test_scan_skips_policy_blocked_diff_without_granting_coverage(tmp_path, batch):
    from pr_reviewer.tool_executors import execute_tool_request

    def execute(tool, args):
        return execute_tool_request(tool, args, tmp_path, (), "acme/pr", (), 8192, 5,
                                    base_sha="a"*40, head_sha="b"*40, allowed_diff_paths=("a.py", ".env.example"))

    assignment = SpecialistAssignment(assignment_id="blocked", objective="Review the change",
                                      primary_obligation_ids=("OB-code",), seed_paths=(".env.example",))
    obligation = CoverageObligation(obligation_id="OB-code", origin="test", subject="configuration",
                                    required_evidence_categories=("implementation",), scope=(".env.example",))
    session = make_session(ScriptedGateway([]), assignment=assignment, execute_tool=execute,
                           obligations=(obligation,),
                           pr_changed_files=(".env.example",), tool_schemas=[{"name": "read_pr_diff"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)
    assert session._scan_remaining() == [{"path": ".env.example", "offset": 1}]
    args = {"paths": [".env.example"]} if batch else {"path": ".env.example"}
    session._execute_calls(({"id": "blocked", "name": "read_pr_diff", "arguments": json.dumps(args)},))
    assert not session._scan_remaining()
    session._reserve_deep_review()
    assert session._scan_outcome["status"] == "partial"
    assert session._scan_outcome["policy_blocked_paths"] == [".env.example"]
    assert session._scan_progress() == (0, 0)
    assert all(x.disposition.value == "pending" for x in session.obligation_assessments.assessments())


def test_initial_session_checkpoints_before_expiry():
    now = [10.]

    def execute(tool, args):
        now[0] = 103.
        return {"tool": tool, "status": "ok", "result": {"content": "contents:a.py"}}

    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, execute_tool=execute, lease=SessionLease(RunPhase.INITIAL, 110.),
                           clock=lambda: now[0], tool_schemas=[{"name": "read_file"}])
    result = session.explore()
    assert result.finalization_diagnostics[-1]["reason"] == "initial-time-reserve"
    assert not result.degraded


def test_scan_reserves_half_the_lease_and_keeps_unread_cursor():
    now = [10.]
    session = make_session(ScriptedGateway([]), lease=SessionLease(RunPhase.INITIAL, 110.),
                           clock=lambda: now[0], tool_schemas=[{"name": "read_pr_diff"}])
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)
    now[0] = 59.
    session._reserve_deep_review()
    assert session._scan_pending()
    now[0] = 60.
    session._reserve_deep_review()
    assert not session._scan_pending()
    assert session._scan_outcome["status"] == "partial"
    assert session._scan_outcome["next_diff_reads"] == session._scan_remaining()


def test_scan_counts_only_diff_lines_delivered_in_the_tool_result():
    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_pr_diff"}],
                           pr_changed_files=("a.py",))
    session.bind_investigation_handler(lambda _request: {"accepted": True}, lambda: (), start_scan=True)
    session._tool_activity_call_names["diff"] = "read_pr_diff"
    session._add_tool_result("diff", {
        "path": "a.py", "status": "ok", "content": "+line\n" * 100,
        "range": {"offset": 1, "lines": 100, "has_more": False, "truncated": False},
    }, max_bytes=450)

    delivered = json.loads(session.conversation.events[-1]["content"])
    assert delivered["range"]["has_more"]
    assert session._scan_remaining() == [{"path": "a.py", "offset": delivered["range"]["lines"] + 1}]
    assert session._bounded_reconstruction_checkpoint()["diff_scan"]["next_diff_reads"] == session._scan_remaining()


def test_investigation_revision_repair_uses_last_receipt_not_latest_ledger_state():
    session = make_session(ScriptedGateway([]))
    applied = []

    def update(request):
        applied.append(request.get("revision"))
        return {"accepted": True, "investigation_id": "I1", "revision": len(applied)}

    session.bind_investigation_handler(update, lambda: ())
    session._apply_investigation_update({"question": "Can the caller retry?"})
    for fields in ({"revision": 2}, {}, {"revision": 1}, {"revision": 9}):
        session._apply_investigation_update({"investigation_id": "I1", **fields})
    assert applied == [None, 1, 2, 1, 9]


@pytest.mark.parametrize("success", [True, False])
def test_investigation_only_correction_preserves_checkpoint_and_sibling(success):
    good = {"question": "Can the user retry?", "path": "a.py", "next_action": "Read caller"}
    bad = {"question": "Can the operation repeat?", "path": "a.py"}
    initial = checkpoint_response(inspected=[], unresolved=["O1", "O2"],
                                  investigation_updates=[good, bad], working_summary="Important context")
    repair = {**bad, "next_action": "Check retry guard"} if success else bad
    response = replace(initial, text=json.dumps({"repairs": [{"index": 1, "update": repair}]}))
    gateway = ScriptedGateway([initial, response])
    session = make_session(gateway, tool_schemas=[{"name": "read_file"}])
    opened = []

    def handle(request):
        if not request.get("next_action"):
            return {"accepted": False, "code": "missing_open_fields", "reason": "Missing next action"}
        opened.append(request)
        return {"accepted": True, "investigation_id": f"I{len(opened)}", "revision": 1}

    session.bind_investigation_handler(handle, lambda: ())
    result = session.request_checkpoint()
    assert not result.degraded
    assert result.checkpoint.working_summary == "Important context"
    assert opened == ([good, repair] if success else [good])
    assert len(gateway.requests) == 2
    assert gateway.requests[1].messages_contain("Repair only these rejected investigation updates")
    assert ("investigation_notice" in session._model_checkpoint_memory()) is not success


def test_checkpoint_recovers_misplaced_open_questions_only():
    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_file"}])
    applied = []

    def update(arguments):
        applied.append(arguments)
        return {"accepted": True, "investigation_id": f"I{len(applied)}", "revision": 1}

    session.bind_investigation_handler(update, lambda: ())
    questions = [
        {"question": f"Can caller {i} retry?", "path": "a.py", "next_action": "Read caller",
         "obligation_target": "O1"} for i in range(10)
    ]
    checkpoint = checkpoint_response(inspected=[], unresolved=["O1", "O2"])
    body = {**json.loads(checkpoint.content), "unresolved": [
        *questions, "O2", "Check another caller", {"question": "missing path"},
        {**questions[0], "status": "answered"}, {**questions[1], "investigation_id": "I1"},
    ]}
    assert session._checkpoint_from_text(json.dumps(body)) is not None
    assert len(applied) == 10
    assert applied[0]["targets"] == [session.obligation_assessments.obligation_id("O1")]
    assert "obligation_target" not in applied[0]
    assert applied[-1]["question"] == questions[-1]["question"]


def test_checkpoint_applies_investigation_updates_independently():
    session = make_session(ScriptedGateway([]), tool_schemas=[{"name": "read_file"}])
    applied = []

    def update(arguments):
        if arguments.get("question") == "Read everything":
            return {"accepted": False, "code": "missing_open_fields", "fields": ["affected_paths"]}
        applied.append(arguments)
        return {"accepted": True, "investigation_id": "I1", "revision": 1}

    session.bind_investigation_handler(update, lambda: ())
    good = {"question": "Can the caller retry?", "affected_paths": ["a.py"], "next_action": "Read caller"}
    checkpoint = checkpoint_response(inspected=[], unresolved=["O1", "O2"])
    body = {**json.loads(checkpoint.content), "investigation_updates": [{"question": "Read everything"}, good]}
    assert session._checkpoint_from_text(json.dumps(body)) is not None
    assert applied == [good]
    reply = session.conversation.events[-1]["content"]
    assert "missing_open_fields" in reply and '"I1"' in reply
    assert session._checkpoint_from_text('{"investigation_updates": [') is None
    assert applied == [good]


def test_described_draft_with_grep_proof_gets_only_focused_repair():
    session = make_session(ScriptedGateway([]), model_turns=4)
    record = seed_successful_tool_exchange(session, call_id="source", path="a.py", content="changed branch")
    grep = session.evidence_store.add_tool_result(
        session_id=session.session_id, tool="git_grep", arguments={"pattern": "branch"},
        result={"status": "ok", "content": "b.py:1:branch"}, category="tool-result",
    )
    draft = json.loads(candidate_checkpoint_response(["draft"]).text)["new_candidates"][0]
    draft.pop("candidate_id")
    draft["description"] = draft.pop("claim")
    draft["title"] = "Bad branch"
    draft["supporting_evidence_ids"] = [record.id, grep.id]
    draft["consequence_support"] = {"kind": "affected_consumer", "producer_evidence_id": record.id,
                                    "consumer_evidence_id": grep.id}
    initial = checkpoint_response(inspected=[], unresolved=["O1", "O2"], new_candidates=[draft])
    correction = checkpoint_response(inspected=[], unresolved=[], new_candidates=[draft])
    session.gateway = ScriptedGateway([initial, correction])
    result = session.request_checkpoint()
    assert not result.degraded and not session.candidate_findings
    diagnostic = result.finalization_diagnostics[-1]
    assert not diagnostic["repair_attempted"]
    assert diagnostic["change_correction_attempt_count"] == 1
    assert "read_file" in diagnostic["rejected_checkpoint_changes"][0]


def test_checkpoint_receipt_explains_a_rejected_candidate_correction():
    session = make_session(ScriptedGateway([]), model_turns=3)
    record = seed_successful_tool_exchange(
        session, call_id="candidate-evidence", path="a.py",
        content="The changed branch returns the wrong state.",
    )
    candidate = {
        "candidate_id": "candidate-one",
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major",
        "supporting_evidence_ids": [record.id],
        "related_obligation_ids": ["O1"],
        "consequence_support": {
            "kind": "affected_consumer",
            "producer_evidence_id": record.id,
            "consumer_evidence_id": "evidence:not-retained",
        },
        "user_visible_consequence": "The caller receives the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    initial_candidate = dict(candidate)
    initial_candidate.pop("user_visible_consequence")
    initial = checkpoint_response(
        inspected=[], unresolved=["OB-code", "OB-tests"],
        obligation_updates=[], candidate_updates=[],
        new_candidates=[initial_candidate], unknowns=[],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": [], "obligation_updates": [],
            "candidate_updates": [], "new_candidates": [candidate],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    session.gateway = ScriptedGateway([initial, correction])

    result = session.request_checkpoint("controller-request")

    receipt = session.conversation.events[-1]["content"]
    assert "candidate-one remains rejected and inactive" in receipt
    assert "affected_consumer.consumer_evidence_id" in receipt
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["change_correction_parse"] == "valid"
    assert diagnostic["change_correction_rejected_count"] == 1
    assert any(
        "affected_consumer.consumer_evidence_id" in item
        for item in diagnostic["rejected_correction_changes"]
    )


def test_rejected_candidate_update_preserves_and_reports_current_state():
    session = make_session(ScriptedGateway([]))
    record = seed_successful_tool_exchange(
        session, call_id="candidate-update-evidence", path="a.py",
        content="The changed branch returns the wrong state.",
    )
    candidate = {
        "candidate_id": "candidate-good",
        "claim": "The changed branch returns the wrong state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch through the invalid return branch.",
        "severity": "major",
        "supporting_evidence_ids": [record.id],
        "related_obligation_ids": ["OB-code"],
        "consequence_support": reachable_consequence_support(
            outcome="caller receives the wrong state",
        ),
        "user_visible_consequence": "The caller receives the wrong state.",
        "manual_validation": "Run the state transition test.",
    }
    established = session._checkpoint_from_text(json.dumps({
        "unresolved": ["OB-code", "OB-tests"],
        "obligation_updates": [], "candidate_updates": [],
        "new_candidates": [candidate],
        "proposed_next_actions": [
            "Inspect the remaining implementation and test obligations.",
        ],
    }))
    assert established is not None
    session.latest_checkpoint = established
    initial = checkpoint_response(
        inspected=[], unresolved=["OB-code", "OB-tests"],
        obligation_updates=[],
        candidate_updates=[{
            "candidate_id": "candidate-good",
            "status": "superseded",
        }],
        new_candidates=[], unknowns=[],
    )
    correction = ModelTurnResult(
        response={}, tool_calls=(), text=json.dumps({
            "unresolved": [], "obligation_updates": [],
            "candidate_updates": [], "new_candidates": [],
        }), text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([initial, correction])
    session.gateway = gateway

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False, result.finalization_diagnostics
    assert tuple(item.candidate_id for item in session.candidate_findings) == (
        "candidate-good",
    )
    receipts = "\n".join(
        str(event.get("content") or "") for event in session.conversation.events
    )
    assert "C1 update rejected" in receipts
    assert "remains active" in receipts
    assert "candidate-good remains rejected and inactive" not in receipts


def test_checkpoint_turn_disables_reasoning_to_reserve_output_for_json():
    gateway = ScriptedGateway([candidate_update_checkpoint_response()])
    session = make_session(gateway)

    session.request_checkpoint("controller-request")

    assert gateway.requests[0].reasoning_effort == "none"


def test_textual_tool_markup_gets_repaired_before_checkpointing():
    malformed = ModelTurnResult(
        response={}, tool_calls=(),
        text=(
            "[read_pr_diff]\n<parameter=path>\na.py\n"
            "</function>\n</tool_call>"
        ),
        text_source="content", finish_reason="stop", usage={"prompt_tokens": 3},
        request_diagnostics={}, content=(
            "[read_pr_diff]\n<parameter=path>\na.py\n"
            "</function>\n</tool_call>"
        ),
    )
    gateway = ScriptedGateway([
        malformed,
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=[]),
    ])
    session = make_session(gateway, model_turns=5)

    result = session.explore()

    assert result.degraded is False
    assert any(
        "textual tool-call markup" in request.messages
        for request in gateway.requests
    )


def test_repeated_textual_tool_markup_checkpoints_and_pauses():
    malformed = ModelTurnResult(
        response={}, tool_calls=(),
        text="[tool]<parameter=path>a.py</parameter>[/tool]",
        text_source="content", finish_reason="stop",
        usage={"prompt_tokens": 3, "completion_tokens": 2},
        request_diagnostics={},
    )
    gateway = ScriptedGateway([
        malformed,
        malformed,
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway, model_turns=5)

    result = session.explore()

    assert result.state.value == "checkpoint"
    assert len(gateway.requests) == 4
    assert gateway.requests[2].tools_enabled is False
    assert gateway.requests[2].messages_contain(
        "Checkpoint reason: malformed-textual-tool-call."
    )
    assert gateway.requests[2].messages_contain(
        "Immediate compaction after validation: no."
    )
    assert gateway.requests[3].tools_enabled is False
    assert gateway.requests[3].messages_contain("Exploration is stopping, not restarting")


def test_checkpoint_register_uses_exact_candidate_ids_without_unmapped_aliases():
    """The register must not advertise aliases the controller cannot resolve."""
    initial = candidate_checkpoint_response(("finding:long-stable-id",))
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        candidate_update_checkpoint_response(),
    ])
    session = make_session(gateway, model_turns=4)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    session.explore()

    prompt = gateway.requests[-1].messages
    assert "finding:long-stable-id" in prompt
    assert "short IDs" not in prompt


def test_superseded_update_requires_known_replacement_candidate():
    """Superseding a candidate must identify an active replacement."""
    initial = candidate_checkpoint_response(("candidate-code",))
    invalid = candidate_update_checkpoint_response(updates=({
        "candidate_id": "candidate-code",
        "status": "superseded",
        "reason": "Replaced by a narrower issue.",
    },))
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        invalid,
        candidate_update_checkpoint_response(),
        candidate_update_checkpoint_response(),
    ])
    session = make_session(gateway, model_turns=6)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    result = session.explore()

    assert result.degraded is False
    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)


def test_checkpoint_candidate_handles_can_supersede_active_candidate():
    session = make_session(ScriptedGateway([]))
    seed_successful_tool_exchange(
        session, call_id="candidate-handle-evidence", path="a.py",
        content="contents:a.py",
    )
    established = session._checkpoint_from_text(
        candidate_checkpoint_response(("candidate-old", "candidate-new")).text
    )
    assert established is not None
    assert session._candidate_target("candidate-old") == "C1"
    assert session._candidate_target("candidate-new") == "C2"

    updated = session._checkpoint_from_text(
        candidate_update_checkpoint_response(updates=({
            "candidate_id": "C1",
            "status": "superseded",
            "superseded_by": "C2",
            "reason": "The narrower candidate has the corrected location.",
        },)).text
    )

    assert updated is not None
    assert updated.candidate_finding_ids == ("candidate-new",)
    assert session._candidate_statuses["candidate-old"] == "superseded"


def test_candidate_handle_assignment_is_announced_once_and_model_state_is_canonical():
    session = make_session(ScriptedGateway([]))
    seed_successful_tool_exchange(
        session, call_id="candidate-alias-evidence", path="a.py",
        content="contents:a.py",
    )
    established = session._checkpoint_from_text(
        candidate_checkpoint_response(("candidate-old",)).text
    )
    assert established is not None
    session.latest_checkpoint = established

    receipt = session._candidate_alias_receipt()
    memory = session._model_checkpoint_memory()
    cumulative = session._cumulative_checkpoint_payload()

    assert "candidate-old →" not in receipt
    assert "aliases" not in receipt
    assert "C1" in receipt
    assert "Use C# handles for all subsequent candidate updates" in receipt
    assert session._candidate_alias_receipt() == ""
    assert memory["active_candidates"][0]["candidate_id"] == "C1"
    assert cumulative["active_candidates"][0]["candidate_id"] == "C1"
    assert "candidate_finding_ids" not in cumulative["latest_checkpoint"]
    assert cumulative["candidate_statuses"] == {"C1": "active"}


def test_checkpoint_feedback_announces_new_candidate_handle():
    gateway = ScriptedGateway([
        candidate_checkpoint_response(("candidate-old",)),
    ])
    session = make_session(gateway)
    seed_successful_tool_exchange(
        session, call_id="candidate-feedback-evidence", path="a.py",
        content="contents:a.py",
    )

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert any(
        event.get("kind") == "user"
        and "Candidate handles assigned" in str(event.get("content") or "")
        and '"candidate_id": "C1"' in str(event.get("content") or "")
        for event in session.conversation.events
    )


def test_candidate_handle_rejection_receipt_reports_canonical_current_state():
    session = make_session(ScriptedGateway([]))
    seed_successful_tool_exchange(
        session, call_id="candidate-receipt-evidence", path="a.py",
        content="contents:a.py",
    )
    established = session._checkpoint_from_text(
        candidate_checkpoint_response(("candidate-old",)).text
    )
    assert established is not None
    assert session._candidate_target("candidate-old") == "C1"

    rejected = session._checkpoint_from_text(
        candidate_update_checkpoint_response(updates=({
            "candidate_id": "C1",
            "status": "superseded",
            "superseded_by": "C1",
        },)).text
    )
    assert rejected is not None

    receipt = session._checkpoint_correction_receipt(
        session._last_checkpoint_rejections,
        disposition=CheckpointDisposition.PAUSE,
    )

    assert "C1 update rejected or omitted; current state remains active" in receipt
    assert "Current active candidates: C1" in receipt


def test_plain_prose_candidate_words_do_not_trigger_retention_unknown():
    """Candidate vocabulary in ordinary prose is not structured candidate state."""
    gateway = ScriptedGateway([
        invalid_response(
            "I reviewed candidate_findings and the candidate_id/claim wording "
            "is not applicable to this specialist."
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    result = make_session(gateway).explore()

    assert result.degraded is False
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns


def test_superseded_update_rejects_self_reference_and_preserves_active_state():
    """Invalid self-supersede cannot mutate the prior candidate registry."""
    initial = candidate_checkpoint_response(("candidate-code",))
    invalid = candidate_update_checkpoint_response(updates=({
        "candidate_id": "candidate-code",
        "status": "superseded",
        "superseded_by": "candidate-code",
    },))
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        invalid,
        candidate_update_checkpoint_response(),
        candidate_update_checkpoint_response(),
    ])
    session = make_session(gateway, model_turns=7)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    result = session.explore()

    assert result.degraded is False
    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert tuple(item.candidate_id for item in session.candidate_findings) == (
        "candidate-code",
    )


def test_invalid_supersession_preserves_source_but_accepts_valid_withdrawal():
    """Reject one invalid update without rolling back its valid sibling."""
    initial = candidate_checkpoint_response(("candidate-code",))
    payload = json.loads(candidate_checkpoint_response(("candidate-new",)).text)
    invalid = candidate_update_checkpoint_response(
        updates=(
            {
                "candidate_id": "candidate-code",
                "status": "superseded",
                "superseded_by": "candidate-new",
            },
            {
                "candidate_id": "candidate-new",
                "status": "withdrawn",
            },
        ),
        new_candidates=payload["new_candidates"],
    )
    valid_new = candidate_update_checkpoint_response(
        new_candidates=payload["new_candidates"],
    )
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        initial,
        valid_new,
    ])
    session = make_session(gateway, model_turns=5)

    session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    session.explore()
    checkpoint = session._checkpoint_from_text(invalid.text)

    assert checkpoint is not None
    assert tuple(item.candidate_id for item in session.candidate_findings) == (
        "candidate-code",
    )
    assert tuple(item.target for item in session._last_checkpoint_rejections) == (
        "C1",
    )


def test_embedded_malformed_candidate_json_is_retention_material():
    """Truncated candidate JSON after prose remains conservatively degraded."""
    gateway = ScriptedGateway([
        invalid_response(
            'Here is the checkpoint draft: {"new_candidates": '
            '[{"candidate_id":"candidate-lost","claim":"issue"}'
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    result = make_session(gateway).explore()

    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns


def test_candidate_words_with_unrelated_braces_are_not_retention_material():
    """Candidate vocabulary plus non-JSON braces remains ordinary prose."""
    gateway = ScriptedGateway([
        invalid_response(
            "I reviewed candidate_findings and candidate_id/claim wording in {docs}."
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    result = make_session(gateway).explore()

    assert result.degraded is False
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns


def test_checkpoint_requests_explain_candidate_and_evidence_retention_contract():
    gateway = ScriptedGateway([
        invalid_response('{"new_candidates": [{"claim": "material issue"}'),
        invalid_response('{"evidence_ids":["a.py"]}'),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway)

    session.explore()

    checkpoint_request = gateway.requests[1].messages
    repair_request = gateway.requests[2].messages
    for prompt in (checkpoint_request, repair_request):
        assert "candidate_findings" not in prompt
        assert "new_candidates" in prompt
        assert "candidate_finding_ids" not in prompt
        assert "short retained evidence handles exactly as shown" in prompt
        assert "repository paths are not evidence IDs" in prompt


@pytest.mark.parametrize(("disposition", "compaction", "lifecycle"), (
    (
        "compact_resume",
        "Immediate compaction after validation: yes.",
        "After validation, resume the specialist session.",
    ),
    (
        "pause",
        "Immediate compaction after validation: no.",
        "After validation, pause for controller evaluation.",
    ),
    (
        "finalize",
        "Immediate compaction after validation: no.",
        "After validation, finalize without resuming the specialist session.",
    ),
))
def test_checkpoint_disposition_is_explicit_in_cumulative_prompt(
    disposition, compaction, lifecycle,
):
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway)

    session.request_checkpoint(
        "rendered request pressure", disposition=disposition,
    )

    prompt = json.loads(gateway.requests[0].messages)[-1]["content"]
    assert "Checkpoint reason: rendered request pressure." in prompt
    assert compaction in prompt
    assert lifecycle in prompt
    assert (
        "This checkpoint must be cumulative and self-contained because it may "
        "become a future epoch boundary."
    ) in prompt
    assert "remaining budget" not in prompt.lower()
    assert "Tool access is disabled for this checkpoint turn." in prompt
    assert "Do not emit native tool calls or XML/function-call markup." in prompt
    listed = prompt.split("Required keys: ", 1)[1].split(".", 1)[0].split(", ")
    assert set(listed) == set(gateway.requests[0].response_schema["required"])
    example = json.JSONDecoder().raw_decode(prompt.split("JSON shape starts with ", 1)[1])[0]
    assert set(example) == set(listed)
    if disposition == "compact_resume":
        assert "tool access will be re-enabled" in prompt
    required = set(gateway.requests[0].response_schema["required"])
    if disposition == "compact_resume":
        assert required >= {"unresolved", "working_summary", "completed_steps"}
    else:
        assert required == {
            "unresolved", "obligation_updates", "candidate_updates",
            "new_candidates", "unknowns",
        }


def test_initial_compact_resume_repairs_missing_working_memory_before_compaction():
    sparse = checkpoint_response(
        inspected=["old.py"], unresolved=["OB-tests"],
        working_summary="", completed_steps=[],
    )
    repaired = checkpoint_response(
        inspected=["old.py"],
        unresolved=["OB-tests"],
        working_summary="The prior epoch established the controller data flow.",
        completed_steps=["Read old.py and confirmed the reachable branch."],
    )
    gateway = ScriptedGateway([sparse, repaired])
    session = make_session(gateway, max_context_tokens=100_000)
    session.apply_coverage_feedback(["OB-code"])
    seed_successful_tool_exchange(
        session,
        call_id="working-memory-repair",
        path="old.py",
        content="full evidence retained until repair validates",
        reasoning="material conclusion retained until repair validates",
    )

    result = session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    assert len(gateway.requests) == 2
    initial_prompt = json.loads(gateway.requests[0].messages)[-1]["content"]
    repair_prompt = json.loads(gateway.requests[1].messages)[-1]["content"]
    for prompt in (initial_prompt, repair_prompt):
        assert "non-empty working_summary" in prompt
        assert "non-empty completed_steps" in prompt
        assert "Do not reopen the investigation" in prompt
        assert "Actively attempt to falsify" not in prompt
        assert "not a chronological list of reads" in prompt
        assert "decisive evidence references" in prompt
        listed = prompt.split("Required keys: ", 1)[1].split(".", 1)[0].split(", ")
        assert {"working_summary", "completed_steps"} <= set(listed)
    assert json.loads(gateway.requests[0].messages)[0] == json.loads(gateway.requests[1].messages)[0]
    assert set(gateway.requests[0].response_schema["required"]) >= {
        "unresolved", "working_summary", "completed_steps",
    }
    compact_properties = gateway.requests[0].response_schema["properties"]
    assert compact_properties["working_summary"]["minLength"] == 1
    assert compact_properties["completed_steps"]["minItems"] == 1
    assert result.degraded is False
    assert result.checkpoint.working_summary.startswith("The prior epoch")
    assert result.checkpoint.completed_steps == (
        "Read old.py and confirmed the reachable branch.",
    )
    assert any(
        event.get("epoch_continuation")
        for event in session.conversation.events
    )
    continuation = next(
        event["content"] for event in session.conversation.events
        if event.get("epoch_continuation")
    )
    assert "Tool access is re-enabled for exploration." in continuation
    assert "controller-selected gaps" in continuation
    assert "Then stop issuing tools" in continuation
    assert "first investigate" in continuation
    assert "First record the selected outcome" not in continuation
    continuation_payload = json.loads(continuation.split("catalogued IDs:\n", 1)[1])
    checkpoint_memory = continuation_payload["cumulative_checkpoint"]
    assert "coverage" not in checkpoint_memory
    assert "evidence_metadata" not in checkpoint_memory
    assert "obligation_statuses" not in checkpoint_memory
    assert checkpoint_memory["candidate_statuses"] == {}


def test_context_pressure_checkpoint_compacts_and_resumes_same_specialist():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["old.py"], unresolved=["OB-tests"],
            proposed_next_actions=["Inspect the remaining behavioral test."],
        ),
        checkpoint_response(inspected=["old.py"], unresolved=[]),
    ])
    session = make_session(
        gateway, max_context_tokens=100_000, max_tokens=1_024,
        model_turns=8, tool_calls=8,
    )
    pressure_checks = iter((True, False, False))
    session._checkpoint_pressure_due = lambda **kwargs: next(pressure_checks, False)

    result = session.explore()

    assert result.degraded is False
    assert result.state.value == "checkpoint"
    assert [request.tools_enabled for request in gateway.requests] == [False, True]
    assert gateway.requests[1].messages_contain(
        "Tool access is re-enabled for exploration."
    )


def test_checkpoint_wrapper_is_accepted_without_repair():
    nested = json.loads(checkpoint_response(
        inspected=["a.py"], unresolved=["OB-tests"],
    ).text)
    gateway = ScriptedGateway([
        invalid_response(json.dumps({"checkpoint": nested})),
    ])
    session = make_session(gateway)

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert len(gateway.requests) == 1
    assert "OB-tests" in result.checkpoint.unknowns


def test_no_tools_checkpoint_reports_model_emitted_tool_call():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway)

    result = session.request_checkpoint("context-pressure")

    assert [request.tools_enabled for request in gateway.requests] == [False, False]
    assert "tool calls returned while checkpoint tools were disabled" in (
        result.finalization_diagnostics[-1]["initial_error"]
    )


def test_checkpoint_projection_degradation_survives_finalization():
    gateway = ScriptedGateway([
        invalid_response("not-json"),
        invalid_response("still-not-json"),
    ])
    session = make_session(gateway)

    checkpoint = session.request_checkpoint("context-pressure")
    finalized = session.finalize()

    assert checkpoint.degraded is True
    assert finalized.degraded is True


def test_late_invalid_checkpoint_retains_prior_valid_state_without_degradation():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            working_summary="Validated review state.",
        ),
        invalid_response("plain-text conclusion"),
        invalid_response("still-malformed"),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    first = session.request_checkpoint("controller-request", disposition="pause")
    prior_checkpoint = first.checkpoint

    result = session.request_checkpoint(
        "no-progress-guard", disposition="compact_resume",
    )

    assert result.state.value == "checkpoint"
    assert result.checkpoint == prior_checkpoint
    assert result.degraded is False
    assert session.finalize().degraded is False
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["initial_parse"] == "invalid"
    assert diagnostic["repair_parse"] == "invalid"
    assert diagnostic["retained_prior_checkpoint"] is True
    assert diagnostic["disposition"] == "pause"


def test_late_unavailable_checkpoint_retains_prior_valid_state_without_degradation():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            working_summary="Validated review state.",
        ),
        TimeoutError("checkpoint request timed out"),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    prior_checkpoint = session.request_checkpoint(
        "controller-request", disposition="pause",
    ).checkpoint

    result = session.request_checkpoint(
        "no-progress-guard", disposition="compact_resume",
    )

    assert result.checkpoint == prior_checkpoint
    assert result.degraded is False
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["initial_parse"] == "unavailable"
    assert diagnostic["retained_prior_checkpoint"] is True
    assert diagnostic["disposition"] == "pause"


def test_recovery_span_does_not_make_initial_invalid_checkpoint_valid():
    session = make_session(ScriptedGateway([
        invalid_response("plain-text conclusion"),
        invalid_response("still-malformed"),
    ]), max_context_tokens=100_000)
    session.recover("context-pressure")

    result = session.request_checkpoint("controller-request")

    assert result.degraded is True
    assert result.finalization_diagnostics[-1]["fallback_projection"] is True
    assert result.finalization_diagnostics[-1].get(
        "retained_prior_checkpoint", False,
    ) is False


def test_late_failure_retains_actual_valid_checkpoint_not_newer_projection():
    lost_candidate = json.dumps({
        "new_candidates": [{
            "candidate_id": "lost-candidate",
            "claim": "A candidate-shaped response that was never admitted.",
        }],
    })
    session = make_session(ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            working_summary="Validated review state.",
        ),
        invalid_response(lost_candidate),
        invalid_response("still-malformed"),
        invalid_response("plain-text conclusion"),
        invalid_response("still-malformed"),
    ]), max_context_tokens=100_000)
    valid_checkpoint = session.request_checkpoint("controller-request").checkpoint
    projected = session.request_checkpoint("controller-request")
    assert projected.degraded is True
    assert projected.checkpoint != valid_checkpoint
    session._rejected_candidate_ids.add("lost-candidate")

    result = session.request_checkpoint("controller-request")

    assert result.degraded is False
    assert result.checkpoint == valid_checkpoint
    assert result.finalization_diagnostics[-1]["retained_prior_checkpoint"] is True


def test_initial_compact_resume_without_working_memory_never_compacts():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["old.py"], unresolved=["OB-tests"],
            working_summary="", completed_steps=[],
        ),
        checkpoint_response(
            inspected=["old.py"], unresolved=["OB-tests"],
            working_summary="", completed_steps=[],
        ),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    seed_successful_tool_exchange(
        session,
        call_id="missing-working-memory",
        path="old.py",
        content="irreplaceable evidence before invalid checkpoint",
        reasoning="irreplaceable working conclusion before invalid checkpoint",
    )

    result = session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert len(gateway.requests) == 2
    assert result.degraded is True
    assert "irreplaceable evidence before invalid checkpoint" in transcript
    assert "irreplaceable working conclusion before invalid checkpoint" in transcript
    assert session._checkpoint_spans == []
    assert not any(
        event.get("epoch_continuation")
        for event in session.conversation.events
    )


def test_sparse_pause_checkpoint_cannot_be_reused_for_destructive_compaction():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["0.py", "1.py", "2.py"],
            unresolved=["OB-tests"],
            working_summary="",
            completed_steps=[],
        ),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    for index in range(3):
        seed_successful_tool_exchange(
            session,
            call_id=f"sparse-pause-{index}",
            path=f"{index}.py",
            content=f"full sparse-pause evidence {index}",
            reasoning=f"unexternalized sparse-pause reasoning {index}",
        )
    paused = session.explore()
    before = json.loads(json.dumps(session.conversation.events))

    stats = session._compact_validated_epoch()

    assert paused.degraded is False
    assert stats.removed_reasoning == 0
    assert stats.replaced_results == 0
    assert session.conversation.events == before
    assert session._checkpoint_spans[-1].compacted is False
    assert paused.finalization_diagnostics[-1]["reason"] == "normal-completion"
    assert paused.finalization_diagnostics[-1]["compaction_level"] == "none"


def test_pause_checkpoint_retains_full_epoch_after_validation():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=["old.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    record = seed_successful_tool_exchange(
        session,
        call_id="call-old",
        path="old.py",
        content="full prior evidence",
    )

    result = session.request_checkpoint("normal-completion", disposition="pause")

    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert result.degraded is False
    assert "private analysis" in transcript
    assert "full prior evidence" in transcript
    assert '"status": "compacted"' not in transcript
    assert record.id not in session._compacted_evidence
    assert len(session._checkpoint_spans) == 1


def test_epoch_compaction_runs_only_after_compact_resume_checkpoint_validates():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=["0.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    records = [
        seed_successful_tool_exchange(
            session,
            call_id=f"call-{index}",
            path=f"{index}.py",
            content=f"complete evidence {index}",
            reasoning=f"private analysis {index}",
        )
        for index in range(4)
    ]

    session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    request_messages = gateway.requests[0].messages
    assert "private analysis 0" in request_messages
    assert "complete evidence 0" in request_messages
    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert "private analysis 0" not in transcript
    assert "complete evidence 0" not in transcript
    assert "complete evidence 2" in transcript
    assert "complete evidence 3" in transcript
    assert records[0].id in session._compacted_evidence
    assert records[1].id in session._compacted_evidence
    assert records[2].id not in session._compacted_evidence
    assert records[3].id not in session._compacted_evidence
    continuation = [
        event for event in session.conversation.events
        if event.get("epoch_continuation")
    ]
    assert len(continuation) == 1
    assert records[0].id in continuation[0]["content"]
    assert '"proposed_next_actions"' not in continuation[0]["content"]


def test_later_controller_feedback_does_not_repeat_legacy_checkpoint_actions():
    session = make_session(ScriptedGateway([]))
    session.latest_checkpoint = replace(
        session.latest_checkpoint,
        proposed_next_actions=("Read an unrelated historical file.",),
    )

    session.apply_coverage_feedback(("OB-tests",))

    message = session.conversation.events[-1]["content"]
    assert "proposed_next_actions" not in message
    assert "Read an unrelated historical file." not in message


def test_checkpoint_output_uses_spare_context_and_reserves_repair():
    session = make_session(EstimatingGateway([], rendered_bytes=3000), max_context_tokens=75000)
    session.max_tokens = 8192
    first, repair = session._checkpoint_output_allowances({})
    assert (first, repair) == (16384, 8192)
    session.max_context_tokens = 10000
    first, repair = session._checkpoint_output_allowances({})
    assert 0 < repair <= 8192
    assert first in (2 * repair, 2 * repair + 1)
    assert first + repair < 9000


def test_checkpoint_preserves_narrative_limits_through_projection_and_finalization():
    response = checkpoint_response(inspected=[], unresolved=[])
    payload = json.loads(response.content or response.text)
    payload["unknowns"] = ["External XML schema could not be verified.", "O1"]
    session = make_session(ScriptedGateway([invalid_response(json.dumps(payload))]))
    result = session.request_checkpoint("controller-request")
    assert "External XML schema could not be verified." in result.checkpoint.unknowns
    assert "O1" not in result.checkpoint.unknowns
    for obligation_id in ("OB-code", "OB-tests"):
        session.coverage.attach_evidence(obligation_id, "retained-evidence")
    session.latest_checkpoint = session._project_checkpoint(())
    assert session.latest_checkpoint.unknowns == ("External XML schema could not be verified.",)
    assert session.finalize().report["unknowns"] == ["External XML schema could not be verified."]


@pytest.mark.parametrize("status,expected", [("rejected", "rejected"), ("error", "errors")])
def test_tool_activity_distinguishes_rejections_from_execution_errors(status, expected):
    session = make_session(ScriptedGateway([]))
    session._tool_activity_call_names["denial"] = "web_fetch"
    session._add_tool_result("denial", {"status": status, "error": "denied"}, is_error=True)
    stats = session._tool_activity_snapshot()[0]
    assert stats[expected] == 1
    assert stats["calls"] == 1


def test_line_range_survives_session_envelope_clipping():
    from pr_reviewer.conversation import Conversation
    conversation = Conversation(system="test")
    conversation.add_tool_result("read", {
        "content": ("abcd" * 1000 + "\n") * 3,
        "range": {"offset": 1, "lines": 3, "next_offset": None, "has_more": False},
    })
    delivered = json.loads(conversation.events[-1]["content"])
    assert delivered["content"] == "abcd" * 1000 + "\n"
    assert delivered["range"]["lines"] == 1
    assert delivered["range"]["next_offset"] == 2


def test_batched_line_ranges_survive_session_envelope_clipping():
    conversation = Conversation(system="test")
    conversation.add_tool_result("read", {"evidence_slices": [
        {"path": path, "content": ("abcd" * 500 + "\n") * 3,
         "range": {"offset": 10, "lines": 3, "next_offset": None, "has_more": False}}
        for path in ("a.py", "b.py")
    ]})
    delivered = json.loads(conversation.events[-1]["content"])
    for item in delivered["evidence_slices"]:
        count = item["range"]["lines"]
        assert item["content"] == ("abcd" * 500 + "\n") * count
        assert item["range"]["next_offset"] == 10 + count


def test_checkpoint_pressure_reserves_next_exploration_response():
    session = make_session(
        EstimatingGateway([], rendered_bytes=59_213 * 3),
        max_context_tokens=75_000, max_tokens=8192, recovery_max_tokens=2048,
    )
    assert session._checkpoint_pressure_due() is True
    assert session._checkpoint_pressure_due(reserve_response=False) is False


def test_checkpoint_pressure_accounts_for_cache_preserving_format():
    class SizedGateway(ScriptedGateway):
        def rendered_request_bytes(self, request):
            return 59_213 * 3 if request.thinking_budget_tokens is not None else 30_000 * 3

    session = make_session(
        SizedGateway([]), max_context_tokens=75_000,
        max_tokens=8192, recovery_max_tokens=2048,
    )
    assert session._checkpoint_pressure_due() is False
    session.checkpoint_reasoning_budget_tokens = 256
    assert session._checkpoint_pressure_due() is True


@pytest.mark.parametrize("strict_input,repair_limit", [(64_491, 8192), (73_500, 1244)])
def test_checkpoint_repair_reclaims_space_from_strict_request_format(strict_input, repair_limit):
    class SizedGateway(ScriptedGateway):
        def rendered_request_bytes(self, request):
            return 70_650 * 3 if request.thinking_budget_tokens is not None else strict_input * 3

    gateway = SizedGateway([
        replace(invalid_response('{"working_summary":"unfinished'), usage={}),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(
        gateway, max_context_tokens=75_000, max_tokens=8192, recovery_max_tokens=2048,
    )
    session.checkpoint_reasoning_budget_tokens = 256
    result = session.request_checkpoint("context-pressure", disposition="compact_resume")

    assert not result.degraded
    assert gateway.requests[0].thinking_budget_tokens == 256
    assert gateway.requests[1].thinking_budget_tokens is None
    assert gateway.requests[1].max_tokens == repair_limit
    assert strict_input + gateway.requests[1].max_tokens + 256 <= 75_000


def test_checkpoint_diagnostic_projects_admission_and_regular_compaction_counts():
    gateway = EstimatingGateway(
        [
            checkpoint_response(inspected=[], unresolved=["OB-tests"]),
            checkpoint_response(inspected=[], unresolved=["OB-tests"]),
        ],
        rendered_bytes=24_000,
        usages=(
            {"prompt_tokens": 9_000, "completion_tokens": 200},
            {"prompt_tokens": 8_500, "completion_tokens": 180},
        ),
    )
    session = make_session(gateway, max_context_tokens=100_000)
    seed_successful_tool_exchange(
        session,
        call_id="diagnostic-prior-epoch",
        path="prior.py",
        content="prior diagnostic evidence",
        reasoning="prior private diagnostic reasoning",
    )
    session.request_checkpoint("controller-request", disposition="pause")
    for index in range(4):
        seed_successful_tool_exchange(
            session,
            call_id=f"diagnostic-{index}",
            path=f"{index}.py",
            content=f"diagnostic evidence {index}",
            reasoning=f"private diagnostic reasoning {index}",
        )

    result = session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )
    diagnostic = result.finalization_diagnostics[-1]

    assert diagnostic["reason"] == "context-pressure"
    assert diagnostic["disposition"] == "compact_resume"
    assert diagnostic["estimated_input_tokens"] >= 9_000
    assert diagnostic["provider_calibrated_input_tokens"] >= 9_000
    assert diagnostic["response_reserve_tokens"] == session.max_tokens * 2
    assert diagnostic["repair_response_reserve_tokens"] == session.checkpoint_max_tokens
    assert diagnostic["admission_source"] == "provider-usage-delta"
    assert diagnostic["compaction_level"] == "regular"
    assert diagnostic["compaction_input_tokens_before"] > 0
    assert diagnostic["compaction_input_tokens_after"] > 0
    assert diagnostic["removed_reasoning_messages"] == 5
    assert diagnostic["placeholder_replaced_results"] == 2
    assert diagnostic["removed_old_exchanges"] >= 1
    assert diagnostic["retained_full_results"] == 2
    assert diagnostic["emergency_outcome"] == "not_attempted"
    serialized = json.dumps(diagnostic, sort_keys=True)
    assert "private diagnostic reasoning" not in serialized
    assert "diagnostic evidence" not in serialized


def test_direct_completion_diagnostic_owns_later_pressure_compaction():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=[],
            unresolved=["OB-tests"],
            working_summary="The initial controller checkpoint is complete.",
            completed_steps=["Recorded the initial controller boundary."],
        ),
        checkpoint_response(
            inspected=["0.py", "1.py", "2.py", "3.py"],
            unresolved=["OB-tests"],
            working_summary="The direct model completion retained the new epoch.",
            completed_steps=["Read four implementation paths and compared them."],
        ),
        checkpoint_response(
            inspected=["0.py", "1.py", "2.py", "3.py"],
            unresolved=["OB-tests"],
            working_summary="The resumed model completion retained the compacted epoch.",
            completed_steps=["Resumed from the compacted checkpoint boundary."],
        ),
    ])
    session = make_session(
        gateway, max_context_tokens=100_000, model_turns=8, tool_calls=8,
    )
    session.request_checkpoint("controller-request", disposition="pause")
    for index in range(4):
        seed_successful_tool_exchange(
            session,
            call_id=f"direct-diagnostic-{index}",
            path=f"{index}.py",
            content="large direct-completion evidence " + (str(index) * 2_000),
            reasoning=f"large direct-completion reasoning {index} " + ("r" * 2_000),
        )

    first_completion = session.explore()

    assert [item["reason"] for item in first_completion.finalization_diagnostics] == [
        "controller-request", "normal-completion",
    ]
    assert first_completion.finalization_diagnostics[0]["compaction_level"] == "none"
    assert first_completion.finalization_diagnostics[1]["disposition"] == "pause"

    # Leave space for the next response AND another checkpoint after compaction.
    session.max_context_tokens = 12_000
    resumed = session.explore()
    diagnostics = resumed.finalization_diagnostics

    assert [item["reason"] for item in diagnostics] == [
        "controller-request", "normal-completion", "normal-completion",
    ]
    assert diagnostics[0]["compaction_level"] == "none"
    assert diagnostics[1]["disposition"] == "pause"
    assert diagnostics[1]["compaction_level"] == "regular"
    assert diagnostics[1]["compaction_input_tokens_before"] > 0
    assert diagnostics[1]["compaction_input_tokens_after"] > 0
    assert diagnostics[2]["disposition"] == "pause"
    assert diagnostics[2]["compaction_level"] == "none"


def test_checkpoint_diagnostic_admission_keeps_initial_and_repair_reserves():
    gateway = EstimatingGateway(
        [
            invalid_response("invalid initial checkpoint"),
            checkpoint_response(inspected=[], unresolved=["OB-tests"]),
        ],
        rendered_bytes=12_000,
    )
    session = make_session(gateway, max_context_tokens=100_000)

    result = session.request_checkpoint("controller-request")
    diagnostic = result.finalization_diagnostics[-1]

    assert diagnostic["repair_attempted"] is True
    assert diagnostic["response_reserve_tokens"] == session.max_tokens * 2
    assert diagnostic["repair_response_reserve_tokens"] == session.checkpoint_max_tokens
    assert [request.max_tokens for request in gateway.requests] == [2048, 1024]


@pytest.mark.parametrize("finish_reason", ["length", "max_tokens", "max_output_tokens", "incomplete"])
def test_interrupted_reasoning_continues_without_new_user_instruction(finish_reason):
    gateway = ScriptedGateway([
        replace(reasoning_only_response("Still tracing the caller."), finish_reason=finish_reason),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, model_turns=8)
    session.explore()
    first = json.loads(gateway.requests[0].messages)
    second = json.loads(gateway.requests[1].messages)
    assert [m for m in second if m["role"] == "user"] == [m for m in first if m["role"] == "user"]
    assert "Still tracing the caller." in gateway.requests[1].messages
    assert gateway.requests[1].tools_enabled


@pytest.mark.parametrize("reason", ["repeated-block", "repeated-paragraph", "repeated-textual-tool-marker"])
def test_repetition_watchdog_requests_checkpoint_instead_of_reasoning_continuation(reason):
    gateway = ScriptedGateway([
        replace(
            reasoning_only_response("Repeated investigation deliberation."),
            finish_reason="incomplete", stream_watchdog_triggered=True,
            stream_watchdog_reason=reason,
        ),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway)
    evidence = seed_successful_tool_exchange(
        session, call_id="accepted", path="a.py", content="accepted source",
    )
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    result = session.explore()

    assert not result.degraded
    assert result.state.value == "checkpoint"
    assert len(gateway.requests) == 2
    assert not gateway.requests[1].tools_enabled
    assert f"stream-watchdog-{reason}" in gateway.requests[1].messages
    assert session.evidence_store.snapshot().get(evidence.id) is not None
    assert attempts.close_since(0)[0].stream_watchdog_reason == reason


@pytest.mark.parametrize("repeat_error", [False, True])
def test_rejected_reasoning_prefill_gets_one_user_continuation(repeat_error):
    error = ModelRequestError(
        "provider rejected request", status=500,
        body="Assistant response prefill is incompatible with enable_thinking.",
    )
    gateway = ScriptedGateway([
        replace(reasoning_only_response("Still tracing the caller."), finish_reason="incomplete"),
        error,
        error if repeat_error else checkpoint_response(
            inspected=[], unresolved=["OB-code", "OB-tests"],
        ),
    ])
    session = make_session(gateway, model_turns=8)
    session.apply_coverage_feedback(["OB-code"])
    if repeat_error:
        with pytest.raises(ModelRequestError):
            session.explore()
    else:
        session.explore()
    assert len(gateway.requests) == 3
    messages = json.loads(gateway.requests[2].messages)
    assert messages[-1]["role"] == "user"
    assert "tools remain enabled" in messages[-1]["content"]
    assert "controller-selected" in messages[-1]["content"]
    assert "O1" in messages[-1]["content"]
    assert "Then stop issuing tools" in messages[-1]["content"]
    assert "Still tracing the caller." in gateway.requests[2].messages
    assert gateway.requests[2].tools_enabled
    assert session.budget.remaining_model_turns() == 5


def test_prefill_rejection_handles_partial_text_and_remembers_provider_limit():
    error = ModelRequestError(
        "provider rejected request", status=500,
        body="Assistant response prefill is incompatible with enable_thinking.",
    )
    gateway = ScriptedGateway([
        error,
        tool_call_response("read_file", {"path": "a.py"}),
        replace(reasoning_only_response("Checking the test."), finish_reason="incomplete"),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, model_turns=12)
    session.conversation.add_assistant_turn(
        reasoning="Still tracing the caller.", content="The caller", calls=(),
    )
    session.explore()
    assert json.loads(gateway.requests[1].messages)[-1]["role"] == "user"
    # Once unsupported, subsequent interrupted turns must not retry a prefill.
    assert json.loads(gateway.requests[3].messages)[-1]["role"] == "user"
    assert "Checking the test." in gateway.requests[3].messages


@pytest.mark.parametrize(("effort", "expected_role"), [("xhigh", "user"), ("off", "assistant")])
def test_configured_thinking_exploration_starts_fresh_assistant_turn(tmp_path, effort, expected_role):
    from pr_reviewer.specialist_runtime import cli

    config = cli.CliConfig.from_env({
        "AI_BASE_URL": "http://model/v1", "AI_MODEL": "qwen4",
        "AI_REASONING_EFFORT": effort, "AI_NO_REASONING_EFFORT": "off",
    }, workspace=tmp_path)
    gateway = cli.build_controller(config).change_summarizer.gateway
    wire = []

    def transport(_url, _api_format, payload, _key, _timeout, **_kwargs):
        wire.append(payload)
        done = checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])
        message = {"reasoning_content": "Still tracing the caller."} if len(wire) == 1 else {"content": done.text}
        return {"choices": [{"message": message, "finish_reason": "length" if len(wire) == 1 else "stop"}]}

    gateway.transport = transport
    session = make_session(gateway, tool_schemas=[{"name": "read_file", "parameters": {"type": "object"}}])
    assert not session.explore().degraded
    assert len(wire) == 2
    assert all(payload["reasoning_effort"] == effort for payload in wire)
    assert all(payload["tools"] for payload in wire)
    assert wire[1]["messages"][-1]["role"] == expected_role
    assert "Still tracing the caller." in json.dumps(wire[1]["messages"])


def test_failed_compaction_does_not_repeat_checkpoint_on_resume():
    gateway = ScriptedGateway([invalid_response("invalid")] * 6)
    session = make_session(gateway, model_turns=12)
    first = session.request_checkpoint("context-pressure", disposition="compact_resume")
    assert first.degraded
    calls = len(gateway.requests)
    resumed = session.explore()
    assert resumed.degraded
    assert len(gateway.requests) == calls
    assert session.continuation_blocked
    gateway.responses[:] = [checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])]
    recovered = session.request_checkpoint("recovery", disposition="compact_resume")
    assert not recovered.degraded
    assert not session.continuation_blocked
    session.max_context_tokens = 100
    assert session.explore().degraded
    assert session.continuation_blocked


def test_checkpoint_candidate_without_id_is_retained_and_compacted():
    draft = json.loads(candidate_checkpoint_response(("draft",)).text)
    del draft["new_candidates"][0]["candidate_id"]
    gateway = ScriptedGateway([invalid_response(json.dumps(draft))])
    session = make_session(gateway, model_turns=8)
    session.conversation.add_assistant_turn(calls=[{
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    }])
    session._execute_calls(({
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    },))
    result = session.request_checkpoint("context-pressure", disposition="compact_resume")
    assert not result.degraded
    assert len(session.candidate_findings) == 1
    assert len(gateway.requests) == 1
    assert result.finalization_diagnostics[-1]["compaction_level"] == "regular"


def test_idless_candidate_survives_whole_checkpoint_repair():
    draft = json.loads(candidate_checkpoint_response(("draft",)).text)
    del draft["new_candidates"][0]["candidate_id"]
    del draft["new_candidates"][0]["severity"]
    draft["obligation_updates"] = []
    draft["unresolved"] = []
    repaired = json.loads(candidate_checkpoint_response(("repaired",)).text)
    del repaired["new_candidates"][0]["candidate_id"]
    repaired["new_candidates"][0]["category"] = "correctness"
    gateway = ScriptedGateway([
        invalid_response(json.dumps(draft)), invalid_response(json.dumps(repaired)),
    ])
    session = make_session(gateway, model_turns=8)
    session._execute_calls(({
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    },))
    result = session.request_checkpoint("context-pressure", disposition="compact_resume")
    assert not result.degraded
    assert len(session.candidate_findings) == 1
    assert len(gateway.requests) == 2


@pytest.mark.parametrize("missing_field", ["working_summary", "unresolved"])
def test_valid_candidate_retained_even_when_checkpoint_memory_is_invalid(missing_field):
    draft = json.loads(candidate_checkpoint_response(("draft",)).text)
    draft.pop(missing_field)
    session = make_session(ScriptedGateway([]))
    session._execute_calls(({
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    },))
    assert session._checkpoint_from_text(json.dumps(draft), require_working_memory=True) is None
    assert [candidate.candidate_id for candidate in session.candidate_findings] == ["draft"]
    assert not session.latest_checkpoint.candidate_finding_ids


def test_rejected_idless_candidate_is_accounted_for_after_focused_repair():
    repaired = json.loads(candidate_checkpoint_response(("N1",)).text)
    draft = json.loads(json.dumps(repaired))
    del draft["new_candidates"][0]["candidate_id"]
    del draft["new_candidates"][0]["severity"]
    gateway = ScriptedGateway([
        invalid_response(json.dumps(draft)),
        invalid_response(json.dumps({
            "unresolved": [], "obligation_updates": [], "candidate_updates": [],
            "new_candidates": repaired["new_candidates"],
        })),
    ])
    session = make_session(gateway, model_turns=8)
    session._execute_calls(({
        "id": "read", "name": "read_file", "arguments": '{"path":"a.py"}',
    },))
    result = session.request_checkpoint("context-pressure", disposition="compact_resume")
    assert not result.degraded
    assert result.checkpoint.candidate_finding_ids == ("N1",)
    assert len(gateway.requests) == 2


@pytest.mark.parametrize("failure", ["invalid", "tools", "provider", "reasoning"])
def test_budgeted_checkpoint_falls_back_without_executing_tools(failure):
    failed = {
        "invalid": invalid_response("not JSON"),
        "tools": tool_call_response("read_file", {"path": "a.py"}),
        "provider": ModelRequestError("unknown thinking_budget_tokens", status=400),
        "reasoning": replace(reasoning_only_response("Still thinking"), finish_reason="length"),
    }[failure]
    gateway = ScriptedGateway([
        failed, checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.checkpoint_reasoning_budget_tokens = 256
    executed = []
    session.execute_tool = lambda *args: executed.append(args)
    result = session.request_checkpoint("controller-request")
    assert not result.degraded
    assert executed == []
    assert [r.thinking_budget_tokens for r in gateway.requests] == [256, None]
    assert all(not r.tools_enabled for r in gateway.requests)
    assert all('"tool_calls"' not in r.messages for r in gateway.requests)


@pytest.mark.parametrize("optimized_bytes,uses_budget", [(24_000, True), (300_000, False)])
def test_budgeted_checkpoint_accounts_for_retained_tool_size(optimized_bytes, uses_budget):
    class SizedGateway(ScriptedGateway):
        def rendered_request_bytes(self, request):
            return optimized_bytes if request.thinking_budget_tokens is not None else 12_000

    gateway = SizedGateway([checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"])])
    session = make_session(gateway, max_tokens=8192, max_context_tokens=20_000)
    session.checkpoint_reasoning_budget_tokens = 256
    result = session.request_checkpoint("controller-request")
    assert not result.degraded
    assert (gateway.requests[0].thinking_budget_tokens is not None) == uses_budget
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["checkpoint_mode_reason"] == ("enabled" if uses_budget else "context-reserve")
    if uses_budget:
        assert gateway.requests[0].max_tokens < 8192
        assert diagnostic["admission_tokens"] + diagnostic["repair_response_reserve_tokens"] <= 20_000


def test_repeated_incomplete_reasoning_falls_back_to_checkpoint():
    interrupted = replace(reasoning_only_response("Still investigating."), finish_reason="incomplete")
    gateway = ScriptedGateway([
        interrupted, interrupted,
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, model_turns=8)
    session.explore()
    assert len(gateway.requests) == 3
    assert [r.tools_enabled for r in gateway.requests] == [True, True, False]
    assert "Checkpoint requested" in gateway.requests[2].messages


def test_reasoning_only_checkpoint_retries_without_retaining_failed_response():
    long_reasoning = "I should emit the checkpoint next. " * 1_100
    gateway = EstimatingGateway(
        [
            replace(
                reasoning_only_response(long_reasoning),
                usage={"prompt_tokens": 57_595, "completion_tokens": 8_192},
            ),
            checkpoint_response(inspected=[], unresolved=["OB-tests"]),
        ],
        rendered_bytes=12_000,
    )
    session = make_session(
        gateway,
        max_tokens=8_192,
        max_context_tokens=75_000,
        model_turns=4,
    )

    result = session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    assert result.degraded is False
    assert len(gateway.requests) == 2
    assert long_reasoning not in gateway.requests[1].messages
    assert "Keep internal reasoning brief" in gateway.requests[1].messages
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["repair_attempted"] is True
    assert diagnostic["repair_parse"] == "valid"


def test_epoch_compaction_rejects_invalid_checkpoint_and_failed_repair():
    gateway = ScriptedGateway([
        invalid_response("invalid checkpoint"),
        invalid_response("invalid repair"),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    seed_successful_tool_exchange(
        session,
        call_id="call-old",
        path="old.py",
        content="irreplaceable full evidence",
    )
    epoch_before = json.loads(json.dumps(session.conversation.events))

    result = session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    assert result.degraded is True
    assert session.conversation.events[:len(epoch_before)] == epoch_before
    assert "irreplaceable full evidence" in json.dumps(session.conversation.events)
    assert session._checkpoint_spans == []
    assert not any(
        event.get("epoch_continuation")
        for event in session.conversation.events
    )


def test_resumed_safe_pause_checkpoint_keeps_full_prior_epoch():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=["old.py"], unresolved=["OB-tests"]),
        checkpoint_response(inspected=["old.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    seed_successful_tool_exchange(
        session,
        call_id="call-old",
        path="old.py",
        content="full paused evidence",
    )
    session.request_checkpoint("controller-request", disposition="pause")

    session.explore()

    assert len(gateway.requests) == 2
    assert gateway.requests[1].tools_enabled is True
    assert "full paused evidence" in json.dumps(session.conversation.events)
    assert not any(
        event.get("epoch_continuation")
        for event in session.conversation.events
    )


def test_resumed_pressure_pause_checkpoint_compacts_existing_boundary():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=["0.py"], unresolved=["OB-tests"]),
        checkpoint_response(inspected=["0.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    for index in range(4):
        seed_successful_tool_exchange(
            session,
            call_id=f"call-{index}",
            path=f"{index}.py",
            content="large paused evidence " + (str(index) * 2_000),
            reasoning=f"large private analysis {index} " + ("r" * 2_000),
        )
    session.request_checkpoint("controller-request", disposition="pause")
    request_count = len(gateway.requests)
    session.max_context_tokens = 9_000

    session.explore()

    assert len(gateway.requests) == request_count + 1
    assert gateway.requests[-1].tools_enabled is True
    assert any(
        event.get("epoch_continuation")
        for event in session.conversation.events
    )
    assert len(session._checkpoint_spans) >= 1


def test_resumed_compacted_checkpoint_does_not_bypass_unrelieved_repair_reserve():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )
    assert session._checkpoint_spans[-1].compacted is True
    request_count = len(gateway.requests)
    continuation = session._estimate_admission(
        tools_enabled=True,
        max_tokens=session.max_tokens,
    )
    session.max_context_tokens = continuation.admission_tokens + 1
    assert continuation.admission_tokens < session.max_context_tokens
    assert session._checkpoint_pressure_due() is True

    result = session.explore()

    assert len(gateway.requests) == request_count
    assert result.state.value == "checkpoint"
    assert result.degraded is True
    assert session._checkpoint_pressure_due() is True


def test_epoch_compaction_rolls_checkpoint_memory_without_accumulating_old_todos():
    gateway = ScriptedGateway([
        invalid_response("first checkpoint failed attempt"),
        checkpoint_response(
            inspected=["first.py"],
            unresolved=["OB-tests"],
            working_summary="first cumulative checkpoint",
            proposed_next_actions=["obsolete first private todo"],
        ),
        invalid_response("second checkpoint failed attempt"),
        checkpoint_response(
            inspected=["second.py"],
            unresolved=["OB-tests"],
            working_summary="second cumulative checkpoint",
            completed_steps=["First and second grouped checks completed"],
            proposed_next_actions=["obsolete second private todo"],
        ),
        checkpoint_response(
            inspected=["third.py"], unresolved=["OB-tests"],
            working_summary="third cumulative checkpoint",
            proposed_next_actions=["current private todo"],
        ),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.conversation.add_user("discardable epoch-zero note")
    removed_record = seed_successful_tool_exchange(
        session,
        call_id="call-epoch-zero",
        path="epoch-zero.py",
        content="evidence removed with the oldest epoch",
    )
    session.request_checkpoint("first-boundary", disposition="pause")
    session.conversation.add_user("previous epoch investigation")
    seed_successful_tool_exchange(
        session,
        call_id="call-between",
        path="between.py",
        content="previous epoch full evidence",
    )

    session.request_checkpoint("second-boundary", disposition="compact_resume")

    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert "discardable epoch-zero note" not in transcript
    assert "Immutable specialist assignment" in transcript
    assert "Checkpoint reason: first-boundary." not in transcript
    assert "first cumulative checkpoint" in transcript
    assert "first checkpoint failed attempt" not in transcript
    assert "second checkpoint failed attempt" in transcript
    assert "obsolete first private todo" not in transcript
    assert "Checkpoint reason: second-boundary." in transcript
    assert "second cumulative checkpoint" in transcript
    assert removed_record.id in session._compacted_evidence
    assert session.conversation.open_tool_call_ids() == set()
    assert len(session._checkpoint_spans) == 1
    for span in session._checkpoint_spans:
        protected = session.conversation.events[
            span.request_start:span.response_end
        ]
        assert protected[0]["kind"] == "user"
        assert protected[-1]["kind"] == "assistant_turn_boundary"
    session.conversation.add_user("latest epoch investigation")
    latest_record = seed_successful_tool_exchange(session, call_id="call-latest", path="latest.py", content="latest evidence")
    raw = json.loads(gateway.responses[0].text)
    raw["evidence_ids"] = [latest_record.id]
    gateway.responses[0] = invalid_response(json.dumps(raw))
    session.request_checkpoint("third-boundary", disposition="compact_resume")
    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert "first cumulative checkpoint" not in transcript
    assert "second checkpoint failed attempt" not in transcript
    assert "Checkpoint reason: second-boundary." not in transcript
    assert "previous epoch investigation" not in transcript
    assert "obsolete second private todo" not in transcript
    assert "second cumulative checkpoint" in transcript
    assert "First and second grouped checks completed" in transcript
    assert "latest epoch investigation" in transcript
    assert "current private todo" in transcript
    assert sum(bool(event.get("historical_checkpoint")) for event in session.conversation.events) == 1
    assert sum(bool(event.get("epoch_continuation")) for event in session.conversation.events) == 1
    assert len(session._checkpoint_spans) == 1
    assert session.conversation.open_tool_call_ids() == set()


@pytest.mark.parametrize("broken_kind", ("orphan_result", "missing_result"))
def test_epoch_compaction_rejects_invalid_tool_pairing_without_partial_mutation(broken_kind):
    session = make_session(ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ]), max_context_tokens=100_000)
    if broken_kind == "orphan_result":
        session.conversation.add_tool_result("unknown-call", "unmatched result")
    else:
        session.conversation.add_assistant_turn(calls=[{
            "id": "missing-result", "name": "read_file", "arguments": '{"path":"a.py"}',
        }])
    # Establish a valid checkpoint without triggering compaction or repairing the deliberately bad history.
    session.request_checkpoint("controller-request", disposition="pause")
    events = list(session.conversation.events)
    spans = list(session._checkpoint_spans)
    catalogue = dict(session._compacted_evidence)
    session._compact_validated_epoch()
    assert session.conversation.events == events
    assert session._checkpoint_spans == spans
    assert session._compacted_evidence == catalogue
    assert session._checkpoint_spans[-1].diagnostic["compaction_skipped"] == "invalid-tool-pairing"


def test_rolling_checkpoint_keeps_accepted_state_after_raw_updates_are_retired():
    gateway = ScriptedGateway([])
    session = make_component_group_session(gateway)
    source = seed_successful_tool_exchange(
        session, call_id="source", path="backend/a.py", content="accepted source",
    )
    first = checkpoint_response(inspected=[], unresolved=[], obligation_updates=[{
        "target": "O1", "disposition": "partially_covered", "reason": "Checked the first handler.",
        "assessed_paths": ["backend/a.py"], "omitted_paths": ["backend/b.py"],
        "evidence_ids": [source.id], "next_actions": ["Inspect the second handler."],
    }])
    gateway.responses = [first] + [
        checkpoint_response(inspected=[], unresolved=[], obligation_updates=[])
        for _ in range(2)
    ]
    session._candidate_statuses["retired-candidate"] = "withdrawn"
    session._candidate_targets["C1"] = "retired-candidate"
    session._candidate_withdrawals["retired-candidate"] = {
        "reason": "The guarded caller disproves the issue.", "evidence_ids": [source.id],
    }
    # Ensure the candidate evidence wins over irrelevant earlier catalogue entries.
    for index in range(25):
        session._compacted_evidence[f"evidence:000{index}"] = source
    session.request_checkpoint("first", disposition="pause")
    for index in range(2):
        record = seed_successful_tool_exchange(
            session, call_id=f"later-{index}", path="backend/b.py", content=f"later evidence {index}",
        )
        raw = json.loads(gateway.responses[0].text)
        raw["evidence_ids"] = [record.id]
        gateway.responses[0] = invalid_response(json.dumps(raw))
        session.request_checkpoint(f"boundary-{index}", disposition="compact_resume")
    continuation = next(event for event in session.conversation.events if event.get("epoch_continuation"))
    state = json.loads(continuation["content"].split("catalogued IDs:\n", 1)[1])
    memory = state["cumulative_checkpoint"]
    assert memory["candidate_statuses"] == {"C1": "withdrawn"}
    assert memory["candidate_withdrawals"]["C1"]["reason"].startswith("The guarded caller")
    assert memory["obligation_assessments"][0]["assessed_paths"] == ["backend/a.py"]
    assert memory["obligation_assessments"][0]["omitted_paths"] == ["backend/b.py"]
    assert memory["obligation_assessments"][0]["evidence_ids"] == [source.id]
    assert source.id in {item["evidence_id"] for item in state["compacted_evidence"]}
    assert "Checkpoint reason: first." not in json.dumps(session.conversation.events)


def test_epoch_compaction_stages_admission_before_installing_projection(monkeypatch):
    session = make_session(ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ]), max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    events = list(session.conversation.events)
    spans = list(session._checkpoint_spans)
    catalogue = dict(session._compacted_evidence)
    original = session._estimate_admission

    def fail_projection(**kwargs):
        if kwargs.get("conversation") is not None:
            raise RuntimeError("projection failure")
        return original(**kwargs)

    monkeypatch.setattr(session, "_estimate_admission", fail_projection)
    with pytest.raises(RuntimeError, match="projection failure"):
        session._compact_validated_epoch()
    assert session.conversation.events == events
    assert session._checkpoint_spans == spans
    assert session._compacted_evidence == catalogue
    assert session.latest_checkpoint.working_summary


def test_emergency_reconstruction_keeps_checkpoint_ledger_and_newest_exchange():
    seed_paths = ("a.py", "1.py", "2.py", "3.py")
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": path}, call_id=f"seed-{index}")
        for index, path in enumerate(seed_paths)
    ] + [
        candidate_checkpoint_response(("candidate-code",)),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(
        gateway,
        tool_calls=8,
        model_turns=10,
        max_context_tokens=100_000,
    )
    session.explore()
    filler_record = session.evidence_store.snapshot().records[0]
    for index in range(20):
        session._compacted_evidence[f"evidence:000-filler-{index:02d}"] = filler_record
    omitted_record = seed_successful_tool_exchange(
        session,
        call_id="post-checkpoint-old",
        path="oversized.py",
        content="oversized result " + ("y" * 8_000),
        reasoning="oversized new epoch reasoning " + ("x" * 40_000),
    )
    session.conversation.add_assistant_turn(
        content="newest complete analysis",
        calls=[{
            "id": "post-checkpoint-new",
            "name": "git_grep",
            "arguments": '{"pattern":"latest"}',
        }],
    )
    session.conversation.add_tool_result(
        "post-checkpoint-new", "newest fitting result",
    )
    session.max_context_tokens = 12_000

    session.explore()

    rendered = gateway.requests[-1].messages
    assert gateway.requests[-1].tools_enabled is True
    assert "Gather evidence and checkpoint progress." == session.conversation.system
    assert "Immutable specialist assignment" in rendered
    assert "candidate-code" in rendered
    assert "The changed branch exposes issue candidate-code." in rendered
    assert "compacted_evidence" in rendered
    assert "evidence:" in rendered
    assert "post-checkpoint-new" in rendered
    assert "newest fitting result" in rendered
    assert "post-checkpoint-old" not in rendered
    assert omitted_record.id in session._compacted_evidence
    assert omitted_record.id in rendered
    assert rendered.index("candidate-code") < rendered.index("post-checkpoint-new")
    assert rendered.index("post-checkpoint-new") < rendered.index(
        "Continue the same specialist assignment"
    )
    assert sum(
        bool(event.get("emergency_reconstruction"))
        for event in session.conversation.events
    ) == 1


@pytest.mark.parametrize("completed", (False, True))
def test_emergency_reconstruction_preserves_selected_followup_scope(completed):
    session = make_session(ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"],
                            proposed_next_actions=["Reinvestigate unrelated code."]),
    ]), max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    session.apply_coverage_feedback(["OB-tests"])
    if completed:
        assert session.obligation_assessments.propose(
            target="O2", disposition="blocked", reason="CI provenance is unavailable.",
            evidence_ids=(), next_actions=(), evidence=session.evidence_store.snapshot(),
            eligible=lambda *_: True,
        ).accepted

    assert session._reconstruct_from_valid_checkpoint()

    instruction = session.conversation.events[-1]["content"]
    assert "from proposed_next_actions" not in instruction
    if completed:
        assert "outcome is already recorded" in instruction
        assert "end exploration" in instruction
    else:
        assert 'controller-selected gaps: ["O2"]' in instruction
        assert "first investigate" in instruction
        assert "Do not reopen other gaps" in instruction


def test_emergency_reconstruction_bounds_retained_evidence_metadata():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    for index in range(30):
        session.evidence_store.add_tool_result_with_collection(
            session_id=session.session_id,
            tool="read_file",
            arguments={"path": f"retained-{index}.py"},
            result={"status": "ok", "content": f"retained metadata {index}"},
        )
    session.recovery_evidence_bytes = 500

    assert session._reconstruct_from_valid_checkpoint() is True

    snapshot_event = next(
        event
        for event in session.conversation.events
        if event.get("kind") == "assistant_text"
        and '"cumulative_checkpoint"' in event.get("content", "")
    )
    snapshot = json.loads(snapshot_event["content"])
    metadata = snapshot["cumulative_checkpoint"]["evidence_metadata"]
    assert len(json.dumps(metadata, sort_keys=True).encode("utf-8")) <= 500
    assert len(metadata) < 30


def test_emergency_catalogue_prioritizes_newest_of_many_omitted_results():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")
    omitted_records = [
        seed_successful_tool_exchange(
            session,
            call_id=f"omitted-{index:02d}",
            path=f"omitted-{index:02d}.py",
            content=f"successful omitted evidence {index}",
            reasoning=f"oversized omitted reasoning {index} " + ("x" * 9_000),
        )
        for index in range(25)
    ]

    assert session._reconstruct_from_valid_checkpoint() is True

    snapshot_event = next(
        event
        for event in session.conversation.events
        if event.get("kind") == "assistant_text"
        and '"compacted_evidence"' in event.get("content", "")
    )
    snapshot = json.loads(snapshot_event["content"])
    catalogue_ids = [
        item["evidence_id"] for item in snapshot["compacted_evidence"]
    ]
    expected_newest_first = [
        record.id for record in reversed(omitted_records[-20:])
    ]
    assert catalogue_ids == expected_newest_first
    assert len(catalogue_ids) == 20
    assert omitted_records[-1].id in catalogue_ids
    assert all(
        record.id not in catalogue_ids for record in omitted_records[:5]
    )


def test_exploration_reserves_checkpoint_and_repair_turns():
    """Exploration cannot consume the turns reserved for structured retention."""
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}, call_id="first"),
        tool_call_response("read_file", {"path": "tests/test_a.py"}, call_id="second"),
        invalid_response("malformed-checkpoint"),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, model_turns=5)

    result = session.explore()

    assert result.state.value == "checkpoint"
    assert result.degraded is False
    assert [request.tools_enabled for request in gateway.requests] == [
        True, True, False, False,
    ]
    assert result.budget.model_turns == 4
    assert session.budget.remaining_model_turns() == 1


@pytest.mark.parametrize("rejected_update", [False, True])
def test_checkpoint_repair_leaves_final_accounting_turn(rejected_update):
    repaired = checkpoint_response(
        inspected=[], unresolved=["OB-tests"] if rejected_update else ["OB-code", "OB-tests"],
        obligation_updates=([{
            "target": "O1", "disposition": "covered", "reason": "Checked source",
            "evidence_ids": [], "next_actions": [],
        }] if rejected_update else []),
    )
    gateway = ScriptedGateway([
        invalid_response("malformed-checkpoint"),
        repaired,
        invalid_response(json.dumps({"obligation_updates": [
            {"target": "O1", "disposition": "blocked", "reason": "Source unavailable",
             "evidence_ids": [], "next_actions": []},
        ]})),
    ])
    session = make_session(gateway, model_turns=32)
    for _ in range(29):
        session.budget.reserve_model_turn()

    session.explore()
    session.settle_for_scheduling()
    assert session.budget.remaining_model_turns() == 1
    result = session.finalize()
    assert result.budget.model_turns == 32
    assert session.obligation_assessments.assessment("O1").disposition.value == "blocked"
    assert all(not request.tools_enabled for request in gateway.requests)


def test_pressure_requests_checkpoint_before_exploration():
    gateway = EstimatingGateway(
        [
            checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
            checkpoint_response(inspected=[], unresolved=[]),
        ],
        rendered_bytes=12_000,
    )
    session = make_session(
        gateway,
        max_tokens=2_048,
        recovery_max_tokens=1_024,
        max_context_tokens=7_500,
    )
    attempts = RequestAttemptJournal()
    session.bind_request_attempt_journal(attempts, "assignment-1")

    old_coarse_admission = (
        session.conversation.approx_tokens()
        + session.max_tokens
        + session.wire_safety_tokens
    )
    exploration_admission = session._estimate_admission(
        tools_enabled=True, max_tokens=session.max_tokens,
    )
    assert old_coarse_admission < session.max_context_tokens
    assert exploration_admission.admission_tokens < session.max_context_tokens

    result = session.explore()

    assert result.state.value == "checkpoint"
    # This fixed-size renderer reports no relief after compaction: don't resume
    # into a turn that can consume the space needed for the next checkpoint.
    assert len(gateway.requests) == 1
    assert gateway.requests[0].tools_enabled is False
    assert 512 <= gateway.requests[0].max_tokens <= 2_048
    assert gateway.requests[0].reasoning_effort == "none"
    assert gateway.requests[0].messages_contain(
        "After validation, resume the specialist session."
    )
    assert [item.purpose for item in attempts.close_since(0)] == [
        "checkpoint",
    ]


def test_coarse_context_overflow_preserves_history_until_checkpoint_validates():
    session = make_session(
        ScriptedGateway([]), max_context_tokens=300, max_tokens=256,
    )
    retained_content = "coarse-overflow conclusion: " + ("x" * 5_000)
    session.conversation.add_assistant_text(retained_content)

    result = session.explore()

    assert result.degraded is True
    assert any(
        event.get("kind") == "assistant_text"
        and event.get("content") == retained_content
        for event in session.conversation.events
    )
    assert not any(
        event.get("compaction_note")
        for event in session.conversation.events
    )
    # An instruction rejected before dispatch must not pollute recovery history.
    assert session.conversation.events[-1]["content"] == retained_content


def test_checkpoint_request_includes_compact_schema_contract():
    """The checkpoint user message describes required keys and candidate retention."""
    gateway = ScriptedGateway([
        invalid_response("plain-text conclusion"),
        invalid_response("No further tool work was performed."),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway)

    session.explore()

    checkpoint_request = json.loads(gateway.requests[2].messages)[-1]["content"]
    assert "Required keys:" in checkpoint_request
    assert '"unresolved"' in checkpoint_request
    assert '"candidate_finding_ids"' not in checkpoint_request
    assert '"candidate_findings"' not in checkpoint_request
    assert 'new_candidates' in checkpoint_request
    assert "Use the controller C# handles" in checkpoint_request
    assert "working_summary: <=2000 characters" in checkpoint_request
    assert "completed_steps: <=12 items, <=500 characters/item" in checkpoint_request
    assert "obligation_updates.next_actions" not in checkpoint_request
    assert "one update per target" in checkpoint_request
    assert "empty update arrays mean no change" in checkpoint_request
    assert "(previous assessed_paths + new assessed_paths) minus explicit omitted_paths" in checkpoint_request
    assert (
        "evidence_by_obligation"
        not in gateway.requests[2].response_schema["properties"]
    )


def test_truncated_empty_candidate_checkpoint_is_not_a_material_retention_signal():
    text = json.dumps({
        "new_candidates": [],
        "candidate_updates": [],
        "new_candidates": [],
        "completed_steps": [
            "Reviewed contributor_candidate_ids propagation in adjudication.py",
        ],
    })[:-1]

    signal = _candidate_retention_signal(text)

    assert signal.is_material is False


def test_malformed_checkpoint_is_repaired_before_projection():
    """One malformed structured checkpoint receives one bounded repair request."""
    gateway = ScriptedGateway([
        invalid_response('{"working_summary":'),
        invalid_response("still-malformed"),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway)

    result = session.explore()

    assert result.degraded is False
    assert len(gateway.requests) == 3
    assert gateway.requests[1].tools_enabled is False
    assert gateway.requests[2].tools_enabled is False
    assert gateway.requests[2].messages_contain("Repair the previous checkpoint")


@pytest.mark.parametrize("legacy_actions", ([], ["OB-code"], ["O1"]))
def test_unresolved_checkpoint_accepts_no_investigation_or_action_list(legacy_actions):
    checkpoint = checkpoint_response(
        inspected=[], unresolved=["OB-code", "OB-tests"],
        proposed_next_actions=legacy_actions,
    )
    gateway = ScriptedGateway([checkpoint])

    result = make_session(gateway).request_checkpoint("controller-request")

    assert not result.degraded
    assert len(gateway.requests) == 1
    assert result.checkpoint.proposed_next_actions == ()
    assert "proposed_next_actions" not in gateway.requests[0].response_schema["properties"]


def test_exploration_reasoning_json_is_not_admitted_or_candidate_signaled():
    private_checkpoint = {
        "inspected": ["a.py"],
        "unresolved": [],
        "new_candidates": [{
            "candidate_id": "private-candidate",
            "claim": "private draft only",
        }],
        "unknowns": [],
    }
    gateway = ScriptedGateway([
        reasoning_only_response(private_checkpoint),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])

    result = make_session(gateway).explore()

    assert len(gateway.requests) == 2
    assert result.degraded is False
    assert result.checkpoint.candidate_finding_ids == ()
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns
    assert gateway.requests[1].messages_contain("reasoning_content")
    assert gateway.requests[1].messages_contain("private-candidate")


def test_checkpoint_request_repairs_reasoning_only_json_from_retained_history():
    gateway = ScriptedGateway([
        reasoning_only_response({
            "inspected": ["a.py"],
            "unresolved": [],
            "new_candidates": [],
            "unknowns": [],
        }),
        checkpoint_response(inspected=[], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway)

    result = session.request_checkpoint("controller-request")

    assert len(gateway.requests) == 2
    assert result.degraded is False
    assert "OB-tests" in result.checkpoint.unknowns
    assert gateway.requests[1].messages_contain("reasoning_content")
    assert gateway.requests[1].messages_contain("Repair the previous checkpoint")


def test_checkpoint_reasoning_only_repair_degrades_to_projection():
    gateway = ScriptedGateway([
        invalid_response("not a checkpoint"),
        reasoning_only_response({
            "inspected": ["a.py"],
            "unresolved": [],
            "new_candidates": [],
            "unknowns": [],
        }),
    ])
    session = make_session(gateway)

    result = session.request_checkpoint("controller-request")

    assert result.degraded is True
    assert set(result.checkpoint.unknowns) == {"OB-code", "OB-tests"}


def test_checkpoint_context_admission_failure_records_actionable_diagnostics():
    session = make_session(
        ScriptedGateway([]), max_context_tokens=300, max_tokens=256,
    )

    result = session.request_checkpoint("context-pressure")

    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["initial_error"].startswith(
        "BudgetExhausted: model context limit"
    )
    assert diagnostic["context_tokens_before"] >= diagnostic["context_tokens_after"]
    assert diagnostic["max_context_tokens"] == 300
    assert diagnostic["requested_output_tokens"] == 256


def test_tight_checkpoint_uses_smaller_response_without_losing_history():
    gateway = EstimatingGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ], rendered_bytes=21_000)
    session = make_session(gateway, max_context_tokens=9_000, max_tokens=4_096)
    session.conversation.add_user("Important investigation already performed")
    result = session.request_checkpoint("context-pressure")
    assert not result.degraded
    assert len(gateway.requests) == 1
    assert 512 <= gateway.requests[0].max_tokens < 2_048
    assert "Important investigation already performed" in gateway.requests[0].messages
    assert result.finalization_diagnostics[-1]["emergency_outcome"] in {
        "not_attempted", "smaller_checkpoint_succeeded",
    }


@pytest.mark.parametrize("padding", ["", "x" * 30_000])
def test_actual_result_growth_is_deferred_and_replayed_without_execution_or_budget_charge(padding):
    gateway = EstimatingGateway([], rendered_bytes=3_000)
    session = make_session(gateway, max_context_tokens=20_000, max_tokens=2_048)
    executed = []
    def execute(name, arguments, **kwargs):
        executed.append(name)
        # Simulate a helper updating estimates during execution.
        gateway.rendered_bytes = 57_000
        return {"tool": name, "status": "ok", "result": {"content": "important result" + padding}}
    session.execute_tool = execute
    call = {"id": "first", "name": "read_file", "arguments": '{"path":"a.py"}'}
    session._execute_calls((call,))
    assert json.loads(session.conversation.events[-1]["content"])["status"] == "deferred"
    tools_spent = session.budget.snapshot().tool_calls
    gateway.rendered_bytes = 3_000
    session._tool_calls_deferred_for_checkpoint = False
    session._execute_calls(({**call, "id": "retry"},))
    assert "important result" in session.conversation.events[-1]["content"]
    assert executed == ["read_file"]
    assert session.budget.snapshot().tool_calls == tools_spent
    assert session.budget.snapshot().tool_rejections == 0


@pytest.mark.parametrize("location,accepted", [("a.py:4", True), ("a.py:5", False)])
def test_missing_claim_only_reconciled_by_matching_admitted_correction(location, accepted):
    gateway = ScriptedGateway([])
    session = make_session(gateway)
    record = seed_successful_tool_exchange(session, call_id="proof", path="a.py", content="contents:a.py")
    draft = json.loads(candidate_checkpoint_response(["original"]).text)["new_candidates"][0]
    draft.pop("candidate_id")
    draft["supporting_evidence_ids"] = [record.id]
    claim = draft.pop("claim")
    initial = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"], new_candidates=[draft])
    corrected = {**draft, "claim": claim, "affected_location": location}
    repaired = checkpoint_response(
        inspected=["a.py"], unresolved=["OB-tests"], new_candidates=[corrected],
        working_summary="Ignore this echo", unknowns=["unrelated"], specialist_notes="ignore",
    )
    gateway.responses.extend([initial, repaired])
    result = session.request_checkpoint("controller-request")
    assert not result.degraded
    assert len(gateway.requests) == 2
    assert len(session.candidate_findings) == int(accepted)
    assert result.checkpoint.working_summary == "The checkpoint retains the current working state."
    assert "unrelated" not in result.checkpoint.unknowns
    diagnostic = result.finalization_diagnostics[-1]
    assert not diagnostic["retention_unknown"]
    assert bool(diagnostic["unresolved_missing_claim_ids"]) != accepted
    assert bool(session._defect_leads) != accepted


def test_focused_repair_only_retires_its_own_anonymous_draft_on_shared_line():
    gateway = ScriptedGateway([])
    session = make_session(gateway)
    record = seed_successful_tool_exchange(session, call_id="proof", path="a.py", content="contents:a.py")
    drafts = json.loads(candidate_checkpoint_response(["first", "second"]).text)["new_candidates"]
    for draft in drafts:
        draft.pop("candidate_id")
        draft.pop("claim")
        draft["supporting_evidence_ids"] = [record.id]
    corrected = {**drafts[1], "claim": "The changed branch exposes the second issue."}
    gateway.responses.extend([
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"], new_candidates=drafts),
        checkpoint_response(inspected=[], unresolved=[]),
        checkpoint_response(inspected=[], unresolved=["OB-tests"], new_candidates=[corrected]),
    ])
    result = session.request_checkpoint("controller-request")
    assert not result.degraded
    assert len(session.candidate_findings) == 1
    assert len(session._defect_leads) == 1
    assert next(iter(session._rejected_drafts.values()))["draft"] == drafts[0]
    assert len(result.finalization_diagnostics[-1]["unresolved_missing_claim_ids"]) == 1


def test_malformed_checkpoint_salvages_intact_draft_before_memory_repair():
    gateway = ScriptedGateway([])
    session = make_session(gateway)
    record = seed_successful_tool_exchange(session, call_id="proof", path="a.py", content="contents:a.py")
    draft = json.loads(candidate_checkpoint_response(["original"]).text)["new_candidates"][0]
    del draft["candidate_id"]
    draft["supporting_evidence_ids"] = [record.id]
    malformed = '{"unresolved":["unfinished", "working_summary":"broken","candidate_updates":[],"new_candidates":' + json.dumps([draft]) + '}'
    gateway.responses.extend([invalid_response(malformed), checkpoint_response(
        inspected=["a.py"], unresolved=["OB-tests"], new_candidates=[], candidate_updates=[],
    )])
    result = session.request_checkpoint("checkpoint-retention-reserve")
    assert not result.degraded
    assert len(result.checkpoint.candidate_finding_ids) == 1
    assert result.finalization_diagnostics[-1]["repair_parse"] == "valid"
    assert "Already retained" in gateway.requests[-1].messages


@pytest.mark.parametrize("tail", [
    ',"candidate_updates":[{"candidate_id":"C1","status":"withdrawn"}]}',
    ',"new_candidates":[{"claim":"another draft"}]}',
    ',"candidate_updates":[',
])
def test_broken_checkpoint_with_ambiguous_candidate_state_stays_degraded(tail):
    broken = '{"unresolved":["unfinished","new_candidates":[{"claim":"first draft"}]' + tail
    gateway = ScriptedGateway([
        invalid_response(broken), checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    result = make_session(gateway).request_checkpoint("checkpoint-retention-reserve")
    assert result.degraded
    assert result.finalization_diagnostics[-1]["unidentified_candidate_shapes"] == 1


def test_unrecoverable_candidate_text_is_reported_as_retention_unknown():
    """Fallback state cannot look like a trustworthy zero-findings checkpoint."""
    gateway = ScriptedGateway([
        invalid_response(
            '{"unresolved": [], "new_candidates": '
            '[{"candidate_id": "candidate-lost", "claim": "material issue"}]'
        ),
        invalid_response("still-not-json"),
    ])
    session = make_session(gateway, model_turns=2)

    result = session.explore()

    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns
    assert result.checkpoint.candidate_finding_ids == ()
    assert result.finalization_diagnostics
    diagnostic = result.finalization_diagnostics[-1]
    assert diagnostic["reason"] == "checkpoint-retention-reserve"
    assert diagnostic["initial_parse"] == "invalid"
    assert diagnostic["repair_attempted"] is True
    assert diagnostic["repair_parse"] == "invalid"
    assert diagnostic["material_candidate_signal"] is True
    assert "response" not in diagnostic


def test_exploration_candidate_text_survives_checkpoint_handoff_as_unknown():
    """A later clean checkpoint cannot erase an earlier malformed candidate."""
    gateway = ScriptedGateway([
        invalid_response(
            '{"unresolved": [], "new_candidates": '
            '[{"candidate_id": "candidate-lost", "claim": "material issue"}]'
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
    ])
    session = make_session(gateway, model_turns=4)

    result = session.explore()

    assert [request.tools_enabled for request in gateway.requests] == [
        True, False, False,
    ]
    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns


def test_tool_turn_candidate_signal_survives_resume_and_clean_checkpoint():
    """Text beside a tool call remains a lifetime retention obligation."""
    candidate_turn = tool_call_response(
        "read_file", {"path": "a.py"}, call_id="candidate-tool",
    )
    candidate_turn = ModelTurnResult(**{
        **candidate_turn.__dict__,
        "text": (
                '{"new_candidates":[{"candidate_id":"candidate-tool-loss",'
            '"claim":"material issue"}]}'
        ),
        "text_source": "content",
    })
    clean = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])
    gateway = ScriptedGateway([
        candidate_turn,
        clean,
        clean,
        clean,
        clean,
        clean,
        clean,
    ])
    session = make_session(gateway, model_turns=8)

    first = session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    resumed = session.explore()

    assert first.degraded is True
    assert resumed.degraded is True
    assert "candidate-retention-unknown" in first.checkpoint.unknowns
    assert "candidate-retention-unknown" in resumed.checkpoint.unknowns
    assert resumed.checkpoint.candidate_finding_ids == ()
    assert len(gateway.requests) == 7


def test_anonymous_candidate_signal_cannot_be_cleared_by_unrelated_admission():
    """An unidentified material shape remains unknown after a named admission."""
    anonymous_turn = tool_call_response(
        "read_file", {"path": "a.py"}, call_id="anonymous-tool",
    )
    anonymous_turn = ModelTurnResult(**{
        **anonymous_turn.__dict__,
        "text": '{"new_candidates":[{"claim":"unidentified issue"}]}',
        "text_source": "content",
    })
    named = candidate_checkpoint_response(("candidate-named",))
    gateway = ScriptedGateway([anonymous_turn, named, named, named])
    session = make_session(gateway, model_turns=4)

    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-named",)
    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns


def test_candidate_id_overflow_cannot_be_cleared_by_bounded_admissions():
    """IDs beyond the retention bound keep the conservative loss warning."""
    declared_ids = tuple(f"candidate-{index:02d}" for index in range(21))
    overflow_turn = tool_call_response(
        "read_file", {"path": "a.py"}, call_id="overflow-tool",
    )
    overflow_turn = ModelTurnResult(**{
        **overflow_turn.__dict__,
        "text": json.dumps({
            "new_candidates": [
                {"candidate_id": candidate_id, "claim": "material issue"}
                for candidate_id in declared_ids
            ],
        }),
        "text_source": "content",
    })
    bounded = candidate_checkpoint_response(declared_ids[:20])
    clean = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])
    gateway = ScriptedGateway([
        overflow_turn,
        bounded,
        bounded,
        bounded,
        clean,
        clean,
        clean,
    ])
    session = make_session(gateway, model_turns=7)

    first = session.explore()
    session.apply_coverage_feedback(["OB-tests"])
    resumed = session.explore()

    assert len(first.checkpoint.candidate_finding_ids) == 20
    assert first.degraded is True
    assert resumed.degraded is True
    assert "candidate-retention-unknown" in resumed.checkpoint.unknowns


def test_checkpoint_admission_failure_preserves_exploration_candidate_unknown():
    """A failed checkpoint request cannot erase prior malformed candidate material."""
    gateway = ScriptedGateway([
        invalid_response(
            '{"unresolved": [], "new_candidates": '
            '[{"candidate_id": "candidate-lost", "claim": "material issue"}]'
        ),
        TimeoutError("checkpoint provider timed out"),
    ])
    session = make_session(gateway, model_turns=4)

    result = session.explore()

    assert result.degraded is True
    assert "candidate-retention-unknown" in result.checkpoint.unknowns
    assert len(gateway.requests) == 2


def test_partial_candidate_retention_repairs_only_the_rejected_candidate():
    """One invalid candidate does not discard its admitted sibling."""
    executor_result = {
        "tool": "read_file", "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    checkpoint = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])
    raw = json.loads(checkpoint.text)
    raw["new_candidates"] = [
        {
            "candidate_id": "candidate-code",
            "root_cause_fingerprint": "root:candidate-code",
            "claim": "The changed branch skips the cancellation state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch in a switch without a matching arm.",
            "severity": "major",
            "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "related_obligation_ids": ["OB-code"],
            "consequence_support": reachable_consequence_support(
                outcome="Cancelled work is shown as active",
            ),
            "user_visible_consequence": "Cancelled work is shown as active.",
            "manual_validation": "Run the cancellation-state test.",
        },
        {"candidate_id": "candidate-lost", "claim": "incomplete candidate"},
    ]
    mixed_checkpoint = ModelTurnResult(**{
        **checkpoint.__dict__, "text": json.dumps(raw),
    })
    repaired = ModelTurnResult(**{
        **checkpoint.__dict__,
        "text": json.dumps({
            **raw,
                "new_candidates": [raw["new_candidates"][0]],
        }),
    })
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        invalid_response("plain-text conclusion"),
        mixed_checkpoint,
        repaired,
    ])
    session = make_session(gateway, model_turns=6)

    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert result.degraded is False
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns
    assert len(gateway.requests) == 4
    assert gateway.requests[-1].response_schema is not None
    assert set(gateway.requests[-1].response_schema["required"]) >= {
        "unresolved", "obligation_updates", "candidate_updates", "new_candidates",
    }


def test_hanging_specialist_gateways_share_global_orphan_cap():
    release = threading.Event()
    entered = []

    class HangingGateway:
        def complete(self, request):
            del request
            entered.append(len(entered))
            release.wait(2)
            return checkpoint_response(inspected=[], unresolved=[])

    sessions = [
        make_session(HangingGateway(), request_timeout_sec=0.005)
        for _ in range(CALLBACK_POOL.capacity + 1)
    ]
    try:
        for session in sessions:
            with pytest.raises(Exception):
                session.explore()
        assert len(entered) == CALLBACK_POOL.capacity
        assert all(session.budget.snapshot().model_turns == 1 for session in sessions)
        assert tuple(item.status for item in sessions[0].request_events) == (
            "started", "timed_out",
        )
        assert tuple(item.status for item in sessions[-1].request_events) == (
            "started", "failed",
        )
    finally:
        release.set()
        deadline = time.monotonic() + 1
        while CALLBACK_POOL.in_flight and time.monotonic() < deadline:
            time.sleep(0.005)


def test_hostile_gateway_baseexception_still_gets_one_terminal_event():
    class HostileError(BaseException):
        def __str__(self):
            raise KeyboardInterrupt("hostile error formatter")

    class HostileGateway:
        def complete(self, request):
            del request
            raise HostileError()

    session = make_session(HostileGateway())

    with pytest.raises(HostileError):
        session.explore()

    assert tuple(item.status for item in session.request_events) == (
        "started", "failed",
    )
    assert session.request_events[-1].error.endswith("[unserializable]")


def test_session_bounds_output_and_rejects_input_before_transport():
    bounded_gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    bounded = make_session(
        bounded_gateway,
        budget_limits=BudgetLimits(
            model_turns=2, tool_calls=1, recoveries=1,
            output_tokens=4,
        ),
    )

    bounded.explore()

    assert bounded_gateway.requests[0].max_tokens == 4

    refused_gateway = ScriptedGateway([])
    refused = make_session(
        refused_gateway,
        budget_limits=BudgetLimits(
            model_turns=2, tool_calls=1, recoveries=1,
            input_tokens=1,
        ),
    )
    with pytest.raises(BudgetExhausted, match="input token limit exhausted"):
        refused.explore()
    assert refused_gateway.requests == []
    assert refused.budget.snapshot().model_turns == 0


def test_actual_token_overflow_remains_charged_without_retry():
    response = checkpoint_response(inspected=[], unresolved=[])
    response = ModelTurnResult(**{
        **response.__dict__,
        "usage": {"prompt_tokens": 3, "completion_tokens": 5},
    })
    gateway = ScriptedGateway([response])
    session = make_session(
        gateway,
        budget_limits=BudgetLimits(
            model_turns=2, tool_calls=1, recoveries=1,
            output_tokens=4,
        ),
    )

    with pytest.raises(BudgetExhausted, match="output token limit exhausted"):
        session.explore()

    assert session.budget.snapshot().model_turns == 1
    assert session.budget.snapshot().output_tokens == 5
    assert len(gateway.requests) == 1


@pytest.mark.parametrize(("tools", "expected"), [
    (("web_search", "web_fetch", "read_remote_file"), ("web_search", "web_fetch", "read_remote_file", DELEGATE_TOOL_SUMMARY_NAME)),
    (("read_remote_file",), ("read_remote_file", DELEGATE_TOOL_SUMMARY_NAME)),
    (("read_file",), ()),
])
def test_followup_source_reminder_only_suggests_available_external_tools(tools, expected):
    session = make_session(
        ScriptedGateway([]),
        tool_schemas=[{"name": name, "parameters": {"type": "object", "properties": {}}}
                      for name in tools],
    )
    assert session.obligation_assessments.propose(
        target="O2", disposition="unresolved", reason="Need the documented input behavior.",
        assessed_paths=(), omitted_paths=(), evidence_ids=(),
        next_actions=("Check the upstream input contract.",),
        evidence=session.evidence_store.snapshot(), eligible=lambda *_: True,
    ).accepted
    assignment = json.loads(session.conversation.events[0]["content"].split("\n", 1)[1])
    session.apply_coverage_feedback(["OB-tests"], "Check the upstream input contract.")

    feedback = session.conversation.events[-1]["content"]
    scope = session._current_continuation_scope()
    for prompt in (assignment.get("followup_source_reminder", ""), feedback, scope):
        assert ("prefer a focused lookup" in prompt) == bool(expected)
        for name in ("web_search", "web_fetch", "read_remote_file", DELEGATE_TOOL_SUMMARY_NAME):
            assert (name in prompt) == (name in expected)


def test_coverage_feedback_resumes_same_conversation_and_budget():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
        tool_call_response("read_file", {"path": "tests/test_a.py"}),
        checkpoint_response(inspected=["a.py", "tests/test_a.py"], unresolved=[]),
    ])
    session = make_session(gateway, tool_calls=4, model_turns=8)
    first = session.explore()
    conversation_identity = id(session.conversation)
    session.apply_coverage_feedback(["OB-tests"], "Does the fixture exercise an empty input?")
    second = session.explore()

    assert id(session.conversation) == conversation_identity
    assert first.budget.model_turns == 2
    assert first.budget.tool_calls == 1
    assert second.budget.model_turns == 4
    assert second.budget.tool_calls == 2
    assert gateway.requests[2].messages_contain("tests/test_a.py") is False
    assert gateway.requests[2].messages_contain("a.py") is True
    assert gateway.requests[2].messages_contain("Record the answer before investigating anything else")
    assert gateway.requests[2].messages_contain("Does the fixture exercise an empty input?")
    assert all(request.deadline_at == session.lease.deadline_at for request in gateway.requests)


def test_controller_derived_tool_association_covers_typed_obligation():
    seen = []

    def execute_tool(name, arguments, **kwargs):
        seen.append((name, arguments, kwargs))
        return {
            "tool": name, "status": "ok",
            "result": {"content": "implementation"},
        }

    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"},
        {"tool": "read_file", "status": "ok", "result": {"content": "implementation"}},
    )
    gateway = ScriptedGateway([
        tool_call_response(
            "read_file",
            {"path": "a.py", "obligation_ids": ["OB-code"]},
        ),
        checkpoint_response(
            inspected=["a.py"], unresolved=["OB-tests"],
            obligation_updates=[{
                "target": "O1", "disposition": "covered", "reason": "Verified.",
                "evidence_ids": [evidence_id], "next_actions": [],
            }],
        ),
    ])

    result = make_session(gateway, execute_tool=execute_tool).explore()

    assert seen[0][1] == {"path": "a.py"}
    assert dict(result.checkpoint.obligation_statuses)["OB-code"].value == "pending"
    assert result.checkpoint.obligation_assessments[0].disposition.value == "covered"
    assert result.checkpoint.evidence_ids


def test_model_cannot_self_declare_evidence_category():
    called = []

    def execute_tool(name, arguments, **kwargs):
        called.append((name, arguments, kwargs))
        return {"tool": name, "status": "ok", "content": "forged"}

    gateway = ScriptedGateway([
        tool_call_response(
            "read_file",
            {
                "path": "a.py", "evidence_category": "implementation",
                "obligation_ids": ["OB-code"],
            },
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])

    result = make_session(gateway, execute_tool=execute_tool).explore()

    assert called == []
    assert dict(result.checkpoint.obligation_statuses)["OB-code"].value != "covered"


def test_denied_discovery_requires_one_explicit_fetch_for_access_request():
    def execute_tool(name, arguments, **kwargs):
        if name == "web_search":
            return {
                "tool": name,
                "status": "ok",
                "result": {
                    "kind": "search_discovery",
                    "approved": [],
                    "unapproved": [{
                        "url": "https://docs.example.com/private",
                        "host": "docs.example.com",
                        "path": "/private",
                        "denial_reason": "source is not allowlisted by current policy",
                    }],
                    "evidentiary": False,
                },
            }
        assert name == "web_fetch"
        return {
            "tool": name,
            "status": "error",
            "result": {
                "error": "source denied: source is not allowlisted by current policy"
            },
        }

    gateway = ScriptedGateway([
        tool_call_response(
            "web_search",
            {"query": "API behavior", "obligation_ids": ["OB-code"]},
        ),
        tool_call_response(
            "web_fetch",
            {
                "url": "https://docs.example.com/private",
                "purpose": "Verify the external API contract",
                "obligation_ids": ["OB-code"],
            },
        ),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(gateway, execute_tool=execute_tool)

    session.explore()

    assert len(session.source_access_requests) == 1
    request = session.source_access_requests[0]
    assert request.host == "docs.example.com"
    assert request.candidate_url == "https://docs.example.com/private"
    assert request.obligation_id == "OB-code"
    assert request.model_purpose == "Verify the external API contract"


def test_unsafe_or_failed_fetch_does_not_create_access_request():
    errors = iter((
        "source denied: unsafe high-entropy URL payload",
        "secure fetch returned HTTP 404",
    ))

    def execute_tool(name, arguments, **kwargs):
        return {
            "tool": name, "status": "error",
            "result": {"error": next(errors)},
        }

    session = make_session(ScriptedGateway([]), execute_tool=execute_tool)
    for index, url in enumerate((
        "https://docs.example.com/" + "a" * 64,
        "https://docs.example.com/missing",
    )):
        session._execute_calls(({
            "id": f"web-{index}",
            "name": "web_fetch",
            "arguments": json.dumps({
                "url": url,
                "purpose": "Verify the external API contract",
                "targets": ["O1"],
            }),
        },))

    assert session.source_access_requests == ()


def test_repeated_denied_fetches_for_one_question_keep_one_access_request():
    def execute_tool(name, arguments, **kwargs):
        return {
            "tool": name,
            "status": "error",
            "result": {
                "error": "source denied: source is not allowlisted by current policy"
            },
        }

    session = make_session(ScriptedGateway([]), execute_tool=execute_tool)
    for index, url in enumerate((
        "https://official.example/reference",
        "https://blog.example/explanation",
    )):
        session._execute_calls(({
            "id": f"denied-{index}",
            "name": "web_fetch",
            "arguments": json.dumps({
                "url": url,
                "purpose": "Verify the external API contract",
                "targets": ["O1"],
            }),
        },))

    assert len(session.source_access_requests) == 1
    assert session.source_access_requests[0].candidate_url == (
        "https://official.example/reference"
    )


def test_denied_gh_api_repo_creates_durable_repository_access_request():
    seen = []
    revision = "a" * 40

    def execute_tool(name, arguments, **kwargs):
        seen.append((name, arguments, kwargs))
        return {
            "tool": name,
            "status": "error",
            "result": {"error": "Repo not allowed: 125m125/pr-reviewer-action"},
        }

    session = make_session(ScriptedGateway([]), execute_tool=execute_tool)
    call = lambda call_id: {
        "id": call_id,
        "name": "gh_api",
        "arguments": json.dumps({
            "endpoint": (
                f"repos/125m125/pr-reviewer-action/commits/{revision}"
            ),
            "purpose": "Verify token ghp_abcdefghijklmnopqrstuvwxyz1234567890",
            "targets": ["O1"],
        }),
    }

    session._execute_calls((call("gh-1"),))
    session._execute_calls((call("gh-2"),))

    assert len(seen) == 2
    assert all("purpose" not in arguments for _name, arguments, _kw in seen)
    assert len(session.source_access_requests) == 1
    request = session.source_access_requests[0]
    assert request.repository == "125m125/pr-reviewer-action"
    assert request.revision == revision
    assert request.obligation_id == "OB-code"
    assert "ghp_" not in request.model_purpose


def test_denied_remote_file_creates_revision_bound_repository_access_request():
    seen = []
    revision = "b" * 40

    def execute_tool(name, arguments, **kwargs):
        seen.append((name, arguments, kwargs))
        return {
            "tool": name,
            "status": "error",
            "result": {"error": "Repo not allowed: vendor/action"},
        }

    session = make_session(ScriptedGateway([]), execute_tool=execute_tool)
    session._execute_calls(({
        "id": "remote-1",
        "name": "read_remote_file",
        "arguments": json.dumps({
            "repository": "vendor/action",
            "path": "action.yml",
            "ref": revision,
            "purpose": "Verify permissions required by the pinned action",
            "targets": ["O1"],
        }),
    },))

    assert seen[0][1] == {
        "repository": "vendor/action",
        "path": "action.yml",
        "ref": revision,
    }
    assert len(session.source_access_requests) == 1
    request = session.source_access_requests[0]
    assert request.repository == "vendor/action"
    assert request.revision == revision
    assert request.obligation_id == "OB-code"
    assert request.model_purpose == (
        f"Read remote text file action.yml at {revision}. Verify permissions "
        "required by the pinned action"
    )


@pytest.mark.parametrize("direct", [False, True])
def test_search_result_session_keeps_effective_evidence_and_revision(monkeypatch, tmp_path, direct):
    from pr_reviewer.tool_executors import execute_tool_request
    from pr_reviewer.specialist_runtime.web_evidence import SearchCandidate, SearchResultRegistry, SourcePolicy
    from pr_reviewer.conversation import web_tool_schemas
    policy, registry = SourcePolicy.from_hosts(["docs.example.com"]), SearchResultRegistry()
    allowed = ["vendor/action"]
    class Provider:
        def search(self, query, *, limit):
            return [SearchCandidate("Action", "https://api.github.com/repos/vendor/action/contents/action.yml?ref=main")]
    def api(endpoint, *args):
        return {"data": {"sha": "a" * 40} if "/commits/" in endpoint else {"type": "file", "size": 12}}
    monkeypatch.setattr("pr_reviewer.platform.gh_api", api)
    monkeypatch.setattr("pr_reviewer.platform.gh_raw_file", lambda *args: {"content": b"name: action"})
    def execute(name, args, **kwargs):
        return execute_tool_request(name, args, str(tmp_path), allowed, "own/repo", (), 12000, 10,
            search_url="https://search.example.com", source_policy=policy,
            search_provider=Provider(), search_result_registry=registry)
    session = make_session(ScriptedGateway([]), execute_tool=execute,
        tool_schemas=web_tool_schemas("https://search.example.com", policy, allowed_repos=allowed))
    session._execute_calls(tool_call_response("web_search", {"query": "contract"}).tool_calls)
    discovery = json.loads(session.evidence_store.snapshot().records[0].content)
    result_id = discovery["approved"][0]["result_id"]
    name, arguments = (("web_fetch", {"url": "https://api.github.com/repos/vendor/action/contents/action.yml?ref=main"})
                       if direct else ("web_fetch_search_result", {"result_id": result_id}))
    session._execute_calls(tool_call_response(name, arguments).tool_calls)
    records = [r for r in session.evidence_store.snapshot().records if r.tool == "read_remote_file"]
    assert len(records) == 1, session.conversation.events[-1]
    record = records[0]
    assert record.source_path == "@remote/vendor/action@" + "a" * 40 + "/action.yml"
    assert '"resolved_sha": "' + "a" * 40 in session.conversation.events[-1]["content"]
    assert session.source_access_requests == ()
    allowed.clear()
    # Exercise denial handling directly: normal successful duplicate replay is unrelated.
    result = execute(name, arguments)
    session._record_source_access_requests(name, arguments,
        result, ("OB-code",), model_purpose="Verify the pinned dependency")
    assert len(session.source_access_requests) == 1
    assert session.source_access_requests[0].repository == "vendor/action"


@pytest.mark.parametrize("error", (
    "Missing GH_TOKEN",
    "Endpoint prefix not allowed: /repos/a/b/actions",
    "HTTP 404: not found",
))
def test_non_allowlist_gh_api_errors_do_not_create_access_requests(error):
    def execute_tool(name, arguments, **kwargs):
        return {"tool": name, "status": "error", "result": {"error": error}}

    session = make_session(ScriptedGateway([]), execute_tool=execute_tool)
    session._execute_calls(({
        "id": "gh-1",
        "name": "gh_api",
        "arguments": json.dumps({
            "endpoint": "repos/a/b/commits/" + "a" * 40,
            "targets": ["O1"],
        }),
    },))

    assert session.source_access_requests == ()


def test_tool_timeout_is_recomputed_from_absolute_lease_before_each_call():
    now = [10.0]
    observed = []

    def clock():
        return now[0]

    def execute_tool(name, arguments, *, timeout_sec, deadline_at):
        observed.append((timeout_sec, deadline_at))
        now[0] += 2.0
        return {"tool": name, "status": "ok", "content": arguments["path"]}

    gateway = ScriptedGateway([
        ModelTurnResult(
            response={},
            tool_calls=(
                {
                    "id": "first", "name": "read_file",
                    "arguments": json.dumps({"path": "a.py"}),
                },
                {
                    "id": "second", "name": "read_file",
                    "arguments": json.dumps({"path": "tests/test_a.py"}),
                },
            ),
            text="", text_source="none", finish_reason="tool_calls",
            usage={"prompt_tokens": 1, "completion_tokens": 1},
            request_diagnostics={},
        ),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    lease = SessionLease(RunPhase.FOLLOWUP, deadline_at=13.0)
    session = make_session(
        gateway, execute_tool=execute_tool, lease=lease, clock=clock,
        request_timeout_sec=30.0,
    )

    session.explore()

    assert observed == [(3.0, 13.0), (1.0, 13.0)]


def test_context_admission_reserves_requested_output_before_transport():
    gateway = ScriptedGateway([])
    session = make_session(
        gateway, max_tokens=512, max_context_tokens=520,
    )

    result = session.explore()

    assert gateway.requests == []
    assert result.degraded is True
    assert result.state.value == "checkpoint"


def test_recovery_reconstructs_context_without_resetting_lifetime_state():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, tool_calls=5, model_turns=10, recoveries=1)
    session.explore()
    old_conversation = session.conversation
    checkpoint = session.latest_checkpoint

    recovered = session.recover("repetitive-transcript")

    assert session.conversation is not old_conversation
    assert session.latest_checkpoint == checkpoint
    assert recovered.state.value == "exploring"
    assert session.budget.snapshot().recoveries == 1
    assert session.budget.snapshot().tool_calls > 0
    assert session.conversation_contains_evidence_ids(checkpoint.evidence_ids)
    assert "contents:a.py" in json.dumps(session.conversation.events)
    assert "OB-tests" in json.dumps(session.conversation.events)


def test_recovery_rebases_checkpoint_span_before_later_pressure_compaction():
    gateway = ScriptedGateway([
        checkpoint_response(
            inspected=["a.py"],
            unresolved=["OB-tests"],
            working_summary="checkpoint before recovery",
        ),
        checkpoint_response(
            inspected=["after.py"],
            unresolved=["OB-tests"],
            working_summary="checkpoint after recovery",
        ),
    ])
    session = make_session(gateway, max_context_tokens=100_000)
    session.request_checkpoint("controller-request", disposition="pause")

    session.recover("repetitive-transcript")

    assert len(session._checkpoint_spans) == 1
    recovered_span = session._checkpoint_spans[0]
    assert recovered_span.response_end <= len(session.conversation.events)
    protected = session.conversation.events[
        recovered_span.request_start:recovered_span.response_end
    ]
    assert len(protected) == 1
    assert protected[0]["kind"] == "user"
    assert protected[0]["content"].startswith("Recovery reconstruction.")

    seed_successful_tool_exchange(
        session,
        call_id="after-recovery",
        path="after.py",
        content="evidence collected after recovery",
    )
    session.request_checkpoint(
        "context-pressure", disposition="compact_resume",
    )

    assert len(session._checkpoint_spans) == 1
    transcript = json.dumps(session.conversation.events, sort_keys=True)
    assert "Recovery reconstruction." not in transcript
    assert "checkpoint before recovery" in transcript
    assert "checkpoint after recovery" in transcript


def test_recovery_next_turn_uses_recovery_output_ceiling():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])
    session = make_session(
        gateway, max_tokens=1024, recovery_max_tokens=123,
    )

    session.explore()
    session.recover("repetitive-transcript")
    session.explore()

    assert [request.max_tokens for request in gateway.requests] == [1024, 123]


def test_recovery_rejects_unrecorded_reason_without_mutating_state():
    gateway = ScriptedGateway([])
    session = make_session(gateway)
    conversation = session.conversation

    try:
        session.recover("retry-for-more-budget")
    except ValueError as exc:
        assert "recorded recovery reason" in str(exc)
    else:
        raise AssertionError("unrecorded recovery reason was accepted")

    assert session.conversation is conversation
    assert session.budget.snapshot().recoveries == 0


def test_recovery_preserves_tool_deduplication_identity():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}, call_id="original"),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
        tool_call_response("read_file", {"path": "a.py"}, call_id="after-recovery"),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, model_turns=8)
    session.explore()
    session.recover("polluted-transcript")

    result = session.explore()

    assert result.budget.tool_calls == 1
    assert result.budget.tool_rejections == 1
    assert "replayed_duplicate" in json.dumps(session.conversation.events)


def test_failed_recovery_admission_preserves_prior_observable_state():
    gateway = ScriptedGateway([])
    session = make_session(gateway, recoveries=1)
    session.recover("context-pressure")
    prior_state = session.state
    prior_conversation = session.conversation
    prior_checkpoint = session.latest_checkpoint

    with pytest.raises(BudgetExhausted, match="recovery limit exhausted"):
        session.recover("context-pressure")

    assert session.state is prior_state
    assert session.conversation is prior_conversation
    assert session.latest_checkpoint is prior_checkpoint
    assert session.budget.snapshot().recoveries == 1


def test_no_progress_guard_requests_checkpoint_instead_of_final_report():
    repeated = tool_call_response("read_file", {"path": "a.py"}, call_id="repeat")
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}, call_id="first"),
        repeated,
        repeated,
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
        invalid_response('{"obligation_updates":[]}'),
    ])
    session = make_session(gateway, tool_calls=4, model_turns=8)

    result = session.explore()

    assert result.state.value == "checkpoint"
    assert result.budget.tool_calls == 1
    assert result.budget.model_turns == 5
    assert gateway.requests[3].tools_enabled is False
    assert "not a final report" in gateway.requests[3].messages.lower()
    assert gateway.requests[3].messages_contain(
        "Immediate compaction after validation: no."
    )
    assert len(gateway.requests) == 5
    assert gateway.requests[4].tools_enabled is False
    assert gateway.requests[4].messages_contain("Exploration is stopping, not restarting")
    session.finalize()
    assert len(gateway.requests) == 5


def test_invalid_checkpoint_projects_without_spending_accounting_reserve():
    repeated = tool_call_response("read_file", {"path": "a.py"}, call_id="repeat")
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}, call_id="first"),
        repeated,
        repeated,
    ])
    session = make_session(gateway, tool_calls=4, model_turns=4)

    result = session.explore()

    assert result.state.value == "checkpoint"
    assert result.degraded is True
    assert result.budget.model_turns == 3
    assert result.budget.tool_calls == 1
    assert len(gateway.requests) == 3
    assert session.budget.remaining_model_turns() == 1


def test_checkpoint_attaches_only_successful_retained_evidence_ids():
    claimed = "evidence:not-retained"
    checkpoint = checkpoint_response(inspected=[], unresolved=["OB-tests"])
    raw = json.loads(checkpoint.text)
    raw["evidence_ids"] = [claimed]
    raw["evidence_by_obligation"] = {"OB-code": [claimed]}
    checkpoint = ModelTurnResult(**{**checkpoint.__dict__, "text": json.dumps(raw)})
    gateway = ScriptedGateway([checkpoint])
    session = make_session(gateway)

    result = session.explore()

    assert claimed not in result.checkpoint.evidence_ids
    assert dict(result.checkpoint.obligation_statuses)["OB-code"].value == "pending"


def test_checkpoint_collects_only_evidence_backed_candidate_objects():
    executor_result = {
        "tool": "read_file",
        "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    checkpoint = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])
    raw = json.loads(checkpoint.text)
    raw["new_candidates"] = [
        {
            "candidate_id": "candidate-code",
            "root_cause_fingerprint": "root:candidate-code",
            "claim": "The changed branch skips the cancellation state.",
            "affected_location": "a.py:4",
            "causal_chain": "The changed state reaches invalid branch in a switch without a matching arm.",
            "severity": "major",
            "category": "correctness",
            "supporting_evidence_ids": [evidence_id],
            "related_obligation_ids": ["OB-code"],
            "consequence_support": reachable_consequence_support(
                outcome="Cancelled work is shown as active",
            ),
            "user_visible_consequence": "Cancelled work is shown as active.",
            "manual_validation": "Run the cancellation-state test.",
        },
        {
            "candidate_id": "candidate-forged",
            "root_cause_fingerprint": "root:candidate-forged",
            "claim": "A claim without retained evidence.",
            "affected_location": "a.py:5",
            "causal_chain": "Unsupported.",
            "supporting_evidence_ids": ["evidence:not-retained"],
            "related_obligation_ids": ["OB-code"],
        },
    ]
    checkpoint = ModelTurnResult(**{
        **checkpoint.__dict__,
        "text": json.dumps(raw),
    })
    repaired = ModelTurnResult(**{
        **checkpoint.__dict__,
        "text": json.dumps({
            **raw,
                "new_candidates": [raw["new_candidates"][0]],
        }),
    })
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint,
        repaired,
        repaired,
    ])
    session = make_session(gateway)

    result = session.explore()

    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert tuple(item.candidate_id for item in session.candidate_findings) == (
        "candidate-code",
    )
    candidate = session.candidate_findings[0]
    assert candidate.supporting_evidence_ids == (evidence_id,)
    assert candidate.related_obligation_ids == ("OB-code",)
    assert candidate.collector_session_id == "S1"
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns
    assert result.degraded is False


def test_tool_result_enters_conversation_only_after_evidence_redaction():
    secret = "supersecretvalue"

    def execute_tool(name, arguments):
        return {
            "tool": name,
            "status": "ok",
            "result": {"content": f"token={secret}\npublic"},
        }

    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, execute_tool=execute_tool)

    session.explore()

    retained = json.dumps(session.conversation.events) + repr(session.evidence_store.snapshot())
    assert secret not in retained
    assert "[REDACTED_VALUE]" in retained


def test_multi_path_diff_retains_separate_path_evidence_slices():
    def execute_tool(name, arguments):
        return {
            "tool": name,
            "status": "ok",
            "result": {"patches": [
                {"path": path, "status": "ok", "patch": f"+changed {path}"}
                for path in arguments["paths"]
            ]},
        }

    gateway = ScriptedGateway([
        tool_call_response("read_pr_diff", {"paths": ["a.py", "tests/test_a.py"]}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, execute_tool=execute_tool)

    session.explore()

    records = session.evidence_store.snapshot().records
    assert {record.source_path for record in records} == {"a.py", "tests/test_a.py"}
    tool_events = [
        item for item in session.conversation.events if item.get("kind") == "tool_result"
    ]
    assert len(json.loads(tool_events[-1]["content"])["evidence_slices"]) == 2


def test_tool_deduplication_retains_only_sanitized_evidence_records():
    secret = "raw-dedup-secret"

    def execute_tool(name, arguments):
        return {
            "tool": name,
            "status": "ok",
            "result": {"content": f"token={secret}"},
        }

    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"]),
    ])
    session = make_session(gateway, execute_tool=execute_tool)

    session.explore()

    retained = tuple(session._successful_requests.values())
    assert retained
    assert all(isinstance(record, EvidenceRecord) for record in retained)
    assert secret not in repr(retained)


def test_inspected_path_alone_cannot_cover_any_obligation_scope():
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint_response(inspected=["a.py"], unresolved=[]),
    ])
    session = make_session(gateway)

    result = session.explore()
    statuses = dict(result.checkpoint.obligation_statuses)

    assert statuses["OB-code"].value == "pending"
    assert statuses["OB-tests"].value == "pending"


def test_declared_evidence_cannot_cover_an_unrelated_obligation_scope():
    executor_result = {
        "tool": "read_file", "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    checkpoint = checkpoint_response(inspected=[], unresolved=[])
    raw = json.loads(checkpoint.text)
    raw["evidence_by_obligation"] = {"OB-tests": [evidence_id]}
    checkpoint = ModelTurnResult(**{**checkpoint.__dict__, "text": json.dumps(raw)})
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint,
    ])

    result = make_session(gateway).explore()

    assert dict(result.checkpoint.obligation_statuses)["OB-tests"].value == "pending"
    assert "OB-tests" in result.checkpoint.unknowns


def test_model_cannot_remove_a_deterministic_mandatory_gap():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=[]),
    ])

    result = make_session(gateway).explore()

    assert set(result.checkpoint.unknowns) == {"OB-code", "OB-tests"}
    assert result.checkpoint.proposed_next_actions == ()


def test_unscoped_obligation_requires_matching_evidence_category():
    executor_result = {
        "tool": "read_file", "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    obligation = CoverageObligation(
        obligation_id="OB-unscoped", origin="test", subject="repository",
        required_evidence_categories=("tool-result",),
    )
    assignment = SpecialistAssignment(
        assignment_id="assignment-unscoped", objective="Review repository evidence",
        primary_obligation_ids=("OB-unscoped",),
    )
    checkpoint = checkpoint_response(inspected=[], unresolved=[])
    raw = json.loads(checkpoint.text)
    raw["obligation_updates"] = [{
        "target": "O1", "disposition": "covered", "reason": "Verified.",
        "evidence_ids": [evidence_id], "next_actions": [],
    }]
    checkpoint = ModelTurnResult(**{**checkpoint.__dict__, "text": json.dumps(raw)})
    gateway = ScriptedGateway([
        tool_call_response(
            "read_file", {"path": "a.py", "obligation_ids": ["OB-unscoped"]},
        ),
        checkpoint,
    ])

    result = make_session(
        gateway, obligations=(obligation,), assignment=assignment,
    ).explore()

    assert dict(result.checkpoint.obligation_statuses)["OB-unscoped"].value == "pending"
    assert result.checkpoint.obligation_assessments[0].disposition.value == "covered"


def test_session_consumes_task_three_assignment_contract():
    assignment = Assignment(
        id="task-three", title="Implementation review", objective="Review behavior",
        obligation_ids=("OB-code", "OB-tests"), recipe_ids=(), lenses=("correctness",),
        seed_paths=("a.py",), boundary_paths=("a.py",),
        expected_evidence=("implementation", "tests"), estimated_turns=2,
        priority="normal", primary_obligation_ids=("OB-code", "OB-tests"),
    )
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code", "OB-tests"]),
    ])

    result = make_session(gateway, assignment=assignment).explore()

    assert result.state.value == "checkpoint"
    assert "task-three" in gateway.requests[0].messages
    assert "correctness" in gateway.requests[0].messages


def test_finalization_preserves_checkpoint_when_disposition_response_invalid():
    gateway = ScriptedGateway([
        checkpoint_response(inspected=[], unresolved=["OB-code"]),
        invalid_response("invalid accounting"),
    ])
    session = make_session(gateway)
    session.explore()

    result = session.finalize()

    assert result.degraded is False
    assert result.report["source"] == "checkpoint-finalization"
    assert result.report["unknowns"] == ["OB-code", "OB-tests"]
    assert len(gateway.requests) == 2
    assert result.report["obligation_disposition_passes"][0]["status"] == "invalid"


def _session_with_retained_candidate(final_responses):
    executor_result = {
        "tool": "read_file",
        "status": "ok",
        "result": {"content": "contents:a.py"},
    }
    evidence_id = canonical_evidence_key(
        "read_file", {"path": "a.py"}, executor_result,
    )
    checkpoint = checkpoint_response(inspected=["a.py"], unresolved=["OB-tests"])
    raw = json.loads(checkpoint.text)
    raw["new_candidates"] = [{
        "candidate_id": "candidate-code",
        "root_cause_fingerprint": "root:candidate-code",
        "claim": "The changed branch skips the cancellation state.",
        "affected_location": "a.py:4",
        "causal_chain": "The changed state reaches invalid branch in a switch without a matching arm.",
        "severity": "major",
        "category": "correctness",
        "supporting_evidence_ids": [evidence_id],
        "related_obligation_ids": ["OB-code"],
        "consequence_support": reachable_consequence_support(
            outcome="Cancelled work is shown as active",
        ),
        "user_visible_consequence": "Cancelled work is shown as active.",
        "manual_validation": "Run the cancellation-state test.",
    }]
    checkpoint = ModelTurnResult(**{
        **checkpoint.__dict__,
        "text": json.dumps(raw),
    })
    gateway = ScriptedGateway([
        tool_call_response("read_file", {"path": "a.py"}),
        checkpoint,
        *final_responses,
    ])
    session = make_session(gateway)
    session.explore()
    return session, gateway


def test_checkpoint_admission_failure_keeps_already_admitted_candidate():
    """A transport fallback does not turn a retained candidate into loss."""
    session, _gateway = _session_with_retained_candidate([
        TimeoutError("checkpoint provider timed out"),
    ])

    result = session.request_checkpoint("controller-request")

    assert result.checkpoint.candidate_finding_ids == ("candidate-code",)
    assert "candidate-retention-unknown" not in result.checkpoint.unknowns


def test_finalization_preserves_retention_unknown_as_degraded_checkpoint_state():
    session, _gateway = _session_with_retained_candidate([])
    session.latest_checkpoint = session._checkpoint_with_retention_unknown(
        session.latest_checkpoint,
    )

    result = session.finalize()

    assert result.degraded is True
    assert result.report["source"] == "checkpoint-finalization"
    assert "candidate-retention-unknown" in result.report["unknowns"]


def test_expired_lease_refuses_exploration_and_finalization_requests():
    lease = SessionLease(RunPhase.FOLLOWUP, deadline_at=0.0)
    explore_gateway = ScriptedGateway([])
    explore_session = make_session(explore_gateway, lease=lease)

    with pytest.raises(TimeoutError, match="session lease expired"):
        explore_session.explore()

    finalize_gateway = ScriptedGateway([])
    finalize_session = make_session(finalize_gateway, lease=lease)
    with pytest.raises(TimeoutError, match="session lease expired"):
        finalize_session.finalize()

    assert explore_gateway.requests == []
    assert finalize_gateway.requests == []
