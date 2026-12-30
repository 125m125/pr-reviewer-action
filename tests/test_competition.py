import getpass
import hashlib
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import competition


def test_arena_config_passes_policy_and_model_efforts_to_review_container(tmp_path, monkeypatch):
    env = competition.review_environment(
        {"review_policy_file": ".github/pr-policy.json"},
        {"review_policy_file": ".github/replacement.json"},
        {"ai_model": "qwen4", "ai_reasoning_effort": "high", "ai_no_reasoning_effort": "off"},
        {},
    )
    launches = []

    def docker(*args, **kwargs):
        if args[0] == "create":
            launches.append((args, kwargs["env"]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(competition, "docker_command", docker)
    assert competition.run_attempt(
        attempt_dir=tmp_path,
        settings=env,
        target={"repo": "owner/repo", "number": "216", "head": "abc", "image": "image",
                "objects": tmp_path, "token": "test-token"},
        timeout=30,
    ) == 0
    (args, docker_env), = launches
    assert ("--env", "PR_REVIEWER_LOCAL_COMPETITION") in tuple(zip(args, args[1:]))
    assert docker_env["PR_REVIEWER_LOCAL_COMPETITION"] == "true"
    assert docker_env["REVIEW_POLICY_FILE"] == ".github/replacement.json"
    assert docker_env["AI_REASONING_EFFORT"] == "high"
    assert docker_env["AI_NO_REASONING_EFFORT"] == "off"
    assert docker_env["ALLOW_APPROVE"] == "false"


def test_arena_stages_operator_policy_for_the_container(tmp_path, monkeypatch):
    policy = b'{"version":3,"sources":[{"host":"wiremock.org"}]}'
    launches = []

    def docker(*args, **kwargs):
        if args[0] == "create":
            launches.append(kwargs["env"]["REVIEW_POLICY_FILE"])
            assert (tmp_path / "operator-policy.json").read_bytes() == policy
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(competition, "docker_command", docker)
    assert competition.run_attempt(
        attempt_dir=tmp_path, settings={"REVIEW_POLICY_FILE": ".github/pr-policy.json"},
        target={"repo": "owner/repo", "number": "216", "head": "abc", "image": "image",
                "objects": tmp_path, "token": "test-token", "operator_policy": policy},
        timeout=30,
    ) == 0
    assert launches == [".pr-reviewer-competition-policy.json"]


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


def test_shutdown_waits_for_windows_handoff_only_when_confirmed(monkeypatch):
    calls = []
    monkeypatch.setattr(competition, "shutdown_dialog", lambda: False)
    monkeypatch.setattr(competition.subprocess, "run", lambda *args, **kwargs: calls.append(args[0]))
    monkeypatch.setattr(competition.time, "sleep", lambda seconds: calls.append(seconds))
    competition.finish({"shutdown_after_run": True})
    assert calls == []
    monkeypatch.setattr(competition, "shutdown_dialog", lambda: True)
    competition.finish({})
    assert calls == []
    competition.finish({"shutdown_after_run": True})
    assert calls == [["shutdown.exe", "/s", "/t", "0"], 30]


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
        "policy": {"digest": "test-digest", "authorization": {"authorized": True}},
    }), encoding="utf-8")
    record = {"status": "timeout"}
    competition.record_review(tmp_path, tmp_path, record)
    assert record["evaluation_status"] == "degraded"
    assert record["policy"] == {"digest": "test-digest", "authorization": {"authorized": True}}
    assert record["usage"]["specialist"] == {
        "model_turns": 2, "tool_calls": 5, "prompt_tokens": 100, "completion_tokens": 30
    }


