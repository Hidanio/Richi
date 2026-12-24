"""Protocol-1 entry point kept in the original dedicated virtual environment.

This module deliberately imports neither Richi package before obtaining a
process lease. Its file also serves as the seed generation's permanent lease.
"""
import hashlib
import json
import os
from pathlib import Path
import sys

BOOTSTRAP_PROTOCOL = 1
AGENT_SETUP_PROTOCOL = 1
OWNER_FILE = ".richi-installation.json"
LEASE_ENV = "RICHI_INSTALLATION_LEASE_FD"
ROOT_ENV = "RICHI_INSTALLATION_ROOT"
GENERATION_ENV = "RICHI_INSTALLATION_GENERATION"


class InstallationError(ValueError):
    pass


# State records more schemas than this are invalid; managers refuse such releases.
MAX_GENERATION_SCHEMAS = 32


def _schema_list(value):
    if (not isinstance(value, list) or not value or len(value) > MAX_GENERATION_SCHEMAS
            or any(type(item) is not int or item < 1 for item in value)
            or value != sorted(set(value))):
        raise InstallationError("Invalid generation database schema compatibility")
    return value


def generation_schemas(record):
    """Read compatibility without importing a generation or opening a store.

    Current managers record the support a release reported in its self-check.
    Managers up to 1.0.1 did not; inspect the literal SCHEMA (or, in releases
    before it existed, VERSION) when intact. A missing/broken legacy
    source falls back to the only schemas those managers supported, 1 and 2,
    preserving recovery from broken imports. Newer records retain their schema
    declarations even when all current package files are damaged.
    """
    if "database_schemas" in record:
        return _schema_list(record["database_schemas"])
    site = record.get("site")
    if site:
        import ast
        try:
            with (Path(site) / "richi" / "memory.py").open(encoding="utf-8") as handle:
                content = handle.read(2_000_001)
            if len(content) > 2_000_000:
                raise InstallationError("Generation memory module exceeds the compatibility read limit")
            statements = ast.parse(content).body
        except (OSError, UnicodeError, SyntaxError):
            # The fallback applies only to legacy records lacking declarations.
            return [1, 2]
        literals = {}
        for statement in statements:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name) and target.id in {"SCHEMA", "VERSION"}:
                        literals[target.id] = statement.value
        # From 1.1.0 VERSION is a frozen compatibility field; SCHEMA is storage.
        value = literals.get("SCHEMA", literals.get("VERSION"))
        if value is not None:
            try:
                version = ast.literal_eval(value)
            except (TypeError, ValueError):
                raise InstallationError("Cannot inspect generation database schema version")
            if type(version) is not int or not 1 <= version <= MAX_GENERATION_SCHEMAS:
                raise InstallationError("Invalid generation database schema version")
            return list(range(1, version + 1))
    return [1, 2]


def require_schema_compatible(current, target):
    missing = set(generation_schemas(current)) - set(generation_schemas(target))
    if missing:
        raise InstallationError(
            "Cannot activate a release that drops database schema support for {}. "
            "Package rollback does not roll back databases; choose a compatible release. "
            "No knowledge store was opened or changed.".format(", ".join(str(item) for item in sorted(missing))))


def _object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise InstallationError("Cannot read installation metadata " + str(path) + ": " + str(exc)) from exc
    if not isinstance(value, dict):
        raise InstallationError("Installation metadata must be an object: " + str(path))
    return value


def platform_data():
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Richi"
    raw = os.environ.get("XDG_DATA_HOME", "")
    base = Path(raw) if raw and Path(raw).is_absolute() else Path.home() / ".local" / "share"
    return base / "richi"


def installation_root(prefix):
    identity = hashlib.sha256(str(Path(prefix).resolve()).encode("utf-8")).hexdigest()[:24]
    return platform_data().resolve() / "installations" / identity


def _absolute(value, label):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise InstallationError("Invalid installation " + label)
    path = Path(value)
    if path.resolve() != path:
        raise InstallationError("Installation " + label + " must be canonical and must not contain symlinks")
    return path


