import errno
import os
import stat
import sys
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from assertpy import assert_that
from helpers import FakePlatformAdapter, serialize_vdf, write_app_manifest
from send2trash.exceptions import TrashPermissionError

from steamcleaner.cleaner.engine import CleanEngine
from steamcleaner.cleaner.save_backups import BackupTrashRefusedError, SaveBackupStore
from steamcleaner.clients.steam import SteamClient, SteamGameNotInstalledError
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.platform import posix_recovery
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.utils.fs import locate_entry

if TYPE_CHECKING:
    from pathlib import Path


BACKUP_PUBLICATION = pytest.mark.skipif(sys.platform == "darwin", reason="Requires a native backup publisher")


def _make_game(path: Path) -> Path:
    (path / "saves").mkdir(parents=True)
    (path / "saves" / "one.dat").write_bytes(b"saved game")
    (path / "settings.ini").write_text("settings", encoding="utf-8")
    (path / "resources.bin").write_bytes(b"reinstallable")
    return path


def _approved_game(tmp_path: Path):
    game = _make_game(tmp_path / "Old Game")
    entry = JunkEntry(
        path=game, client_name="Steam", category=JunkCategory.LEFTOVER, size_bytes=32, location=locate_entry(game)
    )
    platform = FakePlatformAdapter(home_dir=tmp_path)
    store = SaveBackupStore.for_user(platform)
    plan = store.review(locate_entry(game)).approve("42", "saves\nsettings.ini")
    return game, entry, store, plan, platform


def _write_fixture_archive(store, plan, platform):
    payload = BytesIO()
    store._write_backup(payload, plan)
    content = payload.getvalue()
    directory = platform.appdata_local() / "steamcleaner" / "save-backups"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{plan.app_id}-{sha256(content).hexdigest()}.zip").write_bytes(content)


@BACKUP_PUBLICATION
def test_backup_is_created_before_cleanup_and_restores_to_reinstalled_game(tmp_path: Path):
    old, entry, store, plan, platform = _approved_game(tmp_path)
    store.backup(plan, plan.review.source)
    assert_that(old).exists()
    engine = CleanEngine(use_trash=False, platform=platform, still_offered=lambda _: True)

    result = engine.clean(ScanResult(entries=[entry]))

    assert_that(result.deleted).is_equal_to(1)
    assert_that(old).does_not_exist()
    (archive,) = store.archives()
    assert_that(archive.app_id).is_equal_to(42)
    assert_that(archive.game).is_equal_to("Old Game")
    with ZipFile(archive.location.resolved_path) as content:
        assert_that(content.namelist()).contains_only("saves/one.dat", "settings.ini")
    library = tmp_path / "SteamReinstalled"
    installed = library / "steamapps" / "common" / "New Game Name"
    installed.mkdir(parents=True)
    write_app_manifest(library, 42, installed.name)
    (installed / "settings.ini").write_text("new settings", encoding="utf-8")
    client = SteamClient(FakePlatformAdapter(install_path=library), ExclusionRegistry())

    restored = store.restore(archive, client.installed_game)

    assert_that(restored.restored).is_equal_to(1)
    assert_that(restored.conflicts).is_equal_to(1)
    assert_that((installed / "saves" / "one.dat").read_bytes()).is_equal_to(b"saved game")
    assert_that((installed / "settings.ini").read_text(encoding="utf-8")).is_equal_to("new settings")
    assert_that(archive.location.resolved_path).exists()
    repeated = store.restore(archive, client.installed_game)
    assert_that((repeated.restored, repeated.conflicts)).is_equal_to((0, 2))


@pytest.mark.parametrize("change", ["added", "edited", "unselected"])
def test_changed_game_contents_invalidate_the_review(tmp_path: Path, change: str):
    game, _, store, plan, _ = _approved_game(tmp_path)
    path = {"added": game / "new.sav", "edited": game / "saves" / "one.dat", "unselected": game / "resources.bin"}
    path[change].write_bytes(b"changed since review")

    with pytest.raises(OSError, match="changed since save review"):
        store.backup(plan, plan.review.source)
    assert_that(game).exists()
    assert_that(store.archives()).is_empty()


@pytest.mark.parametrize("fail_stage", ["write", "finish"])
def test_backup_failure_keeps_game_and_publishes_nothing(tmp_path: Path, fail_stage: str):
    game, _, store, plan, platform = _approved_game(tmp_path)
    if fail_stage == "write":
        failing = patch("steamcleaner.cleaner.save_backups.shutil.copyfileobj", side_effect=OSError("disk full"))
    else:
        failing = patch("steamcleaner.cleaner.save_backups.os.fsync", side_effect=OSError("cannot sync"))
    with failing, pytest.raises(OSError):
        store.backup(plan, plan.review.source)
    assert_that((game / "saves" / "one.dat").read_bytes()).is_equal_to(b"saved game")
    assert_that(store.archives()).is_empty()
    assert_that(list((platform.appdata_local() / "steamcleaner" / "save-backups").iterdir())).is_empty()


