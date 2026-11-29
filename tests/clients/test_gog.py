from typing import TYPE_CHECKING

from assertpy import assert_that
from helpers import FakePlatformAdapter, scan_cancelling_after, scan_with_cancel_already_set, write_game_fixture

from steamcleaner.clients.gog import GogClient
from steamcleaner.models.junk import JunkCategory
from steamcleaner.scanner.exclusions import ExclusionRegistry

if TYPE_CHECKING:
    from pathlib import Path

_REGISTRY_GAMES_PATH = r"SOFTWARE\WOW6432Node\GOG.com\Games"


def _make_gog_env(
    tmp_path: Path,
    games: dict[str, dict[str, list[str]]] | None = None,
    game_dir_name: str = "GOG Games",
    galaxy_exists: bool = True,
    registry_games: dict[str, Path] | None = None,
) -> tuple[FakePlatformAdapter, GogClient]:
    home = tmp_path / "home"
    programdata = tmp_path / "ProgramData"
    program_files = tmp_path / "ProgramFiles"

    if galaxy_exists:
        (programdata / "GOG.com" / "Galaxy").mkdir(parents=True)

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
        game_ids = []
        for game_id, install_path in registry_games.items():
            game_ids.append(game_id)
            platform.set_registry("HKLM", rf"{_REGISTRY_GAMES_PATH}\{game_id}", "path", str(install_path))
        platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, game_ids)

    return platform, GogClient(platform, ExclusionRegistry())


class TestGogDetection:
    def test_not_installed(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_false()

    def test_installed(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        assert_that(client.is_installed()).is_true()

    def test_name(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.name).is_equal_to("GOG Galaxy")


class TestGogGameDiscovery:
    def test_discovers_from_gog_games_dir(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"": []}})
        paths = client.game_install_paths()
        assert_that(any(path.name == "Witcher 3" for path in paths)).is_true()

    def test_discovers_from_galaxy_games_dir(self, tmp_path: Path):
        _platform, client = _make_gog_env(
            tmp_path,
            games={"Cyberpunk 2077": {"": []}},
            game_dir_name="GOG Galaxy/Games",
        )
        paths = client.game_install_paths()
        assert_that(any(path.name == "Cyberpunk 2077" for path in paths)).is_true()

    def test_discovers_from_registry(self, tmp_path: Path):
        game_dir = tmp_path / "CustomGames" / "Witcher3"
        game_dir.mkdir(parents=True)
        _platform, client = _make_gog_env(tmp_path, registry_games={"1495134320": game_dir})
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_registry_nonexistent_path_skipped(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, registry_games={"12345": tmp_path / "nonexistent"})
        paths = client.game_install_paths()
        assert_that(paths).is_length(0)

    def test_no_duplicate_paths(self, tmp_path: Path):
        platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"": []}})
        game_path = tmp_path / "ProgramFiles" / "GOG Games" / "Witcher 3"
        platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, ["1495134320"])
        platform.set_registry("HKLM", rf"{_REGISTRY_GAMES_PATH}\1495134320", "path", str(game_path))
        paths = client.game_install_paths()
        assert_that(paths.count(game_path)).is_equal_to(1)

    def test_registry_missing_path_value_skipped(self, tmp_path: Path):
        platform, client = _make_gog_env(tmp_path)
        platform.set_registry_subkeys("HKLM", _REGISTRY_GAMES_PATH, ["123"])
        assert_that(client.game_install_paths()).is_length(0)

    def test_home_gog_games_no_duplicate(self, tmp_path: Path):
        home = tmp_path / "home"
        game_dir = home / "GOG Games" / "Witcher3"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=home, program_files_dirs=[home], programdata_dir=tmp_path / "ProgramData"
        )
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.game_install_paths().count(game_dir)).is_equal_to(1)


class TestGogRedistScan:
    def test_finds_common_redist(self, tmp_path: Path):
        _platform, client = _make_gog_env(
            tmp_path,
            games={"Witcher 3": {"_CommonRedist": ["vcredist.exe", "dxsetup.cab"]}},
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that([entry.path.name for entry in redist]).is_equal_to(["vcredist.exe"])
        assert_that({entry.size_bytes for entry in redist}).is_equal_to({1024})
        assert_that({entry.client_name for entry in redist}).is_equal_to({"GOG Galaxy"})

    def test_ignores_non_junk_extensions(self, tmp_path: Path):
        _platform, client = _make_gog_env(
            tmp_path,
            games={"Witcher 3": {"_CommonRedist": ["readme.txt"]}},
        )
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_length(0)

    def test_exe_outside_redist_ignored(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"bin": ["witcher3.exe"]}})
        entries = list(client.scan_junk())
        redist = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist).is_length(0)


