import logging
import os
import shutil
import stat
from contextlib import contextmanager
from dataclasses import replace
from io import BufferedReader, FileIO
from pathlib import Path
from typing import TYPE_CHECKING

from steamcleaner.models.junk import EntryAllocation, EntryLocation
from steamcleaner.scanner.report import record_scan_issue

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator

    from steamcleaner.models.junk import JunkEntry
    from steamcleaner.platform.base import FileAllocation, PlatformAdapter

_logger = logging.getLogger(__name__)


def is_reparse_stat(path_stat: os.stat_result) -> bool:
    try:
        return bool(path_stat.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)  # Windows-only attr
    except AttributeError:
        return stat.S_ISLNK(path_stat.st_mode)


def is_reparse_point(path: Path) -> bool:
    try:
        return is_reparse_stat(path.lstat())
    except OSError:
        return path.is_symlink()


def is_gone(path: Path) -> bool:
    """Whether the file is verifiably absent: an error other than "not found" proves nothing."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def locate_entry(
    path: Path, trusted_root: Path | None = None, *, observed: os.stat_result | None = None
) -> EntryLocation:
    """Resolve an entry without accepting links below its declared root."""
    absolute = path.absolute()
    original = absolute.lstat()
    resolved = absolute.resolve(strict=True)
    target = resolved.lstat()
    if (
        not original.st_ino
        or is_reparse_stat(original)
        or is_reparse_stat(target)
        or not os.path.samestat(original, target)
    ):
        raise OSError(f"Cannot verify path identity: {path}")
    if observed is not None and (
        not os.path.samestat(observed, target) or _file_state(observed) != _file_state(target)
    ):
        raise OSError(f"Path changed during discovery: {path}")
    if resolved != absolute:
        root = trusted_root.absolute() if trusted_root is not None else None
        if (
            root is None
            or not absolute.is_relative_to(root)
            or root.resolve(strict=True) / absolute.relative_to(root) != resolved
        ):
            raise OSError(f"Path crosses a symlink or junction: {path}")
    file_state = _file_state(target) if stat.S_ISREG(target.st_mode) else None
    return EntryLocation(resolved_path=resolved, device=target.st_dev, inode=target.st_ino, file_state=file_state)


def _file_state(details: os.stat_result) -> tuple[int, int, int]:
    return details.st_size, details.st_ctime_ns, details.st_mtime_ns


def _opened_file_state(location: EntryLocation, stream: BufferedReader[FileIO]) -> tuple[int, int, int]:
    details = os.fstat(stream.fileno())
    path = location.resolved_path
    if (details.st_dev, details.st_ino) != (location.device, location.inode) or locate_entry(path) != location:
        raise OSError(f"File changed since review: {path}")
    return _file_state(details)


@contextmanager
def open_verified_file(location: EntryLocation) -> Generator[BufferedReader[FileIO]]:
    """Read the same file that was located and reject changes observed while its handle was open."""
    path = location.resolved_path
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with BufferedReader(FileIO(os.open(path, flags), "r")) as stream:
        initial = _opened_file_state(location, stream)
        yield stream
        if _opened_file_state(location, stream) != initial:
            raise OSError(f"File changed while open: {path}")


def safe_rmtree(path: Path) -> bool:
    """Remove a directory tree, refusing to traverse reparse points."""
    if is_reparse_point(path):
        _logger.warning("Refusing to rmtree reparse point: %s", path)
        return False
    shutil.rmtree(path)
    return True


def walk_files(root: Path) -> Iterator[tuple[Path, int]]:
    """Yield (path, size) for each file under a directory. Reparse points and unreadable entries are skipped."""
    return ((path, details.st_size) for path, details in walk_file_stats(root))


def walk_verified_tree(root: Path, device: int) -> Iterator[tuple[Path, os.stat_result]]:
    """Stop on unreadable entries, symlinks, junctions or children on another volume."""
    folders = [root]
    while folders:
        folder = folders.pop()
        with os.scandir(folder) as children:
            for child in children:
                path = Path(child.path)
                details = path.lstat()
                if is_reparse_stat(details) or details.st_dev != device:
                    raise OSError(f"Skipped link or mount inside selection: {path}")
                yield path, details
                if stat.S_ISDIR(details.st_mode):
                    folders.append(path)


def walk_file_stats(
    root: Path, *, identify: Callable[[Path], bool] | None = None
) -> Iterator[tuple[Path, os.stat_result]]:
    """Use lstat for candidates selected by identify since Windows DirEntry.stat omits device and inode."""
    try:
        scanner = os.scandir(root)
    except OSError as scan_error:
        _logger.debug("Cannot scan directory %s: %s", root, scan_error)
        record_scan_issue(root, str(scan_error))
        return
    with scanner:
        for entry in scanner:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not is_reparse_stat(entry.stat(follow_symlinks=False)):
                        yield from walk_file_stats(Path(entry.path), identify=identify)
                    else:
                        _logger.debug("Skipping reparse point: %s", entry.path)
                elif entry.is_file(follow_symlinks=False) and not entry.is_symlink():
                    path = Path(entry.path)
                    entry_stat = (
                        path.lstat() if identify is not None and identify(path) else entry.stat(follow_symlinks=False)
                    )
                    if not is_reparse_stat(entry_stat) and stat.S_ISREG(entry_stat.st_mode):
                        yield path, entry_stat
            except OSError as file_error:
                _logger.debug("Error accessing %s: %s", entry.path, file_error)
                record_scan_issue(Path(entry.path), str(file_error))
                continue


def dir_size(path: Path) -> int:
    return sum(size for _, size in walk_files(path))


def measure_files(path: Path, platform: PlatformAdapter) -> dict[Path, FileAllocation]:
    """Return what every file at or under path occupies on disk. An uninspectable file is left out."""
    if is_reparse_point(path):
        return {}
    file_paths = (file_path for file_path, _ in walk_files(path)) if path.is_dir() else (path,)
    allocations = {}
    for file_path in file_paths:
        try:
            allocations[file_path] = platform.file_allocation(file_path)
        except OSError as allocation_error:
            _logger.debug("Cannot measure %s: %s", file_path, allocation_error)
    return allocations


def _split_allocation(allocations: Iterable[FileAllocation]) -> EntryAllocation:
    exclusive = 0
    hard_links: list[FileAllocation] = []
    for allocation in allocations:
        if allocation.link_count <= 1:
            exclusive += allocation.allocated_bytes
        elif allocation.allocated_bytes:
            hard_links.append(allocation)
    return EntryAllocation(exclusive_bytes=exclusive, hard_links=tuple(hard_links))


def reclaimable_hard_links(allocations: Iterable[FileAllocation]) -> dict[tuple[int, int], int]:
    """Return one allocation per file whose hard links are all accounted for."""
    linked_files: dict[tuple[int, int], tuple[int, int, int]] = {}
    for allocation in allocations:
        expected, measured, allocated = linked_files.get(
            allocation.file_id, (allocation.link_count, 0, allocation.allocated_bytes)
        )
        linked_files[allocation.file_id] = (
            max(expected, allocation.link_count),
            measured + 1,
            min(allocated, allocation.allocated_bytes),
        )
    return {
        file_id: allocated for file_id, (expected, measured, allocated) in linked_files.items() if measured == expected
    }


def reclaimable_allocation(allocations: Iterable[FileAllocation]) -> int:
    """Sum what deleting the measured files gives back. A hard-linked file counts when all its links are measured."""
    allocation = _split_allocation(allocations)
    return allocation.exclusive_bytes + sum(reclaimable_hard_links(allocation.hard_links).values())


def size_entry(entry: JunkEntry, location: EntryLocation, platform: PlatformAdapter) -> JunkEntry:
    """Measure standalone bytes and retain hard links for totals across entries."""
    allocation = _split_allocation(measure_files(location.resolved_path, platform).values())
    size = allocation.exclusive_bytes + sum(reclaimable_hard_links(allocation.hard_links).values())
    return replace(entry, location=location, size_bytes=size, allocation=allocation if allocation.hard_links else None)


def disk_usage(path: Path, platform: PlatformAdapter) -> int:
    """Return what deleting the files at path gives back: allocation, not length, hard links as above."""
    return reclaimable_allocation(measure_files(path, platform).values())


def list_subdirs(path: Path) -> list[Path]:
    """List immediate subdirectories via os.scandir, skipping reparse points and what cannot be told to be one."""
    result: list[Path] = []
    try:
        scanner = os.scandir(path)
    except OSError as scan_error:
        _logger.debug("Cannot scan directory %s: %s", path, scan_error)
        if not isinstance(scan_error, FileNotFoundError):
            record_scan_issue(path, str(scan_error))
        return result
    with scanner:
        for entry in scanner:
            try:
                if entry.is_dir(follow_symlinks=False) and not is_reparse_stat(entry.stat(follow_symlinks=False)):
                    result.append(Path(entry.path))
            except OSError as dir_error:
                _logger.debug("Error accessing %s: %s", entry.path, dir_error)
                record_scan_issue(Path(entry.path), str(dir_error))
                continue
    return result


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    value = float(size_bytes)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
    return f"{size_bytes} B"  # pragma: no cover  # unreachable: TB iteration always returns
