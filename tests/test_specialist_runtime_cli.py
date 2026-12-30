from __future__ import annotations

import json
from dataclasses import replace
import os
from pathlib import Path
import re
import subprocess
from types import MappingProxyType, SimpleNamespace

import pytest

from pr_reviewer.specialist_runtime import cli
from pr_reviewer.specialist_runtime.adjudication import ReviewOrientationTopic
from pr_reviewer.specialist_runtime.budget import SessionLease
from pr_reviewer.specialist_runtime.callbacks import freeze_callback_value
from pr_reviewer.specialist_runtime.controller import ReviewResult, RoleRequest
from pr_reviewer.specialist_runtime.model_gateway import ModelTurnRequest
from pr_reviewer.specialist_runtime.policy import ReviewPolicy
from pr_reviewer.specialist_runtime.types import (
    change_overview_orientation,
    ReviewHandoff,
    ReviewNote,
    ReviewNoteKind,
    RunPhase,
)


def test_search_warning_respects_tool_gate_and_recovery(monkeypatch):
    from types import SimpleNamespace
    config = SimpleNamespace(search_url="https://example.org/search", allow_private_search_url=False,
                             environment={"IS_FORK_PR": "true", "REPO": "a/b"})
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise ConnectionRefusedError("private diagnostic")

    monkeypatch.setattr(cli.SearxngSearchProvider, "search", fail)
    policy = SimpleNamespace(has_approved_sources=True)
    assert not cli._search_unavailable(config, policy)
    assert not calls
    config.environment["IS_FORK_PR"] = "false"
    assert cli._search_unavailable(config, policy)
    result = ReviewResult(artifact={})
    warned = cli._search_notice(result, True)
    assert "Search warning" in warned.handoff.markdown
    assert "private diagnostic" not in warned.handoff.markdown
    recovered = ReviewResult(artifact={"tool_activity": [{"tool": "web_search", "successful": 1}]})
    assert cli._search_notice(recovered, True) is recovered


def test_historical_collection_uses_action_root_and_immutable_identity(monkeypatch, tmp_path):
    from pr_reviewer.github_review_notes import GhReviewClient
    observed = {}
    def query(self, repo, pr, head, *, objection_locations=()):
        observed.update(action_root=self.action_root, repo=repo, pr=pr, head=head, objection_locations=objection_locations)
        return ()
    monkeypatch.setattr(GhReviewClient, "query_review_threads", query)
    config = SimpleNamespace(environment={"GITHUB_ACTION_PATH": str(tmp_path)})
    inputs = SimpleNamespace(repository="o/r", pr_number=7, head_sha="a" * 40, changed_files=("a.py",))
    assert cli._collect_review_threads(config, inputs) == ()
    assert observed == dict(action_root=tmp_path.resolve(), repo="o/r", pr=7, head="a" * 40, objection_locations=())
    cli._collect_review_threads(config, inputs, objection_locations=("a.py:5",))
    assert observed["objection_locations"] == ("a.py:5",)


def test_critic_batch_and_dedup_logs_report_sizes_and_outcomes():
    from pr_reviewer.specialist_runtime.events import RunEvent
    batch = cli._runtime_event_line(RunEvent(1, "critic_batch_started", {
        "batch": 2, "batch_count": 3, "candidate_ids": ["C1", "C2"],
        "context_bytes": 1234, "limit_bytes": 5678,
    }))
    assert "2/3" in batch and "candidates=2" in batch
    assert "1234" in batch and "5678" in batch
    completed = cli._runtime_event_line(RunEvent(2, "critic_batch_completed", {
        "request_id": "critic:batch:2", "decision_count": 2, "fallback_candidate_ids": ["C1"],
    }))
    assert "critic:batch:2" in completed and "fallback=1" in completed
    dedup = cli._runtime_event_line(RunEvent(3, "critic_deduplication_completed", {
        "merged_count": 2, "retained_count": 3,
    }))
    assert "merged=2" in dedup and "retained=3" in dedup


def test_planner_system_prompt_declares_controller_owned_fields_and_paths():
    prompt = cli._ROLE_SYSTEM["planner"]

    assert "deterministic base plan" in prompt
    assert "optional bounded transformations" in prompt
    assert all(kind in prompt for kind in ("reorder", "merge", "split", "improve"))
    assert "cannot remove obligations" in prompt
    assert "Do not estimate turns" in prompt
    assert "merge compatible small ordinary assignments" in prompt
    assert "free capacity" in prompt


def test_planner_system_prompt_explicitly_disables_review_exploration_and_tools():
    prompt = cli._ROLE_SYSTEM["planner"]

    assert "assignment planning, not code review" in prompt
    assert "Tools are unavailable" in prompt
    assert "Do not inspect or request files" in prompt
    assert "textual tool-call" in prompt


def test_change_summarizer_prompt_forbids_joined_path_fields():
    prompt = cli._ROLE_SYSTEM["change_summarizer"]

    assert "one exact changed path" in prompt
    assert "never join paths" in prompt
    assert "empty cross_component_effects list" in prompt


def test_controller_role_prompts_do_not_inherit_repository_review_instructions():
    repository_prompt = "Inspect files with tools and publish a repository review."

    for role in (
        "change_summarizer", "planner", "negotiator", "critic",
        "handoff_summarizer",
    ):
        prompt = cli._role_prompt(repository_prompt, role)
        assert repository_prompt not in prompt
        assert "controller role" in prompt
        assert "Tools are unavailable" in prompt


def test_critic_preserves_concrete_uncertainty_and_requires_merge_basis():
    prompt = cli._ROLE_SYSTEM["critic"]

    assert "Prefer request_verification over reject" in prompt
    assert "ask which fact would confirm or rule out the failure" in prompt
    assert "verification_question naming the decisive missing fact" in prompt
    assert "Reject disproved claims and vague speculation" in prompt
    assert "For every merge include merge_basis" in prompt
    assert "if unsure, keep the candidates separate" in prompt
    assert "Report independently fixable defects separately" in cli._SPECIALIST_SYSTEM


def test_planner_projection_declares_controller_owned_transform_permissions():
    projected = cli._compact_planner_context({
        "base_plan": {"assignments": [
            {
                "id": "isolated-recipe",
                "obligation_ids": ["recipe-obligation"],
                "recipe_ids": ["build"],
            },
            {
                "id": "ordinary-combined",
                "obligation_ids": ["ordinary-one", "ordinary-two"],
                "recipe_ids": [],
            },
            {
                "id": "ordinary-single",
                "obligation_ids": ["ordinary-three"],
                "recipe_ids": [],
            },
        ]},
        "obligations": [
            {
                "obligation_id": "recipe-obligation",
                "recipe_id": "build",
                "recipe_execution": "independent",
            },
            {"obligation_id": "ordinary-one"},
            {"obligation_id": "ordinary-two"},
            {"obligation_id": "ordinary-three"},
        ],
    })

    assignments = {
        item["id"]: item for item in projected["base_plan"]["assignments"]
    }
    assert assignments["isolated-recipe"]["transformation_permissions"] == {
        "allowed_operations": ["reorder", "improve"],
        "merge_peer_ids": [],
        "isolation_reason": "independent_recipe",
    }
    assert assignments["ordinary-combined"]["transformation_permissions"] == {
        "allowed_operations": ["reorder", "improve", "merge", "split"],
        "merge_peer_ids": ["ordinary-single"],
    }
    assert assignments["ordinary-single"]["transformation_permissions"] == {
        "allowed_operations": ["reorder", "improve", "merge"],
        "merge_peer_ids": ["ordinary-combined"],
    }


def test_planner_context_projection_is_bounded_without_losing_plan_identity():
    context = {
        "base_plan": {
            "assignments": [{
                "id": "assignment-1",
                "obligation_ids": ["obligation-1"],
                "objective": "Inspect the changed runtime behavior.",
            }],
        },
        "obligations": [{
            "obligation_id": f"obligation-{index}",
            "subject": "large subject",
            "scope": [f"src/file-{item}.py" for item in range(200)],
            "seed_hints": [f"tests/test-{item}.py" for item in range(200)],
            "explanation": "x" * 2_000,
            "satisfaction_predicates": ["recorded_evidence"] * 30,
        } for index in range(200)],
        "topology": {
            "changed_context": [{
                "path": f"src/file-{index}.py",
                "change_type": "modifies",
                "hunk_summaries": ["hunk " + ("x" * 500)] * 20,
            } for index in range(500)],
            "relationships": [{"path": f"src/file-{index}.py", "summary": "x" * 500} for index in range(500)],
        },
    }

    projected = cli._compact_planner_context(context)
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))

    assert len(encoded.encode("utf-8")) < 120_000
    assert projected["base_plan"]["assignments"][0]["id"] == "assignment-1"
    assert projected["obligations"][0]["obligation_id"] == "obligation-0"


def test_planner_projection_hard_bounds_duplicated_assignment_context():
    assignments = [{
        "id": f"assignment-{index}",
        "obligation_ids": [
            f"obligation-{index}-{item}-" + ("identity" * 8)
            for item in range(40)
        ],
        "obligation_briefs": [{
            "obligation_id": f"obligation-{index}-{item}",
            "subject": "subject " + ("x" * 400),
            "explanation": "explanation " + ("y" * 800),
        } for item in range(8)],
        "changed_context": [{"path": f"src/{item}.py", "change_type": "modified"}
                            for item in range(40)],
    } for index in range(24)]
    obligations = [{
        "obligation_id": f"obligation-{index}-{item}-" + ("identity" * 8),
        "subject": "subject " + ("z" * 400),
        "explanation": "explanation " + ("q" * 800),
    } for index in range(24) for item in range(40)]

    projected = cli._compact_planner_context(
        {"base_plan": {"assignments": assignments}, "obligations": obligations},
        max_context_bytes=20_000,
    )
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))

    assert len(encoded.encode("utf-8")) <= 19_000
    assert [item["id"] for item in projected["base_plan"]["assignments"]] == [
        f"assignment-{index}" for index in range(24)
    ]


def test_planner_projection_always_retains_nonempty_manifest_summary():
    projected = cli._compact_planner_context({
        "base_plan": {"assignments": [{
            "id": "assignment-1", "obligation_ids": ["o1"],
            "families": [{
                "family_id": "family:1", "obligation_ids": ["o1"],
                "changed_paths": ["src/a.py"], "risk_tier": "high",
            }],
        }]},
        "obligations": [{"obligation_id": "o1"}],
        "topology": {
            "changed_files": [f"src/file-{index}.py" for index in range(500)],
            "file_roles": ["implementation", "test"],
            "components": [{"id": "runtime", "changed_files": ["src/file-1.py"]}],
        },
    }, max_context_bytes=20_000)

    assert projected["manifest_summary"]["changed_path_count"] == 500
    assert projected["manifest_summary"]["selected_path_count"] > 0
    assert projected["manifest_summary"]["omitted_path_count"] > 0
    assert projected["base_plan"]["assignments"][0]["families"][0]["family_id"] == "family:1"


def test_planner_projection_uses_capabilities_without_repository_path_inventory():
    context = {
        "base_plan": {"assignments": []},
        "obligations": [{
            "obligation_id": "obligation:changed",
            "subject": "src/changed.py",
            "scope": ["src/changed.py"],
            "seed_hints": ["tests/test_changed.py"],
        }],
        "topology": {
            "changed_files": ["src/changed.py"],
            "available_role_paths": {
                "test": ["tests/unrelated/test_everything.py"],
                "implementation": ["src/unrelated.py"],
            },
            "role_availability": {
                "test": {"count": 842, "component_ids": ["backend"]},
            },
            "generated_artifacts": [{
                "id": "unrelated-client",
                "source_of_truth": ["contracts/unrelated.yaml"],
            }],
            "components": [{
                "id": "backend",
                "changed_files": ["src/changed.py"],
                "path_patterns": ["src/**"],
            }],
            "relationships": [
                {"source": "backend", "target": "database", "active": False},
                {
                    "source": "backend", "target": "contracts", "active": True,
                    "activation_reason": "both-components-changed",
                },
            ],
        },
    }

    projected = cli._compact_planner_context(context)
    serialized = json.dumps(projected, sort_keys=True)

    assert "tests/unrelated/test_everything.py" not in serialized
    assert "src/unrelated.py" not in serialized
    assert "contracts/unrelated.yaml" not in serialized
    assert projected["topology"]["role_availability"]["test"] == {
        "count": 842,
        "component_ids": ["backend"],
    }
    assert projected["topology"]["components"][0]["path_patterns"] == ["src/**"]
    assert projected["topology"]["relationships"] == [{
        "source": "backend",
        "target": "contracts",
        "active": True,
        "activation_reason": "both-components-changed",
    }]
    assert projected["obligations"][0]["scope"] == ["src/changed.py"]
    assert projected["obligations"][0]["seed_hints"] == ["tests/test_changed.py"]


