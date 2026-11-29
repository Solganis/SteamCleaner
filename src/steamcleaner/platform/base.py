import abc
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from send2trash import send2trash

from steamcleaner.platform import posix_recovery

if TYPE_CHECKING:
    from pathlib import Path, PurePosixPath

    from steamcleaner.models.junk import EntryLocation

POSIX_BLOCK_BYTES: Final = 512


class TrashRefusedError(OSError):
    """The trash would not keep the path. Nothing was deleted for good."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FileAllocation:
    allocated_bytes: int
    file_id: tuple[int, int]
    link_count: int


class PlatformAdapter(abc.ABC):
    @abc.abstractmethod
    def read_registry_str(self, key: str, subkey: str, value_name: str) -> str | None:
        """Read a string value from the platform registry (Windows-only concept)."""

    @abc.abstractmethod
    def list_registry_subkeys(self, key: str, subkey: str) -> list[str]:
        """List subkey names under a registry path."""

    @abc.abstractmethod
    def has_registry(self) -> bool:
        """Return whether the platform has a registry that read_registry_dword can read."""

    @abc.abstractmethod
    def read_registry_dword(self, key: str, subkey: str, value_name: str) -> int | None:
        """Read a DWORD from the 32-bit registry view, where Steam's install-script records were observed."""

    @abc.abstractmethod
    def appdata_local(self) -> Path:
        """Return the local application data directory."""

    @abc.abstractmethod
    def appdata_roaming(self) -> Path:
        """Return the roaming application data directory."""

    @abc.abstractmethod
    def home(self) -> Path:
        """Return the user home directory."""

    @abc.abstractmethod
    def program_files(self) -> list[Path]:
        """Return Program Files directories (or equivalent)."""

    @abc.abstractmethod
    def programdata(self) -> Path:
        """Return the shared application data directory (ProgramData on Windows)."""

    def file_allocation(self, path: Path) -> FileAllocation:
        """Return the disk space a file holds, without following a symlink. OSError when it cannot be inspected."""
        file_stat = path.lstat()
        return FileAllocation(
            allocated_bytes=file_stat.st_blocks * POSIX_BLOCK_BYTES,
            file_id=(file_stat.st_dev, file_stat.st_ino),
            link_count=file_stat.st_nlink,
        )

    def keeps_trash(self, path: Path, size_bytes: int) -> bool:
        """Forecast whether send_to_trash would move an item of this size at path. Used by a dialog and a dry run."""
        return True

    def mount_points(self) -> frozenset[Path]:
        return frozenset()

    def create_backup_file(self, path: Path) -> int:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
        return os.open(path, flags, 0o600)

    def publish_backup(self, descriptor: int, destination: Path, store: EntryLocation) -> None:
        """Publish a completed backup and flush the directory entries it depends on."""
        posix_recovery.publish_backup(descriptor, destination, store)

    def verify_backup_name(self, observed: EntryLocation, store: EntryLocation) -> None:
        posix_recovery.verify_backup_name(observed, store)

    def synchronize_backup(self, destination: Path, store: EntryLocation) -> None:
        """Flush the directory entries of a backup already published by a prior attempt."""
        posix_recovery.synchronize_backup(destination, store)

    def quarantine_backup(self, destination: Path, descriptor: int, store: EntryLocation) -> None:
        """Move this attempt's bad archive aside without displacing a different file."""
        posix_recovery.quarantine_backup(destination, descriptor, store)

    def move_backup(
        self,
        observed: EntryLocation,
        store: EntryLocation,
        destination: Path,
        target: EntryLocation,
        digest: str,
        *,
        require_posix_private: bool = False,
    ) -> None:
        """Move a verified archive between identified directories without overwriting."""
        posix_recovery.move_backup(
            observed, store, destination, target, digest, require_posix_private=require_posix_private
        )

    def remove_backup(self, observed: EntryLocation, store: EntryLocation, digest: str) -> None:
        """Permanently remove the confirmed archive without deleting a replacement at its name."""
        posix_recovery.remove_backup(observed, store, digest)

    def publish_restored_file(self, staged: Path, target: EntryLocation, relative: PurePosixPath) -> None:
        """Place a prepared file in a verified installation without overwriting an existing name."""
        posix_recovery.publish_restored_file(staged, target, relative)

    def send_to_trash(self, path: Path) -> bool:
        """Move path to the trash and return whether the trash holds it.

        Raises:
            TrashRefusedError: The trash would not keep it. Nothing was deleted for good.
            OSError: The move failed.
        """
        send2trash(str(path))
        return True

    def wine_prefixes(self) -> list[Path]:  # pragma: no cover - default only used by WindowsAdapter
        """Return discovered Wine/Proton drive_c paths. Empty on Windows."""
        return []
