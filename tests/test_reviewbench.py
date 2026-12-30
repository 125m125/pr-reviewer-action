import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import reviewbench, reviewbench_batch


@pytest.mark.parametrize("choices, expected", [([True], True), ([None], None), ([False], False)])
def test_search_retry_skip_or_cancel(monkeypatch, choices, expected):
    import sys
    ready = iter([False, True])
    monkeypatch.setattr(reviewbench_batch, "search_ready", lambda *_: next(ready))
    box = SimpleNamespace(askyesnocancel=lambda *_: choices.pop())
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(messagebox=box))
    assert reviewbench_batch.check_search([], "image") is expected


def test_export_retains_unanchored_findings_and_accepts_empty_review(tmp_path):
    pr = {"repo": "https://github.com/acme/example", "pr_number": 1,
          "base": "a" * 40, "head": "b" * 40}
    output = tmp_path / "findings.json"
    notes = [
        {"file": "src/main.py", "start_line": 1, "line": 2, "message": "The count is off by one."},
        {"file": "src/main.py", "line": None, "message": "The migration is incomplete."},
        {"file": "src/deleted.py", "line": 1, "message": "The old API was removed."},
    ]
    reviewbench.export_findings(output, pr, "reviewer", notes, {"src/main.py": 3})
    assert json.loads(output.read_text())["findings"] == [{
        "file": "src/main.py", "start_line": 1, "end_line": 2,
        "message": "The count is off by one.", "producer": "reviewer",
    }]
    assert json.loads((tmp_path / "unscored-findings.json").read_text()) == notes[1:]

    reviewbench.export_findings(output, pr, "reviewer", [], {})
    assert json.loads(output.read_text())["findings"] == []


def test_snapshot_rejects_mismatched_metadata_before_review(tmp_path):
    metadata = tmp_path / "pr.json"
    metadata.write_text(json.dumps({"nwo": "acme/example", "pr_number": 1,
                                    "base": "a" * 40, "head": "b" * 40}))
    with pytest.raises(ValueError, match="metadata disagrees"):
        reviewbench.load_case({"RB_PR_JSON": str(metadata), "RB_NWO": "acme/example",
                               "RB_PR_NUMBER": "1", "RB_BASE": "a" * 40, "RB_HEAD": "c" * 40})


def test_tool_audit_keeps_denied_targets_without_credentials(tmp_path):
    audit = tmp_path / "tool-audit.jsonl"
    record = reviewbench.make_tool_audit(audit)
    record("review-1", "web_fetch", {"url": "https://user:password@example.org/docs?token=private"}, "errors",
           stage="tool_conversation", returned_content=False)
    record("review-1", "web_fetch", {"url": "https://go.dev/doc/"}, "successful",
           stage="tool_conversation", returned_content=True)
    record("review-1", "web_fetch", {"url": "https://["}, "rejected",
           stage="tool_conversation", returned_content=False)
    denied, allowed, malformed = [json.loads(row) for row in audit.read_text().splitlines()]
    assert denied["target"]["url"].startswith("https://example.org/docs")
    assert "private" not in denied["target"]["url"]
    assert not denied["returned_content"]
    assert allowed["returned_content"]
    assert malformed["target"] == {"url": "[invalid target]"}


def test_degraded_review_keeps_diagnostic_findings_out_of_scored_output(tmp_path, monkeypatch):
    output = tmp_path / "answer.json"
    monkeypatch.setenv("RB_OUT", str(output))
    monkeypatch.setenv("RB_REPO", str(tmp_path))
    monkeypatch.setenv("RB_DIFF", "diff")
    monkeypatch.setenv("RB_AGENT", "test")
    monkeypatch.setattr(reviewbench, "load_case", lambda env: ({"head": "abc"}, {}))
    monkeypatch.setattr(reviewbench, "write_snapshot", lambda *args: None)
    monkeypatch.setattr(reviewbench, "review_config", lambda *args: SimpleNamespace(
        default_model="test", temperature=0, reasoning_effort="high"))

    def run(config, snapshot_root, **kwargs):
        reviewbench.write_json(snapshot_root / "review-notes.json", [
            {"kind": "finding", "markdown": "Preserve this claim", "line": None},
            {"kind": "verification_request", "markdown": "Other note"},
        ])
        reviewbench.write_json(snapshot_root / "specialist-run-status.json", {"evaluation_status": "degraded"})

    monkeypatch.setattr(reviewbench, "run_specialist_review", run)
    with pytest.raises(RuntimeError, match="degraded"):
        reviewbench.main()
    assert not output.exists()
    diagnostic = json.loads((tmp_path / "reviewer/degraded-findings.json").read_text())
    assert diagnostic["scored"] is False
    assert [item["message"] for item in diagnostic["findings"]] == ["Preserve this claim"]
    assert json.loads((tmp_path / "attempt-status.json").read_text())["status"] == "failed"


