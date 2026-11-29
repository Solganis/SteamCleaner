import logging
import shutil
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from hashlib import file_digest
from typing import TYPE_CHECKING

from steamcleaner.models.junk import GUARDED_CATEGORIES, INSTALLER_CATEGORIES, JunkEntry
from steamcleaner.platform import create_adapter
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.utils.fs import (
    is_gone,
    is_reparse_point,
    locate_entry,
    measure_files,
    open_verified_file,
    reclaimable_allocation,
    walk_verified_tree,
)
from steamcleaner.utils.installers import redistributable_label

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from steamcleaner.cleaner.save_backups import SaveBackupStore
    from steamcleaner.models.junk import EntryLocation
    from steamcleaner.models.scan_result import ScanResult
    from steamcleaner.platform.base import FileAllocation, PlatformAdapter

_logger = logging.getLogger(__name__)

CleanCallback = Callable[[JunkEntry, bool], None]


def _stands_unchecked(entry: JunkEntry) -> bool:
    return entry.category not in GUARDED_CATEGORIES | INSTALLER_CATEGORIES


class _NoLongerOfferedError(OSError):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class _Removal:
    """What became of one entry. for_good: a permanent deletion was started."""

    failure: Exception | None = None
    in_trash: bool = False
    for_good: bool = False


@dataclass(slots=True, kw_only=True)
class _RemovedLinks:
    required: int = 0
    allocated: int
    permanent: int = 0
    trashed: int = 0


class _RemovedSpace:
    def __init__(self, *, dry_run: bool) -> None:
        self.freed = 0
        self.trashed = 0
        self._dry_run = dry_run
        self._linked: dict[tuple[int, int], _RemovedLinks] = {}
        self._fingerprints: dict[tuple[int, int], tuple[EntryLocation, bytes]] = {}
        self._file_ids: dict[tuple[int, int], tuple[int, int]] = {}

    def needs_content_check(self, location: EntryLocation) -> bool:
        file_id = self._file_ids.get((location.device, location.inode))
        return file_id is not None and file_id in self._linked

    def remember_shared_content(self, measured: dict[Path, FileAllocation] | None) -> bool:
        if self._dry_run or measured is None:
            return False
        attempted = False
        for path, allocation in measured.items():
            if allocation.link_count <= 1 or allocation.file_id in self._fingerprints:
                continue
            attempted = True
            try:
                location = locate_entry(path)
                self._file_ids[location.device, location.inode] = allocation.file_id
                with open_verified_file(location) as stream:
                    self._fingerprints[allocation.file_id] = (location, file_digest(stream, "sha256").digest())
            except OSError as error:
                self._fingerprints.pop(allocation.file_id, None)
                _logger.debug("Cannot verify shared file before cleanup: %s", error)
        return attempted

    def saw_link_removal(self, allocation: FileAllocation, expected: EntryLocation, live: EntryLocation) -> bool:
        links = self._linked.get(allocation.file_id)
        proof = self._fingerprints.get(allocation.file_id)
        if links is None or proof is None or allocation.link_count + links.permanent != links.required:
            return False
        earlier, digest = proof
        if (earlier.device, earlier.inode, earlier.file_state) != (
            expected.device,
            expected.inode,
            expected.file_state,
        ):
            return False
        with open_verified_file(live) as stream:
            return file_digest(stream, "sha256").digest() == digest

    def record(self, removal: _Removal, measured: dict[Path, FileAllocation] | None, size: int) -> None:
        if measured is None:
            if removal.failure is None:
                self._credit(size, in_trash=removal.in_trash)
            return
        if removal.failure is None:
            self._record_allocations(measured.values(), in_trash=removal.in_trash)
        elif removal.for_good:
            self._record_allocations(
                (allocation for path, allocation in measured.items() if is_gone(path)), in_trash=False
            )

    def _credit(self, allocated: int, *, in_trash: bool) -> None:
        if in_trash:
            self.trashed += allocated
        else:
            self.freed += allocated

    def _record_allocations(self, allocations: Iterable[FileAllocation], *, in_trash: bool) -> None:
        groups: dict[tuple[int, int], list[FileAllocation]] = {}
        for allocation in allocations:
            if allocation.link_count > 1 or allocation.file_id in self._linked:
                groups.setdefault(allocation.file_id, []).append(allocation)
            else:
                self._credit(allocation.allocated_bytes, in_trash=in_trash)
        for file_id, group in groups.items():
            allocated = min(allocation.allocated_bytes for allocation in group)
            links = self._linked.setdefault(file_id, _RemovedLinks(allocated=allocated))
            links.allocated = min(links.allocated, allocated)
            remaining = max(allocation.link_count for allocation in group)
            observed_links = remaining if self._dry_run else remaining + links.permanent
            links.required = max(links.required, observed_links)
            if in_trash:
                links.trashed += len(group)
            else:
                links.permanent += len(group)
            if links.permanent + links.trashed == links.required:
                self._credit(links.allocated, in_trash=links.trashed > 0)
                del self._linked[file_id]
                self._fingerprints.pop(file_id, None)


