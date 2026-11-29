import queue
from datetime import date
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import flet as ft
import pytest
from assertpy import assert_that

from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.ui.gui.app import SteamCleanerGUI
from steamcleaner.ui.gui.i18n import t


def _make_entry(
    name: str,
    category: JunkCategory = JunkCategory.REDISTRIBUTABLE,
    size: int = 1024,
    game_root: Path | None = None,
    display_name: str | None = None,
    last_written: date | None = None,
) -> JunkEntry:
    return JunkEntry(
        path=Path(f"C:/Games/{name}"),
        category=category,
        size_bytes=size,
        client_name="Steam",
        game_root=game_root,
        display_name=display_name,
        last_written=last_written,
    )


ENTRY_SMALL = _make_entry("small_redist", JunkCategory.REDISTRIBUTABLE, 100)
ENTRY_MEDIUM = _make_entry("medium_shader", JunkCategory.SHADER_CACHE, 5000)
ENTRY_LARGE = _make_entry("large_dump", JunkCategory.CRASH_DUMP, 90000)


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestDisplayPath:
    def test_with_display_name(self):
        entry = _make_entry("file.exe", display_name="Custom Name")
        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to("Custom Name")

    def test_with_game_root(self):
        entry = _make_entry(
            "TestGame/_CommonRedist/vcredist.exe",
            game_root=Path("C:/Games/TestGame"),
        )
        result = SteamCleanerGUI._display_path(entry)
        assert_that(result).is_equal_to(str(Path("TestGame") / "_CommonRedist" / "vcredist.exe"))

    def test_without_game_root_or_display_name(self):
        entry = _make_entry("some_file.exe")
        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(str(entry.path))

    def test_game_root_not_parent_of_path(self):
        entry = JunkEntry(
            path=Path("D:/Other/file.exe"),
            category=JunkCategory.REDISTRIBUTABLE,
            size_bytes=100,
            client_name="Steam",
            game_root=Path("C:/Games/TestGame"),
        )
        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(str(entry.path))

    def test_display_name_takes_priority_over_game_root(self):
        entry = _make_entry(
            "TestGame/file.exe",
            game_root=Path("C:/Games/TestGame"),
            display_name="Override",
        )
        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to("Override")

    @pytest.mark.parametrize(
        ("language", "shown"),
        [
            ("en", "Old Game (left by an uninstalled game, last written on 2021-01-02)"),
            ("ru", "Old Game (осталось от удалённой игры, последняя запись 2021-01-02)"),
        ],
    )
    def test_leftover_is_worded_in_the_language_of_the_interface(self, monkeypatch, language: str, shown: str):
        monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", language)
        entry = _make_entry("Old Game", JunkCategory.LEFTOVER, display_name="Old Game", last_written=date(2021, 1, 2))

        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(shown)

    def test_leftover_whose_last_write_is_past_any_calendar_says_so(self, monkeypatch):
        monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", "en")
        entry = _make_entry("Old Game", JunkCategory.LEFTOVER, display_name="Old Game")

        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(
            "Old Game (left by an uninstalled game, last written on an unknown date)"
        )

    @pytest.mark.parametrize(
        ("language", "shown"), [("en", "Counter-Strike 2 (shader cache)"), ("ru", "Counter-Strike 2 (кэш шейдеров)")]
    )
    def test_shader_cache_is_worded_in_the_language_of_the_interface(self, monkeypatch, language: str, shown: str):
        monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", language)
        entry = _make_entry("730", JunkCategory.SHADER_CACHE, display_name="Counter-Strike 2")

        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(shown)

    def test_leftover_without_a_name_of_its_own_is_shown_by_its_path(self):
        entry = _make_entry("Old Game", JunkCategory.LEFTOVER, last_written=date(2021, 1, 2))

        assert_that(SteamCleanerGUI._display_path(entry)).is_equal_to(str(entry.path))


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestApplySortFilter:
    @staticmethod
    def _with_entries(gui: SteamCleanerGUI, entries: list[JunkEntry]) -> SteamCleanerGUI:
        gui._result = ScanResult(entries=list(entries))
        return gui

    def test_sort_size_desc(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_LARGE, ENTRY_MEDIUM])
        gui._sort_key = "size_desc"
        gui._apply_sort_filter()
        sizes = [entry.size_bytes for entry in gui._visible_entries]
        assert_that(sizes).is_equal_to([90000, 5000, 100])

    def test_sort_size_asc(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_LARGE, ENTRY_SMALL, ENTRY_MEDIUM])
        gui._sort_key = "size_asc"
        gui._apply_sort_filter()
        sizes = [entry.size_bytes for entry in gui._visible_entries]
        assert_that(sizes).is_equal_to([100, 5000, 90000])

    def test_sort_by_category(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_LARGE, ENTRY_SMALL, ENTRY_MEDIUM])
        gui._sort_key = "category"
        gui._apply_sort_filter()
        categories = [entry.category for entry in gui._visible_entries]
        assert_that(categories).is_equal_to(
            [JunkCategory.CRASH_DUMP, JunkCategory.REDISTRIBUTABLE, JunkCategory.SHADER_CACHE]
        )

    def test_sort_by_path(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_MEDIUM, ENTRY_LARGE, ENTRY_SMALL])
        gui._sort_key = "path"
        gui._apply_sort_filter()
        names = [entry.path.name for entry in gui._visible_entries]
        assert_that(names).is_equal_to(["large_dump", "medium_shader", "small_redist"])

    def test_filter_by_category(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui._category_filter = "shader_cache"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_length(1)
        assert_that(gui._visible_entries[0].category).is_equal_to(JunkCategory.SHADER_CACHE)

    def test_filter_all_shows_everything(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui._category_filter = "all"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_length(3)

    def test_search_query(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui._search_query = "shader"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_length(1)
        assert_that(gui._visible_entries[0]).is_same_as(ENTRY_MEDIUM)

    def test_search_case_insensitive(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui._search_query = "SMALL"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_length(1)

    def test_filter_and_search_combined(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui._category_filter = "redistributable"
        gui._search_query = "small"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_length(1)
        assert_that(gui._visible_entries[0]).is_same_as(ENTRY_SMALL)

    def test_no_results_after_filter(self, gui: SteamCleanerGUI):
        gui = self._with_entries(gui, [ENTRY_SMALL])
        gui._category_filter = "crash_dump"
        gui._apply_sort_filter()
        assert_that(gui._visible_entries).is_equal_to([])


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestToggleSelection:
    def test_toggle_adds_to_selected(self, gui: SteamCleanerGUI):
        path = Path("C:/Games/test")
        gui._on_toggle(path, True)
        assert_that(gui._selected).contains(path)

    def test_toggle_removes_from_selected(self, gui: SteamCleanerGUI):
        path = Path("C:/Games/test")
        gui._selected.add(path)
        gui._on_toggle(path, False)
        assert_that(gui._selected).does_not_contain(path)

    def test_toggle_idempotent_remove(self, gui: SteamCleanerGUI):
        path = Path("C:/Games/test")
        gui._on_toggle(path, False)
        assert_that(gui._selected).does_not_contain(path)


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestSetControlsLocked:
    def test_locked_disables_controls(self, gui: SteamCleanerGUI):
        gui._set_controls_locked(locked=True)
        assert_that(gui._sort_menu.disabled).is_true()
        assert_that(gui._filter_menu.disabled).is_true()
        assert_that(gui._search_field.disabled).is_true()
        assert_that(gui._results_list.disabled).is_true()
        assert_that(gui._results_list.opacity).is_equal_to(1)

    def test_unlocked_enables_controls(self, gui: SteamCleanerGUI):
        gui._set_controls_locked(locked=True)
        gui._set_controls_locked(locked=False)
        assert_that(gui._sort_menu.disabled).is_false()
        assert_that(gui._filter_menu.disabled).is_false()
        assert_that(gui._search_field.disabled).is_false()
        assert_that(gui._results_list.disabled).is_false()
        assert_that(gui._results_list.opacity).is_equal_to(1.0)

    def test_clean_button_disabled_without_selection(self, gui: SteamCleanerGUI):
        gui._set_controls_locked(locked=False)
        assert_that(gui._clean_button.disabled).is_true()

    def test_clean_button_enabled_with_selection(self, gui: SteamCleanerGUI):
        gui._selected.add(Path("C:/Games/test"))
        gui._set_controls_locked(locked=False)
        assert_that(gui._clean_button.disabled).is_false()

    def test_select_all_disabled_without_entries(self, gui: SteamCleanerGUI):
        gui._set_controls_locked(locked=False)
        assert_that(gui._select_all_button.disabled).is_true()

    def test_select_all_enabled_with_entries(self, gui: SteamCleanerGUI):
        gui._visible_entries = [ENTRY_SMALL]
        gui._set_controls_locked(locked=False)
        assert_that(gui._select_all_button.disabled).is_false()


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestOnKeyboard:
    @staticmethod
    def _make_key_event(key: str, ctrl: bool = False, meta: bool = False) -> MagicMock:
        event = MagicMock()
        event.key = key
        event.ctrl = ctrl
        event.shift = False
        event.alt = False
        event.meta = meta
        return event

    def test_escape_cancels_scan(self, gui: SteamCleanerGUI):
        gui._cancel_event = Event()
        gui._on_keyboard(self._make_key_event("Escape"))
        assert isinstance(gui._cancel_event, Event)
        assert_that(gui._cancel_event.is_set()).is_true()

    def test_escape_clears_selection(self, gui: SteamCleanerGUI):
        gui._result = ScanResult(entries=[ENTRY_SMALL])
        gui._visible_entries = [ENTRY_SMALL]
        gui._selected.add(ENTRY_SMALL.path)
        with patch.object(gui, "_refresh_list"):
            gui._on_keyboard(self._make_key_event("Escape"))
        assert_that(gui._selected).is_length(0)

    def test_f5_triggers_scan(self, gui: SteamCleanerGUI):
        with patch.object(gui, "on_scan") as mock_scan:
            gui._on_keyboard(self._make_key_event("F5"))
            mock_scan.assert_called_once_with(None)

    def test_f5_blocked_during_cleaning(self, gui: SteamCleanerGUI):
        gui._cleaning = True
        with patch.object(gui, "on_scan") as mock_scan:
            gui._on_keyboard(self._make_key_event("F5"))
            mock_scan.assert_not_called()

    def test_ctrl_a_selects_all(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "linux")
        with patch.object(gui, "_on_select_all") as mock_select:
            gui._on_keyboard(self._make_key_event("A", ctrl=True))
            mock_select.assert_called_once_with(None)

    def test_ctrl_a_on_empty_results_leaves_the_footer_blank(self, gui: SteamCleanerGUI, fake_page: MagicMock):
        with patch("sys.platform", "win32"):
            gui._on_keyboard(self._make_key_event("A", ctrl=True))

        assert_that(gui._total_label.value).is_equal_to("")
        fake_page.update.assert_not_called()

    def test_ctrl_a_blocked_during_scan(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "linux")
        gui._cancel_event = Event()
        with patch.object(gui, "_on_select_all") as mock_select:
            gui._on_keyboard(self._make_key_event("A", ctrl=True))
            mock_select.assert_not_called()

    @pytest.mark.parametrize(
        ("platform", "ctrl", "meta", "shift", "alt", "toggles"),
        [
            ("win32", True, False, False, False, True),
            ("linux", True, False, False, False, True),
            ("darwin", False, True, False, False, True),
            ("darwin", True, False, False, False, False),
            ("win32", False, False, False, False, False),
            ("win32", True, False, True, False, False),
            ("win32", True, False, False, True, False),
        ],
    )
    def test_theme_shortcut_works_with_search_focused(
        self,
        gui: SteamCleanerGUI,
        monkeypatch,
        platform: str,
        ctrl: bool,
        meta: bool,
        shift: bool,
        alt: bool,
        toggles: bool,
    ):
        monkeypatch.setattr("sys.platform", platform)
        gui._text_input_focused = True
        event = self._make_key_event("t", ctrl=ctrl, meta=meta)
        event.shift, event.alt = shift, alt
        with patch.object(gui, "on_toggle_theme") as toggle_theme:
            gui._on_keyboard(event)
        assert_that(toggle_theme.call_count).is_equal_to(int(toggles))

    def test_scan_shortcut_works_when_text_focused(self, gui: SteamCleanerGUI):
        gui._text_input_focused = True
        with patch.object(gui, "on_scan") as mock_scan:
            gui._on_keyboard(self._make_key_event("F5"))
            mock_scan.assert_called_once_with(None)

    def test_escape_not_blocked_by_text_focus(self, gui: SteamCleanerGUI):
        gui._text_input_focused = True
        gui._search_field.value = "something"
        with patch.object(gui, "_refresh_list"):
            gui._on_keyboard(self._make_key_event("Escape"))
        assert_that(gui._search_query).is_equal_to("")

    def test_escape_in_search_refreshes_list(self, gui: SteamCleanerGUI):
        gui._page = MagicMock(spec=ft.Page)
        gui._text_input_focused = True
        gui._search_field.value = "something"
        with patch.object(gui, "_refresh_list") as mock_refresh:
            gui._on_keyboard(self._make_key_event("Escape"))
        mock_refresh.assert_called_once()

    def test_delete_cleans_selection(self, gui: SteamCleanerGUI):
        gui._result = ScanResult(entries=[ENTRY_SMALL])
        gui._selected.add(ENTRY_SMALL.path)
        with patch.object(gui, "_on_clean") as mock_clean:
            gui._on_keyboard(self._make_key_event("Delete"))
            mock_clean.assert_called_once_with(None)

    def test_cmd_a_selects_all_on_macos(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "darwin")
        with patch.object(gui, "_on_select_all") as mock_select:
            gui._on_keyboard(self._make_key_event("A", meta=True))
            mock_select.assert_called_once_with(None)

    def test_ctrl_a_ignored_on_macos(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "darwin")
        with patch.object(gui, "_on_select_all") as mock_select:
            gui._on_keyboard(self._make_key_event("A", ctrl=True))
            mock_select.assert_not_called()

    def test_cmd_q_quits_on_macos(self, gui: SteamCleanerGUI, monkeypatch, fake_page: MagicMock):
        monkeypatch.setattr("sys.platform", "darwin")
        gui._on_keyboard(self._make_key_event("Q", meta=True))
        fake_page.run_task.assert_called_once()

    def test_cmd_r_triggers_scan_on_macos(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "darwin")
        with patch.object(gui, "on_scan") as mock_scan:
            gui._on_keyboard(self._make_key_event("R", meta=True))
            mock_scan.assert_called_once_with(None)

    def test_cmd_backspace_cleans_on_macos(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "darwin")
        gui._result = ScanResult(entries=[ENTRY_SMALL])
        gui._selected.add(ENTRY_SMALL.path)
        with patch.object(gui, "_on_clean") as mock_clean:
            gui._on_keyboard(self._make_key_event("Backspace", meta=True))
            mock_clean.assert_called_once_with(None)

    def test_bare_backspace_does_not_clean_on_macos(self, gui: SteamCleanerGUI, monkeypatch):
        monkeypatch.setattr("sys.platform", "darwin")
        gui._result = ScanResult(entries=[ENTRY_SMALL])
        gui._selected.add(ENTRY_SMALL.path)
        with patch.object(gui, "_on_clean") as mock_clean:
            gui._on_keyboard(self._make_key_event("Backspace"))
            mock_clean.assert_not_called()


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestRebuildFilterOptions:
    @staticmethod
    def _with_entries(gui: SteamCleanerGUI, entries: list[JunkEntry]) -> SteamCleanerGUI:
        gui._result = ScanResult(entries=list(entries))
        return gui

    def test_single_category(self, gui: SteamCleanerGUI):
        self._with_entries(gui, [ENTRY_SMALL])
        gui._rebuild_filter_options()
        keys = [option.key for option in gui._filter_menu.items]
        assert_that(keys).is_equal_to(["all", "redistributable"])

    def test_multiple_categories_sorted(self, gui: SteamCleanerGUI):
        self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui._rebuild_filter_options()
        keys = [option.key for option in gui._filter_menu.items]
        assert_that(keys).is_equal_to(["all", "crash_dump", "redistributable", "shader_cache"])

    def test_empty_entries_only_all(self, gui: SteamCleanerGUI):
        self._with_entries(gui, [])
        gui._rebuild_filter_options()
        assert_that(gui._filter_menu.items).is_length(1)
        assert_that(gui._filter_menu.items[0].key).is_equal_to("all")

    def test_resets_filter_when_category_gone(self, gui: SteamCleanerGUI):
        self._with_entries(gui, [ENTRY_SMALL])
        gui._category_filter = "shader_cache"
        gui._rebuild_filter_options()
        assert_that(gui._category_filter).is_none()
        assert_that([item.key for item in gui._filter_menu.items if item.checked]).contains_only("all")

    def test_keeps_filter_when_category_present(self, gui: SteamCleanerGUI):
        self._with_entries(gui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui._category_filter = "shader_cache"
        gui._rebuild_filter_options()
        assert_that(gui._category_filter).is_equal_to("shader_cache")


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestUpdateTotals:
    @staticmethod
    def _with_state(
        gui: SteamCleanerGUI,
        entries: list[JunkEntry],
        selected: set[Path] | None = None,
        visible: list[JunkEntry] | None = None,
    ) -> SteamCleanerGUI:
        gui._result = ScanResult(entries=list(entries))
        gui._selected = selected or set()
        gui._visible_entries = visible if visible is not None else list(entries)
        return gui

    def test_no_selection_disables_clean(self, gui: SteamCleanerGUI):
        self._with_state(gui, [ENTRY_SMALL, ENTRY_LARGE])
        gui._update_totals()
        assert_that(gui._clean_button.disabled).is_true()

    def test_with_selection_enables_clean(self, gui: SteamCleanerGUI):
        self._with_state(gui, [ENTRY_SMALL, ENTRY_LARGE], selected={ENTRY_SMALL.path})
        gui._update_totals()
        assert_that(gui._clean_button.disabled).is_false()

    def test_partial_selection_correct_sum(self, gui: SteamCleanerGUI):
        self._with_state(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE], selected={ENTRY_SMALL.path, ENTRY_MEDIUM.path})
        gui._update_totals()
        expected_selected = ENTRY_SMALL.size_bytes + ENTRY_MEDIUM.size_bytes
        assert isinstance(gui._total_label.value, str)
        assert_that(str(expected_selected) in gui._total_label.value or "5.0" in gui._total_label.value).is_true()

    def test_filter_note_when_filtered(self, gui: SteamCleanerGUI):
        self._with_state(gui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE], visible=[ENTRY_SMALL])
        gui._update_totals()
        assert isinstance(gui._total_label.value, str)
        assert_that(gui._total_label.value).contains(t("total_shown", shown=1))

    def test_empty_result_disables_select_all(self, gui: SteamCleanerGUI):
        self._with_state(gui, [ENTRY_SMALL])
        gui._update_totals()
        assert_that(gui._total_label.value).is_not_equal_to("")

        self._with_state(gui, [])
        gui._update_totals()

        assert_that(gui._select_all_button.disabled).is_true()
        assert_that(gui._total_label.value).is_equal_to("")


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestUpdateEmptyState:
    def test_visible_entries_hides_state(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._visible_entries = [ENTRY_SMALL]
        gui_with_ui._update_empty_state()
        assert_that(gui_with_ui._empty_state.visible).is_false()

    def test_filtered_out_shows_filter_icon(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._visible_entries = []
        gui_with_ui._update_empty_state()
        assert_that(gui_with_ui._empty_state.visible).is_true()
        icon_control, text_control = gui_with_ui._empty_state.controls[1:3]
        assert isinstance(icon_control, ft.Icon)
        assert isinstance(text_control, ft.Text)
        assert_that(icon_control.visible).is_true()
        assert_that(icon_control.icon).is_equal_to(ft.Icons.FILTER_LIST_OFF)
        assert_that(text_control.value).is_equal_to(t("empty_filter"))

    def test_before_first_scan_shows_the_lens_only_in_the_button(self, gui_with_ui: SteamCleanerGUI):
        icon_control, text_control = gui_with_ui._empty_state.controls[1:3]
        assert isinstance(icon_control, ft.Icon)
        assert isinstance(text_control, ft.Text)
        assert_that(icon_control.visible).is_false()
        assert_that(gui_with_ui._empty_button.icon).is_equal_to(ft.Icons.SEARCH)

        gui_with_ui._update_empty_state()

        assert_that(gui_with_ui._empty_state.visible).is_true()
        assert_that(icon_control.visible).is_false()
        assert_that(text_control.value).is_equal_to(t("empty_scan"))

    def test_clear_filters_returns_hidden_selection_to_the_list(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        gui._result.entries = [ENTRY_SMALL, ENTRY_LARGE]
        gui._selected = {ENTRY_SMALL.path}
        gui._category_filter = ENTRY_LARGE.category.value
        gui._search_query = "no matching path"
        gui._search_field.value = gui._search_query
        gui._refresh_list()
        assert_that(gui._empty_button.content).is_equal_to(t("clear_filters"))
        assert_that(gui._select_all_button.disabled).is_true()
        assert_that(gui._hidden_selection.visible).is_true()
        assert_that(gui._hidden_selection.value).is_equal_to(t("hidden_selection_one"))

        gui._clear_filters(None)

        assert_that(gui._search_field.value).is_empty()
        assert_that([item.key for item in gui._filter_menu.items if item.checked]).contains_only("all")
        assert_that(gui._selected).is_equal_to({ENTRY_SMALL.path})
        assert_that(gui._empty_state.visible).is_false()
        assert_that(gui._hidden_selection.visible).is_false()


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestDrainFoundQueue:
    def test_empty_queue_no_change(self, gui_with_ui: SteamCleanerGUI):
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        initial_count = len(gui_with_ui._result.entries)
        gui_with_ui._drain_found_queue(found_queue)
        assert_that(gui_with_ui._result.entries).is_length(initial_count)

    def test_single_entry_drained(self, gui_with_ui: SteamCleanerGUI):
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        found_queue.put(ENTRY_SMALL)
        gui_with_ui._drain_found_queue(found_queue)
        assert_that(gui_with_ui._result.entries).is_length(1)
        assert_that(gui_with_ui._result.entries[0]).is_same_as(ENTRY_SMALL)

    def test_multiple_entries_drained(self, gui_with_ui: SteamCleanerGUI):
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        for entry in [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE]:
            found_queue.put(entry)
        gui_with_ui._drain_found_queue(found_queue)
        assert_that(gui_with_ui._result.entries).is_length(3)
        assert_that(gui_with_ui._results_list.controls).is_length(3)

    def test_waits_until_scan_finishes_to_reset_filters(self, gui_with_ui: SteamCleanerGUI):
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        gui_with_ui._category_filter = "shader_cache"
        found_queue.put(ENTRY_SMALL)
        gui_with_ui._drain_found_queue(found_queue)
        keys = [option.key for option in gui_with_ui._filter_menu.items]
        assert_that(keys).is_equal_to(["all"])
        assert_that(gui_with_ui._category_filter).is_equal_to("shader_cache")
        found_queue.put(ENTRY_MEDIUM)
        gui_with_ui._drain_found_queue(found_queue)
        gui_with_ui._rebuild_filter_options()
        assert_that([option.key for option in gui_with_ui._filter_menu.items]).contains("shader_cache")

    def test_updates_progress_label(self, gui_with_ui: SteamCleanerGUI):
        found_queue: queue.Queue[JunkEntry] = queue.Queue()
        found_queue.put(ENTRY_SMALL)
        gui_with_ui._drain_found_queue(found_queue)
        assert_that(gui_with_ui._total_label.value).is_not_equal_to("")
