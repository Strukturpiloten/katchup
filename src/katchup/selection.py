"""Literal source-host path selections shared by planning and capture."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath


@contextmanager
def open_directory(
    path: PurePosixPath, *, relative_to: int | None = None, readable: bool = True,
) -> Iterator[int]:
    """Pin directory components without links, opening only the final one for read if needed."""
    if path.is_absolute() == (relative_to is not None) or ".." in path.parts:
        raise ValueError("invalid directory path for a no-follow lookup")
    parts = path.parts if relative_to is not None else path.parts[1:]
    directory = os.O_DIRECTORY | os.O_NOFOLLOW
    lookup = os.O_PATH | directory
    final = os.O_RDONLY | directory if readable else lookup
    if relative_to is None:
        fd = os.open("/", lookup if parts else final)
    elif parts or not readable:
        fd = os.dup(relative_to)
    else:
        fd = os.open(".", final, dir_fd=relative_to)
    try:
        for index, part in enumerate(parts):
            child = os.open(part, final if index == len(parts) - 1 else lookup, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def source_path(value: str, *, base: PurePosixPath | None = None) -> PurePosixPath:
    """Normalize separators and dots without resolving filesystem links."""
    path = PurePosixPath(value)
    if not value or not value.isprintable() or ".." in path.parts:
        raise ValueError("expected a path without parent traversal or control characters")
    if path.is_absolute():
        return PurePosixPath("/", *path.parts[1:])
    if base is None:
        raise ValueError("expected an absolute path")
    return base / path


def _minimal_roots(paths: tuple[PurePosixPath, ...]) -> tuple[PurePosixPath, ...]:
    candidates = set(paths)
    return tuple(sorted(path for path in candidates if candidates.isdisjoint(path.parents)))


@dataclass(frozen=True)
class PathSelection:
    """Effective absolute roots and exclusions with component-wise ancestry."""

    base: PurePosixPath
    roots: tuple[PurePosixPath, ...]
    exclusions: tuple[PurePosixPath, ...]

    def contains(self, path: PurePosixPath) -> bool:
        """Test lexical membership. Filesystem traversal must also honor links."""
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("expected an absolute path without parent traversal")
        path = PurePosixPath("/", *path.parts[1:])
        return any(path.is_relative_to(root) for root in self.roots) and not any(
            path.is_relative_to(exclusion) for exclusion in self.exclusions
        )

    def outside(self, boundary: PurePosixPath) -> tuple[PurePosixPath, ...]:
        """Return effective roots not contained by a configured snapshot boundary."""
        return tuple(root for root in self.roots if not root.is_relative_to(boundary))

    def inspect_root(self, root: PurePosixPath) -> os.stat_result:
        """On the source host, inspect a selected root without following any link.

        A terminal symlink is returned as a link. A symlink in a parent position
        fails the lookup. Subsequent filesystem I/O must enforce the same policy.
        """
        if root not in self.roots:
            raise ValueError("expected a selected root")
        with open_directory(root.parent, readable=False) as parent:
            if root == PurePosixPath("/"):
                return os.fstat(parent)
            return os.stat(root.name, dir_fd=parent, follow_symlinks=False)


def resolve_selection(
    base: PurePosixPath,
    include: tuple[PurePosixPath, ...] | None = None,
    exclude: tuple[PurePosixPath, ...] = (),
) -> PathSelection:
    """Resolve literal paths, deduplicate roots, and apply exclusions."""
    base = source_path(str(base))
    if include == ():
        raise ValueError("expected a non-empty include list")
    roots = (base,) if include is None else tuple(source_path(str(path), base=base) for path in include)
    exclusions = _minimal_roots(tuple(source_path(str(path), base=base) for path in exclude))
    roots = tuple(
        root for root in _minimal_roots(roots)
        if not any(root.is_relative_to(exclusion) for exclusion in exclusions)
    )
    return PathSelection(base, roots, exclusions)
