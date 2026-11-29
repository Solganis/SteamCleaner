from typing import TYPE_CHECKING

from assertpy import assert_that
from helpers import FakePlatformAdapter, scan_cancelling_after, scan_with_cancel_already_set, write_game_fixture

from steamcleaner.clients.ea_app import EaAppClient
from steamcleaner.models.junk import JunkCategory
from steamcleaner.scanner.exclusions import ExclusionRegistry

if TYPE_CHECKING:
    from pathlib import Path

_REGISTRY_GAMES_PATH = r"SOFTWARE\WOW6432Node\Origin Games"


def _make_ea_env(
    tmp_path: Path,
    games: dict[str, dict[str, list[str]]] | None = None,
    game_dir_name: str = "EA Games",
    ea_desktop_exists: bool = True,
    origin_exists: bool = False,
    registry_games: dict[str, Path] | None = None,
) -> tuple[FakePlatformAdapter, EaAppClient]:
    home = tmp_path / "home"
    appdata_local = home / ".local" / "share"

    if ea_desktop_exists:
        (appdata_local / "Electronic Arts" / "EA Desktop").mkdir(parents=True)

    if origin_exists:
        (appdata_local / "Origin").mkdir(parents=True)

    program_files = tmp_path / "ProgramFiles"
    programdata = tmp_path / "ProgramData"

    if games:
        for game_name, subdirs in games.items():
            game_dir = program_files / game_dir_name / game_name
            game_dir.mkdir(parents=True, exist_ok=True)
            for subdir_name, files in subdirs.items():
                subdir = game_dir / subdir_name if subdir_name else game_dir
                subdir.mkdir(parents=True, exist_ok=True)
                for filename in files:
                    write_game_fixture(subdir / filename)

    platform = FakePlatformAdapter(
        home_dir=home,
        program_files_dirs=[program_files],
        programdata_dir=programdata,
    )

    if registry_games:
        content_ids = []
        for content_id, install_path in registry_games.items():
            content_ids.append(content_id)
            platform.set_registry("HKLM", rf"{_REGISTRY_GAMES_PATH}\{content_id}", "Install Dir", str(install_path))
        platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, content_ids)

    return platform, EaAppClient(platform, ExclusionRegistry())


class TestEaAppDetection:
    def test_not_installed(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = EaAppClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_false()

    def test_installed_ea_desktop(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        assert_that(client.is_installed()).is_true()

    def test_installed_origin_legacy(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, ea_desktop_exists=False, origin_exists=True)
        assert_that(client.is_installed()).is_true()

    def test_name(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = EaAppClient(platform, ExclusionRegistry())
        assert_that(client.name).is_equal_to("EA App")


class TestEaGameDiscovery:
    def test_discovers_from_ea_games_dir(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"Battlefield 2042": {"": []}})
        paths = client.game_install_paths()
        assert_that(any(path.name == "Battlefield 2042" for path in paths)).is_true()

    def test_discovers_from_origin_games_dir(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"Mass Effect": {"": []}}, game_dir_name="Origin Games")
        paths = client.game_install_paths()
        assert_that(any(path.name == "Mass Effect" for path in paths)).is_true()

    def test_discovers_from_registry(self, tmp_path: Path):
        game_dir = tmp_path / "CustomGames" / "FIFA"
        game_dir.mkdir(parents=True)
        _platform, client = _make_ea_env(tmp_path, registry_games={"OFB-EAST:109552639": game_dir})
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_registry_nonexistent_path_skipped(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, registry_games={"OFB-EAST:12345": tmp_path / "nonexistent"})
        paths = client.game_install_paths()
        assert_that(paths).is_length(0)

    def test_registry_missing_install_dir_value_skipped(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        _platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, ["OFB-EAST:0"])
        assert_that(client.game_install_paths()).is_length(0)

    def test_no_duplicate_paths(self, tmp_path: Path):
        platform, client = _make_ea_env(tmp_path, games={"Battlefield 2042": {"": []}})
        game_path = tmp_path / "ProgramFiles" / "EA Games" / "Battlefield 2042"
        platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, ["bf2042"])
        platform.set_registry("HKLM", rf"{_REGISTRY_GAMES_PATH}\bf2042", "Install Dir", str(game_path))
        paths = client.game_install_paths()
        assert_that(paths.count(game_path)).is_equal_to(1)