def test_planner_projection_keeps_only_active_recipe_globs():
    projected = cli._compact_planner_context({
        "base_plan": {"assignments": []},
        "obligations": [{
            "obligation_id": "obligation:recipe:delivery:tests",
            "recipe_id": "delivery",
        }],
        "policy": {
            "version": 3,
            "recipes": [
                {
                    "id": "delivery",
                    "execution": "integrated",
                    "seed_paths": ["worker/**"],
                    "related_paths": ["contracts/**", "tests/**"],
                },
                {
                    "id": "unrelated",
                    "seed_paths": ["analytics/**"],
                },
            ],
        },
    })

    assert projected["policy"]["recipes"] == [{
        "id": "delivery",
        "execution": "integrated",
        "seed_paths": ["worker/**"],
        "related_paths": ["contracts/**", "tests/**"],
    }]




def test_runtime_event_line_suppresses_delayed_specialist_admission_duplicate():
    from pr_reviewer.specialist_runtime.events import RunEvent

    event = RunEvent(1, "specialist_request_started", {
        "session_id": "session:test",
        "request_id": "session:test:model:2",
        "tools_enabled": True,
    })

    assert cli._runtime_event_line(
        event, seen_sessions={"session:test"},
    ) is None


def test_runtime_event_line_reports_request_purpose_and_suppresses_duplicate_admission():
    from pr_reviewer.specialist_runtime.events import RunEvent

    event = RunEvent(1, "llm_request_completed", {
        "session_id": "session:test",
        "gateway_request_id": "session:test:model:4",
        "assignment_id": "assignment-1",
        "turn": 4,
        "purpose": "checkpoint-repair",
        "finish_reason": "length",
    })
    line = cli._runtime_event_line(event)

    assert "purpose=checkpoint-repair" in line
    assert "finish_reason=length" in line
    assert cli._runtime_event_line(
        RunEvent(2, "specialist_request_completed", {
            "session_id": "session:test",
        })
    ) is None


def test_runtime_event_line_reports_repetition_watchdog_reason():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(1, "llm_request_completed", {
        "session_id": "session:test", "purpose": "exploration",
        "finish_reason": "incomplete", "stream_watchdog_reason": "repeated-block",
    }))

    assert "finish_reason=incomplete" in line
    assert "watchdog=repeated-block" in line


def test_runtime_event_line_reports_bounded_admission_and_actual_usage():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(2, "llm_request_completed", {
        "session_id": "session:test",
        "gateway_request_id": "session:test:model:4",
        "turn": 4,
        "purpose": "checkpoint",
        "input_tokens": 12_000,
        "max_output_tokens": 2_048,
        "admission_tokens": 14_304,
        "admission_source": "provider-calibrated",
        "actual_prompt_tokens": 11_900,
        "actual_completion_tokens": 317,
        "prompt": "must never be logged",
        "raw_response": "must never be logged",
    }))

    assert "input=12000" in line
    assert "response_reserve=2048" in line
    assert "admission=14304" in line
    assert "source=provider-calibrated" in line
    assert "actual_prompt=11900" in line
    assert "actual_completion=317" in line
    assert "must never be logged" not in line


def test_runtime_checkpoint_diagnostic_is_one_bounded_compaction_lifecycle_line():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(
        3,
        "specialist_checkpoint_diagnostics",
        {
            "session_id": "session:test",
            "diagnostics": ({
                "reason": "provider-context-limit",
                "disposition": "compact_resume",
                "estimated_input_tokens": 12_000,
                "provider_calibrated_input_tokens": 12_500,
                "response_reserve_tokens": 2_048,
                "repair_response_reserve_tokens": 2_048,
                "admission_source": "provider-calibrated",
                "compaction_level": "emergency",
                "compaction_input_tokens_before": 15_000,
                "compaction_input_tokens_after": 8_000,
                "removed_reasoning_messages": 4,
                "placeholder_replaced_results": 3,
                "removed_old_exchanges": 2,
                "retained_full_results": 2,
                "emergency_outcome": "checkpoint_succeeded",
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
                "prompt": "secret prompt",
                "raw_response": "secret response",
                "evidence_body": "secret evidence",
                "reasoning": "secret reasoning",
            },),
        },
    ))

    assert line.count("checkpoint lifecycle:") == 1
    for fragment in (
        "reason=provider-context-limit",
        "disposition=compact_resume",
        "estimated_input=12000",
        "calibrated_input=12500",
        "response_reserves=2048+2048",
        "source=provider-calibrated",
        "compaction=emergency",
        "before=15000",
        "after=8000",
        "removed_reasoning=4",
        "replaced_results=3",
        "removed_exchanges=2",
        "retained_results=2",
        "emergency=checkpoint_succeeded",
        "correction=partial",
        "correction_attempts=3",
        "correction_valid=2",
        "correction_invalid=1",
        "correction_output_limited=1",
        "correction_rejected=1",
        "rejected_changes=2",
        "rejected_corrections=1",
    ):
        assert fragment in line
    for secret in ("secret prompt", "secret response", "secret evidence", "secret reasoning"):
        assert secret not in line


def test_runtime_sink_renders_each_batched_checkpoint_diagnostic_once(capsys):
    from pr_reviewer.specialist_runtime.events import RunEvent

    sink = cli._runtime_event_sink()
    sink(RunEvent(4, "specialist_checkpoint_diagnostics", {
        "session_id": "session:test",
        "diagnostics": (
            {
                "reason": "context-pressure",
                "disposition": "compact_resume",
                "compaction_level": "regular",
                "compaction_input_tokens_before": 15_000,
                "compaction_input_tokens_after": 8_000,
                "placeholder_replaced_results": 3,
                "prompt": "secret first prompt",
            },
            {
                "reason": "normal-completion",
                "disposition": "pause",
                "compaction_level": "none",
                "emergency_outcome": "not_attempted",
                "raw_response": "secret final response",
            },
        ),
    }))

    lines = capsys.readouterr().err.splitlines()
    lifecycle = [line for line in lines if "checkpoint lifecycle:" in line]
    assert len(lifecycle) == 2
    assert sum("reason=context-pressure" in line for line in lifecycle) == 1
    assert sum("reason=normal-completion" in line for line in lifecycle) == 1
    assert sum("compaction=regular" in line for line in lifecycle) == 1
    assert sum("disposition=pause" in line for line in lifecycle) == 1
    assert "secret first prompt" not in "\n".join(lines)
    assert "secret final response" not in "\n".join(lines)


def test_runtime_defect_synthesis_line_explains_repair_failures():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(
        5,
        "specialist_defect_synthesis",
        {
            "session_id": "session:test",
            "status": "valid",
            "accepted_candidates": 1,
            "rejected_candidates": 2,
            "repair_status": "partial",
            "repair_attempt_count": 2,
            "repair_output_limited_count": 1,
            "repair_error": "one repair response hit its output limit",
        },
    ))

    assert "defect synthesis" in line
    assert "accepted=1" in line
    assert "rejected=2" in line
    assert "repair=partial" in line
    assert "repair_attempts=2" in line
    assert "repair_output_limited=1" in line
    assert "one repair response hit its output limit" in line


def test_runtime_event_line_reports_candidate_disposition():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(
        6,
        "candidate_disposition",
        {
            "candidate_id": "candidate-source",
            "action": "keep",
            "reason": "invalid-merge-target-kept",
            "target_id": "candidate-target",
        },
    ))

    assert "candidate candidate-source" in line
    assert "action=keep" in line
    assert "reason=invalid-merge-target-kept" in line
    assert "target=candidate-target" in line


def test_runtime_event_line_explains_record_unknown_negotiation_action():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(3, "negotiation_action", {
        "kind": "record_unknown",
        "obligation_ids": ("obligation:auth",),
        "reason": "Trust-boundary evidence was not available.",
        "estimated_turns": 0,
    }))

    assert "record_unknown" in line
    assert "obligation:auth" in line
    assert "Trust-boundary evidence was not available" in line


def test_runtime_event_line_reports_successful_negotiation_adjustment():
    from pr_reviewer.specialist_runtime.events import RunEvent

    line = cli._runtime_event_line(RunEvent(4, "negotiation_adjustment", {
        "component": "negotiator",
        "action": "resume",
        "reason": "high-risk target retained a feasible bounded investigation",
    }))

    assert line == (
        "negotiation adjusted kind=resume: high-risk target retained a "
        "feasible bounded investigation"
    )


def runtime_source_paths() -> tuple[Path, ...]:
    root = Path(__file__).resolve().parent.parent
    return (
        root / "pr_reviewer" / "specialists.py",
        root / "pr_reviewer" / "tool_loop.py",
        root / "scripts" / "build_review_comments.py",
        root / "scripts" / "resolve_finding_threads.py",
        root / "scripts" / "publish_helpers.sh",
        root / "scripts" / "run_specialist_reviews.py",
    )


def test_removed_specialist_architecture_is_not_present():
    sources = "\n".join(
        path.read_text(encoding="utf-8") for path in runtime_source_paths()
    )
    for forbidden in (
        "class SequentialModelRunner",
        "def run_focus(",
        "max_rounds=max(4, max_tools * 2 + 2)",
        "initial_fallback_focuses(",
        "def schedule_focuses(",
        "def normalize_specialist_report(",
        "def legacy_diff_positions(",
        "def extract_marker_fingerprint(",
        "publish_specialist_review() {",
        "rounds = max_rounds * 2",
    ):
        assert forbidden not in sources


def write_review_workspace(root: Path) -> None:
    (root / "pr.json").write_text(json.dumps({
        "number": 17,
        "baseRefOid": "b" * 40,
        "headRefOid": "h" * 40,
        "changedFiles": 1,
        "title": "Wire runtime",
        "body": "",
    }), encoding="utf-8")
    (root / "pr-files.raw.json").write_text(
        '[{"filename":"src/app.py","status":"modified"}]', encoding="utf-8"
    )
    (root / "classification.json").write_text(
        '{"pr_kind":"app_code","risk_flags":[]}', encoding="utf-8"
    )
    (root / "pr.diff").write_text(
        "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new\n",
        encoding="utf-8",
    )
    (root / "review-corpus.truncated.md").write_text("# corpus\n", encoding="utf-8")
    (root / "standards-context.md").write_text("# standards\n", encoding="utf-8")
    policy = root / ".github" / "ai-review-policy.json"
    policy.parent.mkdir(exist_ok=True)
    policy.write_text(json.dumps({
        "version": 3,
        "components": [{
            "id": "application",
            "paths": ["src/**"],
            "responsibilities": ["Own application behavior."],
        }],
    }), encoding="utf-8")


@pytest.mark.parametrize("raw,expected", [("", None), ("0", 0), ("256", 256)])
def test_checkpoint_reasoning_budget_configuration(tmp_path, monkeypatch, raw, expected):
    monkeypatch.setenv("AI_BASE_URL", "http://model/v1")
    monkeypatch.setenv("AI_MODEL", "test")
    monkeypatch.setenv("SPECIALIST_CHECKPOINT_REASONING_BUDGET_TOKENS", raw)
    assert cli.CliConfig.from_env(workspace=tmp_path).checkpoint_reasoning_budget_tokens == expected


