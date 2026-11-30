"""Literal source-host path selections shared by planning and capture."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import PurePosixPath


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
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        try:
            if root == PurePosixPath("/"):
                return os.fstat(fd)
            for part in root.parts[1:-1]:
                child_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child_fd
            return os.stat(root.name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)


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
