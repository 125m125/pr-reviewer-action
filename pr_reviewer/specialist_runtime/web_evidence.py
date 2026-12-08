"""Allowlisted web discovery and approved external evidence collection.

Search results are discovery hints.  They become evidence only after the URL
passes :class:`SourcePolicy` and is retrieved by the secure fetch boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from html.parser import HTMLParser
import http.client
import ipaddress
import inspect
import json
import math
from pathlib import Path
import queue
import re
import socket
import ssl
import sys
import threading
import uuid
import time
from typing import Callable, Iterable, Mapping, Protocol, Sequence
from urllib.parse import parse_qsl, urlencode, unquote, urljoin, urlsplit, urlunsplit

from .evidence import EvidenceProvenance, EvidenceStore
from .policy import ReviewPolicy, SourceRule
from .web_passages import normalize_document, select_passages, validate_search_terms

_SCRIPTS_DIR = str(Path(__file__).parents[2] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from redact import mask_and_truncate, mask_secrets


DEFAULT_SEARCH_SCAN_LIMIT = 25
DEFAULT_MAX_SEARCH_RESULTS = 5
MAX_SEARCH_QUERY_CHARS = 500


class SourceDenied(ValueError):
    """A URL or query was rejected at the external-source trust boundary."""


@dataclass(frozen=True)
class SourceDecision:
    approved: bool
    host: str
    path: str
    classification: str | None = None
    rule_id: str | None = None
    max_age_hours: int | None = None
    reason: str | None = None
    canonical_url: str | None = None


@dataclass(frozen=True)
class SearchCandidate:
    title: str | None
    url: str
    snippet: str | None = None
    host: str = ""
    path: str = ""
    classification: str | None = None
    denial_reason: str | None = None
    result_id: str | None = None
    source_details: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SearchRetrievalTarget:
    url: str
    route: str = "web"
    arguments: tuple[tuple[str, object], ...] = ()
    opaque: bool = False


def github_search_target(url: str) -> SearchRetrievalTarget | None:
    """Parse only supported public GitHub resources; never perform discovery I/O."""
    parsed = urlsplit(url)
    if parsed.hostname not in {"github.com", "api.github.com", "raw.githubusercontent.com"}:
        return None
    if parsed.scheme != "https" or parsed.netloc != parsed.hostname:
        raise SourceDenied("GitHub URLs require credential-free HTTPS without a custom port")
    if "%" in unquote(parsed.path):
        raise SourceDenied("nested GitHub URL path encoding is unsupported")
    safe_path, path_error = _safe_path(parsed.path)
    if path_error:
        raise SourceDenied(path_error)
    segments = safe_path.strip("/").split("/")
    if any(not p or unquote(p) in {".", ".."} or re.search(r"[\\\x00-\x20]", unquote(p)) for p in segments):
        raise SourceDenied("unsupported GitHub path")
    api = parsed.hostname == "api.github.com"
    if api:
        if segments[0] != "repos":
            raise SourceDenied("unsupported GitHub API resource")
        segments = segments[1:]
    if len(segments) < 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in segments[:2]):
        raise SourceDenied("unsupported GitHub repository identity")
    repo = "/".join(segments[:2])
    rest = segments[2:]
    endpoint = f"repos/{repo}"
    file_args = None
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if api and rest[:1] == ["contents"]:
        if len(rest) < 2 or len(query) != 1 or query[0][0] != "ref" or not query[0][1]:
            raise SourceDenied("GitHub file URL requires an explicit ref; use read_remote_file with separate repository, ref and path fields")
        file_args = {"repository": repo, "ref": query[0][1], "path": unquote("/".join(rest[1:]))}
        query = []
    elif parsed.hostname == "raw.githubusercontent.com" or (not api and rest[:1] == ["blob"]):
        tail = rest if parsed.hostname == "raw.githubusercontent.com" else rest[1:]
        if len(tail) < 2:
            raise SourceDenied("unsupported GitHub file URL")
        # A symbolic ref/path boundary in a web URL can be ambiguous. Use the
        # direct reader's separate ref/path fields (or contents?ref=) instead.
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", tail[0]):
            raise SourceDenied("ambiguous symbolic ref/path; use read_remote_file with separate repository, ref and path fields (branch names may contain '/')")
        file_args = {"repository": repo, "ref": tail[0], "path": unquote("/".join(tail[1:]))}
    elif not rest:
        pass
    elif len(rest) == 2 and rest[0] in {"issues", "pulls" if api else "pull"} and rest[1].isdigit():
        kind = "pulls" if rest[0] in {"pull", "pulls"} else "issues"
        endpoint += f"/{kind}/{rest[1]}"
    elif len(rest) == 2 and rest[0] == ("commits" if api else "commit") and re.fullmatch(r"[0-9a-fA-F]{40,64}", rest[1]):
        endpoint += f"/commits/{rest[1]}"
    elif len(rest) == 3 and rest[:2] == ["releases", "tags" if api else "tag"]:
        endpoint += "/releases/tags/" + rest[2]
    elif rest == ["releases"]:
        endpoint += "/releases"
    elif api and len(rest) == 3 and rest[:2] in (["issues", "comments"], ["pulls", "comments"]) and rest[2].isdigit():
        endpoint += "/" + "/".join(rest)
    else:
        raise SourceDenied("unsupported GitHub resource")
    if query:
        raise SourceDenied("unsupported GitHub query parameters")
    # Repository permission is not permission to expose credential-like URL
    # payloads. Only a commit-position SHA gets the public revision exemption.
    visible_parts = list(segments)
    if file_args is not None:
        visible_parts = [repo, file_args["path"]]
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", file_args["ref"]):
            visible_parts.append(file_args["ref"])
    elif len(rest) == 2 and rest[0] in {"commit", "commits"}:
        visible_parts = [repo]
    if any(mask_secrets(value) != value or _looks_high_entropy_url_token(value)
           for value in visible_parts):
        raise SourceDenied("unsafe credential-like GitHub URL payload")
    if file_args is not None:
        if parsed.fragment:
            match = re.fullmatch(r"L([1-9]\d*)(?:-L([1-9]\d*))?", parsed.fragment)
            if not match:
                raise SourceDenied("unsupported GitHub file anchor")
            start, end = int(match[1]), int(match[2] or match[1])
            if end < start or end - start >= 400:
                raise SourceDenied("unsupported GitHub line range")
            file_args.update(offset=start, limit=end - start + 1, include_line_numbers=True)
        return SearchRetrievalTarget(url, "github_file", tuple(file_args.items()))
    if parsed.fragment:
        anchor = re.fullmatch(r"(issuecomment-|discussion_r)(\d+)", parsed.fragment)
        if not anchor or not (len(rest) == 2 and rest[0] in {"issues", "pull", "pulls"}):
            raise SourceDenied("unsupported GitHub metadata anchor")
        endpoint = f"repos/{repo}/{'issues' if anchor[1] == 'issuecomment-' else 'pulls'}/comments/{anchor[2]}"
    return SearchRetrievalTarget(url, "github_metadata", (("endpoint", endpoint),))


def authorize_search_target(target, allowed_repos, current_repo):
    from pr_reviewer.platform import _validate_endpoint, resolve_platform
    from pr_reviewer.tool_executors import _remote_repo_allowed, _remote_path, _valid_remote_ref
    if resolve_platform() != "github":
        raise SourceDenied("public GitHub retrieval is unsupported on the configured platform")
    args = dict(target.arguments)
    if target.route == "github_file":
        allowed, error = _remote_repo_allowed(args["repository"], allowed_repos, current_repo)
        if not allowed:
            raise SourceDenied(error)
        _, error = _remote_path(args["path"])
        if not error and not _valid_remote_ref(args["ref"]):
            error = "Remote file ref must be a valid branch, tag or commit object ID"
    else:
        error = _validate_endpoint(args["endpoint"], allowed_repos, current_repo).get("error")
    if error:
        raise SourceDenied(error)


class SearchResultRegistry:
    """Session-local controller-owned retrieval targets; IDs confer no permission."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._namespace = uuid.uuid4().hex[:12]
        self._urls: dict[str, str] = {}
        self._ids: dict[str, str] = {}
        self._targets: dict[str, SearchRetrievalTarget] = {}
        self._resolved_refs: dict[tuple[str, str, str], str] = {}

    def resolve_ref(self, key, lookup):
        with self._lock:
            if key not in self._resolved_refs:
                self._resolved_refs[key] = lookup()
            return self._resolved_refs[key]

    def register(self, url: str, target: SearchRetrievalTarget | None = None) -> str:
        canonical = str(url).strip()
        with self._lock:
            result_id = self._ids.get(canonical)
            if result_id is None:
                result_id = f"search-result-{self._namespace}-{len(self._urls) + 1}"
                self._urls[result_id] = canonical
                self._ids[canonical] = result_id
            self._targets[result_id] = target or SearchRetrievalTarget(canonical)
            return result_id

    def resolve_target(self, result_id: str) -> SearchRetrievalTarget:
        self.resolve(result_id)
        with self._lock:
            return self._targets[str(result_id).strip()]

    def find(self, url: str) -> str | None:
        with self._lock:
            return self._ids.get(str(url).strip())

    def resolve(self, result_id: str) -> str:
        key = str(result_id or "").strip()
        with self._lock:
            url = self._urls.get(key)
        if url is None:
            raise SourceDenied("unknown search result ID for this session")
        return url


