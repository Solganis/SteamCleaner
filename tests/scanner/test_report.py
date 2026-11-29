from dataclasses import replace
from unittest.mock import patch

import pytest
from assertpy import assert_that
from helpers import (
    FakePlatformAdapter,
    ListedEntriesClient,
    backup_test_platform,
    steam_appinfo_payload,
    write_app_manifest,
    write_steam_appinfo,
)

from steamcleaner.cleaner.save_backups import SaveBackupStore
from steamcleaner.clients.registry import ClientRegistry
from steamcleaner.clients.steam import SteamBackupGameMismatchError, SteamClient
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.scanner.engine import ScanEngine
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.utils.config import get_value
from steamcleaner.utils.fs import list_subdirs, locate_entry


def test_scan_groups_steam_metadata_and_reports_missing_library(tmp_path):
    steam = tmp_path / "Steam"
    stale = tmp_path / "Unavailable"
    game = steam / "steamapps" / "common" / "lunar_core"
    game.mkdir(parents=True)
    (game / "fault.dmp").write_bytes(b"dump")
    manifest = write_app_manifest(steam, 138, game.name)
    data = manifest.read_text(encoding="utf-8")
    manifest.write_text(data.replace('"installdir"', '"name" "Lunar Quest" "installdir"'), encoding="utf-8")
    manifests = steam / "steamapps"
    (manifests / "appmanifest_unknown.acf").write_text("", encoding="utf-8")
    shader = manifests / "shadercache" / "138"
    shader.mkdir(parents=True)
    (shader / "cache.bin").write_bytes(b"cache")
    library_name = stale.as_posix()
    (manifests / "libraryfolders.vdf").write_text(f'"libraryfolders" {{ "0" "{library_name}" }}', encoding="utf-8")

    scanner = ScanEngine(FakePlatformAdapter(home_dir=tmp_path, install_path=steam))
    scope = scanner.discover_scope()
    steam_source = next(source for source in scope.sources if source.name == "Steam")
    assert_that(steam_source.libraries).contains_only(steam)
    assert_that(steam_source.games).contains_only(game)
    assert_that(scope.issues).contains_key(stale)
    assert_that(scope.incomplete).is_true()

    result = scanner.scan()
    dump = result.by_category()[JunkCategory.CRASH_DUMP][0]
    cache = result.by_category()[JunkCategory.SHADER_CACHE][0]
    assert_that(dump.game).is_equal_to(cache.game)
    assert dump.game is not None
    assert_that((dump.game.name, dump.game.app_id, dump.game.library)).is_equal_to(("Lunar Quest", "138", steam))
    assert_that(next(source for source in scanner.report.sources if source.name == "Steam").state).is_equal_to(
        "partial"
    )


@pytest.mark.parametrize("failure_stage", ["installation", "discovery", "scan"])
def test_scan_reports_source_errors(tmp_path, failure_stage):
    adapter = FakePlatformAdapter(home_dir=tmp_path)
    cache = tmp_path / "launcher.dmp"
    cache.write_bytes(b"dump")
    entry = JunkEntry(path=cache, category=JunkCategory.CRASH_DUMP, size_bytes=4, client_name="Test", is_shared=True)
    client = ListedEntriesClient(adapter, ExclusionRegistry(), [entry])
    scanner = ScanEngine(adapter)
    method = {"installation": "is_installed", "discovery": "game_install_paths", "scan": "scan_safe"}[failure_stage]
    with (
        patch.object(ClientRegistry, "create_all", return_value=iter([client])),
        patch.object(client, method, side_effect=PermissionError("unavailable")),
    ):
        assert_that([item.path for item in scanner.scan().entries]).is_equal_to(
            [cache] if failure_stage == "discovery" else []
        )
    source = scanner.report.sources[0]
    assert_that(source.state).is_equal_to("unavailable" if failure_stage == "installation" else "partial")
    assert_that(scanner.report.incomplete).is_true()


