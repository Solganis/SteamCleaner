import logging
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from assertpy import assert_that
from helpers import FakePlatformAdapter, write_game_fixture

from steamcleaner.cleaner.engine import CleanEngine, CleanStats
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.utils.fs import locate_entry

if TYPE_CHECKING:
    import os

    from steamcleaner.platform.base import FileAllocation


def _make_entry(path: Path, size: int = 1024, category: JunkCategory = JunkCategory.SHADER_CACHE) -> JunkEntry:
    return JunkEntry(
        path=path,
        category=category,
        size_bytes=size,
        client_name="Steam",
    )


class TestCleanEngineDryRun:
    def test_dry_run_preserves_files(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        (target / "file.exe").write_bytes(b"\x00" * 1024)

        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(dry_run=True)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(stats.bytes_trashed).is_equal_to(1024)
        assert_that(str(target)).exists()
        assert_that(str(target / "file.exe")).exists()

    def test_dry_run_reports_all_entries(self, tmp_path: Path):
        entries = []
        for name in ("dir_a", "dir_b", "dir_c"):
            target = tmp_path / name
            target.mkdir()
            entries.append(_make_entry(target, size=500))

        result = ScanResult(entries=entries)
        engine = CleanEngine(dry_run=True)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(3)
        assert_that(stats.bytes_trashed).is_equal_to(1500)
        assert_that(all((tmp_path / name).exists() for name in ("dir_a", "dir_b", "dir_c"))).is_true()

    def test_dry_run_callback_fires_for_each(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()

        result = ScanResult(entries=[_make_entry(target)])
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(dry_run=True)
        engine.clean(result, callback=lambda entry, success: callback_log.append((entry, success)))

        assert_that(callback_log).is_length(1)
        assert_that(callback_log[0][1]).is_true()


class TestScannedPathSafety:
    def test_installer_without_version_evidence_is_kept_even_with_client_approval(self, tmp_path: Path):
        candidate = tmp_path / "vcredist.exe"
        candidate.write_bytes(b"This is a game file")
        result = ScanResult(entries=[_make_entry(candidate, category=JunkCategory.REDISTRIBUTABLE)])

        outcome = CleanEngine(use_trash=False, dry_run=True, still_offered=lambda entry: True).clean(result)

        assert_that(outcome.deleted).is_zero()
        assert_that(outcome.errors[0]).contains("installer metadata could not be confirmed")

    def test_valid_installer_requires_a_cleanup_validator(self, tmp_path: Path):
        candidate = tmp_path / "vcredist.exe"
        write_game_fixture(candidate)
        result = ScanResult(entries=[_make_entry(candidate, category=JunkCategory.REDISTRIBUTABLE)])

        unchecked = CleanEngine(use_trash=False, dry_run=True).clean(result)
        checked = CleanEngine(use_trash=False, dry_run=True, still_offered=lambda entry: True).clean(result)

        assert_that(unchecked.deleted).is_zero()
        assert_that(checked.deleted).is_equal_to(1)
        assert_that(candidate).exists()

    def test_installer_is_rechecked_after_trash_refusal(self, tmp_path: Path):
        candidate = tmp_path / "vcredist.exe"
        write_game_fixture(candidate)
        entry = _make_entry(candidate, category=JunkCategory.REDISTRIBUTABLE)
        platform = FakePlatformAdapter()
        cleaner = CleanEngine(platform=platform, delete_for_good=[candidate], still_offered=lambda entry: True)

        with (
            patch.object(platform, "send_to_trash", side_effect=TrashRefusedError) as recycle,
            patch(
                "steamcleaner.cleaner.engine.redistributable_label",
                side_effect=["Visual C++ Redistributable", None],
            ) as reread_metadata,
            patch.object(cleaner, "_delete") as delete,
        ):
            outcome = cleaner.clean(ScanResult(entries=[entry]))

        recycle.assert_called_once_with(candidate)
        assert_that(reread_metadata.call_count).is_equal_to(2)
        delete.assert_not_called()
        assert_that(outcome.errors[0]).contains("installer metadata could not be confirmed")

    def test_keeps_cache_holding_a_steam_library(self, tmp_path: Path):
        cache = tmp_path / "cache"
        nested = cache / "backup" / "steamapps"
        nested.mkdir(parents=True)
        manifest = nested / "appmanifest_42.acf"
        manifest.touch()

        result = CleanEngine(use_trash=False).clean(ScanResult(entries=[_make_entry(cache)]))

        assert_that(manifest).exists()
        assert_that(result.skipped).is_equal_to(1)

    def test_checks_for_protected_files_created_during_client_validation(self, tmp_path: Path):
        cache = tmp_path / "cache"
        cache.mkdir()
        protected = cache / "save.dat"
        exclusions = ExclusionRegistry()
        exclusions.add("save.dat", "Save data")

        def validate(_entry: JunkEntry) -> bool:
            protected.touch()
            return True

        cleaner = CleanEngine(use_trash=False, exclusions=exclusions, still_offered=validate)
        result = cleaner.clean(ScanResult(entries=[_make_entry(cache)]))

        assert_that(protected).exists()
        assert_that(result.skipped).is_equal_to(1)

    def test_requires_rescan_for_legacy_redist_directory(self, tmp_path: Path):
        folder = tmp_path / "support"
        folder.mkdir()
        (folder / "setup.exe").touch()
        document = folder / "notes.pdf"
        document.write_bytes(b"important document")
        directory_entry = _make_entry(folder, category=JunkCategory.REDISTRIBUTABLE)

        result = CleanEngine(use_trash=False).clean(ScanResult(entries=[directory_entry]))

        assert_that(document).exists()
        assert_that(document.read_bytes()).is_equal_to(b"important document")
        assert_that(result.errors[0]).contains("Rescan")

    @pytest.mark.parametrize("nested", [False, True])
    def test_refuses_known_mounts_even_on_same_device(self, tmp_path: Path, nested: bool):
        folder = tmp_path / "cache"
        folder.mkdir()
        mount = folder / "nested" if nested else folder
        mount.mkdir(exist_ok=True)
        (mount / "data").touch()
        platform = FakePlatformAdapter()

        with patch.object(platform, "mount_points", return_value=frozenset({mount})):
            result = CleanEngine(use_trash=False, platform=platform).clean(ScanResult(entries=[_make_entry(folder)]))

        assert_that(mount / "data").exists()
        assert_that(result.errors[0]).contains("Skipped mount")

    @pytest.mark.parametrize("inside_game", [False, True], ids=["library-mount", "inside-game"])
    def test_file_below_a_mount_checks_the_game_boundary(self, tmp_path: Path, inside_game: bool):
        library = tmp_path / "library"
        game = library / "game"
        support = game / "support"
        support.mkdir(parents=True)
        target = support / "setup.exe"
        target.touch()
        entry = replace(_make_entry(target), game_root=game, location=locate_entry(target, game))
        platform = FakePlatformAdapter()
        mount = support if inside_game else library

        with patch.object(platform, "mount_points", return_value=frozenset({mount})):
            result = CleanEngine(use_trash=False, platform=platform).clean(ScanResult(entries=[entry]))

        assert_that(target.exists()).is_equal_to(inside_game)
        assert_that(result.skipped).is_equal_to(int(inside_game))

    def test_refuses_replaced_parent_symlink(self, tmp_path: Path):
        source = tmp_path / "game" / "logs"
        source.mkdir(parents=True)
        path = source / "game.log"
        path.write_bytes(b"old log")
        entry = replace(_make_entry(path), game_root=source.parent, location=locate_entry(path, source.parent))
        source.rename(source.with_name("old-logs"))
        unrelated = tmp_path / "unrelated"
        unrelated.mkdir()
        protected = unrelated / path.name
        protected.write_bytes(b"save data")
        source.symlink_to(unrelated, target_is_directory=True)

        outcome = CleanEngine(use_trash=False).clean(ScanResult(entries=[entry]))

        assert_that(outcome.skipped).is_equal_to(1)
        assert_that(protected.read_bytes()).is_equal_to(b"save data")

    def test_refuses_a_different_file_at_the_same_path(self, tmp_path: Path):
        path = tmp_path / "original.log"
        path.write_bytes(b"old log")
        entry = replace(_make_entry(path), location=locate_entry(path))
        path.rename(tmp_path / "old.log")
        path.write_bytes(b"new file")

        outcome = CleanEngine(use_trash=False).clean(ScanResult(entries=[entry]))

        assert_that(outcome.errors[0]).contains("changed since the scan")
        assert_that(path.read_bytes()).is_equal_to(b"new file")

    def test_rechecks_identity_after_client_validation(self, tmp_path: Path):
        path = tmp_path / "stale.log"
        path.write_bytes(b"old log")

        def swap_candidate(entry: JunkEntry) -> bool:
            entry.path.rename(entry.path.with_suffix(".old"))
            entry.path.write_bytes(b"replacement")
            return True

        engine = CleanEngine(use_trash=False, still_offered=swap_candidate)
        outcome = engine.clean(ScanResult(entries=[_make_entry(path)]))

        assert_that(outcome.errors[0]).contains("changed before deletion")
        assert_that(path.read_bytes()).is_equal_to(b"replacement")

    def test_checks_after_trash_refusal_before_permanent_deletion(self, tmp_path: Path):
        path = tmp_path / "stale.log"
        path.write_bytes(b"old log")
        platform = FakePlatformAdapter()

        def refuse_after_replacement(target: Path) -> bool:
            target.rename(target.with_suffix(".old"))
            target.write_bytes(b"replacement")
            raise TrashRefusedError

        engine = CleanEngine(platform=platform, delete_for_good=[path])
        with patch.object(platform, "send_to_trash", side_effect=refuse_after_replacement):
            outcome = engine.clean(ScanResult(entries=[_make_entry(path)]))

        assert_that(outcome.errors[0]).contains("changed before deletion")
        assert_that(path.read_bytes()).is_equal_to(b"replacement")

    def test_preserves_a_directory_with_protected_contents(self, tmp_path: Path):
        parent = tmp_path / "cache"
        parent.mkdir()
        protected = parent / "save.dat"
        protected.touch()
        exclusions = ExclusionRegistry()
        exclusions.add("save.dat", "Save file")

        result = CleanEngine(use_trash=False, exclusions=exclusions).clean(ScanResult(entries=[_make_entry(parent)]))

        assert_that(result.errors[0]).contains("protected path inside selection")
        assert_that(protected).exists()

    def test_refuses_a_directory_that_contains_a_link(self, tmp_path: Path):
        parent = tmp_path / "cache"
        parent.mkdir()
        unrelated = tmp_path / "external"
        unrelated.mkdir()
        link = parent / "linked"
        link.symlink_to(unrelated, target_is_directory=True)

        result = CleanEngine(use_trash=False).clean(ScanResult(entries=[_make_entry(parent)]))

        assert_that(result.errors[0]).contains("link or mount")
        assert_that(link.is_symlink()).is_true()

    def test_canonical_destination_is_checked_against_exclusions(self, tmp_path: Path):
        protected = tmp_path / "Steamworks Shared"
        protected.mkdir()
        installer = protected / "setup.exe"
        installer.touch()
        alias = tmp_path / "alias"
        alias.symlink_to(protected, target_is_directory=True)
        path = alias / installer.name
        entry = replace(_make_entry(path), game_root=alias, location=locate_entry(path, alias))

        result = CleanEngine(use_trash=False).clean(ScanResult(entries=[entry]))

        assert_that(result.errors[0]).contains("protected path")
        assert_that(installer).exists()


class TestCleanEngineRealDeletion:
    def test_delete_directory_recursively(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        (target / "file.exe").write_bytes(b"\x00" * 1024)
        (target / "nested").mkdir()
        (target / "nested" / "deep.dll").write_bytes(b"\x00" * 512)

        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(str(target)).does_not_exist()

    def test_delete_single_file(self, tmp_path: Path):
        target = tmp_path / "crash.dmp"
        target.write_bytes(b"\x00" * 512)

        result = ScanResult(entries=[_make_entry(target, size=512, category=JunkCategory.CRASH_DUMP)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(str(target)).does_not_exist()

    def test_delete_does_not_affect_siblings(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        (target / "setup.exe").write_bytes(b"\x00" * 100)

        sibling = tmp_path / "game_data"
        sibling.mkdir()
        (sibling / "save.dat").write_bytes(b"\x00" * 200)

        result = ScanResult(entries=[_make_entry(target, size=100)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result)

        assert_that(str(target)).does_not_exist()
        assert_that(str(sibling)).exists()
        assert_that(str(sibling / "save.dat")).exists()

    def test_delete_only_specified_entries(self, tmp_path: Path):
        to_delete = tmp_path / "junk"
        to_delete.mkdir()
        (to_delete / "installer.exe").write_bytes(b"\x00" * 100)

        to_keep = tmp_path / "important"
        to_keep.mkdir()
        (to_keep / "data.bin").write_bytes(b"\x00" * 100)

        result = ScanResult(entries=[_make_entry(to_delete)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result)

        assert_that(str(to_delete)).does_not_exist()
        assert_that(str(to_keep)).exists()
        assert_that(str(to_keep / "data.bin")).exists()


class TestCleanEngineSafetyChecks:
    def test_skip_nonexistent_path(self, tmp_path: Path):
        target = tmp_path / "already_gone"
        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)

    def test_refuse_symlink_directory(self, tmp_path: Path):
        real_dir = tmp_path / "real_game_data"
        real_dir.mkdir()
        (real_dir / "important.dat").write_bytes(b"\x00" * 1024)

        symlink = tmp_path / "symlink_to_real"
        symlink.symlink_to(real_dir)

        result = ScanResult(entries=[_make_entry(symlink)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors).is_length(1)
        assert_that(str(real_dir)).exists()
        assert_that(str(real_dir / "important.dat")).exists()

    def test_refuse_symlink_callback_reports_failure(self, tmp_path: Path):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        symlink = tmp_path / "link"
        symlink.symlink_to(real_dir)

        result = ScanResult(entries=[_make_entry(symlink)])
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result, callback=lambda entry, success: callback_log.append((entry, success)))

        assert_that(callback_log).is_length(1)
        assert_that(callback_log[0][1]).is_false()

    def test_real_deletion_callback_reports_success(self, tmp_path: Path):
        target = tmp_path / "junk"
        target.mkdir()
        (target / "file.exe").write_bytes(b"\x00" * 100)

        result = ScanResult(entries=[_make_entry(target)])
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result, callback=lambda entry, success: callback_log.append((entry, success)))

        assert_that(callback_log).is_length(1)
        assert_that(callback_log[0][1]).is_true()

    def test_refuse_symlink_preserves_target_contents(self, tmp_path: Path):
        target_dir = tmp_path / "steam_library"
        target_dir.mkdir()
        game_save = target_dir / "savegame.dat"
        game_save.write_bytes(b"precious data")

        junction = tmp_path / "junction_link"
        junction.symlink_to(target_dir)

        result = ScanResult(entries=[_make_entry(junction)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result)

        assert_that(str(target_dir)).exists()
        assert_that(game_save.read_bytes()).is_equal_to(b"precious data")

    def test_toctou_reparse_swap_after_gate_is_refused(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        (target / "file.exe").write_bytes(b"\x00" * 100)

        result = ScanResult(entries=[_make_entry(target, size=100)])
        engine = CleanEngine(use_trash=False, dry_run=False)

        # clean() sees a plain path, _try_remove() sees the junction swapped in after.
        with patch("steamcleaner.cleaner.engine.is_reparse_point", side_effect=[False, True]):
            stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors).is_length(1)
        assert_that(stats.errors[0]).contains("reparse point")
        assert_that(str(target)).exists()
        assert_that(str(target / "file.exe")).exists()

    def test_error_during_deletion_is_captured(self, tmp_path: Path):
        target = tmp_path / "locked_dir"
        target.mkdir()

        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(use_trash=False, dry_run=False)

        with patch.object(engine, "_delete", side_effect=PermissionError("Access denied")):
            stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors[0]).contains("Access denied")
        assert_that(str(target)).exists()

    def test_error_callback_reports_failure(self, tmp_path: Path):
        target = tmp_path / "failing"
        target.mkdir()

        result = ScanResult(entries=[_make_entry(target)])
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(use_trash=False, dry_run=False)

        with patch.object(engine, "_delete", side_effect=OSError("disk error")):
            engine.clean(result, callback=lambda entry, success: callback_log.append((entry, success)))

        assert_that(callback_log).is_length(1)
        assert_that(callback_log[0][1]).is_false()

    def test_empty_scan_result_does_nothing(self):
        result = ScanResult(entries=[])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(0)
        assert_that(stats.bytes_freed).is_equal_to(0)
        assert_that(stats.errors).is_empty()


class TestCleanEngineExclusionGate:
    def test_refuse_builtin_excluded_path(self, tmp_path: Path):
        protected = tmp_path / "steamapps" / "common" / "Steamworks Shared" / "redist"
        protected.mkdir(parents=True)
        (protected / "shared.dll").write_bytes(b"\x00" * 128)

        result = ScanResult(entries=[_make_entry(protected, size=128)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors).is_length(1)
        assert_that(stats.errors[0]).contains("protected")
        assert_that(str(protected)).exists()
        assert_that(str(protected / "shared.dll")).exists()

    def test_excluded_path_is_refused_before_deletion_even_in_dry_run(self, tmp_path: Path):
        protected = tmp_path / "StarCraft" / "support"
        protected.mkdir(parents=True)

        result = ScanResult(entries=[_make_entry(protected)])
        engine = CleanEngine(use_trash=False, dry_run=True)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)

    def test_excluded_path_callback_reports_failure(self, tmp_path: Path):
        protected = tmp_path / "Heroes of the Storm" / "support"
        protected.mkdir(parents=True)

        result = ScanResult(entries=[_make_entry(protected)])
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(use_trash=False, dry_run=False)
        engine.clean(result, callback=lambda entry, success: callback_log.append((entry, success)))

        assert_that(callback_log).is_length(1)
        assert_that(callback_log[0][1]).is_false()

    def test_user_added_exclusion_is_refused_at_delete_time(self, tmp_path: Path):
        protected = tmp_path / "MyMod" / "keepme"
        protected.mkdir(parents=True)
        (protected / "data.bin").write_bytes(b"\x00" * 64)

        registry = ExclusionRegistry()
        registry.add("keepme", "user-defined exclusion")
        result = ScanResult(entries=[_make_entry(protected, size=64)])
        engine = CleanEngine(use_trash=False, dry_run=False, exclusions=registry)
        stats = engine.clean(result)

        assert_that(stats.skipped).is_equal_to(1)
        assert_that(str(protected)).exists()

    def test_ordinary_junk_still_deletes_with_builtins_active(self, tmp_path: Path):
        junk = tmp_path / "SomeGame" / "_CommonRedist" / "vcredist"
        junk.mkdir(parents=True)
        (junk / "vc.exe").write_bytes(b"\x00" * 64)

        result = ScanResult(entries=[_make_entry(junk, size=64)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(str(junk)).does_not_exist()


class TestCleanEngineAsksAgainBeforeDeleting:
    @staticmethod
    def _make_tree(tmp_path: Path) -> tuple[JunkEntry, JunkEntry]:
        old_game = tmp_path / "Old Game"
        old_game.mkdir()
        (old_game / "save.dat").write_bytes(b"\x00" * 3000)
        redist = tmp_path / "redist"
        redist.mkdir()
        (redist / "setup.exe").write_bytes(b"\x00" * 64)
        return _make_entry(old_game, size=3000, category=JunkCategory.LEFTOVER), _make_entry(redist, size=64)

    def test_entry_the_scan_would_not_offer_any_more_is_kept(self, tmp_path: Path):
        leftover, junk = self._make_tree(tmp_path)
        callback_log: list[tuple[JunkEntry, bool]] = []
        engine = CleanEngine(use_trash=False, dry_run=False, still_offered=lambda entry: entry is not leftover)

        stats = engine.clean(
            ScanResult(entries=[leftover, junk]), callback=lambda entry, success: callback_log.append((entry, success))
        )

        assert_that(str(leftover.path / "save.dat")).exists()
        assert_that(str(junk.path)).does_not_exist()
        assert_that(stats).is_equal_to(
            CleanStats(
                deleted=1, skipped=1, errors=[f"Skipped, no longer confirmed as junk: {leftover.path}"], bytes_freed=64
            )
        )
        assert_that(callback_log).is_equal_to([(leftover, False), (junk, True)])

    def test_dry_run_does_not_count_what_the_scan_would_not_offer_any_more(self, tmp_path: Path):
        leftover, junk = self._make_tree(tmp_path)
        engine = CleanEngine(dry_run=True, still_offered=lambda entry: entry is not leftover)

        stats = engine.clean(ScanResult(entries=[leftover, junk]))

        assert_that(stats).is_equal_to(
            CleanStats(
                deleted=1,
                skipped=1,
                trashed=1,
                errors=[f"Skipped, no longer confirmed as junk: {leftover.path}"],
                bytes_trashed=64,
            )
        )

    def test_entry_still_offered_is_removed(self, tmp_path: Path):
        leftover, _ = self._make_tree(tmp_path)
        asked: list[JunkEntry] = []

        def offer_everything(entry: JunkEntry) -> bool:
            asked.append(entry)
            return True

        engine = CleanEngine(use_trash=False, dry_run=False, still_offered=offer_everything)

        stats = engine.clean(ScanResult(entries=[leftover]))

        assert_that(str(leftover.path)).does_not_exist()
        assert_that(stats).is_equal_to(CleanStats(deleted=1, bytes_freed=3000))
        assert_that(asked).is_equal_to([leftover])

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    def test_engine_given_no_way_to_ask_refuses_the_guarded_categories(self, tmp_path: Path, dry_run: bool):
        leftover, junk = self._make_tree(tmp_path)

        stats = CleanEngine(use_trash=False, dry_run=dry_run).clean(ScanResult(entries=[leftover, junk]))

        assert_that(str(leftover.path / "save.dat")).exists()
        assert_that(junk.path.exists()).is_equal_to(dry_run)
        assert_that(stats).is_equal_to(
            CleanStats(
                deleted=1,
                skipped=1,
                errors=[f"Skipped, no longer confirmed as junk: {leftover.path}"],
                bytes_freed=64,
            )
        )

    def test_check_that_is_falsy_as_an_object_is_still_asked(self, tmp_path: Path):
        _, junk = self._make_tree(tmp_path)

        class _RefuseEverything:
            def __bool__(self) -> bool:
                return False

            def __call__(self, entry: JunkEntry) -> bool:
                return False

        engine = CleanEngine(use_trash=False, dry_run=False, still_offered=_RefuseEverything())

        stats = engine.clean(ScanResult(entries=[junk]))

        assert_that(str(junk.path / "setup.exe")).exists()
        assert_that(stats.errors).is_equal_to([f"Skipped, no longer confirmed as junk: {junk.path}"])

    def test_entry_is_asked_about_after_it_was_measured_not_before(self, tmp_path: Path):
        leftover, _ = self._make_tree(tmp_path)
        measured: list[Path] = []

        class _PlatformThatNotes(FakePlatformAdapter):
            def file_allocation(self, path: Path) -> FileAllocation:
                measured.append(path)
                return super().file_allocation(path)

        engine = CleanEngine(
            use_trash=False, dry_run=False, platform=_PlatformThatNotes(), still_offered=lambda _entry: not measured
        )

        stats = engine.clean(ScanResult(entries=[leftover]))

        assert_that(measured).is_equal_to([leftover.path / "save.dat"])
        assert_that(str(leftover.path / "save.dat")).exists()
        assert_that(stats.errors).is_equal_to([f"Skipped, no longer confirmed as junk: {leftover.path}"])


class TestCleanEngineMultipleEntries:
    def test_mixed_existing_and_missing(self, tmp_path: Path):
        existing = tmp_path / "existing"
        existing.mkdir()
        (existing / "setup.exe").write_bytes(b"\x00" * 100)
        missing = tmp_path / "missing"

        result = ScanResult(entries=[_make_entry(existing, 100), _make_entry(missing, 200)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.bytes_freed).is_equal_to(100)

    def test_missing_entry_does_not_abort_remaining(self, tmp_path: Path):
        missing = tmp_path / "already_gone"
        valid = tmp_path / "redist"
        valid.mkdir()
        (valid / "setup.exe").write_bytes(b"\x00" * 100)

        result = ScanResult(entries=[_make_entry(missing, 200), _make_entry(valid, 100)])
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.deleted).is_equal_to(1)
        assert_that(stats.bytes_freed).is_equal_to(100)
        assert_that(str(valid)).does_not_exist()

    def test_entry_whose_path_cannot_be_inspected_is_not_taken_for_gone(self, tmp_path: Path, monkeypatch):
        target = tmp_path / "redist"
        target.mkdir()
        entry = _make_entry(target, 100)
        real_lstat = Path.lstat
        callback_log: list[tuple[JunkEntry, bool]] = []

        def deny_the_target(path: Path) -> os.stat_result:
            if path == target:
                raise PermissionError("Access is denied")
            return real_lstat(path)

        monkeypatch.setattr(Path, "lstat", deny_the_target)
        monkeypatch.setattr(Path, "exists", lambda path: path != target)
        engine = CleanEngine(use_trash=False, dry_run=False)

        with patch.object(engine, "_delete") as delete:
            stats = engine.clean(
                ScanResult(entries=[entry]), callback=lambda entry, success: callback_log.append((entry, success))
            )

        delete.assert_not_called()
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors[0]).contains("Access is denied").contains(str(target))
        assert_that(callback_log).is_equal_to([(entry, False)])

    def test_multiple_valid_deletions(self, tmp_path: Path):
        entries = []
        for name in ("cache_a", "cache_b", "cache_c"):
            target = tmp_path / name
            target.mkdir()
            (target / "data.bin").write_bytes(b"\x00" * 256)
            entries.append(_make_entry(target, size=256, category=JunkCategory.SHADER_CACHE))

        result = ScanResult(entries=entries)
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(3)
        assert_that(stats.bytes_freed).is_equal_to(768)
        assert_that(all(not (tmp_path / name).exists() for name in ("cache_a", "cache_b", "cache_c"))).is_true()

    def test_partial_failure_continues(self, tmp_path: Path):
        good = tmp_path / "deletable"
        good.mkdir()
        (good / "junk.exe").write_bytes(b"\x00" * 100)

        bad = tmp_path / "undeletable"
        bad.mkdir()

        result = ScanResult(entries=[_make_entry(good, 100), _make_entry(bad, 200)])
        engine = CleanEngine(use_trash=False, dry_run=False)

        original_delete = engine._delete

        def selective_delete(path: Path) -> None:
            if path == bad:
                raise PermissionError("locked")
            original_delete(path)

        with patch.object(engine, "_delete", side_effect=selective_delete):
            stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(1)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.bytes_freed).is_equal_to(100)
        assert_that(str(good)).does_not_exist()
        assert_that(str(bad)).exists()

    def test_bytes_freed_matches_deleted_entries(self, tmp_path: Path):
        small = tmp_path / "small.dmp"
        small.write_bytes(b"\x00" * 100)
        large = tmp_path / "large.dmp"
        large.write_bytes(b"\x00" * 5000)

        result = ScanResult(
            entries=[
                _make_entry(small, size=100, category=JunkCategory.CRASH_DUMP),
                _make_entry(large, size=5000, category=JunkCategory.CRASH_DUMP),
            ]
        )
        engine = CleanEngine(use_trash=False, dry_run=False)
        stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(2)
        assert_that(stats.bytes_freed).is_equal_to(5100)


class TestCleanEngineTrashMode:
    def test_trash_mode_calls_send2trash(self, tmp_path: Path):
        target = tmp_path / "to_trash"
        target.mkdir()
        (target / "file.exe").write_bytes(b"\x00" * 100)

        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(use_trash=True, dry_run=False)

        with patch("steamcleaner.platform.base.send2trash") as mock_trash:
            stats = engine.clean(result)

        mock_trash.assert_called_once_with(str(target))
        assert_that(stats.deleted).is_equal_to(1)

    def test_trash_error_is_captured(self, tmp_path: Path):
        target = tmp_path / "untrashable"
        target.mkdir()

        result = ScanResult(entries=[_make_entry(target)])
        engine = CleanEngine(use_trash=True, dry_run=False)

        with patch("steamcleaner.platform.base.send2trash", side_effect=OSError("trash full")):
            stats = engine.clean(result)

        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors[0]).contains("trash full")

    def test_trashed_bytes_are_not_reported_as_freed(self, tmp_path: Path):
        target = tmp_path / "to_trash"
        target.mkdir()

        engine = CleanEngine(use_trash=True, dry_run=False)
        with patch("steamcleaner.platform.base.send2trash"):
            stats = engine.clean(ScanResult(entries=[_make_entry(target, 700)]))

        assert_that(stats.bytes_trashed).is_equal_to(700)
        assert_that(stats.bytes_freed).is_equal_to(0)

    def test_permanent_deletion_reports_freed_bytes_only(self, tmp_path: Path):
        target = tmp_path / "gone_for_good"
        target.mkdir()

        stats = CleanEngine(use_trash=False, dry_run=False).clean(ScanResult(entries=[_make_entry(target, 700)]))

        assert_that(stats.bytes_freed).is_equal_to(700)
        assert_that(stats.bytes_trashed).is_equal_to(0)


class TestCleanEngineTrashThatKeepsNothing:
    @staticmethod
    def _make_junk(tmp_path: Path, name: str = "redist", size: int = 700) -> JunkEntry:
        junk = tmp_path / name
        junk.mkdir()
        (junk / "setup.exe").write_bytes(b"x" * size)
        return _make_entry(junk, size=size)

    @staticmethod
    def _make_redist_with_two_installers(tmp_path: Path) -> Path:
        redist = tmp_path / "redist"
        redist.mkdir()
        (redist / "first.exe").write_bytes(b"x" * 600)
        (redist / "second.exe").write_bytes(b"x" * 400)
        return redist

    def test_entry_the_trash_refuses_is_left_alone(self, tmp_path: Path):
        junk = self._make_junk(tmp_path)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(tmp_path)
        callback_log: list[tuple[JunkEntry, bool]] = []

        with patch("steamcleaner.platform.base.send2trash") as mock_trash:
            stats = CleanEngine(use_trash=True, platform=platform).clean(
                ScanResult(entries=[junk]), callback=lambda entry, success: callback_log.append((entry, success))
            )

        mock_trash.assert_not_called()
        assert_that(str(junk.path / "setup.exe")).exists()
        assert_that(stats).is_equal_to(
            CleanStats(skipped=1, errors=[f"Skipped, the trash would not keep it: {junk.path}"])
        )
        assert_that(callback_log).is_equal_to([(junk, False)])

    def test_engine_built_without_a_platform_asks_the_trash_of_this_machine(self, tmp_path: Path):
        junk = self._make_junk(tmp_path)
        machine = FakePlatformAdapter()
        machine.lose_trash_under(tmp_path)

        with (
            patch("steamcleaner.cleaner.engine.create_adapter", return_value=machine),
            patch("steamcleaner.platform.base.send2trash") as mock_trash,
        ):
            stats = CleanEngine().clean(ScanResult(entries=[junk]))

        mock_trash.assert_not_called()
        assert_that(str(junk.path / "setup.exe")).exists()
        assert_that(stats).is_equal_to(
            CleanStats(skipped=1, errors=[f"Skipped, the trash would not keep it: {junk.path}"])
        )

    def test_only_a_path_the_caller_named_is_deleted_for_good(self, tmp_path: Path):
        named = self._make_junk(tmp_path, "named", 700)
        other = self._make_junk(tmp_path, "other", 300)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(tmp_path)
        engine = CleanEngine(use_trash=True, platform=platform, delete_for_good=[named.path])

        with patch("steamcleaner.platform.base.send2trash") as mock_trash:
            stats = engine.clean(ScanResult(entries=[named, other]))

        mock_trash.assert_not_called()
        assert_that([named.path.exists(), other.path.exists()]).is_equal_to([False, True])
        assert_that(stats).is_equal_to(
            CleanStats(
                deleted=1,
                skipped=1,
                errors=[f"Skipped, the trash would not keep it: {other.path}"],
                bytes_freed=700,
            )
        )

    def test_path_named_for_deletion_still_goes_to_a_trash_that_keeps_it(self, tmp_path: Path):
        junk = self._make_junk(tmp_path)
        engine = CleanEngine(use_trash=True, platform=FakePlatformAdapter(), delete_for_good=[junk.path])

        with patch("steamcleaner.platform.base.send2trash", side_effect=shutil.rmtree) as mock_trash:
            stats = engine.clean(ScanResult(entries=[junk]))

        mock_trash.assert_called_once_with(str(junk.path))
        assert_that(stats).is_equal_to(CleanStats(deleted=1, trashed=1, bytes_trashed=700))

    def test_forecast_that_the_trash_would_not_keep_an_entry_does_not_cost_it_the_trash(self, tmp_path: Path):
        junk = self._make_junk(tmp_path)
        platform = FakePlatformAdapter()

        with (
            patch.object(platform, "keeps_trash", return_value=False),
            patch.object(platform, "send_to_trash", return_value=True) as move,
        ):
            stats = CleanEngine(use_trash=True, platform=platform).clean(ScanResult(entries=[junk]))

        move.assert_called_once_with(junk.path)
        assert_that(str(junk.path)).exists()
        assert_that(stats).is_equal_to(CleanStats(deleted=1, trashed=1, bytes_trashed=700))

    def test_dry_run_forecasts_by_the_size_measured_on_disk(self, tmp_path: Path):
        junk = self._make_junk(tmp_path, size=700)
        recorded_smaller = _make_entry(junk.path, size=5)
        platform = FakePlatformAdapter()
        platform.trash_capacity = 699

        with patch.object(platform, "send_to_trash") as move:
            stats = CleanEngine(use_trash=True, dry_run=True, platform=platform).clean(
                ScanResult(entries=[recorded_smaller])
            )

        move.assert_not_called()
        assert_that(stats).is_equal_to(
            CleanStats(skipped=1, errors=[f"Skipped, the trash would not keep it: {junk.path}"])
        )

    @pytest.mark.parametrize(
        ("recorded", "expected"),
        [
            (699, CleanStats(deleted=1, trashed=1, bytes_trashed=699)),
            (700, CleanStats(skipped=1, errors=["Skipped, the trash would not keep it: {path}"])),
        ],
        ids=["fits", "too-big"],
    )
    def test_dry_run_without_a_platform_forecasts_by_the_size_the_scan_recorded(
        self, tmp_path: Path, recorded: int, expected: CleanStats
    ):
        junk = self._make_junk(tmp_path, size=5)
        machine = FakePlatformAdapter()
        machine.trash_capacity = 699

        with patch("steamcleaner.cleaner.engine.create_adapter", return_value=machine):
            stats = CleanEngine(dry_run=True).clean(ScanResult(entries=[_make_entry(junk.path, size=recorded)]))

        assert_that(stats.errors).is_equal_to([error.format(path=junk.path) for error in expected.errors])
        assert_that((stats.deleted, stats.trashed, stats.skipped, stats.bytes_trashed, stats.bytes_freed)).is_equal_to(
            (expected.deleted, expected.trashed, expected.skipped, expected.bytes_trashed, expected.bytes_freed)
        )
        assert_that(str(junk.path)).exists()

    def test_dry_run_counts_a_named_path_the_trash_would_not_keep_as_deleted_for_good(self, tmp_path: Path):
        junk = self._make_junk(tmp_path)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(tmp_path)
        engine = CleanEngine(use_trash=True, dry_run=True, platform=platform, delete_for_good=[junk.path])

        stats = engine.clean(ScanResult(entries=[junk]))

        assert_that(stats).is_equal_to(CleanStats(deleted=1, bytes_freed=700))
        assert_that(str(junk.path)).exists()

    @pytest.mark.parametrize("allowed", [False, True])
    def test_unconfirmed_trash_outcome_is_only_success_with_permanent_consent(self, tmp_path: Path, allowed: bool):
        junk = self._make_junk(tmp_path)
        platform = FakePlatformAdapter()
        platform.trash_holds_what_it_takes = False
        confirmed = [junk.path] if allowed else []

        with patch("steamcleaner.platform.base.send2trash", side_effect=shutil.rmtree):
            stats = CleanEngine(use_trash=True, platform=platform, delete_for_good=confirmed).clean(
                ScanResult(entries=[junk])
            )

        if allowed:
            assert_that(stats).is_equal_to(CleanStats(deleted=1, bytes_freed=700))
        else:
            assert_that(stats.deleted).is_equal_to(0)
            assert_that(stats.errors[0]).contains("The trash did not confirm")

    def test_failed_move_to_the_trash_claims_no_bytes_either_way(self, tmp_path: Path):
        redist = self._make_redist_with_two_installers(tmp_path)

        def take_the_first_installer_then_fail(path: str) -> None:
            (Path(path) / "first.exe").unlink()
            raise OSError("second.exe is locked")

        with patch("steamcleaner.platform.base.send2trash", side_effect=take_the_first_installer_then_fail):
            stats = CleanEngine(use_trash=True, platform=FakePlatformAdapter(), delete_for_good=[redist]).clean(
                ScanResult(entries=[_make_entry(redist, 1000)])
            )

        assert_that(stats).is_equal_to(CleanStats(skipped=1, failed=1, errors=[f"{redist}: second.exe is locked"]))
        assert_that(str(redist / "second.exe")).exists()

    def test_deletion_for_good_that_fails_part_way_after_a_refusal_counts_what_went(self, tmp_path: Path):
        redist = self._make_redist_with_two_installers(tmp_path)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(tmp_path)

        def remove_the_first_installer_then_fail(path: Path) -> None:
            (path / "first.exe").unlink()
            raise OSError("second.exe is locked")

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=remove_the_first_installer_then_fail):
            stats = CleanEngine(use_trash=True, platform=platform, delete_for_good=[redist]).clean(
                ScanResult(entries=[_make_entry(redist, 1000)])
            )

        assert_that(stats).is_equal_to(
            CleanStats(skipped=1, failed=1, errors=[f"{redist}: second.exe is locked"], bytes_freed=600)
        )

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    def test_one_run_reports_what_was_trashed_and_what_was_deleted_for_good_apart(self, tmp_path: Path, dry_run: bool):
        kept_volume = tmp_path / "kept"
        lost_volume = tmp_path / "lost"
        kept_volume.mkdir()
        lost_volume.mkdir()
        trashed = self._make_junk(kept_volume, size=700)
        deleted = self._make_junk(lost_volume, size=300)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(lost_volume)
        engine = CleanEngine(use_trash=True, dry_run=dry_run, platform=platform, delete_for_good=[deleted.path])

        with patch("steamcleaner.platform.base.send2trash", side_effect=shutil.rmtree):
            stats = engine.clean(ScanResult(entries=[trashed, deleted]))

        assert_that(stats).is_equal_to(CleanStats(deleted=2, trashed=1, bytes_trashed=700, bytes_freed=300))
        assert_that([trashed.path.exists(), deleted.path.exists()]).is_equal_to([dry_run, dry_run])

    def test_entry_that_went_with_a_trashed_folder_counts_as_trashed(self, tmp_path: Path):
        folder = self._make_junk(tmp_path)
        inside = _make_entry(folder.path / "setup.exe", size=700)

        with patch("steamcleaner.platform.base.send2trash", side_effect=shutil.rmtree):
            stats = CleanEngine(use_trash=True, platform=FakePlatformAdapter()).clean(
                ScanResult(entries=[inside, folder])
            )

        assert_that(stats).is_equal_to(CleanStats(deleted=2, trashed=2, bytes_trashed=700))

    def test_entry_that_went_with_a_folder_deleted_for_good_does_not_count_as_trashed(self, tmp_path: Path):
        folder = self._make_junk(tmp_path)
        inside = _make_entry(folder.path / "setup.exe", size=700)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(tmp_path)
        engine = CleanEngine(use_trash=True, platform=platform, delete_for_good=[folder.path])

        stats = engine.clean(ScanResult(entries=[inside, folder]))

        assert_that(stats).is_equal_to(CleanStats(deleted=2, bytes_freed=700))

    @pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
    def test_permanent_mode_never_asks_about_the_trash(self, tmp_path: Path, dry_run: bool):
        junk = self._make_junk(tmp_path)
        platform = FakePlatformAdapter()

        with patch.object(platform, "keeps_trash") as forecast, patch.object(platform, "send_to_trash") as move:
            stats = CleanEngine(use_trash=False, dry_run=dry_run, platform=platform).clean(ScanResult(entries=[junk]))

        forecast.assert_not_called()
        move.assert_not_called()
        assert_that(junk.path.exists()).is_equal_to(dry_run)
        assert_that(stats).is_equal_to(CleanStats(deleted=1, bytes_freed=700))


class TestCleanEngineNestedEntries:
    def _nested_pair(self, tmp_path: Path) -> tuple[JunkEntry, JunkEntry]:
        redist = tmp_path / "Game" / "_CommonRedist"
        redist.mkdir(parents=True)
        dump = redist / "crash.dmp"
        dump.write_bytes(b"\x00" * 300)
        return _make_entry(redist, 1000), _make_entry(dump, 300, JunkCategory.CRASH_DUMP)

    def test_child_listed_first_is_not_counted_twice(self, tmp_path: Path):
        parent, child = self._nested_pair(tmp_path)
        callback_log: list[tuple[JunkEntry, bool]] = []

        stats = CleanEngine(use_trash=False, dry_run=False).clean(
            ScanResult(entries=[child, parent]),
            callback=lambda entry, success: callback_log.append((entry, success)),
        )

        assert_that(stats.bytes_freed).is_equal_to(1000)
        assert_that(stats.deleted).is_equal_to(2)
        assert_that(stats.skipped).is_equal_to(0)
        assert_that(callback_log).is_equal_to([(parent, True), (child, True)])
        assert_that(str(parent.path)).does_not_exist()

    def test_entry_after_a_nested_one_is_still_removed(self, tmp_path: Path):
        parent, child = self._nested_pair(tmp_path)
        other_dump = tmp_path / "Game" / "dumps" / "other.dmp"
        other_dump.parent.mkdir()
        other_dump.write_bytes(b"\x00" * 40)
        other = _make_entry(other_dump, 40, JunkCategory.CRASH_DUMP)

        stats = CleanEngine(use_trash=False, dry_run=False).clean(ScanResult(entries=[child, parent, other]))

        assert_that(stats.deleted).is_equal_to(3)
        assert_that(stats.bytes_freed).is_equal_to(1040)
        assert_that(str(other_dump)).does_not_exist()

    def test_dry_run_counts_the_parent_only(self, tmp_path: Path):
        parent, child = self._nested_pair(tmp_path)

        stats = CleanEngine(use_trash=False, dry_run=True).clean(ScanResult(entries=[child, parent]))

        assert_that(stats.bytes_freed).is_equal_to(1000)
        assert_that(stats.deleted).is_equal_to(2)
        assert_that(str(child.path)).exists()

    def test_child_alone_counts_its_own_size(self, tmp_path: Path):
        parent, child = self._nested_pair(tmp_path)

        stats = CleanEngine(use_trash=False, dry_run=False).clean(ScanResult(entries=[child]))

        assert_that(stats.bytes_freed).is_equal_to(300)
        assert_that(str(parent.path)).exists()

    def test_child_of_a_parent_that_failed_is_still_deleted(self, tmp_path: Path):
        parent, child = self._nested_pair(tmp_path)
        engine = CleanEngine(use_trash=False, dry_run=False)

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=OSError("locked")):
            stats = engine.clean(ScanResult(entries=[parent, child]))

        assert_that(stats.bytes_freed).is_equal_to(300)
        assert_that(stats.deleted).is_equal_to(1)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(str(child.path)).does_not_exist()


class TestCleanEngineDuplicateEntries:
    def test_same_path_listed_twice_is_removed_and_counted_once(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        entry = _make_entry(target, 700)

        stats = CleanEngine(use_trash=False, dry_run=False).clean(ScanResult(entries=[entry, entry]))

        assert_that(stats.bytes_freed).is_equal_to(700)
        assert_that(stats.deleted).is_equal_to(2)
        assert_that(stats.skipped).is_equal_to(0)

    def test_dry_run_counts_a_repeated_path_once(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        entry = _make_entry(target, 700)

        stats = CleanEngine(use_trash=False, dry_run=True).clean(ScanResult(entries=[entry, entry]))

        assert_that(stats.bytes_freed).is_equal_to(700)
        assert_that(stats.deleted).is_equal_to(2)


class TestCleanEngineMeasuresAtDeletion:
    def _redist_with_two_installers(self, tmp_path: Path) -> Path:
        redist = tmp_path / "redist"
        redist.mkdir()
        (redist / "first.exe").write_bytes(b"\x00" * 600)
        (redist / "second.exe").write_bytes(b"\x00" * 400)
        return redist

    def test_counts_what_is_on_disk_now_not_what_the_scan_recorded(self, tmp_path: Path):
        redist = self._redist_with_two_installers(tmp_path)
        engine = CleanEngine(use_trash=False, dry_run=False, platform=FakePlatformAdapter())

        stats = engine.clean(ScanResult(entries=[_make_entry(redist, 5)]))

        assert_that(stats.bytes_freed).is_equal_to(1000)

    def test_removal_that_fails_part_way_counts_what_did_go(self, tmp_path: Path):
        redist = self._redist_with_two_installers(tmp_path)
        engine = CleanEngine(use_trash=False, dry_run=False, platform=FakePlatformAdapter())

        def remove_first_installer_then_fail(path: Path) -> None:
            (path / "first.exe").unlink()
            raise OSError("second.exe is locked")

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=remove_first_installer_then_fail):
            stats = engine.clean(ScanResult(entries=[_make_entry(redist, 1000)]))

        assert_that(stats.bytes_freed).is_equal_to(600)
        assert_that(stats.deleted).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)
        assert_that(stats.errors).is_equal_to([f"{redist}: second.exe is locked"])

    def test_removal_that_fails_before_removing_anything_counts_nothing(self, tmp_path: Path):
        redist = self._redist_with_two_installers(tmp_path)
        engine = CleanEngine(use_trash=False, dry_run=False, platform=FakePlatformAdapter())

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=OSError("locked")):
            stats = engine.clean(ScanResult(entries=[_make_entry(redist, 1000)]))

        assert_that(stats.bytes_freed).is_equal_to(0)

    def test_file_that_cannot_be_seen_after_a_failure_is_not_counted_as_gone(self, tmp_path: Path, monkeypatch):
        redist = self._redist_with_two_installers(tmp_path)
        engine = CleanEngine(use_trash=False, dry_run=False, platform=FakePlatformAdapter())
        real_lstat = Path.lstat

        def deny_installers(path: Path) -> os.stat_result:
            if path.suffix == ".exe":
                raise PermissionError(f"Access is denied: {path}")
            return real_lstat(path)

        def fail_and_hide_the_files(_path: Path) -> None:
            monkeypatch.setattr(Path, "lstat", deny_installers)
            raise OSError("locked")

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=fail_and_hide_the_files):
            stats = engine.clean(ScanResult(entries=[_make_entry(redist, 1000)]))

        assert_that(stats.bytes_freed).is_equal_to(0)
        assert_that(stats.skipped).is_equal_to(1)

    def test_without_a_platform_a_failed_removal_counts_nothing(self, tmp_path: Path):
        redist = self._redist_with_two_installers(tmp_path)

        def remove_first_installer_then_fail(path: Path) -> None:
            (path / "first.exe").unlink()
            raise OSError("second.exe is locked")

        with patch("steamcleaner.cleaner.engine.shutil.rmtree", side_effect=remove_first_installer_then_fail):
            stats = CleanEngine(use_trash=False, dry_run=False).clean(ScanResult(entries=[_make_entry(redist, 1000)]))

        assert_that(stats.bytes_freed).is_equal_to(0)


class TestCleanEngineCallback:
    def test_error_raised_by_the_callback_is_not_recorded_as_a_failed_deletion(self, tmp_path: Path):
        target = tmp_path / "redist"
        target.mkdir()
        calls: list[bool] = []

        def failing_callback(_entry: JunkEntry, success: bool) -> None:
            calls.append(success)
            raise OSError("progress bar is gone")

        engine = CleanEngine(use_trash=False, dry_run=False)
        assert_that(engine.clean).raises(OSError).when_called_with(
            ScanResult(entries=[_make_entry(target)]), callback=failing_callback
        ).is_equal_to("progress bar is gone")
        assert_that(calls).is_equal_to([True])
        assert_that(str(target)).does_not_exist()

    @pytest.mark.parametrize(
        ("use_trash", "outcome"),
        [(False, "0 bytes moved to trash, 700 bytes freed"), (True, "700 bytes moved to trash, 0 bytes freed")],
        ids=["deleted", "trashed"],
    )
    def test_log_says_whether_the_space_was_freed_or_moved_to_the_trash(
        self, tmp_path: Path, caplog, use_trash: bool, outcome: str
    ):
        target = tmp_path / "redist"
        target.mkdir()

        with (
            caplog.at_level(logging.INFO, logger="steamcleaner.cleaner.engine"),
            patch("steamcleaner.platform.base.send2trash"),
        ):
            CleanEngine(use_trash=use_trash, dry_run=False).clean(ScanResult(entries=[_make_entry(target, 700)]))

        assert_that(caplog.messages[-1]).is_equal_to(f"Clean complete: 1 entries, 0 skipped, {outcome}")

    def test_dry_run_says_in_the_log_that_nothing_was_removed(self, tmp_path: Path, caplog):
        target = tmp_path / "redist"
        target.mkdir()

        with caplog.at_level(logging.INFO, logger="steamcleaner.cleaner.engine"):
            CleanEngine(use_trash=False, dry_run=True).clean(ScanResult(entries=[_make_entry(target, 700)]))

        assert_that(caplog.messages).is_equal_to(
            [
                "Starting clean: 1 entries, dry_run=True, use_trash=False",
                f"Dry run, would remove: {target} (700 bytes)",
                "Dry run complete, would remove: 1 entries, 0 skipped, 0 bytes moved to trash, 700 bytes freed",
            ]
        )
