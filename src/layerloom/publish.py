"""Put finished files in place without losing them.

Windows refuses to replace a file while a slicer, virus scanner or cloud-sync
client has it open. LayerLoom only finds out after a long conversion is done,
so it waits briefly for short locks and, where the caller allows it, keeps the
finished work under a free name instead of deleting it.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import secrets
import time


# About 1.5 s in total: enough for a scanner or sync client to let go.
RETRY_DELAYS = (0.1, 0.2, 0.4, 0.8)
_BLOCKED_ERRNO = {errno.EACCES, errno.EPERM, errno.EBUSY}
# Access denied, sharing violation, lock violation, file mapped by a program.
_BLOCKED_WINERROR = {5, 32, 33, 1224}


def _is_blocked(exc: OSError) -> bool:
    return exc.errno in _BLOCKED_ERRNO or getattr(exc, "winerror", None) in _BLOCKED_WINERROR \
        or isinstance(exc, PermissionError)


def staging_path(destination: str | os.PathLike) -> Path:
    """Create an empty hidden file beside ``destination`` to write into.

    ``tempfile.mkstemp`` makes files that only their owner may read, and a
    rename keeps that restriction. A normally created file follows the usual
    rules, so other people can open results saved in a shared folder.
    """
    destination = Path(destination)
    while True:
        path = destination.with_name(f".{destination.stem}.{secrets.token_hex(4)}{destination.suffix}")
        try:
            with open(path, "xb"):
                return path
        except FileExistsError:
            continue


def _free_name(path: Path) -> Path:
    number = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        if not os.path.lexists(candidate):
            return candidate
        number += 1


def publish_file(staged: str | os.PathLike, destination: str | os.PathLike,
                 *, allow_new_name: bool = False) -> Path:
    """Atomically move ``staged`` over ``destination``; return the final path.

    Short locks are retried. If the old file still cannot be replaced, either
    raise or, with ``allow_new_name``, keep the finished work beside it. Callers
    that allow a new name must show the returned path, not the requested one.
    """
    destination = Path(destination)
    for delay in (*RETRY_DELAYS, None):
        try:
            os.replace(staged, destination)
            return destination
        except OSError as exc:
            if not _is_blocked(exc):
                raise
            if delay is None:
                blocked = exc
                break
            time.sleep(delay)
    if not allow_new_name:
        raise blocked
    alternative = _free_name(destination)
    try:
        os.replace(staged, alternative)
    except OSError:
        raise blocked from None
    return alternative


@contextmanager
def atomic_output(destination: str | os.PathLike):
    """Yield a private path to write; publish it only when the block succeeds."""
    staged = staging_path(destination)
    try:
        yield staged
        publish_file(staged, destination)
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError:  # A scanner may hold it; never hide the real outcome.
            pass


def new_name_note(requested: str | os.PathLike, actual: str | os.PathLike) -> str | None:
    """Explain a result that had to be saved beside the file it should replace."""
    requested, actual = Path(requested), Path(actual)
    if requested == actual:
        return None
    return (f"{requested.name} could not be replaced; it may be open in another program or read-only. "
            f"This result was saved as {actual.name}. The older file is unchanged.")
