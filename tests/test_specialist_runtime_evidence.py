"""Evidence provenance and immutable wave-snapshot behavior."""

from dataclasses import replace

import pytest

from pr_reviewer.specialist_runtime.evidence import (
    EvidenceProvenance,
    EvidenceStore,
    canonical_evidence_key,
)
from pr_reviewer.line_windows import bound_line_payload
from pr_reviewer.tool_executors import read_file


def test_explicit_file_window_retains_complete_evidence_and_coordinates(tmp_path):
    path = "source.py"
    lines = [f"line {number}\n" for number in range(1, 460)]
    (tmp_path / path).write_text("".join(lines), encoding="utf-8")
    page = read_file(path, tmp_path, offset=100, limit=110)
    record = EvidenceStore().add_tool_result(
        session_id="S1", tool="read_file",
        arguments={"path": path, "offset": 100, "limit": 110},
        result={"status": "ok", "result": page},
    )
    assert record.content == "".join(lines[99:209])
    assert record.truncated is False
    assert record.source_range == {
        "offset": 100, "lines": 110, "total_lines": 459,
        "has_more": True, "next_offset": 210, "truncated": False,
    }


def test_serialized_clipping_is_not_reused_as_complete_evidence(tmp_path):
    (tmp_path / "source.py").write_text("first\n" + "$" * 200 + "\n", encoding="utf-8")
    clipped = bound_line_payload(read_file("source.py", tmp_path), 180)
    complete = read_file("source.py", tmp_path, limit=1)
    assert clipped["content"] == complete["content"] == "first\n"
    assert clipped["range"]["truncated"] is True
    store = EvidenceStore()
    retained = [
        store.add_tool_result(
            session_id="S1", tool="read_file", arguments={"path": "source.py"},
            result={"status": "ok", "result": payload},
        )
        for payload in (complete, clipped)
    ]
    assert [record.truncated for record in retained] == [False, True]
    assert retained[0].id != retained[1].id


def test_serialized_budget_does_not_keep_a_fragment_of_a_physical_line():
    payload = {
        "content": "first\nshort\u2028" + "x" * 200 + "\n",
        "range": {"offset": 1, "lines": 2, "truncated": False},
    }
    result = bound_line_payload(payload, 140)
    assert result["content"] == "first\n"
    assert result["range"]["next_offset"] == 2
    assert result["range"]["truncated"] is True


@pytest.mark.parametrize("executor_redacted", [False, True])
def test_redaction_that_collapses_source_lines_is_not_complete_evidence(tmp_path, executor_redacted):
    source = "first\nBearer\nabcdefghijklmnopqrstuv\nlast\n"
    payload = {"content": source, "range": {"offset": 1, "lines": 4}}
    if executor_redacted:
        (tmp_path / "source.py").write_text(source, encoding="utf-8")
        payload = read_file("source.py", tmp_path)
    record = EvidenceStore().add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "source.py"},
        result={"status": "ok", "result": payload},
    )
    assert "abcdefghijklmnopqrstuv" not in record.content
    assert record.truncated is True
    assert record.source_range is None


def test_retention_truncation_does_not_advertise_original_file_coordinates():
    store = EvidenceStore(max_content_bytes=12)
    record = store.add_tool_result(session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "12345678901234567890\nsecond\n",
                "range": {"offset": 258, "lines": 2, "has_more": False, "truncated": False}}})
    assert record.truncated is True
    assert record.source_range is None


def test_duplicate_success_reuses_evidence_without_claiming_independence():
    store = EvidenceStore()

    first = store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
    )
    second = store.add_tool_result(
        session_id="S2",
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
    )

    assert second.id == first.id
    assert second.collector_session_id == "S1"
    assert "S2" in second.imported_by
    assert second.is_usable_for_coverage is True


