import pytest

from pr_reviewer.specialist_runtime import investigations


def test_repeated_question_after_expansion_reuses_only_exact_registered_scopes():
    ledger = investigations.InvestigationLedger("head")

    def ask(*paths):
        return ledger.open("owner", question="Who reads it?", next_action="Read caller",
                           affected_paths=paths, source_key=("question", "owner", "who reads it?", *sorted(paths)))

    initial = ask("setting.py")
    expanded = ledger.update("owner", initial.investigation_id, initial.revision,
                             additional_paths=("caller.py",))
    assert ask("caller.py", "setting.py") is expanded
    assert ask("setting.py") is expanded
    assert ask("caller.py") != expanded
    assert ask("setting.py", "other.py") != expanded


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


def test_exhausted_attempt_does_not_consume_sibling_or_reopen_by_rephrasing():
    ledger = investigations.InvestigationLedger("head")
    first = ledger.open("owner", question="Can the caller retry?", next_action="Read caller",
                        affected_paths=("changed.py",), obligation_ids=("O1",))
    sibling = ledger.open("owner", question="Is the default unchanged?", next_action="Read default",
                          affected_paths=("changed.py",), obligation_ids=("O1",))
    attempt = ledger.claim(first.investigation_id, first.revision, "owner")
    updated = ledger.update("owner", first.investigation_id, first.revision, next_action="Inspect caller")
    exhausted = ledger.finish(attempt, completed=True)
    assert exhausted.status == "exhausted"
    assert not ledger.eligible(exhausted)
    assert ledger.eligible(sibling)
    with pytest.raises(ValueError, match="new evidence"):
        ledger.update("owner", first.investigation_id, exhausted.revision, status="open",
                      next_action=updated.next_action)
    resumed = ledger.update(
        "owner", first.investigation_id, exhausted.revision, status="open",
        next_action="Inspect docs/retry.md for the documented caller.", supporting_paths=("docs/retry.md",),
    )
    assert ledger.eligible(resumed)



def test_failed_handoff_releases_the_claim_and_restores_ownership():
    ledger = investigations.InvestigationLedger("head")
    question = ledger.open("owner", question="Can retry replay the write?", next_action="Read caller",
                           affected_paths=("changed.py",), evidence_ids=("E1",))
    attempt = ledger.claim(question.investigation_id, question.revision, "child")
    assert ledger.get(question.investigation_id).owner_assignment_id == "child"
    assert not ledger.eligible(ledger.get(question.investigation_id))
    recovered = ledger.finish(attempt, completed=False)
    assert recovered.owner_assignment_id == "owner"
    assert recovered.evidence_ids == ("E1",)
    assert ledger.eligible(recovered)
    assert ledger.snapshot().attempts[0].outcome == "launch_failed"
