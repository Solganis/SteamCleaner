import asyncio
import logging
import os
import shutil
import sys
import threading
from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import flet as ft
import pytest
from assertpy import assert_that
from helpers import FakePlatformAdapter, run_bounded, steam_appinfo_payload, write_app_manifest, write_steam_appinfo

from steamcleaner.cleaner.engine import CleanEngine, CleanStats
from steamcleaner.cleaner.save_backups import BackupTrashRefusedError, SaveArchive, SaveBackupStore
from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.models.scan_result import ScanResult
from steamcleaner.platform.base import TrashRefusedError
from steamcleaner.scanner.engine import ScanEngine
from steamcleaner.scanner.report import ScanReport, ScanSource
from steamcleaner.ui.gui.app import _row_checkbox
from steamcleaner.ui.gui.i18n import t
from steamcleaner.utils.fs import locate_entry

if TYPE_CHECKING:
    from collections.abc import Callable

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


@pytest.mark.parametrize("copy_again", [False, True])
def test_copy_path_acknowledges_the_row_action_until_timeout(
    gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, copy_again: bool
):
    row = gui_with_ui._make_row(ENTRY_SMALL, 0).content
    assert isinstance(row, ft.Row)
    menu = row.controls[-1]
    assert isinstance(menu, ft.PopupMenuButton)
    open_folder, copy = menu.items
    assert_that((open_folder.content, copy.content)).is_equal_to((t("open_in_explorer"), t("copy_path")))
    feedback = menu.badge
    assert isinstance(feedback, ft.Badge)
    assert_that(feedback.label_visible).is_false()
    click = cast("Callable[[ft.Event[ft.PopupMenuItem]], None]", copy.on_click)

    async def check_feedback(_delay):
        assert_that(feedback.label).is_equal_to(t("path_copied"))
        assert_that(feedback.label_visible).is_true()
        assert_that(gui_with_ui._notice_panel.visible).is_false()
        if copy_again:
            feedback.data = object()

    with (
        patch("steamcleaner.ui.gui.app.ft.Clipboard", autospec=True) as clipboard,
        patch("steamcleaner.ui.gui.app.asyncio.sleep", side_effect=check_feedback),
    ):
        click(ft.Event(control=copy, name="click"))
        run_bounded(fake_page.run_task.call_args.args[0]())

    clipboard.return_value.set.assert_awaited_once_with(str(ENTRY_SMALL.path))
    assert_that(feedback.label_visible).is_equal_to(copy_again)


# test deliberately accesses a protected member
# noinspection PyProtectedMember
class TestScanTask:
    def test_detected_launcher_without_games_still_has_an_expandable_scope(self, gui: SteamCleanerGUI):
        report = ScanReport(sources=[ScanSource(name="Ubisoft Connect", state="detected")])
        _, launcher = gui._scan_scope_controls(report)
        assert isinstance(launcher, ft.ExpansionTile)
        assert isinstance(launcher.subtitle, ft.Text)
        assert_that(launcher.subtitle.value).is_equal_to(t("source_no_game_folders"))
        assert_that(_shown_text(launcher)).contains(t("source_shared_scan"))

    @staticmethod
    def _mock_scan_with_entries(*entries: JunkEntry):
        mock_engine = MagicMock()

        # parameters match the patched scan() signature; unused in this stub
        # noinspection PyUnusedLocal
        def fake_scan(progress=None, on_found=None, cancel=None, custom_paths=None):
            for entry in entries:
                if on_found:
                    on_found(entry)

        mock_engine.scan.side_effect = fake_scan
        return mock_engine

    @staticmethod
    def _run_scan(gui: SteamCleanerGUI, mock_engine: MagicMock):
        mock_engine.report = ScanReport()
        gui._cancel_event = threading.Event()
        with (
            patch("steamcleaner.ui.gui.app.ScanEngine", return_value=mock_engine),
            patch("steamcleaner.ui.gui.app.ExclusionRegistry"),
            patch("steamcleaner.ui.gui.app.create_adapter"),
        ):
            run_bounded(gui._scan_task())

    def test_completed_scan_selects_every_result(self, gui_with_ui: SteamCleanerGUI):
        leftover = _make_entry("Old Game", JunkCategory.LEFTOVER)
        mock_engine = self._mock_scan_with_entries(ENTRY_SMALL, leftover)
        TestScanTask._run_scan(gui_with_ui, mock_engine)
        assert_that(gui_with_ui._selected).contains_only(ENTRY_SMALL.path, leftover.path)
        assert_that(gui_with_ui._clean_button.disabled).is_false()
        assert_that(gui_with_ui._status.value).is_equal_to("")
        assert_that(gui_with_ui._total_label.value).is_equal_to(
            t("total_selected_all", sel_count=2, selected="1.1 KiB")
        )
        assert_that([_row_checkbox(row).value for _, row in gui_with_ui._visible_rows.values()]).is_equal_to(
            [True, True]
        )

    @pytest.mark.parametrize("outcome", ["stopped", "scan_partial", "error"])
    def test_unfinished_scan_leaves_results_unselected(self, gui_with_ui: SteamCleanerGUI, outcome: str):
        mock_engine = MagicMock()

        def scan(*, on_found, cancel, **_callbacks):
            on_found(ENTRY_SMALL)
            if outcome == "stopped":
                cancel.set()
            elif outcome == "scan_partial":
                mock_engine.report.issues[ENTRY_SMALL.path] = "Unavailable directory"
            else:
                raise OSError("Unavailable directory")

        mock_engine.scan.side_effect = scan
        TestScanTask._run_scan(gui_with_ui, mock_engine)

        assert_that(gui_with_ui._result.entries).contains_only(ENTRY_SMALL)
        assert_that(gui_with_ui._selected).is_empty()
        assert_that(gui_with_ui._clean_button.disabled).is_true()

    def test_scan_resets_ui(self, gui_with_ui: SteamCleanerGUI):
        mock_engine = self._mock_scan_with_entries(ENTRY_SMALL)
        TestScanTask._run_scan(gui_with_ui, mock_engine)
        assert_that(gui_with_ui._cancel_event).is_none()
        caption = gui_with_ui._scan_button.content
        assert isinstance(caption, ft.Text)
        assert_that(caption.value).is_equal_to(t("scan"))
        assert_that(gui_with_ui._progress.opacity).is_equal_to(0)

    def test_scan_cancelled(self, gui_with_ui: SteamCleanerGUI):
        mock_engine = MagicMock()

        # parameters match the patched scan() signature; unused in this stub
        # noinspection PyUnusedLocal
        def fake_scan(cancel: threading.Event, progress=None, on_found=None, custom_paths=None):
            cancel.set()

        mock_engine.scan.side_effect = fake_scan
        TestScanTask._run_scan(gui_with_ui, mock_engine)
        assert isinstance(gui_with_ui._status.value, str)
        assert_that(gui_with_ui._status.value).contains(t("stopped", count=0))

    @pytest.mark.parametrize("error", [OSError("disk error"), AttributeError("invalid manifest type")])
    def test_scan_failure(self, gui_with_ui: SteamCleanerGUI, error: Exception):
        mock_engine = MagicMock()
        mock_engine.scan.side_effect = error
        TestScanTask._run_scan(gui_with_ui, mock_engine)
        assert_that(gui_with_ui._status.value).is_equal_to(t("scan_failed"))

    def test_scan_rebuilds_filters(self, gui_with_ui: SteamCleanerGUI):
        mock_engine = self._mock_scan_with_entries(ENTRY_SMALL, ENTRY_MEDIUM)
        TestScanTask._run_scan(gui_with_ui, mock_engine)
        keys = [option.key for option in gui_with_ui._filter_menu.items]
        assert_that(keys).contains("redistributable")
        assert_that(keys).contains("shader_cache")

    @pytest.mark.parametrize(
        ("outcome", "message"),
        [("success", "empty_no_junk"), ("cancel", "empty_scan_stopped"), ("error", "scan_failed")],
    )
    def test_empty_scan_state_describes_what_happened(self, gui_with_ui: SteamCleanerGUI, outcome: str, message: str):
        gui = gui_with_ui
        empty_message = gui._empty_state.controls[2]
        assert isinstance(empty_message, ft.Text)
        assert_that(empty_message.value).is_equal_to(t("empty_scan"))
        gui._cancel_event = threading.Event()

        def scan(*, cancel, **_callbacks):
            if outcome == "cancel":
                cancel.set()
            elif outcome == "error":
                raise OSError("Unavailable directory")

        with patch("steamcleaner.ui.gui.app.ScanEngine") as engine:
            engine.return_value.report = ScanReport()
            engine.return_value.scan.side_effect = scan
            run_bounded(gui._scan_task())

        assert_that(empty_message.value).is_equal_to(t(message))
        assert_that(gui._empty_button.content).is_equal_to(t("scan_again"))


