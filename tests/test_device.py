import asyncio
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pymobiledevice3.exceptions import AfcException, ConnectionTerminatedError
from pymobiledevice3.services.afc import AfcError, AfcOpcode
from pymobiledevice3.usbmux import MuxDevice

from album_copier.device import Device, open_device
from album_copier.models import Album, Asset, DeviceDisconnectedError, DeviceError, Resource
from album_copier.transfer import copy_albums


CATALOG = "/PhotoData/Photos.sqlite"


class ReadOnlyAfc:
    """A minimal AFC peer exposing only directory listing and read operations."""

    def __init__(self, files):
        self.files = files
        self.mtimes = {}
        self.handles = {}
        self.opens = []
        self.requests = []
        self.seeks = []

    async def _do_operation(self, opcode, data, path):
        assert opcode == AfcOpcode.GET_FILE_INFO and data == path.encode() + b"\0"
        if path not in self.files:
            raise AfcException(path, AfcError.READ_ERROR, path)
        info = dict(st_ifmt="S_IFREG", st_size=len(self.files[path]),
                    st_mtime=self.mtimes.get(path, 0), st_birthtime=0)
        return b"".join(f"{key}\0{value}\0".encode() for key, value in info.items())

    async def listdir(self, directory):
        return [PurePosixPath(path).name for path in self.files if str(PurePosixPath(path).parent) == directory]

    async def fopen(self, path, mode):
        assert mode == "r"
        self.opens.append(path)
        handle = len(self.opens)
        self.handles[handle] = (path, 0)
        return handle

    async def fread(self, handle, size):
        self.requests.append(size)
        path, offset = self.handles[handle]
        data = self.files[path][offset:offset + size]
        self.handles[handle] = (path, offset + len(data))
        return data

    async def fseek(self, handle, offset):
        path, _ = self.handles[handle]
        self.seeks.append((path, offset))
        self.handles[handle] = path, offset

    async def fclose(self, handle):
        del self.handles[handle]


