import threading
from typing import TYPE_CHECKING
from unittest.mock import patch

from assertpy import assert_that
from helpers import write_game_fixture, write_redistributable_fixture

from steamcleaner.clients.shared import (
    scan_cache_dir,
    scan_game,
    scan_launcher_logs,
)
from steamcleaner.models.junk import JunkCategory
from steamcleaner.utils.installers import redistributable_label

if TYPE_CHECKING:
    from pathlib import Path


class TestScanGame:
    def test_known_installer_directory_helps_find_a_renamed_package(self, tmp_path: Path):
        directory = tmp_path / "OtherRedist"
        directory.mkdir()
        installer = directory / "installer-payload.exe"
        write_redistributable_fixture(installer, original="vc_redist.x64.exe")

        entries = list(scan_game(tmp_path, "TestClient", lambda: False))

        assert_that([entry.path for entry in entries]).is_equal_to([installer])

    def test_skips_candidate_that_disappears_after_reading_its_metadata(self, tmp_path: Path):
        installer = tmp_path / "support" / "vcredist.exe"
        installer.parent.mkdir()
        write_game_fixture(installer)

        def identify_then_remove(path: Path) -> str | None:
            label = redistributable_label(path)
            assert_that(label).is_equal_to("Visual C++ Redistributable")
            path.unlink()
            return label

        with patch("steamcleaner.clients.shared.redistributable_label", side_effect=identify_then_remove) as probe:
            assert_that(list(scan_game(tmp_path, "TestClient", lambda: False))).is_empty()
        probe.assert_called_once_with(installer)

    def test_skips_replaced_log_even_when_its_size_matches(self, tmp_path: Path):
        log = tmp_path / "game.log"
        size = 1024 * 1024
        log.write_bytes(b"o" * size)
        observed = log.stat()
        log.rename(log.with_suffix(".old"))
        log.write_bytes(b"n" * size)

        with patch("steamcleaner.clients.shared.walk_file_stats", return_value=iter([(log, observed)])):
            assert_that(list(scan_game(tmp_path, "TestClient", lambda: False))).is_empty()

    def test_finds_crash_dumps(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        (game / "crash.dmp").write_bytes(b"\x00" * 512)
        (game / "mini.mdmp").write_bytes(b"\x00" * 256)
        entries = list(scan_game(game, "TestClient", lambda: False))
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(2)

    def test_skips_empty_dumps(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        (game / "empty.dmp").write_bytes(b"")
        entries = list(scan_game(game, "TestClient", lambda: False))
        assert_that(entries).is_length(0)

    def test_finds_large_logs(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        (game / "output.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(scan_game(game, "TestClient", lambda: False))
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)

    def test_skips_small_logs(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        (game / "debug.log").write_bytes(b"\x00" * 100)
        entries = list(scan_game(game, "TestClient", lambda: False))
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(0)

    def test_support_installer_does_not_make_the_whole_directory_junk(self, tmp_path: Path):
        game = tmp_path / "Game"
        redist = game / "support"
        redist.mkdir(parents=True)
        installer = redist / "vcredist.exe"
        write_game_fixture(installer, 2048)
        (redist / "setup.exe").write_bytes(b"unknown executable")
        (redist / "save.dat").write_bytes(b"save data")
        entries = list(scan_game(game, "TestClient", lambda: False))
        assert_that([(entry.path, entry.category) for entry in entries]).is_equal_to(
            [(installer, JunkCategory.REDISTRIBUTABLE)]
        )

    def test_finds_each_installer_once(self, tmp_path: Path):
        game = tmp_path / "Game"
        redist = game / "_CommonRedist" / "vcredist"
        redist.mkdir(parents=True)
        write_game_fixture(redist / "vc_redist.x64.exe")
        write_game_fixture(redist / "vc_redist.x86.exe")
        sub = game / "_CommonRedist" / "directx"
        sub.mkdir(parents=True)
        write_game_fixture(sub / "dxsetup.exe")
        entries = list(scan_game(game, "TestClient", lambda: False))
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_length(3)
        assert_that({entry.path.name for entry in redist_entries}).is_equal_to(
            {"vc_redist.x64.exe", "vc_redist.x86.exe", "dxsetup.exe"}
        )

    def test_cancel_stops_iteration(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        for index in range(100):
            (game / f"crash_{index}.dmp").write_bytes(b"\x00" * 100)
        cancel = threading.Event()
        cancel.set()
        entries = list(scan_game(game, "TestClient", cancel.is_set))
        assert_that(entries).is_length(0)

    def test_prerequisites_directory_does_not_prove_installer_role(self, tmp_path: Path):
        game = tmp_path / "Game"
        prereq = game / "Prerequisites"
        prereq.mkdir(parents=True)
        (prereq / "EasyAntiCheatSetup.exe").write_bytes(b"\x00" * 4096)
        entries = list(scan_game(game, "Epic Games", lambda: False))
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_empty()

    def test_uses_client_name_in_entries(self, tmp_path: Path):
        game = tmp_path / "Game"
        game.mkdir()
        (game / "crash.dmp").write_bytes(b"\x00" * 100)
        entries = list(scan_game(game, "MyClient", lambda: False))
        assert_that(entries[0].client_name).is_equal_to("MyClient")

    def test_ignores_non_junk_extensions_in_redist(self, tmp_path: Path):
        game = tmp_path / "Game"
        redist = game / "_CommonRedist"
        redist.mkdir(parents=True)
        (redist / "readme.txt").write_bytes(b"\x00" * 1024)
        entries = list(scan_game(game, "TestClient", lambda: False))
        assert_that(entries).is_length(0)

    def test_skips_redist_dir_with_zero_size(self, tmp_path: Path):
        game = tmp_path / "Game"
        redist = game / "_CommonRedist"
        redist.mkdir(parents=True)
        (redist / "vcredist.exe").touch()
        entries = list(scan_game(game, "TestClient", lambda: False))
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_length(0)


class TestScanLauncherLogs:
    def test_skips_a_log_replaced_during_discovery(self, tmp_path: Path):
        log = tmp_path / "launcher.log"
        log.write_bytes(b"o" * 1024)
        observed = log.stat()
        log.rename(log.with_suffix(".old"))
        log.write_bytes(b"n" * 1024)

        with patch("steamcleaner.clients.shared.walk_file_stats", return_value=iter([(log, observed)])):
            found = scan_launcher_logs([tmp_path], "TestClient", lambda: False, "Launcher", log_min_size=1)
            assert_that(list(found)).is_empty()

    def test_finds_large_log_files(self, tmp_path: Path):
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "launcher.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(scan_launcher_logs([logs_dir], "TestClient", lambda: False, "test log"))
        assert_that(entries).is_length(1)
        assert_that(entries[0].category).is_equal_to(JunkCategory.OLD_LOG)
        assert_that(entries[0].game_root).is_equal_to(tmp_path)

    def test_skips_small_log_files(self, tmp_path: Path):
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "small.log").write_bytes(b"\x00" * 100)
        entries = list(scan_launcher_logs([logs_dir], "TestClient", lambda: False, "test log"))
        assert_that(entries).is_length(0)

    def test_skips_nonexistent_dirs(self, tmp_path: Path):
        entries = list(scan_launcher_logs([tmp_path / "nope"], "TestClient", lambda: False, "test log"))
        assert_that(entries).is_length(0)

    def test_uses_explicit_game_root(self, tmp_path: Path):
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "launcher.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        custom_root = tmp_path / "custom"
        custom_root.mkdir()
        entries = list(scan_launcher_logs([logs_dir], "TestClient", lambda: False, "test log", game_root=custom_root))
        assert_that(entries[0].game_root).is_equal_to(custom_root)

    def test_cancel_stops_iteration(self, tmp_path: Path):
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        for index in range(10):
            (logs_dir / f"log_{index}.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        cancel = threading.Event()
        cancel.set()
        entries = list(scan_launcher_logs([logs_dir], "TestClient", cancel.is_set, "test log"))
        assert_that(entries).is_length(0)


class TestScanCacheDir:
    def test_yields_entry_for_nonempty_dir(self, tmp_path: Path):
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / "data.bin").write_bytes(b"\x00" * 1024)
        entries = list(
            scan_cache_dir(
                cache,
                JunkCategory.SHADER_CACHE,
                "TestClient",
                "test cache",
                lambda: False,
            )
        )
        assert_that(entries).is_length(1)
        assert_that(entries[0].category).is_equal_to(JunkCategory.SHADER_CACHE)
        assert_that(entries[0].size_bytes).is_equal_to(1024)
        assert_that(entries[0].game_root).is_equal_to(tmp_path)

    def test_skips_nonexistent_dir(self, tmp_path: Path):
        entries = list(
            scan_cache_dir(
                tmp_path / "nope",
                JunkCategory.SHADER_CACHE,
                "TestClient",
                "test",
                lambda: False,
            )
        )
        assert_that(entries).is_length(0)

    def test_skips_empty_dir(self, tmp_path: Path):
        cache = tmp_path / "cache"
        cache.mkdir()
        entries = list(
            scan_cache_dir(
                cache,
                JunkCategory.SHADER_CACHE,
                "TestClient",
                "test",
                lambda: False,
            )
        )
        assert_that(entries).is_length(0)

    def test_skips_when_cancelled(self, tmp_path: Path):
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / "data.bin").write_bytes(b"\x00" * 1024)
        cancel = threading.Event()
        cancel.set()
        entries = list(
            scan_cache_dir(
                cache,
                JunkCategory.SHADER_CACHE,
                "TestClient",
                "test",
                cancel.is_set,
            )
        )
        assert_that(entries).is_length(0)

    def test_uses_explicit_game_root(self, tmp_path: Path):
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / "data.bin").write_bytes(b"\x00" * 512)
        custom_root = tmp_path / "root"
        custom_root.mkdir()
        entries = list(
            scan_cache_dir(
                cache,
                JunkCategory.CRASH_DUMP,
                "TestClient",
                "test",
                lambda: False,
                game_root=custom_root,
            )
        )
        assert_that(entries[0].game_root).is_equal_to(custom_root)
