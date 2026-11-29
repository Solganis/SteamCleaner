import asyncio
import os
import struct
import sys
import threading
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from steamcleaner.clients.base import GameClient
from steamcleaner.platform import create_adapter
from steamcleaner.platform.base import FileAllocation, PlatformAdapter, TrashRefusedError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator
    from pathlib import PurePosixPath

    from steamcleaner.models.junk import EntryLocation, JunkEntry
    from steamcleaner.scanner.exclusions import ExclusionRegistry
    from steamcleaner.utils.vdf import VdfDict


class FakePlatformAdapter(PlatformAdapter):
    def __init__(
        self,
        *,
        install_path: Path | None = None,
        home_dir: Path | None = None,
        program_files_dirs: list[Path] | None = None,
        programdata_dir: Path | None = None,
        wine_prefix_dirs: list[Path] | None = None,
        appdata_local_dir: Path | None = None,
        has_registry: bool = True,
    ):
        self._install_path = install_path
        self._home = home_dir or Path.home()
        self._program_files = program_files_dirs or []
        self._programdata = programdata_dir
        self._wine_prefixes = wine_prefix_dirs or []
        self._appdata_local_override = appdata_local_dir
        self._registry: dict[tuple[str, str, str], str] = {}
        self._registry_subkeys: dict[tuple[str, str], list[str]] = {}
        self._allocated_bytes: dict[Path, int] = {}
        self._registry_dwords: dict[tuple[str, str, str], int] = {}
        self._has_registry = has_registry
        self._trashless_roots: list[Path] = []
        self.trash_holds_what_it_takes = True
        self.trash_capacity: int | None = None
        if install_path:
            self._registry[("HKLM", r"SOFTWARE\Wow6432Node\Valve\Steam", "InstallPath")] = str(install_path)

    def set_registry(self, key: str, subkey: str, value_name: str, value: str):
        self._registry[(key, subkey, value_name)] = value

    def set_registry_subkeys(self, key: str, subkey: str, subkeys: list[str]):
        self._registry_subkeys[(key, subkey)] = subkeys

    def read_registry_str(self, key: str, subkey: str, value_name: str) -> str | None:
        return self._registry.get((key, subkey, value_name))

    def list_registry_subkeys(self, key: str, subkey: str) -> list[str]:
        return self._registry_subkeys.get((key, subkey), [])

    def set_registry_dword(self, key: str, subkey: str, value_name: str, value: int):
        self._registry_dwords[(key, subkey, value_name)] = value

    def has_registry(self) -> bool:
        return self._has_registry

    def read_registry_dword(self, key: str, subkey: str, value_name: str) -> int | None:
        return self._registry_dwords.get((key, subkey, value_name))

    def appdata_local(self) -> Path:
        if self._appdata_local_override:
            return self._appdata_local_override
        return self._home / ".local" / "share"

    def appdata_roaming(self) -> Path:
        return self._home / ".config"

    def home(self) -> Path:
        return self._home

    def program_files(self) -> list[Path]:
        return self._program_files

    def programdata(self) -> Path:
        return self._programdata or self._home / "ProgramData"

    def wine_prefixes(self) -> list[Path]:
        return self._wine_prefixes

    def set_allocated_bytes(self, path: Path, allocated_bytes: int):
        self._allocated_bytes[path] = allocated_bytes

    def lose_trash_under(self, root: Path):
        self._trashless_roots.append(root)

    def keeps_trash(self, path: Path, size_bytes: int) -> bool:
        fits = self.trash_capacity is None or size_bytes <= self.trash_capacity
        return fits and not any(path.is_relative_to(root) for root in self._trashless_roots)

    def send_to_trash(self, path: Path) -> bool:
        held = [path, *path.rglob("*")] if path.is_dir() else [path]
        length = sum(item.lstat().st_size for item in held if item.is_file())
        if not self.keeps_trash(path, length):
            raise TrashRefusedError("the trash would not keep it")
        super().send_to_trash(path)
        return self.trash_holds_what_it_takes

    def file_allocation(self, path: Path) -> FileAllocation:
        """Report the file length as its allocation unless a test set one, so sizes are the same on every OS."""
        file_stat = path.lstat()
        return FileAllocation(
            allocated_bytes=self._allocated_bytes.get(path, file_stat.st_size),
            file_id=(file_stat.st_dev, file_stat.st_ino),
            link_count=file_stat.st_nlink,
        )

    def create_backup_file(self, path: Path) -> int:
        return create_adapter().create_backup_file(path)

    def publish_backup(self, descriptor: int, destination: Path, store: EntryLocation) -> None:
        create_adapter().publish_backup(descriptor, destination, store)

    def verify_backup_name(self, observed: EntryLocation, store: EntryLocation) -> None:
        create_adapter().verify_backup_name(observed, store)

    def synchronize_backup(self, destination: Path, store: EntryLocation) -> None:
        create_adapter().synchronize_backup(destination, store)

    def quarantine_backup(self, destination: Path, descriptor: int, store: EntryLocation) -> None:
        create_adapter().quarantine_backup(destination, descriptor, store)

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
        create_adapter().move_backup(
            observed, store, destination, target, digest, require_posix_private=require_posix_private
        )

    def remove_backup(self, observed: EntryLocation, store: EntryLocation, digest: str) -> None:
        create_adapter().remove_backup(observed, store, digest)

    def publish_restored_file(self, staged: Path, target: EntryLocation, relative: PurePosixPath) -> None:
        create_adapter().publish_restored_file(staged, target, relative)