class TestEaRedistScan:
    def test_finds_common_redist(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={"Battlefield 2042": {"_CommonRedist": ["vcredist.exe", "dxsetup.cab"]}},
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that([entry.path.name for entry in redist]).is_equal_to(["vcredist.exe"])
        assert_that({entry.size_bytes for entry in redist}).is_equal_to({1024})
        assert_that({entry.client_name for entry in redist}).is_equal_to({"EA App"})

    def test_keeps_unknown_program_in_installer_dir(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={"NFS Heat": {"__Installer": ["installerdata.xml", "setup.exe"]}},
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_empty()

    def test_ignores_non_junk_extensions(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={"NFS Heat": {"__Installer": ["installerdata.xml", "readme.txt"]}},
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_length(0)

    def test_finds_installers_in_nested_directories(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={
                "Battlefield 2042": {
                    "__Installer": ["vcredist.exe"],
                    "__Installer/directx/redist": ["dxsetup.exe"],
                },
            },
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_length(2)
        assert_that({entry.path.name for entry in redist}).is_equal_to({"vcredist.exe", "dxsetup.exe"})


class TestEaDumpScan:
    def test_finds_crash_dumps(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"NFS Heat": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "EA Games" / "NFS Heat"
        (game_dir / "crash.dmp").write_bytes(b"\x00" * 512)
        (game_dir / "mini.mdmp").write_bytes(b"\x00" * 256)
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(2)

    def test_ignores_zero_size_dumps(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"NFS Heat": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "EA Games" / "NFS Heat"
        (game_dir / "empty.dmp").write_bytes(b"")
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(0)


class TestEaLogScan:
    def test_finds_large_game_logs(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"NFS Heat": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "EA Games" / "NFS Heat"
        (game_dir / "output.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)

    def test_ignores_small_game_logs(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"NFS Heat": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "EA Games" / "NFS Heat"
        (game_dir / "small.log").write_bytes(b"\x00" * 100)
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(0)

    def test_finds_ea_desktop_launcher_logs(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        logs_dir = tmp_path / "home" / ".local" / "share" / "Electronic Arts" / "EA Desktop" / "Logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "EADesktop.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)
        assert_that(logs[0].description).is_equal_to("EA App launcher log")

    def test_finds_programdata_logs(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        logs_dir = tmp_path / "ProgramData" / "EA Desktop" / "Logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "EABackgroundService.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)

    def test_ignores_small_launcher_logs(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        logs_dir = tmp_path / "home" / ".local" / "share" / "Electronic Arts" / "EA Desktop" / "Logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "small.log").write_bytes(b"\x00" * 100)
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(0)


class TestEaLauncherCache:
    def test_finds_ea_desktop_cache(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        cache_dir = tmp_path / "home" / ".local" / "share" / "EADesktop" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "data.bin").write_bytes(b"\x00" * 4096)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(1)
        assert_that(cache[0].description).is_equal_to("EADesktop cache")

    def test_finds_ea_launch_helper_cache(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        cache_dir = tmp_path / "home" / ".local" / "share" / "EALaunchHelper" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "qml.cache").write_bytes(b"\x00" * 2048)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(1)
        assert_that(cache[0].description).is_equal_to("EALaunchHelper cache")

    def test_finds_both_caches(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        appdata = tmp_path / "home" / ".local" / "share"
        for dir_name in ("EADesktop", "EALaunchHelper"):
            cache_dir = appdata / dir_name / "cache"
            cache_dir.mkdir(parents=True)
            (cache_dir / "data.bin").write_bytes(b"\x00" * 1024)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(2)

    def test_ignores_empty_cache(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        cache_dir = tmp_path / "home" / ".local" / "share" / "EADesktop" / "cache"
        cache_dir.mkdir(parents=True)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(0)


class TestEaUnicode:
    def test_cyrillic_game_name(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={"Игра Тест": {"_CommonRedist": ["vcredist.exe"]}},
        )
        entries = list(client.scan_junk())
        assert_that(entries).is_length(1)

    def test_cjk_game_name(self, tmp_path: Path):
        _platform, client = _make_ea_env(
            tmp_path,
            games={"ゲームテスト": {"redist": ["vcredist.exe"]}},
        )
        entries = list(client.scan_junk())
        assert_that(entries).is_length(1)


class TestEaEdgeCases:
    def test_not_installed_yields_nothing(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = EaAppClient(platform, ExclusionRegistry())
        entries = list(client.scan_junk())
        assert_that(entries).is_equal_to([])

    def test_exe_outside_redist_ignored(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"BF2042": {"Binaries": ["game.exe"]}})
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_length(0)

    def test_empty_game_dir(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"EmptyGame": {"": []}})
        entries = list(client.scan_junk())
        assert_that(entries).is_equal_to([])

    def test_exclusion_filters(self, tmp_path: Path):
        platform, _client = _make_ea_env(
            tmp_path,
            games={"Battlefield 2042": {"_CommonRedist": ["vcredist.exe"]}},
        )
        exclusions = ExclusionRegistry()
        exclusions.add("Battlefield 2042", "test exclusion")
        client_with_excl = EaAppClient(platform, exclusions)
        safe_entries = list(client_with_excl.scan_safe())
        assert_that(safe_entries).is_length(0)

    def test_both_ea_and_origin_dirs_scanned(self, tmp_path: Path):
        home = tmp_path / "home"
        program_files = tmp_path / "ProgramFiles"

        ea_game = program_files / "EA Games" / "BF2042"
        ea_game.mkdir(parents=True)
        redist = ea_game / "_CommonRedist"
        redist.mkdir()
        write_game_fixture(redist / "vcredist.exe")

        origin_game = program_files / "Origin Games" / "MassEffect"
        origin_game.mkdir(parents=True)
        redist2 = origin_game / "_CommonRedist"
        redist2.mkdir()
        write_game_fixture(redist2 / "dxsetup.exe")

        (home / ".local" / "share" / "Electronic Arts" / "EA Desktop").mkdir(parents=True)

        platform = FakePlatformAdapter(
            home_dir=home,
            program_files_dirs=[program_files],
            programdata_dir=tmp_path / "ProgramData",
        )
        client = EaAppClient(platform, ExclusionRegistry())
        entries = list(client.scan_junk())
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_length(2)


def _write_launcher_log_and_cache(tmp_path: Path) -> None:
    appdata = tmp_path / "home" / ".local" / "share"
    logs_dir = appdata / "Electronic Arts" / "EA Desktop" / "Logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "EADesktop.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
    cache_dir = appdata / "EADesktop" / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "data.bin").write_bytes(b"\x00" * 1024)


class TestEaCancel:
    def test_cancel_already_set_skips_games(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path, games={"Battlefield 2042": {"_CommonRedist": ["vcredist.exe"]}})
        assert_that(scan_with_cancel_already_set(client)).is_empty()

    def test_cancel_already_set_skips_launcher_files(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        _write_launcher_log_and_cache(tmp_path)
        assert_that(scan_with_cancel_already_set(client)).is_empty()

    def test_cancel_after_launcher_log_skips_launcher_caches(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        _write_launcher_log_and_cache(tmp_path)
        entries = scan_cancelling_after(client, lambda entry: entry.category == JunkCategory.OLD_LOG)
        assert_that([entry.category for entry in entries]).is_equal_to([JunkCategory.OLD_LOG])

    def test_cancel_after_launch_helper_cache_skips_macos_caches(self, tmp_path: Path):
        _platform, client = _make_ea_env(tmp_path)
        home = tmp_path / "home"
        launch_helper_cache = home / ".local" / "share" / "EALaunchHelper" / "cache"
        launch_helper_cache.mkdir(parents=True)
        (launch_helper_cache / "qml.cache").write_bytes(b"\x00" * 2048)
        macos_cache = home / "Library" / "Caches" / "com.ea.Origin"
        macos_cache.mkdir(parents=True)
        (macos_cache / "data.bin").write_bytes(b"\x00" * 1024)
        entries = scan_cancelling_after(client, lambda entry: entry.description == "EALaunchHelper cache")
        assert_that([entry.description for entry in entries]).is_equal_to(["EALaunchHelper cache"])


class TestEaWinePrefix:
    def test_installed_via_wine_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        (prefix / "Program Files" / "EA Games" / "BF2042").mkdir(parents=True)
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_true()

    def test_installed_via_wine_prefix_origin(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        (prefix / "Program Files (x86)" / "Origin Games" / "MassEffect").mkdir(parents=True)
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_true()

    def test_not_installed_empty_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        prefix.mkdir(parents=True)
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_false()

    def test_discovers_games_from_wine_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files (x86)" / "Origin Games" / "MassEffect"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_discovers_ea_games_from_wine_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files" / "EA Games" / "BF2042"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_scans_junk_in_wine_prefix_game(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files" / "EA Games" / "BF2042"
        redist = game_dir / "_CommonRedist"
        redist.mkdir(parents=True)
        write_game_fixture(redist / "vcredist.exe")
        platform = FakePlatformAdapter(home_dir=tmp_path / "home", wine_prefix_dirs=[prefix])
        client = EaAppClient(platform, ExclusionRegistry())
        entries = list(client.scan_junk())
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_length(1)

    def test_no_duplicate_with_program_files(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files" / "EA Games" / "BF2042"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            program_files_dirs=[prefix / "Program Files"],
            wine_prefix_dirs=[prefix],
        )
        client = EaAppClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths.count(game_dir)).is_equal_to(1)
