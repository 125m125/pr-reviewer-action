from dataclasses import replace

import pytest

from pr_reviewer.specialist_runtime.cli import _degradation_summary_rows
from pr_reviewer.specialist_runtime.investigations import InvestigationLedger
from pr_reviewer.specialist_runtime.negotiation import NegotiationError, select_compact_followup_wave
from pr_reviewer.specialist_runtime.types import InvestigationLead
from test_specialist_runtime_negotiation import state_for


def _state():
    ledger = InvestigationLedger("head")
    for i in range(5):
        ledger.open("A1", question=f"Question {i}", next_action="Read caller",
                    affected_paths=(f"file{i}.py",), source_key=("question", str(i)))
    records = ledger.snapshot().investigations
    leads = tuple(InvestigationLead(
        item.investigation_id, item.question, item.affected_paths, (), item.next_action,
        "none", "S1", kind="investigation", investigation_id=item.investigation_id,
    ) for item in records)
    return replace(state_for(covered=("OB1", "OB2"), investigation_leads=leads),
                   investigations=records, eligible_investigation_ids=frozenset(i.investigation_id for i in records))


def _action(kind, target, **kwargs):
    return {"target": target, "kind": kind, "reason": "Independent check.", **kwargs}


def test_administrative_decisions_do_not_consume_slots_or_reuse_merge_survivor():
    diagnostics = []
    proposal = select_compact_followup_wave({"actions": [
        _action("merge", "I1", merge_into="I2"),
        _action("new_session", "I2"),
        _action("new_session", "I3"),
        _action("dismiss", "I4"),
        _action("dismiss", "I5"),
    ]}, _state(), limit=2, conflicts=lambda _: set(),
       diagnose=lambda *row: diagnostics.append(row))
    assert [item.investigation_id for item in proposal.actions] == ["I1", "I4", "I5", "I3"]
    assert diagnostics[0][:2] == (1, "target_conflict")
    assert not proposal.deferred


def test_unknown_gaps_can_be_retired_together():
    proposal = select_compact_followup_wave({"actions": [
        _action("record_unknown", "I1"), _action("record_unknown", "I2"),
    ]}, _state(), limit=2, conflicts=lambda _: set())
    assert {item.investigation_id for item in proposal.actions} == {"I1", "I2"}


def test_rejected_action_reasons_retained_and_recovery_identified():
    diagnostics = []
    with pytest.raises(NegotiationError, match="no feasible actions"):
        select_compact_followup_wave({"actions": [
            _action("dismiss", "I2", action_revision=42), _action("resume", "I42"),
        ]}, _state(), limit=2, conflicts=lambda _: set(), diagnose=lambda *row: diagnostics.append(row))
    assert len(diagnostics) == 2
    assert "action_revision" in diagnostics[0][2]
    assert "I42" in diagnostics[1][2]
    rows = _degradation_summary_rows({"events": [{"kind": "recovery", "payload": {
        "component": "negotiator", "action": "deterministic-fallback",
        "selected": "new_session", "investigation_id": "I23", "reason": "no feasible actions",
    }}]})
    assert "recovered" in rows[0][1] and "I23" in rows[0][1]
