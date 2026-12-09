import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from album_copier import checkpoint


class Interrupted(Exception):
    pass


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.target = self.folder / "Trip.MOV"
        self.original = b"first second"
        self.offsets = []
        self.progress = []
        self.identity = "phone/asset/resource"
        self.version = "original stamp"

    def copy(self, reader=None, check_source=lambda: None, cancel=lambda: None, expected=None):
        def read(offset):
            self.offsets.append(offset)
            if reader is not None:
                yield from reader(offset)
            else:
                yield self.original[offset:]

        return checkpoint.copy_verified(
            self.target, self.identity, self.version, len(self.original), read,
            check_source, cancel, self.progress.append, expected_digest=expected,
        )

    def interrupt(self):
        def stream(offset):
            yield self.original[offset:5]
            raise Interrupted
        with self.assertRaises(Interrupted):
            self.copy(stream)
        self.assertFalse(self.target.exists())

    def saved(self):
        return checkpoint.checkpoint_bytes(self.target, self.identity, self.version, len(self.original))

    def test_resume_reads_only_the_suffix_and_publishes_verified_bytes(self):
        self.interrupt()
        self.assertEqual(self.saved(), 5)
        self.progress.clear()
        self.assertEqual(self.copy(), hashlib.sha256(self.original).digest())
        self.assertEqual(self.offsets, [0, 5])
        self.assertEqual(self.progress[0], 5)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_stale_version_device_or_tampered_prefix_restarts(self):
        for change in ("version", "identity", "bytes", "journal"):
            with self.subTest(change=change):
                self.interrupt()
                files = checkpoint._Files(self.target)
                if change == "version":
                    self.version += " changed"
                elif change == "identity":
                    self.identity = "other phone/asset/resource"
                elif change == "bytes":
                    files.data.write_bytes(b"bad!!")
                else:
                    files.record.write_bytes(b"{damaged")
                self.copy()
                self.assertEqual(self.offsets[-1], 0)
                self.assertEqual(self.target.read_bytes(), self.original)
                self.target.unlink()

    def test_truncates_uncommitted_tail_after_interruption(self):
        self.interrupt()
        with checkpoint._Files(self.target).data.open("ab") as data:
            data.write(b"uncommitted")
        self.copy()
        self.assertEqual(self.offsets[-1], 5)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_source_without_stable_identity_discards_failed_bytes(self):
        self.version = None
        self.interrupt()
        self.assertEqual(self.saved(), 0)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_preflight_does_not_create_absent_work_folder(self):
        self.target = self.folder / "absent" / "A.MOV"
        self.assertEqual(self.saved(), 0)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_verified_full_checkpoint_rechecks_source_at_eof(self):
        def cancel():
            if self.progress and self.progress[-1] == len(self.original):
                raise Interrupted
        with self.assertRaises(Interrupted):
            self.copy(cancel=cancel)
        self.assertEqual(self.saved(), len(self.original))
        calls = []
        self.copy(check_source=lambda: calls.append("checked"))
        self.assertEqual(self.offsets[-1], len(self.original))
        self.assertEqual(len(calls), 2)

    def test_known_digest_mismatch_discards_entire_checkpoint(self):
        self.interrupt()
        with self.assertRaisesRegex(OSError, "SHA-256 verification"):
            self.copy(expected=hashlib.sha256(b"another original").digest())
        self.assertFalse(self.target.exists())
        self.assertEqual(self.saved(), 0)
        self.copy()
        self.assertEqual(self.offsets[-1], 0)

    def test_resumed_usb_suffix_enforces_digest_from_interrupted_local_clone(self):
        expected = hashlib.sha256(self.original).digest()

        def bad_clone(offset):
            yield b"BAD!!"
            raise Interrupted

        with self.assertRaises(Interrupted):
            self.copy(bad_clone, expected=expected)
        self.assertEqual(self.saved(), 5)
        with self.assertRaisesRegex(OSError, "SHA-256 verification"):
            self.copy()
        self.assertEqual(self.offsets[-1], 5)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.saved(), 0)
        self.copy()
        self.assertEqual(self.offsets[-1], 0)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_conflicting_or_invalid_recorded_source_digest_restarts_at_zero(self):
        expected = hashlib.sha256(self.original).digest()
        for value in ("invalid", hashlib.sha256(b"different").hexdigest()):
            self.interrupt()
            record = checkpoint._Files(self.target).record
            state = json.loads(record.read_bytes())
            state["expected"] = value
            record.write_text(json.dumps(state), encoding="utf-8")
            self.copy(expected=expected)
            self.assertEqual(self.offsets[-1], 0)
            self.assertEqual(self.target.read_bytes(), self.original)
            self.target.unlink()

    def test_cleanup_failure_after_publish_still_reports_verified_success(self):
        discard = checkpoint._Files.discard

        def busy_journal(files):
            if self.target.exists():
                raise PermissionError("journal temporarily in use")
            discard(files)

        with patch.object(checkpoint, "_INTERVAL", 4), patch.object(checkpoint._Files, "discard", busy_journal):
            result = self.copy(lambda n: [self.original[:5], self.original[5:]])
        self.assertEqual(result, hashlib.sha256(self.original).digest())
        self.assertTrue(checkpoint._Files(self.target).record.exists())
        checkpoint.cleanup_verified(self.target)
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_cleanup_failure_preserves_the_original_transfer_exception(self):
        self.version = None
        discard = checkpoint._Files.discard

        def busy_data(files):
            if files.data.exists():
                raise PermissionError("staging cleanup unavailable")
            discard(files)

        with patch.object(checkpoint._Files, "discard", busy_data):
            self.interrupt()

    def test_detects_destination_corruption_even_at_same_file_size(self):
        original_hash_prefix = checkpoint._hash_prefix

        def corrupt_then_read(stream, size, cancel):
            if stream.mode == "rb":
                with Path(stream.name).open("r+b") as disk:
                    disk.write(b"!")
            return original_hash_prefix(stream, size, cancel)

        with patch.object(checkpoint, "_hash_prefix", corrupt_then_read):
            with self.assertRaisesRegex(OSError, "SHA-256 verification"):
                self.copy()
        self.assertFalse(self.target.exists())
        self.assertEqual(self.saved(), 0)

    def test_invalid_source_length_and_no_replace(self):
        with self.assertRaisesRegex(OSError, "Expected"):
            self.copy(lambda offset: [self.original[:-1]])
        self.assertEqual(self.saved(), len(self.original) - 1)
        self.version = "replacement"
        with self.assertRaisesRegex(OSError, "Expected"):
            self.copy(lambda offset: [self.original + b"!"])

        def competing_file(offset):
            self.target.write_bytes(b"created by another program")
            yield self.original
        with self.assertRaises(FileExistsError):
            self.copy(competing_file)
        self.assertEqual(self.target.read_bytes(), b"created by another program")
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_foreign_reserved_names_fail_without_overwrite(self):
        work = self.folder / checkpoint.WORK_DIR
        work.mkdir()
        files = checkpoint._Files(self.target)
        files.data.write_bytes(b"unrelated")
        with self.assertRaisesRegex(OSError, "Unrecognized"):
            self.copy()
        self.assertEqual(files.data.read_bytes(), b"unrelated")
        self.assertEqual(list(work.iterdir()), [files.data])

    def test_concurrent_writer_cannot_change_an_active_checkpoint(self):
        started, release = threading.Event(), threading.Event()
        errors = []

        def hold(offset):
            started.set()
            release.wait(10)
            yield self.original

        def write():
            try:
                self.copy(hold)
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=write)
        worker.start()
        try:
            self.assertTrue(started.wait(10))
            with self.assertRaisesRegex(OSError, "already writing"):
                self.copy()
        finally:
            release.set()
            worker.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_process_exit_releases_lock_and_preserves_committed_checkpoint(self):
        script = """
import os, sys
from pathlib import Path
from album_copier import checkpoint
checkpoint._INTERVAL = 5
def read(offset):
    yield b"first"
    os._exit(7)
checkpoint.copy_verified(Path(sys.argv[1]), "phone/asset/resource", "original stamp",
                         12, read, lambda: None, lambda: None, lambda n: None)
"""
        crashed = subprocess.run([sys.executable, "-c", script, os.fspath(self.target)], timeout=20)
        self.assertEqual(crashed.returncode, 7)
        self.assertEqual(self.saved(), 5)
        self.copy()
        self.assertEqual(self.offsets, [5])
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_exit_after_publication_reclaims_journal_on_verified_skip(self):
        script = """
import os, sys
from pathlib import Path
from album_copier import checkpoint
checkpoint._INTERVAL = 5
def publish(data, target):
    if os.name == "nt":
        data.rename(target)
    else:
        os.link(data, target)
    os._exit(7)
checkpoint._publish = publish
checkpoint.copy_verified(Path(sys.argv[1]), "id", "v", 12, lambda n: [b"first", b" second"],
                         lambda: None, lambda: None, lambda n: None)
"""
        crashed = subprocess.run([sys.executable, "-c", script, os.fspath(self.target)], timeout=20)
        self.assertEqual(crashed.returncode, 7)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertTrue(checkpoint._Files(self.target).record.exists())
        checkpoint.cleanup_verified(self.target)
        self.assertEqual(list(self.folder.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_second_process_cannot_publish_or_delete_an_active_lease(self):
        script = """
import sys
from pathlib import Path
from album_copier import checkpoint
try:
    checkpoint.copy_verified(Path(sys.argv[1]), "id", "v", 1, lambda n: [b"x"],
                             lambda:None, lambda:None, lambda n:None)
except OSError as error:
    if "already writing" in str(error):
        sys.exit(7)
    raise
"""
        def other_writer_during_read(offset):
            other = subprocess.run([sys.executable, "-c", script, os.fspath(self.target)], timeout=20)
            self.assertEqual(other.returncode, 7)
            self.assertTrue(checkpoint._Files(self.target).lock.exists())
            yield self.original

        self.copy(other_writer_during_read)
        self.assertEqual(list(self.folder.iterdir()), [self.target])
