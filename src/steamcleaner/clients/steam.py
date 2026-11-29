import logging
import math
import os
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_ISDIR
from typing import TYPE_CHECKING, Final

from steamcleaner.clients.base import GameClient
from steamcleaner.clients.registry import ClientRegistry
from steamcleaner.clients.shared import scan_cache_dir, scan_game
from steamcleaner.clients.steam_appinfo import suggest_app_identity
from steamcleaner.clients.steam_scripts import (
    InstallerEvidence,
    collect_installer_evidence,
    list_app_manifests,
    read_install_dir,
)
from steamcleaner.models.junk import INSTALLER_CATEGORIES, GameIdentity, JunkCategory, JunkEntry
from steamcleaner.scanner.report import record_scan_issue
from steamcleaner.utils.fs import dir_size, is_gone, list_subdirs, locate_entry, walk_files
from steamcleaner.utils.installers import redistributable_label
from steamcleaner.utils.vdf import load_vdf

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import date

    from steamcleaner.clients.steam_appinfo import SteamAppIdentity
    from steamcleaner.models.junk import EntryLocation
    from steamcleaner.platform.base import PlatformAdapter
    from steamcleaner.scanner.exclusions import ExclusionRegistry

_logger = logging.getLogger(__name__)

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class SteamGameNotInstalledError(OSError):
    pass


class SteamBackupGameMismatchError(OSError):
    pass


def _identify(directory: Path) -> tuple[int, int] | None:
    """Return what a directory is on disk with links followed, or None when nothing is there."""
    try:
        directory_stat = directory.stat()
    except FileNotFoundError:
        return None
    return directory_stat.st_dev, directory_stat.st_ino


def _read_day(file_time: float) -> date | None:
    """Return the UTC day of a file time, or None when it lies past what a calendar holds."""
    try:
        return (_EPOCH + timedelta(seconds=math.floor(file_time))).date()
    except OverflowError:
        return None


def parse_library_folders_vdf(path: Path) -> list[Path]:
    data = load_vdf(path)
    folders = data.get("libraryfolders", {})
    paths: list[Path] = []
    if isinstance(folders, dict):
        for entry in folders.values():
            match entry:
                case {"path": str(raw_path)} | str(raw_path) if raw_path:
                    library_path = Path(raw_path)
                    if library_path.is_dir():
                        paths.append(library_path)
                    else:
                        record_scan_issue(library_path, "Steam library directory is unavailable")
    return paths


