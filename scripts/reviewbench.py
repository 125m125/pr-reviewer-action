"""Translate ReviewBench's container contract to the specialist reviewer."""

import json
import os
import re
import subprocess
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from threading import Lock

from pr_reviewer.classifier import classify_pr
from pr_reviewer.specialist_runtime.cli import CliConfig, run_specialist_review
from pr_reviewer.specialist_runtime.evidence import _sanitize_value
from scripts.redact import mask_secrets


POLICY = Path(__file__).with_name("reviewbench-policy.json")
FULL_SOURCES = Path(__file__).with_name("reviewbench-full-sources.json")
REVIEWBENCH_OUTPUT_TOKENS = 8192
STATUS = {"A": "added", "D": "removed", "R": "renamed", "T": "changed"}
EXTERNAL_TOOLS = {
    "gh_api", "read_remote_file", "web_fetch", "web_search", "web_fetch_search_result",
    "inspect_dependency", "delegate_tool_summary",
}
TARGET_FIELDS = ("endpoint", "url", "query", "repository", "repo", "path", "paths", "ref",
                 "result_id", "ecosystem", "package", "version", "tool_requests")


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def source_policy_file(env, artifacts):
    profile = env.get("RB_SOURCE_POLICY", "baseline")
    if profile == "baseline":
        return POLICY
    if profile != "full":
        raise ValueError(f"Unknown ReviewBench source policy: {profile!r}")
    policy = json.loads(POLICY.read_bytes())
    policy["sources"].extend(json.loads(FULL_SOURCES.read_bytes()))
    path = artifacts / "reviewbench-policy-full.json"
    write_json(path, policy)
    return path


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    ).stdout


def load_case(env):
    repository = env["RB_NWO"]
    pr = {"repo": f"https://github.com/{repository}", "pr_number": int(env["RB_PR_NUMBER"]),
          "base": env["RB_BASE"], "head": env["RB_HEAD"]}
    if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII) or pr["pr_number"] < 1
            or any(not re.fullmatch(r"[a-f0-9]{40}", pr[key]) for key in ("base", "head"))):
        raise ValueError("Invalid ReviewBench repository, PR number or commit SHA")
    metadata = json.loads(Path(env["RB_PR_JSON"]).read_text(encoding="utf-8"))
    if any(metadata.get(key) != value for key, value in {**pr, "nwo": repository}.items()):
        raise ValueError("ReviewBench metadata disagrees with the task environment")
    return pr, metadata


def write_snapshot(repo, root, pr, metadata, diff_path):
    if git(repo, "rev-parse", "HEAD").decode().strip() != pr["head"]:
        raise ValueError("ReviewBench checkout is not at the pinned head")
    revision = f"{pr['base']}...{pr['head']}"
    # The host launcher and Linux image can format the same Git diff differently.
    git(repo, "merge-base", pr["base"], pr["head"])
    diff = diff_path.read_text(encoding="utf-8", errors="replace")
    fields = iter(git(repo, "diff", "--name-status", "--find-renames", "-z", revision, "--")
                  .decode("utf-8", errors="surrogateescape").split("\0")[:-1])
    files = []
    for code in fields:
        path = next(fields)
        entry = {"filename": path, "status": STATUS.get(code[0], "modified")}
        if code.startswith(("R", "C")):
            entry = {"filename": next(fields), "previous_filename": path,
                     "status": "renamed" if code.startswith("R") else "copied"}
        files.append(entry)
    body = metadata.get("body") or ""
    write_json(root / "pr.json", {
        "number": pr["pr_number"], "baseRefOid": pr["base"], "headRefOid": pr["head"],
        "title": metadata.get("title") or "", "body": body, "changedFiles": len(files),
    })
    write_json(root / "pr-files-complete.json", files)
    (root / "pr-files-head.txt").write_text(pr["head"] + "\n", encoding="ascii")
    write_json(root / "classification.json", classify_pr(files, diff, body).to_dict())


def head_line_counts(repo, head, notes):
    counts = {}
    paths = {note.get("file") for note in notes if type(note.get("line")) is int}
    for path in sorted(path for path in paths if isinstance(path, str) and path):
        try:
            blob = git(repo, "cat-file", "blob", f"{head}:{path}")
        except subprocess.CalledProcessError:
            continue  # Deleted files and non-blob paths have no head line.
        if b"\x00" not in blob:
            counts[path] = blob.count(b"\n") + int(bool(blob) and not blob.endswith(b"\n"))
    return counts


def export_findings(output, pr, agent, notes, line_counts):
    findings, unscored = [], []
    for note in notes:
        file, line = note.get("file"), note.get("line")
        start = note.get("start_line") if note.get("start_line") is not None else line
        if (not isinstance(file, str) or not file or file.startswith(("/", "./"))
                or ".." in PurePosixPath(file).parts or "\\" in file
                or type(start) is not int or type(line) is not int
                or not 1 <= start <= line <= line_counts.get(file, 0)):
            unscored.append(note)
            continue
        findings.append({"file": file, "start_line": start, "end_line": line,
                         "message": note["message"], "producer": agent})
    write_json(output.with_name("unscored-findings.json"), unscored)
    staging = output.with_name(output.name + ".tmp")
    write_json(staging, {"pr": pr, "agent": agent, "findings": findings})
    staging.replace(output)
    return len(findings), len(unscored)