def test_placeholder_repository_feedback_and_verified_sources():
    from pr_reviewer.platform import _validate_endpoint
    error = _validate_endpoint("repos/{owner}/{repo}/contents", (), "org/repo")["error"]
    assert "Replace" in error and "git_grep" in error
    dependencies = set(reviewbench_batch.FULL_RUN_DEPENDENCIES.split(","))
    assert {
        "pytorch/pytorch", "microsoft/winget-pkgs", "biolink/resource-ingest-guide-schema",
        "skylot/jadx", "test-unit/test-unit", "dotnet/docfx", "openai/codex", "monarch-initiative/koza",
        "biolink/biolink-model-toolkit", "livewire/livewire", "changesets/action", "github/rest-api-description",
    } <= dependencies
    assert dependencies.isdisjoint({"biolink/koza", "monarch-initiative/bmt"})


def test_verified_repository_rename_only_routes_to_explicitly_allowed_destination(tmp_path):
    from pr_reviewer.platform import _validate_endpoint

    env = {"RB_NWO": "acme/example", "RB_MODEL_BASE_URL": "http://model/v1", "RB_CONFIG_MODEL": "test"}
    baseline = reviewbench.review_config(env, tmp_path, tmp_path, "a" * 40)
    full = reviewbench.review_config({**env, "RB_SOURCE_POLICY": "full"}, tmp_path, tmp_path, "a" * 40)
    allowed = ("reatom/reatom",)
    request = {"repository": "artalar/reatom", "path": "src/createAtom.ts", "ref": "b" * 40}
    route = full.canonical_github_arguments
    assert baseline.canonical_github_arguments("read_remote_file", request, allowed) == request
    assert route("read_remote_file", request, ()) == request
    assert route("read_remote_file", request, allowed) == {**request, "repository": allowed[0]}
    assert request["repository"] == "artalar/reatom"
    for endpoint in ("repos/artalar/reatom/contents/packages/core-v2/src", "/Artalar/Reatom/commits/abc",
                     "search/code?q=repo:artalar/reatom+createAtom", "search/code?q=createAtom+repo%3Aartalar%2Freatom"):
        result = route("gh_api", {"endpoint": endpoint}, allowed)
        assert _validate_endpoint(result["endpoint"], allowed, "")["repo_key"] == allowed[0]
    for endpoint in ("repos/artalar/reatom-fork/contents", "repos/other/project/contents/artalar/reatom"):
        assert route("gh_api", {"endpoint": endpoint}, allowed)["endpoint"] == endpoint


def test_search_can_be_enabled_by_the_reviewbench_operator(tmp_path):
    from pr_reviewer.conversation import web_tool_schemas
    from pr_reviewer.specialist_runtime.policy import load_review_policy
    from pr_reviewer.specialist_runtime.web_evidence import SourcePolicy

    env = {"RB_NWO": "acme/example", "RB_MODEL_BASE_URL": "http://model/v1", "RB_CONFIG_MODEL": "test"}
    policy = SourcePolicy.from_review_policy(load_review_policy(reviewbench.POLICY))
    for settings, expected in (
        ({}, False),
        ({"SEARCH_URL": "http://host.docker.internal:8888/search", "ALLOW_PRIVATE_SEARCH_URL": "true"}, True),
    ):
        config = reviewbench.review_config({**env, **settings}, tmp_path, tmp_path, "a" * 40)
        assert (config.max_tokens, config.planner_max_tokens) == (8192, 8192)
        assert config.runtime.max_followup_sessions == 16
        catalog = web_tool_schemas(config.search_url, policy, config.allow_private_search_url)
        assert any(tool["name"] == "web_search" for tool in catalog) is expected


def test_benchmark_uses_shared_budgets_and_respects_smaller_explicit_limits(tmp_path):
    env = {"RB_NWO": "acme/example", "RB_MODEL_BASE_URL": "http://model/v1", "RB_CONFIG_MODEL": "test"}
    runtime = reviewbench.review_config(env, tmp_path, tmp_path, "a" * 40).runtime
    assert runtime.session_limits.model_turns == runtime.max_total_model_turns == 320
    assert runtime.session_limits.tool_calls == runtime.max_total_tool_calls == 640
    env["SPECIALIST_MAX_MODEL_TURNS_PER_SESSION"] = "23"
    assert reviewbench.review_config(env, tmp_path, tmp_path, "a" * 40).runtime.session_limits.model_turns == 23


