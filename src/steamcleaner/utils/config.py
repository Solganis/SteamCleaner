import logging
import os
import sys
import time
import tomllib
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Any, Final

import tomli_w
from filelock import FileLock

if TYPE_CHECKING:
    from collections.abc import Mapping

_logger = logging.getLogger(__name__)
_CONFIG_IO: Final = Lock()


def config_dir() -> Path:
    match sys.platform:
        case "win32":
            base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        case _:
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "steamcleaner"


def _config_path() -> Path:  # pragma: no cover  # patched out in every test
    return config_dir() / "config.toml"


def load_config() -> dict[str, Any]:
    path = _config_path()
    try:
        with _CONFIG_IO:
            return _read_config(path)
    except (OSError, ValueError) as exc:
        _logger.warning("Failed to load config %s: %s", path, exc)
        return {}


def save_value(section: str, key: str, value: str | list[str]) -> None:
    save_many(section, {key: value})


def save_many(section: str, values: Mapping[str, str | list[str]]) -> None:
    path = _config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _CONFIG_IO, FileLock(path.with_suffix(".lock"), timeout=1):
            config = _read_config(path)
            table = config.setdefault(section, {})
            if not isinstance(table, dict):
                raise ValueError(f"Expected a table for {section!r}")
            table.update(values)
            _write_config(path, config)
    except (OSError, ValueError):  # fmt: skip  # cosmic-ray (parso) lacks PEP 758
        _logger.exception("Failed to write config %s", path)


def _read_config(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as config_file:
            return tomllib.load(config_file)
    except FileNotFoundError:
        return {}


def _write_config(path: Path, config: dict[str, Any]) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        staged = Path(pending.name)
    try:
        staged.write_text(tomli_w.dumps(config), encoding="utf-8")
        for _ in range(2):
            try:
                staged.replace(path)
            except PermissionError:
                time.sleep(0.05)
            else:
                return
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def get_value(section: str, key: str, default: str | None = None) -> str | None:
    config = load_config()
    section_dict = config.get(section, {})
    if isinstance(section_dict, dict):
        value = section_dict.get(key, default)
        if isinstance(value, list):
            return default
        if isinstance(value, bool):
            return str(value).lower()
        return value
    return default


def get_list(section: str, key: str) -> list[str]:
    config = load_config()
    section_dict = config.get(section, {})
    if isinstance(section_dict, dict):
        value = section_dict.get(key, [])
        if isinstance(value, list):
            return [str(item) for item in value]
    return []