class PortableBackupFixture(FakePlatformAdapter):
    """Publish in a private test tree for archive tests that run without a native publisher."""

    def __init__(self, *, home_dir: Path) -> None:
        super().__init__(home_dir=home_dir)
        self._staged_paths: dict[int, Path] = {}

    def create_backup_file(self, path: Path) -> int:
        descriptor = super().create_backup_file(path)
        self._staged_paths[descriptor] = path
        return descriptor

    def publish_backup(self, descriptor: int, destination: Path, store: EntryLocation) -> None:
        staged = self._staged_paths.pop(descriptor)
        if destination.parent != store.resolved_path or not os.path.samestat(staged.lstat(), os.fstat(descriptor)):
            raise OSError(f"Unexpected archive fixture destination: {destination}")
        os.link(staged, destination, follow_symlinks=False)


def backup_test_platform(home_dir: Path) -> FakePlatformAdapter:
    adapter = PortableBackupFixture if sys.platform == "darwin" else FakePlatformAdapter
    return adapter(home_dir=home_dir)


class ListedEntriesClient(GameClient):
    """Client whose scan yields the entries it was given and never looks at the cancel flag."""

    def __init__(self, platform: PlatformAdapter, exclusions: ExclusionRegistry, entries: list[JunkEntry]) -> None:
        super().__init__(platform, exclusions)
        self._entries = entries

    @property
    def name(self) -> str:
        return "Listed entries"

    def is_installed(self) -> bool:
        return True

    def scan_junk(self) -> Iterator[JunkEntry]:
        yield from self._entries


def _escape_vdf_string(raw: str) -> str:
    """Escape backslash, then double quote: the other order would escape the added backslash again."""
    return raw.replace("\\", "\\\\").replace('"', '\\"')


def serialize_vdf(data: VdfDict, indent: int = 0) -> str:
    """Render a nested dict back into VDF text, the inverse of parse_vdf for quoted tokens."""
    padding = "\t" * indent
    lines: list[str] = []
    for key, value in data.items():
        quoted_key = f'"{_escape_vdf_string(key)}"'
        if isinstance(value, dict):
            lines.append(f"{padding}{quoted_key}")
            lines.append(f"{padding}{{")
            nested = serialize_vdf(value, indent + 1)
            if nested:
                lines.append(nested)
            lines.append(f"{padding}}}")
        else:
            lines.append(f'{padding}{quoted_key} "{_escape_vdf_string(value)}"')
    return "\n".join(lines)


