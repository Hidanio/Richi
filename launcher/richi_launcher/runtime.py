"""Choose installed code or an explicit checkout before importing Richi."""
from dataclasses import dataclass
import ast
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .config import ConfigError

LAUNCHER_ROOT = Path(__file__).resolve().parent.parent
ACTIVE_RUNTIME = "RICHI_ACTIVE_RUNTIME"


@dataclass(frozen=True)
class Runtime:
    mode: str
    package: Path
    version: str
    identity: str
    source: object = None

    def as_dict(self):
        return {"mode": self.mode, "package": str(self.package), "version": self.version,
                "identity": self.identity, "source": str(self.source) if self.source else None}


def _version(package):
    try:
        tree = ast.parse((package / "__init__.py").read_bytes())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets):
                version = ast.literal_eval(node.value)
                if isinstance(version, str) and version:
                    return version
    except (OSError, RuntimeError, SyntaxError, ValueError, UnicodeError) as exc:
        raise ConfigError("Cannot read Richi version at " + str(package) + ": " + str(exc)) from exc
    raise ConfigError("Richi source must declare a literal __version__: " + str(package))


def describe_runtime(package, mode="release", source=None):
    try:
        package = Path(package).resolve()
        source = Path(source).resolve() if source is not None else None
    except (OSError, RuntimeError) as exc:
        raise ConfigError("Cannot inspect Richi runtime path: " + str(exc)) from exc
    version = _version(package)
    digest = hashlib.sha256()
    digest.update(json.dumps([mode, str(package), version], ensure_ascii=True).encode())
    if mode == "release":
        # Distinguish builds even if a local wheel reuses a version number.
        try:
            for path in sorted(package.rglob("*")):
                if path.is_file() and path.suffix in {".py", ".sql", ".html", ".json", ".js", ".css"}:
                    digest.update(str(path.relative_to(package)).encode())
                    digest.update(b"\0")
                    digest.update(path.read_bytes())
        except (OSError, RuntimeError) as exc:
            raise ConfigError("Cannot inspect installed Richi: " + str(exc)) from exc
    return Runtime(mode, package, version, digest.hexdigest(), source)


def _installed_package():
    package = LAUNCHER_ROOT / "richi"
    try:
        available = (package / "memory.py").is_file()
    except (OSError, RuntimeError) as exc:
        raise ConfigError("Cannot inspect installed Richi: " + str(exc)) from exc
    if not available:
        raise ConfigError("A fixed Richi installation is required. Install the package without pip -e, then configure development.source.")
    return package


def installed_runtime():
    return describe_runtime(_installed_package())


def development_package(source):
    """Return a checkout's runtime package; checks files only, never imports.

    Managed agent skills follow a checkout only when it passes this same check.
    """
    source = Path(source)
    package = source / "src" / "richi"
    required = (source / "pyproject.toml", package / "__init__.py", package / "memory.py", package / "serve.py")
    try:
        available = all(path.is_file() for path in required)
    except (OSError, RuntimeError) as exc:
        raise ConfigError("Cannot inspect development.source " + str(source) + ": " + str(exc)) from exc
    if not available:
        raise ConfigError("development.source must be a Richi checkout containing pyproject.toml and src/richi: " + str(source))
    return package


def resolve_runtime(settings):
    if not settings.dev:
        return installed_runtime()
    source = settings.development_source
    if source is None:
        raise ConfigError("dev is true but development.source is not configured; use richi config set development.source PATH or richi config set dev false")
    return describe_runtime(development_package(source), "dev", source)


def current_runtime():
    raw = os.environ.get(ACTIVE_RUNTIME)
    if raw:
        try:
            data = json.loads(raw)
            if data["mode"] not in {"dev", "release"}:
                raise ValueError("unknown mode")
            return Runtime(data["mode"], Path(data["package"]), data["version"], data["identity"],
                           Path(data["source"]) if data.get("source") else None)
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError("Invalid active Richi runtime") from exc
    # Direct library use (including tests) describes the package actually loaded.
    loaded = sys.modules.get("richi")
    if loaded is not None and getattr(loaded, "__file__", None):
        try:
            package = Path(loaded.__file__).resolve().parent
        except (OSError, RuntimeError) as exc:
            raise ConfigError("Cannot inspect loaded Richi: " + str(exc)) from exc
        return describe_runtime(package)
    return installed_runtime()