@pytest.mark.parametrize("raw", ["-1", "abc", "2.5"])
def test_invalid_checkpoint_reasoning_budget(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("AI_BASE_URL", "http://model/v1")
    monkeypatch.setenv("AI_MODEL", "test")
    monkeypatch.setenv("SPECIALIST_CHECKPOINT_REASONING_BUDGET_TOKENS", raw)
    with pytest.raises(ValueError, match="checkpoint_reasoning_budget"):
        cli.CliConfig.from_env(workspace=tmp_path)


class ScriptedController:
    def __init__(self, root: Path, verdict: str = "request_changes"):
        self.root = root
        self.verdict = verdict
        self.inputs = None

    def run(self, inputs):
        self.inputs = inputs
        artifact = {
            "schema_version": 2,
            "model_performance": [{"measured_prompt_tokens": 1234, "measured_completion_tokens": 56}],
            "evaluation_status": "degraded",
            "budgets": {"request_attempts": [{
                "status": "completed", "performance_category": "checkpoint-resume",
                "actual_prompt_tokens": 1000, "measured_prompt_tokens": 1000,
                "cached_prompt_tokens": 900,
                "prefill_tokens": 100, "prefill_ms": 250,
                "generated_tokens": 20, "generation_ms": 1000,
                "draft_tokens": 30, "accepted_draft_tokens": 15,
            }]},
            "assignment_plan": {
                "source": "deterministic_fallback",
                "planner_repaired": False,
            },
            "degradation": [
                {
                    "component": "planner",
                    "reason": (
                        "invalid | plan\n### injected heading "
                        "![image](https://evil.example/x) **bold**"
                    ),
                },
                {
                    "component": "negotiator[details](https://evil.example)",
                    "reason": "fallback after <timeout>",
                },
            ],
            "publishing": {"ready": True, "mode": "review_comment", "allow_approve": False},
            "verdict": {"value": self.verdict, "source": "runtime-policy"},
            "tool_activity": [{
                "tool": "web_search", "advertised_sessions": 2,
                "calls": 3, "successful": 1, "rejected": 1,
                "deferred": 1, "errors": 0, "evidence_retained": 1,
            }],
            "external_access": {
                "search_configured": True,
                "search_warnings": [{"engine": "brave", "reason": "rate_limited"}],
                "web_search_advertised_sessions": 2,
                "web_fetch_advertised_sessions": 1,
                "github_api_advertised_sessions": 2,
                "access_request_count": 1,
                "allowed_sources": [{
                    "host": "docs.example.com", "path_prefixes": ["/api/"],
                }],
            },
        }
        (self.root / "specialist-review-artifact.json").write_text(
            json.dumps(artifact), encoding="utf-8"
        )
        return ReviewResult(
            artifact=MappingProxyType(artifact),
            handoff=ReviewHandoff(
                markdown="## AI review handoff\n\nReview the complete change.",
            recommendation=self.verdict,
            ),
            notes=(ReviewNote(
                kind=ReviewNoteKind.FINDING,
                fingerprint="f" * 64,
                markdown="A detailed note",
                file="src/app.py",
                line=1,
                severity="major",
            ),),
            verdict=self.verdict,
            verdict_source="runtime-policy",
            artifact_path=self.root / "specialist-review-artifact.json",
            publishing_ready=True,
        )


def test_cli_writes_structured_handoff_notes_artifact_and_compatibility_output(
    monkeypatch, tmp_path
):
    write_review_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REVIEW_STRATEGY", "specialists")
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("PUBLISH_MODE", "review_comment")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    controller = ScriptedController(tmp_path)
    monkeypatch.setattr(cli, "build_controller", lambda config, **_kwargs: controller)

    assert cli.main() == 0

    compatibility = json.loads((tmp_path / "specialist-ai-output.json").read_text())
    assert compatibility == {
        "verdict": "request_changes",
        "review_markdown": "## AI review handoff\n\nReview the complete change.",
        "findings": [{
            "severity": "major",
            "category": "other",
            "file": "src/app.py",
            "line": 1,
            "message": "A detailed note",
        }],
        "verdict_source": "runtime-policy",
    }
    assert (tmp_path / "review-handoff.md").read_text().startswith("## AI review handoff")
    assert json.loads((tmp_path / "review-handoff.json").read_text())["markdown"].startswith(
        "## AI review handoff"
    )
    assert isinstance(json.loads((tmp_path / "review-notes.json").read_text()), list)
    assert json.loads((tmp_path / "specialist-review-artifact.json").read_text())["schema_version"] == 2
    assert json.loads((tmp_path / "specialist-policy-result.json").read_text()) == {
        "verdict": "request_changes",
        "source": "runtime-policy",
        "blocking_finding_ids": [],
        "blocking_obligation_ids": [],
        "unknown_obligation_ids": [],
    }
    snapshot = json.loads((tmp_path / "specialist-changed-files.json").read_text())
    assert snapshot == ["src/app.py"]
    assert controller.inputs.head_sha == "h" * 40
    assert controller.inputs.changed_files == ("src/app.py",)
    summary = (tmp_path / "specialist-review-summary.md").read_text()
    artifact = json.loads((tmp_path / "specialist-review-artifact.json").read_text())
    assert artifact["model_performance"][0]["measured_prompt_tokens"] == 1234
    assert "## Overall model usage and performance" in summary
    assert "| Overall (all model requests) | 1 |" in summary
    assert "1,234 (1/1) | 56 (1/1)" in summary
    assert "- Detail review notes: 1" in summary
    assert "## Model cache and performance" in summary
    assert "Checkpoint resumes | 1 | 90.0% (1/1) | 900 / 1,000" in summary
    assert "400.0 (1/1) | 20.0 (1/1) | 50.0%" in summary
    assert "- Review notes:" not in summary
    assert "- Assignment plan: `deterministic_fallback` (repaired: `false`)" in summary
    assert "| planner | invalid \\| plan \\#\\#\\# injected heading " in summary
    assert "\n### injected heading" not in summary
    assert "![image](" not in summary
    assert "**bold**" not in summary
    assert "[details](" not in summary
    assert "\\!\\[image\\]\\(https://evil\\.example/x\\)" in summary
    assert "negotiator\\[details\\]\\(https://evil\\.example\\)" in summary
    assert "fallback after &lt;timeout&gt;" in summary
    assert "Candidate proposal attempts (including corrections): 0; admission-rejected attempts 0; admitted candidates 0" in summary
    assert "CI test evidence: unavailable" in summary
    assert "## AI specialist tools" in summary
    assert "| brave | rate limited |" in summary
    assert "Search results may be incomplete" in summary
    assert "| web\\_search | 2 | 3 | 1 | 1 | 1 | 0 | 1 |" in summary
    assert "<summary>External access policy</summary>" in summary
    assert "`docs\\.example\\.com`" in summary
    assert "/api/" in summary
    assert "Typed access requests: 1" in summary


def test_cli_preserves_non_blocking_notice_in_compatibility_output(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REVIEW_STRATEGY", "specialists")
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("PUBLISH_MODE", "review_comment")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(
        cli, "build_controller", lambda config, **_kwargs: ScriptedController(tmp_path, "notice")
    )

    assert cli.main() == 0

    compatibility = json.loads((tmp_path / "specialist-ai-output.json").read_text())
    assert compatibility["verdict"] == "notice"


def test_cli_summary_reports_junit_sources_and_counts(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    manifest = tmp_path / "test-results.json"
    manifest.write_text(json.dumps({
        "repository": "owner/repo", "head_sha": "h" * 40,
        "statistics": {
            "source_reports": 2, "total": 3, "indexed": 3,
            "passed": 1, "failed": 1, "skipped": 1, "errored": 0,
        },
        "reports": [{
            "name": "junit.zip:python/pytest.xml", "tests": [],
            "statistics": {
                "total": 2, "indexed": 2, "passed": 1,
                "failed": 1, "skipped": 0, "errored": 0,
            },
        }],
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REVIEW_STRATEGY", "specialists")
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("SPECIALIST_TEST_RESULTS_FILE", "test-results.json")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(
        cli, "build_controller", lambda config, **_kwargs: ScriptedController(tmp_path)
    )

    assert cli.main() == 0

    summary = (tmp_path / "specialist-review-summary.md").read_text()
    assert "3 tests from 2 JUnit reports; 1 failed; 3 indexed" in summary
    assert "| junit\\.zip | 1 | 2 | 2 | 1 | 1 | 0 | 0 |" in summary


def test_cli_summary_groups_junit_members_by_source_archive(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    manifest = tmp_path / "test-results.json"
    manifest.write_text(json.dumps({
        "repository": "owner/repo", "head_sha": "h" * 40,
        "statistics": {
            "source_reports": 3, "total": 6, "indexed": 6,
            "passed": 4, "failed": 1, "skipped": 1, "errored": 0,
        },
        "reports": [
            {
                "name": "junit.zip:java/TestClassA.xml", "tests": [],
                "statistics": {
                    "total": 2, "indexed": 2, "passed": 2,
                    "failed": 0, "skipped": 0, "errored": 0,
                },
            },
            {
                "name": "junit.zip:java/TestClassB.xml", "tests": [],
                "statistics": {
                    "total": 3, "indexed": 3, "passed": 2,
                    "failed": 1, "skipped": 0, "errored": 0,
                },
            },
            {
                "name": "pytest.xml", "tests": [],
                "statistics": {
                    "total": 1, "indexed": 1, "passed": 0,
                    "failed": 0, "skipped": 1, "errored": 0,
                },
            },
        ],
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REVIEW_STRATEGY", "specialists")
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("SPECIALIST_TEST_RESULTS_FILE", "test-results.json")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(
        cli, "build_controller", lambda config, **_kwargs: ScriptedController(tmp_path)
    )

    assert cli.main() == 0

    summary = (tmp_path / "specialist-review-summary.md").read_text()
    assert "| Source artifact | Reports | Total | Indexed | Passed | Failed | Skipped | Errors |" in summary
    assert "| junit\\.zip | 2 | 5 | 5 | 4 | 1 | 0 | 0 |" in summary
    assert "| pytest\\.xml | 1 | 1 | 1 | 0 | 0 | 1 | 0 |" in summary
    assert "junit\\.zip:java/TestClassA.xml" not in summary
    assert "junit\\.zip:java/TestClassB.xml" not in summary


def test_degradation_summary_exposes_specialist_root_causes_without_model_dump():
    artifact = {
        "degradation": [
            {
                "component": "specialist:fallback-combined-1",
                "reason": "specialist completed with degraded retained state",
            },
        ],
        "events": [
            {
                "kind": "specialist_result_degraded",
                "payload": {
                    "assignment_id": "fallback-combined-1",
                    "candidate_count": 2,
                    "candidate_retention_unknown": False,
                    "result_degraded": True,
                },
            },
            {
                "kind": "recovery",
                "payload": {
                    "component": "change_summarizer",
                    "reason": "ValueError: summary claims coverage",
                },
            },
        ],
        "sessions": [
            {
                "assignment_id": "fallback-combined-1",
                "budget": {"model_turns": 18, "tool_calls": 19},
                "finalization_diagnostics": [
                    {
                        "attempt": "initial",
                        "code": "invalid_candidate_finding_references",
                        "candidate_finding_ids": ["finding:one", "finding:two"],
                    },
                    {
                        "attempt": "repair",
                        "code": "invalid_candidate_finding_references",
                        "candidate_finding_ids": ["finding:one"],
                    },
                ],
            },
        ],
    }

    rows = cli._degradation_summary_rows(artifact)

    assert rows[0] == (
        "specialist:fallback-combined-1",
        "finalization returned candidate IDs that were not retained; "
        "bounded repair still returned invalid IDs: finding:one, finding:two",
        "turns=18; tools=19",
    )
    assert rows[1] == ("change_summarizer", "ValueError: summary claims coverage", "")


def test_degradation_summary_omits_reasonless_specialist_recovery_duplicate():
    rows = cli._degradation_summary_rows({
        "degradation": [{
            "component": "specialist:fallback-combined-1",
            "reason": "CallbackTimedOut: specialist-gateway callback timed out",
        }],
        "events": [{
            "kind": "recovery",
            "payload": {
                "component": "specialist",
                "assignment_id": "fallback-combined-1",
                "action": "bounded_followup_or_unknown",
            },
        }],
        "sessions": [],
    })

    assert rows == ((
        "specialist:fallback-combined-1",
        "CallbackTimedOut: specialist-gateway callback timed out",
        "turns=?; tools=?",
    ),)


def test_degradation_summary_exposes_optional_planner_fallback():
    rows = cli._degradation_summary_rows({
        "degradation": [],
        "assignment_plan": {
            "source": "deterministic_base",
            "ignored_transformations": [
                "ValueError: planner context exceeds configured byte limit (316994>180000)",
            ],
        },
        "events": [],
        "sessions": [],
    })

    assert rows == ( (
        "planner",
        "optional planner fell back to deterministic_base: ValueError: planner context exceeds configured byte limit (316994>180000)",
        "",
    ), )


def test_degradation_summary_omits_successful_negotiation_adjustment():
    rows = cli._degradation_summary_rows({
        "degradation": [],
        "events": [{
            "kind": "recovery",
            "payload": {
                "component": "negotiator",
                "action": "resume",
                "reason": "high-risk target retained a feasible bounded investigation",
            },
        }],
        "sessions": [],
    })

    assert rows == ()


def test_cli_rejects_incomplete_or_wrong_current_head_snapshot(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REVIEW_STRATEGY", "specialists")
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ())

    with pytest.raises(ValueError, match="complete changed-file snapshot"):
        cli.load_workspace(cli.CliConfig.from_env())


def test_cli_accepts_only_complete_api_snapshot_bound_to_event_head(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    (tmp_path / "pr-files-complete.json").write_text(
        '[{"filename":"src/app.py","status":"modified"}]', encoding="utf-8"
    )
    (tmp_path / "pr-files-head.txt").write_text("h" * 40, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("PR_HEAD_SHA", "x" * 40)
    monkeypatch.setattr(
        cli, "_git_changed_files",
        lambda *_: pytest.fail("complete API snapshot must not depend on local git depth"),
    )

    with pytest.raises(ValueError, match="current PR head"):
        cli.load_workspace(cli.CliConfig.from_env())

    monkeypatch.setenv("PR_HEAD_SHA", "h" * 40)
    assert cli.load_workspace(cli.CliConfig.from_env()).inputs.changed_files == ("src/app.py",)


def test_load_workspace_uses_immutable_local_diff_when_api_patches_are_absent(
    monkeypatch,
    tmp_path,
):
    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "review@example.test")
    git("config", "user.name", "Review Test")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        "def old_name():\n    return 1\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    (tmp_path / "src" / "app.py").write_text(
        "def old_name():\n    return 1\n\n"
        "def immutable_change():\n    return 2\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-q", "-m", "head")
    head_sha = git("rev-parse", "HEAD")
    (tmp_path / "pr.json").write_text(json.dumps({
        "number": 17,
        "baseRefOid": base_sha,
        "headRefOid": head_sha,
        "changedFiles": 1,
        "title": "Local facts",
        "body": "",
    }), encoding="utf-8")
    (tmp_path / "pr-files.raw.json").write_text(
        '[{"filename":"src/app.py","status":"modified"}]',
        encoding="utf-8",
    )
    (tmp_path / "classification.json").write_text(
        '{"pr_kind":"app_code","risk_flags":[]}',
        encoding="utf-8",
    )
    policy = tmp_path / ".github" / "ai-review-policy.json"
    policy.parent.mkdir()
    policy.write_text(json.dumps({
        "version": 3,
        "components": [{
            "id": "application", "paths": ["src/**"],
            "responsibilities": ["Own application behavior."],
        }],
    }), encoding="utf-8")
    monkeypatch.setenv("REPO", "owner/repo")

    workspace = cli.load_workspace(cli.CliConfig.from_env(workspace=tmp_path))

    change_facts = workspace.inputs.topology["change_facts"]
    assert change_facts["status"] == "ok"
    facts = change_facts["facts"]["src/app.py"]
    assert facts["symbols"] == ["immutable_change"]
    assert facts["hunk_summaries"]


def test_build_controller_uses_openai_gateway_role_models_and_bounded_session(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_API_KEY", "secret")
    monkeypatch.setenv("AI_API_FORMAT", "openai")
    monkeypatch.setenv("AI_MODEL", "default")
    monkeypatch.setenv("SPECIALIST_PLANNER_MODEL", "planner")
    monkeypatch.setenv("SPECIALIST_MODEL", "worker")
    monkeypatch.setenv("SPECIALIST_CRITIC_MODEL", "critic")
    monkeypatch.setenv("SPECIALIST_AGGREGATOR_MODEL", "finalizer")
    monkeypatch.setenv("SPECIALIST_PASS_TIMEOUT_SEC", "41")
    monkeypatch.setenv("SPECIALIST_MAX_TOKENS", "1234")
    monkeypatch.setenv("SPECIALIST_RECOVERY_MAX_TOKENS", "456")
    monkeypatch.setenv("SPECIALIST_CHECKPOINT_REASONING_BUDGET_TOKENS", "256")
    monkeypatch.setenv("SPECIALIST_DELEGATED_SUMMARY_MAX_TOKENS", "2468")
    monkeypatch.setenv("SPECIALIST_DELEGATED_SUMMARY_MAX_SOURCE_BYTES", "98765")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_CONTEXT_BYTES", "6543")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_TOOL_CALLS", "7")
    monkeypatch.setenv("SPECIALIST_MAX_TRUNCATION_CONTINUATIONS", "3")
    monkeypatch.setenv("SPECIALIST_PACKET_MAX_BYTES", "87654")
    monkeypatch.setenv("MODEL_CONTEXT_TOKENS", "32000")
    monkeypatch.setenv("SPECIALIST_TEMPERATURE", "0.2")
    monkeypatch.setenv("SPECIALIST_STREAM_WATCHDOG", "false")
    monkeypatch.setenv(
        "SPECIALIST_STRUCTURED_CHAT_TEMPLATE_KWARGS",
        '{"enable_thinking":false}',
    )
    monkeypatch.setenv("TOOL_MAX_RESPONSE_BYTES", "5432")
    monkeypatch.setenv("TOOL_REQUEST_TIMEOUT_SEC", "7")
    monkeypatch.setenv("SEARCH_URL", "https://search.example/search")
    monkeypatch.setenv("ALLOW_PRIVATE_SEARCH_URL", "true")
    config = cli.CliConfig.from_env(workspace=tmp_path)

    controller = cli.build_controller(config)

    gateway = controller.change_summarizer.gateway
    assert gateway.role_models == {
        "change_summarizer": "planner", "planner": "planner", "remainder_planner": "planner",
        "specialist": "worker", "negotiator": "critic",
        "boundary_evaluator": "critic", "critic": "critic", "thread_matcher": "critic",
        "remediator": "critic", "finalizer": "finalizer",
    }
    assert controller.change_summarizer.gateway is gateway
    assert controller.remainder_planner.gateway is gateway
    assert controller.remediator.gateway is gateway
    assert controller.thread_matcher.gateway is gateway
    assert controller.thread_matcher.max_tokens == 768
    assert controller.remediator.max_tokens == 456
    assert gateway.stream_watchdog is False
    assert gateway.structured_chat_template_kwargs == {"enable_thinking": False}
    assert config.request_timeout_sec == 41
    assert config.max_tokens == 1234
    assert config.allow_private_search_url is True
    assert config.recovery_max_tokens == 456
    assert config.delegated_summary_max_tokens == 2468
    assert config.delegated_summary_max_source_bytes == 98765
    assert config.planner_max_context_bytes == 6543
    assert config.model_context_tokens == 32000
    assert config.temperature == 0.2
    assert gateway.tokens_param == "max_tokens"
    assert config.tool_response_bytes == 5432
    assert config.tool_request_timeout_sec == 7
    assert {
        "SPECIALIST_PLANNER_MAX_TOOL_CALLS",
        "SPECIALIST_MAX_TRUNCATION_CONTINUATIONS",
        "SPECIALIST_PACKET_MAX_BYTES",
    }.issubset(config.deprecation_warnings)

    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    assert isinstance(controller._evidence_store_factory(), EvidenceStore)

    session = controller._cli_session_factory(
        Assignment(
            id="a", title="A", objective="Review", obligation_ids=(),
            recipe_ids=(), lenses=(), seed_paths=(), boundary_paths=(),
            expected_evidence=(), estimated_turns=1, priority="normal",
        ),
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger(()),
        (),
        "session:test:g0",
    )
    assert session.recovery_max_tokens == 456
    assert session.checkpoint_reasoning_budget_tokens == 256
    assert session.delegated_summary_max_tokens == 2468
    assert session.delegated_summary_max_source_bytes == 98765


def test_specialist_diff_command_uses_controller_owned_review_range(
    monkeypatch, tmp_path,
):
    subprocess.run(
        ["git", "init", "-q"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "review@example.test"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Review Test"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    reviewed = tmp_path / "reviewed.txt"
    reviewed.write_text("base\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "reviewed.txt"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "base"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    reviewed.write_text("head\n", encoding="utf-8")
    subprocess.run(
        ["git", "commit", "-qam", "head"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    ).stdout.strip()

    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "model")
    monkeypatch.setenv("IS_FORK_PR", "false")
    controller = cli.build_controller(
        cli.CliConfig.from_env(workspace=tmp_path),
        immutable_diff_range=(base_sha, head_sha),
    )

    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    session = controller._cli_session_factory(
        Assignment(
            id="a", title="A", objective="Review", obligation_ids=(),
            recipe_ids=(), lenses=(), seed_paths=("reviewed.txt",), boundary_paths=(),
            expected_evidence=(), estimated_turns=1, priority="normal",
        ),
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger(()),
        (),
        "session:test:g0",
    )
    result = session.execute_tool(
        "run_command",
        {
            "command": "git_diff_name_only",
            "base_sha": "3" * 40,
            "head_sha": "4" * 40,
        },
    )

    assert result["status"] == "ok"
    assert result["result"]["stdout"] == "reviewed.txt"
    assert "read_pr_diff" in {
        item["name"] for item in session.conversation.tool_schemas
    }
    patch = session.execute_tool(
        "read_pr_diff",
        {
            "path": "reviewed.txt",
            "context_lines": 3,
            "base_sha": "3" * 40,
            "head_sha": "4" * 40,
        },
    )
    assert patch["status"] == "ok"
    assert patch["result"]["path"] == "reviewed.txt"
    assert "-base" in patch["result"]["patch"]
    assert "+head" in patch["result"]["patch"]
    rejected = session.execute_tool(
        "read_pr_diff",
        {"path": "outside.txt"},
    )
    assert rejected["status"] == "error"
    assert "assignment" in rejected["result"]["error"].lower()
    assert subprocess.run(
        ["git", "status", "--porcelain"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    ).stdout == ""


def test_controller_rejects_symbolic_or_malformed_diff_revisions(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "model")

    with pytest.raises(ValueError, match="immutable diff range"):
        cli.build_controller(
            cli.CliConfig.from_env(workspace=tmp_path),
            immutable_diff_range=("HEAD", "2" * 40),
        )


def test_git_changed_files_uses_merge_base_when_target_branch_advances(tmp_path):
    subprocess.run(
        ["git", "init", "-q", "-b", "target"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "review@example.test"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Review Test"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    (tmp_path / "base.txt").write_text("initial\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "base.txt"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "common"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "checkout", "-q", "-b", "feature"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    (tmp_path / "feature.txt").write_text("feature\fvalue\n+++ header-like text\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "feature.txt"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "feature"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "checkout", "-q", "target"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    (tmp_path / "target-only.txt").write_text("advanced\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "target-only.txt"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "target advances"], cwd=tmp_path,
        check=True, capture_output=True, text=True,
    )
    advanced_base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True,
        capture_output=True, text=True,
    ).stdout.strip()

    assert cli._git_changed_files(
        tmp_path, advanced_base_sha, head_sha,
    ) == ("feature.txt",)
    assert cli._git_added_lines(tmp_path, advanced_base_sha, head_sha) == {"feature.txt": {1, 2}}


def test_summary_projection_samples_across_directories_and_preserves_input():
    paths = [f"pkg/a/{i}" for i in range(200)] + ["pkg/b/file"]
    context = {"changed_files": paths, "change_facts": {"facts": {p: {"symbols": ["x"*500]} for p in paths}}}
    assert cli._summary_context(context, 300000) is context
    projected = cli._summary_context(context, 4000)
    assert 0 < projected["omitted_paths"] < len(paths)
    assert "pkg/b/file" in projected["changed_files"]
    assert len(context["change_facts"]["facts"]) == len(paths)


def test_change_summarizer_context_limit_stops_oversized_request_before_transport(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_CONTEXT_BYTES", "64")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    captured = []
    controller.change_summarizer.gateway.transport = _successful_transport(captured)

    with pytest.raises(ValueError, match="change_summarizer context"):
        controller.change_summarizer.complete(RoleRequest(
            role="change_summarizer",
            request_id="planner:oversized",
            phase=RunPhase.PLANNING,
            lease=SessionLease(RunPhase.PLANNING, 10**20),
            timeout_sec=30,
            max_tokens=512,
            context={"diff_context": "x" * 500},
        ))

    assert captured == []






def _role_request(role: str, phase: RunPhase) -> RoleRequest:
    return RoleRequest(
        role=role,
        request_id=f"{role}:test",
        phase=phase,
        lease=SessionLease(phase, 10**20),
        timeout_sec=30,
        max_tokens=512,
        context={},
    )


def _successful_transport(captured):
    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        captured.append(payload)
        return {
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "{}"},
            }],
            "usage": {},
        }

    return transport


@pytest.mark.parametrize("no_reasoning_effort", [None, "off"])
def test_change_summarizer_continues_truncated_reasoning_then_forces_json_response(
    monkeypatch, tmp_path, no_reasoning_effort,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "json_schema")
    monkeypatch.setenv("AI_REASONING_EFFORT", "high")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_TOKENS", "8192")
    if no_reasoning_effort is not None:
        monkeypatch.setenv("AI_NO_REASONING_EFFORT", no_reasoning_effort)
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {"role": "assistant", "reasoning_content": "first reasoning"},
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "length",
                "message": {"role": "assistant", "reasoning_content": "second reasoning"},
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"assignments":[]}'},
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.change_summarizer.gateway.transport = transport

    assert controller.change_summarizer.complete(replace(_role_request("change_summarizer", RunPhase.PLANNING), max_attempts=3, max_tokens=8192)) == {
        "assignments": [],
    }

    assert len(payloads) == 3
    assert payloads[0]["max_tokens"] == 8192
    assert payloads[1]["max_tokens"] == 8192
    assert all(
        payload["response_format"] == {"type": "json_object"}
        for payload in payloads
    )
    assert any(
        message == {
            "role": "assistant",
            "content": "",
            "reasoning_content": "first reasoning",
        }
        for message in payloads[1]["messages"]
    )
    assert any(
        message == {
            "role": "assistant",
            "content": "",
            "reasoning_content": "first reasoning",
        }
        for message in payloads[2]["messages"]
    )
    assert any(
        message == {
            "role": "assistant",
            "content": "",
            "reasoning_content": "second reasoning",
        }
        for message in payloads[2]["messages"]
    )
    assert payloads[0]["reasoning_effort"] == "high"
    assert payloads[2]["reasoning_effort"] == (no_reasoning_effort or "none")
    assert payloads[2]["response_format"] == {"type": "json_object"}


def test_negotiator_continues_truncated_reasoning_then_forces_json_response(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "json_schema")
    monkeypatch.setenv("AI_REASONING_EFFORT", "high")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {"role": "assistant", "reasoning_content": "unfinished reasoning"},
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"actions":[{"kind":"stop","assignment_id":"a"}]}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.negotiator.gateway.transport = transport

    assert controller.negotiator.complete(
        _role_request("negotiator", RunPhase.FOLLOWUP)
    ) == {"actions": [{"kind": "stop", "assignment_id": "a"}]}
    assert len(payloads) == 2
    assert any(
        message == {
            "role": "assistant",
            "content": "",
            "reasoning_content": "unfinished reasoning",
        }
        for message in payloads[1]["messages"]
    )
    assert payloads[1]["reasoning_effort"] == "none"
    assert payloads[1]["response_format"] == {"type": "json_object"}


def test_investigation_critic_uses_separate_contract_on_same_gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    controller.critic.gateway.transport = _successful_transport(payloads)
    request = _role_request("critic", RunPhase.FINALIZATION)
    controller.critic.complete(replace(request, context={"unresolved_investigations": [{"investigation_id": "I1"}]}))
    controller.critic.complete(request)
    questions, candidates = [p["messages"][0]["content"] for p in payloads]
    assert cli._ROLE_SYSTEM["investigation_critic"] in questions
    assert cli._ROLE_SYSTEM["critic"] not in questions
    assert cli._ROLE_SYSTEM["critic"] in candidates


def test_critic_reasoning_only_length_response_is_retained_for_forced_json(
    monkeypatch, tmp_path,
):
    """Regression for production run 30543173785."""
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "json_schema")
    monkeypatch.setenv("AI_REASONING_EFFORT", "high")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "critic analysis " * 1200,
                },
            }],
            "usage": {"completion_tokens": 18000},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"actions":[]}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.critic.gateway.transport = transport

    assert controller.critic.complete(
        _role_request("critic", RunPhase.FINALIZATION)
    ) == {"actions": []}
    assert len(payloads) == 2
    retained = [
        message for message in payloads[1]["messages"]
        if message.get("role") == "assistant"
    ]
    assert retained == [{
        "role": "assistant",
        "content": "",
        "reasoning_content": "critic analysis " * 1200,
    }]
    assert payloads[1]["reasoning_effort"] == "none"
    assert payloads[1]["response_format"] == {"type": "json_object"}


def test_change_summarizer_repair_keeps_reasoning_and_partial_content(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_REASONING_EFFORT", "high")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": '{"overview":"partial',
                    "reasoning_content": "retain the validated path set",
                },
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"overview":"complete"}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.change_summarizer.gateway.transport = transport

    assert controller.change_summarizer.complete(
        _role_request("change_summarizer", RunPhase.PLANNING)
    ) == {"overview": "complete"}
    assert len(payloads) == 2
    assert payloads[1]["messages"][1] == {
        "role": "user",
        "content": "{}",
    }
    assert payloads[1]["messages"][2] == {
        "role": "assistant",
        "content": '{"overview":"partial',
        "reasoning_content": "retain the validated path set",
    }
    assert payloads[1]["messages"][3] == {
        "role": "user",
        "content": "Return only the required JSON object.",
    }
    assert payloads[1]["reasoning_effort"] == "none"


@pytest.mark.parametrize("no_reasoning_effort", [None, "off"])
def test_finalizer_continues_length_response_even_when_interim_text_is_empty(
    monkeypatch, tmp_path, no_reasoning_effort,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    if no_reasoning_effort is not None:
        monkeypatch.setenv("AI_NO_REASONING_EFFORT", no_reasoning_effort)
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {"role": "assistant", "content": ""},
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"recommendation":"Review the boundary."}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.finalizer.gateway.transport = transport
    assert controller.finalizer.complete(
        _role_request("finalizer", RunPhase.FINALIZATION)
    ) == {"recommendation": "Review the boundary."}
    assert len(payloads) == 2
    assert payloads[1]["reasoning_effort"] == (no_reasoning_effort or "none")


def test_finalizer_continues_reasoning_only_response_even_when_provider_says_stop(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    responses = iter((
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "I am still reasoning.",
                },
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"recommendation":"Review the boundary."}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, _payload, _api_key, _timeout, **_kwargs):
        return next(responses)

    controller.finalizer.gateway.transport = transport

    assert controller.finalizer.complete(
        _role_request("finalizer", RunPhase.FINALIZATION)
    ) == {"recommendation": "Review the boundary."}


def test_finalizer_accepts_one_fenced_json_object_followed_by_prose(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))

    def transport(_base_url, _api_format, _payload, _api_key, _timeout, **_kwargs):
        return {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": (
                        "```json\n"
                        '{"recommendation":"Recheck {runtime} behavior."}\n'
                        "```\nThe report above is final."
                    ),
                },
            }],
            "usage": {},
        }

    controller.finalizer.gateway.transport = transport
    assert controller.finalizer.complete(
        _role_request("finalizer", RunPhase.FINALIZATION)
    ) == {"recommendation": "Recheck {runtime} behavior."}


