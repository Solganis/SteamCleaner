import abc
import logging
from typing import TYPE_CHECKING

from steamcleaner.scanner.report import record_scan_issue
from steamcleaner.utils.fs import locate_entry, size_entry

if TYPE_CHECKING:
    import threading
    from collections.abc import Iterator
    from pathlib import Path

    from steamcleaner.models.junk import JunkEntry
    from steamcleaner.platform.base import PlatformAdapter
    from steamcleaner.scanner.exclusions import ExclusionRegistry

_logger = logging.getLogger(__name__)


class GameClient(abc.ABC):
    def __init__(self, platform: PlatformAdapter, exclusions: ExclusionRegistry) -> None:
        self._platform = platform
        self._exclusions = exclusions
        self._cancel: threading.Event | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancel is not None and self._cancel.is_set()

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Return the human-readable client name."""

    @abc.abstractmethod
    def is_installed(self) -> bool:
        """Return whether the client is installed on this machine."""

    def game_install_paths(self) -> list[Path]:
        return []

    def scan_libraries(self, games: list[Path], /) -> list[Path]:
        return list(dict.fromkeys(path.parent for path in games))

    @abc.abstractmethod
    def scan_junk(self) -> Iterator[JunkEntry]:
        """Yield all junk entries without exclusion filtering."""

    def still_offers(self, entry: JunkEntry) -> bool:
        """Return whether what made the entry junk still holds. Asked right before deleting it."""
        return True

    def scan_safe(self, cancel: threading.Event | None = None, *, include_shared: bool = False) -> Iterator[JunkEntry]:
        """Include entries with only shared allocations when the caller can compare links across entries."""
        self._cancel = cancel
        try:
            for entry in self.scan_junk():
                if self.cancelled:
                    _logger.info("%s: scan cancelled", self.name)
                    return
                if self._exclusions.is_excluded(entry.path):
                    _logger.info("Excluded by safety filter: %s", entry.path)
                    continue
                try:
                    location = locate_entry(entry.path, entry.game_root)
                except OSError as error:
                    _logger.debug("Cannot verify %s: %s", entry.path, error)
                    record_scan_issue(entry.path, str(error))
                    continue
                if entry.location is not None and entry.location != location:
                    continue
                sized = size_entry(entry, location, self._platform)
                if sized.size_bytes > 0 or (include_shared and sized.allocation is not None):
                    yield sized
                else:
                    _logger.info("Nothing to reclaim: %s", entry.path)
        finally:
            self._cancel = None
