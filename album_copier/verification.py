"""Compare existing destination files to their originals before allocating names."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import TypeVar

from .parallel import StopSignal, run_jobs


Source = TypeVar("Source")
Reader = Callable[[Source, StopSignal], Iterable[bytes]]
_BLOCK = 1024 * 1024


@dataclass(frozen=True)
class VerifiedFile:
    stat: os.stat_result
    digest: bytes


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _snapshot(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info if _regular(info) else None


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return (_regular(b) and os.path.samestat(a, b)
            and a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns)


def still_identical(path: Path, verified: os.stat_result) -> bool:
    """Check whether the directory entry still names the verified version."""
    current = _snapshot(path)
    return (current is not None and _same_file(verified, current)
            and verified.st_ctime_ns == current.st_ctime_ns)


def _open_no_follow(name: str, flags: int) -> int:
    if os.name != "nt":
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    import _winapi
    import msvcrt

    # Open the reparse point itself if the file was exchanged after lstat.
    # Allow other applications to use the file while its digest is computed.
    file_flag_open_reparse_point = 0x00200000
    share_read_write_delete = 0x7
    handle = _winapi.CreateFile(name, _winapi.GENERIC_READ, share_read_write_delete, 0,
                                _winapi.OPEN_EXISTING, file_flag_open_reparse_point, 0)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise


def _matches(path: Path, before: os.stat_result, expected: bytes, stop: StopSignal) -> bool:
    try:
        with open(path, "rb", opener=_open_no_follow) as file:
            opened = os.fstat(file.fileno())
            if not _same_file(before, opened):
                return False
            digest = hashlib.sha256()
            while not stop.is_set():
                chunk = file.read(_BLOCK)
                if not chunk:
                    break
                digest.update(chunk)
            after = os.fstat(file.fileno())
            return (not stop.is_set() and digest.digest() == expected and _same_file(opened, after)
                    and opened.st_ctime_ns == after.st_ctime_ns and still_identical(path, before))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR) or not still_identical(path, before):
            return False
        raise


def verify_existing(
    source: Source, candidates: dict[str, tuple[set[Path], Reader[Source]]],
    cancel: Event, on_check: Callable[[Path], None], *, max_workers: int,
) -> tuple[dict[tuple[str, Path], VerifiedFile], set[str]]:
    verified = {}
    missing = set()
    lock = Lock()

    def verify(local: Source, original: str, stop: StopSignal):
        paths, read = candidates[original]
        snapshots = []
        for path in sorted(paths):
            if stop.is_set():
                return
            info = _snapshot(path)
            if info is not None:
                snapshots.append((path, info))
        if not snapshots:
            return
        with lock:
            on_check(snapshots[0][0])
        digest = hashlib.sha256()
        received = 0
        try:
            stream = iter(read(local, stop))
            try:
                for chunk in stream:
                    if stop.is_set():
                        return
                    digest.update(chunk)
                    received += len(chunk)
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
        except FileNotFoundError:
            with lock:
                missing.add(original)
            return

        expected = digest.digest()
        for index, (path, before) in enumerate(snapshots):
            if stop.is_set():
                return
            if index:
                with lock:
                    on_check(path)
            if before.st_size == received and _matches(path, before, expected, stop):
                with lock:
                    verified[original, path] = VerifiedFile(before, expected)

    run_jobs(source, list(candidates), cancel, verify, max_workers=max_workers)
    return verified, missing
