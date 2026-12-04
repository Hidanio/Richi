"""Coordinate Richi experiment claims in the admin directory of one linked Git worktree."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat

from . import git_evidence
from .errors import MemoryError


_PREFIX = "richi-cleanup-claim-"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FAILURES = (OSError, ValueError, RuntimeError)


def _identity(info):
    return info.st_dev, info.st_ino


def _read(fd, name, private=False):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384 or info.st_nlink != 1:
            raise ValueError("Invalid Git pointer or experiment marker")
        if private and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Experiment claim is not a private file owned by this user")
        raw = os.read(handle, 16385)
        if len(raw) != info.st_size:
            raise ValueError("Git pointer or experiment marker changed during the read")
        return raw, _identity(info)
    finally:
        os.close(handle)


def _target(base, value):
    text = os.fsdecode(value).removesuffix("\n")
    if not text or any(ord(char) < 32 for char in text):
        raise ValueError("Invalid linked worktree pointer")
    return base / text


def _registration(path, admin, root_fd, admin_fd):
    root, storage = os.fstat(root_fd), os.fstat(admin_fd)
    if not os.path.samestat(root, path.lstat()) or not os.path.samestat(storage, admin.lstat()):
        raise ValueError("Worktree or admin directory changed while claiming it")
    if storage.st_uid != os.getuid() or storage.st_mode & 0o022:
        raise ValueError("The linked worktree administration is shared or belongs to another user")
    pointer, marker_id = _read(root_fd, ".git")
    if not pointer.startswith(b"gitdir: ") or not os.path.samestat(_target(path, pointer[8:]).stat(), storage):
        raise ValueError("The checkout does not point to this linked worktree administration")
    reverse, reverse_id = _read(admin_fd, "gitdir")
    target = _target(admin, reverse)
    if (target.name.casefold() != ".git" or not os.path.samestat(target.parent.stat(), root)
            or _identity(target.lstat()) != marker_id):
        raise ValueError("The linked worktree does not point back to this checkout")
    return repr((_identity(root), _identity(storage), marker_id, reverse_id)).encode("ascii") + b"\n"


@contextmanager
def _admin(path, *, write):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("Expected the absolute path of a linked worktree")
    # Open the root without following a replacement symlink. An alias in a
    # parent or a case-insensitive spelling still addresses the same file IDs.
    root_fd = os.open(path, _DIRECTORY)
    try:
        if not stat.S_ISREG(os.stat(".git", dir_fd=root_fd, follow_symlinks=False).st_mode):
            raise ValueError("Expected a linked worktree with its own Git administration")
        admin = git_evidence.git_path(path, "--absolute-git-dir")
        common = git_evidence.git_path(path, "--git-common-dir")
        worktrees = (common / "worktrees").lstat()
        if (not stat.S_ISDIR(worktrees.st_mode) or not os.path.samestat(admin.parent.stat(), worktrees)
                or common.is_relative_to(path.resolve())):
            raise ValueError("Git administration is not separate from this worktree")
        admin_fd = os.open(admin, _DIRECTORY)
        try:
            # The directory itself is the durable lock inode. In particular,
            # two Richi workspaces never create competing locks, and an admin
            # path renamed during the operation cannot redirect a marker write.
            fcntl.flock(admin_fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH | fcntl.LOCK_NB)
            identity = _registration(path, admin, root_fd, admin_fd)
            yield admin_fd, identity
        finally:
            os.close(admin_fd)
    finally:
        os.close(root_fd)


@contextmanager
def _experiment_admin(path, experiment, *, write):
    if not isinstance(experiment, str) or not re.fullmatch(r"[a-f0-9]{32}", experiment):
        raise ValueError("Invalid experiment ID")
    with _admin(path, write=write) as (fd, identity):
        yield fd, _PREFIX + experiment, identity


@contextmanager
def unclaimed(path, *, write=True):
    with _admin(path, write=write) as (fd, _):
        if any(name.casefold().startswith(_PREFIX) for name in os.listdir(fd)):
            raise MemoryError("Копия закреплена за экспериментом. Откройте его отчёт для очистки.")
        yield


def _issue(fd, name, identity):
    files = [entry for entry in os.listdir(fd) if entry.casefold().startswith(_PREFIX)]
    if not files:
        return "This external worktree has no experiment claim"
    if files != [name]:
        return "Another experiment also claims this worktree or its ownership is ambiguous"
    if _read(fd, name, private=True)[0] != identity:
        return "The claimed worktree or its registration was replaced"
    return None


def register(path, experiment):
    """Record a claim if possible; return a review reason unless it is the sole valid claim."""
    try:
        with _experiment_admin(path, experiment, write=True) as (fd, name, identity):
            try:
                marker = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
            except FileExistsError:
                pass
            else:
                with os.fdopen(marker, "wb") as stream:
                    stream.write(identity)
                    stream.flush()
                    os.fsync(stream.fileno())
            return _issue(fd, name, identity)
    except _FAILURES as exc:
        return "Cannot record exclusive worktree ownership: " + str(exc)


def ownership(path, experiment=None):
    """A tracked worktree needs its sole claim; an automatic scratch item must be unclaimed."""
    try:
        if experiment is None:
            with unclaimed(path, write=False):
                return None
        with _experiment_admin(path, experiment, write=False) as context:
            return _issue(*context)
    except MemoryError as exc:
        return str(exc)
    except _FAILURES as exc:
        return "Cannot verify exclusive worktree ownership: " + str(exc)


@contextmanager
def exclusive(path, experiment):
    """Hold the same registration lock throughout the caller's final Git check and removal."""
    try:
        with _experiment_admin(path, experiment, write=True) as context:
            issue = _issue(*context)
            if issue:
                raise MemoryError(issue)
            yield
    except _FAILURES as exc:
        raise MemoryError("Cannot complete cleanup of the claimed worktree: " + str(exc)) from exc
