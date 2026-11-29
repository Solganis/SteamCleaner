import os
from dataclasses import replace
from hashlib import file_digest
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from assertpy import assert_that
from helpers import FakePlatformAdapter

from steamcleaner.cleaner.engine import CleanEngine
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.platform import create_adapter
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.utils.fs import locate_entry, size_entry

if TYPE_CHECKING:
    from pathlib import Path


def _scan_snapshot(path: Path, *, stale_ctime: bool = False, stale_mtime: bool = False) -> JunkEntry:
    location = locate_entry(path)
    assert location.file_state is not None
    size, changed, updated = location.file_state
    observed = replace(location, file_state=(size, changed - stale_ctime, updated - stale_mtime))
    return JunkEntry(path=path, category=JunkCategory.CRASH_DUMP, client_name="Test", size_bytes=0, location=observed)


def _after_first_removal(first: Path, second: Path):
    def locate(path: Path, trusted_root=None, *, observed=None):
        location = locate_entry(path, trusted_root, observed=observed)
        if path == second and not first.exists():
            assert location.file_state is not None
            size, changed, modified = location.file_state
            return replace(location, file_state=(size, changed + 1, modified))
        return location

    return locate


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("permanent", ["neither", "first", "second", "both"])
def test_hard_links_are_counted_once_in_the_right_cleanup_total(tmp_path: Path, dry_run: bool, permanent: str):
    first = tmp_path / "first.dmp"
    second = tmp_path / "second.dmp"
    first.write_bytes(b"x" * 4096)
    os.link(first, second)
    trash = tmp_path / "trash"
    trash.mkdir()
    platform = FakePlatformAdapter(home_dir=tmp_path)
    for_good = {path for name, path in (("first", first), ("second", second)) if permanent in {name, "both"}}
    for path in for_good:
        platform.lose_trash_under(path)

    def move_to_trash(path: Path) -> bool:
        if path in for_good:
            raise TrashRefusedError("not kept")
        path.rename(trash / path.name)
        return True

    entries = [_scan_snapshot(first), _scan_snapshot(second)]
    engine = CleanEngine(platform=platform, dry_run=dry_run, delete_for_good=for_good)
    locate = _after_first_removal(first, second)

    with (
        patch.object(platform, "send_to_trash", side_effect=move_to_trash),
        patch("steamcleaner.cleaner.engine.locate_entry", side_effect=locate),
        patch("steamcleaner.utils.fs.locate_entry", side_effect=locate),
    ):
        stats = engine.clean(ScanResult(entries=entries))

    assert_that(stats.bytes_freed).is_equal_to(4096 if permanent == "both" else 0)
    assert_that(stats.bytes_trashed).is_equal_to(0 if permanent == "both" else 4096)
    assert_that(stats.trashed).is_equal_to(2 - len(for_good))
    assert_that(first.is_file()).is_equal_to(dry_run)
    assert_that(second.is_file()).is_equal_to(dry_run)


def test_a_hard_link_outside_the_cleaned_selection_keeps_its_allocated_bytes(tmp_path: Path):
    first = tmp_path / "first.dmp"
    first.write_bytes(b"x" * 4096)
    second = tmp_path / "second.dmp"
    os.link(first, second)
    entry = JunkEntry(path=first, category=JunkCategory.CRASH_DUMP, client_name="Test", size_bytes=0)
    engine = CleanEngine(platform=FakePlatformAdapter(), use_trash=False)

    stats = engine.clean(ScanResult(entries=[entry]))

    assert_that(stats.deleted).is_equal_to(1)
    assert_that(stats.bytes_freed).is_equal_to(0)
    assert_that(second.read_bytes()).is_equal_to(b"x" * 4096)


