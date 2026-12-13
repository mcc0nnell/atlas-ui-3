"""Where a multi-replica run keeps replica logs and side effects."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def prepare_harness_dir() -> Path:
    """Directory for replica logs and side effects.

    ``ATLAS_MULTIREPLICA_DIR`` pins the path so CI can upload it. The default
    is a fresh temporary directory. Refuses the repository root, a filesystem
    root, or any directory that contains a ``.git`` checkout: the caller
    clears the directory before the run.
    """
    configured = os.environ.get("ATLAS_MULTIREPLICA_DIR")
    if not configured:
        return Path(tempfile.mkdtemp(prefix="atlas-multireplica-"))
    path = Path(configured).expanduser().resolve()
    repo = Path(__file__).resolve().parents[3]
    if path == Path(path.anchor) or path == repo or path in repo.parents:
        raise RuntimeError(
            f"ATLAS_MULTIREPLICA_DIR={path} is the repository or a filesystem root; "
            "choose a dedicated subdirectory"
        )
    if (path / ".git").exists():
        raise RuntimeError(f"ATLAS_MULTIREPLICA_DIR={path} contains a git checkout")
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path
