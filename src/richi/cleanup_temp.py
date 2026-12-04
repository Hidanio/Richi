"""Claim the exact approved scratch item before unlinking its inventoried entries."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import stat

from . import cleanup_inspect
from .errors import MemoryError


HOLD_PREFIX = ".richi-cleanup-hold-"


@contextmanager
def _directory(name, parent_fd=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _same_contents(now, approved, removed_links=0):
    # The kernel updates ctime when a file is renamed or another link is removed.
    return (os.path.samestat(now, approved) and now.st_mode == approved.st_mode
            and now.st_nlink == approved.st_nlink - removed_links
            and now.st_mtime_ns == approved.st_mtime_ns and now.st_size == approved.st_size
            and now.st_blocks == approved.st_blocks)


def _consume(hold_fd, manifest):
    children = {}
    for relative in manifest:
        if relative:
            dirname, name = os.path.split(relative)
            children.setdefault(dirname, []).append(name)
    removed_links = {}

    def visit(fd, name, relative):
        expected = manifest[relative]
        before = _stat(fd, name)
        inode = (expected.st_dev, expected.st_ino)
        removed = removed_links.get(inode, 0)
        if not _same_contents(before, expected, removed) or (not removed and before.st_ctime_ns != expected.st_ctime_ns):
            raise MemoryError("Entry changed since isolation: " + (relative or "."))
        if stat.S_ISDIR(before.st_mode):
            with _directory(name, fd) as child_fd:
                if not os.path.samestat(before, os.fstat(child_fd)):
                    raise MemoryError("Directory changed while opening it: " + relative)
                for child in children.get(relative, ()):
                    visit(child_fd, child, relative + "/" + child if relative else child)
                if os.listdir(child_fd):
                    raise MemoryError("Directory has new contents: " + (relative or "."))
                before = os.fstat(child_fd)  # Only the approved children have been removed.
        # Claim even a child by rename. Unlike unlink(name), this allows checking which inode
        # was actually removed from the source directory before releasing its last link.
        os.rename(name, "pending", src_dir_fd=fd, dst_dir_fd=hold_fd)
        claimed = _stat(hold_fd, "pending")
        if not _same_contents(claimed, before):
            raise MemoryError("Entry changed while being claimed: " + (relative or "."))
        if stat.S_ISDIR(claimed.st_mode):
            os.rmdir("pending", dir_fd=hold_fd)  # A concurrent addition always survives.
        else:
            os.unlink("pending", dir_fd=hold_fd)
            if expected.st_nlink > 1:
                removed_links[inode] = removed + 1

    visit(hold_fd, "item", "")


def remove_temp(scratch, scratch_identity, item):
    """Only immediate children of the original private scratch directory can be claimed."""
    scratch = Path(scratch)
    path = Path(item["path"])
    if (path.parent != scratch or path.name in ("", ".", "..") or path.name.startswith(HOLD_PREFIX)
            or item["kind"] != "temp" or item["status"] != "ready" or not item.get("fingerprint")):
        raise MemoryError("Expected one approved immediate scratch item")
    with _directory(scratch) as root_fd:
        root = os.fstat(root_fd)
        if (list(scratch_identity) != [root.st_dev, root.st_ino] or root.st_uid != os.getuid()
                or root.st_mode & 0o077):
            raise MemoryError("Original private scratch directory has changed")
        remove_from_parent(root_fd, path, item)


def remove_from_parent(root_fd, path, item, *, before_change=None):
    """Claim the inventoried entry under a parent pinned and authorized by the caller."""
    scratch = path.parent
    root = os.fstat(root_fd)
    before = _stat(root_fd, path.name)
    if before.st_dev != root.st_dev or not (stat.S_ISDIR(before.st_mode) or stat.S_ISREG(before.st_mode)):
        raise MemoryError("Selected scratch item was replaced")
    hold = HOLD_PREFIX + secrets.token_hex(16)
    if before_change:
        before_change()
    os.mkdir(hold, mode=0o700, dir_fd=root_fd)
    with _directory(hold, root_fd) as hold_fd:
        try:
            os.rename(path.name, "item", src_dir_fd=root_fd, dst_dir_fd=hold_fd)
        except OSError:
            os.rmdir(hold, dir_fd=root_fd)
            raise
        try:
            if cleanup_inspect._contains_mount(scratch / hold / "item"):
                raise MemoryError("Isolated path includes a filesystem mount")
            manifest = cleanup_inspect.approved_temp_manifest(hold_fd, "item", before, item["fingerprint"])
            _consume(hold_fd, manifest)
        except (OSError, ValueError, RuntimeError, MemoryError) as exc:
            # The original name may already contain new output. Never replace it to undo a move.
            remaining = [str(scratch / hold / name) for name in sorted(os.listdir(hold_fd))]
            recovery = ", ".join(remaining) or str(scratch / hold)
            raise MemoryError(f"Cleanup stopped for {path}: {exc}. Recover remaining data from {recovery}") from exc
    os.rmdir(hold, dir_fd=root_fd)
