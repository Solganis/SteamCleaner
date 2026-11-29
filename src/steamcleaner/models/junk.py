import enum
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Final

from steamcleaner.platform.base import FileAllocation


class JunkCategory(enum.StrEnum):
    REDISTRIBUTABLE = "redistributable"
    SHADER_CACHE = "shader_cache"
    LAUNCHER_CACHE = "launcher_cache"
    CRASH_DUMP = "crash_dump"
    OLD_LOG = "old_log"
    CROSS_PLATFORM = "cross_platform"
    INSTALLER = "installer"
    LEFTOVER = "leftover"


GUARDED_CATEGORIES: Final = frozenset({JunkCategory.LEFTOVER})
INSTALLER_CATEGORIES: Final = frozenset({JunkCategory.REDISTRIBUTABLE, JunkCategory.INSTALLER})


@dataclass(frozen=True, slots=True, kw_only=True)
class EntryLocation:
    resolved_path: Path
    device: int
    inode: int
    file_state: tuple[int, int, int] | None


@dataclass(frozen=True, slots=True, kw_only=True)
class EntryAllocation:
    exclusive_bytes: int
    hard_links: tuple[FileAllocation, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class GameIdentity:
    name: str
    root: Path
    library: Path
    app_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class JunkEntry:
    path: Path
    category: JunkCategory
    size_bytes: int
    client_name: str
    description: str = ""
    game_root: Path | None = None
    display_name: str | None = None
    last_written: date | None = None
    game: GameIdentity | None = field(default=None, compare=False)
    is_shared: bool = field(default=False, compare=False)
    location: EntryLocation | None = field(default=None, compare=False, repr=False)
    allocation: EntryAllocation | None = field(default=None, compare=False, repr=False)

    @property
    def size_mb(self) -> float:
        return self.size_bytes / (1024 * 1024)