def test_structured_role_rejects_ambiguous_multiple_json_objects(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))

    def transport(_base_url, _api_format, _payload, _api_key, _timeout, **_kwargs):
        return {
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"a":1}\n{"b":2}'},
            }],
            "usage": {},
        }

    controller.finalizer.gateway.transport = transport
    with pytest.raises(ValueError, match="exactly one JSON object"):
        controller.finalizer.complete(
            _role_request("finalizer", RunPhase.FINALIZATION)
        )


@pytest.mark.parametrize(
    "content",
    (
        '"quoted prose with an escaped quote \\" and {}" {"real":1}',
        '[{"nested":"object"}]',
    ),
)
def test_structured_role_ignores_quoted_braces_and_rejects_container_objects(
    monkeypatch, tmp_path, content,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))

    def transport(_base_url, _api_format, _payload, _api_key, _timeout, **_kwargs):
        return {
            "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }],
            "usage": {},
        }

    controller.finalizer.gateway.transport = transport
    if content.startswith("["):
        with pytest.raises(ValueError, match="exactly one JSON object"):
            controller.finalizer.complete(
                _role_request("finalizer", RunPhase.FINALIZATION)
            )
    else:
        assert controller.finalizer.complete(
            _role_request("finalizer", RunPhase.FINALIZATION)
        ) == {"real": 1}


