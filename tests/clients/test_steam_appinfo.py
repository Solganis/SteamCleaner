import struct
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from assertpy import assert_that
from helpers import STEAM_APPINFO_KEYS, FakePlatformAdapter, steam_appinfo_payload, write_steam_appinfo
from hypothesis import given
from hypothesis import strategies as st

from steamcleaner.clients.steam import SteamClient
from steamcleaner.clients.steam_appinfo import SteamAppIdentity, suggest_app_identity
from steamcleaner.scanner.exclusions import ExclusionRegistry


@pytest.mark.parametrize("shard", [None, "ab"])
def test_suggests_one_exact_install_directory(tmp_path: Path, shard: str | None):
    other_record = steam_appinfo_payload("Different Folder", "Folder Étoile")
    target_record = steam_appinfo_payload("Folder Étoile", "Étoile II")
    write_steam_appinfo(tmp_path, {100: other_record, 200: target_record, 300: b"\x08"}, shard=shard)

    match = suggest_app_identity(tmp_path, "Folder Étoile")

    assert_that(match).is_equal_to(SteamAppIdentity(app_id=200, name="Étoile II"))
    assert_that(suggest_app_identity(tmp_path, "folder étoile")).is_none()


@pytest.mark.parametrize(
    ("old_id", "old_folder", "shard_id", "shard_folder", "expected"),
    [
        (100, "Folder", 200, "Folder", None),
        (200, "Folder", 200, "Folder", SteamAppIdentity(app_id=200, name="New Name")),
        (200, "Folder", 200, "Other", None),
        (200, "Other", 200, "Folder", None),
        (100, "Folder", 200, "Other", SteamAppIdentity(app_id=100, name="Old Name")),
        (100, "Other", 200, "Folder", SteamAppIdentity(app_id=200, name="New Name")),
    ],
    ids=["different-ids", "agreement", "new-folder", "old-folder", "only-legacy", "only-shards"],
)
def test_cache_sources_must_agree_when_steam_is_migrating(
    tmp_path: Path, old_id: int, old_folder: str, shard_id: int, shard_folder: str, expected: SteamAppIdentity | None
):
    write_steam_appinfo(tmp_path, {old_id: steam_appinfo_payload(old_folder, "Old Name")})
    write_steam_appinfo(tmp_path, {shard_id: steam_appinfo_payload(shard_folder, "New Name")}, shard="ae")
    write_steam_appinfo(tmp_path, {300: steam_appinfo_payload("Different")}, shard="be")

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_equal_to(expected)


@pytest.mark.parametrize("damaged_shard", [False, True], ids=["legacy-damaged", "shard-damaged"])
def test_keeps_manual_entry_if_one_cache_cannot_be_checked(tmp_path: Path, damaged_shard: bool):
    records = {200: steam_appinfo_payload("Folder")}
    legacy = write_steam_appinfo(tmp_path, records)
    shard = write_steam_appinfo(tmp_path, records, shard="ab")
    damaged = shard if damaged_shard else legacy
    with damaged.open("ab") as output:
        output.write(b"\0")

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize("duplicate_id", [False, True])
def test_keeps_manual_entry_for_ambiguous_cache_records(tmp_path: Path, duplicate_id: bool):
    target_record = steam_appinfo_payload("Folder")
    write_steam_appinfo(tmp_path, {100: target_record}, shard="aa")
    write_steam_appinfo(tmp_path, {100 if duplicate_id else 200: target_record}, shard="bb")

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize("name", [None, ""])
def test_uses_directory_as_display_name_when_missing_from_metadata(tmp_path: Path, name: str | None):
    write_steam_appinfo(tmp_path, {100: steam_appinfo_payload("Folder", name)})

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_equal_to(SteamAppIdentity(app_id=100, name="Folder"))


def test_ignores_other_binary_fields_including_known_numbers(tmp_path: Path):
    target = steam_appinfo_payload("Folder")
    number = struct.pack("<BII", 2, 2, 100)
    write_steam_appinfo(tmp_path, {100: target[:-2] + number + target[-2:]})

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_equal_to(SteamAppIdentity(app_id=100, name="Example game"))


@given(
    app_ids=st.dictionaries(st.integers(min_value=1, max_value=2**32 - 1), st.booleans(), min_size=1, max_size=8),
    shard=st.sampled_from([None, "ab"]),
)
def test_suggestion_requires_a_unique_matching_folder_in_either_input_order(
    app_ids: dict[int, bool], shard: str | None
):
    folder = "Folder Étoile"
    name = "Example game"
    candidates = [app_id for app_id, matches in app_ids.items() if matches]
    expected = SteamAppIdentity(app_id=candidates[0], name=name) if len(candidates) == 1 else None
    records = {
        app_id: steam_appinfo_payload(folder if matches else f"Other {app_id}", name)
        for app_id, matches in app_ids.items()
    }
    with TemporaryDirectory() as directory:
        cache = Path(directory)
        for ordered in (records, dict(reversed(tuple(records.items())))):
            write_steam_appinfo(cache, ordered, shard=shard)
            assert_that(suggest_app_identity(cache, folder)).is_equal_to(expected)


