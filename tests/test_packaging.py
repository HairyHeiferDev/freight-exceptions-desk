"""Guards for how the project is run. The first test is the regression test for the
bug where plain `pytest` failed with "No module named 'app'" (only `python -m pytest`
worked), which would have turned the CI run red on the first push."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def run_cli(args, cwd=ROOT):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}   # no help from the environment
    exe = shutil.which("pytest")
    if exe is None:
        pytest.skip("the pytest console script is not on PATH")
    return subprocess.run([exe, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def test_plain_pytest_can_import_the_app():
    """Runs the real `pytest` command (the one in the README and CI), not `python -m pytest`,
    because `python -m` adds the current folder to sys.path and hides this bug."""
    r = run_cli(["--collect-only", "-q", "tests/test_api.py"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "No module named 'app'" not in r.stdout + r.stderr


def test_pytest_works_from_a_subfolder():
    r = run_cli(["--collect-only", "-q", "test_api.py"], cwd=ROOT / "tests")
    assert r.returncode == 0, r.stdout + r.stderr


def test_pytest_ini_sets_the_import_path():
    ini = (ROOT / "pytest.ini").read_text()
    assert "pythonpath = ." in ini and "testpaths = tests" in ini


def test_ci_and_readme_use_the_same_test_command():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "pytest -q" in ci and "pytest -q" in readme


def test_runtime_requirements_do_not_ship_test_tools():
    runtime = (ROOT / "requirements.txt").read_text().lower()
    assert "pytest" not in runtime and "httpx" not in runtime
    dev = (ROOT / "requirements-dev.txt").read_text().lower()
    assert "pytest" in dev and "httpx" in dev and "-r requirements.txt" in dev


def test_dockerfile_does_not_run_as_root():
    assert "USER " in (ROOT / "Dockerfile").read_text()


def test_this_interpreter_is_supported():
    assert sys.version_info >= (3, 10)
