"""Provision a pinned, relocatable CPython under the installation's update lock."""

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import NamedTuple

from .config import ConfigError
from .installation_files import retry_cache_change, sync_directory, tree_entries, walk_for_sync
from .releases import _transfer


class ProvisioningIOError(ConfigError):
    """Temporary failure preparing a private Python environment before activation."""


class _Pin(NamedTuple):
    size: int
    sha256: str
    tree: str


VERSION = "3.15.3"
# Allow a 34 MB archive to complete over a 2 Mbit/s connection.
_ARCHIVE_TIMEOUT = 180
_BUILD = "20261211"
_SOURCE = "https://github.com/astral-sh/python-build-standalone/releases/download/" + _BUILD + "/"
_PREFIX = "cpython-" + VERSION + "+" + _BUILD + "-"
# Pin install_only_stripped assets verified with gh attestation verify against
# astral-sh/python-build-standalone. Derive tree from the verified unpacked files.
_PINS = {
    "aarch64-apple-darwin": _Pin(
        25297048, "de308fcaed7217c60ca3c0c4cf8afc1f77c07fc929432100beb77b28b33d0a1b",
        "65ffa796432a45b7dfe1b8e7bbb4e1349f85a5b909b0923b3118125e22c1db4b"),
    "x86_64-apple-darwin": _Pin(
        25069405, "e179ebf3a1bcf9a3a127172c1a38921932855be6100565b14b635d38aa822fd5",
        "733429fffafd8c30a3b8a95be22e7fc5a893be1c8de32c4732c92c4444269223"),
    "aarch64-unknown-linux-gnu": _Pin(
        29531088, "a2d8699488b6f03face872573a678039f2cf71c87261fe22cbeba82fecf72f27",
        "037ac48a0ec9c089d16bccbde1aea17be3267d4747df01282570fc542745cc4d"),
    "x86_64-unknown-linux-gnu": _Pin(
        34244333, "9df18f1211e53504f276e17c4f5a4d833ab1a7d18dc33ca61d26cdfeb8d1ded1",
        "8075f794796dc2a8c32f15b0ad8d3fba4b6ea2d89791e082c091f7fb97637149"),
}


# When replacing a pin, retain its full build ID and tree digest here.
# Only these verified distributions are eligible for explicit update cleanup.
_RETIRED_TREES = {}


def target():
    """Return the build identifier on supported platforms, without network I/O."""
    machine = platform.machine().lower()
    arch = "aarch64" if machine == "arm64" else machine
    if sys.platform == "darwin":
        triple = arch + "-apple-darwin"
    elif sys.platform == "linux":
        try:
            libc = os.confstr("CS_GNU_LIBC_VERSION")
        except (OSError, ValueError):
            return None
        if not libc or not libc.startswith("glibc "):
            return None
        triple = arch + "-unknown-linux-gnu"
    else:
        return None
    return _PREFIX + triple if triple in _PINS else None


def expected(ctx):
    """Return the interpreter path even before the runtime has been installed."""
    build = target()
    if build:
        return Path(ctx["root"]) / "runtimes" / build / "bin" / "python3.15"
    return None


def current(ctx, state):
    """Refuse to stage a release from a redirected managed launcher."""
    path = state.get("managed_python")
    if path is None:
        return None
    seed = Path(ctx["original_prefix"]) / "bin/python"
    actual = seed.resolve(strict=True)
    if (str(actual) != path or not actual.is_file()
            or actual.parent.parent.parent != Path(ctx["root"]) / "runtimes"
            or actual.parent.name != "bin" or actual.name != "python3.15"):
        raise ConfigError("The original launcher no longer points to its managed Python")
    import richi_bootstrap as bootstrap
    bootstrap.require_interpreter({"prefix": ctx["original_prefix"]}, path)
    if state["current"] != "seed":
        bootstrap.require_interpreter(state["generations"][state["current"]], path)
    return actual


def asset_url(build):
    return _SOURCE + build.replace("+", "%2B") + "-install_only_stripped.tar.gz"


def _download(path, build, pin):
    url = asset_url(build)
    digest = hashlib.sha256()
    with path.open("xb") as output:
        def write(block):
            output.write(block)
            digest.update(block)
        size = _transfer(url, pin.size, write, asset=True, timeout=_ARCHIVE_TIMEOUT)
    if size != pin.size or digest.hexdigest() != pin.sha256:
        raise ConfigError("Managed Python download does not match the pinned build")


def _unpack(archive, root):
    # Older 3.9 installs lack tarfile extraction filters. These builds contain
    # regular files and relative aliases only. Write files before creating links.
    links = []
    size = 0
    with tarfile.open(archive, "r:gz") as bundle:
        for index, member in enumerate(bundle):
            parts = member.name.split("/")
            size += member.size
            if (index >= 10000 or size > 200 * 1024 * 1024 or member.size < 0
                    or len(parts) < 2 or parts[0] != "python"
                    or any(part in {"", ".", ".."} for part in parts)):
                raise ConfigError("Invalid managed Python archive entry")
            path = root.joinpath(*parts[1:])
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            if member.issym() and not os.path.isabs(member.linkname):
                links.append((path, member.linkname))
            elif member.isfile():
                with bundle.extractfile(member) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fchmod(output.fileno(), 0o700 if member.mode & 0o111 else 0o600)
                    os.fsync(output.fileno())
            else:
                raise ConfigError("Unsupported managed Python archive entry")
    for path, link in links:
        destination = (path.parent / link).resolve()
        if not destination.is_relative_to(root) or not destination.is_file():
            raise ConfigError("Invalid managed Python archive link")
        path.symlink_to(link)