@dataclass(frozen=True)
class SearchResponse(Sequence[SearchCandidate]):
    """Per-request diagnostics, never mutable state on a shared provider."""

    candidates: tuple[SearchCandidate, ...]
    engine_warnings: tuple[tuple[str, str], ...] = ()

    def __len__(self):
        return len(self.candidates)

    def __getitem__(self, index):
        return self.candidates[index]


def _engine_warnings(items) -> tuple[tuple[str, str], ...]:
    warnings = []
    for item in items if isinstance(items, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        engine, message = item
        if not isinstance(engine, str) or not re.fullmatch(r"[a-zA-Z0-9_. -]{1,64}", engine):
            engine = "unknown"
        message = str(message).lower()
        reason = ("captcha" if "captcha" in message else
                  "rate_limited" if "too many requests" in message or "rate_limited" in message else
                  "timeout" if "timeout" in message else "unavailable")
        warning = (engine, reason)
        if warning not in warnings:
            warnings.append(warning)
        if len(warnings) == 10:
            break
    return tuple(warnings)


def search_warning_summary(records) -> list[dict[str, str]]:
    """Bounded, deduplicated provider health for the action summary only."""
    warnings: set[tuple[str, str]] = set()
    for record in records:
        if record.tool != "web_search":
            continue
        try:
            payload = json.loads(record.content)
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("kind") != "search_discovery":
            continue
        items = payload.get("engine_warnings", [])
        if isinstance(items, list):
            warnings.update(_engine_warnings([
                (item.get("engine"), item.get("reason"))
                for item in items if isinstance(item, dict)
            ]))
    return [{"engine": engine, "reason": reason} for engine, reason in sorted(warnings)[:10]]


class SearchProvider(Protocol):
    """A fixed-endpoint discovery provider."""

    def search(self, query: str, *, limit: int) -> Sequence[SearchCandidate]: ...


class SearxngSearchProvider:
    """SearXNG JSON client whose endpoint is fixed by the operator."""

    def __init__(
        self,
        endpoint: str,
        *,
        request_timeout: float = 20,
        transport: HttpTransport | None = None,
        resolver: Callable[[str, int], Sequence[str]] | None = None,
        max_response_bytes: int = 1024 * 1024,
        max_redirects: int = 3,
        monotonic: Callable[[], float] = time.monotonic,
        blocking_guard: _BoundedBlockingCallGuard | None = None,
        allow_private_search_url: bool = False,
    ) -> None:
        canonical, host = _canonical_search_endpoint(
            endpoint, allow_private_search_url=allow_private_search_url,
        )
        if request_timeout <= 0 or max_response_bytes <= 0 or max_redirects < 0:
            raise ValueError("search provider limits must be positive")
        self.endpoint = canonical
        self.host = host
        self.request_timeout = request_timeout
        self.blocking_guard = blocking_guard or _BLOCKING_CALL_GUARD
        self.transport = transport or StdlibHttpTransport(
            monotonic=monotonic, blocking_guard=self.blocking_guard,
        )
        self.resolver = resolver or _default_resolver
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects
        self.monotonic = monotonic
        self.allow_private_search_url = allow_private_search_url

    @classmethod
    def is_valid_endpoint(
        cls, endpoint: str, *, allow_private_search_url: bool = False,
    ) -> bool:
        try:
            _canonical_search_endpoint(
                endpoint, allow_private_search_url=allow_private_search_url,
            )
        except (SourceDenied, ValueError):
            return False
        return True

    def search(self, query: str, *, limit: int) -> Sequence[SearchCandidate]:
        if limit <= 0:
            return ()
        parsed = urlsplit(self.endpoint)
        query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query_pairs.extend((("q", query), ("format", "json")))
        current_url = urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path or "/",
            urlencode(query_pairs), "",
        ))
        deadline = self.monotonic() + self.request_timeout
        response: HttpResponse | None = None
        for redirect_count in range(self.max_redirects + 1):
            canonical, host = _canonical_search_endpoint(
                current_url,
                required_host=self.host,
                allow_private_search_url=self.allow_private_search_url,
            )
            parsed_canonical = urlsplit(canonical)
            port = parsed_canonical.port or (
                443 if parsed_canonical.scheme == "https" else 80
            )
            addresses = _public_addresses(
                host, port, self.resolver, deadline, self.monotonic,
                self.blocking_guard,
                allow_private=self.allow_private_search_url,
            )
            remaining = _remaining(deadline, self.monotonic)
            response = self.transport.request(HttpRequest(
                url=canonical,
                resolved_ip=addresses[0],
                timeout=remaining,
                max_bytes=self.max_response_bytes,
                deadline=deadline,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": "ai-pr-reviewer/search-discovery",
                },
            ))
            _remaining(deadline, self.monotonic)
            if response.status not in _REDIRECT_STATUSES:
                break
            location = _header(response.headers, "location").strip()
            if not location or redirect_count >= self.max_redirects:
                raise SourceDenied("search redirect limit exceeded or omitted Location")
            target = urljoin(canonical, location)
            try:
                current_url, _ = _canonical_search_endpoint(target, required_host=self.host)
            except SourceDenied as exc:
                raise SourceDenied(f"search redirect denied: {exc}") from exc
        if response is None or not 200 <= response.status < 300:
            raise SourceDenied("search provider returned a non-success response")
        if _mime_type(response.headers) != "application/json":
            raise SourceDenied("search provider response MIME type is not JSON")
        if _header(response.headers, "content-encoding").strip().lower() not in {"", "identity"}:
            raise SourceDenied("compressed search responses are not accepted")
        raw = response.body
        if len(raw) > self.max_response_bytes:
            raise SourceDenied("search provider response exceeded maximum size")
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        _remaining(deadline, self.monotonic)
        if not isinstance(payload, dict):
            raise SourceDenied("search provider returned invalid JSON")
        candidates = []
        for item in payload.get("results") or []:
            if len(candidates) >= limit:
                break
            if not isinstance(item, dict):
                continue
            candidates.append(SearchCandidate(
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                snippet=str(item.get("content") or ""),
            ))
        return SearchResponse(tuple(candidates), _engine_warnings(payload.get("unresponsive_engines")))