def test_duplicate_success_retains_distinct_collection_events():
    store = EvidenceStore()

    first, first_collection = store.add_tool_result_with_collection(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "same"}},
    )
    second, second_collection = store.add_tool_result_with_collection(
        session_id="S2", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "same"}},
    )

    assert first.id == second.id
    assert first_collection.id != second_collection.id
    assert first_collection.session_id == "S1"
    assert second_collection.session_id == "S2"
    assert {
        item.id for item in store.snapshot().collections
    } == {first_collection.id, second_collection.id}


def test_canonical_key_normalizes_request_identity_and_redacts_before_hashing():
    first = canonical_evidence_key(
        "read_file",
        {"path": "./src\\main.py", "limit": 5},
        {"status": "ok", "result": {"content": "token=supersecretvalue"}},
    )
    second = canonical_evidence_key(
        "read_file",
        {"limit": 5, "path": "src/main.py"},
        {"status": "ok", "result": {"content": "token=anothersecretvalue"}},
    )

    assert first == second


def test_failed_tool_calls_are_retained_but_not_canonical_coverage_evidence():
    store = EvidenceStore()

    failed = store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "missing.py"},
        result={"status": "error", "error": "not found"},
    )

    assert failed.is_usable_for_coverage is False
    assert store.lookup_canonical(failed.canonical_key) is None
    assert store.snapshot().records == (failed,)


def test_evidence_retains_redaction_and_truncation_state():
    store = EvidenceStore(max_content_bytes=10)

    record = store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "secrets.txt"},
        result={"status": "ok", "result": {"content": "token=supersecretvalue\nmore"}},
    )

    assert record.redacted is True
    assert record.truncated is True
    assert "supersecretvalue" not in record.content


@pytest.mark.parametrize("metadata", (
    {"range": {"truncated": True}},
    {"truncated": True},
))
def test_diff_evidence_retains_executor_range_truncation(metadata):
    store = EvidenceStore()

    record = store.add_tool_result(
        session_id="S1", tool="read_pr_diff", arguments={"path": "src/app.py"},
        result={
            "status": "ok",
            "result": {
                "path": "src/app.py", "patch": "@@ -1 +1 @@\n-old\n+new\n",
                **metadata,
            },
        },
    )

    assert record.truncated is True


def test_repository_evidence_preserves_dynamic_secret_reference_semantics():
    store = EvidenceStore()
    source = 'return f"Webhook failed; api_token={api_token}"'

    record = store.add_tool_result(
        session_id="S1",
        tool="read_pr_diff",
        arguments={"path": "evals/dogfood_canaries/repository_access.py"},
        result={"status": "ok", "result": {"content": source}},
    )

    assert record.content == source
    assert record.redacted is False


def test_repository_evidence_marks_controller_source_redaction():
    store = EvidenceStore()

    record = store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "config.py"},
        result={
            "status": "ok",
            "result": {"content": 'api_token="super_secret_literal_value_12345"'},
        },
    )

    assert record.content == 'api_token="[REDACTED_VALUE]"'
    assert record.redacted is True
    assert record.redaction_types == ("controller-source-value",)


def test_wave_snapshot_does_not_change_when_store_grows():
    store = EvidenceStore()
    store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
    )
    snapshot = store.snapshot()

    store.add_tool_result(
        session_id="S3",
        tool="read_file",
        arguments={"path": "b.py"},
        result={"status": "ok", "result": {"content": "y = 2"}},
    )

    assert snapshot.get_by_path("b.py") == ()


def test_snapshot_preserves_content_ceiling_and_allows_explicit_override():
    snapshot = EvidenceStore(max_content_bytes=100).snapshot()
    for override, expected_prefix in ((None, 100), (40, 40)):
        store = EvidenceStore.from_snapshot(snapshot, max_content_bytes=override)
        record = store.add_tool_result(
            session_id="S1", tool="read_file", arguments={"path": "a.py"},
            result={"status": "ok", "result": {"content": "x" * 200}},
        )
        assert record.truncated
        assert record.content == "x" * expected_prefix + "\n[truncated]"