def context():
    """Resolve installation identity without opening a workspace or writing files."""
    prefix = Path(sys.prefix).resolve()
    anchor = Path(__file__).resolve()
    try:
        anchor.relative_to(prefix)
    except ValueError:
        raise InstallationError("Managed updates require a fixed Richi installation in a dedicated virtual environment")
    if sys.platform not in {"darwin", "linux"} or prefix == Path(sys.base_prefix).resolve():
        raise InstallationError("Managed updates require a dedicated macOS or Linux virtual environment")
    marker = prefix / OWNER_FILE
    if marker.exists():
        owner = _object(marker)
        original = _absolute(owner.get("original_prefix"), "original prefix")
        root = _absolute(owner.get("root"), "root")
        if (owner.get("format_version") != 1 or owner.get("kind") not in {"seed", "release"}
                or root.name != hashlib.sha256(str(original).encode("utf-8")).hexdigest()[:24]
                or root.parent.name != "installations"):
            raise InstallationError("Invalid installation owner marker")
        generation = owner.get("generation")
        if owner["kind"] == "seed":
            if original != prefix or generation != "seed":
                raise InstallationError("Invalid seed owner marker")
        elif not _generation_id(generation) or prefix != root / "versions" / generation:
            raise InstallationError("Invalid managed release owner marker")
    else:
        original, root = prefix, installation_root(prefix)
    return {"original_prefix": str(original), "root": str(root), "prefix": str(prefix),
            "bootstrap": str(anchor), "site": str(anchor.parent)}


def _generation_id(value):
    return isinstance(value, str) and bool(value) and len(value) < 100 and all(
        c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in value
    ) and value not in {".", ".."}


def read_state(ctx):
    state = _object(Path(ctx["root"]) / "state.json")
    if state.get("format_version") != 1 or state.get("updater_protocol") != BOOTSTRAP_PROTOCOL:
        raise InstallationError("Unsupported installation state protocol")
    if state.get("original_prefix") != ctx["original_prefix"]:
        raise InstallationError("Installation state belongs to a different original environment")
    records = state.get("generations")
    if not isinstance(records, dict) or not records:
        raise InstallationError("Invalid installation generations")
    original = Path(ctx["original_prefix"])
    root = Path(ctx["root"])
    for key, record in records.items():
        if not _generation_id(key) or not isinstance(record, dict):
            raise InstallationError("Invalid installation generation")
        expected = original if key == "seed" else root / "versions" / key
        if record.get("prefix") != str(expected) or record.get("kind") != ("seed" if key == "seed" else "release"):
            raise InstallationError("Generation path does not match its installation ownership")
        site = _absolute(record.get("site"), "package directory")
        try:
            site.relative_to(expected)
        except ValueError as exc:
            raise InstallationError("Generation package directory is outside its environment") from exc
        if not isinstance(record.get("version"), str):
            raise InstallationError("Invalid installation version")
        if "database_schemas" in record:
            _schema_list(record["database_schemas"])
    current, previous = state.get("current"), state.get("previous")
    if (not _generation_id(current) or current not in records
            or (previous is not None and (not _generation_id(previous) or previous not in records or previous == current))):
        raise InstallationError("Invalid current or previous installation generation")
    seed_anchor = _absolute(state.get("seed_bootstrap"), "seed bootstrap")
    try:
        seed_anchor.relative_to(original)
    except ValueError as exc:
        raise InstallationError("Seed bootstrap is outside the original environment") from exc
    if seed_anchor.name != "richi_bootstrap.py":
        raise InstallationError("Invalid seed bootstrap filename")
    return state


def lease_fds():
    """Descriptors every Richi subprocess must preserve using pass_fds."""
    value = os.environ.get(LEASE_ENV)
    if value is None:
        return ()
    try:
        fd = int(value)
        if fd < 3:
            return ()
        os.fstat(fd)
        return (fd,)
    except (OSError, ValueError):
        return ()


