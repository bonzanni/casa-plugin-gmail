"""The one lock over a data directory's sign-in files.

Every write or removal of a sign-in file, and every read that decides one,
happens under `collect_lock`. It is an `flock` on `collect.lock` in the data
directory, so it serialises every process that shares the directory, and also
two holders in one process (each takes its own file descriptor).

`held()` answers whether this process holds the lock on a directory right now.
It reads a process-local registry kept by `collect_lock`, so code and tests
can check that a write happens under the lock without asking the kernel.
"""
from __future__ import annotations

import errno
import fcntl
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

LOCK_NAME = "collect.lock"

_POLL_S = 0.05

_held: set[str] = set()   # flock lets one holder per directory per process
_held_guard = threading.Lock()


def _key(data_dir) -> str:
    return os.path.realpath(data_dir)


@contextmanager
def collect_lock(data_dir, wait: float = 0.0) -> Iterator[bool]:
    """Take the lock on `data_dir`; yield True when held, False when another
    holder has it. Contention is not an error: the caller decides what not
    getting it means.

    `wait` > 0 keeps trying for that many seconds before giving up. A holder
    is another session's recovery, collect pass or erase, which ends after a
    Google answer or two, so a caller that needs the sign-in can wait it out.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    key = _key(directory)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
            if time.monotonic() >= deadline:
                break
            time.sleep(_POLL_S)
        if acquired:
            with _held_guard:
                _held.add(key)
        yield acquired
    finally:
        if acquired:
            with _held_guard:
                _held.discard(key)
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def held(data_dir) -> bool:
    """True while this process holds `collect_lock` on `data_dir`."""
    with _held_guard:
        return _key(data_dir) in _held