@dataclass(frozen=True, slots=True, kw_only=True)
class CleanStats:
    """Outcome of a clean, or what a dry run would do.

    trashed counts the deleted entries the trash holds. bytes_trashed stays on disk until the trash is emptied,
    bytes_freed is what was deleted for good. A failed move to the trash adds to neither.
    skipped includes failed; failed counts errors during inspection or removal.
    """

    deleted: int = 0
    trashed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    bytes_freed: int = 0
    bytes_trashed: int = 0
    failed: int = 0


class CleanEngine:
    def __init__(
        self,
        *,
        use_trash: bool = True,
        dry_run: bool = False,
        exclusions: ExclusionRegistry | None = None,
        platform: PlatformAdapter | None = None,
        still_offered: Callable[[JunkEntry], bool] | None = None,
        delete_for_good: Collection[Path] = (),
        save_backups: SaveBackupStore | None = None,
    ) -> None:
        self._use_trash = use_trash
        self._dry_run = dry_run
        self._still_offered = _stands_unchecked if still_offered is None else still_offered
        self._delete_for_good = frozenset(delete_for_good)
        # The builtin list by default: a caller that wires no registry still cannot delete a protected path.
        self._exclusions = exclusions or ExclusionRegistry()
        self._platform = platform
        self._trash = platform or create_adapter()
        self._save_backups = save_backups

    def clean(self, result: ScanResult, callback: CleanCallback | None = None) -> CleanStats:
        """Delete every entry of result, parents first. A dry run only reports.

        Left alone: an excluded path, a reparse point, an entry still_offered no longer confirms, and one the
        trash refuses unless its path is in delete_for_good. With a platform sizes are measured at deletion,
        without one the adapter of this machine still stands for the trash.
        """
        deleted = 0
        trashed = 0
        skipped = 0
        failed = 0
        errors: list[str] = []
        space = _RemovedSpace(dry_run=self._dry_run)
        went_to_trash: dict[Path, bool] = {}

        def refuse(entry: JunkEntry, reason: str) -> None:
            nonlocal skipped
            _logger.warning("%s: %s", reason, entry.path)
            skipped += 1
            errors.append(f"{reason}: {entry.path}")
            if callback:
                callback(entry, False)

        _logger.info(
            "Starting clean: %d entries, dry_run=%s, use_trash=%s",
            len(result.entries),
            self._dry_run,
            self._use_trash,
        )

        for entry in sorted(result.entries, key=lambda entry: len(entry.path.parts)):
            holder = next((path for path in (entry.path, *entry.path.parents) if path in went_to_trash), None)
            if holder is not None:
                _logger.debug("Already removed with an earlier entry: %s", entry.path)
                deleted += 1
                trashed += went_to_trash[holder]
                if callback:
                    callback(entry, True)
                continue

            if is_gone(entry.path):
                _logger.debug("Path no longer exists, skipping: %s", entry.path)
                skipped += 1
                continue

            if self._exclusions.is_excluded(entry.path):
                refuse(entry, "Skipped protected path")
                continue

            if is_reparse_point(entry.path):
                refuse(entry, "Skipped symlink/junction")
                continue

            try:
                location = locate_entry(entry.path, entry.game_root if entry.location else None)
            except OSError as error:
                refuse(entry, str(error))
                failed += 1
                continue
            if not self._matches_scan_location(entry.location, location, space):
                refuse(entry, "Skipped, path changed since the scan")
                continue

            measured = self._measure(entry, location)
            size_bytes = entry.size_bytes if measured is None else reclaimable_allocation(measured.values())
            removal = self._try_remove(entry, location, size_bytes, measured, space)
            failure, in_trash = removal.failure, removal.in_trash
            if isinstance(failure, _NoLongerOfferedError):
                refuse(entry, str(failure))
                continue
            if isinstance(failure, TrashRefusedError):
                refuse(entry, "Skipped, the trash would not keep it")
                continue

            if failure is None:
                _logger.info(
                    "%s: %s (%d bytes)", "Dry run, would remove" if self._dry_run else "Removed", entry.path, size_bytes
                )
                deleted += 1
                trashed += in_trash
                went_to_trash[entry.path] = in_trash
            else:
                _logger.error("Failed to delete %s: %s", entry.path, failure)
                skipped += 1
                failed += 1
                errors.append(f"{entry.path}: {failure}")
            space.record(removal, measured, size_bytes)
            if callback:
                callback(entry, failure is None)

        _logger.info(
            "%s: %d entries, %d skipped, %d bytes moved to trash, %d bytes freed",
            "Dry run complete, would remove" if self._dry_run else "Clean complete",
            deleted,
            skipped,
            space.trashed,
            space.freed,
        )
        return CleanStats(
            deleted=deleted,
            trashed=trashed,
            skipped=skipped,
            errors=errors,
            bytes_freed=space.freed,
            bytes_trashed=space.trashed,
            failed=failed,
        )

    def _matches_scan_location(self, expected: EntryLocation | None, live: EntryLocation, space: _RemovedSpace) -> bool:
        if expected is None or (expected == live and not space.needs_content_check(live)):
            return True
        if expected.file_state is None or live.file_state is None:
            return False
        size, _, modified = live.file_state
        if replace(live, file_state=(size, expected.file_state[1], modified)) != expected:
            return False
        try:
            allocation = self._trash.file_allocation(live.resolved_path)
            return space.saw_link_removal(allocation, expected, live)
        except OSError:
            return False

    def _measure(self, entry: JunkEntry, location: EntryLocation) -> dict[Path, FileAllocation] | None:
        if self._platform is None and entry.allocation is None:
            return None
        return measure_files(location.resolved_path, self._trash)

    def _forecast(self, path: Path, size_bytes: int) -> _Removal:
        if not self._use_trash:
            return _Removal(for_good=True)
        if self._trash.keeps_trash(path, size_bytes):
            return _Removal(in_trash=True)
        if path in self._delete_for_good:
            return _Removal(for_good=True)
        return _Removal(failure=TrashRefusedError())

    def _verify_tree(self, entry: JunkEntry, location: EntryLocation) -> None:
        root = location.resolved_path
        if self._exclusions.is_excluded(root):
            raise OSError(f"Skipped protected path: {root}")
        if self._save_backups is not None and self._save_backups.overlaps(root):
            raise OSError(f"Skipped save backup storage: {root}")
        scope = entry.game_root.resolve(strict=True) if entry.game_root is not None else root.parent
        if root.is_mount() or any(
            mount.is_relative_to(root) or (root.is_relative_to(mount) and mount.is_relative_to(scope))
            for mount in self._trash.mount_points()
        ):
            raise OSError(f"Skipped mount in selection or its path: {root}")
        if not root.is_dir():
            return
        if entry.category in INSTALLER_CATEGORIES:
            raise OSError(f"Rescan to select individual installers: {entry.path}")
        for path, _ in walk_verified_tree(root, location.device):
            original = entry.path / path.relative_to(root)
            if path.match("steamapps/appmanifest_*.acf"):
                raise _NoLongerOfferedError("Skipped, no longer confirmed as junk")
            if self._exclusions.is_excluded(path) or self._exclusions.is_excluded(original):
                raise OSError(f"Skipped protected path inside selection: {path}")

    def _verify_location(self, entry: JunkEntry, location: EntryLocation) -> None:
        if is_reparse_point(entry.path):
            raise OSError(f"Path became a reparse point before deletion: {entry.path}")
        if locate_entry(entry.path, entry.game_root if entry.location else None) != location:
            raise OSError(f"Path changed before deletion: {entry.path}")

    def _verify_removal(self, entry: JunkEntry, location: EntryLocation) -> None:
        self._verify_tree(entry, location)
        if entry.category in INSTALLER_CATEGORIES and redistributable_label(location.resolved_path) is None:
            raise _NoLongerOfferedError("Skipped, installer metadata could not be confirmed")
        if not self._still_offered(entry):
            raise _NoLongerOfferedError("Skipped, no longer confirmed as junk")
        if location.file_state is None:
            self._verify_tree(entry, location)
        self._verify_location(entry, location)

    def _try_remove(
        self,
        entry: JunkEntry,
        location: EntryLocation,
        size_bytes: int,
        measured: dict[Path, FileAllocation] | None,
        space: _RemovedSpace,
    ) -> _Removal:
        try:
            self._verify_removal(entry, location)
            if space.remember_shared_content(measured):
                self._verify_removal(entry, location)
        except OSError as error:
            return _Removal(failure=error)
        if self._dry_run:
            return self._forecast(entry.path, size_bytes)

        path = location.resolved_path
        if self._use_trash:
            try:
                kept = self._trash.send_to_trash(path)
                if not kept and entry.path not in self._delete_for_good:
                    return _Removal(failure=OSError("The trash did not confirm keeping the item"))
                return _Removal(in_trash=kept)
            except TrashRefusedError as refusal:
                if entry.path not in self._delete_for_good:
                    return _Removal(failure=refusal)
            except OSError as error:
                return _Removal(failure=error)
            try:
                self._verify_removal(entry, location)
            except OSError as error:
                return _Removal(failure=error)
        try:
            self._delete(path)
        except OSError as error:
            return _Removal(failure=error, for_good=True)
        return _Removal(for_good=True)

    @staticmethod
    def _delete(path: Path) -> None:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
