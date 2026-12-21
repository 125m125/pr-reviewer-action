#!/usr/bin/env python3
"""Read-only tool executors for the tool harness (#304 split).

The model-plannable tools (read_file, read_remote_file, git_*, gh_api, web_fetch, web_search,
web_fetch_search_result, run_command) plus the path/host guards and
result-shaping helpers they need.
Split out of scripts/run_tool_harness.py with no behaviour change.
"""

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from pathlib import Path

# mask_secrets lives in scripts/redact.py; ensure scripts/ is importable.
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from redact import mask_and_truncate, mask_secrets, mask_source_secrets  # noqa: E402

# The gh_api allowlist + denied path segments live on the platform seam (single
# source of truth); _resolve_workspace_path reuses GH_DENY_SUBSTRINGS to block
# the same sensitive segments in filesystem paths.
from pr_reviewer.platform import GH_DENY_SUBSTRINGS  # noqa: E402
from pr_reviewer.line_windows import (
    bound_line_payload, line_window, source_budget_result, split_source_lines,
)
from pr_reviewer.specialist_runtime.web_evidence import (  # noqa: E402
    SearchProvider,
    SearchResultRegistry,
    SecureFetcher,
    SearxngSearchProvider,
    SourcePolicy,
    discover,
    authorize_search_target,
    github_search_target,
    opaque_reference_url,
)


SENSITIVE_PATH_RE = re.compile(
    r"(^|/)(\.env(\.|$)|id_rsa(\.|$)|id_dsa(\.|$)|credentials(\.|$)|secret(s)?(\.|$)|.*\.pem$|.*\.key$)",
    re.IGNORECASE,
)

# The tool harness executes same-repo code, so command execution must not be
# model-controlled shell text. Keep commands as named, argv-only definitions.
# Additions here should be read-only and safe to run against untrusted PR input.
ALLOWED_COMMANDS = {
    "git_status_short": ["git", "status", "--short"],
    "git_diff_stat": ["git", "diff", "--stat", "HEAD"],
    "git_diff_name_only": ["git", "diff", "--name-only", "HEAD"],
}
_GIT_OBJECT_ID_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
_REMOTE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _truncate_utf8(text, max_bytes, marker="\n[truncated]"):
    raw = str(text or "").encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace"), False
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore"), True
    clipped = raw[:max_bytes - len(marker_bytes)].decode("utf-8", errors="ignore")
    return clipped + marker, True


def _source_text(text, max_bytes):
    masked, _count = mask_source_secrets(text)
    return _truncate_utf8(masked, max_bytes)[0]


def _bound_batched_diff_result(patches, max_bytes):
    compact = [{
        "path": item["path"],
        "status": item["status"],
        **({"policy_blocked": True} if item.get("policy_blocked") else {}),
        "patch": item.get("patch", ""),
        "range": item.get("range"),
        "truncated": bool((item.get("range") or {}).get("truncated")),
    } for item in patches]
    result = bound_line_payload({"patches": compact, "shared_max_bytes": max_bytes}, max_bytes)
    if len(json.dumps(result).encode("utf-8")) > max_bytes:
        return {"truncated": True}
    return result

def command_catalog_markdown():
    return ", ".join(sorted(ALLOWED_COMMANDS))

def _opt_int(value):
    """Coerce an optional tool arg to int, tolerating model string/None forms."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def normalize_host(host):
    return (host or "").strip().lower()

def allowlisted_host(host, allowlist):
    candidate = normalize_host(host)
    for item in allowlist:
        if candidate == item:
            return True
    return False

def fetch_url(url, allowed_hosts, request_timeout=25):
    """Fetch a URL and return its text content (or None on failure)."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""

    if not allowlisted_host(host, allowed_hosts):
        return None

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "ai-pr-reviewer/1.0"},
        )
        with urllib.request.urlopen(req, timeout=request_timeout) as resp:
            raw = resp.read()
            text = raw.decode("utf-8", errors="replace")
            return text[:5000]
    except Exception:
        return None

def _resolve_workspace_path(path, workspace_root):
    """Resolve a workspace-relative path with traversal/symlink/sensitive guards.

    Returns ``(resolved_Path, None)`` on success or ``(None, error_str)``.
    Shared by read_file, git_log, and git_blame so they enforce the identical
    containment + sensitive-file policy — git_blame in particular renders file
    *content*, so it must honour the same .env/.pem/credentials blocks.
    """
    # Reject embedded null bytes before touching the filesystem: pathlib raises
    # ValueError (not OSError) on them, and a NUL can truncate the path at the C
    # layer of an underlying syscall, so an early explicit reject is safest.
    if "\x00" in path:
        return None, "Null byte in path"

    root = Path(workspace_root).resolve()
    try:
        # resolve() also collapses symlinks, so a symlink that lives inside the
        # workspace but points outside it is normalised to its real target and
        # caught by the containment check below.
        resolved = (root / path).resolve()
    except (OSError, ValueError):
        return None, f"Cannot resolve path: {path}"

    # Containment via is_relative_to, NOT str.startswith: startswith wrongly
    # accepts a sibling directory whose name shares the workspace as a prefix
    # (e.g. resolving to /work/repo2 passes a /work/repo prefix test).
    if not resolved.is_relative_to(root):
        return None, "Path escapes workspace root"

    error = _workspace_path_denial(resolved)
    return (None, error) if error else (resolved, None)


def _workspace_path_denial(resolved):
    if SENSITIVE_PATH_RE.search(resolved.name):
        return f"Sensitive file blocked: {resolved.name}"
    for deny in GH_DENY_SUBSTRINGS:
        if deny in str(resolved):
            return f"Path denied: {deny}"
    return None

