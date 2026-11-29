from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from steamcleaner.models.junk import JunkEntry
from steamcleaner.utils.fs import reclaimable_hard_links

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from steamcleaner.models.junk import JunkCategory


def _outermost_entries(entries: Iterable[JunkEntry]) -> list[JunkEntry]:
    by_path = {entry.path if entry.location is None else entry.location.resolved_path: entry for entry in entries}
    if len(by_path) < 2:
        return list(by_path.values())
    covered_parents: dict[Path, bool] = {}
    outermost: list[JunkEntry] = []
    for path, entry in by_path.items():
        parent = path.parent
        if parent == path:
            outermost.append(entry)
            continue
        covered = covered_parents.get(parent)
        if covered is None:
            covered = parent in by_path or not by_path.keys().isdisjoint(parent.parents)
            covered_parents[parent] = covered
        if not covered:
            outermost.append(entry)
    return outermost


def _shared_bytes(entries: Iterable[JunkEntry]) -> dict[tuple[int, int], int]:
    return reclaimable_hard_links(
        link for entry in entries if entry.allocation is not None for link in entry.allocation.hard_links
    )


def reclaimable_bytes(entries: Iterable[JunkEntry]) -> int:
    """Sum each physical allocation once when every link to it is in the selection."""
    outermost = _outermost_entries(entries)
    exclusive = sum(
        entry.size_bytes if entry.allocation is None else entry.allocation.exclusive_bytes for entry in outermost
    )
    return exclusive + sum(_shared_bytes(outermost).values())


def reclaimable_linked_entries(entries: list[JunkEntry], pending: list[JunkEntry]) -> list[JunkEntry]:
    """Keep zero-byte candidates that can free space when removed together with other discovered entries."""
    shared = _shared_bytes(_outermost_entries([*entries, *pending]))
    return [
        entry
        for entry in pending
        if entry.allocation is not None and any(link.file_id in shared for link in entry.allocation.hard_links)
    ]


@dataclass(slots=True)
class ScanResult:
    entries: list[JunkEntry] = field(default_factory=list)
    _cached_total: tuple[tuple[JunkEntry, ...], int] = field(default=((), 0), init=False, repr=False, compare=False)

    @property
    def total_bytes(self) -> int:
        entries = tuple(self.entries)
        cached_entries, total = self._cached_total
        if len(entries) != len(cached_entries) or any(
            entry is not cached for entry, cached in zip(entries, cached_entries, strict=True)
        ):
            total = reclaimable_bytes(entries)
            self._cached_total = (entries, total)
        return total

    @property
    def total_mb(self) -> float:
        return self.total_bytes / (1024 * 1024)

    def by_category(self) -> dict[JunkCategory, list[JunkEntry]]:
        result: dict[JunkCategory, list[JunkEntry]] = {}
        for entry in self.entries:
            result.setdefault(entry.category, []).append(entry)
        return result

    def by_client(self) -> dict[str, list[JunkEntry]]:
        result: dict[str, list[JunkEntry]] = {}
        for entry in self.entries:
            result.setdefault(entry.client_name, []).append(entry)
        return result

    def filter_min_size(self, min_bytes: int) -> ScanResult:
        return ScanResult(entries=[entry for entry in self.entries if entry.size_bytes >= min_bytes])

    def merge(self, other: ScanResult) -> ScanResult:
        return ScanResult(entries=self.entries + other.entries)
