"""Bounded model proposals for the controller-owned repository remainder."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
import hashlib
import json

from .remainder_fallback import fallback_remainder_checks
from .types import CoverageObligation


@dataclass(frozen=True)
class RemainderPlan:
    obligations: tuple[CoverageObligation, ...]
    assignment_groups: Mapping[str, str]
    policy_suggestions: tuple[dict[str, str], ...]
    interaction_checks: tuple[tuple[str, tuple[str, ...], str], ...] = ()


def _directory_counts(paths):
    """Offer bounded, literal prefixes from the complete unowned scope."""
    counts = Counter()
    for path in paths:
        parts = path.split("/")
        for depth in range(1, min(5, len(parts))):
            prefix = "/".join(parts[:depth]) + "/"
            if len(prefix) <= 200:
                counts[prefix] += 1
    return dict(counts.most_common(32))


def _sample(paths):
    if len(paths) <= 160:
        return paths
    return tuple(paths[i * (len(paths) - 1) // 159] for i in range(160))


def planner_context(facts, remainder_paths, path_owners, components, boundaries, component_roots, *, max_groups):
    changes = {}
    remaining_excerpt_bytes = 24_000
    # Sample across the whole sorted manifest when it cannot be shown in full.
    sample = _sample(remainder_paths)
    counts = _directory_counts(remainder_paths) if max_groups > 1 else {}
    workload = {}
    for prefix, total in counts.items():
        keys = ("diff_bytes", "additions", "deletions")
        measured = [facts[path] for path in remainder_paths if path.startswith(prefix)
                    and isinstance(facts.get(path), Mapping)
                    and all(type(facts[path].get(key)) is int for key in keys)]
        if measured:
            workload[prefix] = {
                "measured_paths": len(measured), "total_paths": total,
                **{key: sum(row[key] for row in measured) for key in keys},
            }
    for path in (sample[::4] if len(remainder_paths) > 160 else sample[:40]):
        row = facts.get(path)
        if not isinstance(row, Mapping):
            continue
        selected = {}
        for key in ("change_excerpts", "symbols", "workflow_keys", "headings", "roles"):
            values = row.get(key, ())
            if isinstance(values, (list, tuple)) and values:
                selected[key] = tuple(str(value)[:240] for value in values[:5])
        for key in ("change_type", "status", "language"):
            if isinstance(row.get(key), str):
                selected[key] = row[key][:80]
        size = len(json.dumps({path: selected}).encode("utf-8"))
        if size <= remaining_excerpt_bytes:
            changes[path] = selected
            remaining_excerpt_bytes -= size
    return {
        "remainder_paths": sample,
        "directory_counts": counts,
        **({"directory_workload": workload} if workload else {}),
        "sampled_counts": {d: sum(path.startswith(d) for path in sample) for d in counts}
                          if len(sample) < len(remainder_paths) else {},
        "omitted_remainder_path_count": max(0, len(remainder_paths) - 160),
        "paths_without_excerpts": len(remainder_paths) - len(changes),
        "remainder_changes": changes,
        "components": tuple({
            "id": component["id"],
            "paths": tuple(component.get("paths", ()))[:12],
            "contracts": tuple(component.get("contracts", ()))[:8],
            "changed_paths": tuple(path for path, owner in path_owners.items()
                                   if owner == component["id"])[:24],
        } for component in components[:24]),
        "declared_boundaries": tuple({
            "id": boundary.id, "participants": boundary.participants[:12],
            "contract_paths": boundary.contract_paths[:12],
            "endpoint_paths": {key: value[:6] for key, value in list(boundary.endpoint_paths.items())[:12]},
            "objective": boundary.objective[:300],
        } for boundary in boundaries[:16]),
        "unowned_manifest_roots": tuple(sorted(component_roots))[:16],
        "max_groups": max_groups,
    }


def _rows(value):
    return value if isinstance(value, (list, tuple)) else ()


def _text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _scoped_paths(value, allowed_paths):
    values = _rows(value)
    if not values or any(not isinstance(path, str) or path not in allowed_paths for path in values):
        return ()
    return tuple(sorted(set(values)))


def _expand_groups(raw_groups, paths, max_groups):
    if not 2 <= len(raw_groups) <= max_groups:
        return ()
    remaining = set(paths)
    groups = []
    for index, group in enumerate(raw_groups):
        selected = set()
        selectors = group.get("paths") if isinstance(group, Mapping) else group
        for selector in _rows(selectors):
            if not isinstance(selector, str):
                return ()
            if selector in remaining:
                selected.add(selector)
            elif selector.endswith("/") and selector.strip("/") and not set(selector[:-1].split("/")) & {"", ".", ".."}:
                # The prompt lists only the most common directories. Validate
                # literal prefixes against the full unowned manifest.
                matches = {path for path in remaining if path.startswith(selector)}
                if not matches:
                    return ()
                selected.update(matches)
            elif selector == "<remaining>" and index == len(raw_groups) - 1 and len(selectors) == 1:
                selected.update(remaining)
            else:
                return ()
        groups.append(tuple(sorted(selected)))
        remaining.difference_update(selected)
    # Detect enumeration of every visible file of a sampled subtree.
    # Only move unseen leftovers, never override another explicit selection.
    if len(paths) > 160 and tuple(_rows(selectors)) == ("<remaining>",):
        sample = set(_sample(paths))
        leftovers = set(groups[-1])
        for i, raw in enumerate(raw_groups[:-1]):
            if isinstance(raw, Mapping) and _text(raw.get("rationale"), 300):
                continue
            explicit = set(raw.get("paths", ()) if isinstance(raw, Mapping) else raw)
            for prefix, total in _directory_counts(paths).items():
                visible = {p for p in sample if p.startswith(prefix)}
                if len(visible) < 2 or not visible <= explicit or total == len(visible):
                    continue
                omitted = {p for p in leftovers if p.startswith(prefix)} - sample
                if len(omitted) + len(visible) == total and omitted != leftovers:
                    groups[i] = tuple(sorted((*groups[i], *omitted)))
                    leftovers -= omitted
        groups[-1] = tuple(sorted(leftovers))
    return tuple(groups)


def refine_remainder(base, proposal, *, change_facts, known_components, component_roots, max_groups):
    """Keep policy obligations authoritative and admit proposals only for exact remainder paths."""
    proposal = proposal if isinstance(proposal, Mapping) else {}
    allowed_paths = set(base.scope)
    model_checks = []
    seen = set()
    for raw in _rows(proposal.get("checks"))[:8]:
        if not isinstance(raw, Mapping):
            continue
        paths = _scoped_paths(raw.get("paths"), allowed_paths)
        question = _text(raw.get("question"), 240)
        evidence = _text(raw.get("evidence_needed"), 210)
        component = _text(raw.get("boundary_component"), 80)
        key = (question.casefold(), paths)
        if not (paths and question and evidence) or len(paths) > 16 or key in seen:
            continue
        if component and component not in known_components:
            continue
        seen.add(key)
        model_checks.append((question, paths, evidence, component))

    raw_groups = _rows(proposal.get("groups"))
    groups = _expand_groups(raw_groups, base.scope, max_groups)
    flattened = tuple(path for group in groups for path in group)
    valid_partition = (
        2 <= len(raw_groups) == len(groups) <= max_groups
        and all(groups) and len(flattened) == len(allowed_paths)
        and set(flattened) == allowed_paths
    )
    groups = tuple(sorted(groups)) if valid_partition else (base.scope,)
    assignment_groups = {}
    obligations = []
    for index, paths in enumerate(groups, 1):
        first_obligation = len(obligations)
        group_id = f"repository-remainder-{index}"
        baseline = base
        if valid_partition:
            baseline = replace(
                base, obligation_id=f"{base.id}:part-{index}", scope=paths,
                seed_hints=tuple(path for path in base.seed_hints if path in paths),
            )
        obligations.append(baseline)
        checks = [check for check in model_checks if set(check[1]).issubset(paths)]
        checks.extend((
            row["question"], row["paths"], row["evidence_needed"], "",
        ) for row in fallback_remainder_checks(change_facts, paths)
            if (row["question"].casefold(), row["paths"]) not in seen)
        for question, scope, evidence, component in checks:
            key = "\0".join((question.casefold(), *scope))
            digest = hashlib.sha256(key.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
            boundary = f" Check the interaction with configured component {component}." if component else ""
            obligations.append(CoverageObligation(
                f"{base.id}:check:{digest}", "remainder-check", question,
                required_evidence_categories=base.required_evidence_categories,
                satisfaction_predicates=("recorded_evidence",), scope=scope, seed_hints=scope,
                explanation=f"{question}{boundary} Evidence to retain: {evidence}",
                owner_component_id=base.owner_component_id,
                evidence_hints=(evidence,),
            ))
        if valid_partition:
            assignment_groups.update((item.id, group_id) for item in obligations[first_obligation:])

    suggestions = {}
    for raw in _rows(proposal.get("policy_suggestions"))[:3]:
        if isinstance(raw, Mapping):
            prefix = _text(raw.get("path_prefix"), 200)
            reason = _text(raw.get("reason"), 300)
            if prefix in component_roots and reason:
                suggestions.setdefault(prefix, {"path_prefix": prefix, "reason": reason})
    interactions = tuple(
        (question, paths, evidence) for question, paths, evidence, _ in model_checks
        if not any(set(paths).issubset(group) for group in groups)
    )
    return RemainderPlan(tuple(obligations), assignment_groups, tuple(suggestions.values()), interactions)