def read_file(path, workspace_root, offset=None, limit=None, include_line_numbers=False, max_response_bytes=12000):
    """Read a file, optionally a 1-based line window, with path protection.

    ``offset``/``limit`` let the model read a slice of a large file without
    blowing the response cap — and cover diff-context expansion ("show me N
    lines around this hunk") without a separate tool.
    """
    resolved, err = _resolve_workspace_path(path, workspace_root)
    if err:
        return {"error": err}

    try:
        content = resolved.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
    except Exception as exc:
        return {"error": str(exc)}

    lines = split_source_lines(content)
    start = max((offset or 1) - 1, 0)
    end = start + limit if limit is not None else len(lines)
    selected = lines[start:end]
    window = (
        "".join(
            f"RIGHT {line_number} | {line}"
            for line_number, line in enumerate(selected, start=start + 1)
        )
        if include_line_numbers else "".join(selected)
    )
    window, _ = mask_source_secrets(window)
    window, page = line_window(window, start + 1, max_response_bytes,
                               has_more=end < len(lines), source_line_count=len(selected))
    return source_budget_result({"content": window, "range": dict(page, total_lines=len(lines))}, max_response_bytes)


_DIFF_HUNK_COORDINATES_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)


def _number_diff_lines(patch):
    """Label unified-diff rows with explicit GitHub LEFT/RIGHT coordinates."""
    old_line = new_line = None
    rendered = []
    for raw in split_source_lines(patch):
        match = _DIFF_HUNK_COORDINATES_RE.match(raw)
        if match:
            old_line, new_line = int(match.group(1)), int(match.group(3))
            rendered.append(raw)
        elif old_line is None or new_line is None or raw.startswith("\\"):
            rendered.append(raw)
        elif raw.startswith("-") and not raw.startswith("---"):
            rendered.append(f"- [LEFT {old_line} | RIGHT -] {raw[1:]}")
            old_line += 1
        elif raw.startswith("+") and not raw.startswith("+++"):
            rendered.append(f"+ [LEFT - | RIGHT {new_line}] {raw[1:]}")
            new_line += 1
        else:
            content = raw[1:] if raw.startswith(" ") else raw
            rendered.append(f"  [LEFT {old_line} | RIGHT {new_line}] {content}")
            old_line += 1
            new_line += 1
    return "".join(rendered)

def _read_bounded_line_window(stream, offset, limit, max_bytes):
    """Stream a line window without retaining the skipped patch prefix."""
    collected = bytearray()
    current_line = 1
    returned_lines = 0
    at_line_start = True
    include_current_line = False

    while True:
        chunk = stream.readline(max_bytes + 1)
        if not chunk:
            return bytes(collected), False, False

        if at_line_start:
            if current_line < offset:
                include_current_line = False
            elif returned_lines >= limit:
                return bytes(collected), True, False
            else:
                include_current_line = True

        if include_current_line:
            remaining = max_bytes - len(collected)
            if len(chunk) > remaining:
                return bytes(collected), True, True
            collected.extend(chunk)
            returned_lines += 1

        if chunk.endswith(b"\n"):
            current_line += 1
            at_line_start = True
        else:
            at_line_start = False

def _kill_and_reap(process, request_timeout):
    """Best-effort bounded child cleanup without replacing the primary error."""
    cleanup_timeout = max(0.001, min(float(request_timeout), 1.0))
    try:
        process.kill()
    except Exception:
        pass
    try:
        process.wait(timeout=cleanup_timeout)
    except Exception:
        pass

def git_grep(pattern, workspace_root, request_timeout=15):
    """Run git grep and return matched lines."""
    try:
        result = subprocess.run(
            ["git", "grep", "-n", "--", pattern, "."],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=request_timeout,
        )
        if result.returncode not in (0, 1):
            return {"error": f"git grep failed: {result.stderr.strip()}"}
        lines = result.stdout.strip().splitlines()[:60]
        oversized = [line for line in lines if len(line.encode('utf-8')) > 2048]
        if oversized:
            # Let Git interpret its regex; Python only locates the literal matches.
            hits = subprocess.run(
                ['git', 'grep', '-z', '-n', '-o', '--', pattern, '.'],
                cwd=workspace_root, capture_output=True, text=True,
                timeout=request_timeout,
            )
            if hits.returncode not in (0, 1):
                return {'error': f'git grep failed: {hits.stderr.strip()}'}
            by_line = {}
            for hit in hits.stdout.splitlines():
                parts = hit.split('\0', 2)
                if len(parts) == 3:
                    by_line.setdefault((parts[0], parts[1]), []).append(parts[2])
            bounded = []
            for line in lines:
                if line not in oversized:
                    bounded.append(line)
                    continue
                parsed = re.match(r'^(.*?):(\d+):(.*)$', line)
                if not parsed:
                    continue
                path, number, content = parsed.groups()
                # Redact before slicing: a window must not split a secret value.
                content, _ = mask_source_secrets(content)
                windows = []
                cursor = 0
                for match in by_line.get((path, number), []):
                    start = content.find(match, cursor) if match else -1
                    if start < 0:
                        continue
                    cursor = start + len(match)
                    left, right = max(0, start - 160), min(len(content), start + min(len(match), 512) + 160)
                    if (windows and left <= windows[-1][1]
                            and right - windows[-1][0] <= 1024):
                        windows[-1] = (windows[-1][0], max(right, windows[-1][1]))
                    else:
                        windows.append((left, right))
                    if len(windows) >= 8:
                        break
                for left, right in windows:
                    bounded.append(f'{path}:{number}:[excerpt; surrounding text omitted] '
                                   + content[left:right])
                if not windows:
                    bounded.append(f'{path}:{number}:[match omitted by redaction]')
            lines = bounded
        return {"matches": lines}
    except subprocess.TimeoutExpired:
        return {"error": f"git grep timed out after {request_timeout}s"}
    except Exception as exc:
        return {"error": str(exc)}

