#!/usr/bin/env python3
"""Run the reviewer locally against one GitHub PR and a sequence of models."""

import argparse
import ctypes
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen

import yaml


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/125m125/moviehrdb-ai-review@sha256:03c863c7fc7a81416da98dbfb9778ad632476a483baaf9371ff8485ce2d29ef0"
OPERATOR_POLICY_PATH = ".pr-reviewer-competition-policy.json"
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]*)/?")
ACTION_INPUT = re.compile(r"\$\{\{ inputs\.(\w+) \}\}")
WORKFLOW_VAR = re.compile(r"\$\{\{\s*vars\.(\w+)\s*\}\}")
LOCAL_INPUTS = {"github_token", "platform", "repo", "pr_number", "forgejo_token", "forgejo_api_url"}

FETCH_SCRIPT = """set -euo pipefail
export GIT_TERMINAL_PROMPT=0
git init --quiet --bare
git config --global --add safe.directory /target
url="https://github.com/$REPO.git"
git -c credential.helper= -c 'credential.helper=!gh auth git-credential' fetch --quiet --no-tags "$url" "refs/pull/$PR_NUMBER/head:refs/competition/head"
if [ "$(git rev-parse refs/competition/head)" != "$PR_HEAD_SHA" ]; then
    echo "PR head changed between reading metadata and fetching refs/pull/$PR_NUMBER/head" >&2
    exit 1
fi
if ! git cat-file -e "$PR_BASE_SHA^{commit}" 2>/dev/null; then
    git -c credential.helper= -c 'credential.helper=!gh auth git-credential' fetch --quiet --no-tags "$url" "$PR_BASE_SHA:refs/competition/base"
fi
if [ "$READ_PR_WORKFLOW" = 1 ]; then
    git show "$PR_HEAD_SHA:.github/workflows/ai-review.yml"
fi
"""


# Keep the writable workspace mounted so a timeout preserves partial artifacts.
CONTAINER_SCRIPT = """set -euo pipefail
git config --global --add safe.directory /results/workspace
git init --quiet --separate-git-dir /tmp/competition-git .
printf '%s\n' /target-objects > /tmp/competition-git/objects/info/alternates
git -c advice.detachedHead=false checkout --quiet --detach "$PR_HEAD_SHA"
if [ -f /results/operator-policy.json ]; then
    if [ -e "$REVIEW_POLICY_FILE" ] || [ -L "$REVIEW_POLICY_FILE" ]; then
        echo "Operator policy path already exists in the PR checkout: $REVIEW_POLICY_FILE" >&2
        exit 1
    fi
    (set -o noclobber; cat /results/operator-policy.json > "$REVIEW_POLICY_FILE")
fi
cp /results/pr-object.json .
exec bash /reviewer/scripts/run_review.sh
"""


class CleanupError(RuntimeError):
    """A later model cannot safely start."""


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_artifact(path):
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def workflow_inputs(source):
    workflow = yaml.safe_load(source)
    steps = [
        step for job in workflow.get("jobs", {}).values()
        for step in job.get("steps", [])
        if re.fullmatch(r"[^/]+/pr-reviewer-action@.+", step.get("uses", ""), re.I)
    ]
    if len(steps) != 1:
        raise ValueError("The workflow must have exactly one pr-reviewer-action step. Set workflow_file to select a different workflow.")
    return steps[0].get("with", {})


def review_environment(workflow, shared, model, variables):
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    step = next(step for step in action["runs"]["steps"] if step.get("id") == "review")
    mapping = {"publish_mode": "PUBLISH_MODE"}
    for key, expression in step["env"].items():
        match = ACTION_INPUT.fullmatch(expression)
        if match and match[1] not in LOCAL_INPUTS:
            mapping[match[1]] = key
    for name in shared.keys() | model.keys():
        if name not in mapping:
            raise ValueError(f"Unknown or unavailable local review input: {name}")

    values = {name: details["default"] for name, details in action["inputs"].items() if "default" in details}
    values.update(workflow)
    values.update(shared)
    values.update(model)
    env = {}
    for name, key in mapping.items():
        value = values.get(name, "")
        if isinstance(value, str) and "${{" in value:
            match = WORKFLOW_VAR.fullmatch(value)
            if not match or match[1] not in variables:
                raise ValueError(f"Set a local override for {name} or supply its workflow variable")
            value = variables[match[1]]
        if isinstance(value, dict) and set(value) == {"env"}:
            value = os.environ[value["env"]]
        if isinstance(value, bool):
            value = str(value).lower()
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"Expected a scalar value for {name}")
        env[key] = str(value)
    if not env["PUBLISH_MODE"]:
        env["PUBLISH_MODE"] = "comment" if env["REVIEW_STRATEGY"] == "single" else "review_comment"
    return env


