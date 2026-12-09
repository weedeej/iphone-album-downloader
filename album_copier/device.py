"""Read-only USB access to the iPhone media partition using Apple's AFC service."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import AsyncExitStack, closing, contextmanager, suppress
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import get_ident

from .models import DeviceDisconnectedError, DeviceError


_CATALOG = "/PhotoData/Photos.sqlite"
_CHUNK_SIZE = 4 * 1024 * 1024  # Largest single read in the pinned AFC implementation.
_TRUST = "Unlock the iPhone, open Apple Devices, and trust this PC on the iPhone. Then click Refresh."
_RECONNECT = "USB connection lost. Reconnect the same iPhone, unlock it, and click Refresh."


def _call(runner, operation):
    """Run one USB request on the connection's own loop, with a bounded wait."""
    try:
        return runner.run(asyncio.wait_for(operation, timeout=20))
    except Exception as exc:
        from pymobiledevice3 import exceptions as usb
        from pymobiledevice3.services.afc import AfcError

        if isinstance(exc, usb.AfcFileNotFoundError):
            raise FileNotFoundError(str(exc)) from exc
        if isinstance(exc, (usb.PairingError, usb.NotPairedError, usb.NotTrustedError, usb.FatalPairingError)):
            raise DeviceError(_TRUST) from exc
        if isinstance(exc, usb.ConnectionFailedToUsbmuxdError):
            raise DeviceError("Open or install Apple Devices and check the Apple Mobile Device Service. Then click Refresh.") from exc
        if isinstance(exc, usb.AfcException):
            if exc.status == AfcError.PERM_DENIED:
                raise DeviceError(_TRUST) from exc
            if exc.status in (AfcError.SERVICE_NOT_CONNECTED, AfcError.MUX_ERROR, AfcError.OP_TIMEOUT):
                raise DeviceDisconnectedError(_RECONNECT) from exc
            raise DeviceError(f"The iPhone could not read this file. {exc}") from exc
        if isinstance(exc, (usb.NoDeviceConnectedError, usb.DeviceNotFoundError, usb.MuxException,
                            usb.NotConnectedError, usb.ConnectionTerminatedError, ConnectionError,
                            asyncio.IncompleteReadError, TimeoutError, OSError)):
            raise DeviceDisconnectedError(_RECONNECT) from exc
        if isinstance(exc, usb.PyMobileDevice3Exception):
            raise DeviceError(f"iPhone USB access failed. {_TRUST} ({exc})") from exc
        raise


@contextmanager
def open_device(expected_id: str | None = None) -> Iterator[Device]:
    """Open a fresh, USB-only session in the calling worker. Reconnect by serial."""
    try:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.services.afc import AfcService
        from pymobiledevice3.usbmux import list_devices
    except ImportError as exc:
        raise DeviceError("Install the project's Python requirements to enable iPhone USB access.") from exc

    with asyncio.Runner() as runner:
        devices = [device for device in _call(runner, list_devices()) if device.is_usb]
        if expected_id is not None:
            devices = [device for device in devices if device.matches_udid(expected_id)]
            if not devices:
                raise DeviceDisconnectedError(_RECONNECT)
        if not devices:
            raise DeviceDisconnectedError("Connect your iPhone using a USB data cable, unlock it, and click Refresh.")
        if len(devices) > 1:
            raise DeviceError("Several Apple devices are connected by USB. Leave the intended iPhone connected and click Refresh.")

        stack = AsyncExitStack()
        try:
            serial = devices[0].serial
            lockdown = _call(runner, create_using_usbmux(serial, connection_type="USB", autopair=False))
            stack.push_async_callback(lockdown.close)
            if not lockdown.paired:
                raise DeviceError(_TRUST)
            if not str(lockdown.product_type).startswith("iPhone"):
                raise DeviceError("Connect an iPhone by USB and click Refresh.")
            afc = _call(runner, stack.enter_async_context(AfcService(lockdown)))
            yield Device(serial, lockdown.all_values.get("DeviceName") or "iPhone", afc, runner)
        finally:
            # A cable removal may also make closing the services fail.
            with suppress(DeviceError):
                _call(runner, stack.aclose())


class _FileChanged(DeviceError):
    """A source file changed while it was being copied."""


async def _raw_stat(afc, path: str) -> dict[str, str]:
    # AfcService.stat converts timestamps to local datetimes, losing precision.
    # Keep the nanosecond strings from the same read-only GET_FILE_INFO request.
    from pymobiledevice3.exceptions import AfcException, AfcFileNotFoundError
    from pymobiledevice3.services.afc import CSTRING, AfcError, AfcOpcode, list_to_dict

    try:
        reply = await afc._do_operation(AfcOpcode.GET_FILE_INFO, CSTRING.build(path), path)
    except AfcException as exc:
        if exc.status == AfcError.READ_ERROR:
            raise AfcFileNotFoundError(f"No such file on the iPhone: {path}", exc.status, path) from exc
        raise
    return list_to_dict(reply)


