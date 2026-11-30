import stat
from pathlib import PurePosixPath

import pytest

from katchup.selection import resolve_selection


def test_literal_roots_are_sorted_deduplicated_and_keep_same_basenames():
    base = PurePosixPath("/srv/example")
    selection = resolve_selection(
        base,
        tuple(map(PurePosixPath, (
            "site/./assets", "site/assets/.nested", "site/assets", "/srv/other/assets",
            ".config", "brackets[1]", "ignored/child",
        ))),
        tuple(map(PurePosixPath, ("site/assets/previews", "site/assets/previews/temp", "ignored"))),
    )
    assert list(map(str, selection.roots)) == [
        "/srv/example/.config",
        "/srv/example/brackets[1]",
        "/srv/example/site/assets",
        "/srv/other/assets",
    ]
    assert list(map(str, selection.exclusions)) == [
        "/srv/example/ignored", "/srv/example/site/assets/previews",
    ]
    assert selection.contains(base / "site/assets/.nested")
    assert selection.contains(base / "brackets[1]")
    assert not selection.contains(base / "brackets1")
    assert not selection.contains(base / "site/assets/previews/temp")
    assert not selection.contains(base / "site/assets-old")


def test_whole_tree_is_default_and_exclusions_protect_just_their_subtrees():
    base = PurePosixPath("/srv/example")
    selection = resolve_selection(base, exclude=(PurePosixPath("assets"),))
    assert selection.roots == (base,)
    assert selection.contains(base / ".hidden/example")
    assert selection.contains(base / "assets-old/file")
    assert not selection.contains(base / "assets/file")
    assert resolve_selection(base, exclude=(base,)).roots == ()


def test_selected_symlink_is_a_leaf_and_link_ancestors_are_rejected(tmp_path):
    root = tmp_path / "example"
    root.mkdir()
    unselected = tmp_path / "unselected"
    unselected.mkdir()
    (unselected / "private.txt").touch()
    (root / "link").symlink_to(unselected, target_is_directory=True)
    (root / "broken").symlink_to(unselected / "absent")
    selection = resolve_selection(root, (PurePosixPath("link"), PurePosixPath("broken")))
    assert all(stat.S_ISLNK(selection.inspect_root(path).st_mode) for path in selection.roots)

    traversing = resolve_selection(root, (PurePosixPath("link/private.txt"),))
    with pytest.raises(OSError):
        traversing.inspect_root(traversing.roots[0])