def test_directory_permission_error_is_returned_as_a_skipped_path(tmp_path):
    adapter = FakePlatformAdapter(home_dir=tmp_path)
    client = ListedEntriesClient(adapter, ExclusionRegistry(), [])
    scanner = ScanEngine(adapter)

    def inspect_paths():
        with patch("steamcleaner.utils.fs.os.scandir", side_effect=PermissionError("blocked")):
            return list_subdirs(tmp_path)

    with (
        patch.object(ClientRegistry, "create_all", return_value=iter([client])),
        patch.object(client, "game_install_paths", side_effect=inspect_paths),
    ):
        report = scanner.discover_scope()
    assert_that(report.issues).is_equal_to({tmp_path: "blocked"})
    assert_that(scanner.report.incomplete).is_true()


def test_backup_app_id_rechecks_source_identity_and_title(tmp_path):
    steam = tmp_path / "Steam"
    game = steam / "steamapps" / "common" / "Game Folder"
    game.mkdir(parents=True)
    manifest = write_app_manifest(steam, 138, game.name)
    client = SteamClient(FakePlatformAdapter(home_dir=tmp_path, install_path=steam), ExclusionRegistry())
    target = client.backup_target(138, game.name)
    assert_that(client.installed_title(138, target)).is_equal_to(game.name)
    assert_that(client.backup_target).raises(SteamBackupGameMismatchError).when_called_with(138, "Another Folder")

    write_steam_appinfo(steam / "appcache", {138: steam_appinfo_payload("Legacy Path", "Game")})
    assert_that(client.backup_target(138, "Legacy Path")).is_equal_to(target)
    data = manifest.read_text(encoding="utf-8")
    manifest.write_text(data.replace('"installdir"', '"name" "Displayed Name" "installdir"'), encoding="utf-8")
    assert_that(client.installed_title(138, target)).is_equal_to("Displayed Name")

    write_steam_appinfo(steam / "appcache", {139: steam_appinfo_payload("Legacy Path", "Other")})
    assert_that(client.backup_target).raises(SteamBackupGameMismatchError).when_called_with(138, "Legacy Path")
    assert_that(client.backup_target).raises(SteamBackupGameMismatchError).when_called_with(
        138, "Legacy Path", archived_app_id=138
    )


@pytest.mark.parametrize("stat_error", [PermissionError, FileNotFoundError])
def test_archive_catalog_keeps_unreadable_items_and_can_read_verified_contents(tmp_path, stat_error):
    source = tmp_path / "Game"
    source.mkdir()
    save = source / "profile.sav"
    save.write_bytes(b"save")
    store = SaveBackupStore(tmp_path / "store", backup_test_platform(tmp_path))
    directory = locate_entry(source)
    plan = store.review(directory).approve("138", ".")
    assert_that(store.backup(plan, directory)).is_true()
    archive = store.archives()[0]
    path = archive.location.resolved_path
    assert_that(archive.size_bytes).is_equal_to(path.stat().st_size)
    assert_that([part.as_posix() for part in store.archive_files(archive)]).is_equal_to([save.name])
    unlisted = replace(archive.location, resolved_path=path.with_name("export.zip"))
    assert_that(replace(archive, location=unlisted).short_id).is_equal_to("export")
    path_type = type(path)
    read_stat = path_type.stat
    is_file = path_type.is_file

    def stat_or_refuse(candidate, *args, **kwargs):
        if candidate == path:
            raise stat_error("Archive metadata unavailable")
        return read_stat(candidate, *args, **kwargs)

    def hides_stat_error(candidate, *args, **kwargs):
        return candidate != path and is_file(candidate, *args, **kwargs)

    with (
        patch.object(path_type, "stat", autospec=True, side_effect=stat_or_refuse),
        patch.object(path_type, "is_file", autospec=True, side_effect=hides_stat_error),
    ):
        assert_that(store.catalog()).is_equal_to(([], [path] if stat_error is PermissionError else []))
    path.write_bytes(b"corrupted")
    assert_that(store.catalog()).is_equal_to(([], [path]))


def test_get_value_accepts_native_toml_boolean_settings(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[clean]\nuse_trash = true\ndry_run = false\n", encoding="utf-8")
    with patch("steamcleaner.utils.config._config_path", return_value=config):
        assert_that(get_value("clean", "use_trash")).is_equal_to("true")
        assert_that(get_value("clean", "dry_run")).is_equal_to("false")