# test reads protected GUI members and mock attributes that PyCharm does not resolve
# noinspection PyProtectedMember,PyUnresolvedReferences
class TestCleanTask:
    @staticmethod
    def _run_clean(gui: SteamCleanerGUI, entries: list[JunkEntry], stats: CleanStats):
        mock_cleaner = MagicMock()
        mock_cleaner.clean.return_value = stats
        with (
            patch("steamcleaner.ui.gui.app.CleanEngine", return_value=mock_cleaner),
            patch.object(gui, "_refresh_list"),
        ):
            run_bounded(gui._clean_task(entries, True, frozenset()))

    def test_clean_removes_entries(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL, ENTRY_LARGE])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        stats = CleanStats(deleted=1, bytes_freed=100)
        self._run_clean(gui_with_ui, [ENTRY_SMALL], stats)
        assert_that(gui_with_ui._result.entries).is_length(1)
        assert_that(gui_with_ui._result.entries[0]).is_same_as(ENTRY_LARGE)

    def test_clean_clears_selected(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL, ENTRY_MEDIUM])
        gui_with_ui._selected = {ENTRY_SMALL.path, ENTRY_MEDIUM.path}
        stats = CleanStats(deleted=1, bytes_freed=100)
        self._run_clean(gui_with_ui, [ENTRY_SMALL], stats)
        assert_that(gui_with_ui._selected).does_not_contain(ENTRY_SMALL.path)

    def test_filter_stops_offering_a_category_whose_entries_are_gone(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL, ENTRY_LARGE])
        gui_with_ui._rebuild_filter_options()

        self._run_clean(gui_with_ui, [ENTRY_SMALL], CleanStats(deleted=1, bytes_freed=100))

        keys = [option.key for option in gui_with_ui._filter_menu.items]
        assert_that(keys).is_equal_to(["all", "crash_dump"])

    def test_clean_success_has_a_persistent_summary(self, gui_with_ui: SteamCleanerGUI):
        assert_that(gui_with_ui._notice_panel.visible).is_false()
        assert_that(gui_with_ui._notice.visible).is_true()
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        stats = CleanStats(deleted=1, bytes_freed=100)
        self._run_clean(gui_with_ui, [ENTRY_SMALL], stats)
        assert_that(gui_with_ui._notice_panel.visible).is_true()

    def test_permanent_deletion_summary_reports_freed_space(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        self._run_clean(gui_with_ui, [ENTRY_SMALL], CleanStats(deleted=1, bytes_freed=100))
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("cleanup_summary", freed="100 B", recycled="0 B", skipped=0, failed=0)
        )

    def test_trash_summary_does_not_claim_freed_space(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        self._run_clean(gui_with_ui, [ENTRY_SMALL], CleanStats(deleted=1, trashed=1, bytes_trashed=2048))
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("cleanup_summary", freed="0 B", recycled="2.0 KiB", skipped=0, failed=0)
        )

    def test_summary_tells_what_was_trashed_from_what_was_deleted_for_good(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE])
        stats = CleanStats(deleted=3, trashed=1, bytes_trashed=2048, bytes_freed=4096)
        self._run_clean(gui_with_ui, [ENTRY_SMALL, ENTRY_MEDIUM, ENTRY_LARGE], stats)
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("cleanup_summary", freed="4.0 KiB", recycled="2.0 KiB", skipped=0, failed=0)
        )

    def test_summary_of_a_clean_that_removed_nothing_claims_no_trash(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        self._run_clean(gui_with_ui, [ENTRY_SMALL], CleanStats(skipped=1))
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("cleanup_summary", freed="0 B", recycled="0 B", skipped=1, failed=0)
        )

    def test_clean_errors_dialog(self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        stats = CleanStats(deleted=0, skipped=1, errors=["permission denied: small_redist"])
        self._run_clean(gui_with_ui, [ENTRY_SMALL], stats)
        fake_page.show_dialog.assert_called_once()

    def test_clean_resets_state(self, gui_with_ui: SteamCleanerGUI):
        gui_with_ui._result = ScanResult(entries=[ENTRY_SMALL])
        gui_with_ui._selected = {ENTRY_SMALL.path}
        stats = CleanStats(deleted=1, bytes_freed=100)
        self._run_clean(gui_with_ui, [ENTRY_SMALL], stats)
        assert_that(gui_with_ui._cleaning).is_false()
        assert_that(gui_with_ui._scan_button.disabled).is_false()
        assert_that(gui_with_ui._progress.opacity).is_equal_to(0)


# test reads protected GUI members
# noinspection PyProtectedMember
class TestCleanTaskWhoseWorkerFails:
    @staticmethod
    def _run(gui: SteamCleanerGUI, entries: list[JunkEntry], failure: Exception, removed: Path | None = None):
        def fail(_result: ScanResult, callback: object) -> CleanStats:
            if removed is not None:
                removed.unlink()
            raise failure

        cleaner = MagicMock()
        cleaner.clean.side_effect = fail
        with (
            patch("steamcleaner.ui.gui.app.CleanEngine", return_value=cleaner),
            patch.object(gui, "_refresh_list") as refresh,
        ):
            run_bounded(gui._clean_task(entries, False, frozenset()))
        return refresh

    @staticmethod
    def _make_entries(tmp_path: Path) -> list[JunkEntry]:
        entries = []
        for name in ("first.dmp", "second.dmp", "untouched.dmp"):
            (tmp_path / name).write_bytes(b"x" * 10)
            entries.append(
                JunkEntry(path=tmp_path / name, category=JunkCategory.CRASH_DUMP, size_bytes=10, client_name="Steam")
            )
        return entries

    @pytest.mark.parametrize(
        "failure",
        [OSError("the device is not ready"), RuntimeError("no adapter"), TypeError("a bug")],
        ids=["OSError", "RuntimeError", "a-bug"],
    )
    def test_task_ends_and_says_the_clean_failed(
        self, gui_with_ui: SteamCleanerGUI, tmp_path: Path, caplog, failure: Exception
    ):
        entries = self._make_entries(tmp_path)
        gui_with_ui._result = ScanResult(entries=list(entries))
        gui_with_ui._confirm_clean(entries[:2], use_trash=False, for_good=frozenset())

        with caplog.at_level(logging.ERROR, logger="steamcleaner.ui.gui.app"):
            refresh = self._run(gui_with_ui, entries[:2], failure)

        assert_that(gui_with_ui._status.value).is_equal_to("Cleaning failed")
        assert_that(gui_with_ui._cleaning).is_false()
        assert_that(gui_with_ui._scan_button.disabled).is_false()
        assert_that(gui_with_ui._sort_menu.disabled).is_false()
        assert_that(gui_with_ui._progress.opacity).is_equal_to(0)
        assert_that(gui_with_ui._progress.value).is_none()
        refresh.assert_called_once_with()
        assert_that(caplog.messages).is_equal_to(["Clean failed"])
        assert_that(caplog.records[0].exc_info[1]).is_same_as(failure)

    def test_list_keeps_what_is_still_there_and_drops_what_went_before_the_failure(
        self, gui_with_ui: SteamCleanerGUI, tmp_path: Path
    ):
        first, second, untouched = self._make_entries(tmp_path)
        gui_with_ui._result = ScanResult(entries=[first, second, untouched])
        gui_with_ui._selected = {first.path, second.path}

        self._run(gui_with_ui, [first, second], OSError("the device is not ready"), removed=first.path)

        assert_that(gui_with_ui._result.entries).is_equal_to([second, untouched])
        assert_that(gui_with_ui._selected).is_equal_to({second.path})

    def test_entry_that_was_not_being_cleaned_stays_listed_even_when_its_path_is_gone(
        self, gui_with_ui: SteamCleanerGUI, tmp_path: Path
    ):
        first, second, untouched = self._make_entries(tmp_path)
        gui_with_ui._result = ScanResult(entries=[first, second, untouched])

        self._run(gui_with_ui, [first], OSError("the device is not ready"), removed=untouched.path)

        assert_that(gui_with_ui._result.entries).is_equal_to([first, second, untouched])

    def test_entry_whose_path_cannot_be_inspected_after_the_failure_stays_listed(
        self, gui_with_ui: SteamCleanerGUI, tmp_path: Path, monkeypatch
    ):
        first, second, untouched = self._make_entries(tmp_path)
        gui_with_ui._result = ScanResult(entries=[first, second, untouched])
        real_lstat = Path.lstat

        def deny_the_first(path: Path) -> os.stat_result:
            if path == first.path:
                raise PermissionError(f"Access is denied: {path}")
            return real_lstat(path)

        monkeypatch.setattr(Path, "lstat", deny_the_first)
        monkeypatch.setattr(Path, "exists", lambda path: path != first.path)

        self._run(gui_with_ui, [first, second], OSError("the device is not ready"))

        assert_that(gui_with_ui._result.entries).is_equal_to([first, second, untouched])


# test reads protected GUI members and mock attributes that PyCharm does not resolve
# noinspection PyProtectedMember,PyUnresolvedReferences
def _shown_text(control: ft.Control | None) -> str:
    if isinstance(control, ft.Text):
        return control.value or ""
    if isinstance(control, ft.ExpansionTile):
        heading = control.title if isinstance(control.title, ft.Control) else None
        return "\n".join([_shown_text(heading), *map(_shown_text, control.controls or [])])
    if isinstance(control, (ft.Column, ft.Row)):
        return "\n".join(map(_shown_text, control.controls))
    return ""


class TestOnClean:
    @staticmethod
    def _open(
        gui: SteamCleanerGUI,
        fake_page: MagicMock,
        entries: list[JunkEntry],
        platform: FakePlatformAdapter,
        *,
        use_trash: bool = True,
        dry_run: bool = False,
        deselected: frozenset[Path] = frozenset(),
    ):
        gui._result = ScanResult(entries=entries)
        gui._selected = {entry.path for entry in entries} - deselected
        values = {"use_trash": str(use_trash).lower(), "dry_run": str(dry_run).lower()}
        with (
            patch("steamcleaner.ui.gui.app.get_value", side_effect=lambda _section, key, _default: values[key]),
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
        ):
            gui._on_clean(None)
        return fake_page.show_dialog.call_args.args[0]

    def test_no_selection_returns_early(self, gui: SteamCleanerGUI, fake_page: MagicMock):
        gui._on_clean(None)
        fake_page.show_dialog.assert_not_called()

    @pytest.mark.parametrize("include_hidden", [False, True])
    def test_hidden_files_require_explicit_consent(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, include_hidden: bool
    ):
        visible = tmp_path / "visible.dmp"
        hidden = tmp_path / "hidden.dmp"
        for item in (visible, hidden):
            item.write_bytes(bytes(512))
        entries = [
            JunkEntry(path=item, category=JunkCategory.CRASH_DUMP, size_bytes=512, client_name="Steam")
            for item in (visible, hidden)
        ]
        gui_with_ui._search_query = visible.name
        platform = FakePlatformAdapter(home_dir=tmp_path)
        dialog = self._open(gui_with_ui, fake_page, entries, platform, use_trash=False)
        assert_that(_shown_text(dialog.content)).contains(str(hidden), str(visible))
        checkbox = next(control for control in dialog.content.controls if isinstance(control, ft.Checkbox))
        assert_that(checkbox.value).is_false()
        if include_hidden:
            checkbox.value = True
            checkbox.on_change(ft.Event(control=checkbox, name="change"))
        dialog.actions[-1].on_click(None)
        clean, selected, *arguments = fake_page.run_task.call_args.args
        with patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform):
            run_bounded(clean(selected, *arguments))
        assert_that(visible).does_not_exist()
        assert_that(hidden.exists()).is_equal_to(not include_hidden)

    def test_parent_cannot_remove_an_excluded_child(self, gui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path):
        folder = tmp_path / "game"
        child = folder / "file.dmp"
        entries = [
            JunkEntry(path=folder, category=JunkCategory.LEFTOVER, size_bytes=1024, client_name="Steam"),
            JunkEntry(path=child, category=JunkCategory.CRASH_DUMP, size_bytes=1024, client_name="Steam"),
        ]
        gui._category_filter = "leftover"
        dialog = self._open(gui, fake_page, entries, FakePlatformAdapter(), use_trash=False)
        assert_that(dialog.actions[-1].disabled).is_true()
        assert_that(dialog.actions[-2].disabled).is_true()
        assert_that(_shown_text(dialog.content)).contains(t("cleanup_parent_excluded"))

    def test_cleanup_preserves_a_deselected_child(self, gui_with_ui, fake_page, tmp_path):
        folder = tmp_path / "game"
        folder.mkdir()
        child = folder / "keep.dmp"
        other = tmp_path / "remove.dmp"
        for path in (child, other):
            path.write_bytes(b"dump")
        entries = [
            JunkEntry(path=folder, category=JunkCategory.LEFTOVER, size_bytes=4, client_name="Steam"),
            JunkEntry(path=child, category=JunkCategory.CRASH_DUMP, size_bytes=4, client_name="Steam"),
            JunkEntry(path=other, category=JunkCategory.CRASH_DUMP, size_bytes=4, client_name="Steam"),
        ]
        platform = FakePlatformAdapter(home_dir=tmp_path)
        dialog = self._open(gui_with_ui, fake_page, entries, platform, use_trash=False, deselected=frozenset({child}))
        dialog.actions[-1].on_click(None)
        clean, selected, *arguments = fake_page.run_task.call_args.args
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch.object(ScanEngine, "still_offers", return_value=True),
        ):
            run_bounded(clean(selected, *arguments))
        assert_that(other).does_not_exist()
        assert_that(child.read_bytes()).is_equal_to(b"dump")
        assert_that(_shown_text(dialog.content)).contains(t("cleanup_parent_excluded"))

    @pytest.mark.parametrize("use_trash", [True, False])
    def test_shows_all_paths_and_splits_the_size(self, gui: SteamCleanerGUI, fake_page: MagicMock, use_trash: bool):
        entries = [_make_entry(f"Game {index}/same.dmp", JunkCategory.CRASH_DUMP, 100) for index in range(7)]
        dialog = self._open(gui, fake_page, entries, FakePlatformAdapter(), use_trash=use_trash)
        shown = _shown_text(dialog.content)
        assert_that(shown).contains(*(str(entry.path) for entry in entries))
        estimate = t("cleanup_estimated_trash" if use_trash else "cleanup_estimated_freed", size="700 B")
        irrelevant = t("cleanup_estimated_freed" if use_trash else "cleanup_estimated_trash", size="0 B")
        assert_that(shown).contains(t("cleanup_selected_count", count=7), estimate).does_not_contain(irrelevant)
        details = [control for control in dialog.content.controls if isinstance(control, ft.ExpansionTile)]
        assert_that(details).is_length(1)
        assert_that(details[0].expanded).is_false()
        assert_that(dialog.actions[-1].content).is_equal_to(
            t("delete_mode_trash" if use_trash else "delete_permanently")
        )
        assert_that(dialog.scrollable).is_true()

    def test_leftover_warning_can_exclude_the_folder_and_open_backup(self, gui: SteamCleanerGUI, fake_page: MagicMock):
        folder = _make_entry("Old Game", JunkCategory.LEFTOVER, 600)
        dialog = self._open(gui, fake_page, [folder], FakePlatformAdapter())
        block = next(control for control in dialog.content.controls if isinstance(control, ft.Column))
        assert_that(_shown_text(block)).contains(t("leftover_warning_single"))
        checkbox, backup = block.controls[-1].controls
        assert_that(checkbox.label).is_equal_to(folder.path.name)
        checkbox.value = False
        checkbox.on_change(ft.Event(control=checkbox, name="change"))
        assert_that(dialog.actions[-1].disabled).is_true()
        backup.on_click(None)
        fake_page.run_task.assert_called_once_with(gui._review_saves, folder)

    @pytest.mark.parametrize("recycle_only", [True, False])
    def test_mixed_plan_can_keep_the_refused_files(
        self, gui: SteamCleanerGUI, fake_page: MagicMock, recycle_only: bool
    ):
        entries = [ENTRY_SMALL, ENTRY_MEDIUM]
        platform = FakePlatformAdapter()
        platform.lose_trash_under(ENTRY_SMALL.path)
        dialog = self._open(gui, fake_page, entries, platform)
        assert_that(_shown_text(dialog.content)).contains(t("no_trash_warning"))
        if recycle_only:
            action = next(
                control
                for control in dialog.content.controls
                if isinstance(control, ft.TextButton) and control.content == t("cleanup_trash_only")
            )
            action.on_click(None)
            fake_page.run_task.assert_called_once_with(gui._clean_task, [ENTRY_MEDIUM], True, frozenset(), False)
        else:
            assert_that(dialog.actions[-1].content).is_equal_to(t("allow_permanent_deletion"))
            dialog.actions[-1].on_click(None)
            fake_page.run_task.assert_called_once_with(
                gui._clean_task, entries, True, frozenset({ENTRY_SMALL.path}), False
            )

    @pytest.mark.parametrize("alias", [True, False])
    def test_folder_forecast_applies_to_its_children(self, gui: SteamCleanerGUI, fake_page: MagicMock, alias: bool):
        folder = _make_entry("Old Game", JunkCategory.LEFTOVER, 600)
        child = _make_entry("Alias/file.dmp" if alias else "Old Game/file.dmp", JunkCategory.CRASH_DUMP, 100)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(folder.path)

        def resolve(path):
            return folder.path / child.path.name if path == child.path else path

        with patch("steamcleaner.ui.gui.clean_review.realpath", side_effect=resolve):
            dialog = self._open(gui, fake_page, [child, folder], platform)
        permanent = next(control for control in dialog.content.controls if isinstance(control, ft.ExpansionTile))
        assert_that(_shown_text(permanent)).contains(str(child.path), str(folder.path))
        dialog.actions[-1].on_click(None)
        fake_page.run_task.assert_called_once_with(
            gui._clean_task, [child, folder], True, frozenset({folder.path, child.path}), False
        )

    def test_child_refusal_does_not_authorize_deletion_when_parent_can_be_recycled(
        self, gui: SteamCleanerGUI, fake_page: MagicMock
    ):
        folder = _make_entry("Old Game", JunkCategory.LEFTOVER, 600)
        child = _make_entry("Old Game/file.dmp", JunkCategory.CRASH_DUMP, 100)
        platform = FakePlatformAdapter()
        platform.lose_trash_under(child.path)
        dialog = self._open(gui, fake_page, [child, folder], platform)
        dialog.actions[-1].on_click(None)
        fake_page.run_task.assert_called_once_with(gui._clean_task, [child, folder], True, frozenset(), False)

    @pytest.mark.parametrize("preview_only", [False, True], ids=["one-shot", "preview-only"])
    @pytest.mark.parametrize("file_exists", [True, False], ids=["present", "already-gone"])
    def test_preview_runs_the_engine_without_changing_files_or_selection(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, preview_only: bool, file_exists: bool
    ):
        path = tmp_path / "crash.dmp"
        if file_exists:
            path.write_bytes(bytes(700))
        entry = JunkEntry(path=path, category=JunkCategory.CRASH_DUMP, size_bytes=700, client_name="Steam")
        platform = FakePlatformAdapter(home_dir=tmp_path)
        dialog = self._open(gui_with_ui, fake_page, [entry], platform, use_trash=False, dry_run=preview_only)
        assert_that(dialog.title.value).is_equal_to(t("preview_title" if preview_only else "confirm_deletion"))
        submit_from_plan = dialog.actions[-1].on_click
        if not preview_only:
            assert_that(dialog.actions[-1].content).is_equal_to(t("delete_permanently"))
        preview = next(button for button in dialog.actions if button.content == t("preview_run"))
        plan = dialog.content
        toolbar = (gui_with_ui._scan_button, gui_with_ui._select_all_button, gui_with_ui._clean_button)
        disabled_before = tuple(button.disabled for button in toolbar)
        fake_page.update.reset_mock()
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch("steamcleaner.ui.gui.app.save_value") as save_preference,
        ):
            preview.on_click(None)
            assert_that(gui_with_ui._cleaning).is_true()
            preview.on_click(None)
            fake_page.run_task.assert_called_once()
            assert_that(tuple(button.disabled for button in toolbar)).is_equal_to(disabled_before)
            fake_page.update.assert_not_called()
            assert_that(gui_with_ui._dialog).is_same_as(dialog)
            assert_that(dialog.content).is_same_as(plan)
            scheduled = fake_page.run_task.call_args
            clean, *arguments = scheduled.args
            run_bounded(clean(*arguments, **scheduled.kwargs))
        save_preference.assert_not_called()
        assert_that(gui_with_ui._cleaning).is_false()
        assert_that(tuple(button.disabled for button in toolbar)).is_equal_to(disabled_before)
        fake_page.update.assert_called_once_with(dialog)
        assert_that(path.exists()).is_equal_to(file_exists)
        assert_that(gui_with_ui._result.entries).contains_only(entry)
        assert_that(gui_with_ui._selected).contains_only(path)
        assert_that(gui_with_ui._notice_panel.visible).is_false()
        assert_that(gui_with_ui._dialog).is_same_as(dialog)
        assert_that(dialog.title.value).is_equal_to(t("preview_title"))
        assert_that(_shown_text(dialog.content)).contains(
            t("preview_no_changes"), t("cleanup_estimated_freed", size="700 B" if file_exists else "0 B")
        )
        fake_page.run_task.reset_mock()
        submit_from_plan(None)
        fake_page.run_task.assert_not_called()
        assert_that(dialog.actions[0].content).is_equal_to(t("back"))
        dialog.actions[0].on_click(None)
        submit_from_plan(None)
        fake_page.run_task.assert_not_called()
        assert_that(dialog.title.value).is_equal_to(t("preview_title" if preview_only else "confirm_deletion"))
        assert_that(gui_with_ui._selected).contains_only(path)

    def test_preview_failure_is_reported_inside_the_same_dialog(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock
    ):
        platform = FakePlatformAdapter()
        dialog = self._open(gui_with_ui, fake_page, [ENTRY_SMALL], platform, dry_run=True)
        fake_page.update.reset_mock()
        dialog.actions[-1].on_click(None)
        scheduled = fake_page.run_task.call_args
        clean, *arguments = scheduled.args

        with patch.object(CleanEngine, "clean", side_effect=OSError("Preview failed")):
            run_bounded(clean(*arguments, **scheduled.kwargs))

        assert_that(gui_with_ui._dialog).is_same_as(dialog)
        assert_that(_shown_text(dialog.content)).contains(t("preview_failed"))
        assert_that(gui_with_ui._cleaning).is_false()
        fake_page.update.assert_called_once_with(dialog)
        assert_that(gui_with_ui._notice_panel.visible).is_false()

    @pytest.mark.parametrize("dismissed", [False, True], ids=["open", "dismissed"])
    def test_slow_preview_updates_only_the_open_dialog(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, dismissed: bool
    ):
        dialog = self._open(gui_with_ui, fake_page, [ENTRY_SMALL], FakePlatformAdapter(), dry_run=True)
        dialog.actions[-1].on_click(None)
        scheduled = fake_page.run_task.call_args
        clean, *arguments = scheduled.args
        stages: list[str] = []
        release = asyncio.Event()

        async def complete_after_progress(worker: Callable[[], None]) -> None:
            if not dismissed:
                await release.wait()
            else:
                await asyncio.sleep(0.05)
            worker()

        def observe_update(updated: ft.AlertDialog) -> None:
            assert_that(updated).is_same_as(dialog)
            if t("preview_running") in _shown_text(dialog.content):
                stages.append("progress")
                release.set()
            else:
                stages.append("result")

        if dismissed:
            gui_with_ui._close_dialog()
        with (
            patch("steamcleaner.ui.gui.app._PREVIEW_PROGRESS_DELAY", 0.01),
            patch("steamcleaner.ui.gui.app.asyncio.to_thread", side_effect=complete_after_progress),
            patch.object(CleanEngine, "clean", return_value=CleanStats()),
            patch.object(fake_page, "update", side_effect=observe_update),
        ):
            run_bounded(clean(*arguments, **scheduled.kwargs))

        assert_that(stages).is_equal_to([] if dismissed else ["progress", "result"])
        assert_that(gui_with_ui._cleaning).is_false()


