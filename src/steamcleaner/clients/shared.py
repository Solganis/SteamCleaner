from typing import TYPE_CHECKING, Final

from steamcleaner.models.junk import GameIdentity, JunkCategory, JunkEntry
from steamcleaner.utils.fs import dir_size, locate_entry, walk_file_stats
from steamcleaner.utils.installers import is_installer_candidate, redistributable_label

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

DUMP_EXTENSIONS: Final = frozenset({".dmp", ".mdmp"})
_GAME_SUFFIXES: Final = DUMP_EXTENSIONS | {".log"}
DEFAULT_LOG_MIN_SIZE: Final = 1024 * 1024


def scan_cache_dir(
    cache_path: Path,
    category: JunkCategory,
    client_name: str,
    description: str,
    cancel_check: Callable[[], bool],
    game_root: Path | None = None,
) -> Iterator[JunkEntry]:
    if not cache_path.is_dir() or cancel_check():
        return
    total = dir_size(cache_path)
    if total > 0:
        yield JunkEntry(
            path=cache_path,
            category=category,
            size_bytes=total,
            client_name=client_name,
            description=description,
            game_root=game_root or cache_path.parent,
            is_shared=True,
        )


def scan_launcher_logs(
    log_dirs: list[Path],
    client_name: str,
    cancel_check: Callable[[], bool],
    description: str,
    game_root: Path | None = None,
    log_min_size: int = DEFAULT_LOG_MIN_SIZE,
) -> Iterator[JunkEntry]:
    for logs_dir in log_dirs:
        if not logs_dir.is_dir():
            continue
        root = game_root or logs_dir.parent
        for file_path, observed in walk_file_stats(logs_dir, identify=lambda path: path.suffix.lower() == ".log"):
            if cancel_check():
                return
            if file_path.suffix.lower() == ".log" and observed.st_size >= log_min_size:
                try:
                    location = locate_entry(file_path, root, observed=observed)
                except OSError:
                    continue
                yield JunkEntry(
                    path=file_path,
                    category=JunkCategory.OLD_LOG,
                    size_bytes=observed.st_size,
                    client_name=client_name,
                    description=description,
                    game_root=root,
                    is_shared=True,
                    location=location,
                )


def scan_game(
    game_dir: Path,
    client_name: str,
    cancel_check: Callable[[], bool],
    log_min_size: int = DEFAULT_LOG_MIN_SIZE,
    *,
    include_redistributables: bool = True,
) -> Iterator[JunkEntry]:
    game = GameIdentity(name=game_dir.name, root=game_dir, library=game_dir.parent)

    def is_candidate(path: Path) -> bool:
        return path.suffix.lower() in _GAME_SUFFIXES or (
            include_redistributables and is_installer_candidate(path, game_dir)
        )

    for file_path, observed in walk_file_stats(game_dir, identify=is_candidate):
        if cancel_check():
            return
        size = observed.st_size
        extension = file_path.suffix.lower()

        if extension in DUMP_EXTENSIONS and size > 0:
            category, description = JunkCategory.CRASH_DUMP, f"Crash dump in {game_dir.name}"
        elif extension == ".log" and size >= log_min_size:
            category, description = JunkCategory.OLD_LOG, f"Log file in {game_dir.name}"
        elif size > 0 and include_redistributables and is_installer_candidate(file_path, game_dir):
            label = redistributable_label(file_path)
            if label is None:
                continue
            category, description = JunkCategory.REDISTRIBUTABLE, label
        else:
            continue

        try:
            location = locate_entry(file_path, game_dir, observed=observed)
        except OSError:
            continue
        yield JunkEntry(
            path=file_path,
            category=category,
            size_bytes=size,
            client_name=client_name,
            description=description,
            game_root=game_dir,
            game=game,
            location=location,
        )
