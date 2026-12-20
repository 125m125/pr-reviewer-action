# Run a ReviewBench smoke case

Build the adapter from the reviewer checkout. The ReviewBench checkout supplies the task manifest and the launcher. Docker, Git, Bash, and `jq` are required for inference. On Windows with Rancher Desktop, run `try-agent.sh` from a Docker-enabled WSL distribution.

```bash
docker build --platform linux/amd64 -f scripts/reviewbench.Dockerfile \
  -t pr-reviewer-action-reviewbench:local .

reviewbench=/absolute/path/to/ReviewBench
run="$PWD/competition-results/reviewbench-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$run"
(
  set -o pipefail
  cd "$run"
  GIT_TERMINAL_PROMPT=0 TRY_AGENT_WORK="$run/task" bash "$reviewbench/scripts/try-agent.sh" \
    pr-reviewer-action-reviewbench:local --pr 20 \
    -e RB_MODEL_BASE_URL=http://host.docker.internal:8081/v1 \
    -e RB_CONFIG_MODEL=qwen4-35b-a3b \
    -e SPECIALIST_REVIEW_DEADLINE_SEC=1200 2>&1 | tee runner.log
)
```

Index 20 selects `renedierking/LANdalf#88` at ReviewBench revision `83b03d35aecab5b3f64b1da79a33e18c13a7d2bd`. Verify the index whenever the ReviewBench revision changes. Use a fresh run directory and `TRY_AGENT_WORK` for each case to avoid sharing task Git objects across cases. The stock launcher prepares the public pinned snapshot and may contact the mirror or upstream. The model endpoint must be reachable inside Docker. `RB_CONFIG_TEMPERATURE`, `RB_CONFIG_REASONING_EFFORT`, and `RB_CONFIG_CONTEXT_TOKENS` default to `0.8`, `high`, and `131072`. The ik_llama template uses `off` for calls without reasoning. Override `AI_NO_REASONING_EFFORT` for a provider that expects another value. Pass `AI_API_KEY` from the environment if the endpoint needs it.

The adapter skips automatic live PR enrichment, historical threads, and same-head CI checks. The model's external tools use the normal runner allowlists and [operator policy](../../scripts/reviewbench-policy.json). Web search is opt-in via `SEARCH_URL`. A local SearXNG endpoint also needs `ALLOW_PRIVATE_SEARCH_URL=true`. GitHub API calls require `GH_TOKEN` even for public repositories. The smoke example leaves search and credentials unset.

Use the copied `findings/` directory as the ReviewBench candidate input. An exported empty findings array represents a completed review. A failed run leaves no candidate file and the launcher exits nonzero. The per-case directory under `task/out/` contains attempt status, reviewer telemetry, unscored findings, and `reviewer/tool-audit.jsonl`. Review external targets and tool outcomes against the benchmark rules before treating the attempt as valid. The audit distinguishes source retrieval, delivery to a delegated model, and content returned to the tool conversation. A judge still has to determine whether the content contained benchmark answers.

For a scored comparison, run the judge from the ReviewBench checkout with one fixed independent provider and model. Keep the candidate directory separate from the supplemental artifacts.

```bash
cd "$reviewbench"
npm run judge -- --candidate "$run/findings" --provider "$JUDGE_PROVIDER" \
  --model "$JUDGE_MODEL" --output "$run/scoring/results.json"
```

## Start the Windows batch

With the reviewer image built and Qwen 4 and SearXNG running, launch from PowerShell in this checkout.

```powershell
.\.venv\Scripts\python.exe -m scripts.reviewbench_batch `
  --reviewbench C:/aProgrammieren/workspace/ReviewBench `
  --output competition-results/reviewbench-qwen4-batch `
  --case 20 6 24 23 19 `
  --review-deadline-minutes 50
```

The launcher checks SearXNG from the selected local Docker image with a fixed `documentation` query before asking for credentials. If the check fails, choose **Yes** to retry, **No** to disable web search for this batch or **Cancel** to exit without starting reviews or requesting shutdown. A disabled search has an empty `search_url` in the summary.

Enter the read-only public-repository token in the masked dialog. The launcher holds the Windows sleep inhibitor until the batch finishes or you cancel. Each case gets a fresh work directory and a reviewer deadline that includes finalization. The reviewer can finish early when the scheduler has no eligible follow-ups. The batch enables SearXNG, the configured dependency repositories, and exact-version npm inspection through the public npm registry. `summary.json` tracks progress and failures, and `findings/` holds the successful candidate files for judging.

For all 25 cases in the predefined test set, use `--all`. The launcher orders them by total lines added and removed, then by number of changed files. The default reviewer deadline is 120 minutes per case. The batch continues until it completes or you press **Ctrl+C** in PowerShell. Ctrl+C stops the active attempt and preserves completed results. Use a fresh `--output` directory for another run.

The batch sets the specialist and planner output ceilings to 8,192 tokens per turn and records both settings in `summary.json`. Compact roles and context limits can still require smaller responses.

ReviewBench uses the run-wide budgets of 320 specialist model turns and 640 tool calls as the default per-session ceilings. The planner divides these among initial assignments. A single specialist can therefore continue past 64 fast turns while its time allocation permits. Explicit per-session overrides still apply. The action retains its own default limits.

By default, `--case` uses the baseline source policy. The `--all` launcher enables [additional documentation paths](../../scripts/reviewbench-full-sources.json), including Kotlin concurrency, Playwright downloads, Claude Code subagents and GitHub workflow syntax. The full profile also permits [selected dependency repositories](../../scripts/reviewbench_batch.py), including Kotlin, Laravel, Dev Containers, Claude Code and GitHub Docs. The batch summary records the selected profile and repository allowlist.

Use `--source-policy full` when comparing a selected excerpt with results from an `--all` run. Use `--image` to select an image built from a specific revision. The batch records the image and source policy in `summary.json`.

Add `--shutdown-after-run` for an unattended run. Once the batch saves its final results, Windows shows a 60-second shutdown countdown with a Cancel button. The sleep inhibitor stays active through the countdown and shutdown handoff. Cancelling the batch skips shutdown.

```powershell
.\.venv\Scripts\python.exe -m scripts.reviewbench_batch `
  --reviewbench C:/aProgrammieren/workspace/ReviewBench `
  --output competition-results/reviewbench-qwen4-full `
  --all
```

## Compare investigation tracking with the repair-only run

Use cases **4, 6, and 13** from the repair-only run at revision `31d5aac`. That run used `--all` with the full source policy, Qwen 4, a 120-minute deadline per case, and 8,192-token ceilings for the specialist and planner. Start the comparison with the same model and settings, a separate output directory, and an image tagged with the investigation revision. The earlier smoke results at `abca2d5` used lower token ceilings and provide context for the repair-only change.

For AA-Factory, compare which drafts survive candidate admission and repair. For Node Postgres, check whether a concrete investigation leads to the relevant supporting source. For Nebula, check whether follow-up attempts cite new evidence or answer the selected question. Use the boundary tests to check that the evaluator receives distinct, cited evidence for each declared interaction.

Compare anchored findings with the official judge and assess unanchored findings and tool attempts separately. Record missed high-severity reference findings, degraded runs, investigation management calls, repeat or unproductive attempts, elapsed time, and model tokens. Keep reference findings out of reviewer inputs. Compare those measures before expanding to all 25 cases.
