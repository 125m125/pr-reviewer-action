"""Validated runtime settings and repository-controlled specialist policy."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .source_alternatives import domain_parts
from .types import BudgetLimits, PhaseShares


_V3_TOP_LEVEL_KEYS = frozenset({
    "version", "components", "recipes", "coverage_rules", "sources",
    "generated_artifacts", "verdict_policy", "publishing", "exclude",
    "ownership_precedence", "boundaries", "diff_scan", "diff_scan_mode",
})
_V1_TOP_LEVEL_KEYS = frozenset({
    "version", "components", "recipes", "generated_artifacts", "exclude",
})
_MATCH_KEYS = frozenset({
    "paths_any", "component_ids_any", "risk_flags_any", "file_roles_any",
})
_EXECUTION_MODES = frozenset({"integrated", "independent"})
_COMPONENT_KEYS = frozenset({
    "id", "paths", "responsibilities", "related_components", "contracts",
    "invariants", "diff_scan",
})
_RECIPE_KEYS = frozenset({
    "id", "title", "objective", "execution", "match", "lenses",
    "seed_paths", "related_paths", "invariants", "expected_evidence",
    "evidence_requirements", "priority", "source",
})
_BOUNDARY_KEYS = frozenset({
    "id", "contract_paths", "participants", "contract_change_owner",
    "endpoint_paths", "objective",
})
_EVIDENCE_REQUIREMENT_KEYS = frozenset({
    "id", "category", "when", "seed_paths", "related_paths", "mode",
})
_SOURCE_KEYS = frozenset({
    "host", "include_subdomains", "path_prefixes", "classification",
    "max_age_hours", "schemes", "subdomain_label_pattern",
})
_ARTIFACT_KEYS = frozenset({
    "id", "source_of_truth", "generator_config", "output_paths",
})
_COVERAGE_RULE_KEYS = frozenset({
    "id", *_MATCH_KEYS, "required_recipe_ids", "risk_tier",
    "unresolved_policy",
})
_VERDICT_POLICY_KEYS = frozenset({
    "blocker_requires_request_changes", "require_evidence_for_findings",
    "blocking_severities", "request_changes_severities", "high_risk_tiers", "block_pre_existing",
})
_PUBLISHING_KEYS = frozenset({"allowed_modes", "allow_approve"})
_PUBLISHING_MODES = ("comment", "review_comment", "review_verdict")
_BLOCKING_SEVERITIES = frozenset({"blocker", "major"})
_RISK_TIERS = frozenset({"critical", "high", "normal", "low"})
_BLOCKING_RISK_TIERS = frozenset({"critical", "high"})
_UNRESOLVED_POLICIES = frozenset({
    "record_unknown", "block_when_unresolved",
})
_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LABEL_PATTERN_ATOM = re.compile(
    r"(?:[a-z0-9-]|\\d|\[[a-z0-9-]+\])(?P<repeat>[+*?]|\{[0-9]{1,2}(?:,[0-9]{0,2})?\})?"
)


def _posix(value: Any) -> str:
    value = str(value or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value.strip("/")


def _slug(value: Any, fallback: str = "focus") -> str:
    value = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (value or fallback)[:80]


def _strings(value: Any, *, field_name: str, limit: int = 100, chars: int = 1000) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be an array")
    values: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must contain non-empty strings")
        clean = item.strip()[:chars]
        if clean not in values:
            values.append(clean)
        if len(values) >= limit:
            break
    return tuple(values)


def _repository_paths(value: Any, *, field_name: str, limit: int = 100) -> tuple[str, ...]:
    paths = []
    for item in _strings(value, field_name=field_name, limit=limit):
        slash_normalized = item.replace("\\", "/")
        normalized = _posix(slash_normalized)
        if (
            not normalized
            or slash_normalized.startswith("/")
            or re.match(r"^[A-Za-z]:", slash_normalized)
            or ".." in normalized.split("/")
        ):
            raise ValueError(f"{field_name} must contain repository-relative paths")
        paths.append(normalized)
    return tuple(paths)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list) or isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _mapping(value: Any, *, field_name: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object")
    return value


def _entries(value: Any, *, field_name: str) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{field_name} must be an array of objects")
    return value


@dataclass(frozen=True)
class SourceRule:
    host: str
    include_subdomains: bool = False
    path_prefixes: tuple[str, ...] = ()
    classification: str = "reference"
    max_age_hours: int | None = None
    schemes: tuple[str, ...] = ("https",)
    subdomain_label_pattern: str | None = field(default=None, metadata={"omit_none": True})

    def matches_host(self, host: str) -> bool:
        if host == self.host:
            return True
        suffix = "." + self.host
        if not host.endswith(suffix):
            return False
        if self.subdomain_label_pattern is not None:
            label = host[:-len(suffix)]
            if not _DNS_LABEL_RE.fullmatch(label) or not re.fullmatch(self.subdomain_label_pattern, label):
                return False
        elif not self.include_subdomains:
            return False
        return domain_parts(host) == domain_parts(self.host)


@dataclass(frozen=True)
class EvidenceRequirementPolicy:
    id: str
    category: str
    when: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    seed_paths: tuple[str, ...] = ()
    related_paths: tuple[str, ...] = ()
    mode: str = "required"


@dataclass(frozen=True)
class RecipePolicy:
    id: str
    title: str
    objective: str
    execution: str = "integrated"
    match: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    lenses: tuple[str, ...] = ()
    seed_paths: tuple[str, ...] = ()
    related_paths: tuple[str, ...] = ()
    invariants: tuple[str, ...] = ()
    expected_evidence: tuple[str, ...] = ()
    evidence_requirements: tuple[EvidenceRequirementPolicy, ...] = ()
    priority: str = "normal"


@dataclass(frozen=True)
class BoundaryPolicy:
    id: str
    contract_paths: tuple[str, ...]
    participants: tuple[str, ...]
    contract_change_owner: str
    endpoint_paths: Mapping[str, tuple[str, ...]]
    objective: str


@dataclass(frozen=True)
class ReviewPolicy:
    version: int = 3
    components: tuple[Mapping[str, Any], ...] = ()
    ownership_precedence: tuple[str, ...] = ()
    boundaries: tuple[BoundaryPolicy, ...] = ()
    recipes: tuple[RecipePolicy, ...] = ()
    coverage_rules: tuple[Mapping[str, Any], ...] = ()
    sources: tuple[SourceRule, ...] = ()
    generated_artifacts: tuple[Mapping[str, Any], ...] = ()
    verdict_policy: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    publishing: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    exclude: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({"paths": (), "components": (), "lenses": (), "recipes": ()})
    )

    diff_scan: bool = True
    diff_scan_mode: str = "chunked"

    def diff_scan_for(self, component_id: str) -> bool:
        return self.diff_scan and not any(
            item["id"] == component_id and item.get("diff_scan") is False
            for item in self.components
        )

    @classmethod
    def minimal(cls, *, recipes: tuple[RecipePolicy, ...] = ()) -> "ReviewPolicy":
        return cls(recipes=recipes)

    def legacy_projection(self) -> dict[str, Any]:
        """Return plain policy data consumed by unreplaced specialist helpers."""
        recipes = []
        for recipe in self.recipes:
            recipes.append({
                "id": recipe.id,
                "match": {key: list(value) for key, value in recipe.match.items()},
                "title": recipe.title,
                "objective": recipe.objective,
                "execution": recipe.execution,
                "lenses": list(recipe.lenses),
                "seed_paths": list(recipe.seed_paths),
                "related_paths": list(recipe.related_paths),
                "invariants": list(recipe.invariants),
                "expected_evidence": list(recipe.expected_evidence),
                "evidence_requirements": [
                    {
                        "id": item.id,
                        "category": item.category,
                        "when": {key: list(value) for key, value in item.when.items()},
                        "seed_paths": list(item.seed_paths),
                        "related_paths": list(item.related_paths),
                        "mode": item.mode,
                    }
                    for item in recipe.evidence_requirements
                ],
                "priority": recipe.priority,
                "source": "recipe",
            })
        return {
            "version": self.version,
            **({"diff_scan_mode": self.diff_scan_mode} if self.diff_scan_mode != "chunked" else {}),
            **({"diff_scan": False} if not self.diff_scan else {}),
            "components": [_thaw(item) for item in self.components],
            "ownership_precedence": list(self.ownership_precedence),
            "boundaries": [
                {
                    "id": item.id,
                    "contract_paths": list(item.contract_paths),
                    "participants": list(item.participants),
                    "contract_change_owner": item.contract_change_owner,
                    "endpoint_paths": {
                        owner: list(paths)
                        for owner, paths in item.endpoint_paths.items()
                    },
                    "objective": item.objective,
                }
                for item in self.boundaries
            ],
            "recipes": recipes,
            "coverage_rules": [_thaw(item) for item in self.coverage_rules],
            "generated_artifacts": [_thaw(item) for item in self.generated_artifacts],
            "exclude": {key: list(value) for key, value in self.exclude.items()},
        }


@dataclass(frozen=True)
class PolicyAuthorization:
    """The validated policy selected after base/head authorization checks."""

    policy: ReviewPolicy
    changed: bool
    authorized: bool
    changed_sections: tuple[str, ...] = ()
    base_hash: str = ""
    head_hash: str = ""


@dataclass(frozen=True)
class RuntimeConfig:
    review_deadline_sec: int = 7200
    model_request_timeout_sec: int = 300
    phase_shares: PhaseShares = field(default_factory=PhaseShares)
    concurrency: int = 1
    max_sessions: int = 8
    max_followup_sessions: int = 16
    max_total_model_turns: int = 320
    max_total_tool_calls: int = 640
    remediator_max_evidence_chars: int = 32_000
    session_limits: BudgetLimits = field(
        default_factory=lambda: BudgetLimits(model_turns=64, tool_calls=128, recoveries=1)
    )
    deprecation_warnings: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "RuntimeConfig":
        warnings: list[str] = []

        def setting(name: str, default: int, *, alias: str | None = None) -> int:
            value = env.get(name)
            if value is None and alias is not None and env.get(alias) is not None:
                value = env[alias]
                warnings.append(alias.lower())
            if value is None:
                return default
            try:
                parsed = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name.lower()} must be a positive integer") from exc
            if parsed <= 0:
                raise ValueError(f"{name.lower()} must be a positive integer")
            return parsed

        raw_shares = env.get("SPECIALIST_PHASE_SHARES")
        if raw_shares is None:
            phase_shares = PhaseShares()
        else:
            try:
                shares = json.loads(raw_shares)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("specialist_phase_shares must be JSON object") from exc
            if not isinstance(shares, dict) or set(shares) != {
                "planning", "initial", "followup", "finalization",
            }:
                raise ValueError("phase shares must define planning, initial, followup, and finalization")
            phase_shares = PhaseShares(**shares)

        return cls(
            review_deadline_sec=setting("SPECIALIST_REVIEW_DEADLINE_SEC", 7200),
            model_request_timeout_sec=setting("AI_REQUEST_TIMEOUT_SEC", 300),
            phase_shares=phase_shares,
            concurrency=setting("SPECIALIST_CONCURRENCY", 1),
            max_sessions=setting(
                "SPECIALIST_MAX_SESSIONS", 8, alias="SPECIALIST_MAX_INITIAL_PASSES"
            ),
            max_followup_sessions=setting(
                "SPECIALIST_MAX_FOLLOWUP_SESSIONS", 16, alias="SPECIALIST_MAX_FOLLOWUP_PASSES"
            ),
            max_total_model_turns=setting(
                "SPECIALIST_MAX_TOTAL_MODEL_TURNS", 320,
            ),
            max_total_tool_calls=setting(
                "SPECIALIST_MAX_TOTAL_TOOL_CALLS", 640,
            ),
            remediator_max_evidence_chars=setting(
                "SPECIALIST_REMEDIATOR_MAX_EVIDENCE_CHARS", 32_000,
            ),
            session_limits=BudgetLimits(
                model_turns=setting("SPECIALIST_MAX_MODEL_TURNS_PER_SESSION", 64),
                tool_calls=setting(
                    "SPECIALIST_MAX_TOOL_CALLS_PER_SESSION", 128,
                    alias="SPECIALIST_MAX_TOOL_CALLS_PER_PASS",
                ),
                recoveries=setting("SPECIALIST_MAX_RECOVERIES_PER_SESSION", 1),
            ),
            deprecation_warnings=tuple(warnings),
        )


def migrate_v1_policy(data: Mapping[str, Any]) -> dict[str, Any]:
    """Translate the legacy repository policy into the version-2 schema."""
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("specialist config must be a JSON object with version 1")
    unknown = set(data) - _V1_TOP_LEVEL_KEYS
    if unknown:
        raise ValueError(f"policy contains unknown top-level keys: {', '.join(sorted(unknown))}")
    recipes = []
    for item in data.get("recipes", []):
        if not isinstance(item, dict):
            raise ValueError("recipes must be an array of objects")
        recipes.append({**item, "execution": item.get("execution", "coverage")})
    return {
        "version": 2,
        "components": data.get("components", []),
        "recipes": recipes,
        "coverage_rules": [],
        "sources": [],
        "generated_artifacts": data.get("generated_artifacts", []),
        "verdict_policy": {},
        "publishing": {},
        "exclude": data.get("exclude", {}),
    }


def _component_policy(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    unknown = set(raw) - _COMPONENT_KEYS
    if unknown:
        raise ValueError(
            "component contains unknown keys: " + ", ".join(sorted(unknown))
        )
    if not raw.get("id"):
        raise ValueError("every specialist component requires an id")
    scan = raw.get("diff_scan", True)
    if not isinstance(scan, bool):
        raise ValueError("component diff_scan must be a boolean")
    return MappingProxyType({
        "id": _slug(raw["id"]),
        **({"diff_scan": False} if not scan else {}),
        "paths": _repository_paths(raw.get("paths", []), field_name="component paths"),
        "responsibilities": _strings(raw.get("responsibilities", []), field_name="responsibilities"),
        "related_components": tuple(
            _slug(item) for item in _strings(raw.get("related_components", []), field_name="related_components")
        ),
        "contracts": _strings(raw.get("contracts", []), field_name="contracts"),
        "invariants": _strings(raw.get("invariants", []), field_name="invariants"),
    })


def _evidence_requirement(raw: Mapping[str, Any]) -> EvidenceRequirementPolicy:
    unknown = set(raw) - _EVIDENCE_REQUIREMENT_KEYS
    if unknown:
        raise ValueError(
            "evidence requirement contains unknown keys: "
            + ", ".join(sorted(unknown))
        )
    if not raw.get("id") or not str(raw.get("category") or "").strip():
        raise ValueError("evidence requirement requires id and category")
    when = _mapping(raw.get("when"), field_name="evidence requirement when")
    unknown_match = set(when) - _MATCH_KEYS
    if unknown_match:
        raise ValueError(
            "evidence requirement when contains unknown keys: "
            + ", ".join(sorted(unknown_match))
        )
    normalized_when: dict[str, tuple[str, ...]] = {}
    for key in _MATCH_KEYS:
        if key not in when:
            continue
        values = _strings(when[key], field_name=f"evidence requirement when {key}")
        if key == "paths_any":
            values = _repository_paths(
                list(values), field_name=f"evidence requirement when {key}",
            )
        elif key == "component_ids_any":
            values = tuple(_slug(item) for item in values)
        normalized_when[key] = values
    mode = str(raw.get("mode", "required")).strip().lower()
    if mode not in {"required", "optional"} and not re.fullmatch(
        r"one_of:[a-z0-9][a-z0-9-]*", mode
    ):
        raise ValueError("evidence requirement mode is invalid")
    return EvidenceRequirementPolicy(
        id=_slug(raw["id"]),
        category=str(raw["category"]).strip()[:160],
        when=MappingProxyType(normalized_when),
        seed_paths=_repository_paths(
            raw.get("seed_paths", []), field_name="evidence requirement seed_paths",
        ),
        related_paths=_repository_paths(
            raw.get("related_paths", []), field_name="evidence requirement related_paths",
        ),
        mode=mode,
    )


def _recipe_policy(raw: Mapping[str, Any]) -> RecipePolicy:
    unknown = set(raw) - _RECIPE_KEYS
    if unknown:
        raise ValueError(
            "recipe contains unknown keys: " + ", ".join(sorted(unknown))
        )
    if not raw.get("id"):
        raise ValueError("every specialist recipe requires an id")
    match = _mapping(raw.get("match"), field_name="recipe match")
    unknown_match = set(match) - _MATCH_KEYS
    if unknown_match:
        raise ValueError(f"recipe match contains unknown keys: {', '.join(sorted(unknown_match))}")
    normalized_match: dict[str, tuple[str, ...]] = {}
    for key in _MATCH_KEYS:
        if key in match:
            values = _strings(match[key], field_name=f"recipe match {key}")
            if key == "paths_any":
                values = _repository_paths(list(values), field_name=f"recipe match {key}")
            elif key == "component_ids_any":
                values = tuple(_slug(item) for item in values)
            normalized_match[key] = values
    execution = str(raw.get("execution", "integrated")).strip().lower()
    if execution not in _EXECUTION_MODES:
        raise ValueError(
            "recipe execution must be integrated or independent; migrate old "
            "coverage/dedicated recipes explicitly"
        )
    priority = str(raw.get("priority", "normal")).strip().lower()
    if priority not in {"critical", "high", "normal", "low"}:
        priority = "normal"
    evidence_requirements = tuple(
        _evidence_requirement(item)
        for item in _entries(
            raw.get("evidence_requirements"),
            field_name="recipe evidence_requirements",
        )
    )
    requirement_ids = tuple(item.id for item in evidence_requirements)
    if len(set(requirement_ids)) != len(requirement_ids):
        raise ValueError("recipe contains duplicate evidence requirement ids")
    return RecipePolicy(
        id=_slug(raw["id"]),
        title=str(raw.get("title") or raw["id"]).strip()[:160],
        objective=str(raw.get("objective") or "Review the matched change for correctness.").strip()[:1000],
        execution=execution,
        match=MappingProxyType(normalized_match),
        lenses=tuple(_slug(item) for item in _strings(raw.get("lenses", []), field_name="recipe lenses")),
        seed_paths=_repository_paths(raw.get("seed_paths", []), field_name="recipe seed_paths"),
        related_paths=_repository_paths(raw.get("related_paths", []), field_name="recipe related_paths"),
        invariants=_strings(raw.get("invariants", []), field_name="recipe invariants"),
        expected_evidence=_strings(raw.get("expected_evidence", []), field_name="recipe expected_evidence"),
        evidence_requirements=evidence_requirements,
        priority=priority,
    )


def _boundary_policy(
    raw: Mapping[str, Any], *, component_ids: frozenset[str],
) -> BoundaryPolicy:
    unknown = set(raw) - _BOUNDARY_KEYS
    if unknown:
        raise ValueError(
            "boundary contains unknown keys: " + ", ".join(sorted(unknown))
        )
    if not raw.get("id"):
        raise ValueError("every boundary requires an id")
    raw_participants = raw.get("participants")
    participants = tuple(
        _slug(item)
        for item in _strings(raw_participants, field_name="boundary participants")
    )
    if len(set(participants)) != len(participants) or (
        isinstance(raw_participants, list)
        and len(participants) != len(raw_participants)
    ):
        raise ValueError("boundary participants must be unique")
    unknown_participants = set(participants) - component_ids
    if unknown_participants:
        raise ValueError(
            "boundary participants reference unknown components: "
            + ", ".join(sorted(unknown_participants))
        )
    owner = _slug(raw.get("contract_change_owner"), fallback="")
    if not owner or owner not in participants:
        raise ValueError("boundary contract_change_owner must be a participant")
    endpoint_data = _mapping(raw.get("endpoint_paths"), field_name="boundary endpoint_paths")
    endpoint_paths: dict[str, tuple[str, ...]] = {}
    for participant, paths in endpoint_data.items():
        participant_id = _slug(participant)
        if participant_id not in participants:
            raise ValueError("boundary endpoint_paths keys must be participants")
        if participant_id in endpoint_paths:
            raise ValueError("boundary endpoint_paths keys must be unique")
        endpoint_paths[participant_id] = _repository_paths(
            paths, field_name=f"boundary endpoint_paths {participant_id}",
        )
    objective = str(raw.get("objective") or "").strip()
    if not objective:
        raise ValueError("boundary objective must be a non-empty string")
    return BoundaryPolicy(
        id=_slug(raw["id"]),
        contract_paths=_repository_paths(
            raw.get("contract_paths"), field_name="boundary contract_paths",
        ),
        participants=participants,
        contract_change_owner=owner,
        endpoint_paths=MappingProxyType(endpoint_paths),
        objective=objective[:1000],
    )


def _validate_subdomain_label_pattern(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise ValueError("source rule subdomain_label_pattern must be a non-empty regex of at most 128 characters")
    # Keep evaluation bounded even for repository-controlled patterns. Each
    # alternative has at most one quantified atom and runs on a single DNS label.
    for branch in value.split("|"):
        offset = repetitions = 0
        while atom := _LABEL_PATTERN_ATOM.match(branch, offset):
            offset = atom.end()
            repetitions += bool(atom["repeat"])
        if not branch or offset != len(branch) or repetitions > 1:
            raise ValueError(
                "source rule subdomain_label_pattern supports literals, character classes, "
                r"\d and alternatives with at most one repetition per alternative"
            )
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(f"source rule subdomain_label_pattern is invalid: {exc}") from exc
    return value


def _source_rule(raw: Mapping[str, Any]) -> SourceRule:
    unknown = set(raw) - _SOURCE_KEYS
    if unknown:
        raise ValueError(
            "source rule contains unknown keys: " + ", ".join(sorted(unknown))
        )
    host = raw.get("host")
    if not isinstance(host, str) or host != host.lower() or not _HOST_RE.fullmatch(host):
        raise ValueError("source rule requires a concrete lowercase host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("source rule host must be a DNS name")
    schemes = _strings(raw.get("schemes", ["https"]), field_name="source rule schemes")
    if schemes != ("https",):
        raise ValueError("source rule permits HTTPS only")
    include_subdomains = raw.get("include_subdomains", False)
    if not isinstance(include_subdomains, bool):
        raise ValueError("source rule include_subdomains must be boolean")
    label_pattern = None
    if "subdomain_label_pattern" in raw:
        if include_subdomains:
            raise ValueError("source rule subdomain_label_pattern cannot be combined with include_subdomains: true")
        label_pattern = _validate_subdomain_label_pattern(raw["subdomain_label_pattern"])
    if (include_subdomains or label_pattern is not None) and not domain_parts(host)[0]:
        raise ValueError(f"source rule cannot grant access under a public suffix: {host}")
    path_prefixes = []
    for prefix in _strings(raw.get("path_prefixes", []), field_name="source rule path_prefixes"):
        if not prefix.startswith("/") or "/../" in f"{prefix}/" or "://" in prefix:
            raise ValueError("source rule path_prefixes must be absolute paths")
        path_prefixes.append(prefix.rstrip("/") or "/")
    classification = raw.get("classification", "reference")
    if not isinstance(classification, str) or not classification.strip():
        raise ValueError("source rule classification must be a non-empty string")
    max_age_hours = raw.get("max_age_hours")
    if max_age_hours is not None and (isinstance(max_age_hours, bool) or not isinstance(max_age_hours, int) or max_age_hours <= 0):
        raise ValueError("source rule max_age_hours must be a positive integer")
    return SourceRule(
        host=host,
        include_subdomains=include_subdomains,
        path_prefixes=tuple(path_prefixes),
        classification=classification.strip()[:100],
        max_age_hours=max_age_hours,
        schemes=schemes,
        subdomain_label_pattern=label_pattern,
    )


def _generated_artifact(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    unknown = set(raw) - _ARTIFACT_KEYS
    if unknown:
        raise ValueError(
            "generated artifact contains unknown keys: "
            + ", ".join(sorted(unknown))
        )
    if not raw.get("id"):
        raise ValueError("every generated artifact requires an id")
    return MappingProxyType({
        "id": _slug(raw["id"]),
        "source_of_truth": _repository_paths(raw.get("source_of_truth", []), field_name="source_of_truth", limit=50),
        "generator_config": _repository_paths(raw.get("generator_config", []), field_name="generator_config", limit=50),
        "output_paths": _repository_paths(raw.get("output_paths", []), field_name="output_paths", limit=50),
    })


def _exclude(raw: Any) -> Mapping[str, tuple[str, ...]]:
    data = _mapping(raw, field_name="exclude")
    unknown = set(data) - {"paths", "components", "lenses", "recipes"}
    if unknown:
        raise ValueError(f"exclude contains unknown keys: {', '.join(sorted(unknown))}")
    return MappingProxyType({
        "paths": _repository_paths(data.get("paths", []), field_name="exclude paths"),
        "components": tuple(_slug(item) for item in _strings(data.get("components", []), field_name="exclude components")),
        "lenses": tuple(_slug(item) for item in _strings(data.get("lenses", []), field_name="exclude lenses")),
        "recipes": tuple(_slug(item) for item in _strings(data.get("recipes", []), field_name="exclude recipes")),
    })


def _coverage_rule(
    raw: Mapping[str, Any], *, recipe_ids: frozenset[str],
) -> Mapping[str, Any]:
    unknown = set(raw) - _COVERAGE_RULE_KEYS
    if unknown:
        raise ValueError(
            "coverage rule contains unknown keys: " + ", ".join(sorted(unknown))
        )
    if not raw.get("id"):
        raise ValueError("every coverage rule requires an id")
    normalized: dict[str, Any] = {"id": _slug(raw["id"])}
    for key in _MATCH_KEYS:
        if key not in raw:
            continue
        values = _strings(raw[key], field_name=f"coverage rule {key}")
        if key == "paths_any":
            values = _repository_paths(
                list(values), field_name=f"coverage rule {key}",
            )
        elif key == "component_ids_any":
            values = tuple(_slug(item) for item in values)
        normalized[key] = values
    required_recipe_ids = tuple(
        _slug(item) for item in _strings(
            raw.get("required_recipe_ids", []),
            field_name="coverage rule required_recipe_ids",
        )
    )
    unknown_recipes = sorted(set(required_recipe_ids) - recipe_ids)
    if unknown_recipes:
        raise ValueError(
            "coverage rule references unknown recipes: "
            + ", ".join(unknown_recipes)
        )
    if not required_recipe_ids:
        raise ValueError("coverage rule requires at least one required_recipe_id")
    normalized["required_recipe_ids"] = required_recipe_ids
    risk_tier = str(raw.get("risk_tier", "high")).strip().lower()
    if risk_tier not in _RISK_TIERS:
        raise ValueError("coverage rule risk_tier is invalid")
    unresolved_policy = str(
        raw.get("unresolved_policy", "block_when_unresolved")
    ).strip().lower()
    if unresolved_policy not in _UNRESOLVED_POLICIES:
        raise ValueError("coverage rule unresolved_policy is invalid")
    normalized["risk_tier"] = risk_tier
    normalized["unresolved_policy"] = unresolved_policy
    return MappingProxyType(normalized)


def _verdict_policy(raw: Any) -> Mapping[str, Any]:
    data = _mapping(raw, field_name="verdict_policy")
    unknown = set(data) - _VERDICT_POLICY_KEYS
    if unknown:
        raise ValueError(
            "verdict_policy contains unknown keys: " + ", ".join(sorted(unknown))
        )
    normalized: dict[str, Any] = {}
    for key in (
        "blocker_requires_request_changes", "require_evidence_for_findings",
    ):
        value = data.get(key, True)
        if not isinstance(value, bool):
            raise ValueError(f"verdict_policy {key} must be boolean")
        if value is not True:
            raise ValueError(
                f"verdict_policy {key} must remain true in this runtime"
            )
        normalized[key] = value
    blocking_value = data.get(
        "blocking_severities",
        data.get("request_changes_severities", ["blocker", "major"]),
    )
    blocking = _strings(
        blocking_value, field_name="verdict_policy blocking_severities",
    )
    if not blocking or any(item not in _BLOCKING_SEVERITIES for item in blocking):
        raise ValueError("verdict_policy blocking_severities is invalid")
    high_risk = _strings(
        data.get("high_risk_tiers", ["critical", "high"]),
        field_name="verdict_policy high_risk_tiers",
    )
    if not high_risk or any(item not in _BLOCKING_RISK_TIERS for item in high_risk):
        raise ValueError("verdict_policy high_risk_tiers is invalid")
    if "block_pre_existing" in data:
        if not isinstance(data["block_pre_existing"], bool):
            raise ValueError("verdict_policy block_pre_existing must be boolean")
        normalized["block_pre_existing"] = data["block_pre_existing"]
    normalized["blocking_severities"] = blocking
    normalized["high_risk_tiers"] = high_risk
    return MappingProxyType(normalized)


def _publishing(raw: Any) -> Mapping[str, Any]:
    data = _mapping(raw, field_name="publishing")
    unknown = set(data) - _PUBLISHING_KEYS
    if unknown:
        raise ValueError(
            "publishing contains unknown keys: " + ", ".join(sorted(unknown))
        )
    allowed_modes = _strings(
        data.get("allowed_modes", ["review_verdict"]),
        field_name="publishing allowed_modes",
    )
    if not allowed_modes or any(
        item not in _PUBLISHING_MODES for item in allowed_modes
    ):
        raise ValueError("publishing allowed_modes is invalid")
    allow_approve = data.get("allow_approve", False)
    if not isinstance(allow_approve, bool):
        raise ValueError("publishing allow_approve must be boolean")
    return MappingProxyType({
        "allowed_modes": allowed_modes,
        "allow_approve": allow_approve,
    })


def _parse_v3_policy(data: Mapping[str, Any]) -> ReviewPolicy:
    if data.get("version") != 3:
        if data.get("version") in {1, 2}:
            raise ValueError(
                "review policy version 1 or 2 requires explicit migration to version 3"
            )
        raise ValueError("review policy must be a JSON object with version 3")
    unknown = set(data) - _V3_TOP_LEVEL_KEYS
    if unknown:
        raise ValueError(f"policy contains unknown top-level keys: {', '.join(sorted(unknown))}")
    if not (set(data) - {"version"}):
        raise ValueError("review policy must define at least one configuration section")
    mode = data.get("diff_scan_mode", "chunked")
    if mode not in ("chunked", "paginated"):
        raise ValueError("diff_scan_mode must be chunked or paginated")
    scan = data.get("diff_scan", True)
    if not isinstance(scan, bool):
        raise ValueError("policy diff_scan must be a boolean")
    components = tuple(
        _component_policy(item)
        for item in _entries(data.get("components"), field_name="components")
    )
    component_ids = tuple(str(item["id"]) for item in components)
    if len(set(component_ids)) != len(component_ids):
        raise ValueError("component ids must be unique")
    raw_precedence = data.get("ownership_precedence")
    precedence = tuple(
        _slug(item)
        for item in _strings(
            raw_precedence, field_name="ownership_precedence",
        )
    )
    if len(set(precedence)) != len(precedence) or (
        isinstance(raw_precedence, list) and len(precedence) != len(raw_precedence)
    ):
        raise ValueError("ownership_precedence ids must be unique")
    unknown_precedence = set(precedence) - set(component_ids)
    if unknown_precedence:
        raise ValueError(
            "ownership_precedence references unknown component ids: "
            + ", ".join(sorted(unknown_precedence))
        )
    boundaries = tuple(
        _boundary_policy(item, component_ids=frozenset(component_ids))
        for item in _entries(data.get("boundaries"), field_name="boundaries")
    )
    boundary_ids = tuple(item.id for item in boundaries)
    if len(set(boundary_ids)) != len(boundary_ids):
        raise ValueError("boundary ids must be unique")
    recipes = tuple(
        _recipe_policy(item)
        for item in _entries(data.get("recipes"), field_name="recipes")
    )
    recipe_ids = frozenset(recipe.id for recipe in recipes)
    if len(recipe_ids) != len(recipes):
        raise ValueError("recipe ids must be unique")
    return ReviewPolicy(
        diff_scan=scan,
        diff_scan_mode=mode,
        components=components,
        ownership_precedence=precedence,
        boundaries=boundaries,
        recipes=recipes,
        coverage_rules=tuple(
            _coverage_rule(item, recipe_ids=recipe_ids)
            for item in _entries(
                data.get("coverage_rules"), field_name="coverage_rules",
            )
        ),
        sources=tuple(_source_rule(item) for item in _entries(data.get("sources"), field_name="sources")),
        generated_artifacts=tuple(
            _generated_artifact(item) for item in _entries(data.get("generated_artifacts"), field_name="generated_artifacts")
        ),
        verdict_policy=_verdict_policy(data.get("verdict_policy")),
        publishing=_publishing(data.get("publishing")),
        exclude=_exclude(data.get("exclude")),
    )


def _policy_sections(policy: ReviewPolicy) -> dict[str, object]:
    return {
        "diff_scan": policy.diff_scan,
        "diff_scan_mode": policy.diff_scan_mode,
        "components": policy.components,
        "ownership_precedence": policy.ownership_precedence,
        "boundaries": policy.boundaries,
        "recipes": policy.recipes,
        "coverage_rules": policy.coverage_rules,
        "sources": policy.sources,
        "generated_artifacts": policy.generated_artifacts,
        "verdict_policy": policy.verdict_policy,
        "publishing": policy.publishing,
        "exclude": policy.exclude,
    }


def _unique_structured(values: tuple[Any, ...]) -> tuple[Any, ...]:
    retained: list[Any] = []
    seen: set[str] = set()
    for value in values:
        identity = json.dumps(
            _thaw(value), sort_keys=True, separators=(",", ":"), default=str,
        )
        if identity not in seen:
            retained.append(value)
            seen.add(identity)
    return tuple(retained)


def authorize_policy_change(
    *,
    base_policy: ReviewPolicy,
    head_policy: ReviewPolicy,
    authorized: bool,
    base_hash: str = "",
    head_hash: str = "",
) -> PolicyAuthorization:
    """Use head policy only when authorized; otherwise choose a non-widening policy."""
    base_sections = _policy_sections(base_policy)
    head_sections = _policy_sections(head_policy)
    changed_sections = tuple(
        key for key in base_sections if base_sections[key] != head_sections[key]
    )
    if not changed_sections:
        selected = head_policy
    elif authorized:
        selected = head_policy
    else:
        base_recipes = {item.id: item for item in base_policy.recipes}
        head_recipes = {item.id: item for item in head_policy.recipes}
        recipes = tuple(
            (
                base_recipes[recipe_id]
                if recipe_id in base_recipes
                else head_recipes[recipe_id]
            )
            for recipe_id in sorted(set(base_recipes).union(head_recipes))
        )
        base_sources = set(base_policy.sources)
        sources = tuple(
            item for item in head_policy.sources if item in base_sources
        )
        base_allowed = set(
            base_policy.publishing.get("allowed_modes", ("review_verdict",))
        )
        head_allowed = set(
            head_policy.publishing.get("allowed_modes", ("review_verdict",))
        )
        mode_rank = {mode: index for index, mode in enumerate(_PUBLISHING_MODES)}
        base_cap = max(
            (mode_rank[item] for item in base_allowed),
            default=0,
        )
        head_cap = max(
            (mode_rank[item] for item in head_allowed),
            default=0,
        )
        allowed_modes = (_PUBLISHING_MODES[min(base_cap, head_cap)],)
        selected = ReviewPolicy(
            # Component paths/IDs affect recipe applicability.  Keeping the
            # base component map prevents an automatic head-policy edit from
            # making a base recipe silently stop matching.
            components=base_policy.components,
            diff_scan=base_policy.diff_scan,
            diff_scan_mode=base_policy.diff_scan_mode,
            ownership_precedence=base_policy.ownership_precedence,
            boundaries=base_policy.boundaries,
            recipes=recipes,
            coverage_rules=_unique_structured(
                (*base_policy.coverage_rules, *head_policy.coverage_rules)
            ),
            sources=sources,
            generated_artifacts=_unique_structured(
                (*base_policy.generated_artifacts,
                 *head_policy.generated_artifacts)
            ),
            verdict_policy=base_policy.verdict_policy,
            publishing=MappingProxyType({
                "allowed_modes": allowed_modes,
                "allow_approve": bool(
                    base_policy.publishing.get("allow_approve", False)
                    and head_policy.publishing.get("allow_approve", False)
                ),
            }),
            exclude=MappingProxyType({
                key: tuple(sorted(
                    set(base_policy.exclude.get(key, ())).intersection(
                        head_policy.exclude.get(key, ())
                    )
                ))
                for key in ("paths", "components", "lenses", "recipes")
            }),
        )
    return PolicyAuthorization(
        policy=selected,
        changed=bool(changed_sections),
        authorized=bool(authorized),
        changed_sections=changed_sections,
        base_hash=str(base_hash),
        head_hash=str(head_hash),
    )


def load_review_policy(path: str | Path, legacy_path: str | Path | None = None) -> ReviewPolicy:
    """Load the required current-branch version-3 policy."""
    candidate = Path(path)
    if not candidate.is_file():
        if legacy_path is not None and Path(legacy_path).is_file():
            raise ValueError(
                f"legacy review policy found at {legacy_path}; explicit migration "
                "to version 3 is required"
            )
        raise ValueError(
            f"review policy file not found: {candidate}. See "
            "docs/review-policy-authoring.md#quick-start"
        )
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"review policy is not valid JSON: {candidate}") from exc
    return parse_review_policy(data)


def parse_review_policy(data: object) -> ReviewPolicy:
    """Parse an already-loaded policy value through the same strict schema."""
    if not isinstance(data, dict):
        raise ValueError("review policy must be a JSON object")
    return _parse_v3_policy(data)