@pytest.mark.parametrize("change", ["unattributed", "mtime", "unmeasurable", "content", "prior-ctime", "digest-denied"])
def test_related_cleanup_never_accepts_an_unverified_file_change(tmp_path: Path, change: str):
    first = tmp_path / "first.dmp"
    second = tmp_path / "second.dmp"
    first.write_bytes(b"x" * 4096)
    os.link(first, second)
    platform = FakePlatformAdapter(home_dir=tmp_path)
    measure = platform.file_allocation

    def allocation(path: Path):
        if change == "unmeasurable" and path == second:
            raise OSError("locked")
        return measure(path)

    entries = [] if change == "unattributed" else [_scan_snapshot(first)]
    entries.append(
        _scan_snapshot(second, stale_ctime=change in {"unattributed", "prior-ctime"}, stale_mtime=change == "mtime")
    )
    engine = CleanEngine(platform=platform, use_trash=False)
    delete = engine._delete
    locate = locate_entry if change == "content" else _after_first_removal(first, second)

    def modify_after_delete(path: Path) -> None:
        delete(path)
        if change == "content":
            stamp = second.stat()
            second.write_bytes(b"y" * stamp.st_size)
            os.utime(second, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    with (
        patch.object(platform, "file_allocation", side_effect=allocation),
        patch.object(engine, "_delete", side_effect=modify_after_delete),
        patch("steamcleaner.cleaner.engine.locate_entry", side_effect=locate),
        patch("steamcleaner.utils.fs.locate_entry", side_effect=locate),
    ):
        if change == "digest-denied":
            with patch("steamcleaner.cleaner.engine.open_verified_file", side_effect=PermissionError("locked")):
                stats = engine.clean(ScanResult(entries=entries))
        else:
            stats = engine.clean(ScanResult(entries=entries))

    assert_that(stats.errors[0]).contains("changed since the scan")
    assert_that(second.read_bytes()).is_equal_to((b"y" if change == "content" else b"x") * 4096)


def test_default_cleanup_adapter_measures_joint_allocations_from_a_scan(tmp_path: Path):
    first = tmp_path / "first.dmp"
    first.write_bytes(b"x" * 4096)
    second = tmp_path / "second.dmp"
    os.link(first, second)
    platform = create_adapter()
    entries = [size_entry(_scan_snapshot(path), locate_entry(path), platform) for path in (first, second)]
    selection = ScanResult(entries=entries)

    stats = CleanEngine(use_trash=False, dry_run=True).clean(selection)

    assert_that(selection.total_bytes).is_positive()
    assert_that(stats.bytes_freed).is_equal_to(selection.total_bytes)


def test_replaced_directory_is_not_an_expected_hard_link_change(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "old").write_text("old", encoding="utf-8")
    entry = JunkEntry(
        path=cache,
        category=JunkCategory.SHADER_CACHE,
        client_name="Custom",
        size_bytes=3,
        location=locate_entry(cache),
    )
    cache.rename(tmp_path / "original")
    cache.mkdir()
    (cache / "new").write_text("new", encoding="utf-8")

    result = CleanEngine(use_trash=False, platform=FakePlatformAdapter()).clean(ScanResult(entries=[entry]))

    assert_that(result.skipped).is_equal_to(1)
    assert_that(cache / "new").exists()


def test_nested_steam_manifest_that_appeared_during_hashing_blocks_cleanup(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    first = cache / "file.bin"
    first.write_bytes(b"data")
    os.link(first, tmp_path / "shared.bin")
    entry = JunkEntry(
        path=cache, category=JunkCategory.SHADER_CACHE, client_name="Custom", size_bytes=4, location=locate_entry(cache)
    )
    manifest = cache / "nested" / "steamapps" / "appmanifest_42.acf"
    digest = file_digest

    def install_during_digest(file, algorithm):
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        return digest(file, algorithm)

    with patch("steamcleaner.cleaner.engine.file_digest", side_effect=install_during_digest):
        result = CleanEngine(use_trash=False, platform=FakePlatformAdapter()).clean(ScanResult(entries=[entry]))

    assert_that(result.skipped).is_equal_to(1)
    assert_that(manifest).exists()
