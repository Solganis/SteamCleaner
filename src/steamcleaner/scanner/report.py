from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True, kw_only=True)
class ScanSource:
    name: str
    libraries: tuple[Path, ...] = ()
    games: tuple[Path, ...] = ()
    state: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ScanProgress:
    name: str
    found: int
    installed: bool = True


@dataclass(slots=True)
class ScanReport:
    sources: list[ScanSource] = field(default_factory=list)
    issues: dict[Path, str] = field(default_factory=dict)
    current: ScanProgress | None = None

    @property
    def incomplete(self) -> bool:
        return bool(self.issues) or any(source.state in {"partial", "unavailable"} for source in self.sources)


scan_issues: ContextVar[dict[Path, str] | None] = ContextVar("scan_issues", default=None)


def record_scan_issue(path: Path, reason: str) -> None:
    if (issues := scan_issues.get()) is not None:
        issues[path] = reason
