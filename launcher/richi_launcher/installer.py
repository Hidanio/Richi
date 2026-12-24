"""First installation from an official wheel, usable from a stdlib-only zipapp."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from .config import ConfigError
from . import releases, setup_files, agent_adapters, checkpoint_setup, managed_runtime, mcp_setup
from .installation_files import MARKER, generation_owner, installer_owner as _owner


def _run(command, *, timeout=300):
    try:
        result = subprocess.run([str(part) for part in command], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError("Installation command failed: " + str(exc)) from exc
    if result.returncode:
        raise ConfigError("Installation command failed: " + (result.stderr or result.stdout)[-3000:].strip())
    return result.stdout


def _write(path, value):
    # Reuse the same fsync/replace implementation as the release manager.
    from .installation import _atomic_json
    _atomic_json(path, value)


def _confirm(plan, yes):
    print(json.dumps(plan, indent=2), file=sys.stderr)
    if yes:
        return True
    try:
        # Buffered read/write streams require seeking on Linux terminals.
        with open("/dev/tty", "r") as answers, open("/dev/tty", "w") as terminal:
            question = "Install Richi and connect " + plan["agent"]
            if plan["auto_update"] == "enable":
                question += " and automatically install stable updates every 6 hours"
            terminal.write(question + "? [y/N] ")
            terminal.flush()
            return answers.readline().strip().lower() in {"y", "yes"}
    except OSError as exc:
        raise ConfigError("Noninteractive installation requires --yes. Use --dry-run to inspect paths") from exc


def _check_seed_root(root):
    from . import auto_update
    if any(os.path.lexists(root / name) for name in ("state.json", setup_files.JOURNAL)):
        raise ConfigError("Previous installation metadata exists for this prefix. Choose a new --prefix")
    # A scheduler can outlive a removed venv. Every new installation starts
    # at generation "seed", so the old approval would still match.
    if auto_update._config({"root": str(root)})["enabled"]:
        raise ConfigError("A previous update schedule uses this prefix. Choose a new --prefix")


def _create_seed(prefix, previous, manifest, *, managed):
    import richi_bootstrap
    from . import installation
    root = richi_bootstrap.installation_root(prefix)
    ctx = {"root": str(root), "original_prefix": str(prefix)}
    with installation._locked(ctx):
        _check_seed_root(root)
        if prefix.is_symlink() or (_owner(prefix) if prefix.exists() else None) != previous:
            raise ConfigError("Installation changed during download. Retry installation")
        # Shebangs embed the prefix. Build in place and keep any interrupted
        # environment as a backup.
        if previous:
            backup = prefix.with_name(prefix.name + ".interrupted-" + uuid.uuid4().hex[:12])
            os.rename(prefix, backup)
        prefix.mkdir(mode=0o700)
        owner = {"format_version": 1, "prefix": str(prefix), "phase": "creating",
                 "auto_update_offered": True,
                 "version": manifest["version"], "wheel_sha256": manifest["wheel"]["sha256"]}
        _write(prefix / MARKER, owner)
        if managed:
            try:
                python = managed_runtime.resolve(ctx)
            except installation._InstallationBusy as exc:
                raise ConfigError(str(exc)) from exc
            if python is None:
                raise ConfigError("The managed Python target changed during installation")
            owner["managed_python"] = str(python)
        else:
            python = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        # Even an offline seed must keep this root when a scheduler starts
        # it with a different XDG_DATA_HOME before the first activation.
        _write(prefix / richi_bootstrap.OWNER_FILE, generation_owner(ctx, "seed"))
        return owner, python


_PRESERVE = (
    "Reruns keep existing settings, even after interrupted setup. No schedule is added or removed. "
    "Check with richi update auto status. Use richi update auto enable --install to opt in "
    "or richi update auto disable to opt out."
)
_MANUAL_UPDATE = (
    "If automatic installation is enabled, changing the active release or Python can pause it at the next check. "
    "Check with richi update auto status. To resume, run richi update auto enable --install. "
    "This clears blocked releases and defaults to 6 hours unless you specify --interval."
)


def _update_plan(args, owner):
    requested = getattr(args, "auto_update", None)
    if requested and (args.wheel or args.version):
        raise ConfigError("--auto-update requires an online installation of the latest release")
    if owner and owner["phase"] in {"installed", "configured"}:
        return "preserve"
    if requested is None:
        # Existing unattended scripts accepted the installation, not a recurring job.
        requested = not (args.yes or args.wheel or args.version)
    return "enable" if requested else "off"


def _schedule(python):
    # The installed package owns the scheduler identity. The installer zipapp
    # runs under a different Python and cannot infer that identity itself.
    try:
        answer = json.loads(_run([python, "-I", "-B", "-c",
            "import json; from richi_launcher import auto_update; "
            "print(json.dumps(auto_update.enable(auto_install=True, initial=True)))"]))
        if isinstance(answer, dict):
            if answer.get("status") == "preserved":
                return {"status": "preserved"}
            # Policy and the final OS registration check can disagree.
            scheduler = answer.get("scheduler")
            required = ("supported", "installed", "registered", "active", "enabled")
            if not isinstance(scheduler, dict) or not all(scheduler.get(key) is True for key in required):
                raise ConfigError("Could not verify an active user schedule")
            interval = answer.get("interval_seconds")
            if (answer.get("status") == "enabled" and answer.get("enabled") is True
                    and answer.get("auto_install") is True and type(interval) is int and interval == 6 * 60 * 60):
                return {"status": "enabled", "interval_seconds": interval}
        raise ConfigError("Unexpected scheduler response")
    except (OSError, ValueError) as exc:
        # Setup is complete. A missing user session must not make a local CLI unusable.
        warning = ("Richi is installed. Could not confirm automatic updates. "
                   "Run richi update auto status and retry with richi update auto enable --install.")
        print(warning, file=sys.stderr)
        return {"status": "unconfirmed", "warning": warning, "error": str(exc)}


def _connect(console, args, agent, hooks, mcp=None):
    setup = [console, "setup", "--yes"]
    if agent != "codex":
        setup += ["--agent", agent]
    if args.replace_skill:
        setup.append("--replace-skill")
    if args.no_path:
        setup.append("--no-path")
    help_text = None
    if hooks:
        # A pinned wheel or a previous installation can use an older launcher.
        help_text = _run([console, "setup", "--help"])
        if "--checkpoint-hooks" not in help_text:
            raise ConfigError("The selected release does not support --checkpoint-hooks. "
                              "Choose a release that lists this option in richi setup --help.")
        setup += ["--checkpoint-hooks", hooks]
    if mcp:
        if help_text is None:
            help_text = _run([console, "setup", "--help"])
        if "--mcp" not in help_text:
            raise ConfigError("The selected release does not support --mcp. "
                              "Choose a release that lists this option in richi setup --help.")
        setup += ["--mcp", mcp]
    result = json.loads(_run(setup))
    if result.get("agent_setup_problem"):
        if mcp == "off" and hooks == "off":
            label = "Checkpoint hooks and MCP server disabled."
        elif mcp == "off" and hooks not in ("remind", "once"):
            label = "MCP server disabled."
        else:
            label = "Checkpoint hooks disabled."
        raise ConfigError(label + " Agent setup needs repair: " + result["agent_setup_problem"])
    if hooks and result.get("checkpoint_hooks") != hooks:
        raise ConfigError("Setup did not confirm --checkpoint-hooks " + hooks +
                          ". Check richi setup --agent " + agent + " --status.")
    if mcp and result.get("mcp") != mcp:
        raise ConfigError("Setup did not confirm --mcp " + mcp +
                          ". Check richi setup --agent " + agent + " --status.")
    return result


def prepare_seed_console(prefix, site, version):
    """Start fresh installer seeds in the same isolated mode as upgraded releases."""
    from . import seed_switch

    console = prefix / "bin/richi"
    before = setup_files.snapshot(console)
    script = setup_files.contents(before)
    executable = str(prefix / "bin/python")
    if "\\" in executable or b"\nfrom richi_bootstrap import main\n" not in script:
        return
    # Only replace pip's known headers. In particular, never change the
    # interpreter selected by a custom wrapper or a version-specific path.
    headers = (
        f"#!{executable}\n",
        *(f"#!/bin/sh\n'''exec' {path} \"$0\" \"$@\"\n' '''\n"
          for path in (executable, f'"{executable}"')),
    )
    for header in headers:
        if script.startswith(header.encode()):
            isolated = seed_switch.isolated_header(prefix) + script[len(header.encode()):]
            break
    else:
        return

    # The switch verifies pip's RECORD before accepting the console. Preserve
    # every other row and both modes. A failed write leaves the seed creating.
    record = site / f"richi-{version}.dist-info/RECORD"
    metadata = setup_files.snapshot(record)
    rows = setup_files.contents(metadata).splitlines(keepends=True)
    name = b"../../../bin/richi,"
    matches = [i for i, row in enumerate(rows) if row.startswith(name)]
    if len(matches) != 1:
        return
    index = matches[0]
    old = name + ",".join(seed_switch.record_value(script)).encode()
    if rows[index].rstrip(b"\r\n") != old:
        return
    rows[index] = name + ",".join(seed_switch.record_value(isolated)).encode() + rows[index][len(old):]
    setup_files.replace(console, before, setup_files.file_value(isolated, before["mode"]))
    setup_files.replace(record, metadata, setup_files.file_value(b"".join(rows), metadata["mode"]))


def install(args):
    if args.version is not None:
        releases.version_tuple(args.version)
    if bool(args.wheel) != bool(args.manifest) or (args.wheel and args.version):
        raise ConfigError("Use --wheel with --manifest, or --version for an official release")
    if sys.platform not in {"darwin", "linux"} or sys.version_info < (3, 9):
        raise ConfigError("Richi requires macOS/Linux and Python 3.9 or later")
    try:
        import sqlite3
        import venv
        import ensurepip
    except ImportError as exc:
        raise ConfigError("Install Python with sqlite3, venv and ensurepip first (on Debian/Ubuntu: python3-venv)") from exc
    prefix = setup_files.safe_path(args.prefix or Path.home().resolve() / ".local/share/richi/venv")
    if prefix.is_symlink():
        raise ConfigError("Installation prefix must not be a symlink")
    if prefix.exists() and not prefix.is_dir():
        raise ConfigError("Installation prefix is not a directory")
    owner = _owner(prefix) if prefix.exists() else None
    agent = getattr(args, "agent", "codex")
    adapter = agent_adapters.get(agent)
    profile, instructions, skill = adapter.paths()
    hooks = getattr(args, "checkpoint_hooks", None)
    mcp = getattr(args, "mcp", None)
    setup_plan = {"prefix": str(prefix), "agent": agent, "scope": "user",
                  "runtime": "Fixed release; existing development settings are preserved",
                  "skills_directory": str(skill.parent),
                  "skill_name_selection": "Setup chooses the subdirectory for the selected release and its rollback target",
                  "instructions": str(instructions),
                  "shell_path": not args.no_path, "replace_existing_skill": args.replace_skill,
                  "database": "Existing stores and chat bindings are preserved; choose a workspace in your first chat"}
    policy = _update_plan(args, owner)
    if policy != "preserve":
        import richi_bootstrap
        _check_seed_root(richi_bootstrap.installation_root(prefix))
    setup_plan["auto_update"] = policy
    if owner and owner["phase"] == "creating":
        setup_plan["settings"] = ("This retry creates a new environment. The update mode in this plan applies. "
                                  "Use --no-auto-update to keep updates off.")
    if policy == "preserve":
        setup_plan["settings"] = _PRESERVE
        if not args.wheel:
            setup_plan["manual_update"] = _MANUAL_UPDATE
    if policy == "enable":
        setup_plan["schedule"] = ("Install stable releases every 6 hours using the user scheduler. "
                                  "Use --no-auto-update to opt out. Existing preferences are preserved.")
    build = managed_runtime.target() if not args.wheel else None
    if build:
        if not owner or owner["phase"] == "creating":
            setup_plan["private_python"] = build
        else:
            setup_plan["private_python"] = (
                "The installed updater may download a private Python, switch the original launcher "
                "and rebuild both releases, even when the Richi version is unchanged")
    if mcp is not None:
        if agent not in mcp_setup.AGENTS:
            raise ConfigError("MCP setup is unavailable for " + agent)
        mcp_detail = {
            "core": "Register richi mcp (compact core tool profile) in this agent's user MCP config.",
            "all": "Register richi mcp --tools all (every cataloged command as a tool) in this agent's user MCP config.",
            "off": "Skip MCP server registration or remove this agent's managed richi MCP entry.",
        }
        setup_plan.update(mcp=mcp, mcp_policy=mcp_detail[mcp],
                          mcp_settings=str(mcp_setup.settings_path(profile, agent, files=setup_files)))
    if agent in checkpoint_setup.EVENTS:
        # Preview must not fetch a release or invoke an existing installation.
        detail = {
            None: "Supported releases use remind for new connections and keep existing settings, including off.",
            "remind": "Send checkpoint reminders without extending a turn.",
            "once": "Allow one extra checkpoint review. This can cost another model call.",
            "off": "Skip checkpoint hooks or remove this agent's managed checkpoint hooks.",
        }
        setup_plan.update(checkpoint_hooks=hooks or "auto", checkpoint_policy=detail[hooks],
                          checkpoint_settings=str(profile / ("settings.json" if agent == "claude" else "hooks.json")))
        if owner:
            setup_plan["checkpoint_directory"] = str(profile / "richi")
            setup_plan["checkpoint_path_selection"] = (
                "Existing registrations keep their script paths. Preview exact changes with richi setup --agent "
                + agent + (" --checkpoint-hooks " + hooks if hooks else "") + " --dry-run.")
        elif hooks != "off":
            setup_plan["checkpoint_script"] = str(checkpoint_setup.script_path(profile, agent))
        if hooks != "off" and (hooks or not owner):
            setup_plan["checkpoint_trust"] = checkpoint_setup.permission_hint(agent)
    elif hooks:
        raise ConfigError("Checkpoint hooks are unavailable for " + agent)
    if args.dry_run:
        return dict(setup_plan, status="planned")
    if not _confirm(setup_plan, args.yes):
        return {"status": "cancelled"}
    prefix.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = setup_files.safe_path(prefix.parent / ("." + prefix.name + ".install.lock"))
    if lock.is_symlink():
        raise ConfigError("Installer lock cannot be a symlink")
    descriptor = os.open(str(lock), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigError("Another installer is running for this prefix; retry after it finishes") from exc
        locked_owner = _owner(prefix) if prefix.exists() else None
        if locked_owner != owner:
            raise ConfigError("Installation changed after preview. Retry installation")
        if owner and owner["phase"] in {"installed", "configured"}:
            console = prefix / "bin/richi"
            schedule = {"status": "preserved", "settings": _PRESERVE}
            if not args.wheel:
                update_args = [console, "update", "apply"]
                if args.version:
                    update_args += ["--version", args.version]
                # Seven bounded transfers and two builds (four commands
                # each) can exceed a single installation command's budget.
                update = json.loads(_run(update_args, timeout=2400))
                if update.get("status") not in {"updated", "already_current"}:
                    raise ConfigError("Update did not complete: " + str(update.get("status")) + ". Retry installation")
                if args.version and (update.get("current") or {}).get("version") != args.version:
                    raise ConfigError("Requested version is not active. Retry installation")
                if update["status"] == "updated":
                    schedule["notice"] = _MANUAL_UPDATE
            else:
                manifest = releases.validate_manifest(releases._json(Path(args.manifest).read_bytes()))
                releases.verify_wheel(Path(args.wheel), manifest)
                if owner.get("wheel_sha256") != manifest["wheel"]["sha256"]:
                    raise ConfigError("This prefix already holds a different wheel; use richi update apply or a new prefix")
            result = _connect(console, args, agent, hooks, mcp)
            _write(prefix / MARKER, dict(owner, phase="configured"))
            return dict(result, prefix=str(prefix), status="configured", auto_update=schedule)
        with tempfile.TemporaryDirectory(prefix="richi-install-") as temporary:
            if args.wheel:
                manifest = releases.validate_manifest(releases._json(Path(args.manifest).read_bytes()))
                wheel = releases.verify_wheel(Path(args.wheel).resolve(), manifest)
            else:
                release = releases.fetch_release(args.version)
                if release is None:
                    raise ConfigError("No stable release is published yet; no environment was installed")
                manifest = release["manifest"]
                wheel = releases.download_wheel(release, Path(temporary))
            from .installation import _compatible
            _compatible(manifest)
            owner, base_python = _create_seed(prefix, owner, manifest, managed=bool(build))
            _run([base_python, "-I", "-m", "venv", str(prefix)])
            python = prefix / "bin/python"
            if not args.wheel and not build:
                _run([python, "-I", "-m", "pip", "--isolated", "install", "--upgrade", "pip"])
            _run([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                  "--no-input", "install", "--no-index", "--no-deps", "--no-cache-dir", str(wheel)])
            # A pinned older wheel keeps the console its own launcher recognizes.
            _run([python, "-I", "-c", "import sys, richi_bootstrap; from pathlib import Path; "
                  "from richi_launcher import agent_setup, installer; "
                  "assert agent_setup.PROTOCOL == 1; assert richi_bootstrap.AGENT_SETUP_PROTOCOL == 1\n"
                  "if hasattr(installer, 'prepare_seed_console'):\n"
                  "    installer.prepare_seed_console(Path(sys.prefix), Path(richi_bootstrap.__file__).parent, sys.argv[1])",
                  manifest["version"]])
            owner = dict(owner, phase="installed")
            _write(prefix / MARKER, owner)
            result = _connect(prefix / "bin/richi", args, agent, hooks, mcp)
            _write(prefix / MARKER, dict(owner, phase="configured"))
            schedule = _schedule(python) if policy == "enable" else {"status": "off"}
            return dict(result, prefix=str(prefix), version=manifest["version"], status="configured",
                        auto_update=schedule)
    finally:
        os.close(descriptor)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install Richi and connect a supported agent (macOS/Linux, Python 3.9+)", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--yes", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    updates = parser.add_mutually_exclusive_group()
    updates.add_argument("--auto-update", dest="auto_update", action="store_true", default=None,
                         help="Install stable updates every 6 hours on first online setup (default with confirmation)")
    updates.add_argument("--no-auto-update", dest="auto_update", action="store_false",
                         help="Skip automatic updates on first setup (default with --yes, --version or --wheel)")
    parser.add_argument("--prefix", type=Path, help="Empty dedicated environment; default ~/.local/share/richi/venv")
    parser.add_argument("--version", help="Official stable X.Y.Z release; default latest")
    parser.add_argument("--agent", choices=tuple(agent_adapters.AGENTS), default="codex")
    parser.add_argument("--checkpoint-hooks", choices=("remind", "once", "off"),
                        help="Set checkpoint reminders for this agent. On supported releases, new connections "
                             "default to remind. Existing connections keep their mode. Once can add a model call.")
    parser.add_argument("--mcp", choices=("core", "all", "off"),
                        help="Register richi mcp in this agent's user MCP config (core, all, or off). "
                             "Defaults to off for new connections and keeps existing settings when omitted.")
    parser.add_argument("--replace-skill", action="store_true")
    parser.add_argument("--no-path", action="store_true")
    parser.add_argument("--wheel", type=Path, help="Offline wheel; requires its release manifest")
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args(argv)
    try:
        result = install(args)
        print(json.dumps(result, indent=2))
        checkpoint_setup.show_notice(result)
        return 0
    except (ConfigError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "recovery": "Existing instructions and stores are preserved. Resolve the reported conflict and rerun the same command."}), file=sys.stderr)
        return 1