class Device:
    def __init__(self, serial, name, afc, runner):
        self.id = serial
        self.name = name
        self._afc = afc
        self._runner = runner
        self._owner = get_ident()
        self._movies_by_directory: dict[str, dict[str, list[str]]] = {}

    def worker_session(self):
        """Open an independent session to this phone when entered by a worker."""
        return open_device(self.id)

    def _check_thread(self):
        if self._owner != get_ident():
            raise RuntimeError("Use a separate iPhone USB session for each worker thread.")

    def _stamp(self, path: str) -> tuple[int, int, int]:
        self._check_thread()
        info = _call(self._runner, _raw_stat(self._afc, path))
        if info["st_ifmt"] != "S_IFREG":
            raise DeviceError(f"The iPhone did not expose a regular file at {path}.")
        return int(info["st_size"]), int(info["st_mtime"]), int(info["st_birthtime"])

    def file_info(self, path: str) -> tuple[int, str]:
        size, modified, created = self._stamp(path)
        return size, f"{size}:{modified}:{created}"

    def file_version(self, path: str) -> str:
        return self.file_info(path)[1]

    def stat_size(self, path: str) -> int:
        return self._stamp(path)[0]

    def resolve_companion(self, path: str) -> str:
        """Find the Live Photo movie whose directory and stem come from the still."""
        self._check_thread()
        movie = PurePosixPath(path)
        folder = str(movie.parent)
        if folder not in self._movies_by_directory:
            names: dict[str, list[str]] = {}
            for name in _call(self._runner, self._afc.listdir(folder)):
                if name[-4:].lower() == ".mov":
                    names.setdefault(name[:-4], []).append(name)
            self._movies_by_directory[folder] = names
        matches = self._movies_by_directory[folder].get(movie.stem, [])
        if movie.name in matches:
            return path
        if not matches:
            raise FileNotFoundError(path)
        if len(matches) != 1:
            raise DeviceError(f"Several files match the Live Photo movie {path}.")
        return str(movie.with_name(matches[0]))

    def _read(self, path: str, size: int, offset: int = 0) -> Iterator[bytes]:
        self._check_thread()
        handle = _call(self._runner, self._afc.fopen(path, "r"))
        try:
            if offset:
                _call(self._runner, self._afc.fseek(handle, offset))
            remaining = size - offset
            while remaining:
                self._check_thread()
                requested = min(remaining, _CHUNK_SIZE)
                data = _call(self._runner, self._afc.fread(handle, requested))
                if not 0 < len(data) <= requested:
                    raise _FileChanged(f"The iPhone returned an unexpected file size for {path}. Refresh and retry.")
                remaining -= len(data)
                yield data
        finally:
            self._check_thread()
            with suppress(DeviceError):
                _call(self._runner, self._afc.fclose(handle))

    def _stream(self, path: str, offset: int, version: str | None) -> Iterator[bytes]:
        size, before = self.file_info(path)
        if version is not None and version != before:
            raise _FileChanged(f"{path} changed on the iPhone before transfer. Refresh and retry.")
        if not 0 <= offset <= size:
            raise ValueError(f"Resume offset {offset} is outside the {size}-byte original.")
        if offset < size:
            yield from self._read(path, size, offset)
        if self.file_version(path) != before:
            raise _FileChanged(f"{path} changed on the iPhone during transfer. Refresh and retry.")

    def iter_file(self, path: str) -> Iterator[bytes]:
        return self._stream(path, 0, None)

    def iter_file_from(self, path: str, offset: int, version: str) -> Iterator[bytes]:
        """Read only the suffix of a versioned original, seeking directly over USB."""
        return self._stream(path, offset, version)

    def _journals(self):
        journals = {}
        # SQLite rebuilds the shared-memory index from the WAL on the PC.
        for suffix in ("-wal", "-journal"):
            with suppress(FileNotFoundError):
                journals[suffix] = self._stamp(_CATALOG + suffix)
        return journals

    def _save(self, path, size, local):
        with local.open("xb") as output, closing(self._read(path, size)) as blocks:
            for block in blocks:
                output.write(block)

    def snapshot_catalog(self, directory: Path) -> Path:
        """Stage a stable DB and journals, then let SQLite recover the *local* copy."""
        directory = Path(directory)
        try:
            self._stamp(_CATALOG)
        except FileNotFoundError as exc:
            raise DeviceError("The iPhone did not expose its Photos catalog over USB. Unlock it and click Refresh.") from exc
        for attempt in range(3):
            with TemporaryDirectory(dir=directory) as scratch:
                base = Path(scratch) / "Photos.sqlite"
                try:
                    main = self._stamp(_CATALOG)
                    self._save(_CATALOG, main[0], base)
                    journals = self._journals()
                    for suffix, stamp in journals.items():
                        self._save(_CATALOG + suffix, stamp[0], base.with_name(base.name + suffix))
                    if self._stamp(_CATALOG) != main or self._journals() != journals:
                        raise _FileChanged("The iPhone Photos catalog changed during refresh.")
                    # Fold committed WAL frames into the private local file before
                    # handing it to a read-only catalog reader. A zero-byte file
                    # would otherwise be accepted by SQLite as an empty database.
                    if main[0] < 100:
                        raise sqlite3.DatabaseError("incomplete SQLite header")
                    with closing(sqlite3.connect(base)) as db:
                        db.execute("PRAGMA trusted_schema=OFF")
                        db.execute("PRAGMA journal_mode=DELETE").fetchone()
                        db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                except (FileNotFoundError, _FileChanged, sqlite3.DatabaseError) as exc:
                    if attempt == 2:
                        raise DeviceError(f"Could not read a consistent iPhone Photos catalog. Click Refresh to retry. ({exc})") from exc
                    continue
                result = directory / (base.parent.name + ".sqlite")
                base.rename(result)
                return result