class TestConfirmClean:
    def test_sets_cleaning_flag(self, gui: SteamCleanerGUI):
        gui._confirm_clean([ENTRY_SMALL], use_trash=True, for_good=frozenset())
        assert_that(gui._cleaning).is_true()

    def test_locks_controls(self, gui: SteamCleanerGUI):
        gui._confirm_clean([ENTRY_SMALL], use_trash=True, for_good=frozenset())
        assert_that(gui._scan_button.disabled).is_true()
        assert_that(gui._sort_menu.disabled).is_true()

    def test_triggers_clean_task(self, gui: SteamCleanerGUI, fake_page: MagicMock):
        gui._confirm_clean([ENTRY_SMALL], use_trash=False, for_good=frozenset({ENTRY_SMALL.path}))
        fake_page.run_task.assert_called_once_with(
            gui._clean_task, [ENTRY_SMALL], False, frozenset({ENTRY_SMALL.path}), False
        )


# test reads protected GUI members
# noinspection PyProtectedMember
class TestCleanTaskKeepsWhatItDidNotRemove:
    def test_entry_the_clean_left_where_it_was_stays_listed_and_selected(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path
    ):
        entries = []
        for name in ("refused", "removed", "untouched"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "setup.exe").write_bytes(b"x" * 2048)
            entries.append(
                JunkEntry(
                    path=tmp_path / name, category=JunkCategory.SHADER_CACHE, size_bytes=2048, client_name="Custom"
                )
            )
        refused, removed, untouched = entries
        gui_with_ui._result = ScanResult(entries=list(entries))
        gui_with_ui._selected = {refused.path, removed.path}
        platform = FakePlatformAdapter(home_dir=tmp_path)
        platform.lose_trash_under(refused.path)
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch("steamcleaner.platform.base.send2trash", side_effect=shutil.rmtree),
            patch.object(gui_with_ui, "_refresh_list"),
        ):
            run_bounded(gui_with_ui._clean_task([refused, removed], True, frozenset()))

        assert_that(gui_with_ui._result.entries).is_equal_to([refused, untouched])
        assert_that(gui_with_ui._selected).is_equal_to({refused.path})
        assert_that(gui_with_ui._status.value).is_equal_to(t("items_remaining", count=2))
        assert_that([refused.path.exists(), removed.path.exists()]).is_equal_to([True, False])

    def test_entry_that_was_already_gone_leaves_the_list(self, gui_with_ui: SteamCleanerGUI, tmp_path: Path):
        gone = JunkEntry(
            path=tmp_path / "gone", category=JunkCategory.REDISTRIBUTABLE, size_bytes=2048, client_name="Custom"
        )
        gui_with_ui._result = ScanResult(entries=[gone])
        gui_with_ui._selected = {gone.path}
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=FakePlatformAdapter(home_dir=tmp_path)),
            patch.object(gui_with_ui, "_refresh_list"),
        ):
            run_bounded(gui_with_ui._clean_task([gone], False, frozenset()))

        assert_that(gui_with_ui._result.entries).is_empty()
        assert_that(gui_with_ui._selected).is_empty()

    def test_failed_trash_confirmation_removes_an_entry_that_disappeared(
        self, gui_with_ui: SteamCleanerGUI, tmp_path: Path
    ):
        path = tmp_path / "gone.log"
        path.write_bytes(b"log")
        entry = JunkEntry(path=path, category=JunkCategory.OLD_LOG, size_bytes=3, client_name="Custom")
        platform = FakePlatformAdapter(home_dir=tmp_path)
        platform.trash_holds_what_it_takes = False
        gui_with_ui._result = ScanResult(entries=[entry])
        gui_with_ui._selected = {path}
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch("steamcleaner.platform.base.send2trash", side_effect=lambda target: Path(target).unlink()),
        ):
            run_bounded(gui_with_ui._clean_task([entry], True, frozenset()))

        assert_that(gui_with_ui._result.entries).is_empty()
        assert_that(gui_with_ui._selected).is_empty()
        assert_that(gui_with_ui._status.value).is_equal_to(t("items_remaining", count=0))


