import os
import re
import shutil
import stat
import zlib
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import file_digest, sha256
from io import BufferedRandom, FileIO
from ntpath import isreserved
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Final
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from send2trash.exceptions import TrashPermissionError

from steamcleaner.models.junk import EntryLocation
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.utils.fs import is_gone, locate_entry, open_verified_file, walk_verified_tree

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import IO

    from steamcleaner.platform.base import PlatformAdapter

_APP_ID: Final = re.compile(r"[1-9][0-9]{0,9}")
_ARCHIVE_NAME: Final = re.compile(r"([1-9][0-9]{0,9})-([a-f0-9]{64})(?:-([a-f0-9]{32}))?\.zip")
_MAX_APP_ID: Final = 2**32 - 1
_HASH_BLOCK_SIZE: Final = 1024 * 1024
_TRASH_DIRECTORY: Final = ".steamcleaner-trash"
_SAVE_DIRS: Final = frozenset(
    {"save", "saves", "savegames", "save_games", "savedata", "save_data", "config", "settings"}
)
_SAVE_EXTENSIONS: Final = frozenset({".sav", ".save", ".cfg", ".ini", ".conf"})
_SAVE_NAMES: Final = frozenset({"save.dat", "savegame.dat", "save_data.dat", "settings.dat"})


def _relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or any(part == ".." or "\\" in part or isreserved(part) for part in path.parts)
    ):
        raise ValueError(f"Unsafe relative path: {value}")
    return path


def _archive_paths(paths: Iterable[str]) -> list[PurePosixPath]:
    names: dict[str, PurePosixPath] = {}
    files: dict[str, PurePosixPath] = {}
    for value in paths:
        path = _relative_path(value)
        key = value.casefold()
        if key in files:
            raise ValueError(f"Duplicate archive path: {path}")
        files[key] = path
        for prefix in (path, *path.parents):
            other = names.setdefault(prefix.as_posix().casefold(), prefix)
            if other != prefix:
                raise ValueError(f"Ambiguous archive path: {path}")
    if any(parent.as_posix().casefold() in files for path in files.values() for parent in path.parents):
        raise ValueError("An archive path overlaps a file")
    return list(files.values())


@dataclass(frozen=True, slots=True, kw_only=True)
class SaveReview:
    source: EntryLocation
    files: tuple[EntryLocation, ...]

    def relative(self, file: EntryLocation) -> PurePosixPath:
        return PurePosixPath(*file.resolved_path.relative_to(self.source.resolved_path).parts)

    def suggestions(self) -> tuple[str, ...]:
        """Suggest common save and settings paths for manual confirmation."""
        suggested: set[str] = set()
        for file in self.files:
            path = self.relative(file)
            try:
                _relative_path(path.as_posix())
            except ValueError:
                continue
            directory = next((parent for parent in reversed(path.parents) if parent.name.lower() in _SAVE_DIRS), None)
            if directory is not None:
                suggested.add(directory.as_posix())
            elif path.suffix.lower() in _SAVE_EXTENSIONS or path.name.lower() in _SAVE_NAMES:
                suggested.add(path.as_posix())
        return tuple(sorted(suggested))

    def approve(self, app_id: str, paths: str) -> SavePlan:
        """Bind the reviewed contents to a Steam AppID and to the files the user chose to archive."""
        app_id = app_id.strip()
        if not valid_app_id(app_id):
            raise ValueError("Enter a valid Steam AppID")
        return SavePlan(app_id=int(app_id), review=self, files=self.select_contents(paths))

    def select_contents(self, paths: str) -> tuple[EntryLocation, ...]:
        requested = {line.strip().replace("\\", "/") for line in paths.splitlines() if line.strip()}
        selected = list(self.files) if requested == {"."} else self._select_files(requested)
        if not selected:
            raise ValueError("Choose at least one save or settings file")
        _archive_paths(self.relative(file).as_posix() for file in selected)
        return tuple(selected)

    def _select_files(self, requested: set[str]) -> list[EntryLocation]:
        paths = {_relative_path(value) for value in requested}
        missing = paths.copy()
        selected = []
        for file in self.files:
            relative = self.relative(file)
            matched = paths.intersection((relative, *relative.parents))
            if matched:
                selected.append(file)
                missing.difference_update(matched)
        if missing:
            raise ValueError(f"No files were found at {min(missing)}")
        return selected