@dataclass(frozen=True)
class HttpRequest:
    url: str
    resolved_ip: str
    timeout: float
    max_bytes: int
    headers: Mapping[str, str]
    deadline: float | None = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes
    incomplete: bool = False


class HttpTransport(Protocol):
    def request(self, request: HttpRequest) -> HttpResponse: ...


@dataclass(frozen=True)
class FetchedEvidence:
    content: str
    content_hash: str
    mime_type: str
    truncated: bool
    provenance: EvidenceProvenance
    evidence_id: str | None = None
    selection: Mapping[str, object] | None = None
    navigation: tuple[dict, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": "external_evidence",
            "evidence_id": self.evidence_id,
            "content": self.content,
            "content_hash": self.content_hash,
            "mime_type": self.mime_type,
            "truncated": self.truncated,
            "provenance": {
                "original_url": self.provenance.original_url,
                "final_url": self.provenance.final_url,
                "retrieved_at": self.provenance.retrieved_at,
                "policy_hash": self.provenance.policy_hash,
                "policy_rule_id": self.provenance.policy_rule_id,
                "source_classification": self.provenance.source_classification,
                "max_age_hours": self.provenance.max_age_hours,
                "content_hash": self.content_hash,
                "mime_type": self.mime_type,
                "truncated": self.truncated,
            },
            "evidentiary": True,
            **({"selection": dict(self.selection), "navigation": list(self.navigation)}
               if self.selection is not None else {}),
        }

    def to_tool_result(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class SearchDiscovery:
    redacted_query: str
    approved: tuple[SearchCandidate, ...]
    unapproved: tuple[SearchCandidate, ...]
    suppressed_result_count: int = 0
    engine_warnings: tuple[tuple[str, str], ...] = ()
    requested_result_count: int = DEFAULT_MAX_SEARCH_RESULTS

    def as_dict(self) -> dict[str, object]:
        def approved(candidate: SearchCandidate) -> dict[str, object]:
            result = {
                "title": candidate.title,
                "host": candidate.host,
                "path": candidate.path,
                "snippet": candidate.snippet,
                "classification": candidate.classification,
                "fetch_allowed": True,
                "fetch_method": "result_id",
            }
            if candidate.result_id:
                result["result_id"] = candidate.result_id
            if candidate.url:
                result["url"] = candidate.url
            result.update(dict(candidate.source_details))
            return result

        def unapproved(candidate: SearchCandidate) -> dict[str, object]:
            # Deliberately omit the provider snippet and title: neither came
            # from a source approved to put content in the model context.
            return {
                "url": candidate.url,
                "host": candidate.host,
                "path": candidate.path,
                "denial_reason": candidate.denial_reason,
                "fetch_allowed": False,
                "fetch_method": "result_id" if candidate.result_id else "unavailable",
                **({"result_id": candidate.result_id} if candidate.result_id else {}),
            }

        count = len(self.approved) + len(self.unapproved)
        degraded = bool(self.engine_warnings) and count < self.requested_result_count
        limitation = (
            "Search coverage is reduced because some engines were unavailable. "
            "Use relevant results; missing results do not establish absence."
            if count else
            "Search returned no results while some engines were unavailable. "
            "This does not establish absence. Prefer known documentation URLs or "
            "authorized repository sources; avoid repeated similar searches."
        )
        return {
            "kind": "search_discovery",
            "query": self.redacted_query,
            "approved": [approved(item) for item in self.approved],
            "unapproved": [unapproved(item) for item in self.unapproved],
            "suppressed_result_count": self.suppressed_result_count,
            "search_status": (
                ("partial" if count else "inconclusive") if degraded else
                ("ok" if count else "empty")
            ),
            "engine_warnings": [
                {"engine": engine, "reason": reason} for engine, reason in self.engine_warnings
            ],
            **({"search_limitation": limitation} if degraded else {}),
            "evidentiary": False,
        }

    def to_tool_result(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class SourceAccessRequest:
    host: str
    candidate_url: str
    obligation_id: str
    purpose: str
    authority_reason: str = ""
    model_purpose: str = ""
    authorized_alternatives: tuple[Mapping[str, object], ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": "source_access_request",
            "host": self.host,
            "candidate_url": self.candidate_url,
            "obligation_id": self.obligation_id,
            "purpose": self.purpose,
            "authority_reason": self.authority_reason,
            "model_purpose": self.model_purpose,
            **({"authorized_alternatives": list(self.authorized_alternatives)}
               if self.authorized_alternatives else {}),
        }


@dataclass(frozen=True)
class RepositoryAccessRequest:
    repository: str
    endpoint: str
    obligation_id: str
    purpose: str
    authority_reason: str
    revision: str | None = None
    model_purpose: str = ""

    def as_dict(self) -> dict[str, str | None]:
        return {
            "kind": "repository_access_request",
            "repository": self.repository,
            "endpoint": self.endpoint,
            "revision": self.revision,
            "obligation_id": self.obligation_id,
            "purpose": self.purpose,
            "model_purpose": self.model_purpose,
            "authority_reason": self.authority_reason,
        }


def access_request_identity(
    request: SourceAccessRequest | RepositoryAccessRequest,
) -> tuple[str, ...]:
    """Return the authorization-neutral identity used for deduplication."""
    if isinstance(request, RepositoryAccessRequest):
        return (
            "repository", request.obligation_id, request.repository,
            request.endpoint, request.purpose,
        )
    return (
        "source", request.obligation_id, request.host,
        request.candidate_url, request.purpose,
    )


class SourcePolicy:
    """Classify URLs against immutable current-head source rules."""

    def __init__(
        self, rules: Iterable[SourceRule], *, policy_hash: str | None = None,
    ) -> None:
        self.rules = tuple(rules)
        canonical = [{
            "host": rule.host,
            "include_subdomains": rule.include_subdomains,
            **({"subdomain_label_pattern": rule.subdomain_label_pattern}
               if rule.subdomain_label_pattern is not None else {}),
            "path_prefixes": list(rule.path_prefixes),
            "classification": rule.classification,
            "max_age_hours": rule.max_age_hours,
            "schemes": list(rule.schemes),
        } for rule in self.rules]
        self.policy_hash = policy_hash or hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @classmethod
    def from_review_policy(
        cls, policy: ReviewPolicy, *, policy_hash: str | None = None,
    ) -> "SourcePolicy":
        return cls(policy.sources, policy_hash=policy_hash)

    @classmethod
    def from_hosts(cls, hosts: Iterable[str]) -> "SourcePolicy":
        rules = []
        for host in hosts:
            normalized = str(host).strip().lower().rstrip(".")
            if normalized:
                rules.append(SourceRule(host=normalized))
        return cls(rules)

    @property
    def has_approved_sources(self) -> bool:
        return bool(self.rules)

    def authorized_alternatives(self, url: str) -> list[dict[str, object]]:
        from .source_alternatives import rank_host

        decision = self.classify(url)
        if decision.reason != 'source is not allowlisted by current policy':
            return []
        ranked = []
        for rule in self.rules:
            rank = rank_host(decision.host, rule.host)
            if rank is None:
                continue
            priority, similarity, reason = rank
            item = {
                'host': rule.host, 'include_subdomains': rule.include_subdomains,
                **({'subdomain_label_pattern': rule.subdomain_label_pattern}
                   if rule.subdomain_label_pattern is not None else {}),
                'path_prefixes': list(rule.path_prefixes), 'schemes': list(rule.schemes),
                'match_reason': reason, 'content_verified': False,
            }
            if rule.classification:
                item['classification'] = rule.classification
            ranked.append((priority, -similarity, rule.host, json.dumps(item, sort_keys=True), item))
        return [item[-1] for item in sorted(ranked, key=lambda x: x[:4])[:3]]

    def classify(self, url: str, *, allow_opaque: bool = False) -> SourceDecision:
        try:
            parsed = urlsplit(str(url).strip())
            port = parsed.port
        except ValueError:
            return SourceDecision(False, "", "", reason="invalid URL")
        host = _normalize_hostname(parsed.hostname)
        path, path_error = _decode_url_component(parsed.path or "/", component="path")
        if parsed.scheme.lower() != "https":
            return SourceDecision(False, host, path, reason="HTTPS is required")
        if not host:
            return SourceDecision(False, host, path, reason="URL requires a host")
        if parsed.username is not None or parsed.password is not None:
            return SourceDecision(False, host, path, reason="URL credentials are forbidden")
        if _authority_has_empty_port(parsed.netloc):
            return SourceDecision(False, host, path, reason="URL port is empty")
        if parsed.fragment:
            return SourceDecision(False, host, path, reason="URL fragments are forbidden")
        if port not in (None, 443):
            return SourceDecision(False, host, path, reason="port is not approved")
        if path_error:
            return SourceDecision(False, host, path, reason=path_error)
        query_payload, query_error = _decode_url_component(
            parsed.query, component="query"
        )
        if query_error:
            return SourceDecision(False, host, path, reason=query_error)
        payload = f"{path}?{query_payload}"
        if mask_secrets(payload) != payload or _CREDENTIAL_QUERY_RE.search(query_payload):
            return SourceDecision(False, host, path, reason="unsafe credential-like URL payload")
        canonical_url = urlunsplit((
            "https",
            host,
            _encode_path(path),
            _encode_query(query_payload),
            "",
        ))
        for index, rule in enumerate(self.rules):
            if not rule.matches_host(host):
                continue
            if rule.path_prefixes and not any(
                path == prefix or path.startswith(prefix.rstrip("/") + "/")
                for prefix in rule.path_prefixes
            ):
                continue
            if not allow_opaque and (
                _looks_high_entropy_url_token(path)
                or any(_looks_high_entropy(token) for token in _TOKEN_RE.findall(query_payload))
            ):
                return SourceDecision(False, host, path, reason="unsafe high-entropy URL payload")
            return SourceDecision(
                True,
                host,
                path,
                classification=rule.classification,
                rule_id=f"source:{index}:{rule.host}",
                max_age_hours=rule.max_age_hours,
                canonical_url=canonical_url,
            )
        return SourceDecision(False, host, path, reason="source is not allowlisted by current policy")


def _normalize_hostname(host: str | None) -> str:
    if not host:
        return ""
    try:
        return host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""


def _authority_has_empty_port(netloc: str) -> bool:
    authority = str(netloc).rsplit("@", 1)[-1]
    return authority.endswith(":")


_MAX_URL_DECODE_PASSES = 3
_ENCODED_DELIMITER_RE = re.compile(r"(?i)%(?:2f|5c|3f|23|40)")


def _decode_url_component(value: str, *, component: str) -> tuple[str, str | None]:
    try:
        current = value
        for _ in range(_MAX_URL_DECODE_PASSES):
            if _ENCODED_DELIMITER_RE.search(current):
                return current, f"encoded URL {component} delimiter is forbidden"
            decoded = unquote(current, errors="strict")
            if decoded == current:
                break
            current = decoded
    except (UnicodeDecodeError, ValueError):
        return "", f"invalid URL {component} encoding"
    if "%" in current:
        return current, f"URL {component} encoding did not stabilize"
    if any(ord(character) < 32 or ord(character) == 127 for character in current):
        return current, f"unsafe URL {component} control character"
    if component == "path":
        if "\\" in current:
            return current, "unsafe URL path"
        if any(segment in {".", ".."} for segment in current.split("/")):
            return current, "URL path traversal is forbidden"
        current = current if current.startswith("/") else "/" + current
    return current, None


def _safe_path(raw_path: str) -> tuple[str, str | None]:
    return _decode_url_component(raw_path or "/", component="path")


def _encode_path(path: str) -> str:
    from urllib.parse import quote
    return quote(path, safe="/-._~")


def _encode_query(query: str) -> str:
    from urllib.parse import quote
    return quote(query, safe="=&+-._~")


def _canonical_search_endpoint(
    endpoint: str, *, required_host: str | None = None,
    allow_private_search_url: bool = False,
) -> tuple[str, str]:
    try:
        parsed = urlsplit(str(endpoint).strip())
        port = parsed.port
    except ValueError as exc:
        raise SourceDenied("search endpoint URL is invalid") from exc
    host = _normalize_hostname(parsed.hostname)
    if (
        parsed.scheme.lower() not in (
            ("http", "https") if allow_private_search_url else ("https",)
        )
        or not host
        or (not allow_private_search_url and port not in (None, 443))
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
    ):
        raise SourceDenied(
            "search endpoint must be credential-free HTTPS on port 443 without a fragment"
        )
    if required_host is not None and host != required_host:
        raise SourceDenied("search endpoint host changed")
    path, path_error = _decode_url_component(parsed.path or "/", component="path")
    if path_error:
        raise SourceDenied(path_error)
    try:
        query_pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=50)
    except ValueError as exc:
        raise SourceDenied("search endpoint query is invalid") from exc
    canonical_query = urlencode(query_pairs)
    scheme = parsed.scheme.lower()
    authority = host
    if port is not None and port != (443 if scheme == "https" else 80):
        authority = f"{host}:{port}"
    return urlunsplit((scheme, authority, _encode_path(path), canonical_query, "")), host


def _remaining(deadline: float, monotonic: Callable[[], float]) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SourceDenied("web operation hard deadline exceeded")
    return remaining


def _safe_discovery_url(url: str) -> tuple[str, str, str]:
    """Return content-free denied metadata: URL, host, and sanitized path."""
    try:
        parsed = urlsplit(str(url).strip())
        host = _normalize_hostname(parsed.hostname)
        port = parsed.port
    except ValueError:
        return "", "", "/[REDACTED]"
    if (
        parsed.scheme.lower() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or _authority_has_empty_port(parsed.netloc)
        or (port is not None and not 1 <= port <= 65535)
    ):
        return "", "", "/[REDACTED]"
    host = mask_secrets(host)[:253]
    path, path_error = _decode_url_component(parsed.path or "/", component="path")
    suspicious = path == "/[REDACTED]" or (
        bool(path_error)
        or len(path) > 300
        or mask_secrets(path) != path
        or _looks_high_entropy_url_token(path)
    )
    safe_path = "/[REDACTED]" if suspicious else _encode_path(path)[:300]
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != 443:
        netloc = f"{netloc}:{port}"
    return f"https://{netloc}{safe_path}", host, safe_path


def opaque_reference_url(url: str) -> str:
    """Return provenance that identifies the host without exposing URL payload."""
    try:
        host = _normalize_hostname(urlsplit(str(url)).hostname)
    except ValueError:
        host = ""
    return f"https://{host}/[opaque-search-result]" if host else "[opaque-search-result]"


def _redact_opaque_url_content(text: str, *urls: str, redact_full_url: bool = True) -> str:
    redacted = text
    for url in urls:
        if redact_full_url:
            redacted = redacted.replace(url, "[OPAQUE_SEARCH_RESULT_URL]")
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        for token in re.split(r"[/&=?#]", unquote(f"{parsed.path}?{parsed.query}#{parsed.fragment}")):
            if _looks_high_entropy_url_token(token):
                redacted = redacted.replace(token, "[OPAQUE_URL_TOKEN]")
    return redacted


_CREDENTIAL_QUERY_RE = re.compile(
    r"(?i)(?:authorization\s*:|bearer\s+|(?:api[_-]?key|access[_-]?token|"
    r"password|secret|token|signature|sig|credential)\s*[=:])"
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_+/=-]{32,}")


def _entropy(value: str) -> float:
    if not value:
        return 0.0
    return -sum(
        (count / len(value)) * math.log2(count / len(value))
        for count in (value.count(character) for character in set(value))
    )


def _looks_high_entropy(token: str) -> bool:
    # Secrets and opaque identifiers are not required to mix character classes:
    # lowercase base36 tokens, uppercase tokens, and hexadecimal hashes are all
    # common.  Length, symbol diversity, and measured entropy form the boundary.
    return len(token) >= 32 and len(set(token)) >= 12 and _entropy(token) >= 3.5


# Short numeric components cover dates and versions without exempting arbitrary
# mixed-alphanumeric tokens or long hashes embedded in documentation paths.
_WORD_LIKE_PATH_SEGMENT_RE = re.compile(
    r"(?:[A-Za-z]{1,20}[0-9]{0,4}|[0-9]{1,4})"
    r"(?:[-_.](?:[A-Za-z]{1,20}[0-9]{0,4}|[0-9]{1,4}))*"
)


def _looks_high_entropy_url_token(token: str) -> bool:
    """Keep natural documentation slugs while rejecting opaque URL tokens."""
    segments = tuple(item for item in token.strip("/").split("/") if item)
    return any(
        not _WORD_LIKE_PATH_SEGMENT_RE.fullmatch(segment)
        and any(_looks_high_entropy(value) for value in _TOKEN_RE.findall(segment))
        for segment in segments
    )


def _validated_query(query: str) -> str:
    raw = str(query or "").strip()
    if not raw:
        raise SourceDenied("search query must be non-empty")
    if len(raw) > MAX_SEARCH_QUERY_CHARS:
        raise SourceDenied("search query exceeds maximum length")
    masked = mask_secrets(raw)
    if masked != raw or _CREDENTIAL_QUERY_RE.search(raw):
        raise SourceDenied("search query contains a credential-like value")
    for token in _TOKEN_RE.findall(raw):
        if _looks_high_entropy(token):
            raise SourceDenied("search query contains a high-entropy token")
    return masked


def discover(
    query: str,
    provider: SearchProvider,
    source_policy: SourcePolicy,
    *,
    search_scan_limit: int = DEFAULT_SEARCH_SCAN_LIMIT,
    tool_max_search_results: int = DEFAULT_MAX_SEARCH_RESULTS,
    result_registry: SearchResultRegistry | None = None,
    allowed_repos: Iterable[str] = (),
    current_repo: str = "",
) -> SearchDiscovery:
    if search_scan_limit <= 0 or tool_max_search_results <= 0:
        raise ValueError("search result limits must be positive")
    clean_query = _validated_query(query)
    response = provider.search(clean_query, limit=search_scan_limit)
    candidates = tuple(response)[
        :search_scan_limit
    ]
    return _route_candidates(candidates, source_policy, result_registry=result_registry,
        allowed_repos=allowed_repos, current_repo=current_repo,
        tool_max_search_results=tool_max_search_results, clean_query=clean_query,
        engine_warnings=response.engine_warnings if isinstance(response, SearchResponse) else ())


def _web_resource(url):
    """Fragments select local content; validate them without weakening URL policy."""
    parsed = urlsplit(url)
    fragment = unquote(parsed.fragment) if parsed.fragment else None
    if fragment is not None and (len(fragment) > 256 or '%' in fragment
            or mask_secrets(fragment) != fragment or _looks_high_entropy_url_token(fragment)
            or any(ord(c) < 32 or ord(c) == 127 for c in fragment)):
        raise SourceDenied("unsafe or oversized section anchor")
    return urlunsplit(parsed._replace(fragment="")), fragment


def _route_candidates(candidates, source_policy, *, result_registry, allowed_repos=(),
                      current_repo="", tool_max_search_results=8, clean_query="", engine_warnings=()):
    approved: list[SearchCandidate] = []
    unapproved: list[SearchCandidate] = []
    for candidate in candidates:
        try:
            resource, fragment = _web_resource(candidate.url)
        except ValueError:
            resource, fragment = candidate.url, None
        decision = source_policy.classify(resource)
        target = None
        request_target = None
        route_error = None
        try:
            target = github_search_target(candidate.url)
            if target is not None:
                request_target = target
                authorize_search_target(target, allowed_repos, current_repo)
        except (ValueError, SourceDenied) as exc:
            route_error = str(exc)
            target = None
        if target is not None:
            parsed = urlsplit(candidate.url)
            decision = SourceDecision(True, parsed.hostname or "", parsed.path,
                classification="authorized-github-repository", canonical_url=candidate.url)
        elif route_error:
            decision = replace(decision, approved=False, reason=route_error)
        if decision.approved:
            if result_registry is None:
                raise SourceDenied("search result registry is required for approved discovery")
            target = target or SearchRetrievalTarget((decision.canonical_url or resource) +
                ("#" + urlsplit(candidate.url).fragment if fragment is not None else ""))
            title, _ = mask_and_truncate(str(candidate.title or ""), 300)
            snippet, _ = mask_and_truncate(str(candidate.snippet or ""), 500)
            details = {k: str(v) for k, v in target.arguments if k in {"repository", "path", "ref"}}
            if target.route == "github_metadata":
                resource = dict(target.arguments)["endpoint"].split("/")
                details = {"repository": "/".join(resource[1:3]),
                           "resource_type": resource[3] if len(resource) > 3 else "repository",
                           "resource_id": "/".join(resource[4:])}
            normalized = replace(
                candidate,
                title=title,
                url=target.url,
                snippet=snippet,
                host=decision.host,
                path=decision.path,
                classification=decision.classification,
                denial_reason=None,
                result_id=result_registry.register(target.url, target),
                source_details=tuple(details.items()),
            )
            approved.append(normalized)
        else:
            opaque_decision = None
            if (
                result_registry is not None
                and decision.reason == "unsafe high-entropy URL payload"
            ):
                opaque_decision = source_policy.classify(
                    resource, allow_opaque=True,
                )
            if (
                opaque_decision is not None
                and opaque_decision.approved
                and opaque_decision.canonical_url
            ):
                _, _, safe_path = _safe_discovery_url(candidate.url)
                title, _ = mask_and_truncate(_redact_opaque_url_content(str(candidate.title or ""), candidate.url), 300)
                snippet, _ = mask_and_truncate(_redact_opaque_url_content(str(candidate.snippet or ""), candidate.url), 500)
                approved.append(SearchCandidate(
                    title=title,
                    url="",
                    snippet=snippet,
                    host=opaque_decision.host,
                    path=safe_path,
                    classification=opaque_decision.classification,
                    result_id=result_registry.register(
                        candidate.url,
                        SearchRetrievalTarget(candidate.url, opaque=True),
                    ),
                ))
                continue
            # Never retain provider-controlled content for unapproved sources.
            safe_url, safe_host, safe_path = _safe_discovery_url(candidate.url)
            result_id = None
            if result_registry is not None:
                if request_target is not None and (route_error or "").startswith("Repo not allowed: "):
                    # Permission is the only missing prerequisite. Invalid paths,
                    # refs and platform restrictions must not become access requests.
                    repo = route_error.removeprefix("Repo not allowed: ")
                    try:
                        authorize_search_target(request_target, (repo,), current_repo)
                    except (ValueError, SourceDenied):
                        pass
                    else:
                        result_id = result_registry.register(candidate.url, request_target)
                elif route_error is None and decision.reason == "source is not allowlisted by current policy":
                    # Display URLs omit navigation queries/anchors. Validate the
                    # original resource independently without granting access.
                    if SourcePolicy.from_hosts((decision.host,)).classify(resource).approved:
                        result_id = result_registry.register(candidate.url)
            unapproved.append(SearchCandidate(
                title=None,
                url=safe_url,
                snippet=None,
                host=safe_host,
                path=safe_path,
                denial_reason=decision.reason,
                result_id=result_id,
            ))
    approved = approved[:tool_max_search_results]
    remaining = tool_max_search_results - len(approved)
    unapproved = unapproved[:remaining]
    suppressed = len(candidates) - len(approved) - len(unapproved)
    return SearchDiscovery(
        redacted_query=clean_query,
        approved=tuple(approved),
        unapproved=tuple(unapproved),
        suppressed_result_count=suppressed,
        engine_warnings=engine_warnings,
        requested_result_count=tool_max_search_results,
    )


def source_access_request(
    candidate: SearchCandidate,
    obligation_id: str,
    purpose: str,
    authority_reason: str = "",
    model_purpose: str = "",
    authorized_alternatives: Sequence[Mapping[str, object]] = (),
) -> SourceAccessRequest:
    safe_url, safe_host, _ = _safe_discovery_url(candidate.url)
    if not safe_host:
        raise ValueError("source access candidate requires a valid URL authority")
    if not str(obligation_id).strip() or not str(purpose).strip():
        raise ValueError("source access request requires obligation_id and purpose")
    return SourceAccessRequest(
        host=safe_host,
        candidate_url=safe_url,
        obligation_id=mask_secrets(str(obligation_id).strip())[:160],
        purpose=mask_secrets(str(purpose).strip())[:1000],
        authority_reason=mask_secrets(str(authority_reason).strip())[:1000],
        model_purpose=_bounded_request_text(model_purpose, 300),
        authorized_alternatives=tuple(authorized_alternatives[:3]),
    )


_REPOSITORY_ENDPOINT = re.compile(
    r"^repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/.*)?$"
)
_COMMIT_ENDPOINT = re.compile(
    r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/commits/([0-9a-fA-F]{40,64})$"
)


def _bounded_request_text(value: object, limit: int) -> str:
    return " ".join(mask_secrets(str(value or "")).split())[:limit]


def repository_access_request(
    endpoint: str,
    obligation_id: str,
    assignment_objective: str,
    model_purpose: str = "",
    authority_reason: str = "",
) -> RepositoryAccessRequest:
    """Describe a denied repository lookup without authorizing or fetching it."""
    normalized = str(endpoint or "").strip().strip("/")
    match = _REPOSITORY_ENDPOINT.fullmatch(normalized)
    if match is None:
        raise ValueError("repository API endpoint must identify repos/owner/repo")
    repository = f"{match.group(1)}/{match.group(2)}"
    # Reuse the actual gh_api security boundary so request projection cannot
    # legitimize an endpoint that execution would reject for another reason.
    from pr_reviewer.platform import _validate_endpoint

    validated = _validate_endpoint(normalized, {repository}, "")
    if "error" in validated:
        raise ValueError("repository API endpoint is not safely requestable")
    canonical = str(validated["full_path"]).strip("/")
    obligation = _bounded_request_text(obligation_id, 160)
    objective = _bounded_request_text(assignment_objective, 300)
    if not obligation or not objective:
        raise ValueError("repository access request requires obligation and objective")
    revision_match = _COMMIT_ENDPOINT.fullmatch(canonical)
    revision = revision_match.group(1).lower() if revision_match else None
    if revision:
        purpose = (
            f"Verify existence, provenance, metadata, and bounded changed-file "
            f"information for the exact pinned repository revision {revision} "
            f"in {repository} for this assignment: {objective}"
        )
    else:
        purpose = (
            f"Retrieve bounded read-only GitHub API metadata from {repository} "
            f"for this assignment: {objective}"
        )
    return RepositoryAccessRequest(
        repository=repository,
        endpoint=canonical,
        revision=revision,
        obligation_id=obligation,
        purpose=purpose[:1000],
        model_purpose=_bounded_request_text(model_purpose, 300),
        authority_reason=_bounded_request_text(authority_reason, 500),
    )


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ALLOWED_MIME_TYPES = frozenset({
    "application/json",
    "application/xml",
    "application/xhtml+xml",
    "text/html",
    "text/markdown",
    "text/plain",
    "text/xml",
})
_METADATA_ADDRESSES = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
})


