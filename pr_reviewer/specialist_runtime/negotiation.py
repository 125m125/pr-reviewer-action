"""Validate bounded follow-up proposals without transferring controller authority."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from math import isfinite
import re
from typing import Any

from .assignments import Assignment
from .coverage import CoverageSnapshot, SessionOwnership
from .investigations import Investigation
from .obligation_assessment import ObligationAssessment, ObligationDisposition
from .web_evidence import RepositoryAccessRequest, SourceAccessRequest
from .types import (
    CHECKPOINT_TURN_RESERVE as _CHECKPOINT_TURN_RESERVE,
    CoverageObligation,
    InvestigationLead,
    InvestigationLeadStatus,
    ObligationStatus,
    SessionCheckpoint,
    SpecialistAssignment,
)


_ACTION_KINDS = frozenset({"resume", "consult", "new_session", "record_unknown"})
_ACTION_ALIASES = {
    "record-unknown": "record_unknown",
    "new-session": "new_session",
}
_ACTION_RANK = {"resume": 0, "consult": 1, "new_session": 2, "record_unknown": 3}
_ACTION_FIELDS = frozenset({
    "kind", "session_id", "obligation_ids", "lead_ids", "expected_evidence",
    "estimated_turns", "reason",
})
_RISK_RANK = {"critical": 0, "high": 1, "normal": 2, "low": 3}
_QUESTION_DISPOSITIONS = {ObligationDisposition.EXHAUSTED, ObligationDisposition.BLOCKED}
_QUESTION_STATUSES = {ObligationStatus.EXHAUSTED, ObligationStatus.BLOCKED}
_OPEN_STATUSES = {ObligationStatus.PENDING, ObligationStatus.UNRESOLVED, ObligationStatus.PARTIALLY_COVERED}


def _non_executable_action(action: str) -> bool:
    # Checkpoint summaries sometimes put an explicit blocker in next_action.
    if re.match(r"\s*blocked\s*:", action, re.IGNORECASE):
        return True
    # Only explicit human interaction or remediation: inspecting intent/history
    # and checking evidence for a candidate remain executable review work.
    return action.startswith("Policy configuration blocked:") or bool(re.match(
        r"\s*(?:remove|delete|replace|change|restore|update)\b.{1,240}\bthen\s+"
        r"(?:re-?run|run)\b.{0,80}\btests?\b", action, re.IGNORECASE,
    )) or bool(re.match(
        r"\s*(?:confirm\s+with|ask|contact|consult\s+with|obtain\s+approval\s+from)\s+"
        r"(?:the\s+)?(?:change\s+|PR\s+)?(?:author|maintainer|owner|human)\b",
        action, re.IGNORECASE,
    )) or bool(re.match(
        r"\s*(?:(?:fix|repair)\s+(?:the\s+)?(?:reported\s+|identified\s+)?"
        r"(?:defect|bug|issue|code)\b|"
        r"(?:fix|repair)\s+(?:candidate\s+)?C\d+\b|"
        r"resolve\s+(?:candidate\s+)?C\d+\s*(?:\(|by\s+)"
        r"\s*(?:restore|replace|change|fix|repair)\b|"
        r"wait\s+for\s+.{0,100}\b(?:fixed|repaired|merged)\b)",
        action, re.IGNORECASE,
    ))


def _assignment_id(assignment: Assignment | SpecialistAssignment) -> str:
    return str(
        assignment.id if isinstance(assignment, Assignment)
        else assignment.assignment_id
    ).strip()


def _assignment_ownership(
    assignment: Assignment | SpecialistAssignment,
    obligation_by_id: Mapping[str, CoverageObligation],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    primary = set(assignment.primary_obligation_ids)
    if isinstance(assignment, SpecialistAssignment):
        return (
            tuple(sorted(primary)), (),
            tuple(sorted(assignment.independent_obligation_ids)),
        )
    assigned = set(assignment.obligation_ids)
    non_primary = assigned - primary
    independent = {
        obligation_id for obligation_id in assigned
        if obligation_id in obligation_by_id
        and obligation_by_id[obligation_id].requires_independent_verification
    }
    return (
        tuple(sorted(primary)),
        tuple(sorted(non_primary)),
        tuple(sorted(independent)),
    )


class NegotiationError(ValueError):
    """A negotiator proposal exceeded its bounded advisory authority."""

    def __init__(self, errors: tuple[str, ...] | list[str] | str) -> None:
        self.errors = (errors,) if isinstance(errors, str) else tuple(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class SessionResources:
    """Detached remaining budget and lease for one existing session."""

    session_id: str
    remaining_model_turns: int
    lease_remaining_sec: float
    remaining_tool_calls: int
    retained_evidence_count: int = 0
    advertised_tools: tuple[str, ...] = ()
    allowed_diff_paths: tuple[str, ...] = ()
    historical_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id must be non-empty")
        if (
            isinstance(self.remaining_model_turns, bool)
            or not isinstance(self.remaining_model_turns, int)
            or self.remaining_model_turns < 0
        ):
            raise ValueError("remaining_model_turns must be a non-negative integer")
        if (
            isinstance(self.remaining_tool_calls, bool)
            or not isinstance(self.remaining_tool_calls, int)
            or self.remaining_tool_calls < 0
        ):
            raise ValueError("remaining_tool_calls must be a non-negative integer")
        if (
            isinstance(self.retained_evidence_count, bool)
            or not isinstance(self.retained_evidence_count, int)
            or self.retained_evidence_count < 0
        ):
            raise ValueError("retained_evidence_count must be a non-negative integer")
        if not isfinite(self.lease_remaining_sec) or self.lease_remaining_sec < 0:
            raise ValueError("lease_remaining_sec must be non-negative and finite")
        if any(not isinstance(item, str) or not item.strip() for item in self.advertised_tools):
            raise ValueError("advertised_tools must contain non-empty strings")


@dataclass(frozen=True)
class NegotiationState:
    """Immutable controller-owned facts available to proposal validation."""

    obligations: tuple[CoverageObligation, ...]
    coverage: CoverageSnapshot
    assignments: tuple[Assignment | SpecialistAssignment, ...]
    checkpoints: tuple[SessionCheckpoint, ...]
    session_ownership: tuple[SessionOwnership, ...]
    session_resources: tuple[SessionResources, ...]
    remaining_deadline_sec: float
    seconds_per_turn: float
    current_session_count: int
    max_sessions: int
    followup_sessions_started: int
    max_followup_sessions: int
    new_session_turns_remaining: int
    new_session_turn_cap: int
    new_session_lease_remaining_sec: float
    new_session_tool_call_cap: int
    excluded_obligation_ids: tuple[str, ...] = ()
    investigation_leads: tuple[InvestigationLead, ...] = ()
    investigations_only: bool = False
    changed_files: tuple[str, ...] | None = None
    source_access_requests: tuple[SourceAccessRequest | RepositoryAccessRequest, ...] = ()
    attempted_obligation_actions: frozenset[tuple[str, str]] = frozenset()
    pending_obligation_actions: tuple[tuple[str, tuple[str, ...]], ...] = ()
    investigations: tuple[Investigation, ...] = ()
    eligible_investigation_ids: frozenset[str] = frozenset()
    delegated_investigation_ids: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        obligation_ids = [item.id for item in self.obligations]
        assignment_ids = [_assignment_id(item) for item in self.assignments]
        ownership_session_ids = [item.session_id for item in self.session_ownership]
        resource_ids = [item.session_id for item in self.session_resources]
        checkpoint_ids = [item.session_id for item in self.checkpoints]
        if len(set(obligation_ids)) != len(obligation_ids):
            raise ValueError("obligation ids must be unique")
        if len(set(assignment_ids)) != len(assignment_ids):
            raise ValueError("assignment ids must be unique")
        if len(set(ownership_session_ids)) != len(ownership_session_ids):
            raise ValueError("session ownership ids must be unique")
        if len(set(resource_ids)) != len(resource_ids):
            raise ValueError("session resource ids must be unique")
        if len(set(checkpoint_ids)) != len(checkpoint_ids):
            raise ValueError("checkpoint session ids must be unique")
        lead_ids = [item.lead_id for item in self.investigation_leads]
        if len(set(lead_ids)) != len(lead_ids):
            raise ValueError("investigation lead ids must be unique")
        coverage_ids = [item[0] for item in self.coverage.obligation_statuses]
        if len(set(coverage_ids)) != len(coverage_ids):
            raise ValueError("coverage obligation ids must be unique")
        unknown_coverage = sorted(set(coverage_ids) - set(obligation_ids))
        if unknown_coverage:
            raise ValueError("coverage contains unknown obligations: " + ", ".join(unknown_coverage))
        unknown_exclusions = sorted(set(self.excluded_obligation_ids) - set(obligation_ids))
        if unknown_exclusions:
            raise ValueError(
                "excluded obligations are unknown: " + ", ".join(unknown_exclusions)
            )
        assignment_by_id = {
            _assignment_id(item): item for item in self.assignments
        }
        obligation_by_id = {item.id: item for item in self.obligations}
        for ownership in self.session_ownership:
            assignment = assignment_by_id.get(ownership.assignment_id)
            if assignment is None:
                raise ValueError("session ownership must reference an existing assignment")
            expected_primary, expected_secondary, expected_independent = _assignment_ownership(
                assignment, obligation_by_id
            )
            if tuple(sorted(ownership.primary_obligation_ids)) != expected_primary:
                raise ValueError("session primary ownership differs from its assignment")
            if tuple(sorted(ownership.secondary_obligation_ids)) != expected_secondary:
                raise ValueError("session secondary ownership differs from its assignment")
            if tuple(sorted(ownership.independent_obligation_ids)) != expected_independent:
                raise ValueError("session independent ownership differs from its assignment")
        if set(resource_ids) - set(ownership_session_ids):
            raise ValueError("session resources must belong to durable session ownership")
        if set(checkpoint_ids) - set(ownership_session_ids):
            raise ValueError("checkpoints must belong to durable session ownership")
        numeric_counts = (
            self.current_session_count, self.max_sessions,
            self.followup_sessions_started, self.max_followup_sessions,
            self.new_session_turns_remaining,
            self.new_session_turn_cap,
            self.new_session_tool_call_cap,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in numeric_counts):
            raise ValueError("session counts and remaining turns must be non-negative integers")
        if self.current_session_count < len(self.session_ownership):
            raise ValueError("current_session_count cannot be smaller than durable sessions")
        if self.current_session_count > self.max_sessions:
            raise ValueError("current_session_count cannot exceed max_sessions")
        if self.followup_sessions_started > self.max_followup_sessions:
            raise ValueError("followup_sessions_started cannot exceed max_followup_sessions")
        for name in (
            "remaining_deadline_sec", "seconds_per_turn", "new_session_lease_remaining_sec",
        ):
            value = getattr(self, name)
            if not isfinite(value) or value < 0:
                raise ValueError(f"{name} must be non-negative and finite")
        if self.seconds_per_turn == 0:
            raise ValueError("seconds_per_turn must be positive")


@dataclass(frozen=True)
class NegotiationAction:
    """One validated, controller-feasible advisory action."""

    kind: str
    obligation_ids: tuple[str, ...]
    expected_evidence: tuple[str, ...]
    estimated_turns: int
    reason: str
    expected_coverage_gain: int
    lead_ids: tuple[str, ...] = ()
    session_id: str | None = None
    resolution_policies: tuple[tuple[str, str], ...] = ()
    question: str = ""
    pending_actions: tuple[str, ...] | None = None
    investigation_id: str = ""
    action_revision: int = 0
    merge_into: str = ""
    target_revision: int = 0

    @property
    def resolution_policy(self) -> str | None:
        policies = {policy for _, policy in self.resolution_policies}
        return next(iter(policies)) if len(policies) == 1 else None


@dataclass(frozen=True)
class NegotiationProposal:
    """Stable immutable collection of validated follow-up actions."""

    actions: tuple[NegotiationAction, ...]
    deferred: tuple[NegotiationAction, ...] = ()


def compact_negotiation_context(state: NegotiationState) -> dict[str, object]:
    """Project controller state into a small, model-facing target catalogue.

    The model only needs to choose *which* unresolved target and *what kind* of
    bounded action to take.  Obligation/session IDs, evidence categories and
    budgets remain controller-owned and are deliberately omitted from this
    projection.
    """
    obligations = _negotiable_obligations(state)
    assessments = _assessment_by_obligation(state)
    pending = dict(state.pending_obligation_actions)
    ownership = tuple(state.session_ownership)
    resources = {item.session_id: item for item in state.session_resources}
    checkpoints = {item.session_id: item for item in state.checkpoints}
    targets: list[dict[str, object]] = []
    for index, item in enumerate(obligations, start=1):
        assessment = assessments.get(item.id)
        owners = tuple(
            owner for owner in ownership if item.id in owner.obligation_ids
        )
        owner_checkpoints = tuple(
            checkpoints[owner.session_id]
            for owner in owners if owner.session_id in checkpoints
        )
        next_actions = () if state.investigations_only else _next_actions(item, assessment, state)
        settled_question = assessment is not None and assessment.disposition in _QUESTION_DISPOSITIONS
        has_novel_action = not state.investigations_only and (
            assessment is None
            or (
                (settled_question or assessment.disposition in {
                    ObligationDisposition.PENDING,
                    ObligationDisposition.UNRESOLVED,
                    ObligationDisposition.PARTIALLY_COVERED,
                })
                and bool(next_actions)
            )
        )
        actions = [] if settled_question else ["record_unknown"]
        if has_novel_action and state.current_session_count < state.max_sessions and (
            state.followup_sessions_started < state.max_followup_sessions
            and state.new_session_turns_remaining > 0
            and state.new_session_tool_call_cap > 0
        ):
            actions.append("new_session")
        owner_actions = []
        for owner in owners if has_novel_action else ():
            resource = resources.get(owner.session_id)
            if (
                resource is None
                or resource.remaining_model_turns <= _CHECKPOINT_TURN_RESERVE
            ):
                continue
            if resource.remaining_tool_calls <= 0:
                continue
            if resource.lease_remaining_sec < state.seconds_per_turn:
                continue
            owner_actions.append(
                "resume" if item.id in owner.primary_obligation_ids else "consult"
            )
        for action in ("resume", "consult"):
            if action in owner_actions:
                actions.insert(0, action)
        if ((item.id in pending or _obligation_investigations(state, item.id))
                and len(actions) > 1 and "record_unknown" in actions):
            actions.remove("record_unknown")
        if not actions:
            continue
        checkpoint_summary = next((
            " ".join(checkpoint.working_summary.split())[:1_200]
            for checkpoint in owner_checkpoints
            if checkpoint.working_summary.strip()
        ), "")
        assessment_delta = (
            assessment.attempts[-1].evidence_delta
            if assessment is not None and assessment.attempts else 0
        )
        retained_evidence_count = max(
            (
                resources[owner.session_id].retained_evidence_count
                for owner in owners if owner.session_id in resources
            ),
            default=0,
        )
        targets.append({
            "handle": f"U{index}",
            "risk_tier": item.risk_tier,
            "subject": item.subject,
            **({"boundary_change_scope": item.boundary_change_scope} if item.boundary_change_scope else {}),
            "summary": (
                assessment.reason if assessment is not None and assessment.reason else
                checkpoint_summary or
                f"Investigate the {item.risk_tier}-risk obligation concerning {item.subject}."
            ),
            "allowed_actions": tuple(actions),
            "last_conclusion": assessment.reason if assessment is not None else "",
            "attempt_count": len(assessment.attempts) if assessment is not None else 0,
            "evidence_delta": assessment_delta,
            "retained_evidence_count": retained_evidence_count,
            "next_actions": next_actions,
            "blocked_sources": tuple(
                request.as_dict() for request in state.source_access_requests
                if request.obligation_id == item.id
            ),
        })
    boundary_scopes = {
        f"boundary:{item.boundary_id}": item.boundary_change_scope
        for item in state.obligations if item.evaluator_owned and item.boundary_change_scope
    }
    reserved_delegations = _reserved_delegation_lead_ids(state)
    for handle, lead in _compact_target_leads(state).items():
        tracked = _lead_investigation(state, lead.lead_id)
        route_blocked = tracked is not None and any(
            _blocked_source_action(lead.next_action, obligation_id, state)
            for obligation_id in tracked.obligation_ids
        )
        allowed_actions = ["record_unknown"]
        if route_blocked or _non_executable_action(lead.next_action):
            pass
        elif lead.lead_id in reserved_delegations:
            if (
                state.new_session_turns_remaining > 0
                and state.new_session_tool_call_cap > 0
            ):
                allowed_actions.insert(0, "new_session")
        else:
            capable_sessions = _capable_lead_sessions(lead, state)
            origin = lead.assigned_session_id or lead.origin_session_id
            prefer_owner = (lead.kind == "review_thread" and not lead.attempt_count and bool(lead.evidence_ids)
                            and origin == lead.origin_session_id and origin in capable_sessions)
            if origin in capable_sessions:
                allowed_actions.insert(0, "resume")
            if not prefer_owner and any(session_id != origin for session_id in capable_sessions):
                allowed_actions.insert(0, "consult")
            # A fresh assignment can authorize the lead's paths even when no
            # existing session has that scope or any exploration turns left.
            capability_available = _lead_has_tools(lead, ()) or any(
                _lead_has_tools(lead, resource.advertised_tools)
                for resource in state.session_resources
            )
            if (
                not prefer_owner and capability_available
                and state.current_session_count < state.max_sessions
                and state.followup_sessions_started < state.max_followup_sessions
                and state.new_session_turns_remaining > 0
                and state.new_session_tool_call_cap > 0
            ):
                insert_at = max(0, len(allowed_actions) - 1)
                allowed_actions.insert(insert_at, "new_session")
        targets.append({
            "handle": handle,
            **({"action_revision": tracked.revision} if tracked is not None else {}),
            "risk_tier": min(
                (item.risk_tier for item in state.obligations if tracked and item.id in tracked.obligation_ids),
                key=lambda risk: _RISK_RANK.get(risk, 2), default="normal",
            ),
            "subject": lead.affected_paths[0] if lead.affected_paths else "investigation lead",
            **({"cross_assignment_paths": lead.affected_paths} if tracked and any(
                isinstance(item, Assignment) and item.id == tracked.owner_assignment_id
                and not set(lead.affected_paths).issubset(item.owned_changed_paths)
                for item in state.assignments
            ) else {}),
            "summary": lead.summary,
            **({"reported_candidates": len(lead.candidate_ids)} if lead.candidate_ids else {}),
            **({"supporting_paths": lead.supporting_paths} if lead.supporting_paths else {}),
            **({"boundary_change_scope": boundary_scopes[lead.lead_id]} if lead.lead_id in boundary_scopes else {}),
            "allowed_actions": tuple(dict.fromkeys(allowed_actions)),
            "last_conclusion": lead.resolution_reason or lead.last_outcome,
            "attempt_count": lead.attempt_count,
            "evidence_delta": lead.last_evidence_delta,
            "retained_evidence_count": len(lead.evidence_ids),
            "next_actions": () if route_blocked or _non_executable_action(lead.next_action) else (lead.next_action,),
            "required_capability": lead.required_capability,
        })
    has_feasible_high_risk = any(
        target["risk_tier"] in {"high", "critical"}
        and any(
            action != "record_unknown"
            for action in target["allowed_actions"]
        )
        for target in targets
    )
    if has_feasible_high_risk:
        admissible: list[dict[str, object]] = []
        for target in targets:
            if target["risk_tier"] not in {"high", "critical"}:
                admissible.append(target)
                continue
            actions = tuple(
                action for action in target["allowed_actions"]
                if action != "record_unknown"
            )
            if actions:
                admissible.append({**target, "allowed_actions": actions})
        targets = admissible
    # Apply risk and capability filters before offering any bookkeeping.
    # Keep actions scoped to visible, unreserved specialist questions.
    delegated = {item for _, item in state.delegated_investigation_ids}
    ordinary = {item.investigation_id: item for item in state.investigations
                if item.can_consolidate and item.investigation_id not in delegated}
    owners: dict[str, list[dict]] = {}
    for row in targets:
        if (item := ordinary.get(row["handle"])) is not None:
            owners.setdefault(item.owner_assignment_id, []).append(row)
    for group in owners.values():
        for row in group:
            row["allowed_actions"] += ("dismiss",)
            if len(group) > 1:
                row["allowed_actions"] += ("merge",)
                item = ordinary[row["handle"]]
                reference = re.match(r"^(I\d+)\b", item.question.strip())
                if reference and any(peer is not row and peer["handle"] == reference[1]
                                     for peer in group):
                    row["compare_before_scheduling"] = reference[1]
                row["merge_group"] = group[0]["handle"]
                row["merge_targets"] = tuple(peer["handle"] for peer in group if peer is not row)
    open_paths = {
        path for item in obligations for path in item.scope
    } | {
        path for lead in _negotiable_leads(state) for path in lead.affected_paths
    }
    covered_ids = {
        key for key, status in state.coverage.obligation_statuses
        if status is ObligationStatus.COVERED
    }
    admitted_evidence = dict(state.coverage.evidence_by_obligation)
    related_completed = []
    for item in state.obligations:
        assessment = assessments.get(item.id)
        if (item.id not in covered_ids or assessment is None
                or assessment.disposition is not ObligationDisposition.COVERED):
            continue
        assessed = assessment.assessed_paths or (item.scope if len(item.scope) == 1 else ())
        paths = tuple(path for path in assessed if path in open_paths and path in item.scope)
        evidence_ids = tuple(key for key in assessment.evidence_ids
                             if key in admitted_evidence.get(item.id, ()))
        if not paths or not evidence_ids:
            continue
        related_completed.append({
            "subject": item.subject[:200],
            "paths": paths[:3],
            "conclusion": assessment.reason[:450],
            "retained_evidence_ids": evidence_ids[:3],
        })
        if len(related_completed) == 6:
            break
    recent = [
        {"id": item.investigation_id, "question": item.question[:200], "status": item.status,
         "result": (item.scheduler_reason or item.conclusion)[:240]}
        for item in reversed(state.investigations)
        if item.status != "open" and open_paths.intersection(item.affected_paths)
    ][:8]
    return {
        "protocol": "choose exactly one action for one target handle",
        **({"recent_investigation_outcomes": tuple(recent)} if recent else {}),
        "targets": tuple(targets),
        **({"related_completed_checks": tuple(related_completed)} if related_completed else {}),
    }


def _assessment_by_obligation(
    state: NegotiationState,
) -> dict[str, ObligationAssessment]:
    owned = {owner.session_id: owner.obligation_ids for owner in state.session_ownership}
    result: dict[str, ObligationAssessment] = {}
    for checkpoint in state.checkpoints:
        for item in checkpoint.obligation_assessments:
            if isinstance(item, ObligationAssessment) and item.obligation_id in owned[checkpoint.session_id]:
                result[item.obligation_id] = item
    return result


def _blocked_source_action(
    action: str, obligation_id: str, state: NegotiationState,
) -> bool:
    # ponytail: match explicit source identities, not arbitrary prose semantics;
    # structured action dependencies can replace this when the protocol has them.
    local_route = bool(re.match(
        r"\s*(?:read|inspect|check|review|compare)\s+(?:the\s+)?"
        r"(?:(?:local|retained|vendored|installed)\b|node_modules/)",
        action, re.IGNORECASE,
    )) and not re.search(r"\b(?:fetch|download|retrieve|request)\b", action, re.IGNORECASE)
    if local_route:
        return False
    external_route = bool(re.search(
        r"\b(?:authoritative|upstream|remote|external|docs|documentation|source)\b",
        action, re.IGNORECASE,
    ))
    for request in state.source_access_requests:
        if request.obligation_id != obligation_id:
            continue
        if isinstance(request, RepositoryAccessRequest):
            identities = (request.repository,)
            if external_route and not local_route:
                identities += (request.repository.rsplit("/", 1)[-1],)
        else:
            host = request.host.removeprefix("www.")
            identities = (request.candidate_url, host)
            if external_route and not local_route:
                name = host.removeprefix("docs.").removeprefix("api.").split(".")[0]
                identities += (name,)
        if any(
            identity and re.search(r"(?<![\w-])" + re.escape(identity) + r"(?![\w-])",
                                  action, re.IGNORECASE)
            for identity in identities
        ):
            return True
    return False


def _next_actions(
    obligation: CoverageObligation, assessment: ObligationAssessment | None,
    state: NegotiationState,
) -> tuple[str, ...]:
    if assessment is None:
        return ()
    actions = _proposed_actions(obligation.id, assessment, state)
    if (
        assessment.disposition in _QUESTION_DISPOSITIONS
        or obligation.id in dict(state.pending_obligation_actions)
        or any(request.obligation_id == obligation.id for request in state.source_access_requests)
    ):
        changed = set(state.changed_files if state.changed_files is not None else obligation.scope)
        omitted = changed.intersection(obligation.scope, assessment.omitted_paths)
        actions = (*actions, *(f"Inspect unassessed changed path: {path}"
                              for path in assessment.omitted_paths if path in omitted))
    elif assessment.omitted_paths:
        actions = (*actions, "Inspect unassessed changed paths: " + ", ".join(assessment.omitted_paths[:20]))
    return _filter_actions(obligation.id, actions, state)[:20]


def _proposed_actions(
    obligation_id: str, assessment: ObligationAssessment, state: NegotiationState,
) -> tuple[str, ...]:
    questions = _obligation_investigations(state, obligation_id)
    if questions:
        return tuple(item.next_action for item in questions
                     if item.investigation_id in state.eligible_investigation_ids)
    # A checkpoint about one question can replace the earlier checkpoint
    # without restating the other options the controller accepted.
    prior = dict(state.pending_obligation_actions).get(obligation_id, ())
    return (*prior, *(assessment.next_actions if not assessment.next_actions_consumed else ()))


def _filter_actions(
    obligation_id: str, actions: tuple[str, ...], state: NegotiationState,
) -> tuple[str, ...]:
    return tuple(
        action for action in dict.fromkeys(" ".join(item.split()) for item in actions)
        if action and action != "candidate_updates"
        and (obligation_id, action.casefold()) not in state.attempted_obligation_actions
        and not _non_executable_action(action)
        and not _blocked_source_action(action, obligation_id, state)
    )


def _negotiable_obligations(
    state: NegotiationState,
) -> tuple[CoverageObligation, ...]:
    statuses = dict(state.coverage.obligation_statuses)
    assessments = _assessment_by_obligation(state)
    excluded = frozenset(state.excluded_obligation_ids)
    split_obligation_ids = {
        obligation_id
        for assignment in state.assignments
        if isinstance(assignment, Assignment)
        and assignment.parent_assignment_id is not None
        for obligation_id in assignment.obligation_ids
    }
    managed = {obligation_id for lead in state.investigation_leads if lead.kind == "obligation_action"
               if (tracked := _lead_investigation(state, lead.lead_id)) is not None
               for obligation_id in tracked.obligation_ids}

    def eligible(item: CoverageObligation) -> bool:
        status = statuses.get(item.id, ObligationStatus.PENDING)
        assessment = assessments.get(item.id)
        if status not in _OPEN_STATUSES | _QUESTION_STATUSES:
            return False
        if assessment is not None and assessment.disposition in _QUESTION_DISPOSITIONS:
            return bool(_next_actions(item, assessment, state))
        return status in _OPEN_STATUSES and (
            item.id in split_obligation_ids or assessment is None
            or assessment.disposition not in {
                ObligationDisposition.COVERED, ObligationDisposition.NOT_APPLICABLE,
            }
        )

    return tuple(sorted(
        (
            item for item in state.obligations
            if item.id not in excluded and item.id not in managed
            and item.mandatory
            and not item.evaluator_owned
            and item.required_evidence_categories
            and eligible(item)
        ),
        key=lambda item: (_RISK_RANK.get(item.risk_tier, 2), item.id),
    ))


def _negotiable_leads(state: NegotiationState) -> tuple[InvestigationLead, ...]:
    return tuple(sorted(
        (
            item for item in state.investigation_leads
            if item.status in {
                InvestigationLeadStatus.OPEN,
                InvestigationLeadStatus.SCHEDULED,
            }
            and (((tracked := _lead_investigation(state, item.lead_id)) is None
                  and (not state.investigations_only or item.kind == "review_thread"))
                 or (tracked is not None and tracked.investigation_id in state.eligible_investigation_ids
                     and not any(
                         investigation_id == tracked.investigation_id and item.lead_id != lead_id
                         for lead_id, investigation_id in state.delegated_investigation_ids
                     )))
        ),
        # Historical leads are queued in relevance order by the controller.
        key=lambda item: (item.kind == "review_thread", "" if item.kind == "review_thread" else item.lead_id),
    ))


def _reserved_delegation_lead_ids(
    state: NegotiationState,
) -> frozenset[str]:
    assignments = {
        _assignment_id(item): item for item in state.assignments
    }
    return frozenset(
        lead.lead_id for lead in state.investigation_leads
        if lead.kind == "delegation"
        and lead.child_assignment_id in assignments
        and isinstance(assignments[lead.child_assignment_id], Assignment)
        and assignments[lead.child_assignment_id].model_turn_limit == 0
    )


def _required_tools(capability: str) -> frozenset[str]:
    return {
        "none": frozenset(),
        "repository": frozenset({"read_file", "read_pr_diff", "git_grep"}),
        "tests": frozenset({"read_test_results"}),
        "web": frozenset({
            "web_search", "web_fetch", "web_fetch_search_result",
        }),
    }.get(capability, frozenset({"__unsupported__"}))


def _lead_has_tools(lead: InvestigationLead, advertised_tools: tuple[str, ...]) -> bool:
    if lead.kind == "review_thread":
        return "read_file" in advertised_tools
    if lead.supporting_paths and "read_file" not in advertised_tools:
        return False
    required = _required_tools(lead.required_capability)
    return not required or bool(required.intersection(advertised_tools))


def _capable_lead_sessions(
    lead: InvestigationLead, state: NegotiationState,
) -> tuple[str, ...]:
    required_diff_paths = set(lead.affected_paths)
    if state.changed_files is not None:
        # Unchanged supporting sources use read_file, not the scoped PR diff.
        required_diff_paths.intersection_update(state.changed_files)
    tracked = _lead_investigation(state, lead.lead_id)
    boundary_gap = tracked.source_key if tracked and tracked.source_key[:1] == ("boundary",) else ()
    if boundary_gap:
        assignments = {_assignment_id(item): item for item in state.assignments}
        owners = {item.session_id: assignments.get(item.assignment_id) for item in state.session_ownership}
    result = []
    for resource in sorted(state.session_resources, key=lambda item: item.session_id):
        if resource.remaining_model_turns <= _CHECKPOINT_TURN_RESERVE:
            continue
        if resource.remaining_tool_calls <= 0:
            continue
        if resource.lease_remaining_sec < state.seconds_per_turn:
            continue
        if (lead.kind == "review_thread" and resource.historical_paths
                and not set(lead.affected_paths).issubset(resource.historical_paths)):
            continue
        if not _lead_has_tools(lead, resource.advertised_tools):
            continue
        if not required_diff_paths.issubset(resource.allowed_diff_paths):
            continue
        if tracked and tracked.source_key[:1] == ("question",):
            # Tool access (e.g. shared lockfiles) does not confer ownership.
            owner = next((row.assignment_id for row in state.session_ownership
                          if row.session_id == resource.session_id), None)
            assigned = next((a for a in state.assignments if _assignment_id(a) == owner), None)
            if isinstance(assigned, Assignment) and not required_diff_paths.issubset(
                    assigned.owned_changed_paths or assigned.seed_paths):
                continue
        if boundary_gap:
            assignment = owners.get(resource.session_id)
            if not isinstance(assignment, Assignment):
                continue
            participant = boundary_gap[3]
            if participant:
                if assignment.owner_component_id != participant:
                    continue
            elif not any(item.lead_id == lead.lead_id for item in assignment.investigation_leads):
                continue
        result.append(resource.session_id)
    return tuple(result)


def _string_list(value: Any, field: str, errors: list[str]) -> tuple[str, ...]:
    if not isinstance(value, list):
        errors.append(f"{field} must be an array")
        return ()
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{field} must contain non-empty strings")
            continue
        result.append(item.strip())
    if not result:
        errors.append(f"{field} must not be empty")
    if len(set(result)) != len(result):
        errors.append(f"{field} must not contain duplicates")
    return tuple(sorted(set(result)))


def _normalise_action_kind(value: Any, *, errors: list[str]) -> str | None:
    if not isinstance(value, str):
        return None
    kind = value.strip()
    normalised = _ACTION_ALIASES.get(kind, kind)
    if normalised != kind:
        errors.append(f"normalized action kind alias {kind!r} to {normalised!r}")
    if normalised not in _ACTION_KINDS:
        return None
    return normalised


def _compact_target_obligations(
    state: NegotiationState,
) -> dict[str, CoverageObligation]:
    obligations = _negotiable_obligations(state)
    return {f"U{index}": item for index, item in enumerate(obligations, start=1)}


def _obligation_investigations(state: NegotiationState, obligation_id: str) -> tuple[Investigation, ...]:
    return tuple(item for item in state.investigations
                 if item.source_key[:1] == ("obligation",) and obligation_id in item.obligation_ids)


def _lead_investigation(state: NegotiationState, lead_id: str) -> Investigation | None:
    delegated_id = next((investigation_id for key, investigation_id in state.delegated_investigation_ids
                         if key == lead_id), None)
    lead = next((item for item in state.investigation_leads if item.lead_id == lead_id), None)
    mapped_id = lead.investigation_id if lead else ""
    return next((item for item in state.investigations
                 if item.investigation_id in {lead_id, delegated_id, mapped_id}
                 or item.source_key == ("lead", lead_id)), None)


def _bind_investigation(action: NegotiationAction, state: NegotiationState) -> NegotiationAction:
    if action.lead_ids:
        record = _lead_investigation(state, action.lead_ids[0])
    elif action.obligation_ids and action.question:
        question = action.question.casefold()
        record = next((
            item for item in _obligation_investigations(state, action.obligation_ids[0])
            if item.investigation_id in state.eligible_investigation_ids
            and " ".join(item.next_action.casefold().split()) == question
        ), None)
    else:
        record = None
    return replace(
        action, investigation_id=record.investigation_id if record else "",
        action_revision=record.revision if record else 0,
    )


def _compact_target_leads(state: NegotiationState) -> dict[str, InvestigationLead]:
    return {
        (tracked.investigation_id if (tracked := _lead_investigation(state, item.lead_id)) is not None
         else f"L{index}"): item
        for index, item in enumerate(_negotiable_leads(state), start=1)
    }


def _compact_session_for(
    kind: str,
    obligation: CoverageObligation,
    state: NegotiationState,
) -> str | None:
    owners = tuple(
        owner for owner in state.session_ownership
        if obligation.id in owner.obligation_ids
    )
    if kind == "resume":
        owners = tuple(
            owner for owner in owners
            if obligation.id in owner.primary_obligation_ids
        )
    elif kind == "consult":
        owners = tuple(owner for owner in owners if obligation.id not in owner.primary_obligation_ids)
    if not owners:
        return None
    resources = {item.session_id: item for item in state.session_resources}
    # Prefer a feasible owner, then stable controller order.  Validation still
    # rechecks ownership, budget and lease after this projection.
    feasible = tuple(
        owner for owner in sorted(owners, key=lambda item: item.session_id)
        if (
            resources.get(owner.session_id) is not None
            and resources[owner.session_id].remaining_model_turns > _CHECKPOINT_TURN_RESERVE
            and resources[owner.session_id].remaining_tool_calls > 0
            and resources[owner.session_id].lease_remaining_sec >= state.seconds_per_turn
        )
    )
    return (feasible or tuple(sorted(owners, key=lambda item: item.session_id)))[0].session_id


def _compact_session_for_lead(
    kind: str, lead: InvestigationLead, state: NegotiationState,
) -> str | None:
    capable = _capable_lead_sessions(lead, state)
    origin = lead.assigned_session_id or lead.origin_session_id
    if kind == "resume":
        return origin if origin in capable else None
    return next((item for item in capable if item != origin), None)


def _compact_raw_to_legacy(
    raw: Mapping[str, Any],
    state: NegotiationState,
) -> dict[str, Any]:
    fields = set(raw)
    unsupported = sorted(fields - {"kind", "target", "reason", "question", "action_revision"})
    if unsupported:
        raise NegotiationError(
            "compact proposal has unsupported fields: " + ", ".join(unsupported)
        )
    errors: list[str] = []
    kind = _normalise_action_kind(raw.get("kind"), errors=[])
    if kind is None:
        errors.append(
            "kind must be exactly resume, consult, new_session, or record_unknown"
        )
    target = raw.get("target")
    if not isinstance(target, str) or not target.strip():
        errors.append("target must be a non-empty controller target handle")
        target = ""
    else:
        target = target.strip()
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        errors.append("reason must be a non-empty string")
        reason = ""
    else:
        reason = " ".join(reason.split())
    obligation = _compact_target_obligations(state).get(target)
    lead = _compact_target_leads(state).get(target)
    if obligation is None and lead is None:
        errors.append(f"target {target!r} is not an unresolved controller target")
    if "action_revision" in raw:
        tracked = _lead_investigation(state, lead.lead_id) if lead else None
        if tracked is None or raw["action_revision"] != tracked.revision or type(raw["action_revision"]) is not int:
            errors.append("action_revision must match the selected investigation")
    projected_target = next((
        item for item in compact_negotiation_context(state)["targets"]
        if item["handle"] == target
    ), None)
    if obligation is not None and projected_target is None:
        errors.append(f"target {target!r} is not currently admissible")
    if (
        kind is not None
        and projected_target is not None
        and kind not in projected_target["allowed_actions"]
    ):
        errors.append(f"kind {kind!r} is not allowed for target {target!r}")
    if errors:
        # Alias diagnostics are useful in the event journal but are not errors.
        diagnostics = tuple(
            item for item in errors if item.startswith("normalized action kind alias")
        )
        fatal = tuple(item for item in errors if item not in diagnostics)
        if fatal:
            raise NegotiationError(fatal)
    assert kind is not None
    estimated_turns = 0 if kind == "record_unknown" else 1
    action: dict[str, Any] = {
        "kind": kind,
        "obligation_ids": [obligation.id] if obligation is not None else [],
        "lead_ids": [lead.lead_id] if lead is not None else [],
        "expected_evidence": (
            list(obligation.required_evidence_categories)
            if obligation is not None else [lead.required_capability or "investigation"]
        ),
        "estimated_turns": estimated_turns,
        "reason": reason,
    }
    if kind in {"resume", "consult"}:
        session_id = (
            _compact_session_for(kind, obligation, state)
            if obligation is not None
            else _compact_session_for_lead(kind, lead, state)
        )
        if session_id is None:
            raise NegotiationError(
                f"target {target!r} has no controller-owned session for {kind}"
            )
        action["session_id"] = session_id
    return {"actions": [action]}


def _parse_action(
    raw: Any,
    index: int,
    state: NegotiationState,
) -> tuple[NegotiationAction | None, list[str]]:
    label = f"action {index}"
    errors: list[str] = []
    if not isinstance(raw, Mapping):
        return None, [f"{label} must be an object"]
    extra = sorted(set(raw) - _ACTION_FIELDS)
    if extra:
        errors.append(f"{label} has unsupported fields: {', '.join(extra)}")
    # Alias diagnostics are intentionally separate from fatal validation errors.
    # The controller can journal the original value while legacy callers still
    # receive the same validated action semantics.
    kind = _normalise_action_kind(raw.get("kind"), errors=[])
    if kind is None:
        errors.append(
            f"{label} kind must be exactly resume, consult, new_session, or record_unknown"
        )
        return None, errors

    raw_obligation_ids = raw.get("obligation_ids", [])
    raw_lead_ids = raw.get("lead_ids", [])
    if raw_obligation_ids:
        obligation_ids = _string_list(
            raw_obligation_ids, f"{label} obligation_ids", errors,
        )
    else:
        obligation_ids = ()
    if raw_lead_ids:
        lead_ids = _string_list(raw_lead_ids, f"{label} lead_ids", errors)
    else:
        lead_ids = ()
    if bool(obligation_ids) == bool(lead_ids):
        errors.append(
            f"{label} must target exactly one of obligation_ids or lead_ids"
        )
    expected_evidence = _string_list(
        raw.get("expected_evidence"), f"{label} expected_evidence", errors
    )
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        errors.append(f"{label} reason must be a non-empty string")
        reason = ""
    else:
        reason = " ".join(reason.split())
    estimated_turns = raw.get("estimated_turns")
    valid_turns = isinstance(estimated_turns, int) and not isinstance(estimated_turns, bool)
    if not valid_turns or estimated_turns < 0 or (kind != "record_unknown" and estimated_turns == 0):
        errors.append(
            f"{label} estimated_turns must be a positive integer"
            + (" or zero for record_unknown" if kind == "record_unknown" else "")
        )
        estimated_turns = 0
    if kind == "record_unknown" and estimated_turns != 0:
        errors.append(f"{label} record_unknown must not consume model turns")

    obligation_by_id = {item.id: item for item in state.obligations}
    lead_by_id = {item.lead_id: item for item in _negotiable_leads(state)}
    statuses = dict(state.coverage.obligation_statuses)
    unknown = sorted(set(obligation_ids) - set(obligation_by_id))
    if unknown:
        errors.append(f"{label} contains unknown obligations: {', '.join(unknown)}")
    completed = sorted(
        obligation_id for obligation_id in obligation_ids
        if statuses.get(obligation_id, ObligationStatus.PENDING) is ObligationStatus.COVERED
    )
    if completed:
        errors.append(f"{label} repeats already covered obligations: {', '.join(completed)}")
    non_mandatory = sorted(
        obligation_id for obligation_id in obligation_ids
        if obligation_id in obligation_by_id and not obligation_by_id[obligation_id].mandatory
    )
    if non_mandatory:
        errors.append(f"{label} targets non-mandatory obligations: {', '.join(non_mandatory)}")
    unknown_leads = sorted(set(lead_ids) - set(lead_by_id))
    if unknown_leads:
        errors.append(f"{label} contains unknown investigation leads: {', '.join(unknown_leads)}")
    if state.investigations_only and kind != "record_unknown" and not lead_ids:
        errors.append(f"{label} must select an existing investigation")
    pending = dict(state.pending_obligation_actions)
    blocked_source_ids = {request.obligation_id for request in state.source_access_requests}
    focused_assessments = {
        key: assessment for key, assessment in _assessment_by_obligation(state).items()
        if key in obligation_ids and (
            assessment.disposition in _QUESTION_DISPOSITIONS
            or key in pending
            or bool(_obligation_investigations(state, key))
            or (key in blocked_source_ids and kind != "record_unknown")
        )
    }
    question = ""
    pending_actions = None
    if focused_assessments or (kind != "record_unknown" and state.source_access_requests):
        targets = compact_negotiation_context(state)["targets"]
        executable_targets = {
            obligation.id: target
            for handle, obligation in _compact_target_obligations(state).items()
            for target in targets
            if target["handle"] == handle and kind in target["allowed_actions"]
        }
        if set(obligation_ids) - executable_targets.keys() or (focused_assessments and len(obligation_ids) != 1):
            errors.append(f"{label} has no executable permitted evidence route")
        elif focused_assessments and kind != "record_unknown":
            obligation_id = obligation_ids[0]
            question = executable_targets[obligation_id]["next_actions"][0]
            pending_actions = _filter_actions(
                obligation_id, _proposed_actions(obligation_id, focused_assessments[obligation_id], state), state,
            )[:20]

    required_union: set[str] = set()
    no_gain: list[str] = []
    for obligation_id in obligation_ids:
        obligation = obligation_by_id.get(obligation_id)
        if obligation is None:
            continue
        required = set(obligation.required_evidence_categories)
        required_union.update(required)
        if not required.intersection(expected_evidence):
            no_gain.append(obligation_id)
    if lead_ids:
        required_union.update(
            lead_by_id[lead_id].required_capability or "investigation"
            for lead_id in lead_ids if lead_id in lead_by_id
        )
    unsupported_evidence = sorted(set(expected_evidence) - required_union)
    if no_gain or unsupported_evidence:
        detail = ", ".join(sorted(no_gain))
        errors.append(
            f"{label} expected new evidence provides no positive coverage gain"
            + (f" for: {detail}" if detail else "")
        )

    raw_session_id = raw.get("session_id")
    if kind in {"resume", "consult"}:
        if "session_id" not in raw:
            errors.append(f"{label} {kind} requires session_id field")
            session_id = None
        elif not isinstance(raw_session_id, str) or not raw_session_id.strip():
            errors.append(f"{label} {kind} session_id must be a non-empty string")
            session_id = None
        else:
            session_id = raw_session_id.strip()
    else:
        session_id = None
        if "session_id" in raw:
            errors.append(f"{label} {kind} must omit session_id")

    ownership_by_session = {
        item.session_id: item for item in state.session_ownership
    }
    if kind == "new_session" and lead_ids:
        lead = lead_by_id.get(lead_ids[0])
        if lead is not None and lead.supporting_paths and not any(
            _lead_has_tools(lead, resource.advertised_tools)
            for resource in state.session_resources
        ):
            errors.append(f"{label} lacks the tools required to investigate the lead")
    if session_id is not None:
        owner = ownership_by_session.get(session_id)
        resource = next((
            item for item in state.session_resources
            if item.session_id == session_id
        ), None)
        if lead_ids:
            lead = lead_by_id.get(lead_ids[0])
            capable = (
                lead is not None
                and session_id in _capable_lead_sessions(lead, state)
            )
            origin = (
                lead.assigned_session_id or lead.origin_session_id
                if lead is not None else ""
            )
            if not capable:
                errors.append(f"{label} session lacks the required lead capability or scope")
            elif kind == "resume" and session_id != origin:
                errors.append(f"{label} resume session is not the lead origin")
            elif kind == "consult" and session_id == origin:
                errors.append(f"{label} consult must use a different capable session")
        elif owner is None:
            errors.append(f"{label} session has no controller-owned assignment projection")
        elif kind == "resume" and not set(obligation_ids).issubset(owner.primary_obligation_ids):
            errors.append(f"{label} resume session is not the primary owner of all obligations")
        elif kind == "consult" and not set(obligation_ids).issubset(owner.obligation_ids):
            errors.append(f"{label} consultation is outside the session's assignment ownership")

    policies = tuple(sorted(
        (obligation_id, obligation_by_id[obligation_id].unresolved_policy)
        for obligation_id in obligation_ids
        if obligation_id in obligation_by_id
    )) if kind == "record_unknown" else ()
    if errors:
        return None, errors
    return _bind_investigation(NegotiationAction(
        kind=kind,
        session_id=session_id,
        obligation_ids=obligation_ids,
        expected_evidence=expected_evidence,
        estimated_turns=estimated_turns,
        reason=reason,
        expected_coverage_gain=len(obligation_ids) + len(lead_ids),
        lead_ids=lead_ids,
        resolution_policies=policies,
        question=question,
        pending_actions=pending_actions,
    ), state), []


def _validate_feasibility(
    actions: tuple[NegotiationAction, ...],
    state: NegotiationState,
) -> list[str]:
    errors: list[str] = []
    resources = {item.session_id: item for item in state.session_resources}
    turns_by_session: dict[str, int] = {}
    new_session_actions = tuple(item for item in actions if item.kind == "new_session")
    exploration_turns = sum(item.estimated_turns for item in actions)
    if exploration_turns * state.seconds_per_turn > state.remaining_deadline_sec:
        errors.append("proposal estimated turns exceed the remaining deadline")

    for action in actions:
        if action.kind not in {"resume", "consult"} or action.session_id is None:
            continue
        turns_by_session[action.session_id] = (
            turns_by_session.get(action.session_id, 0) + action.estimated_turns
        )
    for session_id, turns in sorted(turns_by_session.items()):
        resource = resources.get(session_id)
        if resource is None:
            errors.append(f"session '{session_id}' has no remaining budget/lease projection")
            continue
        usable_turns = max(
            0, resource.remaining_model_turns - _CHECKPOINT_TURN_RESERVE,
        )
        if turns > resource.remaining_model_turns:
            errors.append(
                f"session '{session_id}' exceeds its remaining model-turn budget"
            )
        elif turns > usable_turns:
            errors.append(
                f"session '{session_id}' exceeds exploration turns available "
                "after checkpoint reserve"
            )
        if resource.remaining_tool_calls == 0:
            errors.append(f"session '{session_id}' has no remaining tool-call budget")
        if turns * state.seconds_per_turn > resource.lease_remaining_sec:
            errors.append(f"session '{session_id}' exceeds its remaining lease")

    reserved_delegations = _reserved_delegation_lead_ids(state)
    new_count = sum(
        not (
            len(item.lead_ids) == 1
            and item.lead_ids[0] in reserved_delegations
        )
        for item in new_session_actions
    )
    if state.current_session_count + new_count > state.max_sessions:
        errors.append("proposal exceeds hard session capacity")
    if state.followup_sessions_started + new_count > state.max_followup_sessions:
        errors.append("proposal exceeds follow-up session capacity")
    new_turns = sum(item.estimated_turns for item in new_session_actions)
    if new_turns > state.new_session_turns_remaining:
        errors.append("new sessions exceed remaining follow-up model-turn budget")
    if any(
        item.estimated_turns * state.seconds_per_turn > state.new_session_lease_remaining_sec
        for item in new_session_actions
    ):
        errors.append("new session exceeds its available lease")
    if any(item.estimated_turns > state.new_session_turn_cap for item in new_session_actions):
        errors.append("new session exceeds the controller-owned per-session turn cap")
    if new_session_actions and state.new_session_tool_call_cap == 0:
        errors.append("new session has no controller-owned tool-call budget")
    return errors


def _action_order(
    action: NegotiationAction,
    obligation_by_id: Mapping[str, CoverageObligation],
) -> tuple[int, tuple[str, ...], int, str]:
    risk_rank = min(
        (
            _RISK_RANK.get(obligation_by_id[obligation_id].risk_tier, _RISK_RANK["normal"])
            for obligation_id in action.obligation_ids
        ),
        default=_RISK_RANK["normal"],
    )
    targets = action.obligation_ids or action.lead_ids
    return (
        risk_rank,
        targets,
        _ACTION_RANK[action.kind],
        action.session_id or "",
    )


def validate_negotiation(raw: Mapping[str, Any], state: NegotiationState) -> NegotiationProposal:
    """Validate model JSON while retaining all obligation and budget authority."""
    if not isinstance(state, NegotiationState):
        raise TypeError("state must be a NegotiationState")
    if not isinstance(raw, Mapping):
        raise NegotiationError("proposal must be an object")
    if "actions" not in raw and ({"kind", "target"} & set(raw)):
        return validate_compact_negotiation(raw, state)
    extra = sorted(set(raw) - {"actions"})
    if extra:
        raise NegotiationError("proposal has unsupported fields: " + ", ".join(extra))
    raw_actions = raw.get("actions")
    if not isinstance(raw_actions, list) or not raw_actions:
        raise NegotiationError("proposal actions must be a non-empty array")

    errors: list[str] = []
    parsed: list[NegotiationAction] = []
    for index, item in enumerate(raw_actions):
        action, action_errors = _parse_action(item, index, state)
        errors.extend(action_errors)
        if action is not None:
            parsed.append(action)
    actions = tuple(parsed)
    targeted: set[str] = set()
    targeted_sessions: set[str] = set()
    for action in actions:
        action_targets = (*action.obligation_ids, *action.lead_ids)
        duplicate = sorted(targeted.intersection(action_targets))
        if duplicate:
            errors.append("proposal repeats targets across actions: " + ", ".join(duplicate))
        targeted.update(action_targets)
        if action.session_id is not None:
            if action.session_id in targeted_sessions:
                errors.append(
                    f"proposal has multiple actions for the same durable session: "
                    f"{action.session_id}"
                )
            targeted_sessions.add(action.session_id)
    errors.extend(_validate_feasibility(actions, state))
    if errors:
        raise NegotiationError(errors)
    obligation_by_id = {item.id: item for item in state.obligations}
    return NegotiationProposal(actions=tuple(sorted(
        actions, key=lambda action: _action_order(action, obligation_by_id)
    )))


def validate_compact_negotiation(
    raw: Mapping[str, Any], state: NegotiationState,
) -> NegotiationProposal:
    """Validate the one-action, handle-based negotiator response.

    The compact response deliberately contains no controller-owned IDs, evidence
    categories or budgets.  Those values are projected from ``state`` and then
    passed through the same legacy validator, preserving all semantic checks.
    """
    if not isinstance(raw, Mapping):
        raise NegotiationError("compact proposal must be an object")
    if "actions" in raw:
        actions = raw.get("actions")
        if isinstance(actions, list) and len(actions) != 1:
            raise NegotiationError("compact proposal must contain exactly one action")
        raise NegotiationError(
            "compact proposal must contain kind, target, reason and, for an obligation follow-up, question; not actions"
        )
    if raw.get("kind") in ("merge", "dismiss"):
        kind = raw["kind"]
        allowed = {"kind", "target", "reason", "action_revision"}
        if kind == "merge":
            allowed.add("merge_into")
        if set(raw) - allowed:
            raise NegotiationError("Unexpected fields in investigation consolidation")
        targets = {row["handle"]: row for row in compact_negotiation_context(state)["targets"]}
        handle, reason = raw.get("target"), raw.get("reason")
        if not isinstance(handle, str) or handle not in targets or kind not in targets[handle]["allowed_actions"]:
            raise NegotiationError("Select an eligible specialist question")
        source = targets[handle]
        # Bind omissions only to the immutable snapshot shown to the scheduler.
        # The ledger compares both revisions again under lock at application.
        revision = raw.get("action_revision", source["action_revision"])
        if type(revision) is not int or revision != source["action_revision"]:
            raise NegotiationError("action_revision must match the selected investigation")
        if not isinstance(reason, str) or not reason.strip():
            raise NegotiationError("Give a reason for retiring the question")
        destination = raw.get("merge_into", "")
        if kind == "merge" and not destination:
            raise NegotiationError("Missing merge_into. Choose a handle from merge_targets.")
        if kind == "merge" and (
            not isinstance(destination, str) or destination == handle or destination not in targets
            or targets[destination].get("merge_group") != source["merge_group"]
        ):
            raise NegotiationError("merge_into must be a different question in the same merge_group")
        return NegotiationProposal((NegotiationAction(
            kind, (), (), 0, " ".join(reason.split())[:500], 0,
            investigation_id=handle, action_revision=source["action_revision"],
            merge_into=destination, target_revision=targets[destination]["action_revision"] if destination else 0,
        ),))
    proposal = validate_negotiation(_compact_raw_to_legacy(raw, state), state)
    action = proposal.actions[0]
    # A model question must not revive the settled branch or a denied source.
    if action.question:
        target = next(item for item in compact_negotiation_context(state)["targets"]
                      if item["handle"] == raw["target"].strip())
        question = raw.get("question")
        if isinstance(question, str) and (question := " ".join(question.split())) in target["next_actions"]:
            return NegotiationProposal((_bind_investigation(replace(action, question=question), state),))
        return proposal
    if not action.obligation_ids or action.kind not in {"resume", "consult"}:
        return proposal
    question = raw.get("question", "")
    if question == "":
        return proposal
    if not isinstance(question, str) or not question.strip() or len(question) > 400:
        raise NegotiationError("question must be a non-empty string of at most 400 characters")
    return NegotiationProposal((replace(action, question=" ".join(question.split())),))


def high_risk_followup(state: NegotiationState, obligation_ids: tuple[str, ...]) -> NegotiationAction | None:
    """Only override an unknown for a concrete route on the very same high-risk gap."""
    at_risk = {item.id for item in state.obligations
               if item.id in obligation_ids and item.risk_tier in {"high", "critical"}}
    if not at_risk:
        return None
    for target in compact_negotiation_context(state)["targets"]:
        if not target["next_actions"] or target["risk_tier"] not in {"high", "critical"}:
            continue
        work = next((item for item in state.investigations
                     if item.investigation_id == target["handle"]), None)
        if (work is None or work.status != "open" or not at_risk.intersection(work.obligation_ids)
                or (target["attempt_count"] and not target["evidence_delta"])):
            continue
        if action := _research_action(state, target):
            return action
    return None


def _research_action(state: NegotiationState, target: Mapping[str, object]) -> NegotiationAction | None:
    for kind in ("resume", "consult", "new_session"):
        if kind in target["allowed_actions"]:
            return validate_compact_negotiation({
                "kind": kind,
                "target": target["handle"],
                "reason": "Deterministic fallback selected the highest-risk feasible bounded investigation.",
            }, state).actions[0]
    return None


def select_compact_followup_wave(
    raw: Mapping[str, Any],
    state: NegotiationState,
    *,
    limit: int,
    conflicts: Callable[[NegotiationAction], set[tuple[str, str]]],
    diagnose: Callable[[int, str, str], None] | None = None,
) -> NegotiationProposal:
    """Admit independent, feasible actions in model preference order."""
    rows = raw.get("actions")
    if set(raw) != {"actions"} or not isinstance(rows, list) or not rows:
        raise NegotiationError("parallel proposal must contain a non-empty actions array")
    accepted: list[NegotiationAction] = []
    decisions: list[NegotiationAction] = []
    deferred: list[NegotiationAction] = []
    proposed_targets: set[str] = set()
    reserved: set[tuple[str, str]] = set()
    decision_keys: set[tuple[str, str]] = set()
    # Administrative decisions share the immutable target catalogue but do
    # not consume specialist slots. Bound work even for malformed proposals.
    for index, row in enumerate(rows[:2 * limit + 8]):
        def explain(code: str, reason: str) -> None:
            if diagnose is not None:
                diagnose(index, code, reason)

        if not isinstance(row, Mapping):
            explain("invalid_action", "Expected an action object")
            continue
        try:
            action, = validate_compact_negotiation(row, state).actions
            if action.kind == "record_unknown" and action.obligation_ids:
                alternative = high_risk_followup(state, action.obligation_ids)
                if alternative is not None:
                    explain("high_risk_override", "An executable check remains for this gap")
                    action = alternative
        except NegotiationError as exc:
            explain("invalid_action", str(exc))
            continue
        targets = set((*action.lead_ids, *action.obligation_ids))
        targets.update(key for key in (action.investigation_id, action.merge_into) if key)
        if proposed_targets.intersection(targets):
            explain("target_conflict", "Another action already targets this item or merge destination")
            continue
        keys = conflicts(action)
        if action.session_id:
            keys.add(("session", action.session_id))
        keys.update(("target", target) for target in targets)
        if decision_keys.intersection(keys):
            explain("decision_conflict", "An earlier decision may invalidate this action")
            continue
        if action.kind in {"record_unknown", "merge", "dismiss"}:
            if len(decisions) >= 8 or reserved.intersection(keys):
                explain("decision_limit" if len(decisions) >= 8 else "work_conflict",
                        "Decision exceeds the administrative allowance or overlaps scheduled work")
                continue
            proposed_targets.update(targets)
            decision_keys.update(keys)
            decisions.append(action)
            continue
        proposed_targets.update(targets)
        errors = _validate_feasibility((*accepted, action), state)
        if len(accepted) >= limit or reserved.intersection(keys) or errors:
            explain("deferred", "; ".join(errors) or "No independent execution slot available")
            deferred.append(action)
            continue
        reserved.update(keys)
        accepted.append(action)
    if not accepted and not decisions:
        raise NegotiationError("parallel proposal contained no feasible actions")
    return NegotiationProposal(actions=tuple(decisions + accepted), deferred=tuple(deferred))


def revalidate_deferred_followup(
    action: NegotiationAction, state: NegotiationState,
) -> NegotiationAction:
    """Translate stable IDs through the current target handles without silently rerouting."""
    if action.lead_ids:
        handles = _compact_target_leads(state)
        target = next((key for key, item in handles.items() if (item.lead_id,) == action.lead_ids), None)
    else:
        handles = _compact_target_obligations(state)
        target = next((key for key, item in handles.items() if (item.id,) == action.obligation_ids), None)
    if target is None:
        raise NegotiationError("target is no longer open")
    current, = validate_compact_negotiation({
        "kind": action.kind, "target": target, "reason": action.reason,
    }, state).actions
    if (current.investigation_id, current.action_revision) != (action.investigation_id, action.action_revision):
        raise NegotiationError("investigation changed; reconsider in the next negotiation")
    if current.session_id != action.session_id:
        raise NegotiationError("eligible session changed; reconsider in the next negotiation")
    return current


def fallback_next_action(state: NegotiationState) -> NegotiationAction:
    """Choose one stable, narrow next action for the highest-risk uncovered work."""
    targets = compact_negotiation_context(state)["targets"]
    if not targets:
        raise NegotiationError("no uncovered mandatory obligations remain")
    for target in targets:
        if action := _research_action(state, target):
            return action
    target = next(
        item for item in targets
        if "record_unknown" in item["allowed_actions"]
    )
    return validate_compact_negotiation({
        "kind": "record_unknown",
        "target": target["handle"],
        "reason": (
            "No feasible bounded investigation remains; apply the obligation's "
            "unresolved policy."
        ),
    }, state).actions[0]
