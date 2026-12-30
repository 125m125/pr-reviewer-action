"""Run-local questions and the attempts made to answer them."""

import re
from dataclasses import dataclass, replace
from threading import RLock


@dataclass(frozen=True)
class BoundaryCrossing:
    boundary_id: str
    interaction: str
    participant_id: str


@dataclass(frozen=True)
class Investigation:
    investigation_id: str
    revision: int
    owner_assignment_id: str
    question: str
    affected_paths: tuple[str, ...]
    next_action: str
    supporting_paths: tuple[str, ...] = ()
    obligation_ids: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    status: str = "open"
    conclusion: str = ""
    source_key: tuple[str, ...] = ()
    parent_investigation_id: str | None = None
    boundary_crossings: tuple[BoundaryCrossing, ...] = ()
    disposition: str = ""
    merged_into: str = ""
    scheduler_reason: str = ""
    anchor: tuple[str, int] | None = None

    @property
    def can_consolidate(self) -> bool:
        # Controller-owned checks, escalations and candidate verification
        # have their own resolution rules.
        return (self.status == "open" and self.source_key[:1] == ("question",)
                and not self.disposition and not self.parent_investigation_id)


@dataclass(frozen=True)
class InvestigationAttempt:
    investigation_id: str
    action_revision: int
    assignment_id: str
    prior_owner_assignment_id: str
    outcome: str = "executing"
    evidence_delta: int = 0


@dataclass(frozen=True)
class InvestigationSnapshot:
    head_sha: str
    investigations: tuple[Investigation, ...]
    revisions: tuple[Investigation, ...]
    attempts: tuple[InvestigationAttempt, ...]


def _new_read_route(before: Investigation, after: Investigation) -> bool:
    return after.next_action != before.next_action and any(
        path in after.next_action
        for path in set(after.supporting_paths).difference(before.supporting_paths)
    )