def test_change_summarizer_respects_request_limit_within_configured_cap(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("SPECIALIST_MAX_TOKENS", "4096")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_TOKENS", "8192")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    captured = []
    controller.change_summarizer.gateway.transport = _successful_transport(captured)

    controller.change_summarizer.complete(RoleRequest(
        role="change_summarizer",
        request_id="planner:session-limit",
        phase=RunPhase.PLANNING,
        lease=SessionLease(RunPhase.PLANNING, 10**20),
        timeout_sec=30,
        max_tokens=4096,
        context={},
    ))

    assert captured[0]["max_tokens"] == 4096


def test_change_summarizer_rejects_repeated_textual_tools_without_retaining_them(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_STREAM", "true")
    monkeypatch.setenv("SPECIALIST_PLANNER_MAX_TOKENS", "8192")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {
                    "role": "assistant",
                    "content": "<tool_call>\n" * 1000,
                },
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"transformations":[]}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.change_summarizer.gateway.transport = transport

    assert controller.change_summarizer.complete(
        _role_request("change_summarizer", RunPhase.PLANNING)
    ) == {"transformations": []}
    assert len(payloads) == 2
    assert payloads[0]["stream"] is False
    assert payloads[1]["max_tokens"] == 512
    assert payloads[1]["reasoning_effort"] == "none"
    retry_history = json.dumps(payloads[1]["messages"])
    assert "<tool_call>" not in retry_history
    assert "Tools are unavailable" in retry_history


def test_change_summarizer_rejects_repeated_reasoning_tools_without_retaining_them(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    payloads = []
    responses = iter((
        {
            "choices": [{
                "finish_reason": "length",
                "message": {
                    "role": "assistant", "content": "",
                    "reasoning_content": "<tool_call>\n" * 1000,
                },
            }],
            "usage": {},
        },
        {
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"transformations":[]}',
                },
            }],
            "usage": {},
        },
    ))

    def transport(_base_url, _api_format, payload, _api_key, _timeout, **_kwargs):
        payloads.append(payload)
        return next(responses)

    controller.change_summarizer.gateway.transport = transport

    assert controller.change_summarizer.complete(
        _role_request("change_summarizer", RunPhase.PLANNING)
    ) == {"transformations": []}
    retry_history = json.dumps(payloads[1]["messages"])
    assert "<tool_call>" not in retry_history




