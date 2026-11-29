import asyncio
import logging
import queue
import subprocess
import sys
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from importlib.resources import as_file, files
from itertools import chain
from math import ceil
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Final
from zipfile import BadZipFile

import darkdetect
import flet as ft

from steamcleaner.cleaner.engine import CleanEngine, CleanStats
from steamcleaner.cleaner.save_backups import BackupTrashRefusedError, SaveBackupStore, valid_app_id
from steamcleaner.clients.steam import SteamBackupGameMismatchError, SteamClient, SteamGameNotInstalledError
from steamcleaner.models.junk import GUARDED_CATEGORIES, EntryLocation, JunkCategory
from steamcleaner.models.scan_result import ScanResult, reclaimable_bytes
from steamcleaner.platform import create_adapter
from steamcleaner.scanner.engine import ScanEngine
from steamcleaner.scanner.exclusions import ExclusionRegistry
from steamcleaner.scanner.report import ScanProgress, ScanReport
from steamcleaner.ui.gui.clean_review import CleanupPlan, cleanup_effects, omit_parents_of_excluded, review_files
from steamcleaner.ui.gui.i18n import LANGUAGES, get_lang, init_lang, set_lang, t, t_category, translate_for
from steamcleaner.utils.config import get_value, save_many, save_value
from steamcleaner.utils.fs import format_size, is_gone, locate_entry
from steamcleaner.utils.logging import is_logging_enabled, log_file_path, set_logging_enabled

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from steamcleaner.cleaner.save_backups import SaveArchive, SavePlan, SaveReview
    from steamcleaner.clients.steam_appinfo import SteamAppIdentity
    from steamcleaner.models.junk import JunkEntry

_logger = logging.getLogger(__name__)

_VERSION: Final = "1.2.0"
_GITHUB_URL: Final = "https://github.com/Solganis/SteamCleaner"
_BRAND_ASSETS: Final = files("steamcleaner.ui.gui").joinpath("assets")
_BRUSH_MARK: Final = _BRAND_ASSETS.joinpath("brush.svg").read_bytes()

