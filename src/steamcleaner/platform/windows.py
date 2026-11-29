import ctypes
import ctypes.wintypes
import logging
import os
import stat
import winreg
from contextlib import ExitStack, contextmanager
from hashlib import file_digest
from io import FileIO
from msvcrt import get_osfhandle, open_osfhandle
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final
from uuid import uuid4

from steamcleaner.platform.base import FileAllocation, PlatformAdapter
from steamcleaner.platform.recycle_bin import forecast_keeps, recycle
from steamcleaner.utils.fs import locate_entry

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import PurePosixPath

    from steamcleaner.models.junk import EntryLocation

_logger = logging.getLogger(__name__)

_FILE_READ_ATTRIBUTES: Final = 0x80
_FILE_LIST_DIRECTORY: Final = 0x1
_FILE_SHARE_READ: Final = 0x1
_FILE_SHARE_READ_WRITE: Final = 0x3
_DELETE: Final = 0x00010000
_GENERIC_READ: Final = 0x80000000
_GENERIC_READ_WRITE: Final = 0xC0000000
_CREATE_NEW: Final = 1
_FILE_FLAG_WRITE_THROUGH: Final = 0x80000000
_FILE_RENAME_INFORMATION: Final = 10
_FILE_SHARE_ALL: Final = 0x7
_OPEN_EXISTING: Final = 3
_FILE_FLAG_BACKUP_SEMANTICS: Final = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
_FILE_STANDARD_INFO_CLASS: Final = 1
_FILE_DISPOSITION_INFO_CLASS: Final = 4
_INVALID_HANDLE: Final = ctypes.wintypes.HANDLE(-1).value
_EXTENDED_PREFIX: Final = "\\\\?\\"


class _FileStandardInfo(ctypes.Structure):
    _fields_ = (
        ("AllocationSize", ctypes.c_longlong),
        ("EndOfFile", ctypes.c_longlong),
        ("NumberOfLinks", ctypes.wintypes.DWORD),
        ("DeletePending", ctypes.wintypes.BOOLEAN),
        ("Directory", ctypes.wintypes.BOOLEAN),
    )


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = (("DeleteFile", ctypes.wintypes.BOOLEAN),)


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = (
        ("dwFileAttributes", ctypes.wintypes.DWORD),
        ("ftCreationTime", ctypes.wintypes.FILETIME),
        ("ftLastAccessTime", ctypes.wintypes.FILETIME),
        ("ftLastWriteTime", ctypes.wintypes.FILETIME),
        ("dwVolumeSerialNumber", ctypes.wintypes.DWORD),
        ("nFileSizeHigh", ctypes.wintypes.DWORD),
        ("nFileSizeLow", ctypes.wintypes.DWORD),
        ("nNumberOfLinks", ctypes.wintypes.DWORD),
        ("nFileIndexHigh", ctypes.wintypes.DWORD),
        ("nFileIndexLow", ctypes.wintypes.DWORD),
    )


class _FileRenameInformation(ctypes.Structure):
    _fields_ = (
        ("flags", ctypes.wintypes.DWORD),
        ("root", ctypes.wintypes.HANDLE),
        ("length", ctypes.wintypes.DWORD),
        ("name", ctypes.wintypes.WCHAR * 1),
    )


class _IoStatusBlock(ctypes.Structure):
    _fields_ = (("status", ctypes.c_void_p), ("information", ctypes.c_size_t))


def _load_kernel32() -> ctypes.WinDLL:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (
        ctypes.wintypes.LPCWSTR,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.HANDLE,
    )
    kernel32.CreateFileW.restype = ctypes.wintypes.HANDLE
    kernel32.GetFileInformationByHandleEx.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
    )
    kernel32.GetFileInformationByHandleEx.restype = ctypes.wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = (ctypes.wintypes.HANDLE, ctypes.c_void_p)
    kernel32.GetFileInformationByHandle.restype = ctypes.wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
    )
    kernel32.SetFileInformationByHandle.restype = ctypes.wintypes.BOOL
    kernel32.CloseHandle.argtypes = (ctypes.wintypes.HANDLE,)
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
    kernel32.GetVolumePathNameW.argtypes = (ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPWSTR, ctypes.wintypes.DWORD)
    kernel32.GetVolumePathNameW.restype = ctypes.wintypes.BOOL
    kernel32.GetDiskFreeSpaceW.argtypes = (
        ctypes.wintypes.LPCWSTR,
        ctypes.wintypes.LPDWORD,
        ctypes.wintypes.LPDWORD,
        ctypes.wintypes.LPDWORD,
        ctypes.wintypes.LPDWORD,
    )
    kernel32.GetDiskFreeSpaceW.restype = ctypes.wintypes.BOOL
    return kernel32


