import pytest

from pr_reviewer.specialist_runtime.adjudication import build_review_notes, merge_accepted_findings
from pr_reviewer.specialist_runtime.controller import _partial_critic_result, _validated_critic_result
from test_specialist_runtime_adjudication import CHANGED_FILES, _adjudicate, _candidate, _obligations, _store


def _setup():
    store, primary = _store()
    extra = store.add_tool_result(
        session_id="session-1", tool="read_file", arguments={"path": "eslint.config.js"},
        result={"status": "ok", "content": "lint()"}, category="implementation",
    ).id
    target = _candidate("target", evidence_ids=(primary, extra))
    source = _candidate("source", evidence_ids=(primary,), claim="Retries can double writes",
                        consequence="A user write can be persisted twice.",
                        manual_validation="Retry after a timeout and check the number of writes.")
    return store, primary, extra, target, source


def _note(review, store):
    note, = build_review_notes(review, store, obligations=_obligations(), changed_files=CHANGED_FILES)
    return note


@pytest.mark.parametrize("cross_batch", [False, True])
def test_critic_can_combine_presentation_without_losing_original_evidence(cross_batch):
    store, primary, extra, target, source = _setup()
    presentation = {
        "claim": "One retry can store two identical records.",
        "user_visible_consequence": "A single user action may be persisted twice.",
        "manual_validation": "Simulate an ambiguous response, retry, and count the writes.",
        "causal_chain": "After an ambiguous response, the retry repeats the original write.",
        "supporting_evidence_ids": [primary],
    }
    merge = {"candidate_id": "source", "action": "merge", "target_id": "target",
             "merge_basis": {"same_fix": "Use an idempotency key to deduplicate retry writes.",
                             "source_evidence_id": primary, "target_evidence_id": primary},
             "merged_presentation": presentation}
    keep = {"candidate_id": "target", "action": "keep"}
    candidates = (source, target)
    rows, missing = _partial_critic_result([keep, merge], candidates)
    assert not missing
    decisions = _validated_critic_result(rows, candidates)
    if cross_batch:
        before = _adjudicate(candidates, [keep, {"candidate_id": "source", "action": "keep"}], store)
        assert len(before.accepted) == 2
        review = merge_accepted_findings(before, decisions, store)
    else:
        review = _adjudicate(candidates, decisions, store)
    finding, = review.accepted
    assert set(finding.supporting_evidence_ids) == {primary, extra}
    assert set(finding.contributor_candidate_ids) == {"target", "source"}
    assert len(finding.manual_validations) == 2
    note = _note(review, store)
    assert note.fingerprint == finding.root_cause_fingerprint
    assert note.evidence_ids == (primary,)
    assert "eslint.config.js" not in note.markdown
    for key in ("claim", "user_visible_consequence", "manual_validation", "causal_chain"):
        assert presentation[key] in note.markdown
    assert source.manual_validation not in note.markdown


@pytest.mark.parametrize("selection", ["primary", "extra", "foreign", "empty"])
def test_keep_prunes_only_valid_evidence_subsets_without_rewriting_claim(selection):
    store, primary, extra, target, _ = _setup()
    ids = {"primary": [primary], "extra": [extra], "foreign": ["not-a-contributor"], "empty": []}
    row = {"candidate_id": "target", "action": "keep", "supporting_evidence_ids": ids[selection],
           "merged_presentation": {"claim": "Fabricated replacement"}}
    review = _adjudicate((target,), _validated_critic_result([row], (target,)), store)
    note = _note(review, store)
    assert target.claim in note.markdown
    assert "Fabricated replacement" not in note.markdown
    assert primary in note.evidence_ids
    assert (extra not in note.evidence_ids) == (selection == "primary")


def test_invalid_merge_presentation_cannot_change_severity_or_discard_finding():
    store, primary, _, target, source = _setup()
    row = {"candidate_id": "source", "action": "merge", "target_id": "target",
           "merge_basis": {"same_fix": "Use an idempotency key to deduplicate retry writes.",
                           "source_evidence_id": primary, "target_evidence_id": primary},
           "merged_presentation": {"claim": "Unsupported", "severity": "blocker",
                                   "supporting_evidence_ids": [primary]}}
    review = _adjudicate((source, target), [row, {"candidate_id": "target", "action": "keep"}], store)
    note = _note(review, store)
    assert target.claim in note.markdown and "Unsupported" not in note.markdown
    assert note.severity == target.severity
