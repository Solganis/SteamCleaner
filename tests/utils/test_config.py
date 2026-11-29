import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from assertpy import assert_that

from steamcleaner.utils.config import config_dir, get_list, get_value, load_config, save_value


class TestConfigDir:
    def test_win32_uses_appdata(self):
        with patch.object(sys, "platform", "win32"), patch.dict("os.environ", {"APPDATA": "/fake/appdata"}):
            result = config_dir()
            assert_that(result).is_equal_to(Path("/fake/appdata/steamcleaner"))

    def test_linux_uses_xdg(self):
        with patch.object(sys, "platform", "linux"), patch.dict("os.environ", {"XDG_CONFIG_HOME": "/fake/xdg"}):
            result = config_dir()
            assert_that(result).is_equal_to(Path("/fake/xdg/steamcleaner"))

    def test_linux_default_without_xdg(self, tmp_path: Path):
        env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
        with patch.object(sys, "platform", "linux"), patch.dict("os.environ", env, clear=True):
            result = config_dir()
            assert_that(result).is_equal_to(tmp_path / ".config" / "steamcleaner")


class TestConfig:
    @pytest.mark.parametrize("transient", [True, False])
    def test_replace_conflicts_retry_and_preserve_the_old_config_when_unresolved(self, tmp_path: Path, transient: bool):
        path = tmp_path / "config.toml"
        path.write_text('[ui]\ntheme = "light"\n', encoding="utf-8")
        replace_path = Path.replace
        attempts = []

        def replace_after_conflict(source: Path, target: Path) -> Path:
            attempts.append(target)
            if len(attempts) <= 2 or not transient:
                raise PermissionError("shared reader")
            return replace_path(source, target)

        with (
            patch("steamcleaner.utils.config._config_path", return_value=path),
            patch.object(Path, "replace", replace_after_conflict),
        ):
            save_value("ui", "theme", "dark")
            assert_that(get_value("ui", "theme")).is_equal_to("dark" if transient else "light")

        assert_that(attempts).is_equal_to([path, path, path])

    def test_saving_theme_preserves_apostrophes_and_other_toml_types(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text('[scan]\ncustom_paths = ["O\'Brien"]\nfollow = false\nmax_files = 42\n', encoding="utf-8")

        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            config = load_config()

        assert_that(config).is_equal_to(
            {"scan": {"custom_paths": ["O'Brien"], "follow": False, "max_files": 42}, "ui": {"theme": "dark"}}
        )

    def test_two_settings_writers_preserve_both_updates(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path), ThreadPoolExecutor(2) as workers:
            theme = workers.submit(save_value, "ui", "theme", "dark")
            geometry = workers.submit(save_value, "window", "left", "200")
            theme.result(timeout=5)
            geometry.result(timeout=5)
            config = load_config()

        assert_that(config).is_equal_to({"ui": {"theme": "dark"}, "window": {"left": "200"}})

    def test_failed_parse_is_not_overwritten_on_save(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        malformed = "[unclosed_section"
        path.write_text(malformed, encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")

        assert_that(path.read_text(encoding="utf-8")).is_equal_to(malformed)

    def test_undecodable_config_uses_defaults_and_is_preserved_on_save(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        original = b"[ui]\ntheme = '\xff'\n"
        path.write_bytes(original)
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            assert_that(get_value("ui", "theme", "light")).is_equal_to("light")
            save_value("ui", "theme", "dark")

        assert_that(path.read_bytes()).is_equal_to(original)

    def test_saving_into_scalar_section_preserves_the_config(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        text = 'ui = "scalar"\n'
        path.write_text(text, encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")

        assert_that(path.read_text(encoding="utf-8")).is_equal_to(text)

    def test_load_empty(self, tmp_path: Path):
        with patch("steamcleaner.utils.config._config_path", return_value=tmp_path / "missing.toml"):
            assert_that(load_config()).is_equal_to({})

    def test_load_malformed_toml_returns_empty(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text("[unclosed_section", encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            assert_that(load_config()).is_equal_to({})

    def test_save_and_load(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            assert_that(get_value("ui", "theme")).is_equal_to("dark")

    def test_save_overwrites(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            save_value("ui", "theme", "light")
            assert_that(get_value("ui", "theme")).is_equal_to("light")

    def test_get_default(self, tmp_path: Path):
        with patch("steamcleaner.utils.config._config_path", return_value=tmp_path / "missing.toml"):
            assert_that(get_value("ui", "theme", "dark")).is_equal_to("dark")

    def test_get_missing_key(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            assert_that(get_value("ui", "missing")).is_none()

    def test_multiple_sections(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            save_value("clean", "use_trash", "true")
            assert_that(get_value("ui", "theme")).is_equal_to("dark")
            assert_that(get_value("clean", "use_trash")).is_equal_to("true")

    def test_get_value_non_dict_section_returns_default(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text('broken = "not a section"\n', encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            assert_that(get_value("broken", "key", "fallback")).is_equal_to("fallback")

    def test_save_and_get_list(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("scan", "custom_paths", ["C:\\Games", "D:\\Library"])
            result = get_list("scan", "custom_paths")
            assert_that(result).is_equal_to(["C:\\Games", "D:\\Library"])

    def test_get_list_empty(self, tmp_path: Path):
        with patch("steamcleaner.utils.config._config_path", return_value=tmp_path / "missing.toml"):
            assert_that(get_list("scan", "custom_paths")).is_equal_to([])

    def test_get_value_returns_default_for_list_key(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("scan", "custom_paths", ["C:\\Games"])
            assert_that(get_value("scan", "custom_paths", "fallback")).is_equal_to("fallback")

    def test_get_list_non_dict_section(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text('broken = "not a section"\n', encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            assert_that(get_list("broken", "key")).is_equal_to([])

    def test_save_list_empty(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("scan", "custom_paths", [])
            assert_that(get_list("scan", "custom_paths")).is_equal_to([])

    def test_write_config_preserves_non_dict_section(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        path.write_text('orphan = "scalar"\n', encoding="utf-8")
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            assert_that(get_value("ui", "theme")).is_equal_to("dark")
            assert_that(get_value("orphan", "anything", "fallback")).is_equal_to("fallback")

    def test_get_list_returns_empty_for_scalar_key(self, tmp_path: Path):
        path = tmp_path / "config.toml"
        with patch("steamcleaner.utils.config._config_path", return_value=path):
            save_value("ui", "theme", "dark")
            assert_that(get_list("ui", "theme")).is_equal_to([])

    def test_save_value_logs_error_when_write_fails(self, tmp_path: Path, caplog):
        path = tmp_path / "config.toml"
        with (
            patch("steamcleaner.utils.config._config_path", return_value=path),
            patch.object(Path, "write_text", side_effect=PermissionError("read-only volume")),
            caplog.at_level(logging.ERROR, logger="steamcleaner.utils.config"),
        ):
            save_value("ui", "theme", "dark")
        assert_that(str(path)).does_not_exist()
        assert_that([record.levelno for record in caplog.records]).is_equal_to([logging.ERROR])
        assert_that(caplog.text).contains("Failed to write config")
