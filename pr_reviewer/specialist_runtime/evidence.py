"""Content-addressed, provenance-backed evidence for specialist sessions."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
import sys
import time
from typing import Any, Mapping
from types import MappingProxyType
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


# The shared redaction implementation intentionally remains the single source
# of secret-masking behavior for tool output and specialist evidence.
_SCRIPTS_DIR = str(Path(__file__).parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from redact import mask_and_truncate, mask_secrets, mask_source_secrets  # noqa: E402


_SUCCESS_STATUSES = frozenset({"ok", "success", "completed"})


def _is_sensitive_key(key: str) -> bool:
    normalized = "".join(character for character in key.lower() if character.isalnum())
    return any(marker in normalized for marker in (
        "apikey", "token", "password", "secret", "accesskey", "auth",
    ))


def _normalized_path(value: object) -> str:
    path = str(value).strip().replace("\\", "/")
    if not path:
        return ""
    normalized = str(PurePosixPath(path))
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _sanitize_url(value: object) -> tuple[str, bool]:
    parsed = urlsplit(str(value).strip())
    if not parsed.scheme or not parsed.netloc:
        return str(value).strip(), False
    host = parsed.hostname.lower() if parsed.hostname else ""
    netloc = host
    try:
        if parsed.port:
            netloc += f":{parsed.port}"
    except ValueError:
        pass
    path = _normalized_path(parsed.path) if parsed.path else ""
    if parsed.path.startswith("/"):
        path = "/" + path.lstrip("/")
    redacted = bool(parsed.username or parsed.password)
    query_pairs: list[tuple[str, str]] = []
    for key, raw_value in parse_qsl(parsed.query, keep_blank_values=True):
        if _is_sensitive_key(key) and raw_value:
            query_pairs.append((key, "[REDACTED]"))
            redacted = True
            continue
        sanitized, did_redact = _sanitize_value(raw_value, key)
        query_pairs.append((key, str(sanitized)))
        redacted = redacted or did_redact
    query = urlencode(sorted(query_pairs))
    return urlunsplit((parsed.scheme.lower(), netloc, path, query, "")), redacted


def _normalized_url(value: object) -> str:
    return _sanitize_url(value)[0]


def _sanitize_value(value: Any, key: str = "") -> tuple[Any, bool]:
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        redacted = False
        for item_key, item_value in sorted(value.items(), key=lambda item: str(item[0])):
            normalized_key = str(item_key)
            sanitized_value, did_redact = _sanitize_value(item_value, normalized_key)
            sanitized[normalized_key] = sanitized_value
            redacted = redacted or did_redact
        return sanitized, redacted
    if isinstance(value, (list, tuple)):
        sanitized_items = [_sanitize_value(item) for item in value]
        return [item for item, _ in sanitized_items], any(redacted for _, redacted in sanitized_items)
    if isinstance(value, str):
        normalized_key = key.lower()
        if normalized_key in {"path", "file", "repository_path"}:
            normalized = _normalized_path(value)
            masked = mask_secrets(normalized)
            return masked, masked != normalized
        if normalized_key in {"url", "endpoint"} or normalized_key.endswith("_url"):
            return _sanitize_url(value)
        if _is_sensitive_key(key) and value:
            return "[REDACTED]", True
        masked = mask_secrets(value)
        return masked, masked != value
    return value, False


def _normalize_value(value: Any, key: str = "") -> Any:
    return _sanitize_value(value, key)[0]


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _normalize_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _result_status(result: Mapping[str, Any]) -> str:
    return str(result.get("status", "unknown")).strip().lower() or "unknown"


def _result_content(result: Mapping[str, Any]) -> str:
    nested = result.get("result")
    if isinstance(nested, Mapping) and "content" in nested:
        content = nested["content"]
    elif isinstance(nested, Mapping) and "patch" in nested:
        content = nested["patch"]
    elif "content" in result:
        content = result["content"]
    elif "error" in result:
        content = result["error"]
    elif nested is not None:
        content = nested
    else:
        content = result
    return content if isinstance(content, str) else _canonical_json(content)


def _result_truncated(result: Mapping[str, Any]) -> bool:
    nested = result.get("result")
    if result.get("truncated") is True:
        return True
    payload = nested if isinstance(nested, Mapping) else result
    if payload.get("truncated") is True:
        return True
    value = payload.get("range")
    return isinstance(value, Mapping) and value.get("truncated") is True


def _retained_selection(tool: str, result: Mapping[str, Any], content: str) -> dict | None:
    if tool not in {'web_fetch', 'web_fetch_search_result'}:
        return None
    payload = result.get('result') if isinstance(result.get('result'), Mapping) else result
    selection = payload.get('selection')
    if not isinstance(selection, Mapping):
        return None
    # Metadata comes from the executor, not text supplied by the website/model.
    selection = json.loads(_canonical_json(selection))
    if content != _result_content(result):
        selection['passages'] = []
        selection['excerpted'] = True
        selection['limitations'] = list(selection.get('limitations', ())) + [
            'retention changed source text; original passage coordinates are unavailable']
    return selection


def _retained_file_range(
    tool: str, result: Mapping[str, Any], *, truncated: bool,
) -> dict | None:
    """Keep executor coordinates, never derive file positions from source prose."""
    if tool == "inspect_dependency" and not truncated and not result.get("truncated"):
        payload = result.get("result")
        if not isinstance(payload, Mapping) or payload.get("operation") != "read":
            return None
        rows = payload.get("lines")
        end = payload.get("next_line")
        if (type(end) is int and isinstance(rows, list) and rows and end > len(rows)
                and all(isinstance(row, Mapping) and row.get("line") == end - len(rows) + i
                        and isinstance(row.get("text"), str) for i, row in enumerate(rows))):
            return {"offset": end - len(rows), "lines": len(rows), "next_offset": end, "has_more": True}
        return None
    if tool not in {"read_file", "read_remote_file", "read_pr_diff"}:
        return None
    payload = result.get("result", result)
    raw = payload.get("range") if isinstance(payload, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    # Redaction/retention can change line structure. Do not advertise a mapping
    # unless each retained line still corresponds to the executor's file slice.
    if truncated or raw.get("coordinates_unavailable") or raw.get("omitted_lines"):
        return None
    if tool == "read_pr_diff" and (
        result.get("truncated") or payload.get("truncated")
        or raw.get("returned_lines") != raw.get("lines")
    ):
        return None
    return {key: value for key, value in raw.items()
            if key in {"offset", "lines", "total_lines", "next_offset", "has_more", "truncated"}
            and (value is None or isinstance(value, (int, bool)))}


def _source_identity(arguments: Mapping[str, Any], source: str | None = None) -> str:
    if source is not None and str(source).strip():
        text = str(source).strip()
        return _normalized_url(text) if "://" in text else _normalized_path(text)
    for key in ("path", "file", "repository_path", "url", "endpoint"):
        value = arguments.get(key)
        if value is not None and str(value).strip():
            normalized = _normalize_value(value, key)
            return f"{key}:{normalized}"
    return ""


def _sanitize_source(source: str | None) -> tuple[str | None, bool]:
    if source is None:
        return None, False
    if "://" in str(source):
        return _sanitize_url(source)
    sanitized, redacted = _sanitize_value(str(source))
    return str(sanitized), redacted


def _bounded_content(content: str, max_content_bytes: int) -> tuple[str, bool, bool]:
    if max_content_bytes <= 0:
        raise ValueError("max_content_bytes must be positive")
    redacted_content = mask_secrets(content)
    bounded, truncated = mask_and_truncate(content, max_content_bytes)
    return bounded, redacted_content != content, truncated


_REPOSITORY_SOURCE_TOOLS = frozenset({
    "read_file", "read_pr_diff", "read_remote_file", "git_grep", "git_blame",
})


def _bounded_tool_content(
    tool: str, content: str, max_content_bytes: int,
) -> tuple[str, bool, bool, tuple[str, ...]]:
    if tool not in _REPOSITORY_SOURCE_TOOLS:
        bounded, redacted, truncated = _bounded_content(content, max_content_bytes)
        return bounded, redacted, truncated, (("controller-generic",) if redacted else ())
    if max_content_bytes <= 0:
        raise ValueError("max_content_bytes must be positive")
    masked, count = mask_source_secrets(content)
    raw = masked.encode("utf-8", errors="replace")
    clipped = len(raw) > max_content_bytes
    if clipped:
        masked = raw[:max_content_bytes].decode("utf-8", errors="replace") + "\n[truncated]"
    truncated = clipped or (bool(count) and len(masked.splitlines()) != len(content.splitlines()))
    return masked, bool(count), truncated, (("controller-source-value",) if count else ())


@dataclass(frozen=True)
class EvidenceProvenance:
    """Immutable source and policy context needed to judge evidence reuse."""

    head_sha: str | None = None
    policy_hash: str | None = None
    policy_rule_id: str | None = None
    source_classification: str | None = None
    original_url: str | None = None
    final_url: str | None = None
    retrieved_at: float | None = None
    max_age_hours: float | None = None


def _sanitize_provenance(
    provenance: EvidenceProvenance | None,
) -> tuple[EvidenceProvenance, bool]:
    provenance = provenance or EvidenceProvenance()
    if not isinstance(provenance, EvidenceProvenance):
        raise TypeError("provenance must be an EvidenceProvenance value")

    scalar_fields = ("head_sha", "policy_hash", "policy_rule_id", "source_classification")
    sanitized_scalars: dict[str, str | None] = {}
    redacted = False
    for field_name in scalar_fields:
        value = getattr(provenance, field_name)
        if value is None:
            sanitized_scalars[field_name] = None
            continue
        sanitized, did_redact = _sanitize_value(str(value), field_name)
        sanitized_scalars[field_name] = str(sanitized)
        redacted = redacted or did_redact

    urls: dict[str, str | None] = {}
    for field_name in ("original_url", "final_url"):
        value = getattr(provenance, field_name)
        if value is None:
            urls[field_name] = None
            continue
        sanitized, did_redact = _sanitize_url(value)
        urls[field_name] = sanitized
        redacted = redacted or did_redact

    return EvidenceProvenance(
        **sanitized_scalars,
        **urls,
        retrieved_at=provenance.retrieved_at,
        max_age_hours=provenance.max_age_hours,
    ), redacted


def _provenance_identity(provenance: EvidenceProvenance) -> dict[str, object]:
    """Return reuse-relevant provenance without volatile retrieval time."""
    return {
        "head_sha": provenance.head_sha,
        "policy_hash": provenance.policy_hash,
        "policy_rule_id": provenance.policy_rule_id,
        "source_classification": provenance.source_classification,
        "original_url": provenance.original_url,
        "final_url": provenance.final_url,
        "max_age_hours": provenance.max_age_hours,
    }


def canonical_evidence_key(
    tool: str,
    arguments: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    source: str | None = None,
    provenance: EvidenceProvenance | None = None,
    max_content_bytes: int = 64 * 1024,
) -> str:
    """Return a deterministic identity for a bounded, safely stored result."""
    content, _, truncated, _ = _bounded_tool_content(
        str(tool).strip(), _result_content(result), max_content_bytes,
    )
    sanitized_provenance, _ = _sanitize_provenance(provenance)
    sanitized_source, _ = _sanitize_source(source)
    identity = {
        "tool": str(tool).strip(),
        "arguments": _normalize_value(arguments),
        "source": _source_identity(arguments, sanitized_source),
        "status": _result_status(result),
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "provenance": _provenance_identity(sanitized_provenance),
    }
    if truncated or _result_truncated(result):
        identity["truncated"] = True
        if tool == "read_pr_diff":
            identity["range"] = _retained_file_range(tool, result, truncated=truncated)
    selection = _retained_selection(tool, result, content)
    if selection is not None:
        identity['selection'] = selection
    digest = hashlib.sha256(_canonical_json(identity).encode("utf-8")).hexdigest()
    return f"evidence:{digest}"


@dataclass(frozen=True)
class EvidenceRecord:
    """One retained tool result; only successful records support coverage."""

    id: str
    canonical_key: str
    category: str
    collector_session_id: str
    model_identity: str
    tool: str
    arguments: str
    source_identity: str
    source_path: str | None
    provenance: EvidenceProvenance
    status: str
    content: str
    content_hash: str
    mime_type: str | None
    truncated: bool
    redacted: bool
    imported_by: tuple[str, ...]
    redaction_types: tuple[str, ...] = ()
    supersedes: tuple[str, ...] = ()
    contradicts: tuple[str, ...] = ()
    selection: Mapping[str, Any] | None = None
    source_range: Mapping[str, Any] | None = None

    @property
    def is_usable_for_coverage(self) -> bool:
        return self.status in _SUCCESS_STATUSES

    @property
    def has_intact_excerpt(self) -> bool:
        """A complete local excerpt may establish a fact visible inside it.

        Keep truncated true for whole-source coverage and absence checks.
        """
        if not self.content.strip() or not self.is_usable_for_coverage:
            return False
        if not self.truncated:
            return True
        if self.tool == "inspect_dependency" and self.source_range:
            return self.source_range.get("has_more") is True
        if self.tool == "read_pr_diff" and self.source_range:
            page = self.source_range
            start = page.get("offset")
            count = page.get("lines")
            return (type(start) is int and start > 0 and type(count) is int
                    and count == len(self.content.splitlines())
                    and page.get("has_more") is True and page.get("truncated") is True
                    and page.get("next_offset") == start + count)
        if self.tool in {"web_fetch", "web_fetch_search_result"} and self.selection:
            selection = self.selection
            return (selection.get("download_truncated") is False
                    and selection.get("excerpted") is True and bool(selection.get("passages"))
                    and not selection.get("limitations") and selection.get("omitted_matches") == 0
                    and type(selection.get("matched_lines")) is int and selection["matched_lines"] > 0
                    and selection["matched_lines"] == selection.get("returned_matches"))
        return False


@dataclass(frozen=True)
class EvidenceCollection:
    """One actual executor invocation, even when its content is deduplicated."""

    id: str
    evidence_id: str
    session_id: str
    tool: str
    arguments: str


@dataclass(frozen=True)
class EvidenceAssociation:
    """Controller-derived typed coverage authority for one collection."""

    collection_id: str
    obligation_id: str
    categories: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceSnapshot:
    """A detached evidence view fixed at the beginning of a work wave."""

    records: tuple[EvidenceRecord, ...]
    collections: tuple[EvidenceCollection, ...] = ()
    associations: tuple[EvidenceAssociation, ...] = ()
    max_content_bytes: int = 64 * 1024
    added_lines: Mapping[str, frozenset[int]] | None = None

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(record.id for record in self.records)

    def get(self, evidence_id: str) -> EvidenceRecord | None:
        return next((record for record in self.records if record.id == evidence_id), None)

    def get_by_path(self, path: str) -> tuple[EvidenceRecord, ...]:
        normalized = _normalized_path(path)
        return tuple(record for record in self.records if record.source_path == normalized)

    def collections_for(
        self, evidence_id: str, *, session_id: str | None = None,
    ) -> tuple[EvidenceCollection, ...]:
        return tuple(
            item for item in self.collections
            if item.evidence_id == evidence_id
            and (session_id is None or item.session_id == session_id)
        )

    def associations_for(
        self, evidence_id: str, obligation_id: str,
    ) -> tuple[tuple[EvidenceCollection, EvidenceAssociation], ...]:
        collections = {
            item.id: item for item in self.collections
            if item.evidence_id == evidence_id
        }
        return tuple(
            (collections[item.collection_id], item)
            for item in self.associations
            if item.obligation_id == obligation_id
            and item.collection_id in collections
        )


class EvidenceStore:
    """Mutable canonical store which creates immutable snapshots on demand."""

    def __init__(self, *, max_content_bytes: int = 64 * 1024,
                 added_lines: Mapping[str, frozenset[int]] | None = None) -> None:
        self.added_lines = MappingProxyType(dict(added_lines)) if added_lines is not None else None
        if max_content_bytes <= 0:
            raise ValueError("max_content_bytes must be positive")
        self._max_content_bytes = max_content_bytes
        self._records: dict[str, EvidenceRecord] = {}
        self._collections: dict[str, EvidenceCollection] = {}
        self._associations: dict[tuple[str, str], EvidenceAssociation] = {}
        self._collection_attempts: dict[str, int] = {}
        self._successful_canonical: dict[str, str] = {}
        self._failed_attempts = 0
        self._refreshes = 0

    @classmethod
    def from_snapshot(
        cls,
        snapshot: EvidenceSnapshot,
        *,
        max_content_bytes: int | None = None,
    ) -> "EvidenceStore":
        """Create an isolated mutable store seeded from one immutable snapshot."""
        if not isinstance(snapshot, EvidenceSnapshot):
            raise TypeError("snapshot must be an EvidenceSnapshot")
        store = cls(added_lines=snapshot.added_lines, max_content_bytes=(
            snapshot.max_content_bytes if max_content_bytes is None else max_content_bytes
        ))
        for record in snapshot.records:
            if record.id in store._records:
                raise ValueError(f"duplicate evidence id in snapshot: {record.id}")
            store._records[record.id] = record
            if record.is_usable_for_coverage:
                store._successful_canonical[record.canonical_key] = record.id
        for collection in snapshot.collections:
            if collection.id in store._collections:
                raise ValueError(
                    f"duplicate evidence collection id in snapshot: {collection.id}"
                )
            if collection.evidence_id not in store._records:
                raise ValueError("evidence collection references unknown record")
            store._collections[collection.id] = collection
            identity = _canonical_json({
                "session_id": collection.session_id,
                "tool": collection.tool,
                "arguments": json.loads(collection.arguments),
            })
            try:
                ordinal = int(collection.id.rsplit(":", 1)[1])
            except (ValueError, IndexError):
                ordinal = 1
            store._collection_attempts[identity] = max(
                store._collection_attempts.get(identity, 0), ordinal,
            )
        for association in snapshot.associations:
            if association.collection_id not in store._collections:
                raise ValueError("evidence association references unknown collection")
            key = (association.collection_id, association.obligation_id)
            if key in store._associations:
                raise ValueError("duplicate evidence association in snapshot")
            store._associations[key] = association
        store._failed_attempts = sum(
            1 for record in snapshot.records if not record.is_usable_for_coverage
        )
        store._refreshes = sum(":refresh:" in record.id for record in snapshot.records)
        return store

    def merge_completed_snapshot(self, snapshot: EvidenceSnapshot) -> tuple[str, ...]:
        """Merge a completed worker snapshot in stable ID order on its owner thread."""
        if not isinstance(snapshot, EvidenceSnapshot):
            raise TypeError("snapshot must be an EvidenceSnapshot")
        changed: list[str] = []
        evidence_id_map: dict[str, str] = {}
        for record in sorted(snapshot.records, key=lambda item: item.id):
            existing = self._records.get(record.id)
            if existing is not None:
                if (
                    existing.canonical_key != record.canonical_key
                    or existing.content_hash != record.content_hash
                    or existing.status != record.status
                ):
                    raise ValueError(f"conflicting evidence id during merge: {record.id}")
                imported_by = tuple(sorted(set(existing.imported_by).union(record.imported_by)))
                if imported_by != existing.imported_by:
                    self._records[record.id] = replace(existing, imported_by=imported_by)
                    changed.append(record.id)
                evidence_id_map[record.id] = existing.id
                continue
            canonical_existing_id = self._successful_canonical.get(record.canonical_key)
            if record.is_usable_for_coverage and canonical_existing_id is not None:
                canonical_existing = self._records[canonical_existing_id]
                imported_by = tuple(sorted(
                    set(canonical_existing.imported_by).union(record.imported_by)
                ))
                self._records[canonical_existing_id] = replace(
                    canonical_existing, imported_by=imported_by,
                )
                changed.append(canonical_existing_id)
                evidence_id_map[record.id] = canonical_existing_id
                continue
            self._records[record.id] = record
            if record.is_usable_for_coverage:
                self._successful_canonical[record.canonical_key] = record.id
            changed.append(record.id)
            evidence_id_map[record.id] = record.id
        for collection in sorted(snapshot.collections, key=lambda item: item.id):
            mapped = replace(
                collection,
                evidence_id=evidence_id_map.get(
                    collection.evidence_id, collection.evidence_id,
                ),
            )
            existing = self._collections.get(mapped.id)
            if existing is not None and existing != mapped:
                raise ValueError(
                    f"conflicting evidence collection id during merge: {mapped.id}"
                )
            self._collections[mapped.id] = mapped
        for association in sorted(
            snapshot.associations,
            key=lambda item: (item.collection_id, item.obligation_id),
        ):
            key = (association.collection_id, association.obligation_id)
            existing = self._associations.get(key)
            if existing is not None and existing != association:
                raise ValueError("conflicting evidence association during merge")
            self._associations[key] = association
        return tuple(sorted(set(changed)))

    def add_tool_result(
        self,
        *,
        session_id: str,
        tool: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        category: str = "tool-result",
        model_identity: str = "",
        source: str | None = None,
        mime_type: str | None = None,
        provenance: EvidenceProvenance | None = None,
        supersedes: tuple[str, ...] | list[str] = (),
        contradicts: tuple[str, ...] | list[str] = (),
        now: float | None = None,
    ) -> EvidenceRecord:
        record, _collection = self.add_tool_result_with_collection(
            session_id=session_id,
            tool=tool,
            arguments=arguments,
            result=result,
            category=category,
            model_identity=model_identity,
            source=source,
            mime_type=mime_type,
            provenance=provenance,
            supersedes=supersedes,
            contradicts=contradicts,
            now=now,
        )
        return record

    def add_tool_result_with_collection(
        self,
        *,
        session_id: str,
        tool: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        category: str = "tool-result",
        model_identity: str = "",
        source: str | None = None,
        mime_type: str | None = None,
        provenance: EvidenceProvenance | None = None,
        supersedes: tuple[str, ...] | list[str] = (),
        contradicts: tuple[str, ...] | list[str] = (),
        now: float | None = None,
    ) -> tuple[EvidenceRecord, EvidenceCollection]:
        # Effective routing is controller-owned outer metadata, never fields
        # from an untrusted API/document payload.
        if (tool in {"web_fetch", "web_fetch_search_result"}
                and result.get("effective_tool") in {"gh_api", "read_remote_file"}
                and isinstance(result.get("effective_arguments"), Mapping)):
            tool = result["effective_tool"]
            arguments = result["effective_arguments"]
        payload = result.get("result")
        if (tool in {"web_fetch", "web_fetch_search_result"}
                and isinstance(payload, Mapping)
                and payload.get("kind") == "external_evidence"
                and isinstance(payload.get("provenance"), Mapping)):
            # SecureFetcher produces this envelope; it is not document content.
            provenance = EvidenceProvenance(**{
                field.name: payload["provenance"].get(field.name)
                for field in fields(EvidenceProvenance)
            })
            source = provenance.final_url
            mime_type = payload.get("mime_type")
            category = "external-source"
        if tool == "read_remote_file" and isinstance(payload, Mapping):
            resolved = payload.get("resolved_sha")
            if isinstance(resolved, str) and re.fullmatch(r"[0-9a-fA-F]{40,64}", resolved):
                arguments = {**arguments, "ref": resolved}
        record = self._add_record(
            session_id=session_id,
            tool=tool,
            arguments=arguments,
            result=result,
            category=category,
            model_identity=model_identity,
            source=source,
            mime_type=mime_type,
            provenance=provenance,
            supersedes=supersedes,
            contradicts=contradicts,
            now=now,
        )
        collection = self._record_collection(
            record, session_id=session_id, tool=tool, arguments=arguments,
        )
        return record, collection

    def add(self, **kwargs: Any) -> EvidenceRecord:
        """Compatibility entry point; every call is an actual collection."""
        return self.add_tool_result(**kwargs)

    def _add_record(
        self,
        *,
        session_id: str,
        tool: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        category: str = "tool-result",
        model_identity: str = "",
        source: str | None = None,
        mime_type: str | None = None,
        provenance: EvidenceProvenance | None = None,
        supersedes: tuple[str, ...] | list[str] = (),
        contradicts: tuple[str, ...] | list[str] = (),
        now: float | None = None,
    ) -> EvidenceRecord:
        """Store a result, reusing only prior successful canonical evidence."""
        session_id = str(session_id).strip()
        if not session_id:
            raise ValueError("session_id must be non-empty")
        if not isinstance(arguments, Mapping) or not isinstance(result, Mapping):
            raise TypeError("arguments and result must be mappings")

        status = _result_status(result)
        sanitized_arguments, arguments_redacted = _sanitize_value(arguments)
        sanitized_provenance, provenance_redacted = _sanitize_provenance(provenance)
        sanitized_source, source_redacted = _sanitize_source(source)
        canonical_supersedes = self._canonical_relationship_ids(supersedes)
        canonical_contradicts = self._canonical_relationship_ids(contradicts)
        content, redacted, truncated, redaction_types = _bounded_tool_content(
            str(tool).strip(), _result_content(result), self._max_content_bytes,
        )
        canonical_key = canonical_evidence_key(
            tool, sanitized_arguments, result, source=sanitized_source, provenance=sanitized_provenance,
            max_content_bytes=self._max_content_bytes,
        )
        if status in _SUCCESS_STATUSES and canonical_key in self._successful_canonical:
            evidence_id = self._successful_canonical[canonical_key]
            existing = self._records[evidence_id]
            current_time = time.time() if now is None else float(now)
            if self._is_fresh(existing, current_time):
                imported_by = tuple(sorted(set(existing.imported_by) | {session_id}))
                updated = replace(existing, imported_by=imported_by)
                self._records[evidence_id] = updated
                return updated

        source_identity = _source_identity(sanitized_arguments, sanitized_source)
        source_path = None
        raw_path = sanitized_arguments.get(
            "path", sanitized_arguments.get("file", sanitized_arguments.get("repository_path"))
        )
        if raw_path is not None:
            source_path = _normalized_path(raw_path)
            if str(tool).strip() == "read_remote_file":
                repository = _normalized_path(
                    sanitized_arguments.get("repository", "")
                )
                revision = str(sanitized_arguments.get("ref", "")).strip()
                source_path = f"@remote/{repository}@{revision}/{source_path}"
        evidence_id = canonical_key
        if status not in _SUCCESS_STATUSES:
            self._failed_attempts += 1
            evidence_id = f"{canonical_key}:attempt:{self._failed_attempts}"
        elif canonical_key in self._successful_canonical:
            self._refreshes += 1
            evidence_id = f"{canonical_key}:refresh:{self._refreshes}"
        record = EvidenceRecord(
            id=evidence_id,
            canonical_key=canonical_key,
            category=str(category).strip() or "tool-result",
            collector_session_id=session_id,
            model_identity=str(model_identity).strip(),
            tool=str(tool).strip(),
            arguments=_canonical_json(sanitized_arguments),
            source_identity=source_identity,
            source_path=source_path,
            provenance=sanitized_provenance,
            status=status,
            content=content,
            content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            mime_type=str(mime_type).strip() if mime_type else None,
            truncated=truncated or _result_truncated(result),
            redacted=redacted or arguments_redacted or provenance_redacted or source_redacted,
            imported_by=(session_id,),
            redaction_types=redaction_types,
            supersedes=canonical_supersedes,
            contradicts=canonical_contradicts,
            selection=_retained_selection(tool, result, content),
            source_range=_retained_file_range(tool, result, truncated=truncated),
        )
        self._records[record.id] = record
        if record.is_usable_for_coverage:
            self._successful_canonical[canonical_key] = record.id
        return record

    def _record_collection(
        self,
        record: EvidenceRecord,
        *,
        session_id: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> EvidenceCollection:
        identity = _canonical_json({
            "session_id": session_id,
            "tool": tool,
            "arguments": arguments,
        })
        ordinal = self._collection_attempts.get(identity, 0) + 1
        self._collection_attempts[identity] = ordinal
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        collection = EvidenceCollection(
            id=f"collection:{digest}:{ordinal}",
            evidence_id=record.id,
            session_id=str(session_id).strip(),
            tool=str(tool).strip(),
            arguments=_canonical_json(arguments),
        )
        self._collections[collection.id] = collection
        return collection

    def associate_collection(
        self,
        collection_id: str,
        *,
        obligation_id: str,
        categories: tuple[str, ...] | list[str],
    ) -> EvidenceAssociation:
        collection = self._collections.get(str(collection_id))
        if collection is None:
            raise ValueError("evidence association references unknown collection")
        record = self._records[collection.evidence_id]
        if not record.is_usable_for_coverage:
            raise ValueError("failed evidence collection cannot satisfy coverage")
        normalized = tuple(sorted({
            str(item).strip().lower() for item in categories
            if str(item).strip()
        }))
        if not str(obligation_id).strip() or not normalized:
            raise ValueError(
                "evidence association requires an obligation and categories"
            )
        key = (collection.id, str(obligation_id))
        association = EvidenceAssociation(
            collection_id=collection.id,
            obligation_id=str(obligation_id),
            categories=normalized,
        )
        self._associations[key] = association
        return association

    @staticmethod
    def _is_fresh(record: EvidenceRecord, now: float) -> bool:
        provenance = record.provenance
        if provenance.max_age_hours is None:
            return True
        if provenance.retrieved_at is None:
            return False
        return now < provenance.retrieved_at + provenance.max_age_hours * 3600

    def _canonical_relationship_ids(self, evidence_ids: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        if isinstance(evidence_ids, str):
            raise ValueError("evidence relationships must be a sequence of known record IDs")
        canonical_ids: list[str] = []
        for evidence_id in evidence_ids:
            if not isinstance(evidence_id, str) or not evidence_id.strip():
                raise ValueError("evidence relationships must be non-empty known record IDs")
            record = self._records.get(evidence_id)
            if record is None:
                raise ValueError("evidence relationship must reference a known record")
            canonical_ids.append(record.id)
        return tuple(canonical_ids)

    def import_into_session(
        self, session_id: str, evidence_id: str, *, now: float | None = None,
    ) -> EvidenceRecord:
        """Record evidence reuse while retaining the original collector."""
        session_id = str(session_id).strip()
        if not session_id:
            raise ValueError("session_id must be non-empty")
        record = self._records[evidence_id]
        current_time = time.time() if now is None else float(now)
        if not self._is_fresh(record, current_time):
            raise ValueError("evidence is not reusable because it is stale or lacks a retrieval timestamp")
        imported_by = tuple(sorted(set(record.imported_by) | {session_id}))
        updated = replace(record, imported_by=imported_by)
        self._records[evidence_id] = updated
        return updated

    def lookup_canonical(
        self, canonical_key: str, *, now: float | None = None,
    ) -> EvidenceRecord | None:
        """Find reusable successful evidence by canonical key or evidence ID."""
        evidence_id = self._successful_canonical.get(canonical_key, canonical_key)
        record = self._records.get(evidence_id)
        current_time = time.time() if now is None else float(now)
        if not record or not record.is_usable_for_coverage or not self._is_fresh(record, current_time):
            return None
        return record

    def snapshot(self) -> EvidenceSnapshot:
        """Freeze the store's current records for a later wave's stable view."""
        return EvidenceSnapshot(
            tuple(self._records[key] for key in sorted(self._records)),
            tuple(
                self._collections[key] for key in sorted(self._collections)
            ),
            tuple(
                self._associations[key]
                for key in sorted(self._associations)
            ),
            max_content_bytes=self._max_content_bytes,
            added_lines=self.added_lines,
        )