class InvestigationLedger:
    def __init__(self, head_sha: str, *, lock=None) -> None:
        self.head_sha = head_sha
        self._lock = lock if lock is not None else RLock()
        self._records: dict[str, Investigation] = {}
        self._revisions: list[Investigation] = []
        self._source_ids: dict[tuple[str, ...], str] = {}
        self._attempts: dict[tuple[str, int], InvestigationAttempt] = {}

    def snapshot(self) -> InvestigationSnapshot:
        with self._lock:
            return InvestigationSnapshot(
                self.head_sha, tuple(self._records.values()),
                tuple(self._revisions), tuple(self._attempts.values()),
            )

    def get(self, investigation_id: str) -> Investigation:
        with self._lock:
            if investigation_id not in self._records:
                raise ValueError(f"Unknown investigation {investigation_id}")
            return self._records[investigation_id]

    def by_source(self, source_key: tuple[str, ...]) -> Investigation | None:
        with self._lock:
            investigation_id = self._source_ids.get(source_key)
            return self._records.get(investigation_id)

    def _record(self, investigation: Investigation) -> Investigation:
        self._records[investigation.investigation_id] = investigation
        self._revisions.append(investigation)
        return investigation

    def repeated_blocker(
        self, owner: str, question: str, *, affected_paths: tuple[str, ...],
        supporting_paths: tuple[str, ...], obligation_ids: tuple[str, ...],
        evidence_ids: tuple[str, ...], boundary_crossings: tuple[BoundaryCrossing, ...],
    ) -> Investigation | None:
        """Recognize explicit 'I12/I7: ...' recaps without merging similar questions."""
        prefix = r"^((?:I\d+/)*I\d+):\s*"
        match = re.match(prefix, question.strip())
        if not match:
            return None

        def subject(text: str) -> str:
            return " ".join(re.sub(prefix, "", text.strip()).split())

        with self._lock:
            for reference in match[1].split("/"):
                prior = self._records.get(reference)
                if (prior and prior.owner_assignment_id == owner
                        and prior.source_key[:1] == ("question",)
                        and prior.status in {"blocked", "exhausted"}
                        and subject(prior.question) == subject(question)
                        and set(affected_paths) == set(prior.affected_paths)
                        and set(supporting_paths).issubset(prior.supporting_paths)
                        and set(obligation_ids).issubset(prior.obligation_ids)
                        and set(evidence_ids).issubset(prior.evidence_ids)
                        and set(boundary_crossings).issubset(prior.boundary_crossings)):
                    return prior
        return None

    def open(
        self, owner: str, *, question: str, next_action: str,
        affected_paths: tuple[str, ...], supporting_paths: tuple[str, ...] = (),
        obligation_ids: tuple[str, ...] = (), evidence_ids: tuple[str, ...] = (),
        source_key: tuple[str, ...] = (), parent_investigation_id: str | None = None,
        boundary_crossings: tuple[BoundaryCrossing, ...] = (),
        anchor: tuple[str, int] | None = None,
    ) -> Investigation:
        with self._lock:
            if source_key and (existing := self.by_source(source_key)) is not None:
                return existing
            investigation_id = f"I{len(self._records) + 1}"
            if source_key:
                self._source_ids[source_key] = investigation_id
            return self._record(Investigation(
                investigation_id, 1, owner, question, tuple(dict.fromkeys(affected_paths)), next_action,
                tuple(dict.fromkeys(supporting_paths)), tuple(dict.fromkeys(obligation_ids)),
                tuple(dict.fromkeys(evidence_ids)), source_key=source_key,
                parent_investigation_id=parent_investigation_id, anchor=anchor,
                boundary_crossings=tuple(dict.fromkeys(boundary_crossings)),
            ))

    def update(
        self, owner: str, investigation_id: str, revision: int, *,
        next_action: str | None = None, evidence_ids: tuple[str, ...] = (),
        status: str | None = None, conclusion: str | None = None,
        disposition: str | None = None,
        additional_paths: tuple[str, ...] = (),
        anchor: tuple[str, int] | None = None,
        boundary_crossings: tuple[BoundaryCrossing, ...] = (),
        supporting_paths: tuple[str, ...] = (),
    ) -> Investigation:
        with self._lock:
            current = self.get(investigation_id)
            if current.owner_assignment_id != owner:
                raise ValueError("Only the investigation owner may update it")
            if current.status in {"merged", "dismissed"}:
                raise ValueError("This question was retired by the scheduler")
            status = status if status is not None else current.status
            if status not in {"open", "answered", "blocked", "exhausted"}:
                raise ValueError("Unknown investigation status")
            updated = replace(
                current, status=status, anchor=anchor or current.anchor,
                affected_paths=tuple(dict.fromkeys((*current.affected_paths, *additional_paths))),
                disposition=current.disposition if disposition is None else disposition,
                next_action=("" if status == "answered" else
                             current.next_action if next_action is None else next_action),
                evidence_ids=tuple(dict.fromkeys((*current.evidence_ids, *evidence_ids))),
                conclusion=current.conclusion if conclusion is None else conclusion,
                boundary_crossings=tuple(dict.fromkeys((*current.boundary_crossings, *boundary_crossings))),
                supporting_paths=tuple(dict.fromkeys((*current.supporting_paths, *supporting_paths))),
            )
            if updated == current and (revision == current.revision or revision == current.revision - 1):
                return current
            if current.revision != revision:
                raise ValueError("Stale investigation revision")
            if (current.status in {"blocked", "exhausted"} and status == "open"
                    and not set(updated.evidence_ids).difference(current.evidence_ids)
                    and not _new_read_route(current, updated)):
                raise ValueError("Reopening an exhausted or blocked question requires new evidence or a new readable source path")
            if (updated.affected_paths != current.affected_paths
                    and current.source_key[:2] == ("question", owner)):
                # Keep the original receipt valid and index the expanded scope.
                # Never displace a separately opened investigation.
                expanded = (*current.source_key[:3], *sorted(updated.affected_paths))
                self._source_ids.setdefault(expanded, investigation_id)
            return self._record(replace(updated, revision=current.revision + 1))

    def consolidate(
        self, investigation_id: str, revision: int, reason: str, *,
        merge_into: str = "", target_revision: int = 0,
    ) -> Investigation:
        """Retire an open question without closing coverage or starting an attempt."""
        with self._lock:
            source = self.get(investigation_id)
            if (not reason.strip() or not source.can_consolidate
                    or revision != source.revision or not self.eligible(source)):
                raise ValueError("Question is stale, protected or no longer eligible")
            if merge_into:
                target = self.get(merge_into)
                if (target == source or target.owner_assignment_id != source.owner_assignment_id
                        or not target.can_consolidate or not self.eligible(target)
                        or target.revision != target_revision):
                    raise ValueError("Merge requires a distinct eligible question of the same owner")
                def combined(field):
                    return tuple(dict.fromkeys((*getattr(target, field), *getattr(source, field))))

                self._record(replace(
                    target, revision=target.revision + 1, anchor=target.anchor or source.anchor,
                    affected_paths=combined("affected_paths"), supporting_paths=combined("supporting_paths"),
                    evidence_ids=combined("evidence_ids"), obligation_ids=combined("obligation_ids"),
                    boundary_crossings=combined("boundary_crossings"),
                    conclusion="\n".join(dict.fromkeys(filter(None, (target.conclusion, source.conclusion)))),
                ))
            return self._record(replace(
                source, revision=source.revision + 1, next_action="",
                status="merged" if merge_into else "dismissed", merged_into=merge_into,
                scheduler_reason=reason.strip()[:500],
            ))

    def eligible(self, investigation: Investigation) -> bool:
        with self._lock:
            return (
                self._records.get(investigation.investigation_id) == investigation
                and investigation.status == "open"
                and bool(investigation.next_action)
                and not any(
                    attempt.investigation_id == investigation.investigation_id
                    and (attempt.outcome == "executing" or attempt.action_revision == investigation.revision)
                    for attempt in self._attempts.values()
                )
            )

    def claim(self, investigation_id: str, revision: int, assignment_id: str) -> InvestigationAttempt:
        with self._lock:
            current = self.get(investigation_id)
            active = next((attempt for attempt in self._attempts.values()
                           if attempt.investigation_id == investigation_id
                           and attempt.outcome == "executing"), None)
            if active is not None:
                if (active.assignment_id, active.action_revision) == (assignment_id, revision):
                    return active
                raise ValueError("An investigation attempt is already executing")
            if current.revision != revision or current.status != "open" or not current.next_action:
                raise ValueError("Investigation revision is no longer eligible")
            key = (investigation_id, revision)
            if key in self._attempts:
                raise ValueError("Investigation action was already attempted")
            attempt = InvestigationAttempt(investigation_id, revision, assignment_id, current.owner_assignment_id)
            self._attempts[key] = attempt
            if assignment_id != current.owner_assignment_id:
                self._record(replace(current, revision=revision + 1, owner_assignment_id=assignment_id))
            return attempt

    def finish(
        self, attempt: InvestigationAttempt, *, completed: bool, handoff_queued: bool = False,
    ) -> Investigation:
        with self._lock:
            key = (attempt.investigation_id, attempt.action_revision)
            active = self._attempts.get(key)
            current = self.get(attempt.investigation_id)
            if active != attempt or active.outcome != "executing":
                return current
            baseline = next(item for item in self._revisions
                            if (item.investigation_id, item.revision) == key)
            updated = current
            evidence_delta = len(set(current.evidence_ids).difference(baseline.evidence_ids))
            if not completed:
                updated = replace(updated, owner_assignment_id=attempt.prior_owner_assignment_id)
                outcome = "launch_failed"
            elif current.status != "open":
                outcome = current.status
            elif handoff_queued:
                outcome = "handoff_queued"
            elif current.next_action and (evidence_delta or _new_read_route(baseline, current)):
                outcome = "advanced"
            else:
                outcome = "exhausted"
                updated = replace(updated, status=outcome,
                                  conclusion="The selected action ended without new cited evidence or an answer.")
            self._attempts[key] = replace(attempt, outcome=outcome, evidence_delta=evidence_delta)
            if updated != current or not completed or handoff_queued:
                return self._record(replace(updated, revision=current.revision + 1))
            return current