def _lease(path):
    import fcntl
    descriptor = os.open(str(path), os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        os.set_inheritable(descriptor, True)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def require_interpreter(record, expected):
    """Check only the selected environment so rollback can bypass a broken release."""
    prefix = Path(record["prefix"])
    try:
        actual = (prefix / "bin/python").resolve(strict=True)
        config = (prefix / "pyvenv.cfg").read_text(encoding="utf-8")
        homes = [line.partition("=")[2].strip() for line in config.splitlines()
                 if line.partition("=")[0].strip().lower() == "home"]
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise InstallationError("Cannot verify managed Python in " + str(prefix)) from exc
    if str(actual) != expected or not actual.is_file() or homes != [str(actual.parent)]:
        raise InstallationError("Release no longer points to its managed Python: " + str(prefix))


def select(ctx, previous=False):
    """Return the selected generation while holding its inheritable lease."""
    import fcntl
    root = Path(ctx["root"])
    if not (root / "state.json").exists():
        fd = _lease(Path(ctx["bootstrap"]))
        # Initialization may race this first invocation. Recheck after locking.
        if not (root / "state.json").exists():
            return {"prefix": ctx["prefix"], "site": ctx["site"]}, "seed", fd
        os.close(fd)
    lock_fd = os.open(str(root / "state.lock"), os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        state = read_state(ctx)
        generation = state["previous"] if previous else state["current"]
        if generation is None:
            raise InstallationError("No previous Richi release is available for rollback")
        record = state["generations"][generation]
        # An interrupted activation can have changed the original prefix
        # before committing the pointer. The seed must still enter recovery.
        recovering_seed = generation == "seed" and (root / "setup-pending.json").exists()
        if state.get("managed_python") and not recovering_seed:
            require_interpreter(record, state["managed_python"])
        if previous:
            require_schema_compatible(state["generations"][state["current"]], record)
        if previous and (root / "agent-setup.json").exists():
            if not (Path(record["site"]) / "richi_launcher" / "agent_setup.py").is_file():
                raise InstallationError("Previous release cannot maintain the installed agent skill; repair with a setup-capable release")
        lease = Path(state["seed_bootstrap"]) if generation == "seed" else root / "leases" / (generation + ".lock")
        descriptor = _lease(lease)
        if not (Path(record["site"]) / "richi_launcher" / "cli.py").is_file():
            os.close(descriptor)
            raise InstallationError("Selected Richi release is missing; installation repair is required")
        return record, generation, descriptor
    finally:
        os.close(lock_fd)


def _rollback_requested(argv):
    # Recognize the non-storage global options accepted by installation updates
    # without importing the potentially broken current launcher's argument parser.
    position = 0
    while position < len(argv):
        if argv[position] == "--compact-json" or argv[position].startswith("--chat="):
            position += 1
        elif argv[position] == "--chat" and position + 1 < len(argv):
            position += 2
        else:
            break
    return argv[position:] == ["update", "rollback"]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        try:
            ctx = context()
        except InstallationError:
            # Source and ordinary pip installations continue to run. Update
            # commands will report the unsupported layout explicitly.
            if (Path(sys.prefix) / OWNER_FILE).exists():
                raise
            from richi_launcher.cli import main as launch
            return launch(argv)
        # Recovery must not import the generation it is rolling back. The
        # previous protocol-1 manager can atomically swap the installation even
        # if the current launcher's files or imports have become unusable.
        record, generation, fd = select(ctx, previous=_rollback_requested(argv))
        os.environ[LEASE_ENV] = str(fd)
        os.environ[ROOT_ENV] = ctx["root"]
        os.environ[GENERATION_ENV] = generation
        # Before the pointer commit, a cross-minor switch can leave the
        # original prefix running the new interpreter with only a trampoline.
        # Rollback must load the selected seed's launcher and its own anchor.
        seed_site = generation == "seed" and record["site"] != ctx["site"]
        if seed_site or Path(record["prefix"]) != Path(sys.prefix).resolve():
            python = str(Path(record["prefix"]) / "bin" / "python")
            prelude = "sys.path.insert(0, sys.argv.pop(1)); " if seed_site else ""
            code = "import sys; " + prelude + "from richi_launcher.cli import main; sys.exit(main(sys.argv[1:]))"
            site = [record["site"]] if seed_site else []
            os.execve(python, [python, "-I", "-B", "-c", code, *site, *argv], dict(os.environ))
        from richi_launcher.cli import main as launch
        return launch(argv)
    except (InstallationError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
