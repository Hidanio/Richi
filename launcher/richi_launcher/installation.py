"""Atomic release activation and leased garbage collection for dedicated venvs.

No operation in this module resolves a workspace configuration or opens a
database. Only the current and previous runtime are retained, except retired
generations still leased by running processes.
"""
from contextlib import contextmanager, nullcontext
import ast
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import richi_bootstrap as bootstrap
from .config import ConfigError
from .installation_files import (InstallationBusy as _InstallationBusy, generation_owner as _owner,
                                 verify_owner as _verify_owner)


def _context():
    return bootstrap.context()


def _version(site):
    tree = ast.parse((Path(site) / "richi" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str) and value:
                return value
    raise ConfigError("Installed Richi must declare its version")


def _validate_layout(ctx):
    prefix, site = Path(ctx["prefix"]), Path(ctx["site"])
    cfg = prefix / "pyvenv.cfg"
    if not cfg.is_file() or not (prefix / "bin" / "python").is_file():
        raise ConfigError("Managed updates require a dedicated virtual environment")
    values = dict(line.split("=", 1) for line in cfg.read_text(encoding="utf-8").splitlines() if "=" in line)
    values = {key.strip().lower(): value.strip().lower() for key, value in values.items()}
    if values.get("include-system-site-packages") != "false":
        raise ConfigError("Managed updates refuse virtual environments that expose system packages")
    if not (site / "richi" / "memory.py").is_file() or not (site / "richi_launcher" / "cli.py").is_file():
        raise ConfigError("Managed updates require a non-editable, fixed Richi installation")
    for name in ("richi", "richi_launcher"):
        package = site / name
        if package.is_symlink() or any(path.is_symlink() for path in package.rglob("*")):
            raise ConfigError("Managed updates refuse linked Richi package files")
    distributions = list(importlib.metadata.distributions(path=[str(site)]))
    names = {dist.metadata.get("Name", "").lower().replace("_", "-") for dist in distributions}
    if "richi" not in names or names - {"richi", "pip", "setuptools", "wheel"}:
        raise ConfigError("Managed updates require an environment dedicated to Richi (only Richi, pip, setuptools and wheel are allowed)")
    for dist in distributions:
        if dist.metadata.get("Name", "").lower() == "richi":
            raw = dist.read_text("direct_url.json")
            if raw:
                direct = json.loads(raw)
                if not isinstance(direct, dict) or not isinstance(direct.get("dir_info", {}), dict):
                    raise ConfigError("Invalid installed Richi direct_url metadata")
                if direct.get("dir_info", {}).get("editable"):
                    raise ConfigError("Managed updates refuse editable Richi installations")


def _seed_state(ctx):
    if ctx["prefix"] != ctx["original_prefix"]:
        raise ConfigError("Managed release is missing its installation state")
    seed = {"kind": "seed", "prefix": ctx["original_prefix"],
            "site": ctx["site"], "version": _version(ctx["site"])}
    seed["database_schemas"] = bootstrap.generation_schemas(seed)
    state = {"format_version": 1, "updater_protocol": 1,
            "original_prefix": ctx["original_prefix"], "seed_bootstrap": ctx["bootstrap"],
            "current": "seed", "previous": None,
            "generations": {"seed": seed}}
    from . import installation_files
    prefix = Path(ctx["original_prefix"])
    base = (prefix / "bin/python").resolve()
    private = base.is_relative_to(Path(ctx["root"]) / "runtimes")
    if private or (prefix / installation_files.MARKER).exists():
        owner = installation_files.installer_owner(prefix)
        if "managed_python" in owner and (not private or owner["managed_python"] != str(base)):
            raise ConfigError("The original launcher no longer points to its managed Python")
        if private:
            state["managed_python"] = str(base)
            if owner["phase"] == "configured":
                checksum = owner.get("wheel_sha256")
                if (owner.get("version") != seed["version"] or not isinstance(checksum, str)
                        or not re.fullmatch("[0-9a-f]{64}", checksum)):
                    raise ConfigError("Invalid private Python installer metadata")
                seed["wheel_sha256"] = checksum
    return state


def _state(ctx):
    return bootstrap.read_state(ctx) if (Path(ctx["root"]) / "state.json").exists() else _seed_state(ctx)


def _atomic_write(path, content, *, staging=None):
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(staging or path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        from .installation_files import sync_directory
        sync_directory(path.parent)
        if staging and staging != path.parent:
            sync_directory(staging)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _atomic_json(path, value):
    _atomic_write(path, json.dumps(value, sort_keys=True, indent=2) + "\n")


@contextmanager
def _locked(ctx, state=False, blocking=True):
    import fcntl
    root = Path(ctx["root"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink():
        raise ConfigError("Managed installation directory cannot be a symlink")
    # Downloads and pip serialize through update.lock. Bootstrap only reads
    # state.lock, which is held briefly for pointer changes and collection.
    descriptor = os.open(str(root / ("state.lock" if state else "update.lock")), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise _InstallationBusy() from exc
        yield
    finally:
        os.close(descriptor)


def _summary(ctx, state):
    records = state["generations"]
    current, previous = state["current"], state["previous"]
    rollback = dict(records[previous], generation=previous) if previous is not None else None
    if rollback and state.get("managed_python"):
        try:
            bootstrap.require_interpreter(rollback, state["managed_python"])
        except bootstrap.InstallationError as exc:
            # A damaged rollback must not block installing a new, healthy pair.
            rollback["python_error"] = str(exc)
    return {"supported": True, "managed": (Path(ctx["root"]) / "state.json").is_file(),
            "root": ctx["root"], "original_prefix": ctx["original_prefix"],
            "updater_protocol": bootstrap.BOOTSTRAP_PROTOCOL,
            "current": dict(records[current], generation=current),
            "previous": rollback,
            "retired": [dict(record, generation=key) for key, record in records.items() if key not in {current, previous}],
            "managed_python": state.get("managed_python"),
            "running_generation": os.environ.get(bootstrap.GENERATION_ENV)}


def current_record():
    """Context and current generation from metadata only, for per-command callers.

    Unlike status(), this skips layout validation (a walk of every package file).
    """
    ctx = _context()
    state = _state(ctx)
    return ctx, dict(state["generations"][state["current"]], generation=state["current"])


def status():
    """Inspect installation metadata; never create directories, lock files or DBs."""
    try:
        ctx = _context()
        _validate_layout(ctx)
        state = _state(ctx)
        if state.get("managed_python"):
            from . import managed_runtime
            # A pending activation may have replaced the seed links first.
            # Recovery needs a readable status until the journal is resolved.
            if not files_pending(ctx):
                managed_runtime.current(ctx, state)
        return _summary(ctx, state)
    except (ConfigError, bootstrap.InstallationError, OSError, ValueError, RuntimeError, SyntaxError) as exc:
        return {"supported": False, "managed": False, "reason": str(exc),
                "updater_protocol": bootstrap.BOOTSTRAP_PROTOCOL}


# Exactly what updaters up to 1.0.1 accept in a manifest. Never change these
# under protocol 1 (docs/RELEASING.md); a release's real support is its
# self-reported SUPPORTED_VERSIONS. scripts/release_manifest.py uses them too.
PROTOCOL1_DATABASE_SCHEMAS = [1, 2]
PROTOCOL1_MAP_SCHEMA = 2
PROTOCOL_DOCS = "https://github.com/Hidanio/Richi/blob/main/docs/UPDATES.md#updater-protocols"


def _compatible(manifest):
    if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
        raise ConfigError("Unsupported release manifest format")
    if manifest.get("updater_protocol") != bootstrap.BOOTSTRAP_PROTOCOL:
        raise ConfigError("Release needs updater protocol {}; this installation cannot install it in place and "
                          "nothing was changed. See {}".format(manifest.get("updater_protocol"), PROTOCOL_DOCS))
    minimum = manifest.get("python_min")
    if (not isinstance(minimum, list) or len(minimum) != 2
            or any(type(part) is not int for part in minimum) or tuple(minimum) > sys.version_info[:2]):
        raise ConfigError("Release is incompatible with this Python interpreter")
    # Protocol-1 manifests are frozen at the fields 1.0.1 accepts, so every
    # installed version can update in place. The schemas a release supports come
    # from its self-check, and dropping one is refused on update and rollback.
    # Map wire schema 2 is part of protocol 1: changing it needs a new protocol.
    if (manifest.get("database_schemas") != PROTOCOL1_DATABASE_SCHEMAS
            or manifest.get("map_schema") != PROTOCOL1_MAP_SCHEMA):
        raise ConfigError("Release schema compatibility does not match updater protocol 1; no database was changed")


def _contiguous_schemas(schemas):
    return (isinstance(schemas, list) and 2 <= len(schemas) <= bootstrap.MAX_GENERATION_SCHEMAS
            and all(type(item) is int for item in schemas) and schemas == list(range(1, len(schemas) + 1)))


def assess_release(manifest, current):
    """Classify a fetched release before suggesting or applying an update."""
    from .releases import version_tuple
    try:
        _compatible(manifest)
        candidate = version_tuple(manifest.get("version"))
        installed = version_tuple(current["version"]) if current.get("version") is not None else None
    except (ConfigError, bootstrap.InstallationError) as exc:
        return {"status": "incompatible_release", "can_apply": False, "message": str(exc)}
    if installed is not None and candidate < installed:
        return {"status": "older_release", "can_apply": False,
                "message": "Updates cannot downgrade; use richi update rollback for the previous release"}
    if candidate == installed:
        checksum = current.get("wheel_sha256")
        if checksum is None:
            return {"status": "release_available", "can_apply": True,
                    "message": "This installation has no verified wheel identity for this release"}
        if checksum == manifest["wheel"]["sha256"]:
            return {"status": "up_to_date", "can_apply": False, "message": "up to date"}
        return {"status": "release_changed", "can_apply": False,
                "message": "The published wheel differs from the verified installed release of the same version; publish a new version instead"}
    return {"status": "update_available", "can_apply": True, "message": "update available"}


_CHECK = r'''
import json, pathlib, sysconfig
import richi, richi_bootstrap
from richi import graph, memory, serve
from richi_launcher import cli
print(json.dumps({"version": richi.__version__, "updater_protocol": richi_bootstrap.BOOTSTRAP_PROTOCOL,
                  "database_schemas": sorted(getattr(memory, "SUPPORTED_VERSIONS", {1, memory.VERSION})),
                  "map_schema": getattr(graph, "MAP_SCHEMA_VERSION", memory.VERSION), "site": str(pathlib.Path(sysconfig.get_paths()["purelib"]).resolve())}))
'''


def _run(command, label):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=180, pass_fds=bootstrap.lease_fds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(label + " failed: " + str(exc)) from exc
    if result.returncode:
        raise ConfigError(label + " failed: " + (result.stderr or result.stdout)[-3000:].strip())
    return result.stdout


def _compile(python, site):
    # Byte-compile once while staging. Runs use -I -B: -B still reads these
    # files but never writes, so no process changes a staged release, and -I
    # (here too) keeps them beside their sources even where an interpreter
    # redirects bytecode by default (Apple's Python 3.9). Checked hashes bind
    # each file to its verified source bytes, not to file times: a changed
    # source is compiled in memory instead of loading stale code. The bundled
    # skill is data that agent setup links and hashes, so it stays as
    # published. Warnings are ignored, as pip does; errors refuse the release.
    skill = re.escape(str(site / "richi_launcher" / "agent_skill") + "/")
    _run([python, "-I", "-B", "-W", "ignore", "-m", "compileall", "-q", "-f",
          "--invalidation-mode", "checked-hash", "-x", "^" + skill,
          str(site / "richi"), str(site / "richi_launcher"), str(site / "richi_bootstrap.py")],
         "Release compilation")


def _stage(ctx, generation, wheel, manifest, *, interpreter=None):
    prefix = Path(ctx["root"]) / "versions" / generation
    prefix.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if prefix.parent.resolve() != prefix.parent:
        raise ConfigError("Managed versions directory cannot contain symlinks")
    prefix.mkdir(mode=0o700)
    _atomic_json(prefix / bootstrap.OWNER_FILE, _owner(ctx, generation))
    # Virtual environments embed absolute paths and must be built at their
    # final, unique location. Only the state pointer is renamed at activation.
    # Python 3.9 can report the current venv's bin/python as _base_executable.
    # EnvBuilder called in-process would link to that collectible generation.
    # Always create from the permanent seed interpreter's resolved base instead.
    stable_python = interpreter or (Path(ctx["original_prefix"]) / "bin" / "python").resolve(strict=True)
    if stable_python.is_relative_to(Path(ctx["root"]) / "versions"):
        raise ConfigError("Original Python interpreter cannot belong to a collectible Richi release")
    _run([str(stable_python), "-I", "-B", "-m", "venv", "--symlinks", str(prefix)], "Release environment creation")
    python = str(prefix / "bin" / "python")
    # Without pip's compilation: _compile writes hash-checked bytecode and fails on errors.
    _run([python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input",
          "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", str(wheel)], "Release installation")
    try:
        report = json.loads(_run([python, "-I", "-B", "-c", _CHECK], "Release self-check"))
    except ValueError as exc:
        raise ConfigError("Release self-check returned invalid metadata") from exc
    for key in ("version", "updater_protocol", "map_schema"):
        if report.get(key) != manifest.get(key):
            raise ConfigError("Release self-check disagrees with manifest: " + key)
    if not _contiguous_schemas(report.get("database_schemas")):
        raise ConfigError("Release self-check reports invalid database schema support")
    site = Path(report["site"])
    if interpreter and Path(python).resolve(strict=True) != interpreter:
        raise ConfigError("Staged environment uses a different Python")
    if site.resolve() != site or not site.is_relative_to(prefix):
        raise ConfigError("Release self-check returned a package directory outside its environment")
    _compile(python, site)
    return {"kind": "release", "prefix": str(prefix), "site": str(site), "version": manifest["version"],
            "wheel_sha256": manifest["wheel"]["sha256"], "installed_at": int(time.time()),
            "database_schemas": list(report["database_schemas"])}


def _remove_seed(ctx, state, record):
    prefix = Path(record["prefix"])
    _verify_owner(ctx, "seed", prefix)
    site = Path(record["site"])
    anchor = Path(state["seed_bootstrap"])
    if anchor.parent != site or site.resolve() != site or not site.is_relative_to(prefix):
        raise ConfigError("Refusing to prune seed code with inconsistent ownership")
    from . import seed_switch
    # The installer marker is optional for pip seeds and may have gone
    # missing. Only the installed wheel's RECORD can authorize pruning.
    seed_switch.check_packages(site, record["version"])
    # Keep `python -m richi` usable even if pruning is interrupted. Install its
    # permanent trampoline before removing any runtime code and never remove
    # that file or its package directory during collection.
    for name in ("richi", "richi_launcher"):
        package = site / name
        if package.is_symlink():
            raise ConfigError("Refusing to prune linked seed code")
    if seed_switch.needs_hook_launcher(site):
        _atomic_write(site / "richi_launcher.py", seed_switch.HOOK_LAUNCHER.decode(), staging=prefix)
    package = site / "richi"
    package.mkdir(exist_ok=True)
    # A kill before rename must not leave an unrecorded file inside the package.
    _atomic_write(package / "__main__.py", "from richi_bootstrap import main\nraise SystemExit(main())\n",
                  staging=prefix)
    for path in package.iterdir():
        if path.name == "__main__.py":
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    launcher = site / "richi_launcher"
    if launcher.exists():
        shutil.rmtree(launcher)


def _collect(ctx, state):
    import fcntl
    root = Path(ctx["root"])
    removed, deferred, failures = [], [], []
    active = {state["current"], state["previous"]}
    records = state["generations"]
    # Interrupted staging can leave an owned candidate outside the state. Never
    # touch unknown directories, even if their names resemble release versions.
    versions = root / "versions"
    if versions.is_dir():
        for prefix in versions.iterdir():
            if prefix.name in records or not prefix.is_dir() or prefix.is_symlink():
                continue
            try:
                _verify_owner(ctx, prefix.name, prefix)
            except (ConfigError, bootstrap.InstallationError, OSError):
                continue
            records[prefix.name] = {"kind": "release", "prefix": str(prefix), "site": str(prefix), "version": "interrupted"}
    for generation, record in list(records.items()):
        if generation in active:
            continue
        lease = Path(state["seed_bootstrap"]) if generation == "seed" else root / "leases" / (generation + ".lock")
        descriptor = None
        try:
            if generation != "seed" and not Path(record["prefix"]).exists():
                # A prior collection may have removed the tree just before a
                # failed metadata save. Removing its record is safe to retry.
                del records[generation]
                removed.append(generation)
                continue
            _verify_owner(ctx, generation, Path(record["prefix"]))
            if generation != "seed":
                lease.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(str(lease), os.O_RDONLY if generation == "seed" else os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                deferred.append(generation)
                continue
            if generation == "seed":
                _remove_seed(ctx, state, record)
            else:
                shutil.rmtree(record["prefix"])
            del records[generation]
            removed.append(generation)
        except (ConfigError, bootstrap.InstallationError, OSError) as exc:
            failures.append({"generation": generation, "error": str(exc)})
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return {"removed": removed, "deferred": deferred, "failures": failures}


def _activate(ctx, state, action, *, switch=None):
    from . import agent_setup, setup_files
    with _locked(ctx, state=True):
        setup_files.recover(ctx)
        # The seed lease protects running legacy processes. Release it before
        # collection takes the same lease to prune the retired seed.
        leases = (_register_leases(ctx, [state["current"], state["previous"]])
                  if switch is not None else nullcontext())
        with switch if switch is not None else nullcontext([]) as changes, leases:
            operations = agent_setup.activation_operations(ctx, state)
            changes.extend(operations)
            transaction = setup_files.begin(ctx, changes, generation=state["current"]) if changes else None
            try:
                _atomic_json(Path(ctx["root"]) / "state.json", state)
            except BaseException:
                if transaction is not None:
                    setup_files.recover(ctx)
                raise
            if transaction is not None:
                setup_files.finish(ctx, transaction)
        collection = _collect(ctx, state)
        _atomic_json(Path(ctx["root"]) / "state.json", state)
        result = dict(_summary(ctx, state), status=action, cleanup=collection)
        if operations:
            result["agent_skills"] = agent_setup.activated_links(ctx)
        return result


def _candidate_referenced(ctx, generation):
    """A directory fsync can fail after replace has already activated a release."""
    path = Path(ctx["root"]) / "state.json"
    # An unresolved file transaction may still reference this generation's
    # skill. Keep it available until recovery can reconcile concurrent edits.
    if (Path(ctx["root"]) / "setup-pending.json").exists():
        return True
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return generation in state["generations"]
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, KeyError):
        # If metadata cannot be inspected, retaining an orphan is safer than
        # deleting a possibly live runtime. Explicit cleanup can retry later.
        return True


def _prepare(ctx, release, candidates, interpreter):
    from . import releases
    manifest = release["manifest"]
    _compatible(manifest)
    generation = "v" + manifest["version"] + "-" + uuid.uuid4().hex[:12]
    if not bootstrap._generation_id(generation):
        raise ConfigError("Invalid release version")
    candidates.append(generation)
    with tempfile.TemporaryDirectory(prefix="download-", dir=ctx["root"]) as temporary:
        wheel = releases.download_wheel(release, Path(temporary))
        releases.verify_wheel(wheel, manifest)
        options = {"interpreter": interpreter} if interpreter else {}
        record = _stage(ctx, generation, wheel, manifest, **options)
        if interpreter:
            from .installation_files import sync_environment
            bootstrap.require_interpreter(record, str(interpreter))
            try:
                sync_environment(Path(record["prefix"]))
            except OSError as exc:
                from .managed_runtime import ProvisioningIOError
                raise ProvisioningIOError("Cannot sync staged Python environment: " + str(exc)) from exc
    return generation, record


def _discard(ctx, candidates):
    for generation in candidates:
        candidate = Path(ctx["root"]) / "versions" / generation
        if candidate.exists() and not _candidate_referenced(ctx, generation):
            try:
                _verify_owner(ctx, generation, candidate)
                shutil.rmtree(candidate)
            except (ConfigError, bootstrap.InstallationError, OSError):
                pass


@contextmanager
def _register_leases(ctx, candidates):
    """Keep the original descriptors through publication to identify failed attempts."""
    leases = Path(ctx["root"]) / "leases"
    leases.mkdir(parents=True, exist_ok=True, mode=0o700)
    if leases.resolve() != leases:
        raise ConfigError("Managed leases directory cannot contain symlinks")
    from .installation_files import sync_directory
    created = {}
    try:
        for generation in candidates:
            path = leases / (generation + ".lock")
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            created[path] = fd
        sync_directory(leases)
        sync_directory(leases.parent)
        yield
    except BaseException:
        # A failed directory sync may follow a successful pointer replacement.
        # Keep published and uncertain leases, even on an exception.
        for path, fd in created.items():
            try:
                if _candidate_referenced(ctx, path.stem):
                    continue
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = path.lstat()
                if not info.st_size and os.path.samestat(info, os.fstat(fd)):
                    path.unlink()
            except OSError:
                pass
        raise
    finally:
        for fd in created.values():
            os.close(fd)


def apply_release(release, *, expected_generation=None, blocking=True,
                  before_apply=None, before_stage=None, activation_guard=None, require_auto=False):
    """Stage a wheel; optional background guards also protect the pointer commit.

    Lock order is update.lock, caller's activation guard, then state.lock.
    A guard can refuse, allow or return a callback to persist the prepared
    generation. It stays entered through activation.
    """
    candidates = []
    committed = False
    try:
        from . import managed_runtime, runtime_transition
        manifest = release["manifest"]
        _compatible(manifest)
        ctx = _context()
        _validate_layout(ctx)
        with _locked(ctx, blocking=blocking):
            if require_auto:
                # A transaction may have appeared since the scheduler's check.
                # Only its policy-locked recovery path may replay it.
                if files_pending(ctx):
                    raise _InstallationBusy()
            else:
                recover_files(ctx)
            state = _state(ctx)
            if expected_generation is not None and state["current"] != expected_generation:
                return dict(_summary(ctx, state), status="superseded")
            if before_apply is not None and not before_apply():
                return dict(_summary(ctx, state), status="cancelled")
            current = state["generations"][state["current"]]
            assessment = assess_release(manifest, current)
            same = assessment["status"] == "up_to_date"
            if not same and not assessment["can_apply"]:
                raise ConfigError(assessment["message"])
            installed_python = managed_runtime.current(ctx, state)
            migrate = runtime_transition.needed(ctx, state, same)
            if same and not migrate:
                if installed_python and state["previous"]:
                    bootstrap.require_interpreter(state["generations"][state["previous"]], str(installed_python))
                with _locked(ctx, state=True):
                    collection = _collect(ctx, state)
                    if (Path(ctx["root"]) / "state.json").exists():
                        _atomic_json(Path(ctx["root"]) / "state.json", state)
                    return dict(_summary(ctx, state), status="already_current", cleanup=collection)
            original_marker = Path(ctx["original_prefix"]) / bootstrap.OWNER_FILE
            if original_marker.exists():
                _verify_owner(ctx, "seed", Path(ctx["original_prefix"]))
            else:
                _atomic_json(original_marker, _owner(ctx, "seed"))
            interpreter = installed_python
            if migrate or (installed_python and installed_python == managed_runtime.expected(ctx)):
                # Revalidate venv, ensurepip and the rest of the known base before reuse.
                interpreter = runtime_transition.provision(ctx)
            if before_stage is not None and not before_stage():
                return dict(_summary(ctx, state), status="cancelled")
            generation, record = _prepare(ctx, release, candidates, interpreter)
            bootstrap.require_schema_compatible(current, record)
            previous = state["current"]
            switch = None
            if migrate:
                # A runtime-only update must preserve the existing rollback
                # target. A new application release retains today's current one.
                old = state["generations"][state["previous"]] if same else current
                if before_apply is not None and not before_apply():
                    return dict(_summary(ctx, state), status="cancelled")
                fallback = runtime_transition.rollback_release(ctx, old)
                if before_apply is not None and not before_apply():
                    return dict(_summary(ctx, state), status="cancelled")
                previous, backup = _prepare(ctx, fallback, candidates, interpreter)
                if bootstrap.generation_schemas(old) != backup["database_schemas"]:
                    raise ConfigError("Rollback release schema support changed during Python migration")
            if require_auto:
                _run([str(Path(record["prefix"]) / "bin" / "python"), "-I", "-B", "-c",
                      "from richi_launcher import auto_update, update; "
                      "assert getattr(auto_update, 'AUTO_POLICY_VERSION', None) == 2; "
                      "assert all(callable(getattr(auto_update, name, None)) for name in "
                      "('run', 'status', 'enable', 'disable')); "
                      "update.command(['auto', 'run', '--help'])"], "Automatic release self-check")
            guard = activation_guard() if activation_guard is not None else nullcontext(True)
            with guard as allowed:
                if not allowed:
                    return dict(_summary(ctx, state), status="cancelled")
                if migrate:
                    before = state
                    state = dict(before, generations=dict(before["generations"]), managed_python=str(interpreter))
                    switch = runtime_transition.switch(ctx, before, state, interpreter, record)
                    state["generations"][previous] = backup
                state["generations"][generation] = record
                state["previous"], state["current"] = previous, generation
                if callable(allowed):
                    allowed(generation)
                options = {"switch": switch} if switch else {}
                # Switching registers both leases inside the exclusive seed lock.
                with nullcontext() if migrate else _register_leases(ctx, candidates):
                    result = _activate(ctx, state, "updated", **options)
                committed = True
                return result
    except _InstallationBusy as exc:
        return {"status": "busy", "message": str(exc) or "Another installation update is in progress"}
    except (ConfigError, bootstrap.InstallationError, OSError, ValueError, TypeError, KeyError, SyntaxError,
            RuntimeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("Cannot update Richi: " + str(exc)) from exc
    finally:
        if not committed and candidates:
            _discard(ctx, candidates)


def rollback():
    """Swap current and previous; retain running generations until unleased."""
    try:
        ctx = _context()
        _validate_layout(ctx)
        with _locked(ctx):
            recover_files(ctx)
            state = _state(ctx)
            if state["previous"] is None:
                raise ConfigError("No previous Richi release is available for rollback")
            previous = state["generations"][state["previous"]]
            _verify_owner(ctx, state["previous"], Path(previous["prefix"]))
            if state.get("managed_python"):
                bootstrap.require_interpreter(previous, state["managed_python"])
            if not (Path(previous["site"]) / "richi" / "memory.py").is_file():
                raise ConfigError("Previous Richi release is missing; rollback was not applied")
            bootstrap.require_schema_compatible(state["generations"][state["current"]], previous)
            from . import auto_update
            restore_pause = auto_update.pause_for_rollback(ctx, state["previous"])
            state["current"], state["previous"] = state["previous"], state["current"]
            try:
                return _activate(ctx, state, "rolled_back")
            except BaseException:
                restore_pause()
                raise
    except (bootstrap.InstallationError, OSError, ValueError, SyntaxError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("Cannot roll back Richi: " + str(exc)) from exc


def files_pending(ctx):
    from . import setup_files
    return (Path(ctx["root"]) / setup_files.JOURNAL).exists()


def recover_files(ctx):
    """Reconcile a prepared activation under the caller's update lock."""
    from . import setup_files
    with _locked(ctx, state=True):
        setup_files.recover(ctx)


def cleanup():
    """Retry removal of retired releases, without selecting or migrating a DB."""
    try:
        ctx = _context()
        _validate_layout(ctx)
        with _locked(ctx):
            from . import managed_runtime
            state = _state(ctx)
            managed_runtime.cleanup_staging(ctx)
            with _locked(ctx, state=True):
                from . import setup_files
                setup_files.recover(ctx)
                collection = _collect(ctx, state)
                if (Path(ctx["root"]) / "state.json").exists():
                    _atomic_json(Path(ctx["root"]) / "state.json", state)
                retired = managed_runtime.cleanup_retired(ctx, state)
                if retired:
                    collection["removed_runtimes"] = retired
                return dict(_summary(ctx, state), status="cleaned", cleanup=collection)
    except (bootstrap.InstallationError, OSError, ValueError, SyntaxError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("Cannot clean up Richi releases: " + str(exc)) from exc
