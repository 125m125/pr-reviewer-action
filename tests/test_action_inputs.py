"""Tests for action.yml / README input consistency."""

from __future__ import annotations

import re
import subprocess
import textwrap
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _rereview_cleanup_step():
    action = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    return action.split("\n    - name: Clear re-review label\n", 1)[1].split("\n    - ", 1)[0]


def test_rereview_label_cleanup_runs_after_failure_but_not_cancellation():
    condition = re.search(r"(?m)^      if: (.+)$", _rereview_cleanup_step())[1]
    # An explicit status function overrides GitHub's implicit success() gate.
    assert "!cancelled()" in condition
    assert "success()" not in condition
    assert "github.event.action == 'labeled'" in condition
    assert "github.event.label.name == inputs.rereview_label" in condition
    assert "steps.precheck.outputs.should_review == 'true'" in condition


def test_rereview_label_cleanup_warns_without_masking_original_result():
    run = _rereview_cleanup_step().split("\n      run: ", 1)[1]
    script = textwrap.dedent(run.partition("\n")[2]) if run.startswith("|") else run
    result = subprocess.run(
        ["bash", "-ec", 'gh() { return 1; };\n' + script],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout + result.stderr


def parse_action_inputs():
    """Parse declared input names from action.yml."""
    action_yml = _REPO_ROOT / "action.yml"
    content = action_yml.read_text(encoding="utf-8")

    inputs = set()
    in_inputs_section = False
    for line in content.splitlines():
        # Detect the start of the inputs section
        if re.match(r"^inputs:\s*$", line):
            in_inputs_section = True
            continue
        # Detect end of inputs section (outputs, runs, etc.)
        if in_inputs_section and re.match(r"^(outputs|runs):\s*$", line):
            break
        # Match input name definitions (top-level keys under inputs:)
        if in_inputs_section:
            m = re.match(r"^  (\w+):\s*$", line)
            if m:
                inputs.add(m.group(1))
    return inputs


def parse_readme_inputs():
    """Parse documented input names from the README inputs tables.

    The README groups inputs into multiple tables (one per category,
    inside <details> blocks), so every table with an `| Input |` header
    is scanned.
    """
    readme = _REPO_ROOT / "README.md"
    content = readme.read_text(encoding="utf-8")

    inputs = set()
    in_table = False
    for line in content.splitlines():
        # Detect start of an inputs table (pipe row with Input header)
        if "| Input |" in line:
            in_table = True
            continue
        # Detect end of the current table (non-table line); keep scanning
        # for further tables.
        if in_table:
            if line.strip() and not line.startswith("|"):
                in_table = False
                continue
            # Match input name in backticks: | `input_name` |
            m = re.search(r"\| \s*`(\w+)`\s*\|", line)
            if m:
                inputs.add(m.group(1))
    return inputs


def test_readme_inputs_in_action():
    """Every input documented in README must be declared in action.yml."""
    action_inputs = parse_action_inputs()
    readme_inputs = parse_readme_inputs()

    missing = readme_inputs - action_inputs
    assert not missing, (
        f"README documents inputs not declared in action.yml: {sorted(missing)}. "
        f"Add them to the inputs: section of action.yml."
    )


def test_action_inputs_in_readme():
    """Every input declared in action.yml should be documented in README."""
    action_inputs = parse_action_inputs()
    readme_inputs = parse_readme_inputs()

    # Inputs that are implementation details or only relevant when using a
    # specific API format — not user-facing configuration, so README docs
    # are not required. When adding to this set, include a comment explaining
    # why the input doesn't need documentation.
    skip_internal = {
        "anthropic_version",  # Only used when ai_api_format=anthropic; version header is an implementation detail
    }
    undocumented = (action_inputs - readme_inputs) - skip_internal
    assert not undocumented, (
        f"action.yml declares inputs not documented in README: {sorted(undocumented)}. "
        f"Add them to the Inputs table in README.md."
    )


def find_duplicate_block_keys(content: str):
    """Find duplicate keys within any ``env:``/``with:`` block in action.yml.

    Returns a list of ``(block_keyword, key, line_number)`` tuples. Line-based
    (no PyYAML — the CI test env has none, which is why the rest of this module
    parses with regex). Scoped to env:/with: blocks because (a) that is where
    GitHub's runner raises a fatal "'X' is already defined" and (b) those blocks
    hold ``key: ${{ ... }}`` scalars with no embedded shell to confuse a line
    parser. Only direct children (block indent + 2) are inspected.
    """
    duplicates = []
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)(env|with):\s*$", lines[i])
        if not m:
            i += 1
            continue
        block_indent = len(m.group(1))
        child_indent = block_indent + 2
        keyword = m.group(2)
        seen: set[str] = set()
        j = i + 1
        while j < len(lines):
            line = lines[j]
            if not line.strip() or line.lstrip().startswith("#"):
                j += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent <= block_indent:
                break  # dedented out of the block
            km = re.match(r"^\s*([A-Za-z0-9_.\-]+):(?:\s|$)", line)
            if km and indent == child_indent:
                key = km.group(1)
                if key in seen:
                    duplicates.append((keyword, key, j + 1))
                seen.add(key)
            j += 1
        i = j
    return duplicates


def test_action_yml_has_no_duplicate_env_keys():
    """No env:/with: block in action.yml may define the same key twice.

    Regression test for the broken v1.2.10 release: three publish-step env:
    blocks carried a duplicate ``PLATFORM`` key, which GitHub's Actions runner
    rejects at load time ("'PLATFORM' is already defined") so the action failed
    to load for every consumer. The action's own validate CI never caught it
    because nothing checked the manifest for duplicate keys.
    """
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    duplicates = find_duplicate_block_keys(content)
    assert not duplicates, (
        "action.yml has duplicate keys in an env:/with: block (GitHub's runner "
        f"rejects these at load time): {duplicates}. Remove the redundant key(s)."
    )