def endpoint_ready(url, timeout):
    try:
        with urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (URLError, TimeoutError):
        return False


def wait_ready(process, url, timeout):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if process.poll() is not None:
            raise RuntimeError(f"Model server exited before readiness (exit {process.returncode})")
        if endpoint_ready(url, min(remaining, 3)) and process.poll() is None:
            return
        time.sleep(min(max(0, deadline - time.monotonic()), 1))
    raise TimeoutError("Model readiness probe timed out")


def stop_model(process, command, cwd, log):
    try:
        if command:
            subprocess.run(command, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=30)
            process.wait(timeout=10)
        elif process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if command:
            raise CleanupError("The configured model stop command did not cleanly stop the server") from exc


def docker_command(*args, **kwargs):
    return subprocess.run(["docker", *args], **kwargs)


def fetch_pull_request(repository, target, *, read_workflow):
    name = f"pr-competition-fetch-{uuid.uuid4().hex}"
    env = {
        "GH_TOKEN": target["token"],
        "REPO": target["repo"],
        "PR_NUMBER": target["number"],
        "PR_HEAD_SHA": target["head"],
        "PR_BASE_SHA": target["pr"]["base"]["sha"],
        "READ_PR_WORKFLOW": "1" if read_workflow else "0",
    }
    args = [
        "run", "--rm", "--name", name, "--init", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=256",
        "--mount", f"type=bind,source={repository},target=/target",
        "--workdir", "/target", "--entrypoint", "bash",
    ]
    for key in env:
        args.extend(("--env", key))
    try:
        return docker_command(
            *args, target["image"], "-c", FETCH_SCRIPT,
            env={**os.environ, **env}, capture_output=True, encoding="utf-8",
            check=True, timeout=600,
        ).stdout
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        docker_command("rm", "--force", name, capture_output=True, timeout=30)
        raise


