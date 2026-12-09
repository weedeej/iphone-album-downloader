import sqlite3
import tempfile
import threading
import time
import tkinter as tk
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from album_copier.models import DeviceDisconnectedError
from album_copier.transfer import CopyResult, Progress
from album_copier.ui import CopierWindow


class TestPhone:
    id = "test-device"
    name = "Test iPhone"

    def __init__(self):
        self.files = {
            "/DCIM/202612_a/A.HEIC": b"still original",
            "/DCIM/202612_a/A.MOV": b"motion original",
            "/DCIM/202612_b/B.JPG": b"second original",
        }
        self.unsupported = False
        self.offline = False
        self.workers = []

    @contextmanager
    def open(self, expected_id=None):
        self.workers.append(threading.get_ident())
        if self.offline or expected_id not in (None, self.id):
            raise DeviceDisconnectedError("Reconnect the iPhone.")
        yield self

    def snapshot_catalog(self, directory):
        path = directory / "Photos.sqlite"
        with closing(sqlite3.connect(path)) as db:
            if not self.unsupported:
                db.executescript("""
                    CREATE TABLE ZGENERICALBUM (Z_PK, ZKIND, ZTITLE, ZPARENTFOLDER, ZTRASHEDSTATE);
                    INSERT INTO ZGENERICALBUM VALUES (1, 2, 'Trip', NULL, 0);
                    CREATE TABLE ZASSET (Z_PK, ZDIRECTORY, ZFILENAME, ZKIND, ZKINDSUBTYPE, ZTRASHEDSTATE);
                    INSERT INTO ZASSET VALUES (2, 'DCIM/202612_a', 'A.HEIC', 0, 2, 0),
                                              (3, 'DCIM/202612_b', 'B.JPG', 0, 0, 0);
                    CREATE TABLE Z_34ASSETS (Z_34ALBUMS, Z_3ASSETS);
                    INSERT INTO Z_34ASSETS VALUES (1, 2), (1, 3);
                """)
        return path

    def stat_size(self, path):
        return len(self.files[path])

    def file_info(self, path):
        return len(self.files[path]), "fixture-original"

    def file_version(self, path):
        return self.file_info(path)[1]

    def worker_session(self):
        return self.open(self.id)

    def iter_file_from(self, path, offset, version):
        assert version == self.file_version(path)
        yield self.files[path][offset:]

    def iter_file(self, path):
        yield self.files[path]

    def resolve_companion(self, path):
        return path


class WindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"A desktop display is required for the Tk window test ({error})")
        self.root.withdraw()
        self.phone = TestPhone()
        self.enterContext(patch("album_copier.ui.open_device", self.phone.open))
        self.destination = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.window = CopierWindow(self.root)
        self.addCleanup(self.window.close)
        self.idle()

    def idle(self):
        deadline = time.monotonic() + 10
        while self.window.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.window.busy)

    def select(self):
        self.window.picker.checks[0].invoke()
        self.assertTrue(self.window.copy_button.instate(["disabled"]))
        self.window.destination.set(str(self.destination))
        self.assertTrue(self.window.copy_button.instate(["!disabled"]))

    def test_copy_from_month_folders_through_window_and_repeat(self):
        self.assertEqual(self.window.name.get(), self.phone.name)
        self.select()
        self.window.copy_button.invoke()
        self.idle()
        actual = {p.name: p.read_bytes() for p in (self.destination / "Trip").iterdir()}
        self.assertEqual(actual, {Path(p).name: b for p, b in self.phone.files.items()})
        self.assertIn("3 copied", self.window.current.get())
        self.window.copy_button.invoke()
        self.idle()
        self.assertIn("3 identical", self.window.current.get())
        self.assertNotIn(threading.get_ident(), self.phone.workers)

    def test_disconnect_before_copy_lists_remaining_and_disables_copy(self):
        self.select()
        self.phone.offline = True
        self.window.copy_button.invoke()
        self.idle()
        self.assertIn("3 remaining", self.window.current.get())
        self.assertIn("B.JPG", self.window.details.get("1.0", "end"))
        self.assertTrue(self.window.copy_button.instate(["disabled"]))

    def test_retry_restores_selection_only_on_original_phone_and_destination(self):
        self.select()
        original_id = self.phone.id
        selected = self.window.picker.selection()
        self.phone.offline = True
        self.window.copy_button.invoke()
        self.idle()
        self.window.refresh_button.invoke()
        self.idle()
        self.assertTrue(self.window.copy_button.instate(["disabled"]))
        self.phone.offline = False
        self.phone.id = "different-phone"
        self.window.refresh_button.invoke()
        self.idle()
        self.assertFalse(self.window.picker.selection())
        self.assertTrue(self.window.copy_button.instate(["disabled"]))
        self.phone.id = original_id
        self.window.refresh_button.invoke()
        self.idle()
        self.assertEqual(self.window.picker.selection(), selected)
        self.assertEqual(self.window.copy_button.cget("text"), "Resume copy")
        alternate = self.destination / "other"
        alternate.mkdir()
        self.window.destination.set(str(alternate))
        self.assertEqual(self.window.copy_button.cget("text"), "Copy selected albums")
        self.window.destination.set(str(self.destination))
        self.window.copy_button.invoke()
        self.idle()
        self.assertIn("3 copied", self.window.current.get())
        self.assertEqual(self.window.copy_button.cget("text"), "Copy selected albums")

    def test_shows_aggregate_worker_progress_and_resumed_bytes(self):
        self.window._progress(Progress("Copying", "Trip/A.MOV", 1, 4, active_files=2,
                                       completed_bytes=3*1024**2, total_bytes=12*1024**2))
        self.assertIn("2 active", self.window.current.get())
        self.assertIn("3.0 MiB of 12.0 MiB", self.window.current.get())
        self.assertAlmostEqual(float(self.window.progress["value"]), 0.25)
        self.window._report(CopyResult(copied=1, skipped=0, remaining=(), cloud_only=(),
                                       cancelled=False, error=None, resumed_bytes=1024**2))
        self.assertIn("1.0 MiB resumed", self.window.current.get())

    def test_unsupported_refresh_clears_previous_selection(self):
        self.select()
        self.phone.unsupported = True
        self.window.refresh_button.invoke()
        self.idle()
        self.assertIn("Unsupported Photos catalog", self.window.status.get())
        self.assertFalse(self.window.picker.selection())
        self.assertTrue(self.window.copy_button.instate(["disabled"]))
        self.phone.unsupported = False
        self.window.refresh_button.invoke()
        self.idle()
        self.assertEqual(self.window.picker.selection(), {"1"})
        self.assertTrue(self.window.copy_button.instate(["!disabled"]))
