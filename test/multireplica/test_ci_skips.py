"""The CI log check allows only the PostgreSQL outage skip."""

from __future__ import annotations

from ci_skips import unexpected_skips

POSTGRES = (
    "test/multireplica/test_failure_exercises.py::"
    "test_postgres_outage_is_visible_and_recovers SKIPPED (needs a container)"
)
REDIS = (
    "test/multireplica/test_oidc_sessions_across_replicas.py::"
    "test_redis_outage_fails_closed_without_a_login_loop SKIPPED (no container)"
)
SUMMARY = "SKIPPED [1] test/multireplica/test_failure_exercises.py:151: needs a container"


def test_postgres_outage_skip_is_allowed():
    assert unexpected_skips(POSTGRES + "\n" + SUMMARY) == []


def test_a_skipped_redis_outage_is_reported():
    assert unexpected_skips(POSTGRES + "\n" + REDIS) == [
        "test/multireplica/test_oidc_sessions_across_replicas.py::"
        "test_redis_outage_fails_closed_without_a_login_loop"
    ]


def test_summary_lines_without_a_node_id_are_ignored():
    assert unexpected_skips(SUMMARY) == []