_PADDING_H: Final = 16
_MIN_WINDOW_WIDTH: Final = 800
_TOOLBAR_HEIGHT: Final = 40
_TOOLBAR_RADIUS: Final = 8
_TOOLBAR_SPACING: Final = 8
_TOOLBAR_GROUP_SPACING: Final = 16
_TOOLBAR_DROPDOWN_WIDTH: Final = 192
_TOOLBAR_FIELD_INSET: Final = 10
_TOOLBAR_FIELD_END_INSET: Final = 4
_TOOLBAR_ICON_SIZE: Final = 16
_TOOLBAR_SEARCH_ICON_BOX: Final = 44
_TOOLBAR_BUTTON_PADDING: Final = 12
_TOOLBAR_ICON_BUTTON_PADDING: Final = _TOOLBAR_BUTTON_PADDING + _TOOLBAR_ICON_SIZE + 8
_TOOLBAR_MENU_PADDING: Final = _TOOLBAR_FIELD_INSET + _TOOLBAR_FIELD_END_INSET + _TOOLBAR_ICON_SIZE
_SORT_LABELS: Final = MappingProxyType(
    {"size_desc": "size_largest", "size_asc": "size_smallest", "category": "category", "path": "path"},
)
_TOOLBAR_SCAN_FLEX: Final = 9
_TOOLBAR_FIELD_FLEX: Final = 8
_TOOLBAR_FLEX: Final = _TOOLBAR_SCAN_FLEX + 3 * _TOOLBAR_FIELD_FLEX
_TOOLBAR_FIXED_WIDTH: Final = 2 * _PADDING_H + 2 * _TOOLBAR_GROUP_SPACING + _TOOLBAR_SPACING
_TOOLBAR_LABEL_STYLE: Final = ft.TextStyle(size=15, weight=ft.FontWeight.W_400, letter_spacing=0)
_TOOLBAR_MENU_LABELS: Final = (
    *_SORT_LABELS.values(),
    "all_categories",
    *(f"cat_{category.value}" for category in JunkCategory),
)
_TOOLBAR_SELECTION_LABELS: Final = ("select_all", "deselect_all", "select_visible", "deselect_visible")
_TOOLBAR_SCAN_LABELS: Final = ("scan", "stop", "scan_stopping")
_TOOLBAR_CLEAN_LABELS: Final = MappingProxyType(
    {
        "clean_selected": "clean_selected",
        "delete_permanently": "delete_permanently_toolbar",
        "preview_title": "preview_title",
    }
)
_GROUP_HEADER_RESERVED_WIDTH: Final = 384
_GROUP_BADGE_WIDTH_STEP: Final = 64
_GROUP_BADGE_SPACING: Final = 6
_DIALOG_BODY: Final = ft.TextThemeStyle.BODY_MEDIUM
_DIALOG_SECTION: Final = ft.TextThemeStyle.TITLE_SMALL
_PREVIEW_PROGRESS_DELAY: Final = 0.25
_EMPTY_RESULT_ICONS: Final = MappingProxyType(
    {
        "empty_scan": ft.Icons.SEARCH,
        "empty_no_junk": ft.Icons.CHECK_CIRCLE_OUTLINE,
        "empty_scan_stopped": ft.Icons.STOP_CIRCLE_OUTLINED,
        "empty_scan_partial": ft.Icons.WARNING_AMBER,
        "scan_failed": ft.Icons.ERROR_OUTLINE,
        "empty_cleaned": ft.Icons.CHECK_CIRCLE_OUTLINE,
    }
)
_LEFTOVER_BADGE_BACKGROUND: Final = ft.Colors.with_opacity(0.50, ft.Colors.BROWN_300)
_DEFAULT_BADGE_BACKGROUNDS: Final = (
    ft.Colors.with_opacity(0.32, ft.Colors.GREY_700),
    ft.Colors.with_opacity(0.36, ft.Colors.GREY_300),
)
_CATEGORY_BADGE_BACKGROUNDS: Final = MappingProxyType(
    {
        "redistributable": (
            ft.Colors.with_opacity(0.40, ft.Colors.ORANGE_700),
            ft.Colors.with_opacity(0.36, ft.Colors.ORANGE_300),
        ),
        "shader_cache": (
            ft.Colors.with_opacity(0.32, ft.Colors.PURPLE_700),
            ft.Colors.with_opacity(0.36, ft.Colors.PURPLE_300),
        ),
        "launcher_cache": (
            ft.Colors.with_opacity(0.32, ft.Colors.INDIGO_700),
            ft.Colors.with_opacity(0.36, ft.Colors.INDIGO_300),
        ),
        "crash_dump": (
            ft.Colors.with_opacity(0.32, ft.Colors.RED_700),
            ft.Colors.with_opacity(0.36, ft.Colors.RED_300),
        ),
        "old_log": (
            ft.Colors.with_opacity(0.32, ft.Colors.BLUE_GREY_700),
            ft.Colors.with_opacity(0.36, ft.Colors.BLUE_GREY_300),
        ),
        "installer": (
            ft.Colors.with_opacity(0.58, ft.Colors.AMBER_700),
            ft.Colors.with_opacity(0.31, ft.Colors.AMBER_300),
        ),
        "cross_platform": (
            ft.Colors.with_opacity(0.32, ft.Colors.TEAL_700),
            ft.Colors.with_opacity(0.36, ft.Colors.TEAL_300),
        ),
        "leftover": (_LEFTOVER_BADGE_BACKGROUND, _LEFTOVER_BADGE_BACKGROUND),
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class RestorePreview:
    target: EntryLocation
    game: str
    app_id: int
    files: list[PurePosixPath]
    conflicts: int


def _dialog_progress(status: str) -> ft.Row:
    return ft.Row(
        [
            ft.ProgressRing(width=18, height=18, stroke_width=2),
            ft.Text(t(status), theme_style=_DIALOG_BODY, expand=True),
        ],
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def _brand_mark(size: int) -> ft.Image:
    return ft.Image(
        src=_BRUSH_MARK,
        width=size,
        height=size,
        fit=ft.BoxFit.CONTAIN,
        color=ft.Colors.PRIMARY,
        color_blend_mode=ft.BlendMode.SRC_IN,
    )


def _backup_details(backup: SaveArchive) -> ft.Text:
    return ft.Text(
        f"{backup.saved_at:%Y-%m-%d %H:%M} · {format_size(backup.size_bytes)}",
        theme_style=_DIALOG_BODY,
        color=ft.Colors.ON_SURFACE_VARIANT,
    )


def _row_background(index: int, *, selected: bool) -> str | None:
    if selected:
        return ft.Colors.SURFACE_CONTAINER_HIGH if index % 2 == 0 else ft.Colors.SURFACE_CONTAINER
    return ft.Colors.with_opacity(0.03, ft.Colors.ON_SURFACE) if index % 2 == 0 else None


def _group_badge_space(width: float) -> int:
    return max(0, int(width - _GROUP_HEADER_RESERVED_WIDTH) // _GROUP_BADGE_WIDTH_STEP * _GROUP_BADGE_WIDTH_STEP)


def _badge_background(category: JunkCategory, *, dark: bool) -> str:
    light_background, dark_background = _CATEGORY_BADGE_BACKGROUNDS.get(category.value, _DEFAULT_BADGE_BACKGROUNDS)
    return dark_background if dark else light_background


def _result_badge(label: str, *, category: JunkCategory | None = None, dark: bool = False) -> ft.Container:
    return ft.Container(
        content=ft.Text(label, size=11, color=ft.Colors.ON_SURFACE, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
        bgcolor=(ft.Colors.SURFACE_CONTAINER_HIGHEST if category is None else _badge_background(category, dark=dark)),
        data=category,
        border_radius=4,
        padding=ft.Padding.symmetric(horizontal=6, vertical=2),
    )


def _action_button_style(
    foreground: ft.Colors, background: ft.Colors, *, highlight: ft.Colors | None = None
) -> ft.ButtonStyle:
    highlight = highlight or foreground
    return ft.ButtonStyle(
        shape=ft.RoundedRectangleBorder(radius=_TOOLBAR_RADIUS),
        text_style=_TOOLBAR_LABEL_STYLE,
        padding=ft.Padding.symmetric(horizontal=12),
        color={
            ft.ControlState.DEFAULT: foreground,
            ft.ControlState.DISABLED: ft.Colors.with_opacity(0.70, ft.Colors.ON_SURFACE),
        },
        bgcolor={ft.ControlState.DEFAULT: background, ft.ControlState.DISABLED: ft.Colors.SURFACE_CONTAINER_HIGH},
        elevation=0,
        shadow_color=ft.Colors.TRANSPARENT,
        overlay_color={
            ft.ControlState.HOVERED: ft.Colors.with_opacity(0.06, highlight),
            ft.ControlState.PRESSED: ft.Colors.with_opacity(0.10, highlight),
        },
        side={ft.ControlState.FOCUSED: ft.BorderSide(width=2, color=foreground)},
    )


def _toolbar_field(field: ft.TextField | ft.PopupMenuButton, height: int) -> ft.Container:
    if isinstance(field, ft.TextField):
        plain = ft.OutlineInputBorder(
            side=ft.BorderSide(width=0, style=ft.BorderStyle.NONE), border_radius=_TOOLBAR_RADIUS
        )
        focused = ft.OutlineInputBorder(
            side=ft.BorderSide(width=2, color=ft.Colors.PRIMARY), border_radius=_TOOLBAR_RADIUS
        )
        field.filled = False
        field.border = {
            ft.ControlState.DEFAULT: plain,
            ft.ControlState.DISABLED: plain,
            ft.ControlState.FOCUSED: focused,
        }
        field.text_style = _TOOLBAR_LABEL_STYLE
        field.hint_style = _TOOLBAR_LABEL_STYLE.copy(color=ft.Colors.ON_SURFACE_VARIANT)
        field.text_vertical_align = ft.VerticalAlignment.CENTER
        field.dense = True
        field.content_padding = ft.Padding.symmetric(horizontal=_TOOLBAR_FIELD_INSET)
        field.prefix_icon_size_constraints = ft.BoxConstraints(min_width=_TOOLBAR_SEARCH_ICON_BOX)
    field.height = height
    return ft.Container(
        content=field,
        expand=_TOOLBAR_FIELD_FLEX,
        height=height,
        bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
        border_radius=_TOOLBAR_RADIUS,
        clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
    )


def _toolbar_menu(height: int) -> ft.PopupMenuButton:
    caption = ft.Text(style=_TOOLBAR_LABEL_STYLE, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
    arrow = ft.Icon(ft.Icons.ARROW_DROP_DOWN, size=_TOOLBAR_ICON_SIZE, color=ft.Colors.ON_SURFACE_VARIANT)
    shape = ft.RoundedRectangleBorder(radius=_TOOLBAR_RADIUS)
    return ft.PopupMenuButton(
        content=ft.Container(
            content=ft.Row(
                [ft.Container(content=caption, expand=True), arrow],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=0,
            ),
            height=height,
            padding=ft.Padding.only(left=_TOOLBAR_FIELD_INSET, right=_TOOLBAR_FIELD_END_INSET),
        ),
        bgcolor=ft.Colors.SURFACE_CONTAINER,
        menu_position=ft.PopupMenuPosition.UNDER,
        padding=0,
        border_radius=_TOOLBAR_RADIUS,
        shape=shape,
        size_constraints=ft.BoxConstraints(min_width=_TOOLBAR_DROPDOWN_WIDTH),
        style=ft.ButtonStyle(
            shape=shape,
            side={ft.ControlState.FOCUSED: ft.BorderSide(width=2, color=ft.Colors.PRIMARY)},
        ),
    )


def _toolbar_caption(menu: ft.PopupMenuButton) -> ft.Text:
    assert isinstance(menu.content, ft.Container)
    assert isinstance(menu.content.content, ft.Row)
    slot = menu.content.content.controls[0]
    assert isinstance(slot, ft.Container)
    caption = slot.content
    assert isinstance(caption, ft.Text)
    return caption


def _toolbar_caption_choices(key: str, short_key: str | None = None, *, language: str | None = None) -> tuple[str, str]:
    language = language or get_lang()
    full = translate_for(language, key)
    short_key = short_key or f"{key}_short"
    short = translate_for(language, short_key)
    return full, full if short == short_key else short


def _copy_feedback_badge() -> ft.Badge:
    return ft.Badge(
        label=t("path_copied"),
        label_visible=False,
        alignment=ft.Alignment.CENTER_LEFT,
        offset=ft.Offset(-100, 0),
        bgcolor=ft.Colors.INVERSE_SURFACE,
        text_color=ft.Colors.ON_INVERSE_SURFACE,
        large_size=22,
        padding=ft.Padding.symmetric(horizontal=8),
    )


def _affected_linked_paths(cleaned: list[JunkEntry], remaining: list[JunkEntry]) -> set[Path]:
    linked = {link.file_id for entry in cleaned if entry.allocation for link in entry.allocation.hard_links}
    return {
        entry.path
        for entry in remaining
        if entry.allocation and any(link.file_id in linked for link in entry.allocation.hard_links)
    }


def _clean_summary(stats: CleanStats, *, dry_run: bool = False) -> str:
    key = "preview_summary" if dry_run else "cleanup_summary"
    return t(
        key,
        freed=format_size(stats.bytes_freed),
        recycled=format_size(stats.bytes_trashed),
        skipped=stats.skipped - stats.failed,
        failed=stats.failed,
    )


def _row_checkbox(container: ft.Control) -> ft.Checkbox:
    assert isinstance(container, ft.Container)
    assert isinstance(container.content, ft.Row)
    checkbox = container.content.controls[0]
    assert isinstance(checkbox, ft.Checkbox)
    return checkbox


def _paint_row(container: ft.Control, index: int, *, selected: bool) -> None:
    assert isinstance(container, ft.Container)
    _row_checkbox(container).value = selected
    container.bgcolor = _row_background(index, selected=selected)


class SteamCleanerGUI:
    def __init__(self, page: ft.Page) -> None:
        init_lang()
        self._page = page
        self._result = ScanResult()
        self._scan_report = ScanReport()
        self._status_message: tuple[str | None, dict[str, str | int]] = ("ready", {})
        self._selected: set[Path] = set()
        self._visible_entries: list[JunkEntry] = []
        self._sort_key = "size_desc"
        self._category_filter: str | None = None
        self._search_query = ""
        self._cancel_event: threading.Event | None = None
        self._geometry_save_timer: threading.Timer | None = None
        self._search_timer: threading.Timer | None = None
        self._text_input_focused = False
        self._dialog: ft.AlertDialog | None = None
        self._backup_review_task: asyncio.Task[None] | None = None
        self._confirmed_backup_tasks: set[asyncio.Task[None]] = set()
        self._backups_task: asyncio.Task[tuple[list[SaveArchive], str | None]] | None = None
        self._unreadable_backups: list[Path] = []
        self._cleaning = False
        self._use_trash = get_value("clean", "use_trash", "true") != "false"
        self._preview_enabled = get_value("clean", "dry_run", "false") == "true"
        self._text_scale = self._system_text_scale()
        self._toolbar_height = round(_TOOLBAR_HEIGHT * self._text_scale)
        self._empty_result = "empty_scan"
        self._row_cache: dict[int, ft.Container] = {}
        self._visible_rows: dict[Path, tuple[int, ft.Container]] = {}
        self._group_checks: list[tuple[ft.Checkbox, set[Path]]] = []
        self._group_badge_budget = _group_badge_space(_MIN_WINDOW_WIDTH)
        self._group_badge_rows: list[tuple[ft.Row, tuple[JunkCategory, ...]]] = []
        self._opened_groups: dict[tuple[str, Path | None], bool] = {}
        self._initialized = False
        self._status = ft.Text(t("ready"), size=12)
        self._total_label = ft.Text("", size=12)
        self._hidden_selection = ft.Text(visible=False)
        self._notice = ft.Text()
        self._notice_panel = ft.Container(visible=False)
        self._last_cleanup: tuple[CleanStats, bool] | None = None
        self._header_tooltips: list[tuple[ft.IconButton, str]] = []
        self._theme_button = ft.IconButton()
        self._save_backups_button = ft.IconButton()
        self._settings_button = ft.IconButton()
        self._scope_button = ft.TextButton()
        self._scan_button = ft.Button(ft.Text(t("scan"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS))
        self._clean_button = ft.Button(
            ft.Text(t("clean_selected"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
            disabled=True,
        )
        self._select_all_button = ft.Button(
            ft.Text(t("select_all"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS), disabled=True
        )
        self._sort_menu = _toolbar_menu(self._toolbar_height)
        self._filter_menu = _toolbar_menu(self._toolbar_height)
        self._search_field = ft.TextField()
        self._progress = ft.ProgressBar(opacity=0)
        self._results_list = ft.ListView()
        self._empty_state = ft.Column()
        self._empty_button = ft.Button()
        self._toolbar_width = 0.0
        self._toolbar_field_width = 0.0
        self._toolbar_text_widths: dict[str, float] = {}
        self._toolbar_layouts: tuple[tuple[float, int, int], ...] = ()
        self._toolbar_probe: ft.Container | None = None
        self._maximize_button = ft.IconButton()
        self._setup_page()

    async def initialize(self) -> None:
        self._build_ui()
        await self._page.window.wait_until_ready_to_show()
        self._page.window.visible = True
        self._page.update()
        self._initialized = True

    def _setup_page(self) -> None:
        self._page.title = "SteamCleaner"
        saved_theme = get_value("ui", "theme")
        match saved_theme:
            case "light":
                self._page.theme_mode = ft.ThemeMode.LIGHT
            case "dark":
                self._page.theme_mode = ft.ThemeMode.DARK
            case _:
                os_theme = darkdetect.theme()
                if os_theme == "Light":
                    self._page.theme_mode = ft.ThemeMode.LIGHT
                else:
                    self._page.theme_mode = ft.ThemeMode.DARK
        self._page.theme = ft.Theme(
            color_scheme_seed=ft.Colors.BLUE,
            visual_density=ft.VisualDensity.COMPACT,
            font_family="Segoe UI" if sys.platform == "win32" else None,
            text_button_theme=ft.TextButtonTheme(style=ft.ButtonStyle(text_style=_TOOLBAR_LABEL_STYLE)),
        )
        self._set_native_locale()
        self._page.window.title_bar_hidden = True
        if sys.platform == "darwin":
            self._page.window.title_bar_buttons_hidden = False
        self._page.window.visible = False
        self._page.window.width = int(get_value("window", "width") or "1024")
        self._page.window.height = int(get_value("window", "height") or "700")
        saved_left = get_value("window", "left")
        saved_top = get_value("window", "top")
        if saved_left is not None and saved_top is not None:
            left_val = int(saved_left)
            top_val = int(saved_top)
            if left_val > -30000 and top_val > -30000:
                self._page.window.left = left_val
                self._page.window.top = top_val
        self._page.window.min_width = _MIN_WINDOW_WIDTH
        self._page.window.min_height = 540
        self._page.window.on_event = self.on_window_event
        self._page.on_resize = ft.context.disable_auto_update
        self._page.on_keyboard_event = self._on_keyboard
        self._page.padding = 0
        self._page.spacing = 0

    @staticmethod
    def _system_text_scale() -> float:
        if sys.platform != "win32":
            return 1.0
        percent = create_adapter().read_registry_dword("HKCU", r"Software\Microsoft\Accessibility", "TextScaleFactor")
        return min(2.25, max(1.0, (percent or 100) / 100))

    def _set_native_locale(self) -> None:
        locales = {}
        for code in LANGUAGES:
            language, _, region = code.partition("-")
            locales[code] = ft.Locale(language, region or None)
        self._page.locale_configuration = ft.LocaleConfiguration(
            supported_locales=list(locales.values()), current_locale=locales[get_lang()]
        )

    def _save_window_geometry(self) -> None:
        window = self._page.window
        if window.width is None or window.height is None or window.left is None or window.top is None:
            return
        if int(window.left) <= -30000 or int(window.top) <= -30000:
            return
        save_many(
            "window",
            {
                "width": str(int(window.width)),
                "height": str(int(window.height)),
                "left": str(int(window.left)),
                "top": str(int(window.top)),
            },
        )

    def on_window_event(self, event: ft.WindowEvent) -> None:
        ft.context.disable_auto_update()
        if not self._initialized:
            return
        match event.type:
            case ft.WindowEventType.RESIZED | ft.WindowEventType.MOVED:
                if self._geometry_save_timer is not None:
                    self._geometry_save_timer.cancel()
                timer = threading.Timer(0.3, self._save_window_geometry)
                self._geometry_save_timer = timer
                timer.start()
            case ft.WindowEventType.MAXIMIZE if sys.platform != "darwin":
                self._maximize_button.icon = ft.Icons.FILTER_NONE
                self._maximize_button.tooltip = t("restore")
                self._maximize_button.update()
            case ft.WindowEventType.UNMAXIMIZE if sys.platform != "darwin":
                self._maximize_button.icon = ft.Icons.CROP_SQUARE
                self._maximize_button.tooltip = t("maximize")
                self._maximize_button.update()

    def _on_minimize_click(self, _event: ft.Event[ft.IconButton] | None) -> None:
        self._page.window.minimized = True
        self._page.update()

    def _on_maximize_click(self, _event: ft.Event[ft.IconButton] | None) -> None:
        self._page.window.maximized = not self._page.window.maximized
        self._page.update()

    def _set_text_input_focus(self, focused: bool) -> None:
        self._text_input_focused = focused

    @staticmethod
    def _cmd_pressed(event: ft.KeyboardEvent) -> bool:
        return event.meta if sys.platform == "darwin" else event.ctrl

    @staticmethod
    def _is_scan_shortcut(event: ft.KeyboardEvent, cmd_pressed: bool) -> bool:
        """F5 on every platform, plus Cmd+R on macOS where function keys are unreliable."""
        return event.key == "F5" or (sys.platform == "darwin" and event.key == "R" and cmd_pressed)

    @staticmethod
    def _is_clean_shortcut(event: ft.KeyboardEvent, cmd_pressed: bool) -> bool:
        if sys.platform == "darwin":
            return event.key == "Delete" or (event.key == "Backspace" and cmd_pressed)
        return event.key == "Delete"

    def _on_keyboard(self, event: ft.KeyboardEvent) -> None:
        cmd_pressed = self._cmd_pressed(event)
        if event.key.upper() == "T" and cmd_pressed and not (event.shift or event.alt):
            self.on_toggle_theme(None)
            return
        if self._dialog_open:
            return
        if event.key == "Escape":
            if self._cancel_event is not None:
                self._request_scan_stop()
            elif self._selected:
                self._selected.clear()
                self._refresh_list()
            elif self._text_input_focused:
                self._search_field.value = ""
                self._search_query = ""
                self._refresh_list()
            return

        if self._is_scan_shortcut(event, cmd_pressed) and not self._cleaning:
            self.on_scan(None)
            return
        if self._text_input_focused:
            return
        idle = self._cancel_event is None and not self._cleaning
        if event.key == "Q" and cmd_pressed:
            self._page.run_task(self._page.window.close)
        elif event.key == "A" and cmd_pressed and idle:
            self._on_select_all(None)
        elif self._is_clean_shortcut(event, cmd_pressed) and self._selected and idle:
            self._on_clean(None)

    def _build_ui(self) -> None:
        is_dark = self._page.theme_mode == ft.ThemeMode.DARK

        self._status = ft.Text(
            size=12,
            color=ft.Colors.ON_SURFACE_VARIANT,
            expand=True,
            max_lines=2,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        status_key, status_values = self._status_message
        self._write_status(status_key, **status_values)
        self._total_label = ft.Text("", size=12, weight=ft.FontWeight.W_500, max_lines=2, text_align=ft.TextAlign.RIGHT)
        self._hidden_selection = ft.Text(size=12, color=ft.Colors.ON_SURFACE_VARIANT, visible=False)
        self._notice = ft.Text(size=13, color=ft.Colors.ON_SURFACE, value=self._notice.value)
        self._notice_panel = ft.Container(
            content=ft.Semantics(content=self._notice, live_region=True),
            padding=ft.Padding.symmetric(horizontal=_PADDING_H),
            bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
            visible=self._notice_panel.visible,
        )

        self._theme_button = ft.IconButton(
            icon=ft.Icons.LIGHT_MODE if is_dark else ft.Icons.DARK_MODE,
            on_click=self.on_toggle_theme,
            icon_size=20,
        )

        self._scan_button = ft.Button(
            ft.Text(t("scan"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
            icon=ft.Icons.SEARCH,
            on_click=self.on_scan,
            expand=_TOOLBAR_SCAN_FLEX,
            height=self._toolbar_height,
            style=_action_button_style(ft.Colors.ON_PRIMARY, ft.Colors.PRIMARY),
        )
        self._clean_button = ft.Button(
            ft.Text(t("clean_selected"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
            icon=ft.Icons.DELETE_SWEEP,
            on_click=self._on_clean,
            disabled=True,
            height=self._toolbar_height,
            tooltip=t("select_items_first"),
            style=_action_button_style(ft.Colors.WHITE, ft.Colors.RED_700, highlight=ft.Colors.BLACK),
        )
        self._select_all_button = ft.Button(
            ft.Text(t("select_all"), max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
            on_click=self._on_select_all,
            disabled=True,
            height=self._toolbar_height,
            style=_action_button_style(ft.Colors.ON_SURFACE, ft.Colors.SURFACE_CONTAINER_HIGHEST),
        )
        self._sort_menu = _toolbar_menu(self._toolbar_height)
        self._filter_menu = _toolbar_menu(self._toolbar_height)

        self._search_field = ft.TextField(
            hint_text=t("search"),
            value=self._search_query,
            prefix_icon=ft.Icons.RADAR,
            on_change=self._on_search_changed,
            on_focus=lambda _: self._set_text_input_focus(True),
            on_blur=lambda _: self._set_text_input_focus(False),
        )
        self._progress = ft.ProgressBar(opacity=0)
        self._results_list = ft.ListView(expand=True, spacing=1, padding=ft.Padding.symmetric(horizontal=_PADDING_H))
        self._group_badge_rows.clear()

        self._settings_button = ft.IconButton(
            icon=ft.Icons.SETTINGS,
            on_click=self._on_settings_click,
            icon_size=20,
        )
        about_button = ft.IconButton(
            icon=ft.Icons.INFO_OUTLINE,
            on_click=self._on_about_click,
            icon_size=20,
        )
        self._save_backups_button = ft.IconButton(
            icon=ft.Icons.SETTINGS_BACKUP_RESTORE,
            on_click=lambda _: self._page.run_task(self._show_save_backups),
            icon_size=20,
        )
        self._header_tooltips = [
            (self._settings_button, "settings"),
            (about_button, "about"),
            (self._save_backups_button, "save_backups"),
        ]
        self._scope_button = ft.TextButton(
            t("scan_scope"),
            icon=ft.Icons.FOLDER_OPEN,
            height=round(28 * self._text_scale),
            on_click=lambda _: self._page.run_task(self._show_scan_scope),
        )

        header_icon = _brand_mark(32)
        header_icon.offset = ft.Offset(-0.125, 0)
        header_controls: list[ft.Control] = [
            header_icon,
            ft.Text("SteamCleaner", size=18, weight=ft.FontWeight.BOLD),
            ft.Container(expand=True),
            self._save_backups_button,
            self._settings_button,
            about_button,
            self._theme_button,
        ]

        if sys.platform != "darwin":
            minimize_button = ft.IconButton(
                icon=ft.Icons.MINIMIZE,
                on_click=self._on_minimize_click,
                icon_size=20,
            )
            self._maximize_button = ft.IconButton(
                icon=ft.Icons.CROP_SQUARE,
                on_click=self._on_maximize_click,
                icon_size=20,
            )
            close_button = ft.IconButton(
                icon=ft.Icons.CLOSE,
                on_click=lambda _: self._page.run_task(self._page.window.close),
                icon_size=20,
                style=ft.ButtonStyle(overlay_color=ft.Colors.RED_700),
            )
            header_controls.extend(
                [
                    ft.VerticalDivider(width=20),
                    minimize_button,
                    self._maximize_button,
                    close_button,
                ]
            )
            self._header_tooltips.extend([(minimize_button, "minimize"), (close_button, "close")])
        self._translate_header()

        header = ft.WindowDragArea(
            content=ft.Container(
                content=ft.Row(
                    header_controls,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    spacing=4,
                ),
                padding=ft.Padding.symmetric(horizontal=_PADDING_H, vertical=6),
            ),
        )

        toolbar = ft.Row(
            [
                self._scan_button,
                ft.Row(
                    [
                        _toolbar_field(self._sort_menu, self._toolbar_height),
                        _toolbar_field(self._filter_menu, self._toolbar_height),
                        _toolbar_field(self._search_field, self._toolbar_height),
                    ],
                    expand=3 * _TOOLBAR_FIELD_FLEX,
                    spacing=_TOOLBAR_SPACING,
                ),
                ft.Row([self._select_all_button, self._clean_button], spacing=_TOOLBAR_SPACING, tight=True),
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=_TOOLBAR_GROUP_SPACING,
        )
        self._toolbar_text_widths.clear()
        self._toolbar_layouts = self._toolbar_layout_choices()
        for button in (self._scan_button, self._select_all_button, self._clean_button):
            style = button.style
            assert style is not None
            style.padding = ft.Padding.symmetric(horizontal=_TOOLBAR_BUTTON_PADDING / 2)
            style.icon_size = _TOOLBAR_ICON_SIZE
        self._update_selection_controls(locked=self._cleaning or self._cancel_event is not None)
        self._update_sort_menu()
        self._rebuild_filter_options(reset_missing=False)
        self._layout_toolbar(self._toolbar_width)
        self._update_scan_button()

        self._empty_button = ft.Button(
            t("scan"),
            icon=ft.Icons.SEARCH,
            on_click=self.on_scan,
            width=200,
            height=max(48, self._toolbar_height),
            style=_action_button_style(ft.Colors.ON_PRIMARY, ft.Colors.PRIMARY),
        )
        self._empty_state = ft.Column(
            [
                ft.Container(expand=True),
                ft.Icon(ft.Icons.SEARCH, size=36, color=ft.Colors.ON_SURFACE_VARIANT, visible=False),
                ft.Text(t(self._empty_result), size=15, color=ft.Colors.ON_SURFACE, text_align=ft.TextAlign.CENTER),
                self._empty_button,
                ft.Container(expand=True),
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=12,
            expand=True,
        )

        # Keep ListTile hover ink on a Material surface clipped to the results viewport.
        results_viewport = ft.Card(
            content=ft.Container(
                content=ft.Stack([self._results_list, self._empty_state]),
                theme=ft.Theme(list_tile_theme=ft.ListTileTheme(min_vertical_padding=2)),
            ),
            expand=True,
            margin=0,
            elevation=0,
            shape=ft.RoundedRectangleBorder(radius=0),
            clip_behavior=ft.ClipBehavior.HARD_EDGE,
            bgcolor=ft.Colors.SURFACE,
            semantic_container=False,
        )
        status_bar = ft.Container(
            content=ft.Row(
                [
                    self._status,
                    self._total_label,
                    self._hidden_selection,
                    self._scope_button,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.Padding.symmetric(horizontal=_PADDING_H),
            bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        )

        self._measure_toolbar_captions()
        self._page.add(
            header,
            ft.Divider(height=1),
            ft.Container(
                content=toolbar,
                padding=ft.Padding.symmetric(horizontal=_PADDING_H, vertical=6),
                on_size_change=self._on_toolbar_size_change,
            ),
            ft.Divider(height=1),
            results_viewport,
            self._progress,
            status_bar,
            self._notice_panel,
        )
        self._page.update()

    def _translate_header(self) -> None:
        for button, key in self._header_tooltips:
            button.tooltip = t(key)
        dark = self._page.theme_mode == ft.ThemeMode.DARK
        self._theme_button.tooltip = t("theme_to_light" if dark else "theme_to_dark")
        maximized = self._maximize_button.icon == ft.Icons.FILTER_NONE
        self._maximize_button.tooltip = t("restore" if maximized else "maximize")

    def _refresh_language(self) -> None:
        self._set_native_locale()
        self._translate_header()
        self._search_field.hint_text = t("search")
        self._scope_button.content = t("scan_scope")
        status_key, status_values = self._status_message
        self._write_status(status_key, **status_values)
        if self._last_cleanup is not None:
            stats, dry_run = self._last_cleanup
            self._notice.value = _clean_summary(stats, dry_run=dry_run)
        self._toolbar_layouts = self._toolbar_layout_choices()
        self._update_scan_button()
        self._update_sort_menu()
        self._rebuild_filter_options(reset_missing=False)
        self._translate_results()
        self._update_empty_state()
        self._update_totals()
        self._layout_toolbar(self._toolbar_width)
        self._page.update()

    def _measure_toolbar_captions(self) -> None:
        if self._toolbar_probe is not None:
            self._page.overlay.remove(self._toolbar_probe)
        keys = (*_TOOLBAR_MENU_LABELS, *_TOOLBAR_SELECTION_LABELS)
        texts: set[str] = set()
        for language in LANGUAGES:
            texts.update(translate_for(language, key) for key in (*_TOOLBAR_SCAN_LABELS, "search"))
            for key in keys:
                texts.update(_toolbar_caption_choices(key, language=language))
            for action, label in _TOOLBAR_CLEAN_LABELS.items():
                texts.update(_toolbar_caption_choices(label, f"{action}_short", language=language))
        measured: dict[str, float] = {}

        async def measure(event: ft.LayoutSizeChangeEvent[ft.LayoutControl], text: str) -> None:
            ft.context.disable_auto_update()
            if self._toolbar_probe is not probe or event.width <= 0:
                return
            measured[text] = event.width
            if len(measured) == len(texts):
                self._toolbar_text_widths = measured
                self._toolbar_layouts = self._toolbar_layout_choices()
                self._layout_toolbar(self._toolbar_width)
                self._page.overlay.remove(probe)
                self._toolbar_probe = None
                self._page.update()

        probe = ft.Container(
            content=ft.Row(
                [
                    ft.Text(
                        text,
                        style=_TOOLBAR_LABEL_STYLE,
                        no_wrap=True,
                        on_size_change=partial(measure, text=text),
                    )
                    for text in sorted(texts)
                ],
                scroll=ft.ScrollMode.AUTO,
            ),
            left=0,
            right=0,
            top=0,
            height=self._toolbar_height,
            opacity=0,
            ignore_interactions=True,
        )
        self._toolbar_probe = probe
        self._page.overlay.append(probe)

    def _toolbar_text_width(self, text: str) -> float:
        if text in self._toolbar_text_widths:
            return self._toolbar_text_widths[text] + 1
        glyph_width = 15 if get_lang() == "zh" else 9
        return len(text) * glyph_width * self._text_scale + 1

    def _toolbar_layout_choices(self) -> tuple[tuple[float, int, int], ...]:
        compact_scale = min(self._text_scale, 1.10)
        selection_min = round(116 * compact_scale)
        clean_min = round(112 * compact_scale)
        selection_full = max(
            selection_min,
            ceil(max(self._toolbar_text_width(t(key)) for key in _TOOLBAR_SELECTION_LABELS) + _TOOLBAR_BUTTON_PADDING),
        )
        clean_full = max(
            clean_min,
            ceil(
                max(self._toolbar_text_width(t(key)) for key in _TOOLBAR_CLEAN_LABELS.values())
                + _TOOLBAR_ICON_BUTTON_PADDING
            ),
        )
        scan_min = max(self._toolbar_text_width(t(key)) for key in _TOOLBAR_SCAN_LABELS) + _TOOLBAR_ICON_BUTTON_PADDING
        menu_min = (
            max(
                min(self._toolbar_text_width(text) for text in _toolbar_caption_choices(key))
                for key in _TOOLBAR_MENU_LABELS
            )
            + _TOOLBAR_MENU_PADDING
        )
        search_min = self._toolbar_text_width(t("search")) + _TOOLBAR_SEARCH_ICON_BOX + _TOOLBAR_FIELD_INSET
        fields_flex = (3 * max(menu_min, search_min) + 2 * _TOOLBAR_SPACING) * _TOOLBAR_FLEX / (3 * _TOOLBAR_FIELD_FLEX)
        choices = (
            (selection_full, clean_full),
            (selection_min, clean_full),
            (selection_full, clean_min),
            (selection_min, clean_min),
        )
        return tuple(
            (
                _TOOLBAR_FIXED_WIDTH
                + selection
                + clean
                + max(fields_flex, max(scan_min, selection + 1, clean + 1) * _TOOLBAR_FLEX / _TOOLBAR_SCAN_FLEX),
                selection,
                clean,
            )
            for selection, clean in choices
        )

    def _fit_toolbar_caption(self, caption: ft.Text, space: float) -> bool:
        if caption.data is None:
            return False
        full, short = caption.data
        text = full if self._toolbar_text_width(full) <= space else short
        if caption.value == text:
            return False
        caption.value = text
        return True

    def _layout_toolbar(self, width: float) -> bool:
        self._toolbar_width = width
        _, selection, clean = next(
            (layout for layout in self._toolbar_layouts if width >= layout[0]), self._toolbar_layouts[-1]
        )
        flexible_width = width - _TOOLBAR_FIXED_WIDTH - selection - clean
        self._toolbar_field_width = flexible_width * _TOOLBAR_FIELD_FLEX / _TOOLBAR_FLEX - 2 * _TOOLBAR_SPACING / 3
        changed = self._select_all_button.width != selection or self._clean_button.width != clean
        self._select_all_button.width = selection
        self._clean_button.width = clean
        select_caption, clean_caption = self._select_all_button.content, self._clean_button.content
        assert isinstance(select_caption, ft.Text) and isinstance(clean_caption, ft.Text)
        menu_space = self._toolbar_field_width - _TOOLBAR_MENU_PADDING
        changed |= self._fit_toolbar_caption(_toolbar_caption(self._sort_menu), menu_space)
        changed |= self._fit_toolbar_caption(_toolbar_caption(self._filter_menu), menu_space)
        changed |= self._fit_toolbar_caption(select_caption, selection - _TOOLBAR_BUTTON_PADDING)
        changed |= self._fit_toolbar_caption(clean_caption, clean - _TOOLBAR_ICON_BUTTON_PADDING)
        return changed

    def _on_toolbar_size_change(self, event: ft.LayoutSizeChangeEvent[ft.LayoutControl]) -> None:
        ft.context.disable_auto_update()
        changed: list[ft.Control] = []
        if self._layout_toolbar(event.width):
            changed.append(event.control)
        badge_budget = _group_badge_space(event.width)
        if badge_budget != self._group_badge_budget:
            self._group_badge_budget = badge_budget
            for badges, categories in self._group_badge_rows:
                if self._fit_group_badges(badges, categories) and badges.visible:
                    changed.append(badges)
        if changed:
            self._page.update(*changed)

    @staticmethod
    def _display_path(entry: JunkEntry) -> str:
        name = entry.display_name
        if name is not None:
            match entry.category:
                case JunkCategory.LEFTOVER if entry.last_written is not None:
                    return t("row_leftover", name=name, day=entry.last_written.isoformat())
                case JunkCategory.LEFTOVER:
                    return t("row_leftover_undated", name=name)
                case JunkCategory.SHADER_CACHE:
                    return t("row_shader_cache", name=name)
            return name
        if entry.game is not None:
            return (
                str(entry.path.relative_to(entry.game.root))
                if entry.path.is_relative_to(entry.game.root)
                else str(entry.path)
            )
        if entry.game_root is not None:
            try:
                return str(entry.path.relative_to(entry.game_root.parent))
            except ValueError:
                pass
        return str(entry.path)

    def _make_row(self, entry: JunkEntry, index: int) -> ft.Container:
        entry_path = entry.path
        is_selected = entry_path in self._selected

        checkbox = ft.Checkbox(
            value=is_selected,
            on_change=lambda event, path=entry_path: self._on_toggle(path, bool(event.control.value)),
            focus_color=ft.Colors.PRIMARY_CONTAINER,
        )

        badge = _result_badge("", category=entry.category, dark=self._page.theme_mode == ft.ThemeMode.DARK)
        category_label = badge.content
        assert isinstance(category_label, ft.Text)
        description = ft.Text(expand=True, size=13, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)

        copy_feedback = _copy_feedback_badge()
        actions_menu = ft.PopupMenuButton(
            icon=ft.Icons.MORE_VERT,
            icon_size=16,
            padding=0,
            badge=copy_feedback,
            style=ft.ButtonStyle(side={ft.ControlState.FOCUSED: ft.BorderSide(width=2, color=ft.Colors.PRIMARY)}),
            items=[
                ft.PopupMenuItem(
                    data="open_in_explorer",
                    icon=ft.Icons.FOLDER_OPEN,
                    on_click=lambda _, path=entry_path: self._open_in_explorer(path),
                ),
                ft.PopupMenuItem(
                    data="copy_path",
                    icon=ft.Icons.CONTENT_COPY,
                    on_click=lambda _: self._copy_path(entry_path, copy_feedback),
                ),
            ],
        )
        if entry.category is JunkCategory.LEFTOVER:
            actions_menu.items.append(
                ft.PopupMenuItem(
                    data="back_up_saves",
                    icon=ft.Icons.SAVE_OUTLINED,
                    on_click=lambda _: self._page.run_task(self._review_saves, entry),
                )
            )

        def translate() -> None:
            label = self._display_path(entry)
            title = entry.game.name if entry.game is not None else label
            description.value = label
            description.tooltip = f"{title}\n{entry_path}"
            checkbox.semantics_label = t("select_file", name=label)
            category_label.value = t_category(entry.category.value)
            copy_feedback.label = t("path_copied")
            actions_menu.tooltip = t("row_actions")
            for item in actions_menu.items:
                item.content = t(item.data)

        translate()
        container = ft.Container(
            content=ft.Row(
                [
                    checkbox,
                    ft.Text(
                        format_size(entry.size_bytes),
                        width=80,
                        text_align=ft.TextAlign.RIGHT,
                        weight=ft.FontWeight.W_500,
                        size=13,
                    ),
                    ft.Container(content=badge, alignment=ft.Alignment.CENTER_LEFT, width=126),
                    description,
                    actions_menu,
                ],
                data=translate,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
            ),
            padding=ft.Padding.symmetric(horizontal=4),
            border_radius=4,
            border=ft.Border.all(2, ft.Colors.TRANSPARENT),
            bgcolor=_row_background(index, selected=is_selected),
            data=badge,
            on_click=lambda event, path=entry_path: self._on_row_click(path),
        )
        checkbox.on_focus = lambda _: self._paint_row_focus(container, focused=True)
        checkbox.on_blur = lambda _: self._paint_row_focus(container, focused=False)
        return container

    def _paint_row_focus(self, container: ft.Container, *, focused: bool) -> None:
        container.border = ft.Border.all(2, ft.Colors.PRIMARY if focused else ft.Colors.TRANSPARENT)
        self._page.update(container)

    def _filtered_entries(self) -> list[JunkEntry]:
        entries = self._result.entries
        if self._category_filter and self._category_filter != "all":
            entries = [entry for entry in entries if entry.category.value == self._category_filter]
        if query := self._search_query.strip().casefold():
            entries = [entry for entry in entries if self._matches_query(entry, query)]
        return entries

    @staticmethod
    def _matches_query(entry: JunkEntry, query: str) -> bool:
        parts = [str(entry.path), entry.display_name or "", entry.client_name]
        if entry.game is not None:
            parts.extend((entry.game.name, str(entry.game.root), entry.game.app_id or ""))
        return any(query in part.casefold() for part in parts)

    def _apply_sort_filter(self) -> None:
        entries = self._filtered_entries()
        match self._sort_key:
            case "size_desc":
                entries = sorted(entries, key=lambda entry: entry.size_bytes, reverse=True)
            case "size_asc":
                entries = sorted(entries, key=lambda entry: entry.size_bytes)
            case "category":
                entries = sorted(entries, key=lambda entry: entry.category.value)
            case "path":
                entries = sorted(entries, key=lambda entry: str(entry.path).lower())
        self._visible_entries = entries

    def _render_rows(self) -> None:
        self._apply_sort_filter()
        self._visible_rows.clear()
        self._group_checks.clear()
        self._group_badge_rows.clear()
        if any(entry.game is not None or entry.is_shared for entry in self._visible_entries):
            self._results_list.controls = self._grouped_controls()
        else:
            self._results_list.controls = [
                self._render_row(entry, index) for index, entry in enumerate(self._visible_entries)
            ]

    def _render_row(self, entry: JunkEntry, index: int) -> ft.Container:
        entry_id = id(entry)
        container = self._row_cache.get(entry_id)
        if container is None:
            container = self._make_row(entry, index)
            self._row_cache[entry_id] = container
        else:
            _paint_row(container, index, selected=entry.path in self._selected)
        self._visible_rows[entry.path] = index, container
        return container

    def _grouped_controls(self) -> list[ft.Control]:
        groups: dict[tuple[str, Path | None], list[JunkEntry]] = {}
        for entry in self._visible_entries:
            root = entry.game.root if entry.game is not None else None
            groups.setdefault((entry.client_name, root), []).append(entry)
        sizes = {key: reclaimable_bytes(entries) for key, entries in groups.items()}
        ordered = list(groups.items())
        if self._sort_key in {"size_desc", "size_asc"}:
            ordered.sort(key=lambda group: sizes[group[0]], reverse=self._sort_key == "size_desc")
        return [self._group_row(key, entries, sizes[key], index) for index, (key, entries) in enumerate(ordered)]

    def _fit_group_badges(self, row: ft.Row, categories: tuple[JunkCategory, ...]) -> bool:
        """Return whether the row needs a new set of visible badges."""
        names = [t_category(category.value) for category in categories]
        # The same width limits constrain the badges in the native layout.
        glyph_width = 12 if get_lang() == "zh" else 7
        widths = [round((12 + len(name) * glyph_width) * self._text_scale) for name in names]
        overflow_width = round(32 * self._text_scale)
        visible = len(categories)
        width = sum(widths) + _GROUP_BADGE_SPACING * (visible - 1)
        if width > self._group_badge_budget:
            while visible > 1 and width + _GROUP_BADGE_SPACING + overflow_width > self._group_badge_budget:
                visible -= 1
                width -= widths[visible] + _GROUP_BADGE_SPACING
        layout = (visible, get_lang())
        if layout == row.data:
            return False
        row.data = layout

        badges: list[ft.Control] = []
        dark = self._page.theme_mode == ft.ThemeMode.DARK
        for index in range(visible):
            badge = _result_badge(names[index], category=categories[index], dark=dark)
            badge.max_width = widths[index]
            badges.append(badge)
        if hidden := names[visible:]:
            more = _result_badge(f"+{len(hidden)}")
            more.max_width = overflow_width
            more.tooltip = "\n".join(hidden)
            badges.append(more)
        row.controls = badges
        return True

    def _group_row(
        self, key: tuple[str, Path | None], entries: list[JunkEntry], size_bytes: int, index: int
    ) -> ft.ExpansionTile:
        game = entries[0].game
        source = key[0]
        library_path = None
        if game is not None:
            library_path = str(game.library)
            library_name = game.library.name or game.library.anchor
            if library_name and library_name.casefold() != source.casefold():
                source = f"{source} · {library_name}"
        paths = {entry.path for entry in entries}
        selection = ft.Checkbox(
            value=self._selection_state(paths),
            tristate=True,
            on_change=lambda _: self._select_paths(paths),
            focus_color=ft.Colors.PRIMARY_CONTAINER,
        )
        title = ft.Text(theme_style=_DIALOG_SECTION, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)

        def translate() -> None:
            name = game.name if game is not None else t("launcher_data", client=key[0])
            title.value = title.tooltip = name
            selection.tooltip = selection.semantics_label = t("select_group", name=name)

        translate()
        self._group_checks.append((selection, paths))
        expanded = self._opened_groups.get(key, bool(self._search_query))
        categories = tuple(
            sorted(
                dict.fromkeys(entry.category for entry in entries),
                key=lambda category: category is not JunkCategory.LEFTOVER,
            )
        )
        badges = ft.Row(spacing=_GROUP_BADGE_SPACING, tight=True, visible=not expanded)
        self._fit_group_badges(badges, categories)
        self._group_badge_rows.append((badges, categories))

        def on_expand_changed(event: ft.Event[ft.ExpansionTile]) -> None:
            self._opened_groups[key] = event.control.expanded
            badges.visible = not event.control.expanded

        background = _row_background(index, selected=False)
        return ft.ExpansionTile(
            data=translate,
            leading=selection,
            bgcolor=background,
            collapsed_bgcolor=background,
            title=ft.Row(
                [
                    ft.Column(
                        [
                            title,
                            ft.Text(
                                source, size=12, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, tooltip=library_path
                            ),
                        ],
                        expand=True,
                        tight=True,
                        spacing=2,
                    ),
                    badges,
                    ft.Text(format_size(size_bytes), size=13, weight=ft.FontWeight.W_500, no_wrap=True),
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            controls=[self._render_row(entry, index) for index, entry in enumerate(entries)],
            expanded=expanded,
            on_change=on_expand_changed,
            expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
            tile_padding=ft.Padding.symmetric(horizontal=4),
            min_tile_height=48,
        )

    def _translate_results(self) -> None:
        for container in self._row_cache.values():
            assert isinstance(container.content, ft.Row) and callable(container.content.data)
            container.content.data()
        for group in self._results_list.controls:
            if isinstance(group, ft.ExpansionTile):
                group.data()
        for badges, categories in self._group_badge_rows:
            self._fit_group_badges(badges, categories)

    def _refresh_list(self) -> None:
        self._render_rows()
        self._update_empty_state()
        self._update_totals()
        self._page.update()

    def _update_empty_state(self) -> None:
        self._empty_state.visible = not self._visible_entries and self._cancel_event is None
        if not self._empty_state.visible:
            return
        icon_control = self._empty_state.controls[1]
        text_control = self._empty_state.controls[2]
        assert isinstance(icon_control, ft.Icon)
        assert isinstance(text_control, ft.Text)

        icon_control.visible = bool(self._result.entries) or self._empty_result != "empty_scan"
        if self._result.entries:
            icon_control.icon = ft.Icons.FILTER_LIST_OFF
            text_control.value = t("empty_filter")
            self._empty_button.content = t("clear_filters")
            self._empty_button.icon = ft.Icons.FILTER_LIST_OFF
            self._empty_button.on_click = self._clear_filters
        else:
            icon_control.icon = _EMPTY_RESULT_ICONS[self._empty_result]
            text_control.value = t(self._empty_result)
            self._empty_button.content = t("scan" if self._empty_result == "empty_scan" else "scan_again")
            self._empty_button.icon = ft.Icons.SEARCH
            self._empty_button.on_click = self.on_scan

    def _clear_filters(self, _event: ft.Event[ft.Button] | None) -> None:
        self._category_filter = None
        self._rebuild_filter_options()
        self._search_query = ""
        self._search_field.value = ""
        self._refresh_list()

    def _update_sort_menu(self) -> None:
        self._set_menu_options(self._sort_menu, _SORT_LABELS, self._sort_key, self._on_sort_changed)

    def _set_menu_options(
        self,
        menu: ft.PopupMenuButton,
        options: Mapping[str, str],
        active: str,
        on_select: Callable[[str], None],
    ) -> None:
        selected_label = options[active]
        caption = _toolbar_caption(menu)
        caption.data = _toolbar_caption_choices(selected_label)
        self._fit_toolbar_caption(caption, self._toolbar_field_width - _TOOLBAR_MENU_PADDING)
        menu.tooltip = t(selected_label)
        label_style = _TOOLBAR_LABEL_STYLE.copy(color=ft.Colors.ON_SURFACE)
        menu.items = [
            ft.PopupMenuItem(
                key=key,
                content=t(label),
                checked=key == active,
                label_text_style=label_style,
                on_click=lambda _, selected=key: on_select(selected),
            )
            for key, label in options.items()
        ]

    def _rebuild_filter_options(self, *, reset_missing: bool = True) -> None:
        categories = {entry.category.value for entry in self._result.entries}
        if self._category_filter is not None:
            if reset_missing and self._category_filter not in categories:
                self._category_filter = None
            else:
                categories.add(self._category_filter)
        options = {"all": "all_categories"}
        options.update({category: f"cat_{category}" for category in sorted(categories)})
        self._set_menu_options(self._filter_menu, options, self._category_filter or "all", self._on_filter_changed)

    def _update_totals(self) -> None:
        self._update_selection_controls(locked=self._cleaning or self._cancel_event is not None)
        entries = self._result.entries
        if not entries:
            self._total_label.value = ""
            return
        picked = [entry for entry in entries if entry.path in self._selected] if self._selected else []
        selected_count = len(picked)
        total_count = len(entries)
        if selected_count == total_count:
            summary = t("total_selected_all", sel_count=selected_count, selected=format_size(self._result.total_bytes))
        else:
            summary = t(
                "total_selected",
                selected=format_size(reclaimable_bytes(picked)),
                sel_count=selected_count,
                total_count=total_count,
            )
        if (visible_count := len(self._visible_entries)) != total_count:
            summary += t("total_shown", shown=visible_count)
        self._total_label.value = summary

    def _update_selection_controls(self, *, locked: bool) -> None:
        visible_paths = {entry.path for entry in self._visible_entries}
        hidden_count = len(self._selected - visible_paths)
        hidden_key = "hidden_selection_one" if hidden_count == 1 else "hidden_selection_count"
        self._hidden_selection.visible = hidden_count > 0
        self._hidden_selection.value = t(hidden_key, count=hidden_count) if hidden_count else ""
        self._total_label.expand = 2 if hidden_count else None
        self._clean_button.disabled = locked or not self._selected
        self._update_clean_label()
        self._select_all_button.disabled = locked or not visible_paths
        state = self._selection_state(visible_paths)
        scope = "visible" if len(visible_paths) < len(self._result.entries) else "all"
        selection_key = f"{'deselect' if state else 'select'}_{scope}"
        self._select_all_button.tooltip = t(selection_key)
        label = self._select_all_button.content
        assert isinstance(label, ft.Text)
        label.data = _toolbar_caption_choices(selection_key)
        self._fit_toolbar_caption(label, (self._select_all_button.width or 0) - _TOOLBAR_BUTTON_PADDING)
        for checkbox, paths in self._group_checks:
            checkbox.value = self._selection_state(paths)

    def _update_clean_label(self) -> None:
        if self._preview_enabled:
            action = "preview_title"
        else:
            action = "clean_selected" if self._use_trash else "delete_permanently"
        self._clean_button.tooltip = t(action if self._selected else "select_items_first")
        label = self._clean_button.content
        assert isinstance(label, ft.Text)
        label.data = _toolbar_caption_choices(_TOOLBAR_CLEAN_LABELS[action], f"{action}_short")
        self._fit_toolbar_caption(label, (self._clean_button.width or 0) - _TOOLBAR_ICON_BUTTON_PADDING)

    def _write_status(self, key: str | None, **values: str | int) -> None:
        self._status_message = (key, values)
        self._status.value = t(key, **values) if key is not None else ""

    def _selection_state(self, paths: set[Path]) -> bool | None:
        if not paths or self._selected.isdisjoint(paths):
            return False
        return True if paths.issubset(self._selected) else None

    def _on_toggle(self, path: Path, checked: bool) -> None:
        if checked:
            self._selected.add(path)
        else:
            self._selected.discard(path)
        if row := self._visible_rows.get(path):
            index, container = row
            _paint_row(container, index, selected=checked)
        self._update_totals()
        self._page.update()

    def _on_row_click(self, path: Path) -> None:
        self._on_toggle(path, path not in self._selected)

    def _copy_path(self, path: Path, feedback: ft.Badge) -> None:
        async def do_copy() -> None:
            clipboard = ft.Clipboard()
            await clipboard.set(str(path))
            presentation = object()
            feedback.data = presentation
            feedback.label_visible = True
            self._page.update()
            await asyncio.sleep(1.3)
            if feedback.data is presentation:
                feedback.data = None
                feedback.label_visible = False
                self._page.update()

        self._page.run_task(do_copy)

    @staticmethod
    def _open_in_explorer(path: Path) -> None:
        if sys.platform == "win32":
            if path.is_file():
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                subprocess.Popen(["explorer", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            parent = path.parent if path.is_file() else path
            subprocess.Popen(["xdg-open", str(parent)])

    def _on_select_all(self, _event: ft.Event[ft.Button] | None) -> None:
        self._select_paths({entry.path for entry in self._visible_entries})

    def _select_paths(self, paths: set[Path]) -> None:
        if not paths:
            return
        if paths.issubset(self._selected):
            self._selected -= paths
            new_state = False
        else:
            self._selected |= paths
            new_state = True
        for path in paths:
            if row := self._visible_rows.get(path):
                index, container = row
                _paint_row(container, index, selected=new_state)
        self._update_totals()
        self._page.update()

    def _on_sort_changed(self, value: str) -> None:
        self._sort_key = value
        self._update_sort_menu()
        self._refresh_list()

    def _on_filter_changed(self, value: str) -> None:
        self._category_filter = None if value == "all" else value
        self._rebuild_filter_options(reset_missing=False)
        self._refresh_list()

    def _on_search_changed(self, event: ft.Event[ft.TextField]) -> None:
        self._search_query = event.control.value or ""
        if self._search_timer is not None:
            self._search_timer.cancel()
        self._search_timer = threading.Timer(0.1, lambda: self._page.run_task(self._do_search_refresh))
        self._search_timer.start()

    async def _do_search_refresh(self) -> None:
        self._refresh_list()

    def on_toggle_theme(self, _event: ft.Event[ft.IconButton] | None) -> None:
        if self._page.theme_mode == ft.ThemeMode.DARK:
            self._page.theme_mode = ft.ThemeMode.LIGHT
            self._theme_button.icon = ft.Icons.DARK_MODE
            self._theme_button.tooltip = t("theme_to_dark")
            save_value("ui", "theme", "light")
        else:
            self._page.theme_mode = ft.ThemeMode.DARK
            self._theme_button.icon = ft.Icons.LIGHT_MODE
            self._theme_button.tooltip = t("theme_to_light")
            save_value("ui", "theme", "dark")
        self._update_badge_palette()
        self._page.update()

    def _update_badge_palette(self) -> None:
        dark = self._page.theme_mode == ft.ThemeMode.DARK
        for badge in chain(
            (row.data for row in self._row_cache.values()),
            (badge for row, _ in self._group_badge_rows for badge in row.controls),
        ):
            if isinstance(badge, ft.Container) and isinstance(badge.data, JunkCategory):
                badge.bgcolor = _badge_background(badge.data, dark=dark)

    def _update_scan_button(self) -> None:
        scanning = self._cancel_event is not None
        stopping = self._cancel_event is not None and self._cancel_event.is_set()
        label = self._scan_button.content
        assert isinstance(label, ft.Text)
        label.value = t("scan_stopping" if stopping else "stop" if scanning else "scan")
        self._scan_button.icon = ft.Icons.STOP if scanning else ft.Icons.SEARCH
        self._scan_button.disabled = self._cleaning or stopping

    def _request_scan_stop(self) -> None:
        if self._cancel_event is not None and not self._cancel_event.is_set():
            self._cancel_event.set()
            self._update_scan_button()
            self._write_status("scan_stopping")
            self._page.update()

    def _reset_scan_ui(self) -> None:
        self._progress.opacity = 0
        self._cancel_event = None
        self._update_scan_button()

    def _set_controls_locked(self, locked: bool) -> None:
        self._update_selection_controls(locked=locked)
        self._sort_menu.disabled = locked
        self._filter_menu.disabled = locked
        self._search_field.disabled = locked
        self._results_list.disabled = locked
        self._scope_button.disabled = locked
        self._empty_button.disabled = locked
        self._save_backups_button.disabled = locked
        self._settings_button.disabled = locked

    def on_scan(self, _event: ft.Event[ft.Button] | None) -> None:
        if self._cleaning or self._dialog_open:
            return
        if self._cancel_event is not None:
            self._request_scan_stop()
            return

        self._cancel_event = threading.Event()
        self._scan_report = ScanReport()
        self._update_scan_button()
        self._progress.opacity = 1
        self._write_status("scanning")
        self._notice_panel.visible = False
        self._last_cleanup = None
        self._result = ScanResult()
        self._visible_entries = []
        self._selected.clear()
        self._row_cache.clear()
        self._results_list.controls.clear()
        self._group_badge_rows.clear()
        self._total_label.value = ""
        self._empty_state.visible = False
        self._set_controls_locked(locked=True)
        self._page.update()
        self._page.run_task(self._scan_task)

    async def _scan_task(self) -> None:
        assert self._cancel_event is not None
        cancel = self._cancel_event
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        progress_state: list[ScanProgress | None] = [None]
        scan_done = threading.Event()
        failed = False

        def on_found(entry: JunkEntry) -> None:
            if not cancel.is_set():
                found_queue.put(entry)

        def run_scan() -> None:
            nonlocal failed
            try:
                platform = create_adapter()
                exclusions = ExclusionRegistry()
                engine = ScanEngine(platform, exclusions)

                def on_progress(_message: str, _count: int) -> None:
                    if not cancel.is_set():
                        progress_state[0] = engine.report.current

                try:
                    engine.scan(progress=on_progress, on_found=on_found, cancel=cancel)
                finally:
                    self._scan_report = engine.report
            except Exception:
                _logger.exception("Scan failed")
                failed = True
            finally:
                scan_done.set()

        threading.Thread(target=run_scan, daemon=True).start()

        while not scan_done.is_set():
            self._drain_found_queue(found_queue)
            if not cancel.is_set() and (progress := progress_state[0]) is not None:
                self._write_status(
                    "scan_client_progress" if progress.installed else "scan_client_absent",
                    client=progress.name,
                    count=progress.found,
                )
            self._page.update()
            await asyncio.sleep(0.15)

        self._drain_found_queue(found_queue)

        entry_count = len(self._result.entries)
        if cancel.is_set():
            self._empty_result = "empty_scan_stopped"
            self._write_status("stopped", count=entry_count)
        elif self._scan_report.incomplete:
            self._empty_result = "empty_scan_partial"
            self._write_status("scan_partial", count=entry_count)
        elif failed:
            self._empty_result = "scan_failed"
            self._write_status("scan_partial" if entry_count else "scan_failed", count=entry_count)
        else:
            self._selected = {entry.path for entry in self._result.entries}
            self._empty_result = "empty_no_junk"
            self._write_status(None)

        _logger.info("Scan finished: %d entries, %s", entry_count, format_size(self._result.total_bytes))
        self._reset_scan_ui()
        self._set_controls_locked(locked=False)
        self._rebuild_filter_options()
        self._refresh_list()

    def _drain_found_queue(self, found_queue: queue.Queue[JunkEntry]) -> None:
        added = False
        paths = {entry.path for entry in self._result.entries}
        while not found_queue.empty():
            entry = found_queue.get_nowait()
            if entry.path in paths:
                continue
            paths.add(entry.path)
            self._result.entries.append(entry)
            added = True
        if added:
            self._render_rows()
            self._total_label.value = t(
                "scan_progress", items=len(self._result.entries), size=format_size(self._result.total_bytes)
            )

    async def _show_scan_scope(self) -> None:
        if self._dialog_open or self._cleaning or self._cancel_event is not None:
            return
        content = ft.Column([_dialog_progress("scan_discovering")], tight=True, width=540)
        dialog = ft.AlertDialog(
            title=ft.Text(t("scan_scope")),
            content=content,
            actions=[ft.TextButton(t("close"), on_click=lambda _: self._close_dialog())],
            scrollable=True,
        )
        self._open_dialog(dialog)
        report = self._scan_report
        if not report.sources and not report.issues:
            try:
                scanner = ScanEngine(create_adapter(), ExclusionRegistry())
                report = await asyncio.to_thread(scanner.discover_scope)
            except OSError:
                _logger.exception("Cannot discover game libraries")
        if self._dialog is not dialog:
            return
        content.controls = self._scan_scope_controls(report)
        self._page.update(dialog)

    @staticmethod
    def _scan_scope_controls(report: ScanReport) -> list[ft.Control]:
        controls: list[ft.Control] = [ft.Text(t("scan_scope_hint"), theme_style=_DIALOG_BODY)]
        for source in report.sources:
            state = t(f"source_{source.state}")
            label = ft.Text(f"{source.name} · {state}", theme_style=_DIALOG_SECTION)
            if source.state in {"absent", "unavailable"}:
                controls.append(label)
                continue
            subtitle = t("source_counts", libraries=len(source.libraries), games=len(source.games))
            details: list[ft.Control] = []
            if source.libraries:
                details.append(ft.Text(t("scan_scope"), theme_style=_DIALOG_SECTION))
                details.extend(
                    ft.Text(str(path), selectable=True, theme_style=_DIALOG_BODY) for path in source.libraries
                )
            if source.games:
                details.append(ft.Text(t("scan_games"), theme_style=_DIALOG_SECTION))
                details.extend(ft.Text(str(path), selectable=True, theme_style=_DIALOG_BODY) for path in source.games)
            else:
                subtitle = t("source_no_game_folders")
                details.append(ft.Text(t("source_shared_scan"), theme_style=_DIALOG_BODY))
            controls.append(
                ft.ExpansionTile(
                    title=label,
                    subtitle=ft.Text(subtitle),
                    controls=details,
                    affinity=ft.TileAffinity.LEADING,
                    tile_padding=0,
                    expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
                )
            )
        if report.issues:
            controls.append(
                ft.ExpansionTile(
                    title=ft.Text(t("scan_skipped_paths", count=len(report.issues)), theme_style=_DIALOG_SECTION),
                    controls=[
                        ft.Text(str(path), selectable=True, tooltip=detail, theme_style=_DIALOG_BODY)
                        for path, detail in report.issues.items()
                    ],
                    affinity=ft.TileAffinity.LEADING,
                    tile_padding=0,
                    expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
                )
            )
            controls.append(ft.Text(t("scan_retry_hint"), theme_style=_DIALOG_BODY))
        return controls

    def _on_clean(self, _event: ft.Event[ft.Button] | None) -> None:
        if self._dialog_open or self._cleaning or self._cancel_event is not None:
            return
        scanned_entries = self._result.entries
        entries = [entry for entry in scanned_entries if entry.path in self._selected]
        if not entries:
            return
        use_trash = get_value("clean", "use_trash", "true") != "false"
        dry_run = get_value("clean", "dry_run", "false") == "true"
        platform = create_adapter()
        visible = {entry.path for entry in self._filtered_entries()}
        hidden = [entry for entry in entries if entry.path not in visible]
        unchecked: set[Path] = set()
        include_hidden = ft.Checkbox(label=t("include_hidden", count=len(hidden)), value=False)
        dialog = ft.AlertDialog(
            scrollable=True,
            actions_alignment=ft.MainAxisAlignment.END,
        )

        def restore_plan(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog:
                render()
                self._page.update(dialog)

        def run(plan: CleanupPlan, *, preview: bool = False) -> None:
            if self._dialog is not dialog or self._cleaning or not plan.entries:
                return
            if dry_run or preview:
                ft.context.disable_auto_update()
                self._confirm_clean(
                    plan.entries,
                    use_trash=plan.use_trash,
                    for_good=plan.permanent_paths,
                    dry_run=True,
                    on_preview=lambda stats: self._show_cleanup_preview(dialog, stats, restore_plan),
                    on_preview_progress=partial(self._show_cleanup_preview_progress, dialog),
                )
                return
            self._confirm_clean(plan.entries, use_trash=plan.use_trash, for_good=plan.permanent_paths)

        def back_up(entry: JunkEntry) -> None:
            if self._dialog is dialog and not self._cleaning:
                self._close_dialog()
                self._page.run_task(self._review_saves, entry)

        def select_folder(entry: JunkEntry, selected: bool) -> None:
            if selected:
                unchecked.discard(entry.path)
            else:
                unchecked.add(entry.path)
            render()
            self._page.update(dialog)

        def toggle_hidden(_event: ft.Event[ft.Checkbox]) -> None:
            render()
            self._page.update(dialog)

        def render() -> None:
            selected = [entry for entry in entries if include_hidden.value or entry.path in visible]
            included = [entry for entry in selected if entry.path not in unchecked]
            paths = {entry.path for entry in included}
            safe = omit_parents_of_excluded(included, (entry for entry in scanned_entries if entry.path not in paths))
            plan = CleanupPlan.create(safe, platform, use_trash=use_trash)
            blocks = self._cleanup_plan_overview(plan, dry_run=dry_run)

            def submit(selection: CleanupPlan, *, preview: bool = False) -> None:
                if dialog.content is body:
                    run(selection, preview=preview)

            if hidden:
                blocks.append(include_hidden)
            if len(safe) != len(included):
                blocks.append(ft.Text(t("cleanup_parent_excluded"), theme_style=_DIALOG_BODY))
            if folders := [entry for entry in selected if entry.category in GUARDED_CATEGORIES]:
                blocks.append(self._cleanup_folders(folders, unchecked, select_folder, back_up))
            if plan.permanent and plan.recycled and not dry_run:
                safer = CleanupPlan(plan.recycled, plan.recycled, [], True)
                blocks.append(ft.TextButton(t("cleanup_trash_only"), on_click=lambda _: submit(safer)))
            if details := self._cleanup_plan_details(plan, hidden):
                blocks.append(
                    ft.ExpansionTile(
                        title=ft.Text(t("cleanup_details"), theme_style=_DIALOG_SECTION),
                        controls=details,
                        affinity=ft.TileAffinity.LEADING,
                        tile_padding=0,
                        expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
                    )
                )
            action = "preview_run" if dry_run else self._cleanup_action(plan)
            dangerous = bool(plan.permanent) and not dry_run
            dialog.title = ft.Text(t("preview_title" if dry_run else "confirm_deletion"))
            body = ft.Column(blocks, tight=True, width=540, spacing=10)
            dialog.content = body
            actions: list[ft.Control] = [ft.TextButton(t("cancel"), on_click=lambda _: self._close_dialog())]
            if not dry_run:
                actions.append(
                    ft.TextButton(
                        t("preview_run"),
                        disabled=not plan.entries,
                        tooltip=t("cleanup_preview_hint"),
                        on_click=lambda _: submit(plan, preview=True),
                    )
                )
            actions.append(
                ft.Button(
                    t(action),
                    color=ft.Colors.WHITE if dangerous else None,
                    bgcolor=ft.Colors.RED_700 if dangerous else None,
                    disabled=not plan.entries,
                    on_click=lambda _: submit(plan),
                )
            )
            dialog.actions = actions

        include_hidden.on_change = toggle_hidden
        render()
        self._open_dialog(dialog)

    @staticmethod
    def _cleanup_plan_overview(plan: CleanupPlan, *, dry_run: bool) -> list[ft.Control]:
        sizes = plan.estimates()
        summary = [t("cleanup_selected_count", count=len(plan.entries))]
        if plan.permanent:
            summary.append(t("cleanup_estimated_freed", size=sizes["freed"]))
        if plan.recycled:
            summary.append(t("cleanup_estimated_trash", size=sizes["recycled"]))
        controls: list[ft.Control] = [ft.Text(" · ".join(summary), theme_style=_DIALOG_SECTION)]
        if dry_run:
            controls.append(ft.Text(t("preview_no_changes"), theme_style=_DIALOG_BODY))
        elif plan.permanent:
            warning = "no_trash_warning" if plan.use_trash else "delete_mode_hint_permanent"
            controls.append(ft.Text(t(warning), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY))
        return controls

    @staticmethod
    def _cleanup_action(plan: CleanupPlan) -> str:
        if not plan.use_trash:
            return "delete_permanently"
        return "allow_permanent_deletion" if plan.permanent else "delete_mode_trash"

    @staticmethod
    def _cleanup_folders(
        folders: list[JunkEntry],
        unchecked: set[Path],
        select: Callable[[JunkEntry, bool], None],
        back_up: Callable[[JunkEntry], None],
    ) -> ft.Column:
        return ft.Column(
            [
                ft.Text(
                    t("leftover_warning_single") if len(folders) == 1 else t("leftover_warning", count=len(folders)),
                    theme_style=_DIALOG_BODY,
                ),
                *[
                    ft.Row(
                        [
                            ft.Checkbox(
                                label=entry.display_name or entry.path.name,
                                value=entry.path not in unchecked,
                                expand=True,
                                on_change=lambda event, folder=entry: select(folder, bool(event.control.value)),
                            ),
                            ft.TextButton(t("back_up_saves"), on_click=lambda _, folder=entry: back_up(folder)),
                        ],
                    )
                    for entry in folders
                ],
            ],
            tight=True,
            spacing=4,
        )

    @staticmethod
    def _cleanup_plan_details(plan: CleanupPlan, hidden: list[JunkEntry]) -> list[ft.Control]:
        controls: list[ft.Control] = []
        if plan.recycled:
            controls.append(ft.Text(t("cleanup_recovery_hint"), theme_style=_DIALOG_BODY))
            controls.append(review_files(t("cleanup_recycled_files", count=len(plan.recycled)), plan.recycled))
        if plan.permanent:
            controls.append(review_files(t("cleanup_permanent_files", count=len(plan.permanent)), plan.permanent))
        if hidden:
            controls.append(review_files(t("hidden_cleanup_files"), hidden))
        if effects := cleanup_effects(plan.entries):
            controls.append(ft.Text(t("cleanup_effects"), theme_style=_DIALOG_SECTION))
            controls.extend(ft.Text(effect, theme_style=_DIALOG_BODY) for effect in effects)
        return controls

    def _show_cleanup_preview_progress(self, dialog: ft.AlertDialog) -> None:
        if self._dialog is dialog:
            dialog.title = ft.Text(t("preview_title"))
            dialog.content = ft.Column([_dialog_progress("preview_running")], tight=True, width=540)
            dialog.actions = []
            self._page.update(dialog)

    def _show_cleanup_preview(
        self,
        dialog: ft.AlertDialog,
        stats: CleanStats | None,
        restore_plan: Callable[[ft.Event[ft.TextButton]], None],
    ) -> None:
        if self._dialog is not dialog:
            return
        dialog.title = ft.Text(t("preview_title"))
        controls: list[ft.Control] = [ft.Text(t("preview_no_changes"), theme_style=_DIALOG_BODY)]
        if stats is None:
            controls.insert(0, ft.Text(t("preview_failed"), color=ft.Colors.ERROR, theme_style=_DIALOG_SECTION))
        else:
            figures = []
            if stats.bytes_freed or not stats.bytes_trashed:
                figures.append(t("cleanup_estimated_freed", size=format_size(stats.bytes_freed)))
            if stats.bytes_trashed:
                figures.append(t("cleanup_estimated_trash", size=format_size(stats.bytes_trashed)))
            if skipped := stats.skipped - stats.failed:
                figures.append(t("preview_skipped_count", count=skipped))
            if stats.failed:
                figures.append(t("preview_error_count", count=stats.failed))
            controls.insert(0, ft.Text(" · ".join(figures), theme_style=_DIALOG_SECTION))
            if stats.errors:
                controls.append(self._cleanup_error_details(stats.errors))
        dialog.content = ft.Column(controls, tight=True, width=540, spacing=8)
        dialog.actions = [
            ft.TextButton(t("back"), on_click=restore_plan),
            ft.TextButton(t("close"), on_click=lambda _: self._close_dialog()),
        ]
        self._page.update(dialog)

    def _confirm_clean(
        self,
        entries: list[JunkEntry],
        *,
        use_trash: bool,
        for_good: frozenset[Path],
        dry_run: bool = False,
        on_preview: Callable[[CleanStats | None], None] | None = None,
        on_preview_progress: Callable[[], None] | None = None,
    ) -> None:
        if self._cleaning or self._cancel_event is not None:
            return
        self._cleaning = True
        if on_preview is not None:
            self._page.run_task(
                self._clean_task,
                entries,
                use_trash,
                for_good,
                True,
                on_preview=on_preview,
                on_preview_progress=on_preview_progress,
            )
            return

        self._close_dialog()
        self._write_status("preview_running" if dry_run else "cleaning")
        self._notice_panel.visible = False
        self._last_cleanup = None
        self._progress.opacity = 1
        self._set_controls_locked(locked=True)
        self._scan_button.disabled = True
        self._page.update()
        self._page.run_task(self._clean_task, entries, use_trash, for_good, dry_run)

    async def _clean_task(
        self,
        entries: list[JunkEntry],
        use_trash: bool,
        for_good: frozenset[Path],
        dry_run: bool = False,
        *,
        on_preview: Callable[[CleanStats | None], None] | None = None,
        on_preview_progress: Callable[[], None] | None = None,
    ) -> None:
        scanned = list(self._result.entries)
        deleted_ids = {id(entry) for entry in entries}
        left_ids: set[int] = set()
        clean_done = threading.Event()
        stats_holder: list[CleanStats] = []
        refreshed: list[tuple[set[Path], dict[Path, JunkEntry]]] = []
        refresh_failed = False
        total = len(entries)
        progress_state: list[str | int] = [0, ""]

        def on_entry_cleaned(entry: JunkEntry, success: bool) -> None:
            if not success:
                left_ids.add(id(entry))
            progress_state[0] = int(progress_state[0]) + 1
            name = entry.path.name
            status = t(("preview_would_remove" if dry_run else "cleanup_processed") if success else "cleanup_skipped")
            progress_state[1] = f"{status}: {name} ({progress_state[0]}/{total})"

        def run_clean() -> None:
            nonlocal refresh_failed
            try:
                selected_result = ScanResult(entries=entries)
                platform = create_adapter()
                exclusions = ExclusionRegistry()
                scanner = ScanEngine(platform, exclusions)
                cleaner = CleanEngine(
                    use_trash=use_trash,
                    dry_run=dry_run,
                    exclusions=exclusions,
                    platform=platform,
                    still_offered=scanner.still_offers,
                    delete_for_good=for_good,
                    save_backups=SaveBackupStore.for_user(platform),
                )
                stats_holder.append(cleaner.clean(selected_result, callback=on_entry_cleaned))
                remaining = [entry for entry in scanned if id(entry) not in deleted_ids or id(entry) in left_ids]
                linked = _affected_linked_paths(entries, remaining)
                if linked and not dry_run:
                    try:
                        updated = {entry.path: entry for entry in scanner.scan().entries if entry.path in linked}
                    except Exception:
                        _logger.exception("Cannot refresh the remaining hard links")
                        refresh_failed = True
                    else:
                        refresh_failed = scanner.report.incomplete
                        if not refresh_failed:
                            refreshed.append((linked, updated))
            except Exception:
                _logger.exception("Clean failed")
            finally:
                clean_done.set()

        if on_preview is not None:
            worker = asyncio.create_task(asyncio.to_thread(run_clean))
            try:
                _, pending = await asyncio.wait((worker,), timeout=_PREVIEW_PROGRESS_DELAY)
                if pending:
                    assert on_preview_progress is not None
                    on_preview_progress()
                await worker
                on_preview(stats_holder[0] if stats_holder else None)
            finally:
                self._cleaning = False
            return

        threading.Thread(target=run_clean, daemon=True).start()
        self._progress.value = 0
        while not clean_done.is_set():
            processed = int(progress_state[0])
            self._progress.value = processed / total if total else 0
            self._status.value = str(progress_state[1]) or t(
                "preview_running" if dry_run else "cleaning_progress", total=total
            )
            self._page.update()
            await asyncio.sleep(0.1)

        if not stats_holder:
            self._show_notice(t("preview_failed" if dry_run else "cleanup_uncertain"))
            if dry_run:
                self._write_status("preview_failed")
                self._finish_clean()
                return
            self._result.entries = [
                entry for entry in self._result.entries if id(entry) not in deleted_ids or not is_gone(entry.path)
            ]
            self._selected.intersection_update(entry.path for entry in self._result.entries)
            self._write_status("clean_failed")
            self._finish_clean()
            return

        stats = stats_holder[0]
        _logger.info(
            "Clean finished: deleted=%d, skipped=%d, freed=%s, trashed=%s, errors=%d",
            stats.deleted,
            stats.skipped,
            format_size(stats.bytes_freed),
            format_size(stats.bytes_trashed),
            len(stats.errors),
        )
        for error in stats.errors:
            _logger.warning("Clean error: %s", error)

        self._show_notice(_clean_summary(stats, dry_run=dry_run))
        self._last_cleanup = (stats, dry_run)
        if dry_run:
            self._write_status("preview_title")
            if stats.errors:
                self._show_error_dialog(stats, dry_run=True)
            self._finish_clean()
            return

        removed_ids = deleted_ids - left_ids
        self._result.entries = [
            entry
            for entry in self._result.entries
            if id(entry) not in removed_ids and (id(entry) not in left_ids or not is_gone(entry.path))
        ]
        if refreshed:
            replaced, updated = refreshed[0]
            self._result.entries = [
                updated.get(entry.path, entry)
                for entry in self._result.entries
                if entry.path not in replaced or entry.path in updated
            ]
        self._selected.intersection_update(entry.path for entry in self._result.entries)

        entry_count = len(self._result.entries)
        if stats.errors:
            self._write_status("items_remaining", count=entry_count)
            self._show_error_dialog(stats, rescan=refresh_failed)
        elif refresh_failed:
            self._write_status("scan_after_cleanup")
        else:
            self._write_status("items_remaining", count=entry_count)
        self._finish_clean()

    def _finish_clean(self) -> None:
        self._empty_result = "empty_cleaned"
        self._scan_button.disabled = False
        self._progress.opacity = 0
        self._progress.value = None
        self._cleaning = False
        self._set_controls_locked(locked=False)
        self._rebuild_filter_options()
        self._refresh_list()

    async def _review_saves(self, entry: JunkEntry) -> None:
        if self._dialog_open or self._cleaning or self._cancel_event is not None or entry not in self._result.entries:
            return

        previous = self._backup_review_task
        status = "waiting_for_save_review" if previous is not None else "preparing_save_backup"
        loading = ft.Column([_dialog_progress(status)], tight=True, width=460)
        dialog = ft.AlertDialog(title=ft.Text(t("back_up_saves")), content=loading, scrollable=True)

        def cancel_loading(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog and dialog.content is loading:
                self._close_dialog()

        dialog.actions = [ft.TextButton(t("cancel"), on_click=cancel_loading)]
        self._open_dialog(dialog)

        try:
            if previous is not None:
                await asyncio.wait((previous,))
                if self._dialog is not dialog or dialog.content is not loading:
                    return
            self._backup_review_task = asyncio.create_task(
                self._prepare_save_review(entry, dialog, loading, was_waiting=previous is not None)
            )
            await asyncio.shield(self._backup_review_task)
        except asyncio.CancelledError:
            if self._dialog is dialog:
                self._close_dialog()
            raise

    async def _prepare_save_review(
        self, entry: JunkEntry, dialog: ft.AlertDialog, loading: ft.Column, *, was_waiting: bool
    ) -> None:
        def load_review() -> tuple[SaveReview, SteamAppIdentity | None]:
            platform = create_adapter()
            location = entry.location or locate_entry(entry.path, entry.game_root)
            review = SaveBackupStore.for_user(platform).review(location)
            return review, SteamClient(platform, ExclusionRegistry()).suggest_game(entry.path)

        try:
            if self._dialog is not dialog or dialog.content is not loading:
                return
            if was_waiting:
                loading.controls = [_dialog_progress("preparing_save_backup")]
                self._page.update(dialog)
            try:
                review, suggestion = await asyncio.to_thread(load_review)
            except (OSError, ValueError) as error:
                if self._dialog is dialog and dialog.content is loading:
                    loading.controls = [
                        ft.Text(
                            t("save_backup_error", error=str(error)), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY
                        )
                    ]
                    self._page.update(dialog)
                return
            if self._dialog is not dialog or dialog.content is not loading:
                return
            if entry in self._result.entries:
                self._show_saves_form(dialog, entry, review, suggestion)
            else:
                self._close_dialog()
        except Exception:
            if self._dialog is dialog:
                self._close_dialog()
            _logger.exception("Could not prepare the save backup dialog")
        finally:
            self._backup_review_task = None

    def _show_saves_form(
        self, dialog: ft.AlertDialog, entry: JunkEntry, review: SaveReview, suggestion: SteamAppIdentity | None
    ) -> None:
        suggested_id = str(suggestion.app_id) if suggestion is not None else ""
        manual_hint = t("steam_app_id_hint")
        suggestion_hint = t("steam_app_id_suggestion", game=suggestion.name) if suggestion is not None else manual_hint
        app_id = ft.TextField(label=t("steam_app_id"), value=suggested_id, helper=suggestion_hint, helper_max_lines=2)
        paths = ft.TextField(
            label=t("save_paths"),
            helper=t("save_paths_hint"),
            multiline=True,
            min_lines=2,
            max_lines=4,
            value="\n".join(review.suggestions()),
        )
        whole_folder = ft.Checkbox(label=t("backup_whole_folder"), value=False)
        approved = ft.Checkbox(label=t("confirm_save_paths"), value=False, disabled=not (paths.value or "").strip())
        error = ft.Text(color=ft.Colors.ERROR, theme_style=_DIALOG_BODY, visible=False)
        inventory = ft.ExpansionTile(
            title=ft.Text("", theme_style=_DIALOG_SECTION),
            controls=[],
            tile_padding=0,
            affinity=ft.TileAffinity.LEADING,
            expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        review_hint = ft.Text(t("save_review_again"), theme_style=_DIALOG_BODY, visible=False)

        def finish_backup(task: asyncio.Task[None]) -> None:
            self._confirmed_backup_tasks.discard(task)
            if not task.cancelled() and (failure := task.exception()) is not None:
                _logger.error("Could not complete a confirmed save backup", exc_info=failure)

        async def approve(_event: ft.Event[ft.Button]) -> None:
            if self._dialog is not dialog or dialog.content is not content or submit.disabled:
                return
            try:
                plan = review.approve(app_id.value or "", "." if whole_folder.value else (paths.value or ""))
            except ValueError as validation_error:
                _logger.warning("Cannot review backup selection: %s", validation_error)
                error.value = t("save_selection_invalid")
                error.visible = True
                self._page.update(dialog)
                return
            task = asyncio.create_task(self._back_up_saves(plan), eager_start=True)
            self._confirmed_backup_tasks.add(task)
            task.add_done_callback(finish_backup)
            await asyncio.wait((task,))

        def cancel_form(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog and dialog.content is content:
                self._close_dialog()

        submit = ft.Button(t("create_save_backup"), on_click=approve, disabled=True)
        cancel = ft.TextButton(t("cancel"), on_click=cancel_form)

        def update_inventory() -> None:
            candidates = "." if whole_folder.value else (paths.value or "")
            files = ()
            if candidates.strip():
                try:
                    files = review.select_contents(candidates)
                except ValueError:
                    paths.error = t("save_selection_invalid")
                else:
                    paths.error = None
            else:
                paths.error = None
            approved.disabled = not files
            size = sum(file.file_state[0] for file in files if file.file_state is not None)
            inventory.title = ft.Text(
                t("save_inventory", count=len(files), size=format_size(size)), theme_style=_DIALOG_SECTION
            )
            inventory.controls = (
                [
                    ft.Text(
                        "\n".join(review.relative(file).as_posix() for file in files),
                        selectable=True,
                        theme_style=_DIALOG_BODY,
                    )
                ]
                if files
                else [ft.Text(t("save_inventory_empty"), theme_style=_DIALOG_BODY)]
            )

        def update_form(event: ft.Event[ft.TextField] | ft.Event[ft.Checkbox]) -> None:
            if self._dialog is not dialog or dialog.content is not content:
                return
            if event.control is not approved:
                review_hint.visible = bool(approved.value) or review_hint.visible
                approved.value = False
            elif approved.value:
                review_hint.visible = False
            app_id.helper = suggestion_hint if app_id.value == suggested_id else manual_hint
            typed_id = (app_id.value or "").strip()
            valid_id = valid_app_id(typed_id)
            matches = suggestion is None or (valid_id and int(typed_id) == suggestion.app_id)
            app_id.error = None
            if typed_id and not valid_id:
                app_id.error = t("steam_app_id_invalid")
            elif valid_id and not matches and suggestion is not None:
                app_id.error = t("steam_app_id_mismatch", game=suggestion.name, appid=suggestion.app_id)
            paths.visible = not whole_folder.value
            if event.control is not approved:
                update_inventory()
            error.visible = False
            submit.disabled = approved.disabled or not approved.value or not valid_id or not matches
            self._page.update(dialog)

        app_id.on_change = paths.on_change = update_form
        whole_folder.on_change = approved.on_change = update_form
        path_text = ft.Text(
            str(entry.path), theme_style=_DIALOG_BODY, color=ft.Colors.ON_SURFACE_VARIANT, selectable=True, max_lines=1
        )
        copy_feedback = _copy_feedback_badge()
        copy_button = ft.IconButton(
            ft.Icons.CONTENT_COPY,
            tooltip=t("copy_path"),
            icon_size=20,
            badge=copy_feedback,
            on_click=lambda _: self._copy_path(entry.path, copy_feedback),
        )
        path_details = ft.Row(
            [
                ft.Row([path_text], scroll=ft.ScrollMode.AUTO, expand=True),
                copy_button,
            ],
            spacing=4,
        )
        tile_shape = ft.RoundedRectangleBorder(radius=8)
        folder = ft.ExpansionTile(
            title=ft.Text(entry.display_name or entry.path.name, theme_style=_DIALOG_SECTION),
            trailing=ft.IconButton(
                ft.Icons.FOLDER_OPEN,
                tooltip=t("open_in_explorer"),
                on_click=lambda _: self._open_in_explorer(entry.path),
                icon_size=20,
            ),
            controls=[path_details],
            affinity=ft.TileAffinity.LEADING,
            tile_padding=0,
            shape=tile_shape,
            collapsed_shape=tile_shape,
            expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        content = ft.Column(
            [
                folder,
                app_id,
                whole_folder,
                paths,
                approved,
                error,
                ft.Text(t("save_scope_hint"), theme_style=_DIALOG_BODY, color=ft.Colors.ON_SURFACE_VARIANT),
                inventory,
                review_hint,
            ],
            tight=True,
            width=460,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        update_inventory()
        dialog.content = content
        dialog.actions = [cancel, submit]
        self._page.update(dialog)

    async def _back_up_saves(self, plan: SavePlan) -> None:
        if self._cleaning or self._cancel_event is not None:
            return
        with self._save_activity("backing_up_saves") as dialog:
            try:
                created = await asyncio.to_thread(self._publish_save_backup, plan)
            except SteamBackupGameMismatchError:
                self._show_save_result(dialog, "backup_result_title", t("backup_target_mismatch"))
            except (OSError, ValueError) as error:
                self._show_save_result(dialog, "backup_result_title", t("backup_retry_hint"), detail=str(error))
            else:
                key = "save_backup_created" if created else "save_backup_unchanged"
                self._show_save_result(dialog, key)

    @staticmethod
    def _publish_save_backup(plan: SavePlan) -> bool:
        platform = create_adapter()
        steam = SteamClient(platform, ExclusionRegistry())
        with suppress(SteamGameNotInstalledError):
            steam.backup_target(plan.app_id, plan.review.source.resolved_path.name)
        return SaveBackupStore.for_user(platform).backup(plan, plan.review.source)

    async def _show_save_backups(self) -> None:
        if self._dialog_open or self._cancel_event is not None or self._cleaning:
            return
        dialog = ft.AlertDialog(
            title=ft.Text(t("save_backups")), content=ft.Column(tight=True, width=460), scrollable=True
        )
        self._set_backups_view(dialog, [_dialog_progress("loading_save_backups")])
        self._open_dialog(dialog)
        if self._backups_task is None or self._backups_task.done():
            self._backups_task = asyncio.create_task(self._load_save_backups())
        backups, error = await asyncio.shield(self._backups_task)
        if self._dialog is dialog:
            controls: list[ft.Control] = (
                [ft.Text(t("save_backup_error", error=error), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY)]
                if error is not None
                else self._backup_list_controls(dialog, backups)
            )
            self._set_backups_view(dialog, controls)
            self._page.update(dialog)

    async def _load_save_backups(self) -> tuple[list[SaveArchive], str | None]:
        try:
            store = SaveBackupStore.for_user(create_adapter())
            archives, self._unreadable_backups = await asyncio.to_thread(store.catalog)
            return archives, None
        except OSError as error:
            self._unreadable_backups = []
            return [], str(error)
        finally:
            self._backups_task = None

    def _set_backups_view(self, dialog: ft.AlertDialog, controls: list[ft.Control]) -> None:
        content = dialog.content
        assert isinstance(content, ft.Column)

        def close(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog and content.controls is controls:
                self._close_dialog()

        content.controls = controls
        dialog.actions = [ft.TextButton(t("close"), on_click=close)]

    def _backup_list_controls(
        self, dialog: ft.AlertDialog, backups: list[SaveArchive], notice: ft.Text | None = None
    ) -> list[ft.Control]:
        controls: list[ft.Control] = [notice] if notice is not None else []
        if not backups:
            controls.append(ft.Text(t("no_save_backups"), theme_style=_DIALOG_BODY))
            controls.append(ft.Text(t("first_backup_hint"), theme_style=_DIALOG_BODY))
        controls.extend(
            ft.ListTile(
                title=ft.Text(backup.game, theme_style=_DIALOG_SECTION),
                subtitle=_backup_details(backup),
                trailing=ft.Row(
                    [
                        ft.TextButton(
                            t("preview_restore"),
                            on_click=lambda _, item=backup: self._page.run_task(
                                self._preview_restore, dialog, controls, item, backups
                            ),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.DELETE_OUTLINE,
                            tooltip=t("remove_save_backup"),
                            on_click=lambda _, item=backup: self._confirm_remove_backup(
                                dialog, controls, item, backups
                            ),
                        ),
                        ft.IconButton(
                            icon=ft.Icons.INFO_OUTLINE,
                            tooltip=t("file_details"),
                            on_click=lambda _, item=backup: self._page.run_task(
                                self._show_archive_details, dialog, item, backups
                            ),
                        ),
                    ],
                    tight=True,
                    spacing=4,
                ),
            )
            for backup in backups
        )
        if self._unreadable_backups:
            controls.append(
                ft.ExpansionTile(
                    title=ft.Text(t("backup_unreadable", count=len(self._unreadable_backups)), color=ft.Colors.ERROR),
                    controls=[ft.Text(path.name, selectable=True) for path in self._unreadable_backups],
                    affinity=ft.TileAffinity.LEADING,
                    tile_padding=0,
                    expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
                )
            )
        return controls

    async def _show_archive_details(
        self, dialog: ft.AlertDialog, backup: SaveArchive, backups: list[SaveArchive]
    ) -> None:
        if self._dialog is not dialog or self._cleaning:
            return
        content = dialog.content
        assert isinstance(content, ft.Column)
        loading: list[ft.Control] = [_dialog_progress("loading_save_backups")]
        self._set_backups_view(dialog, loading)
        self._page.update(dialog)
        try:
            store = SaveBackupStore.for_user(create_adapter())
            files = await asyncio.to_thread(store.archive_files, backup)
        except (OSError, BadZipFile, ValueError) as error:
            details = [ft.Text(t("backup_unreadable", count=1), color=ft.Colors.ERROR, tooltip=str(error))]
        else:
            details = [ft.Text("\n".join(map(str, files)), selectable=True, theme_style=_DIALOG_BODY)]
        if self._dialog is not dialog or content.controls is not loading:
            return
        dialog.title = ft.Text(backup.game)
        content.controls = [
            ft.Text(f"AppID {backup.app_id} · {backup.short_id}", theme_style=_DIALOG_SECTION),
            _backup_details(backup),
            ft.Text(str(backup.location.resolved_path), selectable=True, theme_style=_DIALOG_BODY),
            *details,
        ]
        dialog.actions = [ft.TextButton(t("back"), on_click=lambda _: self._return_to_backups(dialog, backups))]
        self._page.update(dialog)

    def _return_to_backups(
        self, dialog: ft.AlertDialog, backups: list[SaveArchive], notice: ft.Text | None = None
    ) -> None:
        dialog.title = ft.Text(t("save_backups"))
        self._set_backups_view(dialog, self._backup_list_controls(dialog, backups, notice))
        self._page.update(dialog)

    def _confirm_remove_backup(
        self,
        dialog: ft.AlertDialog,
        list_controls: list[ft.Control],
        backup: SaveArchive,
        backups: list[SaveArchive],
        *,
        permanent: bool = False,
    ) -> None:
        if self._dialog is not dialog or self._cleaning or self._cancel_event is not None:
            return
        content = dialog.content
        assert isinstance(content, ft.Column)
        if content.controls is not list_controls:
            return
        confirmation: list[ft.Control] = [
            ft.Text(backup.game, theme_style=_DIALOG_SECTION),
            _backup_details(backup),
        ]
        if permanent:
            confirmation.append(ft.Text(t("backup_trash_refused"), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY))

        def go_back(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog and content.controls is confirmation and not submit.disabled:
                self._return_to_backups(dialog, backups)

        def remove(_event: ft.Event[ft.Button]) -> None:
            if self._dialog is not dialog or content.controls is not confirmation or submit.disabled:
                return
            submit.disabled = cancel.disabled = True
            self._page.update(dialog)
            self._page.run_task(self._remove_backup, dialog, confirmation, backup, backups, permanent, preview)

        cancel = ft.TextButton(t("cancel"), on_click=go_back)
        preview = get_value("clean", "dry_run", "false") == "true"
        submit = ft.Button(
            t("preview_run" if preview else "delete_permanently" if permanent else "delete_mode_trash"),
            color=ft.Colors.WHITE if permanent and not preview else None,
            bgcolor=ft.Colors.RED_700 if permanent and not preview else None,
            on_click=remove,
        )
        if preview:
            confirmation.append(ft.Text(t("preview_no_changes"), theme_style=_DIALOG_BODY))
        dialog.title = ft.Text(
            t("preview_title" if preview else "delete_backup_title" if permanent else "trash_backup_title")
        )
        content.controls = confirmation
        dialog.actions = [cancel, submit]
        self._page.update(dialog)

    async def _remove_backup(
        self,
        dialog: ft.AlertDialog,
        confirmation: list[ft.Control],
        backup: SaveArchive,
        backups: list[SaveArchive],
        permanent: bool,
        dry_run: bool = False,
    ) -> None:
        if self._dialog is not dialog or self._cleaning or self._cancel_event is not None:
            return
        content = dialog.content
        assert isinstance(content, ft.Column)
        if content.controls is not confirmation:
            return
        loading: list[ft.Control] = [_dialog_progress("removing_backup")]
        content.controls = loading
        dialog.actions = []
        self._page.update(dialog)
        failure = None
        refreshed = None
        self._cleaning = True
        try:
            failure, refreshed = await asyncio.to_thread(
                self._remove_backup_from_store, backup, permanent=permanent, dry_run=dry_run
            )
        except OSError as error:
            failure = error
        finally:
            self._cleaning = False
        if self._dialog is not dialog or content.controls is not loading:
            return
        if not permanent and isinstance(failure, BackupTrashRefusedError):
            backups = [failure.backup if archive == backup else archive for archive in backups]
            backup = failure.backup
            self._confirm_remove_backup(dialog, loading, backup, backups, permanent=True)
            return
        if failure is None:
            remaining = (
                refreshed if refreshed is not None else [archive for archive in backups if dry_run or archive != backup]
            )
            key = "preview_no_changes" if dry_run else "backup_deleted" if permanent else "backup_moved_to_trash"
            notice = ft.Text(t(key), theme_style=_DIALOG_BODY)
        else:
            remaining = refreshed if refreshed is not None else backups
            notice = ft.Text(
                t("save_backup_error", error=str(failure)), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY
            )
        self._return_to_backups(dialog, remaining, notice)

    @staticmethod
    def _remove_backup_from_store(
        backup: SaveArchive, *, permanent: bool, dry_run: bool = False
    ) -> tuple[OSError | None, list[SaveArchive] | None]:
        store = SaveBackupStore.for_user(create_adapter())
        failure = None
        try:
            store.remove_archive(backup, permanent=permanent, dry_run=dry_run)
        except BackupTrashRefusedError:
            raise
        except OSError as error:
            failure = error
        try:
            return failure, store.archives()
        except OSError as error:
            _logger.warning("Cannot refresh save backups after removal: %s", error)
            return failure, None

    async def _preview_restore(
        self,
        dialog: ft.AlertDialog,
        list_controls: list[ft.Control],
        backup: SaveArchive,
        backups: list[SaveArchive],
    ) -> None:
        if self._dialog is not dialog or self._cleaning or self._cancel_event is not None:
            return
        content = dialog.content
        assert isinstance(content, ft.Column)
        if content.controls is not list_controls:
            return
        loading: list[ft.Control] = [_dialog_progress("finding_restore_target")]
        self._set_backups_view(dialog, loading)
        self._page.update(dialog)
        try:
            preview = await asyncio.to_thread(self._read_restore_preview, backup)
        except SteamGameNotInstalledError:
            notice = ft.Text(
                t("restore_install_required", game=backup.game),
                color=ft.Colors.ON_SURFACE_VARIANT,
                theme_style=_DIALOG_BODY,
            )
        except SteamBackupGameMismatchError:
            notice = ft.Text(t("backup_target_mismatch"), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY)
        except (OSError, ValueError, BadZipFile) as error:
            _logger.warning("Could not verify the Steam installation for AppID %d: %s", backup.app_id, error)
            notice = ft.Text(
                t("restore_target_error", game=backup.game), color=ft.Colors.ERROR, theme_style=_DIALOG_BODY
            )
        else:
            if self._dialog is dialog and content.controls is loading:
                self._show_restore_confirmation(dialog, backup, preview, backups)
            return
        if self._dialog is dialog and content.controls is loading:
            self._set_backups_view(dialog, self._backup_list_controls(dialog, backups, notice))
            self._page.update(dialog)

    @staticmethod
    def _read_restore_preview(backup: SaveArchive) -> RestorePreview:
        platform = create_adapter()
        steam = SteamClient(platform, ExclusionRegistry())
        app_id = backup.app_id
        try:
            target = steam.backup_target(app_id, backup.game, archived_app_id=backup.app_id)
        except SteamGameNotInstalledError, SteamBackupGameMismatchError:
            suggestion = steam.suggest_game(Path(backup.game))
            if suggestion is None or suggestion.app_id == app_id:
                raise
            app_id = suggestion.app_id
            target = steam.backup_target(app_id, backup.game, archived_app_id=backup.app_id)
        title = steam.installed_title(app_id, target)
        files = SaveBackupStore.for_user(platform).archive_files(backup)
        conflicts = sum(not is_gone(target.resolved_path.joinpath(*path.parts)) for path in files)
        return RestorePreview(target=target, game=title, app_id=app_id, files=files, conflicts=conflicts)

    def _show_restore_confirmation(
        self,
        dialog: ft.AlertDialog,
        backup: SaveArchive,
        preview: RestorePreview,
        backups: list[SaveArchive],
    ) -> None:
        content = dialog.content
        assert isinstance(content, ft.Column)
        list_title, list_spacing = dialog.title, content.spacing
        confirmation: list[ft.Control] = [
            ft.Text(t("restore_source", game=backup.game), theme_style=_DIALOG_SECTION),
            ft.Text(t("restore_destination"), theme_style=_DIALOG_BODY, color=ft.Colors.ON_SURFACE_VARIANT),
            ft.Text(f"{preview.game} · AppID {preview.app_id}", theme_style=_DIALOG_SECTION),
            ft.Text(str(preview.target.resolved_path), theme_style=_DIALOG_BODY, selectable=True),
            ft.Text(t("restore_conflict_hint"), theme_style=_DIALOG_BODY),
            ft.ExpansionTile(
                title=ft.Text(
                    t("restore_file_preview", count=len(preview.files), conflicts=preview.conflicts),
                    theme_style=_DIALOG_SECTION,
                ),
                controls=[ft.Text("\n".join(map(str, preview.files)), selectable=True, theme_style=_DIALOG_BODY)],
                affinity=ft.TileAffinity.LEADING,
                tile_padding=0,
                expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
        ]

        def go_back(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is not dialog or content.controls is not confirmation or back.disabled:
                return
            dialog.title = list_title
            content.spacing = list_spacing
            self._set_backups_view(dialog, self._backup_list_controls(dialog, backups))
            self._page.update(dialog)

        async def restore_confirmed() -> None:
            if self._dialog is dialog and content.controls is confirmation:
                await self._restore_saves(backup, preview.target, app_id=preview.app_id)

        def restore(_event: ft.Event[ft.Button]) -> None:
            if self._dialog is not dialog or content.controls is not confirmation or submit.disabled:
                return
            submit.disabled = back.disabled = True
            self._page.update(dialog)
            self._page.run_task(restore_confirmed)

        back = ft.TextButton(t("back"), on_click=go_back)
        corrected = preview.app_id != backup.app_id
        submit = ft.Button(t("restore"), on_click=restore, disabled=corrected)
        if corrected:

            def use_corrected_id(event: ft.Event[ft.Checkbox]) -> None:
                if self._dialog is not dialog or content.controls is not confirmation or back.disabled:
                    return
                submit.disabled = not event.control.value
                self._page.update(dialog)

            confirmation.append(
                ft.Checkbox(
                    label=t("restore_review_app_id", original=backup.app_id, detected=preview.app_id),
                    value=False,
                    on_change=use_corrected_id,
                )
            )
        dialog.title = ft.Text(t("restore_saves"))
        dialog.actions = [back, submit]
        content.controls = confirmation
        content.spacing = 8
        self._page.update(dialog)

    async def _restore_saves(self, backup: SaveArchive, target: EntryLocation, *, app_id: int) -> None:
        if self._cleaning or self._cancel_event is not None:
            return
        with self._save_activity("restoring_saves") as dialog:
            try:
                platform = create_adapter()
                store = SaveBackupStore.for_user(platform)
                steam = SteamClient(platform, ExclusionRegistry())
                result = await asyncio.to_thread(
                    store.restore,
                    backup,
                    lambda _: steam.backup_target(app_id, backup.game, archived_app_id=backup.app_id),
                    confirmed_target=target,
                )
            except SteamGameNotInstalledError:
                self._show_save_result(dialog, "restore_saves", t("restore_install_required", game=backup.game))
            except SteamBackupGameMismatchError:
                self._show_save_result(dialog, "restore_saves", t("backup_target_mismatch"))
            except (OSError, ValueError, BadZipFile, RuntimeError) as error:
                self._show_save_result(dialog, "restore_saves", t("restore_retry_hint"), detail=str(error))
            else:
                message = t("save_restore_result", restored=result.restored, conflicts=result.conflicts)
                self._show_save_result(dialog, "restore_saves", message)

    @contextmanager
    def _save_activity(self, status: str) -> Generator[ft.AlertDialog]:
        previous_status = self._status.value
        dialog = self._dialog or ft.AlertDialog(title=ft.Text(t(status)), scrollable=True)
        dialog.modal = True
        dialog.content = ft.Column([_dialog_progress(status)], tight=True, width=460)
        dialog.actions = []
        if self._dialog is None:
            self._open_dialog(dialog)
        self._cleaning = True
        self._scan_button.disabled = True
        self._set_controls_locked(locked=True)
        self._status.value = t(status)
        try:
            self._page.update()
            yield dialog
        finally:
            self._cleaning = False
            self._scan_button.disabled = False
            self._set_controls_locked(locked=False)
            self._status.value = previous_status
            self._page.update()

    def _show_save_result(
        self, dialog: ft.AlertDialog, title: str, message: str | None = None, *, detail: str | None = None
    ) -> None:
        dialog.title = ft.Text(t(title))
        controls: list[ft.Control] = [ft.Text(message, theme_style=_DIALOG_BODY)] if message else []
        if detail:
            controls.append(
                ft.ExpansionTile(
                    title=ft.Text(t("technical_details"), theme_style=_DIALOG_SECTION),
                    controls=[ft.Text(detail, selectable=True, theme_style=_DIALOG_BODY)],
                    affinity=ft.TileAffinity.LEADING,
                    tile_padding=0,
                    expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
                )
            )
        result = ft.Column(controls, tight=True, width=460) if controls else None

        def close(_event: ft.Event[ft.TextButton]) -> None:
            if self._dialog is dialog and dialog.content is result:
                self._close_dialog()

        dialog.content = result
        dialog.actions = [ft.TextButton(t("close"), on_click=close)]
        if self._dialog is dialog:
            self._page.update(dialog)
        self._show_notice(message or t(title))

    @staticmethod
    def _cleanup_error_details(errors: list[str]) -> ft.ExpansionTile:
        return ft.ExpansionTile(
            title=ft.Text(t("technical_details"), theme_style=_DIALOG_SECTION),
            controls=[ft.Text(error, selectable=True, theme_style=_DIALOG_BODY) for error in errors],
            affinity=ft.TileAffinity.LEADING,
            tile_padding=0,
            expanded_cross_axis_alignment=ft.CrossAxisAlignment.STRETCH,
        )

    def _show_error_dialog(self, stats: CleanStats, *, rescan: bool = False, dry_run: bool = False) -> None:
        lines: list[ft.Control] = [ft.Text(_clean_summary(stats, dry_run=dry_run), theme_style=_DIALOG_BODY)]
        if rescan:
            lines.append(ft.Text(t("scan_after_cleanup"), theme_style=_DIALOG_BODY))
        lines.append(ft.Text(t("cleanup_issue_hint"), theme_style=_DIALOG_BODY))
        lines.append(self._cleanup_error_details(stats.errors))
        dialog = ft.AlertDialog(
            title=ft.Text(t("preview_title" if dry_run else "cleanup_result_title")),
            content=ft.Column(lines, tight=True, width=540),
            actions=[ft.TextButton(t("close"), on_click=lambda _: self._close_dialog())],
            scrollable=True,
        )
        self._open_dialog(dialog)

    def _on_settings_click(self, _event: ft.Event[ft.IconButton] | None) -> None:
        if self._cleaning or self._cancel_event is not None or self._dialog_open:
            return
        dialog = ft.AlertDialog(scrollable=True, actions_alignment=ft.MainAxisAlignment.END)
        self._configure_settings(dialog)
        self._open_dialog(dialog)

    def _configure_settings(self, dialog: ft.AlertDialog) -> None:
        field_outline = ft.OutlineInputBorder(side=ft.BorderSide(color=ft.Colors.OUTLINE), border_radius=8)
        delete_hint = ft.Text(theme_style=_DIALOG_BODY)

        def update_delete_hint() -> None:
            delete_hint.value = t("delete_mode_hint_trash" if self._use_trash else "delete_mode_hint_permanent")
            delete_hint.color = ft.Colors.ON_SURFACE_VARIANT if self._use_trash else ft.Colors.ERROR

        def on_delete_mode_changed(event: ft.Event[ft.Dropdown]) -> None:
            self._use_trash = event.control.value != "permanent"
            selected_mode = "trash" if self._use_trash else "permanent"
            event.control.value = selected_mode
            save_value("clean", "use_trash", "true" if self._use_trash else "false")
            _logger.info("Delete mode: %s", selected_mode)
            update_delete_hint()
            self._update_clean_label()
            self._page.update()

        delete_mode = ft.Dropdown(
            width=400,
            value="trash" if self._use_trash else "permanent",
            options=[ft.dropdown.Option("trash"), ft.dropdown.Option("permanent")],
            dense=True,
            text_size=14,
            border=field_outline,
            on_select=on_delete_mode_changed,
        )

        def on_lang_changed(event: ft.Event[ft.Dropdown]) -> None:
            ft.context.disable_auto_update()
            new_lang = event.control.value
            if new_lang and new_lang != get_lang():
                set_lang(new_lang)
                _logger.info("Language changed: %s", new_lang)
                translate_settings()
                self._refresh_language()

        lang_dropdown = ft.Dropdown(
            width=400,
            options=[ft.dropdown.Option(code, label) for code, label in LANGUAGES.items()],
            dense=True,
            text_size=14,
            border=field_outline,
            on_select=on_lang_changed,
        )

        log_button_active = is_logging_enabled() and log_file_path().exists()
        open_log_button = ft.TextButton(
            icon=ft.Icons.FOLDER_OPEN,
            on_click=lambda _: self._open_in_explorer(log_file_path()),
            visible=log_button_active,
        )

        def on_logging_toggled(event: ft.Event[ft.Switch]) -> None:
            set_logging_enabled(event.control.value)
            _logger.info("Logging toggled: %s", event.control.value)
            open_log_button.visible = event.control.value and log_file_path().exists()
            self._page.update()

        logging_switch = ft.Switch(
            value=is_logging_enabled(),
            on_change=on_logging_toggled,
        )

        def on_preview_toggled(event: ft.Event[ft.Switch]) -> None:
            self._preview_enabled = event.control.value
            save_value("clean", "dry_run", "true" if self._preview_enabled else "false")
            self._update_clean_label()
            self._page.update()

        preview_switch = ft.Switch(
            value=self._preview_enabled,
            on_change=on_preview_toggled,
        )

        switch_labels: list[tuple[str, ft.Text, ft.Text, ft.Switch]] = []

        def setting_switch(key: str, control: ft.Switch) -> ft.ListTile:
            title = ft.Text(theme_style=_DIALOG_SECTION)
            subtitle = ft.Text(
                color=ft.Colors.ON_SURFACE_VARIANT,
                theme_style=_DIALOG_BODY,
                max_lines=1,
                overflow=ft.TextOverflow.ELLIPSIS,
            )
            switch_labels.append((key, title, subtitle, control))
            return ft.ListTile(
                title=title,
                subtitle=subtitle,
                trailing=control,
                content_padding=ft.Padding.symmetric(horizontal=12),
                dense=True,
            )

        heading = ft.Text()
        close_button = ft.TextButton(on_click=lambda _: self._close_dialog())
        dialog.title = heading
        dialog.content = ft.Column(
            [
                delete_mode,
                delete_hint,
                setting_switch("preview_setting", preview_switch),
                ft.Divider(height=16),
                lang_dropdown,
                setting_switch("logging", logging_switch),
                open_log_button,
            ],
            tight=True,
            width=400,
            spacing=8,
        )
        dialog.actions = [close_button]

        def translate_settings() -> None:
            heading.value = t("settings")
            delete_mode.label = t("delete_mode")
            for option in delete_mode.options:
                option.text = t(f"delete_mode_{option.key}")
            update_delete_hint()
            lang_dropdown.label = t("language")
            lang_dropdown.value = get_lang()
            open_log_button.content = t("open_log_file")
            close_button.content = t("close")
            for key, title, subtitle, control in switch_labels:
                title.value = t(key)
                subtitle.value = t(f"{key}_hint")
                control.tooltip = title.value

        translate_settings()

    def _on_about_click(self, _event: ft.Event[ft.IconButton] | None) -> None:
        if self._cleaning or self._dialog_open:
            return
        is_macos = sys.platform == "darwin"
        modifier = "⌘" if is_macos else "Ctrl"
        scan_keys = "F5 / ⌘R" if is_macos else "F5"
        delete_keys = "⌘⌫ / Delete" if is_macos else "Delete"
        dialog = ft.AlertDialog(
            title=ft.Row(
                [
                    _brand_mark(28),
                    ft.Text("SteamCleaner"),
                ],
                spacing=12,
            ),
            content=ft.Column(
                [
                    ft.Text(t("version", version=_VERSION), theme_style=_DIALOG_BODY),
                    ft.Text(
                        t("description"),
                        theme_style=_DIALOG_BODY,
                        color=ft.Colors.ON_SURFACE_VARIANT,
                    ),
                    ft.Divider(height=16),
                    ft.Text(t("keyboard_shortcuts"), theme_style=_DIALOG_SECTION),
                    ft.Text(t("shortcut_scan", keys=scan_keys), theme_style=_DIALOG_BODY),
                    ft.Text(t("shortcut_select_all", mod=modifier), theme_style=_DIALOG_BODY),
                    ft.Text(t("shortcut_delete", keys=delete_keys), theme_style=_DIALOG_BODY),
                    ft.Text(t("shortcut_escape"), theme_style=_DIALOG_BODY),
                    ft.Text(t("shortcut_theme", mod=modifier), theme_style=_DIALOG_BODY),
                    ft.Text(t("shortcut_quit", mod=modifier), theme_style=_DIALOG_BODY),
                ],
                tight=True,
                width=360,
                spacing=6,
            ),
            scrollable=True,
            actions=[
                ft.TextButton("GitHub", icon=ft.Icons.CODE, url=_GITHUB_URL),
                ft.TextButton(t("close"), on_click=lambda _: self._close_dialog()),
            ],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        )
        self._open_dialog(dialog)

    @property
    def _dialog_open(self) -> bool:
        return self._dialog is not None

    def _open_dialog(self, dialog: ft.AlertDialog) -> None:
        def dismiss(_event: ft.Event[ft.DialogControl]) -> None:
            if self._dialog is dialog:
                self._dialog = None

        self._dialog = dialog
        dialog.on_dismiss = dismiss
        self._page.show_dialog(dialog)

    def _close_dialog(self) -> None:
        self._dialog = None
        self._page.pop_dialog()

    def _show_notice(self, message: str) -> None:
        self._last_cleanup = None
        self._notice.value = message
        self._notice_panel.visible = True
        self._page.update()


async def _watch_activation(page: ft.Page, request: Path) -> None:
    while True:
        if await asyncio.to_thread(request.is_file):
            try:
                page.window.visible = True
                page.window.minimized = False
                page.update()
                await page.window.to_front()
                await asyncio.to_thread(request.unlink, missing_ok=True)
            except OSError, RuntimeError:
                _logger.debug("Could not restore the app window", exc_info=True)
        await asyncio.sleep(0.25)


def run_gui(activation: Path) -> None:
    async def main(page: ft.Page) -> None:
        if sys.platform == "win32":
            page.window.icon = str(icon_path)
        gui = SteamCleanerGUI(page)
        await gui.initialize()
        page.run_task(_watch_activation, page, activation)

    with as_file(_BRAND_ASSETS.joinpath("icon.ico")) as icon_path:
        ft.run(main, view=ft.AppView.FLET_APP_HIDDEN)