def test_comment_marker_input_exists():
    """Verify comment_marker input is declared (regression test for #113)."""
    action_inputs = parse_action_inputs()
    assert "comment_marker" in action_inputs, (
        "comment_marker is documented in README and referenced in action.yml steps, "
        "but is not declared as an input in action.yml."
    )


def test_reasoning_inputs_declared_and_wired():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    inputs = parse_action_inputs()
    assert {"ai_reasoning_effort", "ai_verdict_reasoning_effort"} <= inputs
    assert "AI_REASONING_EFFORT: ${{ inputs.ai_reasoning_effort }}" in content
    assert "AI_VERDICT_REASONING_EFFORT: ${{ inputs.ai_verdict_reasoning_effort }}" in content


def test_synthesis_inputs_declared_and_wired():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    inputs = parse_action_inputs()
    assert {"tool_synthesis_timeout_sec", "tool_synthesis_max_tokens"} <= inputs
    assert "TOOL_SYNTHESIS_TIMEOUT_SEC: ${{ inputs.tool_synthesis_timeout_sec }}" in content
    assert "TOOL_SYNTHESIS_MAX_TOKENS: ${{ inputs.tool_synthesis_max_tokens }}" in content


def test_specialist_watchdog_inputs_are_declared_and_wired():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    inputs = parse_action_inputs()
    expected = {
        "specialist_stream_watchdog",
        "specialist_recovery_max_tokens",
        "specialist_max_conversation_tokens",
        "specialist_temperature",
    }
    assert expected <= inputs
    for name in expected:
        env_name = name.upper()
        assert f"{env_name}: ${{{{ inputs.{name} }}}}" in content


def test_structured_specialist_template_kwargs_are_declared_and_wired():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    inputs = parse_action_inputs()

    assert "specialist_structured_chat_template_kwargs" in inputs
    assert (
        "SPECIALIST_STRUCTURED_CHAT_TEMPLATE_KWARGS: "
        "${{ inputs.specialist_structured_chat_template_kwargs }}"
    ) in content


def _action_defaults() -> dict[str, str]:
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    defaults: dict[str, str] = {}
    current = None
    for line in content.splitlines():
        match = re.match(r"^  (\w+):\s*$", line)
        if match:
            current = match.group(1)
        default = re.match(r'^    default:\s*"?(.*?)"?\s*$', line)
        if current and default:
            defaults[current] = default.group(1).strip("'\"")
    return defaults


def test_specialist_session_runtime_inputs_have_exact_defaults_and_wiring():
    expected = {
        "review_policy_file": ".github/ai-review-policy.json",
        "specialist_review_deadline_sec": "7200",
        "specialist_phase_shares": '{"planning":10,"initial":60,"followup":20,"finalization":10}',
        "specialist_concurrency": "1",
        "specialist_max_sessions": "8",
        "specialist_max_followup_sessions": "16",
        "specialist_max_model_turns_per_session": "64",
        "specialist_max_tool_calls_per_session": "128",
        "specialist_max_total_model_turns": "320",
        "specialist_max_total_tool_calls": "640",
        "specialist_remediator_max_evidence_chars": "32000",
        "specialist_max_recoveries_per_session": "1",
    }
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    assert expected.items() <= _action_defaults().items()
    for name in expected:
        assert f"{name.upper()}: ${{{{ inputs.{name} }}}}" in content


def test_specialist_structured_outputs_and_publisher_are_wired():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    assert "review_handoff:" in content
    assert "review_notes:" in content
    assert "specialist_artifact:" in content
    assert 'if: inputs.review_strategy == \'specialists\'' in content
    assert 'python3 "${GITHUB_ACTION_PATH}/scripts/publish_specialist_review.py"' in content
    assert (
        "inputs.review_strategy == 'specialists'"
        " && steps.precheck.outputs.should_review == 'true'"
        " && inputs.publish_review_comment == 'true'"
    ) in content
    specialist_block = content.split(
        "- name: Publish specialist review", 1,
    )[1].split("- name:", 1)[0]
    assert '--cleanup-previous-reviews "$CLEANUP_NATIVE_REVIEWS"' in specialist_block
    assert '--review-artifact specialist-review-artifact.json' in specialist_block
    assert "LIVE_HEAD_SHA=" in specialist_block
    assert specialist_block.index("LIVE_HEAD_SHA=") < specialist_block.index(
        'python3 "${GITHUB_ACTION_PATH}/scripts/publish_specialist_review.py"'
    )
    assert "--changed-files-complete true" in content
    assert 'if: inputs.review_strategy == \'single\'' in content


def test_publish_mode_omission_and_explicit_comment_have_distinct_specialist_meanings():
    content = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    assert _action_defaults()["publish_mode"] == ""
    effective = (
        "${{ inputs.publish_mode != '' && inputs.publish_mode || "
        "(inputs.review_strategy == 'single' && 'comment' || 'review_comment') }}"
    )
    assert content.count(f"PUBLISH_MODE: {effective}") == 3
    assert (
        "inputs.review_strategy != 'single' && inputs.publish_mode == 'comment'"
        not in content
    )
    assert (
        "(inputs.publish_mode == '' || inputs.publish_mode == 'comment') "
        "&& inputs.publish_review_comment == 'true'"
    ) in content


if __name__ == "__main__":
    test_readme_inputs_in_action()
    test_action_inputs_in_readme()
    test_comment_marker_input_exists()
    print("All action inputs tests passed!")