class TestGogDumpScan:
    def test_finds_crash_dumps(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "GOG Games" / "Witcher 3"
        (game_dir / "crash.dmp").write_bytes(b"\x00" * 512)
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(1)

    def test_ignores_zero_size_dumps(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "GOG Games" / "Witcher 3"
        (game_dir / "empty.dmp").write_bytes(b"")
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(0)


class TestGogLogScan:
    def test_finds_large_game_logs(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"": []}})
        game_dir = tmp_path / "ProgramFiles" / "GOG Games" / "Witcher 3"
        (game_dir / "output.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)

    def test_finds_launcher_logs(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        logs_dir = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "galaxy.log").write_bytes(b"\x00" * (1024 * 1024 + 1))
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(1)
        assert_that(logs[0].description).is_equal_to("GOG Galaxy launcher log")

    def test_ignores_small_launcher_logs(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        logs_dir = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "small.log").write_bytes(b"\x00" * 100)
        entries = list(client.scan_junk())
        logs = [entry for entry in entries if entry.category == JunkCategory.OLD_LOG]
        assert_that(logs).is_length(0)


class TestGogCrashdumps:
    def test_finds_crashdumps(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        crashdumps = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "crashdumps"
        crashdumps.mkdir(parents=True)
        (crashdumps / "dump.dmp").write_bytes(b"\x00" * 4096)
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(1)
        assert_that(dumps[0].description).is_equal_to("GOG Galaxy crash dumps")

    def test_ignores_empty_crashdumps(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        crashdumps = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "crashdumps"
        crashdumps.mkdir(parents=True)
        entries = list(client.scan_junk())
        dumps = [entry for entry in entries if entry.category == JunkCategory.CRASH_DUMP]
        assert_that(dumps).is_length(0)


class TestGogWebcache:
    def test_finds_webcache(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        webcache = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "webcache"
        webcache.mkdir(parents=True)
        (webcache / "cache.bin").write_bytes(b"\x00" * 4096)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(1)

    def test_ignores_empty_webcache(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        webcache = tmp_path / "ProgramData" / "GOG.com" / "Galaxy" / "webcache"
        webcache.mkdir(parents=True)
        entries = list(client.scan_junk())
        cache = [entry for entry in entries if entry.category == JunkCategory.LAUNCHER_CACHE]
        assert_that(cache).is_length(0)


class TestGogUnicode:
    def test_cyrillic_game_name(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Ведьмак 3": {"_CommonRedist": ["vcredist.exe"]}})
        entries = list(client.scan_junk())
        assert_that(entries).is_length(1)

    def test_cjk_game_name(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"ゲームテスト": {"redist": ["vcredist.exe"]}})
        entries = list(client.scan_junk())
        assert_that(entries).is_length(1)


class TestGogEdgeCases:
    def test_not_installed_yields_nothing(self, tmp_path: Path):
        platform = FakePlatformAdapter(home_dir=tmp_path)
        client = GogClient(platform, ExclusionRegistry())
        entries = list(client.scan_junk())
        assert_that(entries).is_equal_to([])

    def test_empty_game_dir(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"EmptyGame": {"": []}})
        entries = list(client.scan_junk())
        assert_that(entries).is_equal_to([])

    def test_exclusion_filters(self, tmp_path: Path):
        platform, _client = _make_gog_env(tmp_path, games={"Witcher 3": {"_CommonRedist": ["vcredist.exe"]}})
        exclusions = ExclusionRegistry()
        exclusions.add("Witcher 3", "test exclusion")
        client_with_excl = GogClient(platform, exclusions)
        safe_entries = list(client_with_excl.scan_safe())
        assert_that(safe_entries).is_length(0)


def _write_crashdump_and_webcache(tmp_path: Path) -> None:
    galaxy = tmp_path / "ProgramData" / "GOG.com" / "Galaxy"
    crashdumps = galaxy / "crashdumps"
    crashdumps.mkdir(parents=True)
    (crashdumps / "dump.dmp").write_bytes(b"\x00" * 4096)
    webcache = galaxy / "webcache"
    webcache.mkdir()
    (webcache / "cache.bin").write_bytes(b"\x00" * 4096)


class TestGogCancel:
    def test_cancel_already_set_skips_games(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path, games={"Witcher 3": {"_CommonRedist": ["vcredist.exe"]}})
        assert_that(scan_with_cancel_already_set(client)).is_empty()

    def test_cancel_already_set_skips_launcher_files(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        _write_crashdump_and_webcache(tmp_path)
        assert_that(scan_with_cancel_already_set(client)).is_empty()

    def test_cancel_after_crashdumps_skips_webcache(self, tmp_path: Path):
        _platform, client = _make_gog_env(tmp_path)
        _write_crashdump_and_webcache(tmp_path)
        entries = scan_cancelling_after(client, lambda entry: entry.category == JunkCategory.CRASH_DUMP)
        assert_that([entry.category for entry in entries]).is_equal_to([JunkCategory.CRASH_DUMP])


class TestGogWinePrefix:
    def test_installed_via_wine_prefix_galaxy(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        (prefix / "Program Files (x86)" / "GOG Galaxy" / "Games" / "Witcher3").mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_true()

    def test_installed_via_wine_prefix_gog_games(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        (prefix / "GOG Games" / "Witcher3").mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_true()

    def test_not_installed_empty_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        prefix.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        assert_that(client.is_installed()).is_false()

    def test_discovers_from_galaxy_games_in_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files (x86)" / "GOG Galaxy" / "Games" / "Witcher3"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_discovers_from_gog_games_in_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "GOG Games" / "Witcher3"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_discovers_from_program_files_gog_games_in_prefix(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "Program Files" / "GOG Games" / "Witcher3"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths).contains(game_dir)

    def test_scans_junk_in_wine_prefix_game(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "GOG Games" / "Witcher3"
        redist = game_dir / "_CommonRedist"
        redist.mkdir(parents=True)
        write_game_fixture(redist / "vcredist.exe")
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        entries = list(client.scan_junk())
        redist_entries = [entry for entry in entries if entry.category == JunkCategory.REDISTRIBUTABLE]
        assert_that(redist_entries).is_length(1)

    def test_no_duplicate_with_program_files(self, tmp_path: Path):
        prefix = tmp_path / "wine" / "drive_c"
        game_dir = prefix / "GOG Games" / "Witcher3"
        game_dir.mkdir(parents=True)
        platform = FakePlatformAdapter(
            home_dir=tmp_path / "home",
            programdata_dir=tmp_path / "ProgramData",
            program_files_dirs=[prefix],
            wine_prefix_dirs=[prefix],
        )
        client = GogClient(platform, ExclusionRegistry())
        paths = client.game_install_paths()
        assert_that(paths.count(game_dir)).is_equal_to(1)
