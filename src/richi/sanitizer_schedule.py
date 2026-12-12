"""One local, per-user sanitizer timer for a registered workspace and desktop notifications."""
import hashlib
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

import richi_bootstrap
from richi_launcher import config, update_scheduler as os_jobs, workspaces

from . import private_files
from .errors import MemoryError


DEFAULT_INTERVAL_HOURS = 1
# Keep the launchd interval in seconds within a signed 32-bit integer.
MAX_INTERVAL_HOURS = (2**31 - 1) // 3600


def valid_interval_hours(value):
    return type(value) is int and 1 <= value <= MAX_INTERVAL_HOURS


def _workspace(settings):
    # A map can address its named workspace through explicit config and database paths.
    name = settings.workspace
    if not name:
        name = next((row["name"] for row in workspaces.list_workspaces()["workspaces"]
                     if Path(row["config_file"]) == settings.config_file), None)
    if not name:
        raise MemoryError("A background sanitizer needs a registered workspace")
    selected = config.resolve_settings(workspace=name, environ={})
    if (selected.config_file, selected.database, selected.data_dir) != (
            settings.config_file, settings.database, settings.data_dir):
        raise MemoryError("The scheduled workspace does not select this configuration and database")
    return name


def _console():
    # The original environment's console selects the active generation, even when
    # called from a map or dev runtime belonging to another generation.
    path = Path(richi_bootstrap.context()["original_prefix"]) / "bin" / "richi"
    if not path.is_file() or not os.access(path, os.X_OK):
        raise MemoryError("The permanent Richi console command is missing: " + str(path))
    return os_jobs._canonical(str(path), "Richi console")


def _plan(settings, interval_hours=DEFAULT_INTERVAL_HOURS):
    if not valid_interval_hours(interval_hours):
        raise MemoryError(f"Sanitizer interval must be a whole number of hours from 1 to {MAX_INTERVAL_HOURS}")
    if sys.platform not in {"darwin", "linux"}:
        raise MemoryError("The background sanitizer needs macOS launchd or Linux systemd --user")
    name = _workspace(settings)
    console = _console()
    identity = hashlib.sha256(os.fsencode(settings.config_file) + b"\0" + name.encode()).hexdigest()[:24]
    label = "io.github.hidanio.richi.sanitizer." + identity
    home = os_jobs._canonical(str(Path.home().resolve()), "home")
    argv = ["/usr/bin/env", "-i", "HOME=" + str(home), "PATH=/usr/bin:/bin"]
    check = [str(console), "-w", name, "sanitizer", "check", "--notify"]
    if sys.platform == "darwin":
        directory = home / "Library" / "LaunchAgents"
        files = {directory / (label + ".plist"): plistlib.dumps({
            "Label": label, "ProgramArguments": argv + check,
            "RunAtLoad": True, "StartInterval": interval_hours * 3600, "ProcessType": "Background",
        })}
        domain = "gui/" + str(os.getuid())
        return {"backend": "launchd", "binary": "/bin/launchctl", "directory": directory,
                "domain": domain, "target": domain + "/" + label, "label": label, "files": files}
    config_root, data_root = config._platform_dirs()
    config_home = os_jobs._canonical(str(config_root.parent), "XDG config directory")
    data_home = os_jobs._canonical(str(data_root.parent), "XDG data directory")
    directory = config_home / "systemd" / "user"
    argv.extend(["XDG_CONFIG_HOME=" + str(config_home), "XDG_DATA_HOME=" + str(data_home)])
    # Keep only the user session bus and the selected profile. %t is systemd's
    # own runtime-directory specifier, allowed only in these fixed arguments.
    args = [os_jobs._quote(part) for part in argv]
    args.extend(['"XDG_RUNTIME_DIR=%t"', '"DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus"'])
    args.extend(os_jobs._quote(part) for part in check)
    service = ("[Unit]\nDescription=Check local Richi sanitizer thresholds\n\n"
               "[Service]\nType=oneshot\nExecStart=" + " ".join(args) + "\n")
    # Keep the original hourly timer byte-for-byte for ownership checks.
    frequency = "hourly" if interval_hours == 1 else f"every {interval_hours} hours"
    timer = (f"[Unit]\nDescription=Check Richi sanitizer at login and {frequency}\n\n"
             f"[Timer]\nOnActiveSec=1s\nOnUnitInactiveSec={interval_hours}h\nAccuracySec=1min\n\n"
             "[Install]\nWantedBy=timers.target\n")
    return {"backend": "systemd", "binary": "/usr/bin/systemctl", "directory": directory, "label": label,
            "files": {directory / (label + ".service"): service.encode(),
                      directory / (label + ".timer"): timer.encode()}}