def run_attempt(*, attempt_dir, settings, target, timeout):
    name = f"pr-competition-{uuid.uuid4().hex}"
    args = [
        "create", "--name", name, "--init", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=256",
        "--mount", f"type=bind,source={ROOT / 'scripts'},target=/reviewer/scripts,readonly",
        "--mount", f"type=bind,source={ROOT / 'pr_reviewer'},target=/reviewer/pr_reviewer,readonly",
        "--mount", f"type=bind,source={target['objects']},target=/target-objects,readonly",
        "--mount", f"type=bind,source={attempt_dir},target=/results",
        "--workdir", "/results/workspace", "--entrypoint", "bash",
    ]
    env = {
        **settings,
        "PLATFORM": "github",
        "PR_REVIEWER_LOCAL_COMPETITION": "true",
        "REPO": target["repo"],
        "PR_NUMBER": target["number"],
        "PR_HEAD_SHA": target["head"],
        "EFFECTIVE_SCOPE": "full",
        "ALLOW_APPROVE": "false",
        "CI_STATUS_CHECK": "false",
        "GITHUB_OUTPUT": "/results/review-outputs.txt",
        "GITHUB_STEP_SUMMARY": "/results/review-summary.md",
        "GH_TOKEN": target["token"],
    }
    if target.get("operator_policy") is not None:
        (attempt_dir / "operator-policy.json").write_bytes(target["operator_policy"])
        env["REVIEW_POLICY_FILE"] = OPERATOR_POLICY_PATH
    for key in env:
        args.extend(("--env", key))

    with (attempt_dir / "reviewer.log").open("wb") as log:
        created = False
        try:
            docker_command(
                *args, target["image"], "-c", CONTAINER_SCRIPT,
                env={**os.environ, **env}, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=60,
            )
            created = True
            return docker_command(
                "start", "--attach", name, stdout=log, stderr=subprocess.STDOUT, timeout=timeout,
            ).returncode
        finally:
            try:
                result = docker_command("rm", "--force", name, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                raise CleanupError(f"Could not remove review container {name}") from exc
            if result.returncode and (created or "No such container" not in result.stderr):
                raise CleanupError(f"Could not remove review container {name}")


def record_review(attempt_dir, grading_dir, record):
    workspace = attempt_dir / "workspace"
    if workspace.resolve() != workspace:
        return
    diff = workspace / "pr.diff"
    if not diff.is_symlink() and diff.is_file() and not (grading_dir / "pr.diff").exists():
        shutil.copyfile(diff, grading_dir / "pr.diff")
    output = read_artifact(workspace / "ai-output.json")
    if isinstance(output, dict):
        grade = {key: output[key] for key in ("verdict", "findings", "review_markdown") if key in output}
        grade["status"] = record["status"]
        write_json(grading_dir / (record["id"] + ".json"), grade)
        record["verdict"] = output.get("verdict")
        record["findings_count"] = len(output.get("findings") or [])
    specialist = read_artifact(workspace / "specialist-review-artifact.json")
    if isinstance(specialist, dict):
        record["evaluation_status"] = specialist.get("evaluation_status")
        if isinstance(specialist.get("policy"), dict):
            record["policy"] = specialist["policy"]
        budgets = specialist.get("budgets", {})
        usage = dict(budgets.get("totals", {}))
        attempts = budgets.get("request_attempts", [])
        if attempts:
            usage["prompt_tokens"] = sum(attempt.get("actual_prompt_tokens") or 0 for attempt in attempts)
            usage["completion_tokens"] = sum(attempt.get("actual_completion_tokens") or 0 for attempt in attempts)
        if usage:
            record.setdefault("usage", {})["specialist"] = usage
    for filename in ("tool-harness.json", *sorted(
        path.name for path in workspace.glob("ai-response.*.json")
    )):
        artifact = read_artifact(workspace / filename)
        if isinstance(artifact, dict) and artifact.get("usage"):
            record.setdefault("usage", {})[filename] = artifact["usage"]
    if record["status"] == "completed" and not isinstance(output, dict):
        record["status"] = "missing_review"


def run_models(models, base_dir, output, target):
    grading_dir = output / "grading"
    grading_dir.mkdir()
    if "pr" in target:
        pr = target["pr"]
        write_json(grading_dir / "pr.json", {key: pr.get(key) for key in ("html_url", "title", "body")})
    rows = []
    for model, settings in models:
        log_dir = output / model["name"]
        log_dir.mkdir()
        cwd = (base_dir / model.get("cwd", ".")).resolve()
        server_log = (cwd / model["server_log"]).resolve() if model.get("server_log") else None
        print(f"Starting {model['name']}", flush=True)
        with (log_dir / "server-console.log").open("wb") as log:
            process = None
            try:
                if endpoint_ready(model["ready_url"], 3):
                    raise RuntimeError("The readiness endpoint is already serving before model startup")
                start = time.monotonic()
                process = subprocess.Popen(model["start"], cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
                wait_ready(process, model["ready_url"], model.get("startup_timeout_sec", 300))
                write_json(log_dir / "startup.json", {"seconds": round(time.monotonic() - start, 3)})
                for number in range(1, model.get("attempts", 1) + 1):
                    attempt_dir = log_dir / f"attempt-{number:02d}"
                    (attempt_dir / "workspace").mkdir(parents=True)
                    if "pr" in target:
                        write_json(attempt_dir / "pr-object.json", target["pr"])
                    print(f"  Attempt {number}", flush=True)
                    record = {"id": uuid.uuid4().hex, "model": model["name"], "attempt": number}
                    start = time.monotonic()
                    try:
                        code = run_attempt(
                            attempt_dir=attempt_dir, settings=settings, target=target,
                            timeout=model.get("review_timeout_sec", 10800),
                        )
                        record.update(exit_code=code, status="failed" if code else "completed")
                    except subprocess.TimeoutExpired:
                        record.update(status="timeout")
                    except (OSError, subprocess.CalledProcessError, CleanupError) as exc:
                        record.update(status="failed", error=str(exc))
                        if isinstance(exc, CleanupError):
                            raise
                    except KeyboardInterrupt:
                        record.update(status="interrupted")
                        raise
                    finally:
                        record["seconds"] = round(time.monotonic() - start, 3)
                        record_review(attempt_dir, grading_dir, record)
                        rows.append(record)
                        write_json(attempt_dir / "result.json", record)
                        write_json(output / "summary.json", rows)
            except (OSError, RuntimeError) as exc:
                if isinstance(exc, CleanupError):
                    raise
                rows.append({"model": model["name"], "status": "startup_failed", "error": str(exc)})
                write_json(output / "summary.json", rows)
                print(f"  {exc}", file=sys.stderr)
            finally:
                try:
                    if process is not None:
                        stop_model(process, model.get("stop"), cwd, log)
                finally:
                    if server_log and server_log.is_file():
                        shutil.copyfile(server_log, log_dir / "server.log")
    return int(any(row["status"] != "completed" for row in rows))


@contextmanager
def stay_awake():
    if os.name != "nt":
        yield
        return
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    if not set_state(0x80000001):  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        raise OSError("Could not prevent Windows sleep")
    try:
        yield
    finally:
        set_state(0x80000000)  # ES_CONTINUOUS


def shutdown_dialog():
    import tkinter as tk

    window = tk.Tk()
    window.title("Competition finished")
    window.attributes("-topmost", True)
    window.resizable(False, False)
    message = tk.Label(window, padx=24, pady=14)
    message.pack()
    confirmed = False
    deadline = time.monotonic() + 60

    def confirm():
        nonlocal confirmed
        confirmed = True
        window.destroy()

    def tick():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            confirm()
        else:
            message.config(text=f"Windows will shut down in {int(remaining + 0.999)} seconds.")
            window.after(200, tick)

    buttons = tk.Frame(window, padx=12, pady=8)
    buttons.pack()
    tk.Button(buttons, text="Shut down now", command=confirm).pack(side="left", padx=4)
    cancel = tk.Button(buttons, text="Cancel", command=window.destroy)
    cancel.pack(side="left", padx=4)
    cancel.focus_set()
    window.bind("<Escape>", lambda event: window.destroy())
    window.protocol("WM_DELETE_WINDOW", window.destroy)
    tick()
    window.mainloop()
    return confirmed


def finish(config):
    if config.get("shutdown_after_run") and shutdown_dialog():
        subprocess.run(["shutdown.exe", "/s", "/t", "0"], check=True)
        # Windows accepts shutdown asynchronously. Keep the sleep hold in
        # main() active while the system starts tearing down the session.
        time.sleep(30)


def git_output(checkout, *args):
    return subprocess.check_output(["git", "-C", str(checkout), *args], encoding="utf-8").strip()


def validate_models(config, inputs):
    models = []
    names = set()
    # A historical workflow can point to command definitions from the PR itself.
    # Require the local config to opt in to running those commands.
    shared = {"ai_api_key": "", "evidence_providers_file": "", **config.get("inputs", {})}
    for model in config["models"]:
        name = model["name"]
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name)
            or name.casefold() in names | {"grading", "con", "aux", "prn", "nul"}
            or re.fullmatch(r"(?:COM|LPT)[1-9]", name, re.I)
        ):
            raise ValueError(f"Invalid or duplicate model name: {name}")
        names.add(name.casefold())
        for key in ("attempts", "startup_timeout_sec", "review_timeout_sec"):
            if key in model and (type(model[key]) is not int or model[key] < 1):
                raise ValueError(f"{name}.{key} must be a positive integer")
        for key in ("start", "stop"):
            if key in model or key == "start":
                command = model[key]
                if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
                    raise ValueError(f"{name}.{key} must be a non-empty argument list")
        if not model["ready_url"].startswith(("http://", "https://")):
            raise ValueError(f"{name}.ready_url must be an HTTP(S) URL")
        overrides = dict(model.get("inputs", {}))
        if "policy_file" in config:
            overrides["review_policy_file"] = OPERATOR_POLICY_PATH
        env = review_environment(inputs, shared, overrides, config.get("variables", {}))
        if not env["AI_BASE_URL"] or not env["AI_MODEL"]:
            raise ValueError(f"Set ai_base_url and ai_model for {name}")
        models.append((model, env))
    if not models:
        raise ValueError("Configure at least one model")
    return models


