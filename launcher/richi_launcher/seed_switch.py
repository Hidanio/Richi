"""Plan a journaled Python switch without changing the original launcher paths."""

import base64
import csv
import hashlib
from pathlib import Path
import re

from . import installation_files as files, releases
from .config import ConfigError


def _check(condition, detail):
    if not condition:
        raise ConfigError("Cannot switch the original Richi environment: " + detail)


def _read(path):
    value = files.snapshot(path)
    _check(value["kind"] == "file", str(path))
    return files.contents(value)


def _check_distribution(prefix, anchor, version):
    """The installer marker survives pruning, as do the pip RECORD and lease."""
    releases.version_tuple(version)
    site = anchor.parent
    info = site / ("richi-" + version + ".dist-info")
    rows = csv.reader(_read(info / "RECORD").decode().splitlines())
    expected = {"../../../bin/richi": _read(prefix / "bin/richi"),
                "richi_bootstrap.py": _read(anchor)}
    script = expected["../../../bin/richi"]
    # pip uses a shell preamble for long paths and paths with spaces.
    _check(str(prefix / "bin/python").encode() in script and b"from richi_bootstrap import main" in script,
           "unrecognized console script")
    for row in rows:
        if row and row[0] in expected:
            data = expected.pop(row[0])
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            _check(row[1:] == ["sha256=" + digest, str(len(data))], "modified " + row[0])
    _check(not expected, "incomplete pip record")
    for dist in site.iterdir():
        if dist.name == "distutils-precedence.pth":
            # ensurepip on older Python versions installs this setuptools hook.
            records = list(site.glob("setuptools-*.dist-info/RECORD"))
            _check(len(records) == 1, "unknown setuptools startup file")
            data = _read(dist)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            _check([dist.name, "sha256=" + digest, str(len(data))] in
                   csv.reader(_read(records[0]).decode().splitlines()), "edited setuptools startup file")
        elif (dist.name.endswith((".pth", ".start")) or
              dist.name.partition(".")[0] in {"sitecustomize", "usercustomize"}):
            raise ConfigError("Customized Python startup in the original environment")
        if dist.name.endswith((".dist-info", ".egg-info")) and dist != info:
            _check(dist.name.partition("-")[0] in {"pip", "setuptools", "wheel"}, "shared installation")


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


def _check_destination(site):
    # A previous journal abort may leave empty directories or CPython bytecode.
    for directory, stem in ((site, "richi_bootstrap"), (site / "richi", "__main__")):
        files.safe_path(directory / (stem + ".py"))
        if not directory.exists():
            continue
        for path in directory.iterdir():
            _check(path.is_dir() and not path.is_symlink(), "occupied Python 3.15 site")
            if path == site / "richi":
                continue
            _check(path.name == "__pycache__" and all(
                p.is_file() and not p.is_symlink() and p.match(stem + ".cpython-315*.pyc")
                for p in path.iterdir()), "unexpected Python 3.15 package")


def _inputs(ctx, state):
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
    _check(base.is_file() and not base.is_relative_to(prefix)
           and Path(cfg["home"]).is_absolute() and Path(cfg["home"]).resolve(strict=True) == base.parent
           and ("executable" not in cfg or Path(cfg["executable"]).resolve(strict=True) == base),
           "interpreter differs from pyvenv.cfg")
    links = {}
    for alias in ("python", "python3", name):
        path = prefix / "bin" / alias
        links[path] = files.snapshot(path)
        _check(links[path]["kind"] == "link" and path.resolve(strict=True) == base, "custom " + alias)
    alias = prefix / "bin/python3.15"
    if alias not in links:
        links[alias] = files.snapshot(alias)
        _check(links[alias]["kind"] == "absent", "custom python3.15")
    site = prefix / "lib/python3.15/site-packages"
    if state.get("managed_python"):
        _check(str(base) == state["managed_python"] and name == "python3.15", "unexpected managed interpreter")
        _check(_read(site / "richi_bootstrap.py") and _read(site / "richi/__main__.py"), "missing bootstrap")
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
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error):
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
            entry = b"from richi_bootstrap import main\nraise SystemExit(main())\n"
            for path, data in ((site / "richi_bootstrap.py", bootstrap), (site / "richi/__main__.py", entry)):
                changes.append(files.change(path, files.file_value(data), before={"kind": "absent"}))
        cfg.update(home=str(interpreter.parent), version=settings["version"], executable=str(interpreter))
        content = "".join(f"{key} = {value}\n" for key, value in cfg.items()).encode()
        changes.append(files.change(prefix / "pyvenv.cfg", files.file_value(content, before["mode"]), before=before))
        for path, snapshot in links.items():
            if path.name in {"python", "python3", "python3.15"}:
                dest = str(interpreter) if path.name == "python" else "python"
                changes.append(files.change(path, {"kind": "link", "target": dest}, before=snapshot))
        return changes
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, csv.Error) as exc:
        raise ConfigError("Cannot prepare the Python switch: " + str(exc)) from exc
