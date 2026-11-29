import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from assertpy import assert_that
from helpers import (
    FakePlatformAdapter,
    ListedEntriesClient,
    record_completed_steam_step,
    serialize_vdf,
    write_app_manifest,
    write_game_fixture,
)

from steamcleaner.cleaner.engine import CleanEngine
from steamcleaner.clients.steam import SteamClient
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.scanner.engine import ScanEngine
from steamcleaner.scanner.exclusions import ExclusionRegistry

if TYPE_CHECKING:
    from pathlib import PurePath


def _make_steam_tree(tmp_path: Path) -> FakePlatformAdapter:
    steam = tmp_path / "Steam"
    common = steam / "steamapps" / "common"
    game = common / "TestGame" / "_CommonRedist"
    game.mkdir(parents=True)
    installer = game / "vcredist.exe"
    write_game_fixture(installer)
    platform = FakePlatformAdapter(install_path=steam)
    record_completed_steam_step(platform, steam, installer, 1)
    return platform


class TestScanEngineCallbacks:
    def test_vetoed_installer_does_not_reserve_its_path(self, tmp_path: Path):
        path = tmp_path / "vcredist.exe"
        write_game_fixture(path)
        rejected = JunkEntry(path=path, category=JunkCategory.INSTALLER, size_bytes=1024, client_name="Rejected")
        accepted = replace(rejected, client_name="Accepted")
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = ListedEntriesClient(platform, ExclusionRegistry(), [rejected, accepted])

        with (
            patch("steamcleaner.scanner.engine.ClientRegistry.create_all", return_value=iter([client])),
            patch.object(client, "still_offers", side_effect=[False, True]) as validate,
        ):
            result = ScanEngine(platform).scan()

        assert_that([entry.client_name for entry in result.entries]).is_equal_to(["Accepted"])
        assert_that(validate.call_count).is_equal_to(2)

    def test_progress_callback_called(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        messages: list[str] = []
        engine.scan(progress=lambda msg, count: messages.append(msg))
        assert_that(any("Scanning" in msg for msg in messages)).is_true()

    def test_on_found_callback_called(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        found: list[JunkEntry] = []
        engine.scan(on_found=lambda entry: found.append(entry))
        assert_that(found).is_not_empty()

    def test_progress_reports_not_installed(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        messages: list[str] = []
        engine.scan(progress=lambda msg, count: messages.append(msg))
        assert_that(any("not installed" in msg for msg in messages)).is_true()

    def test_progress_reports_count(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        messages: list[str] = []
        engine.scan(progress=lambda msg, count: messages.append(msg))
        assert_that(any("found" in msg for msg in messages)).is_true()

    def test_cancel_stops_mid_entry(self, tmp_path: Path):
        steam = tmp_path / "Steam"
        common = steam / "steamapps" / "common"
        for i in range(10):
            game = common / f"Game{i}" / "_CommonRedist"
            game.mkdir(parents=True)
            (game / "crash.dmp").write_bytes(b"\x00" * 1024)

        platform = FakePlatformAdapter(install_path=steam)
        engine = ScanEngine(platform, ExclusionRegistry())
        cancel = threading.Event()
        found: list[JunkEntry] = []

        def on_found(entry: JunkEntry):
            found.append(entry)
            if len(found) >= 2:
                cancel.set()

        result = engine.scan(on_found=on_found, cancel=cancel)
        assert_that(len(result.entries)).is_equal_to(2)

    def test_cancel_while_entry_in_flight_discards_it(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        cancel = threading.Event()
        found: list[JunkEntry] = []

        def cancel_during_exclusion_check(path: PurePath) -> bool:
            cancel.set()
            return False

        with patch.object(ExclusionRegistry, "is_excluded", side_effect=cancel_during_exclusion_check):
            result = engine.scan(on_found=found.append, cancel=cancel)
        assert_that(result.entries).is_empty()
        assert_that(found).is_empty()


class TestCustomPaths:
    @pytest.mark.parametrize("has_other_link", [False, True])
    def test_selecting_hard_links_across_games_counts_the_shared_file_once(self, tmp_path: Path, has_other_link: bool):
        library = tmp_path / "Library"
        first = library / "First" / "shadercache" / "first.bin"
        second = library / "Second" / "shadercache" / "second.bin"
        first.parent.mkdir(parents=True)
        second.parent.mkdir(parents=True)
        first.write_bytes(b"x" * 4096)
        os.link(first, second)
        if has_other_link:
            os.link(first, tmp_path / "retained.dmp")
        found: list[JunkEntry] = []

        scanner = ScanEngine(FakePlatformAdapter(home_dir=tmp_path))
        result = scanner.scan(custom_paths=[library], on_found=found.append)

        assert_that(result.entries).is_equal_to(found)
        if has_other_link:
            assert_that(result.entries).is_empty()
        else:
            assert_that({entry.path for entry in found}).is_equal_to({first, second})
            assert_that([entry.size_bytes for entry in found]).is_equal_to([0, 0])
            assert_that(ScanResult(entries=found[:1]).total_bytes).is_equal_to(0)
            assert_that(result.total_bytes).is_equal_to(4096)

    def test_cancel_during_publication_of_linked_candidates(self, tmp_path: Path):
        library = tmp_path / "Library"
        game = library / "Game" / "shadercache"
        game.mkdir(parents=True)
        first = game / "first.dmp"
        first.write_bytes(b"x" * 4096)
        os.link(first, game / "second.dmp")
        cancel = threading.Event()

        result = ScanEngine(FakePlatformAdapter(home_dir=tmp_path)).scan(
            custom_paths=[library], cancel=cancel, on_found=lambda _: cancel.set()
        )

        assert_that(result.entries).is_length(1)
        assert_that(result.total_bytes).is_equal_to(0)

    def test_linked_candidates_need_no_callback(self, tmp_path: Path):
        library = tmp_path / "Library"
        cache = library / "Game" / "shadercache"
        cache.mkdir(parents=True)
        first = cache / "first.bin"
        first.write_bytes(b"x" * 4096)
        os.link(first, cache / "second.bin")

        result = ScanEngine(FakePlatformAdapter(home_dir=tmp_path)).scan(custom_paths=[library])

        assert_that(result.entries).is_length(2)
        assert_that(result.total_bytes).is_equal_to(4096)

    def test_zero_allocation_links_are_not_offered(self, tmp_path: Path):
        library = tmp_path / "Library"
        cache = library / "Game" / "shadercache"
        cache.mkdir(parents=True)
        empty = cache / "empty.bin"
        empty.touch()
        os.link(empty, cache / "also-empty.bin")

        result = ScanEngine(FakePlatformAdapter(home_dir=tmp_path)).scan(custom_paths=[library])

        assert_that(result.entries).is_empty()

    def test_skips_candidate_that_changed_after_listing(self, tmp_path: Path):
        custom = tmp_path / "Library"
        redist = custom / "Game" / "_CommonRedist"
        redist.mkdir(parents=True)
        installer = redist / "vcredist.exe"
        write_game_fixture(installer)
        observed = installer.stat()
        write_game_fixture(installer, 4096)
        engine = ScanEngine(FakePlatformAdapter(home_dir=tmp_path))

        with patch("steamcleaner.scanner.engine.walk_file_stats", return_value=iter([(installer, observed)])):
            assert_that(engine.scan(custom_paths=[custom]).entries).is_empty()

    def test_skips_a_file_that_disappears_during_discovery(self, tmp_path: Path):
        custom = tmp_path / "CustomGames"
        redist = custom / "Game" / "_CommonRedist"
        redist.mkdir(parents=True)
        write_game_fixture(redist / "vcredist.exe")
        engine = ScanEngine(FakePlatformAdapter(home_dir=tmp_path))

        with patch("steamcleaner.scanner.engine.locate_entry", side_effect=FileNotFoundError):
            result = engine.scan(custom_paths=[custom])

        assert_that(result.entries).is_empty()

    def test_scans_custom_directory(self, tmp_path: Path):
        custom = tmp_path / "CustomGames"
        game = custom / "MyGame" / "_CommonRedist"
        game.mkdir(parents=True)
        write_game_fixture(game / "vcredist.exe")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        result = engine.scan(custom_paths=[custom])
        assert_that(any(entry.client_name == "Custom" for entry in result.entries)).is_true()
        assert_that(any(entry.path.name == "vcredist.exe" for entry in result.entries)).is_true()

    def test_custom_entry_is_sized_by_allocation(self, tmp_path: Path):
        redist = tmp_path / "CustomGames" / "MyGame" / "_CommonRedist"
        redist.mkdir(parents=True)
        installer = redist / "vcredist.exe"
        write_game_fixture(installer, 100_000)
        platform = FakePlatformAdapter(home_dir=tmp_path)
        platform.set_allocated_bytes(installer, 8192)

        result = ScanEngine(platform, ExclusionRegistry()).scan(custom_paths=[tmp_path / "CustomGames"])

        custom_sizes = {entry.path: entry.size_bytes for entry in result.entries if entry.client_name == "Custom"}
        assert_that(custom_sizes).is_equal_to({installer: 8192})

    def test_custom_entry_that_frees_nothing_is_dropped(self, tmp_path: Path):
        redist = tmp_path / "CustomGames" / "MyGame" / "_CommonRedist"
        redist.mkdir(parents=True)
        installer = redist / "vcredist.exe"
        write_game_fixture(installer)
        os.link(installer, tmp_path / "kept_elsewhere.exe")
        kept = redist / "vc_redist.x86.exe"
        write_game_fixture(kept)

        engine = ScanEngine(FakePlatformAdapter(home_dir=tmp_path), ExclusionRegistry())
        result = engine.scan(custom_paths=[tmp_path / "CustomGames"])

        custom_paths = [entry.path for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_paths).is_equal_to([kept])

    def test_skips_nonexistent_custom_path(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        result = engine.scan(custom_paths=[tmp_path / "nonexistent"])
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_equal_to([])

    def test_custom_path_progress_callback(self, tmp_path: Path):
        custom = tmp_path / "MyLibrary"
        game = custom / "SomeGame" / "redist"
        game.mkdir(parents=True)
        write_game_fixture(game / "vcredist.exe")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        messages: list[str] = []
        engine.scan(progress=lambda msg, count: messages.append(msg), custom_paths=[custom])
        assert_that(any("MyLibrary" in msg for msg in messages)).is_true()

    def test_custom_path_skips_non_matching(self, tmp_path: Path):
        custom = tmp_path / "Library"
        game = custom / "MyGame" / "gamedata"
        game.mkdir(parents=True)
        (game / "save.dat").write_bytes(b"\x00" * 256)

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        result = engine.scan(custom_paths=[custom])
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_equal_to([])

    @pytest.mark.parametrize("filename", ["cache.bin", "shaders.cab"])
    def test_custom_path_still_finds_shader_cache_files(self, tmp_path: Path, filename: str):
        custom = tmp_path / "Library"
        cache = custom / "Game" / "shadercache" / filename
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"shader cache")

        result = ScanEngine(FakePlatformAdapter(home_dir=tmp_path)).scan(custom_paths=[custom])

        assert_that([(entry.path, entry.category) for entry in result.entries]).is_equal_to(
            [(cache, JunkCategory.SHADER_CACHE)]
        )

    def test_custom_path_cancel(self, tmp_path: Path):
        custom = tmp_path / "Library"
        for i in range(10):
            game = custom / f"Game{i}" / "_CommonRedist"
            game.mkdir(parents=True)
            write_game_fixture(game / "vcredist.exe")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        cancel = threading.Event()
        cancel.set()
        result = engine.scan(custom_paths=[custom], cancel=cancel)
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_equal_to([])

    def test_custom_path_cancel_after_first_entry_skips_rest(self, tmp_path: Path):
        custom = tmp_path / "Library"
        for game_name in ("GameA", "GameB"):
            redist = custom / game_name / "_CommonRedist"
            redist.mkdir(parents=True)
            write_game_fixture(redist / "dxsetup.exe")
            write_game_fixture(redist / "vcredist.exe")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        cancel = threading.Event()
        result = engine.scan(on_found=lambda entry: cancel.set(), custom_paths=[custom], cancel=cancel)
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_length(1)

    def test_custom_path_respects_exclusions(self, tmp_path: Path):
        custom = tmp_path / "Library"
        game = custom / "MyGame" / "_CommonRedist"
        game.mkdir(parents=True)
        target = game / "vcredist.exe"
        write_game_fixture(target)

        exclusions = ExclusionRegistry()
        exclusions.add("MyGame", "test exclusion")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, exclusions)
        result = engine.scan(custom_paths=[custom])
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_equal_to([])

    def test_custom_path_on_found_callback(self, tmp_path: Path):
        custom = tmp_path / "Library"
        game = custom / "MyGame" / "_CommonRedist"
        game.mkdir(parents=True)
        write_game_fixture(game / "vcredist.exe")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        found: list[JunkEntry] = []
        engine.scan(on_found=lambda entry: found.append(entry), custom_paths=[custom])
        custom_found = [entry for entry in found if entry.client_name == "Custom"]
        assert_that(custom_found).is_not_empty()

    def test_custom_path_skips_files_in_root(self, tmp_path: Path):
        custom = tmp_path / "Library"
        custom.mkdir()
        (custom / "readme.txt").write_bytes(b"data")

        platform = FakePlatformAdapter(home_dir=tmp_path)
        engine = ScanEngine(platform, ExclusionRegistry())
        result = engine.scan(custom_paths=[custom])
        custom_entries = [entry for entry in result.entries if entry.client_name == "Custom"]
        assert_that(custom_entries).is_equal_to([])


class TestScanEngineChecksAnEntryAgain:
    @staticmethod
    def _make_library_with_a_leftover(tmp_path: Path) -> tuple[ScanEngine, JunkEntry]:
        library = tmp_path / "Steam"
        for directory_name in ("Installed Game", "Old Game"):
            game_dir = library / "steamapps" / "common" / directory_name
            game_dir.mkdir(parents=True)
            (game_dir / "data.bin").write_bytes(b"\x00" * 3000)
        write_app_manifest(library, 10, "Installed Game")
        engine = ScanEngine(FakePlatformAdapter(install_path=library, home_dir=tmp_path), ExclusionRegistry())
        (leftover,) = (entry for entry in engine.scan().entries if entry.category is JunkCategory.LEFTOVER)
        return engine, leftover

    def test_entry_stands_while_its_client_would_still_offer_it(self, tmp_path: Path):
        engine, leftover = self._make_library_with_a_leftover(tmp_path)

        assert_that(engine.still_offers(leftover)).is_true()

    def test_entry_falls_once_its_client_would_not_offer_it(self, tmp_path: Path):
        engine, leftover = self._make_library_with_a_leftover(tmp_path)

        write_app_manifest(tmp_path / "Steam", 20, "Old Game")

        assert_that(engine.still_offers(leftover)).is_false()

    @pytest.mark.parametrize("client_name", ["Custom", "Epic Games"], ids=["no-client", "another-client"])
    def test_steam_may_protect_a_path_reported_by_another_source(self, tmp_path: Path, client_name: str):
        engine, leftover = self._make_library_with_a_leftover(tmp_path)

        write_app_manifest(tmp_path / "Steam", 20, "Old Game")

        assert_that(engine.still_offers(replace(leftover, client_name=client_name))).is_false()

    def test_other_category_cannot_delete_a_whole_steam_game(self, tmp_path: Path):
        engine, leftover = self._make_library_with_a_leftover(tmp_path)
        candidate = replace(leftover, category=JunkCategory.SHADER_CACHE, client_name="Custom")

        assert_that(engine.still_offers(candidate)).is_false()

    def test_custom_scan_cannot_bypass_steam_installer_protection(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        library = tmp_path / "Steam"
        common = library / "steamapps" / "common"
        manifest = library / "steamapps" / "appmanifest_1.acf"
        manifest.write_text(
            '"AppState" { "installdir" "TestGame" "InstallScripts" { "1" "install.vdf" } }', encoding="utf-8"
        )
        scanner = ScanEngine(platform)
        (entry,) = scanner.scan(custom_paths=[common]).entries
        (common / "TestGame" / "install.vdf").write_text(
            r'"InstallScript" { "Run Process" { "Setup" { "process 1" "%INSTALLDIR%\_CommonRedist\vcredist.exe" } } }',
            encoding="utf-8",
        )
        custom_copy = replace(entry, client_name="Custom")
        result = CleanEngine(use_trash=False, platform=platform, still_offered=scanner.still_offers).clean(
            ScanResult(entries=[entry, custom_copy])
        )

        assert_that(entry.path).exists()
        assert_that(result.skipped).is_equal_to(2)

    def test_custom_scan_keeps_a_confirmed_package_when_steam_completion_is_missing(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        platform.set_registry_dword("HKLM", r"Software\SteamCleanerTest\Games\1", "Setup", 0)
        common = tmp_path / "Steam" / "steamapps" / "common"

        assert_that(ScanEngine(platform).scan(custom_paths=[common]).entries).is_empty()

    def test_revalidates_steam_evidence_after_trash_refusal(self, tmp_path: Path):
        scanner, leftover = self._make_library_with_a_leftover(tmp_path)
        platform = FakePlatformAdapter(install_path=tmp_path / "Steam")

        def refuse_after_library_appears(path: Path) -> bool:
            nested = path / "backup" / "steamapps"
            nested.mkdir(parents=True)
            (nested / "appmanifest_42.acf").touch()
            raise TrashRefusedError

        cleaner = CleanEngine(platform=platform, still_offered=scanner.still_offers, delete_for_good=[leftover.path])
        with patch.object(platform, "send_to_trash", side_effect=refuse_after_library_appears):
            result = cleaner.clean(ScanResult(entries=[leftover]))

        assert_that(leftover.path / "backup" / "steamapps" / "appmanifest_42.acf").exists()
        assert_that(result.errors[0]).contains("no longer confirmed as junk")

    def test_steam_evidence_is_checked_after_the_tree_walk(self, tmp_path: Path):
        scanner, leftover = self._make_library_with_a_leftover(tmp_path)
        backup = leftover.path / "backup" / "steamapps"
        backup.mkdir(parents=True)
        manifest = backup / "appmanifest_42.acf"
        cleaner = CleanEngine(use_trash=False, still_offered=scanner.still_offers)
        verify = cleaner._verify_tree

        def verify_then_add_manifest(entry, location):
            verify(entry, location)
            manifest.touch()

        with patch.object(cleaner, "_verify_tree", side_effect=verify_then_add_manifest):
            result = cleaner.clean(ScanResult(entries=[leftover]))

        assert_that(manifest).exists()
        assert_that(result.errors[0]).contains("no longer confirmed as junk")

    def test_outer_steam_library_can_protect_file_under_an_inner_library(self, tmp_path: Path):
        library = tmp_path / "Steam"
        outer_game = library / "steamapps" / "common" / "Host"
        inner = outer_game / "backup"
        common = inner / "steamapps" / "common"
        installer = common / "Guest" / "_CommonRedist" / "vcredist.exe"
        installer.parent.mkdir(parents=True)
        write_game_fixture(installer)
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        record_completed_steam_step(platform, inner, installer, 2)
        write_app_manifest(library, 1, "Host", install_script="install.vdf")
        scanner = ScanEngine(platform)
        (entry,) = scanner.scan(custom_paths=[common]).entries

        (outer_game / "install.vdf").write_text(
            '"InstallScript" { "Run Process" { "Setup" { "process 1" '
            r'"%INSTALLDIR%\backup\steamapps\common\Guest\_CommonRedist\vcredist.exe" } } }',
            encoding="utf-8",
        )

        result = CleanEngine(use_trash=False, platform=platform, still_offered=scanner.still_offers).clean(
            ScanResult(entries=[entry])
        )

        assert_that(installer).exists()
        assert_that(result.skipped).is_equal_to(1)

        (library / "steamapps" / "libraryfolders.vdf").write_text(
            serialize_vdf({"libraryfolders": {"1": {"path": str(inner)}}}), encoding="utf-8"
        )
        raw_steam = SteamClient(platform, ExclusionRegistry())
        assert_that([(candidate.path, candidate.category) for candidate in raw_steam.scan_safe()]).is_equal_to(
            [(installer, JunkCategory.INSTALLER)]
        )
        reported = []
        assert_that(scanner.scan(on_found=reported.append).entries).is_empty()
        assert_that(reported).is_empty()

    @pytest.mark.parametrize(
        "spelling",
        [
            "plain",
            "dotdot",
            "lexical-alias",
            pytest.param("alias", marks=pytest.mark.skipif(os.name == "nt", reason="POSIX symlink traversal")),
        ],
    )
    def test_relative_legacy_entry_is_checked_against_its_steam_library(self, tmp_path: Path, monkeypatch, spelling):
        platform = _make_steam_tree(tmp_path)
        library = tmp_path / "Steam"
        common = library / "steamapps" / "common"
        manifest = library / "steamapps" / "appmanifest_1.acf"
        manifest.write_text(
            '"AppState" { "installdir" "TestGame" "InstallScripts" { "1" "install.vdf" } }', encoding="utf-8"
        )
        scanner = ScanEngine(platform)
        (entry,) = scanner.scan().entries
        (common / "TestGame" / "install.vdf").write_text(
            r'"InstallScript" { "Run Process" { "Setup" { "process 1" "%INSTALLDIR%\_CommonRedist\vcredist.exe" } } }',
            encoding="utf-8",
        )
        if spelling == "dotdot":
            (common.parent / "compatdata").mkdir()
            monkeypatch.chdir(common.parent)
            relative = Path("compatdata") / ".." / entry.path.relative_to(common.parent)
        elif spelling == "alias":
            target = common / "redirect"
            target.mkdir()
            (tmp_path / "alias").symlink_to(target, target_is_directory=True)
            monkeypatch.chdir(tmp_path)
            relative = Path("alias") / ".." / entry.path.relative_to(common)
        elif spelling == "lexical-alias":
            game = common / "TestGame"
            external = game.rename(tmp_path / "external")
            game.symlink_to(external, target_is_directory=True)
            monkeypatch.chdir(common)
            relative = entry.path.relative_to(common)
        else:
            monkeypatch.chdir(common)
            relative = entry.path.relative_to(common)
        legacy = replace(entry, path=relative, category=JunkCategory.SHADER_CACHE, game_root=None, location=None)
        assert_that(scanner.still_offers(legacy)).is_false()
        result = CleanEngine(use_trash=False, still_offered=scanner.still_offers).clean(ScanResult(entries=[legacy]))

        assert_that(entry.path).exists()
        assert_that(result.skipped).is_equal_to(1)

    def test_whole_steam_common_directory_is_never_a_cleanup_candidate(self, tmp_path: Path):
        scanner, leftover = self._make_library_with_a_leftover(tmp_path)
        entire_library = replace(
            leftover,
            path=leftover.path.parent,
            category=JunkCategory.SHADER_CACHE,
            client_name="Custom",
            game_root=None,
            location=None,
        )
        assert_that(scanner.still_offers(entire_library)).is_false()
        result = CleanEngine(use_trash=False, still_offered=scanner.still_offers).clean(
            ScanResult(entries=[entire_library])
        )

        assert_that(leftover.path / "data.bin").exists()
        assert_that(result.skipped).is_equal_to(1)

    def test_does_not_delete_when_steam_manifests_cannot_be_listed(self, tmp_path: Path):
        platform = _make_steam_tree(tmp_path)
        scanner = ScanEngine(platform)
        (entry,) = scanner.scan().entries
        steamapps = tmp_path / "Steam" / "steamapps"
        list_directory = Path.iterdir

        def deny_manifests(directory):
            if directory == steamapps:
                raise PermissionError("cannot list Steam manifests")
            return list_directory(directory)

        with patch.object(Path, "iterdir", deny_manifests):
            result = CleanEngine(use_trash=False, still_offered=scanner.still_offers).clean(ScanResult(entries=[entry]))

        assert_that(entry.path).exists()
        assert_that(result.skipped).is_equal_to(1)
