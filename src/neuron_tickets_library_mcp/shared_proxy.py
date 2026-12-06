"""Start one loopback NTL service on demand and bridge stdio MCP clients to it."""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx2 as httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server

from neuron_tickets_library.database_home import DatabaseResolution, prepare_database
from neuron_tickets_library.home_migration import migrate_legacy_home_on_start
from neuron_tickets_library.user_config import config_path, ntl_home, require_home_available, resolve_shared

from .http_server import DEFAULT_PORT, TOKEN_ENV, _validate_bearer_token, bearer_token_from_environment
from .package_version import application_version


SERVICE_MARKER = "neuron-tickets-library-shared-local-mcp/v1"
START_TIMEOUT = 20.0
TRAY_CONFIG_ENV = "_NTL_MCP_TRAY_CONFIG"
TRAY_LOG_ENV = "_NTL_MCP_TRAY_LOG"


def _entry_command(*arguments: str) -> list[str]:
    """Use the same executable for child roles in a frozen onedir build."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    if arguments and arguments[0] == "--tray-controller":
        return [sys.executable, "-m", "neuron_tickets_library_mcp.tray_controller", *arguments[1:]]
    return [sys.executable, "-m", "neuron_tickets_library_mcp", *arguments]


@contextmanager
def _startup_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _probe(port: int, token: str, database: Path, config: dict[str, Any] | None) -> int | None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/_ntl/identity", headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        body = response.read(8192)
    except OSError as error:
        if getattr(error, "errno", None) in (errno.ECONNREFUSED, 10061):
            return None
        if isinstance(error, TimeoutError):
            with socket.socket() as candidate:
                try:
                    candidate.bind(("127.0.0.1", port))
                except OSError:
                    pass
                else:
                    return None
        raise RuntimeError(f"port {port} is occupied or unresponsive: {type(error).__name__}") from error
    finally:
        connection.close()
    if response.status == 401:
        raise RuntimeError(f"port {port} rejected the shared MCP token")
    if response.status != 200:
        raise RuntimeError(f"port {port} is occupied by an incompatible service (HTTP {response.status})")
    try:
        identity = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise RuntimeError(f"port {port} returned an invalid service identity") from error
    if not isinstance(identity, dict) or identity.get("service") != SERVICE_MARKER:
        raise RuntimeError(f"port {port} is occupied by a different service")
    if identity.get("database") != str(database) or (config is not None and identity.get("config") != config):
        raise RuntimeError(f"port {port} has a different NTL database, CUDA or feedback configuration")
    pid = identity.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError(f"port {port} returned an invalid service identity")
    return pid


def _wait_process_exit(pid: int, timeout: float) -> bool:
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel.WaitForSingleObject.restype = ctypes.c_uint32
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            if kernel.GetLastError() == 87:  # ERROR_INVALID_PARAMETER: process already exited
                return True
            raise OSError(f"cannot wait for shared MCP service process {pid}")
        try:
            return kernel.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            kernel.CloseHandle(handle)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            try:
                if stat.read_text(encoding="ascii").split()[2] == "Z":
                    return True
            except (OSError, IndexError):
                pass
        time.sleep(0.1)
    return False


def _launch_windows_detached(command: list[str], environment: dict[str, str],
                             *, kind: str) -> int:
    # WMI starts outside a client's kill-on-close Job Object. Keep credentials
    # in the inherited environment, never in the WMI command line.
    script = (
        "$startup=([wmiclass]'Win32_ProcessStartup').CreateInstance();"
        "$startup.EnvironmentVariables=@(Get-ChildItem Env: | "
        "ForEach-Object { $_.Name + '=' + $_.Value });"
        "$startup.ShowWindow=0;"
        "$result=Invoke-WmiMethod -Class Win32_Process -Name Create "
        "-ArgumentList @($env:_NTL_MCP_SERVICE_COMMAND,"
        "$env:_NTL_MCP_SERVICE_CWD,$startup) -ErrorAction Stop;"
        "Write-Output ($result.ReturnValue.ToString() + ':' + $result.ProcessId)"
    )
    environment["_NTL_MCP_SERVICE_COMMAND"] = subprocess.list2cmdline(command)
    environment["_NTL_MCP_SERVICE_CWD"] = os.getcwd()
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=environment, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=START_TIMEOUT, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Windows WMI {kind} launch failed with PowerShell code {result.returncode}")
    try:
        code_text, pid_text = result.stdout.strip().splitlines()[-1].split(":", 1)
        code, pid = int(code_text), int(pid_text)
    except (ValueError, IndexError) as error:
        raise RuntimeError(f"Windows WMI {kind} launch returned no status") from error
    if code != 0:
        raise RuntimeError(f"Windows WMI {kind} launch failed with code {code}")
    if pid <= 0:
        raise RuntimeError(f"Windows WMI {kind} launch returned an invalid process ID")
    return pid


def _start_service(args: argparse.Namespace, database: Path,
                   log_path: Path) -> subprocess.Popen[bytes] | None:
    command = _entry_command("--http", "--database", str(database), "--port", str(args.port))
    for name in ("cuda_cache", "cuda_e5_snapshot", "cuda_v2_m3_snapshot"):
        value = getattr(args, name)
        if value:
            command.extend(("--" + name.replace("_", "-"), str(Path(value).expanduser().resolve())))
    if args.cuda_device != 0:
        command.extend(("--cuda-device", str(args.cuda_device)))
    if os.name == "nt":
        environment = dict(os.environ)
        environment["_NTL_MCP_SERVICE_LOG"] = str(log_path)
        _launch_windows_detached(command, environment, kind="service")
        return None
    with log_path.open("ab") as log:
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=log, close_fds=True, start_new_session=True,
        )


def _state_dir() -> Path:
    return ntl_home()


def _paused_path(port: int) -> Path:
    return _state_dir() / f"shared-local-mcp-{port}.paused"


def _tray_fingerprint(args: argparse.Namespace, token: str, database: Path,
                      config: dict[str, Any]) -> str:
    value = json.dumps([args.port, str(database), config, token], sort_keys=True)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _ensure_tray(args: argparse.Namespace, token: str, database: Path,
                 config: dict[str, Any]) -> None:
    if os.name != "nt":
        return
    marker = _state_dir() / f"shared-local-mcp-{args.port}.tray.json"
    fingerprint = _tray_fingerprint(args, token, database, config)
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
        pid = record["pid"]
        if isinstance(pid, int) and pid > 0 and not _wait_process_exit(pid, 0):
            if record.get("fingerprint") != fingerprint:
                raise RuntimeError("tray controller has a different NTL configuration")
            return
    except (FileNotFoundError, ValueError, KeyError, TypeError, OSError):
        pass
    payload = {"port": args.port, "database": str(database), "config": config,
               "fingerprint": fingerprint,
               "legacy_marker_alias": getattr(args, "legacy_marker_alias", False)}
    log_path = _state_dir() / f"shared-local-mcp-{args.port}.tray.log"
    environment = dict(os.environ)
    environment[TRAY_CONFIG_ENV] = json.dumps(payload)
    environment[TRAY_LOG_ENV] = str(log_path)
    launched_pid = _launch_windows_detached(
        _entry_command("--tray-controller"),
        environment, kind="tray controller",
    )
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            if record.get("fingerprint") == fingerprint and not _wait_process_exit(record["pid"], 0):
                return
        except (FileNotFoundError, ValueError, KeyError, TypeError, OSError):
            pass
        if _wait_process_exit(launched_pid, 0):
            raise RuntimeError(f"tray controller exited before readiness; see {log_path}")
        time.sleep(0.1)
    raise RuntimeError(f"tray controller did not become ready; see {log_path}")


def _ensure_service(args: argparse.Namespace, token: str, database: Path,
                    config: dict[str, Any], *, start_tray: bool = True) -> None:
    state_dir = _state_dir()
    lock_path = state_dir / f"shared-local-mcp-{args.port}.lock"
    log_path = state_dir / f"shared-local-mcp-{args.port}.log"
    with _startup_lock(lock_path):
        require_home_available()
        existing = _probe(args.port, token, database, config)
        if start_tray:
            _ensure_tray(args, token, database, config)
        if _paused_path(args.port).exists():
            raise RuntimeError("shared MCP is paused in the Windows tray; choose Resume there")
        if existing:
            return
        process = _start_service(args, database, log_path)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                raise RuntimeError(
                    f"shared MCP service exited with code {process.returncode}; see {log_path}"
                )
            if _probe(args.port, token, database, config):
                return
            time.sleep(0.1)
        raise RuntimeError(f"shared MCP service did not become ready; see {log_path}")


async def _run_proxy(port: int, token: str) -> None:
    url = f"http://127.0.0.1:{port}/mcp/"
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=None) as http_client:
        async with streamable_http_client(url, http_client=http_client,
                                          terminate_on_close=False) as (remote_read, remote_write):
            async with ClientSession(remote_read, remote_write) as remote:
                initialized = await remote.initialize()

                async def list_tools(_context: object, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
                    return await remote.list_tools(params=params)

                async def call_tool(_context: object, params: types.CallToolRequestParams) -> types.CallToolResult:
                    return await remote.call_tool(params.name, params.arguments)

                server: Server[Any] = Server(
                    "neuron-tickets-library", version=application_version(),
                    on_list_tools=list_tools, on_call_tool=call_tool,
                )
                async with stdio_server() as (read_stream, write_stream):
                    await server.run(
                        read_stream, write_stream,
                        InitializationOptions(
                            server_name="neuron-tickets-library", server_version=application_version(),
                            capabilities=server.get_capabilities(
                                notification_options=NotificationOptions(), experimental_capabilities={}
                            ),
                            instructions=initialized.instructions,
                        ),
                    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Connect stdio MCP to an on-demand shared NTL service")
    parser.add_argument("--database", help="SQLite path (default: central config or ~/.ntl/db/knowledge.db)")
    parser.add_argument("--port", type=int)
    parser.add_argument("--cuda-cache")
    parser.add_argument("--cuda-e5-snapshot")
    parser.add_argument("--cuda-v2-m3-snapshot")
    parser.add_argument("--cuda-device", type=int)
    args = parser.parse_args(argv)
    token = bearer_token_from_environment()
    try:
        _validate_bearer_token(token)
        # Move a pre-rename ~/.ngr home first, so config_path() below sees ~/.ntl.
        migrate_legacy_home_on_start(args.database)
        args.legacy_marker_alias = args.database is not None and not config_path().exists()
        resolved = resolve_shared(args)
        prepare_database(DatabaseResolution(resolved.database, resolved.database_source))
        resolved.apply(args)
        if not 1 <= args.port <= 65535:
            raise ValueError("--port must be from 1 through 65535")
        if args.cuda_device < 0:
            raise ValueError("--cuda-device must be non-negative")
        cuda_paths = (args.cuda_cache, args.cuda_e5_snapshot, args.cuda_v2_m3_snapshot)
        if any(cuda_paths) and not all(cuda_paths):
            raise ValueError("CUDA requires all three --cuda path options")
        if not any(cuda_paths) and args.cuda_device != 0:
            raise ValueError("--cuda-device requires CUDA path options")
        database = resolved.database
        config: dict[str, Any] = {}
        if all(cuda_paths):
            config = {
                "cuda_cache": str(Path(args.cuda_cache).expanduser().resolve()),
                "cuda_e5_snapshot": str(Path(args.cuda_e5_snapshot).expanduser().resolve()),
                "cuda_v2_m3_snapshot": str(Path(args.cuda_v2_m3_snapshot).expanduser().resolve()),
                "cuda_device": args.cuda_device,
            }
        config.update(resolved.feedback_identity())
        _ensure_service(args, token, database, config)
        asyncio.run(_run_proxy(args.port, token))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(2, f"NTL shared MCP: {error}\n")


def stop_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Stop the shared local NTL MCP service")
    parser.add_argument("--database", help="SQLite path used by the service")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    token = bearer_token_from_environment()
    try:
        _validate_bearer_token(token)
        migrate_legacy_home_on_start(args.database)
        resolved = resolve_shared(args)
        resolved.apply(args)
        if not 1 <= args.port <= 65535:
            raise ValueError("--port must be from 1 through 65535")
        database = resolved.database
        with _startup_lock(_state_dir() / f"shared-local-mcp-{args.port}.lock"):
            _stop_service(args.port, token, database)
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(2, f"NTL shared MCP: {error}\n")


def _stop_service(port: int, token: str, database: Path) -> None:
    pid = _probe(port, token, database, None)
    if pid is None:
        raise RuntimeError("shared MCP service is not running")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", "/_ntl/stop", headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        response.read()
        if response.status != 200:
            raise RuntimeError(f"stop request failed (HTTP {response.status})")
    finally:
        connection.close()
    if not _wait_process_exit(pid, START_TIMEOUT):
        raise RuntimeError("shared MCP service did not stop within 20 seconds")


if __name__ == "__main__":
    main()
