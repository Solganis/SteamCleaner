from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import flet as ft
import pytest
from assertpy import assert_that

from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.ui.gui.i18n import LANGUAGES, t

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from steamcleaner.ui.gui.app import SteamCleanerGUI

DUMP = JunkEntry(path=Path("C:/Games/crash.dmp"), category=JunkCategory.CRASH_DUMP, size_bytes=10, client_name="Steam")


@pytest.mark.parametrize("language", LANGUAGES)
def test_selection_is_a_text_button_at_both_widths(gui: SteamCleanerGUI, monkeypatch, language: str):
    monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", language)
    gui._build_ui()
    button = gui._select_all_button
    label = button.content
    assert isinstance(label, ft.Text)

    gui._layout_toolbar(1600)
    assert_that(label.value).is_equal_to(t("select_all"))

    gui._layout_toolbar(800)
    assert_that((t("select_all"), t("select_all_short"))).contains(label.value)
    assert_that(label.value).is_not_equal_to("select_all_short")
    assert_that(label.max_lines).is_equal_to(1)
    assert_that(button.tooltip).is_equal_to(t("select_all"))


# test reads protected GUI members
# noinspection PyProtectedMember
class TestLanguageSwitch:
    @pytest.fixture(autouse=True)
    def english_that_is_not_saved(self, monkeypatch):
        monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", "en")
        monkeypatch.setattr("steamcleaner.ui.gui.i18n.save_value", lambda section, key, value: None)

    @staticmethod
    def _switch_to(gui: SteamCleanerGUI, fake_page: MagicMock, language: str) -> None:
        gui._on_settings_click(None)
        dropdown = fake_page.show_dialog.call_args[0][0].content.controls[4]
        assert isinstance(dropdown, ft.Dropdown)
        dropdown.on_select(SimpleNamespace(control=SimpleNamespace(value=language)))

    @staticmethod
    def _cells_of_the_row(gui: SteamCleanerGUI) -> list[ft.Control]:
        row = gui._results_list.controls[0]
        assert isinstance(row, ft.Container)
        assert isinstance(row.content, ft.Row)
        return row.content.controls

    def _texts_of_the_row(self, gui: SteamCleanerGUI) -> tuple[object, object, object]:
        cells = self._cells_of_the_row(gui)
        slot, menu = cells[2], cells[4]
        assert isinstance(slot, ft.Container)
        badge = slot.content
        assert isinstance(badge, ft.Container)
        assert isinstance(badge.content, ft.Text)
        assert isinstance(menu, ft.PopupMenuButton)
        return badge.content.value, menu.items[0].content, menu.items[1].content

    def test_row_listed_before_the_switch_is_shown_in_the_new_language(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        gui_with_ui._result = ScanResult(entries=[DUMP])
        gui_with_ui._refresh_list()
        row = gui_with_ui._results_list.controls[0]
        assert_that(self._texts_of_the_row(gui_with_ui)).is_equal_to(("crash dump", "Open in folder", "Copy path"))

        self._switch_to(gui_with_ui, fake_page, "ru")

        assert_that(gui_with_ui._results_list.controls[0]).is_same_as(row)
        assert_that(self._texts_of_the_row(gui_with_ui)).is_equal_to(
            ("дамп падения", "Открыть в папке", "Скопировать путь")
        )

    def test_selection_survives_the_switch(self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock):
        gui_with_ui._result = ScanResult(entries=[DUMP])
        gui_with_ui._selected = {DUMP.path}
        gui_with_ui._write_status(None)
        gui_with_ui._refresh_list()

        self._switch_to(gui_with_ui, fake_page, "ru")

        checkbox = self._cells_of_the_row(gui_with_ui)[0]
        assert isinstance(checkbox, ft.Checkbox)
        assert_that(checkbox.value).is_true()
        assert_that(gui_with_ui._status.value).is_equal_to("")
        assert_that(gui_with_ui._total_label.value).is_equal_to("Выбрано 1 · 10 B")

    def test_switch_translates_mounted_controls_in_one_update(self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock):
        scan = gui_with_ui._scan_button
        results = gui_with_ui._results_list
        search = gui_with_ui._search_field
        measurements = gui_with_ui._toolbar_probe
        gui_with_ui._on_settings_click(None)
        dialog = fake_page.show_dialog.call_args[0][0]
        content = dialog.content
        dropdown = content.controls[4]
        assert isinstance(dropdown, ft.Dropdown)

        fake_page.add.reset_mock()
        fake_page.update.reset_mock()
        dropdown.value = "ru"
        dropdown.on_select(SimpleNamespace(control=dropdown))

        fake_page.add.assert_not_called()
        fake_page.controls.clear.assert_not_called()
        fake_page.update.assert_called_once_with()
        assert_that(gui_with_ui._toolbar_probe).is_same_as(measurements)
        assert_that(gui_with_ui._scan_button).is_same_as(scan)
        assert_that(gui_with_ui._results_list).is_same_as(results)
        assert_that(gui_with_ui._search_field).is_same_as(search)
        assert_that(dialog.content).is_same_as(content)
        assert_that(dialog.title.value).is_equal_to(t("settings"))
        assert_that(dropdown.label).is_equal_to(t("language"))
        assert_that(search.hint_text).is_equal_to(t("search"))
        assert_that(gui_with_ui._status.value).is_equal_to(t("ready"))


# test reads protected GUI members and mock attributes that PyCharm does not resolve
# noinspection PyProtectedMember,PyUnresolvedReferences
class TestConfirmationLanguage:
    @pytest.mark.parametrize("use_trash", ["true", "false"], ids=["trash", "permanent"])
    def test_confirmation_shows_the_estimate_in_the_interface_language(
        self, gui: SteamCleanerGUI, fake_page: MagicMock, monkeypatch, use_trash: str
    ):
        monkeypatch.setattr("steamcleaner.ui.gui.i18n._current_lang", "ru")
        gui._result = ScanResult(entries=[DUMP])
        gui._selected = {DUMP.path}

        with patch(
            "steamcleaner.ui.gui.app.get_value",
            side_effect=lambda _section, key, default: use_trash if key == "use_trash" else default,
        ):
            gui._on_clean(None)

        content = fake_page.show_dialog.call_args[0][0].content
        assert_that(content.controls[0].value).contains(
            t("cleanup_selected_count", count=1),
            t("cleanup_estimated_trash" if use_trash == "true" else "cleanup_estimated_freed", size="10 B"),
        )