def test_default_lm_studio_requests_use_role_and_session_protocols_not_legacy_verdict_prompt(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "off")
    monkeypatch.setenv("IS_FORK_PR", "false")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    captured = []
    gateway = controller.change_summarizer.gateway
    gateway.transport = _successful_transport(captured)

    controller.change_summarizer.complete(_role_request("change_summarizer", RunPhase.PLANNING))

    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    assignment = Assignment(
        id="a", title="A", objective="Review", obligation_ids=(), recipe_ids=(),
        lenses=(), seed_paths=(), boundary_paths=(), expected_evidence=(),
        estimated_turns=1, priority="normal",
    )
    session = controller._cli_session_factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    gateway.complete(ModelTurnRequest(
        role="specialist",
        conversation=session.conversation,
        max_tokens=512,
        response_schema=None,
        tools_enabled=True,
        timeout_sec=30,
        stream=False,
    ))

    planner_payload, specialist_payload = captured
    planner_system = planner_payload["messages"][0]["content"]
    specialist_system = specialist_payload["messages"][0]["content"]
    forbidden = "Return STRICT JSON with keys verdict and review_markdown"
    assert forbidden not in planner_system
    assert forbidden not in specialist_system
    assert "changed behavior" in planner_system.lower()
    assert "checkpoint" in specialist_system
    assert "final" in specialist_system
    assert "response_format" not in planner_payload
    assert "response_format" not in specialist_payload
    assert "tools" not in planner_payload
    assert specialist_payload["tools"]
    assert "read_compacted_evidence" in {
        item["function"]["name"] for item in specialist_payload["tools"]
    }


def test_specialist_structured_payload_uses_configured_no_reasoning_effort(monkeypatch, tmp_path):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    config = cli.CliConfig.from_env({
        "AI_BASE_URL": "http://localhost:8080/v1", "AI_MODEL": "qwen4",
        "AI_REASONING_EFFORT": "high", "AI_NO_REASONING_EFFORT": "off",
    }, workspace=tmp_path)
    controller = cli.build_controller(config)
    session = controller._cli_session_factory(
        Assignment(
            id="a", title="A", objective="Review", obligation_ids=(), recipe_ids=(),
            lenses=(), seed_paths=(), boundary_paths=(), expected_evidence=(),
            estimated_turns=1, priority="normal",
        ),
        SessionLease(RunPhase.INITIAL, 10**20), None, EvidenceStore(), CoverageLedger(()),
        (), "session:test:g0",
    )
    gateway = controller.change_summarizer.gateway
    payloads = []
    gateway.transport = _successful_transport(payloads)
    for tools, budget in ((True, None), (False, None), (False, 256)):
        gateway.complete(session._renderable_request(
            tools_enabled=tools, schema=None, max_tokens=512, thinking_budget_tokens=budget,
        ))

    assert [payload["reasoning_effort"] for payload in payloads] == ["high", "off", "high"]


def test_json_schema_mode_uses_json_object_for_each_controller_role(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("AI_RESPONSE_FORMAT", "json_schema")
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    captured = []
    controller.change_summarizer.gateway.transport = _successful_transport(captured)

    roles = (
        ("change_summarizer", RunPhase.PLANNING, controller.change_summarizer),
        ("negotiator", RunPhase.FOLLOWUP, controller.negotiator),
        ("critic", RunPhase.FINALIZATION, controller.critic),
        ("finalizer", RunPhase.FINALIZATION, controller.finalizer),
    )
    for role, phase, adapter in roles:
        adapter.complete(_role_request(role, phase))

    assert len(captured) == len(roles)
    for payload in captured:
        assert payload["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(("role", "phase"), [
    ("change_summarizer", RunPhase.PLANNING),
    ("negotiator", RunPhase.FOLLOWUP),
    ("finalizer", RunPhase.FINALIZATION),
])
@pytest.mark.parametrize(("enable_thinking", "no_effort", "expected"), [
    (False, "off", "off"),
    (False, None, "none"),
    (True, "off", "high"),
])
def test_controller_template_thinking_setting_agrees_with_effort_after_fallback(
    tmp_path, role, phase, enable_thinking, no_effort, expected,
):
    from pr_reviewer.transport import ModelRequestError

    env = {
        "AI_BASE_URL": "http://localhost:8081/v1",
        "AI_MODEL": "qwen4",
        "AI_RESPONSE_FORMAT": "json_schema",
        "AI_REASONING_EFFORT": "high",
        "SPECIALIST_STRUCTURED_CHAT_TEMPLATE_KWARGS": json.dumps({
            "enable_thinking": enable_thinking,
        }),
    }
    if no_effort is not None:
        env["AI_NO_REASONING_EFFORT"] = no_effort
    controller = cli.build_controller(cli.CliConfig.from_env(env, workspace=tmp_path))
    adapter = getattr(controller, role)
    payloads = []
    successful = _successful_transport(payloads)

    def transport(*args, **kwargs):
        if not payloads:
            payloads.append(args[2])
            raise ModelRequestError("unsupported response format", status=400)
        return successful(*args, **kwargs)

    adapter.gateway.transport = transport
    assert adapter.complete(_role_request(role, phase)) == {}
    structured, fallback = payloads
    assert structured["response_format"] == {"type": "json_object"}
    assert "response_format" not in fallback
    for payload in payloads:
        assert payload["chat_template_kwargs"]["enable_thinking"] is enable_thinking
        assert payload["reasoning_effort"] == expected


def test_handoff_summarizer_prompt_limits_prose_to_controller_facts(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")

    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    prompt = controller.finalizer.system_prompt
    prompt_lower = prompt.casefold()

    assert "successful_review_facts" in prompt
    assert "specialist_checkpoint_summaries" in prompt
    assert "Ground change claims only in the complete validated change_overview" in prompt
    assert "human_focus_facts" in prompt
    assert "controller-authorized orientation" in prompt_lower
    assert "do not invent work absent from the supplied state" in prompt_lower
    assert "600 characters maximum per field" in prompt_lower
    assert '"human_focus":string' in prompt
    assert "do not list files, findings, severities" in prompt
    assert "do not claim complete coverage" in prompt_lower
    assert "the human cannot see" in prompt_lower
    assert "each sentence must be self-contained" in prompt_lower
    assert "do not refer to hidden questions" in prompt_lower


@pytest.mark.parametrize("enabled, npm, fork, advertised", [
    (None, "npm", "false", True),
    (True, None, "false", False),
    (False, "npm", "false", False),
    (True, "npm", "true", False),
    (True, "npm", "false", True),
])
def test_dependency_tool_advertises_installed_backends_unless_disabled(
    monkeypatch, tmp_path, enabled, npm, fork, advertised,
):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    if enabled is None:
        monkeypatch.delenv("SPECIALIST_DEPENDENCY_LOOKUP", raising=False)
    else:
        monkeypatch.setenv("SPECIALIST_DEPENDENCY_LOOKUP", str(enabled).lower())
    monkeypatch.setenv("IS_FORK_PR", fork)
    monkeypatch.setenv("TOOL_ENABLE_FOR_FORKS", "true")
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    monkeypatch.setattr(cli.shutil, "which", lambda name: str(tmp_path / npm) if npm else None)
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=workspace))
    assignment = Assignment(
        id="dependencies", title="Dependencies", objective="Review the dependency changes",
        obligation_ids=(), recipe_ids=(), lenses=(), seed_paths=("ui/package.json",), boundary_paths=(),
        expected_evidence=(), estimated_turns=1, priority="normal",
    )
    session = controller._cli_session_factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    tool = next((tool for tool in session.conversation.tool_schemas
                 if tool["name"] == "inspect_dependency"), None)
    assert (tool is not None) == advertised
    if tool:
        assert tool["parameters"]["properties"]["ecosystem"]["enum"] == ["npm"]
        grep = {"ecosystem": "npm", "package": "example", "version": "1.0.0", "operation": "grep"}
        for overrides, hint in (
            ({"package": "github.com/cli/go-gh/v2"}, "'package'"),
            ({"version": "v1.0.0"}, "'version'"),
            ({"operation": "metadata", "fields": []}, "'fields'"),
            ({"query": "example"}, "'pattern'"),
            ({"pattern": "**/*.js"}, "'query'"),
        ):
            result = session.execute_tool("inspect_dependency", {**grep, **overrides})
            assert result["status"] == "error"
            assert hint in result["error"]
    users = [event["content"] for event in session.conversation.events if event["kind"] == "user"]
    assert len(users) == 1
    assignment_payload = json.loads(users[0].split("\n", 1)[1])
    assert ("dependency_evidence_hint" in assignment_payload) == advertised


@pytest.mark.parametrize("assigned_path, changed_paths, tracked_manifests, expect_hint", [
    ("ui/package.json", ("ui/package.json",), (), True),
    ("ui/src/runtime.ts", ("ui/pnpm-lock.yaml", "ui/src/runtime.ts"), ("ui/package.json",), True),
    ("ui/src/runtime.ts", ("ui/src/runtime.ts",), ("ui/package.json",), False),
    ("ui/src/runtime.ts", ("other/pnpm-lock.yaml", "ui/src/runtime.ts"), ("ui/package.json",), False),
    ("ui/src/runtime.ts", ("pnpm-lock.yaml", "ui/src/runtime.ts"), ("ui/package.json",), False),
    ("java/src/runtime.js", ("pnpm-lock.yaml", "java/src/runtime.js"), ("java/pom.xml",), False),
    ("pom.xml", ("pom.xml", "ui/pnpm-lock.yaml"), ("ui/package.json",), False),
    ("ui/docs/README.md", ("ui/pnpm-lock.yaml", "ui/docs/README.md"), ("ui/package.json",), False),
])
def test_dependency_hint_is_scoped_to_the_assignment_and_keeps_ci_context(
    monkeypatch, tmp_path, assigned_path, changed_paths, tracked_manifests, expect_hint,
):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("IS_FORK_PR", "false")
    monkeypatch.setenv("SPECIALIST_DEPENDENCY_LOOKUP", "true")
    monkeypatch.setattr(cli.shutil, "which", lambda name: str(tmp_path / "npm"))
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    controller = cli.build_controller(cli.CliConfig.from_env(workspace=workspace))
    factory = controller._cli_session_factory
    factory.pr_changed_files = changed_paths
    factory.tracked_manifests = tracked_manifests
    factory.ci_check_context = "Same-head CI context"
    assignment = Assignment(
        id="one-component", title="Review one component", objective="Assess the changed behavior",
        obligation_ids=(), recipe_ids=(), lenses=(), seed_paths=(assigned_path,), boundary_paths=(),
        expected_evidence=(), estimated_turns=1, priority="normal",
    )
    session = factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )

    users = [event["content"] for event in session.conversation.events if event["kind"] == "user"]
    assert users[1:] == ["Same-head CI context"]
    payload = json.loads(users[0].split("\n", 1)[1])
    hint = payload.get("dependency_evidence_hint", "")
    assert bool(hint) == expect_hint
    if expect_hint:
        assert "may use inspect_dependency" in hint
        assert "exact resolved version" in hint
        assert "npm" not in hint


def test_specialist_prompt_requires_exact_honest_changed_locations(
    monkeypatch, tmp_path,
):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")

    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    assignment = Assignment(
        id="location-contract", title="Location contract",
        objective="Review one changed file", obligation_ids=(), recipe_ids=(),
        lenses=(), seed_paths=(), boundary_paths=(), expected_evidence=(),
        estimated_turns=1, priority="normal",
    )
    session = controller._cli_session_factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    prompt = session.conversation.system

    assert "exact changed repository path or `path:line`" in prompt
    assert "omit the line rather than inferring" in prompt
    assert "even when intent or real-world reachability is uncertain" in prompt
    assert "precise missing fact in the candidate itself" in prompt


def test_specialist_prompt_requires_authoritative_external_contract_evidence(
    monkeypatch, tmp_path,
):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")

    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    assignment = Assignment(
        id="external-contract", title="External contract",
        objective="Review one changed workflow", obligation_ids=(), recipe_ids=(),
        lenses=(), seed_paths=(), boundary_paths=(), expected_evidence=(),
        estimated_turns=1, priority="high",
    )
    session = controller._cli_session_factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    prompt = session.conversation.system.casefold()

    assert "external contract" in prompt
    assert "allowlisted authoritative documentation or source" in prompt
    assert "probably harmless" in prompt
    assert "report_investigation_lead" in prompt


