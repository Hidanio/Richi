"""Plan a journaled Python switch without changing the original launcher paths."""

import base64
import csv
import hashlib
from pathlib import Path
import re
import shlex
import stat

from . import installation_files as files, releases
from .config import ConfigError


def _check(condition, detail):
    if not condition:
        raise ConfigError("Cannot switch the original Richi environment: " + detail)


def _read(path):
    value = files.snapshot(path)
    _check(value["kind"] == "file", str(path))
    return files.contents(value)


_ENTRY = b"from richi_bootstrap import main\nraise SystemExit(main())\n"


# The 1.5.2 checkpoint script lives in a trusted agent profile. It imports
# richi_launcher.chats under the original python -I even after pruning.
# A real seed package takes precedence over this module until it is removed.
HOOK_LAUNCHER = b"""import os
import richi_bootstrap

_record, _, _lease = richi_bootstrap.select(richi_bootstrap.context())
os.set_inheritable(_lease, False)
__path__ = [os.path.join(_record["site"], "richi_launcher")]
"""


def needs_hook_launcher(site):
    path = site / "richi_launcher.py"
    value = files.snapshot(path)
    if value["kind"] == "absent":
        return True
    _check(value["kind"] == "file" and files.contents(value) == HOOK_LAUNCHER, "unexpected hook launcher")
    return False


def record_value(data):
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    return ["sha256=" + digest, str(len(data))]


def _verify_row(relative, data, rows):
    _check(rows.get(relative) == record_value(data), "modified " + relative)


def check_packages(site, version, *, switching=False):
    """Check everything pruning could overwrite, also after a partial collection."""
    releases.version_tuple(version)
    info = site / ("richi-" + version + ".dist-info")
    try:
        rows = {r[0]: r[1:] for r in csv.reader(_read(info / "RECORD").decode().splitlines()) if r}
    except (csv.Error, UnicodeError) as exc:
        raise ConfigError("Invalid installer package record") from exc
    for name in ("richi", "richi_launcher"):
        package = site / name
        try:
            mode = package.lstat().st_mode
        except FileNotFoundError:
            continue  # Interrupted collection may have already removed it.
        _check(stat.S_ISDIR(mode), "linked package")
        for path, mode in files.tree_entries(package):
            _check(not stat.S_ISLNK(mode), "linked package file")
            if stat.S_ISDIR(mode):
                continue
            if path.parent.name == "__pycache__":
                match = re.fullmatch(r"(.+)\.cpython-[0-9]+(?:\.opt-\d+)?\.pyc(\.[0-9]{1,20})?", path.name)
                # A partial import can stay in a retired site. It does not
                # grant permission to remove the containing package.
                if match and (not match[2] or switching):
                    source = path.parent.parent / (match[1] + ".py")
                    _check(stat.S_ISREG(mode) and source.relative_to(site).as_posix() in rows, "unknown bytecode cache")
                    continue
            relative = path.relative_to(site).as_posix()
            data = _read(path)
            if relative == "richi/__main__.py" and data == _ENTRY:
                continue
            _verify_row(relative, data, rows)
    return rows


_REDIRECTED = ("python", "python3", "python3.15")


def isolated_header(prefix):
    # Use pip's shell/Python preamble even for short paths. A kernel shebang
    # cannot portably carry two arguments or accommodate a long prefix.
    executable = shlex.quote(str(prefix / "bin/python"))
    return f"#!/bin/sh\n'''exec' {executable} -I -B \"$0\" \"$@\"\n' '''\n".encode()


def _console_supported(prefix, script):
    if script.startswith(isolated_header(prefix)):
        return True
    # pip uses a shell preamble for long prefixes and paths with spaces.
    # A path ending in python3.9 also starts with python, but still needs
    # the original interpreter after a cross-minor switch.
    first, _, body = script.decode("utf-8").partition("\n")
    if first == "#!/bin/sh":
        command = shlex.split(body.partition("\n")[0])
        if len(command) != 4 or command[0] != "exec" or command[2:] != ["$0", "$@"]:
            return False
        executable = command[1]
    elif first.startswith("#!"):
        executable = first[2:]
    else:
        return False
    return any(executable == str(prefix / "bin" / name) for name in _REDIRECTED)


