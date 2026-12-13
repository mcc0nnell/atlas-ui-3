"""The multi-replica CI job is its own workflow, with service containers (issue #1296)."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
REPO = WORKFLOWS.parents[1]


def _workflow():
    text = (WORKFLOWS / "multireplica.yml").read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    # PyYAML 1.1 parses the mapping key `on` as boolean True.
    triggers = loaded[True] if True in loaded else loaded["on"]
    job = loaded["jobs"]["multireplica"]
    return text, loaded, triggers, job


def _step(job, name):
    return next(step for step in job["steps"] if step.get("name") == name)


def test_job_is_separate_from_the_backend_suite_and_has_its_own_timeout():
    text, loaded, _triggers, job = _workflow()
    assert set(loaded["jobs"]) == {"multireplica"}
    assert job["name"] == "multi-replica"
    assert "needs" not in job
    assert job["timeout-minutes"] == 30
    assert job["timeout-minutes"] != 15
    harness = _step(job, "Run multi-replica harness")
    assert harness["timeout-minutes"] == 20
    assert "continue-on-error" not in harness
    assert "test/multireplica_tests.sh" in harness["run"]
    assert "run_tests.sh" not in text
    # The unit suite's cap stays on ci.yml; this job does not borrow it.
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    assert "multireplica" not in ci["jobs"]


def test_pull_requests_and_nightly_both_run_the_job():
    _text, _loaded, triggers, _job = _workflow()
    paths = [
        "atlas/**",
        "test/multireplica/**",
        "test/multireplica_tests.sh",
        ".github/workflows/multireplica.yml",
    ]
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["pull_request"]["paths"] == paths
    assert triggers["push"]["branches"] == ["main", "develop"]
    assert triggers["push"]["paths"] == paths
    assert "workflow_dispatch" in triggers
    crons = [item["cron"] for item in triggers["schedule"]]
    assert len(crons) == 1
    assert len(crons[0].split()) == 5


def test_services_are_redis_and_postgres_and_the_suite_points_at_them():
    _text, _loaded, _triggers, job = _workflow()
    services = job["services"]
    assert set(services) == {"redis", "postgres"}
    assert services["redis"]["image"] == "redis:7-alpine"
    assert services["postgres"]["image"] == "postgres:16-alpine"
    assert services["redis"]["ports"] == ["6379:6379"]
    assert services["postgres"]["ports"] == ["5432:5432"]
    env = job["env"]
    assert env["ATLAS_TEST_REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert env["ATLAS_TEST_POSTGRES_URL"] == "postgresql://atlas:atlas@127.0.0.1:5432/postgres"
    assert env["ATLAS_TEST_REDIS_CLIENT_PAUSE"] == "1"
    assert env["ATLAS_MULTIREPLICA_KEEP"] == "1"
    assert env["ATLAS_MULTIREPLICA_DIR"].endswith("/multireplica-logs")
    assert "podman" not in _step(job, "Run multi-replica harness")["run"]


def test_postgres_connection_limit_matches_the_harness():
    _text, _loaded, _triggers, job = _workflow()
    step = _step(job, "Raise PostgreSQL max_connections")
    assert "max_connections = 200" in step["run"]
    assert "docker restart" in step["run"]


def test_unexpected_skips_fail_the_job_and_logs_upload_on_failure():
    _text, loaded, _triggers, job = _workflow()
    skips = _step(job, "Fail on unexpected skips")
    assert "ci_skips.py" in skips["run"]
    assert "continue-on-error" not in skips
    upload = _step(job, "Upload replica logs")
    assert upload["if"] == "failure()"
    assert upload["with"]["path"] == "multireplica-logs"
    assert upload["uses"].startswith("actions/upload-artifact@")
    report = _step(job, "Report harness failure")
    assert report["if"] == "failure()"
    assert "GITHUB_STEP_SUMMARY" in report["run"]
    assert "::error::" in report["run"]
    assert loaded["permissions"]["actions"] == "write"


def test_release_gate_does_not_require_the_path_filtered_job():
    """A version-bump PR does not touch atlas/ or the harness, so this check
    does not run on it. Requiring the check would stall the weekly release."""
    release = yaml.safe_load((WORKFLOWS / "release-weekly.yml").read_text(encoding="utf-8"))
    checks = next(
        step["env"]["REQUIRED_CHECKS"]
        for step in release["jobs"]["release"]["steps"]
        if "REQUIRED_CHECKS" in step.get("env", {})
    )
    assert "multi-replica" not in checks.split(",")
    assert "multireplica" not in checks.split(",")


def test_test_image_copies_the_workflow():
    dockerfile = REPO / "Dockerfile-test"
    if not dockerfile.exists():
        pytest.skip("Dockerfile-test not present (test image does not COPY top-level Dockerfiles)")
    text = dockerfile.read_text(encoding="utf-8")
    assert ".github/workflows/multireplica.yml" in text