def test_search_sources_are_allowlisted_narrowly():
    from pr_reviewer.specialist_runtime.policy import load_review_policy
    from pr_reviewer.specialist_runtime.web_evidence import SourcePolicy

    policy = SourcePolicy.from_review_policy(load_review_policy(reviewbench.POLICY))
    for host in ("sqlite.org", "www.sqlite.org"):
        assert policy.classify(f"https://{host}/wal.html").approved
        assert policy.classify(f"https://{host}/walformat.html").approved
        assert not policy.classify(f"https://{host}/download.html").approved
    base = "https://nodejs.org/download/release/v20.1.0"
    assert policy.classify(f"{base}/docs/api/diagnostics_channel.html").approved
    assert not policy.classify(f"{base}/SHASUMS256.txt").approved


def test_full_source_policy_adds_only_the_curated_doc_paths(tmp_path):
    from pr_reviewer.specialist_runtime.policy import load_review_policy
    from pr_reviewer.specialist_runtime.web_evidence import SourcePolicy

    baseline = SourcePolicy.from_review_policy(load_review_policy(reviewbench.source_policy_file({}, tmp_path)))
    full_file = reviewbench.source_policy_file({"RB_SOURCE_POLICY": "full"}, tmp_path)
    full = SourcePolicy.from_review_policy(load_review_policy(full_file))
    for url in (
        "https://git-scm.com/docs/git-push",
        "https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api",
        "https://docs.github.com/en/rest/pulls/pulls",
        "https://docs.github.com/en/rest/pulls/reviews",
        "https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax",
        "https://koza.monarchinitiative.org/Ingests/transform/",
        "https://koza.monarchinitiative.org/Usage/CLI/",
        "https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Last-Modified",
        "https://manpages.debian.org/bookworm/iputils-ping/ping.8.en.html",
        "https://docs.kernel.org/networking/ip-sysctl.html",
        "https://livewire.laravel.com/docs/3.x/navigate",
        "https://livewire.laravel.com/docs/4.x/upgrading",
        "https://learn.microsoft.com/en-us/windows/package-manager/package/manifest",
        "https://pkg.go.dev/github.com/cli/go-gh/v2@v2.13.0/pkg/api",
        "https://pkg.go.dev/github.com/cli/go-gh/v2/pkg/api",
        "https://docs.github.com/en/actions/using-workflows/workflow-syntax-for-github-actions",
        "https://kotlinlang.org/api/core/kotlin-stdlib/kotlin.concurrent/thread.html",
        "https://code.claude.com/docs/en/sub-agents",
        "https://playwright.dev/docs/api/class-download",
        "https://docs.npmjs.com/cli/v10/configuring-npm/package-json",
        "https://pandas.pydata.org/docs/reference/api/pandas.read_parquet.html",
        "https://libtiff.gitlab.io/libtiff/functions/TIFFWriteDirectory.html",
        "https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-actions-for-deployment",
    ):
        assert not baseline.classify(url).approved
        assert full.classify(url).approved
    assert full.classify("https://sqlite.org/wal.html").approved
    assert not full.classify("https://docs.npmjs.com/about-npm").approved
    assert not full.classify("https://pandas.pydata.org/docs/user_guide/index.html").approved
    assert not full.classify("https://docs.github.com/en/pages/getting-started-with-github-pages/what-is-github-pages").approved
    assert not full.classify("https://docs.github.com/en/get-started").approved
    assert not full.classify("https://docs.kernel.org/").approved
    assert not full.classify("https://koza.monarchinitiative.org/").approved
    assert not full.classify("https://livewire.laravel.com/").approved
    assert not full.classify("https://aka.ms/winget-manifest.installer.1.12.0.schema.json").approved
    with pytest.raises(ValueError, match="source policy"):
        reviewbench.source_policy_file({"RB_SOURCE_POLICY": "other"}, tmp_path)