# test reads protected GUI members
# noinspection PyProtectedMember
class TestCleanTaskChecksLeftoversAgain:
    @staticmethod
    def _make_leftover(tmp_path: Path) -> tuple[Path, JunkEntry]:
        library = tmp_path / "Steam"
        for directory_name in ("Installed Game", "Old Game"):
            game_dir = library / "steamapps" / "common" / directory_name
            game_dir.mkdir(parents=True)
            (game_dir / "data.bin").write_bytes(b"\x00" * 3000)
        write_app_manifest(library, 10, "Installed Game")
        old_game = library / "steamapps" / "common" / "Old Game"
        return library, JunkEntry(path=old_game, category=JunkCategory.LEFTOVER, size_bytes=3000, client_name="Steam")

    @staticmethod
    def _clean_for_real(gui: SteamCleanerGUI, library: Path, entry: JunkEntry) -> MagicMock:
        gui._result = ScanResult(entries=[entry])
        platform = FakePlatformAdapter(install_path=library, home_dir=library.parent)
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch("steamcleaner.platform.base.send2trash") as mock_trash,
            patch.object(gui, "_refresh_list"),
        ):
            run_bounded(gui._clean_task([entry], False, frozenset()))
        return mock_trash

    def test_leftover_nothing_has_claimed_since_the_scan_is_removed(self, gui_with_ui: SteamCleanerGUI, tmp_path: Path):
        library, leftover = self._make_leftover(tmp_path)

        mock_trash = self._clean_for_real(gui_with_ui, library, leftover)

        mock_trash.assert_not_called()
        assert_that(str(leftover.path)).does_not_exist()

    @pytest.mark.parametrize(("rescan_fails", "delete_fails"), [(False, False), (True, False), (True, True)])
    def test_two_cleanups_refresh_the_remaining_hard_link(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, rescan_fails: bool, delete_fails: bool
    ):
        library, _ = self._make_leftover(tmp_path)
        game = library / "steamapps" / "common" / "Installed Game"
        first = game / "first.dmp"
        second = game / "second.dmp"
        first.write_bytes(b"x" * 4096)
        os.link(first, second)
        locked = game / "locked.dmp"
        locked.write_bytes(b"unrelated dump")
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        found = ScanEngine(platform).scan()
        by_path = {entry.path: entry for entry in found.entries}
        first_entry, second_entry = by_path[first], by_path[second]
        entries = [first_entry, by_path[locked]] if delete_fails else [first_entry]
        gui_with_ui._result = ScanResult(entries=[second_entry, *entries])
        assert_that(second_entry.size_bytes).is_equal_to(0)
        remove = CleanEngine._delete

        def delete_unlocked(path: Path) -> None:
            if path == locked:
                raise PermissionError("locked")
            remove(path)

        with patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform):
            refresh = (
                patch.object(ScanEngine, "scan", side_effect=OSError("unreadable")) if rescan_fails else nullcontext()
            )
            with refresh, patch.object(CleanEngine, "_delete", side_effect=delete_unlocked):
                run_bounded(gui_with_ui._clean_task(entries, False, frozenset()))
            if rescan_fails:
                assert_that([entry.path for entry in gui_with_ui._result.entries]).contains(second)
                if delete_fails:
                    dialog = fake_page.show_dialog.call_args.args[0]
                    assert_that(_shown_text(dialog.content)).contains(t("scan_after_cleanup"))
                    dialog.actions[0].on_click(None)
                else:
                    assert_that(gui_with_ui._status.value).is_equal_to(t("scan_after_cleanup"))
                gui_with_ui.on_scan(None)
                run_bounded(gui_with_ui._scan_task())
            remaining = next(entry for entry in gui_with_ui._result.entries if entry.path == second)
            assert_that(remaining.size_bytes).is_equal_to(4096)
            run_bounded(gui_with_ui._clean_task([remaining], False, frozenset()))

        assert_that(first).does_not_exist()
        assert_that(second).does_not_exist()

    @pytest.mark.skipif(sys.platform == "darwin", reason="Requires a native backup publisher")
    @pytest.mark.parametrize(
        ("copy_whole_folder", "late_error"),
        [
            pytest.param(False, False, id="selected-paths"),
            pytest.param(True, False, id="whole-folder"),
            pytest.param(False, True, id="error-after-cancel"),
        ],
    )
    def test_optional_save_archive_creates_a_copy_without_cleaning(
        self,
        gui_with_ui: SteamCleanerGUI,
        fake_page: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        copy_whole_folder: bool,
        late_error: bool,
    ):
        library, leftover = self._make_leftover(tmp_path)
        save = leftover.path / "save.dat"
        save.write_bytes(b"player data")
        checksum = sha256(save.read_bytes()).hexdigest()
        gui_with_ui._result = ScanResult(entries=[leftover])
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        if copy_whole_folder:
            write_steam_appinfo(library / "appcache", {42: steam_appinfo_payload("Old Game", "Old Game on Steam")})

        with patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform):
            run_bounded(gui_with_ui._review_saves(leftover))
            dialog = fake_page.show_dialog.call_args.args[0]
            folder, app_id, whole_folder, paths, approved, error, *_ = dialog.content.controls
            submit = dialog.actions[1]
            assert_that(dialog.scrollable).is_true()
            assert_that(dialog.content.scroll).is_none()
            assert_that(folder).is_instance_of(ft.ExpansionTile)
            assert_that(folder.title.value).is_equal_to("Old Game")
            assert_that(folder.expanded).is_false()
            assert_that(folder.maintain_state).is_false()
            (path_details,) = folder.controls
            scroll, copy_button = path_details.controls
            (path_text,) = scroll.controls
            assert_that(scroll.scroll).is_equal_to(ft.ScrollMode.AUTO)
            assert_that(path_text.value).is_equal_to(str(leftover.path))
            assert_that(path_text.max_lines).is_equal_to(1)
            assert_that(copy_button.tooltip).is_equal_to(t("copy_path"))
            with (
                patch.object(gui_with_ui, "_copy_path") as copy_path,
                patch.object(gui_with_ui, "_open_in_explorer") as open_folder,
            ):
                copy_button.on_click(None)
                folder.trailing.on_click(None)
                copy_path.assert_called_once_with(leftover.path, copy_button.badge)
                open_folder.assert_called_once_with(leftover.path)
            assert_that(paths.value).is_equal_to("save.dat")
            paths.value = ""
            paths.on_change(MagicMock(control=paths))
            assert_that(approved.disabled).is_true()
            paths.value = "save.dat"
            paths.on_change(MagicMock(control=paths))
            assert_that(approved.disabled).is_false()
            assert_that(submit.disabled).is_true()
            run_bounded(submit.on_click(None))
            assert_that(gui_with_ui._dialog).is_same_as(dialog)

            if copy_whole_folder:
                assert_that(app_id.value).is_equal_to("42")
                assert_that(app_id.helper).is_equal_to(t("steam_app_id_suggestion", game="Old Game on Steam"))
            else:
                assert_that(app_id.value).is_empty()
                assert_that(app_id.helper).is_equal_to(t("steam_app_id_hint"))
                approved.value = True
                approved.on_change(MagicMock(control=approved))
                assert_that(submit.disabled).is_true()
                app_id.value = "invalid"
                app_id.on_change(MagicMock(control=app_id))
                approved.value = True
                approved.on_change(MagicMock(control=approved))
                run_bounded(submit.on_click(None))
                assert_that(app_id.error).is_equal_to(t("steam_app_id_invalid"))
                assert_that(gui_with_ui._dialog).is_same_as(dialog)
                app_id.value = "42"
                app_id.on_change(MagicMock(control=app_id))
                assert_that(error.visible).is_false()
                assert_that(submit.disabled).is_true()
            approved.value = True
            approved.on_change(MagicMock(control=approved))

            if copy_whole_folder:
                whole_folder.value = True
                whole_folder.on_change(MagicMock(control=whole_folder))
                assert_that(paths.visible).is_false()
                assert_that(approved.value).is_false()
                assert_that(submit.disabled).is_true()
                run_bounded(submit.on_click(None))
                assert_that(gui_with_ui._dialog).is_same_as(dialog)
                approved.value = True
                approved.on_change(MagicMock(control=approved))

            assert_that(submit.disabled).is_false()
            entered = threading.Event()
            release = threading.Event()
            backup = SaveBackupStore.backup

            def write_backup(store, *arguments):
                entered.set()
                assert_that(release.wait(4)).is_true()
                return backup(store, *arguments)

            persist = gui_with_ui._back_up_saves

            async def finish_backup(plan):
                await persist(plan)
                if late_error:
                    raise RuntimeError("Post-write update failed")

            async def confirm_backup():
                click = asyncio.create_task(submit.on_click(None))
                try:
                    assert_that(await asyncio.to_thread(entered.wait, 2)).is_true()
                    await submit.on_click(None)
                    click.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await click
                    assert_that(gui_with_ui._cleaning).is_true()
                finally:
                    release.set()
                    await asyncio.gather(click, return_exceptions=True)
                    if gui_with_ui._confirmed_backup_tasks:
                        await asyncio.wait(gui_with_ui._confirmed_backup_tasks)

            with (
                patch.object(gui_with_ui, "_back_up_saves", side_effect=finish_backup) as create_backup,
                patch.object(SaveBackupStore, "backup", autospec=True, side_effect=write_backup),
            ):
                run_bounded(confirm_backup())
                create_backup.assert_awaited_once()
                (plan,) = create_backup.await_args_list[0].args
            assert_that(gui_with_ui._confirmed_backup_tasks).is_empty()
            if late_error:
                messages = [record.message for record in caplog.records if record.exc_info]
                assert_that(messages).is_equal_to(["Could not complete a confirmed save backup"])
                assert_that(caplog.text).contains("Post-write update failed")
            expected_files = {"data.bin", "save.dat"} if copy_whole_folder else {"save.dat"}
            assert_that({file.resolved_path.name for file in plan.files}).is_equal_to(expected_files)
            assert_that(gui_with_ui._notice.value).is_equal_to(t("save_backup_created"))
            gui_with_ui._close_dialog()
            fake_page.show_dialog.reset_mock()
            run_bounded(gui_with_ui._back_up_saves(plan))
            fake_page.show_dialog.assert_called_once()
            notice = fake_page.show_dialog.call_args.args[0]
            assert_that(notice).is_instance_of(ft.AlertDialog)
            assert_that(notice.title.value).is_equal_to(t("save_backup_unchanged"))
            assert_that(gui_with_ui._dialog).is_same_as(notice)
            (close,) = notice.actions
            assert_that(close.content).is_equal_to(t("close"))
            fake_page.pop_dialog.reset_mock()
            close.on_click(None)
            close.on_click(None)
            fake_page.pop_dialog.assert_called_once()
            assert_that(gui_with_ui._dialog).is_none()

        assert_that(sha256(save.read_bytes()).hexdigest()).is_equal_to(checksum)
        assert_that(gui_with_ui._notice.value).is_equal_to(t("save_backup_unchanged"))
        assert_that(SaveBackupStore.for_user(platform).archives()).is_length(1)

        reinstalled = library / "steamapps" / "common" / "New Location"
        existing = reinstalled / "data.bin"
        with patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform):
            run_bounded(gui_with_ui._show_save_backups())
            dialog = fake_page.show_dialog.call_args.args[0]
            times_opened = fake_page.show_dialog.call_count
            (row,) = dialog.content.controls
            row.trailing.controls[0].on_click(None)
            preview, *arguments = fake_page.run_task.call_args.args
            fake_page.update.reset_mock()
            run_bounded(preview(*arguments))
            notice, row = dialog.content.controls
            assert_that(notice.value).is_equal_to(t("restore_install_required", game="Old Game"))
            assert_that(notice.color).is_equal_to(ft.Colors.ON_SURFACE_VARIANT)
            assert_that(gui_with_ui._dialog is dialog).is_true()
            assert_that([call.args for call in fake_page.update.call_args_list]).is_equal_to([(dialog,), (dialog,)])
            assert_that(gui_with_ui._scan_button.disabled).is_false()
            assert_that(gui_with_ui._results_list.opacity).is_equal_to(1)

            reinstalled.mkdir()
            write_app_manifest(library, 42, reinstalled.name)
            if copy_whole_folder:
                existing.write_bytes(b"current installation data")
            old_close = dialog.actions[0].on_click
            row.trailing.controls[0].on_click(None)
            preview, *arguments = fake_page.run_task.call_args.args
            run_bounded(preview(*arguments))
            assert_that(dialog.title.value).is_equal_to(t("restore_saves"))
            assert_that(_shown_text(dialog.content)).contains(str(reinstalled.resolve()), t("restore_conflict_hint"))
            assert_that(reinstalled / "save.dat").does_not_exist()
            fake_page.update.reset_mock()
            run_bounded(preview(*arguments))
            fake_page.update.assert_not_called()
            assert_that(dialog.title.value).is_equal_to(t("restore_saves"))
            old_close(None)
            assert_that(gui_with_ui._dialog is dialog).is_true()
            old_restore = dialog.actions[1].on_click
            dialog.actions[0].on_click(None)
            assert_that(dialog.title.value).is_equal_to(t("save_backups"))
            fake_page.run_task.reset_mock()
            old_restore(None)
            fake_page.run_task.assert_not_called()
            (row,) = dialog.content.controls
            row.trailing.controls[0].on_click(None)
            preview, *arguments = fake_page.run_task.call_args.args
            run_bounded(preview(*arguments))
            assert_that(fake_page.show_dialog.call_count).is_equal_to(times_opened)
            dialog.actions[1].on_click(None)
            restore, *arguments = fake_page.run_task.call_args.args
            assert_that(dialog.actions[0].disabled).is_true()
            dialog.actions[0].on_click(None)
            assert_that(dialog.title.value).is_equal_to(t("restore_saves"))
            run_bounded(restore(*arguments))
        assert_that(sha256((reinstalled / "save.dat").read_bytes()).hexdigest()).is_equal_to(checksum)
        if copy_whole_folder:
            assert_that(existing.read_bytes()).is_equal_to(b"current installation data")
        else:
            assert_that(existing).does_not_exist()
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("save_restore_result", restored=1, conflicts=int(copy_whole_folder))
        )

    @pytest.mark.skipif(sys.platform == "darwin", reason="Requires a native backup publisher")
    @pytest.mark.parametrize(
        ("metadata_missing", "same_name"),
        [(False, False), (True, False), (True, True)],
        ids=["verified", "metadata-lost", "metadata-lost-same-folder"],
    )
    def test_legacy_archive_requires_confirmation_of_the_verified_replacement_app_id(
        self,
        gui_with_ui: SteamCleanerGUI,
        fake_page: MagicMock,
        tmp_path: Path,
        metadata_missing: bool,
        same_name: bool,
    ):
        library, leftover = self._make_leftover(tmp_path)
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        store = SaveBackupStore.for_user(platform)
        source = locate_entry(leftover.path)
        assert_that(store.backup(store.review(source).approve("41", "."), source)).is_true()
        common = leftover.path.parent
        wrong = common / "Unrelated"
        correct = leftover.path if same_name else common / "Verified Game"
        if same_name:
            leftover.path.rename(common / "Original files")
        wrong.mkdir()
        correct.mkdir()
        write_app_manifest(library, 41, wrong.name)
        write_app_manifest(library, 42, correct.name)
        appinfo = write_steam_appinfo(library / "appcache", {42: steam_appinfo_payload(leftover.path.name)})

        with patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform):
            run_bounded(gui_with_ui._show_save_backups())
            dialog = fake_page.show_dialog.call_args.args[0]
            dialog.content.controls[0].trailing.controls[0].on_click(None)
            preview, *arguments = fake_page.run_task.call_args.args
            run_bounded(preview(*arguments))
            assert_that(dialog.actions[1].disabled).is_true()
            assert_that(_shown_text(dialog.content)).contains(str(correct))
            checkbox = dialog.content.controls[-1]
            assert_that(checkbox.label).is_equal_to(t("restore_review_app_id", original=41, detected=42))
            checkbox.value = True
            checkbox.on_change(ft.Event(control=checkbox, name="change"))
            if metadata_missing:
                appinfo.unlink()
            dialog.actions[1].on_click(None)
            task, *arguments = fake_page.run_task.call_args.args
            run_bounded(task(*arguments))

        assert_that(wrong / "data.bin").does_not_exist()
        assert_that((correct / "data.bin").exists()).is_equal_to(not metadata_missing)
        if metadata_missing:
            assert_that(gui_with_ui._notice.value).is_equal_to(t("backup_target_mismatch"))

    @pytest.mark.parametrize(
        ("outcome", "dismiss_early"),
        [
            ("loaded", False),
            ("loaded", True),
            ("error", False),
            ("error", True),
            ("crash", False),
            ("crash", True),
            ("form_crash", False),
        ],
    )
    def test_backup_preparation_updates_only_the_open_dialog(
        self,
        gui_with_ui: SteamCleanerGUI,
        fake_page: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        outcome: str,
        dismiss_early: bool,
    ):
        gui = gui_with_ui
        library, leftover = self._make_leftover(tmp_path)
        gui._result.entries = [leftover]
        gui._selected = {leftover.path}
        gui._refresh_list()
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        fake_page.update.reset_mock()
        entered = threading.Event()
        release = threading.Event()
        loader = SaveBackupStore.review

        def background():
            return (
                gui._scan_button.disabled,
                gui._clean_button.disabled,
                gui._save_backups_button.disabled,
                gui._filter_menu.disabled,
                gui._status.value,
                gui._results_list.opacity,
                gui._progress.opacity,
            )

        previous = background()
        assert_that(gui._clean_button.disabled).is_false()

        def blocked_load(store, *arguments):
            entered.set()
            release.wait(4)
            if outcome == "error":
                raise OSError("Game folder unavailable")
            if outcome == "crash":
                raise RuntimeError("Review failed unexpectedly")
            return loader(store, *arguments)

        async def test_request():
            job = asyncio.create_task(gui._review_saves(leftover))
            try:
                assert_that(await asyncio.to_thread(entered.wait, 2)).is_true()
                dialog = fake_page.show_dialog.call_args.args[0]
                cancel_loading = dialog.actions[0].on_click
                assert_that(dialog.content.controls[0].controls[0]).is_instance_of(ft.ProgressRing)
                assert_that(dialog.content.controls[0].controls[1].value).is_equal_to(t("preparing_save_backup"))
                await gui._review_saves(leftover)
                assert_that(background()).is_equal_to(previous)
                fake_page.show_dialog.assert_called_once()
                fake_page.update.assert_not_called()
                if dismiss_early:
                    cancel_loading(None)
            finally:
                release.set()
                await job

            if dismiss_early or outcome in {"crash", "form_crash"}:
                assert_that(gui._dialog).is_none()
                fake_page.update.assert_not_called()
                fake_page.pop_dialog.assert_called_once()
            else:
                assert_that(gui._dialog is dialog).is_true()
                fake_page.update.assert_called_once_with(dialog)
                if outcome == "error":
                    assert_that(dialog.content.controls[0].value).is_equal_to(
                        t("save_backup_error", error="Game folder unavailable")
                    )
                else:
                    assert_that(dialog.content.controls[1]).is_instance_of(ft.TextField)
                    cancel_loading(None)
                    assert_that(gui._dialog is dialog).is_true()

        form = (
            patch.object(gui, "_show_saves_form", side_effect=RuntimeError("Review failed unexpectedly"))
            if outcome == "form_crash"
            else nullcontext()
        )
        with (
            form,
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch.object(SaveBackupStore, "review", autospec=True, side_effect=blocked_load) as load,
        ):
            run_bounded(test_request())
        load.assert_called_once()
        fake_page.show_dialog.assert_called_once()
        assert_that(background()).is_equal_to(previous)
        if outcome in {"crash", "form_crash"}:
            assert_that(caplog.text).contains("Could not prepare the save backup dialog", "Review failed unexpectedly")

    @pytest.mark.parametrize("cancel_mode", ["dialog", "task", "dialog_then_task", "transition_error"])
    def test_backup_preparation_skips_cancelled_reads_waiting_for_a_worker(
        self,
        gui_with_ui: SteamCleanerGUI,
        fake_page: MagicMock,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        cancel_mode: str,
    ):
        gui = gui_with_ui
        library, leftover = self._make_leftover(tmp_path)
        next_game = leftover.path.parent / "Another Game"
        next_game.mkdir()
        (next_game / "save.dat").write_bytes(b"save data")
        next_entry = JunkEntry(path=next_game, category=JunkCategory.LEFTOVER, size_bytes=10, client_name="Steam")
        gui._result.entries = [leftover, next_entry]
        platform = FakePlatformAdapter(install_path=library, home_dir=tmp_path)
        entered = threading.Event()
        release = threading.Event()
        review = SaveBackupStore.review

        def review_game(store, location):
            if location.resolved_path == leftover.path:
                entered.set()
                release.wait(4)
            return review(store, location)

        async def test_request():
            jobs = [asyncio.create_task(gui._review_saves(leftover))]
            try:
                assert_that(await asyncio.to_thread(entered.wait, 2)).is_true()
                if cancel_mode != "task":
                    fake_page.show_dialog.call_args.args[0].actions[0].on_click(None)
                if cancel_mode in {"task", "dialog_then_task"}:
                    reader = jobs.pop()
                    reader.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await reader
                assert_that(gui._dialog).is_none()
                jobs.append(asyncio.create_task(gui._review_saves(leftover)))
                await asyncio.sleep(0)
                fake_page.show_dialog.call_args.args[0].actions[0].on_click(None)
                jobs.append(asyncio.create_task(gui._review_saves(next_entry)))
                await asyncio.sleep(0)
                waiting = fake_page.show_dialog.call_args.args[0].content.controls[0].controls[1]
                assert_that(waiting.value).is_equal_to(t("waiting_for_save_review"))
                assert_that(load.call_count).is_equal_to(1)
                if cancel_mode == "transition_error":
                    fake_page.update.side_effect = RuntimeError("Progress update failed")
            finally:
                release.set()
                await asyncio.gather(*jobs)
            if cancel_mode == "transition_error":
                assert_that(gui._dialog).is_none()
                assert_that(caplog.text).contains("Progress update failed")
                return
            dialog = fake_page.show_dialog.call_args.args[0]
            assert_that(gui._dialog).is_same_as(dialog)
            assert_that(dialog.content.controls[0].title.value).is_equal_to(next_game.name)

        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch.object(SaveBackupStore, "review", autospec=True, side_effect=review_game) as load,
        ):
            run_bounded(test_request())

        expected = [leftover.path] if cancel_mode == "transition_error" else [leftover.path, next_game]
        assert_that([call.args[1].resolved_path for call in load.call_args_list]).is_equal_to(expected)

    def test_backup_preparation_can_be_dismissed_before_the_worker_runs(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path
    ):
        _, leftover = self._make_leftover(tmp_path)
        gui_with_ui._result.entries = [leftover]

        async def test_request():
            job = asyncio.create_task(gui_with_ui._review_saves(leftover))
            await asyncio.sleep(0)
            fake_page.show_dialog.call_args.args[0].actions[0].on_click(None)
            await job

        with patch("steamcleaner.ui.gui.app.create_adapter") as adapter:
            run_bounded(test_request())

        adapter.assert_not_called()
        assert_that(gui_with_ui._dialog).is_none()

    def test_save_backups_starts_a_fresh_read_after_a_cancelled_waiter(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path
    ):
        gui = gui_with_ui
        entered = threading.Event()
        release = threading.Event()
        platform = FakePlatformAdapter(home_dir=tmp_path)
        fake_page.update.reset_mock()

        def blocked_read(_store):
            entered.set()
            release.wait(4)
            return [], []

        async def cancel_and_retry():
            waiting = asyncio.create_task(gui._show_save_backups())
            try:
                assert_that(await asyncio.to_thread(entered.wait, 2)).is_true()
                pending = gui._backups_task
                assert pending is not None
                dialog = fake_page.show_dialog.call_args.args[0]
                dialog.on_dismiss(MagicMock(control=dialog))
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
            finally:
                release.set()

            await pending
            assert_that(gui._backups_task).is_none()
            fake_page.update.assert_not_called()
            await gui._show_save_backups()

        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch.object(SaveBackupStore, "catalog", autospec=True, side_effect=blocked_read) as load,
        ):
            run_bounded(cancel_and_retry())
        assert_that(load.call_count).is_equal_to(2)
        assert_that(fake_page.show_dialog.call_count).is_equal_to(2)

    @pytest.mark.parametrize("failed", [False, True], ids=["empty", "error"])
    def test_save_backups_loads_inside_the_dialog_and_reuses_a_pending_read_after_reopening(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, failed: bool
    ):
        gui = gui_with_ui
        platform = FakePlatformAdapter(home_dir=tmp_path)
        previous_status = gui._status.value
        entered = threading.Event()
        release = threading.Event()
        fake_page.update.reset_mock()

        def blocked_load(_store):
            entered.set()
            release.wait(4)
            if failed:
                raise OSError("Archive directory is unavailable")
            return [], []

        async def open_and_reopen():
            first = asyncio.create_task(gui._show_save_backups())
            second = None
            try:
                assert_that(await asyncio.to_thread(entered.wait, 2)).is_true()
                original = fake_page.show_dialog.call_args.args[0]
                assert_that(original.content.controls[0].controls[0]).is_instance_of(ft.ProgressRing)
                assert_that(original.content.controls[0].controls[1].value).is_equal_to(t("loading_save_backups"))
                assert_that(gui._scan_button.disabled).is_false()
                assert_that(gui._save_backups_button.disabled).is_false()
                assert_that(gui._results_list.opacity).is_equal_to(1)
                assert_that(gui._progress.opacity).is_equal_to(0)
                assert_that(gui._status.value).is_equal_to(previous_status)
                await gui._show_save_backups()
                fake_page.show_dialog.assert_called_once()
                fake_page.update.assert_not_called()

                original.actions[0].on_click(None)
                second = asyncio.create_task(gui._show_save_backups())
                await asyncio.sleep(0)
                reopened = fake_page.show_dialog.call_args.args[0]
                assert_that(reopened is original).is_false()
            finally:
                release.set()
                await first
                if second is not None:
                    await second

            fake_page.update.assert_called_once_with(reopened)
            assert_that(gui._dialog is reopened).is_true()
            assert_that(len(reopened.content.controls)).is_equal_to(1 if failed else 2)
            expected = (
                t("save_backup_error", error="Archive directory is unavailable") if failed else t("no_save_backups")
            )
            assert_that(reopened.content.controls[0].value).is_equal_to(expected)
            assert_that(gui._backups_task).is_none()

        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch.object(SaveBackupStore, "catalog", autospec=True, side_effect=blocked_load) as load,
        ):
            run_bounded(open_and_reopen())
        load.assert_called_once()

    @pytest.mark.parametrize("outcome", ["trash", "refused", "unverified"])
    def test_backup_removal_confirms_each_action(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, outcome: str
    ):
        gui = gui_with_ui
        path = tmp_path / "fixture.zip"
        path.write_bytes(b"fixture")
        archive = SaveArchive(
            location=locate_entry(path), app_id=42, game="Game", saved_at=datetime(2026, 11, 28, tzinfo=UTC)
        )
        listed = [archive]

        def remove_archive(_store, _archive, *, permanent: bool, dry_run: bool):
            assert_that(dry_run).is_false()
            if outcome == "refused" and not permanent:
                raise BackupTrashRefusedError(archive)
            listed.clear()
            if outcome == "unverified":
                raise TrashRefusedError("The fixture trash did not return the archive")

        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=FakePlatformAdapter(home_dir=tmp_path)),
            patch.object(SaveBackupStore, "archives", side_effect=lambda: list(listed)),
            patch.object(SaveBackupStore, "catalog", side_effect=lambda: (list(listed), [])),
            patch.object(SaveBackupStore, "remove_archive", autospec=True, side_effect=remove_archive) as remove,
        ):
            run_bounded(gui._show_save_backups())
            dialog = fake_page.show_dialog.call_args.args[0]
            (row,) = dialog.content.controls
            assert_that(row.trailing.controls[0].content).is_equal_to("Restore")
            assert_that(row.subtitle.tooltip).is_none()
            row.trailing.controls[1].on_click(None)
            assert_that(dialog.title.value).is_equal_to(t("trash_backup_title"))
            remove.assert_not_called()
            dialog.actions[0].on_click(None)
            assert_that(dialog.title.value).is_equal_to(t("save_backups"))
            remove.assert_not_called()

            dialog.content.controls[0].trailing.controls[1].on_click(None)
            first_submit = dialog.actions[1].on_click
            first_submit(None)
            task, *arguments = fake_page.run_task.call_args.args
            run_bounded(task(*arguments))
            assert_that([call.kwargs["permanent"] for call in remove.call_args_list]).is_equal_to([False])
            if outcome == "refused":
                assert_that(dialog.title.value).is_equal_to(t("delete_backup_title"))
                assert_that(dialog.actions[1].content).is_equal_to(t("delete_permanently"))
                fake_page.run_task.reset_mock()
                first_submit(None)
                fake_page.run_task.assert_not_called()
                dialog.actions[1].on_click(None)
                task, *arguments = fake_page.run_task.call_args.args
                run_bounded(task(*arguments))

            assert_that([call.args[1] for call in remove.call_args_list]).contains_only(archive)
            assert_that([call.kwargs["permanent"] for call in remove.call_args_list]).is_equal_to(
                [False, True] if outcome == "refused" else [False]
            )
            expected = {
                "trash": t("backup_moved_to_trash"),
                "refused": t("backup_deleted"),
                "unverified": t("save_backup_error", error="The fixture trash did not return the archive"),
            }[outcome]
            assert_that([control.value for control in dialog.content.controls]).is_equal_to(
                [expected, t("no_save_backups"), t("first_backup_hint")]
            )
            assert_that(gui._dialog is dialog).is_true()
            assert_that(gui._scan_button.disabled).is_false()
            assert_that(gui._results_list.opacity).is_equal_to(1)

    @pytest.mark.parametrize("warned", [True, False], ids=["warned", "not-warned"])
    def test_item_the_trash_would_not_keep_is_deleted_for_good_only_when_the_dialog_said_so(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path, warned: bool
    ):
        junk = tmp_path / "redist"
        junk.mkdir()
        (junk / "setup.exe").write_bytes(b"x" * 2048)
        entry = JunkEntry(path=junk, category=JunkCategory.SHADER_CACHE, size_bytes=2048, client_name="Custom")
        gui_with_ui._result = ScanResult(entries=[entry])
        platform = FakePlatformAdapter(home_dir=tmp_path)
        platform.lose_trash_under(tmp_path)
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch("steamcleaner.platform.base.send2trash") as mock_trash,
            patch.object(gui_with_ui, "_refresh_list"),
        ):
            run_bounded(gui_with_ui._clean_task([entry], True, frozenset({junk} if warned else ())))

        mock_trash.assert_not_called()
        assert_that(junk.exists()).is_equal_to(not warned)
        if warned:
            assert_that(gui_with_ui._notice.value).is_equal_to(
                t("cleanup_summary", freed="2.0 KiB", recycled="0 B", skipped=0, failed=0)
            )
        else:
            dialog = fake_page.show_dialog.call_args[0][0]
            assert_that(_shown_text(dialog.content)).contains(f"Skipped, the trash would not keep it: {junk}")

    def test_file_selected_with_the_folder_that_holds_it_meets_the_fate_the_dialog_showed(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path
    ):
        folder = tmp_path / "Big"
        folder.mkdir()
        (folder / "data.bin").write_bytes(b"x" * 5000)
        (folder / "crash.dmp").write_bytes(b"x" * 100)
        entries = [
            JunkEntry(
                path=folder / "crash.dmp", category=JunkCategory.CRASH_DUMP, size_bytes=100, client_name="Custom"
            ),
            JunkEntry(path=folder, category=JunkCategory.SHADER_CACHE, size_bytes=5100, client_name="Custom"),
        ]
        platform = FakePlatformAdapter(home_dir=tmp_path)
        platform.trash_capacity = 1000
        gui_with_ui._result = ScanResult(entries=entries)
        gui_with_ui._selected = {entry.path for entry in entries}
        with (
            patch("steamcleaner.ui.gui.app.create_adapter", return_value=platform),
            patch(
                "steamcleaner.ui.gui.app.get_value",
                side_effect=lambda _section, key, default: "true" if key == "use_trash" else default,
            ),
            patch("steamcleaner.platform.base.send2trash") as mock_trash,
            patch.object(gui_with_ui, "_refresh_list"),
        ):
            gui_with_ui._on_clean(None)
            dialog = fake_page.show_dialog.call_args[0][0]
            dialog.actions[-1].on_click(None)
            task, *arguments = fake_page.run_task.call_args[0]
            run_bounded(task(*arguments))

        assert_that(dialog.actions[-1].content).is_equal_to("Allow permanent deletion")
        assert_that(_shown_text(dialog.content)).contains(str(folder), str(folder / "crash.dmp"), t("no_trash_warning"))
        mock_trash.assert_not_called()
        assert_that(str(folder)).does_not_exist()
        assert_that(gui_with_ui._notice.value).is_equal_to(
            t("cleanup_summary", freed="5.0 KiB", recycled="0 B", skipped=0, failed=0)
        )

    def test_leftover_a_game_was_installed_into_after_the_scan_is_kept(
        self, gui_with_ui: SteamCleanerGUI, fake_page: MagicMock, tmp_path: Path
    ):
        library, leftover = self._make_leftover(tmp_path)
        write_app_manifest(library, 20, "Old Game")

        self._clean_for_real(gui_with_ui, library, leftover)

        assert_that(str(leftover.path / "data.bin")).exists()
        dialog = fake_page.show_dialog.call_args[0][0]
        assert_that(_shown_text(dialog.content)).contains(f"Skipped, no longer confirmed as junk: {leftover.path}")
