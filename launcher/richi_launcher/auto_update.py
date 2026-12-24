"""Opt-in installation maintenance; never resolves a workspace or opens SQLite.

The system scheduler invokes one bounded tick. A separate run lock prevents
overlap; short policy locks let disabling cancel a download or staged release.
Enable/disable serialize through auto-control.lock. The shared mutation order
is update.lock, auto.lock (policy), then installation state.lock.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import time
import uuid

from . import installation, managed_runtime, releases
from .config import ConfigError

DEFAULT_INTERVAL = 6 * 60 * 60
MIN_INTERVAL = 15 * 60
MAX_INTERVAL = 7 * 24 * 60 * 60
MAX_HISTORY = 20
AUTO_POLICY_VERSION = 2


def _now():
    return int(time.time())


def _read(ctx, name, default, *, formats=(1,)):
    path = Path(ctx["root"]) / name
    if path.is_symlink():
        raise ConfigError("Automatic update metadata cannot be a symlink: " + name)
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
    except FileNotFoundError:
        return default
    except OSError as exc:
        raise ConfigError("Cannot read automatic update metadata: " + str(exc)) from exc
    if len(raw) > 65536:
        raise ConfigError("Automatic update metadata exceeds its size limit")
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ConfigError("Invalid automatic update metadata: " + name) from exc
    if (not isinstance(result, dict) or type(result.get("format_version")) is not int
            or result["format_version"] not in formats):
        raise ConfigError("Unsupported automatic update metadata: " + name)
    return result


def _interval(value):
    if type(value) is not int or not MIN_INTERVAL <= value <= MAX_INTERVAL:
        raise ConfigError("Automatic update interval must be 900 through 604800 seconds")
    return value


def _config(ctx):
    value = _read(ctx, "auto.json", {"format_version": AUTO_POLICY_VERSION, "enabled": False,
                                    "interval_seconds": DEFAULT_INTERVAL, "policy_id": None,
                                    "auto_install": False}, formats=(1, AUTO_POLICY_VERSION))
    if type(value.get("enabled")) is not bool:
        raise ConfigError("Automatic update enabled must be a boolean")
    # Older policies enabled installation implicitly. Missing consent now means
    # checking only; inspection does not rewrite their configuration.
    value.setdefault("auto_install", False)
    if type(value["auto_install"]) is not bool:
        raise ConfigError("Automatic installation must be a boolean")
    if value["format_version"] == 1:
        value["auto_install"] = False
    _interval(value.get("interval_seconds"))
    if value["enabled"] and (not isinstance(value.get("policy_id"), str)
                             or not 1 <= len(value["policy_id"]) <= 128):
        raise ConfigError("Automatic update policy identity is missing")
    return value


def _migrate_policy(ctx, config):
    """Caller holds auto.lock; old launchers must reject newly checked policy."""
    if config["format_version"] != AUTO_POLICY_VERSION:
        config.update(format_version=AUTO_POLICY_VERSION, auto_install=False)
        _write(ctx, "auto.json", config)
    return config


def _state(ctx):
    value = _read(ctx, "auto-state.json", {"format_version": 1, "next_due": 0,
                  "failure_count": 0, "history": [], "in_progress": None,
                  "quarantine": None, "approved_generation": None})
    if (type(value.get("next_due")) is not int or value["next_due"] < 0
            or type(value.get("failure_count")) is not int or not 0 <= value["failure_count"] <= 100
            or not isinstance(value.get("history"), list) or len(value["history"]) > MAX_HISTORY
            or any(not isinstance(item, dict) for item in value["history"])
            or any(value.get(key) is not None and not isinstance(value[key], dict)
                   for key in ("in_progress", "quarantine"))):
        raise ConfigError("Invalid automatic update state")
    if value.get("approved_generation") is not None and not isinstance(value["approved_generation"], str):
        raise ConfigError("Invalid automatic update generation")
    pending = value.get("in_progress")
    if pending is not None:
        if (pending.get("phase") not in {"checking", "applying"}
                or type(pending.get("started_at")) is not int or pending["started_at"] < 0
                or any(not isinstance(pending.get(key), str) or not 1 <= len(pending[key]) <= 128
                       for key in ("attempt_id", "policy_id", "expected_generation"))):
            raise ConfigError("Invalid automatic update attempt journal")
    for record in (value.get("quarantine"), pending if pending and pending["phase"] == "applying" else None):
        if record is not None:
            releases.version_tuple(record.get("version"))
            if not isinstance(record.get("wheel_sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", record["wheel_sha256"]) is None:
                raise ConfigError("Invalid automatic update candidate checksum")
    return value


def _write(ctx, name, value):
    installation._atomic_json(Path(ctx["root"]) / name, value)


@contextmanager
def _lock(ctx, name="auto.lock", blocking=True):
    import fcntl
    root = Path(ctx["root"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or root.resolve() != root:
        raise ConfigError("Automatic update directory must be canonical")
    descriptor = os.open(str(root / name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(descriptor)


def _pause(ctx):
    return _read(ctx, "auto-pause.json", None)


def pause_for_rollback(ctx, generation):
    """Called under update.lock; pause installing, keep scheduled checks active.

    Returns a function that restores the previous pause state, for a rollback
    that fails to activate; otherwise installation would stay paused unnoticed.
    """
    with _lock(ctx):
        try:
            config = _config(ctx)
            if not config["enabled"]:
                return lambda: None
            # A previous launcher must not reinterpret a legacy enabled policy
            # as consent to install when rollback selects its older code.
            config = _migrate_policy(ctx, config)
            if not config["auto_install"]:
                return lambda: None
        except ConfigError:
            # A broken policy must never permit silently undoing rollback.
            pass
        try:
            previous = _pause(ctx)
        except ConfigError:
            previous = None
        _write(ctx, "auto-pause.json", {"format_version": 1, "reason": "manual_rollback",
                                        "time": _now(), "generation": generation})

    def restore():
        with _lock(ctx):
            if previous is None:
                (Path(ctx["root"]) / "auto-pause.json").unlink(missing_ok=True)
            else:
                _write(ctx, "auto-pause.json", previous)
    return restore


def _snapshot(ctx, local=None):
    from . import update_scheduler
    config, state, pause = _config(ctx), _state(ctx), _pause(ctx)
    if not config["auto_install"]:
        pause = None
    return {"status": ("disabled" if not config["enabled"] else "paused" if pause else "enabled"),
            "enabled": config["enabled"], "interval_seconds": config["interval_seconds"],
            "auto_install": config["auto_install"],
            "pause": pause, "next_due": state["next_due"],
            "last_attempt": state.get("last_attempt"), "last_outcome": state.get("last_outcome"),
            "in_progress": state.get("in_progress"), "quarantine": state.get("quarantine"),
            "failure_count": state["failure_count"], "history": list(state["history"]),
            "scheduler": update_scheduler.status(ctx),
            "installation": local if local is not None else installation.status()}


def status():
    """Read policy and recent outcomes without creating any files."""
    local = installation.status()
    if not local.get("supported"):
        return {"status": "unsupported", "enabled": False, "auto_install": False, "installation": local}
    return _snapshot(installation._context(), local)


# Outcomes that say nothing about which release is current or usable.
_TRANSIENT_OUTCOMES = {"check_failed", "download_failed", "cancelled", "busy"}
# Outcomes that make a specific release version unusable here.
_BLOCKED_OUTCOMES = {"incompatible_release", "release_changed", "candidate_failed", "quarantined"}


def notice():
    """Return a pending update to mention at chat start, or None.

    Only the stored history of background checks is read: no network, locks,
    policy migration or new files, and any failure means no notice. The command
    names the exact version found compatible, so it cannot install a newer
    release that a later check found unusable.
    """
    failures = (ConfigError, OSError, ValueError, KeyError, TypeError, AttributeError, SyntaxError)
    try:
        ctx, record = installation.current_record()
        current = record["version"]
        releases.version_tuple(current)
        blocked = set()
        # Newest first, only checks made on this version.
        for entry in reversed(_state(ctx)["history"]):
            status = entry.get("status")
            if entry.get("current_version") != current or status in _TRANSIENT_OUTCOMES:
                continue
            if status in _BLOCKED_OUTCOMES:
                blocked.add(entry.get("version"))
                continue
            version = entry.get("version")
            if (status == "update_available" and version not in blocked
                    and releases.version_tuple(version) > releases.version_tuple(current)):
                return {"status": "update_available", "version": version, "current_version": current,
                        "checked_at": entry.get("time"), "command": "richi update apply --version " + version}
            return None
    except failures:
        return None
    return None


def _has_preferences(root):
    # A pause or history can outlive a policy file. Do not reset either
    # when the installer sees a reused prefix.
    return any(os.path.lexists(root / name) for name in (
        "auto.json", "auto-state.json", "auto-pause.json", "auto-offer"))


def offer_once():
    """Suggest the command once after an upgrade of a legacy installer seed."""
    from . import installation_files
    ctx = installation._context()
    root = Path(ctx["root"])
    if _has_preferences(root) or not (root / "state.json").is_file():
        return None
    prefix = Path(ctx["original_prefix"])
    if not (prefix / installation_files.MARKER).is_file():
        return None
    owner = installation_files.installer_owner(prefix)
    if owner["phase"] != "configured" or "auto_update_offered" in owner:
        return None
    with _lock(ctx, blocking=False) as acquired:
        if not acquired or _has_preferences(root):
            return None
        if installation._state(ctx)["current"] == "seed":
            return None
        # The hint is informational. It never writes a policy or contacts the scheduler.
        fd = os.open(str(root / "auto-offer"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    return "To install stable Richi updates automatically every 6 hours, run: richi update auto enable --install"


def enable(interval_seconds=DEFAULT_INTERVAL, *, auto_install=False, initial=False):
    """Only the first installer may request initial scheduling without resetting a preference."""
    from . import update_scheduler
    _interval(interval_seconds)
    if type(auto_install) is not bool:
        raise ConfigError("Automatic installation must be a boolean")
    if initial and not auto_install:
        raise ConfigError("Initial scheduling requires installation consent")
    local = installation.status()
    if not local.get("supported"):
        raise ConfigError(local.get("reason", "Managed updates are unavailable"))
    ctx = installation._context()
    # Serialize scheduler registration/removal separately; never wait for the
    # installation lock while holding the short policy lock (auto.lock).
    with _lock(ctx, "auto-control.lock"):
        if not auto_install:
            with _lock(ctx):
                config = _config(ctx)
                if config["enabled"] and (config["auto_install"] or config["format_version"] == 1):
                    # Revoke before waiting for a candidate holding update.lock.
                    # No policy lock is held while waiting below. If scheduler
                    # setup subsequently fails, revocation remains effective.
                    config.update(format_version=AUTO_POLICY_VERSION, auto_install=False,
                                  policy_id=uuid.uuid4().hex)
                    _write(ctx, "auto.json", config)
        with installation._locked(ctx):
            with _lock(ctx):
                if initial:
                    root = Path(ctx["root"])
                    if _has_preferences(root) or os.path.lexists(root / "state.json"):
                        return {"status": "preserved"}
                config, state = _config(ctx), _state(ctx)
                local = installation.status()
                if not local.get("supported"):
                    raise ConfigError(local.get("reason", "Managed updates are unavailable"))
                update_scheduler.install(ctx)
                state.update(next_due=0, failure_count=0, quarantine=None, in_progress=None,
                             approved_generation=local["current"]["generation"])
                _write(ctx, "auto-state.json", state)
                config.update(format_version=AUTO_POLICY_VERSION, enabled=True,
                              interval_seconds=interval_seconds, auto_install=auto_install,
                              policy_id=uuid.uuid4().hex, enabled_at=_now())
                _write(ctx, "auto.json", config)
                (Path(ctx["root"]) / "auto-pause.json").unlink(missing_ok=True)
    return _snapshot(ctx)


def disable():
    """Persist disabled first, so even an OS deregistration failure is safe."""
    from . import update_scheduler
    ctx = installation._context()
    with _lock(ctx, "auto-control.lock"):
        with _lock(ctx):
            # Record an explicit opt-out even before the first schedule.
            config = _config(ctx)
            config.update(format_version=AUTO_POLICY_VERSION, enabled=False, auto_install=False,
                          policy_id=uuid.uuid4().hex, disabled_at=_now())
            _write(ctx, "auto.json", config)
        update_scheduler.remove(ctx)
    return _snapshot(ctx)


def _allowed(ctx, policy_id, *, require_install=True):
    config = _config(ctx)
    return (config["enabled"] and config.get("policy_id") == policy_id
            and (not require_install or config["auto_install"])
            and (not config["auto_install"] or _pause(ctx) is None))


def _error(exc):
    return " ".join(str(exc).split())[:500]


def _finish(ctx, attempt, outcome, *, version=None, error=None, retry=False,
            quarantine=None, append=True, action=None):
    with _lock(ctx):
        state, config = _state(ctx), _config(ctx)
        pending = state.get("in_progress")
        result = {"status": outcome}
        if version is not None:
            result["version"] = version
        if error is not None:
            result["error"] = _error(error)
        if action is not None:
            result["action"] = action
        # Explicit re-enable creates a fresh policy while an old tick may still
        # be downloading. It owns the new state and cannot be overwritten here.
        if not pending or pending.get("attempt_id") != attempt["attempt_id"]:
            return result
        now = _now()
        failures = min(state["failure_count"] + 1, 100) if retry else 0
        delay = min(config["interval_seconds"], MIN_INTERVAL * 2 ** min(failures - 1, 12)) if retry else config["interval_seconds"]
        deadline = error.retry_at if retry and isinstance(error, releases.TransientReleaseError) else 0
        state.update(in_progress=None, failure_count=failures, next_due=max(now + delay, deadline))
        if quarantine is not None:
            state["quarantine"] = quarantine
        if outcome in {"updated", "recovered_updated"}:
            state["quarantine"] = None
        if append:
            entry = dict(result, time=now)
            current = installation.status().get("current") or {}
            entry["current_version"] = current.get("version")
            state.update(last_attempt=attempt["started_at"], last_outcome=entry)
            state["history"] = (state["history"] + [entry])[-MAX_HISTORY:]
        _write(ctx, "auto-state.json", state)
        result["next_due"] = state["next_due"]
        return result


class _JournalError(ConfigError):
    """A journal write failed before the installation pointer could change."""


def _write_attempt(ctx, state):
    try:
        _write(ctx, "auto-state.json", state)
    except OSError as exc:
        raise _JournalError(str(exc)) from exc


def _before_stage(ctx, attempt, version, checksum):
    """Recheck consent and mark the first candidate download under update.lock."""
    with _lock(ctx):
        state = _state(ctx)
        if state.get("in_progress") != attempt or not _allowed(ctx, attempt["policy_id"]):
            return False
        attempt.update(phase="applying", version=version, wheel_sha256=checksum)
        state["in_progress"] = attempt
        _write_attempt(ctx, state)
        return True


@contextmanager
def _activation_guard(ctx, attempt):
    # installation.apply_release holds update.lock around this context. Keep
    # auto.lock through the pointer write so disable cannot race activation.
    with _lock(ctx):
        state = _state(ctx)
        active = state.get("in_progress")
        allowed = (_allowed(ctx, attempt["policy_id"]) and active == attempt
                   and state.get("approved_generation") == attempt["expected_generation"])

        def prepare(generation):
            # Persist the unique destination *before* committing the pointer.
            # A manual activation of identical bytes gets a different ID.
            active["target_generation"] = generation
            _write_attempt(ctx, state)

        yield prepare if allowed else False
        if allowed:
            state = _state(ctx)
            pending = state.get("in_progress")
            if pending and pending.get("attempt_id") == attempt["attempt_id"]:
                current = installation.status().get("current") or {}
                state["approved_generation"] = current.get("generation")
                _write(ctx, "auto-state.json", state)


def _recovery(ctx, pending):
    # Recovery reports committed outcomes, so serialize against manual changes
    # just like activation and re-read the journal after both locks.
    # The snapshot taken before acquiring them is never sufficient evidence.
    try:
        with installation._locked(ctx, blocking=False):
            with _lock(ctx):
                state = _state(ctx)
                fresh = state.get("in_progress")
                policy = _config(ctx)
                checking_only = policy["enabled"] and not policy["auto_install"]
                if (not fresh or fresh.get("attempt_id") != pending["attempt_id"]
                        or not (_allowed(ctx, pending["policy_id"], require_install=False) or checking_only)):
                    return {"status": "cancelled"}
                local = installation.status()
                if policy["auto_install"] and local.get("supported") and installation.files_pending(ctx):
                    generation = local["current"]["generation"]
                    if (generation == fresh.get("target_generation")
                            or generation == fresh.get("expected_generation") == state.get("approved_generation")):
                        installation.recover_files(ctx)
                        local = installation.status()
                if not local.get("supported"):
                    return {"status": "unsupported", "reason": local.get("reason")}
                current, pending = local["current"], fresh
                auto_install = policy["auto_install"]
                version = pending.get("version")
                changed = current.get("generation") != pending.get("expected_generation")
                verified = (pending["phase"] == "applying" and version == current.get("version")
                            and pending.get("wheel_sha256") == current.get("wheel_sha256"))
                # Legacy journals only have the final approval. New ones also
                # bind the exact target generation to this policy and attempt.
                prepared = (pending.get("target_generation") == current["generation"]
                            and state.get("approved_generation") == pending["expected_generation"])
                if not auto_install:
                    # A legacy applying journal is not installation consent.
                    # Retire it without approving or resuming installation, and
                    # keep scheduled checks working after manual changes.
                    outcome = "cancelled" if pending["phase"] == "applying" else "interrupted_check"
                elif changed and verified and (prepared or state.get("approved_generation") == current["generation"]):
                    if prepared:
                        state["approved_generation"] = current["generation"]
                        _write(ctx, "auto-state.json", state)
                    outcome = "recovered_updated"
                elif changed:
                    _write(ctx, "auto-pause.json", {"format_version": 1, "reason": "installation_changed",
                           "time": _now(), "generation": current.get("generation")})
                    outcome = "superseded"
                elif pending.get("target_generation") or pending.get("python_transfer") is True:
                    # No candidate failed validation. Either the interpreter
                    # transfer stopped or we reconciled a prepared activation.
                    outcome = "interrupted_check"
                else:
                    outcome = "interrupted_candidate" if pending["phase"] == "applying" else "interrupted_check"
    except installation._InstallationBusy:
        return {"status": "busy"}
    quarantine = ({"version": version, "wheel_sha256": pending.get("wheel_sha256"),
                   "reason": "Installation was interrupted before activation"}
                  if outcome == "interrupted_candidate" else None)
    return _finish(ctx, pending, outcome, version=version, quarantine=quarantine,
                   retry=outcome == "interrupted_check" or (outcome == "cancelled" and not auto_install))


def run():
    """Perform at most one due attempt; no workspace, config or database access."""
    ctx = installation._context()
    config, state = _config(ctx), _state(ctx)
    if not config["enabled"]:
        return {"status": "disabled"}
    if config["format_version"] != AUTO_POLICY_VERSION:
        with _lock(ctx):
            config = _migrate_policy(ctx, _config(ctx))
        if not config["enabled"]:
            return {"status": "disabled"}
    if config["auto_install"] and _pause(ctx):
        return {"status": "paused", "pause": _pause(ctx)}
    if state.get("in_progress") is None and _now() < state["next_due"]:
        return {"status": "not_due", "next_due": state["next_due"]}
    with _lock(ctx, "auto-run.lock", blocking=False) as acquired:
        if not acquired:
            return {"status": "busy"}
        with _lock(ctx):
            config, state = _config(ctx), _state(ctx)
            if not config["enabled"]:
                return {"status": "disabled"}
            if config["auto_install"] and _pause(ctx):
                return {"status": "paused", "pause": _pause(ctx)}
            local = installation.status()
            if not local.get("supported"):
                return {"status": "unsupported", "reason": local.get("reason")}
            current = local["current"]
            pending = state.get("in_progress")
            if (config["auto_install"] and pending is None
                    and current["generation"] != state.get("approved_generation")):
                pause = {"format_version": 1, "reason": "installation_changed",
                         "time": _now(), "generation": current["generation"]}
                _write(ctx, "auto-pause.json", pause)
                return {"status": "paused", "pause": pause}
            if pending is None and _now() < state["next_due"]:
                return {"status": "not_due", "next_due": state["next_due"]}
            if pending is None:
                pending = {"attempt_id": uuid.uuid4().hex, "policy_id": config["policy_id"],
                           "started_at": _now(), "phase": "checking",
                           "expected_generation": current["generation"]}
                state["in_progress"] = pending
                _write(ctx, "auto-state.json", state)
                recovery = False
            else:
                recovery = True
        # A manual switch can be interrupted without an automatic attempt.
        # Restore its files before deciding whether the seed can be migrated.
        if recovery or (config["auto_install"] and installation.files_pending(ctx)):
            return _recovery(ctx, pending)
        try:
            release = releases.fetch_release()
        except (ConfigError, OSError) as exc:
            return _finish(ctx, pending, "check_failed", error=exc, retry=True)
        if not _allowed(ctx, pending["policy_id"], require_install=False):
            return _finish(ctx, pending, "cancelled")
        if release is None:
            return _finish(ctx, pending, "no_release")
        version = release["version"]
        if releases.version_tuple(version) < releases.version_tuple(current["version"]):
            return _finish(ctx, pending, "older_release", version=version)
        checksum = release["manifest"]["wheel"]["sha256"]
        if version == current["version"] and checksum == current.get("wheel_sha256"):
            from . import runtime_transition
            if not config["auto_install"] or not runtime_transition.pending(local):
                error = (local.get("previous") or {}).get("python_error")
                if error:
                    return _finish(ctx, pending, "unsupported", version=version, error=error)
                return _finish(ctx, pending, "up_to_date", version=version)
        if not config["auto_install"]:
            assessment = installation.assess_release(release["manifest"], current)
            if not assessment["can_apply"]:
                return _finish(ctx, pending, assessment["status"], version=version,
                               error=assessment["message"])
            return _finish(ctx, pending, assessment["status"],
                           version=version, action="richi update apply --version " + version)
        with _lock(ctx):
            state = _state(ctx)
            quarantined = state.get("quarantine")
            blocked = quarantined and releases.version_tuple(version) <= releases.version_tuple(quarantined["version"])
        if blocked:
            return _finish(ctx, pending, "quarantined", version=version)
        try:
            result = installation.apply_release(release, expected_generation=pending["expected_generation"],
                        blocking=False, before_apply=lambda: _allowed(ctx, pending["policy_id"]),
                        before_stage=lambda: _before_stage(ctx, pending, version, checksum),
                        activation_guard=lambda: _activation_guard(ctx, pending), require_auto=True)
        except (_JournalError, managed_runtime.ProvisioningIOError) as exc:
            return _finish(ctx, pending, "check_failed", version=version, error=exc, retry=True)
        except releases.TransientReleaseError as exc:
            return _finish(ctx, pending, "download_failed", version=version, error=exc, retry=True)
        except (ConfigError, OSError) as exc:
            active = _state(ctx).get("in_progress")
            if (active and active["attempt_id"] == pending["attempt_id"]
                    and active.get("target_generation")):
                # A prepared activation can fail while writing the file journal
                # or replacing the pointer. Reconcile under both locks as after
                # an interruption. apply_release wraps local I/O in ConfigError.
                if (isinstance(exc, OSError) or isinstance(exc.__cause__, OSError)
                        or installation._state(ctx)["current"] == active["target_generation"]):
                    return _recovery(ctx, active)
            return _finish(ctx, pending, "candidate_failed", version=version, error=exc,
                           quarantine={"version": version, "wheel_sha256": checksum, "reason": _error(exc)})
        outcome = result["status"]
        finished = _finish(ctx, pending, "up_to_date" if outcome == "already_current" else outcome,
                           version=version, retry=outcome == "busy", append=outcome != "busy")
        if outcome == "updated":
            # Maps re-execute themselves in their own sessions: a scheduler job
            # never becomes the parent of a long-running map.
            from . import maps
            handed_off = maps.after_activation(result)
            finished.update(maps=handed_off.get("maps", []),
                            restart_maps_required=handed_off.get("restart_maps_required", True))
            if "maps_error" in handed_off:
                finished["maps_error"] = handed_off["maps_error"]
        return finished
