"""Publish complete local evidence without replacing another writer's file."""

import os
from collections.abc import Callable
from pathlib import Path


def publish_new_bytes(
    target: Path, temporary: Path, content: bytes, guard: Callable[[], None]
) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    owns_staging = False
    linked = False
    try:
        with temporary.open("xb") as stream:
            owns_staging = True
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        guard()
        os.link(temporary, target)
        linked = True
        if target.read_bytes() != content:
            raise ValueError("Published evidence differs from the prepared output.")
        guard()
        return target
    except BaseException:
        if linked and target.exists() and target.samefile(temporary):
            target.unlink()
        raise
    finally:
        if owns_staging:
            temporary.unlink(missing_ok=True)
