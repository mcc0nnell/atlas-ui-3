"""Which multi-replica skips are expected when CI supplies Redis and PostgreSQL.

Service containers cannot be paused with ``podman pause``. Redis outages use
``CLIENT PAUSE`` instead, so those tests run. PostgreSQL has no equivalent, so
its outage test skips. Any other skip means a cross-replica check did not run.
"""

from __future__ import annotations

import sys

# Node ids pytest -v prints before " SKIPPED". Matched by suffix so a rootdir
# prefix cannot hide an allowed skip or let an unexpected one through.
ALLOWED_SKIP_SUFFIXES = (
    "test_failure_exercises.py::test_postgres_outage_is_visible_and_recovers",
)


def skipped_nodeids(log: str) -> list[str]:
    """Verbose pytest lines that skipped a test, as node ids."""
    found: list[str] = []
    for line in log.splitlines():
        head, sep, _tail = line.partition(" SKIPPED")
        if not sep or "::" not in head:
            continue
        node = head.strip().split()[-1]
        if "::" not in node:
            continue
        found.append(node)
    return found


def unexpected_skips(log: str) -> list[str]:
    """Skipped node ids that are not the PostgreSQL container outage."""
    return [
        node for node in skipped_nodeids(log)
        if not any(node.endswith(suffix) for suffix in ALLOWED_SKIP_SUFFIXES)
    ]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python test/multireplica/ci_skips.py <pytest-log>", file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8", errors="replace") as handle:
        log = handle.read()
    bad = unexpected_skips(log)
    if bad:
        print("unexpected multi-replica skips (these checks did not run):", file=sys.stderr)
        for node in bad:
            print(f"  {node}", file=sys.stderr)
        return 1
    allowed = [node for node in skipped_nodeids(log) if node not in bad]
    if allowed:
        print(f"allowed skips: {len(allowed)} (PostgreSQL container outage only)")
    else:
        print("no skips")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
