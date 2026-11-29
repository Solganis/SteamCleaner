from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from helpers import FakePlatformAdapter

from steamcleaner.ui.gui.app import SteamCleanerGUI

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def platform_with_a_trash(tmp_path: Path):
    """Keep the dialogs from reading how the Recycle Bin of the machine that runs the tests is set."""
    with (
        patch("steamcleaner.ui.gui.app.create_adapter", return_value=FakePlatformAdapter(home_dir=tmp_path)),
        patch("steamcleaner.utils.config._config_path", return_value=tmp_path / "config.toml"),
    ):
        yield


@pytest.fixture
def fake_page() -> MagicMock:
    page = MagicMock()
    page.overlay = []
    page.theme_mode = None
    page.window = MagicMock()
    page.window.width = 1024
    page.window.height = 700
    page.window.left = 100
    page.window.top = 200
    page.window.min_width = 800
    page.window.min_height = 540
    page.window.visible = True
    page.window.on_event = None
    page.padding = 0
    page.add = MagicMock()
    return page


@pytest.fixture
def gui(tmp_path: Path, fake_page: MagicMock) -> SteamCleanerGUI:
    config_path = tmp_path / "config.toml"
    with patch("steamcleaner.utils.config._config_path", return_value=config_path):
        return SteamCleanerGUI(fake_page)


# test deliberately accesses a protected member
# noinspection PyProtectedMember
@pytest.fixture
def gui_with_ui(tmp_path: Path, fake_page: MagicMock) -> SteamCleanerGUI:
    config_path = tmp_path / "config.toml"
    with patch("steamcleaner.utils.config._config_path", return_value=config_path):
        instance = SteamCleanerGUI(fake_page)
        instance._build_ui()
        return instance
