#!/usr/bin/env python3
"""Start, reuse, stop or restart the loopback map without a persistent terminal."""

import argparse
from contextlib import ExitStack, contextmanager
import errno
import json
import os
from pathlib import Path
import shlex
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

from richi_launcher.config import resolve_settings, ConfigError
from richi_launcher.runtime import (ACTIVE_RUNTIME, LAUNCHER_ROOT, current_runtime, lease_fds, resolve_runtime,
                                    runtime_command)
from richi_launcher.workspaces import choose_config
from . import map_access, private_files
from .errors import ArtifactError, MemoryError
from .map_preflight import preflight
from .memory import Parser
# maps is None when the installed launcher has no map protocol or another one.
from .serve import (GENERATION_ENV, RESTARTED_ENV, RESUMED_ENV, compatible_health, config_arguments,
                    database_schema, foreign_answer, maps, read_health, store_arguments, url, worker_environment)


BASE = Path(__file__).resolve().parent
# richi map uses the configured port and the next ten (richi_launcher.maps.PORT_RANGE).
PORT_RANGE = 11
RESTARTING = ("Карта на %s перезапускается дольше обычного: она завершает запросы или новая версия "
              "ещё стартует. Повторите команду через несколько секунд.")
NO_MAP_CONTROL = ("Установленный richi_launcher не может останавливать карты: у него нет протокола карты "
                  "этой версии Richi или другая его версия. Обновите ту сторону, что старше (установку "
                  "через richi update apply или checkout), либо выполните richi config set dev false.")


class _NoMapControl(Exception):
    """Stands in for maps.Refused without the map protocol, where no map is signalled."""


# A map that was not signalled or stopped; its as_dict() is the command's answer.
MapRefused = maps.Refused if maps is not None else _NoMapControl


def _ports(first_port):
    return range(first_port, min(first_port + PORT_RANGE, 65536))


def _store_restarts(ports, database, **options):
    if maps is None:
        return [], []
    if hasattr(maps, "store_restarts"):
        return maps.store_restarts(ports, database, **options)
    # An older installed launcher has no storage identity in its map registry.
    return maps.wait_for_restarts(ports, **options), []


def _known_ports(ports, database):
    """These ports, then the ports of the installation's running maps, then the port this storage's map recorded.

    A map of this storage started with another --port, or before the port
    setting changed, listens outside the range; it is still the storage's map.
    Finding it keeps one map, and one edit key, per storage. The installation's
    registry exists only once it is managed; the record beside the store
    (map_access.record_port) exists everywhere. Either is only where to look:
    the map that answers there is checked like any other. A new map starts in
    the range only.
    """
    ports = list(ports)
    registry = getattr(maps, "registry", None)
    root = os.environ.get(getattr(maps, "ROOT_ENV", None) or "RICHI_INSTALLATION_ROOT")
    if root and callable(getattr(registry, "registered_ports", None)):
        try:
            ports += [port for port in registry.registered_ports(root) if port not in ports]
        except (OSError, ValueError):
            pass
    recorded = map_access.recorded_port(database)
    if recorded is not None and recorded not in ports:
        ports.append(recorded)
    return ports


def _probe_health(port):
    health = read_health(port)
    if health is None and not available(port):
        try:
            health = read_health(port, timeout=2.5)
        except TypeError:
            pass
    return health


def healthy(port, database, runtime=None, config_file=None):
    """This storage's map on this runtime answers on the port, and it is this user's map serving it."""
    health = _probe_health(port)
    return compatible_health(health, database, runtime, config_file) and foreign_answer(port, health) is None


def managed_health(health, database, config_file):
    """Only wait on a server declaring the same configuration; never signal it."""
    return (isinstance(health, dict) and health.get("application") == "project-memory-map"
            and health.get("database") == str(database)
            and health.get("config_file") == (str(config_file) if config_file is not None else None)
            and isinstance(health.get("capabilities"), list)
            and "runtime_reload" in health["capabilities"]
            and "workspace_selection" in health["capabilities"])


def follows_itself(health):
    """A map that will converge on this runtime by itself: same generation and launcher.

    Its watcher resolves the same configuration inside the same installed
    launcher, as for a dev switch. A map of another generation or installation
    environment keeps its code until it is replaced.
    """
    if health.get("installation_generation") != os.environ.get(GENERATION_ENV):
        return False
    # Maps before this release do not report their launcher; the package check below covers them.
    if health.get("launcher") is not None and health["launcher"] != str(LAUNCHER_ROOT):
        return False
    runtime = health.get("runtime")
    if not isinstance(runtime, dict):
        return False
    if runtime.get("mode") == "dev":
        return True
    try:
        return Path(runtime["package"]).parent == LAUNCHER_ROOT
    except (KeyError, TypeError):
        return False


