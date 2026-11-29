from pathlib import Path
from tempfile import TemporaryDirectory

from assertpy import assert_that
from helpers import FakePlatformAdapter
from hypothesis import given
from hypothesis import strategies as st

from steamcleaner.models.junk import JunkCategory, JunkEntry
from steamcleaner.ui.gui.clean_review import CleanupPlan, omit_parents_of_excluded

_PATH_PARTS = st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=4).map(tuple)


def _entry(root: Path, parts: tuple[int, ...], size: int = 1) -> JunkEntry:
    return JunkEntry(
        path=root.joinpath(*map(str, parts)),
        category=JunkCategory.OLD_LOG,
        size_bytes=size,
        client_name="Test",
    )


@given(
    sizes=st.dictionaries(_PATH_PARTS, st.integers(min_value=1, max_value=40), min_size=1, max_size=16),
    trash_capacity=st.integers(min_value=0, max_value=40),
)
def test_cleanup_plan_uses_the_outermost_selected_path_in_either_input_order(
    sizes: dict[tuple[int, ...], int], trash_capacity: int
):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        entries = {parts: _entry(root, parts, size) for parts, size in sizes.items()}
        platform = FakePlatformAdapter(home_dir=root)
        platform.trash_capacity = trash_capacity
        expected_permanent = set()
        for parts, entry in entries.items():
            owner = next(parts[:length] for length in range(1, len(parts) + 1) if parts[:length] in entries)
            if sizes[owner] > trash_capacity:
                expected_permanent.add(entry.path)
        expected_recycled = {entry.path for entry in entries.values()} - expected_permanent

        for ordered in (list(entries.values()), list(reversed(entries.values()))):
            plan = CleanupPlan.create(ordered, platform, use_trash=True)
            assert_that(plan.permanent_paths).is_equal_to(expected_permanent)
            assert_that({entry.path for entry in plan.recycled}).is_equal_to(expected_recycled)


@given(selection=st.dictionaries(_PATH_PARTS, st.booleans(), max_size=18))
def test_excluded_entries_protect_their_ancestors_and_keep_other_selected_entries(
    selection: dict[tuple[int, ...], bool],
):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        included = [(parts, _entry(root, parts)) for parts, selected in selection.items() if selected]
        excluded = [parts for parts, selected in selection.items() if not selected]
        expected = [
            entry
            for parts, entry in included
            if all(len(child) <= len(parts) or child[: len(parts)] != parts for child in excluded)
        ]

        remaining = omit_parents_of_excluded(
            [entry for _, entry in included],
            [_entry(root, parts) for parts in excluded],
        )
        assert_that(remaining).is_equal_to(expected)
