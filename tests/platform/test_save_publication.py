import errno
import os
import sys
from importlib import import_module
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from assertpy import assert_that
from helpers import FakePlatformAdapter

from steamcleaner.platform import create_adapter
from steamcleaner.platform.base import PlatformAdapter
from steamcleaner.utils.fs import locate_entry

if TYPE_CHECKING:
    from pathlib import Path


def test_base_adapter_dispatches_to_posix_publication(tmp_path: Path):
    adapter = FakePlatformAdapter()
    staged = tmp_path / "staged"
    created = PlatformAdapter.create_backup_file(adapter, staged.with_suffix(".created"))
    os.close(created)
    destination = tmp_path / "completed"
    target = locate_entry(tmp_path)
    relative = PurePosixPath("save.dat")
    with (
        patch("steamcleaner.platform.base.posix_recovery.publish_backup") as backup,
        patch("steamcleaner.platform.base.posix_recovery.publish_restored_file") as restore,
        patch("steamcleaner.platform.base.posix_recovery.synchronize_backup") as synchronize,
        patch("steamcleaner.platform.base.posix_recovery.verify_backup_name") as verify_name,
        patch("steamcleaner.platform.base.posix_recovery.quarantine_backup") as quarantine,
        patch("steamcleaner.platform.base.posix_recovery.move_backup") as move,
        patch("steamcleaner.platform.base.posix_recovery.remove_backup") as remove,
    ):
        with staged.open("xb") as output:
            output.write(b"archive")
            descriptor = output.fileno()
            PlatformAdapter.publish_backup(adapter, descriptor, destination, target)
        PlatformAdapter.publish_restored_file(adapter, staged, target, relative)
        PlatformAdapter.synchronize_backup(adapter, destination, target)
        PlatformAdapter.verify_backup_name(adapter, target, target)
        PlatformAdapter.quarantine_backup(adapter, destination, descriptor, target)
        PlatformAdapter.move_backup(adapter, target, target, destination, target, "digest")
        PlatformAdapter.remove_backup(adapter, target, target, "digest")
    backup.assert_called_once_with(descriptor, destination, target)
    restore.assert_called_once_with(staged, target, relative)
    synchronize.assert_called_once_with(destination, target)
    verify_name.assert_called_once_with(target, target)
    quarantine.assert_called_once_with(destination, descriptor, target)
    move.assert_called_once_with(target, target, destination, target, "digest", require_posix_private=False)
    remove.assert_called_once_with(target, target, "digest")


@pytest.mark.parametrize(
    ("acl", "result_errno", "failure"),
    [(None, errno.ENOENT, None), (1, 0, PermissionError), (None, errno.EACCES, OSError)],
)
def test_macos_staging_requires_a_proven_absence_of_extended_acl(
    tmp_path: Path, acl: int | None, result_errno: int, failure: type[OSError] | None
):
    recovery = import_module("steamcleaner.platform.posix_recovery")
    with (
        patch.object(recovery.ctypes, "CDLL") as libc,
        patch.object(recovery.ctypes, "get_errno", return_value=result_errno),
    ):
        library = libc.return_value
        library.acl_get_fd.return_value = acl
        if failure is None:
            recovery._verify_macos_staging_acl(42, tmp_path)
        else:
            with pytest.raises(failure):
                recovery._verify_macos_staging_acl(42, tmp_path)
        library.acl_get_fd.assert_called_once_with(42)
        if acl is not None:
            library.acl_free.assert_called_once_with(acl)
        else:
            library.acl_free.assert_not_called()