def write_app_manifest(library: Path, app_id: int, install_dir: str, *, install_script: str | None = None) -> Path:
    """Write the app manifest Steam keeps for a game installed in a library, and return its path."""
    app_state: VdfDict = {"appid": str(app_id), "name": install_dir, "installdir": install_dir}
    if install_script is not None:
        app_state["InstallScripts"] = {"1": install_script}
    manifest_path = library / "steamapps" / f"appmanifest_{app_id}.acf"
    manifest_path.write_text(serialize_vdf({"AppState": app_state}), encoding="utf-8")
    return manifest_path


STEAM_APPINFO_KEYS = b"appinfo\0common\0name\0config\0installdir\0"


def steam_appinfo_payload(directory: str, name: str | None = "Example game") -> bytes:
    common = struct.pack("<BIBI", 0, 1, 1, 2) + name.encode() + b"\0\x08" if name is not None else b""
    config = struct.pack("<BIBI", 0, 3, 1, 4) + directory.encode() + b"\0\x08"
    return struct.pack("<BI", 0, 0) + common + config + b"\x08\x08"


def write_steam_appinfo(cache: Path, records: dict[int, bytes], *, shard: str | None = None) -> Path:
    if shard is None:
        entries = b"".join(
            struct.pack("<II", app_id, 60 + len(payload)) + bytes(60) + payload for app_id, payload in records.items()
        ) + bytes(4)
        data = struct.pack("<IIQ", 0x07564429, 1, 16 + len(entries)) + entries
        data += struct.pack("<I", 5) + STEAM_APPINFO_KEYS
        path = cache / "appinfo.vdf"
    else:
        index = bytearray()
        entries = b""
        for app_id, payload in records.items():
            record = bytes(20) + payload
            index.extend(struct.pack("<IIII", app_id, len(entries), len(record), 37) + bytes(37))
            entries += record
        data = (
            struct.pack(
                "<11I",
                0x0756442A,
                1,
                int(shard, 16),
                256,
                len(records),
                len(index),
                5,
                len(STEAM_APPINFO_KEYS),
                len(entries),
                0,
                0,
            )
            + index
            + STEAM_APPINFO_KEYS
            + entries
        )
        path = cache / "appinfo" / f"appinfo_{shard}.vdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def record_completed_steam_step(platform: FakePlatformAdapter, library: Path, installer: Path, app_id: int) -> None:
    common = library / "steamapps" / "common"
    game_name = installer.relative_to(common).parts[0]
    game_dir = common / game_name
    command = f"%INSTALLDIR%\\{PureWindowsPath(installer.relative_to(game_dir))}"
    key = rf"Software\SteamCleanerTest\Games\{app_id}"
    step: VdfDict = {"HasRunKey": f"HKEY_LOCAL_MACHINE\\{key}", "process 1": command}
    script: VdfDict = {"InstallScript": {"Run Process": {"Setup": step}}}
    (game_dir / "install.vdf").write_text(serialize_vdf(script), encoding="utf-8")
    write_app_manifest(library, app_id, game_name, install_script="install.vdf")
    platform.set_registry_dword("HKLM", key, "Setup", 1)


def _version_block(name: str, value: bytes = b"", *, text: bool = False, children: bytes = b"") -> bytes:
    key = (name + "\0").encode("utf-16-le")
    body = key + b"\0" * (-(6 + len(key)) % 4) + value
    body += b"\0" * (-(6 + len(body)) % 4) + children
    value_length = len(value) // 2 if text else len(value)
    return struct.pack("<HHH", 6 + len(body), value_length, int(text)) + body


