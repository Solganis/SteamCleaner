import logging
import struct
from dataclasses import dataclass
from os import SEEK_END
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from steamcleaner.utils.vdf import VdfPairs

_logger = logging.getLogger(__name__)

_LEGACY_MAGIC: Final = 0x07564429
_SHARD_MAGIC: Final = 0x0756442A
_UINT: Final = struct.Struct("<I")
_ENTRY: Final = struct.Struct("<II")
_INDEX_ENTRY: Final = struct.Struct("<IIII")
_LEGACY_HEADER: Final = struct.Struct("<IIQ")
_SHARD_HEADER: Final = struct.Struct("<11I")
_LEGACY_RECORD_HEADER_BYTES: Final = 60
_BINARY_HASH_BYTES: Final = 20
_MAX_CACHE_BYTES: Final = 256 * 1024 * 1024
_MAX_KEY_TABLE_BYTES: Final = 16 * 1024 * 1024
_MAX_KEY_COUNT: Final = 262_144
_SCALAR_BYTES: Final = MappingProxyType({2: 4, 3: 4, 4: 4, 6: 4, 7: 8, 10: 8})


@dataclass(frozen=True, slots=True, kw_only=True)
class SteamAppIdentity:
    app_id: int
    name: str


class _AppKeyValues:
    def __init__(self, data: bytes, keys: list[str]) -> None:
        self._data = data
        self._keys = keys
        self._position = 0

    def fields(self) -> VdfPairs:
        pairs = self._read_object()
        if self._position != len(self._data):
            raise ValueError("Unexpected data after app information")
        return pairs

    def _read_object(self, depth: int = 0) -> VdfPairs:
        if depth > 32:
            raise ValueError("App information is nested too deeply")
        fields: VdfPairs = []
        while True:
            tag = self._data[self._position]
            self._position += 1
            if tag == 8:
                return fields
            key_index = _UINT.unpack_from(self._data, self._position)[0]
            key = self._keys[key_index]
            self._position += _UINT.size
            match tag:
                case 0:
                    value = self._read_object(depth + 1)
                case 1:
                    end = self._data.index(b"\0", self._position)
                    value = self._data[self._position : end].decode("utf-8", errors="surrogateescape")
                    self._position = end + 1
                case _:
                    self._position += _SCALAR_BYTES[tag]
                    value = ""
            fields.append((key, value))


def _key_table(data: bytes, start: int, end: int, count: int) -> list[str]:
    size = end - start
    if size > _MAX_KEY_TABLE_BYTES or count > min(size, _MAX_KEY_COUNT):
        raise ValueError("Steam app cache key table is too large")
    keys: list[str] = []
    position = start
    for _ in range(count):
        terminator = data.index(b"\0", position, end)
        keys.append(data[position:terminator].decode("utf-8", errors="surrogateescape"))
        position = terminator + 1
    if position != end:
        raise ValueError("Invalid Steam app cache key table")
    return keys


def _legacy_records(data: bytes) -> Iterator[tuple[int, bytes, list[str]]]:
    _, _, table_offset = _LEGACY_HEADER.unpack_from(data)
    count = _UINT.unpack_from(data, table_offset)[0]
    keys = _key_table(data, table_offset + _UINT.size, len(data), count)
    end_of_records = table_offset - _UINT.size
    position = _LEGACY_HEADER.size
    while position < end_of_records:
        app_id, length = _ENTRY.unpack_from(data, position)
        header_end = position + _ENTRY.size
        payload_start = header_end + _LEGACY_RECORD_HEADER_BYTES
        position = header_end + length
        if not app_id or not payload_start <= position <= end_of_records:
            raise ValueError("Invalid Steam app cache record")
        yield app_id, data[payload_start:position], keys
    if position != end_of_records or _UINT.unpack_from(data, position)[0] != 0:
        raise ValueError("Invalid Steam app cache footer")


