"""Stream ordinary files into a private, content-addressed workspace."""

import codecs
import contextlib
import ctypes
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata
import uuid
from urllib.parse import quote, unquote_to_bytes

try:
    import bz2
except ImportError:
    bz2 = None

from .errors import ArtifactCodecUnavailable, ArtifactError
from .artifact_format import valid_uuid

BUFFER = 1 << 20
MAX_FILE = 256 << 20
MAX_TOTAL = 1 << 30
MAX_FILES = 10000
MAX_PATH_BYTES = 1024
MIN_COMPRESS_BYTES = 1024
MIME = {
    "json": "application/json",
    "md": "text/markdown",
    "txt": "text/plain",
    "log": "text/plain",
    "csv": "text/csv",
    "html": "text/html",
    "htm": "text/html",
    "png": "image/png",
    "pdf": "application/pdf",
}
ID = re.compile(r"[a-zA-Z0-9_-]{1,120}\Z")
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


def relative(name):
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ArtifactError("invalid_path", "Manifest paths require UTF-8") from exc
    pieces = name.split("/")
    if (
        len(encoded) > MAX_PATH_BYTES
        or len(pieces) > 64
        or any(x in {"", ".", ".."} or len(x.encode("utf-8")) > 255 for x in pieces)
        or any(unicodedata.category(c) == "Cc" for c in name)
        or "\\" in name
    ):
        raise ArtifactError("invalid_path", "Invalid manifest path: " + repr(name))
    return name


def address(store, entity, uid, path=None):
    root = "richi://artifact/{}/{}/versions/{}".format(store, entity.removeprefix("artifact:"), uid)
    return root if path is None else root + "/" + quote(relative(path), safe="/")


def uppercase_escapes(uri):
    return re.sub(r"%[a-fA-F0-9]{2}", lambda m: m.group().upper(), uri)


def parse(uri, store):
    prefix = "richi://artifact/"
    parts = uri[len(prefix) :].split("/")
    if (
        not uri.startswith(prefix)
        or len(parts) < 4
        or parts[2] != "versions"
        or not valid_uuid(parts[0])
        or not ID.fullmatch(parts[1])
        or not valid_uuid(parts[3])
    ):
        raise ArtifactError("invalid_path", "Expected an exact artifact version or file URI")
    if parts[0] != store:
        raise ArtifactError("workspace_mismatch", "URI belongs to a different workspace")
    path = None
    if len(parts) > 4:
        decoded = []
        for part in parts[4:]:
            try:
                name = unquote_to_bytes(part).decode("utf-8")
            except UnicodeError as exc:
                raise ArtifactError("invalid_path", "Invalid UTF-8 in URI") from exc
            canonical = uppercase_escapes(part)
            if "/" in name or quote(name, safe="") != canonical:
                raise ArtifactError("invalid_path", "Noncanonical URI segment")
            decoded.append(name)
        path = relative("/".join(decoded))
    return "artifact:" + parts[1], parts[3], path


def mime(name):
    leaf = name.rpartition("/")[2]
    stem, dot, ext = leaf.rpartition(".")
    return (
        MIME.get(ext.lower(), "application/octet-stream")
        if stem and dot and ext.isascii()
        else "application/octet-stream"
    )


def _system_path(p):
    # The system temporary directories on macOS have fixed, OS-owned aliases.
    if sys.platform == "darwin" and len(p.parts) > 1 and p.parts[1] in ("tmp", "var", "etc"):
        return Path("/private").joinpath(*p.parts[1:])
    return p


def _require_directory(path):
    try:
        with directory_fd(path):
            pass
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ArtifactError("invalid_path", "Expected an existing directory: " + str(path)) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ArtifactError("invalid_path", "Expected a directory without symbolic links") from exc
        raise


def fullpath(path, *, new_directory=False):
    raw = os.fspath(path)
    if not raw:
        raise ArtifactError("invalid_path", "Expected a nonempty filesystem path")
    p = Path("/" + raw.lstrip("/")) if raw.startswith("/") else Path(raw).absolute()
    if ".." in p.parts:
        # The OS must traverse each directory before '..' can leave it.
        current = Path("/")
        for part in p.parts[1:]:
            if part == "..":
                current = _system_path(current)
                _require_directory(current)
                current = current.parent
            else:
                current = current / part
        p = current
    p = _system_path(p)
    # Path drops a trailing slash and dot. Only a new directory may be
    # published to a missing leaf with a trailing slash; 'leaf/.' must exist.
    trailing_dot = raw.rstrip("/").rsplit("/", 1)[-1] == "."
    if p.parent != p and (trailing_dot or raw.endswith("/") and not new_directory):
        _require_directory(p)
    return p


