"""Run-local questions and the attempts made to answer them."""

from dataclasses import dataclass, replace
from threading import RLock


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


@dataclass(frozen=True)
class InvestigationAttempt:
    investigation_id: str
    action_revision: int
    assignment_id: str
    outcome: str = "executing"


@dataclass(frozen=True)
class InvestigationSnapshot:
    head_sha: str
    investigations: tuple[Investigation, ...]
    revisions: tuple[Investigation, ...]
    attempts: tuple[InvestigationAttempt, ...]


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

    def open(
        self, owner: str, *, question: str, next_action: str,
        affected_paths: tuple[str, ...], supporting_paths: tuple[str, ...] = (),
        obligation_ids: tuple[str, ...] = (), evidence_ids: tuple[str, ...] = (),
        source_key: tuple[str, ...] = (),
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
            ))

    def update(
        self, owner: str, investigation_id: str, revision: int, *,
        next_action: str | None = None, evidence_ids: tuple[str, ...] = (),
        status: str | None = None, conclusion: str | None = None,
    ) -> Investigation:
        with self._lock:
            current = self.get(investigation_id)
            if current.owner_assignment_id != owner:
                raise ValueError("Only the investigation owner may update it")
            disposition = status if status is not None else current.status
            if disposition not in {"open", "answered", "blocked", "exhausted"}:
                raise ValueError("Unknown investigation status")
            updated = replace(
                current, status=disposition,
                next_action=("" if disposition == "answered" else
                             current.next_action if next_action is None else next_action),
                evidence_ids=tuple(dict.fromkeys((*current.evidence_ids, *evidence_ids))),
                conclusion=current.conclusion if conclusion is None else conclusion,
            )
            if updated == current and (revision == current.revision or revision == current.revision - 1):
                return current
            if current.revision != revision:
                raise ValueError("Stale investigation revision")
            return self._record(replace(updated, revision=current.revision + 1))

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
            attempt = InvestigationAttempt(investigation_id, revision, assignment_id)
            self._attempts[key] = attempt
            return attempt
