"""Compare artifact workspace paths using the identities of existing filesystem entries."""

from functools import lru_cache
import os
from pathlib import Path
import stat
import sys
import unicodedata


def folded_spelling(value):
    return unicodedata.normalize("NFD", value).casefold()


def observed_case(path, *, ascii_only=True):
    """Distinguish directory lookup rules using a singly linked, stable file."""
    alternate = os.fsdecode(os.fsencode(path.name).swapcase())
    if alternate == path.name and not ascii_only:
        alternate = path.name.swapcase()
    if alternate == path.name or folded_spelling(alternate) != folded_spelling(path.name):
        return None
    try:
        first = path.lstat()
        if not stat.S_ISREG(first.st_mode) or first.st_nlink != 1:
            return None
        try:
            other = path.with_name(alternate).lstat()
        except FileNotFoundError:
            other = None
        current = path.lstat()
        if os.path.samestat(first, current) and current.st_nlink == 1:
            return "insensitive" if other and os.path.samestat(current, other) else "sensitive"
    except OSError:
        pass
    return None


def directory_case(directory):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                found = observed_case(directory / entry.name)
                if found is not None:
                    return found
    except OSError:
        pass
    return None


def listed_linux_alias(candidate, selected):
    """Resolve disagreeing live inodes using the names the directory actually contains.

    A Linux mount can still stat a retired file or directory through a case
    alias after a rename. Only the registered path serves SQLite in that case.
    """
    if folded_spelling(str(candidate)) == folded_spelling(str(selected)):
        pairs = zip((*reversed(candidate.parents), candidate), selected.parts)
    elif (folded_spelling(candidate.name) == folded_spelling(selected.name)
          and candidate.parent.samefile(selected.parent)):
        pairs = ((candidate, selected.name),)
    else:
        return False
    for path, alternate in pairs:
        if path.name == alternate or path == path.parent:
            continue
        if path.samefile(path.with_name(alternate)):
            continue
        folded = folded_spelling(path.name)
        with os.scandir(path.parent) as entries:
            names = {entry.name for entry in entries if folded_spelling(entry.name) == folded}
        if path.name in names and alternate in names:
            return False
        if len(names) != 1 or os.fsencode(path.name).lower() != os.fsencode(alternate).lower():
            return None
        actual = path.with_name(names.pop())
        if not path.samefile(actual):
            return None
        # A third spelling that readdir did not list and that names the live
        # inode demonstrates case-insensitive lookup for this exact component.
        for i, char in enumerate(actual.name):
            if not char.isascii() or not char.isalpha():
                continue
            variant = actual.name[:i] + char.swapcase() + actual.name[i + 1:]
            if variant not in (path.name, alternate) and actual.samefile(actual.with_name(variant)):
                break
        else:
            return None
    return True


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
            try:
                if identity(item.parent) != identity(directory):
                    continue
            except OSError:
                continue
            policy = observed_case(item, ascii_only=False)
            if policy is not None:
                return policy == "sensitive"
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
