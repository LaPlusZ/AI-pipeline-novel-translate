import re
import tomllib

import yaml

from novel_translator.config import PROJECT_ROOT


def _dep_names(specs: list[str]) -> set[str]:
    names = set()
    for spec in specs:
        match = re.match(r"^[A-Za-z0-9_.-]+", spec.strip())
        assert match, f"Unrecognized requirement spec: {spec!r}"
        names.add(match.group(0))
    return names


def test_pyproject_has_dev_tooling_ruff_mypy_and_static_package_data():
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    opt_deps = pyproject["project"]["optional-dependencies"]
    assert "test" in opt_deps
    assert "dev" in opt_deps
    dev_names = _dep_names(opt_deps["dev"])
    assert {"ruff", "mypy", "types-PyYAML", "pytest"}.issubset(dev_names)

    ruff = pyproject["tool"]["ruff"]
    assert ruff["target-version"] == "py312"
    assert ruff["line-length"] == 120
    assert "select" in ruff["lint"] and ruff["lint"]["select"]

    mypy = pyproject["tool"]["mypy"]
    assert mypy["python_version"] == "3.12"
    assert mypy["ignore_missing_imports"] is True

    package_data = pyproject["tool"]["setuptools"]["package-data"]["novel_translator"]
    assert "static/*" in package_data
    static_dir = PROJECT_ROOT / "src" / "novel_translator" / "static"
    assert static_dir.is_dir()
    assert any(static_dir.iterdir())


def test_github_actions_ci_workflow_runs_lint_python_and_node_tests():
    workflow_path = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
    assert workflow_path.is_file()
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))

    # PyYAML parses unquoted YAML 1.1 `on:` key as boolean True.
    triggers = workflow.get("on") if "on" in workflow else workflow.get(True)
    assert isinstance(triggers, dict)
    assert "push" in triggers
    assert "pull_request" in triggers

    jobs = workflow["jobs"]
    assert jobs
    job = next(iter(jobs.values()))
    assert "ubuntu" in str(job["runs-on"]).lower()

    steps = job["steps"]
    setup_python = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-python@")]
    setup_node = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert setup_python and str(setup_python[0]["with"]["python-version"]) == "3.12"
    assert setup_node and str(setup_node[0]["with"]["node-version"]) == "22"

    run_commands = "\n".join(str(s.get("run", "")) for s in steps if "run" in s)
    assert ".[test,dev]" in run_commands
    assert "ruff check src tests" in run_commands
    assert "pytest -q --basetemp .pytest_tmp" in run_commands
    assert "node --test tests/*.test.mjs" in run_commands
