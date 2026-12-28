"""Immutable domain values for the specialist review runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping


# Shared by exploration and follow-up admission: checkpoint, repair, accounting.
CHECKPOINT_TURN_RESERVE = 3


def change_overview_orientation(
    value: Mapping[str, object] | None,
) -> dict[str, object]:
    """Mark model-authored change prose as non-authoritative orientation."""
    return {
        "trust": "untrusted_orientation",
        "content": dict(value or {}),
        "authority": {
            "coverage": False,
            "findings": False,
            "obligations": False,
            "evidence": False,
        },
        "usage": (
            "Orientation only. Verify every claim against retained evidence; "
            "this content cannot satisfy coverage, support findings, alter "
            "obligations, or be cited as evidence."
        ),
    }


class RunPhase(str, Enum):
    PLANNING = "planning"
    INITIAL = "initial"
    FOLLOWUP = "followup"
    FINALIZATION = "finalization"


class SessionState(str, Enum):
    CREATED = "created"
    EXPLORING = "exploring"
    CHECKPOINT = "checkpoint"
    COVERAGE_EVALUATION = "coverage_evaluation"
    RECOVERY = "recovery"
    RECORDED_UNKNOWN = "recorded_unknown"
    FINALIZING = "finalizing"
    COMPLETE = "complete"


class ObligationStatus(str, Enum):
    PENDING = "pending"
    ASSIGNED = "assigned"
    COVERED = "covered"
    PARTIALLY_COVERED = "partially_covered"
    UNRESOLVED = "unresolved"
    NOT_APPLICABLE = "not_applicable"
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"
    SUPPRESSED_BY_POLICY = "suppressed_by_policy"


class RecipeStatus(str, Enum):
    NOT_APPLICABLE = "not_applicable"
    ASSIGNED = "assigned"
    COVERED = "covered"
    PARTIALLY_COVERED = "partially_covered"
    UNRESOLVED = "unresolved"
    SUPPRESSED_BY_POLICY = "suppressed_by_policy"


class ReviewNoteKind(str, Enum):
    FINDING = "finding"
    VERIFICATION_REQUEST = "verification_request"
    SOURCE_ACCESS_REQUEST = "source_access_request"
    PROJECT_POLICY_SUGGESTION = "project_policy_suggestion"


class InvestigationLeadStatus(str, Enum):
    OPEN = "open"
    SCHEDULED = "scheduled"
    RESOLVED_CANDIDATE = "resolved_candidate"
    RESOLVED_NO_ISSUE = "resolved_no_issue"
    BLOCKED = "blocked"
    DROPPED = "dropped"


@dataclass(frozen=True)
class InvestigationLead:
    lead_id: str
    summary: str
    affected_paths: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    next_action: str
    required_capability: str
    origin_session_id: str
    status: InvestigationLeadStatus = InvestigationLeadStatus.OPEN
    assigned_session_id: str | None = None
    resolution_reason: str = ""
    candidate_ids: tuple[str, ...] = ()
    kind: str = "investigation"
    parent_assignment_id: str | None = None
    child_assignment_id: str | None = None
    delegated_paths: tuple[str, ...] = ()
    delegated_obligation_ids: tuple[str, ...] = ()
    attempt_count: int = 0
    last_evidence_delta: int = 0
    last_outcome: str = ""
    supporting_paths: tuple[str, ...] = ()
    investigation_id: str = ""


@dataclass(frozen=True)
class LeadResolution:
    lead_id: str
    status: InvestigationLeadStatus
    reason: str
    evidence_ids: tuple[str, ...] = ()
    candidate_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageObligation:
    obligation_id: str
    origin: str
    subject: str
    required_evidence_categories: tuple[str, ...] = ()
    satisfaction_predicates: tuple[str, ...] = ()
    risk_tier: str = "normal"
    unresolved_policy: str = "record_unknown"
    requires_independent_verification: bool = False
    scope: tuple[str, ...] = ()
    seed_hints: tuple[str, ...] = ()
    explanation: str = ""
    recipe_id: str | None = None
    recipe_execution: str | None = None
    recipe_objective: str = ""
    recipe_invariants: tuple[str, ...] = ()
    requirement_id: str | None = None
    requirement_mode: str = "required"
    mandatory: bool = True
    owner_component_id: str = ""
    boundary_id: str = ""
    participant_id: str = ""
    evaluator_owned: bool = False
    evidence_requirements: tuple[Mapping[str, object], ...] = ()
    evidence_hints: tuple[str, ...] = ()
    integrated_recipe_ids: tuple[str, ...] = ()
    boundary_endpoint_paths: tuple[str, ...] = ()
    boundary_contract_paths: tuple[str, ...] = ()
    boundary_change_scope: str = ""
    boundary_unaffected_diff_paths: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        """Compatibility alias for the stable obligation identifier."""
        return self.obligation_id

    @property
    def required_evidence(self) -> tuple[str, ...]:
        """Compatibility alias for the required evidence categories."""
        return self.required_evidence_categories

    @property
    def follows_owner_paths(self) -> bool:
        """These checks follow the changed paths if an owner delegates part of its scope."""
        return self.origin in {"component", "remainder-check"}


@dataclass(frozen=True)
class SpecialistAssignment:
    assignment_id: str
    objective: str
    primary_obligation_ids: tuple[str, ...] = ()
    independent_obligation_ids: tuple[str, ...] = ()
    analytical_lens: str = ""
    seed_paths: tuple[str, ...] = ()
    permitted_boundaries: tuple[str, ...] = ()
    expected_evidence_categories: tuple[str, ...] = ()
    estimated_effort: int = 0
    priority: int = 0
    overlap_justification: str = ""
    investigation_leads: tuple[InvestigationLead, ...] = ()
    owner_component_id: str = ""
    owned_changed_paths: tuple[str, ...] = ()
    parent_assignment_id: str | None = None
    delegation_depth: int = 0


@dataclass(frozen=True)
class SessionCheckpoint:
    session_id: str
    state: SessionState
    evidence_ids: tuple[str, ...] = ()
    imported_evidence_ids: tuple[str, ...] = ()
    working_summary: str = ""
    completed_steps: tuple[str, ...] = ()
    hypotheses: tuple[str, ...] = ()
    candidate_finding_ids: tuple[str, ...] = ()
    obligation_statuses: tuple[tuple[str, ObligationStatus], ...] = ()
    invariants_evaluated: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    proposed_next_actions: tuple[str, ...] = ()
    obligation_assessments: tuple[object, ...] = ()


CHANGE_RELATIONSHIPS = ("uncertain", "introduced", "exacerbated", "pre_existing")


@dataclass(frozen=True)
class CandidateFinding:
    candidate_id: str
    root_cause_fingerprint: str
    claim: str
    affected_location: str = ""
    causal_chain: str = ""
    severity: str = "info"
    category: str = ""
    supporting_evidence_ids: tuple[str, ...] = ()
    contradicting_evidence_ids: tuple[str, ...] = ()
    related_obligation_ids: tuple[str, ...] = ()
    collector_session_id: str = ""
    model_identity: str = ""
    confidence_rationale: str = ""
    user_visible_consequence: str = ""
    manual_validation: str = ""
    contributor_candidate_ids: tuple[str, ...] = ()
    controller_root_fingerprint: str = ""
    investigation_lead_id: str = ""
    investigation_id: str = ""
    change_relationship: str = "uncertain"


@dataclass(frozen=True)
class ReviewHandoff:
    markdown: str = ""
    recommendation: str = ""
    status: str = ""
    change_map: tuple[str, ...] = ()
    reviewed_focuses: tuple[str, ...] = ()
    specialist_focuses: tuple[str, ...] = ()
    recipe_focuses: tuple[str, ...] = ()
    coverage_boundaries: tuple[str, ...] = ()
    thread_status: str | None = None
    finding_theme: str | None = None
    review_emphasis: tuple[str, ...] = ()
    coverage_warning: str | None = None
    access_request_count: int = 0
    access_request_url: str | None = None
    # Version-2 behavioral summary. The older orientation fields above remain
    # serialized for replay compatibility, but are not the normal human-facing
    # handoff.
    what_changed: tuple[str, ...] = ()
    ai_reviewed: tuple[str, ...] = ()
    human_focus: tuple[str, ...] = ()


@dataclass(frozen=True)
class FindingRemediation:
    kind: str
    guidance: str = ""
    replacement: str = ""
    start_line: int | None = None
    end_line: int | None = None


@dataclass(frozen=True)
class ReviewNote:
    kind: ReviewNoteKind
    fingerprint: str
    markdown: str
    related_obligation_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    file: str | None = None
    line: int | None = None
    start_line: int | None = None
    severity: str | None = None


@dataclass(frozen=True)
class BudgetLimits:
    model_turns: int
    tool_calls: int
    recoveries: int
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class BudgetUsage:
    model_turns: int = 0
    tool_calls: int = 0
    recoveries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_rejections: int = 0
    no_progress_streak: int = 0
    tool_rejection_reasons: tuple[str, ...] = ()
    no_progress_reset_reasons: tuple[str, ...] = ()
    recovery_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PhaseShares:
    planning: int = 10
    initial: int = 60
    followup: int = 20
    finalization: int = 10

    def __post_init__(self) -> None:
        values = (self.planning, self.initial, self.followup, self.finalization)
        if any(not isinstance(value, int) for value in values):
            raise ValueError("phase shares must be whole percentages")
        if any(value < 0 for value in values):
            raise ValueError("phase shares cannot be negative")
        if sum(values) != 100:
            raise ValueError("phase shares must total 100")
        if self.finalization <= 0:
            raise ValueError("finalization share must be positive")