def make_tool_audit(path):
    lock = Lock()

    def record(session, tool, arguments, outcome, *, stage, returned_content):
        target = {key: arguments[key] for key in TARGET_FIELDS if key in arguments}
        sanitized = {}
        for key, value in target.items():
            try:
                sanitized[key], _ = _sanitize_value(value, key)
            except ValueError:
                sanitized[key] = "[invalid target]"
        event = {"initiator": "controller" if stage == "diff_scan" else "model", "session": session, "tool": tool,
                 "external_capable": tool in EXTERNAL_TOOLS,
                 "target": sanitized, "outcome": outcome, "stage": stage,
                 "returned_content": returned_content}
        with lock, path.open("a", encoding="utf-8") as stream:
            stream.write(mask_secrets(json.dumps(event)) + "\n")

    return record


def review_config(env, repo, artifacts, head):
    base_url = env.get("RB_MODEL_BASE_URL") or env.get("AI_BASE_URL")
    model = env.get("RB_CONFIG_MODEL") or env.get("AI_MODEL")
    if not base_url or not model:
        raise ValueError("Set RB_MODEL_BASE_URL and RB_CONFIG_MODEL")
    settings = {
        **env, "AI_BASE_URL": base_url, "AI_MODEL": model, "REPO": env["RB_NWO"],
        "PR_HEAD_SHA": head, "IS_FORK_PR": "false", "REVIEW_STRATEGY": "specialists_evaluate",
        "PUBLISH_MODE": "review_comment",
        "SPECIALIST_DEPENDENCY_LOOKUP": env.get("SPECIALIST_DEPENDENCY_LOOKUP", "false"),
        # The planner divides these global ceilings among the initial assignments.
        # A single large component may use the available time beyond 64 fast turns.
        "SPECIALIST_MAX_MODEL_TURNS_PER_SESSION": env.get(
            "SPECIALIST_MAX_MODEL_TURNS_PER_SESSION", env.get("SPECIALIST_MAX_TOTAL_MODEL_TURNS", "320")),
        "SPECIALIST_MAX_TOOL_CALLS_PER_SESSION": env.get(
            "SPECIALIST_MAX_TOOL_CALLS_PER_SESSION", env.get("SPECIALIST_MAX_TOTAL_TOOL_CALLS", "640")),
        "SPECIALIST_MAX_TOKENS": env.get("SPECIALIST_MAX_TOKENS", str(REVIEWBENCH_OUTPUT_TOKENS)),
        "SPECIALIST_PLANNER_MAX_TOKENS": env.get("SPECIALIST_PLANNER_MAX_TOKENS", str(REVIEWBENCH_OUTPUT_TOKENS)),
        "SPECIALIST_TEMPERATURE": env.get("RB_CONFIG_TEMPERATURE", "0.8"),
        "AI_REASONING_EFFORT": env.get("RB_CONFIG_REASONING_EFFORT", "high"),
        "AI_NO_REASONING_EFFORT": env.get("AI_NO_REASONING_EFFORT", "off"),
        "MODEL_CONTEXT_TOKENS": env.get("RB_CONFIG_CONTEXT_TOKENS", "131072"),
    }
    # Published @reatom/core-v2 metadata still names the previous GitHub owner.
    aliases = (("artalar/reatom", "reatom/reatom"),) if env.get("RB_SOURCE_POLICY") == "full" else ()
    return replace(CliConfig.from_env(settings, workspace=repo), artifact_root=artifacts,
                   github_repository_aliases=aliases)


def main():
    started = time.monotonic()
    env = os.environ
    output = Path(env["RB_OUT"]).resolve()
    output.unlink(missing_ok=True)
    artifacts = output.parent / "reviewer"
    artifacts.mkdir()
    status_path = output.with_name("attempt-status.json")
    audit_path = artifacts / "tool-audit.jsonl"
    write_json(status_path, {"status": "running"})
    audit_path.write_text(json.dumps({
        "initiator": "runner", "tool": "automatic_pr_context", "outcome": "skipped",
        "target": ["live PR enrichment", "historical review threads", "same-head CI checks"],
        "returned_content": False,
    }) + "\n", encoding="utf-8")
    try:
        pr, metadata = load_case(env)
        repo = Path(env["RB_REPO"]).resolve()
        write_snapshot(repo, artifacts, pr, metadata, Path(env["RB_DIFF"]))
        config = review_config(env, repo, artifacts, pr["head"])
        print(f"model={config.default_model} temperature={config.temperature} reasoning_effort={config.reasoning_effort}",
              flush=True)
        run_specialist_review(config, snapshot_root=artifacts, operator_policy=source_policy_file(env, artifacts),
                              tool_audit=make_tool_audit(audit_path))
        result = json.loads((artifacts / "review-notes.json").read_text(encoding="utf-8"))
        notes = [{**note, "message": note["markdown"]} for note in result if note["kind"] == "finding"]
        runtime = json.loads((artifacts / "specialist-run-status.json").read_text(encoding="utf-8"))
        if runtime["evaluation_status"] not in {"complete", "incomplete"}:
            if runtime["evaluation_status"] == "degraded":
                write_json(artifacts / "degraded-findings.json", {
                    "evaluation_status": "degraded", "scored": False,
                    "pr": pr, "agent": env["RB_AGENT"], "findings": notes,
                })
            raise RuntimeError(f"Reviewer evaluation status: {runtime['evaluation_status']}")
        scored, omitted = export_findings(output, pr, env["RB_AGENT"], notes,
                                          head_line_counts(repo, pr["head"], notes))
        write_json(status_path, {"status": "complete", "exported_findings": scored,
                                 "unscored_findings": omitted, "evaluation_status": runtime["evaluation_status"],
                                 "runtime_seconds": time.monotonic() - started})
    except Exception as exc:
        write_json(status_path, {"status": "failed", "reason": mask_secrets(str(exc)),
                                 "runtime_seconds": time.monotonic() - started})
        raise


if __name__ == "__main__":
    main()
