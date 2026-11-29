import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from assertpy import assert_that
from filelock import FileLock, Timeout

from steamcleaner.app import _claim_profile, main
from steamcleaner.ui.gui.app import _watch_activation

if TYPE_CHECKING:
    from pathlib import Path


def test_second_launch_requests_activation_and_only_one_gui_runs(tmp_path: Path):
    profile = tmp_path / "profile"
    first_started = Event()
    first_may_exit = Event()
    acknowledged = Event()

    def serve(activation: Path):
        assert_that(activation).is_equal_to(profile / "activate")
        if first_started.is_set():
            return
        first_started.set()
        for _ in range(500):
            if activation.exists():
                activation.unlink()
                acknowledged.set()
                break
            first_may_exit.wait(0.01)
        assert_that(first_may_exit.wait(timeout=5)).is_true()

    with (
        patch("steamcleaner.app.config_dir", return_value=profile),
        patch("steamcleaner.app.setup_logging"),
        patch("steamcleaner.app.run_gui", side_effect=serve) as run_gui,
        ThreadPoolExecutor(1) as worker,
    ):
        first = worker.submit(main)
        try:
            assert_that(first_started.wait(timeout=5)).is_true()
            main()
            run_gui.assert_called_once()
            assert_that(acknowledged.wait(timeout=1)).is_true()
        finally:
            first_may_exit.set()
        first.result(timeout=5)

        main()
        assert_that(run_gui.call_count).is_equal_to(2)


def test_second_launch_takes_over_when_first_exits_before_acknowledging(tmp_path: Path):
    first_started = Event()
    poll = Event()

    def serve(request: Path):
        if first_started.is_set():
            return
        first_started.set()
        for _ in range(500):
            if request.exists():
                return
            poll.wait(0.01)

    with (
        patch("steamcleaner.app.config_dir", return_value=tmp_path),
        patch("steamcleaner.app.setup_logging"),
        patch("steamcleaner.app.run_gui", side_effect=serve) as run_gui,
        ThreadPoolExecutor(1) as worker,
    ):
        first = worker.submit(main)
        assert_that(first_started.wait(timeout=5)).is_true()
        main()
        first.result(timeout=5)

    assert_that(run_gui.call_count).is_equal_to(2)


def test_unacknowledged_activation_exits_with_explicit_error(tmp_path: Path):
    with (
        FileLock(tmp_path / "instance.lock"),
        patch("steamcleaner.app.config_dir", return_value=tmp_path),
        patch("steamcleaner.app.run_gui") as run_gui,
        pytest.raises(SystemExit, match="did not acknowledge"),
    ):
        main()

    run_gui.assert_not_called()


def test_checks_the_lock_once_more_after_acknowledgement():
    lock = MagicMock()
    request = MagicMock()
    lock.acquire.side_effect = [Timeout("profile"), Timeout("profile"), None]
    request.exists.side_effect = [True, False]

    assert_that(_claim_profile(lock, request)).is_true()
    assert_that(lock.acquire.call_count).is_equal_to(3)


def test_activation_request_is_retried_after_a_transient_window_error(tmp_path: Path):
    request = tmp_path / "activate"
    request.touch()
    page = MagicMock()
    page.window.to_front = AsyncMock(side_effect=[RuntimeError("window not ready"), None])

    with (
        patch("steamcleaner.ui.gui.app.asyncio.sleep", side_effect=[None, asyncio.CancelledError]),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(_watch_activation(page, request))

    assert_that(page.window.to_front.await_count).is_equal_to(2)
    assert_that(request).does_not_exist()