def _register(plan, created, restore=None):
    if plan["backend"] == "launchd":
        if restore is None or restore["registered"]:
            os_jobs._run(plan, ["bootstrap", plan["domain"], str(next(iter(plan["files"])))])
    else:
        if created:
            os_jobs._run(plan, ["--user", "daemon-reload"])
        timer = plan["label"] + ".timer"
        if restore is None or restore["enabled"] and restore["active"]:
            os_jobs._run(plan, ["--user", "enable", "--now", timer])
        elif restore["enabled"]:
            os_jobs._run(plan, ["--user", "enable", timer])
        elif restore["active"]:
            os_jobs._run(plan, ["--user", "start", timer])


def _unlink(plan, paths):
    # Reverse installation order. A remaining service is recoverable, but
    # systemd cannot verify a timer whose service has already been removed.
    for path in reversed(paths):
        if path in os_jobs._inventory(plan):
            path.unlink()
    if paths and plan["backend"] == "systemd":
        os_jobs._run(plan, ["--user", "daemon-reload"])


def _inspect(plan):
    files = os_jobs._inventory(plan)
    before = os_jobs._query(plan)
    complete = len(files) == len(plan["files"])
    if before["registered"] and not complete:
        raise MemoryError("The sanitizer scheduler registration has missing ownership files")
    if before.get("service_registered") and plan["directory"] / (plan["label"] + ".service") not in files:
        raise MemoryError("The sanitizer service has no matching ownership file")
    return files, before


def _remove(plan, files, before):
    if before["registered"]:
        os_jobs._stop(plan)
    elif before.get("service_registered"):
        os_jobs._run(plan, ["--user", "stop", plan["label"] + ".service"])
    _unlink(plan, files)
    return "removed" if files else "already_removed"


def _change(plan, enabled, restore=None, *, inspected=None):
    files, before = inspected if inspected is not None else _inspect(plan)
    if not enabled:
        return _remove(plan, files, before)
    if len(files) == len(plan["files"]) and before["active"] and before["enabled"]:
        return "already_installed"
    created = []
    try:
        wanted = restore.get("files", plan["files"]) if restore else plan["files"]
        for path, content in plan["files"].items():
            if path in wanted and path not in files:
                os_jobs._write(path, content)
                created.append(path)
        _register(plan, created, restore)
        after = os_jobs._query(plan)
        if restore is not None:
            flags = ("registered",) if plan["backend"] == "launchd" else ("active", "enabled")
            if any(after[key] != restore[key] for key in flags):
                raise MemoryError("The sanitizer scheduler did not restore its previous state")
        elif not (after["registered"] and after["active"] and after["enabled"]):
            raise MemoryError("The sanitizer scheduler did not become active")
    except (OSError, config.ConfigError, MemoryError) as exc:
        # Removing the ownership files of a still-running job would make a retry
        # impossible. Keep them if the manager cannot confirm that it stopped.
        try:
            after = os_jobs._query(plan)
            if not before["registered"] and after["registered"]:
                os_jobs._stop(plan)
            elif before["registered"] and plan["backend"] == "systemd":
                # A loaded timer may be disabled. enable --now can enable
                # autostart before reporting a failure to start the timer.
                timer = plan["label"] + ".timer"
                if after["enabled"] and not before["enabled"]:
                    os_jobs._run(plan, ["--user", "disable", timer])
                if after["active"] and not before["active"]:
                    os_jobs._run(plan, ["--user", "stop", timer])
            _unlink(plan, created)
        except (OSError, config.ConfigError) as rollback:
            raise MemoryError(f"Sanitizer registration failed: {exc}; rollback: {rollback}") from exc
        raise
    return "installed"


def _reschedule(previous, plan, inspected, restore):
    # Validate against the saved interval before stopping anything. A changed
    # interval needs a fresh registration even when the job label is unchanged.
    files, before = inspected
    wanted = restore.get("files", plan["files"]) if restore else plan["files"]
    changed = [path for path in files if path not in wanted or previous["files"][path] != plan["files"][path]]
    try:
        _remove(previous, changed, before)
        return _change(plan, True, restore)
    except (OSError, config.ConfigError, MemoryError) as exc:
        try:
            # A failed daemon-reload can leave the stopped timer loaded. Restore
            # its ownership file before querying the manager again.
            present = os_jobs._inventory(previous)
            for path in changed:
                if path not in present:
                    os_jobs._write(path, previous["files"][path])
            if previous["backend"] == "systemd":
                os_jobs._run(previous, ["--user", "daemon-reload"])
            # Files from an interrupted first install need not have been
            # activated. Rolling back must not start a previously inactive job.
            if before["active"] or before["enabled"]:
                _change(previous, True, before)
        except (OSError, config.ConfigError, MemoryError) as rollback:
            raise MemoryError(f"Cannot change sanitizer interval: {exc}; rollback: {rollback}") from exc
        raise