def test_match_requires_config_install_directory(tmp_path: Path):
    record = steam_appinfo_payload("Different", "Folder")
    write_steam_appinfo(tmp_path, {100: struct.pack("<BI", 1, 2) + b"Folder\0\x08", 200: record})

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize(
    "payload",
    [
        steam_appinfo_payload("Folder")[:-1],
        steam_appinfo_payload("Folder") + b"extra",
        struct.pack("<BI", 0, 42) + b"Folder\0\x08",
        struct.pack("<BI", 12, 2) + b"Folder\0\x08",
        struct.pack("<BI", 0, 0) * 33 + b"Folder\0\x08",
        steam_appinfo_payload("Folder")[:-3] + struct.pack("<BI", 1, 4) + b"Other\0\x08\x08\x08",
    ],
    ids=["truncated", "trailing", "bad-key", "bad-tag", "deep", "repeated-directory"],
)
def test_corrupt_candidate_keeps_manual_entry_even_with_another_match(tmp_path: Path, payload: bytes):
    write_steam_appinfo(tmp_path, {100: steam_appinfo_payload("Folder"), 200: payload})

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize(
    ("shard", "offset", "value"),
    [
        (None, 0, 0),
        (None, 20, 0),
        (None, -len(STEAM_APPINFO_KEYS) - 8, 1),
        ("aa", 32, 0),
        ("aa", 48, 99999),
        ("aa", 16, 0),
    ],
    ids=["magic", "record-size", "footer", "shard-size", "shard-record", "shard-index"],
)
def test_corrupt_index_never_suggests_from_a_partial_cache(tmp_path: Path, shard: str | None, offset: int, value: int):
    path = write_steam_appinfo(tmp_path, {100: steam_appinfo_payload("Folder")}, shard=shard)
    data = bytearray(path.read_bytes())
    struct.pack_into("<I", data, offset, value)
    path.write_bytes(data)

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


def test_truncated_or_missing_key_table_falls_back_to_manual_entry(tmp_path: Path):
    path = write_steam_appinfo(tmp_path, {})
    path.write_bytes(path.read_bytes()[:-1])

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize("malformation", ["trailing-bytes", "table-too-large", "too-many-keys"])
def test_rejects_a_key_table_which_exceeds_its_limits(tmp_path: Path, monkeypatch, malformation: str):
    path = write_steam_appinfo(tmp_path, {100: steam_appinfo_payload("Folder")})
    match malformation:
        case "trailing-bytes":
            with path.open("ab") as output:
                output.write(b"\0" * 4096)
        case "table-too-large":
            monkeypatch.setattr("steamcleaner.clients.steam_appinfo._MAX_KEY_TABLE_BYTES", 8)
        case "too-many-keys":
            monkeypatch.setattr("steamcleaner.clients.steam_appinfo._MAX_KEY_COUNT", 2)

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


@pytest.mark.parametrize("changed_size", [False, True])
def test_wont_read_an_unbounded_or_inconsistent_cache(tmp_path: Path, monkeypatch, changed_size: bool):
    path = write_steam_appinfo(tmp_path, {100: steam_appinfo_payload("Folder")})
    if changed_size:
        full_cache = path.read_bytes()

        class TruncatedRead(BytesIO):
            def read(self, size: int | None = -1, /) -> bytes:
                return full_cache[:-1]

        monkeypatch.setattr(Path, "open", lambda *_args, **_kw: TruncatedRead(full_cache))
    else:
        monkeypatch.setattr("steamcleaner.clients.steam_appinfo._MAX_CACHE_BYTES", 1)

    assert_that(suggest_app_identity(tmp_path, "Folder")).is_none()


def test_uses_the_cache_of_the_detected_steam_installation(tmp_path: Path):
    platform = FakePlatformAdapter(install_path=tmp_path, home_dir=tmp_path)
    client = SteamClient(platform, ExclusionRegistry())
    folder = tmp_path / "library" / "steamapps" / "common" / "Folder"
    assert_that(client.suggest_game(folder)).is_none()

    write_steam_appinfo(tmp_path / "appcache", {123: steam_appinfo_payload(folder.name)})

    assert_that(client.suggest_game(folder)).is_equal_to(SteamAppIdentity(app_id=123, name="Example game"))


def test_leaves_manual_entry_available_without_steam(tmp_path: Path):
    client = SteamClient(FakePlatformAdapter(home_dir=tmp_path), ExclusionRegistry())

    assert_that(client.suggest_game(tmp_path / "Folder")).is_none()