def test_cleaning_a_parent_of_the_backup_store_is_refused(tmp_path: Path):
    game = _make_game(tmp_path / "Existing")
    store = SaveBackupStore(game / "backups", FakePlatformAdapter(home_dir=tmp_path))
    entry = JunkEntry(path=game, category=JunkCategory.SHADER_CACHE, client_name="Custom", size_bytes=20)

    stats = CleanEngine(use_trash=False, save_backups=store).clean(ScanResult(entries=[entry]))

    assert_that(stats.errors[0]).contains("Skipped save backup storage")
    assert_that(game).exists()


@pytest.mark.parametrize("app_id", ["", "0", "042", "-1", "appid42", "4294967296"])
def test_app_id_must_be_a_steam_uint32(tmp_path: Path, app_id: str):
    _, _, _, plan, _ = _approved_game(tmp_path)
    with pytest.raises(ValueError, match="valid Steam AppID"):
        plan.review.approve(app_id, "saves")


@pytest.mark.parametrize("text", ["", "..\\escape", "/absolute", "d:drive", "saves//one.dat", "NUL.txt", "missing"])
def test_save_list_requires_valid_existing_relative_paths(tmp_path: Path, text: str):
    _, _, _, plan, _ = _approved_game(tmp_path)
    with pytest.raises(ValueError):
        plan.review.approve("42", text)


def test_review_suggests_save_and_settings_paths_and_allows_copying_everything(tmp_path: Path):
    game, _, store, plan, _ = _approved_game(tmp_path)
    (game / "player.sav").write_text("game", encoding="utf-8")
    (game / "saves" / "config").mkdir()
    (game / "saves" / "config" / "custom").touch()
    (game / "save.dat").touch()
    review = store.review(plan.review.source)

    assert_that(review.suggestions()).is_equal_to(("player.sav", "save.dat", "saves", "settings.ini"))
    assert_that(review.approve(" 42 ", ".").files).is_equal_to(review.files)
    assert_that(review.approve("42", "saves\\one.dat\nsaves/one.dat\n").files).is_length(1)


@pytest.mark.parametrize("wrong", ["missing", "malformed", "repeated", "directory", "alias", "multiple", "file"])
def test_steam_restoration_requires_a_unique_verified_install(tmp_path: Path, wrong: str):
    library = tmp_path / "Steam"
    (library / "steamapps").mkdir(parents=True)
    manifest = library / "steamapps" / "appmanifest_42.acf"
    if wrong == "malformed":
        manifest.write_text('"AppState" { "appid" "99" "installdir" "Game" }', encoding="utf-8")
    elif wrong == "repeated":
        manifest.write_text('"AppState" { "appid" "42" "installdir" "Game" "installdir" "Game" }', encoding="utf-8")
    elif wrong == "directory":
        write_app_manifest(library, 42, "Missing")
    elif wrong == "alias":
        manifest.write_text("not a manifest", encoding="utf-8")
    elif wrong == "file":
        game = library / "steamapps" / "common" / "Game"
        game.parent.mkdir()
        game.touch()
        write_app_manifest(library, 42, "Game")
    elif wrong == "multiple":
        second_library = tmp_path / "Other Steam library"
        for install_library in (library, second_library):
            (install_library / "steamapps" / "common" / "Game").mkdir(parents=True)
            write_app_manifest(install_library, 42, "Game")
        (library / "steamapps" / "libraryfolders.vdf").write_text(
            serialize_vdf({"libraryfolders": {"1": {"path": str(second_library)}}}), encoding="utf-8"
        )
    client = SteamClient(FakePlatformAdapter(install_path=library), ExclusionRegistry())

    with pytest.raises(OSError, match="AppID 42") as error:
        client.installed_game(42)

    assert_that(isinstance(error.value, SteamGameNotInstalledError)).is_equal_to(wrong in {"missing", "directory"})


@pytest.mark.parametrize(
    "names", [[], ["../escape"], ["A.sav", "a.sav"], ["good.sav", "COM9.txt"], ["a", "a/file"], ["F/a", "f/b"]]
)
def test_invalid_archive_never_writes_to_the_game(tmp_path: Path, names: list[str]):
    _, _, store, plan, platform = _approved_game(tmp_path)
    directory = platform.appdata_local() / "steamcleaner" / "save-backups"
    directory.mkdir(parents=True)
    archive = directory / "test.zip"
    with ZipFile(archive, "w") as output:
        for name in names:
            output.writestr(name, b"file")
    archive.rename(directory / f"42-{sha256(archive.read_bytes()).hexdigest()}.zip")
    target = tmp_path / "Reinstalled"
    target.mkdir()

    with pytest.raises(ValueError):
        store.restore(store.archives()[0], lambda _: locate_entry(target))

    assert_that(list(target.iterdir())).is_empty()
    assert_that(tmp_path / "escape").does_not_exist()
    assert_that(plan.review.source.resolved_path).exists()