def _tree_digest(root, caches=None):
    """Verify cached files and aliases again before executing a staged build."""
    digest = hashlib.sha256()
    for path, mode in sorted(tree_entries(root), key=lambda item: item[0].as_posix()):
        if stat.S_ISDIR(mode):
            continue
        if stat.S_ISLNK(mode):
            value = "link " + os.readlink(path)
        elif stat.S_ISREG(mode):
            # Creating a venv can populate the base interpreter's bytecode cache.
            if path.parent.name == "__pycache__":
                match = re.fullmatch(r"(.+)\.cpython-315(?:\.opt-\d+)?\.pyc(\.[0-9]{1,20})?", path.name)
                if match and (path.parent.parent / (match[1] + ".py")).is_file():
                    if not match[2]:
                        if caches is not None:
                            caches.append(path)
                        continue
                    # importlib writes to .pyc.<id> before renaming. It cannot
                    # import this file. Leave possible live writers alone and
                    # keep such trees ineligible for automatic removal.
                    if caches is not None:
                        continue
            value = "file " + hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            raise ConfigError("Unexpected file in managed Python runtime")
        digest.update((path.relative_to(root).as_posix() + "\0" + value + "\0").encode())
    return digest.hexdigest()


def _verify(root, pin):
    def scan():
        caches = []
        if root.is_symlink() or not root.is_dir() or _tree_digest(root, caches) != pin.tree:
            raise ConfigError("Managed Python files do not match the pinned build")
        return caches
    caches = retry_cache_change(scan)
    # These are disposable caches of the verified private distribution. Clear
    # them before the probe and venv children can read an unchecked .pyc.
    for path in caches:
        path.unlink(missing_ok=True)
    probe = ("import ensurepip, platform, sqlite3, ssl, sys, venv; "
             "print(platform.python_version(), sys.base_prefix)")
    with tempfile.TemporaryDirectory(dir=root.parent) as empty:
        result = subprocess.run([str(root / "bin/python3.15"), "-I", "-B", "-S",
                                 "-X", "pycache_prefix=" + empty, "-c", probe],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if result.returncode or result.stdout != (VERSION + " " + str(root) + "\n").encode():
        raise ConfigError("Unexpected managed Python version or prefix")


def cleanup_staging(ctx):
    """Remove only unfinished extractions marked by this installer under update.lock."""
    directory = Path(ctx["root"]) / "runtimes"
    if not directory.is_dir() or directory.resolve() != directory:
        return
    for stage in directory.glob(".staging-*"):
        marker = stage / ".richi-staging"
        if (stage.is_symlink() or not stage.is_dir() or marker.is_symlink()
                or not marker.is_file() or marker.stat().st_size != len(os.fsencode(stage))
                or marker.read_bytes() != os.fsencode(stage)):
            continue
        if all(p.name in {".richi-staging", "python.tar.gz", "python"} for p in stage.iterdir()):
            shutil.rmtree(stage)


def cleanup_retired(ctx, state):
    """Run after leased releases are collected, under the update and state locks."""
    if not _RETIRED_TREES or not state.get("managed_python"):
        return []
    directory = Path(ctx["root"]) / "runtimes"
    if directory.resolve() != directory or not directory.is_dir():
        return []
    active = {state["current"], state["previous"]}
    if any(key not in active for key in state["generations"]):
        return []  # A retired process or an incomplete collection still needs its base.
    prefixes = {Path(ctx["original_prefix"])}
    prefixes.update(Path(item["prefix"]) for item in state["generations"].values())
    protected = {Path(state["managed_python"]), Path(sys.base_prefix)}
    for prefix in prefixes:
        try:
            protected.add((prefix / "bin/python").resolve(strict=True))
        except (OSError, RuntimeError):
            return []
    removed = []
    for build, digest in _RETIRED_TREES.items():
        root = directory / build
        if (root.parent != directory or root.is_symlink() or not root.is_dir()
                or any(path.is_relative_to(root) for path in protected)):
            continue
        if _tree_digest(root) == digest:
            shutil.rmtree(root)
            removed.append(build)
    return removed


def resolve(ctx):
    """Stage atomically, retaining any previously installed interpreter for rollback."""
    python = expected(ctx)
    if python is None:
        return None
    root = python.parent.parent
    pin = _PINS[root.name[len(_PREFIX):]]
    try:
        if root.parent.resolve() != root.parent or root.is_symlink():
            raise ConfigError("Managed Python directory cannot contain symlinks")
        cleanup_staging(ctx)
        if root.exists():
            _verify(root, pin)
        else:
            root.parent.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".staging-", dir=root.parent) as temp:
                (Path(temp) / ".richi-staging").write_bytes(os.fsencode(temp))
                archive = Path(temp) / "python.tar.gz"
                candidate = Path(temp) / "python"
                _download(archive, root.name, pin)
                _unpack(archive, candidate)
                _verify(candidate, pin)
                for directory, _, _ in walk_for_sync(candidate):
                    sync_directory(directory)
                candidate.rename(root)
        # The launcher may live on a different filesystem. Persist the
        # destination before returning, including retries after fsync failed.
        sync_directory(root.parent)
        sync_directory(root.parent.parent)
        return python
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProvisioningIOError("Cannot install managed Python: " + str(exc)) from exc
    except (tarfile.TarError, EOFError) as exc:
        raise ConfigError("Cannot install managed Python: " + str(exc)) from exc
