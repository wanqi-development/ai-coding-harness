"""Build/test replays use repository inputs rather than generated output or mtimes."""

import subprocess
import sys

import pytest

from ai_coding_harness.agent.middleware.validation_input import _PROBE, is_validation_command
from tests.git_repo import git, requires_git

REPO = "/ai_coding/project/repo"


@pytest.mark.parametrize(("command", "validation"), [
    (f"mvn -f {REPO}/pom.xml -pl :service -am -Dtest=ServiceTest test", True),
    (f"cd {REPO}/service && ./mvnw test", True),
    (f"mvn --file={REPO}/pom.xml test", True),
    ("python3 -m pytest tests/test_api.py", True),
    ("mvn -f /tmp/checkout/pom.xml test", False),
    ("mvn --file=/tmp/checkout/pom.xml test", False),
    ("mvn verify deploy", False),
    ("git push", False),
    ("pytest && pytest", False),
    ("pytest\nprintf done", False),
])
def test_recognizes_local_validation_commands(command, validation):
    assert is_validation_command(command, REPO) is validation


@requires_git
def test_probe_ignores_build_artifacts_and_no_op_edits(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "core.autocrlf", "false")
    sources = tmp_path / "src"
    sources.mkdir()
    source = sources / "test_service.py"
    source.write_bytes(b"assert 1 == 1\n")
    git(tmp_path, "add", "src")
    git(tmp_path, "commit", "-qm", "initial")

    def fingerprint():
        return subprocess.check_output(
            [sys.executable, "-c", _PROBE], cwd=tmp_path, text=True,
        ).strip()

    initial = fingerprint()
    assert len(initial) == 64
    source.touch()
    target = tmp_path / "target"
    target.mkdir()
    (target / "result.xml").write_bytes(b"new test report")
    (tmp_path / "build.log").write_bytes(b"new log")
    assert fingerprint() == initial

    source.write_bytes(b"assert 2 == 2\n")
    changed = fingerprint()
    assert changed != initial
    pom = tmp_path / "pom.xml"
    pom.write_bytes(b"<project/>\n")
    with_config = fingerprint()
    assert with_config != changed
    git(tmp_path, "add", "src", "pom.xml")
    git(tmp_path, "commit", "-qm", "validated inputs")
    assert fingerprint() == with_config
