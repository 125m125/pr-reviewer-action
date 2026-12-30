"""Run selected ReviewBench test cases in WSL while keeping Windows awake."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from scripts.competition import finish, stay_awake
from scripts.reviewbench import REVIEWBENCH_OUTPUT_TOKENS, write_json
from scripts.redact import mask_secrets


MODEL = "qwen4-35b-a3b"
MODEL_URL = "http://host.docker.internal:8081/v1"
SEARCH_URL = "http://host.docker.internal:8888/search"
DEPENDENCIES = "dotnet/sdk,dotnet/runtime,dotnet/dotnet-docker,nodejs/node,ruby/ruby,wandb/wandb"
FULL_RUN_DEPENDENCIES = (
    "cli/go-gh,microsoft/winget-cli,contributor-assistant/github-action,npm/cli,actions/deploy-pages,"
    "JetBrains/kotlin,devcontainers/images,laravel/framework,anthropics/claude-code,github/docs,python/cpython,"
    "maplibre/maplibre-gl-js,Textualize/rich,WiseLibs/better-sqlite3,biolink/biolink-model,git/git,reatom/reatom,"
    "microsoft/winget-pkgs,biolink/resource-ingest-guide-schema,pytorch/pytorch,"
    "skylot/jadx,test-unit/test-unit,dotnet/docfx,openai/codex,monarch-initiative/koza,"
    "biolink/biolink-model-toolkit,livewire/livewire,changesets/action,github/rest-api-description"
)
IMAGE = "pr-reviewer-action-reviewbench:local"
DEFAULT_REVIEW_DEADLINE_MINUTES = 120


def save_summary(output, summary):
    pending = output / "summary.tmp"
    write_json(pending, summary)
    pending.replace(output / "summary.json")


def prompt_token():
    import tkinter as tk
    from tkinter import simpledialog

    root = tk.Tk()
    root.title("ReviewBench batch setup")
    root.attributes("-topmost", True)
    root.geometry("380x100")
    tk.Label(root, text="ReviewBench overnight batch\nThe GitHub token is passed in memory.", pady=15).pack()
    root.update()
    try:
        message = "Enter a read-only GitHub token for public repository research."
        while True:
            token = simpledialog.askstring("ReviewBench GitHub token", message, show="*", parent=root)
            if token is None:
                return None
            token = token.strip()
            if token:
                request = Request("https://api.github.com/user", headers={
                    "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                })
                try:
                    with urlopen(request, timeout=15):
                        return token
                except URLError as exc:
                    message = f"GitHub token validation failed ({getattr(exc, 'code', 'network error')}). Try again."
            else:
                message = "Enter a read-only GitHub token, or choose Cancel."
    finally:
        root.destroy()


def search_ready(wsl, image):
    # Use the same DNS, routing, JSON response and provider guards as the actual reviewer.
    probe = (
        "from pr_reviewer.specialist_runtime.web_evidence import SearxngSearchProvider; "
        "import sys; SearxngSearchProvider(sys.argv[1], request_timeout=5, "
        "allow_private_search_url=True).search('documentation', limit=1)"
    )
    try:
        subprocess.run(
            [*wsl, "--exec", "bash", "-c", 'exec docker "$@"', "probe",
             "run", "--rm", "--pull=never", "--entrypoint", "python", image, "-c", probe, SEARCH_URL],
            timeout=25, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def check_search(wsl, image):
    while not search_ready(wsl, image):
        from tkinter import messagebox
        choice = messagebox.askyesnocancel(
            "ReviewBench search check failed",
            f"Could not verify SearXNG at {SEARCH_URL} from the reviewer image. "
            "Check Docker, the image tag and SearXNG.\n\n"
            "Yes — retry the check\nNo — run without web search\nCancel — stop before starting reviews",
        )
        if choice is not True:
            return choice
    return True


def batch(
    reviewbench, output, indices, distribution, *, review_deadline_minutes,
    shutdown_after_run=False, image=IMAGE, source_policy=None, specialist_concurrency=1,
):
    deadline_seconds = review_deadline_minutes * 60
    manifest_bytes = (reviewbench / "corpus/test/test.json").read_bytes()
    tasks = json.loads(manifest_bytes)
    full_run = indices is None
    source_policy = source_policy or ("full" if full_run else "baseline")
    dependencies = f"{DEPENDENCIES},{FULL_RUN_DEPENDENCIES}" if source_policy == "full" else DEPENDENCIES
    if full_run:
        indices = sorted(range(len(tasks)), key=lambda index: (
            tasks[index]["lines_added"] + tasks[index]["lines_removed"],
            tasks[index]["files_changed"], index,
        ))
    if len(set(indices)) != len(indices) or any(index < 0 or index >= len(tasks) for index in indices):
        raise ValueError("Choose distinct indices from ReviewBench's predefined test set")
    wsl = ["wsl.exe", "-d", distribution]

    def linux_path(path):
        return subprocess.check_output([*wsl, "--exec", "wslpath", "-a", path.as_posix()],
                                       encoding="utf-8", timeout=30).strip()

    launcher = linux_path(reviewbench / "scripts/try-agent.sh")
    case_script = linux_path(Path(__file__).resolve().with_name("reviewbench_batch_case.sh"))
    rows = [{"index": index, "status": "pending", **{
        key: tasks[index][key] for key in ("nwo", "pr_number", "base", "head", "title")
    }, **{
        key: tasks[index][key] for key in ("lines_added", "lines_removed", "files_changed") if key in tasks[index]
    }} for index in indices]
    summary = {"status": "waiting_for_token", "image": image, "model": MODEL, "model_url": MODEL_URL,
               "temperature": 0.8, "context_tokens": 131072, "reasoning_effort": "high",
               "review_deadline_seconds": deadline_seconds,
               "specialist_concurrency": specialist_concurrency,
               "specialist_max_tokens": REVIEWBENCH_OUTPUT_TOKENS,
               "planner_max_tokens": REVIEWBENCH_OUTPUT_TOKENS,
               "search_url": SEARCH_URL, "source_policy": source_policy,
               "dependency_repositories": dependencies.split(","),
               "npm_dependency_inspection": True,
               "test_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(), "cases": rows}
    save_summary(output, summary)
    with stay_awake():
        search = check_search(wsl, image)
        if search is None:
            summary["status"] = "cancelled"
            save_summary(output, summary)
            return 1
        summary["search_url"] = SEARCH_URL if search else ""
        save_summary(output, summary)
        token = prompt_token()
        if token is None:
            summary["status"] = "cancelled"
            save_summary(output, summary)
            return 1
        wsl_env = [item for item in os.getenv("WSLENV", "").split(":") if item and item.split("/")[0] != "GH_TOKEN"]
        env = {**os.environ, "GH_TOKEN": token, "WSLENV": ":".join([*wsl_env, "GH_TOKEN/u"])}
        summary["status"] = "running"
        summary["keep_awake"] = os.name == "nt"
        save_summary(output, summary)
        (output / "findings").mkdir()
        for row in rows:
            index = row["index"]
            key = f"{row['nwo'].replace('/', '_')}_{row['pr_number']}-{row['head'][:8]}"
            attempt = output / f"{index:02d}-{key}"
            attempt.mkdir()
            row.update(status="running", directory=attempt.name)
            save_summary(output, summary)
            started = time.monotonic()
            attempt_id = uuid.uuid4().hex
            worker = [*wsl, "--cd", str(attempt), "--exec", "bash", case_script]
            argv = [*worker, "run", attempt_id, launcher,
                    image, "--set", "test", "--pr", str(index), "-e", "GH_TOKEN",
                    "-e", "RB_BATCH_ATTEMPT",
                    "-e", f"TOOL_ALLOWED_GH_API_REPOS={dependencies}",
                    "-e", f"RB_SOURCE_POLICY={source_policy}",
                    "-e", "SEARCH_URL=" + summary["search_url"], "-e", "ALLOW_PRIVATE_SEARCH_URL=true",
                    "-e", "SPECIALIST_DEPENDENCY_LOOKUP=true",
                    "-e", f"SPECIALIST_CONCURRENCY={specialist_concurrency}",
                    "-e", f"SPECIALIST_MAX_TOKENS={REVIEWBENCH_OUTPUT_TOKENS}",
                    "-e", f"SPECIALIST_PLANNER_MAX_TOKENS={REVIEWBENCH_OUTPUT_TOKENS}",
                    "-e", f"RB_MODEL_BASE_URL={MODEL_URL}", "-e", f"RB_CONFIG_MODEL={MODEL}",
                    "-e", f"SPECIALIST_REVIEW_DEADLINE_SEC={deadline_seconds}"]
            cancelled = False
            with (attempt / "runner.log").open("w", encoding="utf-8") as log:
                try:
                    result = subprocess.run(argv, env=env, stdout=log, stderr=subprocess.STDOUT, check=False)
                    exit_code = result.returncode
                except KeyboardInterrupt:
                    cancelled, exit_code = True, 130
                    try:
                        subprocess.run([*worker, "stop", attempt_id, image], stdout=log,
                                       stderr=subprocess.STDOUT, check=True, timeout=30)
                    except (OSError, subprocess.SubprocessError):
                        row["cleanup_failed"] = True
            candidate = attempt / "findings" / f"{key}.json"
            row.update(runtime_seconds=round(time.monotonic() - started, 2),
                       exit_code=exit_code, status="cancelled" if cancelled else "failed")
            if (exit_code == 0 or cancelled) and candidate.is_file():
                try:
                    findings = json.loads(candidate.read_bytes())["findings"]
                except (KeyError, json.JSONDecodeError) as exc:
                    row["export_error"] = type(exc).__name__
                else:
                    target = output / "findings" / candidate.name
                    staging = target.with_suffix(".tmp")
                    shutil.copyfile(candidate, staging)
                    staging.replace(target)
                    row.update(status="complete", exported_findings=len(findings))
            artifacts = attempt / ".try-agent" / "out" / key
            if (artifacts / "attempt-status.json").is_file():
                try:
                    row["reviewer"] = json.loads((artifacts / "attempt-status.json").read_bytes())
                except json.JSONDecodeError:
                    row["reviewer_status_unreadable"] = True
            if cancelled:
                summary["status"] = "cancelled"
                save_summary(output, summary)
                return 130
            save_summary(output, summary)
        summary["status"] = "complete" if all(row["status"] == "complete" for row in rows) else "finished_with_failures"
        save_summary(output, summary)
        if shutdown_after_run:
            finish({"shutdown_after_run": True})
    return int(summary["status"] != "complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviewbench", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--case", nargs="+", type=int, help="Run the given test indices in order")
    selection.add_argument("--all", action="store_true", help="Run the full test set, smallest patches first")
    parser.add_argument("--distribution", default="Ubuntu-24.04")
    parser.add_argument("--specialist-concurrency", type=int, default=1,
                        help="Concurrent specialists within one review (default: %(default)s)")
    parser.add_argument("--image", default=IMAGE, help="Local reviewer image for every selected case")
    parser.add_argument("--source-policy", choices=("baseline", "full"), help="Override the source policy for comparison runs")
    parser.add_argument("--review-deadline-minutes", type=int, default=DEFAULT_REVIEW_DEADLINE_MINUTES,
                        help="Absolute reviewer deadline per case, including finalization (default: %(default)s)")
    parser.add_argument("--shutdown-after-run", action="store_true",
                        help="After the batch finishes, offer a 60-second countdown to Windows shutdown")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This launcher uses Windows and WSL")
    if args.review_deadline_minutes < 1:
        parser.error("--review-deadline-minutes must be positive")
    if args.specialist_concurrency < 1:
        parser.error("--specialist-concurrency must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    try:
        return batch(args.reviewbench.resolve(), output, args.case, args.distribution,
                     review_deadline_minutes=args.review_deadline_minutes,
                     shutdown_after_run=args.shutdown_after_run,
                     image=args.image, source_policy=args.source_policy,
                     specialist_concurrency=args.specialist_concurrency)
    except KeyboardInterrupt:
        path = output / "summary.json"
        if path.is_file():
            summary = json.loads(path.read_bytes())
            if summary["status"] in {"waiting_for_token", "running"}:
                summary["status"] = "cancelled"
                for row in summary["cases"]:
                    if row["status"] == "running":
                        row["status"] = "cancelled"
                save_summary(output, summary)
        return 130
    except Exception as exc:
        (output / "batch-error.txt").write_text(mask_secrets(str(exc)) + "\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
