import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from album_copier.catalog import read_catalog
from album_copier.models import Resource, UnsupportedCatalogError


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "Photos.sqlite")
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE ZGENERICALBUM (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT,
                ZKIND INTEGER, ZTITLE TEXT, ZPARENTFOLDER INTEGER, ZTRASHEDSTATE INTEGER);
            CREATE TABLE Z_34ASSETS (Z_34ALBUMS INTEGER, Z_3ASSETS INTEGER, Z_FOK_3ASSETS INTEGER);
            CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT, ZDIRECTORY TEXT,
                ZFILENAME TEXT, ZKIND INTEGER, ZKINDSUBTYPE INTEGER,
                ZTRASHEDSTATE INTEGER, ZCLOUDASSETGUID TEXT);
            CREATE TABLE ZINTERNALRESOURCE (ZASSET INTEGER, ZDATASTORESUBTYPE INTEGER,
                ZRESOURCETYPE INTEGER, ZLOCALAVAILABILITY INTEGER, ZREMOTEAVAILABILITY INTEGER,
                ZDATALENGTH INTEGER, ZTRASHEDSTATE INTEGER);
            CREATE TABLE ZADDITIONALASSETATTRIBUTES (ZASSET INTEGER, ZORIGINALFILENAME TEXT,
                ZORIGINALFILESIZE INTEGER);
            INSERT INTO ZGENERICALBUM VALUES
                (1, NULL, 3999, NULL, NULL, 0),
                (2, NULL, 4000, 'Travel', 1, 0), (3, NULL, 4000, 'Taiwan', 2, 0),
                (4, 'album-A', 2, 'Trip', 3, 0), (5, 'album-B', 2, 'Trip', 2, 0),
                (6, NULL, 2, 'Deleted', 1, 1), (7, NULL, 2, 'Empty', 1, 0);
            INSERT INTO ZASSET VALUES
                (1, 'still', 'DCIM/202612_a', 'IMG_0001.HEIC', 0, 2, 0, 'cloud-guid'),
                (2, 'video', 'DCIM/202612_b', 'IMG_0002.MOV', 1, 0, 0, NULL),
                (3, 'deleted', 'DCIM/202612_a', 'IMG_0010.JPG', 0, 0, 1, NULL);
            INSERT INTO Z_34ASSETS VALUES (4, 1, 2), (4, 2, 3), (5, 1, 1), (5, 3, 0);
            INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (1, 'Beach.HEIC', 100);
            INSERT INTO ZINTERNALRESOURCE VALUES
                (1, 1, 0, 1, 0, 100, 0), (1, 18, 3, -1, 1, 200, 0),
                (1, 19, 3, 1, 1, 44, 0), (1, 3, 0, 1, 1, 50, 0);
        """)

    def test_membership_spans_directories_and_preserves_pairs_and_parents(self):
        albums = {a.id: a for a in read_catalog(self.path)}
        self.assertEqual(set(albums), {"album-A", "album-B", "7"})
        self.assertEqual(albums["album-A"].parents, ("Travel", "Taiwan"))
        self.assertEqual(albums["album-B"].parents, ("Travel",))
        first, second = albums["album-A"].assets
        self.assertEqual(albums["album-B"].assets, (first,))
        self.assertEqual(first.resources, (
            Resource("/DCIM/202612_a/IMG_0001.HEIC", "Beach.HEIC", False, 100, False),
            Resource("/DCIM/202612_a/IMG_0001.MOV", "Beach.MOV", True, 200, True, inferred_companion=True),
        ))
        self.assertEqual(second.resources, (Resource("/DCIM/202612_b/IMG_0002.MOV", "IMG_0002.MOV"),))
        self.assertEqual(albums["7"].assets, ())

    def test_wal_and_renumbered_join_with_legacy_asset_table(self):
        self.db.executescript("""
            ALTER TABLE Z_34ASSETS RENAME TO Z_28ASSETS;
            ALTER TABLE Z_28ASSETS RENAME COLUMN Z_34ALBUMS TO Z_28ALBUMS;
            ALTER TABLE ZASSET RENAME TO ZGENERICASSET;
            UPDATE ZGENERICASSET SET ZDIRECTORY='DCIM/203001_z' WHERE Z_PK=2;
            DROP TABLE ZINTERNALRESOURCE;
        """)
        self.assertTrue(self.path.with_name("Photos.sqlite-wal").exists())
        albums = {a.id: a for a in read_catalog(self.path)}
        first, second = albums["album-A"].assets
        self.assertEqual(first.resources[1].path, "/DCIM/202612_a/IMG_0001.MOV")
        self.assertEqual(second.resources[0].path, "/DCIM/203001_z/IMG_0002.MOV")

    def test_cloud_placeholder_keeps_membership_when_original_has_no_path(self):
        self.db.executescript("""
            UPDATE ZASSET SET ZDIRECTORY=NULL, ZFILENAME=NULL WHERE Z_PK=1;
            UPDATE ZINTERNALRESOURCE SET ZLOCALAVAILABILITY=-1, ZREMOTEAVAILABILITY=1
            WHERE ZASSET=1 AND ZDATASTORESUBTYPE=1;
        """)
        album = next(a for a in read_catalog(self.path) if a.id == "album-A")
        self.assertEqual(album.assets[0].resources, (
            Resource("", "Beach.HEIC", True, 100, True),
            Resource("", "Beach.MOV", True, 200, True, inferred_companion=True),
        ))

    def test_missing_or_ambiguous_membership_rejects_catalog(self):
        self.db.executescript("CREATE TABLE Z_77ASSETS (Z_77ALBUMS, Z_3ASSETS)")
        with self.assertRaises(UnsupportedCatalogError):
            read_catalog(self.path)
        self.db.executescript("DROP TABLE Z_77ASSETS; DROP TABLE Z_34ASSETS")
        with self.assertRaises(UnsupportedCatalogError):
            read_catalog(self.path)

    def test_pathless_cloud_live_photo_without_movie_row_keeps_both_resources(self):
        self.db.executescript("""
            UPDATE ZASSET SET ZDIRECTORY=NULL, ZFILENAME=NULL WHERE Z_PK=1;
            UPDATE ZINTERNALRESOURCE SET ZLOCALAVAILABILITY=-1, ZREMOTEAVAILABILITY=1
            WHERE ZASSET=1 AND ZDATASTORESUBTYPE=1;
            DELETE FROM ZINTERNALRESOURCE WHERE ZASSET=1 AND ZDATASTORESUBTYPE=18;
        """)
        albums = {album.id: album for album in read_catalog(self.path)}
        still, video = albums["album-A"].assets
        self.assertEqual(still.resources, (
            Resource("", "Beach.HEIC", True, 100, True),
            Resource("", "Beach.MOV", cloud_only=True, cloud_backed=True, inferred_companion=True),
        ))
        self.assertEqual(albums["album-B"].assets, (still,))
        self.assertEqual(video.resources[0].filename, "IMG_0002.MOV")

    def test_invalid_membership_or_paths_never_list_an_incomplete_album(self):
        for sql in [
            "DELETE FROM ZASSET WHERE Z_PK=1",
            "UPDATE ZASSET SET ZDIRECTORY='DCIM/../PhotoData/Thumbnails' WHERE Z_PK=1",
            "UPDATE ZASSET SET ZFILENAME='../IMG_fake.HEIC' WHERE Z_PK=1",
            "UPDATE ZGENERICALBUM SET ZPARENTFOLDER=3 WHERE Z_PK=2",
        ]:
            with self.subTest(sql=sql):
                self.db.execute(sql)
                self.db.commit()
                with self.assertRaises(UnsupportedCatalogError):
                    read_catalog(self.path)
                # Restore the baseline for the next independent invalid record.
                if sql.startswith("DELETE"):
                    self.db.execute("INSERT INTO ZASSET VALUES (1, 'still', 'DCIM/A', 'still.HEIC', 0, 2, 0, NULL)")
                self.db.execute("UPDATE ZASSET SET ZDIRECTORY='DCIM/A', ZFILENAME='still.HEIC' WHERE Z_PK=1")
                self.db.commit()

    def test_non_database_fails_closed(self):
        invalid = self.path.with_name("invalid.sqlite")
        invalid.write_bytes(b"unknown catalog format")
        with self.assertRaises(UnsupportedCatalogError):
            read_catalog(invalid)
