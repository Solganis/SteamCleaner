from dataclasses import replace
from pathlib import Path
from queue import Queue
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import flet as ft
import pytest
from assertpy import assert_that
from helpers import run_bounded

from steamcleaner.models.junk import GameIdentity, JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.ui.gui.app import _row_checkbox, _toolbar_caption
from steamcleaner.ui.gui.i18n import t, t_category
from steamcleaner.utils.config import get_value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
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
    gui._refresh_list()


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
        backgrounds = []
        for container in gui_with_ui._results_list.controls:
            assert isinstance(container, ft.Container)
            backgrounds.append(container.bgcolor)
        assert_that(backgrounds).is_equal_to(
            [ft.Colors.SURFACE_CONTAINER_HIGH, ft.Colors.SURFACE_CONTAINER, ft.Colors.SURFACE_CONTAINER_HIGH]
        )

    def test_selected_shades_follow_the_display_order_within_each_group(self, gui_with_ui: SteamCleanerGUI):
        library = Path("C:/Example")
        first_game = GameIdentity(name="First", root=library / "First", library=library)
        second_game = GameIdentity(name="Second", root=library / "Second", library=library)
        _populate_list(
            gui_with_ui,
            [
                replace(ENTRY_LARGE, game=first_game),
                replace(ENTRY_MEDIUM, game=second_game),
                replace(ENTRY_SMALL, game=first_game),
            ],
        )

        gui_with_ui._on_select_all(None)

        first_group, second_group = gui_with_ui._results_list.controls
        assert isinstance(first_group, ft.ExpansionTile) and isinstance(second_group, ft.ExpansionTile)
        stripe = ft.Colors.with_opacity(0.03, ft.Colors.ON_SURFACE)
        assert_that([first_group.collapsed_bgcolor, second_group.collapsed_bgcolor]).is_equal_to([stripe, None])
        assert first_group.controls is not None
        backgrounds = []
        for row in first_group.controls:
            assert isinstance(row, ft.Container)
            backgrounds.append(row.bgcolor)
        assert_that(backgrounds).is_equal_to([ft.Colors.SURFACE_CONTAINER_HIGH, ft.Colors.SURFACE_CONTAINER])

        gui_with_ui._on_sort_changed("size_asc")

        sorted_first = gui_with_ui._results_list.controls[0]
        assert isinstance(sorted_first, ft.ExpansionTile)
        assert_that(sorted_first.collapsed_bgcolor).is_equal_to(stripe)
        assert_that(sorted_first.controls).is_equal_to([gui_with_ui._visible_rows[ENTRY_MEDIUM.path][1]])

    def test_collapsed_group_shows_categories_and_refits_without_rebuilding(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        gui = gui_with_ui
        library = Path("C:/Games")
        root = library / "Example Game"
        game = GameIdentity(name=root.name, root=root, library=library)
        entries = [
            replace(ENTRY_SMALL, path=root / category.value, category=category, game=game) for category in JunkCategory
        ]
        entries.append(replace(entries[0], path=root / "another-file"))
        _populate_list(gui, entries)

        (group,) = gui._results_list.controls
        assert isinstance(group, ft.ExpansionTile) and isinstance(group.title, ft.Row)
        badges = group.title.controls[1]
        assert isinstance(badges, ft.Row)

        def badge_labels() -> list[str]:
            labels = []
            for badge in badges.controls:
                assert isinstance(badge, ft.Container) and isinstance(badge.content, ft.Text)
                assert badge.content.value is not None
                labels.append(badge.content.value)
            return labels

        expected = [t_category(category.value) for category in JunkCategory]
        narrow = badge_labels()
        assert_that(narrow[0]).is_equal_to(t_category(JunkCategory.LEFTOVER.value))
        more = badges.controls[-1]
        assert isinstance(more, ft.Container) and isinstance(more.tooltip, str)
        hidden = more.tooltip.splitlines()
        assert_that(narrow[-1]).is_equal_to(f"+{len(hidden)}")
        assert_that(narrow[:-1] + hidden).contains_only(*expected)

        toolbar = ft.Container()
        with patch.object(ft.context, "disable_auto_update"):
            fake_page.update.reset_mock()
            gui._on_toolbar_size_change(
                ft.LayoutSizeChangeEvent(control=toolbar, name="size_change", width=1600, height=52)
            )
        fake_page.update.assert_called_once_with(toolbar, badges)

        assert_that(gui._results_list.controls[0]).is_same_as(group)
        assert_that(badge_labels()).contains_only(*expected)
        assert_that(len(badge_labels())).is_equal_to(len(expected))

        expand = cast("Callable[[ft.Event[ft.ExpansionTile]], None]", group.on_change)
        group.expanded = True
        expand(ft.Event(control=group, name="change"))
        assert_that(badges.visible).is_false()

        group.expanded = False
        expand(ft.Event(control=group, name="change"))
        assert_that(badges.visible).is_true()

    @pytest.mark.parametrize(
        ("library_path", "caption"),
        [("C:/Program Files (x86)/Steam", "Steam"), ("D:/Games/Steam Library 2", "Steam · Steam Library 2")],
    )
    def test_group_shows_a_short_library_caption(self, gui_with_ui: SteamCleanerGUI, library_path: str, caption: str):
        library = Path(library_path)
        root = library / "steamapps" / "common" / "Example Game"
        game = GameIdentity(name=root.name, root=root, library=library)
        _populate_list(gui_with_ui, [replace(ENTRY_SMALL, path=root / "test.log", game=game)])

        (group,) = gui_with_ui._results_list.controls
        assert isinstance(group, ft.ExpansionTile)
        assert isinstance(group.title, ft.Row)
        title = group.title.controls[0]
        assert isinstance(title, ft.Column)
        subtitle = title.controls[1]
        assert isinstance(subtitle, ft.Text)
        assert_that(subtitle.value).is_equal_to(caption)
        assert_that(subtitle.tooltip).is_equal_to(str(library))

    def test_group_and_file_badges_follow_the_current_theme(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        gui._page.theme_mode = ft.ThemeMode.LIGHT
        root = ENTRY_MEDIUM.path.parent
        game = GameIdentity(name="Example game", root=root, library=root.parent)
        _populate_list(gui, [replace(ENTRY_MEDIUM, game=game)])

        (group,) = gui._results_list.controls
        assert isinstance(group, ft.ExpansionTile) and isinstance(group.title, ft.Row) and group.controls is not None
        categories = group.title.controls[1]
        assert isinstance(categories, ft.Row)
        (group_badge,) = categories.controls
        (file_row,) = group.controls
        assert isinstance(file_row, ft.Container) and isinstance(file_row.content, ft.Row)
        slot = file_row.content.controls[2]
        assert isinstance(slot, ft.Container)
        file_badge = slot.content
        assert isinstance(group_badge, ft.Container) and isinstance(file_badge, ft.Container)

        light = ft.Colors.with_opacity(0.32, ft.Colors.PURPLE_700)
        dark = ft.Colors.with_opacity(0.36, ft.Colors.PURPLE_300)
        assert_that((group_badge.bgcolor, file_badge.bgcolor)).is_equal_to((light, light))

        gui.on_toggle_theme(None)

        assert_that(gui._results_list.controls[0]).is_same_as(group)
        assert_that((group_badge.bgcolor, file_badge.bgcolor)).is_equal_to((dark, dark))

        gui.on_toggle_theme(None)

        assert_that((group_badge.bgcolor, file_badge.bgcolor)).is_equal_to((light, light))

    def test_leftover_row_shows_its_own_category_label(self, gui_with_ui: SteamCleanerGUI):
        row = gui_with_ui._make_row(ENTRY_LEFTOVER, 0).content
        assert isinstance(row, ft.Row)
        slot = row.controls[2]
        assert isinstance(slot, ft.Container)
        badge = slot.content
        assert isinstance(badge, ft.Container)
        label = badge.content
        assert isinstance(label, ft.Text)

        assert_that(label.value).is_equal_to("leftover")
        assert_that(label.color).is_equal_to(ft.Colors.ON_SURFACE)
        assert_that(badge.bgcolor).is_equal_to(ft.Colors.with_opacity(0.50, ft.Colors.BROWN_300))
        assert_that(badge.width).is_none()
        assert_that(slot.bgcolor).is_none()

    def test_button_text_toggles(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._layout_toolbar(1100)
        _populate_list(gui_with_ui, [ENTRY_SMALL])
        caption = gui_with_ui._select_all_button.content
        assert isinstance(caption, ft.Text)
        gui_with_ui._on_select_all(None)
        assert_that(caption.value).is_equal_to(t("deselect_all"))
        gui_with_ui._on_select_all(None)
        assert_that(caption.value).is_equal_to(t("select_all"))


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
        assert_that(container.bgcolor).is_equal_to(ft.Colors.SURFACE_CONTAINER_HIGH)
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

    def test_game_volume_uses_the_center_of_the_two_line_header(self, gui_with_ui: SteamCleanerGUI):
        root = ENTRY_SMALL.path.parent
        game = GameIdentity(name="Example game", root=root, library=root.parent)
        _populate_list(gui_with_ui, [replace(ENTRY_SMALL, game=game)])

        (group,) = gui_with_ui._results_list.controls
        assert isinstance(group, ft.ExpansionTile)
        assert isinstance(group.title, ft.Row)
        details, badges, volume = group.title.controls
        assert isinstance(badges, ft.Row)
        assert isinstance(details, ft.Column)
        assert isinstance(volume, ft.Text)
        assert_that(group.title.vertical_alignment).is_equal_to(ft.CrossAxisAlignment.CENTER)
        assert_that(group.subtitle).is_none()
        assert_that(details.controls).is_length(2)
        assert_that(volume.value).is_equal_to("100 B")


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestToolbar:
    def test_inputs_use_the_full_height_and_share_label_style(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        menus = (gui._sort_menu, gui._filter_menu)
        buttons = (gui._scan_button, gui._select_all_button, gui._clean_button)
        search = gui._search_field

        assert_that((search.filled, search.height)).is_equal_to((False, 40))
        assert_that(search.prefix_icon).is_equal_to(ft.Icons.RADAR)
        assert_that((search.dense, search.text_vertical_align)).is_equal_to((True, ft.VerticalAlignment.CENTER))
        assert_that(search.content_padding).is_equal_to(ft.Padding.symmetric(horizontal=10))
        assert_that(search.prefix_icon_size_constraints).is_equal_to(ft.BoxConstraints(min_width=44))
        assert_that({button.height for button in buttons}).is_equal_to({40})
        label_style = ft.TextStyle(size=15, weight=ft.FontWeight.W_400, letter_spacing=0)
        popup_label_style = label_style.copy(color=ft.Colors.ON_SURFACE)
        assert_that(search.text_style).is_equal_to(label_style)
        assert_that(search.hint_style).is_equal_to(label_style.copy(color=ft.Colors.ON_SURFACE_VARIANT))
        for menu in menus:
            assert_that(menu.height).is_equal_to(40)
            assert_that(menu.bgcolor).is_equal_to(ft.Colors.SURFACE_CONTAINER)
            assert isinstance(menu.content, ft.Container) and isinstance(menu.content.content, ft.Row)
            assert_that(menu.content.padding).is_equal_to(ft.Padding.only(left=10, right=4))
            caption_slot = menu.content.content.controls[0]
            assert isinstance(caption_slot, ft.Container)
            assert_that(caption_slot.padding).is_none()
            assert_that(_toolbar_caption(menu).style).is_equal_to(label_style)
            assert_that(all(item.label_text_style == popup_label_style for item in menu.items)).is_true()
        for button in buttons:
            assert button.style is not None
            assert_that(button.style.text_style).is_equal_to(label_style)

    def test_inputs_cannot_change_while_a_scan_locks_them(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        search = gui._search_field
        borderless = ft.OutlineInputBorder(side=ft.BorderSide(width=0, style=ft.BorderStyle.NONE), border_radius=8)

        gui._set_controls_locked(locked=True)

        assert_that([gui._sort_menu.disabled, gui._filter_menu.disabled, search.disabled]).contains_only(True)
        assert isinstance(search.border, dict)
        assert_that(search.border[ft.ControlState.DISABLED]).is_equal_to(borderless)
        assert_that(search.border[ft.ControlState.DEFAULT]).is_equal_to(borderless)

    def test_menus_keep_the_full_choice_in_the_tooltip(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        assert_that(gui._sort_menu.tooltip).is_equal_to(t("size_largest"))
        assert_that(gui._filter_menu.tooltip).is_equal_to(t("all_categories"))
        assert_that(_toolbar_caption(gui._sort_menu).value).is_equal_to(t("size_largest_short"))
        assert_that(_toolbar_caption(gui._filter_menu).value).is_equal_to(t("all_categories_short"))

    def test_menu_actions_change_sort_and_category(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        _populate_list(gui, [ENTRY_SMALL, ENTRY_MEDIUM])
        gui._rebuild_filter_options()
        sort = next(item for item in gui._sort_menu.items if item.key == "size_asc")
        category = next(item for item in gui._filter_menu.items if item.key == ENTRY_MEDIUM.category.value)
        assert sort.on_click is not None and category.on_click is not None
        select_sort = cast("Callable[[ft.Event[ft.PopupMenuItem]], None]", sort.on_click)
        select_sort(ft.Event(control=sort, name="click"))
        assert_that(gui._visible_entries).is_equal_to([ENTRY_SMALL, ENTRY_MEDIUM])
        select_category = cast("Callable[[ft.Event[ft.PopupMenuItem]], None]", category.on_click)
        select_category(ft.Event(control=category, name="click"))
        assert_that(gui._visible_entries).is_equal_to([ENTRY_MEDIUM])
        assert_that([item.key for item in gui._filter_menu.items if item.checked]).contains_only(
            ENTRY_MEDIUM.category.value
        )

    def test_inputs_share_a_surface_size_and_scan_gets_more_width(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        toolbar = fake_page.add.call_args.args[2].content
        scan, fields, selection = toolbar.controls
        assert_that(scan).is_same_as(gui_with_ui._scan_button)
        assert_that(selection.controls).is_equal_to([gui_with_ui._select_all_button, gui_with_ui._clean_button])
        assert_that((toolbar.spacing, fields.spacing, selection.spacing)).is_equal_to((16, 8, 8))
        blocks = fields.controls

        assert_that([block.content for block in blocks]).is_equal_to(
            [
                gui_with_ui._sort_menu,
                gui_with_ui._filter_menu,
                gui_with_ui._search_field,
            ]
        )
        assert_that({(block.expand, block.height, block.bgcolor, block.clip_behavior) for block in blocks}).is_equal_to(
            {(8, 40, ft.Colors.SURFACE_CONTAINER_HIGHEST, ft.ClipBehavior.ANTI_ALIAS)}
        )
        assert_that(gui_with_ui._scan_button.expand).is_equal_to(9)
        assert_that([gui_with_ui._sort_menu.offset, gui_with_ui._filter_menu.offset]).is_equal_to([None, None])
        for block in blocks[:2]:
            menu = block.content
            assert isinstance(menu, ft.PopupMenuButton)
            assert isinstance(menu.content, ft.Container)
            assert isinstance(menu.content.content, ft.Row)
            assert_that(menu.content.content.vertical_alignment).is_equal_to(ft.CrossAxisAlignment.CENTER)
            assert_that(menu.menu_position).is_equal_to(ft.PopupMenuPosition.UNDER)

    def test_actions_use_their_accents_when_available(self, gui_with_ui: SteamCleanerGUI):
        gui = gui_with_ui
        scan = gui._scan_button.style
        empty = gui._empty_button.style
        select = gui._select_all_button.style
        clean = gui._clean_button.style
        assert scan is not None and empty is not None and select is not None and clean is not None
        assert isinstance(scan.bgcolor, dict) and isinstance(empty.bgcolor, dict)
        assert isinstance(select.bgcolor, dict) and isinstance(clean.bgcolor, dict)
        assert_that((gui._empty_button.width, gui._empty_button.height)).is_equal_to((200, 48))
        assert_that(empty.bgcolor[ft.ControlState.DEFAULT]).is_equal_to(ft.Colors.PRIMARY)
        assert_that(scan.bgcolor).is_equal_to(empty.bgcolor)
        assert_that(scan.color).is_equal_to(empty.color)
        assert_that(select.bgcolor[ft.ControlState.DEFAULT]).is_equal_to(ft.Colors.SURFACE_CONTAINER_HIGHEST)
        assert_that({style.elevation for style in (scan, empty, select, clean)}).is_equal_to({0})
        assert_that({style.shadow_color for style in (scan, empty, select, clean)}).is_equal_to({ft.Colors.TRANSPARENT})
        assert_that(gui._select_all_button.disabled).is_true()
        assert_that(gui._clean_button.disabled).is_true()
        assert_that(select.bgcolor[ft.ControlState.DISABLED]).is_equal_to(ft.Colors.SURFACE_CONTAINER_HIGH)
        assert_that(clean.bgcolor[ft.ControlState.DISABLED]).is_equal_to(ft.Colors.SURFACE_CONTAINER_HIGH)

        _populate_list(gui, [ENTRY_SMALL])
        gui._on_select_all(None)
        assert_that(gui._clean_button.disabled).is_false()
        assert_that(clean.bgcolor[ft.ControlState.DEFAULT]).is_equal_to(ft.Colors.RED_700)
        assert isinstance(clean.side, dict)
        assert_that(clean.side[ft.ControlState.FOCUSED].width).is_equal_to(2)

    def test_resize_keeps_one_row_and_preserves_input_and_selection_state(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        gui = gui_with_ui
        toolbar = fake_page.add.call_args.args[2].content
        controls = list(toolbar.controls)
        gui._layout_toolbar(1100)
        _populate_list(gui, [ENTRY_SMALL])
        gui._on_select_all(None)
        gui._search_field.value = "save"
        gui._on_filter_changed(ENTRY_SMALL.category.value)

        assert_that(gui._layout_toolbar(784)).is_true()
        assert_that(toolbar.controls).is_equal_to(controls)
        button = gui._select_all_button
        caption = button.content
        assert isinstance(caption, ft.Text)
        assert_that(button.width).is_equal_to(116)
        assert_that(button.tooltip).is_equal_to(t("deselect_all"))
        assert_that(caption.value).is_equal_to(t("deselect_all_short"))
        assert_that(caption.max_lines).is_equal_to(1)
        assert_that(gui._scan_button.icon).is_equal_to(ft.Icons.SEARCH)
        assert_that(gui._clean_button.icon).is_equal_to(ft.Icons.DELETE_SWEEP)
        clean_label = gui._clean_button.content
        assert isinstance(clean_label, ft.Text)
        assert_that(clean_label.value).is_equal_to(t("clean_selected_short"))
        assert_that(_toolbar_caption(gui._sort_menu).value).is_equal_to(t("size_largest_short"))
        all_categories = gui._filter_menu.items[0]
        assert_that(all_categories.content).is_equal_to(t("all_categories"))
        assert_that(gui._layout_toolbar(800)).is_false()
        assert_that(gui._selected).is_equal_to({ENTRY_SMALL.path})
        assert_that(gui._search_field.value).is_equal_to("save")
        assert_that([item.key for item in gui._filter_menu.items if item.checked]).contains_only(
            ENTRY_SMALL.category.value
        )

        assert_that(button.on_click).is_equal_to(gui._on_select_all)
        gui._on_select_all(ft.Event(control=button, name="click"))
        assert_that(gui._selected).is_empty()
        assert_that(caption.value).is_equal_to(t("select_all_short"))
        assert_that(button.tooltip).is_equal_to(t("select_all"))
        assert_that(gui._layout_toolbar(1100)).is_true()
        assert_that(toolbar.controls).is_equal_to(controls)
        assert_that(caption.value).is_equal_to(t("select_all"))
        assert_that(clean_label.value).is_equal_to(t("clean_selected"))
        assert_that(_toolbar_caption(gui._sort_menu).value).is_equal_to(t("size_largest"))
        assert_that(gui._search_field.value).is_equal_to("save")

    def test_measured_captions_shorten_only_in_slots_that_need_it(self, gui_with_ui, fake_page):
        gui = gui_with_ui
        gui._preview_enabled = True
        _populate_list(gui, [ENTRY_SMALL])
        gui._on_select_all(None)
        gui._layout_toolbar(1000)
        (probe,) = fake_page.overlay
        assert isinstance(probe.content, ft.Row)
        measured = {"Size (largest)": 84.0, "Deselect All": 77.1, "Cleanup preview": 109.7}

        async def publish_measurements() -> None:
            for caption in probe.content.controls:
                assert isinstance(caption, ft.Text) and caption.value is not None
                measure = cast(
                    "Callable[[ft.LayoutSizeChangeEvent[ft.LayoutControl]], Awaitable[None]]", caption.on_size_change
                )
                await measure(
                    ft.LayoutSizeChangeEvent(
                        control=caption,
                        name="size_change",
                        width=measured.get(caption.value, len(caption.value) * 6),
                        height=20,
                    )
                )

        fake_page.update.reset_mock()
        with patch.object(ft.context, "disable_auto_update"):
            run_bounded(publish_measurements())
        fake_page.update.assert_called_once()
        assert_that(fake_page.overlay).is_empty()
        select, clean = gui._select_all_button.content, gui._clean_button.content
        assert isinstance(select, ft.Text) and isinstance(clean, ft.Text)
        sort = _toolbar_caption(gui._sort_menu)
        assert_that((sort.value, select.value, clean.value)).is_equal_to(
            ("Size (largest)", "Deselect All", "Cleanup preview")
        )
        assert_that(gui._layout_toolbar(1001)).is_false()

        gui._layout_toolbar(784)

        assert_that((sort.value, select.value, clean.value)).is_equal_to(("Size ↓", "Deselect All", "Preview"))


def test_permanent_cleanup_uses_a_short_one_line_toolbar_label(gui_with_ui: SteamCleanerGUI):
    gui = gui_with_ui
    gui._use_trash = False
    gui._selected = {ENTRY_SMALL.path}
    gui._update_clean_label()
    label = gui._clean_button.content
    assert isinstance(label, ft.Text)

    gui._layout_toolbar(1100)
    assert_that(label.value).is_equal_to(t("delete_permanently_toolbar"))
    assert_that(gui._clean_button.tooltip).is_equal_to(t("delete_permanently"))

    gui._layout_toolbar(784)
    assert_that(label.value).is_equal_to("Delete")
    assert_that(label.max_lines).is_equal_to(1)
    assert_that(label.overflow).is_equal_to(ft.TextOverflow.ELLIPSIS)


def test_settings_use_matching_fields_and_toggle_rows(gui: SteamCleanerGUI, fake_page: MagicMock):
    gui._on_settings_click(None)

    dialog = fake_page.show_dialog.call_args.args[0]
    assert isinstance(dialog.content, ft.Column)
    mode, _, preview, _, language, logging, _ = dialog.content.controls
    assert isinstance(mode, ft.Dropdown)
    assert isinstance(language, ft.Dropdown)
    assert_that((mode.width, mode.border, mode.text_size)).is_equal_to(
        (language.width, language.border, language.text_size)
    )
    assert isinstance(preview, ft.ListTile)
    assert isinstance(logging, ft.ListTile)
    assert isinstance(preview.trailing, ft.Switch)
    assert isinstance(logging.trailing, ft.Switch)
    assert_that(preview.content_padding).is_equal_to(logging.content_padding)
    assert isinstance(preview.subtitle, ft.Text) and isinstance(logging.subtitle, ft.Text)
    assert_that((preview.subtitle.max_lines, logging.subtitle.max_lines)).is_equal_to((1, 1))


def test_settings_only_select_permanent_deletion_by_its_explicit_value(gui_with_ui: SteamCleanerGUI):
    gui_with_ui._on_settings_click(None)
    dialog = gui_with_ui._dialog
    assert dialog is not None and isinstance(dialog.content, ft.Column)
    mode, hint, *_ = dialog.content.controls
    assert isinstance(mode, ft.Dropdown) and isinstance(hint, ft.Text)
    select = cast("Callable[[ft.Event[ft.Dropdown]], None]", mode.on_select)

    mode.value = "permanent"
    select(ft.Event(control=mode, name="select"))

    assert_that(get_value("clean", "use_trash")).is_equal_to("false")
    assert_that(hint.value).is_equal_to(t("delete_mode_hint_permanent"))

    mode.value = "unknown"
    select(ft.Event(control=mode, name="select"))

    assert_that(mode.value).is_equal_to("trash")
    assert_that(get_value("clean", "use_trash")).is_equal_to("true")
    assert_that(hint.value).is_equal_to(t("delete_mode_hint_trash"))


def test_results_have_a_clipped_material_surface_and_a_compact_footer(
    gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
):
    results, _, footer = fake_page.add.call_args.args[4:7]
    assert isinstance(results, ft.Card)
    list_surface = results.content
    assert isinstance(list_surface, ft.Container) and isinstance(list_surface.content, ft.Stack)
    assert_that(list_surface.content.controls).contains(gui_with_ui._results_list)
    assert list_surface.theme is not None and list_surface.theme.list_tile_theme is not None
    assert_that(list_surface.theme.list_tile_theme.min_vertical_padding).is_equal_to(2)
    assert_that(results.clip_behavior).is_equal_to(ft.ClipBehavior.HARD_EDGE)
    assert_that((results.margin, results.elevation)).is_equal_to((0, 0))
    assert isinstance(footer, ft.Container) and isinstance(footer.content, ft.Row)
    assert_that(footer.content.controls).contains(gui_with_ui._scope_button)
    assert_that(gui_with_ui._scope_button.height).is_equal_to(28)
    assert_that(footer.bgcolor).is_equal_to(ft.Colors.SURFACE_CONTAINER_LOW)
    assert_that(footer.padding).is_equal_to(ft.Padding.symmetric(horizontal=16))


def test_titlebar_and_about_share_the_same_brand_mark(gui_with_ui: SteamCleanerGUI, fake_page: MagicMock):
    titlebar = fake_page.add.call_args.args[0]
    assert isinstance(titlebar, ft.WindowDragArea)
    assert isinstance(titlebar.content, ft.Container)
    assert isinstance(titlebar.content.content, ft.Row)
    toolbar_icon = titlebar.content.content.controls[0]

    gui_with_ui._on_about_click(None)

    dialog = fake_page.show_dialog.call_args.args[0]
    assert isinstance(dialog.title, ft.Row)
    about_icon = dialog.title.controls[0]
    assert isinstance(toolbar_icon, ft.Image)
    assert isinstance(about_icon, ft.Image)
    assert_that(toolbar_icon.src).is_equal_to(about_icon.src)
    assert_that((toolbar_icon.width, about_icon.width)).is_equal_to((32, 28))
    assert_that(toolbar_icon.offset).is_equal_to(ft.Offset(-0.125, 0))
    assert_that((toolbar_icon.color, about_icon.color)).is_equal_to((ft.Colors.PRIMARY, ft.Colors.PRIMARY))
    assert_that(toolbar_icon.color_blend_mode).is_equal_to(ft.BlendMode.SRC_IN)
    assert isinstance(toolbar_icon.src, bytes)
    assert_that(toolbar_icon.src.startswith(b"<svg")).is_true()


def test_about_dialog_places_github_and_close_in_one_row(gui: SteamCleanerGUI, fake_page: MagicMock):
    gui._on_about_click(None)

    dialog = fake_page.show_dialog.call_args.args[0]
    title = dialog.title.controls[1]
    assert_that(title.size).is_none()
    content = dialog.content
    text = [control for control in content.controls if isinstance(control, ft.Text)]
    section = next(control for control in text if control.value == t("keyboard_shortcuts"))
    assert_that(section.theme_style).is_equal_to(ft.TextThemeStyle.TITLE_SMALL)
    assert_that({control.theme_style for control in text if control is not section}).is_equal_to(
        {ft.TextThemeStyle.BODY_MEDIUM}
    )
    assert_that([control for control in content.controls if isinstance(control, ft.Row)]).is_empty()
    assert_that(dialog.actions_alignment).is_equal_to(ft.MainAxisAlignment.SPACE_BETWEEN)
    github_button, close_button = dialog.actions
    assert isinstance(github_button, ft.TextButton) and isinstance(close_button, ft.TextButton)
    assert_that(github_button.content).is_equal_to("GitHub")
    assert_that(github_button.url).is_equal_to("https://github.com/Solganis/SteamCleaner")
    assert_that(close_button.content).is_equal_to(t("close"))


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