def test_backup_changed_after_listing_is_not_restored(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (archive,) = store.archives()
    archive.location.resolved_path.write_bytes(b"not the archive")
    installed = tmp_path / "Reinstalled"
    installed.mkdir()

    with pytest.raises(OSError, match="changed since"):
        store.restore(archive, lambda _: locate_entry(installed))

    assert_that(list(installed.iterdir())).is_empty()


def test_installation_change_during_restore_leaves_it_unmodified(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    installed = tmp_path / "Reinstalled"
    installed.mkdir()
    other = tmp_path / "Other Install"
    other.mkdir()
    installations = iter((locate_entry(installed), locate_entry(other)))

    with pytest.raises(OSError, match="changed during restore"):
        store.restore(store.archives()[0], lambda _: next(installations))

    assert_that(list(installed.iterdir())).is_empty()
    assert_that(list(other.iterdir())).is_empty()


@pytest.mark.parametrize("same_path", [False, True], ids=["moved", "replaced"])
def test_restore_stops_before_writing_if_the_confirmed_installation_changed(tmp_path: Path, same_path: bool):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    library = tmp_path / "Steam"
    common = library / "steamapps" / "common"
    shown = common / "Shown"
    shown.mkdir(parents=True)
    write_app_manifest(library, 42, shown.name)
    client = SteamClient(FakePlatformAdapter(install_path=library), ExclusionRegistry())
    confirmed = client.installed_game(42)
    if same_path:
        previous, replacement = common / "Previous", shown
        shown.rename(previous)
        replacement.mkdir()
    else:
        previous, replacement = shown, common / "Replacement"
        replacement.mkdir()
        write_app_manifest(library, 42, replacement.name)

    with pytest.raises(OSError, match="since you confirmed"):
        store.restore(store.archives()[0], client.installed_game, confirmed_target=confirmed)

    assert_that(list(previous.iterdir())).is_empty()
    assert_that(list(replacement.iterdir())).is_empty()


def test_archives_skip_unpublished_or_corrupt_files(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    directory = platform.appdata_local() / "steamcleaner" / "save-backups"
    (directory / "staged").mkdir()
    (directory / f"4294967296-{'a' * 64}.zip").touch()
    (directory / f"42-{'b' * 64}.zip").mkdir()
    (directory / f"42-{sha256(b'').hexdigest()}.zip").touch()
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("é.sav", b"save data")
    malformed = payload.getvalue().replace(b"\xc3\xa9.sav", b"\xff\xa9.sav")
    (directory / f"42-{sha256(malformed).hexdigest()}.zip").write_bytes(malformed)

    assert_that(store.archives()).is_length(1)


def test_review_rejects_unsupported_nodes_and_invalid_plans(tmp_path: Path):
    game, _, store, plan, _ = _approved_game(tmp_path)
    directory = locate_entry(game)
    unsupported = [(game / "pipe", SimpleNamespace(st_mode=0))]
    with (
        patch("steamcleaner.cleaner.save_backups.walk_verified_tree", return_value=iter(unsupported)),
        pytest.raises(OSError, match="Unsupported file"),
    ):
        store.review(directory)

    invalid_plan = replace(plan, files=())
    with pytest.raises(OSError, match="Invalid save backup plan"):
        store.verify(invalid_plan, directory)
    duplicate = replace(plan, files=(plan.files[0], plan.files[0]))
    with pytest.raises(ValueError, match="Duplicate archive path"):
        store.backup(duplicate, directory)
    assert_that(store.archives()).is_empty()


def test_review_rejects_non_directories_empty_folders_mounts_and_backup_storage(tmp_path: Path):
    game, _, store, plan, platform = _approved_game(tmp_path)
    empty = tmp_path / "Empty"
    empty.mkdir()

    with pytest.raises(OSError, match="Directory changed"):
        store.review(plan.files[0])
    with pytest.raises(OSError, match="No files"):
        store.review(locate_entry(empty))
    with (
        patch.object(platform, "mount_points", return_value={game / "saves"}),
        pytest.raises(OSError, match="Directory contains a mount"),
    ):
        store.review(plan.review.source)
    nested_store = SaveBackupStore(game / "backups", platform)
    with pytest.raises(OSError, match="overlaps the save backup store"):
        nested_store.review(plan.review.source)


@BACKUP_PUBLICATION
def test_only_files_selected_for_backup_need_portable_zip_names(tmp_path: Path):
    game, _, store, plan, _ = _approved_game(tmp_path)
    unsafe_name = "notes:old.txt"
    if sys.platform != "win32":
        (game / unsafe_name).touch()
        review = store.review(plan.review.source)
    else:
        unsafe = replace(plan.files[0], resolved_path=game / unsafe_name)
        review = replace(plan.review, files=(*plan.review.files, unsafe))
    assert_that(review.suggestions()).is_equal_to(("saves", "settings.ini"))
    with pytest.raises(ValueError, match="Unsafe relative path"):
        review.approve("42", ".")
    selective = review.approve("42", "settings.ini")
    assert_that(selective.files).is_length(1)
    with patch.object(store, "review", return_value=review):
        store.backup(selective, review.source)
    with ZipFile(store.archives()[0].location.resolved_path) as archive:
        assert_that(archive.namelist()).is_equal_to(["settings.ini"])


def test_backup_store_identity_is_checked_again_before_publication(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    directory = platform.appdata_local() / "steamcleaner" / "save-backups"
    inspections = 0

    def change_directory(path: Path, trusted_root=None, *, observed=None):
        nonlocal inspections
        location = locate_entry(path, trusted_root, observed=observed)
        if path == directory:
            inspections += 1
            if inspections == 2:
                return replace(location, inode=location.inode + 1)
        return location

    with (
        patch("steamcleaner.cleaner.save_backups.locate_entry", side_effect=change_directory),
        pytest.raises(OSError, match="Save backup directory changed"),
    ):
        store.backup(plan, plan.review.source)
    assert_that(store.archives()).is_empty()


@BACKUP_PUBLICATION
def test_retry_reuses_the_existing_complete_backup(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    assert_that(store.backup(plan, plan.review.source)).is_true()
    (backup,) = store.archives()
    original = backup.location.resolved_path.read_bytes()
    assert_that(backup.location.resolved_path.name).is_equal_to(f"42-{sha256(original).hexdigest()}.zip")
    with patch.object(SaveBackupStore, "_write_backup", side_effect=AssertionError("repacked unchanged files")):
        assert_that(store.backup(plan, plan.review.source)).is_false()

    assert_that(store.archives()).is_equal_to([backup])
    assert_that(backup.location.resolved_path.read_bytes()).is_equal_to(original)
    with patch.object(SaveBackupStore, "_unchanged_backup", return_value=None):
        assert_that(store.backup(plan, plan.review.source)).is_false()
    directory = backup.location.resolved_path.parent
    (directory / "42-not-a-digest.zip").touch()
    (directory / f"42-{'c' * 64}.zip").mkdir()
    backup.location.resolved_path.write_bytes(b"user replacement")
    with pytest.raises(OSError, match="A different file occupies"):
        store.backup(plan, plan.review.source)
    assert_that(backup.location.resolved_path.read_bytes()).is_equal_to(b"user replacement")


@BACKUP_PUBLICATION
@pytest.mark.parametrize("replacement", [b"changed!", b"buckeroo"], ids=["different-crc", "same-crc"])
def test_backup_detects_changes_with_the_same_file_size(tmp_path: Path, replacement: bytes):
    game, _, store, _, _ = _approved_game(tmp_path)
    save = game / "saves" / "one.dat"
    save.write_bytes(b"plumless")
    first = store.review(locate_entry(game)).approve("42", "saves")
    assert_that(store.backup(first, first.review.source)).is_true()

    save.write_bytes(replacement)
    second = store.review(locate_entry(game)).approve("42", "saves")

    assert_that(store.backup(second, second.review.source)).is_true()
    save.write_bytes(b"nextsave")
    third = store.review(locate_entry(game)).approve("42", "saves")
    assert_that(store.backup(third, third.review.source)).is_true()
    assert_that(store.archives()).is_length(3)


@BACKUP_PUBLICATION
def test_backup_distinguishes_the_approved_file_set(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    assert_that(store.backup(plan, plan.review.source)).is_true()
    selective = plan.review.approve("42", "saves")

    assert_that(store.backup(selective, selective.review.source)).is_true()
    assert_that(store.archives()).is_length(2)


@BACKUP_PUBLICATION
def test_backup_falls_back_to_publication_when_archive_members_cannot_be_read(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    assert_that(store.backup(plan, plan.review.source)).is_true()
    real_open = ZipFile.open

    def bad_member(archive, name, mode="r", **kwargs):
        if mode == "r":
            raise OSError("Cannot read the archive member")
        return real_open(archive, name, mode, **kwargs)

    with patch.object(ZipFile, "open", autospec=True, side_effect=bad_member):
        assert_that(store.backup(plan, plan.review.source)).is_false()
    assert_that(store.archives()).is_length(1)


@BACKUP_PUBLICATION
def test_backup_skips_a_zip_with_an_unsupported_format_version(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    store.backup(plan, plan.review.source)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    payload = path.read_bytes()
    version = payload.index(b"PK\x01\x02") + 6
    unsupported = payload[:version] + b"\x63" + payload[version + 1 :]
    unsupported_path = path.with_name(f"42-{sha256(unsupported).hexdigest()}.zip")
    unsupported_path.write_bytes(unsupported)
    path.rename(tmp_path / "original.zip")

    assert_that(store.backup(plan, plan.review.source)).is_true()
    assert_that(store.archives()).is_length(1)
    assert_that(unsupported_path.read_bytes()).is_equal_to(unsupported)


@pytest.mark.parametrize("occupy_alias", [False, True])
def test_remove_archive_moves_the_selected_zip_to_trash(tmp_path: Path, occupy_alias: bool):
    game, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    trashed = tmp_path / "recycled.zip"

    def take_to_trash(source):
        assert source != path
        path.write_bytes(b"unrelated replacement")
        source.rename(trashed)
        if occupy_alias:
            source.write_bytes(b"another replacement")
        return True

    store.remove_archive(backup, dry_run=True)
    assert_that(path).exists()
    with patch.object(platform, "send_to_trash", side_effect=take_to_trash) as trash:
        store.remove_archive(backup)
    staged = trash.call_args.args[0]

    assert_that(store.archives()).is_empty()
    assert_that(trashed.read_bytes()).is_equal_to(original)
    assert_that(path.read_bytes()).is_equal_to(b"unrelated replacement")
    if occupy_alias:
        assert_that(staged.read_bytes()).is_equal_to(b"another replacement")
        staged.unlink()
    trashed.rename(staged)
    (restored,) = store.archives()
    assert_that(restored.location.resolved_path).is_equal_to(staged)
    assert_that(restored.short_id).contains("/")
    assert_that(staged.parent).is_not_equal_to(path.parent)
    store.remove_archive(restored, permanent=True, dry_run=True)
    target = tmp_path / "Reinstalled"
    target.mkdir()
    assert_that(store.restore(restored, lambda _: locate_entry(target)).restored).is_equal_to(2)
    assert_that((game / "saves" / "one.dat").read_bytes()).is_equal_to(b"saved game")


def test_refused_trash_keeps_the_archive_until_permanent_removal(tmp_path: Path):
    game, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    platform.lose_trash_under(path.parent)

    with pytest.raises(TrashRefusedError):
        store.remove_archive(backup, dry_run=True)
    with pytest.raises(BackupTrashRefusedError) as refused:
        store.remove_archive(backup)
    recovered = refused.value.backup
    retained = recovered.location.resolved_path
    assert_that(retained.read_bytes()).is_equal_to(original)
    assert_that(store.archives()).is_equal_to([recovered])
    store.remove_archive(recovered, permanent=True, dry_run=True)
    assert_that(retained).exists()
    store.remove_archive(recovered, permanent=True)

    assert_that(retained).does_not_exist()
    assert_that((game / "saves" / "one.dat").read_bytes()).is_equal_to(b"saved game")


@pytest.mark.parametrize(
    ("kept", "error", "expected", "message"),
    [
        (True, None, OSError, "still present"),
        (False, None, OSError, "did not confirm"),
        (False, TrashPermissionError("no trash"), TrashRefusedError, "would not keep"),
    ],
)
def test_trash_removal_failure_leaves_the_archive(
    tmp_path: Path, kept: bool, error: OSError | None, expected: type[OSError], message: str
):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()

    with (
        patch.object(platform, "send_to_trash", return_value=kept, side_effect=error),
        pytest.raises(expected, match=message),
    ):
        store.remove_archive(backup)

    (restored,) = store.archives()
    retained = restored.location.resolved_path
    assert_that(retained.read_bytes()).is_equal_to(original)
    if expected is OSError:
        assert_that(retained).is_equal_to(path)


def test_removal_refuses_an_archive_outside_its_store_or_with_the_wrong_digest(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    with pytest.raises(OSError, match="Invalid save backup"):
        store.remove_archive(replace(backup, app_id=backup.app_id + 1), permanent=True, dry_run=True)
    outside = tmp_path / path.name
    outside.write_bytes(path.read_bytes())
    with pytest.raises(OSError, match="Invalid save backup"):
        store.remove_archive(replace(backup, location=locate_entry(outside)), permanent=True)
    path.write_bytes(b"not the verified backup")

    changed = replace(backup, location=locate_entry(path))
    with pytest.raises(OSError, match="changed since it was listed"):
        store.remove_archive(changed, permanent=True, dry_run=True)
    with pytest.raises(OSError, match="changed since it was listed"):
        store.remove_archive(changed, permanent=True)

    assert_that(outside).exists()
    assert_that(path.read_bytes()).is_equal_to(b"not the verified backup")


def test_failed_trash_preserves_the_backup_when_another_file_takes_the_original_name(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()

    def refuse(_staged):
        path.write_bytes(b"new occupant")
        raise OSError("Trash operation failed")

    with patch.object(platform, "send_to_trash", side_effect=refuse), pytest.raises(OSError, match="Could not return"):
        store.remove_archive(backup)

    (retained,) = store.archives()
    assert_that(retained.location.resolved_path.read_bytes()).is_equal_to(original)
    assert_that(path.read_bytes()).is_equal_to(b"new occupant")


def test_fallback_keeps_the_selected_backup_separate_from_a_copy_at_the_original_name(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    replacements = []

    def refuse(_staged):
        path.write_bytes(original)
        replacements.append(locate_entry(path))
        raise TrashRefusedError("No space in trash")

    with (
        patch.object(platform, "send_to_trash", side_effect=refuse),
        pytest.raises(BackupTrashRefusedError) as failure,
    ):
        store.remove_archive(backup)

    retained = failure.value.backup
    (replacement,) = replacements
    assert_that(retained.location.inode).is_equal_to(backup.location.inode)
    assert_that(retained.location.resolved_path).is_not_equal_to(path)
    assert_that([item.location for item in store.archives()]).contains_only(retained.location, replacement)
    store.remove_archive(retained, permanent=True, dry_run=True)
    store.remove_archive(retained, permanent=True)
    assert_that(path.read_bytes()).is_equal_to(original)
    assert_that(locate_entry(path)).is_equal_to(replacement)
    assert_that(retained.location.resolved_path).does_not_exist()


def test_trash_refusal_does_not_offer_removal_of_a_changed_staged_file(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    changed = []

    def modify_and_refuse(staged):
        staged.write_bytes(b"changed backup")
        changed.append(staged)
        raise TrashRefusedError("Trash refused")

    with (
        patch.object(platform, "send_to_trash", side_effect=modify_and_refuse),
        pytest.raises(OSError, match="changed during removal") as failure,
    ):
        store.remove_archive(backup)

    assert_that(isinstance(failure.value, BackupTrashRefusedError)).is_false()
    (path,) = changed
    assert_that(path.read_bytes()).is_equal_to(b"changed backup")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX staging permissions")
def test_trash_removal_refuses_a_shared_posix_staging_directory(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    staging = path.parent / ".steamcleaner-trash"
    staging.mkdir()
    staging.chmod(0o777)

    with (
        patch.object(platform, "send_to_trash") as trash,
        pytest.raises(PermissionError, match="must be private"),
    ):
        store.remove_archive(backup)

    trash.assert_not_called()
    assert_that(path.read_bytes()).is_equal_to(original)


def test_trash_failure_after_moving_the_archive_does_not_offer_permanent_removal(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    trashed = tmp_path / "recycled.zip"

    def move_then_fail(staged):
        staged.rename(trashed)
        raise OSError("Trash failed after moving the file")

    with (
        patch.object(platform, "send_to_trash", side_effect=move_then_fail),
        pytest.raises(OSError, match="after moving"),
    ):
        store.remove_archive(backup)

    assert_that(trashed).exists()


@pytest.mark.parametrize("replace_before_trash", [False, True])
def test_trash_removal_never_moves_a_replacement_at_the_staged_name(tmp_path: Path, replace_before_trash: bool):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    preserved = tmp_path / "outside.zip"
    original = backup.location.resolved_path.read_bytes()
    move = platform.move_backup
    staged_paths = []

    def swap(staged):
        staged.rename(preserved)
        staged.write_bytes(b"replacement")

    def stage(location, directory, destination, target, digest, *, require_posix_private=False):
        move(location, directory, destination, target, digest, require_posix_private=require_posix_private)
        staged_paths.append(destination)
        if replace_before_trash:
            swap(destination)

    def refuse(staged):
        swap(staged)
        raise TrashRefusedError("Trash refused")

    with (
        patch.object(platform, "move_backup", side_effect=stage),
        patch.object(platform, "send_to_trash", side_effect=refuse) as trash,
        pytest.raises(OSError, match="changed during removal"),
    ):
        store.remove_archive(backup)

    assert_that(trash.call_count).is_equal_to(0 if replace_before_trash else 1)
    assert_that(preserved.read_bytes()).is_equal_to(original)
    (replacement,) = staged_paths
    assert_that(replacement.read_bytes()).is_equal_to(b"replacement")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows an already open writer during the private claim")
def test_permanent_removal_rechecks_contents_in_the_posix_claim(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    previous = path.stat()
    claim = posix_recovery._retract_publication

    store.remove_archive(backup, permanent=True, dry_run=True)
    with path.open("r+b", buffering=0) as writer:

        def modify_claim(*args, **kwargs):
            holding = claim(*args, **kwargs)
            writer.write(b"X")
            os.utime(writer.fileno(), ns=(previous.st_atime_ns, previous.st_mtime_ns))
            return holding

        with (
            patch.object(posix_recovery, "_retract_publication", side_effect=modify_claim),
            pytest.raises(OSError, match="changed since it was listed"),
        ):
            store.remove_archive(backup, permanent=True)

    assert_that(path.read_bytes()).is_equal_to(b"X" + original[1:])


@pytest.mark.skipif(sys.platform == "win32", reason="Exercises a POSIX directory descriptor failure")
def test_backup_is_returned_when_reopening_the_posix_claim_fails(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    original = path.read_bytes()
    open_directory = posix_recovery._open_directory
    opened = False

    def fail_reopening(directory, parent=None):
        nonlocal opened
        if isinstance(directory, str) and directory.startswith(".steamcleaner-recovery-"):
            if opened:
                raise OSError(errno.EMFILE, "Too many open files")
            opened = True
        return open_directory(directory, parent)

    store.remove_archive(backup, permanent=True, dry_run=True)
    with (
        patch.object(posix_recovery, "_open_directory", side_effect=fail_reopening),
        pytest.raises(OSError, match="Too many open files"),
    ):
        store.remove_archive(backup, permanent=True)

    assert_that(path.read_bytes()).is_equal_to(original)


def test_permanent_removal_keeps_a_replacement_created_after_verification(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    (backup,) = store.archives()
    path = backup.location.resolved_path
    saved = path.with_suffix(".original")
    original = path.read_bytes()
    verify_name = platform.verify_backup_name

    def replace_after_verification(location, directory):
        verify_name(location, directory)
        path.rename(saved)
        path.write_bytes(b"replacement")

    with (
        patch.object(platform, "verify_backup_name", side_effect=replace_after_verification),
        pytest.raises(OSError, match="changed"),
    ):
        store.remove_archive(backup, permanent=True)

    assert_that(path.read_bytes()).is_equal_to(b"replacement")
    assert_that(saved.read_bytes()).is_equal_to(original)


def test_archive_digest_is_taken_from_the_writer_even_if_the_staged_name_is_replaced(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    create = platform.create_backup_file
    descriptors = []

    def track_writer(path):
        descriptor = create(path)
        descriptors.append(descriptor)
        return descriptor

    def replace_before_lookup(path, *args, **kwargs):
        if path.name == "backup.zip":
            if sys.platform == "win32":
                current = locate_entry(path, *args, **kwargs)
                return replace(current, inode=current.inode + 1)
            written = os.fstat(descriptors[0])
            path.unlink()
            with ZipFile(path, "w") as replacement:
                replacement.writestr("other.sav", b"other")
            assert_that(os.fstat(descriptors[0]).st_nlink).is_equal_to(0)
            assert_that(locate_entry(path).inode).is_not_equal_to(written.st_ino)
        return locate_entry(path, *args, **kwargs)

    with (
        patch.object(platform, "create_backup_file", side_effect=track_writer),
        patch("steamcleaner.cleaner.save_backups.locate_entry", side_effect=replace_before_lookup),
        pytest.raises(OSError, match="Staged backup changed since it was written"),
    ):
        store.backup(plan, plan.review.source)

    assert_that(store.archives()).is_empty()


@BACKUP_PUBLICATION
def test_replacing_the_published_name_after_observation_fails_without_moving_the_replacement(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    replacements = []

    def replace_after_stat(path, *args, **kwargs):
        observed = locate_entry(path, *args, **kwargs)
        if path.suffix == ".zip" and path.name.startswith("42-") and not replacements:
            path.rename(path.with_suffix(".original"))
            path.write_bytes(b"unrelated file")
            replacements.append(path)
        return observed

    with (
        patch("steamcleaner.cleaner.save_backups.locate_entry", side_effect=replace_after_stat),
        pytest.raises(OSError, match="Published backup changed during verification"),
    ):
        store.backup(plan, plan.review.source)

    assert_that(replacements[0].read_bytes()).is_equal_to(b"unrelated file")
    assert_that(store.archives()).is_empty()


@pytest.mark.parametrize("different_occupant", [False, True])
@BACKUP_PUBLICATION
def test_changed_published_archive_cannot_be_reported_as_the_saved_copy(tmp_path: Path, different_occupant: bool):
    _, _, store, plan, platform = _approved_game(tmp_path)
    publish = platform.publish_backup
    replacement = BytesIO()
    with ZipFile(replacement, "w") as changed:
        changed.writestr("different.sav", b"other")

    descriptors = []

    def change_published(descriptor, destination, directory):
        publish(descriptor, destination, directory)
        if different_occupant:
            destination.rename(destination.with_suffix(".original"))
            destination.write_bytes(replacement.getvalue())
        else:
            descriptors.append(descriptor)

    def change_after_observation(path, *args, **kwargs):
        observed = locate_entry(path, *args, **kwargs)
        if descriptors and path.name.startswith("42-") and path.suffix == ".zip":
            descriptor = descriptors.pop()
            os.lseek(descriptor, 0, os.SEEK_END)
            os.write(descriptor, b"corrupted after observing the name")
        return observed

    expected = (
        "Published backup changed during verification" if different_occupant else "does not match its recorded SHA-256"
    )
    with (
        patch.object(platform, "publish_backup", side_effect=change_published),
        patch("steamcleaner.cleaner.save_backups.locate_entry", side_effect=change_after_observation),
        pytest.raises(OSError, match=expected),
    ):
        store.backup(plan, plan.review.source)

    assert_that(store.archives()).is_empty()
    if different_occupant:
        with pytest.raises(OSError, match="A different file occupies"):
            store.backup(plan, plan.review.source)
    else:
        store.backup(plan, plan.review.source)
        assert_that(store.archives()).is_length(1)


@BACKUP_PUBLICATION
def test_quarantine_preserves_a_replacement_after_the_owned_file_is_corrupted(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    publish = platform.publish_backup
    descriptors = []
    occupants = []

    def capture_descriptor(descriptor, destination, directory):
        publish(descriptor, destination, directory)
        descriptors.append(descriptor)

    def corrupt_and_replace_after_observation(path, *args, **kwargs):
        observed = locate_entry(path, *args, **kwargs)
        if descriptors and path.name.startswith("42-") and path.suffix == ".zip":
            descriptor = descriptors.pop()
            os.lseek(descriptor, 0, os.SEEK_END)
            os.write(descriptor, b"corrupted")
            path.rename(path.with_suffix(".original"))
            path.write_bytes(b"unrelated file")
            occupants.append(locate_entry(path))
        return observed

    with (
        patch.object(platform, "publish_backup", side_effect=capture_descriptor),
        patch("steamcleaner.cleaner.save_backups.locate_entry", side_effect=corrupt_and_replace_after_observation),
        pytest.raises(OSError, match="does not match its recorded SHA-256"),
    ):
        store.backup(plan, plan.review.source)

    (occupant,) = occupants
    assert_that(locate_entry(occupant.resolved_path)).is_equal_to(occupant)
    assert_that(occupant.resolved_path.read_bytes()).is_equal_to(b"unrelated file")


@pytest.mark.skipif(sys.platform == "win32", reason="Directory fsync is part of the POSIX publication backend")
@BACKUP_PUBLICATION
def test_post_publication_directory_sync_failure_reports_the_archive_and_can_be_retried(tmp_path: Path):
    _, _, store, plan, _ = _approved_game(tmp_path)
    fsync = os.fsync

    def fail_on_directory(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("temporary directory flush failure")
        fsync(descriptor)

    with (
        patch("steamcleaner.platform.posix_recovery.os.fsync", side_effect=fail_on_directory),
        pytest.raises(OSError, match="Archive was published"),
    ):
        store.backup(plan, plan.review.source)
    (published,) = store.archives()

    store.backup(plan, plan.review.source)

    assert_that(store.archives()).is_equal_to([published])


def test_restore_continues_when_a_file_already_occupies_a_parent_directory(tmp_path: Path):
    game, _, store, initial, platform = _approved_game(tmp_path)
    (game / "z.sav").write_text("last", encoding="utf-8")
    review = store.review(initial.review.source)
    _write_fixture_archive(store, review.approve("42", "saves\nsettings.ini\nz.sav"), platform)
    target = tmp_path / "Reinstalled"
    target.mkdir()
    (target / "saves").write_bytes(b"keep")

    result = store.restore(store.archives()[0], lambda _: locate_entry(target))

    assert_that((result.restored, result.conflicts)).is_equal_to((2, 1))
    assert_that((target / "saves").read_bytes()).is_equal_to(b"keep")
    assert_that((target / "z.sav").read_text(encoding="utf-8")).is_equal_to("last")


def test_restore_error_after_success_reports_how_many_files_were_restored(tmp_path: Path):
    _, _, store, plan, platform = _approved_game(tmp_path)
    _write_fixture_archive(store, plan, platform)
    target = tmp_path / "Reinstalled"
    target.mkdir()
    publish = platform.publish_restored_file

    def fail_second(staged, root, relative):
        if relative.name == "settings.ini":
            raise PermissionError("simulated permission error")
        publish(staged, root, relative)

    with (
        patch.object(platform, "publish_restored_file", side_effect=fail_second),
        pytest.raises(OSError, match="Restored 1 files"),
    ):
        store.restore(store.archives()[0], lambda _: locate_entry(target))
    assert_that((target / "saves" / "one.dat").read_bytes()).is_equal_to(b"saved game")
    assert_that(target / "settings.ini").does_not_exist()
