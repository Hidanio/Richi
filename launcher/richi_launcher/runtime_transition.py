"""Move the original launcher and both release environments in one activation."""
from contextlib import contextmanager
import fcntl
import hashlib
from pathlib import Path

import richi_bootstrap as bootstrap
from . import installation_files, managed_runtime, releases, seed_switch
from .config import ConfigError


def needed(ctx, state, same):
    """Only configured first-party installs are eligible. No network or writes."""
    if state["current"] == "seed" or (same and not state["previous"]):
        return False
    expected = managed_runtime.expected(ctx)
    if expected is None or state.get("managed_python") == str(expected):
        return False
    return seed_switch.eligible(ctx, state)


def pending(local):
    """An unchanged application can still need its first private interpreter."""
    if not local.get("supported") or not local.get("previous"):
        return False
    ctx = bootstrap.context()
    state = bootstrap.read_state(ctx)
    return state["current"] == local["current"]["generation"] and needed(ctx, state, True)


def provision(ctx):
    interpreter = managed_runtime.resolve(ctx)
    if interpreter is None or interpreter != managed_runtime.expected(ctx):
        raise ConfigError("The managed Python target changed during this update")
    return interpreter


def rollback_release(ctx, record):
    """Recover the exact wheel, including when a legacy installer owns the seed."""
    owner = record
    if record["kind"] == "seed":
        owner = installation_files.installer_owner(Path(ctx["original_prefix"]))
    release = releases.fetch_release(record["version"])
    if (owner.get("version") != record["version"] or not release
            or release["manifest"]["version"] != record["version"]
            or release["manifest"]["wheel"]["sha256"] != owner.get("wheel_sha256")):
        raise ConfigError("Cannot verify the original rollback wheel for the Python switch")
    return release


@contextmanager
def switch(ctx, before, after, interpreter, record):
    """Take the seed exclusively only after taking state.lock, as in collection."""
    if bootstrap.read_state(ctx) != before:
        raise ConfigError("Installation changed during the Python switch")
    anchor = Path(before["seed_bootstrap"])
    with anchor.open("rb") as seed:
        try:
            fcntl.flock(seed, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise installation_files.InstallationBusy() from exc
        changes = seed_switch.operations(ctx, before, interpreter, record)
        for change in changes:
            if Path(change["path"]).name == "richi_bootstrap.py":
                # Persist the new directory chain before the journal can
                # redirect bin/python. A retry may find empty directories.
                site = Path(change["path"]).parent
                (site / "richi").mkdir(mode=0o700, parents=True, exist_ok=True)
                for parent in (site, site.parent, site.parent.parent):
                    installation_files.sync_directory(parent)
                data = installation_files.contents(change["after"])
                after["managed_bootstrap_sha256"] = hashlib.sha256(data).hexdigest()
        yield changes