def competition(config_path):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if type(config.get("shutdown_after_run", False)) is not bool:
        raise ValueError("shutdown_after_run must be true or false")
    if config.get("shutdown_after_run"):
        if os.name != "nt":
            raise ValueError("shutdown_after_run requires Windows")
        import tkinter  # Verify the host Python includes Tk before starting the run.
    base = config_path.parent
    operator_policy = None
    if "policy_file" in config:
        operator_policy = (base / config["policy_file"]).read_bytes()
        if not isinstance(json.loads(operator_policy.decode("utf-8")), dict):
            raise ValueError("policy_file must contain a JSON object")
    match = PR_URL.fullmatch(config["pull_request"])
    if not match:
        raise ValueError("pull_request must be a github.com pull request URL")
    repo, number = match.groups()
    token = os.environ.get("GH_TOKEN")
    if not token and sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("Read-only GitHub token: ").strip()
            except (EOFError, getpass.GetPassWarning):
                raise ValueError("Set GH_TOKEN to a read-only GitHub token") from None
    if not token:
        raise ValueError("Set GH_TOKEN to a read-only GitHub token")

    pr = json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{repo}/pulls/{number}"], encoding="utf-8", timeout=60,
        env={**os.environ, "GH_TOKEN": token},
    ))
    head = pr["head"]["sha"]
    image = config.get("image", IMAGE)
    target = {
        "repo": repo, "number": number, "head": head, "pr": pr, "token": token, "image": image,
        "operator_policy": operator_policy,
    }

    runtime = docker_command("info", "--format", "{{.OSType}}", check=True, capture_output=True, text=True, timeout=30)
    if runtime.stdout.strip() != "linux":
        raise ValueError("The competition runner requires a Linux Docker engine")
    if docker_command("image", "inspect", image, capture_output=True, timeout=30).returncode:
        docker_command("pull", image, check=True)
    output = (base / config.get("output_dir", "competition-results")).resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = output / f"{stamp}-{uuid.uuid4().hex[:8]}"
    output.mkdir(parents=True)
    print(f"Local results: {output}", flush=True)
    with TemporaryDirectory(prefix="pr-objects-", dir=output) as temp:
        repository = Path(temp)
        print(f"Fetching PR #{number} in Docker", flush=True)
        source = fetch_pull_request(repository, target, read_workflow="workflow_file" not in config)
        if "workflow_file" in config:
            source = (base / config["workflow_file"]).read_text(encoding="utf-8")
        models = validate_models(config, workflow_inputs(source))
        target["objects"] = repository / "objects"
        write_json(output / "run.json", {
            "pr": config["pull_request"], "head": head, "base": pr["base"]["sha"], "image": image,
            "policy_selection": "operator_file" if operator_policy is not None else "head",
            **({
                "policy_file": config["policy_file"],
                "policy_sha256": hashlib.sha256(operator_policy).hexdigest(),
            } if operator_policy is not None else {}),
            "reviewer_head": git_output(ROOT, "rev-parse", "HEAD"),
            "models": [
                {"name": model["name"], "attempts": model.get("attempts", 1),
                 "review_settings": {key: value for key, value in env.items()
                                     if not key.endswith(("_KEY", "_TOKEN", "_SECRET"))}}
                for model, env in models
            ],
        })
        status = run_models(models, base, output, target)
    finish(config)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="Local competition JSON configuration")
    args = parser.parse_args()
    try:
        with stay_awake():
            return competition(args.config.resolve(strict=True))
    except KeyboardInterrupt:
        return 130
    except (OSError, KeyError, ValueError, RuntimeError, yaml.YAMLError, subprocess.SubprocessError) as exc:
        print(f"Competition: {exc}", file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            detail = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
            print(detail.strip(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
