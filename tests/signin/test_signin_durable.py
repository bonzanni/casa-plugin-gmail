"""Every write of a sign-in file is atomic and crash-durable.

Casa's ack is a strict-fsync settlement receipt: once a flow is acked, Casa
treats the plugin's store as already committed. So the order is the whole
guarantee: write the temp file in full, fsync it, publish it by rename, then
fsync the directory entry.
"""
import json
import os
import stat
from pathlib import Path

import pytest

from casa_google_signin import durable


def _spy_order(monkeypatch):
    real_fsync, real_replace, real_unlink = os.fsync, os.replace, os.unlink
    calls = []

    def spy_fsync(fd):
        calls.append("fsync:dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync:file")
        return real_fsync(fd)

    def spy_replace(src, dst):
        calls.append("replace")
        return real_replace(src, dst)

    def spy_unlink(path, *a, **k):
        calls.append("unlink")
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(durable.os, "fsync", spy_fsync)
    monkeypatch.setattr(durable.os, "replace", spy_replace)
    monkeypatch.setattr(durable.os, "unlink", spy_unlink)
    return calls


def test_the_temp_file_is_a_hidden_sibling():
    assert durable.tmp_path(Path("/d/oauth_token.json")) == Path("/d/.oauth_token.json.tmp")


def test_write_fsyncs_the_file_before_replacing_and_the_directory_after(tmp_path, monkeypatch):
    calls = _spy_order(monkeypatch)
    durable.durable_write(tmp_path / "f.json", {"v": 1})
    assert calls == ["fsync:file", "replace", "fsync:dir"]


def _spy_what_is_synced(monkeypatch, path):
    """At each fsync: for a file, whether the descriptor is the temp file
    (device and inode) and then the temp file's bytes; for a directory, its
    identity."""
    real_fsync = os.fsync
    synced = []

    def spy_fsync(fd):
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            synced.append(("dir", (st.st_dev, st.st_ino)))
        else:
            tmp = durable.tmp_path(path)
            is_tmp = tmp.exists() and (st.st_dev, st.st_ino) == (os.stat(tmp).st_dev,
                                                                 os.stat(tmp).st_ino)
            synced.append(("file", is_tmp, tmp.read_bytes() if is_tmp else None))
        return real_fsync(fd)

    monkeypatch.setattr(durable.os, "fsync", spy_fsync)
    return synced


def test_the_file_fsync_comes_after_the_whole_payload_and_the_dir_fsync_is_the_parent(
        tmp_path, monkeypatch):
    """A write fsynced before its bytes, an fsync of the file being replaced,
    or a sync of some other directory loses the payload or the rename on a
    crash. An existing destination is in place, as on every overwrite."""
    path = tmp_path / "store" / "f.json"
    path.parent.mkdir()
    path.write_bytes(b'{"token": "old"}')
    payload = {"token": "rt", "v": 4}
    synced = _spy_what_is_synced(monkeypatch, path)
    durable.durable_write(path, payload)
    parent = os.stat(path.parent)
    assert synced == [("file", True, json.dumps(payload).encode("utf-8")),
                      ("dir", (parent.st_dev, parent.st_ino))]


def test_unlink_durably_fsyncs_the_parent_directory(tmp_path, monkeypatch):
    path = tmp_path / "store" / "f.json"
    path.parent.mkdir()
    path.write_text("{}")
    synced = _spy_what_is_synced(monkeypatch, path)
    assert durable.unlink_durably(path) is True
    parent = os.stat(path.parent)
    assert synced == [("dir", (parent.st_dev, parent.st_ino))]


@pytest.mark.parametrize("payload", [{"v": 4, "token": "rt"}, 7, ["a", 1]])
def test_the_payload_is_written_as_json(tmp_path, payload):
    path = tmp_path / "f.json"
    durable.durable_write(path, payload)
    assert json.loads(path.read_text()) == payload


def test_a_write_leaves_no_temp_file(tmp_path):
    durable.durable_write(tmp_path / "f.json", {"v": 1})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]


def test_files_are_written_0o600(tmp_path):
    """A sign-in file holds a refresh token."""
    path = tmp_path / "f.json"
    durable.durable_write(path, {"v": 1})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_a_crash_between_temp_write_and_replace_leaves_the_previous_file_intact(
        tmp_path, monkeypatch):
    path = tmp_path / "f.json"
    durable.durable_write(path, {"token": "old"})

    def crash(src, dst):
        raise OSError("power cut")
    monkeypatch.setattr(durable.os, "replace", crash)

    with pytest.raises(OSError):
        durable.durable_write(path, {"token": "new"})
    assert json.loads(path.read_text()) == {"token": "old"}


def test_a_leftover_longer_temp_file_is_overwritten_whole(tmp_path):
    """A crash before the rename can leave a temp file behind; the next,
    shorter write must not keep its tail."""
    path = tmp_path / "f.json"
    durable.tmp_path(path).write_text("x" * 200)
    durable.durable_write(path, {"token": "new"})
    assert json.loads(path.read_text()) == {"token": "new"}


def test_a_short_os_write_still_writes_the_whole_payload(tmp_path, monkeypatch):
    real = os.write
    monkeypatch.setattr(durable.os, "write", lambda fd, b: real(fd, bytes(b[:5])))
    path = tmp_path / "f.json"
    durable.durable_write(path, {"token": "rt-long-enough-to-need-several-writes"})
    monkeypatch.undo()
    assert json.loads(path.read_text()) == {"token": "rt-long-enough-to-need-several-writes"}


def test_fsync_dir_fsyncs_the_directory(tmp_path, monkeypatch):
    calls = _spy_order(monkeypatch)
    durable.fsync_dir(tmp_path)
    assert calls == ["fsync:dir"]


def test_unlink_durably_removes_then_fsyncs_the_directory(tmp_path, monkeypatch):
    path = tmp_path / "f.json"
    path.write_text("{}")
    calls = _spy_order(monkeypatch)
    assert durable.unlink_durably(path) is True
    assert not path.exists()
    assert calls == ["unlink", "fsync:dir"]


def test_unlink_durably_of_a_missing_file_is_false_and_touches_nothing(tmp_path, monkeypatch):
    calls = _spy_order(monkeypatch)
    assert durable.unlink_durably(tmp_path / "absent.json") is False
    assert calls == ["unlink"]


def test_unlink_durably_lets_any_other_fault_through(tmp_path):
    """Only "already gone" is a quiet outcome: a file that could not be
    removed is still there, and the caller must know."""
    directory = tmp_path / "d"
    directory.mkdir()
    with pytest.raises(OSError) as caught:
        durable.unlink_durably(directory)           # a directory cannot be unlinked
    assert not isinstance(caught.value, FileNotFoundError)
