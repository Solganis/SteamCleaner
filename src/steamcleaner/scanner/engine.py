import logging
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from steamcleaner.clients.registry import ClientRegistry
from steamcleaner.models.junk import INSTALLER_CATEGORIES, JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.scanner.patterns import COMMON_PATTERNS
from steamcleaner.utils.fs import disk_usage, list_subdirs, locate_entry, walk_file_stats
from steamcleaner.utils.installers import is_installer_candidate, redistributable_label

if TYPE_CHECKING:
    import threading
    from pathlib import Path

    from steamcleaner.platform.base import PlatformAdapter

_logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, int], None]
FoundCallback = Callable[[JunkEntry], None]


class ScanEngine:
    def __init__(self, platform: PlatformAdapter, exclusions: ExclusionRegistry | None = None) -> None:
        self._platform = platform
        self._exclusions = exclusions or ExclusionRegistry()

    def scan(
        self,
        progress: ProgressCallback | None = None,
        on_found: FoundCallback | None = None,
        cancel: threading.Event | None = None,
        custom_paths: list[Path] | None = None,
    ) -> ScanResult:
        all_entries: list[JunkEntry] = []
        seen: set[Path] = set()

        def offer(entry: JunkEntry) -> bool:
            path = entry.location.resolved_path if entry.location is not None else entry.path
            if path in seen:
                return False
            if entry.category in INSTALLER_CATEGORIES and not all(client.still_offers(entry) for client in clients):
                return False
            seen.add(path)
            all_entries.append(entry)
            if on_found:
                on_found(entry)
            return True

        clients = list(ClientRegistry.create_all(self._platform, self._exclusions))
        _logger.info("Starting scan with %d registered clients", len(clients))

        for client in clients:
            if cancel and cancel.is_set():
                break

            if not client.is_installed():
                _logger.info("%s: not installed, skipping", client.name)
                if progress:
                    progress(f"{client.name}: not installed", len(all_entries))
                continue

            _logger.info("%s: installed, scanning", client.name)
            if progress:
                progress(f"Scanning {client.name}...", len(all_entries))

            count_before = len(all_entries)
            for entry in client.scan_safe(cancel=cancel):
                if cancel and cancel.is_set():
                    break
                if offer(entry) and progress:
                    progress(f"Scanning {client.name}... ({len(all_entries)} found)", len(all_entries))
            _logger.info("%s: found %d entries", client.name, len(all_entries) - count_before)

        if custom_paths:
            for custom_path in custom_paths:
                if cancel and cancel.is_set():
                    break
                if not custom_path.is_dir():
                    _logger.debug("Custom path does not exist: %s", custom_path)
                    continue
                _logger.info("Scanning custom path: %s", custom_path)
                if progress:
                    progress(f"Scanning {custom_path.name}...", len(all_entries))
                for entry in self._scan_custom_path(custom_path, cancel):
                    if offer(entry) and progress:
                        progress(f"Scanning {custom_path.name}... ({len(all_entries)} found)", len(all_entries))

        _logger.info("Scan complete: %d total entries", len(all_entries))
        return ScanResult(entries=all_entries)

    def still_offers(self, entry: JunkEntry) -> bool:
        """Give every client a chance to protect the path regardless of its source."""
        clients = ClientRegistry.create_all(self._platform, self._exclusions)
        return all(client.still_offers(entry) for client in clients)

    def _scan_custom_path(self, root: Path, cancel: threading.Event | None = None) -> Iterator[JunkEntry]:
        for game_dir in list_subdirs(root):
            if cancel and cancel.is_set():
                return
            yield from self._scan_game_dir(game_dir, cancel)

    def _scan_game_dir(self, game_dir: Path, cancel: threading.Event | None = None) -> Iterator[JunkEntry]:
        for file_path, observed in walk_file_stats(game_dir, identify=lambda path: True):
            if cancel and cancel.is_set():
                return

            match = self._classify_custom_file(file_path, game_dir)
            if match is None or self._exclusions.is_excluded(file_path):
                continue
            try:
                location = locate_entry(file_path, game_dir, observed=observed)
            except OSError as error:
                _logger.debug("Cannot verify %s: %s", file_path, error)
                continue
            reclaimable_bytes = disk_usage(location.resolved_path, self._platform)
            if reclaimable_bytes == 0:
                continue
            category, description = match
            yield JunkEntry(
                path=file_path,
                category=category,
                size_bytes=reclaimable_bytes,
                client_name="Custom",
                description=description,
                game_root=game_dir,
                location=location,
            )

    @staticmethod
    def _classify_custom_file(path: Path, game_dir: Path) -> tuple[JunkCategory, str] | None:
        extension = path.suffix.lower()
        if is_installer_candidate(path, game_dir) and (label := redistributable_label(path)) is not None:
            return JunkCategory.REDISTRIBUTABLE, label
        parent = str(path.parent)
        for pattern in COMMON_PATTERNS:
            matches_extension = not pattern.file_extensions or extension in pattern.file_extensions
            if matches_extension and pattern.dir_regex.search(parent):
                return pattern.category, pattern.description
        return None
