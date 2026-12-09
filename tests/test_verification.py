import os
import stat
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from album_copier import verification


class VerificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.cancel = threading.Event()

    def file(self, name, data):
        path = self.folder / name
        path.write_bytes(data)
        return path

    def verify(self, candidates, source=None):
        return verification.verify_existing(source, candidates, self.cancel, lambda path: None, max_workers=2)

    def test_concurrent_verification_reads_each_original_once(self):
        class Phone:
            def __init__(self):
                self.owner = threading.get_ident()

            def worker_session(self):
                return nullcontext(Phone())

        paths = {name: self.file(name, b"original") for name in ("one", "two", "three")}
        changed = self.file("different", b"originaL")
        calls = []
        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def read(phone, stop):
            self.assertEqual(threading.get_ident(), phone.owner)
            with lock:
                calls.append(threading.get_ident())
            barrier.wait(timeout=5)
            yield b"origi"
            yield b"nal"

        candidates = {"a": ({paths["one"], paths["two"], changed}, read), "b": ({paths["three"]}, read)}
        verified, missing = self.verify(candidates, Phone())
        self.assertFalse(missing)
        self.assertEqual(set(verified), {("a", paths["one"]), ("a", paths["two"]), ("b", paths["three"])})
        self.assertEqual(len(set(calls)), 2)
        for (_, path), match in verified.items():
            self.assertTrue(verification.still_identical(path, match.stat))

    def test_evicted_original_is_reported_separately_from_disappeared_local_file(self):
        first = self.file("first", b"abc")
        second = self.file("second", b"abc")

        def missing_source(phone, stop):
            raise FileNotFoundError("evicted")

        def lost_local(phone, stop):
            second.unlink()
            yield b"abc"

        verified, missing = self.verify({"a": ({first}, missing_source), "b": ({second}, lost_local)})
        self.assertFalse(verified)
        self.assertEqual(missing, {"a"})

    def test_replaced_local_file_during_hash_never_matches_old_open_handle(self):
        existing = self.file("existing", b"original")
        replacement = self.file("replacement", b"tampered")
        stamp = existing.lstat()
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        open_file = verification._open_no_follow

        def swap(name, flags):
            descriptor = open_file(name, flags)
            try:
                existing.rename(self.folder / "displaced")
                replacement.rename(existing)
            except BaseException:
                os.close(descriptor)
                raise
            return descriptor

        with patch.object(verification, "_open_no_follow", swap):
            verified, missing = self.verify({"a": ({existing}, lambda *_: [b"original"])})
        self.assertFalse(verified)
        self.assertFalse(missing)
        self.assertFalse(verification.still_identical(existing, stamp))

    def test_symlink_is_ineligible_and_cannot_trigger_a_source_read(self):
        other = self.file("other", b"original")
        link = self.folder / "link"
        try:
            link.symlink_to(other)
            stat_link = nullcontext()
        except OSError:
            # Windows may require privileges to create a file symlink. Exercise
            # the same local candidate filter with a regular-file reparse tag.
            info = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            stat_link = patch.object(Path, "lstat", return_value=info)
        with stat_link:
            verified, missing = self.verify({"a": ({link}, lambda *_: self.fail("followed link"))})
        self.assertFalse(verified)
        self.assertFalse(missing)

    def test_interrupted_hash_closes_source_without_claiming_a_match(self):
        existing = self.file("original", b"abc")
        closed = []

        def interrupted(phone, stop):
            try:
                yield b"a"
                self.cancel.set()
                yield b"bc"
            finally:
                closed.append(True)

        verified, missing = self.verify({"a": ({existing}, interrupted)})
        self.assertFalse(verified)
        self.assertFalse(missing)
        self.assertEqual(closed, [True])
