import time
from typing import TYPE_CHECKING

from filelock import FileLock, Timeout

from steamcleaner.ui.gui.app import run_gui
from steamcleaner.utils.config import config_dir
from steamcleaner.utils.logging import setup_logging

if TYPE_CHECKING:
    from pathlib import Path


def _claim_profile(lock: FileLock, activation: Path) -> bool:
    try:
        lock.acquire()
    except Timeout:
        activation.touch()
        deadline = time.monotonic() + 2.0
        while activation.exists() and time.monotonic() < deadline:
            try:
                lock.acquire()
            except Timeout:
                time.sleep(0.05)
            else:
                return True
        try:
            lock.acquire()
        except Timeout:
            if activation.exists():
                raise SystemExit("SteamCleaner did not acknowledge the request to restore its window") from None
            return False
    return True


def main() -> None:
    profile = config_dir()
    profile.mkdir(parents=True, exist_ok=True)
    activation = profile / "activate"
    lock = FileLock(profile / "instance.lock", timeout=0)
    if not _claim_profile(lock, activation):
        return
    try:
        setup_logging()
        run_gui(activation)
    finally:
        lock.release()