class _BoundedBlockingCallGuard:
    """Run uncancellable blocking calls without permitting thread exhaustion.

    A timed-out worker retains its slot until it actually exits.  New calls fail
    closed immediately once all slots are occupied instead of creating an
    unbounded succession of daemon threads.
    """

    def __init__(
        self,
        *,
        max_outstanding: int = 4,
        thread_factory: Callable[..., threading.Thread] = threading.Thread,
    ) -> None:
        if max_outstanding <= 0:
            raise ValueError("blocking-call capacity must be positive")
        self._max_outstanding = max_outstanding
        self._slots = threading.BoundedSemaphore(max_outstanding)
        self._state_lock = threading.Lock()
        self._outstanding = 0
        self._thread_factory = thread_factory

    @property
    def outstanding(self) -> int:
        with self._state_lock:
            return self._outstanding

    def run(
        self,
        operation: Callable[[], object],
        *,
        deadline: float,
        monotonic: Callable[[], float],
        name: str,
        on_timeout: Callable[[], None] | None = None,
    ) -> object:
        _remaining(deadline, monotonic)
        if not self._slots.acquire(blocking=False):
            raise SourceDenied("web blocking-call capacity exhausted")
        with self._state_lock:
            self._outstanding += 1
        outcome: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)
        release_lock = threading.Lock()
        slot_released = False

        def release_slot_once() -> None:
            nonlocal slot_released
            with release_lock:
                if slot_released:
                    return
                slot_released = True
                with self._state_lock:
                    self._outstanding -= 1
                self._slots.release()

        def worker() -> None:
            try:
                try:
                    outcome.put((True, operation()))
                except BaseException as exc:  # noqa: BLE001 - returned to caller
                    outcome.put((False, exc))
            finally:
                release_slot_once()

        try:
            thread = self._thread_factory(
                target=worker, daemon=True, name=f"secure-web-{name}",
            )
            thread.start()
        except BaseException:
            release_slot_once()
            raise

        def notify_timeout() -> None:
            if on_timeout is not None:
                try:
                    on_timeout()
                except Exception:
                    pass

        try:
            join_timeout = _remaining(deadline, monotonic)
        except SourceDenied as exc:
            notify_timeout()
            raise SourceDenied(
                f"{name} exceeded the web operation hard deadline"
            ) from exc
        thread.join(join_timeout)
        if thread.is_alive():
            notify_timeout()
            raise SourceDenied(f"{name} exceeded the web operation hard deadline")
        succeeded, value = outcome.get_nowait()
        if not succeeded:
            if isinstance(value, BaseException):
                raise value
            raise OSError(f"{name} failed")
        return value