def test_snapshot_remains_immutable_when_later_session_imports_existing_evidence():
    store = EvidenceStore()
    first = store.add_tool_result(
        session_id="S1",
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(head_sha="head-a", retrieved_at=100.0, max_age_hours=1),
    )
    snapshot = store.snapshot()

    store.add_tool_result(
        session_id="S2",
        tool="read_file",
        arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(head_sha="head-a", retrieved_at=200.0, max_age_hours=1),
        now=200.0,
    )

    assert snapshot.records[0].imported_by == ("S1",)
    assert snapshot.records[0].provenance.retrieved_at == 100.0
    assert store.lookup_canonical(first.id, now=200.0).imported_by == ("S1", "S2")


def test_retained_evidence_redacts_nested_arguments_and_url_metadata():
    store = EvidenceStore()
    secret = "supersecretvalue"
    record = store.add_tool_result(
        session_id="S1",
        tool="web_fetch",
        arguments={
            "credentials": {"token": secret},
            "url": f"https://alice:{secret}@Docs.Example.com/api?access_token={secret}&page=1",
        },
        result={"status": "ok", "result": {"content": "public"}},
        provenance=EvidenceProvenance(
            original_url=f"https://alice:{secret}@docs.example.com/original?token={secret}",
            final_url=f"https://bob:{secret}@docs.example.com/final?api_key={secret}",
        ),
    )

    retained = "\n".join((
        record.arguments,
        record.source_identity,
        record.provenance.original_url or "",
        record.provenance.final_url or "",
        record.canonical_key,
        repr(store.snapshot()),
    ))
    assert secret not in retained
    assert "alice@" not in retained
    assert "bob@" not in retained
    assert record.redacted is True


def test_head_policy_rule_and_final_source_changes_prevent_canonical_reuse():
    store = EvidenceStore()
    baseline = EvidenceProvenance(
        head_sha="head-a",
        policy_hash="policy-a",
        policy_rule_id="rule-a",
        final_url="https://docs.example.com/v1",
    )
    first = store.add_tool_result(
        session_id="S1", tool="web_fetch", arguments={"url": "https://docs.example.com/v1"},
        result={"status": "ok", "result": {"content": "same"}}, provenance=baseline,
    )

    for index, provenance in enumerate((
        replace(baseline, head_sha="head-b"),
        replace(baseline, policy_hash="policy-b"),
        replace(baseline, policy_rule_id="rule-b"),
        replace(baseline, final_url="https://docs.example.com/v2"),
    ), start=2):
        record = store.add_tool_result(
            session_id=f"S{index}", tool="web_fetch", arguments={"url": "https://docs.example.com/v1"},
            result={"status": "ok", "result": {"content": "same"}}, provenance=provenance,
        )
        assert record.id != first.id
        assert record.collector_session_id == f"S{index}"


def test_expired_evidence_is_refetched_but_fresh_retrieval_time_does_not_change_identity():
    store = EvidenceStore()
    first = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(retrieved_at=1_000.0, max_age_hours=1), now=2_000.0,
    )
    reused = store.add_tool_result(
        session_id="S2", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(retrieved_at=2_000.0, max_age_hours=1), now=2_000.0,
    )
    before_stale_import = store.snapshot()
    assert store.lookup_canonical(first.id, now=5_000.0) is None
    with pytest.raises(ValueError, match="not reusable"):
        store.import_into_session("S3", first.id, now=5_000.0)
    refreshed = store.add_tool_result(
        session_id="S4", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(retrieved_at=5_000.0, max_age_hours=1), now=5_000.0,
    )

    assert reused.id == first.id
    assert before_stale_import.records[0].imported_by == ("S1", "S2")
    assert refreshed.id != first.id
    assert refreshed.collector_session_id == "S4"


