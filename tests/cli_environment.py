"""Synthetic terminal environment for CLI fixtures that do not test chats."""
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import time
from unittest.mock import patch
from urllib.parse import urlsplit

# richi map uses a port and the next ones.
from richi_launcher import maps


SCRUBBED_AGENT_VARS = frozenset({
    "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDECODE", "CURSOR_AGENT",
    "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_APP_DATA_DIR",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR",
})


def _ephemeral_start():
    """The first port the kernel may give to an outgoing connection."""
    try:
        return int(Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    if sys.platform == "darwin":
        try:
            result = subprocess.run(["/usr/sbin/sysctl", "-n", "net.inet.ip.portrange.first"],
                                    capture_output=True, text=True, timeout=5)
            return int(result.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return 32768


def _bindable(port):
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


_PORT_BAND = None


def _port_range():
    # Prefer the wider unprivileged interval on either side of the default
    # map's scan. Keep the usual 20000..32767 band on standard hosts.
    end = min(_ephemeral_start(), 32768)
    above = maps.DEFAULT_PORT + maps.PORT_RANGE
    if end - above < maps.DEFAULT_PORT - 1024:
        return 1024, min(end, maps.DEFAULT_PORT)
    return max(above, end - (32768 - 20000)), end


def partition_ports(slot, jobs):
    """Give each test process a disjoint range for map startup and handoff."""
    global _PORT_BAND
    floor, end = _port_range()
    width = (end - floor) // jobs
    if not 0 <= slot < jobs or width < maps.PORT_RANGE:
        raise ValueError("Invalid port partition")
    _PORT_BAND = (floor + slot * width, floor + (slot + 1) * width)


def free_port(span=maps.PORT_RANGE, *, allow_ephemeral=True):
    """An unused loopback port followed by span - 1 unused ones, below the ephemeral range.

    Map lookups then never reach a developer's real map. Inside the ephemeral
    range the kernel hands ports to outgoing connections, and a client probing a
    free port there can be given that very port and connect to itself; a map
    starting on it meanwhile cannot listen.
    """
    floor, end = _PORT_BAND or _port_range()
    for _attempt in range(200):
        if end - floor < span:
            break
        first = random.randrange(floor, end - span + 1)
        if all(_bindable(port) for port in range(first, first + span)):
            return first
    if _PORT_BAND or not allow_ephemeral:
        raise RuntimeError("No free test port range below the ephemeral ports")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def synthetic_port():
    """free_port() as an environment value, such as RICHI_PORT."""
    return str(free_port())


def map_get(port, path, *, health_timeout=2):
    """Read one response from a loopback map, including the runtime version header."""
    from contextlib import closing
    import http.client
    from richi import serve

    # Workers finish before the server sends headers. Allow time to receive
    # the server's timeout response, including a 503, without retrying the GET.
    timeouts = {
        "/api/health": health_timeout,
        "/api/graph": serve.GRAPH_WORKER_TIMEOUT + 5,
        "/api/git": serve.GIT_WORKER_TIMEOUT + 5,
    }
    timeout = timeouts[urlsplit(path).path]
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as client:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, response.getheader("Server"), response.read()


def stop_test_map(started, database):
    """Wait for a detached map to finish writing its disposable store before removing the directory."""
    pid = started["pid"]
    database = str(Path(database).resolve())
    port = urlsplit(started["url"]).port
    health = maps.read_health(port)
    active_pid = health["pid"] if maps.is_map(health) and health.get("database") == database else None
    if active_pid is not None:
        if database not in (maps.process_arguments(active_pid) or ()):
            raise AssertionError("Cannot verify the test store in the map's process arguments")
        # stop verifies the runner, its owner and its listening socket before signalling.
        if maps.stop(port, health).exited and active_pid == pid:
            return
    # A map already draining can have closed its listener and still be cleaning its files.
    # A zombie no longer has an argument vector and cannot write anything.
    deadline = time.monotonic() + 20
    for candidate in dict.fromkeys(p for p in (pid, active_pid) if p is not None):
        while database in (maps.process_arguments(candidate) or ()):
            if time.monotonic() >= deadline:
                raise AssertionError("Test map %d is still running for %s" % (candidate, database))
            time.sleep(0.05)


def cli_environment(directory, **overrides):
    """Avoid the caller's chat, workspace registry, configuration, runtime and agent profiles."""
    root = Path(directory).resolve() / "cli-home"
    # Claude Code exports CLAUDE_CONFIG_DIR and Antigravity exports ANTIGRAVITY_APP_DATA_DIR
    # into their shells; keeping them would aim setup/catalog fixtures at real profiles.
    # CLAUDECODE, CODEX_THREAD_ID, CURSOR_AGENT and ANTIGRAVITY_* would mark an agent shell.
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("RICHI_")
                   and key not in SCRUBBED_AGENT_VARS
                   and key != "ZDOTDIR"}
    environment.update(HOME=str(root), XDG_CONFIG_HOME=str(root / ".config"),
                       XDG_DATA_HOME=str(root / ".local" / "share"))
    environment.update(overrides)
    return environment


def isolate_cli(test, directory):
    """Keep in-process CLI calls within the fixture for the lifetime of this test."""
    environment = patch.dict(os.environ, cli_environment(directory), clear=True)
    environment.start()
    test.addCleanup(environment.stop)