def available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Match HTTPServer so a stopped map's TIME_WAIT connections do not
        # make a restart drift to the next port. Live listeners still conflict.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _verified_runtime_dir(database):
    return map_access.runtime_dir(database, create=True)


def _open_append_log(log_path):
    nonblock = getattr(os, "O_NONBLOCK", 0)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | nonblock | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(log_path), flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError(errno.EPERM, "Unsafe map server log file", str(log_path))
        os.fchmod(descriptor, 0o600)
        if nonblock:
            try:
                import fcntl
                current = fcntl.fcntl(descriptor, fcntl.F_GETFL)
                fcntl.fcntl(descriptor, fcntl.F_SETFL, current & ~nonblock)
            except (ImportError, OSError):
                pass
        return os.fdopen(descriptor, "ab")
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def _launch_lock(database):
    try:
        import fcntl
    except ImportError as exc:
        raise RuntimeError("The background map launcher currently requires macOS or Linux") from exc
    runtime = _verified_runtime_dir(database)
    lock_file = runtime / "map-launch.lock"
    # Serialize double-clicks so the launcher never starts duplicate instances.
    descriptor = private_files.open_lock(
        str(lock_file), os.O_RDWR | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError(errno.EPERM, "Unsafe map launch lock file", str(lock_file))
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            pass
        deadline = time.monotonic() + 12
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise RuntimeError("Запуск карты уже выполняется. Повторите через несколько секунд.")
                time.sleep(0.1)
        yield runtime
    finally:
        os.close(descriptor)


def _is_map(health):
    """A Richi map's health answer; without the launcher's map protocol only its application name is known."""
    if maps is not None:
        return maps.is_map(health)
    return isinstance(health, dict) and health.get("application") == "project-memory-map"


def _started_healthy(port, resolved_database, runtime_selection, config_file, cross_runtime):
    if not cross_runtime and config_file is not None:
        return healthy(port, resolved_database, runtime_selection, config_file)
    # A map always reports its configuration file, so config_file=None cannot go through
    # compatible_health, which would then require that the map report none.
    health = read_health(port)
    return (_is_map(health)
            and health.get("database") == str(resolved_database)
            and health.get("runtime") == runtime_selection.as_dict()
            and (config_file is None or health.get("config_file") == str(config_file))
            and foreign_answer(port, health) is None)


def _map_environment(config_file, workspace, config_required, *, clean_env_overrides=False, data_dir=None):
    """The environment of a map process; a resumed map drops the storage selection of the command that paused it."""
    environment = worker_environment(config_file, workspace, config_required)
    if not clean_env_overrides:
        return environment
    for key in ("RICHI_DB", "RICHI_PORT", "RICHI_DATA_DIR"):
        environment.pop(key, None)
    if config_file is None:
        for key in ("RICHI_CONFIG", "RICHI_ACTIVE_CONFIG", "RICHI_ACTIVE_WORKSPACE"):
            environment.pop(key, None)
        # Without --config the map gets --db, which only the default workspace accepts.
        environment["RICHI_WORKSPACE"] = "default"
    # A map selected through --config resolves its data directory before the active workspace label
    # applies, so a named workspace without data_dir in its config needs it here, as richi map passes
    # it. A workspace selected by name refuses RICHI_DATA_DIR.
    if data_dir is not None and environment.get("RICHI_WORKSPACE") in (None, "default"):
        environment["RICHI_DATA_DIR"] = str(data_dir)
    environment[RESUMED_ENV] = "1"
    return environment


def _start(port, database, config_file, runtime_selection, config_required, workspace, runtime_dir,
           *, resumed_secret=None, clean_env_overrides=False, data_dir=None, cross_runtime=False):
    resolved_database = Path(database).resolve()
    log_path = runtime_dir / "map-server.log"
    environment = _map_environment(config_file, workspace, config_required,
                                   clean_env_overrides=clean_env_overrides, data_dir=data_dir)
    if resumed_secret:
        try:
            map_access.stage_resumed_secret(resolved_database, port, resumed_secret)
            environment[RESTARTED_ENV] = "1"
        except OSError:
            resumed_secret = None
    try:
        with _open_append_log(log_path) as log:
            written = log.tell()
            child = subprocess.Popen(
                runtime_command(runtime_selection, [*config_arguments(config_file, config_required),
                                                     "--db", str(database), "--port", str(port)],
                                action="serve"),
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                close_fds=True, start_new_session=True, pass_fds=lease_fds(),
                env=environment,
            )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and child.poll() is None:
            if _started_healthy(port, resolved_database, runtime_selection, config_file, cross_runtime):
                return {"url": url(port), "status": "started", "pid": child.pid}
            time.sleep(0.1)
        exited = child.poll() is not None
        if not exited:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        # A map that handed itself off concurrently may own the port now.
        if _started_healthy(port, resolved_database, runtime_selection, config_file, cross_runtime):
            return {"url": url(port), "status": "existing"}
        # Only a map that exited by itself wrote why; one stopped here may have started but never answered.
        reason = _reason(log_path, written) if exited else ": она не ответила за 8 секунд"
        raise RuntimeError("Карта не запустилась" + reason + ". Подробности: " + str(log_path))
    finally:
        if resumed_secret:
            try:
                map_access.clear_staged_secret(resolved_database)
            except OSError:
                pass


def _reason(log_path, offset):
    """The last line this map wrote to the shared log, such as why it could not listen."""
    try:
        descriptor = os.open(str(log_path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ""
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return ""
        os.lseek(descriptor, offset, os.SEEK_SET)
        raw = os.read(descriptor, 65536)
    except OSError:
        return ""
    finally:
        os.close(descriptor)
    lines = [line.strip() for line in raw.decode("utf-8", "replace").splitlines()]
    lines = [line for line in lines if line]
    return ": " + lines[-1][:500] if lines else ""


def _can_listen():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            probe.listen(1)
        return True
    except OSError:
        return False


def _hand_off_in_place(port, health, database, config_file, runtime_selection):
    """Ask a map of this installation to re-execute on the current version, keeping its PID.

    Returns the result, or None when the map cannot do it here: then it is
    replaced instead. A map that is already handing itself off is rescanned
    rather than stopped.
    """
    if (maps is None or maps.HANDOFF_CAPABILITY not in health.get("capabilities", [])
            or not maps.running_current_generation()):
        return None
    verified, _unverified = maps.inspect(health, port)
    if verified is None or not maps.installation_owns(verified.launcher):
        return None
    if maps.handoff_problem(database_schema(database)) is not None:
        # The map would refuse to follow; replacing it checks the runtime first.
        return None
    reason = maps.request_handoff(port, health)
    if reason in maps.RETRYABLE:
        raise MapRefused(reason, port, health["pid"])
    if reason is not None:
        return None
    # The map checks the new release before it switches; wait as long as that may take.
    deadline, current = time.monotonic() + maps.HANDOFF_TIMEOUT, None
    while time.monotonic() < deadline:
        current = read_health(port)
        if (compatible_health(current, Path(database).resolve(), runtime_selection, config_file)
                and foreign_answer(port, current) is None):
            return {"url": url(port), "status": "restarted", "pid": current["pid"],
                    "previous": {"pid": health["pid"], "version": health["runtime"].get("version"),
                                 "exited": current["pid"] != health["pid"]}}
        time.sleep(0.1)
    if maps.is_map(current) and all(current.get(key) == health.get(key)
                                    for key in ("pid", "runtime", "installation_generation")):
        # It kept its version (its log says why): replacing it checks the runtime first.
        return None
    # It is still switching, or switched to something else: look again.
    raise MapRefused(maps.Reason.CHANGED, port, health["pid"])


def _settle(port, timeout=5):
    """After a map changed under us, wait until its port serves a map again or stays free."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if read_health(port) is not None:
            return
        time.sleep(0.1)


def _replace(port, health, database, config_file, runtime_selection, config_required, workspace, runtime_dir):
    """Stop a verified Richi map of this storage and start this runtime on its URL."""
    if maps is None:
        raise RuntimeError(NO_MAP_CONTROL)
    if not _can_listen():
        # For example a sandbox without local network: keep the working map.
        raise RuntimeError("Это окружение не может открыть локальный порт; работающая карта не остановлена.")
    try:
        # Check the new runtime before touching a working map.
        preflight(runtime_selection, database,
                  config_file=config_file if config_file is not None and
                  (config_required or Path(config_file).is_file()) else None)
    except ConfigError as exc:
        raise RuntimeError("Новая версия карты не прошла проверку; работающая карта не остановлена: "
                           + str(exc)) from exc
    stopped = maps.stop(port, health)
    result = _start(port, database, config_file, runtime_selection, config_required, workspace, runtime_dir)
    result["status"] = "restarted"
    result["previous"] = {"pid": stopped.pid, "version": stopped.version, "exited": stopped.exited}
    return result


def launch(database, first_port, config_file=None, runtime=None, config_required=False, workspace=None,
           restart=False):
    runtime_selection = runtime or current_runtime()
    with _launch_lock(database) as runtime_dir:
        for attempt in range(3):
            try:
                return _launch_locked(database, first_port, config_file, runtime_selection, config_required,
                                      workspace, restart, runtime_dir)
            except MapRefused as exc:
                if not exc.retryable or attempt == 2:
                    raise
                _settle(exc.port)


def _launch_locked(database, first_port, config_file, runtime_selection, config_required, workspace,
                   restart, runtime_dir):
    ports = _ports(first_port)
    known = _known_ports(ports, database)
    # A map reports the resolved path of its store.
    served = Path(database).resolve()
    # A map re-executing on a new version has no health for a moment.
    restarting, _ = _store_restarts(known, served)
    transitioning, stale, foreign = [], None, None
    for port in known:
        health = _probe_health(port)
        if not restart and compatible_health(health, served, runtime_selection, config_file):
            reason = foreign_answer(port, health)
            if reason is None:
                return {"url": url(port), "status": "existing"}
            # It claims to be this map but is not this user's map on that port.
            foreign = foreign or MapRefused(reason, port, health.get("pid"))
            continue
        if not managed_health(health, served, config_file):
            continue
        if not restart and follows_itself(health):
            transitioning.append(port)
        elif stale is None:
            stale = (port, health)
    if transitioning:
        # The server watches this config and replaces itself. Waiting avoids
        # duplicate maps during a release/dev switch and cannot kill an
        # unrelated process, even if it reports a misleading health payload.
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            for port in transitioning:
                if healthy(port, served, runtime_selection, config_file):
                    return {"url": url(port), "status": "existing"}
            time.sleep(0.1)
        raise RuntimeError("Карта ещё использует другой runtime. Проверьте конфигурацию и "
                           + str(runtime_dir / "map-server.log"))
    if stale is not None:
        # A map of this installation switches in place when asked. An older
        # map or another installation environment is replaced; either way the
        # port and URL stay with this storage.
        if not restart:
            handed_off = _hand_off_in_place(stale[0], stale[1], database, config_file, runtime_selection)
            if handed_off is not None:
                return handed_off
        return _replace(stale[0], stale[1], database, config_file, runtime_selection,
                        config_required, workspace, runtime_dir)
    if foreign is not None:
        # Neither reused nor signalled, and no second map beside what may be a real one.
        raise foreign
    if restarting:
        # Not back yet and its storage is unknown: it may be this one, so no second map.
        raise RuntimeError(RESTARTING % url(restarting[0]))
    restarting, reserved = _store_restarts(known, served, timeout=0)
    if restarting:
        # A map began to restart while this scan looked at its port: look again.
        raise MapRefused(maps.Reason.CHANGED, first_port)
    port = next((port for port in ports if port not in reserved and available(port)), None)
    if port is None:
        raise RuntimeError("Не найден свободный локальный порт для карты.")
    return _start(port, database, config_file, runtime_selection, config_required, workspace, runtime_dir)


def stop(database, first_port, config_file=None):
    """Stop this storage's map; only a process verified through its health is signalled."""
    if maps is None:
        raise RuntimeError(NO_MAP_CONTROL)
    with _launch_lock(database):
        for attempt in range(3):
            try:
                return _stop_locked(database, first_port, config_file)
            except MapRefused as exc:
                # The map changed while it was checked, for example it began to re-execute.
                if not exc.retryable or attempt == 2:
                    raise
                _settle(exc.port)


def _stop_locked(database, first_port, config_file):
    ports = _known_ports(_ports(first_port), database)
    served = Path(database).resolve()
    # Otherwise a map re-executing right now would be reported as not running.
    restarting, _ = _store_restarts(ports, served)
    for port in ports:
        health = _probe_health(port)
        if managed_health(health, served, config_file):
            return maps.stop(port, health).as_dict()
    if restarting:
        raise RuntimeError(RESTARTING % url(restarting[0]))
    result = {"status": "not_running", "url": url(first_port)}
    if maps.is_map(read_health(first_port)):
        result["note"] = "The map on this port serves another workspace; select that workspace to stop it"
    elif not available(first_port):
        result["note"] = "Another program uses this port; it was not touched"
    return result


def _valid_health_database(raw):
    return isinstance(raw, str) and bool(raw) and "\x00" not in raw and os.path.isabs(raw)


def _same_workspace_database(health_database, database, resolved_database, target_guards):
    if not _valid_health_database(health_database):
        return False
    if health_database in (str(database), str(resolved_database)):
        return True
    from .artifact_workspace import canonical_database, guard_paths

    candidate = Path(health_database)
    try:
        if canonical_database(candidate) == database:
            return True
        return bool(guard_paths(SimpleNamespace(database=candidate)) & target_guards)
    except (OSError, ValueError, ArtifactError, ConfigError):
        return False


def _wait_stopped_drain(pid, runtime_payload, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        args = maps.process_arguments(pid)
        if not args or maps.runner_launcher(args, runtime_payload) is None:
            return
        time.sleep(0.05)


def _pause_ports(database, resolved_database, first_port):
    """Where a map of this store may listen: the range, registered maps, and every port recorded beside it."""
    ports = _known_ports(_ports(first_port), resolved_database)
    # A map started under another spelling of the same store, such as a different letter case on
    # a case-insensitive Linux mount, recorded its port under that spelling. Each is verified below.
    for extra in [*_known_ports((), database), *map_access.recorded_ports(resolved_database)]:
        if extra not in ports:
            ports.append(extra)
    return ports


def _capture_secret(resolved_database, health):
    """The active edit key of a verified map, also when it was started under another spelling of the store."""
    candidates = [resolved_database]
    reported = health.get("database")
    if _valid_health_database(reported) and Path(reported) != resolved_database:
        candidates.append(Path(reported))
    for candidate in candidates:
        try:
            value = map_access.read_process_secret(candidate, health["pid"])
        except OSError:
            value = None
        if value:
            return value
    return None


def _restarting_ports(ports, database, resolved_database, target_guards=(), **options):
    candidates = [database]
    if resolved_database != database:
        candidates.append(resolved_database)
    registry = getattr(maps, "registry", None)
    root = os.environ.get(getattr(maps, "ROOT_ENV", None) or "RICHI_INSTALLATION_ROOT")
    entries = registry.directory(root) if registry is not None and root else None
    if entries is not None:
        seen = {str(item) for item in candidates}
        for port in ports:
            entry = registry.read_json(entries / ("%d.json" % port))
            recorded = entry.get("database") if isinstance(entry, dict) else None
            if (_valid_health_database(recorded) and recorded not in seen
                    and _same_workspace_database(recorded, database, resolved_database, target_guards)):
                seen.add(recorded)
                candidates.append(Path(recorded))
    restarting = []
    for candidate in candidates:
        extra, _ = _store_restarts(ports, candidate, **options)
        restarting = list(dict.fromkeys([*restarting, *extra]))
    return restarting


def _pause_matching_maps(database, resolved_database, target_guards, first_port, paused, *, can_read_secret):
    ports = _pause_ports(database, resolved_database, first_port)
    pre_restarting = _restarting_ports(ports, database, resolved_database, target_guards)
    paused_ports = {item[0] for item in paused}
    matches = []
    retry_ports = []
    # Phase 1: verify all candidate ports and check pausability before stopping any map.
    for port in ports:
        if port in paused_ports:
            continue
        health = _probe_health(port)
        if not maps.is_map(health) or not _valid_health_database(health.get("database")):
            continue
        verified, reason = maps.verify(port, health)
        if verified is None:
            if reason in maps.RETRYABLE:
                if reason is maps.Reason.PROCESS_EXITED:
                    again = read_health(port, timeout=0.2)
                    if maps.is_map(again) and again.get("pid") == health.get("pid"):
                        continue
                retry_ports.append(port)
            continue
        if not _same_workspace_database(health.get("database"), database, resolved_database, target_guards):
            continue
        if verified.terminal:
            raise ArtifactError(
                "busy",
                "The artifact workspace is busy: stop the foreground richi map serve on %s (PID %d) first"
                % (url(port), health["pid"]),
                complete=False,
            )
        if not _can_listen():
            raise ArtifactError(
                "busy",
                "The artifact workspace is busy: cannot restart the running map on %s without local port access"
                % url(port),
                complete=False,
            )
        matches.append((port, health))
    newly_restarting = [
        port for port in _restarting_ports(ports, database, resolved_database, target_guards, timeout=0)
        if port not in pre_restarting and port not in paused_ports
    ]
    if newly_restarting:
        # A map began to re-execute while Phase 1 looked at its port: scan again.
        raise MapRefused(maps.Reason.CHANGED, newly_restarting[0])
    if pre_restarting and not matches and not retry_ports and not paused_ports:
        raise ArtifactError("busy", RESTARTING % url(pre_restarting[0]), complete=False)
    # Phase 2: capture each map's active edit key and stop it cleanly.
    for port, health in matches:
        cfg_raw = health.get("config_file")
        cfg_path = Path(cfg_raw) if isinstance(cfg_raw, str) and cfg_raw else None
        ws_name = health.get("workspace") if isinstance(health.get("workspace"), str) else None
        store_args = health.get("store_arguments") if isinstance(health.get("store_arguments"), list) else []
        cfg_required = (ws_name not in (None, "default")) or (
            cfg_path is not None and ws_name is None and "--config" in store_args
        )
        paused_data_dir = health.get("data_dir") if isinstance(health.get("data_dir"), str) and health.get("data_dir") else None
        # The handoff is staged later under the store's canonical path, which the resumed map reads.
        saved_secret = _capture_secret(resolved_database, health) if can_read_secret else None
        stopped = maps.stop(port, health)
        paused.append((port, cfg_path, cfg_required, ws_name, paused_data_dir, saved_secret))
        paused_ports.add(port)
        if not stopped.exited and isinstance(health.get("runtime"), dict):
            _wait_stopped_drain(stopped.pid, health["runtime"])
    return retry_ports


def _resume_runtime(database, cfg_path, cfg_required, settings):
    fallback = current_runtime()
    if ACTIVE_RUNTIME not in os.environ or cfg_path is None or cfg_path == getattr(settings, "config_file", None):
        return fallback
    try:
        try:
            map_settings = resolve_settings(config_file=cfg_path, config_required=cfg_required, environ={})
        except TypeError:
            map_settings = resolve_settings(config_file=cfg_path, config_required=cfg_required)
        candidate = resolve_runtime(map_settings)
        if candidate != fallback:
            preflight(
                candidate, database,
                config_file=cfg_path if cfg_required or cfg_path.is_file() else None,
            )
        return candidate
    except (ConfigError, OSError, RuntimeError, TypeError):
        return fallback


def _resume_data_dir(database, paused_data_dir, settings):
    """The data directory of a resumed map: the store's registration, else what the paused map reported.

    A registered store must be served with its registered directory. This holds for named
    workspaces too, whose config may omit data_dir.
    """
    from .artifact_workspace import canonical_database, database_registration, registry

    try:
        _, record = database_registration(database, registry())
        if isinstance(record, dict) and record.get("data_dir"):
            return Path(record["data_dir"])
    except (ArtifactError, ConfigError, OSError, ValueError):
        pass
    if paused_data_dir:
        return Path(paused_data_dir)
    candidate_dir = getattr(settings, "data_dir", None)
    if candidate_dir is not None:
        try:
            if canonical_database(getattr(settings, "database", database)) == database:
                return Path(candidate_dir)
        except (ArtifactError, ConfigError, OSError, ValueError):
            pass
    return None


def _resume_port(port, first_port, database, exclude=()):
    """The paused map's port, else the next free one near it, then in the configured range.

    A port another map reserved while it re-executes is skipped, as richi map does.
    """
    candidates = list(dict.fromkeys([*_ports(port), *_ports(first_port)]))
    _, reserved = _store_restarts(candidates, database, timeout=0)
    blocked = set(reserved) | set(exclude)
    return next((candidate for candidate in candidates if candidate not in blocked and available(candidate)), None)


def _notice(message):
    try:
        print("Richi: " + message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _log_resume_line(runtime_dir, message):
    if runtime_dir is None:
        return
    try:
        with _open_append_log(runtime_dir / "map-server.log") as log:
            log.write((message + "\n").encode("utf-8", "replace"))
    except OSError:
        pass


def _map_command(database, config_file, workspace, config_required, data_dir=None):
    store = store_arguments(database, config_file, workspace, config_required)
    prefix = ["env", "RICHI_DATA_DIR=" + str(data_dir)] if "--db" in store and data_dir is not None else []
    return shlex.join([*prefix, "richi", *store, "map"])


def _resume_paused_maps(paused, database, first_port, settings, runtime_dir):
    """Restart the paused maps; returns notices for the user about maps that moved or did not start."""
    from .artifact_workspace import canonical_database

    try:
        database = canonical_database(database)
    except (ArtifactError, ConfigError, OSError, ValueError):
        pass
    if not database.is_file() or database_schema(database) in (None, 0, 1):
        notices = [
            "the map on %s was not restarted: the store is not ready; run %s"
            % (url(port), _map_command(database, cfg_path, ws_name, cfg_required,
                                       _resume_data_dir(database, paused_data_dir, settings)))
            for port, cfg_path, cfg_required, ws_name, paused_data_dir, _saved_secret in paused
        ]
        for message in notices:
            _log_resume_line(runtime_dir, "Auto-resume after exclusive operation: " + message)
        return notices
    entries = []
    for idx, (port, cfg_path, cfg_required, ws_name, paused_data_dir, saved_secret) in enumerate(paused):
        effective_cfg = cfg_path
        if effective_cfg is None:
            try:
                effective_cfg = choose_config(workspace=ws_name or "default")[0]
            except (ConfigError, OSError):
                effective_cfg = None
        target_data_dir = _resume_data_dir(database, paused_data_dir, settings)
        command_hint = _map_command(database, effective_cfg, ws_name, cfg_required, target_data_dir)
        entries.append({
            "idx": idx,
            "port": port,
            "effective_cfg": effective_cfg,
            "cfg_required": cfg_required,
            "ws_name": ws_name,
            "target_data_dir": target_data_dir,
            "command_hint": command_hint,
            "saved_secret": saved_secret,
            "target_port": None,
            "effective_secret": None,
        })
    if runtime_dir is None:
        return ["the map on %s was not restarted; run %s" % (url(item["port"]), item["command_hint"]) for item in entries]
    # Allocate ports to secret-bearing maps first so a drifting sibling never steals an active session's port.
    claimed_ports = set()
    notices_by_idx = {}
    for item in sorted(entries, key=lambda row: (row["saved_secret"] is None, row["idx"])):
        target_port = (
            _resume_port(item["port"], first_port, database, exclude=claimed_ports)
            if claimed_ports else _resume_port(item["port"], first_port, database)
        )
        if target_port is None:
            msg = "the map on %s was not restarted: no free local port; run %s" % (url(item["port"]), item["command_hint"])
            notices_by_idx[item["idx"]] = msg
            _log_resume_line(runtime_dir, "Auto-resume after exclusive operation: " + msg)
            continue
        claimed_ports.add(target_port)
        item["target_port"] = target_port
        item["effective_secret"] = item["saved_secret"] if target_port == item["port"] else None
    # Start non-editing maps first so the secret-bearing map resumes last and keeps the store's edit key.
    base_runtime = current_runtime()
    launchable = [item for item in entries if item["target_port"] is not None]
    for item in sorted(launchable, key=lambda row: (row["effective_secret"] is not None, row["idx"])):
        port, target_port, command_hint = item["port"], item["target_port"], item["command_hint"]
        try:
            chosen_runtime = _resume_runtime(database, item["effective_cfg"], item["cfg_required"], settings)
            _start(
                target_port, database, item["effective_cfg"], chosen_runtime, item["cfg_required"],
                item["ws_name"], runtime_dir,
                resumed_secret=item["effective_secret"],
                clean_env_overrides=True,
                data_dir=item["target_data_dir"],
                cross_runtime=chosen_runtime != base_runtime,
            )
        except (OSError, RuntimeError, ConfigError, TypeError, MapRefused) as exc:
            _log_resume_line(runtime_dir, "Auto-resume after exclusive operation failed: " + str(exc))
            notices_by_idx[item["idx"]] = (
                "the map on %s was not restarted; run %s. Details: %s"
                % (url(port), command_hint, runtime_dir / "map-server.log")
            )
            continue
        if target_port != port:
            msg = "the map moved from %s to %s; open it with %s" % (url(port), url(target_port), command_hint)
            notices_by_idx[item["idx"]] = msg
            _log_resume_line(runtime_dir, "Auto-resume after exclusive operation: " + msg)
    return [notices_by_idx[idx] for idx in sorted(notices_by_idx)]


@contextmanager
def pause_for_exclusive(settings):
    """Pause verified background maps of SETTINGS.database across an exclusive store operation."""
    if maps is None:
        yield False
        return
    from .artifact_workspace import canonical_database, guard_paths

    database = canonical_database(settings.database)
    resolved_database = database.resolve()
    resolved_parent = resolved_database.parent
    target_guards = guard_paths(settings)
    port_hint = getattr(settings, "port", None)
    first_port = port_hint if type(port_hint) is int and 1 <= port_hint <= 65535 else 8765
    paused = []
    failed = False
    caught = None
    with ExitStack() as stack:
        runtime_dir = None
        try:
            if resolved_parent.exists():
                runtime_dir = stack.enter_context(_launch_lock(resolved_database))
        except RuntimeError as exc:
            raise ArtifactError("busy", "The artifact workspace is busy", complete=False) from exc
        except OSError:
            yield False
            return
        try:
            for attempt in range(3):
                try:
                    retry_ports = _pause_matching_maps(
                        database, resolved_database, target_guards, first_port, paused,
                        can_read_secret=runtime_dir is not None,
                    )
                except MapRefused as exc:
                    if not exc.retryable or attempt == 2:
                        raise ArtifactError("busy", "The artifact workspace is busy", complete=False) from exc
                    _settle(exc.port)
                    continue
                # A map that was re-executing is checked again even when another one is already paused.
                if not retry_ports or attempt == 2:
                    break
                for port in retry_ports:
                    _settle(port)
            yield bool(paused)
        except BaseException as exc:
            failed = True
            caught = exc
            raise
        finally:
            if paused:
                notices = []
                try:
                    resolved_after = database.resolve()
                    if runtime_dir is None and resolved_after.parent.is_dir():
                        runtime_dir = stack.enter_context(_launch_lock(resolved_after))
                    notices = _resume_paused_maps(paused, database, first_port, settings, runtime_dir)
                except (OSError, RuntimeError, ConfigError, TypeError):
                    pass
                # A failed command reports its own error as JSON on stderr; notices go to details and the map log.
                if not failed:
                    for message in notices:
                        _notice(message)
                elif notices and caught is not None and isinstance(caught, (MemoryError, sqlite3.Error, OSError, ValueError)):
                    existing_details = getattr(caught, "details", None)
                    if isinstance(existing_details, dict):
                        existing_details.setdefault("map_notices", list(notices))
                    elif existing_details is None:
                        try:
                            caught.details = {"map_notices": list(notices)}
                        except (AttributeError, TypeError):
                            pass


def _main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("stop", "restart"))
    parser.add_argument("--db", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-open", action="store_true", help="Check startup without opening a browser")
    parser.add_argument("--open", action="store_true", help="Open the browser, as restart does by default")
    args = parser.parse_args(argv)
    # The only validation of these flags; richi map serve rejects --no-open itself.
    if args.action == "stop" and (args.open or args.no_open):
        parser.error("--open and --no-open do not apply to richi map stop")
    if args.open and args.no_open:
        parser.error("Use either --open or --no-open")
    if args.open and args.action != "restart":
        parser.error("--open is only supported by richi map serve and richi map restart; richi map opens by default")
    try:
        settings = resolve_settings(db=args.db, config_file=args.config, port=args.port)
    except ConfigError as exc:
        parser.error(str(exc))
    from .artifact_workspace import canonical_database
    database, args.port = canonical_database(settings.database), settings.port
    if not database.is_file():
        parser.error("База не найдена: " + str(database))
    if not 1 <= args.port <= 65535:
        parser.error("Port must be 1–65535")
    try:
        if args.action == "stop":
            print(json.dumps(stop(database, args.port, settings.config_file), ensure_ascii=False))
            return 0
        result = launch(database, args.port, settings.config_file, current_runtime(),
                        config_required=args.config is not None or "RICHI_CONFIG" in os.environ,
                        workspace=settings.workspace, restart=args.action == "restart")
        if not args.no_open:
            # The page opened here may also change standing rules (map_access).
            problems = []
            result["browser_opened"] = map_access.open_browser(result["url"], database, problems=problems)
            if problems:
                result["editing_problem"] = problems[0]
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except MapRefused as exc:
        print(json.dumps(exc.as_dict(), ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


def main(argv=None):
    try:
        return _main(argv) or 0
    except (MemoryError, OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
