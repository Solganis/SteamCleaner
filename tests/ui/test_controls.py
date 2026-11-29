from dataclasses import replace
from pathlib import Path
from queue import Queue
from typing import TYPE_CHECKING

import flet as ft
from assertpy import assert_that

from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.ui.gui.app import _row_checkbox
from steamcleaner.ui.gui.i18n import t

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from steamcleaner.ui.gui.app import SteamCleanerGUI


def _make_entry(
    name: str,
    category: JunkCategory = JunkCategory.REDISTRIBUTABLE,
    size: int = 1024,
) -> JunkEntry:
    return JunkEntry(
        path=Path(f"C:/Games/{name}"),
        category=category,
        size_bytes=size,
        client_name="Steam",
    )


ENTRY_SMALL = _make_entry("small_redist", JunkCategory.REDISTRIBUTABLE, 100)
ENTRY_MEDIUM = _make_entry("medium_shader", JunkCategory.SHADER_CACHE, 5000)
ENTRY_LARGE = _make_entry("large_dump", JunkCategory.CRASH_DUMP, 90000)
ENTRY_LEFTOVER = _make_entry("Old Game", JunkCategory.LEFTOVER, 700000)


# test deliberately accesses a protected member
# noinspection PyProtectedMember
def _populate_list(gui: SteamCleanerGUI, entries: list[JunkEntry]):
    gui._result = ScanResult(entries=list(entries))
    gui._visible_entries = list(entries)
    gui._results_list.controls.clear()
    for index, entry in enumerate(entries):
        gui._results_list.controls.append(gui._make_row(entry, index))


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestOnSelectAll:
    def test_select_all_adds_paths(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        gui_with_ui._on_select_all(None)
        assert_that(gui_with_ui._selected).contains(ENTRY_SMALL.path)
        assert_that(gui_with_ui._selected).contains(ENTRY_MEDIUM.path)
        assert_that(gui_with_ui._selected).contains(ENTRY_LARGE.path)

    def test_deselect_all_removes_paths(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui_with_ui._selected = {ENTRY_SMALL.path, ENTRY_MEDIUM.path}
        gui_with_ui._on_select_all(None)
        assert_that(gui_with_ui._selected).does_not_contain(ENTRY_SMALL.path)
        assert_that(gui_with_ui._selected).does_not_contain(ENTRY_MEDIUM.path)

    def test_checkboxes_toggled_on(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui_with_ui._on_select_all(None)
        for container in gui_with_ui._results_list.controls:
            checkbox = _row_checkbox(container)
            assert_that(checkbox.value).is_true()

    def test_checkboxes_toggled_off(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui_with_ui._selected = {ENTRY_SMALL.path, ENTRY_MEDIUM.path}
        gui_with_ui._on_select_all(None)
        for container in gui_with_ui._results_list.controls:
            checkbox = _row_checkbox(container)
            assert_that(checkbox.value).is_false()

    def test_select_all_picks_a_leftover_like_any_other_row(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_LEFTOVER, ENTRY_LARGE])

        gui_with_ui._on_select_all(None)

        assert_that(gui_with_ui._selected).is_equal_to({ENTRY_SMALL.path, ENTRY_LEFTOVER.path, ENTRY_LARGE.path})
        checked = [_row_checkbox(container).value for container in gui_with_ui._results_list.controls]
        assert_that(checked).is_equal_to([True, True, True])

    def test_leftover_row_shows_its_own_category_label(self, gui_with_ui: SteamCleanerGUI):
        row = gui_with_ui._make_row(ENTRY_LEFTOVER, 0).content
        assert isinstance(row, ft.Row)
        badge = row.controls[2]
        assert isinstance(badge, ft.Container)
        label = badge.content
        assert isinstance(label, ft.Text)

        assert_that(label.value).is_equal_to("leftover")
        assert_that(badge.bgcolor).is_equal_to(ft.Colors.BROWN_700)

    def test_button_text_toggles(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        gui_with_ui._on_select_all(None)
        assert_that(gui_with_ui._select_all_button.content).is_equal_to(t("deselect_all"))
        gui_with_ui._on_select_all(None)
        assert_that(gui_with_ui._select_all_button.content).is_equal_to(t("select_all"))


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestOnRowClick:
    def test_click_selects_row(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        gui_with_ui._on_row_click(ENTRY_SMALL.path)
        assert_that(gui_with_ui._selected).contains(ENTRY_SMALL.path)
        checkbox = _row_checkbox(gui_with_ui._results_list.controls[0])
        assert_that(checkbox.value).is_true()

    def test_click_deselects_row(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        gui_with_ui._selected.add(ENTRY_SMALL.path)
        gui_with_ui._on_row_click(ENTRY_SMALL.path)
        assert_that(gui_with_ui._selected).does_not_contain(ENTRY_SMALL.path)
        checkbox = _row_checkbox(gui_with_ui._results_list.controls[0])
        assert_that(checkbox.value).is_false()

    def test_click_updates_background(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        container = gui_with_ui._results_list.controls[0]
        assert isinstance(container, ft.Container)
        gui_with_ui._on_row_click(ENTRY_SMALL.path)
        assert_that(container.bgcolor).is_equal_to(ft.Colors.with_opacity(0.08, ft.Colors.PRIMARY))
        gui_with_ui._on_row_click(ENTRY_SMALL.path)
        assert_that(container.bgcolor).is_equal_to(ft.Colors.with_opacity(0.03, ft.Colors.ON_SURFACE))

    def test_click_only_affects_target(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        checkbox_0 = _row_checkbox(gui_with_ui._results_list.controls[0])
        checkbox_2 = _row_checkbox(gui_with_ui._results_list.controls[2])
        initial_0 = checkbox_0.value
        initial_2 = checkbox_2.value
        gui_with_ui._on_row_click(ENTRY_MEDIUM.path)
        assert_that(checkbox_0.value).is_equal_to(initial_0)
        assert_that(checkbox_2.value).is_equal_to(initial_2)

    def test_click_updates_totals(self, gui_with_ui: SteamCleanerGUI):
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        assert_that(gui_with_ui._clean_button.disabled).is_true()
        gui_with_ui._on_row_click(ENTRY_SMALL.path)
        assert_that(gui_with_ui._clean_button.disabled).is_false()


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestToolbar:
    def test_inputs_are_filled_blocks_as_tall_as_the_buttons(self, gui_with_ui: SteamCleanerGUI):
        inputs = (gui_with_ui._sort_dropdown, gui_with_ui._filter_dropdown, gui_with_ui._search_field)
        buttons = (gui_with_ui._scan_button, gui_with_ui._select_all_button, gui_with_ui._clean_button)

        assert_that({(control.filled, control.height) for control in inputs}).is_equal_to({(True, 44)})
        assert_that({button.height for button in buttons}).is_equal_to({44})

    def test_inputs_keep_their_borderless_look_while_a_scan_locks_them(self, gui_with_ui: SteamCleanerGUI):
        inputs = (gui_with_ui._sort_dropdown, gui_with_ui._filter_dropdown, gui_with_ui._search_field)
        borderless = ft.OutlineInputBorder(side=ft.BorderSide(width=0, style=ft.BorderStyle.NONE), border_radius=8)

        gui_with_ui._set_controls_locked(locked=True)

        for control in inputs:
            assert isinstance(control.border, dict)
            assert_that(control.disabled).is_true()
            assert_that(control.border[ft.ControlState.DISABLED]).is_equal_to(borderless)
            assert_that(control.border[ft.ControlState.DEFAULT]).is_equal_to(borderless)

    def test_dropdowns_are_named_by_a_tooltip_instead_of_a_label(self, gui_with_ui: SteamCleanerGUI):
        dropdowns = (gui_with_ui._sort_dropdown, gui_with_ui._filter_dropdown)

        assert_that([(dropdown.tooltip, dropdown.label) for dropdown in dropdowns]).is_equal_to(
            [("Sort by", None), ("Filter", None)]
        )

    def test_dropdowns_sit_in_blocks_that_clip_them_to_the_toolbar_height(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        toolbar_row = fake_page.add.call_args.args[2].content
        blocks = [control for control in toolbar_row.controls if isinstance(control, ft.Container)]

        assert_that([(block.content, block.height, block.clip_behavior) for block in blocks]).is_equal_to(
            [
                (gui_with_ui._sort_dropdown, 44, ft.ClipBehavior.ANTI_ALIAS),
                (gui_with_ui._filter_dropdown, 44, ft.ClipBehavior.ANTI_ALIAS),
            ]
        )
        assert_that([block.content.offset for block in blocks]).is_equal_to([ft.Offset(0, -2 / 44)] * 2)


def test_about_dialog_centers_the_github_link(gui: SteamCleanerGUI, fake_page: MagicMock):
    gui._on_about_click(None)

    content = fake_page.show_dialog.call_args.args[0].content
    rows = [control for control in content.controls if isinstance(control, ft.Row)]
    assert_that(rows).is_length(1)
    github_row = rows[0]
    assert_that(github_row.alignment).is_equal_to(ft.MainAxisAlignment.CENTER)
    assert_that(github_row.controls).is_length(1)
    github_button = github_row.controls[0]
    assert isinstance(github_button, ft.TextButton)
    assert_that(github_button.content).is_equal_to("GitHub")
    assert_that(github_button.url).is_equal_to("https://github.com/Solganis/SteamCleaner")


def test_scan_batches_keep_existing_row_controls(gui_with_ui: SteamCleanerGUI):
    found: Queue[JunkEntry] = Queue()
    found.put(ENTRY_SMALL)
    gui_with_ui._drain_found_queue(found)
    old_row = gui_with_ui._results_list.controls[0]

    found.put(ENTRY_LARGE)
    found.put(replace(ENTRY_LARGE, client_name="Another source"))
    gui_with_ui._drain_found_queue(found)

    assert_that(gui_with_ui._results_list.controls).is_length(2)
    assert_that(gui_with_ui._results_list.controls[-1] is old_row).is_true()
