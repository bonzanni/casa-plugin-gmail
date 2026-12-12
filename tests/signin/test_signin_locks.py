"""`collect_lock` serialises everything that reads and writes the sign-in, in
every process that shares the data directory; `held()` says whether this
process holds it, so a test (or an assertion) can check that a write happens
under it."""
import errno
import os
import stat
import subprocess
import sys
import threading
import time

import pytest

from casa_google_signin import locks
from casa_google_signin.locks import LOCK_NAME, collect_lock, held


def test_the_lock_file_name_is_fixed():
    assert LOCK_NAME == "collect.lock"


def test_the_lock_is_exclusive_across_holders(tmp_path):
    with collect_lock(tmp_path) as first:
        assert first is True
        with collect_lock(tmp_path) as second:
            assert second is False


def test_the_lock_is_reacquirable_after_release(tmp_path):
    with collect_lock(tmp_path) as a:
        assert a is True
    with collect_lock(tmp_path) as b:
        assert b is True


def test_the_lock_creates_the_directory_and_a_private_lock_file(tmp_path):
    data_dir = tmp_path / "data" / "nested"
    with collect_lock(data_dir) as got:
        assert got is True
    assert stat.S_IMODE(os.stat(data_dir / LOCK_NAME).st_mode) == 0o600


def _hold_in_another_process(data_dir, seconds):
    """Start a process that holds the lock for `seconds`; return once it does."""
    code = (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(data_dir / LOCK_NAME)!r}, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        f"time.sleep({seconds})\n"
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_another_process_holding_it_means_not_held_here(tmp_path):
    proc = _hold_in_another_process(tmp_path, 5)
    try:
        with collect_lock(tmp_path) as got:
            assert got is False
            assert held(tmp_path) is False
    finally:
        proc.kill()
        proc.wait()


def test_wait_gives_up_after_the_wait(tmp_path):
    proc = _hold_in_another_process(tmp_path, 5)
    try:
        start = time.monotonic()
        with collect_lock(tmp_path, wait=0.3) as got:
            elapsed = time.monotonic() - start
            assert got is False
        assert 0.3 <= elapsed < 2.0
    finally:
        proc.kill()
        proc.wait()


def test_wait_takes_the_lock_when_the_other_holder_lets_go(tmp_path):
    proc = _hold_in_another_process(tmp_path, 0.3)
    try:
        with collect_lock(tmp_path, wait=5) as got:
            assert got is True
            assert held(tmp_path) is True
    finally:
        proc.wait()


def test_held_is_true_only_while_this_process_holds_it(tmp_path):
    assert held(tmp_path) is False
    with collect_lock(tmp_path) as got:
        assert got is True
        assert held(tmp_path) is True
        with collect_lock(tmp_path) as second:
            assert second is False
            assert held(tmp_path) is True       # the first holder still has it
        assert held(tmp_path) is True
    assert held(tmp_path) is False


def test_held_is_false_after_the_block_raises(tmp_path):
    with pytest.raises(RuntimeError):
        with collect_lock(tmp_path):
            raise RuntimeError("boom")
    assert held(tmp_path) is False
    with collect_lock(tmp_path) as again:
        assert again is True


def test_held_names_the_directory_however_it_is_spelled(tmp_path, monkeypatch):
    real = tmp_path / "data"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.chdir(tmp_path)
    with collect_lock("data/"):
        assert held(real) is True
        assert held(str(link)) is True
        assert held(tmp_path) is False          # another directory


def test_held_is_per_directory(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    with collect_lock(a):
        assert held(a) is True
        assert held(b) is False


def test_held_does_not_count_another_thread_contending(tmp_path):
    """A thread that fails to take the lock must not clear the holder's mark."""
    results = []
    with collect_lock(tmp_path):
        def contend():
            with collect_lock(tmp_path) as got:
                results.append(got)
        t = threading.Thread(target=contend)
        t.start()
        t.join()
        assert results == [False]
        assert held(tmp_path) is True


def test_a_lock_fault_that_is_not_contention_propagates(tmp_path, monkeypatch):
    def broken(fd, op):
        raise OSError(errno.EBADF, "bad file descriptor")
    monkeypatch.setattr(locks.fcntl, "flock", broken)
    with pytest.raises(OSError) as caught:
        with collect_lock(tmp_path):
            pass                                 # pragma: no cover
    assert caught.value.errno == errno.EBADF
    assert held(tmp_path) is False