_BLOCKING_CALL_GUARD = _BoundedBlockingCallGuard(max_outstanding=4)


def _default_resolver(host: str, port: int, timeout: float | None = None) -> list[str]:
    del timeout  # the shared blocking-call guard owns the deadline
    resolved = []
    for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = item[4][0]
        if address not in resolved:
            resolved.append(address)
    return resolved


def _public_addresses(
    host: str,
    port: int,
    resolver: Callable[..., Sequence[str]],
    deadline: float,
    monotonic: Callable[[], float],
    blocking_guard: _BoundedBlockingCallGuard,
    *,
    allow_private: bool = False,
) -> tuple[str, ...]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        def resolve() -> Sequence[str]:
            timeout = _remaining(deadline, monotonic)
            try:
                inspect.signature(resolver).bind(host, port, timeout)
            except (TypeError, ValueError):
                return resolver(host, port)
            return resolver(host, port, timeout)

        try:
            raw_addresses = blocking_guard.run(
                resolve, deadline=deadline, monotonic=monotonic,
                name="DNS resolution",
            )
        except SourceDenied:
            raise
        except Exception as exc:
            raise SourceDenied("source address resolution failed") from exc
    else:
        raw_addresses = [str(literal)]
    if not raw_addresses:
        raise SourceDenied("source address resolution returned no addresses")
    approved = []
    for raw_address in raw_addresses:
        try:
            address = ipaddress.ip_address(str(raw_address).split("%", 1)[0])
        except ValueError as exc:
            raise SourceDenied("source address resolution returned an invalid address") from exc
        if (
            address in _METADATA_ADDRESSES
            or (
                not allow_private
                and (
                    address.is_loopback
                    or address.is_private
                    or address.is_link_local
                    or address.is_multicast
                    or address.is_reserved
                    or address.is_unspecified
                )
            )
        ):
            raise SourceDenied("source address is private or otherwise unsafe")
        approved.append(str(address))
    return tuple(approved)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection whose TCP peer is a previously checked DNS answer."""

    def __init__(
        self, host: str, port: int, resolved_ip: str, timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._resolved_ip = resolved_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._resolved_ip, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Plain HTTP connection whose TCP peer is a previously checked IP."""

    def __init__(
        self, host: str, port: int, resolved_ip: str, timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        del context
        super().__init__(host, port=port, timeout=timeout)
        self._resolved_ip = resolved_ip

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._resolved_ip, self.port), self.timeout, self.source_address
        )