def test_provenance_and_evidence_relationships_are_immutable_values():
    store = EvidenceStore()
    prior = store.add_tool_result(
        session_id="S0", tool="read_file", arguments={"path": "old.py"},
        result={"status": "ok", "result": {"content": "old"}},
    )
    supersedes = [prior.id]
    contradicts = [prior.id]
    record = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(head_sha="head-a", policy_hash="policy-a"),
        supersedes=supersedes, contradicts=contradicts,
    )
    supersedes.append("caller-mutation")
    contradicts.append("caller-mutation")

    assert record.supersedes == (prior.id,)
    assert record.contradicts == (prior.id,)
    assert record.provenance.head_sha == "head-a"


def test_age_governed_evidence_without_timestamp_is_not_reusable_from_any_path():
    store = EvidenceStore()
    original = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(max_age_hours=1), now=100.0,
    )
    snapshot = store.snapshot()

    assert store.lookup_canonical(original.id, now=100.0) is None
    with pytest.raises(ValueError, match="not reusable"):
        store.import_into_session("S2", original.id, now=100.0)
    refreshed = store.add_tool_result(
        session_id="S3", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(max_age_hours=1), now=100.0,
    )

    assert snapshot.records[0].imported_by == ("S1",)
    assert refreshed.id != original.id


def test_explicit_non_url_source_is_sanitized_before_storage_and_identity():
    store = EvidenceStore()
    secret = "supersecretvalue"
    record = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "public"}},
        source=f"token={secret}",
    )

    retained = "\n".join((
        record.arguments, record.source_identity, record.canonical_key, repr(store.snapshot()),
    ))
    assert secret not in retained
    assert record.redacted is True


def test_unknown_or_secret_bearing_relationship_ids_are_rejected_without_recording_them():
    store = EvidenceStore()
    with pytest.raises(ValueError, match="known record"):
        store.add_tool_result(
            session_id="S1", tool="read_file", arguments={"path": "a.py"},
            result={"status": "ok", "result": {"content": "public"}},
            supersedes=("evidence:supersecretvalue",),
        )

    assert store.snapshot().records == ()


def test_relationships_retain_exact_refresh_and_failed_attempt_ids_for_snapshot_lookup():
    store = EvidenceStore()
    initial = store.add_tool_result(
        session_id="S1", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(retrieved_at=0.0, max_age_hours=1), now=0.0,
    )
    refreshed = store.add_tool_result(
        session_id="S2", tool="read_file", arguments={"path": "a.py"},
        result={"status": "ok", "result": {"content": "x = 1"}},
        provenance=EvidenceProvenance(retrieved_at=4_000.0, max_age_hours=1), now=4_000.0,
    )
    failed = store.add_tool_result(
        session_id="S3", tool="read_file", arguments={"path": "a.py"},
        result={"status": "error", "error": "not found"},
    )
    related = store.add_tool_result(
        session_id="S4", tool="read_file", arguments={"path": "b.py"},
        result={"status": "ok", "result": {"content": "y = 2"}},
        supersedes=(refreshed.id,), contradicts=(failed.id,),
    )
    snapshot = store.snapshot()

    assert refreshed.id != initial.id
    assert related.supersedes == (refreshed.id,)
    assert related.contradicts == (failed.id,)
    assert snapshot.get(related.supersedes[0]) == refreshed
    assert snapshot.get(related.contradicts[0]) == failed


def test_exported_canonical_key_sanitizes_non_url_source_before_hashing():
    first = canonical_evidence_key(
        "read_file", {"path": "a.py"}, {"status": "ok", "result": {"content": "x"}},
        source="token=supersecretvalue",
    )
    second = canonical_evidence_key(
        "read_file", {"path": "a.py"}, {"status": "ok", "result": {"content": "x"}},
        source="token=anothersecretvalue",
    )

    assert first == second
    assert "supersecretvalue" not in first
    assert "anothersecretvalue" not in first
