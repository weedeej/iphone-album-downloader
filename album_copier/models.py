"""Catalog records shared by the USB, SQLite, and transfer layers."""

from dataclasses import dataclass


class DeviceError(Exception):
    """A USB or device access problem that the user can act on."""


class DeviceDisconnectedError(DeviceError):
    """The selected phone is no longer available."""


class UnsupportedCatalogError(Exception):
    """The Photos catalog could not be interpreted safely."""


@dataclass(frozen=True)
class Resource:
    path: str
    filename: str
    cloud_only: bool = False
    expected_size: int | None = None
    cloud_backed: bool = False
    inferred_companion: bool = False


@dataclass(frozen=True)
class Asset:
    id: str
    resources: tuple[Resource, ...]


@dataclass(frozen=True)
class Album:
    id: str
    name: str
    parents: tuple[str, ...]
    assets: tuple[Asset, ...]