def write_redistributable_fixture(
    path: Path,
    *,
    product: str = "Microsoft Visual C++ Redistributable",
    description: str | None = None,
    company: str = "Microsoft Corporation",
    original: str | None = None,
    size: int = 1024,
    executable: bool = True,
) -> None:
    """Write a minimal PE containing version resources and no executable code."""
    fields = {"CompanyName": company, "ProductName": product, "OriginalFilename": original or path.name}
    if description is not None:
        fields["FileDescription"] = description
    entries = b"".join(
        _version_block(key, (value + "\0").encode("utf-16-le"), text=True) for key, value in fields.items()
    )
    table = _version_block("040904B0", children=entries)
    strings = _version_block("StringFileInfo", children=table)
    fixed_info = struct.pack("<13I", 0xFEEF04BD, 0x00010000, *([0] * 11))
    version = _version_block("VS_VERSION_INFO", fixed_info, children=strings)
    resource_size = (88 + len(version) + 511) & ~511

    headers = bytearray(512)
    headers[:2] = b"MZ"
    struct.pack_into("<I", headers, 0x3C, 0x80)
    headers[0x80:0x84] = b"PE\0\0"
    characteristics = 0x0102 if executable else 0x2102
    struct.pack_into("<HHIIIHH", headers, 0x84, 0x014C, 1, 0, 0, 0, 224, characteristics)
    optional = 0x98
    struct.pack_into("<H", headers, optional, 0x10B)
    struct.pack_into("<II", headers, optional + 0x20, 4096, 512)
    struct.pack_into("<II", headers, optional + 0x38, 8192, 512)
    struct.pack_into("<I", headers, optional + 0x5C, 16)
    struct.pack_into("<II", headers, optional + 0x70, 4096, resource_size)
    struct.pack_into(
        "<8sIIIIIIHHI",
        headers,
        optional + 224,
        b".rsrc",
        resource_size,
        4096,
        resource_size,
        512,
        0,
        0,
        0,
        0,
        0x40000040,
    )

    resources = bytearray(resource_size)
    for offset, identifier, address in ((0, 16, 0x80000018), (24, 1, 0x80000030), (48, 0x409, 72)):
        struct.pack_into("<HHII", resources, offset + 12, 0, 1, identifier, address)
    struct.pack_into("<IIII", resources, 72, 4096 + 88, len(version), 0, 0)
    resources[88 : 88 + len(version)] = version
    path.write_bytes(bytes(headers + resources).ljust(size, b"\0"))


def write_game_fixture(path: Path, size: int = 1024) -> None:
    match path.name.lower():
        case "vcredist.exe" | "vc_redist.x64.exe" | "vc_redist.x86.exe":
            write_redistributable_fixture(path, size=size)
        case "dxsetup.exe":
            write_redistributable_fixture(
                path, product="Microsoft(R) DirectX for Windows(R)", description="Microsoft DirectX Setup", size=size
            )
        case "windowsdesktop-runtime-6.0.11-win-x64.exe":
            write_redistributable_fixture(path, product="Microsoft Windows Desktop Runtime - 6.0.11 (x64)", size=size)
        case _:
            path.write_bytes(b"\0" * size)


def build_fake_steam_tree(root: Path, games: dict[str, dict[str, list[str]]]) -> Path:
    """Build a fake Steam tree from {game_name: {subdir_name: [filenames]}} and return the install path."""
    steam = root / "Steam"
    common = steam / "steamapps" / "common"
    common.mkdir(parents=True)
    for game_name, subdirs in games.items():
        game_dir = common / game_name
        game_dir.mkdir()
        for subdir_name, files in subdirs.items():
            subdir = game_dir / subdir_name if subdir_name else game_dir
            subdir.mkdir(parents=True, exist_ok=True)
            for filename in files:
                file_path = subdir / filename
                write_game_fixture(file_path)
    return steam


def run_bounded(task: Coroutine[object, object, None], seconds: float = 10) -> None:
    """Run a GUI task to its end. One that does not end fails the test instead of hanging the run."""
    asyncio.run(asyncio.wait_for(task, timeout=seconds))


def scan_with_cancel_already_set(client: GameClient) -> list[JunkEntry]:
    cancel = threading.Event()
    cancel.set()
    return list(client.scan_safe(cancel=cancel))


def scan_cancelling_after(client: GameClient, should_cancel: Callable[[JunkEntry], bool]) -> list[JunkEntry]:
    """Run ``scan_safe`` and set its cancel event as soon as a received entry matches ``should_cancel``."""
    cancel = threading.Event()
    collected: list[JunkEntry] = []
    for entry in client.scan_safe(cancel=cancel):
        collected.append(entry)
        if should_cancel(entry):
            cancel.set()
    return collected
