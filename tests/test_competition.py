import json
import subprocess
import sys

import pytest

from scripts import competition


def test_workflow_settings_precedence(tmp_path):
    workflow = tmp_path / "workflow.yml"
    workflow.write_text(
        "jobs:\n  review:\n    steps:\n"
        "      - uses: 125m125/pr-reviewer-action@old-revision\n"
        "        with:\n"
        "          ai_model: old-model\n"
        "          ai_request_timeout_sec: '100'\n"
        "          model_context_tokens: '64000'\n"
        "          search_url: ${{ vars.SEARCH }}\n"
        "          publish_review_comment: true\n",
        encoding="utf-8",
    )
    settings = competition.workflow_inputs(workflow.read_text())
    env = competition.review_environment(
        settings,
        {"ai_request_timeout_sec": 300},
        {"ai_model": "qwen", "model_context_tokens": 32000},
        {"SEARCH": "https://search.example.org"},
    )
    assert env["AI_MODEL"] == "qwen"
    assert env["AI_REQUEST_TIMEOUT_SEC"] == "300"
    assert env["MODEL_CONTEXT_TOKENS"] == "32000"
    assert env["SEARCH_URL"] == "https://search.example.org"
    assert "PUBLISH_REVIEW_COMMENT" not in env


def test_failed_attempt_is_recorded_before_next_model(tmp_path, monkeypatch):
    events = []

    class Process:
        def terminate(self):
            events.append("stop")

        def wait(self, timeout):
            return 0

        def poll(self):
            return None

    def start(args, **kwargs):
        events.append(args[0])
        return Process()

    def run_attempt(*, attempt_dir, **kwargs):
        events.append("review")
        if events == ["first", "review"]:
            raise subprocess.TimeoutExpired("docker", 1)
        (attempt_dir / "workspace" / "ai-output.json").write_text(
            '{"verdict":"approve","findings":[],"review_markdown":"Looks good"}',
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(competition.subprocess, "Popen", start)
    monkeypatch.setattr(competition, "endpoint_ready", lambda *args: False)
    monkeypatch.setattr(competition, "wait_ready", lambda *args: None)
    monkeypatch.setattr(competition, "run_attempt", run_attempt)
    models = [
        ({"name": "first", "start": ["first"], "ready_url": "http://localhost", "attempts": 2}, {}),
        ({"name": "second", "start": ["second"], "ready_url": "http://localhost"}, {}),
    ]
    assert competition.run_models(models, tmp_path, tmp_path, {}) == 1
    assert events == ["first", "review", "review", "stop", "second", "review", "stop"]
    report = json.loads((tmp_path / "summary.json").read_text())
    assert [attempt["status"] for attempt in report] == ["timeout", "completed", "completed"]
    assert len(list((tmp_path / "grading").glob("*.json"))) == 2


def test_shutdown_is_opt_in_and_respects_cancel(monkeypatch):
    calls = []
    monkeypatch.setattr(competition, "shutdown_dialog", lambda: False)
    monkeypatch.setattr(competition.subprocess, "run", lambda *args, **kwargs: calls.append(args[0]))
    competition.finish({"shutdown_after_run": True})
    assert calls == []
    monkeypatch.setattr(competition, "shutdown_dialog", lambda: True)
    competition.finish({"shutdown_after_run": True})
    assert calls == [["shutdown.exe", "/s", "/t", "0"]]


def test_running_endpoint_is_rejected_before_launch(tmp_path, monkeypatch):
    def unexpected_start(*args, **kwargs):
        pytest.fail("A process was started on an already healthy endpoint")

    monkeypatch.setattr(competition.subprocess, "Popen", unexpected_start)
    monkeypatch.setattr(competition, "endpoint_ready", lambda *args: True, raising=False)
    model = {"name": "qwen", "start": ["qwen"], "ready_url": "http://localhost:8080/health"}
    assert competition.run_models([(model, {})], tmp_path, tmp_path, {}) == 1
    result = json.loads((tmp_path / "summary.json").read_text())
    assert result[0]["status"] == "startup_failed"


def test_evidence_command_config_requires_local_override():
    model = {
        "name": "qwen", "start": [sys.executable], "ready_url": "http://localhost:8080/health",
        "inputs": {"ai_model": "qwen", "ai_base_url": "http://host.docker.internal:8080/v1"},
    }
    config = {"models": [model]}
    _, env = competition.validate_models(config, {"evidence_providers_file": "from-workflow.json"})[0]
    assert env["EVIDENCE_PROVIDERS_FILE"] == ""

    config["inputs"] = {"evidence_providers_file": "explicit.json"}
    _, env = competition.validate_models(config, {})[0]
    assert env["EVIDENCE_PROVIDERS_FILE"] == "explicit.json"


def test_specialist_stats_are_in_attempt_summary(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "specialist-review-artifact.json").write_text(json.dumps({
        "budgets": {
            "totals": {"model_turns": 2, "tool_calls": 5},
            "request_attempts": [
                {"actual_prompt_tokens": 40, "actual_completion_tokens": 10},
                {"actual_prompt_tokens": 60, "actual_completion_tokens": 20},
            ],
        },
        "evaluation_status": "degraded",
    }), encoding="utf-8")
    record = {"status": "timeout"}
    competition.record_review(tmp_path, tmp_path, record)
    assert record["evaluation_status"] == "degraded"
    assert record["usage"]["specialist"] == {
        "model_turns": 2, "tool_calls": 5, "prompt_tokens": 100, "completion_tokens": 30
    }
