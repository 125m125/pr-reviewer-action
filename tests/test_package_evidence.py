import io
import tarfile

import pytest

from pr_reviewer.specialist_runtime.package_evidence import NpmPackageAdapter, PackageEvidence
from pr_reviewer.specialist_runtime.cli import _same_head_check_context


@pytest.mark.parametrize("code, message", [
    ("E404", "exact version unavailable"), ("ETIMEDOUT", "connection failed"),
    ("E403", "denied access"), ("E500", "registry request failed"),
])
def test_npm_failure_categories_do_not_leak_stderr(tmp_path, monkeypatch, code, message):
    import subprocess

    def fail(argv, **kwargs):
        kwargs["stderr"].write((code + " sensitive text").encode())
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match=message) as error:
        NpmPackageAdapter()._invoke(["view"], tmp_path, 1)
    assert "sensitive" not in str(error.value)


def test_npm_lookup_is_field_selective_and_reads_only_requested_text():
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, body in {
            "package/package.json": '{"name":"@demo/widget","version":"1.2.3","exports":{"huge":"do-not-return"}}',
            "package/lib/widget.d.ts": "// surface\nexport declare class Widget {}\n",
            "package/lib/long.js": "x" * 1001 + "\nsecond",
        }.items():
            contents = body.encode()
            info = tarfile.TarInfo(path)
            info.size = len(contents)
            archive.addfile(info, io.BytesIO(contents))
    import base64
    import hashlib
    payload = buffer.getvalue()
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(payload).digest()).decode()
    calls = []

    class Adapter(NpmPackageAdapter):
        def metadata(self, package, version, timeout):
            calls.append("metadata")
            return {"name": package, "version": version,
                    "dist": {"integrity": integrity}}

        def archive(self, package, version, timeout):
            calls.append("archive")
            return payload

    lookup = PackageEvidence({"npm": Adapter()})
    request = {"ecosystem": "npm", "package": "@demo/widget", "version": "1.2.3"}
    def read(operation, **options):
        return lookup.lookup({**request, "operation": operation, **options}, 4096, 3, None)
    assert read("metadata", fields=["name"])["metadata"] == {"name": "@demo/widget"}
    assert read("metadata")["metadata"] == {"name": "@demo/widget", "version": "1.2.3"}
    assert calls == ["metadata"]
    assert read("grep", path="lib/widget.d.ts", query="class Widget")["matches"][0]["line"] == 2
    assert read("find", pattern="widget.d.ts")["paths"] == ["lib/widget.d.ts"]
    assert read("grep", pattern="**/*.d.ts", query="class Widget")["matches"][0]["line"] == 2
    assert read("grep", path="**/*.d.ts", query="class Widget")["matches"][0]["line"] == 2
    with pytest.raises(ValueError, match="use 'pattern' instead of 'path'"):
        read("grep", path="lib/*.d.ts", query="class Widget")
    with pytest.raises(ValueError, match="read an exact returned path"):
        read("read", path="**/*.d.ts")
    with pytest.raises(ValueError, match="requires 'pattern'"):
        read("grep", path="**/../*.d.ts", query="class Widget")
    assert read("read", path="lib/widget.d.ts", start_line=2)["lines"][0]["text"].startswith("export")
    from pr_reviewer.specialist_runtime.evidence import EvidenceStore

    for path, intact in [("lib/widget.d.ts", True), ("lib/long.js", False)]:
        page = read("read", path=path, limit=1)
        assert page["truncated"]
        record = EvidenceStore().add_tool_result(
            session_id="s", tool="inspect_dependency", arguments={"path": path, "operation": "read"},
            result={"status": "ok", "result": page}, category="tool-result",
        )
        assert record.truncated
        assert record.has_intact_excerpt is intact
    assert calls == ["metadata", "archive"]
    with pytest.raises(ValueError):
        read("read", path="../package.json")


def test_npm_lookup_rejects_non_exact_coordinates_before_network():
    class Adapter(NpmPackageAdapter):
        def metadata(self, *args):
            pytest.fail("invalid package request reached the network")
    tool = PackageEvidence({"npm": Adapter()})
    with pytest.raises(ValueError):
        tool.lookup({"ecosystem": "npm", "package": "widget", "version": "latest",
                     "operation": "metadata", "fields": ["name"]}, 4096, 3, None)


def test_ci_context_uses_only_same_head_other_run_checks(monkeypatch):
    import json
    from types import SimpleNamespace
    from pr_reviewer.specialist_runtime import cli

    head = "b" * 40
    checks = [
        {"name": "build_frontend", "head_sha": head, "status": "completed", "conclusion": "success"},
        {"name": "old_build", "head_sha": "a" * 40, "status": "completed", "conclusion": "success"},
        {"name": "review_self", "head_sha": head, "status": "in_progress",
         "details_url": "https://github.com/x/y/actions/runs/42/job/19"},
    ]
    monkeypatch.setattr(cli, "resolve_platform", lambda: "github")
    def run(argv, **kwargs):
        assert any(f"/commits/{head}/check-runs" in part for part in argv)
        return SimpleNamespace(stdout=json.dumps(checks))
    monkeypatch.setattr(cli.subprocess, "run", run)
    prompt = _same_head_check_context({"REPO": "x/y", "GITHUB_RUN_ID": "42"}, head)
    assert '["build_frontend", "completed", "success"]' in prompt
    assert "old_build" not in prompt and "review_self" not in prompt