def git_log(path, workspace_root, max_count=20, request_timeout=15):
    """Read-only recent commit history (oneline), optionally scoped to a path.

    No patch (`-p`) — subjects/metadata only, not file content. A path is run
    as a ``-- <path>`` pathspec so it can't be read as a flag, and git keeps it
    inside the repo regardless; the sensitive/containment guard is applied for
    consistency with the content-bearing tools.
    """
    args = [
        "git", "log", f"-n{max_count}", "--no-color",
        "--date=short", "--pretty=format:%h %ad %an %s",
    ]
    if path:
        resolved, err = _resolve_workspace_path(path, workspace_root)
        if err:
            return {"error": err}
        args += ["--", str(resolved)]
    try:
        result = subprocess.run(
            args, cwd=workspace_root, capture_output=True, text=True, timeout=request_timeout
        )
        if result.returncode != 0:
            return {"error": f"git log failed: {result.stderr.strip()}"}
        return {"log": result.stdout.strip().splitlines()[:max_count]}
    except subprocess.TimeoutExpired:
        return {"error": f"git log timed out after {request_timeout}s"}
    except Exception as exc:
        return {"error": str(exc)}

def git_blame(path, workspace_root, start=None, end=None, request_timeout=15):
    """Read-only line-level authorship for a tracked file (optional L range).

    git blame renders file *content*, so the sensitive/containment guard is
    mandatory — a committed .env/.pem must not be readable through blame.
    """
    resolved, err = _resolve_workspace_path(path, workspace_root)
    if err:
        return {"error": err}
    args = ["git", "blame", "-w"]
    if start is not None and end is not None:
        args += ["-L", f"{int(start)},{int(end)}"]
    args += ["--", str(resolved)]
    try:
        result = subprocess.run(
            args, cwd=workspace_root, capture_output=True, text=True, timeout=request_timeout
        )
        if result.returncode != 0:
            return {"error": f"git blame failed: {result.stderr.strip()}"}
        return {"blame": result.stdout}
    except subprocess.TimeoutExpired:
        return {"error": f"git blame timed out after {request_timeout}s"}
    except (ValueError, Exception) as exc:  # int() on a bad range → clean error
        return {"error": str(exc)}

def gh_api(endpoint, allowed_repos, current_repo, request_timeout=25):
    """Make a host-platform API call with path/endpoint restrictions.

    Thin shim over :func:`pr_reviewer.platform.gh_api` so the gh_api tool
    routes through the platform seam (#226). The seam owns the allowlist
    (path traversal, repo key, denied substrings) and the per-backend
    transport; this shim exists only for backward compatibility with
    call sites that import the function from this module.
    """
    # Preserve the existing repository authorization result before applying
    # the narrower file-content rule. This keeps denied-repository requests
    # observable as typed access requests instead of disguising them as a
    # generic endpoint rejection.
    from pr_reviewer.platform import _validate_endpoint
    validated = _validate_endpoint(endpoint, allowed_repos, current_repo)
    if "error" in validated:
        return validated
    normalized_endpoint = str(validated["full_path"]).lower()
    if (
        re.match(r"^/repos/[^/]+/[^/]+/(?:contents|readme)(?:/|\?|$)", normalized_endpoint)
        or re.match(r"^/repos/[^/]+/[^/]+/git/blobs/", normalized_endpoint)
    ):
        return {
            "error": (
                "gh_api does not read repository files; use read_remote_file "
                "with an allowlisted repository and a branch, tag or commit ref"
            )
        }
    # Imported lazily so this module can still be loaded when the
    # platform seam is unavailable (e.g. in a script-only test that
    # doesn't add the package to sys.path).
    from pr_reviewer.platform import gh_api as _platform_gh_api
    return _platform_gh_api(endpoint, allowed_repos, current_repo, request_timeout)


def _remote_repo_allowed(repository, allowed_repos, current_repo):
    """Validate a remote repository without treating the reviewed repo as remote."""
    candidate = str(repository or "").strip().strip("/")
    if not _REMOTE_REPO_RE.fullmatch(candidate):
        return False, "Remote repository must be an owner/repository name"
    current = str(current_repo or "").strip().strip("/")
    if not _REMOTE_REPO_RE.fullmatch(current):
        return False, "Current repository identity is required for remote access"
    if candidate.casefold() == current.casefold():
        return False, "read_remote_file cannot read the current repository"
    allowed = {
        str(item or "").strip().strip("/").casefold()
        for item in (allowed_repos or set())
    }
    # Source text is more sensitive than metadata. Unlike generic gh_api,
    # require an explicitly named repository and never honor its wildcard.
    if candidate.casefold() not in allowed:
        return False, f"Repo not allowed: {candidate}"
    return True, None


def _remote_path(path):
    """Return a safe repository-relative path, or an error string."""
    value = str(path or "").strip()
    if not value or "\x00" in value or "\\" in value:
        return None, "Remote file path must be a non-empty slash-separated path"
    if value.startswith("/"):
        return None, "Remote file path must be repository-relative"
    parts = value.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        return None, "Remote file path contains an invalid path segment"
    if any(char in value for char in "?#"):
        return None, "Remote file path contains URL query or fragment characters"
    return value, None


