from typing import TYPE_CHECKING

import pytest
from assertpy import assert_that
from helpers import write_redistributable_fixture

from steamcleaner.utils.installers import redistributable_label

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("filename", "product", "label"),
    [
        ("VC_redist.x64.exe", "Microsoft Visual C++ v14 Redistributable (x64)", "Visual C++ Redistributable"),
        ("vcredist_x86.exe", "Microsoft Visual C++ 2013 Redistributable (x86)", "Visual C++ Redistributable"),
        ("DXSETUP.exe", "Microsoft DirectX Setup", "DirectX Runtime"),
        (
            "windowsdesktop-runtime-8.0.34-win-x64.exe",
            "Microsoft Windows Desktop Runtime - 8.0.34 (x64)",
            ".NET Runtime",
        ),
    ],
)
def test_identifies_executable_metadata_from_a_supported_installer(
    tmp_path: Path, filename: str, product: str, label: str
):
    sample = tmp_path / filename
    write_redistributable_fixture(sample, product=product)

    assert_that(redistributable_label(sample)).is_equal_to(label)


@pytest.mark.parametrize(
    "overrides",
    [
        {"company": "Game Studio"},
        {"product": "Microsoft Visual C++ Runtime Library"},
        {"original": "game.exe"},
        {"original": "игра.exe"},
        {"original": "DXSETUP.exe", "product": "Microsoft DirectX Setup"},
        {"executable": False},
    ],
    ids=["company", "role", "original-name", "unicode-original-name", "different-family", "dll"],
)
def test_filename_does_not_make_an_unrelated_binary_an_installer(tmp_path: Path, overrides):
    sample = tmp_path / "vc_redist.x64.exe"
    write_redistributable_fixture(sample, **overrides)

    assert_that(redistributable_label(sample)).is_none()


def test_missing_malformed_and_unsupported_files_are_kept(tmp_path: Path):
    supported_name = tmp_path / "vcredist.exe"
    assert_that(redistributable_label(supported_name)).is_none()
    supported_name.write_bytes(b"MZinvalid")
    assert_that(redistributable_label(supported_name)).is_none()
    unknown_name = tmp_path / "launcher.dll"
    write_redistributable_fixture(unknown_name, original="vcredist.exe")
    assert_that(redistributable_label(unknown_name)).is_none()


@pytest.mark.parametrize("renamed_to", ["setup.exe", "installer-payload.exe"])
def test_renamed_package_can_be_identified_by_the_original_name(tmp_path: Path, renamed_to: str):
    renamed = tmp_path / renamed_to
    write_redistributable_fixture(renamed, original="vc_redist.x64.exe")

    assert_that(redistributable_label(renamed)).is_equal_to("Visual C++ Redistributable")


@pytest.mark.parametrize(
    ("description", "label"), [("Microsoft DirectX Setup", "DirectX Runtime"), ("DirectX Library", None)]
)
def test_directx_setup_uses_its_file_description(tmp_path: Path, description: str, label: str | None):
    installer = tmp_path / "DXSETUP.exe"
    write_redistributable_fixture(installer, product="Microsoft(R) DirectX for Windows(R)", description=description)

    assert_that(redistributable_label(installer)).is_equal_to(label)