@pytest.mark.parametrize("shutdown_after_run", [False, True])
def test_batch_records_and_forwards_the_per_case_review_deadline(tmp_path, monkeypatch, shutdown_after_run):
    manifest = tmp_path / "corpus/test/test.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([{
        "nwo": "acme/example", "pr_number": 1, "base": "a" * 40, "head": "b" * 40, "title": "Test",
    }]), encoding="utf-8")
    output = tmp_path / "run"
    output.mkdir()
    monkeypatch.setattr(reviewbench_batch, "check_search", lambda *_: True)
    shutdown_events = []

    @contextmanager
    def stay_awake():
        shutdown_events.append("hold")
        try:
            yield
        finally:
            shutdown_events.append("release")

    def finish(config):
        assert config["shutdown_after_run"] is True
        summary = json.loads((output / "summary.json").read_bytes())
        assert summary["status"] == "finished_with_failures"
        shutdown_events.append("shutdown")

    monkeypatch.setattr(reviewbench_batch, "stay_awake", stay_awake)
    monkeypatch.setattr(reviewbench_batch, "finish", finish)
    monkeypatch.setattr(reviewbench_batch, "prompt_token", lambda: "dummy-token")
    monkeypatch.setattr(reviewbench_batch.subprocess, "check_output", lambda *a, **k: "/test/try-agent.sh")
    calls = []

    def run(argv, *, env, **kwargs):
        calls.append(argv)
        assert env["GH_TOKEN"] == "dummy-token"
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(reviewbench_batch.subprocess, "run", run)
    assert reviewbench_batch.batch(
        tmp_path, output, [0], "Ubuntu", review_deadline_minutes=55, shutdown_after_run=shutdown_after_run,
        image="pr-reviewer-action-reviewbench:investigations", source_policy="full", specialist_concurrency=2,
    ) == 1
    assert shutdown_events == (["hold", "shutdown", "release"] if shutdown_after_run else ["hold", "release"])
    assert "SPECIALIST_REVIEW_DEADLINE_SEC=3300" in calls[0]
    assert "SPECIALIST_CONCURRENCY=2" in calls[0]
    assert "SPECIALIST_MAX_TOKENS=8192" in calls[0]
    assert "SPECIALIST_PLANNER_MAX_TOKENS=8192" in calls[0]
    repo_arg = next(arg for arg in calls[0] if arg.startswith("TOOL_ALLOWED_GH_API_REPOS="))
    assert {"dotnet/dotnet-docker", "wandb/wandb"} <= set(repo_arg.split("=", 1)[1].split(","))
    assert "RB_SOURCE_POLICY=full" in calls[0]
    assert "pr-reviewer-action-reviewbench:investigations" in calls[0]
    assert "cli/go-gh" in repo_arg
    assert "dummy-token" not in calls[0]
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["review_deadline_seconds"] == 3300
    assert summary["specialist_concurrency"] == 2
    assert (summary["specialist_max_tokens"], summary["planner_max_tokens"]) == (8192, 8192)
    assert summary["source_policy"] == "full"
    assert summary["image"] == "pr-reviewer-action-reviewbench:investigations"
    assert summary["cases"][0]["status"] == "failed"


def test_full_batch_keeps_completed_findings_when_cancelled(tmp_path, monkeypatch):
    manifest = tmp_path / "corpus/test/test.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps([
        {"nwo": "acme/example", "pr_number": index + 1, "base": "a" * 40, "head": "b" * 40,
         "title": "Test", "lines_added": size, "lines_removed": 0, "files_changed": 1}
        for index, size in enumerate((300, 10, 100))
    ]), encoding="utf-8")
    output = tmp_path / "run"
    output.mkdir()
    monkeypatch.setattr(reviewbench_batch, "stay_awake", nullcontext)
    monkeypatch.setattr(reviewbench_batch, "finish", lambda config: pytest.fail("shutdown after cancellation"))
    monkeypatch.setattr(reviewbench_batch, "prompt_token", lambda: "dummy-token")
    monkeypatch.setattr(reviewbench_batch.subprocess, "check_output", lambda *a, **k: "/test/try-agent.sh")
    monkeypatch.setattr(reviewbench_batch, "check_search", lambda *_: True)
    cases = []
    stopped = []

    def run(argv, **kwargs):
        if "--pr" not in argv:
            stopped.append(argv)
            return SimpleNamespace(returncode=0)
        index = int(argv[argv.index("--pr") + 1])
        cases.append(index)
        assert "RB_SOURCE_POLICY=full" in argv
        repo_arg = next(arg for arg in argv if arg.startswith("TOOL_ALLOWED_GH_API_REPOS="))
        assert {"git/git", "reatom/reatom", "cli/go-gh", "microsoft/winget-cli", "contributor-assistant/github-action", "npm/cli", "actions/deploy-pages"} <= set(
            repo_arg.split("=", 1)[1].split(",")
        )
        if index == 2:
            raise KeyboardInterrupt
        attempt = Path(argv[argv.index("--cd") + 1])
        candidate = attempt / "findings" / "acme_example_2-bbbbbbbb.json"
        candidate.parent.mkdir()
        candidate.write_text(json.dumps({"findings": []}), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reviewbench_batch.subprocess, "run", run)
    assert reviewbench_batch.batch(
        tmp_path, output, None, "Ubuntu", review_deadline_minutes=120, shutdown_after_run=True,
    ) == 130
    assert cases == [1, 2]
    assert len(stopped) == 1
    assert (output / "findings/acme_example_2-bbbbbbbb.json").is_file()
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["status"] == "cancelled"
    assert summary["source_policy"] == "full"
    assert [(row["index"], row["status"]) for row in summary["cases"]] == [
        (1, "complete"), (2, "cancelled"), (0, "pending"),
    ]
