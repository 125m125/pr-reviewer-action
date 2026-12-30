"""OpenAI-compatible role-model gateway for the specialist runtime.

The gateway deliberately owns only request construction and provider transport.
Session state, tool execution, evidence, and review-finalization policy remain
callers' responsibilities.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Callable, Mapping, Protocol

from pr_reviewer.conversation import Conversation
from pr_reviewer.stream_watchdog import StreamWatchdog
from pr_reviewer.tool_loop import (
    effective_intermediate_text,
    extract_intermediate_turn_parts,
)
from pr_reviewer.transport import ModelRequestError, is_model_endpoint_unavailable, run_chat_request
from .callbacks import format_callback_error, mask_runtime_text
from .performance import request_performance

# ``transport`` adds scripts/ to sys.path before importing this module's
# dependencies, so this is the same redaction implementation used by the
# established specialist runner.
from redact import mask_secrets


Transport = Callable[..., dict[str, Any]]
_CANONICAL_EVIDENCE_ID = re.compile(r"(?<![\w-])evidence:[0-9a-f]{64}(?![\w-])")
_EVIDENCE_HANDLE = re.compile(r"(?<![\w-])E-[0-9A-Z]{8,52}(?![\w-])")
_HANDLE_ALPHABET = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def is_context_limit_error(exc: BaseException) -> bool:
    """Classify provider context pressure separately from format rejection."""
    if isinstance(exc, (TimeoutError, KeyboardInterrupt)) or type(exc).__name__ == "CancelledError":
        return False
    text = format_callback_error(exc, limit=2_000)
    if isinstance(exc, ModelRequestError):
        if exc.timeout or exc.status in {401, 403}:
            return False
        text += "\n" + mask_runtime_text(exc.body, limit=2_000)
    text = text.casefold()
    return any(signal in text for signal in (
        "exceed_context_size_error", "context_length_exceeded", "context size",
        "maximum context", "prompt too long", "too many tokens",
    ))


def _rewrite_evidence_refs(value: Any, rewrite: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return rewrite(value)
    if isinstance(value, list):
        return [_rewrite_evidence_refs(item, rewrite) for item in value]
    if isinstance(value, tuple):
        return tuple(_rewrite_evidence_refs(item, rewrite) for item in value)
    if isinstance(value, Mapping):
        return {_rewrite_evidence_refs(key, rewrite): _rewrite_evidence_refs(item, rewrite)
                for key, item in value.items()}
    return value


@dataclass(frozen=True)
class ModelTurnRequest:
    """One provider turn, independent of runtime/session lifecycle state."""

    role: str
    conversation: Conversation
    max_tokens: int
    response_schema: dict[str, Any] | None
    tools_enabled: bool
    timeout_sec: float
    stream: bool
    deadline_at: float | None = None
    temperature: float | None = None
    response_schema_name: str | None = None
    reasoning_effort: str | None = None
    tokens_param: str = "max_tokens"
    cache_prefix: bool = False
    keep_full_history_on_verdict: bool = True
    response_format_override: str | None = None
    ephemeral_user_note: str | None = None
    allow_fallbacks: bool = True
    # Retain exploration wire settings for a logically tools-disabled checkpoint.
    thinking_budget_tokens: int | None = None
    request_id: str = ""


@dataclass(frozen=True)
class ModelTurnResult:
    """A normalized provider response plus bounded request diagnostics."""

    response: dict[str, Any]
    tool_calls: tuple[dict[str, Any], ...]
    text: str
    text_source: str
    finish_reason: str
    usage: dict[str, Any]
    request_diagnostics: dict[str, Any]
    stream_watchdog_triggered: bool = False
    stream_watchdog_reason: str = ""
    content: str = ""
    reasoning: str = ""

    def __post_init__(self) -> None:
        # Backward compatibility for in-process gateways that predate the
        # explicit content field. Reasoning fallbacks are intentionally never
        # promoted to declared content.
        if self.text_source == "content" and self.content != self.text:
            object.__setattr__(self, "content", self.text)


class ModelGateway(Protocol):
    """Provider boundary consumed by specialist runtime sessions."""

    def complete(self, request: ModelTurnRequest) -> ModelTurnResult:
        """Complete one model turn."""


@dataclass
class OpenAIModelGateway:
    """OpenAI chat-completions gateway with legacy retry hardening."""

    base_url: str
    api_key: str
    default_model: str
    role_models: Mapping[str, str] = field(default_factory=dict)
    api_format: str = "openai"
    response_format: str = "json_schema"
    stream_watchdog: bool = True
    structured_chat_template_kwargs: Mapping[str, Any] = field(default_factory=dict)
    transport: Transport | None = None
    evidence_handle_logger: Callable[[str], None] | None = None
    _evidence_handles: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _canonical_evidence_ids: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _evidence_handle_lock: Any = field(default_factory=Lock, init=False, repr=False, compare=False)
    # Shared by specialist sessions in this run; never persisted across endpoints.
    assistant_prefill_unsupported: bool = field(default=False, init=False)
    _performance_rows: list[dict[str, int | float | None]] = field(default_factory=list, init=False, repr=False, compare=False)
    _performance_lock: Any = field(default_factory=Lock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        self.api_format = self.api_format.strip().lower()
        if self.api_format != "openai":
            raise ValueError("specialist runtime requires an OpenAI-compatible api_format")
        if not self.default_model.strip():
            raise ValueError("default_model must not be empty")
        if self.response_format not in {"off", "json_object", "json_schema"}:
            raise ValueError("response_format must be off, json_object, or json_schema")
        self.role_models = {
            str(role): str(model).strip()
            for role, model in self.role_models.items()
            if str(model).strip()
        }
        if self.transport is None:
            self.transport = run_chat_request

    def model_for_role(self, role: str) -> str:
        """Return the configured override, otherwise the deterministic default."""
        return self.role_models.get(role, self.default_model)

    def performance_snapshot(self) -> tuple[dict[str, int | float | None], ...]:
        """Snapshot every physical request, including unmeasured/in-flight calls."""
        with self._performance_lock:
            return tuple(dict(row) for row in self._performance_rows)

    def render_request(self, request: ModelTurnRequest) -> dict[str, Any]:
        """Render the exact provider payload used for a model turn."""
        if request.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        cache_checkpoint = request.thinking_budget_tokens is not None
        if cache_checkpoint and (request.tools_enabled or request.thinking_budget_tokens < 0):
            raise ValueError("thinking budget requires a tools-disabled checkpoint and nonnegative budget")
        strict = not request.tools_enabled and not cache_checkpoint
        response_format = (
            request.response_format_override
            if request.response_format_override is not None
            else self.response_format
        )
        if response_format not in {"off", "json_object", "json_schema"}:
            raise ValueError("response_format_override must be off, json_object, or json_schema")
        payload = request.conversation.to_request_payload(
            "openai",
            self.model_for_role(request.role),
            stream=request.stream,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
            verdict_turn=strict,
            keep_full_history_on_verdict=request.keep_full_history_on_verdict,
            response_format=response_format if strict else None,
            response_schema=request.response_schema,
            response_schema_name=(request.response_schema_name or f"specialist_{request.role}"),
            reasoning_effort=request.reasoning_effort,
            ephemeral_user_note=request.ephemeral_user_note,
            tokens_param=request.tokens_param,
            cache_prefix=request.cache_prefix,
        )
        if cache_checkpoint:
            payload["thinking_budget_tokens"] = request.thinking_budget_tokens
        if strict and self.structured_chat_template_kwargs:
            payload["chat_template_kwargs"] = dict(
                self.structured_chat_template_kwargs
            )
        with self._evidence_handle_lock:
            for key in ("messages", "tools", "response_format"):
                if key in payload:
                    payload[key] = _rewrite_evidence_refs(payload[key], self._shorten_evidence_refs)
        return payload

    def _shorten_evidence_refs(self, text: str) -> str:
        def handle(match: re.Match[str]) -> str:
            canonical = match[0]
            existing = self._evidence_handles.get(canonical)
            if existing is not None:
                return existing
            # Hash the entire identifier so near-identical IDs still have
            # visually distinct handles. Extend an actual prefix collision.
            digest = base64.b32encode(hashlib.sha256(canonical.encode("ascii")).digest())
            encoded = digest.decode("ascii").rstrip("=").translate(_HANDLE_ALPHABET)
            for length in range(8, len(encoded) + 1, 2):
                short = "E-" + encoded[:length]
                if short not in self._canonical_evidence_ids:
                    self._canonical_evidence_ids[short] = canonical
                    self._evidence_handles[canonical] = short
                    return short
            raise RuntimeError("evidence handle collision")
        return _CANONICAL_EVIDENCE_ID.sub(handle, text)

    def rendered_request_bytes(self, request: ModelTurnRequest) -> int:
        """Return the compact UTF-8 size of the exact provider payload."""
        return len(json.dumps(
            self.render_request(request),
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8"))

    def complete(self, request: ModelTurnRequest) -> ModelTurnResult:
        """Render and issue exactly one logical model turn.

        Structured-output and streaming retries may cause multiple physical
        requests, but each uses the same absolute request deadline.
        """
        if request.timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        response_format = (
            request.response_format_override
            if request.response_format_override is not None
            else self.response_format
        )
        payload = self.render_request(request)
        response, diagnostics = self.complete_payload(
            payload,
            request.role,
            timeout_sec=request.timeout_sec,
            deadline_at=request.deadline_at,
            requested_response_format=response_format,
            stream_watchdog=(StreamWatchdog("openai") if request.stream and self.stream_watchdog else None),
            allow_fallbacks=request.allow_fallbacks,
        )
        calls, content, reasoning, finish_reason = extract_intermediate_turn_parts(
            response, "openai"
        )
        canonical_returned: set[str] = set()

        def restore(text: str) -> str:
            canonical_returned.update(_CANONICAL_EVIDENCE_ID.findall(text))
            return _EVIDENCE_HANDLE.sub(lambda match: self._canonical_evidence_ids.get(match[0], match[0]), text)

        with self._evidence_handle_lock:
            calls, content, reasoning = _rewrite_evidence_refs((calls, content, reasoning), restore)
        if canonical_returned:
            diagnostics["canonical_evidence_ids_returned"] = len(canonical_returned)
            if self.evidence_handle_logger is not None:
                self.evidence_handle_logger(
                    f"canonical evidence ID fallback role={request.role} "
                    f"request={request.request_id or '-'} count={len(canonical_returned)}"
                )
        text, text_source = effective_intermediate_text(
            {"content": content, "reasoning_content": reasoning},
            "openai",
        )
        usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
        return ModelTurnResult(
            response=response,
            tool_calls=tuple(calls),
            text=text,
            text_source=text_source,
            finish_reason=finish_reason,
            usage=usage,
            request_diagnostics=diagnostics,
            stream_watchdog_triggered=bool(response.get("stream_watchdog_triggered")),
            stream_watchdog_reason=str(response.get("stream_watchdog_reason") or ""),
            content=content,
            reasoning=reasoning,
        )

    def complete_payload(
        self,
        payload: dict[str, Any],
        role: str,
        *,
        timeout_sec: float,
        deadline_at: float | None = None,
        requested_response_format: str | None = None,
        compact_fallback_payload: dict[str, Any] | None = None,
        stream_watchdog: StreamWatchdog | None = None,
        allow_fallbacks: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Send an already-rendered OpenAI payload with hardened fallbacks.

        This adapter keeps the legacy sequential runner on the same transport
        behavior while new runtime callers use :meth:`complete` directly.
        """
        if timeout_sec <= 0 or not math.isfinite(timeout_sec):
            raise ValueError("timeout_sec must be a positive finite number")
        started = time.monotonic()
        if deadline_at is not None and not math.isfinite(deadline_at):
            raise ValueError("deadline_at must be finite")
        # A logical turn has one deadline, including every physical retry. A
        # supplied run-level deadline takes precedence; direct legacy callers
        # receive the timeout-derived deadline automatically.
        effective_deadline = deadline_at if deadline_at is not None else started + timeout_sec
        structured_fallback = False
        original_error = ""

        def request_timeout() -> float:
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("model request deadline exceeded before transport")
            return min(timeout_sec, remaining)

        def post(candidate: dict[str, Any], *, watchdog: StreamWatchdog | None = None) -> dict[str, Any]:
            assert self.transport is not None
            kwargs: dict[str, Any] = {}
            if watchdog is not None and candidate.get("stream"):
                kwargs["stream_watchdog"] = watchdog
            timeout = request_timeout()
            measurement = request_performance({}, {})
            with self._performance_lock:
                self._performance_rows.append(measurement)
            response = self.transport(
                self.base_url, "openai", candidate, self.api_key, timeout, **kwargs,
            )
            if isinstance(response, Mapping):
                measured = request_performance(response.get("usage"), response.get("timings"))
                with self._performance_lock:
                    measurement.update(measured)
                if response.get("error"):
                    error = ModelRequestError(
                        "model provider returned an error", body=json.dumps(response["error"]),
                    )
                    if is_context_limit_error(error):
                        raise error
            return response

        def unstructured_retry() -> dict[str, Any]:
            nonlocal structured_fallback
            structured_fallback = True
            candidate = compact_fallback_payload or payload
            candidate = {
                key: value for key, value in candidate.items()
                if key not in {"response_format", "stream_options"}
            }
            candidate["stream"] = False
            try:
                return post(candidate)
            except Exception as final_exc:
                if is_model_endpoint_unavailable(final_exc) or is_context_limit_error(final_exc):
                    raise
                final_error = mask_secrets(str(final_exc))[:1000]
                raise RuntimeError(
                    f"structured output request failed: {original_error}; "
                    f"unstructured fallback failed: {final_error}"
                ) from final_exc

        try:
            response = post(payload, watchdog=stream_watchdog)
            usable = not (payload.get("stream") and response.get("error"))
            if not usable:
                original_error = mask_secrets(json.dumps(response.get("error")))[:1000]
        except Exception as exc:
            usable = False
            original_error = mask_secrets(str(exc))[:1000]
            if is_model_endpoint_unavailable(exc) or is_context_limit_error(exc):
                raise
            if not allow_fallbacks:
                raise
            provider_rejected = bool(getattr(exc, "provider_rejected", False))
            if not payload.get("stream") or provider_rejected:
                if "response_format" not in payload:
                    raise
                response = unstructured_retry()
                usable = True

        if not usable:
            if not allow_fallbacks:
                raise RuntimeError(
                    "model provider returned an unusable response: "
                    + original_error
                )
            fallback = {key: value for key, value in payload.items() if key != "stream_options"}
            fallback["stream"] = False
            try:
                response = post(fallback)
            except Exception as exc:
                if "response_format" not in payload or is_context_limit_error(exc):
                    raise
                original_error = original_error or mask_secrets(str(exc))[:1000]
                response = unstructured_retry()

        usage = response.get("usage") if isinstance(response, dict) else {}
        payload_format = payload.get("response_format")
        payload_format_name = (
            str(payload_format.get("type"))
            if isinstance(payload_format, Mapping)
            else "off"
        )
        requested_format = requested_response_format or payload_format_name
        effective_format = "off" if structured_fallback else payload_format_name
        diagnostics = {
            "role": role,
            "model": payload.get("model"),
            "duration_sec": round(time.monotonic() - started, 3),
            "usage": usage if isinstance(usage, dict) else {},
            "response_format": effective_format,
            "response_format_configured": self.response_format,
            "response_format_requested": requested_format,
            "response_format_effective": effective_format,
            "structured_output_fallback": structured_fallback,
            "structured_output_error": original_error if structured_fallback else "",
        }
        return response, diagnostics