class DeviceTests(unittest.TestCase):
    def device(self, afc):
        runner = self.enterContext(asyncio.Runner())
        return Device("usb-serial", "Test iPhone", afc, runner)

    def test_worker_reconnects_by_usb_serial_and_closes_both_services(self):
        phone = MuxDevice(1, "usb-serial", "USB")
        other = MuxDevice(2, "other", "USB")
        wifi = MuxDevice(3, "usb-serial", "Network")
        devices = AsyncMock(return_value=[wifi, other, phone])
        lockdown = SimpleNamespace(product_type="iPhone17,3", paired=True,
                                   all_values={"DeviceName": "Test iPhone"}, close=AsyncMock())
        connect = AsyncMock(return_value=lockdown)
        context = AsyncMock()
        with patch("pymobiledevice3.usbmux.list_devices", devices), \
             patch("pymobiledevice3.lockdown.create_using_usbmux", connect), \
             patch("pymobiledevice3.services.afc.AfcService", return_value=context):
            with open_device("usb-serial") as device:
                self.assertEqual((device.id, device.name), ("usb-serial", "Test iPhone"))
            connect.assert_awaited_once_with("usb-serial", connection_type="USB", autopair=False)
            context.__aexit__.assert_awaited_once()
            lockdown.close.assert_awaited_once()
            with self.assertRaises(DeviceDisconnectedError), open_device("missing"):
                self.fail("opened a different phone")
            with self.assertRaisesRegex(DeviceError, "Several"), open_device():
                self.fail("selected a phone without a unique match")

    def test_unpaired_phone_prompts_for_trust_and_closes_lockdown(self):
        lockdown = SimpleNamespace(paired=False, close=AsyncMock())
        with patch("pymobiledevice3.usbmux.list_devices", AsyncMock(return_value=[MuxDevice(1, "x", "USB")])), \
             patch("pymobiledevice3.lockdown.create_using_usbmux", AsyncMock(return_value=lockdown)), \
             self.assertRaisesRegex(DeviceError, "trust this PC"), open_device():
            self.fail("opened unpaired phone")
        lockdown.close.assert_awaited_once()

    def test_streams_exact_bytes_and_closes_handles_on_interrupt(self):
        path = "/DCIM/202612_x/IMG_0123.MOV"
        data = bytes(range(256)) * 18_000
        afc = ReadOnlyAfc({path: data})
        device = self.device(afc)
        self.assertEqual(device.stat_size(path), len(data))
        self.assertEqual(b"".join(device.iter_file(path)), data)
        self.assertLess(max(afc.requests), len(data))
        with closing(device.iter_file(path)) as stream:
            next(stream)
        self.assertFalse(afc.handles)
        with self.assertRaises(FileNotFoundError):
            device.stat_size("/DCIM/missing")
        afc.fread = AsyncMock(side_effect=ConnectionTerminatedError())
        with self.assertRaises(DeviceDisconnectedError):
            next(device.iter_file(path))
        self.assertFalse(afc.handles)

    def test_ranged_read_seeks_once_and_detects_nanosecond_changes(self):
        path = "/DCIM/A/clip.MOV"
        afc = ReadOnlyAfc({path: b"abcdefgh"})
        afc.mtimes[path] = 1_800_000_000_000_000_000
        device = self.device(afc)
        size, version = device.file_info(path)
        self.assertEqual(size, 8)
        self.assertEqual(b"".join(device.iter_file_from(path, 3, version)), b"defgh")
        self.assertEqual(afc.seeks, [(path, 3)])
        self.assertEqual(afc.requests, [5])
        with self.assertRaisesRegex(ValueError, "outside"):
            list(device.iter_file_from(path, size + 1, version))
        with closing(device.iter_file_from(path, 3, version)) as chunks:
            self.assertEqual(next(chunks), b"defgh")
            afc.mtimes[path] += 1
            with self.assertRaisesRegex(DeviceError, "during transfer"):
                next(chunks)
        self.assertFalse(afc.handles)
        with self.assertRaisesRegex(DeviceError, "before transfer"):
            list(device.iter_file_from(path, size, version))
        self.assertEqual(list(device.iter_file_from(path, size, device.file_version(path))), [])

    def test_worker_session_reopens_on_worker_and_rejects_shared_connection(self):
        device = self.device(ReadOnlyAfc({"/clip": b"abcd"}))

        def worker():
            with self.assertRaisesRegex(RuntimeError, "each worker"):
                device.file_version("/clip")
            with device.worker_session() as new:
                return new

        with patch("album_copier.device.open_device") as connect, ThreadPoolExecutor(max_workers=1) as pool:
            obtained = pool.submit(worker).result()
        connect.assert_called_once_with(device.id)
        self.assertIs(obtained, connect.return_value.__enter__.return_value)
        connect.return_value.__exit__.assert_called_once()

    def test_copy_resolves_only_the_inferred_live_companion_extension(self):
        folder = "/DCIM/202612_b/"
        afc = ReadOnlyAfc({
            folder + "IMG_1.HEIC": b"still", folder + "IMG_1.mOv": b"motion",
            folder + "img_1.mov": b"wrong stem", "/DCIM/elsewhere/IMG_1.MOV": b"wrong folder",
            folder + "IMG_2.mov": b"wrong case for a catalog-named video",
        })
        afc.listdir = AsyncMock(wraps=afc.listdir)
        device = self.device(afc)
        still = Resource(folder + "IMG_1.HEIC", "Live.HEIC")
        movie = Resource(folder + "IMG_1.MOV", "Live.MOV", expected_size=6, inferred_companion=True)
        ordinary = Resource(folder + "IMG_2.MOV", "Other.MOV")
        album = Album("trip", "Trip", (), (Asset("pair", (still, movie)), Asset("video", (ordinary,))))
        with TemporaryDirectory() as work:
            for run in range(2):
                result = copy_albums(device, [album], [album.id], work, Event(), lambda _: None, max_workers=1)
                self.assertEqual(result.copied if run == 0 else result.skipped, 2)
                self.assertEqual(len(result.remaining), 1)
                self.assertIn("Other.MOV", result.remaining[0])
            self.assertEqual((Path(work) / "Trip" / "Live.MOV").read_bytes(), b"motion")
            self.assertFalse((Path(work) / "Trip" / "Other.MOV").exists())
        self.assertTrue(all(name in {still.path, folder + "IMG_1.mOv"} for name in afc.opens))
        self.assertFalse(afc.handles)
        afc.listdir.assert_awaited_once()

    def test_exact_companion_name_wins_and_ambiguous_variants_fail(self):
        afc = ReadOnlyAfc({"/A/A.MOV": b"", "/A/A.mov": b"", "/A/B.mov": b"", "/A/B.Mov": b""})
        device = self.device(afc)
        self.assertEqual(device.resolve_companion("/A/A.MOV"), "/A/A.MOV")
        with self.assertRaisesRegex(DeviceError, "Several files"):
            device.resolve_companion("/A/B.MOV")

    def test_short_reads_are_completed_and_premature_eof_closes_handle(self):
        path = "/DCIM/A/clip.MOV"
        afc = ReadOnlyAfc({path: b"abcdef"})
        device = self.device(afc)
        afc.fread = AsyncMock(side_effect=[b"ab", b"c", b"def"])
        self.assertEqual(b"".join(device.iter_file(path)), b"abcdef")
        self.assertFalse(afc.handles)
        afc.fread = AsyncMock(side_effect=[b"ab", b""])
        with self.assertRaisesRegex(DeviceError, "unexpected file size"):
            b"".join(device.iter_file(path))
        self.assertFalse(afc.handles)

    def test_snapshot_includes_committed_rows_from_wal(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            base = root / "source.sqlite"
            with closing(sqlite3.connect(base)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE albums(name TEXT)")
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.execute("INSERT INTO albums VALUES ('Trip')")
                writer.commit()
                files = {CATALOG: base.read_bytes(), CATALOG + "-wal": Path(str(base) + "-wal").read_bytes()}
            self.assertTrue(files[CATALOG + "-wal"])
            afc = ReadOnlyAfc(files)
            snapshot = self.device(afc).snapshot_catalog(root)
            with closing(sqlite3.connect(snapshot.as_uri() + "?immutable=1", uri=True)) as result:
                self.assertEqual(result.execute("SELECT name FROM albums").fetchall(), [("Trip",)])
            self.assertEqual(afc.opens, [CATALOG, CATALOG + "-wal"])
            self.assertFalse(afc.handles)

    def test_retries_changing_catalog_and_cleans_failed_snapshots(self):
        class BusyCatalog(ReadOnlyAfc):
            async def fread(self, handle, size):
                self.mtimes[CATALOG] = self.mtimes.get(CATALOG, 0) + 1
                return await super().fread(handle, size)

        afc = BusyCatalog({CATALOG: b"0" * 1024})
        with TemporaryDirectory() as work:
            with self.assertRaisesRegex(DeviceError, "consistent"):
                self.device(afc).snapshot_catalog(Path(work))
            self.assertEqual(afc.opens, [CATALOG] * 3)
            self.assertEqual(list(Path(work).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