def _sync_directory_name(fd):
    parent = os.open("..", DIR, dir_fd=fd)
    try:
        directory, ancestor = os.fstat(fd), os.fstat(parent)
        if directory.st_dev == ancestor.st_dev and not os.path.samestat(directory, ancestor):
            os.fsync(parent)
    finally:
        os.close(parent)


@contextlib.contextmanager
def directory_fd(path, *, create=False, creation_base=None):
    path = fullpath(path)
    if creation_base is not None:
        creation_base = fullpath(creation_base)
        path.relative_to(creation_base)
    fd = os.open("/", DIR)
    try:
        for depth, part in enumerate(path.parts[1:], 1):
            try:
                child = os.open(part, DIR, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                if creation_base is not None and 1 < depth < len(creation_base.parts):
                    # A previous creator may have stopped just after creating the
                    # deepest visible directory. Confirm its name before growing
                    # that path further, even if it is above the configured store.
                    _sync_directory_name(fd)
                    creation_base = None
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                os.fsync(fd)
                child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def sync_object_directories(base, parents):
    """Make every installed object name reachable before committing its catalog."""
    directories = set()
    for parent in parents:
        parent.relative_to(base)
        while parent not in directories:
            directories.add(parent)
            if parent == base:
                break
            parent = parent.parent
    # A retry may see names left by a failed fsync or by a concurrent link.
    # Confirm the complete managed path once per directory, from leaves up.
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        with directory_fd(directory) as fd:
            os.fsync(fd)
            if directory == base:
                _sync_directory_name(fd)


def blob_path(root, sha):
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ArtifactError("integrity_error", "Invalid object digest")
    return root / "blobs" / "sha256" / sha[:2] / sha


def stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


@contextlib.contextmanager
def regular(path):
    path = fullpath(path)
    with directory_fd(path.parent) as parent:
        fd = os.open(path.name, READ, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ArtifactError("invalid_path", "Expected a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                yield stream
        finally:
            os.close(fd)


def storage_candidate(path, size, *, candidate=None):
    """Stage an encoded copy only if it meets both savings thresholds."""
    if bz2 is None or not MIN_COMPRESS_BYTES <= size <= MAX_FILE:
        return path
    limit = size - max(64, (size + 49) // 50)
    if candidate is None:
        candidate = path.with_name(path.name + ".bz2")
    encoder = bz2.BZ2Compressor(9)
    with regular(path) as source, candidate.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        for block in iter(lambda: source.read(BUFFER), b""):
            out.write(encoder.compress(block))
            if out.tell() > limit:
                break
        else:
            out.write(encoder.flush())
            if out.tell() <= limit:
                out.flush()
                os.fsync(out.fileno())
                return candidate
    candidate.unlink()
    return path


def _decoded_blocks(stream, size, sha):
    if bz2 is None:
        if not re.fullmatch(b"BZh[1-9]", stream.read(4)):
            raise ArtifactError("integrity_error", "Invalid compressed object: " + sha)
        raise ArtifactCodecUnavailable()
    decoder = bz2.BZ2Decompressor()
    remaining = size
    while not decoder.eof:
        data = b""
        if decoder.needs_input:
            data = stream.read(BUFFER)
            if not data:
                raise ArtifactError("integrity_error", "Incomplete compressed object: " + sha)
        try:
            block = decoder.decompress(data, max_length=min(BUFFER, remaining + 1))
        except (OSError, EOFError) as exc:
            raise ArtifactError("integrity_error", "Invalid compressed object: " + sha) from exc
        remaining -= len(block)
        if remaining < 0:
            raise ArtifactError("integrity_error", "Compressed object exceeds its recorded size: " + sha)
        yield block
    if decoder.unused_data or stream.read(1):
        raise ArtifactError("integrity_error", "Unexpected bytes after compressed object: " + sha)


def verified_raw(path, sha, size, *, sink=None, preview=None):
    """Bundle payloads and Git snapshots always contain logical bytes."""
    return _verified(path, sha, size, sink, preview, allow_compression=False)


def verified(path, sha, size, *, sink=None, preview=None):
    """Return a verified preview, or the stored length from the same open file."""
    return _verified(path, sha, size, sink, preview, allow_compression=True)


def _verified(path, sha, size, sink, preview, *, allow_compression):
    digest = hashlib.sha256()
    count = 0
    prefix = bytearray()
    decoder = codecs.getincrementaldecoder("utf-8")() if preview is not None else None
    binary = False
    with regular(path) as stream:
        stored = os.fstat(stream.fileno()).st_size
        if stored == size:
            blocks = iter(lambda: stream.read(BUFFER), b"")
        elif allow_compression and stored < size <= MAX_FILE:
            blocks = _decoded_blocks(stream, size, sha)
        else:
            raise ArtifactError("integrity_error", "Object has an unexpected stored length: " + sha)
        for block in blocks:
            digest.update(block)
            count += len(block)
            if count > size:
                raise ArtifactError("integrity_error", "Object exceeds its recorded size: " + sha)
            if sink is not None:
                sink.write(block)
            if decoder is not None and not binary:
                try:
                    decoder.decode(block)
                    binary = b"\0" in block
                except UnicodeDecodeError:
                    binary = True
                prefix.extend(block[: max(0, preview - len(prefix))])
        if decoder is not None and not binary:
            try:
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                binary = True
    if count != size or digest.hexdigest() != sha:
        raise ArtifactError("integrity_error", "Object does not match its recorded bytes: " + sha)
    if preview is not None:
        return None if binary else bytes(prefix).decode("utf-8", errors="ignore")
    return stored


def _raw_candidate(target, sha, size, candidate):
    """Return a raw candidate, stored length and logical length. Orphans have no recorded size."""
    with regular(target) as source:
        stored = os.fstat(source.fileno()).st_size
        if size is None or size == stored:
            digest = hashlib.sha256()
            for block in iter(lambda: source.read(BUFFER), b""):
                digest.update(block)
            if digest.hexdigest() == sha and source.tell() == stored:
                return target, stored, stored
            if size is not None:
                raise ArtifactError("integrity_error", "Object does not match its recorded bytes: " + sha)
            # A user can publish an actual bzip2 file. Only decode after the raw digest fails.
            source.seek(0)
        limit = MAX_FILE if size is None else size
        if not stored < limit <= MAX_FILE:
            raise ArtifactError("integrity_error", "Object has an unexpected stored length: " + sha)
        with candidate.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            for block in _decoded_blocks(source, limit, sha):
                out.write(block)
            logical = out.tell()
            if logical <= stored or (size is not None and logical != size):
                raise ArtifactError("integrity_error", "Invalid logical object length: " + sha)
            out.flush()
            os.fsync(out.fileno())
        return candidate, stored, logical


@contextlib.contextmanager
def _repack_staging(root, data_dir):
    """Only the exclusive inventory lock holder owns this one scratch file."""
    tmp = root / "tmp"
    scratch = tmp / ".repack-candidate"
    with directory_fd(tmp, create=True, creation_base=data_dir) as parent:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(scratch.name, dir_fd=parent)
        try:
            yield parent, scratch
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(scratch.name, dir_fd=parent)


@contextlib.contextmanager
def object_integrity(sha, *, missing_ok=False):
    """Classify corrupted or missing entries inside the managed object store."""
    try:
        yield
    except FileNotFoundError as exc:
        if missing_ok:
            raise
        raise ArtifactError("integrity_error", "Missing object: " + sha) from exc
    except ArtifactError as exc:
        if exc.code != "invalid_path":
            raise
        raise ArtifactError("integrity_error", "Invalid object file type: " + sha) from exc
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        raise ArtifactError("integrity_error", "Invalid object path: " + sha) from exc


def repack(root, data_dir, rows, *, raw, cancel=None):
    """Rewrite one verified object at a time under the inventory lock."""
    result = dict(status="ok", checked=0, rewritten=0, before_bytes=0, after_bytes=0,
                  orphans_checked=0, orphans_rewritten=0)
    with _repack_staging(root, data_dir) as (staged, scratch):
        for sha, size in rows:
            if cancel is not None and cancel.is_set():
                raise ArtifactError("unavailable", "Server is shutting down")
            target = blob_path(root, sha)
            with object_integrity(sha):
                if raw:
                    candidate, before, logical = _raw_candidate(target, sha, size, scratch)
                else:
                    before = verified(target, sha, size)
                    logical = size
                    candidate = storage_candidate(target, size, candidate=scratch) if before == size else target
            after = before
            with directory_fd(target.parent) as parent:
                if candidate != target:
                    after = verified(candidate, sha, logical)
                    os.replace(candidate.name, sha, src_dir_fd=staged, dst_dir_fd=parent)
                    result["rewritten"] += 1
                    if size is None:
                        result["orphans_rewritten"] += 1
                # A retry can see a replacement whose directory sync failed.
                os.fsync(parent)
            result["checked"] += 1
            if size is None:
                result["orphans_checked"] += 1
            result["before_bytes"] += before
            result["after_bytes"] += after
    return result


@dataclass(frozen=True)
class StagedFile:
    mime: str
    size: int
    sha256: str
    temporary_path: Path


class Staging:
    def __init__(self, directory, protected=(), *, data_dir):
        self.directory = directory
        self.data_dir = data_dir
        self._files = {}
        self.total = 0
        self._protected_inodes = set()
        for path in protected:
            try:
                info = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            self._protected_inodes.add((info.st_dev, info.st_ino))

    def __contains__(self, path):
        return path in self._files

    def manifest(self):
        """Canonical digest v1 descriptors, in manifest path order."""
        return [(name, file.mime, file.size, file.sha256) for name, file in sorted(self._files.items())]

    def collect(self, name, stream):
        relative(name)
        if len(self._files) >= MAX_FILES:
            raise ArtifactError("limit_exceeded", "Too many files")
        target = self.directory / str(len(self._files))
        sha = hashlib.sha256()
        size = 0
        with target.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            for block in iter(lambda: stream.read(BUFFER), b""):
                size += len(block)
                if size > MAX_FILE or self.total + size > MAX_TOTAL:
                    raise ArtifactError("limit_exceeded", "Artifact byte limit exceeded")
                sha.update(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        self.total += size
        self._files[name] = StagedFile(mime(name), size, sha.hexdigest(), target)

    def visit(self, parent, leaf, name, root=False, reserved=0):
        def inspect(operation, *args, observed=True, **kwargs):
            try:
                return operation(leaf, *args, dir_fd=parent, **kwargs)
            except FileNotFoundError as exc:
                if not observed:
                    raise
                raise ArtifactError("input_changed", "An observed input disappeared during collection") from exc

        # The root can be missing initially. Each child has already appeared in its directory.
        before = inspect(os.stat, observed=not root, follow_symlinks=False)

        @contextlib.contextmanager
        def opened(flags):
            try:
                fd = inspect(os.open, flags)
            except OSError as exc:
                # A type change can prevent open itself. Preserve the opening
                # error unless a second observation confirms the change.
                try:
                    current = inspect(os.stat, follow_symlinks=False)
                except OSError:
                    raise exc
                if stamp(current) != stamp(before):
                    raise ArtifactError("input_changed", "Input changed before opening") from exc
                raise
            try:
                info = os.fstat(fd)
                if stamp(info) != stamp(before):
                    raise ArtifactError("input_changed", "Input changed before reading")
                if (info.st_dev, info.st_ino) in self._protected_inodes:
                    raise ArtifactError("invalid_path", "Input intersects a managed workspace path")
                yield fd
            finally:
                os.close(fd)

        if stat.S_ISDIR(before.st_mode):
            with opened(DIR) as fd:
                # Each remaining sibling must contribute at least one file: empty directories are invalid.
                available = MAX_FILES - len(self._files) - reserved
                names = []
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if len(names) >= available:
                            raise ArtifactError("limit_exceeded", "Too many files")
                        names.append(entry.name)
                if not names:
                    raise ArtifactError("invalid_path", "Empty directories cannot be represented")
                seen = set()
                names.sort(reverse=True)
                while names:
                    child = names.pop()
                    key = unicodedata.normalize("NFC", child).casefold()
                    if key in seen:
                        raise ArtifactError("invalid_path", "Names collide after Unicode normalization")
                    seen.add(key)
                    child_name = relative(child if root else name + "/" + child)
                    self.visit(fd, child, child_name, reserved=reserved + len(names))
        elif stat.S_ISREG(before.st_mode):
            with opened(READ) as fd, os.fdopen(fd, "rb", closefd=False) as stream:
                self.collect(name, stream)
        else:
            raise ArtifactError("invalid_path", "Only regular files and directories are accepted")
        if stamp(before) != stamp(inspect(os.stat, follow_symlinks=False)):
            raise ArtifactError("input_changed", "Input changed while reading")

    def install(self, root):
        installed = set()
        parents = set()
        with directory_fd(self.directory) as staged:
            for file in self._files.values():
                sha = file.sha256
                if sha in installed:
                    continue
                target = blob_path(root, sha)
                with object_integrity(sha):
                    with directory_fd(target.parent, create=True) as parent:
                        try:
                            verified(target, sha, file.size)
                        except FileNotFoundError:
                            candidate = storage_candidate(file.temporary_path, file.size)
                            if candidate != file.temporary_path:
                                verified(candidate, sha, file.size)
                            try:
                                install_new_file(staged, candidate.name, parent, sha)
                            except FileExistsError:
                                verified(target, sha, file.size)
                parents.add(target.parent)
                installed.add(sha)
        sync_object_directories(self.data_dir, parents)


def _rename_exclusive(source, source_name, destination, destination_name):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        fn = getattr(libc, "renameatx_np", None)
        flag = 4  # RENAME_EXCL
    else:
        fn = getattr(libc, "renameat2", None)
        flag = 1  # RENAME_NOREPLACE
    err = errno.ENOSYS
    if fn is not None:
        if fn(source, os.fsencode(source_name), destination, os.fsencode(destination_name), flag) == 0:
            return
        err = ctypes.get_errno()
    if err in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
        raise ArtifactError("unsupported_filesystem", "The destination does not support atomic exclusive rename")
    if err == errno.ENOTEMPTY:
        raise FileExistsError(errno.EEXIST, os.strerror(err), destination_name)
    raise OSError(err, os.strerror(err), destination_name)


def install_new_file(source, source_name, destination, destination_name):
    """Publish a staged file without replacement. Exclusive rename consumes the staged name."""
    try:
        os.link(source_name, destination_name, src_dir_fd=source, dst_dir_fd=destination)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK):
            raise
        _rename_exclusive(source, source_name, destination, destination_name)


def rename_new(source, source_name, destination, destination_name):
    """Atomically publish a new tree without replacing any competing destination."""
    try:
        _rename_exclusive(source, source_name, destination, destination_name)
    except FileExistsError:
        raise ArtifactError("destination_exists", "Destination already exists") from None
    os.fsync(destination)


def publish_directory(src, dest):
    with directory_fd(dest.parent) as parent, directory_fd(src.parent) as source:
        rename_new(source, src.name, parent, dest.name)


@contextlib.contextmanager
def subtree(parent, components, directory_names):
    fd = os.dup(parent)
    try:
        for component in components:
            try:
                os.mkdir(component, 0o700, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
            try:
                child = os.open(component, DIR, dir_fd=fd)
            except NotADirectoryError:
                raise ArtifactError("invalid_path", "Manifest paths collide on the destination filesystem") from None
            os.close(fd)
            fd = child
            # A manifest from another filesystem can spell two distinct
            # directories in a way that resolves to the same destination inode.
            info = os.fstat(fd)
            if directory_names.setdefault((info.st_dev, info.st_ino), component) != component:
                raise ArtifactError("invalid_path", "Manifest directories collide on the destination filesystem")
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def scratch_directory(parent):
    name = ".richi-export-" + uuid.uuid4().hex
    os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, DIR, dir_fd=parent)

    def empty(directory):
        for item in os.listdir(directory):
            # macOS can remove a listed AppleDouble sidecar with its main file.
            with contextlib.suppress(FileNotFoundError):
                if stat.S_ISDIR(os.stat(item, dir_fd=directory, follow_symlinks=False).st_mode):
                    child = os.open(item, DIR, dir_fd=directory)
                    try:
                        empty(child)
                    finally:
                        os.close(child)
                    os.rmdir(item, dir_fd=directory)
                else:
                    os.unlink(item, dir_fd=directory)

    try:
        yield fd
    finally:
        try:
            empty(fd)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=parent)