def _check_distribution(prefix, anchor, version):
    """The installer marker survives pruning, as do the pip RECORD and lease."""
    site = anchor.parent
    info = site / ("richi-" + version + ".dist-info")
    rows = check_packages(site, version, switching=True)
    _check(_read(site / "richi/__main__.py"), "missing package entry")
    expected = {"../../../bin/richi": _read(prefix / "bin/richi"),
                "richi_bootstrap.py": _read(anchor)}
    script = expected["../../../bin/richi"]
    _check(_console_supported(prefix, script) and b"from richi_bootstrap import main" in script,
           "unrecognized console script")
    for name, data in expected.items():
        _verify_row(name, data, rows)
    # A module copied directly into site-packages has no distribution metadata.
    # Restrict top-level imports to Richi and the standard venv tools.
    allowed = {"richi", "richi_launcher", "richi_bootstrap.py", "__pycache__", "pip",
               "wheel", "setuptools", "_distutils_hack", "pkg_resources"}
    for dist in site.iterdir():
        _check(not dist.is_symlink(), "linked site entry")
        if dist.name == "richi_launcher.py":
            needs_hook_launcher(site)
        elif dist.name == "distutils-precedence.pth":
            # ensurepip on older Python versions installs this setuptools hook.
            records = list(site.glob("setuptools-*.dist-info/RECORD"))
            _check(len(records) == 1, "unknown setuptools startup file")
            data = _read(dist)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            _check([dist.name, "sha256=" + digest, str(len(data))] in
                   csv.reader(_read(records[0]).decode().splitlines()), "edited setuptools startup file")
        elif dist.name.endswith((".dist-info", ".egg-info")):
            _check(dist == info or dist.name.partition("-")[0] in {"pip", "setuptools", "wheel"},
                   "shared installation")
        else:
            _check(dist.name in allowed, "unexpected site entry " + dist.name)


def _settings(snapshot):
    settings = {}
    for line in files.contents(snapshot).decode().splitlines():
        key, sep, value = line.partition(" = ")
        _check(sep and key not in settings and key in {
            "home", "include-system-site-packages", "version", "executable", "command", "prompt"
        }, "custom pyvenv.cfg")
        settings[key] = value
    _check(settings.get("include-system-site-packages") == "false", "shared site packages")
    return settings


def _check_destination(site, *, active=False):
    # A previous journal abort may leave empty directories or CPython bytecode.
    for directory, stem in ((site, "richi_bootstrap"), (site / "richi", "__main__")):
        files.safe_path(directory / (stem + ".py"))
        if not directory.exists():
            continue
        for path in directory.iterdir():
            if active and path == site / "richi_launcher.py":
                needs_hook_launcher(site)
                continue
            if active and path.name == stem + ".py":
                continue
            _check(path.is_dir() and not path.is_symlink(), "occupied Python 3.15 site")
            if path == site / "richi":
                continue
            # A console can be interrupted while importlib is caching the
            # trampoline. Its temporary file is inert and may still be open.
            source = r"richi_(?:bootstrap|launcher)" if directory == site else stem
            cache = re.compile(source + r"\.cpython-315(?:\.opt-\d+)?\.pyc(?:\.[0-9]{1,20})?")
            _check(path.name == "__pycache__" and all(
                cache.fullmatch(p.name) and stat.S_ISREG(p.lstat().st_mode)
                for p in path.iterdir()), "unexpected Python 3.15 package")


def _inputs(ctx, state):
    return files.retry_cache_change(lambda: _read_inputs(ctx, state))