def test_assignment_prompt_requires_diff_first_investigation(
    monkeypatch, tmp_path,
):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")

    controller = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))
    prompt = controller._cli_session_factory(
        Assignment(
            id="delivery",
            title="Worker delivery behavior",
            objective="Verify worker delivery behavior from changed diffs.",
            obligation_ids=("topology:worker:delivery",),
            recipe_ids=(),
            lenses=("delivery",),
            seed_paths=("worker/delivery.py",),
            boundary_paths=("queue/consumer.py",),
            expected_evidence=("implementation",),
            estimated_turns=1,
            priority="high",
        ),
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger(()),
        (),
        "session:test:g0",
    ).conversation.system

    assert prompt.index("read_pr_diff") < prompt.index("read_file")
    assert "assigned changed diffs first" in prompt
    assert "surrounding source" in prompt
    assert "bounded or truncated" in prompt
    assert "does not prove the omitted content is absent" in prompt


def test_specialist_assignment_message_serializes_semantic_brief_and_context(
    monkeypatch, tmp_path,
):
    from pr_reviewer.specialist_runtime.assignments import fallback_assignment_plan
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore
    from pr_reviewer.specialist_runtime.types import CoverageObligation

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    obligation = CoverageObligation(
        obligation_id="topology:worker:delivery",
        origin="topology",
        subject="worker delivery",
        explanation="Trace acknowledgement after persistence.",
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("The acknowledgement ordering is verified.",),
        risk_tier="high",
        scope=("worker/delivery.py",),
        seed_hints=("worker/delivery.py",),
        recipe_id="delivery",
        recipe_objective="Trace delivery through acknowledgement and retry.",
        recipe_invariants=("Failed work must not be acknowledged as successful.",),
    )
    assignment_item = fallback_assignment_plan(
        (obligation,),
        {
            "changed_files": ["worker/delivery.py"],
            "components": [{
                "id": "worker",
                "changed_files": ["worker/delivery.py"],
            }],
            "changed_contract_facts": {
                "worker/delivery.py": {
                    "change_type": "modifies",
                    "symbols": ["deliver"],
                    "hunk_summaries": [
                        "new lines 18-24: def deliver(message):",
                    ],
                    "action_inputs": [],
                    "workflow_steps": [],
                },
            },
        },
        config.runtime,
    ).assignments[0]

    session = controller._cli_session_factory(
        assignment_item,
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger((obligation,)),
        (obligation,),
        "session:test:g0",
    )
    content = session.conversation.events[0]["content"]
    payload = json.loads(content.split("\n", 1)[1])

    assert payload["obligation_briefs"] == [{
        "contract_selectors": {
            "subject": "worker delivery",
            "predicate_index:0": "The acknowledgement ordering is verified.",
            "invariant_index:0": "Failed work must not be acknowledged as successful.",
        },
        "evidence_hints": [],
        "target": "O1",
        "subject": "worker delivery",
        "explanation": "Trace acknowledgement after persistence.",
        "risk_tier": "high",
        "required_evidence": ["implementation"],
        "satisfaction_predicates": [
            "The acknowledgement ordering is verified.",
        ],
        "scope": ["worker/delivery.py"],
        "recipe_objective": "Trace delivery through acknowledgement and retry.",
        "recipe_invariants": ["Failed work must not be acknowledged as successful."],
    }]
    assert payload["changed_context"] == [{
        "path": "worker/delivery.py",
        "change_type": "modifies",
        "symbols": ["deliver"],
        "hunk_summaries": [
            "new lines 18-24: def deliver(message):",
        ],
        "action_inputs": [],
        "workflow_steps": [],
    }]
    assert "bounded orientation" in payload["changed_context_semantics"]


def test_improve_cannot_revoke_owned_changed_diff_authorization(
    monkeypatch, tmp_path,
):
    """Planner presentation changes cannot remove an owned diff from the tool."""
    from pr_reviewer.specialist_runtime.assignments import (
        apply_planner_transformations,
        fallback_assignment_plan,
    )
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore
    from pr_reviewer.specialist_runtime.types import CoverageObligation

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    monkeypatch.setenv("IS_FORK_PR", "false")
    monkeypatch.setenv("REPO", "owner/repo")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    obligation = CoverageObligation(
        obligation_id="topology:worker:delivery",
        origin="topology",
        subject="worker delivery",
        required_evidence_categories=("implementation",),
        scope=("worker/delivery.py",),
        seed_hints=("worker/delivery.py",),
    )
    topology = {
        "changed_files": ["worker/delivery.py"],
        "changed_contract_facts": {
            "worker/delivery.py": {"change_type": "modifies"},
        },
    }
    base = fallback_assignment_plan(
        (obligation,), topology, config.runtime,
    )
    improved = apply_planner_transformations(
        {
            "transformations": [{
                "kind": "improve",
                "assignment_id": base.assignments[0].id,
                "seed_paths": [],
                "boundary_paths": [],
            }],
        },
        base,
        (obligation,),
        config.runtime,
        topology=topology,
    ).plan.assignments[0]
    captured = {}

    def execute_tool(*args, **kwargs):
        captured.update(kwargs)
        return {"tool": args[0], "status": "ok", "result": {"content": "diff"}}

    monkeypatch.setattr(cli, "execute_tool_request", execute_tool)
    session = controller._cli_session_factory(
        improved,
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger((obligation,)),
        (obligation,),
        "session:test:g0",
    )

    session.execute_tool("read_pr_diff", {"path": "worker/delivery.py"})

    assert improved.seed_paths == ()
    assert improved.boundary_paths == ()
    assert captured["allowed_diff_paths"] == ("worker/delivery.py",)


def test_recovery_reuses_complete_semantic_assignment_prompt(
    monkeypatch, tmp_path,
):
    """Recovered sessions retain the exact initial semantic assignment."""
    from pr_reviewer.specialist_runtime.assignments import (
        Assignment,
        ChangedPathContext,
        ObligationBrief,
    )
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore
    from pr_reviewer.specialist_runtime.types import CoverageObligation

    monkeypatch.setenv("AI_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("AI_MODEL", "local-model")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    obligation = CoverageObligation(
        obligation_id="topology:worker:delivery",
        origin="topology",
        subject="worker delivery",
        explanation="Trace acknowledgement after persistence.",
        required_evidence_categories=("implementation",),
        satisfaction_predicates=("The acknowledgement ordering is verified.",),
        risk_tier="high",
        scope=("worker/delivery.py",),
        seed_hints=("worker/delivery.py",),
    )
    assignment = Assignment(
        id="delivery",
        title="Worker delivery behavior",
        objective="Verify worker delivery behavior from changed diffs.",
        obligation_ids=(obligation.id,),
        recipe_ids=(),
        lenses=("delivery",),
        seed_paths=("worker/delivery.py",),
        boundary_paths=(),
        expected_evidence=("implementation",),
        estimated_turns=1,
        priority="high",
        obligation_briefs=(ObligationBrief(
            obligation_id=obligation.id,
            subject=obligation.subject,
            explanation=obligation.explanation,
            risk_tier=obligation.risk_tier,
            required_evidence=obligation.required_evidence_categories,
            satisfaction_predicates=obligation.satisfaction_predicates,
            scope=obligation.scope,
        ),),
        changed_context=(ChangedPathContext(
            path="worker/delivery.py",
            change_type="modifies",
            symbols=("deliver",),
            hunk_summaries=("new lines 18-24: def deliver(message):",),
        ),),
        changed_context_omitted_paths=3,
    )
    change_overview = {
        "overview": "Worker delivery adds retry orchestration.",
        "key_changes": [{
            "path": "worker/delivery.py",
            "component": "worker",
            "summary": "Adds retry orchestration around delivery.",
        }],
        "cross_component_effects": [],
        "uncertainties": [],
    }
    session = controller._cli_session_factory(
        assignment,
        SessionLease(RunPhase.INITIAL, 10**20),
        None,
        EvidenceStore(),
        CoverageLedger((obligation,)),
        (obligation,),
        "session:test:g0",
        change_overview,
    )
    initial_assignment = session.conversation.events[0]["content"]

    session.recover("repetitive-transcript")

    recovered_assignment = session.conversation.events[0]["content"]
    payload = json.loads(recovered_assignment.split("\n", 1)[1])
    initial_payload = json.loads(initial_assignment.split("\n", 1)[1])
    assert all(payload[key] == value for key, value in initial_payload.items())
    assert payload["obligation_briefs"][0]["target"] == "O1"
    assert obligation.id not in recovered_assignment
    assert payload["changed_context"][0]["path"] == "worker/delivery.py"
    assert payload["changed_context_omitted_paths"] == 3
    assert payload["change_overview"] == change_overview_orientation(
        change_overview,
    )
    assert session.change_overview == change_overview
    assert payload["exploration_contract"].index("read_pr_diff") < (
        payload["exploration_contract"].index("read_file")
    )


def _shell_prompt_environment(
    tmp_path: Path, *, inline: str = "", file_name: str = "", mode: str = "replace"
) -> dict[str, str]:
    script_dir = Path(__file__).parents[1] / "scripts"
    config_source = (script_dir / "sections" / "config.sh").read_text(encoding="utf-8")
    functions = []
    for name in ("resolve_system_prompt", "apply_system_prompt_fragments"):
        match = re.search(
            rf"^{name}\(\) \{{\n(.*?)\n\}}", config_source, re.MULTILINE | re.DOTALL,
        )
        assert match is not None
        functions.append(f"{name}() {{\n{match.group(1)}\n}}\n")
    function_file = tmp_path / "prompt-functions.sh"
    function_file.write_text("\n".join(functions), encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "ACTION_SCRIPT_DIR": script_dir.as_posix(),
        "PROMPT_FUNCTION_FILE": function_file.as_posix(),
        "SYSTEM_PROMPT": inline,
        "SYSTEM_PROMPT_FILE": file_name,
        "SYSTEM_PROMPT_MODE": mode,
        "REVIEW_STRATEGY": "specialists",
        "REPO": "owner/repo",
        "PR_NUMBER": "17",
        "AI_BASE_URL": "http://localhost:1234/v1",
        "AI_MODEL": "local-model",
        "GH_TOKEN": "test-token",
    })
    script = r'''
set -euo pipefail
SCRIPT_DIR="$ACTION_SCRIPT_DIR"
error() { printf '%s\n' "$*" >&2; }
source "$PROMPT_FUNCTION_FILE"
SYSTEM_PROMPT_ADDENDUM=""
SYSTEM_PROMPT_IS_DEFAULT=0
resolve_system_prompt
apply_system_prompt_fragments
printf '%s\0%s\0%s\0%s\0' \
  "$SYSTEM_PROMPT" "${SYSTEM_PROMPT_IS_DEFAULT:-0}" \
  "${SYSTEM_PROMPT_ADDENDUM:-}" "$SYSTEM_PROMPT_MODE"
'''
    completed = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    prompt, is_default, addendum, resolved_mode, _ = completed.stdout.split(b"\0")
    return {
        **environment,
        "SYSTEM_PROMPT": prompt.decode(),
        "SYSTEM_PROMPT_IS_DEFAULT": is_default.decode(),
        "SYSTEM_PROMPT_ADDENDUM": addendum.decode(),
        "SYSTEM_PROMPT_MODE": resolved_mode.decode(),
    }


def test_shell_prompt_provenance_gives_specialists_neutral_default_and_custom_semantics(
    tmp_path
):
    default_env = _shell_prompt_environment(tmp_path)
    assert "Return STRICT JSON with keys verdict" in default_env["SYSTEM_PROMPT"]
    default_config = cli.CliConfig.from_env(default_env, workspace=tmp_path)
    assert default_config.system_prompt == cli._REVIEW_GUIDANCE

    custom_file = tmp_path / "review-prompt.txt"
    custom_file.write_text("FILE CUSTOM PROMPT", encoding="utf-8")
    cases = (
        ("INLINE CUSTOM PROMPT", "", "replace", "INLINE CUSTOM PROMPT"),
        ("", "review-prompt.txt", "replace", "FILE CUSTOM PROMPT"),
        (
            "INLINE CUSTOM PROMPT", "", "append",
            cli._REVIEW_GUIDANCE + "\n\nINLINE CUSTOM PROMPT",
        ),
        (
            "", "review-prompt.txt", "append",
            cli._REVIEW_GUIDANCE + "\n\nFILE CUSTOM PROMPT",
        ),
    )
    for inline, file_name, mode, expected in cases:
        resolved = _shell_prompt_environment(
            tmp_path, inline=inline, file_name=file_name, mode=mode,
        )
        config = cli.CliConfig.from_env(resolved, workspace=tmp_path)
        assert config.system_prompt == expected
        assert "Return STRICT JSON with keys verdict" not in config.system_prompt