@pytest.mark.parametrize("token_in_env", [True, False], ids=["env-token", "prompted-token"])
@pytest.mark.parametrize("use_operator_policy", [False, True])
def test_relative_output_dir_exports_review_artifacts(tmp_path, monkeypatch, token_in_env, use_operator_policy):
    examples = tmp_path / "examples"
    examples.mkdir()
    (examples / "workflow.yml").write_text(
        "jobs: {review: {steps: [{uses: 125m125/pr-reviewer-action@rev}]}}",
        encoding="utf-8",
    )
    config = examples / "competition.local.json"
    policy = b'{"version":3,"sources":[{"host":"wiremock.org"}]}'
    if use_operator_policy:
        (tmp_path / "historical-policy.json").write_bytes(policy)
    config.write_text(json.dumps({
        "pull_request": "https://github.com/example/project/pull/16",
        **({"workflow_file": "workflow.yml"} if use_operator_policy else {}),
        "output_dir": "../competition-results",
        **({"policy_file": "../historical-policy.json"} if use_operator_policy else {}),
        "models": [{
            "name": "local",
            "start": ["model-server"],
            "ready_url": "http://localhost:8080/health",
            "inputs": {"ai_model": "local", "ai_base_url": "http://host.docker.internal:8080/v1"},
        }],
    }), encoding="utf-8")
    if token_in_env:
        monkeypatch.setenv("GH_TOKEN", "test-token")
    else:
        monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(competition.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def prompt(_message):
        assert not token_in_env
        return "test-token"

    def read_pr(*args, env=None, **kwargs):
        gh_env = os.environ if env is None else env
        assert gh_env["GH_TOKEN"] == "test-token"
        return json.dumps({"number": 16, "head": {"sha": "abc"}, "base": {"sha": "def"}})

    monkeypatch.setattr(getpass, "getpass", prompt)
    monkeypatch.setattr(competition.subprocess, "check_output", read_pr)
    monkeypatch.setattr(competition, "git_output", lambda *args: "abc")
    def docker(*args, **kwargs):
        if args[0] == "run":
            env = kwargs["env"]
            assert env["GH_TOKEN"] == "test-token"
            assert env["PR_HEAD_SHA"] == "abc"
            assert env["PR_BASE_SHA"] == "def"
            assert env["READ_PR_WORKFLOW"] == ("0" if use_operator_policy else "1")
            assert "test-token" not in args
            return SimpleNamespace(stdout=(examples / "workflow.yml").read_text(encoding="utf-8"))
        return SimpleNamespace(stdout="linux\n", returncode=0)

    monkeypatch.setattr(competition, "docker_command", docker)

    def collect_fixture_review(models, base, output, target):
        assert target["token"] == "test-token"
        assert target.get("operator_policy") == (policy if use_operator_policy else None)
        attempt = output / "local" / "attempt-01"
        workspace = attempt / "workspace"
        grading = output / "grading"
        workspace.mkdir(parents=True)
        grading.mkdir()
        competition.write_json(workspace / "ai-output.json", {
            "verdict": "request_changes", "findings": [{"title": "Incorrect total"}],
            "review_markdown": "Fix the total.",
        })
        competition.write_json(workspace / "specialist-review-artifact.json", {
            "evaluation_status": "complete", "budgets": {"totals": {"model_turns": 2}},
        })
        record = {"id": "test-review", "status": "completed"}
        competition.record_review(attempt, grading, record)
        competition.write_json(output / "summary.json", [record])
        return 0

    monkeypatch.setattr(competition, "run_models", collect_fixture_review)
    assert competition.competition(config) == 0
    run, = (tmp_path / "competition-results").iterdir()
    grading = json.loads((run / "grading" / "test-review.json").read_text(encoding="utf-8"))
    assert grading["findings"] == [{"title": "Incorrect total"}]
    record, = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    assert record["verdict"] == "request_changes"
    assert record["findings_count"] == 1
    assert record["usage"]["specialist"] == {"model_turns": 2}
    assert not list(run.glob("pr-objects-*"))
    metadata = json.loads((run / "run.json").read_text(encoding="utf-8"))
    assert metadata["head"] == "abc" and metadata["base"] == "def"
    assert metadata["policy_selection"] == ("operator_file" if use_operator_policy else "head")
    if use_operator_policy:
        assert metadata["policy_sha256"] == hashlib.sha256(policy).hexdigest()
        assert metadata["models"][0]["review_settings"]["REVIEW_POLICY_FILE"] == ".pr-reviewer-competition-policy.json"