_KERNEL32: Final = _load_kernel32()


def _load_ntdll() -> ctypes.WinDLL:
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtSetInformationFile.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(_IoStatusBlock),
        ctypes.c_void_p,
        ctypes.wintypes.ULONG,
        ctypes.c_int,
    )
    ntdll.NtSetInformationFile.restype = ctypes.c_long
    ntdll.RtlNtStatusToDosError.argtypes = (ctypes.c_long,)
    ntdll.RtlNtStatusToDosError.restype = ctypes.wintypes.ULONG
    return ntdll


_NTDLL: Final = _load_ntdll()


def _extended_path(path: Path) -> str:
    """Return the `\\\\?\\` form of an absolute path, which lifts the 260-character limit."""
    absolute = os.path.abspath(path)
    if absolute.startswith(_EXTENDED_PREFIX):
        return absolute
    if absolute.startswith("\\\\"):
        return f"{_EXTENDED_PREFIX}UNC\\{absolute[2:]}"
    return f"{_EXTENDED_PREFIX}{absolute}"


def _query_cluster_bytes(extended_path: str) -> int:
    volume_root = ctypes.create_unicode_buffer(len(extended_path) + 1)
    sectors_per_cluster = ctypes.wintypes.DWORD()
    bytes_per_sector = ctypes.wintypes.DWORD()
    free_clusters = ctypes.wintypes.DWORD()
    total_clusters = ctypes.wintypes.DWORD()
    if not _KERNEL32.GetVolumePathNameW(
        extended_path, volume_root, len(volume_root)
    ) or not _KERNEL32.GetDiskFreeSpaceW(
        volume_root.value,
        ctypes.byref(sectors_per_cluster),
        ctypes.byref(bytes_per_sector),
        ctypes.byref(free_clusters),
        ctypes.byref(total_clusters),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return sectors_per_cluster.value * bytes_per_sector.value


@contextmanager
def _pin_directory(path: Path) -> Generator[tuple[EntryLocation, int]]:
    handle = _KERNEL32.CreateFileW(
        _extended_path(path),
        _FILE_READ_ATTRIBUTES | _FILE_LIST_DIRECTORY,
        _FILE_SHARE_READ_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        location = locate_entry(path)
        if not path.is_dir():
            raise NotADirectoryError(str(path))
        yield location, handle
    finally:
        _KERNEL32.CloseHandle(handle)


def _rename_open_file(handle: int, parent: int, name: str) -> None:
    filename = name.encode("utf-16-le")
    buffer = ctypes.create_string_buffer(ctypes.sizeof(_FileRenameInformation) + len(filename))
    rename = _FileRenameInformation.from_buffer(buffer)
    rename.root = parent
    rename.length = len(filename)
    ctypes.memmove(ctypes.addressof(buffer) + _FileRenameInformation.name.offset, filename, len(filename))
    status = _NTDLL.NtSetInformationFile(
        handle, ctypes.byref(_IoStatusBlock()), buffer, len(buffer), _FILE_RENAME_INFORMATION
    )
    if status:
        raise ctypes.WinError(_NTDLL.RtlNtStatusToDosError(status))


def _rename_restored_file(staged: Path, parent: int, name: str) -> None:
    """Publish a complete file by its handle, relative to the open destination directory."""
    handle = _KERNEL32.CreateFileW(
        _extended_path(staged), _DELETE, _FILE_SHARE_ALL, None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _rename_open_file(handle, parent, name)
    finally:
        _KERNEL32.CloseHandle(handle)


@contextmanager
def _verified_backup_handle(observed: EntryLocation, store: EntryLocation, digest: str) -> Generator[tuple[int, int]]:
    path = observed.resolved_path
    with _pin_directory(path.parent) as (location, parent):
        if location != store:
            raise OSError(f"Save backup directory changed: {path.parent}")
        handle = _KERNEL32.CreateFileW(
            _extended_path(path),
            _DELETE | _GENERIC_READ,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            descriptor = open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _KERNEL32.CloseHandle(handle)
            raise
        with FileIO(descriptor, "rb") as source:
            details = os.fstat(descriptor)
            if (
                not stat.S_ISREG(details.st_mode)
                or (details.st_dev, details.st_ino) != (observed.device, observed.inode)
                or locate_entry(path) != observed
            ):
                raise OSError(f"Backup changed during removal: {path}")
            if file_digest(source, "sha256").hexdigest() != digest:
                raise OSError(f"Save backup changed since it was listed: {path}")
            yield handle, parent


class WindowsAdapter(PlatformAdapter):
    _HKEY_MAP: ClassVar[dict[str, int]] = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKCU": winreg.HKEY_CURRENT_USER,
    }

    def __init__(self) -> None:
        self._cluster_bytes_by_volume: dict[int, int] = {}

    def keeps_trash(self, path: Path, size_bytes: int) -> bool:
        return forecast_keeps(path, size_bytes)

    def send_to_trash(self, path: Path) -> bool:
        return recycle(path)

    def create_backup_file(self, path: Path) -> int:
        handle = _KERNEL32.CreateFileW(
            _extended_path(path),
            _GENERIC_READ_WRITE | _DELETE,
            _FILE_SHARE_ALL,
            None,
            _CREATE_NEW,
            _FILE_FLAG_WRITE_THROUGH,
            None,
        )
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            _KERNEL32.CloseHandle(handle)
            raise

    def publish_backup(self, descriptor: int, destination: Path, store: EntryLocation) -> None:
        with _pin_directory(destination.parent) as (location, parent):
            if location != store:
                raise OSError(f"Save backup directory changed: {destination.parent}")
            _rename_open_file(get_osfhandle(descriptor), parent, destination.name)
            os.fsync(descriptor)

    def verify_backup_name(self, observed: EntryLocation, store: EntryLocation) -> None:
        destination = observed.resolved_path
        with _pin_directory(destination.parent) as (location, _):
            if location != store or locate_entry(destination) != observed:
                raise OSError(f"Published backup changed during verification: {destination}")

    def synchronize_backup(self, destination: Path, store: EntryLocation) -> None:
        with _pin_directory(destination.parent) as (location, _):
            if location != store:
                raise OSError(f"Save backup directory changed: {destination.parent}")
            with destination.open("r+b") as archive:
                os.fsync(archive.fileno())

    def quarantine_backup(self, destination: Path, descriptor: int, store: EntryLocation) -> None:
        with _pin_directory(destination.parent) as (location, parent):
            if location != store:
                raise OSError(f"Save backup directory changed: {destination.parent}")
            _rename_open_file(get_osfhandle(descriptor), parent, f".steamcleaner-recovery-{uuid4().hex}")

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
        with (
            _pin_directory(destination.parent) as (location, parent),
            _verified_backup_handle(observed, store, digest) as (handle, _),
        ):
            if location != target:
                raise OSError(f"Backup destination directory changed: {destination.parent}")
            _rename_open_file(handle, parent, destination.name)

    def remove_backup(self, observed: EntryLocation, store: EntryLocation, digest: str) -> None:
        with _verified_backup_handle(observed, store, digest) as (handle, _):
            disposition = _FileDispositionInfo(True)
            if not _KERNEL32.SetFileInformationByHandle(
                handle, _FILE_DISPOSITION_INFO_CLASS, ctypes.byref(disposition), ctypes.sizeof(disposition)
            ):
                raise ctypes.WinError(ctypes.get_last_error())

    def publish_restored_file(self, staged: Path, target: EntryLocation, relative: PurePosixPath) -> None:
        with ExitStack() as handles:
            folder = target.resolved_path
            root, parent = handles.enter_context(_pin_directory(folder))
            if root != target:
                raise OSError(f"Restore directory changed: {folder}")
            for part in relative.parts[:-1]:
                folder /= part
                folder.mkdir(exist_ok=True)
                child, parent = handles.enter_context(_pin_directory(folder))
                if child.device != target.device:
                    raise OSError(f"Restore path crosses a mount: {folder}")
            _rename_restored_file(staged, parent, relative.name)

    def file_allocation(self, path: Path) -> FileAllocation:
        """Return the clusters NTFS allocates to the file, after compression and sparse holes.

        An allocation that is not a whole number of clusters is reported as 0, a heuristic for a file stored in
        its MFT record. Measured on 4096-byte clusters: deleting 20000 such files gave back the same 2.9 MB at
        100 and at 600 bytes each.
        """
        extended_path = _extended_path(path)
        handle = _KERNEL32.CreateFileW(
            extended_path,
            _FILE_READ_ATTRIBUTES,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            standard = _FileStandardInfo()
            identity = _ByHandleFileInformation()
            if not _KERNEL32.GetFileInformationByHandleEx(
                handle, _FILE_STANDARD_INFO_CLASS, ctypes.byref(standard), ctypes.sizeof(standard)
            ) or not _KERNEL32.GetFileInformationByHandle(handle, ctypes.byref(identity)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _KERNEL32.CloseHandle(handle)
        volume = identity.dwVolumeSerialNumber
        if volume not in self._cluster_bytes_by_volume:
            self._cluster_bytes_by_volume[volume] = _query_cluster_bytes(extended_path)
        in_clusters = standard.AllocationSize % self._cluster_bytes_by_volume[volume] == 0
        return FileAllocation(
            allocated_bytes=standard.AllocationSize if in_clusters else 0,
            file_id=(volume, (identity.nFileIndexHigh << 32) | identity.nFileIndexLow),
            link_count=standard.NumberOfLinks,
        )

    def read_registry_str(self, key: str, subkey: str, value_name: str) -> str | None:
        hkey = self._HKEY_MAP.get(key)
        if hkey is None:
            _logger.debug("Unknown registry hive: %s", key)
            return None
        try:
            with winreg.OpenKey(hkey, subkey) as reg_key:
                value, _ = winreg.QueryValueEx(reg_key, value_name)
                result = str(value) if value else None
                _logger.debug("Registry %s\\%s@%s = %s", key, subkey, value_name, result)
                return result
        except OSError:
            _logger.debug("Registry key not found: %s\\%s@%s", key, subkey, value_name)
            return None

    def has_registry(self) -> bool:
        return True

    def read_registry_dword(self, key: str, subkey: str, value_name: str) -> int | None:
        hkey = self._HKEY_MAP.get(key)
        if hkey is None:
            return None
        try:
            with winreg.OpenKey(hkey, subkey, 0, winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as reg_key:
                value, value_type = winreg.QueryValueEx(reg_key, value_name)
        except OSError:
            return None
        return value if value_type == winreg.REG_DWORD else None

    def list_registry_subkeys(self, key: str, subkey: str) -> list[str]:
        hkey = self._HKEY_MAP.get(key)
        if hkey is None:
            return []
        try:
            with winreg.OpenKey(hkey, subkey) as reg_key:
                subkeys = []
                index = 0
                while True:
                    try:
                        subkeys.append(winreg.EnumKey(reg_key, index))
                        index += 1
                    except OSError:
                        break
                _logger.debug("Registry %s\\%s: %d subkeys", key, subkey, len(subkeys))
                return subkeys
        except OSError:
            _logger.debug("Registry key not found: %s\\%s", key, subkey)
            return []

    def appdata_local(self) -> Path:
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))

    def appdata_roaming(self) -> Path:
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))

    def home(self) -> Path:
        return Path.home()

    def program_files(self) -> list[Path]:
        paths = []
        for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            env_value = os.environ.get(var)
            if env_value:
                program_path = Path(env_value)
                if program_path.is_dir() and program_path not in paths:
                    paths.append(program_path)
        return paths

    def programdata(self) -> Path:
        return Path(os.environ.get("PROGRAMDATA", "C:/ProgramData"))
