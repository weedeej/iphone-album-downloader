"""Read regular Photos albums from a local, WAL-aware snapshot of Photos.sqlite."""

from collections import defaultdict
from contextlib import closing
from pathlib import Path, PurePosixPath
import re
import sqlite3

from .models import Album, Asset, Resource, UnsupportedCatalogError


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[0].upper() for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _require(db: sqlite3.Connection, table: str, *columns: str) -> set[str]:
    found = _columns(db, table)
    missing = set(columns) - found
    if missing:
        raise UnsupportedCatalogError(f"{table} is missing {', '.join(sorted(missing))}.")
    return found


def _optional(name: str, columns: set[str]) -> str:
    return name if name in columns else f"NULL AS {name}"


def _membership(db: sqlite3.Connection, tables: set[str]) -> tuple[str, str, str]:
    # Core Data numbers its entities anew across releases. Ignore ordering
    # columns such as Z_FOK_3ASSETS and unrelated relationships to assets.
    candidates = []
    for table in tables:
        match = re.fullmatch(r"Z_([0-9]+)ASSETS", table)
        if match:
            columns = _columns(db, table)
            album = f"Z_{match[1]}ALBUMS"
            assets = [c for c in columns if re.fullmatch(r"Z_[0-9]+ASSETS", c)]
            if album in columns and len(assets) == 1:
                candidates.append((table, album, assets[0]))
    if len(candidates) != 1:
        raise UnsupportedCatalogError("Could not identify a unique album-to-asset relationship.")
    return candidates[0]


def _original_resources(db: sqlite3.Connection, member_ids: set[int]) -> dict[tuple[int, int], sqlite3.Row]:
    table = "ZINTERNALRESOURCE"
    columns = _columns(db, table)
    if not columns:
        return {}
    _require(db, table, "ZASSET", "ZDATASTORESUBTYPE", "ZRESOURCETYPE")
    fields = [_optional(c, columns) for c in ("ZLOCALAVAILABILITY", "ZREMOTEAVAILABILITY", "ZDATALENGTH")]
    # Subtype 1 is the primary original, 18 its Live Photo video complement.
    # Thumbnails, adjustments and medium-size video renders have other subtypes.
    rows = db.execute(f"""
        SELECT ZASSET, ZDATASTORESUBTYPE, {', '.join(fields)} FROM ZINTERNALRESOURCE
        WHERE (ZDATASTORESUBTYPE = 1 OR (ZDATASTORESUBTYPE = 18 AND ZRESOURCETYPE = 3))
        {"AND COALESCE(ZTRASHEDSTATE, 0) = 0" if "ZTRASHEDSTATE" in columns else ""}
    """)
    result = {}
    for row in rows:
        if row["ZASSET"] not in member_ids:
            continue
        key = (row["ZASSET"], row["ZDATASTORESUBTYPE"])
        if key in result and tuple(result[key]) != tuple(row):
            raise UnsupportedCatalogError(f"Conflicting original resources for asset {key[0]}.")
        result[key] = row
    return result


def _resource(
    path: PurePosixPath | None, name: str, info: sqlite3.Row | None,
    cloud_backed: bool, original_size: int | None = None, *, inferred_companion: bool = False,
) -> Resource:
    availability = info["ZREMOTEAVAILABILITY"] if info is not None else None
    remote = availability == 1
    cloud_only = bool(remote and info["ZLOCALAVAILABILITY"] == -1)
    size = original_size or (info["ZDATALENGTH"] if info else None)
    if size is not None and (not isinstance(size, int) or size < 0):
        raise UnsupportedCatalogError(f"Invalid original size for {name}.")
    # A cloud placeholder can have a name but no original directory yet.
    # Only confirmed unavailable originals may have an empty AFC path.
    if path is None and not cloud_only:
        raise UnsupportedCatalogError(f"The catalog has no original path for {name}.")
    cloud_backed = remote or (availability is None and cloud_backed)
    return Resource(str(path) if path else "", name, cloud_only, size or None, cloud_backed, inferred_companion)


def _source_path(directory, filename) -> PurePosixPath:
    if not isinstance(directory, str) or not _filename(filename):
        raise UnsupportedCatalogError("An album item has no usable original directory or filename.")
    for prefix in ("/private/var/mobile/Media/", "/var/mobile/Media/"):
        if directory.startswith(prefix):
            directory = directory[len(prefix):]
            break
    directory = directory.removeprefix("/")
    parts = directory.split("/")
    if any(not _filename(p) for p in parts):
        raise UnsupportedCatalogError(f"Invalid original directory for {filename}.")
    # Only original-media locations, never the identically named files in
    # PhotoData/Thumbnails, Metadata or Mutations.
    if parts[0] != "DCIM" and parts[:2] not in (["PhotoData", "CPLAssets"], ["PhotoData", "CMMAssets"]):
        raise UnsupportedCatalogError(f"Unrecognized original directory for {filename}: {directory}")
    return PurePosixPath("/", *parts, filename)


def _filename(value) -> bool:
    return isinstance(value, str) and value not in ("", ".", "..") and not any(c in value for c in "/\\\0")