def test_cli_ignores_legacy_source_hosts_and_warns_for_aliases(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ALLOWED_SOURCE_HOSTS", "example.com")
    monkeypatch.setenv("SPECIALIST_CONFIG_FILE", ".github/custom-specialists.json")
    monkeypatch.setenv("SPECIALIST_MAX_INITIAL_PASSES", "3")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    cli.emit_deprecation_warnings(config)
    warning = capsys.readouterr().err
    assert "SPECIALIST_CONFIG_FILE" in warning
    assert "SPECIALIST_MAX_INITIAL_PASSES" in warning
    assert "ALLOWED_SOURCE_HOSTS" in warning


def test_invalid_current_policy_fails_before_any_review(monkeypatch, tmp_path):
    write_review_workspace(tmp_path)
    policy = tmp_path / ".github" / "ai-review-policy.json"
    policy.parent.mkdir(exist_ok=True)
    policy.write_text('{"version":2,"sources":"not-an-array"}', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))

    with pytest.raises(ValueError, match="migrat"):
        cli.load_workspace(cli.CliConfig.from_env())


def test_automatic_policy_change_uses_base_head_non_widening_policy(
    monkeypatch, tmp_path,
):
    write_review_workspace(tmp_path)
    policy = tmp_path / ".github" / "ai-review-policy.json"
    policy.parent.mkdir(exist_ok=True)
    policy.write_text(json.dumps({
        "version": 3,
        "publishing": {
            "allowed_modes": ["review_verdict"], "allow_approve": True,
        },
    }), encoding="utf-8")
    base_policy = json.dumps({
        "version": 3,
        "publishing": {
            "allowed_modes": ["comment"], "allow_approve": False,
        },
    }).encode()

    class Result:
        returncode = 0
        stdout = base_policy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(cli, "_tracked_paths", lambda *_: ())
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: Result())

    workspace = cli.load_workspace(cli.CliConfig.from_env())

    assert workspace.inputs.policy.publishing["allowed_modes"] == ("comment",)
    assert workspace.inputs.policy.publishing["allow_approve"] is False
    authorization = workspace.inputs.pr_metadata["policy_authorization"]
    assert authorization["changed"] is True
    assert authorization["authorized"] is False
    assert "non-widening" in " ".join(workspace.inputs.configuration_warnings)


@pytest.mark.parametrize(("environment", "allowed"), [
    ({"PR_REVIEWER_LOCAL_COMPETITION": "true"}, True),
    ({"GITHUB_EVENT_NAME": "pull_request", "PR_REVIEWER_LOCAL_COMPETITION": "true"}, False),
    ({"GITHUB_ACTIONS": "true", "PR_REVIEWER_LOCAL_COMPETITION": "true"}, False),
])
def test_head_only_policy_source_requires_arena_or_hosted_authorization(
    monkeypatch, tmp_path, environment, allowed,
):
    policy_path = tmp_path / "arena-policy.json"
    policy_path.write_text(json.dumps({
        "version": 3,
        "sources": [{"host": "developer.themoviedb.org", "path_prefixes": ["/reference"]}],
    }), encoding="utf-8")
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=b'{"version":3,"sources":[]}',
    ))
    config = cli.CliConfig.from_env({
        "REVIEW_POLICY_FILE": "arena-policy.json", **environment,
    }, workspace=tmp_path)

    decision, degraded, _ = cli._authorized_policy(config, base_sha="a" * 40)

    assert decision.authorized is allowed
    assert degraded is not allowed
    assert [source.host for source in decision.policy.sources] == (
        ["developer.themoviedb.org"] if allowed else []
    )


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "pull_request"])
def test_manual_rereview_authorizes_validated_head_policy(monkeypatch, tmp_path, event_name):
    write_review_workspace(tmp_path)
    policy = tmp_path / ".github" / "ai-review-policy.json"
    policy.parent.mkdir(exist_ok=True)
    policy.write_text(json.dumps({
        "version": 3,
        "publishing": {
            "allowed_modes": ["review_comment"], "allow_approve": False,
        },
    }), encoding="utf-8")
    base_policy = json.dumps({
        "version": 3,
        "publishing": {
            "allowed_modes": ["comment"], "allow_approve": False,
        },
    }).encode()

    class Result:
        returncode = 0
        stdout = base_policy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    if event_name == "pull_request":
        event_path = tmp_path / "event.json"
        event_path.write_text('{"action":"labeled","label":{"name":"ai-review"}}', encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
        monkeypatch.setenv("REREVIEW_LABEL", "ai-review")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(cli, "_tracked_paths", lambda *_: ())
    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: Result())

    workspace = cli.load_workspace(cli.CliConfig.from_env())

    assert workspace.inputs.policy.publishing["allowed_modes"] == (
        "review_comment",
    )
    assert workspace.inputs.pr_metadata["policy_authorization"]["authorized"] is True


def test_deleting_v3_policy_cannot_switch_automatic_run_to_legacy_authority(
    monkeypatch, tmp_path,
):
    write_review_workspace(tmp_path)
    legacy = tmp_path / ".github" / "ai-review-specialists.json"
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_text(json.dumps({
        "version": 1,
        "recipes": [{
            "id": "legacy", "objective": "Legacy review",
        }],
    }), encoding="utf-8")
    base_v3 = json.dumps({
        "version": 3,
        "publishing": {
            "allowed_modes": ["comment"], "allow_approve": False,
        },
    }).encode()
    base_legacy = legacy.read_bytes()

    class Result:
        def __init__(self, returncode, stdout=b""):
            self.returncode = returncode
            self.stdout = stdout

    def git_run(arguments, **_kwargs):
        revision_path = arguments[-1]
        if revision_path.endswith(".github/ai-review-policy.json"):
            return Result(0, base_v3)
        if revision_path.endswith(".github/ai-review-specialists.json"):
            return Result(0, base_legacy)
        raise AssertionError(arguments)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPO", "owner/repo")
    monkeypatch.setattr(cli, "_git_changed_files", lambda *_: ("src/app.py",))
    monkeypatch.setattr(cli, "_tracked_paths", lambda *_: ())
    monkeypatch.setattr(cli.subprocess, "run", git_run)

    workspace = cli.load_workspace(cli.CliConfig.from_env())

    assert workspace.inputs.policy.publishing["allowed_modes"] == ("comment",)
    assert workspace.inputs.pr_metadata["policy_authorization"]["changed"] is True
    assert "non-widening" in " ".join(workspace.inputs.configuration_warnings)


@pytest.mark.parametrize("support,accepted", [
    ("docs/DeveloperGuide.md", True),
    ("docs/Untracked.md", False),
    ("docs/.env", False),
    ("docs/Missing.md", False),
])
def test_cli_accepts_only_readable_tracked_lead_support(monkeypatch, tmp_path, support, accepted):
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "model")
    monkeypatch.setenv("IS_FORK_PR", "false")
    (tmp_path / "docs").mkdir()
    for path in ("review.py", "docs/DeveloperGuide.md", "docs/Untracked.md", "docs/.env"):
        (tmp_path / path).write_text("fallback contract", encoding="utf-8")
    factory = cli.build_controller(cli.CliConfig.from_env(workspace=tmp_path))._cli_session_factory
    factory.pr_changed_files = ("review.py",)
    factory.tracked_paths = frozenset({"review.py", "docs/DeveloperGuide.md", "docs/.env", "docs/Missing.md"})
    session = factory(
        Assignment(
            id="lead", title="Lead", objective="Review the fallback", obligation_ids=(),
            recipe_ids=(), lenses=(), seed_paths=("review.py",), boundary_paths=(),
            expected_evidence=(), estimated_turns=1, priority="normal",
        ),
        SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    session._execute_calls(({
        "id": "read-anchor", "name": "read_file",
        "arguments": json.dumps({"path": "review.py"}),
    },))
    evidence_id = json.loads(session.conversation.events[-1]["content"])["evidence_id"]
    session._execute_calls(({
        "id": "report", "name": "report_investigation_lead",
        "arguments": json.dumps({
            "summary": "The fallback may contradict its documented contract.",
            "affected_paths": ["review.py"],
            "supporting_paths": [support],
            "evidence_ids": [evidence_id],
            "next_action": "Read the documented fallback.",
            "required_capability": "repository",
        }),
    },))

    assert json.loads(session.conversation.events[-1]["content"])["accepted"] is accepted
    assert session.changed_files == ("review.py",)


@pytest.mark.parametrize("fork_state", ["true", "false"])
def test_fork_sessions_do_not_advertise_tools_without_explicit_opt_in(monkeypatch, tmp_path, fork_state):
    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "model")
    monkeypatch.setenv("IS_FORK_PR", fork_state)
    monkeypatch.setenv("TOOL_ENABLE_FOR_FORKS", "false")
    monkeypatch.setenv("SEARCH_URL", "https://search.example.com/search")
    monkeypatch.setenv("TOOL_ALLOWED_GH_API_REPOS", "vendor/action")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    factory = controller._cli_session_factory
    factory.source_policy = cli.SourcePolicy(())
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.budget import SessionLease
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore
    from pr_reviewer.specialist_runtime.types import RunPhase

    assignment = Assignment(
        id="a", title="A", objective="Review", obligation_ids=(), recipe_ids=(),
        lenses=(), seed_paths=(), boundary_paths=(), expected_evidence=(),
        estimated_turns=1, priority="normal",
    )
    session = factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )
    if fork_state == "true":
        assert session.conversation.tool_schemas == []
    else:
        names = {schema["name"] for schema in session.conversation.tool_schemas}
        assert {"web_search", "web_fetch_search_result"} <= names
        assert "web_fetch" not in names


@pytest.mark.parametrize("fork_state", ["unknown", ""])
def test_unknown_fork_identity_disables_specialist_tools(
    monkeypatch, tmp_path, fork_state,
):
    monkeypatch.setenv("AI_BASE_URL", "http://model.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "model")
    if fork_state:
        monkeypatch.setenv("IS_FORK_PR", fork_state)
    else:
        monkeypatch.delenv("IS_FORK_PR", raising=False)
    monkeypatch.setenv("TOOL_ENABLE_FOR_FORKS", "true")
    config = cli.CliConfig.from_env(workspace=tmp_path)
    controller = cli.build_controller(config)
    factory = controller._cli_session_factory
    factory.source_policy = cli.SourcePolicy(())
    from pr_reviewer.specialist_runtime.assignments import Assignment
    from pr_reviewer.specialist_runtime.coverage import CoverageLedger
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    assignment = Assignment(
        id="a", title="A", objective="Review", obligation_ids=(),
        recipe_ids=(), lenses=(), seed_paths=(), boundary_paths=(),
        expected_evidence=(), estimated_turns=1, priority="normal",
    )
    session = factory(
        assignment, SessionLease(RunPhase.INITIAL, 10**20), None,
        EvidenceStore(), CoverageLedger(()), (), "session:test:g0",
    )

    assert session.conversation.tool_schemas == []


def test_component_coverage_labels_identify_boundary_and_participant():
    from pr_reviewer.specialist_runtime.cli import _component_coverage_summary

    coverage = {
        boundary: {"owner_component_id": "java-backend", "participant_id": "java-backend",
                   "boundary_id": boundary, "status": "unresolved", "scope": []}
        for boundary in ("http-api", "persistence", "worker-messages")
    }
    coverage["mobile"] = {
        "owner_component_id": "java-backend", "participant_id": "mobile-client",
        "boundary_id": "http-api", "status": "partially_covered", "scope": [],
    }
    text = "\n".join(_component_coverage_summary({"coverage": coverage})).replace("\\", "")
    for boundary in ("http-api", "persistence", "worker-messages"):
        assert f"{boundary} / java-backend" in text
    assert "http-api / mobile-client (owner: java-backend)" in text
    assert "java-backend / java-backend" not in text
