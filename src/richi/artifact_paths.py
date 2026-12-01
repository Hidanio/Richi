"""Compare artifact workspace paths using the identities of existing filesystem entries."""

from functools import lru_cache
import os
from pathlib import Path
import stat
import sys
import unicodedata


def folded_spelling(value):
    return unicodedata.normalize("NFD", value).casefold()


def location_identity(path):
    """Anchor a missing leaf to its nearest existing parent, including through directory aliases."""
    ancestor = path
    while True:
        try:
            info = ancestor.stat()
            break
        except (FileNotFoundError, NotADirectoryError):
            if ancestor == ancestor.parent:
                raise
            ancestor = ancestor.parent
    suffix = ""
    if ancestor != path:
        suffix = str(path.relative_to(ancestor))
        # Darwin's _PC_CASE_SENSITIVE is 11 in sys/unistd.h.
        if sys.platform == "darwin" and os.pathconf(ancestor, 11) == 0:
            suffix = folded_spelling(suffix)
    return info.st_dev, info.st_ino, suffix


def intersects_managed(path, managed):
    """Compare both directions of ancestry before accepting a client input or destination."""
    identity = lru_cache(maxsize=None)(location_identity)

    @lru_cache(maxsize=None)
    def distinguishes_case(directory):
        # A singly linked sibling (usually the SQLite database) can distinguish
        # separate spellings from directory aliases without creating a test file.
        for item in managed:
            alternate = os.fsdecode(os.fsencode(item.name).swapcase())
            if alternate == item.name:
                alternate = item.name.swapcase()
            if alternate == item.name or folded_spelling(alternate) != folded_spelling(item.name):
                continue
            try:
                if identity(item.parent) != identity(directory):
                    continue
                first = item.lstat()
                if not stat.S_ISREG(first.st_mode) or first.st_nlink != 1:
                    continue
                try:
                    other = (directory / alternate).lstat()
                except FileNotFoundError:
                    other = None
                current = item.lstat()
            except OSError:
                continue
            if os.path.samestat(first, current) and current.st_nlink == 1:
                return other is None or not os.path.samestat(first, other)
        # Linux has no POSIX pathconf for this. Reserve an equivalent missing
        # service name when the managed paths supply no usable witness.
        return False

    def same(left, right):
        first, second = identity(left), identity(right)
        if first == second:
            return True
        if sys.platform != "linux" or first[:2] != second[:2] or not first[2] or not second[2]:
            return False
        if folded_spelling(first[2]) != folded_spelling(second[2]):
            return False
        directory = left.parents[len(Path(first[2]).parts) - 1]
        return not distinguishes_case(directory)

    ancestors = (path, *path.parents)
    for protected in managed:
        if (any(same(protected, parent) for parent in ancestors)
                or any(same(path, parent) for parent in protected.parents)):
            return True
    return False
