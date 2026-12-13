"""Redis freeze selection: podman pause, or CLIENT PAUSE on a disposable server."""

from __future__ import annotations

from pathlib import Path

import pytest
from harness.infra import (
    CLIENT_PAUSE_MS,
    InfraUnavailable,
    SharedInfra,
    freeze_redis,
    redis_outage_skip_reason,
    thaw_redis,
)
from harness.workdir import prepare_harness_dir


def _infra(**kwargs) -> SharedInfra:
    defaults = dict(
        redis_url="redis://127.0.0.1:6399/0",
        postgres_url="postgresql://unused",
        redis_key_prefix="t",
    )
    defaults.update(kwargs)
    return SharedInfra(**defaults)


def test_supplied_redis_skips_unless_client_pause_is_enabled(monkeypatch):
    monkeypatch.delenv("ATLAS_TEST_REDIS_CLIENT_PAUSE", raising=False)
    infra = _infra()
    assert redis_outage_skip_reason(infra)
    with pytest.raises(InfraUnavailable):
        freeze_redis(infra)


def test_supplied_redis_pauses_every_command(monkeypatch):
    monkeypatch.setenv("ATLAS_TEST_REDIS_CLIENT_PAUSE", "1")
    commands = []

    class Fake:
        def execute_command(self, *args):
            commands.append(args)
            return b"OK"

        def close(self):
            pass

    def from_url(url, **kwargs):
        assert url == "redis://127.0.0.1:6399/0"
        assert kwargs["socket_timeout"] in (2, 10)
        return Fake()

    import redis

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    infra = _infra()
    assert redis_outage_skip_reason(infra) is None
    freeze_redis(infra)
    thaw_redis(infra)
    pause = next(command for command in commands if command[:2] == ("CLIENT", "PAUSE"))
    assert pause == ("CLIENT", "PAUSE", CLIENT_PAUSE_MS, "ALL")
    assert ("CLIENT", "UNPAUSE") in commands


def test_thaw_waits_out_a_pause_that_blocks_unpause(monkeypatch):
    """Redis 7.0 pauses CLIENT UNPAUSE along with every other command."""
    monkeypatch.setenv("ATLAS_TEST_REDIS_CLIENT_PAUSE", "1")
    calls = []

    class Fake:
        def execute_command(self, *args):
            calls.append(args)
            if args[:2] == ("CLIENT", "UNPAUSE"):
                raise redis.exceptions.TimeoutError("Timeout reading from socket")
            return b"OK"

        def ping(self):
            calls.append(("PING",))
            return True

        def close(self):
            pass

    def from_url(url, **kwargs):
        return Fake()

    import redis

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    slept = []
    monkeypatch.setattr("harness.infra.time.sleep", lambda seconds: slept.append(seconds))
    freeze_redis(_infra())
    thaw_redis(_infra())
    assert ("CLIENT", "UNPAUSE") in calls
    assert ("PING",) in calls
    assert slept and slept[0] > 1


def test_harness_container_is_frozen_with_podman(monkeypatch):
    monkeypatch.setenv("ATLAS_TEST_REDIS_CLIENT_PAUSE", "1")
    monkeypatch.setattr("harness.infra.shutil.which", lambda _name: "/usr/bin/podman")
    ran = []

    class Result:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **kwargs):
        ran.append(list(cmd))
        return Result()

    monkeypatch.setattr("harness.infra.subprocess.run", fake_run)
    infra = _infra(redis_container="atlas-mr-redis-abc")
    freeze_redis(infra)
    thaw_redis(infra)
    assert ran == [
        ["/usr/bin/podman", "pause", "atlas-mr-redis-abc"],
        ["/usr/bin/podman", "unpause", "atlas-mr-redis-abc"],
    ]


def test_harness_dir_refuses_the_repository_and_a_checkout(monkeypatch, tmp_path):
    repo = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("ATLAS_MULTIREPLICA_DIR", str(repo))
    with pytest.raises(RuntimeError, match="repository"):
        prepare_harness_dir()

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    monkeypatch.setenv("ATLAS_MULTIREPLICA_DIR", str(checkout))
    with pytest.raises(RuntimeError, match="git checkout"):
        prepare_harness_dir()


def test_harness_dir_uses_a_dedicated_directory(monkeypatch, tmp_path):
    target = tmp_path / "logs"
    target.mkdir()
    (target / "stale.log").write_text("old")
    monkeypatch.setenv("ATLAS_MULTIREPLICA_DIR", str(target))
    path = prepare_harness_dir()
    assert path == target.resolve()
    assert path.is_dir()
    assert not (path / "stale.log").exists()
