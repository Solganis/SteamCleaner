import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import pefile

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True, slots=True, kw_only=True)
class _Redistributable:
    label: str
    filename: re.Pattern[str]
    product: re.Pattern[bytes]


_PACKAGES: Final = (
    _Redistributable(
        label="Visual C++ Redistributable",
        filename=re.compile(r"vc_?redist(?:[._-](?:x86|x64|arm|arm64))?\.exe", re.IGNORECASE),
        product=re.compile(rb"^Microsoft Visual C\+\+ .{0,60}?Redistributable\b", re.IGNORECASE),
    ),
    _Redistributable(
        label=".NET Runtime",
        filename=re.compile(
            r"(?:windowsdesktop|dotnet)-runtime-\d+\.\d+\.\d+-win-(?:x86|x64|arm64)\.exe", re.IGNORECASE
        ),
        product=re.compile(rb"^Microsoft (?:Windows Desktop|\.NET) Runtime\b", re.IGNORECASE),
    ),
    _Redistributable(
        label="DirectX Runtime",
        filename=re.compile(r"dxsetup\.exe", re.IGNORECASE),
        product=re.compile(rb"^Microsoft DirectX[- ]Setup\b", re.IGNORECASE),
    ),
)
_GENERIC_SETUP: Final = "setup.exe"
_PACKAGE_FOLDER_HINTS: Final = ("redist", "directx", "support", "installer", "prerequisites", "setup", "miles")


def _package_for(name: str) -> _Redistributable | None:
    return next((package for package in _PACKAGES if package.filename.fullmatch(name)), None)


def is_installer_candidate(path: Path, root: Path) -> bool:
    if path.suffix.lower() != ".exe":
        return False
    return (
        path.name.lower() == _GENERIC_SETUP
        or _package_for(path.name) is not None
        or any(
            hint in folder.casefold() for folder in path.relative_to(root).parts[:-1] for hint in _PACKAGE_FOLDER_HINTS
        )
    )


def redistributable_label(path: Path) -> str | None:
    """Identify a supported installer family from version resources."""
    if path.suffix.lower() != ".exe":
        return None
    expected = _package_for(path.name)
    try:
        with pefile.PE(str(path), fast_load=True) as image:
            if not image.is_exe():
                return None
            image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
            for resource in getattr(image, "FileInfo", ()):
                for block in resource:
                    for table in getattr(block, "StringTable", ()):
                        label = _label_from_version(expected, table.entries)
                        if label is not None:
                            return label
    except OSError, pefile.PEFormatError:
        return None
    return None


def _label_from_version(expected: _Redistributable | None, fields: dict[bytes, bytes]) -> str | None:
    publisher = fields.get(b"CompanyName", b"").strip().lower()
    original = fields.get(b"OriginalFilename", b"").strip()
    if publisher != b"microsoft corporation" or not original.isascii():
        return None
    package = _package_for(original.decode("ascii"))
    if package is None or (expected is not None and package is not expected):
        return None
    if any(package.product.match(fields.get(key, b"")) for key in (b"ProductName", b"FileDescription")):
        return package.label
    return None
