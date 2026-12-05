"""Move a linked checkout into private storage before consuming its approved files."""
import os
from pathlib import Path
import secrets
import stat

from . import cleanup_inspect, cleanup_temp, git_evidence
from .errors import MemoryError


def _registration(path, item):
    observed = {}
    reason = cleanup_inspect._worktree(path, observed)
    if reason or any(observed[key] != item[key] for key in ("admin_dir", "common_dir", "branch", "head")):
        raise MemoryError(reason or "Git registration or HEAD changed after approval")


def _marker(path, admin):
    # Newer Git versions can rewrite this pointer (including to a relative
    # path) during a move. Accept only the complete pointer to the same admin.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path / ".git", flags), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise MemoryError("Unexpected Git worktree pointer")
        raw = file.read(16385)
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if len(raw) >= 16384 or not raw.startswith(b"gitdir: ") or b"\n" in raw or b"\0" in raw:
        raise MemoryError("Invalid Git worktree pointer")
    if (path / os.fsdecode(raw[8:])).resolve(strict=True) != admin:
        raise MemoryError("Worktree pointer does not match the approved Git directory")
    return info


def _manifest(slot_fd, checkout, item, root, marker):
    admin = Path(item["admin_dir"])
    _registration(checkout, item)
    if cleanup_inspect._contains_mount(checkout):
        raise MemoryError("Isolated worktree contains a filesystem mount")
    current = checkout.lstat()
    signature = cleanup_inspect._signature
    # The move can change the root's directory timestamps and the .git pointer.
    # The inventory must still contain the same names, file identities and metadata.
    if signature(current)[:-2] != signature(root)[:-2]:
        raise MemoryError("A different worktree directory was moved")
    new_marker = _marker(checkout, admin)
    inventory = cleanup_inspect._Inventory("worktree", root.st_dev)
    manifest = {}
    inventory.visit(slot_fd, "item", "", manifest=manifest,
                    record_as={"": signature(root), ".git": signature(marker)})
    identity = (item["common_dir"], item["branch"], item["head"])
    if (inventory.reason or inventory.fingerprint(identity) != item["fingerprint"]
            or signature(manifest[".git"]) != signature(new_marker)):
        raise MemoryError(inventory.reason or "Isolated files no longer match the approved worktree")
    # Keep the pointer usable during recovery if consumption stops partway.
    manifest[".git"] = manifest.pop(".git")
    return manifest


def remove_worktree(item, *, before_change=None):
    """Consume only a ready report's exact checkout. Its branch and shared repository survive."""
    if item["kind"] != "worktree" or item["status"] != "ready" or not item.get("fingerprint"):
        raise MemoryError("Expected an approved linked worktree")
    path = Path(item["path"])
    common = Path(item["common_dir"])
    admin = Path(item["admin_dir"])
    if not path.is_absolute() or path.parent.resolve() != path.parent or admin.parent != common / "worktrees":
        raise MemoryError("Invalid worktree cleanup path")
    _registration(path, item)
    root = path.lstat()
    marker = _marker(path, admin)
    original_admin = admin.lstat()
    with cleanup_temp._directory(path.parent) as parent_fd:
        parent = os.fstat(parent_fd)
        if (parent.st_uid not in (0, os.getuid())
                or parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
            raise MemoryError("Worktree parent cannot hold a private recovery directory")
        directory = cleanup_temp.HOLD_PREFIX + secrets.token_hex(16)
        hold = path.parent / directory
        if before_change:
            before_change()
        os.mkdir(directory, mode=0o700, dir_fd=parent_fd)
        checkout = hold / "slot" / "item"
        try:
            with cleanup_temp._directory(directory, parent_fd) as hold_fd:
                os.mkdir("slot", mode=0o700, dir_fd=hold_fd)
                with cleanup_temp._directory("slot", hold_fd) as slot_fd:
                    git_evidence._git(common, ["worktree", "move", "--", str(path), str(checkout)])
                    manifest = _manifest(slot_fd, checkout, item, root, marker)
                    if not os.path.samestat(admin.lstat(), original_admin):
                        raise MemoryError("The Git registration was replaced")
                    cleanup_temp._consume(slot_fd, manifest)
                # Git only needs to retire this now-missing registration. Keep its parent
                # absent inside our private directory so Git cannot recursively delete files.
                os.rmdir("slot", dir_fd=hold_fd)
                if (not os.path.samestat(admin.lstat(), original_admin)
                        or not os.path.samestat(hold.lstat(), os.fstat(hold_fd))):
                    raise MemoryError("The Git registration or recovery directory was replaced")
                reason = cleanup_inspect.private_state_issue(admin) or cleanup_inspect.reflog_issue(common, admin)
                if reason:
                    raise MemoryError(reason)
                git_evidence._git(common, ["worktree", "remove", "--", str(checkout)])
            os.rmdir(directory, dir_fd=parent_fd)
        except (MemoryError, OSError, ValueError, RuntimeError) as exc:
            raise MemoryError(f"Worktree cleanup stopped: {exc}. Check {path} and {hold} "
                              f"for remaining files; Git registration: {admin}") from exc