class StdlibHttpTransport:
    """Credential-free HTTP(S) transport pinned to an approved resolved IP."""

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        blocking_guard: _BoundedBlockingCallGuard | None = None,
        connection_factory: Callable[..., object] | None = None,
    ) -> None:
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._monotonic = monotonic
        self._blocking_guard = blocking_guard or _BLOCKING_CALL_GUARD
        self._connection_factory = connection_factory or _PinnedHTTPSConnection

    def request(self, request: HttpRequest) -> HttpResponse:
        parsed = urlsplit(request.url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        deadline = request.deadline or (self._monotonic() + request.timeout)
        connection_factory = self._connection_factory
        if parsed.scheme == "http" and connection_factory is _PinnedHTTPSConnection:
            connection_factory = _PinnedHTTPConnection
        connection = connection_factory(
            parsed.hostname or "", port, request.resolved_ip,
            _remaining(deadline, self._monotonic), self._ssl_context,
        )
        target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        try:
            connection.connect()
            connection.sock.settimeout(_remaining(deadline, self._monotonic))
            connection.request("GET", target, headers=dict(request.headers))
            connection.sock.settimeout(_remaining(deadline, self._monotonic))

            def receive_headers() -> tuple[object, dict[str, str]]:
                response = connection.getresponse()
                headers = {
                    key.lower(): value for key, value in response.getheaders()
                }
                return response, headers

            def abort_connection() -> None:
                sock = getattr(connection, "sock", None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    try:
                        sock.close()
                    except Exception:
                        pass
                connection.close()

            response, headers = self._blocking_guard.run(
                receive_headers,
                deadline=deadline,
                monotonic=self._monotonic,
                name="response headers",
                on_timeout=abort_connection,
            )
            read_one = getattr(response, "read1", None)
            if not callable(read_one):
                raise SourceDenied("HTTP response does not support bounded read-one semantics")
            chunks = []
            size = 0
            while size <= request.max_bytes:
                connection.sock.settimeout(_remaining(deadline, self._monotonic))
                read_size = min(16 * 1024, request.max_bytes + 1 - size)
                chunk = self._blocking_guard.run(
                    lambda: read_one(read_size),
                    deadline=deadline,
                    monotonic=self._monotonic,
                    name="response body",
                    on_timeout=abort_connection,
                )
                _remaining(deadline, self._monotonic)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            declared = headers.get('content-length', '')
            incomplete = (not headers.get('transfer-encoding') and declared.isascii()
                and declared.isdigit() and size <= request.max_bytes and size < int(declared))
            return HttpResponse(response.status, headers, b"".join(chunks), bool(incomplete))
        except SourceDenied:
            raise
        except (TimeoutError, socket.timeout) as exc:
            raise SourceDenied("web operation hard deadline exceeded") from exc
        finally:
            connection.close()


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "template"}:
            self._ignored_depth += 1
        elif not self._ignored_depth and tag.lower() in {
            "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "p", "pre", "tr",
        }:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "template"}:
            self._ignored_depth = max(0, self._ignored_depth - 1)
        elif not self._ignored_depth and tag.lower() in {
            "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "p", "pre", "tr",
        }:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


