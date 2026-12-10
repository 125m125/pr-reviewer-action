from pr_reviewer.specialist_runtime.remainder import planner_context, refine_remainder
from pr_reviewer.specialist_runtime.types import CoverageObligation


def test_planner_sees_remainder_excerpts_and_owned_metadata_only():
    context = planner_context(
        {"pkg/new.py": {"change_excerpts": ["+ remainder"]},
         "api/owned.py": {"change_excerpts": ["+ assigned contents"]}},
        ("pkg/new.py",), {"api/owned.py": "api"},
        ({"id": "api", "paths": ("api/**",), "contracts": ("Requests",),
          "unrelated": "assigned contents"},
         {"id": "worker", "paths": ("worker/**",), "contracts": ("Jobs",)}), (),
        ("pkg",),
        max_groups=2,
    )
    assert set(context["remainder_changes"]) == {"pkg/new.py"}
    assert context["components"][0]["changed_paths"] == ("api/owned.py",)
    assert context["components"][1]["contracts"] == ("Jobs",)
    assert "assigned contents" not in repr(context)


def test_refinement_preserves_coverage_and_rejects_foreign_paths():
    base = CoverageObligation(
        "base", "component", "repository-remainder", owner_component_id="repository-remainder",
        scope=("pkg/one.py", "pkg/two.py"), seed_hints=("pkg/one.py", "pkg/two.py"),
        required_evidence_categories=("implementation",), satisfaction_predicates=("recorded_evidence",),
    )
    refined = refine_remainder(
        base, {"groups": [["pkg/one.py"], ["pkg/two.py"]], "checks": [
            {"question": "Can the new producer still satisfy the API?", "paths": ["pkg/one.py"],
             "evidence_needed": "Compare the emitted payload to the API schema.", "boundary_component": "api"},
            {"question": "Check someone else's paths", "paths": ["api/owned.py"],
             "evidence_needed": "Read their implementation."},
        ], "policy_suggestions": [{"path_prefix": "pkg", "reason": "Package has its own manifest."}]},
        change_facts={}, known_components={"api"}, component_roots={"pkg"}, max_groups=2,
    )
    assert len(refined.assignment_groups) == len(refined.obligations)
    assert {path for item in refined.obligations if item.origin == "component" for path in item.scope} == set(base.scope)
    check = next(item for item in refined.obligations if "new producer" in item.explanation)
    assert check.scope == ("pkg/one.py",)
    assert "api" in check.explanation
    assert all("api/owned.py" not in item.scope for item in refined.obligations)
    assert refined.policy_suggestions == ({"path_prefix": "pkg", "reason": "Package has its own manifest."},)


def test_incomplete_split_preserves_original_scope_and_fallback_checks():
    base = CoverageObligation(
        "base", "component", "repository-remainder", owner_component_id="repository-remainder",
        scope=("one.py", "two.py", "three.py"), required_evidence_categories=("implementation",),
    )
    refined = refine_remainder(
        base, {"groups": [["one.py"], ["two.py"]]}, change_facts={},
        known_components=set(), component_roots=set(), max_groups=2,
    )
    assert refined.obligations[0] == base
    assert not refined.assignment_groups
    assert any("test" in item.explanation.lower() for item in refined.obligations[1:])