@ClientRegistry.register
class SteamClient(GameClient):
    def __init__(self, platform: PlatformAdapter, exclusions: ExclusionRegistry) -> None:
        super().__init__(platform, exclusions)
        self._install_path: Path | None = None

    @property
    def name(self) -> str:
        return "Steam"

    def _find_install_path(self) -> Path | None:
        if self._install_path is not None:
            return self._install_path
        for subkey in (
            r"SOFTWARE\Wow6432Node\Valve\Steam",
            r"SOFTWARE\Valve\Steam",
        ):
            registry_value = self._platform.read_registry_str("HKLM", subkey, "InstallPath")
            if registry_value:
                candidate_path = Path(registry_value)
                if candidate_path.is_dir():
                    _logger.debug("Steam install path from registry: %s", candidate_path)
                    self._install_path = candidate_path
                    return candidate_path
        for candidate in self._fallback_steam_paths():
            if candidate.is_dir() and (candidate / "steamapps").is_dir():
                _logger.debug("Steam install path from fallback: %s", candidate)
                self._install_path = candidate
                return candidate
        _logger.debug("Steam install path not found")
        return None

    def _fallback_steam_paths(self) -> list[Path]:
        home = self._platform.home()
        data_home = self._platform.appdata_local()
        return [
            home / ".steam" / "steam",
            data_home / "Steam",
            home / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam",
            Path("/snap/steam/common/.steam/steam"),
        ]

    def is_installed(self) -> bool:
        return self._find_install_path() is not None

    def _library_folders(self) -> list[Path]:
        install = self._find_install_path()
        if not install:
            return []
        vdf_path = install / "steamapps" / "libraryfolders.vdf"
        _logger.debug("Parsing libraryfolders.vdf: %s", vdf_path)
        folders = parse_library_folders_vdf(vdf_path)
        if len(folders) <= 1:
            fallback = self._parse_config_vdf_fallback(install)
            for folder in fallback:
                if folder not in folders:
                    folders.append(folder)
        if install not in folders:
            folders.insert(0, install)
        _logger.debug("Found %d library folders: %s", len(folders), [str(folder) for folder in folders])
        return folders

    @staticmethod
    def _parse_config_vdf_fallback(install: Path) -> list[Path]:
        config_path = install / "config" / "config.vdf"
        data = load_vdf(config_path)
        store = data.get("InstallConfigStore", {})
        if not isinstance(store, dict):
            return []
        software = store.get("Software", store.get("software", {}))
        if not isinstance(software, dict):
            return []
        valve = software.get("Valve", software.get("valve", {}))
        if not isinstance(valve, dict):
            return []
        steam_section = valve.get("Steam", valve.get("steam", {}))
        if not isinstance(steam_section, dict):
            return []
        paths: list[Path] = []
        for key, value in steam_section.items():
            if key.lower().startswith("baseinstallfolder_") and isinstance(value, str) and value:
                candidate = Path(value)
                if candidate.is_dir():
                    paths.append(candidate)
        return paths

    def game_install_paths(self) -> list[Path]:
        paths: list[Path] = []
        for library in self._library_folders():
            common = library / "steamapps" / "common"
            if common.is_dir():
                paths.extend(list_subdirs(common))
        return paths

    def scan_libraries(self, _games: list[Path], /) -> list[Path]:
        return self._library_folders()

    def installed_game(self, app_id: int) -> EntryLocation:
        """Locate a single installed directory for this AppID, including after a library move."""
        locations: set[EntryLocation] = set()
        for library in self._library_folders():
            manifest = library / "steamapps" / f"appmanifest_{app_id}.acf"
            if is_gone(manifest):
                continue
            locate_entry(manifest, library)
            game = read_install_dir(manifest, library, app_id=app_id)
            if game is None:
                raise OSError(f"Invalid Steam manifest for AppID {app_id}: {manifest}")
            try:
                mode = game.stat().st_mode
            except FileNotFoundError:
                continue
            if not S_ISDIR(mode):
                raise OSError(f"Invalid Steam install directory for AppID {app_id}: {game}")
            locations.add(locate_entry(game, library))
        if not locations:
            raise SteamGameNotInstalledError(f"Steam game with AppID {app_id} is not installed")
        if len(locations) != 1:
            raise OSError(f"Expected one installed Steam game for AppID {app_id}, found {len(locations)}")
        return locations.pop()

    def suggest_game(self, directory: Path) -> SteamAppIdentity | None:
        """Use local Steam metadata to suggest the identity of an uninstalled game's folder."""
        install = self._find_install_path()
        return suggest_app_identity(install / "appcache", directory.name) if install is not None else None

    def backup_target(self, app_id: int, source_folder: str, *, archived_app_id: int | None = None) -> EntryLocation:
        """Allow an AppID without a folder match only when it was stored in the archive."""
        target = self.installed_game(app_id)
        suggestion = self.suggest_game(Path(source_folder))
        if suggestion is not None:
            matches = suggestion.app_id == app_id
        else:
            matches = (
                app_id == archived_app_id
                if archived_app_id is not None
                else target.resolved_path.name.casefold() == source_folder.casefold()
            )
        if not matches:
            raise SteamBackupGameMismatchError(f"AppID {app_id} does not match the archived folder {source_folder}")
        return target

    @staticmethod
    def installed_title(app_id: int, target: EntryLocation) -> str:
        manifest = target.resolved_path.parent.parent / f"appmanifest_{app_id}.acf"
        state = load_vdf(manifest).get("AppState")
        name = state.get("name") if isinstance(state, dict) else None
        return name if isinstance(name, str) and name else target.resolved_path.name

    def scan_junk(self) -> Iterator[JunkEntry]:
        for library in self._library_folders():
            if self.cancelled:
                return
            names = self._build_appid_map(library)
            games = self._game_index(library, names)
            yield from self._scan_common(library, {game.root: game for game in games.values()})
            if self.cancelled:
                return
            yield from self._scan_shader_cache(library, games, names)

        install = self._find_install_path()
        if install:
            if self.cancelled:
                return
            yield from self._scan_steam_dumps(install)

    def _scan_common(self, library: Path, games: dict[Path, GameIdentity]) -> Iterator[JunkEntry]:
        common = library / "steamapps" / "common"
        if not common.is_dir():
            return
        evidence = collect_installer_evidence(library, self._platform)
        leftovers = self._find_leftover_games(library)
        for game_dir in list_subdirs(common):
            if self.cancelled:
                return
            game = games.get(game_dir) or GameIdentity(name=game_dir.name, root=game_dir, library=library)
            for entry in scan_game(game_dir, self.name, lambda: self.cancelled, include_redistributables=False):
                if evidence.protects(entry.path):
                    _logger.info("Kept, an install script of Steam may still need it: %s", entry.path)
                    continue
                yield replace(entry, game=game)
            for entry in self._scan_finished_installers(game_dir, evidence):
                yield replace(entry, game=game)
            if game_dir.name in leftovers:
                for entry in self._scan_leftover(game_dir):
                    yield replace(entry, game=game)

    @staticmethod
    def _find_leftover_games(library: Path) -> set[str]:
        """Return the names of the game directories of a library that no app manifest describes.

        None when that cannot be told: no manifest, one that names no one game, or a directory that cannot be
        identified. Directories are matched by what they are on disk. Names are returned, not paths: paths that
        differ in letter case compare equal on Windows.
        """
        try:
            described: list[Path] = []
            for manifest_path in list_app_manifests(library):
                install_dir = read_install_dir(manifest_path, library)
                if install_dir is None:
                    return set()
                described.append(install_dir)
            if not described:
                return set()
            listed = Counter(list_subdirs(library / "steamapps" / "common"))
            owned = {_identify(install_dir) for install_dir in described}
            return {
                game_dir.name for game_dir, count in listed.items() if count == 1 and _identify(game_dir) not in owned
            }
        except OSError:
            return set()

    def still_offers(self, entry: JunkEntry) -> bool:
        logical = Path(os.path.abspath(entry.path))
        resolved = entry.path.resolve() if entry.location is None else entry.location.resolved_path
        checked_installation = False
        for path in dict.fromkeys((logical, resolved)):
            libraries = (
                parent
                for parent in (path, *path.parents)
                if parent == parent.parent / "common" and parent.parent == parent.parent.parent / "steamapps"
            )
            for index, common in enumerate(libraries):
                checked_installation = True
                if not self._allows_cleanup(path, common, entry.category if index == 0 else None):
                    return False
        return checked_installation or entry.category not in {JunkCategory.INSTALLER, JunkCategory.LEFTOVER}

    def _allows_cleanup(self, path: Path, common: Path, category: JunkCategory | None) -> bool:
        if path == common:
            return False
        library = common.parent.parent
        if category is JunkCategory.LEFTOVER:
            return (
                path.parent == common
                and path.name in self._find_leftover_games(library)
                and next(self._scan_leftover(path), None) is not None
            )
        if path.parent == common and path.is_dir():
            return False
        evidence = collect_installer_evidence(library, self._platform)
        if category in INSTALLER_CATEGORIES:
            return path in evidence.finished
        return not evidence.protects(path)

    def _scan_leftover(self, game_dir: Path) -> Iterator[JunkEntry]:
        """Yield the directory of an uninstalled game, unless it holds no bytes or has a Steam library inside."""
        size = 0
        last_written = -math.inf
        for file_path, _ in walk_files(game_dir):
            if self.cancelled:
                return
            if file_path.match("steamapps/appmanifest_*.acf"):
                _logger.info("Kept, it holds a Steam library of its own: %s", game_dir)
                return
            try:
                file_stat = file_path.lstat()
            except OSError:
                continue
            size += file_stat.st_size
            last_written = max(last_written, file_stat.st_mtime)
        if size == 0:
            return
        day = _read_day(last_written)
        written = "an unknown date" if day is None else day.isoformat()
        yield JunkEntry(
            path=game_dir,
            category=JunkCategory.LEFTOVER,
            size_bytes=size,
            client_name=self.name,
            description=f"Left by an uninstalled game, last written on {written}",
            game_root=game_dir,
            display_name=game_dir.name,
            last_written=day,
        )

    def _scan_finished_installers(self, game_dir: Path, evidence: InstallerEvidence) -> Iterator[JunkEntry]:
        """Offer an identified redistributable only after all of its Steam steps are complete."""
        for installer, step_name in evidence.finished.items():
            if game_dir not in installer.parents or installer.suffix.lower() != ".exe":
                continue
            try:
                installer_stat = installer.lstat()
                location = locate_entry(installer, game_dir, observed=installer_stat)
            except OSError:
                continue
            if location.file_state is None:
                continue
            label = redistributable_label(location.resolved_path)
            if label is None:
                continue
            yield JunkEntry(
                path=installer,
                category=JunkCategory.INSTALLER,
                size_bytes=installer_stat.st_size,
                client_name=self.name,
                description=f"{label}, Steam install step recorded as complete ({step_name})",
                game_root=game_dir,
                location=location,
            )

    @staticmethod
    def _build_appid_map(library: Path) -> dict[str, str]:
        steamapps = library / "steamapps"
        appid_map: dict[str, str] = {}
        for manifest in steamapps.glob("appmanifest_*.acf"):
            data = load_vdf(manifest)
            app_state = data.get("AppState", {})
            if isinstance(app_state, dict):
                appid = app_state.get("appid", "")
                name = app_state.get("name", "")
                if isinstance(appid, str) and isinstance(name, str) and appid and name:
                    appid_map[appid] = name
        return appid_map

    @staticmethod
    def _game_index(library: Path, names: dict[str, str]) -> dict[str, GameIdentity]:
        result: dict[str, GameIdentity] = {}
        for manifest in list_app_manifests(library):
            app_id = manifest.stem.removeprefix("appmanifest_")
            if not app_id.isascii() or not app_id.isdecimal() or len(app_id) > 10:
                continue
            folder = read_install_dir(manifest, library, app_id=int(app_id))
            if folder is not None:
                result[app_id] = GameIdentity(
                    name=names.get(app_id, folder.name), root=folder, library=library, app_id=app_id
                )
        return result

    def _scan_shader_cache(
        self, library: Path, games: dict[str, GameIdentity], appid_map: dict[str, str]
    ) -> Iterator[JunkEntry]:
        shader_cache = library / "steamapps" / "shadercache"
        if not shader_cache.is_dir():
            return
        for app_dir in list_subdirs(shader_cache):
            if self.cancelled:
                return
            size = dir_size(app_dir)
            if size > 0:
                app_name = appid_map.get(app_dir.name)
                appid = f"appid {app_dir.name}"
                game = games.get(app_dir.name) or GameIdentity(
                    name=app_name or appid, root=app_dir, library=library, app_id=app_dir.name
                )
                yield JunkEntry(
                    path=app_dir,
                    category=JunkCategory.SHADER_CACHE,
                    size_bytes=size,
                    client_name=self.name,
                    description=f"Steam shader cache of {app_name or appid}",
                    game_root=library,
                    display_name=app_name or appid,
                    game=game,
                )

    def _scan_steam_dumps(self, install: Path) -> Iterator[JunkEntry]:
        yield from scan_cache_dir(
            install / "dumps",
            JunkCategory.CRASH_DUMP,
            self.name,
            "Steam client crash dumps",
            lambda: self.cancelled,
            game_root=install,
        )
