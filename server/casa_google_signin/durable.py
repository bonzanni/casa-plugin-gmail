"""Atomic, crash-durable writes and removals of sign-in files.

Casa's ack is a strict-fsync settlement receipt: once a flow is acked, Casa
treats the plugin's store as already committed. So a write is: the whole
payload into a temp file created 0o600 (it holds a refresh token), fsync it,
publish it by rename, fsync the directory. A crash at any point leaves either
the previous file or the new one, never a torn one.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def tmp_path(path: Path) -> Path:
    """The temp file a write of `path` goes through: a hidden sibling."""
    return path.with_name(f".{path.name}.tmp")


def durable_write(path: Path, payload) -> None:
    """Write `payload` as JSON to `path`, atomically and durably."""
    path = Path(path)
    tmp = tmp_path(path)
    data = json.dumps(payload).encode("utf-8")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:                    # os.write may write less than asked
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    fsync_dir(path.parent)


def fsync_dir(directory: Path) -> None:
    """Make the directory's entries (a rename, an unlink) durable."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def unlink_durably(path: Path) -> bool:
    """Remove `path` and make the removal durable. False when it was already
    absent; any other fault propagates, since the file is still there."""
    path = Path(path)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    fsync_dir(path.parent)
    return True