_RUNNER = r'''
import json, os, pathlib, sys
launcher, payload, action = sys.argv[1:4]
arguments = sys.argv[4:]
runtime = json.loads(payload)
sys.path[:0] = [str(pathlib.Path(runtime["package"]).parent), launcher]
os.environ["RICHI_ACTIVE_RUNTIME"] = payload
try:
    if action == "git_worker":
        from richi.serve import _git_worker
        _git_worker()
        result = 0
    elif action == "status_worker":
        from richi.status import inspect
        print(json.dumps(inspect(**json.loads(arguments[0])), ensure_ascii=False))
        result = 0
    elif action == "preflight":
        from contextlib import closing, nullcontext
        from richi import memory, serve
        guard = memory.database_guard(arguments[0]) if hasattr(memory, "database_guard") else nullcontext()
        # Older runtimes either have no operation guard or yield no path from it.
        connect = getattr(memory, "connect_workspace", memory.connect)
        with guard as path, closing(connect(pathlib.Path(path or arguments[0]), readonly=True)) as connection:
            memory.backend(connection)
            if connection.execute("PRAGMA user_version").fetchone()[0] < 2:
                raise ValueError("The map requires schema 2 or later; no migration was attempted")
        result = 0
    elif action == "serve":
        from richi.serve import main
        result = main(arguments)
    elif action == "mcp":
        from richi.mcp_server import run_cli
        result = run_cli(arguments)
    else:
        from richi.memory import main
        result = main(arguments)
except Exception as exc:
    error = {"error": "Cannot run selected Richi runtime: " + str(exc),
             "mode": runtime["mode"], "source": runtime["source"]}
    if runtime["mode"] == "dev":
        error["recovery"] = "richi config set dev false"
    print(json.dumps(error), file=sys.stderr)
    sys.exit(1)
sys.exit(result or 0)
'''


def runtime_command(runtime, argv, action="cli"):
    if action not in {"cli", "serve", "mcp", "git_worker", "preflight", "status_worker"}:
        raise ValueError("Unknown runtime action")
    command = [sys.executable, "-I", "-B"]
    if runtime.mode == "dev":
        import tempfile

        # -B alone still reads .pyc. A unique, unwritten prefix avoids stale
        # imports for same-size edits inside a filesystem timestamp tick.
        prefix = str(Path(tempfile.gettempdir()) / ("richi-bytecode-%d-%d" % (os.getpid(), time.monotonic_ns())))
        command += ["-X", "pycache_prefix=" + prefix]
    return command + ["-c", _RUNNER, str(LAUNCHER_ROOT), json.dumps(runtime.as_dict()), action, *map(str, argv)]


def _standard_interpreter():
    # -I -B can be combined with options that change exit codes, text I/O
    # or which bytecode Python loads. A fresh runtime would reset those.
    flags = sys.flags
    return (
        flags.isolated and flags.dont_write_bytecode and sys.dont_write_bytecode
        and not any((flags.no_site, flags.optimize, flags.inspect, flags.interactive,
                     flags.debug, flags.verbose, flags.quiet, flags.bytes_warning,
                     sys.warnoptions, sys._xoptions))
        and not getattr(sys.stdout, "write_through", False)
        and not getattr(sys.stderr, "write_through", False)
        and sys.pycache_prefix is None
        and getattr(sys.modules.get("_imp"), "check_hash_based_pycs", None) == "default"
    )


def can_reuse_interpreter(command, tail):
    """Only called for a fixed release. A map probe needs the full runner."""
    read = (
        command in {"recall", "brief", "discover", "fetch", "search", "query", "context"}
        or (command == "entry" and tail and tail[0] in {"get", "read"})
        or (command == "project" and tail[:1] == ["check"])
        or (command == "rules" and tail[:1] == ["show"])
        or (command == "--version" and not tail and os.environ.get("RICHI_MAP_PROBE") != "1")
    )
    if not (
        read and _standard_interpreter()
        and not any(name == "richi" or name.startswith("richi.") for name in sys.modules)
    ):
        return False

    # These reads don't use a map's build identity. Check the same package
    # and version here. current_runtime() can hash the loaded package on demand.
    package = _installed_package()
    if package.is_symlink():
        return False
    _version(package)
    return True


def run_release_cli(command, arguments, environment):
    """Run the selected CLI once, keeping the launcher's pinned storage and chat."""
    # As in _RUNNER, give the selected package precedence and drop any
    # inherited storage overrides that the launcher removed.
    sys.path.insert(0, str(LAUNCHER_ROOT))
    for key in os.environ.keys() - environment.keys():
        del os.environ[key]
    for key, value in environment.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
    try:
        from richi.memory import main
        return main(list(map(str, arguments)), selected_command=command)
    except Exception as exc:
        print(json.dumps({"error": "Cannot run selected Richi runtime: " + str(exc), "mode": "release",
                          "source": None}), file=sys.stderr)
        return 1


def bootstrap_command(argv):
    code = "import sys; sys.path.insert(0, sys.argv[1]); from richi_launcher.cli import main; sys.exit(main(sys.argv[2:]))"
    return [sys.executable, "-I", "-B", "-c", code, str(LAUNCHER_ROOT), *map(str, argv)]


def lease_fds():
    # Legacy in-process library use and isolated fixtures have no lease. Public
    # entry points acquire it in the bootstrap before importing any runtime.
    if "RICHI_INSTALLATION_LEASE_FD" not in os.environ:
        return ()
    from richi_bootstrap import lease_fds as inherited_lease_fds
    return inherited_lease_fds()


def preflight(runtime, database, config_file=None):
    import subprocess

    environment = dict(os.environ)
    if config_file is not None:
        environment["RICHI_CONFIG"] = str(config_file)
    try:
        result = subprocess.run(runtime_command(runtime, [database], action="preflight"),
                                capture_output=True, text=True, timeout=15, env=environment,
                                pass_fds=lease_fds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError("Runtime preflight failed: " + str(exc)) from exc
    if result.returncode:
        raise ConfigError("Runtime preflight failed: " + (result.stderr or result.stdout)[-2000:].strip())
    return True
