import ctypes
import errno
import os
import stat
import sys
from contextlib import ExitStack, contextmanager, suppress
from hashlib import file_digest
from io import FileIO
from typing import TYPE_CHECKING, Final
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path, PurePosixPath

    from steamcleaner.models.junk import EntryLocation

_LINK_UNAVAILABLE: Final = frozenset({errno.ENOTSUP, errno.ENOSYS, errno.EPERM})
_RENAME_NOREPLACE: Final = 1
_RENAME_EXCL: Final = 4


@contextmanager
def _open_directory(path: Path | str, parent: int | None = None) -> Generator[int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _rename_new(source_parent: int, source: str, target_parent: int, target: str) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    try:
        if sys.platform == "darwin":
            rename, flags = library.renameatx_np, _RENAME_EXCL
        else:
            rename, flags = library.renameat2, _RENAME_NOREPLACE
    except AttributeError as error:
        raise OSError(errno.ENOTSUP, "Atomic restore is unavailable on this filesystem", target) from error
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(source_parent, os.fsencode(source), target_parent, os.fsencode(target), flags):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def _publish_new(source_parent: int, source: str, target_parent: int, target: str) -> None:
    try:
        os.link(source, target, src_dir_fd=source_parent, dst_dir_fd=target_parent, follow_symlinks=False)
    except OSError as error:
        if error.errno not in _LINK_UNAVAILABLE:
            raise
        _rename_new(source_parent, source, target_parent, target)


type DirectoryBinding = tuple[int | None, Path | str, os.stat_result]


def _bind_path(path: Path, handles: ExitStack) -> tuple[int, list[DirectoryBinding]]:
    root, *descendants = path.parts
    descriptor = handles.enter_context(_open_directory(root))
    bindings: list[DirectoryBinding] = [(None, root, os.fstat(descriptor))]
    for part in descendants:
        child = handles.enter_context(_open_directory(part, descriptor))
        bindings.append((descriptor, part, os.fstat(child)))
        descriptor = child
    return descriptor, bindings


def _matches_directory(descriptor: int, expected: EntryLocation) -> bool:
    details = os.fstat(descriptor)
    return (details.st_dev, details.st_ino) == (expected.device, expected.inode)


def _sync_bound_backup(destination: Path, target: int, bindings: list[DirectoryBinding]) -> None:
    try:
        for descriptor in (target, *(parent for parent, _, _ in reversed(bindings) if parent is not None)):
            os.fsync(descriptor)
    except OSError as error:
        raise OSError(
            f"Archive was published, but its directory could not be synchronized: {destination}: {error}"
        ) from error


def _verify_backup_file(observed: EntryLocation, store: EntryLocation, target: int) -> os.stat_result:
    destination = observed.resolved_path
    actual = os.stat(destination.name, dir_fd=target, follow_symlinks=False)
    state = (actual.st_size, actual.st_ctime_ns, actual.st_mtime_ns)
    if (
        not _matches_directory(target, store)
        or (actual.st_dev, actual.st_ino) != (observed.device, observed.inode)
        or state != observed.file_state
    ):
        raise OSError(f"Published backup changed during verification: {destination}")
    return actual


def verify_backup_name(observed: EntryLocation, store: EntryLocation) -> None:
    with ExitStack() as handles:
        target, bindings = _bind_path(observed.resolved_path.parent, handles)
        _verify_backup_file(observed, store, target)
        _check_bindings(bindings)


def synchronize_backup(destination: Path, store: EntryLocation) -> None:
    with ExitStack() as handles:
        target, bindings = _bind_path(destination.parent, handles)
        if not _matches_directory(target, store):
            raise OSError(f"Save backup directory changed: {destination.parent}")
        _sync_bound_backup(destination, target, bindings)
        _check_bindings(bindings)


def publish_backup(descriptor: int, destination: Path, store: EntryLocation) -> None:
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "Safe descriptor-based backup publication is unavailable", destination)
    with ExitStack() as handles:
        target, bindings = _bind_path(destination.parent, handles)
        if not _matches_directory(target, store):
            raise OSError(f"Save backup directory changed: {destination.parent}")
        prepared = os.fstat(descriptor)
        _check_bindings(bindings)
        os.link(f"/proc/self/fd/{descriptor}", destination.name, dst_dir_fd=target, follow_symlinks=True)
        published = os.stat(destination.name, dir_fd=target, follow_symlinks=False)
        if not os.path.samestat(published, prepared):
            raise OSError(f"Backup name changed during publication: {destination}")
        try:
            _sync_bound_backup(destination, target, bindings)
        finally:
            try:
                _check_bindings(bindings)
            except OSError:
                _retract_publication(target, destination.name, prepared)
                raise


def quarantine_backup(destination: Path, descriptor: int, store: EntryLocation) -> None:
    with ExitStack() as handles:
        target, bindings = _bind_path(destination.parent, handles)
        if not _matches_directory(target, store):
            raise OSError(f"Save backup directory changed: {destination.parent}")
        previous = os.stat(destination.name, dir_fd=target, follow_symlinks=False)
        if os.path.samestat(previous, os.fstat(descriptor)):
            _check_bindings(bindings)
            _retract_publication(target, destination.name, previous, keep=True)


