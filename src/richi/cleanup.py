"""Per-experiment receipts and explicit, snapshot-bound cleanup of local scratch data."""

from contextlib import contextmanager
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

from . import cleanup_claims, cleanup_inspect, cleanup_temp, cleanup_worktree, private_files
from .errors import MemoryError


def _registry(settings):
    database = settings.database.resolve()
    device, inode = _identity(database)
    return database.with_name(f"{database.name}.experiments-{device:x}-{inode:x}")


def _directory(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise MemoryError("Experiment storage must be a private directory owned by this user")
    return [info.st_dev, info.st_ino]


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _canonical(value):
    path = Path(value).expanduser().absolute()
    if not path.name or ".." in path.parts:
        raise MemoryError("Supply the exact path of an experiment item")
    return path.parent.resolve() / path.name


def _intersects(left, right):
    return left == right or left in right.parents or right in left.parents


def validate_experiment_id(experiment):
    if not isinstance(experiment, str) or not re.fullmatch(r"[a-f0-9]{32}", experiment):
        raise MemoryError("Invalid experiment ID from cleanup start")
    return experiment


def _receipt_file(settings, experiment):
    validate_experiment_id(experiment)
    return _registry(settings) / (experiment + ".json")


def _load(settings, experiment, checked_project):
    file = _receipt_file(settings, experiment)
    try:
        _directory(file.parent)
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise MemoryError("Invalid experiment receipt")
        receipt = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MemoryError("Experiment not found in this workspace") from None
    if not isinstance(receipt, dict) or not isinstance(receipt.get("tracked"), dict):
        raise MemoryError("Invalid experiment receipt structure")
    if (receipt.get("experiment") != experiment or receipt.get("workspace") != settings.workspace
            or receipt.get("database") != _identity(settings.database)
            or not isinstance(receipt.get("scratch_dir"), str)
            or not Path(receipt["scratch_dir"]).is_absolute()
            or Path(receipt["scratch_dir"]).name != "richi-experiment-" + experiment):
        raise MemoryError("Experiment receipt does not match this workspace")
    for name, entry in receipt["tracked"].items():
        if (not Path(name).is_absolute() or not isinstance(entry, dict)
                or entry.get("kind") not in {"worktree", "temp"}
                or not isinstance(entry.get("identity"), list)):
            raise MemoryError("Invalid tracked item in experiment receipt")
    if checked_project and receipt["project"] is not None and receipt["project"] != checked_project:
        raise MemoryError("Experiment belongs to a different project")
    return receipt


def _save(settings, receipt):
    file = _receipt_file(settings, receipt["experiment"])
    private_files.replace(file, json.dumps(receipt, sort_keys=True))


def _start(settings, checked_project):
    experiment = secrets.token_hex(16)
    scratch = Path(tempfile.gettempdir()).resolve() / ("richi-experiment-" + experiment)
    scratch.mkdir(mode=0o700)
    try:
        receipt = {"experiment": experiment, "project": checked_project, "workspace": settings.workspace,
                   "database": _identity(settings.database), "scratch_dir": str(scratch),
                   "scratch_identity": _directory(scratch), "tracked": {}}
        _save(settings, receipt)
    except BaseException:
        scratch.rmdir()
        raise
    return {"experiment": experiment, "scratch_dir": str(scratch)}


def _track(settings, receipt, path, kind):
    scratch = Path(receipt["scratch_dir"])
    if path == scratch or path in scratch.parents or _intersects(path, _registry(settings)):
        raise MemoryError("Select an experiment item, not an experiment or storage root")
    if path in Path.home().resolve().parents or path in {
        Path.home().resolve(), Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve(),
        Path("/var/tmp").resolve(), settings.database.resolve()
    }:
        raise MemoryError("Shared roots and the workspace database are not experiment items")
    if scratch in path.parents:
        if path.parent != scratch:
            raise MemoryError("The containing scratch item is already in the report")
        raise MemoryError("Immediate scratch items appear automatically in the report")
    if any(p.name.startswith("richi-experiment-") for p in (path, *path.parents)):
        raise MemoryError("Use the receipt belonging to this scratch directory")
    if not os.path.lexists(path):
        raise MemoryError("Track the path when it is created")
    entry = {"kind": kind, "identity": _identity(path)}
    tracked = receipt["tracked"]
    if str(path) in tracked and tracked[str(path)] != entry:
        raise MemoryError("A different item was already tracked at this path")
    if any(Path(p) != path and _intersects(Path(p), path) for p in tracked):
        raise MemoryError("Overlapping items cannot be registered separately")
    if kind == "worktree" or (not path.is_symlink() and (path / ".git").is_file()):
        # The admin directory follows the checkout even when different workspaces use it.
        cleanup_claims.register(path, receipt["experiment"])
    tracked[str(path)] = entry
    _save(settings, receipt)
    return {"experiment": receipt["experiment"], "path": str(path), "kind": kind}


def _scratch_present(receipt):
    scratch = Path(receipt["scratch_dir"])
    try:
        identity = _directory(scratch)
    except FileNotFoundError:
        return False
    if scratch.resolve() != scratch or identity != receipt["scratch_identity"]:
        raise MemoryError("Scratch directory was replaced; keep its contents for review")
    return True


def _live_claims(receipts, errors=None, *, intersecting=None):
    for receipt in receipts:
        for name, entry in receipt["tracked"].items():
            path = Path(name)
            if intersecting is not None and not _intersects(intersecting, path):
                continue
            try:
                if _identity(path) == entry["identity"]:
                    yield receipt["experiment"], path
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                if errors is None:
                    raise
                errors.append(f"{receipt['experiment']}: {exc}")
                yield receipt["experiment"], path


@contextmanager
def outside_experiments(settings, target):
    """Keep cleanup registration and manual removal in the same workspace lock order."""
    # Scratch items are registered by containment, including ones from another workspace.
    if any(re.fullmatch(r"richi-experiment-[a-f0-9]{32}", part) for part in target.parts):
        raise MemoryError("Каталог входит в эксперимент. Откройте его отчёт для очистки.")
    registry = _registry(settings)
    _directory(registry, create=True)
    with private_files.locked(registry / "changes"):
        for file in registry.iterdir():
            if file.suffix != ".json":
                continue
            receipt = _load(settings, file.stem, None)
            scratch = Path(receipt["scratch_dir"])
            if ((_intersects(target, scratch) and _scratch_present(receipt))
                    or any(_live_claims((receipt,), intersecting=target))):
                raise MemoryError("Каталог используется экспериментом. Откройте его отчёт для очистки.")
        yield


def _shared_paths(settings, receipt, claims):
    if not receipt["tracked"]:
        return set()
    if claims is None:
        receipts = (_load(settings, f.stem, None) for f in _registry(settings).glob("*.json")
                    if f.stem != receipt["experiment"])
        claims = list(_live_claims(receipts))
    return {key for key in receipt["tracked"]
            if any(owner != receipt["experiment"] and _intersects(Path(key), path)
                   for owner, path in claims)}


def _inspect(receipt, path, kind, shared, cache=None, deadline=None, hardlinks=None):
    if cache is None:
        item = cleanup_inspect.inspect_path(path, kind)
    else:
        key = (path, kind)
        if key not in cache:
            file_links = {} if hardlinks is not None and str(path) not in hardlinks else None
            cache[key] = cleanup_inspect.inspect_path(path, kind, deadline=deadline, file_links=file_links)
            if file_links is not None:
                hardlinks[str(path)] = file_links
        item = dict(cache[key])
    entry = receipt["tracked"].get(str(path))
    if item["status"] == "missing":
        return item
    reason = None
    cwd = Path.cwd().resolve()
    if path.name.startswith(cleanup_temp.HOLD_PREFIX) and path.parent == Path(receipt["scratch_dir"]):
        reason = "An interrupted cleanup left recovery data for manual review"
    elif entry and (item["path"] != str(path) or _identity(path) != entry["identity"]):
        item["identity_changed"] = True
        reason = "The registered external path was replaced"
    elif str(path) in shared:
        reason = "Another experiment in this workspace also tracks this path"
    elif kind == "worktree" and item["status"] == "ready":
        reason = cleanup_claims.ownership(path, receipt["experiment"] if entry else None)
    elif entry and kind == "temp":
        reason = "External temporary data requires separate manual review"
    if path == cwd or path in cwd.parents:
        reason = "The CLI is running inside this candidate"
    if reason:
        item.update(status="review", reason=reason)
    return item


def _report(settings, receipt, claims=None, cache=None, deadline=None, hardlinks=None):
    scratch = Path(receipt["scratch_dir"])
    paths = {Path(p): v["kind"] for p, v in receipt["tracked"].items()}
    present = _scratch_present(receipt)
    if present:
        for path in scratch.iterdir():
            kind = "worktree" if not path.is_symlink() and (path / ".git").is_file() else "temp"
            paths[path] = kind
    shared = _shared_paths(settings, receipt, claims)
    items = []
    for path in sorted(paths):
        if deadline is not None and time.monotonic() >= deadline:
            break
        items.append(_inspect(receipt, path, paths[path], shared, cache, deadline, hardlinks))
    result = {"experiment": receipt["experiment"], "scratch_dir": str(scratch), "scratch_present": present,
              "items": items, "total_bytes_allocated": sum(item["bytes_allocated"] for item in items),
              "ready_bytes_allocated": sum(item["bytes_allocated"] for item in items if item["status"] == "ready")}
    if len(items) < len(paths):
        result["unmeasured_items"] = len(paths) - len(items)
    result["proposal"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def workspace_inventory(settings, growth_roots=None, progress=None, hardlinks=None):
    """Read each registered experiment once for a workspace-wide background check."""
    registry = _registry(settings)
    receipts, errors = [], []
    deadline = time.monotonic() + 240
    if not registry.exists():
        return [], errors
    _directory(registry)
    for file in sorted(registry.glob("*.json")):
        try:
            receipts.append(_load(settings, file.stem, None))
        except (MemoryError, OSError, ValueError, KeyError) as exc:
            errors.append(f"{file.stem}: {exc}")
    reports = []
    claims = list(_live_claims(receipts, errors))
    cache = {}
    if progress:
        progress("experiments", done=0, total=len(receipts))
    for number, receipt in enumerate(receipts):
        if time.monotonic() >= deadline:
            errors.append(f"Scan time limit reached; remaining experiments: {len(receipts) - number}")
            break
        try:
            report = _report(settings, receipt, claims, cache, deadline, hardlinks)
            if report.get("unmeasured_items"):
                errors.append(f"{receipt['experiment']}: time limit; unmeasured items: {report['unmeasured_items']}")
            if growth_roots is not None and report["scratch_present"] and not report.get("unmeasured_items"):
                scratch = Path(report["scratch_dir"])
                children = [row for row in report["items"] if Path(row["path"]).parent == scratch]
                if all(row["size_complete"] and not row.get("shared_file") for row in children):
                    growth_roots.append({"path": str(scratch), "directory_id": receipt["scratch_identity"],
                                         "bytes_allocated": sum(row["bytes_allocated"] for row in children),
                                         "size_complete": True})
            for item in report["items"]:
                if item["status"] != "missing":
                    reports.append(dict(item, experiment=receipt["experiment"]))
        except (MemoryError, OSError, ValueError, KeyError) as exc:
            errors.append(f"{receipt['experiment']}: {exc}")
        if progress:
            progress("experiments", done=number + 1, total=len(receipts))
    return reports, errors


def experiment_choices(settings, project):
    registry = _registry(settings)
    if not registry.exists():
        return []
    _directory(registry)
    choices = []
    for path in registry.glob("*.json"):
        try:
            receipt = _load(settings, path.stem, None)
            if receipt["project"] not in (None, project):
                continue
            examples = [Path(name).name for name in islice(receipt["tracked"], 2)]
            if _scratch_present(receipt):
                fd = os.open(receipt["scratch_dir"], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    current = os.fstat(fd)
                    if [current.st_dev, current.st_ino] != receipt["scratch_identity"]:
                        continue
                    with os.scandir(fd) as entries:
                        examples.extend(entry.name for entry in islice(entries, 2 - len(examples)))
                finally:
                    os.close(fd)
            elif not examples:
                continue
            choices.append({"id": path.stem, "updated": path.stat().st_mtime, "examples": examples})
        except (MemoryError, OSError, ValueError, KeyError):
            continue
    return sorted(choices, key=lambda item: (-item["updated"], item["id"]))[:50]


def verify_experiment(settings, experiment, checked_project=None):
    """Validate a cleanup receipt ID and, when workspace settings are present, its project scope."""
    validate_experiment_id(experiment)
    if settings is not None:
        _load(settings, experiment, checked_project)
    return experiment


def registry_dir(settings):
    """Return the workspace experiment receipt directory path."""
    return _registry(settings)


def live_claims(settings):
    """Preload live external path claims once across a batch of recovery checks."""
    if settings is None:
        return None
    try:
        registry = _registry(settings)
        if not registry.exists():
            return []
        _directory(registry)
        files = list(registry.glob("*.json"))
    except (MemoryError, OSError):
        return []
    receipts = []
    for file in files:
        try:
            receipts.append(_load(settings, file.stem, None))
        except (MemoryError, OSError, ValueError, KeyError):
            continue
    return list(_live_claims(receipts, errors=[]))


def recovery_state(settings, experiment, *, checked_project=None, timeout=5, claims=None, cache=None, deadline=None):
    """Inspect whether an interrupted experiment's scratch directory and tracked paths survived."""
    validate_experiment_id(experiment)
    if settings is None:
        return {"experiment": experiment, "status": "unchecked"}
    try:
        receipt = _load(settings, experiment, checked_project)
        eff_deadline = deadline if deadline is not None else (None if timeout is None else time.monotonic() + timeout)
        report = _report(settings, receipt, claims=claims,
                         cache={} if cache is None else cache, deadline=eff_deadline)
    except MemoryError as exc:
        return {"experiment": experiment, "status": "unavailable", "reason": str(exc)}
    except (OSError, ValueError, KeyError) as exc:
        return {"experiment": experiment, "status": "unavailable",
                "reason": "Cannot read experiment inventory: " + str(exc)}
    live = [item for item in report["items"] if item["status"] != "missing"]
    missing = [item["path"] for item in report["items"] if item["status"] == "missing"]
    incomplete = bool(report.get("unmeasured_items")) or any(
        not item.get("size_complete", True) for item in live
    )
    if not report["scratch_present"] and not live and not incomplete:
        status = "cleaned"
    elif incomplete:
        status = "incomplete"
    elif missing or any(item.get("identity_changed") for item in live) or (not report["scratch_present"] and live):
        status = "partial"
    else:
        status = "intact"
    result = {
        "experiment": experiment,
        "status": status,
        "scratch_dir": report["scratch_dir"],
        "scratch_present": report["scratch_present"],
        "live_items": live,
        "missing_items": missing,
        "total_bytes_allocated": report["total_bytes_allocated"],
    }
    if report.get("unmeasured_items"):
        result["unmeasured_items"] = report["unmeasured_items"]
    return result


def finish_report(settings, experiment, *, checked_project=None, timeout=None):
    """Report a linked experiment before committing a tracker finish."""
    try:
        deadline = None if timeout is None else time.monotonic() + timeout
        return _report(settings, _load(settings, experiment, checked_project), cache={}, deadline=deadline)
    except (OSError, ValueError, KeyError) as exc:
        raise MemoryError("Cannot read experiment inventory: " + str(exc)) from exc


def _remove_one(receipt, item):
    path = Path(item["path"])
    scratch = Path(receipt["scratch_dir"])
    if path.parent == scratch and not _scratch_present(receipt):
        raise MemoryError("The original scratch directory is missing")
    if item["kind"] == "temp":
        cleanup_temp.remove_temp(scratch, receipt["scratch_identity"], item)
        return
    claim = (cleanup_claims.exclusive(path, receipt["experiment"]) if str(path) in receipt["tracked"]
             else cleanup_claims.unclaimed(path))
    with claim:
        cleanup_worktree.remove_worktree(item)


def _apply(settings, receipt, proposal, selected):
    current = _report(settings, receipt)
    if not secrets.compare_digest(current["proposal"], proposal):
        raise MemoryError("Experiment contents changed or proposal is invalid; show a fresh cleanup report")
    by_path = {row["path"]: row for row in current["items"]}
    paths = [str(_canonical(p)) for p in selected]
    if not paths or len(set(paths)) != len(paths):
        raise MemoryError("Select the exact distinct paths approved by the user")
    if any(p not in by_path or by_path[p]["status"] != "ready" for p in paths):
        raise MemoryError("Each selected path must be ready in this experiment report")
    removed = []
    try:
        for p in paths:
            item = by_path[p]
            if _inspect(receipt, Path(p), item["kind"], set()) != item:
                raise MemoryError("Item changed after the report: " + p)
            _remove_one(receipt, item)
            removed.append(p)
            if p in receipt["tracked"]:
                del receipt["tracked"][p]
                _save(settings, receipt)
        scratch = Path(receipt["scratch_dir"])
        if _scratch_present(receipt) and not any(scratch.iterdir()):
            scratch.rmdir()
    except (OSError, ValueError, MemoryError) as exc:
        error = MemoryError("Cleanup stopped; inspect the remainder and approve a fresh report: " + str(exc))
        error.code = "cleanup_incomplete"
        error.details = {"removed": removed}
        raise error from exc
    return {"experiment": receipt["experiment"], "removed": removed}


def run(settings, args, *, checked_project=None):
    if args.action == "report":
        return finish_report(settings, args.experiment, checked_project=checked_project)
    try:
        registry = _registry(settings)
        if args.action != "start" and not registry.exists():
            raise MemoryError("Experiment not found in this workspace")
        _directory(registry, create=args.action == "start")
        with private_files.locked(registry / "changes"):
            if args.action == "start":
                return _start(settings, checked_project)
            receipt = _load(settings, args.experiment, checked_project)
            if args.action == "track":
                return _track(settings, receipt, _canonical(args.path), args.kind)
            if args.action == "apply":
                return _apply(settings, receipt, args.proposal, args.paths)
        raise MemoryError("Unknown cleanup action")
    except (OSError, ValueError, KeyError) as exc:
        raise MemoryError("Cannot access experiment: " + str(exc)) from exc
