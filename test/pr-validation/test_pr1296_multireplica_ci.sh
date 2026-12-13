#!/bin/bash
# Test script for issue #1296: run the multi-replica harness in CI.
#
# Checks the workflow, the Redis freeze selection, and the CI skip allowlist.
# The harness itself runs in .github/workflows/multireplica.yml (service
# containers, several minutes); this script does not start replicas.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

cd "$PROJECT_ROOT"
# shellcheck disable=SC1091
[ -f .venv/bin/activate ] && source .venv/bin/activate

PASSED=0
FAILED=0

print_result() {
    if [ "$1" -eq 0 ]; then
        echo "PASSED: $2"
        PASSED=$((PASSED + 1))
    else
        echo "FAILED: $2"
        FAILED=$((FAILED + 1))
    fi
}

echo "== workflow, publish-workflow regressions, freeze selection, skip allowlist"
python -m pytest \
    atlas/tests/test_multireplica_workflow.py \
    atlas/tests/test_container_publish_workflows.py \
    test/multireplica/test_infra_redis_freeze.py \
    test/multireplica/test_ci_skips.py \
    -q --tb=short -p no:cacheprovider
print_result $? "workflow and freeze unit tests"

echo "== Dockerfile-test ships the workflow into the test image"
grep -q '.github/workflows/multireplica.yml' Dockerfile-test
print_result $? "Dockerfile-test copies multireplica.yml"

echo "== CI points the suite at service containers and keeps logs"
python - <<'PY'
import sys
from pathlib import Path
import yaml
text = Path(".github/workflows/multireplica.yml").read_text(encoding="utf-8")
loaded = yaml.safe_load(text)
job = loaded["jobs"]["multireplica"]
env = job["env"]
assert env["ATLAS_TEST_REDIS_CLIENT_PAUSE"] == "1", env
assert env["ATLAS_MULTIREPLICA_KEEP"] == "1", env
assert "multireplica_tests.sh" in text
assert "ci_skips.py" in text
assert "upload-artifact" in text
print("workflow env and artifact upload are present")
PY
print_result $? "workflow env, CLIENT PAUSE, log upload"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ "$FAILED" -eq 0 ]