def _shard_records(data: bytes) -> Iterator[tuple[int, bytes, list[str]]]:
    _, _, _, _, app_count, index_size, key_count, keys_size, records_size, _, _ = _SHARD_HEADER.unpack_from(data)
    position = _SHARD_HEADER.size
    index_end = position + index_size
    records_start = index_end + keys_size
    if records_start + records_size != len(data):
        raise ValueError("Invalid Steam app cache shard length")
    keys = _key_table(data, index_end, records_start, key_count)
    for _ in range(app_count):
        app_id, offset, size, summary_size = _INDEX_ENTRY.unpack_from(data, position)
        position += _INDEX_ENTRY.size + summary_size
        if not app_id or position > index_end or offset + size > records_size or size < _BINARY_HASH_BYTES:
            raise ValueError("Invalid Steam app cache shard record")
        start = records_start + offset
        yield app_id, data[start + _BINARY_HASH_BYTES : start + size], keys
    if position != index_end:
        raise ValueError("Invalid Steam app cache shard index length")


def _records(path: Path) -> Iterator[tuple[int, bytes, list[str]]]:
    with path.open("rb") as source:
        size = source.seek(0, SEEK_END)
        if size > _MAX_CACHE_BYTES:
            raise ValueError("Steam app cache is too large")
        source.seek(0)
        data = source.read(size + 1)
    if len(data) != size:
        raise ValueError("Steam app cache changed while it was read")
    magic = _UINT.unpack_from(data)[0]
    if magic == _LEGACY_MAGIC and path.name == "appinfo.vdf":
        yield from _legacy_records(data)
    elif magic == _SHARD_MAGIC and path.name != "appinfo.vdf":
        yield from _shard_records(data)
    else:
        raise ValueError(f"Unsupported Steam app cache format: {magic:#x}")


def _field(pairs: VdfPairs, key: str) -> str | VdfPairs | None:
    matches = [value for name, value in pairs if name == key]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous Steam app cache field: {key}")
    return matches[0] if matches else None


def _name_for_directory(payload: bytes, keys: list[str], directory: str) -> str | None:
    app = _field(_AppKeyValues(payload, keys).fields(), "appinfo")
    if not isinstance(app, list):
        return None
    config = _field(app, "config")
    if not isinstance(config, list) or _field(config, "installdir") != directory:
        return None
    common = _field(app, "common")
    name = _field(common, "name") if isinstance(common, list) else None
    if isinstance(name, str) and name:
        return name.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
    return directory


def _match_cache(paths: list[Path], directory: str, marker: bytes) -> tuple[SteamAppIdentity | None, set[int]]:
    suggestion = None
    seen: set[int] = set()
    for path in paths:
        for app_id, payload, keys in _records(path):
            if app_id in seen:
                raise ValueError("Steam app cache repeats an AppID")
            seen.add(app_id)
            if marker not in payload:
                continue
            name = _name_for_directory(payload, keys, directory)
            if name is not None:
                if suggestion is not None:
                    raise ValueError("Steam app cache names multiple apps for the folder")
                suggestion = SteamAppIdentity(app_id=app_id, name=name)
    return suggestion, seen


def suggest_app_identity(cache: Path, directory: str) -> SteamAppIdentity | None:
    """Return one exact install-directory match when available Steam caches agree on the app."""
    try:
        shards = sorted((cache / "appinfo").glob("appinfo_[0-9a-f][0-9a-f].vdf", case_sensitive=True))
        legacy_cache = cache / "appinfo.vdf"
        legacy_files = [legacy_cache] if legacy_cache.is_file() else []
        marker = directory.encode("utf-8", errors="surrogateescape") + b"\0"
        legacy, legacy_ids = _match_cache(legacy_files, directory, marker)
        sharded, sharded_ids = _match_cache(shards, directory, marker)
    except (OSError, ValueError, IndexError, KeyError, struct.error) as error:
        _logger.debug("Cannot read local Steam app information: %s", error)
        return None
    if sharded is None:
        return legacy if legacy is not None and legacy.app_id not in sharded_ids else None
    if legacy is not None:
        return sharded if legacy.app_id == sharded.app_id else None
    return sharded if sharded.app_id not in legacy_ids else None
