"""Controller-owned obligation conclusions and bounded attempt history."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Callable, Iterable, Mapping

from .callbacks import mask_runtime_text
from .evidence import EvidenceRecord, EvidenceSnapshot
from .types import CoverageObligation


class ObligationDisposition(str, Enum):
    PENDING = "pending"
    COVERED = "covered"
    PARTIALLY_COVERED = "partially_covered"
    NOT_APPLICABLE = "not_applicable"
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class ObligationAttempt:
    target: str
    disposition: ObligationDisposition
    reason: str
    evidence_ids: tuple[str, ...]
    next_actions: tuple[str, ...]
    action_fingerprint: str
    accepted: bool
    validation_reason: str
    evidence_before_count: int = 0
    evidence_after_count: int = 0
    assessed_paths: tuple[str, ...] = ()
    omitted_paths: tuple[str, ...] = ()
    assessment_version: int = 0

    @property
    def evidence_delta(self) -> int:
        return max(0, self.evidence_after_count - self.evidence_before_count)


@dataclass(frozen=True)
class ObligationAssessment:
    target: str
    obligation_id: str
    disposition: ObligationDisposition = ObligationDisposition.PENDING
    reason: str = ""
    evidence_ids: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    attempts: tuple[ObligationAttempt, ...] = ()
    assessed_paths: tuple[str, ...] = ()
    omitted_paths: tuple[str, ...] = ()
    assessment_version: int = 0
    next_actions_consumed: bool = False


@dataclass(frozen=True)
class AssessmentProposalResult:
    accepted: bool
    target: str
    disposition: ObligationDisposition | None
    reason: str
    eligible_evidence_ids: tuple[str, ...] = ()
    ignored_supplemental_evidence_ids: tuple[str, ...] = ()
    citation_repair: bool = False


def _bounded(value: object, limit: int) -> str:
    return " ".join(mask_runtime_text(value, limit=limit).split())[:limit]


def _actions(values: Iterable[object]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        item for value in values
        if (item := _bounded(value, 300))
    ))[:8]


def _paths(values: Iterable[object]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        item for value in values if (item := str(value).strip())
    ))


def _fingerprint(actions: tuple[str, ...]) -> str:
    payload = json.dumps(
        [item.casefold() for item in actions], separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _missing_requirement_actions(
    evidence: EvidenceSnapshot,
    evidence_ids: tuple[str, ...],
    obligation: CoverageObligation,
) -> tuple[str, ...]:
    categories = {
        category.strip().casefold()
        for evidence_id in evidence_ids
        for _collection, association in evidence.associations_for(
            evidence_id, obligation.id,
        )
        for category in association.categories
        if category.strip()
    }
    categories.update(
        record.category.strip().casefold()
        for record in evidence.records
        if record.id in evidence_ids and record.category.strip()
    )
    missing: list[str] = []
    groups: dict[str, list[tuple[str, bool, bool]]] = {}

    def policy_blocked(label: str) -> str:
        return (
            f"Policy configuration blocked: evidence requirement '{label}' has no "
            "resolved source selectors; configure requirement seed_paths or related_paths. "
            "Further collection cannot resolve this source requirement."
        )

    for raw in obligation.evidence_requirements:
        if not isinstance(raw, Mapping):
            continue
        mode = str(raw.get("mode", "required")).strip() or "required"
        category = str(raw.get("category", "")).strip()
        label = str(raw.get("id", "")).strip() or category or mode
        if mode == "optional":
            continue
        source_paths = tuple(raw.get("source_paths", ()))
        # Categories are project-authored labels. Explicit source selectors
        # take precedence over broad collection category associations.
        satisfied = any(
            record.id in evidence_ids and record.is_usable_for_coverage
            and bool(record.content) and bool(record.source_path)
            and record.tool in {"read_file", "read_pr_diff", "read_remote_file", "git_grep", "git_blame"}
            and any(fnmatch.fnmatchcase(record.source_path, pattern) for pattern in source_paths)
            for record in evidence.records
        ) if source_paths else category.casefold() in categories
        # Derivation always supplies source_paths. Friendly source labels are
        # not executable category names when their source inference found none.
        unresolved_source = (
            "source_paths" in raw and not source_paths
            and any(character.isspace() for character in category)
        )
        if mode.startswith("one_of:"):
            groups.setdefault(mode, []).append((category, satisfied, unresolved_source))
        elif not satisfied:
            missing.append(policy_blocked(label) if unresolved_source else
                           f"Collect evidence requirement '{label}' ({category}).")
    for mode, members in groups.items():
        if not any(satisfied for _category, satisfied, _unresolved in members):
            choices = ", ".join(category for category, _satisfied, unresolved in members if not unresolved)
            missing.append(f"Collect evidence requirement '{mode}' ({choices})."
                           if choices else policy_blocked(mode))
    return _actions(missing)


def is_retained_empty_repository_search(record: EvidenceRecord) -> bool:
    """A scoped not-affected observation, never affirmative coverage or defect proof."""
    if (record.tool != "git_grep" or not record.is_usable_for_coverage
            or record.truncated or not record.provenance.head_sha):
        return False
    try:
        arguments = json.loads(record.arguments)
        content = json.loads(record.content)
    except (TypeError, ValueError):
        return False
    if not isinstance(arguments, Mapping) or not isinstance(arguments.get("pattern"), str) or not arguments["pattern"].strip():
        return False
    if isinstance(content, Mapping) and isinstance(content.get("result"), Mapping):
        content = content["result"]
    return isinstance(content, Mapping) and content.get("matches") == []


def boundary_participant_source(
    record: EvidenceRecord, endpoint_paths: tuple[str, ...],
    contract_paths: tuple[str, ...], *, not_applicable: bool = False,
    unaffected_diff_paths: tuple[str, ...] = (),
) -> bool:
    if not_applicable and is_retained_empty_repository_search(record):
        return True
    if not record.source_path:
        return False
    if not_applicable and boundary_changed_side_diff(record, unaffected_diff_paths):
        return True
    if endpoint_paths:
        return any(fnmatch.fnmatchcase(record.source_path, pattern) for pattern in endpoint_paths)
    return not any(fnmatch.fnmatchcase(record.source_path, pattern) for pattern in contract_paths)


def boundary_changed_side_diff(record: EvidenceRecord, paths: tuple[str, ...]) -> bool:
    if record.tool != "read_pr_diff" or record.source_path not in paths or record.truncated:
        return False
    hunk = re.search(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@[^\n]*\n", record.content)
    return hunk is not None and any(
        line.startswith(("+", "-")) for line in record.content[hunk.end():].splitlines()
    )


def boundary_source_diagnostic(
    record: EvidenceRecord, expected_head_sha: str | None,
) -> str | None:
    if record.tool not in {"read_file", "read_pr_diff", "read_remote_file", "git_grep", "git_blame"} or (
        not record.source_path and not is_retained_empty_repository_search(record)
    ):
        return "not retained repository source"
    if not record.is_usable_for_coverage or not record.content:
        return "unsuccessful or empty source read"
    if record.truncated:
        return "truncated source read"
    actual_hash = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
    if actual_hash != record.content_hash:
        return "content hash mismatch"
    revision = record.provenance.head_sha
    if not revision:
        return "missing immutable head_sha provenance"
    if expected_head_sha and revision != expected_head_sha:
        return "head_sha provenance mismatch"
    return None


def boundary_citation_repair(
    records: Mapping[str, EvidenceRecord],
    cited_ids: Iterable[str],
    expected_head_sha: str | None,
    matches: Callable[[EvidenceRecord], bool],
    paths: tuple[str, ...],
) -> str:
    """Offer current, in-scope sources without asserting that they prove the claim."""
    def location(record: EvidenceRecord) -> str:
        path = record.source_path or "repository search"
        span = record.source_range or {}
        offset, lines = span.get("offset"), span.get("lines")
        if type(offset) is int and type(lines) is int and lines > 0:
            return f"{path}:{offset}-{offset + lines - 1}"
        try:
            args = json.loads(record.arguments)
        except (TypeError, ValueError):
            return path
        if (isinstance(args, Mapping) and type(args.get("offset")) is int
                and type(args.get("limit")) is int):
            return f"{path} (requested offset {args['offset']}, limit {args['limit']})"
        return path

    invalid = []
    cited_sources = set()
    cited_paths = set()
    for item in cited_ids:
        record = records.get(item)
        if record is None:
            invalid.append(f"{item}: not retained")
            continue
        if matches(record) and record.source_path:
            cited_sources.add(location(record))
            cited_paths.add(record.source_path)
        diagnostic = boundary_source_diagnostic(record, expected_head_sha)
        if diagnostic or not matches(record):
            invalid.append(f"{item}: {diagnostic or 'not eligible for this participant or contract'}")
    options = sorted(
        (record for record in records.values() if boundary_source_diagnostic(record, expected_head_sha) is None
         and matches(record)),
        key=lambda record: (record.source_path not in cited_paths, record.id),
    )[:4]
    detail = ("Rejected citations: " + "; ".join(invalid[:4]) + ". ") if invalid else ""
    if options:
        detail += "Eligible retained options (use only if they support the conclusion): " + "; ".join(
            f"{record.id} at {location(record)}" for record in options
        ) + ". "
    else:
        detail += "No eligible replacement is retained. "
    sources = ", ".join(sorted(cited_sources)[:3] or paths[:3]) or "the participant implementation"
    return detail + (
        "Replace only the evidence_ids if the retained sources support the claim; otherwise leave it unresolved. "
        f"If tools are available and proof is missing, read only the relevant source slice in {sources}."
    )


class ObligationAssessmentLedger:
    """Validate model proposals while retaining controller authority."""

    def __init__(
        self,
        *,
        session_id: str,
        obligations: Iterable[CoverageObligation],
        obligation_ids: Iterable[str],
        expected_head_sha: str | None = None,
    ) -> None:
        if not str(session_id).strip():
            raise ValueError("session_id must be non-empty")
        by_id = {item.id: item for item in obligations}
        owned = tuple(dict.fromkeys(str(item) for item in obligation_ids))
        # Keep session construction total for compatibility callers that only
        # need the semantic prompt. Production controllers still reconcile
        # against the authoritative CoverageLedger before accepting closure.
        for obligation_id in set(owned) - set(by_id):
            by_id[obligation_id] = CoverageObligation(
                obligation_id=obligation_id,
                origin="assignment",
                subject=obligation_id,
                explanation="Inspect the assigned obligation.",
            )
        self.session_id = str(session_id)
        self.expected_head_sha = expected_head_sha
        self._obligations = {item: by_id[item] for item in owned}
        self._handle_to_id = {
            f"O{index}": obligation_id
            for index, obligation_id in enumerate(owned, start=1)
        }
        self._id_to_handle = {
            obligation_id: target
            for target, obligation_id in self._handle_to_id.items()
        }
        self._all_id_to_handle = dict(self._id_to_handle)
        self._assessments = {
            target: ObligationAssessment(target, obligation_id)
            for target, obligation_id in self._handle_to_id.items()
        }

    def handles(self) -> tuple[str, ...]:
        return tuple(self._handle_to_id)

    def replace_owned_obligations(
        self, obligations: Iterable[CoverageObligation], obligation_ids: Iterable[str],
    ) -> None:
        """Apply controller ownership changes without recycling existing short handles."""
        by_id = {item.id: item for item in obligations}
        selected = tuple(dict.fromkeys(obligation_ids))
        if set(selected) - set(by_id):
            raise ValueError("updated ownership contains unknown obligations")
        next_handle = max((int(target[1:]) for target in self._all_id_to_handle.values()), default=0) + 1
        handles = {}
        for oid in selected:
            if oid not in self._all_id_to_handle:
                self._all_id_to_handle[oid] = f"O{next_handle}"
                next_handle += 1
            handles[self._all_id_to_handle[oid]] = oid
        assessments = {}
        for target, oid in handles.items():
            previous = self._assessments.get(target, ObligationAssessment(target, oid))
            obligation = by_id[oid]
            if obligation.follows_owner_paths:
                owned = set(obligation.scope)
                previous = replace(previous,
                    assessed_paths=tuple(path for path in previous.assessed_paths if path in owned),
                    omitted_paths=tuple(path for path in previous.omitted_paths if path in owned),
                )
            assessments[target] = previous
        self._obligations = {oid: by_id[oid] for oid in selected}
        self._handle_to_id = handles
        self._id_to_handle = {oid: target for target, oid in handles.items()}
        self._assessments = assessments

    def obligation_id(self, target: str) -> str | None:
        canonical = self.canonical_target(target)
        return self._handle_to_id.get(canonical) if canonical else None

    def canonical_target(self, target: object) -> str | None:
        """Resolve a short handle or an exact obligation ID owned by this session."""
        value = str(target or "").strip()
        if value in self._handle_to_id:
            return value
        return self._id_to_handle.get(value)

    def assessment(self, target: str) -> ObligationAssessment:
        canonical = self.canonical_target(target)
        try:
            return self._assessments[str(canonical)]
        except KeyError as exc:
            raise KeyError(f"unknown obligation target: {target}") from exc

    def assessments(self) -> tuple[ObligationAssessment, ...]:
        return tuple(self._assessments[target] for target in self._handle_to_id)

    def restore(self, values: Iterable[ObligationAssessment]) -> None:
        restored = {item.target: item for item in values}
        if set(restored) != set(self._handle_to_id) or any(
            restored[target].obligation_id != obligation_id
            for target, obligation_id in self._handle_to_id.items()
        ):
            raise ValueError("assessment snapshot differs from controller targets")
        self._assessments = restored

    def open_targets(self) -> tuple[str, ...]:
        return tuple(
            target for target, assessment in self._assessments.items()
            if assessment.disposition in {
                ObligationDisposition.PENDING,
                ObligationDisposition.PARTIALLY_COVERED,
                ObligationDisposition.UNRESOLVED,
            }
        )

    def consume_next_actions(self, obligation_ids: Iterable[str]) -> None:
        selected = set(str(item) for item in obligation_ids)
        for target, assessment in tuple(self._assessments.items()):
            if assessment.obligation_id not in selected or not assessment.next_actions:
                continue
            # Scheduling must not invalidate the accepted unresolved conclusion.
            self._assessments[target] = replace(assessment, next_actions_consumed=True)

    def explain(self, target: str) -> dict[str, object]:
        assessment = self.assessment(target)
        target = assessment.target
        obligation = self._obligations[assessment.obligation_id]
        return {
            "target": target,
            "objective": obligation.explanation,
            "risk_tier": obligation.risk_tier,
            "required_evidence": list(obligation.required_evidence_categories),
            "scope": list(obligation.scope),
            "seed_hints": list(obligation.seed_hints),
            "disposition": assessment.disposition.value,
            "last_conclusion": assessment.reason,
            "attempt_count": len(assessment.attempts),
            "next_actions": list(assessment.next_actions),
            "assessed_paths": list(assessment.assessed_paths),
            "omitted_paths": list(assessment.omitted_paths),
            "assessment_version": assessment.assessment_version,
            "permitted_dispositions": [item.value for item in ObligationDisposition if item is not ObligationDisposition.PENDING],
        }

    def propose(
        self,
        *,
        target: str,
        disposition: str,
        reason: object,
        evidence_ids: Iterable[object],
        next_actions: Iterable[object] | None = None,
        evidence: EvidenceSnapshot,
        eligible: Callable[[EvidenceRecord, CoverageObligation], bool],
        assessed_paths: Iterable[object] = (),
        omitted_paths: Iterable[object] = (),
    ) -> AssessmentProposalResult:
        target = self.canonical_target(target) or str(target).strip()
        assessment = self._assessments.get(target)
        if assessment is None:
            return AssessmentProposalResult(False, target, None, "unknown or unowned target")
        try:
            proposed = ObligationDisposition(str(disposition).strip().lower())
        except ValueError:
            return AssessmentProposalResult(False, target, None, "invalid disposition")
        if proposed is ObligationDisposition.PENDING:
            return AssessmentProposalResult(False, target, proposed, "pending cannot be proposed")
        conclusion = _bounded(reason, 600)
        proposed_assessed = _paths(assessed_paths)
        proposed_omitted = _paths(omitted_paths)
        retained_ids = tuple(dict.fromkeys(
            str(item).strip() for item in evidence_ids if str(item).strip()
        ))[:20]
        actions = _actions(next_actions or ())
        submitted_actions = actions
        records = {record.id: record for record in evidence.records}
        obligation = self._obligations[assessment.obligation_id]
        component_scoped = bool(
            obligation.owner_component_id
            or obligation.recipe_execution == "independent"
            or obligation.boundary_id
            or obligation.participant_id
            or obligation.evaluator_owned
        )
        owned_paths = tuple(dict.fromkeys(obligation.scope))
        proposed_path_set = set((*proposed_assessed, *proposed_omitted))
        contains_glob = any(
            marker in path for path in proposed_path_set for marker in "*?["
        )
        invalid_paths = proposed_path_set - set(owned_paths)
        if obligation.boundary_id and not obligation.evaluator_owned:
            # Unchanged sources support the boundary conclusion, not changed-file coverage.
            supporting_paths = {
                records[item].source_path for item in retained_ids if item in records
                and eligible(records[item], obligation)
                and boundary_source_diagnostic(records[item], self.expected_head_sha) is None
            }
            invalid_paths = (
                set(proposed_assessed) - set(owned_paths) - supporting_paths
            ) | (set(proposed_omitted) - set(owned_paths))
        overlap = set(proposed_assessed) & set(proposed_omitted)
        accumulated_paths = (
            set(assessment.assessed_paths) | set(proposed_assessed)
        ) - set(proposed_omitted)
        resolved_assessed = tuple(
            path for path in owned_paths if path in accumulated_paths
        ) if component_scoped else proposed_assessed
        resolved_omitted = tuple(
            path for path in owned_paths if path not in accumulated_paths
        ) if component_scoped else proposed_omitted
        supported = proposed in {
            ObligationDisposition.COVERED,
            ObligationDisposition.PARTIALLY_COVERED,
        }
        withdrawal = (
            proposed is ObligationDisposition.PARTIALLY_COVERED
            and not proposed_assessed
            and bool(set(proposed_omitted) & set(assessment.assessed_paths))
        )
        effective = (
            ObligationDisposition.PARTIALLY_COVERED
            if component_scoped
            and proposed is ObligationDisposition.COVERED
            and resolved_omitted
            else proposed
        )
        known_ids = tuple(item for item in retained_ids if item in records)
        unknown_ids = tuple(item for item in retained_ids if item not in records)
        eligible_ids = known_ids
        ignored_ids: tuple[str, ...] = ()
        if supported:
            # This gate checks retained provenance and owner scope, not the truth
            # of the model's group claim or one evidence record per assessed path.
            eligible_ids = tuple(
                item for item in known_ids
                if eligible(records[item], obligation)
            )
            ignored_ids = tuple(
                item for item in known_ids if item not in eligible_ids
            )
        requirement_actions = (
            _missing_requirement_actions(evidence, eligible_ids, obligation)
            if supported else ()
        )
        if requirement_actions:
            effective = ObligationDisposition.PARTIALLY_COVERED
            if next_actions is not None:
                actions = _actions((*actions, *requirement_actions))
        fingerprint = _fingerprint(actions)
        # Checkpoints record incremental state, not scheduler attempts. Even an
        # unchanged remaining action can accompany new evidence or path coverage.
        made_progress = (
            set(resolved_assessed) != set(assessment.assessed_paths)
            or any(
                item not in assessment.evidence_ids
                and records[item].is_usable_for_coverage
                and eligible(records[item], obligation)
                for item in known_ids
            )
        )
        error = ""
        citation_repair = False
        if not conclusion:
            error = "a concise reason is required"
        elif component_scoped and contains_glob:
            error = "component assessments require exact paths, not globs"
        elif component_scoped and invalid_paths:
            error = "assessment paths fall outside owned changed scope"
        elif component_scoped and overlap:
            error = "a path cannot be both assessed and omitted"
        elif obligation.evaluator_owned and proposed in {
            ObligationDisposition.COVERED,
            ObligationDisposition.NOT_APPLICABLE,
            ObligationDisposition.EXHAUSTED,
            ObligationDisposition.BLOCKED,
        }:
            error = "evaluator-owned obligation cannot be closed by a specialist"
        elif (
            component_scoped and owned_paths and supported
            and not proposed_assessed and not withdrawal
        ):
            error = "supported component work requires explicit assessed_paths"
        elif supported and len([item for item in conclusion if item.isalnum()]) < 8:
            error = "supported work requires a substantive reason"
        elif effective in {
            ObligationDisposition.COVERED,
            ObligationDisposition.NOT_APPLICABLE,
        } and actions:
            error = (
                "closed disposition cannot carry next_actions; "
                "use an empty next_actions array"
            )
        elif unknown_ids:
            error = "proposal references unknown retained evidence: " + ", ".join(unknown_ids)
        elif supported and not retained_ids:
            error = "supported work requires retained evidence"
        elif supported and not eligible_ids:
            error = "supported work requires eligible retained evidence"
        elif (
            obligation.boundary_id and obligation.participant_id
            and effective in {ObligationDisposition.COVERED, ObligationDisposition.NOT_APPLICABLE}
            and not any(
                boundary_source_diagnostic(records[item], self.expected_head_sha) is None
                and boundary_participant_source(
                    records[item], obligation.boundary_endpoint_paths,
                    obligation.boundary_contract_paths,
                    not_applicable=effective is ObligationDisposition.NOT_APPLICABLE,
                    unaffected_diff_paths=obligation.boundary_unaffected_diff_paths,
                )
                for item in eligible_ids
            )
        ):
            error = (
                "boundary closure requires usable retained participant source evidence; "
                "inspect and cite " + (", ".join(obligation.boundary_endpoint_paths)
                or "participant implementation outside the boundary contract")
                + " with immutable current-head head_sha provenance"
                + (". No endpoint_paths mapping is configured for this participant; "
                   "the default excludes contract_paths. Use in-scope participant implementation "
                   "evidence, or record the policy/evidence gap if the participant's implementation "
                   "is the contract itself. Do not substitute another participant's implementation."
                   if not obligation.boundary_endpoint_paths else "")
            )
            if effective is ObligationDisposition.NOT_APPLICABLE and obligation.boundary_unaffected_diff_paths:
                error += (". The mapped endpoint is unchanged; no reread is needed to establish that. "
                          "Cite an intact triggering diff and explain why the changed interaction cannot affect it.")
            citation_repair = True
        elif (
            proposed is ObligationDisposition.PARTIALLY_COVERED
            and not resolved_omitted
            and next_actions is not None and not submitted_actions
        ):
            error = (
                "partially_covered with no omitted paths requires a concrete "
                "next action"
            )
        elif (
            proposed is ObligationDisposition.NOT_APPLICABLE
            and obligation.boundary_id
            and not any(
                is_retained_empty_repository_search(records[item]) or
                boundary_changed_side_diff(records[item], obligation.boundary_unaffected_diff_paths) or (
                records[item].is_usable_for_coverage
                and not records[item].truncated
                and eligible(records[item], obligation)
                and (
                    records[item].tool.startswith("read_")
                    or any(marker in records[item].tool for marker in (
                        "search", "grep", "lookup", "inspect", "blame",
                    ))
                    or records[item].tool == "gh_api"
                )
                )
                for item in retained_ids
            )
        ):
            error = (
                "boundary not_applicable requires relevant successful untruncated "
                "retained inspection or search evidence"
            )
        elif (
            proposed is ObligationDisposition.NOT_APPLICABLE
            and obligation.boundary_id
            and any(
                set(record.contradicts) & set(retained_ids)
                or (
                    record.id in retained_ids
                    and set(record.contradicts) & set(records)
                )
                for record in records.values()
            )
        ):
            error = "boundary not_applicable conflicts with retained evidence"
        elif proposed is ObligationDisposition.NOT_APPLICABLE and not obligation.boundary_id and not any(
            records[item].is_usable_for_coverage
            and records[item].source_path in obligation.scope
            for item in retained_ids
        ):
            error = "not_applicable requires changed-state evidence"
        elif proposed is ObligationDisposition.UNRESOLVED and next_actions is not None and not actions:
            error = "unresolved requires a concrete next action"
        elif proposed is ObligationDisposition.UNRESOLVED and next_actions is not None and not made_progress and any(
            item.accepted and item.action_fingerprint == fingerprint
            for item in assessment.attempts
        ):
            error = (
                "unresolved requires new eligible retained evidence, changed assessed "
                "paths, or a novel next action"
            )
        if component_scoped and (contains_glob or invalid_paths or overlap):
            rejected = invalid_paths | overlap | {
                path for path in proposed_path_set if any(marker in path for marker in "*?[")
            }
            error += "; invalid entries: " + "; ".join(
                name + "=" + json.dumps([path for path in paths if path in rejected][:12])
                for name, paths in (("assessed_paths", proposed_assessed), ("omitted_paths", proposed_omitted))
            )
            error += "; allowed owned changed paths=" + json.dumps(owned_paths[:20])
            if len(owned_paths) > 20:
                error += f" (first 20 of {len(owned_paths)}; see assigned scope for the rest)"
            error += ". Supporting reads outside this inventory are evidence, not changed-path coverage."
        if (obligation.participant_id and effective in {
                ObligationDisposition.COVERED, ObligationDisposition.NOT_APPLICABLE,
            } and (citation_repair or error.startswith((
                "proposal references unknown retained evidence:", "supported work requires retained evidence",
                "supported work requires eligible retained evidence",
            )))):
            citation_repair = True
            error += ". " + boundary_citation_repair(
                records, retained_ids, self.expected_head_sha,
                lambda record: boundary_participant_source(
                    record, obligation.boundary_endpoint_paths, obligation.boundary_contract_paths,
                    not_applicable=effective is ObligationDisposition.NOT_APPLICABLE,
                    unaffected_diff_paths=obligation.boundary_unaffected_diff_paths,
                ) and eligible(record, obligation),
                obligation.boundary_endpoint_paths,
            )
        attempt = ObligationAttempt(
            target=target, disposition=effective, reason=conclusion,
            evidence_ids=retained_ids, next_actions=actions,
            action_fingerprint=fingerprint, accepted=not error,
            validation_reason=error or "accepted",
            evidence_before_count=len(assessment.evidence_ids),
            evidence_after_count=len(eligible_ids),
            assessed_paths=(resolved_assessed if not error else proposed_assessed),
            omitted_paths=(resolved_omitted if not error else proposed_omitted),
            assessment_version=(
                assessment.assessment_version
                if error else assessment.assessment_version + 1
            ),
        )
        attempts = (*assessment.attempts, attempt)[-12:]
        if error:
            self._assessments[target] = ObligationAssessment(
                **{**assessment.__dict__, "attempts": attempts}
            )
            return AssessmentProposalResult(
                False, target, proposed, error,
                eligible_ids, ignored_ids, citation_repair,
            )
        self._assessments[target] = ObligationAssessment(
            target=target, obligation_id=assessment.obligation_id,
            disposition=effective, reason=conclusion,
            evidence_ids=(
                tuple(dict.fromkeys((*assessment.evidence_ids, *eligible_ids)))
                if component_scoped else eligible_ids
            ),
            next_actions=actions, attempts=attempts,
            assessed_paths=resolved_assessed, omitted_paths=resolved_omitted,
            assessment_version=assessment.assessment_version + 1,
        )
        return AssessmentProposalResult(
            True, target, effective, "accepted",
            eligible_ids, ignored_ids,
        )