def _interrupted_interval(settings, pending, saved):
    # A manager timeout may have left either file installed. A later failed
    # save can also restore the last committed interval. Match exact files only.
    if (not isinstance(pending, list) or not 1 <= len(pending) <= 2
            or not all(valid_interval_hours(hours) for hours in pending)):
        raise MemoryError("Invalid pending sanitizer schedule")
    candidates = list(dict.fromkeys([*pending, saved] if saved else pending))
    for hours in candidates:
        plan = _plan(settings, hours)
        try:
            files = os_jobs._inventory(plan)
        except config.ConfigError:
            if hours == candidates[-1]:
                raise
        else:
            if plan["backend"] == "systemd" and len(files) < len(plan["files"]):
                # The process can exit between unlink and daemon-reload. Refresh
                # stale unit metadata before _inspect checks ownership again.
                os_jobs._run(plan, ["--user", "daemon-reload"])
            # A service without its timer is common to all intervals.
            return hours if len(files) == len(plan["files"]) else saved


def _restored(plan, previous):
    # Matching files alone do not prove a stopped job was restarted.
    try:
        files = os_jobs._inventory(previous or plan)
        job = os_jobs._query(previous or plan)
    except (OSError, config.ConfigError):
        return False
    if previous:
        return (len(files) == len(previous["files"]) and job["registered"]
                and job["enabled"] and job["active"])
    return not files and not job["registered"] and not job.get("service_registered")


def _transition(settings, plan, previous_hours, current_hours, remember, restore):
    previous = _plan(settings, previous_hours) if previous_hours else None
    # A failed first query cannot have changed the job. Keep offline edits
    # available until a change really needs a recovery record.
    inspected = _inspect(previous or plan)
    same_interval = previous is not None and previous_hours == current_hours
    if same_interval and restore is None and inspected[1]["active"] and inspected[1]["enabled"]:
        return "already_installed"
    if remember:
        intervals = [hours for hours in dict.fromkeys((previous_hours, current_hours)) if hours is not None]
        remember(intervals, dict(inspected[1], files=inspected[0]) if previous else None)
    try:
        if previous and current_hours is not None and (not same_interval or restore is not None):
            return _reschedule(previous, plan, inspected, restore)
        return _change(plan, current_hours is not None, restore, inspected=inspected)
    except (OSError, config.ConfigError, MemoryError):
        if remember and _restored(plan, previous):
            try:
                remember(None)
            except OSError:
                # The next explicit configuration can safely repeat recovery.
                pass
        raise


def set_enabled(settings, enabled, interval_hours=DEFAULT_INTERVAL_HOURS, *, previous_interval_hours=None,
                pending=None, remember=None, restore=None):
    """Install, replace or remove this workspace's timer after verifying ownership."""
    if type(enabled) is not bool:
        raise MemoryError("Sanitizer enabled must be a boolean")
    try:
        with private_files.locked(settings.database.with_name(settings.database.name + ".sanitizer-schedule")):
            if pending is not None:
                previous_interval_hours = _interrupted_interval(settings, pending, previous_interval_hours)
                if not enabled:
                    interval_hours = previous_interval_hours or pending[-1]
            plan = _plan(settings, interval_hours)
            current = interval_hours if enabled else None
            # Capture registration even when the files already match the request.
            if previous_interval_hours is not None or enabled:
                status = _transition(settings, plan, previous_interval_hours, current, remember, restore)
            else:
                status = _change(plan, enabled)
    except (OSError, ValueError) as exc:
        raise MemoryError("Cannot configure the sanitizer schedule: " + str(exc)) from exc
    return {"enabled": enabled, "status": status, "backend": plan["backend"], "label": plan["label"]}


def notify(settings, alert):
    """Submit a local OS notification. Acceptance by the OS does not confirm display."""
    reasons = alert.get("reasons", ())
    messages = []
    if "low_disk" in reasons:
        messages.append("На диске мало свободного места.")
    if "large_leftovers" in reasons:
        messages.append("Временные файлы экспериментов заняли много места.")
    if "rapid_growth" in reasons:
        messages.append("Быстро растёт каталог. Посмотрите путь и прирост в отчёте Санитайзера.")
    if not messages:
        raise MemoryError("The sanitizer has no notification reason")
    messages.append("Откройте карту Richi → Настройки → Обслуживание → Санитайзер.")
    body = " ".join(messages)
    title = "Richi — Санитайзер"
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", "on run argv", "-e",
                   "display notification (item 1 of argv) with title (item 2 of argv)",
                   "-e", "end run", body, title]
        backend = "osascript"
    elif sys.platform == "linux":
        binary = shutil.which("notify-send")
        if not binary:
            raise MemoryError("Desktop notifications need notify-send (libnotify) and a graphical user session")
        command = [binary, "--app-name=Richi", title, body]
        backend = "notify-send"
    else:
        raise MemoryError("Sanitizer notifications require macOS or a Linux desktop")
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MemoryError("Cannot submit sanitizer notification: " + str(exc)) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[:500] or str(result.returncode)
        raise MemoryError("The desktop notification service failed: " + detail)
    return {"backend": backend, "status": "submitted"}