def _assets(db: sqlite3.Connection, table: str, member_ids: set[int]) -> dict[int, Asset | None]:
    columns = _require(db, table, "Z_PK", "ZDIRECTORY", "ZFILENAME", "ZKIND", "ZKINDSUBTYPE", "ZTRASHEDSTATE")
    fields = [_optional(c, columns) for c in ("ZUUID", "ZCLOUDASSETGUID")]
    sizes_and_names = {}
    extra = _columns(db, "ZADDITIONALASSETATTRIBUTES")
    if "ZASSET" in extra:
        size = _optional("ZORIGINALFILESIZE", extra)
        name = _optional("ZORIGINALFILENAME", extra)
        sizes_and_names = {pk: (s, n) for pk, s, n in db.execute(
            f"SELECT ZASSET, {size}, {name} FROM ZADDITIONALASSETATTRIBUTES"
        ) if pk in member_ids}
    originals = _original_resources(db, member_ids)
    rows = db.execute(f"""
        SELECT Z_PK, ZDIRECTORY, ZFILENAME, ZKIND, ZKINDSUBTYPE, ZTRASHEDSTATE, {', '.join(fields)}
        FROM {table}
    """)
    assets = {}
    for row in rows:
        pk = row["Z_PK"]
        if pk not in member_ids:
            continue
        if row["ZTRASHEDSTATE"]:
            assets[pk] = None
            continue
        size, name = sizes_and_names.get(pk, (None, None))
        path = None
        if row["ZDIRECTORY"] and row["ZFILENAME"]:
            path = _source_path(row["ZDIRECTORY"], row["ZFILENAME"])
        if not _filename(name) or (path and PurePosixPath(name).suffix.lower() != path.suffix.lower()):
            name = path.name if path else row["ZFILENAME"]
        if not _filename(name):
            name = f"Asset {pk}"
        cloud = bool(row["ZCLOUDASSETGUID"] or (path and path.parts[1:3] == ("PhotoData", "CPLAssets")))
        primary = _resource(path, name, originals.get((pk, 1)), cloud, size)
        resources = [primary]
        movie = originals.get((pk, 18))
        if row["ZKIND"] == 0 and (row["ZKINDSUBTYPE"] == 2 or movie is not None):
            movie_path = path.with_suffix(".MOV") if path else None
            movie_name = str(PurePosixPath(name).with_suffix(".MOV"))
            if movie is None and movie_path is None and primary.cloud_only:
                # A pathless iCloud Live Photo can advertise the pair only through
                # ZKINDSUBTYPE. Keep the pending movie without inventing a size.
                companion = Resource("", movie_name, cloud_only=True, cloud_backed=True, inferred_companion=True)
            else:
                companion = _resource(movie_path, movie_name, movie, cloud, inferred_companion=True)
            resources.append(companion)
        assets[pk] = Asset(str(row["ZUUID"] or pk), tuple(resources))
    if member_ids - assets.keys():
        raise UnsupportedCatalogError("Album membership refers to a missing asset.")
    return assets


def _parents(parent: int | None, folders: dict) -> tuple[str, ...]:
    names = []
    visited = set()
    while parent:
        if parent in visited or parent not in folders:
            raise UnsupportedCatalogError("The album folder hierarchy is incomplete or contains a cycle.")
        visited.add(parent)
        row = folders[parent]
        if row["ZKIND"] == 3999:
            break
        if not row["ZTITLE"]:
            raise UnsupportedCatalogError("An album parent folder has no title.")
        names.append(row["ZTITLE"])
        parent = row["ZPARENTFOLDER"]
    return tuple(reversed(names))


def _read(db: sqlite3.Connection) -> tuple[Album, ...]:
    tables = {r[0].upper() for r in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    link, album_key, asset_key = _membership(db, tables)
    columns = _require(db, "ZGENERICALBUM", "Z_PK", "ZKIND", "ZTITLE", "ZPARENTFOLDER", "ZTRASHEDSTATE")
    rows = list(db.execute(f"""
        SELECT Z_PK, ZKIND, ZTITLE, ZPARENTFOLDER, ZTRASHEDSTATE, {_optional('ZUUID', columns)}
        FROM ZGENERICALBUM WHERE ZKIND IN (2, 3999, 4000)
    """))
    albums = [r for r in rows if r["ZKIND"] == 2 and not r["ZTRASHEDSTATE"]]
    folders = {r["Z_PK"]: r for r in rows if r["ZKIND"] != 2}
    album_ids = {r["Z_PK"] for r in albums}
    members = defaultdict(set)
    all_assets = set()
    for album, asset in db.execute(f"SELECT {album_key}, {asset_key} FROM {link}"):
        if album in album_ids:
            members[album].add(asset)
            all_assets.add(asset)
    assets = _assets(db, "ZASSET" if "ZASSET" in tables else "ZGENERICASSET", all_assets)
    result = []
    for row in albums:
        pk = row["Z_PK"]
        if not isinstance(row["ZTITLE"], str):
            raise UnsupportedCatalogError("An album has no readable title.")
        items = tuple(assets[i] for i in sorted(members[pk]) if assets[i] is not None)
        result.append(Album(str(row["ZUUID"] or pk), row["ZTITLE"], _parents(row["ZPARENTFOLDER"], folders), items))
    return tuple(sorted(result, key=lambda a: (a.name.casefold(), a.parents, a.id)))


def read_catalog(path: Path) -> tuple[Album, ...]:
    """Open the local snapshot read-only. SQLite applies committed WAL frames."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            return _read(db)
    except sqlite3.DatabaseError as exc:
        raise UnsupportedCatalogError(f"Photos.sqlite could not be read: {exc}") from exc
