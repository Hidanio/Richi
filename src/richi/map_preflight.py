"""Check a selected dev map with the schema rules of the code that will open the store."""
from contextlib import closing
import os
from pathlib import Path
import subprocess

from richi_launcher.config import ConfigError
from richi_launcher.runtime import lease_fds, preflight as launcher_preflight, runtime_command


ACK = "richi-map-preflight-ok"


def check_database(database):
    from . import graph, memory
    with memory.database_guard(database), closing(memory.connect(Path(database), readonly=True)) as conn:
        memory.backend(conn)
        graph.require_v2(conn, memory)
    print(ACK)
    return 0


def preflight(runtime, database, config_file=None):
    # Older dev checkouts have no private _preflight operation. Release maps
    # and those checkouts keep the check provided by their installed launcher.
    if runtime.mode != "dev" or not (runtime.package / "map_preflight.py").is_file():
        return launcher_preflight(runtime, database, config_file=config_file)
    # The launcher's serve action imports the *selected* map, in a fresh
    # process. Its old preflight action has a fixed schema 2/3 allowlist.
    command = runtime_command(runtime, ["_preflight", database], action="serve")
    env = os.environ.copy()
    if config_file is not None:
        env["RICHI_CONFIG"] = str(config_file)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15,
                                env=env, pass_fds=lease_fds())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError("Runtime preflight failed: " + str(exc)) from exc
    if result.returncode or result.stdout.strip() != ACK:
        detail = (result.stderr or result.stdout)[-2000:].strip() or "missing acknowledgment"
        raise ConfigError("Runtime preflight failed: " + detail)
    return True
