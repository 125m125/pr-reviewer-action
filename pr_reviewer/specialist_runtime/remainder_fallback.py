"""Deterministic evidence questions scoped to unowned changed paths."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath

from pr_reviewer.specialists import classify_file_roles


_DATA_SUFFIXES = {".json", ".xml", ".yaml", ".yml"}
_SCHEMA_SUFFIXES = _DATA_SUFFIXES | {".avsc", ".graphql", ".proto"}
_BUILD_ROLES = {"build-manifest", "configuration", "deployment"}
_SCHEMA_EDITS = re.compile(
    r"^[+-]\s*(?:alter|create|drop|rename)\s+(?:table|view|index|schema|type)\b",
    re.IGNORECASE,
)
_CHECKS = {
    "validation": (
        "What verifies the changed behavior, and would that verification catch a regression?",
        "Cite a relevant test and its assertion or setup. If there is a gap, identify the behavior that lacks coverage or why another validation method fits.",
    ),
    "build": (
        "Will the changed dependencies, configuration or build steps work in the environment that uses them?",
        "Trace each changed input to its declared version, default, provider or consumer. Verify build or test setup where relevant and record unresolved assumptions.",
    ),
    "contract": (
        "Do existing callers still work with the changed interface or schema?",
        "Compare the before and after contract against a caller, consumer or compatibility test. Check changed inputs, outputs and defaults that the consumer relies on.",
    ),
    "migration": (
        "Can the schema change be applied to existing data and read by the code that uses it?",
        "Check the prior schema and data assumptions against the migration and a read or write path. Account for migration order and existing records where they matter.",
    ),
}


def fallback_remainder_checks(
    change_facts: Mapping[str, object], remainder_paths: Iterable[str],
) -> tuple[dict[str, object], ...]:
    """Return at most one check per applicable category with the exact changed scope."""
    scopes: dict[str, list[str]] = {category: [] for category in _CHECKS}
    for path in sorted(set(remainder_paths)):
        roles = set(classify_file_roles(path))
        file = PurePosixPath(path)
        name, suffix = file.name.casefold(), file.suffix.casefold()
        if "generated" in roles or (
            "documentation" in roles and "build-manifest" not in roles
            and not ("schema-contract" in roles and suffix in _SCHEMA_SUFFIXES)
        ):
            continue
        facts = change_facts.get(path)
        fact = facts if isinstance(facts, Mapping) else {}
        action = path in {"action.yml", "action.yaml"}
        build = bool(roles & _BUILD_ROLES) or action or suffix == ".csproj" or name in {
            "directory.build.props", "directory.build.targets", "directory.packages.props", "go.sum",
        }
        contract = "schema-contract" in roles or (action and bool(fact.get("action_inputs")))
        # A regular SQL query is implementation. A migration path or a schema edit needs upgrade checks.
        migration = "migration" in roles and (
            suffix != ".sql" or "migration" in classify_file_roles(file.with_suffix("").as_posix()) or any(
                isinstance(line, str) and _SCHEMA_EDITS.match(line) for line in fact.get("change_excerpts", ())
            )
        )
        if build:
            scopes["build"].append(path)
        if contract:
            scopes["contract"].append(path)
        if migration:
            scopes["migration"].append(path)
        if roles & {"implementation", "test"} and suffix not in _DATA_SUFFIXES and not (
            build or contract or migration
        ):
            scopes["validation"].append(path)

    return tuple(
        {"question": question, "paths": tuple(scopes[category]), "evidence_needed": evidence}
        for category, (question, evidence) in _CHECKS.items()
        if scopes[category]
    )
