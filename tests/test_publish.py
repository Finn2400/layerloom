"""Finished work must survive a destination that another program has open."""
from __future__ import annotations

import errno
import os
import stat
import sys

import pytest

from layerloom import publish


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    waits = []
    monkeypatch.setattr(publish.time, "sleep", waits.append)
    return waits


def _locked(monkeypatch, destination, *, times=None, error=None):
    """Make ``destination`` behave like a file that Windows has locked."""
    replace, calls = os.replace, []

    def guarded(source, target):
        if os.fspath(target) == os.fspath(destination):
            calls.append(target)
            if times is None or len(calls) <= times:
                raise error or PermissionError(errno.EACCES, "used by another process", os.fspath(target))
        return replace(source, target)

    monkeypatch.setattr(os, "replace", guarded)
    return calls


def _files(folder):
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def test_publish_replaces_an_ordinary_file(tmp_path, no_waiting):
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    assert publish.publish_file(staged, output) == output
    assert _files(tmp_path) == {"model.3mf": b"new"}
    assert publish.new_name_note(output, output) is None and not no_waiting


def test_short_lock_is_waited_out(tmp_path, monkeypatch, no_waiting):
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    calls = _locked(monkeypatch, output, times=3)
    assert publish.publish_file(staged, output, allow_new_name=True) == output
    assert len(calls) == 4 and no_waiting == list(publish.RETRY_DELAYS[:3])
    assert _files(tmp_path) == {"model.3mf": b"new"}


def test_locked_file_keeps_both_the_old_file_and_the_finished_work(tmp_path, monkeypatch, no_waiting):
    staged, output = tmp_path / "staged", tmp_path / "painted dragon – 彩色.3mf"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    (tmp_path / "painted dragon – 彩色 (2).3mf").write_bytes(b"earlier")
    _locked(monkeypatch, output)
    saved = publish.publish_file(staged, output, allow_new_name=True)
    assert saved == tmp_path / "painted dragon – 彩色 (3).3mf"
    assert _files(tmp_path) == {output.name: b"old", "painted dragon – 彩色 (2).3mf": b"earlier",
                                saved.name: b"new"}
    note = publish.new_name_note(output, saved)
    assert output.name in note and saved.name in note
    assert sum(no_waiting) == pytest.approx(1.5)


def test_locked_file_raises_unless_a_new_name_is_allowed(tmp_path, monkeypatch):
    staged, output = tmp_path / "staged", tmp_path / "project.llpaint"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    _locked(monkeypatch, output)
    with pytest.raises(PermissionError, match="another process"):
        publish.publish_file(staged, output)
    assert _files(tmp_path) == {"staged": b"new", "project.llpaint": b"old"}


@pytest.mark.parametrize("winerror", [32, 1224])
def test_windows_lock_codes_count_as_blocked(tmp_path, monkeypatch, winerror):
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    error = OSError(errno.EINVAL, "file in use")
    error.winerror = winerror
    _locked(monkeypatch, output, error=error)
    assert publish.publish_file(staged, output, allow_new_name=True).name == "model (2).3mf"


def test_a_file_that_another_program_has_open(tmp_path):
    """Nothing is simulated here: Windows refuses to replace an open file, other systems replace it."""
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    with open(output, "rb") as other_program:
        saved = publish.publish_file(staged, output, allow_new_name=True)
        assert other_program.read() == b"old"
    expected = {"model.3mf": b"old", "model (2).3mf": b"new"} if os.name == "nt" else {"model.3mf": b"new"}
    assert _files(tmp_path) == expected and saved.read_bytes() == b"new"


def test_other_failures_are_reported_at_once(tmp_path, monkeypatch, no_waiting):
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    _locked(monkeypatch, output, error=OSError(errno.ENOSPC, "disk full"))
    with pytest.raises(OSError, match="disk full"):
        publish.publish_file(staged, output, allow_new_name=True)
    assert not no_waiting and staged.exists()


def test_failed_writing_keeps_the_old_file_and_leaves_nothing_behind(tmp_path):
    output = tmp_path / "labeled.3mf"
    output.write_bytes(b"old")
    with pytest.raises(RuntimeError, match="stopped halfway"):
        with publish.atomic_output(output) as pending:
            pending.write_bytes(b"half")
            raise RuntimeError("stopped halfway")
    assert _files(tmp_path) == {"labeled.3mf": b"old"}
    with publish.atomic_output(output) as pending:
        pending.write_bytes(b"new")
    assert _files(tmp_path) == {"labeled.3mf": b"new"}


@pytest.mark.skipif(sys.platform != "darwin", reason="Uses the macOS locked-file flag")
def test_a_file_locked_in_finder_is_kept(tmp_path):
    staged, output = tmp_path / "staged", tmp_path / "model.3mf"
    staged.write_bytes(b"new")
    output.write_bytes(b"old")
    os.chflags(output, stat.UF_IMMUTABLE)
    try:
        assert publish.publish_file(staged, output, allow_new_name=True).name == "model (2).3mf"
        assert _files(tmp_path) == {"model.3mf": b"old", "model (2).3mf": b"new"}
    finally:
        os.chflags(output, 0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_staging_files_have_ordinary_permissions(tmp_path):
    ordinary = tmp_path / "ordinary"
    ordinary.write_bytes(b"")
    staged = publish.staging_path(tmp_path / "project.llpaint")
    assert staged.parent == tmp_path and staged.suffix == ".llpaint" and staged.name.startswith(".")
    assert stat.S_IMODE(staged.stat().st_mode) == stat.S_IMODE(ordinary.stat().st_mode)