@dataclass(frozen=True, slots=True, kw_only=True)
class SavePlan:
    app_id: int
    review: SaveReview
    files: tuple[EntryLocation, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class SaveArchive:
    location: EntryLocation
    app_id: int
    game: str
    saved_at: datetime

    @property
    def size_bytes(self) -> int:
        state = self.location.file_state
        return state[0] if state is not None else 0

    @property
    def short_id(self) -> str:
        match = _ARCHIVE_NAME.fullmatch(self.location.resolved_path.name)
        if match is None:
            return self.location.resolved_path.stem
        return f"{match[2][:10]}/{match[3][:4]}" if match[3] else match[2][:10]


def valid_app_id(app_id: str) -> bool:
    return _APP_ID.fullmatch(app_id) is not None and int(app_id) <= _MAX_APP_ID


class BackupTrashRefusedError(TrashRefusedError):
    def __init__(self, backup: SaveArchive) -> None:
        super().__init__("The system trash would not keep this backup")
        self.backup = backup


@dataclass(frozen=True, slots=True, kw_only=True)
class RestoreResult:
    restored: int
    conflicts: int


def _fingerprint(read: Callable[[int], bytes]) -> tuple[int, bytes]:
    checksum = 0
    digest = sha256()
    while chunk := read(_HASH_BLOCK_SIZE):
        checksum = zlib.crc32(chunk, checksum)
        digest.update(chunk)
    return checksum, digest.digest()


class SaveBackupStore:
    def __init__(self, directory: Path, platform: PlatformAdapter) -> None:
        self._directory = directory
        self._platform = platform

    @classmethod
    def for_user(cls, platform: PlatformAdapter) -> SaveBackupStore:
        return cls(platform.appdata_local() / "steamcleaner" / "save-backups", platform)

    def overlaps(self, path: Path) -> bool:
        directory = self._directory.resolve()
        return directory.is_relative_to(path) or path.is_relative_to(directory)

    def _require_directory(self, location: EntryLocation) -> None:
        path = location.resolved_path
        if locate_entry(path) != location or not path.is_dir():
            raise OSError(f"Directory changed: {path}")
        if path.is_mount() or any(mount.is_relative_to(path) for mount in self._platform.mount_points()):
            raise OSError(f"Directory contains a mount: {path}")
        if self.overlaps(path):
            raise OSError(f"Directory overlaps the save backup store: {path}")

    def review(self, location: EntryLocation) -> SaveReview:
        self._require_directory(location)
        files = []
        root = location.resolved_path
        for path, details in walk_verified_tree(root, location.device):
            if stat.S_ISDIR(details.st_mode):
                continue
            if not stat.S_ISREG(details.st_mode):
                raise OSError(f"Unsupported file in the game folder: {path}")
            files.append(locate_entry(path, observed=details))
        if not files:
            raise OSError(f"No files to back up: {root}")
        return SaveReview(source=location, files=tuple(sorted(files, key=lambda file: file.resolved_path.as_posix())))

    def verify(self, plan: SavePlan, location: EntryLocation) -> None:
        """Require the exact inventory the user approved, including files outside the backup selection."""
        current = self.review(location)
        if plan.review != current:
            raise OSError(f"Game folder changed since save review: {location.resolved_path}")
        if not 0 < plan.app_id <= _MAX_APP_ID or not plan.files or not set(plan.files).issubset(current.files):
            raise OSError("Invalid save backup plan")
        _archive_paths(current.relative(file).as_posix() for file in plan.files)

    def backup(self, plan: SavePlan, location: EntryLocation) -> bool:
        """Return True for a newly published archive and False for a verified identical archive."""
        self.verify(plan, location)
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        store = locate_entry(self._directory, self._directory.parent)
        reused = self._unchanged_backup(plan, store)
        if reused is not None:
            self.verify(plan, location)
            directory = self._archive_parent(reused.resolved_path, store)
            self._platform.synchronize_backup(reused.resolved_path, directory)
            self._platform.verify_backup_name(reused, directory)
            return False
        with TemporaryDirectory(dir=store.resolved_path) as staging:
            staged = Path(staging) / "backup.zip"
            with BufferedRandom(FileIO(self._platform.create_backup_file(staged), "r+")) as pending:
                self._write_backup(pending, plan)
                pending.flush()
                os.fsync(pending.fileno())
                written = os.fstat(pending.fileno())
                pending.seek(0)
                digest = file_digest(pending, "sha256").hexdigest()
                self.verify(plan, location)
                if locate_entry(self._directory, self._directory.parent) != store:
                    raise OSError("Save backup directory changed")
                prepared = locate_entry(staged)
                if (prepared.device, prepared.inode) != (written.st_dev, written.st_ino):
                    raise OSError(f"Staged backup changed since it was written: {staged}")
                destination = store.resolved_path / f"{plan.app_id}-{digest}.zip"
                return self._publish_pending(pending, destination, digest, store)

    def _unchanged_backup(self, plan: SavePlan, store: EntryLocation) -> EntryLocation | None:
        files = {plan.review.relative(file).as_posix(): file for file in plan.files}
        sizes: dict[str, int] = {}
        for name, location in files.items():
            assert location.file_state is not None
            sizes[name] = location.file_state[0]
        fingerprints = None
        for candidate, stored_digest in self._matching_backups(plan, store.resolved_path, sizes):
            if fingerprints is None:
                fingerprints = {}
                for name, location in files.items():
                    with open_verified_file(location) as source:
                        fingerprints[name] = _fingerprint(source.read)
            if self._archive_matches(candidate, stored_digest, fingerprints):
                return candidate
        return None

    @staticmethod
    def _matching_backups(
        plan: SavePlan, directory: Path, sizes: dict[str, int]
    ) -> Iterator[tuple[EntryLocation, str]]:
        comment = plan.review.source.resolved_path.name.encode("utf-8")
        for path in SaveBackupStore._backup_paths(directory):
            match = _ARCHIVE_NAME.fullmatch(path.name)
            if match is None or int(match[1]) != plan.app_id:
                continue
            try:
                location = locate_entry(path, directory)
                if location.file_state is None:
                    continue
                with open_verified_file(location) as source, ZipFile(source) as archive:
                    members = archive.infolist()
                    matches = (
                        archive.comment == comment
                        and len(members) == len(sizes)
                        and {member.filename: member.file_size for member in members} == sizes
                        and all(member.compress_type == ZIP_DEFLATED for member in members)
                    )
            except OSError, BadZipFile, RuntimeError, UnicodeError:
                continue
            if matches:
                yield location, match[2]

    @staticmethod
    def _archive_matches(candidate: EntryLocation, digest: str, fingerprints: dict[str, tuple[int, bytes]]) -> bool:
        try:
            with open_verified_file(candidate) as source, ZipFile(source) as archive:
                members = archive.infolist()
                if any(fingerprints[member.filename][0] != member.CRC for member in members):
                    return False
                for member in members:
                    with archive.open(member) as packed:
                        if _fingerprint(packed.read) != fingerprints[member.filename]:
                            return False
                source.seek(0)
                return file_digest(source, "sha256").hexdigest() == digest
        except OSError, BadZipFile, RuntimeError, UnicodeError, zlib.error:
            return False

    def _publish_pending(self, pending: BufferedRandom, destination: Path, digest: str, store: EntryLocation) -> bool:
        descriptor = pending.fileno()
        try:
            self._platform.publish_backup(descriptor, destination, store)
        except FileExistsError:
            observed = locate_entry(destination)
            with open_verified_file(observed) as existing:
                if file_digest(existing, "sha256").hexdigest() != digest:
                    raise OSError(f"A different file occupies the backup path: {destination}") from None
            self._platform.synchronize_backup(destination, store)
            self._platform.verify_backup_name(observed, store)
            return False
        observed = locate_entry(destination)
        written = os.fstat(descriptor)
        if (observed.device, observed.inode) != (written.st_dev, written.st_ino):
            raise OSError(f"Published backup changed during verification: {destination}")
        pending.seek(0)
        published_digest = file_digest(pending, "sha256").hexdigest()
        if published_digest != digest:
            self._platform.quarantine_backup(destination, descriptor, store)
            raise OSError(f"Published backup does not match its recorded SHA-256: {destination}")
        self._platform.verify_backup_name(observed, store)
        return True

    @staticmethod
    def _write_backup(output: IO[bytes], plan: SavePlan) -> None:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            archive.comment = plan.review.source.resolved_path.name.encode("utf-8")
            for file in plan.files:
                relative = plan.review.relative(file)
                member_info = ZipInfo(relative.as_posix())
                member_info.compress_type = ZIP_DEFLATED
                with (
                    open_verified_file(file) as source,
                    archive.open(member_info, "w", force_zip64=True) as member,
                ):
                    shutil.copyfileobj(source, member)

    def archives(self) -> list[SaveArchive]:
        archives, _ = self.catalog()
        return archives

    def catalog(self) -> tuple[list[SaveArchive], list[Path]]:
        """Return verified archives and unreadable items that have a recognized archive name."""
        try:
            directory = locate_entry(self._directory, self._directory.parent).resolved_path
        except FileNotFoundError:
            return [], []
        archives = []
        unreadable = []
        for path in self._backup_paths(directory):
            match = _ARCHIVE_NAME.fullmatch(path.name)
            if not match or int(match[1]) > _MAX_APP_ID:
                continue
            try:
                if not S_ISREG(path.stat().st_mode):
                    continue
                location = locate_entry(path)
                with open_verified_file(location) as source:
                    if file_digest(source, "sha256").hexdigest() != match[2]:
                        unreadable.append(path)
                        continue
                    source.seek(0)
                    with ZipFile(source) as archive:
                        game = archive.comment.decode("utf-8", errors="replace") or path.name
                saved_at = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            except FileNotFoundError:
                continue
            except OSError, BadZipFile, OverflowError, RuntimeError, UnicodeError:
                unreadable.append(path)
                continue
            archives.append(SaveArchive(location=location, app_id=int(match[1]), game=game, saved_at=saved_at))
        return sorted(archives, key=lambda archive: archive.saved_at, reverse=True), sorted(unreadable)

    def archive_files(self, backup: SaveArchive) -> list[PurePosixPath]:
        directory = locate_entry(self._directory, self._directory.parent)
        self._archive_parent(backup.location.resolved_path, directory)
        with open_verified_file(backup.location) as source, ZipFile(source) as archive:
            return _archive_paths(archive.namelist())

    @staticmethod
    def _backup_paths(directory: Path) -> Iterator[Path]:
        yield from directory.iterdir()
        try:
            returned = locate_entry(directory / _TRASH_DIRECTORY, directory).resolved_path
            yield from returned.iterdir()
        except OSError:
            return

    @staticmethod
    def _archive_parent(path: Path, store: EntryLocation) -> EntryLocation:
        if path.parent == store.resolved_path:
            return store
        if path.parent == store.resolved_path / _TRASH_DIRECTORY:
            return locate_entry(path.parent, store.resolved_path)
        raise OSError(f"Invalid save backup outside its store: {path}")

    def remove_archive(self, backup: SaveArchive, *, permanent: bool = False, dry_run: bool = False) -> None:
        """Remove only the reviewed archive after rechecking both its name and its contents."""
        store = locate_entry(self._directory, self._directory.parent)
        location = backup.location
        path = location.resolved_path
        match = _ARCHIVE_NAME.fullmatch(path.name)
        state = location.file_state
        if match is None or int(match[1]) != backup.app_id or state is None:
            raise OSError(f"Invalid save backup for removal: {path}")
        directory = self._archive_parent(path, store)
        self._platform.verify_backup_name(location, directory)
        if dry_run:
            with open_verified_file(location) as source:
                if file_digest(source, "sha256").hexdigest() != match[2]:
                    raise OSError(f"Save backup changed since it was listed: {path}")
            if not permanent and not self._platform.keeps_trash(path, state[0]):
                raise TrashRefusedError("The system trash would not keep this backup")
            return
        if permanent:
            self._platform.remove_backup(location, directory, match[2])
        else:
            self._trash_archive(backup, store, directory, match[2])

    @staticmethod
    def _same_archive_at(path: Path, directory: EntryLocation, expected: EntryLocation) -> EntryLocation:
        current = locate_entry(path, directory.resolved_path)
        if (current.device, current.inode) != (expected.device, expected.inode):
            raise OSError(f"Backup changed during removal: {path}")
        return current

    def _trash_archive(self, backup: SaveArchive, store: EntryLocation, directory: EntryLocation, digest: str) -> None:
        original = backup.location.resolved_path
        trash_path = store.resolved_path / _TRASH_DIRECTORY
        trash_path.mkdir(mode=0o700, exist_ok=True)
        holding = locate_entry(trash_path, store.resolved_path)
        temporary = holding.resolved_path / f"{backup.app_id}-{digest}-{uuid4().hex}.zip"
        self._platform.move_backup(backup.location, directory, temporary, holding, digest, require_posix_private=True)
        try:
            staged = self._same_archive_at(temporary, holding, backup.location)
            self._platform.verify_backup_name(staged, holding)
            if not self._platform.send_to_trash(temporary):
                raise OSError("The system trash did not confirm keeping this backup")
            try:
                remaining = temporary.lstat()
            except FileNotFoundError:
                return
            if (remaining.st_dev, remaining.st_ino) == (staged.device, staged.inode):
                raise OSError(f"Save backup is still present after removal: {temporary}")
        except OSError as error:
            if is_gone(temporary):
                raise
            if isinstance(error, TrashPermissionError | TrashRefusedError):
                current = self._same_archive_at(temporary, holding, backup.location)
                with open_verified_file(current) as source:
                    if file_digest(source, "sha256").hexdigest() != digest:
                        raise OSError(f"Backup changed during removal: {temporary}") from error
                raise BackupTrashRefusedError(replace(backup, location=current)) from error
            try:
                restored = self._same_archive_at(temporary, holding, backup.location)
                self._platform.move_backup(restored, holding, original, directory, digest)
            except OSError as recovery_error:
                raise OSError(f"Could not return backup from {temporary}: {recovery_error}") from error
            raise

    def restore(
        self,
        backup: SaveArchive,
        installed_game: Callable[[int], EntryLocation],
        *,
        confirmed_target: EntryLocation | None = None,
    ) -> RestoreResult:
        """Restore only to the installed game the user confirmed, when a target was shown."""
        target = installed_game(backup.app_id)
        if confirmed_target is not None and target != confirmed_target:
            raise OSError("The installed game changed since you confirmed the restore")
        self._require_directory(target)
        store = locate_entry(self._directory, self._directory.parent)
        path = backup.location.resolved_path
        self._archive_parent(path, store)
        if locate_entry(path) != backup.location:
            raise OSError("Save backup changed since it was listed")
        root = target.resolved_path
        with TemporaryDirectory(dir=root) as staging:
            with open_verified_file(backup.location) as source, ZipFile(source) as archive:
                files = self._stage_restore(archive, Path(staging))
            if installed_game(backup.app_id) != target:
                raise OSError("Backup or installed game changed during restore")
            self._require_directory(target)
            restored = 0
            conflicts = 0
            for relative, temporary in files:
                try:
                    self._platform.publish_restored_file(temporary, target, relative)
                except FileExistsError:
                    conflicts += 1
                except OSError as error:
                    raise OSError(f"Restored {restored} files before encountering an error: {error}") from error
                else:
                    restored += 1
        return RestoreResult(restored=restored, conflicts=conflicts)

    @staticmethod
    def _stage_restore(archive: ZipFile, staging: Path) -> list[tuple[PurePosixPath, Path]]:
        files = []
        members = archive.infolist()
        paths = _archive_paths(member.filename for member in members)
        for member, path in zip(members, paths, strict=True):
            temporary = staging / str(len(files))
            with archive.open(member) as source, temporary.open("xb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
            files.append((path, temporary))
        if not files:
            raise ValueError("Save backup is empty")
        return files