@contextmanager
def _verified_backup_claim(observed: EntryLocation, store: EntryLocation, digest: str) -> Generator[tuple[int, int]]:
    path = observed.resolved_path
    with ExitStack() as handles:
        parent, bindings = _bind_path(path.parent, handles)
        previous = _verify_backup_file(observed, store, parent)
        _check_bindings(bindings)
        holding = _retract_publication(parent, path.name, previous, keep=True)
        if holding is None:
            raise OSError(f"Backup changed during removal: {path}")
        retained = path.parent / holding / "file"
        try:
            try:
                private = handles.enter_context(_open_directory(holding, parent))
            except OSError as error:
                try:
                    _rename_new(parent, f"{holding}/file", parent, path.name)
                except OSError as recovery_error:
                    raise OSError(f"Backup kept at {retained}: {recovery_error}") from error
                raise

            try:
                descriptor = os.open("file", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private)
                with FileIO(descriptor, "rb") as source:
                    held = os.fstat(descriptor)
                    if not os.path.samestat(held, previous) or file_digest(source, "sha256").hexdigest() != digest:
                        raise OSError(f"Save backup changed since it was listed: {path}")
                    after = os.fstat(descriptor)
                    if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                        held.st_size,
                        held.st_mtime_ns,
                        held.st_ctime_ns,
                    ):
                        raise OSError(f"Backup changed during removal: {path}")
                    _check_bindings(bindings)
                    yield private, parent
            except OSError as error:
                try:
                    _publish_new(private, "file", parent, path.name)
                    with suppress(FileNotFoundError):
                        os.unlink("file", dir_fd=private)
                except OSError as recovery_error:
                    raise OSError(f"Backup kept at {retained}: {recovery_error}") from error
                raise
        finally:
            with suppress(OSError):
                os.rmdir(holding, dir_fd=parent)


def _verify_macos_staging_acl(descriptor: int, directory: Path) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    library.acl_get_fd.argtypes = (ctypes.c_int,)
    library.acl_get_fd.restype = ctypes.c_void_p
    library.acl_free.argtypes = (ctypes.c_void_p,)
    library.acl_free.restype = ctypes.c_int
    ctypes.set_errno(0)
    acl = library.acl_get_fd(descriptor)
    if acl is not None:
        library.acl_free(acl)
        raise PermissionError(f"Backup staging directory has an extended ACL: {directory}")
    failure = ctypes.get_errno()
    if failure != errno.ENOENT:
        raise OSError(failure or errno.EIO, "Could not verify backup staging ACL", directory)


def move_backup(
    observed: EntryLocation,
    store: EntryLocation,
    destination: Path,
    target: EntryLocation,
    digest: str,
    *,
    require_posix_private: bool = False,
) -> None:
    with ExitStack() as handles:
        parent, bindings = _bind_path(destination.parent, handles)
        if not _matches_directory(parent, target):
            raise OSError(f"Backup destination directory changed: {destination.parent}")
        if require_posix_private:
            details = os.fstat(parent)
            if details.st_uid != os.geteuid() or stat.S_IMODE(details.st_mode) & 0o077:
                raise PermissionError(f"Backup destination directory must be private: {destination.parent}")
            if sys.platform == "darwin":
                _verify_macos_staging_acl(parent, destination.parent)
        with _verified_backup_claim(observed, store, digest) as (private, _):
            _check_bindings(bindings)
            _rename_new(private, "file", parent, destination.name)


def remove_backup(observed: EntryLocation, store: EntryLocation, digest: str) -> None:
    with _verified_backup_claim(observed, store, digest) as (private, _):
        os.unlink("file", dir_fd=private)


def _check_bindings(bindings: list[DirectoryBinding]) -> None:
    for parent, name, identity in bindings:
        if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), identity):
            raise OSError(f"Directory moved or was replaced: {name}")


def _retract_publication(parent: int, name: str, staged: os.stat_result, *, keep: bool = False) -> str | None:
    try:
        published = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not os.path.samestat(published, staged):
        return
    holding = f".steamcleaner-recovery-{uuid4().hex}"
    os.mkdir(holding, mode=0o700, dir_fd=parent)
    try:
        with _open_directory(holding, parent) as private:
            os.rename(name, "file", src_dir_fd=parent, dst_dir_fd=private)
            held = os.stat("file", dir_fd=private, follow_symlinks=False)
            if not os.path.samestat(held, staged):
                _publish_new(private, "file", parent, name)
            elif keep:
                return holding
            with suppress(FileNotFoundError):
                os.unlink("file", dir_fd=private)
    except OSError as error:
        raise OSError(f"Restore path changed. Any displaced file was kept in {holding}: {error}") from error
    finally:
        with suppress(OSError):
            os.rmdir(holding, dir_fd=parent)
    return None


def publish_restored_file(staged: Path, target: EntryLocation, relative: PurePosixPath) -> None:
    with ExitStack() as handles:
        source = handles.enter_context(_open_directory(staged.parent))
        prepared = os.stat(staged.name, dir_fd=source, follow_symlinks=False)
        parent, bindings = _bind_path(target.resolved_path, handles)
        if not _matches_directory(parent, target):
            raise OSError(f"Restore directory changed: {target.resolved_path}")
        for part in relative.parts[:-1]:
            with suppress(FileExistsError):
                os.mkdir(part, dir_fd=parent)
            try:
                child = handles.enter_context(_open_directory(part, parent))
            except NotADirectoryError as error:
                raise FileExistsError(f"A file already occupies restore directory {part}") from error
            directory = os.fstat(child)
            if not stat.S_ISDIR(directory.st_mode) or directory.st_dev != target.device:
                raise OSError(f"Restore path crosses a mount: {part}")
            bindings.append((parent, part, directory))
            parent = child
        _check_bindings(bindings)
        _publish_new(source, staged.name, parent, relative.name)
        try:
            _check_bindings(bindings)
        except OSError:
            _retract_publication(parent, relative.name, prepared)
            raise