def _valid_remote_ref(revision):
    return bool(
        re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", revision)
        and ".." not in revision and "//" not in revision
        and not revision.endswith(("/", ".", ".lock"))
    )


def read_remote_file(
    repository,
    path,
    ref,
    allowed_repos,
    current_repo,
    offset=None,
    limit=None,
    include_line_numbers=False,
    request_timeout=25,
    max_response_bytes=12000,
    *,
    ref_cache=None,
    deadline_at=None,
):
    """Resolve a permitted remote revision, then read immutable UTF-8 text.

    This is deliberately separate from ``gh_api``: the generic API tool must
    not expose GitHub's base64 ``contents`` representation, and this helper
    must never be usable for the repository currently under review.
    """
    # Future: bounded remote-file grep for large text bundles, returning matching
    # lines and context under the same repository/SHA guards. Keep a separate
    # download-size ceiling; a small search result must not allow unlimited fetching.
    allowed, err = _remote_repo_allowed(repository, allowed_repos, current_repo)
    if not allowed:
        return {"error": err}
    repository = str(repository or "").strip().strip("/")
    normalized_path, err = _remote_path(path)
    if err:
        return {"error": err}
    revision = str(ref or "").strip()
    if not _valid_remote_ref(revision):
        return {"error": "Remote file ref must be a valid branch, tag or commit object ID"}
    start = _opt_int(offset)
    count = _opt_int(limit)
    if start is not None and start < 1:
        return {"error": "Remote file offset must be at least 1"}
    if count is not None and not 1 <= count <= 400:
        return {"error": "Remote file limit must be between 1 and 400 lines"}

    # Route through the shared platform seam after the stricter remote-only
    # validation above. Generic gh_api deliberately blocks this endpoint.
    from pr_reviewer.platform import gh_api as _platform_gh_api
    from pr_reviewer.platform import resolve_platform
    if resolve_platform() != "github":
        return {"error": "Remote text retrieval is only supported on GitHub"}
    deadline = min(time.monotonic() + request_timeout,
                   deadline_at if deadline_at is not None else float("inf"))
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ValueError("Remote file request deadline exceeded")
        return seconds
    requested_ref = revision
    def resolve():
        response = _platform_gh_api(
            f"repos/{repository}/commits/{urllib.parse.quote(requested_ref, safe='')}",
            {repository}, "", remaining(),
        )
        if response.get("error"):
            raise ValueError(str(response["error"]))
        data = response.get("data")
        sha = data.get("sha") if isinstance(data, dict) else None
        if not isinstance(sha, str) or not _GIT_OBJECT_ID_RE.fullmatch(sha):
            raise ValueError("Remote ref resolution did not return an immutable commit SHA")
        return sha.lower()
    try:
        if not _GIT_OBJECT_ID_RE.fullmatch(revision):
            revision = (ref_cache.resolve_ref(("github.com", repository.casefold(), revision), resolve)
                        if ref_cache is not None else resolve())
        request_timeout = remaining()
    except ValueError as exc:
        return {"error": str(exc)}
    quoted_path = urllib.parse.quote(normalized_path, safe="/:@!$&'()*+,;=-._~")
    endpoint = f"repos/{repository}/contents/{quoted_path}?ref={revision}"
    response = _platform_gh_api(
        endpoint, {str(repository).strip().strip("/")}, "", request_timeout,
    )
    if response.get("error"):
        return {"error": str(response["error"])}
    payload = response.get("data")
    if not isinstance(payload, dict) or payload.get("type") != "file":
        return {"error": "Remote path is not a single file"}
    download_limit = 8 * 1024 * 1024
    size = payload.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return {"error": "Remote file metadata lacks a valid byte size"}
    if size > download_limit:
        return {"error": f"Remote file exceeds download limit ({size}>{download_limit} bytes); use smaller source files instead"}
    from pr_reviewer.platform import gh_raw_file
    try:
        response = gh_raw_file(endpoint, {repository}, remaining(), download_limit)
    except ValueError as exc:
        return {"error": str(exc)}
    if response.get("error"):
        return {"error": str(response["error"])}
    raw = response["content"]
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": "Remote file is binary or not valid UTF-8 text"}
    if any(byte < 32 and byte not in (9, 10, 12, 13) for byte in raw):
        return {"error": "Remote file is binary or contains unsupported control bytes"}

    lines = split_source_lines(content)
    line_start = max((start or 1) - 1, 0)
    line_end = line_start + count if count is not None else len(lines)
    selected = lines[line_start:line_end]
    if include_line_numbers:
        selected_text = "".join(
            f"LINE {line_number} | {line}"
            for line_number, line in enumerate(selected, start=line_start + 1)
        )
    else:
        selected_text = "".join(selected)
    masked_text, _redaction_count = mask_source_secrets(selected_text)
    selected_text, page = line_window(masked_text, line_start + 1, max_response_bytes,
                                      has_more=line_end < len(lines), source_line_count=len(selected))
    return source_budget_result({
        "content": selected_text,
        "range": dict(page, total_lines=len(lines)),
        "repository": str(repository).strip().strip("/"),
        "path": normalized_path,
        "ref": revision,
        "requested_ref": requested_ref,
        "resolved_sha": revision,
    }, max_response_bytes, remote=True)