def test_unsupported_backup_publication_refuses_before_creating_the_destination(tmp_path: Path):
    store = tmp_path / "store"
    store.mkdir()
    staged = tmp_path / "prepared.zip"
    staged.write_bytes(b"archive")
    destination = store / "backup.zip"
    adapter = FakePlatformAdapter()
    location = locate_entry(store)

    with (
        staged.open("rb") as held,
        patch("steamcleaner.platform.posix_recovery.sys.platform", "darwin"),
        pytest.raises(OSError, match="Safe descriptor-based backup publication is unavailable"),
    ):
        PlatformAdapter.publish_backup(adapter, held.fileno(), destination, location)

    assert_that(destination).does_not_exist()
    assert_that(staged.read_bytes()).is_equal_to(b"archive")


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux descriptor-based publication")
def test_backup_refuses_a_substituted_storage_directory(tmp_path: Path):
    store = tmp_path / "store"
    stage = store / "stage"
    stage.mkdir(parents=True)
    staged = stage / "prepared.zip"
    staged.write_bytes(b"archive")
    moved = tmp_path / "moved"
    native = import_module("steamcleaner.platform.posix_recovery")._check_bindings

    def replace_storage_before_check(bindings):
        store.rename(moved)
        store.mkdir()
        native(bindings)

    with (
        patch("steamcleaner.platform.posix_recovery._check_bindings", side_effect=replace_storage_before_check),
        pytest.raises(OSError, match="Directory moved or was replaced"),
        staged.open("rb") as source,
    ):
        create_adapter().publish_backup(source.fileno(), store / "backup.zip", locate_entry(store))

    assert_that(list(store.iterdir())).is_empty()
    assert_that(moved / "backup.zip").does_not_exist()
    assert_that((moved / "stage" / "prepared.zip").read_bytes()).is_equal_to(b"archive")


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux descriptor-based publication")
def test_posix_backup_retracts_the_new_entry_when_storage_moves_during_publication(tmp_path: Path):
    store = tmp_path / "store"
    stage = store / "stage"
    stage.mkdir(parents=True)
    staged = stage / "prepared.zip"
    staged.write_bytes(b"archive")
    relocated = tmp_path / "moved"
    native = os.link

    def move_store(source, path, **kwargs):
        store.rename(relocated)
        store.mkdir()
        native(source, path, **kwargs)

    with (
        patch("steamcleaner.platform.posix_recovery.os.link", side_effect=move_store),
        pytest.raises(OSError, match="Directory moved or was replaced"),
        staged.open("rb") as source,
    ):
        create_adapter().publish_backup(source.fileno(), store / "backup.zip", locate_entry(store))

    assert_that(list(store.iterdir())).is_empty()
    assert_that(relocated / "backup.zip").does_not_exist()
    assert_that((relocated / "stage" / "prepared.zip").read_bytes()).is_equal_to(b"archive")


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux descriptor-based publication")
def test_posix_backup_leaves_a_different_occupant_of_the_new_name_in_place(tmp_path: Path):
    store = tmp_path / "store"
    stage = store / "stage"
    stage.mkdir(parents=True)
    staged = stage / "prepared.zip"
    staged.write_bytes(b"archive")
    destination = store / "backup.zip"
    native = os.link

    def replace_published(source, path, **kwargs):
        native(source, path, **kwargs)
        destination.rename(store / "ours")
        destination.write_bytes(b"user data")

    with (
        patch("steamcleaner.platform.posix_recovery.os.link", side_effect=replace_published),
        pytest.raises(OSError, match="Backup name changed during publication"),
        staged.open("rb") as source,
    ):
        create_adapter().publish_backup(source.fileno(), destination, locate_entry(store))

    assert_that(destination.read_bytes()).is_equal_to(b"user data")
    assert_that((store / "ours").read_bytes()).is_equal_to(b"archive")


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux descriptor-based publication")
@pytest.mark.parametrize("unlink_source", [False, True])
def test_linux_backup_does_not_publish_a_replacement_at_the_staged_name(tmp_path: Path, unlink_source: bool):
    store = tmp_path / "store"
    store.mkdir()
    staged = tmp_path / "prepared.zip"
    staged.write_bytes(b"original bytes")
    destination = store / "backup.zip"
    adapter = create_adapter()
    location = locate_entry(store)
    link = os.link

    def replace_staged(source, name, **kwargs):
        if unlink_source:
            staged.unlink()
        else:
            staged.rename(staged.with_suffix(".original"))
        staged.write_bytes(b"different bytes")
        link(source, name, **kwargs)

    with staged.open("rb") as held, patch("steamcleaner.platform.posix_recovery.os.link", side_effect=replace_staged):
        if unlink_source:
            with pytest.raises(OSError):
                adapter.publish_backup(held.fileno(), destination, location)
        else:
            adapter.publish_backup(held.fileno(), destination, location)

    assert_that(staged.read_bytes()).is_equal_to(b"different bytes")
    if unlink_source:
        assert_that(destination).does_not_exist()
        retry = tmp_path / "retry.zip"
        retry.write_bytes(b"original bytes")
        with retry.open("rb") as held:
            adapter.publish_backup(held.fileno(), destination, location)
    assert_that(destination.read_bytes()).is_equal_to(b"original bytes")


@pytest.mark.skipif(sys.platform == "win32", reason="Exercises a POSIX quarantine race")
def test_posix_quarantine_returns_an_unrelated_occupant_to_its_name(tmp_path: Path):
    store = tmp_path / "store"
    store.mkdir()
    destination = store / "backup.zip"
    destination.write_bytes(b"ours")
    adapter = create_adapter()
    location = locate_entry(store)
    rename = os.rename

    def replace_before_move(source, target, **kwargs):
        if source == destination.name and target == "file":
            rename(destination, store / "ours")
            destination.write_bytes(b"unrelated")
        rename(source, target, **kwargs)

    with (
        destination.open("rb") as held,
        patch("steamcleaner.platform.posix_recovery.os.rename", side_effect=replace_before_move),
    ):
        adapter.quarantine_backup(destination, held.fileno(), location)
    assert_that(destination.read_bytes()).is_equal_to(b"unrelated")
    assert_that((store / "ours").read_bytes()).is_equal_to(b"ours")


