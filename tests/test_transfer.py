import hashlib
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from album_copier.models import Album, Asset, DeviceDisconnectedError, Resource
from album_copier.transfer import copy_albums


class Phone:
    def __init__(self, files):
        self.files = files
        self.streams = []
        self.on_read = lambda path: None

    def stat_size(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return len(self.files[path])

    def iter_file(self, path):
        self.streams.append(path)
        data = self.files[path]
        yield data[:1]
        self.on_read(path)
        yield data[1:]


class VersionedPhone(Phone):
    id = "phone-one"
    version = "v1"
    disconnect_once = False

    def __init__(self, files):
        super().__init__(files)
        self.offsets = []

    @contextmanager
    def worker_session(self):
        # These tests run one transfer lane and use a new session only on retry.
        yield self

    def file_info(self, path):
        return self.stat_size(path), self.version

    def file_version(self, path):
        return self.version

    def iter_file_from(self, path, offset, version):
        assert self.version == version
        self.offsets.append(offset)
        data = self.files[path]
        for position in range(offset, len(data), 4):
            yield data[position:position + 4]
            if self.disconnect_once:
                self.disconnect_once = False
                raise DeviceDisconnectedError("USB connection lost")


class TransferTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cancel = Event()
        self.first = Resource("/DCIM/202612_a/IMG_0001.HEIC", "IMG_0001.HEIC")
        self.second = Resource("/DCIM/202612_b/IMG_0001.HEIC", "IMG_0001.HEIC")
        self.movie = Resource("/DCIM/202612_b/OTHER.MOV", "OTHER.MOV")
        self.a = Asset("a", (self.first,))
        self.b = Asset("b", (self.second, self.movie))
        self.trip = Album("trip", "Trip", (), (self.a, self.b))
        self.phone = Phone({self.first.path: b"aaa", self.second.path: b"bbb", self.movie.path: b"movie"})
        self.progress = []

    def copy(self, albums=None, selected=None):
        if albums is None:
            albums = [self.trip]
        if selected is None:
            selected = [album.id for album in albums]
        return copy_albums(self.phone, albums, selected, self.root, self.cancel, self.progress.append)

    def test_catalog_paths_overlap_and_live_pair_names(self):
        favorites = Album("fav", "Favorites", (), (self.b,))
        report = self.copy([self.trip, favorites])
        self.assertEqual((report.copied, report.remaining, report.error), (5, (), None))
        trip = self.root / "Trip"
        self.assertEqual((trip / "IMG_0001.HEIC").read_bytes(), b"aaa")
        motion, = trip.glob("*.MOV")
        self.assertNotEqual(motion.stem, "IMG_0001")
        self.assertEqual(motion.with_suffix(".HEIC").read_bytes(), b"bbb")
        self.assertEqual(motion.read_bytes(), b"movie")
        self.assertEqual((self.root / "Favorites/IMG_0001.HEIC").read_bytes(), b"bbb")
        self.assertEqual((self.root / "Favorites/IMG_0001.MOV").read_bytes(), b"movie")
        self.assertEqual(self.progress[-1].completed, 5)
        with patch("album_copier.transfer.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            repeat = self.copy([favorites, self.trip])
        self.assertEqual((repeat.skipped, repeat.copied, repeat.remaining), (5, 0, ()))

    def test_same_size_conflict_is_hashed_and_suffix_survives_removed_conflict(self):
        album = Album("trip", "Trip", (), (self.b,))
        folder = self.root / album.name
        folder.mkdir()
        conflict = folder / "IMG_0001.MOV"
        conflict.write_bytes(b"other")
        first = self.copy([album])
        self.assertEqual(first.copied, 2)
        self.assertEqual(conflict.read_bytes(), b"other")
        image, = folder.glob("*.HEIC")
        self.assertEqual(image.with_suffix(".MOV").read_bytes(), b"movie")
        conflict.unlink()
        self.assertEqual(self.copy([album]).skipped, 2)
        self.assertEqual(len(list(folder.iterdir())), 2)

    def test_duplicate_album_names_consider_the_entire_catalog(self):
        albums = [
            Album("left", "Travel?", ("East",), (self.a,)),
            Album("right", "travel*", ("West",), (self.b,)),
        ]
        self.copy(albums, ["right"])
        existing, = self.root.iterdir()
        result = self.copy(albums)
        self.assertEqual((result.skipped, result.copied), (2, 1))
        self.assertEqual(len(list(self.root.iterdir())), 2)
        self.assertTrue((existing / "IMG_0001.MOV").is_file())

    def test_reserved_folder_and_filename_are_valid_windows_paths(self):
        resource = Resource(self.first.path, "CON.JPG")
        album = Album("dos", "AUX.txt", (), (Asset("reserved", (resource,)),))
        result = self.copy([album])
        self.assertIsNone(result.error)
        self.assertEqual((self.root / "_AUX.txt/_CON.JPG").read_bytes(), b"aaa")

    def test_long_live_photo_name_keeps_the_pair_together(self):
        still = Resource(self.first.path, "長" * 250 + ".HEIC")
        album = Album("trip", "Trip", (), (Asset("live", (still, self.movie)),))
        self.assertEqual(self.copy([album]).copied, 2)
        still_file, = (self.root / "Trip").glob("*.HEIC")
        self.assertEqual(still_file.with_suffix(".MOV").read_bytes(), b"movie")

    def test_verified_suffix_survives_a_gap_in_numbering(self):
        album = Album("trip", "Trip", (), (self.a,))
        folder = self.root / "Trip"
        folder.mkdir()
        digest = hashlib.sha256(self.a.id.encode()).hexdigest()[:10]
        first_suffix = folder / f"IMG_0001 ({digest}).HEIC"
        (folder / self.first.filename).write_bytes(b"old")
        first_suffix.write_bytes(b"old")
        self.assertEqual(self.copy([album]).copied, 1)
        second_suffix = folder / f"IMG_0001 ({digest}-2).HEIC"
        self.assertEqual(second_suffix.read_bytes(), b"aaa")
        first_suffix.unlink()
        repeat = self.copy([album])
        self.assertEqual((repeat.copied, repeat.skipped), (0, 1))
        self.assertFalse(first_suffix.exists())

    def test_space_preflight_includes_shared_assets_in_both_albums(self):
        albums = [Album("x", "X", (), (self.a,)), Album("y", "Y", (), (self.a,))]
        with patch("album_copier.transfer.shutil.disk_usage", return_value=SimpleNamespace(free=5)):
            result = self.copy(albums)
        self.assertIn("space", result.error)
        self.assertEqual(len(result.remaining), 2)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.phone.streams, [])

    def test_cloud_originals_and_missing_local_file_are_reported_separately(self):
        cloud = Resource("/missing", "Cloud.HEIC", cloud_backed=True)
        short = Resource(self.second.path, "Short.HEIC", expected_size=4, cloud_backed=True)
        recovered = Resource(self.first.path, "Ready.HEIC", cloud_only=True, expected_size=3)
        lost = Resource("/lost", "Lost.HEIC")
        album = Album("trip", "Trip", (), tuple(Asset(r.filename, (r,)) for r in (cloud, short, recovered, lost)))
        result = self.copy([album])
        self.assertEqual(result.copied, 1)
        self.assertEqual({Path(p).name for p in result.cloud_only}, {"Cloud.HEIC", "Short.HEIC"})
        self.assertEqual(len(result.remaining), 3)
        self.assertIn("Lost.HEIC", result.error)
        self.assertEqual((self.root / "Trip/Ready.HEIC").read_bytes(), b"aaa")

    def test_cancel_removes_partial_and_retry_skips_completed_file(self):
        def cancel_during_second(path):
            if path == self.second.path:
                self.cancel.set()

        self.phone.on_read = cancel_during_second
        result = self.copy()
        self.assertTrue(result.cancelled)
        self.assertEqual((result.copied, len(result.remaining)), (1, 2))
        self.assertEqual([p.name for p in (self.root / "Trip").iterdir()], [self.first.filename])
        self.phone.on_read = lambda path: None
        self.cancel.clear()
        repeat = self.copy()
        self.assertEqual((repeat.skipped, repeat.copied, repeat.remaining), (1, 2, ()))

    def test_unknown_size_placeholder_stays_in_download_list(self):
        resource = Resource(self.first.path, "Cloud.HEIC", cloud_only=True)
        album = Album("trip", "Trip", (), (Asset("cloud", (resource,)),))
        result = self.copy([album])
        self.assertEqual(result.cloud_only, (str(Path("Trip/Cloud.HEIC")),))
        self.assertEqual(result.copied, 0)

    def test_missing_still_and_existing_foreign_still_keep_motion_separate(self):
        still = Resource("/cloud", "A.HEIC", expected_size=3, cloud_backed=True)
        album = Album("trip", "Trip", (), (Asset("live", (still, self.movie)),))
        folder = self.root / "Trip"
        folder.mkdir()
        (folder / "A.HEIC").write_bytes(b"unrelated")
        first = self.copy([album])
        self.assertEqual((first.copied, len(first.cloud_only)), (1, 1))
        motion, = folder.glob("*.MOV")
        self.assertNotEqual(motion.stem, "A")
        self.phone.files[still.path] = b"new"
        retry = self.copy([album])
        self.assertEqual((retry.copied, retry.skipped, retry.remaining), (1, 1, ()))
        self.assertEqual(motion.with_suffix(".HEIC").read_bytes(), b"new")
        self.assertEqual((folder / "A.HEIC").read_bytes(), b"unrelated")

    def test_cloud_file_evicted_after_preflight_allows_other_files_to_finish(self):
        resource = Resource(self.first.path, self.first.filename, cloud_backed=True)
        album = Album("trip", "Trip", (), (Asset("a", (resource,)), self.b))

        def evict_unread_part(path):
            if path == self.first.path:
                raise FileNotFoundError(path)

        self.phone.on_read = evict_unread_part
        result = self.copy([album])
        self.assertIsNone(result.error)
        self.assertEqual((result.copied, len(result.cloud_only)), (2, 1))
        self.assertEqual(result.remaining, result.cloud_only)
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_disconnect_keeps_completed_pair_component_for_retry(self):
        def disconnect(path):
            if path == self.movie.path:
                raise DeviceDisconnectedError("USB connection lost")

        self.phone.on_read = disconnect
        result = self.copy()
        self.assertTrue(result.disconnected)
        self.assertIn("USB", result.error)
        self.assertEqual((result.copied, len(result.remaining)), (2, 1))
        self.assertEqual(list(self.root.rglob("*.part")), [])
        self.phone.on_read = lambda path: None
        repeat = self.copy()
        self.assertEqual((repeat.skipped, repeat.copied, repeat.remaining), (2, 1, ()))

    def test_incomplete_read_never_publishes_temp_file(self):
        self.phone.iter_file = lambda path: iter([b"x"])
        result = self.copy()
        self.assertIn("Expected 3 bytes", result.error)
        self.assertEqual(len(result.remaining), 3)
        self.assertEqual(list((self.root / "Trip").iterdir()), [])

    def test_racing_destination_file_is_never_replaced(self):
        target = self.root / "Trip" / self.first.filename

        def create_conflict(path):
            target.write_bytes(b"another program created me")

        self.phone.on_read = create_conflict
        result = self.copy()
        self.assertTrue(result.error)
        self.assertEqual(len(result.remaining), 3)
        self.assertEqual(target.read_bytes(), b"another program created me")
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_new_copy_request_resumes_only_remaining_bytes_with_limited_space(self):
        phone = VersionedPhone({self.first.path: b"123456789abcdef"})
        album = Album("trip", "Trip", (), (self.a,))
        def cancel_after_block(event):
            if event.phase == "Copying" and event.completed_bytes >= 4:
                self.cancel.set()
        stopped = copy_albums(phone, [album], [album.id], self.root, self.cancel, cancel_after_block)
        self.assertTrue(stopped.cancelled)
        target = self.root / "Trip" / self.first.filename
        self.assertFalse(target.exists())
        with patch("album_copier.transfer.shutil.disk_usage", return_value=SimpleNamespace(free=11)):
            retry = copy_albums(phone, [album], [album.id], self.root, Event(), self.progress.append)
        self.assertEqual(phone.offsets, [0, 4])
        self.assertEqual((retry.copied, retry.resumed_bytes, retry.remaining), (1, 4, ()))
        self.assertEqual(target.read_bytes(), phone.files[self.first.path])
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_transient_disconnect_reopens_and_resumes_in_the_same_request(self):
        phone = VersionedPhone({self.first.path: b"12345678"})
        phone.disconnect_once = True
        album = Album("trip", "Trip", (), (self.a,))
        result = copy_albums(phone, [album], [album.id], self.root, Event(), self.progress.append)
        self.assertEqual((result.error, result.copied, result.resumed_bytes), (None, 1, 4))
        self.assertEqual(phone.offsets, [0, 4])
        self.assertEqual((self.root / "Trip" / self.first.filename).read_bytes(), b"12345678")

    def test_shared_asset_transfers_once_over_usb_and_verifies_both_copies(self):
        phone = VersionedPhone({self.first.path: b"12345678"})
        albums = [Album(key, key, (), (self.a,)) for key in ("Trip", "Favorites")]
        result = copy_albums(phone, albums, ["Trip", "Favorites"], self.root, Event(), self.progress.append)
        self.assertEqual((result.copied, result.remaining, phone.offsets), (2, (), [0]))
        for album in albums:
            self.assertEqual((self.root / album.name / self.first.filename).read_bytes(), b"12345678")

        (self.root / "Favorites" / self.first.filename).unlink()
        phone.offsets.clear()
        retry = copy_albums(phone, albums, ["Trip", "Favorites"], self.root, Event(), self.progress.append)
        self.assertEqual((retry.copied, retry.skipped, phone.offsets), (1, 1, [0]))
        self.assertEqual((self.root / "Favorites" / self.first.filename).read_bytes(), b"12345678")