def _header(headers: Mapping[str, str], name: str) -> str:
    lower_name = name.lower()
    return next(
        (str(value) for key, value in headers.items() if str(key).lower() == lower_name),
        "",
    )


def _mime_type(headers: Mapping[str, str]) -> str:
    return _header(headers, "content-type").split(";", 1)[0].strip().lower()


def _decode_body(body: bytes, content_type: str) -> str:
    charset_match = re.search(r"(?i)charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", content_type)
    charset = charset_match.group(1) if charset_match else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class SecureFetcher:
    """Fetch only policy-approved public HTTPS sources, rechecking redirects."""

    def __init__(
        self,
        policy: SourcePolicy,
        *,
        transport: HttpTransport | None = None,
        resolver: Callable[[str, int], Sequence[str]] | None = None,
        evidence_store: EvidenceStore | None = None,
        timeout: float = 20,
        max_redirects: int = 3,
        max_bytes: int = 64 * 1024,
        allowed_mime_types: Iterable[str] = _ALLOWED_MIME_TYPES,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        blocking_guard: _BoundedBlockingCallGuard | None = None,
    ) -> None:
        if timeout <= 0 or max_bytes <= 0 or max_redirects < 0:
            raise ValueError("secure fetch limits are invalid")
        self.policy = policy
        self.blocking_guard = blocking_guard or _BLOCKING_CALL_GUARD
        self.transport = transport or StdlibHttpTransport(
            monotonic=monotonic, blocking_guard=self.blocking_guard,
        )
        self.resolver = resolver or _default_resolver
        self.evidence_store = evidence_store
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.max_bytes = max_bytes
        self.allowed_mime_types = frozenset(
            str(item).strip().lower() for item in allowed_mime_types
        )
        self.clock = clock
        self.monotonic = monotonic

    def fetch(
        self,
        url: str,
        *,
        session_id: str = "web-fetch",
        model_identity: str = "",
        deadline_at: float | None = None,
        allow_opaque_url: bool = False,
        public_reference: str | None = None,
        evidence_tool: str = "web_fetch",
        evidence_arguments: Mapping[str, object] | None = None,
        search_terms: tuple[str, ...] | None = None,
        result_registry: SearchResultRegistry | None = None,
        allowed_repos: Iterable[str] = (),
        current_repo: str = "",
        output_max_bytes: int | None = None,
    ) -> FetchedEvidence:
        search_terms = validate_search_terms(search_terms)
        original_url = str(url).strip()
        current_url, fragment = _web_resource(original_url)
        selection_requested = search_terms is not None or fragment is not None
        output_limit = min(self.max_bytes, output_max_bytes) if output_max_bytes is not None else self.max_bytes
        download_limit = 8 * 1024 * 1024 if selection_requested else self.max_bytes
        deadline = self.monotonic() + self.timeout
        if deadline_at is not None:
            deadline = min(deadline, float(deadline_at))
        final_decision: SourceDecision | None = None
        response: HttpResponse | None = None
        for redirect_count in range(self.max_redirects + 1):
            decision = self.policy.classify(
                current_url, allow_opaque=allow_opaque_url,
            )
            if not decision.approved:
                boundary = "redirect" if redirect_count else "source"
                raise SourceDenied(f"{boundary} denied: {decision.reason}")
            current_url = decision.canonical_url or current_url
            parsed = urlsplit(current_url)
            port = parsed.port or 443
            _remaining(deadline, self.monotonic)
            addresses = _public_addresses(
                decision.host, port, self.resolver, deadline, self.monotonic,
                self.blocking_guard,
            )
            remaining = _remaining(deadline, self.monotonic)
            request = HttpRequest(
                url=current_url,
                resolved_ip=addresses[0],
                timeout=remaining,
                max_bytes=download_limit,
                deadline=deadline,
                headers={
                    "Accept": (
                        "text/markdown, text/plain;q=0.9, text/html;q=0.8, "
                        "application/json;q=0.7, application/xml;q=0.6"
                    ),
                    "Accept-Encoding": "identity",
                    "User-Agent": "ai-pr-reviewer/secure-fetch",
                },
            )
            try:
                response = self.transport.request(request)
            except SourceDenied:
                raise
            except Exception as exc:
                raise SourceDenied("secure fetch transport failed") from exc
            _remaining(deadline, self.monotonic)
            if response.status not in _REDIRECT_STATUSES:
                final_decision = decision
                break
            location = _header(response.headers, "location").strip()
            if not location:
                raise SourceDenied("redirect response omitted Location")
            if redirect_count >= self.max_redirects:
                raise SourceDenied("secure fetch redirect limit exceeded")
            current_url, redirect_fragment = _web_resource(urljoin(current_url, location))
            if redirect_fragment is not None:
                fragment = redirect_fragment
                selection_requested = True
                download_limit = 8 * 1024 * 1024
        if response is None or final_decision is None:
            raise SourceDenied("secure fetch did not produce a response")
        if not 200 <= response.status < 300:
            raise SourceDenied(f"secure fetch returned HTTP {response.status}")
        content_encoding = _header(response.headers, "content-encoding").strip().lower()
        if content_encoding not in {"", "identity"}:
            raise SourceDenied("compressed response bodies are not accepted")
        content_type = _header(response.headers, "content-type")
        mime_type = _mime_type(response.headers)
        if mime_type not in self.allowed_mime_types:
            raise SourceDenied(f"response MIME type is not approved: {mime_type or '(missing)'}")
        raw_truncated = response.incomplete or len(response.body) > download_limit
        raw_body = response.body[:download_limit]
        text = _decode_body(raw_body, content_type)
        if not selection_requested and mime_type in {"text/html", "application/xhtml+xml"}:
            parser = _HtmlTextExtractor()
            parser.feed(text)
            parser.close()
            text = parser.text()
        if public_reference is not None and not selection_requested:
            text = _redact_opaque_url_content(text, original_url, current_url)
        bounded, normalized_truncated = mask_and_truncate(text, output_limit)
        truncated = raw_truncated or normalized_truncated
        content_hash = hashlib.sha256(bounded.encode("utf-8")).hexdigest()
        public_original_url = public_reference or original_url
        public_final_url = (
            opaque_reference_url(current_url)
            if public_reference is not None
            else current_url
        )
        provenance = EvidenceProvenance(
            policy_hash=self.policy.policy_hash,
            policy_rule_id=final_decision.rule_id,
            source_classification=final_decision.classification,
            original_url=public_original_url,
            final_url=public_final_url,
            retrieved_at=float(self.clock()),
            max_age_hours=final_decision.max_age_hours,
        )
        selection, navigation = None, ()
        if selection_requested:
            check = lambda: _remaining(deadline, self.monotonic)
            document = normalize_document(text, mime_type, check_deadline=check)
            # HTML entities are decoded by normalization. Mask URL reflections
            # afterward, before hashing/selection/storage; keep real link targets
            # private for the existing authorization + opaque-ID routing.
            link_urls = tuple(link['url'] for link in document.links)
            def redact_content(content, urls):
                content = _redact_opaque_url_content(content, *urls, redact_full_url=False)
                return (_redact_opaque_url_content(content, original_url, current_url)
                        if public_reference is not None else content)
            safe_text = redact_content(document.text, link_urls)
            safe_lines = safe_text.split('\n')
            document = replace(document,
                text=safe_text,
                sections=tuple(replace(section, title=safe_lines[section.start - 1].lstrip('#').strip())
                               for section in document.sections),
                links=tuple({**link, 'label': redact_content(link['label'], (link['url'],))}
                            for link in document.links))
            shell = FetchedEvidence('', '0' * 64, mime_type, True, provenance, 'evidence:' + '0' * 64)
            # Leave room for source metadata, its download flag, and executor envelope.
            passage_budget = output_limit - len(shell.to_tool_result().encode('utf-8')) - 256
            passages = select_passages(document, search_terms=search_terms, fragment=fragment,
                max_bytes=passage_budget, check_deadline=check)
            bounded, selection = passages.content, dict(passages.selection)
            selection['download_truncated'] = raw_truncated
            if raw_truncated:
                selection['limitations'].append('download ended before declared Content-Length; document is incomplete'
                    if response.incomplete else 'download ceiling reached; document is incomplete')
            if passages.navigation and result_registry is not None:
                candidates = tuple(SearchCandidate(title=link['label'], url=urljoin(current_url, link['url']), snippet='')
                    for link in passages.navigation)
                check()
                routed = _route_candidates(candidates, self.policy, result_registry=result_registry,
                    allowed_repos=allowed_repos, current_repo=current_repo).as_dict()
                navigation = tuple(routed['approved'] + routed['unapproved'])
            truncated = raw_truncated or bool(selection['excerpted'])
            content_hash = hashlib.sha256(bounded.encode('utf-8')).hexdigest()
            candidate = FetchedEvidence(bounded, content_hash, mime_type, truncated, provenance,
                'evidence:' + '0' * 64, selection, navigation)
            while navigation and len(candidate.to_tool_result().encode('utf-8')) > output_limit - 128:
                navigation = navigation[:-1]
                candidate = replace(candidate, navigation=navigation)
            if len(candidate.to_tool_result().encode('utf-8')) > output_limit - 128:
                raise SourceDenied('response budget too small for selected evidence metadata')
            check()
        evidence_id = None
        if self.evidence_store is not None:
            record = self.evidence_store.add_tool_result(
                session_id=session_id,
                tool=evidence_tool,
                arguments=dict(evidence_arguments or {"url": original_url,
                    **({'search_terms': search_terms} if search_terms is not None else {})}),
                result={"status": "ok", "content": bounded, "truncated": truncated,
                    **({'selection': selection} if selection is not None else {})},
                category="external-source",
                model_identity=model_identity,
                source=public_final_url,
                mime_type=mime_type,
                provenance=provenance,
                now=provenance.retrieved_at,
            )
            evidence_id = record.id
        _remaining(deadline, self.monotonic)
        return FetchedEvidence(
            content=bounded,
            content_hash=content_hash,
            mime_type=mime_type,
            truncated=truncated,
            provenance=provenance,
            evidence_id=evidence_id,
            selection=selection,
            navigation=navigation,
        )