def web_fetch(
    url,
    allowed_hosts,
    request_timeout=25,
    *,
    source_policy=None,
    secure_fetcher=None,
    evidence_store=None,
    session_id="tool-harness",
    model_identity="",
    deadline_at=None,
    allow_opaque_url=False,
    public_reference=None,
    evidence_tool="web_fetch",
    evidence_arguments=None,
    search_terms=None,
    result_registry=None,
    allowed_repos=(),
    current_repo="",
    output_max_bytes=None,
):
    """Retrieve typed evidence through the redirect- and DNS-safe boundary."""
    try:
        policy = source_policy or SourcePolicy(())
        fetcher = secure_fetcher or SecureFetcher(
            policy, timeout=request_timeout, evidence_store=evidence_store,
        )
        result = fetcher.fetch(
            url,
            session_id=session_id,
            model_identity=model_identity,
            deadline_at=deadline_at,
            allow_opaque_url=allow_opaque_url,
            public_reference=public_reference,
            evidence_tool=evidence_tool,
            evidence_arguments=evidence_arguments,
            search_terms=search_terms,
            result_registry=result_registry,
            allowed_repos=allowed_repos,
            current_repo=current_repo,
            output_max_bytes=output_max_bytes,
        ).as_dict()
        return source_budget_result(result, output_max_bytes or getattr(fetcher, 'max_bytes', 12000), web=True)
    except Exception as exc:
        return {"error": str(exc)}

def web_search(
    query,
    search_url,
    request_timeout=20,
    max_results=5,
    *,
    source_policy=None,
    provider: SearchProvider | None = None,
    search_scan_limit=25,
    allow_private_search_url=False,
    search_result_registry: SearchResultRegistry | None = None,
    allowed_repos=(),
    current_repo="",
):
    """Return policy-filtered discovery metadata, never raw search output."""
    if not search_url:
        return {"error": "Search is not configured (no search_url)."}
    try:
        policy = source_policy or SourcePolicy(())
        search_provider = provider or SearxngSearchProvider(
            search_url,
            request_timeout=request_timeout,
            allow_private_search_url=allow_private_search_url,
        )
        return discover(
            query,
            search_provider,
            policy,
            search_scan_limit=search_scan_limit,
            tool_max_search_results=max_results,
            result_registry=search_result_registry,
            allowed_repos=allowed_repos,
            current_repo=current_repo,
        ).as_dict()
    except Exception as exc:
        return {"error": str(exc)}

def run_command(
    command,
    workspace_root,
    request_timeout=30,
    *,
    base_sha=None,
    head_sha=None,
):
    """Execute a named read-only command definition.

    The planner may choose only command names from ALLOWED_COMMANDS. Raw shell
    text is intentionally rejected so untrusted PR/corpus content cannot shape
    a bash command line.
    """
    command_name = (command or "").strip()
    args = ALLOWED_COMMANDS.get(command_name)
    if args is None:
        return {
            "error": (
                "Command not allowlisted. Use one of: "
                + command_catalog_markdown()
            )
        }
    args = list(args)
    if command_name in {"git_diff_stat", "git_diff_name_only"} and (
        base_sha is not None or head_sha is not None
    ):
        if (
            not isinstance(base_sha, str)
            or not isinstance(head_sha, str)
            or not _GIT_OBJECT_ID_RE.fullmatch(base_sha)
            or not _GIT_OBJECT_ID_RE.fullmatch(head_sha)
        ):
            return {"error": "Immutable diff range requires valid base and head object IDs"}
        option = "--stat" if command_name == "git_diff_stat" else "--name-only"
        args = [
            "git", "diff", option, "--find-renames",
            f"{base_sha}...{head_sha}", "--",
        ]

    try:
        result = subprocess.run(
            args,
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=request_timeout,
        )
        return {
            "stdout": mask_secrets((result.stdout or "").strip()),
            "stderr": mask_secrets((result.stderr or "").strip()),
            "exit_code": result.returncode,
            "command": command_name,
        }
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        return {
            "error": f"Command timed out after {request_timeout}s",
            "stdout": mask_secrets(stdout),
            "stderr": mask_secrets(stderr),
            "command": command_name,
        }

