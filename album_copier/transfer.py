"""Plan and copy original resources from a read-only media source."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from itertools import count
from pathlib import Path
from threading import Event, Lock
from typing import Protocol

from .checkpoint import WORK_DIR, checkpoint_bytes, cleanup_verified, copy_verified
from .parallel import DEFAULT_WORKERS, StopSignal, run_jobs
from .verification import VerifiedFile, still_identical, verify_existing

from .models import Album, Asset, DeviceDisconnectedError, Resource


class MediaSource(Protocol):
    def resolve_companion(self, path: str) -> str: ...
    def stat_size(self, path: str) -> int: ...
    def iter_file(self, path: str) -> Iterable[bytes]: ...
    def file_info(self, path: str) -> tuple[int, str]: ...
    def file_version(self, path: str) -> str: ...
    def iter_file_from(self, path: str, offset: int, version: str) -> Iterable[bytes]: ...


@dataclass(frozen=True)
class Progress:
    phase: str
    current_file: str
    completed: int
    total: int
    file_fraction: float = 0.0
    active_files: int = 0
    completed_bytes: int = 0
    total_bytes: int = 0


@dataclass(frozen=True)
class CopyResult:
    copied: int
    skipped: int
    remaining: tuple[str, ...]
    cloud_only: tuple[str, ...]
    cancelled: bool
    error: str | None
    disconnected: bool = False
    resumed_bytes: int = 0


@dataclass
class _Entry:
    resource: Resource
    target: Path
    device_id: str | None
    asset_id: str
    size: int | None = None
    version: str | None = None
    digest: bytes | None = None
    done: bool = False
    copied: bool = False
    unavailable: bool = False

    @property
    def identity(self) -> str:
        return json.dumps([self.device_id, self.asset_id, self.resource.path])

    @property
    def needs_download(self) -> bool:
        return self.unavailable and (self.resource.cloud_only or self.resource.cloud_backed)

    @property
    def label(self) -> str:
        return str(Path(self.target.parent.name, self.target.name))


class _Cancelled(Exception):
    pass


class _OriginalMissing(Exception):
    pass


def _check_cancel(cancel: StopSignal) -> None:
    if cancel.is_set():
        raise _Cancelled


_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]) *(?:\.|$)", re.I)
_MOTION = {".mov", ".mp4", ".m4v"}
_STABLE_SUFFIX = re.compile(r" \(([a-f0-9]{10})(?:-([1-9][0-9]*))?\)")


def _clip(text: str, units: int) -> str:
    # Windows limits a path component in UTF-16 code units.
    return text.encode("utf-16-le")[:units * 2].decode("utf-16-le", errors="ignore")


def _safe_name(name: str) -> str:
    clean = _INVALID.sub("_", name).strip().rstrip(". ") or "Untitled"
    if _RESERVED.match(clean):
        clean = "_" + clean
    return clean


def _key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _fingerprint(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]


def _ending(identity: str, attempt: int) -> str:
    if attempt == 0:
        return ""
    extra = "" if attempt == 1 else f"-{attempt}"
    return f" ({_fingerprint(identity)}{extra})"


def _fit_names(stem: str, suffixes: list[str]) -> list[str]:
    # One stem must fit every component, even when the extensions differ in length.
    available = 250 - max(len(suffix.encode("utf-16-le")) // 2 for suffix in suffixes)
    shortened = _clip(stem, available).rstrip(". ") or "Untitled"
    return [_safe_name(shortened + suffix) for suffix in suffixes]


def _album_names(albums: list[Album]) -> dict[str, str]:
    bases = {album.id: _safe_name(_clip(album.name, 240)) for album in albums}
    counts = Counter(_key(name) for name in bases.values())
    used = set(counts)
    names = {}
    for identity, base in sorted(bases.items()):
        name = base
        if counts[_key(base)] > 1:
            attempt = 1
            while True:
                name, = _fit_names(base, [_ending(identity, attempt)])
                if _key(name) not in used:
                    break
                attempt += 1
            used.add(_key(name))
        names[identity] = name
    return names


def _resource_names(asset: Asset, attempt: int) -> list[str]:
    filenames = [_safe_name(resource.filename) for resource in asset.resources]
    # A Live Photo's motion resource can have a different catalog filename.
    anchor = next((name for name in filenames if Path(name).suffix.lower() not in _MOTION), filenames[0])
    stem = Path(anchor).stem
    ending = _ending(asset.id, attempt)
    seen: Counter[str] = Counter()
    suffixes = []
    for filename in filenames:
        ext = _clip(Path(filename).suffix, 32)
        seen[_key(ext)] += 1
        occurrence = seen[_key(ext)]
        part = "" if occurrence == 1 else f" ({occurrence})"
        suffixes.append(ending + part + ext)
    return _fit_names(stem, suffixes)


def _children(folder: Path) -> dict[str, Path]:
    entries = {}
    for entry in folder.iterdir():
        key = _key(entry.name)
        if key in entries:
            raise OSError(f"Ambiguous filenames in {folder}: {entries[key].name} and {entry.name}")
        entries[key] = entry
    return entries


def _plain_mode(path: Path) -> int:
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return 0
    return info.st_mode


def _chunks(entry: _Entry, source: MediaSource, cancel: StopSignal, offset: int = 0) -> Iterator[bytes]:
    expected = entry.size
    if expected is None:
        raise OSError(f"Original size unavailable for {entry.label}.")
    received = offset
    _check_cancel(cancel)
    if entry.version is None:
        if offset:
            raise OSError("This source cannot resume a partial file.")
        stream = iter(source.iter_file(entry.resource.path))
    else:
        stream = iter(source.iter_file_from(entry.resource.path, offset, entry.version))
    try:
        for chunk in stream:
            _check_cancel(cancel)
            received += len(chunk)
            if received > expected:
                break
            yield chunk
            _check_cancel(cancel)
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()
    if received != expected:
        raise OSError(f"{entry.label} changed or the transfer was incomplete. "
                      f"Expected {expected:,} bytes, received {received:,}.")


def _existing_suffixes(children: dict[str, Path]) -> dict[str, set[int]]:
    attempts = defaultdict(set)
    for filename in children:
        for match in _STABLE_SUFFIX.finditer(filename):
            attempts[match[1]].add(int(match[2] or 1))
    return attempts


def _name_attempts(asset: Asset, children: dict[str, Path], suffixes: dict[str, set[int]]) -> Iterator[int]:
    # Prefer a previously assigned suffix, including when the original conflict
    # has since disappeared. Existing files still have to pass verification.
    tried = set()
    for attempt in sorted(suffixes.get(_fingerprint(asset.id), ())):
        if any(_key(name) in children for name in _resource_names(asset, attempt)):
            yield attempt
            tried.add(attempt)
    yield 0
    yield from (attempt for attempt in count(1) if attempt not in tried)


def _locate_group(
    asset: Asset, group: list[_Entry], folder: Path,
    children: dict[str, Path], suffixes: dict[str, set[int]], reserved: set[str],
    verified: dict[tuple[str, Path], VerifiedFile], cancel: Event,
) -> None:
    # Resolve the group as a unit. Any conflicting companion moves the entire pair.
    for attempt in _name_attempts(asset, children, suffixes):
        _check_cancel(cancel)
        names = _resource_names(asset, attempt)
        candidates = []
        for name, entry in zip(names, group):
            key = _key(name)
            existing = children.get(key)
            digest = None
            if key in reserved:
                break
            if existing is not None:
                info = verified.get((entry.resource.path, existing))
                if info is None or entry.size is None or not still_identical(existing, info.stat):
                    break
                digest = info.digest
            candidates.append((existing or folder / name, digest))
        else:
            for entry, (path, digest) in zip(group, candidates):
                entry.target = path
                entry.digest = digest
                entry.done = digest is not None
                reserved.add(_key(path.name))
            return


def _original_size(source: MediaSource, entry: _Entry, info: dict[str, tuple[int | None, str | None]]) -> int | None:
    resource = entry.resource
    expected = resource.expected_size
    if not resource.path or (resource.cloud_only and expected is None):
        # An evicted resource can expose a placeholder. Without the catalog's
        # original length, wait for a refreshed local-availability record.
        return None
    if resource.inferred_companion:
        try:
            path = source.resolve_companion(resource.path)
        except FileNotFoundError:
            return None
        entry.resource = resource = replace(resource, path=path)
    if resource.path not in info:
        try:
            if hasattr(source, "file_info") and getattr(source, "id", None):
                info[resource.path] = source.file_info(resource.path)
            else:
                info[resource.path] = source.stat_size(resource.path), None
        except FileNotFoundError:
            info[resource.path] = None, None
    size, entry.version = info[resource.path]
    if size is None or (expected is not None and size != expected):
        return None
    if size < 0:
        raise OSError(f"Invalid source size for {resource.filename}.")
    if size == 0 and expected is None and resource.cloud_backed:
        return None
    return size


def _existing_candidates(asset, group, children, suffixes):
    if not children:
        return
    for attempt in (0, *suffixes.get(_fingerprint(asset.id), ())):
        for name, entry in zip(_resource_names(asset, attempt), group):
            path = children.get(_key(name))
            if path is None or entry.size is None:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            link = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if not link and stat.S_ISREG(info.st_mode) and info.st_size == entry.size:
                yield entry, path


def _preflight(
    source: MediaSource,
    groups: dict[Path, list[tuple[Asset, list[_Entry]]]],
    root: Path,
    entries: list[_Entry],
    cancel: Event,
    on_progress: Callable[[Progress], None],
    max_workers: int,
) -> None:
    _check_cancel(cancel)
    if not root.is_dir():
        raise OSError(f"Destination folder is unavailable: {root}")
    roots = _children(root)
    candidates = {}
    info = {}
    checked = 0
    folders = {}
    for proposed, assets in groups.items():
        folder = roots.get(_key(proposed.name), proposed)
        if folder.exists() or folder.is_symlink():
            if not stat.S_ISDIR(_plain_mode(folder)):
                raise OSError(f"The album destination is occupied by a file or link: {folder}")
            children = _children(folder)
        else:
            children = {}
        suffixes = _existing_suffixes(children)
        folders[folder] = children, suffixes, assets
        for asset, group in assets:
            for entry in group:
                on_progress(Progress("Checking", entry.label, checked, len(entries)))
                _check_cancel(cancel)
                checked += 1
                entry.size = _original_size(source, entry, info)
                entry.unavailable = entry.size is None
            for entry, existing in _existing_candidates(asset, group, children, suffixes):
                path = entry.resource.path
                if path not in candidates:
                    candidates[path] = set(), partial(_chunks, entry)
                candidates[path][0].add(existing)

    def checking(path: Path):
        on_progress(Progress("Verifying", str(Path(path.parent.name, path.name)), 0, len(entries)))

    verified, missing = verify_existing(source, candidates, cancel, checking, max_workers=max_workers)
    _check_cancel(cancel)
    for folder, (children, suffixes, assets) in folders.items():
        reserved = {_key(WORK_DIR)}
        for asset, group in assets:
            for entry in group:
                if entry.resource.path in missing:
                    entry.size = None
                    entry.unavailable = True
            _locate_group(asset, group, folder, children, suffixes, reserved, verified, cancel)
            if _key(WORK_DIR) in children:
                for entry in group:
                    if entry.done:
                        cleanup_verified(entry.target)
    required = 0
    for entry in entries:
        if entry.size is not None and not entry.done:
            _check_cancel(cancel)
            retained = checkpoint_bytes(entry.target, entry.identity, entry.version, entry.size)
            required += entry.size - retained
    free = shutil.disk_usage(root).free
    if required > free:
        raise OSError(f"Insufficient space. Need {required:,} bytes, with {free:,} bytes available.")
    for folder in folders:
        _check_cancel(cancel)
        folder.mkdir(exist_ok=True)
        if not stat.S_ISDIR(_plain_mode(folder)):
            raise OSError(f"The album destination is no longer a directory: {folder}")


class _CopyProgress:
    def __init__(self, entries: list[_Entry], notify: Callable[[Progress], None]):
        self._lock = Lock()
        self._notify = notify
        self._active: dict[Path, int] = {}
        self._resumed: dict[Path, int] = {}
        self._total = len(entries)
        self._completed = sum(entry.done for entry in entries)
        self._total_bytes = sum(entry.size or 0 for entry in entries)
        self._completed_bytes = sum(entry.size or 0 for entry in entries if entry.done)

    def _update(self, entry: _Entry):
        self._notify(Progress("Copying", entry.label, self._completed, self._total,
                              active_files=len(self._active), total_bytes=self._total_bytes,
                              completed_bytes=self._completed_bytes + sum(self._active.values())))

    def position(self, entry: _Entry, offset: int):
        with self._lock:
            if entry.target not in self._active and offset:
                self._resumed[entry.target] = max(offset, self._resumed.get(entry.target, 0))
            self._active[entry.target] = offset
            self._update(entry)

    def finish(self, entry: _Entry, published: bool):
        with self._lock:
            self._active.pop(entry.target, None)
            if published:
                entry.copied = entry.done = True
                self._completed += 1
                self._completed_bytes += entry.size or 0
            self._update(entry)

    @property
    def resumed_bytes(self) -> int:
        return sum(self._resumed.values())


def _check_source(source: MediaSource, entry: _Entry):
    try:
        if entry.version is not None:
            unchanged = source.file_version(entry.resource.path) == entry.version
        else:
            unchanged = source.stat_size(entry.resource.path) == entry.size
    except FileNotFoundError as exc:
        raise _OriginalMissing from exc
    if not unchanged:
        raise OSError(f"The original for {entry.label} changed. Refresh the iPhone catalog and retry.")


def _copy_memberships(source, group: list[_Entry], cancel: StopSignal, progress: _CopyProgress):
    # Each later membership can use the verified first copy on this drive.
    # Enforce its original USB digest on every publication.
    seed = next((entry for entry in group if entry.done and entry.digest is not None), None)
    local_original = seed.target if seed else None
    digest = seed.digest if seed else None
    for entry in group:
        _check_cancel(cancel)
        if entry.done or entry.unavailable:
            continue

        def read(offset):
            if local_original is not None:
                with local_original.open("rb") as original:
                    original.seek(offset)
                    while chunk := original.read(1024 * 1024):
                        yield chunk
            else:
                try:
                    yield from _chunks(entry, source, cancel, offset)
                except FileNotFoundError as exc:
                    raise _OriginalMissing from exc

        published = False
        try:
            digest = copy_verified(entry.target, entry.identity, entry.version, entry.size, read,
                                   lambda: _check_source(source, entry), lambda: _check_cancel(cancel),
                                   lambda offset: progress.position(entry, offset), expected_digest=digest)
            published = True
            entry.digest = digest
            if local_original is None:
                local_original = entry.target
        except _OriginalMissing:
            entry.unavailable = True
        finally:
            progress.finish(entry, published)


def copy_albums(
    source: MediaSource,
    albums: Iterable[Album],
    selected_ids: Iterable[str],
    destination: Path | str,
    cancel: Event,
    on_progress: Callable[[Progress], None],
    *,
    max_workers: int = DEFAULT_WORKERS,
) -> CopyResult:
    """Copy selected album memberships. Call this synchronously on a worker thread."""
    albums = list(albums)
    names = _album_names(albums)
    selected = set(selected_ids)
    root = Path(destination)
    device_id = getattr(source, "id", None)
    groups = {}
    entries = []
    for album in albums:
        if album.id not in selected:
            continue
        folder = root / names[album.id]
        groups[folder] = []
        for asset in sorted(album.assets, key=lambda member: member.id):
            if not asset.resources:
                continue
            group = [
                _Entry(resource, folder / name, device_id, asset.id)
                for resource, name in zip(asset.resources, _resource_names(asset, 0))
            ]
            groups[folder].append((asset, group))
            entries.extend(group)

    cancelled = False
    disconnected = False
    error = None
    progress = None
    try:
        _preflight(source, groups, root, entries, cancel, on_progress, max_workers)
        progress = _CopyProgress(entries, on_progress)
        by_original = defaultdict(list)
        for entry in entries:
            if entry.size is not None:
                by_original[entry.resource.path, entry.version, entry.size].append(entry)
        jobs = [group for group in by_original.values() if any(not entry.done for entry in group)]
        if max_workers > 1 and hasattr(source, "worker_session"):
            jobs.sort(key=lambda group: group[0].size, reverse=True)

        def copy_group(session, group, stop):
            _copy_memberships(session, group, stop, progress)

        try:
            run_jobs(source, jobs, cancel, copy_group, max_workers=max_workers)
        except DeviceDisconnectedError:
            if not hasattr(source, "worker_session"):
                raise
            _check_cancel(cancel)
            on_progress(Progress("Reconnecting", "Retrying the same iPhone…", sum(e.done for e in entries), len(entries)))
            if cancel.wait(1):
                raise _Cancelled
            with source.worker_session() as reconnected:
                pending = [group for group in jobs if any(not e.done and not e.unavailable for e in group)]
                run_jobs(reconnected, pending, cancel, copy_group, max_workers=max_workers)
        _check_cancel(cancel)
    except _Cancelled:
        cancelled = True
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        disconnected = isinstance(exc, DeviceDisconnectedError)
    missing = [entry.label for entry in entries if entry.unavailable and not entry.needs_download]
    if missing:
        details = "Full-size originals unavailable on the phone: " + ", ".join(missing)
        error = f"{details}. {error}" if error else details
    return CopyResult(
        copied=sum(entry.copied for entry in entries),
        skipped=sum(entry.done and not entry.copied for entry in entries),
        remaining=tuple(entry.label for entry in entries if not entry.done),
        cloud_only=tuple(entry.label for entry in entries if entry.needs_download),
        cancelled=cancelled,
        error=error,
        disconnected=disconnected,
        resumed_bytes=progress.resumed_bytes if progress is not None else 0,
    )
