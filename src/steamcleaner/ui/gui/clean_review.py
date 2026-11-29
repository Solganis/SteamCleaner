from dataclasses import dataclass
from os.path import realpath
from pathlib import Path
from typing import TYPE_CHECKING

import flet as ft

from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import reclaimable_bytes
from steamcleaner.ui.gui.i18n import t, t_category
from steamcleaner.utils.fs import format_size

if TYPE_CHECKING:
    from collections.abc import Iterable

    from steamcleaner.platform.base import PlatformAdapter


@dataclass(frozen=True, slots=True)
class CleanupPlan:
    entries: list[JunkEntry]
    recycled: list[JunkEntry]
    permanent: list[JunkEntry]
    use_trash: bool

    @classmethod
    def create(cls, entries: list[JunkEntry], platform: PlatformAdapter, *, use_trash: bool) -> CleanupPlan:
        if not use_trash:
            return cls(entries, [], entries, False)
        places = {entry.path: Path(realpath(entry.path)) for entry in entries}
        selection = set(places.values())
        refused = {
            places[entry.path]
            for entry in entries
            if selection.isdisjoint(places[entry.path].parents)
            and not platform.keeps_trash(entry.path, entry.size_bytes)
        }
        permanent: list[JunkEntry] = []
        recycled: list[JunkEntry] = []
        for entry in entries:
            place = places[entry.path]
            destination = permanent if place in refused or not refused.isdisjoint(place.parents) else recycled
            destination.append(entry)
        return cls(entries, recycled, permanent, True)

    @property
    def permanent_paths(self) -> frozenset[Path]:
        return frozenset(entry.path for entry in self.permanent) if self.use_trash else frozenset()

    def estimates(self) -> dict[str, str]:
        freed = reclaimable_bytes(self.permanent)
        recycled = reclaimable_bytes(self.entries) - freed
        return {"freed": format_size(freed), "recycled": format_size(recycled)}


def omit_parents_of_excluded(included: list[JunkEntry], excluded: Iterable[JunkEntry]) -> list[JunkEntry]:
    blocked = {parent for entry in excluded for parent in Path(realpath(entry.path)).parents}
    return [entry for entry in included if Path(realpath(entry.path)) not in blocked] if blocked else included


def review_files(title: str, entries: Iterable[JunkEntry]) -> ft.Column:
    groups: dict[tuple[str, str], list[JunkEntry]] = {}
    for entry in entries:
        group = entry.game.name if entry.game is not None else t("launcher_data", client=entry.client_name)
        groups.setdefault((entry.client_name, group), []).append(entry)
    return ft.Column(
        [
            ft.Text(title, theme_style=ft.TextThemeStyle.TITLE_SMALL),
            *[
                ft.Column(
                    [
                        ft.Text(
                            f"{group} · {client} · {format_size(reclaimable_bytes(files))}",
                            theme_style=ft.TextThemeStyle.TITLE_SMALL,
                        ),
                        *[
                            ft.Text(
                                f"{t_category(entry.category.value)} · {format_size(entry.size_bytes)}\n{entry.path}",
                                selectable=True,
                                theme_style=ft.TextThemeStyle.BODY_MEDIUM,
                            )
                            for entry in files
                        ],
                    ],
                    tight=True,
                    spacing=6,
                )
                for (client, group), files in groups.items()
            ],
        ],
        tight=True,
        spacing=8,
    )


def cleanup_effects(entries: list[JunkEntry]) -> list[str]:
    keys: dict[JunkCategory, str] = {
        JunkCategory.SHADER_CACHE: "effect_shader",
        JunkCategory.LAUNCHER_CACHE: "effect_web_cache",
        JunkCategory.CRASH_DUMP: "effect_diagnostics",
        JunkCategory.OLD_LOG: "effect_diagnostics",
        JunkCategory.INSTALLER: "effect_installers",
        JunkCategory.REDISTRIBUTABLE: "effect_installers",
        JunkCategory.CROSS_PLATFORM: "effect_platform_files",
    }
    return list(dict.fromkeys(t(keys[entry.category]) for entry in entries if entry.category in keys))