def execute_tool_request(
    tool_name,
    args,
    workspace_root,
    allowed_gh_repos,
    current_repo,
    allowed_hosts,
    max_response_bytes,
    request_timeout,
    search_url="",
    max_search_results=5,
    *,
    source_policy=None,
    search_provider=None,
    secure_fetcher=None,
    evidence_store=None,
    session_id="tool-harness",
    model_identity="",
    search_scan_limit=25,
    deadline_at=None,
    base_sha=None,
    head_sha=None,
    allowed_diff_paths=(),
    allow_private_search_url=False,
    search_result_registry=None,
):
    """Execute a single tool request and return the result dict.

    Shared by both file-based and direct planning paths to avoid duplication
    of validation, execution, truncation, and error-handling logic.
    """
    tool_result = {"tool": tool_name, "status": "error", "result": {}}
    res = None

    def retrieve_repository_target(target):
        if 'search_terms' in args:
            raise ValueError('search_terms is supported only for website results; use repository reader parameters')
        effective_name = "read_remote_file" if target.route == "github_file" else "gh_api"
        effective_args = dict(target.arguments)
        # Set routing metadata before authorization so denied requests also
        # retain the correct repository identity and access-request type.
        tool_result["effective_tool"] = effective_name
        tool_result["effective_arguments"] = effective_args
        authorize_search_target(target, allowed_gh_repos, current_repo)
        routed = execute_tool_request(
            effective_name, effective_args, workspace_root, allowed_gh_repos,
            current_repo, allowed_hosts, max_response_bytes, request_timeout,
            source_policy=source_policy, search_result_registry=search_result_registry,
            deadline_at=deadline_at,
        )
        return {**routed, "tool": tool_name, "effective_tool": effective_name,
                "effective_arguments": effective_args}

    try:
        if tool_name == "read_file":
            path = args.get("path", "")
            if not path:
                raise ValueError("Missing 'path' argument")
            res = read_file(
                path, workspace_root, _opt_int(args.get("offset")), _opt_int(args.get("limit")),
                args.get("include_line_numbers") is True,
                max_response_bytes,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            text = res.get("content", "")
            result_payload = {"content": text}
            if res.get("range"):
                result_payload["range"] = res["range"]
            tool_result["result"] = result_payload

        elif tool_name == "read_pr_diff":
            raw_paths = args.get("paths")
            if raw_paths is not None:
                if args.get("path"):
                    raise ValueError("Use either 'path' or 'paths', not both")
                if (
                    not isinstance(raw_paths, list)
                    or not raw_paths
                    or any(not isinstance(item, str) or not item.strip() for item in raw_paths)
                ):
                    raise ValueError("'paths' must be a non-empty array of paths")
                if len(raw_paths) > 8:
                    raise ValueError("'paths' may contain at most 8 paths")
                allowed = {
                    candidate.replace("\\", "/").strip("/")
                    for candidate in allowed_diff_paths
                    if isinstance(candidate, str) and candidate
                }
                normalized = [item.replace("\\", "/").strip("/") for item in raw_paths]
                if len(set(normalized)) != len(normalized):
                    raise ValueError("'paths' must not contain duplicates")
                if any(item not in allowed for item in normalized):
                    raise ValueError("Path is outside this specialist assignment")
                per_path_bytes = max(1, max_response_bytes // len(normalized))
                patches = []
                for item in normalized:
                    nested = execute_tool_request(
                        "read_pr_diff",
                        {
                            key: value for key, value in args.items()
                            if key not in {"paths", "path"}
                        } | {"path": item},
                        workspace_root, allowed_gh_repos, current_repo, allowed_hosts,
                        per_path_bytes, request_timeout, search_url, max_search_results,
                        source_policy=source_policy, search_provider=search_provider,
                        secure_fetcher=secure_fetcher, evidence_store=evidence_store,
                        session_id=session_id, model_identity=model_identity,
                        search_scan_limit=search_scan_limit, deadline_at=deadline_at,
                        base_sha=base_sha, head_sha=head_sha,
                        allowed_diff_paths=allowed_diff_paths,
                        allow_private_search_url=allow_private_search_url,
                    )
                    nested_result = nested.get("result", {})
                    patches.append({
                        "path": item,
                        "status": nested.get("status", "error"),
                        "policy_blocked": nested_result.get("policy_blocked", False),
                        "patch": nested_result.get("patch", ""),
                        "range": nested_result.get("range"),
                        "error": nested_result.get("error"),
                    })
                tool_result["result"] = _bound_batched_diff_result(
                    patches, max_response_bytes,
                )
                tool_result["status"] = (
                    "ok" if all(item["status"] == "ok" for item in patches) else "error"
                )
                return tool_result
            path = args.get("path", "")
            if not path:
                raise ValueError("Missing 'path' argument")
            if (
                not isinstance(base_sha, str)
                or not isinstance(head_sha, str)
                or not _GIT_OBJECT_ID_RE.fullmatch(base_sha)
                or not _GIT_OBJECT_ID_RE.fullmatch(head_sha)
            ):
                raise ValueError(
                    "Immutable PR patch requires valid controller base and head object IDs"
                )
            # This reads a literal path from two immutable Git trees. Resolving
            # through the checkout would instead authorize and diff a link target.
            if (not isinstance(path, str) or "\x00" in path or "\\" in path
                    or Path(path).anchor or any(part in {"", ".", ".."} for part in path.split("/"))):
                raise ValueError("Invalid repository-relative diff path")
            err = _workspace_path_denial(Path(workspace_root).resolve() / path)
            if err:
                if err.startswith("Sensitive file blocked:"):
                    tool_result.update(status="error", result={"error": err, "policy_blocked": True})
                    return tool_result
                raise ValueError(err)
            normalized_path = path
            allowed = {
                candidate.replace("\\", "/").strip("/")
                for candidate in allowed_diff_paths
                if isinstance(candidate, str) and candidate
            }
            if normalized_path not in allowed:
                raise ValueError("Path is outside this specialist assignment")
            requested_context = _opt_int(args.get("context_lines"))
            context_lines = max(
                0, min(3 if requested_context is None else requested_context, 20)
            )
            offset = max(_opt_int(args.get("offset")) or 1, 1)
            limit = max(1, min(_opt_int(args.get("limit")) or 400, 400))
            diff_args = [
                "git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                "--find-renames", f"--unified={context_lines}",
                f"{base_sha}...{head_sha}", "--", normalized_path,
            ]
            process = subprocess.Popen(
                diff_args,
                cwd=workspace_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            if process.stdout is None:
                process.kill()
                raise ValueError("git diff did not provide a readable output stream")
            with ThreadPoolExecutor(max_workers=1) as reader:
                future = reader.submit(
                    _read_bounded_line_window,
                    process.stdout,
                    offset,
                    limit,
                    max_response_bytes,
                )
                try:
                    raw_output, has_more, truncated = future.result(
                        timeout=request_timeout
                    )
                except FutureTimeoutError:
                    _kill_and_reap(process, request_timeout)
                    raise ValueError(
                        f"git diff timed out after {request_timeout}s"
                    )
            if has_more:
                process.kill()
            try:
                return_code = process.wait(timeout=request_timeout)
            except subprocess.TimeoutExpired:
                _kill_and_reap(process, request_timeout)
                raise ValueError(
                    f"git diff timed out after {request_timeout}s"
                )
            output = raw_output.decode("utf-8", errors="replace")
            if return_code != 0 and not has_more:
                raise ValueError(
                    f"git diff failed: {mask_secrets(output.strip())}"
                )
            masked_patch, _redaction_count = mask_source_secrets(output)
            if args.get("include_line_numbers") is True:
                masked_patch = _number_diff_lines(masked_patch)
            patch, page = line_window(masked_patch, offset, max_response_bytes, has_more=has_more,
                                      input_truncated=truncated, source_line_count=len(split_source_lines(output)))
            if not raw_output and truncated:
                page.update(omitted_lines=[offset], next_offset=offset + 1,
                            omission_reason="line exceeds output byte limit")
            tool_result["result"] = {
                "path": normalized_path,
                "patch": patch,
                "range": dict(page, returned_lines=page["lines"]),
            }

        elif tool_name == "git_log":
            max_count = max(1, min(_opt_int(args.get("max_count")) or 20, 100))
            res = git_log(
                args.get("path", "") or "", workspace_root, max_count, request_timeout
            )
            if res.get("error"):
                raise ValueError(res["error"])
            text, _ = mask_and_truncate("\n".join(res.get("log", [])), max_response_bytes)
            tool_result["result"] = {"log": text}

        elif tool_name == "git_blame":
            path = args.get("path", "")
            if not path:
                raise ValueError("Missing 'path' argument")
            res = git_blame(
                path, workspace_root,
                _opt_int(args.get("start")), _opt_int(args.get("end")), request_timeout,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            text = _source_text(res.get("blame", ""), max_response_bytes)
            tool_result["result"] = {"blame": text}

        elif tool_name == "git_grep":
            pattern = args.get("pattern", "")
            if not pattern:
                raise ValueError("Missing 'pattern' argument")
            res = git_grep(pattern, workspace_root, request_timeout)
            if res.get("error"):
                raise ValueError(res["error"])
            matches = res.get("matches", [])
            text, _redaction_count = mask_source_secrets("\n".join(matches))
            encoded = text.encode("utf-8", errors="replace")
            if len(encoded) > max_response_bytes:
                marker = b"\n[truncated]"
                if max_response_bytes <= len(marker):
                    encoded = marker[:max_response_bytes]
                else:
                    encoded = (
                        encoded[:max_response_bytes - len(marker)].decode(
                            "utf-8", errors="ignore"
                        ).encode("utf-8")
                        + marker
                    )
                text = encoded.decode("utf-8", errors="replace")
            tool_result["result"] = {"matches": text.splitlines()}

        elif tool_name == "gh_api":
            endpoint = args.get("endpoint", "")
            if not endpoint:
                raise ValueError("Missing 'endpoint' argument")
            res = gh_api(endpoint, allowed_gh_repos, current_repo, request_timeout)
            if res.get("error"):
                raise ValueError(res["error"])
            data = res.get("data")
            text = ""
            if isinstance(data, (dict, list)):
                # Compact JSON: the model re-prefills tool results on every loop
                # round, so indent whitespace is pure repeated prefill cost — and
                # compacting fits ~25% more real data under max_response_bytes.
                text = json.dumps(data, separators=(",", ":"))[:max_response_bytes]
            tool_result["result"] = {"response": text}

        elif tool_name == "read_remote_file":
            repository = args.get("repository", "")
            path = args.get("path", "")
            ref = args.get("ref", "")
            if not repository or not path or not ref:
                raise ValueError("read_remote_file requires repository, path, and ref")
            res = read_remote_file(
                repository,
                path,
                ref,
                allowed_gh_repos,
                current_repo,
                _opt_int(args.get("offset")),
                _opt_int(args.get("limit")),
                args.get("include_line_numbers") is True,
                request_timeout,
                max_response_bytes,
                ref_cache=search_result_registry,
                deadline_at=deadline_at,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            content = res.get("content", "")
            tool_result["result"] = {
                "content": content,
                "repository": res["repository"],
                "path": res["path"],
                "ref": res["ref"],
                "requested_ref": res.get("requested_ref", ref),
                "resolved_sha": res["ref"],
                "range": res["range"],
            }

        elif tool_name == "web_fetch":
            url = args.get("url", "")
            if not url:
                raise ValueError("Missing 'url' argument")
            if 'search_terms' in args and args['search_terms'] is None:
                raise ValueError('search_terms must be omitted or a nonempty array')
            registered = search_result_registry.find(url) if search_result_registry else None
            target = search_result_registry.resolve_target(registered) if registered else None
            if target is None or target.route == "web":
                target = github_search_target(url)
            if target is not None and target.route != "web":
                return retrieve_repository_target(target)
            res = web_fetch(
                url,
                allowed_hosts,
                request_timeout,
                source_policy=source_policy,
                secure_fetcher=secure_fetcher,
                evidence_store=evidence_store,
                session_id=session_id,
                model_identity=model_identity,
                deadline_at=deadline_at,
                search_terms=args.get('search_terms'),
                result_registry=search_result_registry,
                allowed_repos=allowed_gh_repos,
                current_repo=current_repo,
                output_max_bytes=max_response_bytes,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            content_text, truncated = ((res.get('content', ''), False) if res.get('selection') is not None
                else mask_and_truncate(res.get("content", ""), max_response_bytes))
            tool_result["result"] = {
                **res,
                "content": content_text,
                "truncated": bool(res.get("truncated")) or truncated,
            }

        elif tool_name == "web_search":
            query = args.get("query", "")
            if not query:
                raise ValueError("Missing 'query' argument")
            policy = source_policy or SourcePolicy(())
            res = web_search(
                query,
                search_url,
                request_timeout,
                max_search_results,
                source_policy=policy,
                provider=search_provider,
                search_scan_limit=search_scan_limit,
                allow_private_search_url=allow_private_search_url,
                search_result_registry=search_result_registry,
                allowed_repos=allowed_gh_repos,
                current_repo=current_repo,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            encoded = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > max_response_bytes:
                raise ValueError("Filtered search discovery exceeds tool response limit")
            tool_result["result"] = res

        elif tool_name == "web_fetch_search_result":
            if set(args) - {"result_id", "purpose", "search_terms"}:
                raise ValueError("Search-result retrieval accepts no target overrides")
            if 'search_terms' in args and args['search_terms'] is None:
                raise ValueError('search_terms must be omitted or a nonempty array')
            result_id = args.get("result_id", "")
            if not result_id:
                raise ValueError("Missing 'result_id' argument")
            if search_result_registry is None:
                raise ValueError("search result registry is unavailable")
            target = search_result_registry.resolve_target(result_id)
            url = target.url
            if target.route != "web":
                return retrieve_repository_target(target)
            res = web_fetch(
                url,
                allowed_hosts,
                request_timeout,
                source_policy=source_policy,
                secure_fetcher=secure_fetcher,
                evidence_store=evidence_store,
                session_id=session_id,
                model_identity=model_identity,
                deadline_at=deadline_at,
                allow_opaque_url=target.opaque,
                public_reference=opaque_reference_url(url) if target.opaque else None,
                evidence_tool="web_fetch_search_result",
                evidence_arguments={"result_id": result_id},
                search_terms=args.get('search_terms'),
                result_registry=search_result_registry,
                allowed_repos=allowed_gh_repos,
                current_repo=current_repo,
                output_max_bytes=max_response_bytes,
            )
            if res.get("error"):
                if (not target.opaque and res["error"] ==
                        "source denied: source is not allowlisted by current policy"):
                    # Resolve access identity only on policy denials. Never
                    # expose an approved opaque URL through routing metadata.
                    tool_result["effective_tool"] = "web_fetch"
                    tool_result["effective_arguments"] = {"url": url}
                raise ValueError(res["error"])
            content_text, truncated = ((res.get('content', ''), False) if res.get('selection') is not None
                else mask_and_truncate(res.get("content", ""), max_response_bytes))
            tool_result["result"] = {
                **res,
                "content": content_text,
                "truncated": bool(res.get("truncated")) or truncated,
            }

        elif tool_name == "run_command":
            command = args.get("command", "")
            if not command:
                raise ValueError("Missing 'command' argument")
            res = run_command(
                command,
                workspace_root,
                request_timeout,
                base_sha=base_sha,
                head_sha=head_sha,
            )
            if res.get("error"):
                raise ValueError(res["error"])
            stdout_text = res.get("stdout", "")
            stderr_text = res.get("stderr", "")
            stdout_text, _ = mask_and_truncate(stdout_text, max_response_bytes)
            stderr_text, _ = mask_and_truncate(stderr_text, max_response_bytes)
            tool_result["result"] = {
                "stdout": stdout_text,
                "stderr": stderr_text,
                "exit_code": res.get("exit_code"),
                "command": res.get("command"),
            }

        else:
            raise ValueError(f"Unknown tool: {tool_name}")

        tool_result["status"] = "ok"
    except Exception as exc:
        # Error messages from raised ValueError (from res["error"] checks
        # above) are masked by mask_secrets() in write_outputs(), which
        # processes the markdown output. This is consistent with how
        # run_command error messages are redacted.
        tool_result["result"] = {"error": str(exc)}
        if str(exc).startswith(("Repo not allowed:", "source denied:")):
            tool_result["status"] = "rejected"
        if (tool_name in {'read_file', 'read_remote_file', 'web_fetch', 'web_fetch_search_result'}
                and isinstance(res, dict)
                and res.get('error_code') == 'source_budget_exceeded'):
            tool_result['result'] = res
        if (str(exc) == 'source denied: source is not allowlisted by current policy'
                and tool_name in {'web_fetch', 'web_fetch_search_result'}):
            policy = source_policy or SourcePolicy(())
            alternatives = policy.authorized_alternatives(url)
            tool_result['result']['authorized_alternatives'] = alternatives
            if alternatives:
                hint = ('These repository-configured sources may be relevant. Their relationship '
                        'to the requested site and the requested content have not been verified. '
                        'The original URL remains denied.')
                if search_url:
                    hint += (' If the URL came from memory, you might want to use web_search '
                             'to verify the current documentation URL.')
                tool_result['result']['hint'] = hint

    return tool_result

def execute_tool_requests(
    normalized_requests,
    workspace_root,
    allowed_gh_repos,
    current_repo,
    allowed_hosts,
    max_response_bytes,
    request_timeout,
):
    """Execute normalized (tool_name, args) requests concurrently.

    Tools are read-only, so they are safe to run in parallel; results are
    returned in request order so the markdown/JSON output stays deterministic.
    """
    if not normalized_requests:
        return []

    def _run(pair):
        tool_name, args = pair
        return execute_tool_request(
            tool_name,
            args,
            workspace_root,
            allowed_gh_repos,
            current_repo,
            allowed_hosts,
            max_response_bytes,
            request_timeout,
        )

    if len(normalized_requests) == 1:
        return [_run(normalized_requests[0])]

    with ThreadPoolExecutor(
        max_workers=min(4, len(normalized_requests))
    ) as executor:
        return list(executor.map(_run, normalized_requests))
