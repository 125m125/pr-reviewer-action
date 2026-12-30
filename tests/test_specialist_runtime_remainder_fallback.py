from pr_reviewer.specialist_runtime.remainder_fallback import fallback_remainder_checks


def test_fallback_checks_stay_within_applicable_remainder_paths():
    paths = (
        "app/service.py", "tests/test_service.py", "app/package-lock.json",
        "deploy/service.yaml", "contracts/service.proto", "migrations/004.sql",
        "docs/guide.md", "generated/types.ts", "fixtures/sample.json",
    )
    facts = {
        "owned/action.yml": {"action_inputs": ["legacy-token"]},
        "owned/package.json": {"change_excerpts": ["+ added dependency"]},
    }

    checks = fallback_remainder_checks(facts, paths)
    assert tuple(check["paths"] for check in checks) == (
        ("app/service.py", "tests/test_service.py"),
        ("app/package-lock.json", "deploy/service.yaml"),
        ("contracts/service.proto",),
        ("migrations/004.sql",),
    )
    assert all(check["question"].endswith("?") and check["evidence_needed"] for check in checks)
    assert checks == fallback_remainder_checks(facts, reversed(paths))


def test_fallback_checks_use_visible_contract_and_migration_facts():
    paths = ("action.yml", "queries/reset.sql", "queries/list.sql", "Directory.Build.props")
    checks = fallback_remainder_checks({
        "action.yml": {"action_inputs": ["force"]},
        "queries/reset.sql": {"change_excerpts": ["+ ALTER TABLE sessions ADD COLUMN status text;"]},
        "queries/list.sql": {"change_excerpts": ["+ SELECT name FROM sessions;"]},
    }, paths)
    assert tuple(check["paths"] for check in checks) == (
        ("queries/list.sql",),
        ("Directory.Build.props", "action.yml"),
        ("action.yml",),
        ("queries/reset.sql",),
    )


def test_fallback_checks_skip_documentation_and_generated_only_changes():
    assert fallback_remainder_checks({}, ("docs/guide.md", "generated/types.ts")) == ()


def test_fallback_checks_keep_known_manifests_and_schemas_with_documentation_roles():
    checks = fallback_remainder_checks({}, ("requirements.txt", "docs/openapi.yaml"))
    assert tuple(check["paths"] for check in checks) == (("requirements.txt",), ("docs/openapi.yaml",))
