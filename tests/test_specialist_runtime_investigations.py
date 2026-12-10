import pytest

from pr_reviewer.specialist_runtime import investigations


def test_legacy_projections_keep_independent_actions_and_supporting_paths():
    ledger = investigations.InvestigationLedger("head")
    first = ledger.open(
        "owner", question="Who reads the setting?", next_action="Read caller",
        affected_paths=("changed.py",), supporting_paths=("caller.py",),
        obligation_ids=("O1",), evidence_ids=("E1", "E1"),
        source_key=("lead", "L1"),
    )
    second = ledger.open(
        "owner", question="Is the fallback exercised?", next_action="Read tests",
        affected_paths=("changed.py",), obligation_ids=("O1",),
        source_key=("obligation", "owner", "O1", "read tests"),
    )
    assert first.investigation_id == "I1"
    assert first.affected_paths == ("changed.py",)
    assert first.supporting_paths == ("caller.py",)
    assert first.evidence_ids == ("E1",)
    answered = ledger.update(
        "owner", first.investigation_id, first.revision,
        status="answered", conclusion="The caller defaults to true.",
    )
    assert answered.next_action == ""
    assert ledger.snapshot().investigations == (answered, second)


def test_repeated_operation_and_attempt_are_idempotent():
    ledger = investigations.InvestigationLedger("head")
    fields = dict(question="Did the default change?", next_action="Inspect caller",
                  affected_paths=("changed.py",), source_key=("lead", "L1"))
    first = ledger.open("owner", **fields)
    assert ledger.open("owner", **fields) is first
    with pytest.raises(ValueError, match="owner"):
        ledger.update("foreign", first.investigation_id, first.revision, next_action="Read other code")
    updated = ledger.update("owner", first.investigation_id, first.revision, evidence_ids=("E1",))
    with pytest.raises(ValueError, match="revision"):
        ledger.update("owner", first.investigation_id, first.revision, evidence_ids=("E2",))
    attempt = ledger.claim(updated.investigation_id, updated.revision, "owner")
    assert ledger.claim(updated.investigation_id, updated.revision, "owner") is attempt
    with pytest.raises(ValueError, match="executing"):
        ledger.claim(updated.investigation_id, updated.revision, "foreign")
    assert ledger.snapshot().attempts == (attempt,)
