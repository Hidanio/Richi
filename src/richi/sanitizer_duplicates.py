"""Content comparison for large regular files seen during manual temporary-directory discovery."""
from collections import defaultdict
import hashlib
import os
import stat


MIN_BYTES = 32 * 1024 * 1024
MAX_FILES = 2048
MAX_READ_BYTES = 4 * 1024 ** 3


def _version(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _digest(scope, path, expected, clock, deadline):
    with scope.directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or _version(info) != expected:
                raise OSError("Temporary file changed before comparison")
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                if clock() >= deadline:
                    raise TimeoutError
                chunk = os.read(fd, min(1024 * 1024, remaining))
                if not chunk:
                    raise OSError("Temporary file changed during comparison")
                digest.update(chunk)
                remaining -= len(chunk)
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if _version(os.fstat(fd)) != expected or _version(current) != expected:
                raise OSError("Temporary file changed during comparison")
            return digest.digest()
        finally:
            os.close(fd)


class LargeFiles:
    def __init__(self):
        self.files = {}
        self.partial = False

    def consider(self, path, info):
        if info.st_uid != os.getuid() or info.st_size < MIN_BYTES:
            return
        key = (info.st_dev, info.st_ino)
        if key in self.files:
            return
        if len(self.files) == MAX_FILES:
            self.partial = True
            return
        self.files[key] = (path, _version(info))

    def compare(self, scope, clock, deadline):
        sizes = defaultdict(list)
        for path, version in self.files.values():
            sizes[version[2]].append((path, version))
        groups = []
        budget = MAX_READ_BYTES
        for size in sorted(sizes, reverse=True):
            if len(sizes[size]) < 2:
                continue
            if 2 * size > budget:
                # Reading a single copy cannot establish a match. Keep the budget for smaller pairs.
                self.partial = True
                continue
            matches = defaultdict(list)
            for path, version in sorted(sizes[size]):
                if size > budget or clock() >= deadline:
                    self.partial = True
                    break
                budget -= size
                try:
                    digest = _digest(scope, path, version, clock, deadline)
                except OSError:
                    self.partial = True
                    continue
                matches[digest].append(str(path))
            for paths in matches.values():
                if len(paths) > 1:
                    groups.append({"file_bytes": size, "copies": len(paths), "paths": paths[:32]})
        groups.sort(key=lambda group: group["file_bytes"] * (group["copies"] - 1), reverse=True)
        return {"groups": groups[:32], "groups_omitted": max(0, len(groups) - 32),
                "minimum_file_bytes": MIN_BYTES, "partial": self.partial}