def _read_inputs(ctx, state):
    prefix = Path(ctx["original_prefix"])
    _check(state["current"] != "seed" and state["original_prefix"] == str(prefix), "active or foreign seed")
    owner = files.installer_owner(prefix)
    _check(owner["phase"] == "configured" and re.fullmatch("[0-9a-f]{64}", owner.get("wheel_sha256", "")),
           "unconfigured installation")
    files.verify_owner(ctx, "seed", prefix)
    anchor = Path(state["seed_bootstrap"])
    _check(anchor.name == "richi_bootstrap.py" and anchor.parent.name == "site-packages"
           and anchor.parent.parent.parent == prefix / "lib", "invalid lease path")
    _check_distribution(prefix, anchor, owner["version"])
    before = files.snapshot(prefix / "pyvenv.cfg")
    cfg = _settings(before)
    version = releases.version_tuple(cfg["version"])
    name = "python%d.%d" % version[:2]
    base = (prefix / "bin/python").resolve(strict=True)
    home = Path(cfg["home"])
    _check(base.is_file() and not base.is_relative_to(prefix) and home.is_absolute()
           and ("executable" not in cfg or Path(cfg["executable"]).resolve(strict=True) == base),
           "interpreter differs from pyvenv.cfg")
    if home.resolve(strict=True) != base.parent:
        # Homebrew records the bin directory containing the versioned symlink
        # and the actual executable inside Python.framework.
        alias = home / name
        # A link through the seed would change its target during activation.
        _check(alias.is_symlink(), "interpreter differs from pyvenv.cfg")
        target = home / alias.readlink()
        _check("executable" in cfg and not home.resolve(strict=True).is_relative_to(prefix)
               and target.parent.resolve(strict=True) / target.name == base,
               "interpreter differs from pyvenv.cfg")
    links = {}
    for alias in ("python", "python3", name):
        path = prefix / "bin" / alias
        links[path] = files.snapshot(path)
        _check(links[path]["kind"] == "link" and path.resolve(strict=True) == base, "custom " + alias)
    # A standalone script can depend on this venv without installing a
    # distribution. A later patch may also find the original minor alias
    # and versioned tools recorded in the seed's original site-packages.
    original = anchor.parent.parent.name
    commands = {"richi", "python", "python3", name, original, "python3.15",
                "activate", "activate.csh", "activate.fish", "Activate.ps1"}
    tools = {}
    for package in ("pip", "setuptools", "wheel"):
        for record in anchor.parent.glob(package + "-*.dist-info/RECORD"):
            for row in csv.reader(_read(record).decode().splitlines()):
                if row and row[0].startswith("../../../bin/"):
                    tools[row[0]] = row[1:]
    for command in (prefix / "bin").iterdir():
        if command.name not in commands:
            relative = "../../../bin/" + command.name
            _check(relative in tools, "additional command " + command.name)
            _verify_row(relative, _read(command), tools)
    alias = prefix / "bin/python3.15"
    if alias not in links:
        links[alias] = files.snapshot(alias)
        _check(links[alias]["kind"] == "absent", "custom python3.15")
    site = prefix / "lib/python3.15/site-packages"
    # Same-filesystem renames are required even when bin or lib is mounted.
    device = prefix.stat().st_dev
    for directory in (prefix / "bin", prefix / "lib", site.parent, site, site / "richi"):
        if directory.exists():
            _check(directory.stat().st_dev == device, "cross-device Python switch")
    if state.get("managed_python"):
        _check(str(base) == state["managed_python"] and name == "python3.15", "unexpected managed interpreter")
        if site != anchor.parent:
            _check_destination(site, active=True)
            digest = hashlib.sha256(_read(site / "richi_bootstrap.py")).hexdigest()
            _check(digest == state.get("managed_bootstrap_sha256")
                   and _read(site / "richi/__main__.py") == _ENTRY, "invalid private bootstrap")
    else:
        _check(anchor.parent == prefix / "lib" / name / "site-packages", "unexpected Python site")
        if site != anchor.parent:
            _check_destination(site)
    return prefix, before, cfg, links, site


def eligible(ctx, state):
    """Only take over an unchanged, configured installer seed."""
    try:
        _inputs(ctx, state)
        return True
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error, files.InstallationBusy):
        return False


def operations(ctx, state, interpreter, record):
    """Revalidate under the state lock and keep the original bootstrap inode."""
    try:
        prefix, before, cfg, links, site = _inputs(ctx, state)
        target = Path(record["prefix"])
        settings = _settings(files.snapshot(target / "pyvenv.cfg"))
        _check(releases.version_tuple(settings["version"])[:2] == (3, 15)
               and interpreter.resolve(strict=True) == interpreter
               and (target / "bin/python").resolve(strict=True) == interpreter
               and interpreter.is_relative_to(Path(ctx["root"]) / "runtimes"), "invalid staged interpreter")
        changes = []
        if not state.get("managed_python") and site != Path(state["seed_bootstrap"]).parent:
            bootstrap = _read(Path(record["site"]) / "richi_bootstrap.py")
            entry = _ENTRY
            for path, data in ((site / "richi_bootstrap.py", bootstrap), (site / "richi/__main__.py", entry)):
                changes.append(files.change(path, files.file_value(data), before={"kind": "absent"}))
        if needs_hook_launcher(site):
            changes.append(files.change(site / "richi_launcher.py", files.file_value(HOOK_LAUNCHER),
                                        before={"kind": "absent"}))
        cfg.update(home=str(interpreter.parent), version=settings["version"], executable=str(interpreter))
        content = "".join(f"{key} = {value}\n" for key, value in cfg.items()).encode()
        changes.append(files.change(prefix / "pyvenv.cfg", files.file_value(content, before["mode"]), before=before))
        for path, snapshot in links.items():
            if path.name in _REDIRECTED:
                dest = str(interpreter) if path.name == "python" else "python"
                changes.append(files.change(path, {"kind": "link", "target": dest}, before=snapshot))
        # A legacy launcher can replay and clear the v1 journal. Keep even
        # interrupted writes outside the strict bin and site allowlists.
        for op in changes:
            op["seed_edit"] = True
        return changes
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error) as exc:
        raise ConfigError("Cannot prepare the Python switch: " + str(exc)) from exc
