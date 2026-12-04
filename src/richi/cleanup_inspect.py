"""Read-only inventory of a cleanup candidate. A ready result does not authorize removal."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import time

from . import git_evidence


def _exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _git_directory(names):
    # This includes bare repositories and separate Git administrative directories.
    return {"HEAD", "objects", "refs"}.issubset(names)


def _temp_boundary(path):
    for parent in path.parents:
        if parent.name.casefold() == ".git" or _exists(parent / ".git"):
            return "Path is inside a Git checkout or its metadata"
        if all(_exists(parent / name) for name in ("HEAD", "objects", "refs")):
            return "Path is inside a Git administrative directory"
    return None


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_blocks, info.st_mtime_ns, info.st_ctime_ns)


class _Inventory:
    def __init__(self, kind, device, deadline=None, *, file_links=None):
        self.kind = kind
        self.device = device
        self.deadline = deadline
        self.outputs = []
        self.latest_mtime = 0
        self.shared_file = False
        self.digest = hashlib.sha256()
        self.bytes_allocated = 0
        self.hardlinks = set()
        self.file_links = file_links
        self.reason = None

    def fingerprint(self, git_identity):
        digest = self.digest.copy()
        for value in git_identity:
            digest.update(os.fsencode(value or "") + b"\0")
        return digest.hexdigest()

    def visit(self, parent_fd, name, relative, *, manifest=None, record_as=None):
        # Directory descriptors and O_NOFOLLOW keep a replacement symlink from redirecting the walk.
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError("Inventory incomplete: time limit reached")
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if info.st_dev != self.device:
            raise ValueError("A filesystem boundary prevents a complete inventory")
        self.latest_mtime = max(self.latest_mtime, info.st_mtime)
        signature = _signature(info)
        recorded = record_as.get(relative, signature) if record_as else signature
        self.digest.update(os.fsencode(relative) + b"\0" + str(recorded).encode("ascii") + b"\0")
        if manifest is not None:
            manifest[relative] = info
        inode = (info.st_dev, info.st_ino)
        if self.file_links is not None and info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
            previous = self.file_links.get(inode)
            self.file_links[inode] = (info.st_blocks * 512, info.st_nlink, 1 + (previous[2] if previous else 0))
        if info.st_nlink <= 1 or inode not in self.hardlinks:
            self.bytes_allocated += info.st_blocks * 512
        if info.st_nlink > 1:
            self.hardlinks.add(inode)
        if stat.S_ISDIR(info.st_mode):
            descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                if _signature(os.fstat(descriptor)) != signature:
                    raise ValueError("Directory changed during inventory")
                names = sorted(os.listdir(descriptor))
                markers = [child for child in names if child.casefold() == ".git"]
                linked_root_marker = self.kind == "worktree" and not relative and markers == [".git"]
                if _git_directory(names) or (markers and not linked_root_marker):
                    self.reason = "Path contains a Git checkout or its metadata"
                for child in names:
                    self.visit(descriptor, child, relative + "/" + child if relative else child,
                               manifest=manifest, record_as=record_as)
                if _signature(os.fstat(descriptor)) != signature:
                    raise ValueError("Directory changed during inventory")
            finally:
                os.close(descriptor)
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink > 1:
                self.shared_file = True
            if (self.kind == "temp" and len(self.outputs) < 8
                    and Path(name).suffix.lower() in {".md", ".pdf", ".html", ".csv", ".json", ".patch", ".prof", ".xlsx"}):
                self.outputs.append(relative)
            if not os.access(name, os.R_OK, dir_fd=parent_fd):
                raise PermissionError("File is unreadable: " + relative)
        elif stat.S_ISLNK(info.st_mode):
            self.digest.update(os.fsencode(os.readlink(name, dir_fd=parent_fd)) + b"\0")
        else:
            self.reason = "Path contains a special file"
        if _signature(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != signature:
            raise ValueError("Path changed during inventory")


def _contains_mount(path):
    if os.path.ismount(path):
        return True
    if sys.platform.startswith("linux"):
        # A bind mount can expose a different tree without changing st_dev.
        escaped = os.fsencode(path)
        for char in (b"\\", b" ", b"\t", b"\n"):
            escaped = escaped.replace(char, b"\\" + format(char[0], "03o").encode("ascii"))
        with open("/proc/self/mountinfo", "rb") as mounts:
            for entry in mounts:
                mountpoint = entry.split(b" ", 5)[4]
                if mountpoint == escaped or mountpoint.startswith(escaped + b"/"):
                    return True
    return False


def approved_temp_manifest(directory, name, previous, fingerprint):
    """Match the isolated object to the proposal, accounting for rename updating its own ctime."""
    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if _signature(current)[:-1] != _signature(previous)[:-1]:
        raise ValueError("Selected item changed while being isolated")
    inventory = _Inventory("temp", previous.st_dev)
    manifest = {}
    inventory.visit(directory, name, "", manifest=manifest, record_as={"": _signature(previous)})
    if inventory.reason or inventory.fingerprint(()) != fingerprint:
        raise ValueError(inventory.reason or "Isolated files no longer match the approved proposal")
    return manifest


def _git(path, *args):
    return git_evidence._git(path, args)[0]


def reflog_issue(common, admin):
    """Every old and new commit in this worktree's HEAD log must survive its removal."""
    backend, code = git_evidence._git(common, ["config", "--get", "extensions.refStorage"], allowed=(0, 1))
    if code == 0 and backend.strip().lower() != b"files":
        return "Cannot verify the worktree HEAD reflog with this Git reference backend"
    try:
        directory = os.open(admin / "logs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            handle = os.open("HEAD", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return None
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            return "Unexpected worktree HEAD reflog file"
        data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024 or data.count(b"\n") > 512:
            return "Worktree HEAD reflog is too large to verify"
        if len(data) != info.st_size or _signature(info) != _signature(os.fstat(handle)):
            return "Worktree HEAD reflog changed during inspection"
    commits = set()
    if data and not data.endswith(b"\n"):
        return "Incomplete worktree HEAD reflog entry"
    for line in data.split(b"\n")[:-1]:
        fields = line.split(b" ", 2)
        if len(fields) != 3:
            return "Invalid worktree HEAD reflog entry"
        for field in fields[:2]:
            oid = field.decode("ascii")
            if not git_evidence.OID.fullmatch(oid):
                return "Invalid object ID in worktree HEAD reflog"
            if oid.strip("0"):
                commits.add(oid)
    if commits and _git(common, "rev-list", "--max-count=1", *sorted(commits), "--not", "--branches", "--tags", "--"):
        return "Worktree HEAD reflog contains a commit not retained by any local branch or tag"
    return None


def private_state_issue(admin, *, linked=True):
    pending = ("index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
               "rebase-merge", "rebase-apply", "sequencer", "BISECT_START", "refs/worktree",
               "refs/rewritten", "refs/bisect", "NOTES_MERGE_WORKTREE",
               "NOTES_MERGE_PARTIAL", "NOTES_MERGE_REF", "MERGE_AUTOSTASH", "AUTO_MERGE")
    # In a standalone repository logs/refs holds normal shared branch reflogs.
    if (linked and _exists(admin / "logs/refs")) or any(_exists(admin / name) for name in pending):
        return "Worktree has an unfinished Git operation or private refs"
    return None


def _worktree(path, result):
    if git_evidence.git_path(path, "--show-toplevel") != path:
        return "Path is not the worktree root"
    common = git_evidence.git_path(path, "--git-common-dir")
    admin = git_evidence.git_path(path, "--absolute-git-dir")
    if admin.parent != common / "worktrees" or common.is_relative_to(path):
        return "Git metadata does not describe a separate linked worktree"
    listing = _git(path, "worktree", "list", "--porcelain", "-z")
    records = [entry.split(b"\0") for entry in listing.split(b"\0\0")]
    record = next((fields for fields in records if fields[0] == b"worktree " + os.fsencode(path)), None)
    if record is None:
        return "Git does not list this worktree"
    if any(field.split(b" ", 1)[0] in (b"locked", b"prunable") for field in record):
        return "Worktree is locked or marked prunable"
    reason = private_state_issue(admin)
    if reason:
        return reason
    head = _git(path, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    branch_ref = next((field[7:] for field in record if field.startswith(b"branch ")), None)
    if branch_ref is not None and not branch_ref.startswith(b"refs/heads/"):
        return "Worktree HEAD is not on a local branch"
    branch = os.fsdecode(branch_ref[11:]) if branch_ref else None
    result.update(common_dir=str(common), admin_dir=str(admin), branch=branch, head=head)
    if b"HEAD " + head.encode("ascii") not in record:
        return "Worktree HEAD changed during inventory"
    if not branch_ref and not _git(path, "for-each-ref", "--count=1", "--contains", head,
                                   "--format=%(refname)", "refs/heads", "refs/tags").strip():
        return "Detached HEAD is not retained by a local branch or tag"
    reason = reflog_issue(common, admin)
    if reason:
        return reason
    return checkout_files_issue(path)


def checkout_files_issue(path):
    """Check local edits without running external clean filters or hiding ignored work."""
    # Repository-configured clean filters can execute arbitrary programs during 'git status'.
    filters, _ = git_evidence._git(path, ["config", "--get-regexp", r"^filter\..*\.(process|clean)$"],
                                   allowed=(0, 1))
    if filters:
        return "Git status requires a configured external clean filter"
    index = _git(path, "ls-files", "-v", "--stage", "-z").split(b"\0")
    if any(row[:1].islower() or row.startswith((b"S ", b"H 160000 ")) for row in index):
        return "Git index contains hidden changes flags or a submodule"
    if _git(path, "-c", "core.untrackedCache=false", "-c", "core.filemode=true", "status",
            "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=traditional", "--ignore-submodules=none"):
        return "Worktree contains modified, untracked or ignored files"
    return None


def inspect_path(path, kind, *, deadline=None, file_links=None):
    """Return a metadata fingerprint and allocated size; partial measurements always require review."""
    if kind not in ("temp", "worktree"):
        raise ValueError("kind must be temp or worktree")
    path = Path(path).expanduser().absolute()
    result = {"path": str(path), "kind": kind, "status": "review", "reason": "",
              "bytes_allocated": 0, "size_complete": False, "fingerprint": None}
    inventory = None
    try:
        if ".." in path.parts:
            raise ValueError("Path contains a parent-directory traversal")
        # Keep the final component intact so a broken or live root symlink is detected.
        path = path.parent.resolve() / path.name
        result["path"] = str(path)
        try:
            root = path.lstat()
        except FileNotFoundError:
            result.update(status="missing", reason="Path does not exist", size_complete=True)
            return result
        if stat.S_ISDIR(root.st_mode):
            result["directory_id"] = [root.st_dev, root.st_ino]
        if stat.S_ISLNK(root.st_mode):
            raise ValueError("Root path is a symbolic link")
        if _contains_mount(path):
            raise ValueError("Path includes a filesystem mount")
        if path.name.casefold() == ".git":
            raise ValueError("Path is Git metadata")
        boundary = _temp_boundary(path) if kind == "temp" else None
        if kind == "worktree" and (not stat.S_ISDIR(root.st_mode) or not _exists(path / ".git")):
            raise ValueError("Path is not a linked Git worktree")
        if kind == "worktree" and not stat.S_ISREG((path / ".git").lstat().st_mode):
            raise ValueError("Path is not a linked Git worktree")
        inventory = _Inventory(kind, root.st_dev, deadline, file_links=file_links)
        inventory.visit(None, path, "")
        result["size_complete"] = True
        if boundary or inventory.reason:
            raise ValueError(boundary or inventory.reason)
        git_identity = ()
        if kind == "worktree":
            if deadline is None:
                reason = _worktree(path, result)
            else:
                with git_evidence.operation_deadline(deadline):
                    reason = _worktree(path, result)
            if reason:
                raise ValueError(reason)
            git_identity = (result["common_dir"], result["branch"], result["head"])
        if _signature(path.lstat()) != _signature(root):
            result["size_complete"] = False
            raise ValueError("Root changed during inventory")
        result.update(status="ready", reason="Inspection complete", fingerprint=inventory.fingerprint(git_identity))
    except (OSError, ValueError, RuntimeError) as exc:
        result["reason"] = str(exc)
    if inventory is not None:
        result["latest_mtime"] = inventory.latest_mtime
        result["bytes_allocated"] = inventory.bytes_allocated
        if inventory.shared_file:
            result["shared_file"] = True
        if inventory.outputs:
            result["possible_outputs"] = [str(path / name) if name else str(path) for name in inventory.outputs]
    return result