def test_complete_diff_page_can_support_local_facts_without_implying_whole_file_coverage():
    page = dict(offset=3, lines=2, returned_lines=2, next_offset=5, has_more=True, truncated=True)
    store = EvidenceStore()

    def retain(**changes):
        return store.add_tool_result(
            session_id="s", tool="read_pr_diff", arguments={"path": "a.py", "offset": 3},
            result={"status": "ok", "result": {"patch": "+one\n+two\n", "range": {**page, **changes}}},
        )

    record = retain()
    assert record.truncated and record.has_intact_excerpt
    assert not retain(omitted_lines=[4]).has_intact_excerpt
    assert not retain(coordinates_unavailable=True).has_intact_excerpt
    assert not retain(next_offset=6).has_intact_excerpt
    assert not retain(returned_lines=1).has_intact_excerpt
    assert not replace(record, content="+one\n").has_intact_excerpt


def test_complete_web_passages_are_distinct_from_interrupted_downloads_and_omissions():
    def retain(**changes):
        selection = dict(excerpted=True, download_truncated=False, limitations=[],
                         matched_lines=1, returned_matches=1, omitted_matches=0,
                         passages=[{"start_line": 1, "end_line": 1, "source_start_line": 4, "source_end_line": 4}])
        return EvidenceStore().add_tool_result(
            session_id="s", tool="web_fetch", arguments={"url": "https://example.com/doc"},
            result={"status": "ok", "content": "quoted", "selection": {**selection, **changes}, "truncated": True},
        )

    assert retain().has_intact_excerpt and retain().truncated
    assert not retain(download_truncated=True).has_intact_excerpt
    assert not retain(omitted_matches=1).has_intact_excerpt
    assert not retain(limitations=["response budget"]).has_intact_excerpt
    assert not retain(passages=[]).has_intact_excerpt


def test_web_selection_survives_evidence_round_trip_and_changes_identity():
    from dataclasses import asdict
    selection = {'document_hash': 'a' * 64, 'excerpted': True, 'download_truncated': False,
        'passages': [{'start_line': 1, 'end_line': 1, 'source_start_line': 20, 'source_end_line': 20}],
        'limitations': []}
    store = EvidenceStore()
    first = store.add_tool_result(session_id='s', tool='web_fetch', arguments={'url': 'https://example.com/doc'},
        result={'status': 'ok', 'content': 'quoted', 'selection': selection, 'truncated': True})
    assert asdict(first)['selection'] == selection
    copied = EvidenceStore.from_snapshot(store.snapshot()).snapshot().records[0]
    assert copied.selection == selection
    second = store.add_tool_result(session_id='s', tool='web_fetch', arguments={'url': 'https://example.com/doc'},
        result={'status': 'ok', 'content': 'quoted', 'selection': {**selection, 'document_hash': 'b' * 64}, 'truncated': True})
    assert second.id != first.id


def test_retention_limit_cannot_leave_stale_selection_ranges():
    store = EvidenceStore(max_content_bytes=12)
    record = store.add_tool_result(session_id='s', tool='web_fetch', arguments={},
        result={'status': 'ok', 'content': 'first line\nsecond line\nthird line', 'selection': {
            'document_hash': 'a' * 64, 'passages': [{'start_line': 1, 'end_line': 3,
                'source_start_line': 10, 'source_end_line': 12}], 'limitations': []}})
    assert record.truncated
    assert record.selection['passages'] == []
    assert record.selection['limitations']


def test_second_redaction_cannot_leave_stale_selection_ranges():
    record = EvidenceStore().add_tool_result(session_id='s', tool='web_fetch', arguments={},
        result={'status': 'ok', 'content': 'password=literal-secret-value', 'selection': {
            'document_hash': 'a' * 64, 'passages': [{'start_line': 1, 'end_line': 1,
                'source_start_line': 10, 'source_end_line': 10}], 'limitations': []}})
    assert 'literal-secret-value' not in record.content
    assert record.selection['passages'] == []
    assert record.selection['excerpted']