@pytest.mark.skipif(sys.platform == "win32", reason="Exercises the POSIX directory-descriptor backend")
def test_posix_restore_can_publish_without_hard_links(tmp_path: Path):
    adapter = create_adapter()
    game = tmp_path / "Game"
    game.mkdir()
    staged = tmp_path / "staged"
    staged.write_bytes(b"save")
    relative = PurePosixPath("saves/player.dat")
    output = game / relative.as_posix()

    with patch("steamcleaner.platform.posix_recovery.os.link", side_effect=OSError(errno.ENOTSUP, "no hard links")):
        adapter.publish_restored_file(staged, locate_entry(game), relative)
        assert_that(output.read_bytes()).is_equal_to(b"save")
        staged.write_bytes(b"another save")
        with pytest.raises(FileExistsError):
            adapter.publish_restored_file(staged, locate_entry(game), relative)
    assert_that(staged.read_bytes()).is_equal_to(b"another save")
    assert_that(output.read_bytes()).is_equal_to(b"save")


@pytest.mark.skipif(
    sys.platform == "win32", reason="Exercises POSIX replacement while the directory descriptor is open"
)
def test_posix_restore_retracts_publication_if_the_parent_moves_outside_the_game(tmp_path: Path):
    game = tmp_path / "game"
    saves = game / "saves"
    saves.mkdir(parents=True)
    nearby = tmp_path / "not-the-game"
    nearby.mkdir()
    staged = tmp_path / "staged"
    staged.write_bytes(b"save")
    native_link = os.link

    def replace_directory_before_link(source, path, **kwargs):
        saves.rename(nearby / "moved")
        saves.symlink_to(nearby, target_is_directory=True)
        native_link(source, path, **kwargs)

    with (
        patch("steamcleaner.platform.posix_recovery.os.link", side_effect=replace_directory_before_link),
        pytest.raises(OSError, match="Directory moved or was replaced"),
    ):
        create_adapter().publish_restored_file(staged, locate_entry(game), PurePosixPath("saves/progress.sav"))

    assert_that(nearby / "progress.sav").does_not_exist()
    assert_that(list((nearby / "moved").iterdir())).is_empty()
    assert_that(staged.read_bytes()).is_equal_to(b"save")


@pytest.mark.skipif(sys.platform == "win32", reason="Exercises a replaced POSIX restore ancestor")
def test_posix_restore_detects_a_symlink_inserted_above_the_same_game_inode(tmp_path: Path):
    library = tmp_path / "library"
    game = library / "game"
    game.mkdir(parents=True)
    staged = tmp_path / "staged"
    staged.write_bytes(b"save")
    moved = tmp_path / "relocated"
    native = os.link

    def replace_library(source, path, **kwargs):
        library.rename(moved)
        library.symlink_to(moved, target_is_directory=True)
        native(source, path, **kwargs)

    with (
        patch("steamcleaner.platform.posix_recovery.os.link", side_effect=replace_library),
        pytest.raises(OSError, match="Directory moved or was replaced"),
    ):
        create_adapter().publish_restored_file(staged, locate_entry(game), PurePosixPath("progress.sav"))

    assert_that(moved / "game" / "progress.sav").does_not_exist()


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows directory sharing while the name is published")
def test_windows_restore_pins_the_target_directory(tmp_path: Path):
    game = tmp_path / "game"
    saves = game / "saves"
    saves.mkdir(parents=True)
    staged = tmp_path / "staged"
    staged.write_bytes(b"save")
    adapter = create_adapter()
    native = import_module("steamcleaner.platform.windows")._NTDLL.NtSetInformationFile

    def try_renaming_destination(*args):
        with pytest.raises(PermissionError):
            saves.rename(game / "replaced")
        return native(*args)

    with patch("steamcleaner.platform.windows._NTDLL.NtSetInformationFile", side_effect=try_renaming_destination):
        adapter.publish_restored_file(staged, locate_entry(game), PurePosixPath("saves/progress.sav"))

    assert_that((saves / "progress.sav").read_bytes()).is_equal_to(b"save")
    assert_that(game / "replaced").does_not_exist()


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows atomic no-replace publication")
def test_windows_restore_conflict_keeps_the_existing_file_and_the_prepared_payload(tmp_path: Path):
    game = tmp_path / "game"
    game.mkdir()
    staged = tmp_path / "staged"
    staged.write_bytes(b"save")
    existing = game / "progress.sav"
    existing.write_bytes(b"already playing")

    with pytest.raises(FileExistsError):
        create_adapter().publish_restored_file(staged, locate_entry(game), PurePosixPath("progress.sav"))

    assert_that(existing.read_bytes()).is_equal_to(b"already playing")
    assert_that(staged.read_bytes()).is_equal_to(b"save")
