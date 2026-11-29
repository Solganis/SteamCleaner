import logging
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from steamcleaner.clients.registry import ClientRegistry
from steamcleaner.models.junk import INSTALLER_CATEGORIES, JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult, reclaimable_linked_entries
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.scanner.patterns import COMMON_PATTERNS
from steamcleaner.scanner.report import ScanProgress, ScanReport, ScanSource, record_scan_issue, scan_issues
from steamcleaner.utils.fs import list_subdirs, locate_entry, size_entry, walk_file_stats
from steamcleaner.utils.installers import is_installer_candidate, redistributable_label

if TYPE_CHECKING:
    import threading
    from pathlib import Path

    from steamcleaner.clients.base import GameClient
    from steamcleaner.platform.base import PlatformAdapter

_logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, int], None]
FoundCallback = Callable[[JunkEntry], None]


class ScanEngine:
    def __init__(self, platform: PlatformAdapter, exclusions: ExclusionRegistry | None = None) -> None:
        self._platform = platform
        self._exclusions = exclusions or ExclusionRegistry()
        self.report = ScanReport()

    def discover_scope(self) -> ScanReport:
        self.report = ScanReport()
        token = scan_issues.set(self.report.issues)
        try:
            for client in ClientRegistry.create_all(self._platform, self._exclusions):
                self.report.sources.append(self._discover_source(client))
        finally:
            scan_issues.reset(token)
        return self.report

    def _discover_source(self, client: GameClient) -> ScanSource:
        try:
            if not client.is_installed():
                return ScanSource(name=client.name, state="absent")
        except OSError:
            _logger.exception("Cannot check whether %s is installed", client.name)
            return ScanSource(name=client.name, state="unavailable")
        try:
            games = client.game_install_paths()
            libraries = client.scan_libraries(games)
        except OSError:
            _logger.exception("Cannot discover the game folders for %s", client.name)
            return ScanSource(name=client.name, state="partial")
        return ScanSource(name=client.name, libraries=tuple(libraries), games=tuple(games), state="detected")

    def scan(
        self,
        progress: ProgressCallback | None = None,
        on_found: FoundCallback | None = None,
        cancel: threading.Event | None = None,
        custom_paths: list[Path] | None = None,
    ) -> ScanResult:
        self.report = ScanReport()
        token = scan_issues.set(self.report.issues)
        try:
            return self._scan(progress, on_found, cancel, custom_paths)
        finally:
            scan_issues.reset(token)

    def _scan(
        self,
        progress: ProgressCallback | None,
        on_found: FoundCallback | None,
        cancel: threading.Event | None,
        custom_paths: list[Path] | None,
    ) -> ScanResult:
        all_entries: list[JunkEntry] = []
        pending_links: list[JunkEntry] = []
        seen: set[Path] = set()

        def offer(entry: JunkEntry) -> bool:
            path = entry.location.resolved_path if entry.location is not None else entry.path
            if path in seen:
                return False
            if entry.category in INSTALLER_CATEGORIES and not all(client.still_offers(entry) for client in clients):
                return False
            seen.add(path)
            if not entry.size_bytes:
                pending_links.append(entry)
                return False
            all_entries.append(entry)
            if on_found:
                on_found(entry)
            return True

        clients = list(ClientRegistry.create_all(self._platform, self._exclusions))
        _logger.info("Starting scan with %d registered clients", len(clients))

        for client in clients:
            if cancel and cancel.is_set():
                break

            self._scan_client(client, all_entries, offer, progress, cancel)

        if custom_paths:
            for custom_path in custom_paths:
                if cancel and cancel.is_set():
                    break
                if not custom_path.is_dir():
                    _logger.debug("Custom path does not exist: %s", custom_path)
                    record_scan_issue(custom_path, "Custom directory is unavailable")
                    continue
                _logger.info("Scanning custom path: %s", custom_path)
                self.report.current = ScanProgress(name=custom_path.name, found=len(all_entries))
                if progress:
                    progress(f"Scanning {custom_path.name}...", len(all_entries))
                for entry in self._scan_custom_path(custom_path, cancel):
                    if offer(entry):
                        self.report.current = ScanProgress(name=custom_path.name, found=len(all_entries))
                        if progress:
                            progress(f"Scanning {custom_path.name}... ({len(all_entries)} found)", len(all_entries))

        if pending_links:
            self._publish_linked_entries(all_entries, pending_links, on_found, cancel)
        _logger.info("Scan complete: %d total entries", len(all_entries))
        return ScanResult(entries=all_entries)

    def _scan_client(
        self,
        client: GameClient,
        all_entries: list[JunkEntry],
        offer: Callable[[JunkEntry], bool],
        progress: ProgressCallback | None,
        cancel: threading.Event | None,
    ) -> None:
        issue_count = len(self.report.issues)
        source = self._discover_source(client)
        if source.state == "unavailable":
            self.report.sources.append(source)
            return
        if source.state == "absent":
            self.report.sources.append(source)
            _logger.info("%s: not installed, skipping", client.name)
            self.report.current = ScanProgress(name=client.name, found=len(all_entries), installed=False)
            if progress:
                progress(f"{client.name}: not installed", len(all_entries))
            return

        _logger.info("%s: installed, scanning", client.name)
        self.report.current = ScanProgress(name=client.name, found=len(all_entries))
        if progress:
            progress(f"Scanning {client.name}...", len(all_entries))

        count_before = len(all_entries)
        state = "partial" if source.state == "partial" else "complete"
        try:
            for entry in client.scan_safe(cancel=cancel, include_shared=True):
                if cancel and cancel.is_set():
                    break
                if offer(entry):
                    self.report.current = ScanProgress(name=client.name, found=len(all_entries))
                    if progress:
                        progress(f"Scanning {client.name}... ({len(all_entries)} found)", len(all_entries))
        except OSError:
            _logger.exception("Could not complete the scan for %s", client.name)
            state = "partial"
        if cancel and cancel.is_set():
            state = "stopped"
        elif len(self.report.issues) != issue_count:
            state = "partial"
        self.report.sources.append(
            ScanSource(name=source.name, libraries=source.libraries, games=source.games, state=state)
        )
        _logger.info("%s: found %d entries", client.name, len(all_entries) - count_before)

    @staticmethod
    def _publish_linked_entries(
        entries: list[JunkEntry],
        pending: list[JunkEntry],
        on_found: FoundCallback | None,
        cancel: threading.Event | None,
    ) -> None:
        for entry in reclaimable_linked_entries(entries, pending):
            if cancel and cancel.is_set():
                return
            entries.append(entry)
            if on_found:
                on_found(entry)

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
            category, description = match
            entry = JunkEntry(
                path=file_path,
                category=category,
                size_bytes=0,
                client_name="Custom",
                description=description,
                game_root=game_dir,
            )
            sized = size_entry(entry, location, self._platform)
            if sized.size_bytes or sized.allocation is not None:
                yield sized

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
