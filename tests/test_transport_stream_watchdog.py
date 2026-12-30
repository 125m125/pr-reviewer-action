"""Tests for interruptible streamed model transport."""

from __future__ import annotations

import json
import subprocess
import pytest

from pr_reviewer import transport


@pytest.mark.parametrize("flag,expected", [(None, False), ("false", False), ("unexpected", False), (" TRUE ", True)])
def test_model_transport_only_skips_tls_with_explicit_opt_in(monkeypatch, flag, expected):
    key = "PR_REVIEWER_ALLOW_INSECURE_TLS"
    if flag is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, flag)
    commands = []

    def fake_run(args, _timeout):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, '{}\n200', '')

    monkeypatch.setattr(transport, "safe_run", fake_run)
    transport.run_chat_request("https://model.local/v1", "openai", {}, "", 1)
    command, = commands
    assert ("--insecure" in command) is expected
    assert command[1] == "-q"


@pytest.mark.parametrize("code,is_timeout", [(28, True), (7, False)])
def test_curl_timeout_is_distinguished_from_endpoint_failure(monkeypatch, code, is_timeout):
    monkeypatch.setattr(transport, "safe_run", lambda *a, **kw:
                        subprocess.CompletedProcess([], code, "", "transport failed"))
    with pytest.raises(transport.ModelRequestError) as raised:
        transport.run_chat_request("http://localhost/v1", "openai", {}, "", 1)
    assert raised.value.timeout is is_timeout
    assert transport.is_model_endpoint_unavailable(raised.value) is (not is_timeout)


@pytest.mark.parametrize("stream", [False, True])
def test_connection_retries_share_original_deadline(monkeypatch, stream):
    elapsed = [0]
    attempts = []
    monkeypatch.setattr(transport.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(transport.time, "sleep", lambda delay: elapsed.__setitem__(0, elapsed[0] + delay))

    def run(args, timeout, *watchdog):
        attempts.append(float(args[args.index("--max-time") + 1]))
        elapsed[0] += 1
        return subprocess.CompletedProcess(args, 7, "\n000", "connection refused")

    monkeypatch.setattr(transport, "safe_run_streaming" if stream else "safe_run", run)
    with pytest.raises(transport.ModelRequestError, match="exit code 7"):
        transport.run_chat_request("http://model", "openai", {"stream": stream}, "", 10,
                                   stream_watchdog=lambda line: False)
    assert attempts == [10, 8, 5]


@pytest.mark.parametrize("code,stdout", [(7, "partial\n000"), (28, ""), (52, "")])
def test_never_replay_possible_inference(monkeypatch, code, stdout):
    calls = []

    def run(args, timeout):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, stdout, "failed")

    monkeypatch.setattr(transport, "safe_run", run)
    with pytest.raises(transport.ModelRequestError):
        transport.run_chat_request("http://model", "openai", {}, "", 20)
    assert len(calls) == 1


def _sse(data: dict) -> str:
    return "data: " + json.dumps(data) + "\n"


class _FakeProcess:
    def __init__(self, lines):
        self.stdout = iter(lines)
        self.returncode = 0
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def communicate(self, timeout=None):
        return "", ""


def test_safe_run_streaming_terminates_when_watchdog_triggers(monkeypatch):
    process = _FakeProcess(["first\n", "repeat\n", "last\n"])

    def fake_popen(*args, **kwargs):
        return process

    monkeypatch.setattr(transport.subprocess, "Popen", fake_popen)

    result = transport.safe_run_streaming(
        ["curl"], 10, lambda line: line == "repeat\n"
    )

    assert result.interrupted is True
    assert process.terminated is True
    assert result.stdout == "first\nrepeat\n"


def test_safe_run_streaming_preserves_watchdog_reason(monkeypatch):
    process = _FakeProcess(["repeat\n"])

    class ReasonedWatchdog:
        reason = "repeated-block"

        def __call__(self, line):
            return line == "repeat\n"

    monkeypatch.setattr(transport.subprocess, "Popen", lambda *args, **kwargs: process)

    result = transport.safe_run_streaming(["curl"], 10, ReasonedWatchdog())

    assert result.interrupted is True
    assert result.watchdog_reason == "repeated-block"


def test_run_chat_request_marks_watchdog_interruption(monkeypatch):
    body = _sse({
        "choices": [{"delta": {"content": "partial"}}],
    })
    result = transport.StreamingResult(
        stdout=body,
        stderr="",
        returncode=-15,
        timed_out=False,
        interrupted=True,
        watchdog_reason="repeated-paragraph",
    )
    seen = []

    def fake_stream(args, timeout_sec, on_line):
        seen.append((args, timeout_sec, on_line))
        return result

    monkeypatch.setattr(transport, "safe_run_streaming", fake_stream)

    response = transport.run_chat_request(
        "http://model.local/v1",
        "openai",
        {"model": "m", "messages": [], "stream": True},
        "",
        20,
        stream_watchdog=lambda line: False,
    )

    assert response["stream_watchdog_triggered"] is True
    assert response["stream_watchdog_reason"] == "repeated-paragraph"
    assert response["choices"][0]["message"]["content"] == "partial"
    assert seen


def test_normal_streaming_result_is_not_marked_interrupted(monkeypatch):
    body = _sse({
        "choices": [{"delta": {"content": "complete"}}],
    })
    result = transport.StreamingResult(
        stdout=body,
        stderr="",
        returncode=0,
        timed_out=False,
        interrupted=False,
    )
    monkeypatch.setattr(
        transport,
        "safe_run_streaming",
        lambda args, timeout_sec, on_line: result,
    )

    response = transport.run_chat_request(
        "http://model.local/v1",
        "openai",
        {"model": "m", "messages": [], "stream": True},
        "",
        20,
        stream_watchdog=lambda line: False,
    )

    assert "stream_watchdog_triggered" not in response
    assert response["choices"][0]["message"]["content"] == "complete"
