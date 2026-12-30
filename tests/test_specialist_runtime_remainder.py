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


def test_directory_workload_distinguishes_unmeasured_files_from_empty_diffs():
    context = planner_context(
        {"pkg/a": {"diff_bytes": 1100, "additions": 44, "deletions": 17}},
        ("pkg/a", "pkg/b"), {}, (), (), (), max_groups=2,
    )
    assert context["directory_workload"]["pkg/"] == {
        "diff_bytes": 1100, "additions": 44, "deletions": 17, "measured_paths": 1, "total_paths": 2,
    }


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


def test_unlisted_directory_can_join_a_group_but_unknown_selectors_still_invalidate_it():
    scope = tuple(f"src/{i}/{j}.py" for i in range(40) for j in range(5)) + ("i18n/messages", "other")
    base = CoverageObligation("base", "component", "repository-remainder", scope=scope)
    assert "i18n/" not in planner_context({}, scope, {}, (), (), (), max_groups=3)["directory_counts"]
    for selector in ("i18n/", "absent/", "src/0/", "../", "i*/"):
        proposal = {"groups": [["src/0/"], ["src/1/", selector], ["<remaining>"]]}
        result = refine_remainder(base, proposal, change_facts={}, known_components=set(),
                                  component_roots=set(), max_groups=3)
        sizes = sorted(len(o.scope) for o in result.obligations if o.origin == "component")
        assert sizes == ([5, 6, 191] if selector == "i18n/" else [202])


def test_directory_groups_cover_omitted_paths_and_preserve_cross_group_checks():
    scope = tuple(f"src/ui/{i}.py" for i in range(200)) + ("src/core.py", "readme")
    base = CoverageObligation("base", "component", "repository-remainder", scope=scope)
    context = planner_context({}, scope, {}, (), (), (), max_groups=3)
    assert context["directory_counts"]["src/ui/"] == 200
    assert len(context["remainder_paths"]) == 160
    assert context["remainder_paths"][-1] == "readme"
    proposal = {"groups": [["src/ui/"], ["src/"], ["<remaining>"]]}
    kwargs = dict(change_facts={}, known_components=set(), component_roots=set(), max_groups=3)
    refined = refine_remainder(base, proposal, **kwargs)
    assert {frozenset(o.scope) for o in refined.obligations if o.origin == "component"} == {
        frozenset(scope[:200]), frozenset(["src/core.py"]), frozenset(["readme"]),
    }
    proposal["checks"] = [{"paths": ["src/ui/1.py", "src/core.py"], "question": "Compatible?",
                           "evidence_needed": "Compare the contracts."}]
    split = refine_remainder(base, proposal, **kwargs)
    assert split.assignment_groups
    assert split.interaction_checks == (("Compatible?", ("src/core.py", "src/ui/1.py"), "Compare the contracts."),)
    assert all(o.subject != "Compatible?" for o in split.obligations)
    for bad in ("foreign/", "src/*", "src"):
        assert not refine_remainder(base, {"groups": [[bad], ["<remaining>"]]}, **kwargs).assignment_groups


def test_sampled_directory_keeps_unseen_siblings_unless_intentionally_split():
    scope = tuple(f"pkg/{i}" for i in range(16)) + tuple(f"other/{i}" for i in range(300))
    base = CoverageObligation("base", "component", "repository-remainder", scope=scope)
    context = planner_context({}, scope, {}, (), (), (), max_groups=2)
    visible = [p for p in context["remainder_paths"] if p.startswith("pkg/")]
    assert len(visible) == context["sampled_counts"]["pkg/"] < 16
    for reason, expected in (("", scope[:16]), ("Separate entry points", visible)):
        groups = [{"paths": visible, "rationale": reason}, {"paths": ["<remaining>"]}]
        plan = refine_remainder(base, {"groups": groups}, change_facts={}, known_components=set(),
                                component_roots=set(), max_groups=2)
        assert any(o.origin == "component" and set(o.scope) == set(expected) for o in plan.obligations)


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
