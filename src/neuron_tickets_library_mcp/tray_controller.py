"""Per-user Windows notification-area control for the shared MCP service.

The process is launched outside MCP clients' Job Objects by shared_proxy.
Win32 APIs are loaded only in this process; importing the module is portable.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .shared_proxy import (
    TRAY_CONFIG_ENV, TRAY_LOG_ENV, _ensure_service, _paused_path, _probe, _startup_lock,
    _state_dir, _stop_service,
)
from .http_server import TOKEN_ENV, _validate_bearer_token, bearer_token_from_environment
from .verified_updates import (DownloadCancelled, UpdateError, check_for_update,
                               download_candidate, installed_build)
from neuron_tickets_library.user_config import resolve_shared


@contextmanager
def _tray_icon() -> Iterator[int]:
    """Own a file-loaded HICON for the duration of notification-area use."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                  wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    # __file__ resolves beside collected package data in PyInstaller as well.
    path = Path(__file__).resolve().parent / "assets" / "ntl.ico"
    handle = user32.LoadImageW(None, str(path), 1, user32.GetSystemMetrics(49),
                               user32.GetSystemMetrics(50), 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        user32.DestroyIcon(handle)


def _pause(args: argparse.Namespace, token: str, database: Path) -> None:
    with _startup_lock(_state_dir() / f"shared-local-mcp-{args.port}.lock"):
        _paused_path(args.port).touch()
        if _probe(args.port, token, database, None) is not None:
            _stop_service(args.port, token, database)


def _resume(args: argparse.Namespace, token: str, database: Path,
            config: dict[str, Any]) -> None:
    with _startup_lock(_state_dir() / f"shared-local-mcp-{args.port}.lock"):
        _paused_path(args.port).unlink(missing_ok=True)
    try:
        _ensure_service(args, token, database, config, start_tray=False)
    except (RuntimeError, OSError):
        with _startup_lock(_state_dir() / f"shared-local-mcp-{args.port}.lock"):
            _paused_path(args.port).touch()
        raise


def _exit(args: argparse.Namespace, token: str, database: Path) -> None:
    # Exiting closes both the controller and its service. The next MCP
    # connection is allowed to start a fresh pair.
    with _startup_lock(_state_dir() / f"shared-local-mcp-{args.port}.lock"):
        _paused_path(args.port).touch()
        if _probe(args.port, token, database, None) is not None:
            _stop_service(args.port, token, database)
        _paused_path(args.port).unlink(missing_ok=True)


def _run_tray(args: argparse.Namespace, token: str, database: Path,
              config: dict[str, Any], marker: Path, fingerprint: str) -> None:
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
                    ("uTimeoutOrVersion", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                      wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                      wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT,
                                   ctypes.c_size_t, wintypes.LPCWSTR]
    user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                      ctypes.c_void_p]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                   wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR,
                                   wintypes.LPCWSTR, wintypes.UINT]
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM]
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]

    WM_TRAY = 0x8001
    WM_TIMER = 0x0113
    WM_DESTROY = 0x0002
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202
    WM_CONTEXTMENU = 0x007B
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16
    MF_STRING, MF_GRAYED, MF_CHECKED = 0, 1, 8
    TPM_RETURNCMD, TPM_RIGHTBUTTON = 0x100, 2
    state = {"text": "Starting", "exit": False}
    update_settings = _state_dir() / "update-settings.json"
    try:
        checks_enabled = json.loads(update_settings.read_text(encoding="utf-8")).get("enabled") is not False
    except (OSError, ValueError, AttributeError):
        checks_enabled = True
    updates: dict[str, Any] = {
        "enabled": checks_enabled, "candidate": None, "busy": False,
        "cancel": None, "last_check": 0.0, "message": "Not checked",
        "notice": None, "balloon": None,
    }
    try:
        build = installed_build()
    except UpdateError:
        build = None
    icon = NOTIFYICONDATAW()
    icon.cbSize = ctypes.sizeof(icon)
    icon.uID = 1
    icon.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    icon.uCallbackMessage = WM_TRAY

    def status() -> str:
        paused = _paused_path(args.port).exists()
        try:
            running = _probe(args.port, token, database, config) is not None
        except (RuntimeError, OSError):
            return "Unavailable"
        if paused:
            return "Stopping" if running else "Stopped"
        return "Running" if running else "Unavailable"

    def refresh() -> None:
        current = status()
        if current != state["text"]:
            state["text"] = current
            icon.szTip = f"NTL shared MCP - {current}"
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(icon))
        if updates["balloon"]:
            icon.uFlags |= NIF_INFO
            icon.szInfoTitle = "NTL update available"
            icon.szInfo = updates["balloon"]
            icon.dwInfoFlags = 1
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(icon))
            icon.uFlags &= ~NIF_INFO
            updates["balloon"] = None

    def check_updates(manual: bool = False) -> None:
        if updates["busy"]:
            return
        updates["busy"] = True
        updates["last_check"] = time.monotonic()
        updates["message"] = "Checking..."

        def work() -> None:
            try:
                candidate = check_for_update(build)
                if candidate is not None and candidate != updates["candidate"]:
                    updates["balloon"] = (f"Version {candidate.version} is available. "
                                          "Open the NTL tray to review it.")
                updates["candidate"] = candidate
                updates["message"] = (f"Version {candidate.version} available" if candidate
                                      else "No compatible update")
            except UpdateError as error:
                updates["candidate"] = None
                updates["message"] = "Check unavailable"
                if manual:
                    updates["notice"] = str(error)
            finally:
                updates["busy"] = False

        threading.Thread(target=work, name="ntl-update-check", daemon=True).start()

    def download_update(hwnd: int) -> None:
        candidate = updates["candidate"]
        if updates["busy"] or candidate is None:
            return
        answer = user32.MessageBoxW(
            hwnd, f"Download {candidate.filename}?\n\nThis installer is unsigned. NTL will verify its "
            "size and SHA-256, but will not run it automatically.",
            "NTL update", 0x24)  # MB_YESNO | MB_ICONQUESTION
        if answer != 6:
            return
        cancel = threading.Event()
        updates["busy"] = True
        updates["cancel"] = cancel
        updates["message"] = "Downloading (select Cancel to stop)"

        def work() -> None:
            try:
                path = download_candidate(candidate, _state_dir() / "updates", cancel)
                updates["message"] = "Verified download ready"
                updates["notice"] = (f"Verified installer saved to:\n{path}\n\n"
                                     f"Review the release before running this unsigned installer:\n"
                                     f"{candidate.release_url}")
            except DownloadCancelled:
                updates["message"] = "Download cancelled"
            except UpdateError as error:
                updates["message"] = "Download failed"
                updates["notice"] = str(error)
            finally:
                updates["cancel"] = None
                updates["busy"] = False

        threading.Thread(target=work, name="ntl-update-download", daemon=True).start()

    def menu(hwnd: int) -> None:
        refresh()
        handle = user32.CreatePopupMenu()
        user32.AppendMenuW(handle, MF_STRING | MF_GRAYED, 0, f"NTL: {state['text']}")
        user32.AppendMenuW(handle, MF_STRING | (MF_GRAYED if state["text"] == "Stopped" else 0),
                           1, "Stop and release GPU")
        user32.AppendMenuW(handle, MF_STRING | (0 if state["text"] == "Stopped" else MF_GRAYED),
                           2, "Resume")
        version_text = build.version if build is not None else "unknown"
        flavor_text = build.flavor if build is not None else None
        user32.AppendMenuW(handle, MF_STRING | MF_GRAYED, 0,
                           f"Version: {version_text} ({flavor_text or 'source'})")
        user32.AppendMenuW(handle, MF_STRING | MF_GRAYED, 0, updates["message"])
        user32.AppendMenuW(handle, MF_STRING | (MF_GRAYED if updates["busy"] else 0),
                           4, "Check for updates")
        user32.AppendMenuW(handle, MF_STRING | (0 if updates["enabled"] else MF_CHECKED),
                           5, "Disable automatic update checks")
        user32.AppendMenuW(handle, MF_STRING | (0 if updates["candidate"] and not updates["busy"] else MF_GRAYED),
                           6, "Download verified installer")
        user32.AppendMenuW(handle, MF_STRING | (0 if updates["busy"] and updates["cancel"] else MF_GRAYED),
                           7, "Cancel download")
        user32.AppendMenuW(handle, MF_STRING | (0 if updates["candidate"] else MF_GRAYED),
                           8, "Open release page")
        user32.AppendMenuW(handle, MF_STRING, 3, "Exit")
        point = POINT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.SetForegroundWindow(hwnd)
        choice = user32.TrackPopupMenu(handle, TPM_RETURNCMD | TPM_RIGHTBUTTON,
                                       point.x, point.y, 0, hwnd, None)
        user32.DestroyMenu(handle)
        try:
            if choice == 1:
                _pause(args, token, database)
            elif choice == 2:
                _resume(args, token, database, config)
            elif choice == 3:
                if updates["cancel"] is not None:
                    updates["cancel"].set()
                _exit(args, token, database)
                state["exit"] = True
                user32.DestroyWindow(hwnd)
            elif choice == 4:
                check_updates(manual=True)
            elif choice == 5:
                updates["enabled"] = not updates["enabled"]
                update_settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temp = update_settings.with_suffix(".tmp")
                temp.write_text(json.dumps({"enabled": updates["enabled"]}), encoding="utf-8")
                os.replace(temp, update_settings)
            elif choice == 6:
                download_update(hwnd)
            elif choice == 7 and updates["cancel"] is not None:
                updates["cancel"].set()
            elif choice == 8 and updates["candidate"] is not None:
                import webbrowser

                webbrowser.open(updates["candidate"].release_url)
        except (RuntimeError, OSError):
            user32.MessageBoxW(hwnd, "The operation failed. Check the NTL diagnostic log.",
                               "NTL shared MCP", 0x10)
        refresh()

    @WNDPROC
    def window_proc(hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_TRAY and lparam in (WM_RBUTTONUP, WM_LBUTTONUP, WM_CONTEXTMENU):
            menu(hwnd)
            return 0
        if message == WM_TIMER:
            refresh()
            if (updates["enabled"] and not updates["busy"] and build is not None
                    and build.flavor is not None
                    and time.monotonic() - updates["last_check"] >= 24 * 60 * 60):
                check_updates()
            if updates["notice"]:
                notice = updates["notice"]
                updates["notice"] = None
                user32.MessageBoxW(hwnd, notice, "NTL update", 0x40)
            return 0
        if message == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)

    class_name = f"NTLSharedMCPTray{args.port}"
    instance = kernel32.GetModuleHandleW(None)
    window_class = WNDCLASSW()
    window_class.lpfnWndProc = window_proc
    window_class.hInstance = instance
    window_class.lpszClassName = class_name
    with _tray_icon() as handle:
        icon.hIcon = handle
        registered = False
        hwnd = None
        added = False
        try:
            if not user32.RegisterClassW(ctypes.byref(window_class)):
                raise OSError("could not register NTL tray window")
            registered = True
            hwnd = user32.CreateWindowExW(0, class_name, "NTL shared MCP", 0,
                                          0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                raise OSError("could not create NTL tray window")
            icon.hWnd = hwnd
            icon.szTip = "NTL shared MCP - Starting"
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(icon)):
                raise OSError("could not add NTL tray icon")
            added = True
            marker.write_text(json.dumps({"pid": os.getpid(),
                                          "fingerprint": fingerprint}), encoding="utf-8")
            # Old explicit-DB integrations observe this marker. The runtime record stays
            # in .ntl; this temporary hard-link is removed when the controller exits.
            if getattr(args, "legacy_marker_alias", False):
                alias = Path.home() / ".ngrdb" / marker.name
                alias.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if alias.exists():
                    record = json.loads(alias.read_text(encoding="utf-8"))
                    from .shared_proxy import _wait_process_exit

                    if not _wait_process_exit(record["pid"], 0):
                        raise RuntimeError("Legacy tray marker is still active")
                    alias.unlink()
                os.link(marker, alias)
            refresh()
            user32.SetTimer(hwnd, 1, 3000, None)
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            if added:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(icon))
            if hwnd and user32.IsWindow(hwnd):
                user32.DestroyWindow(hwnd)
            if registered:
                user32.UnregisterClassW(class_name, instance)


def main() -> None:
    log_path = os.environ.pop(TRAY_LOG_ENV, None)
    try:
        _main()
    except Exception as error:
        if log_path:
            frames = traceback.extract_tb(error.__traceback__)
            last = next((frame for frame in reversed(frames)
                         if Path(frame.filename).name == "tray_controller.py"), frames[-1])
            location = f"{Path(last.filename).name}:{last.lineno}"
            code = getattr(error, "winerror", None) or getattr(error, "errno", None)
            suffix = f" (OS code {code})" if isinstance(code, int) else ""
            try:
                with Path(log_path).open("a", encoding="utf-8") as log:
                    log.write(f"{datetime.now(timezone.utc).isoformat()} tray startup failed: "
                              f"{type(error).__name__} at {location}{suffix}\n")
            except OSError:
                pass
        raise SystemExit(1) from None


def _main() -> None:
    if os.name != "nt":
        raise SystemExit("NTL tray controller requires Windows")
    raw = os.environ.pop(TRAY_CONFIG_ENV, None)
    if raw is None:
        raise SystemExit("NTL tray controller must be started by shared MCP")
    payload = json.loads(raw)
    port = int(payload["port"])
    database = Path(payload["database"])
    config = payload["config"]
    token = bearer_token_from_environment()
    _validate_bearer_token(token)
    args = argparse.Namespace(port=port, cuda_device=config.get("cuda_device", 0),
                              legacy_marker_alias=payload.get("legacy_marker_alias", False),
                              cuda_cache=config.get("cuda_cache"),
                              cuda_e5_snapshot=config.get("cuda_e5_snapshot"),
                              cuda_v2_m3_snapshot=config.get("cuda_v2_m3_snapshot"))
    marker = _state_dir() / f"shared-local-mcp-{port}.tray.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        _run_tray(args, token, database, config, marker, payload["fingerprint"])
    finally:
        if args.legacy_marker_alias:
            alias = Path.home() / ".ngrdb" / marker.name
            try:
                if json.loads(alias.read_text(encoding="utf-8")).get("pid") == os.getpid():
                    alias.unlink(missing_ok=True)
            except (FileNotFoundError, ValueError, OSError):
                pass
        try:
            if json.loads(marker.read_text(encoding="utf-8")).get("pid") == os.getpid():
                marker.unlink(missing_ok=True)
        except (FileNotFoundError, ValueError, OSError):
            pass


def action_main(argv: list[str] | None = None) -> None:
    """CLI equivalent of tray actions, also used by unattended package smoke tests."""
    if os.name != "nt":
        raise SystemExit("NTL tray actions require Windows")
    parser = argparse.ArgumentParser(description="Control the shared NTL tray service")
    parser.add_argument("action", choices=("stop", "resume", "exit"))
    parser.add_argument("--database")
    parser.add_argument("--port", type=int)
    parser.add_argument("--cuda-cache")
    parser.add_argument("--cuda-e5-snapshot")
    parser.add_argument("--cuda-v2-m3-snapshot")
    parser.add_argument("--cuda-device", type=int)
    args = parser.parse_args(argv)
    token = bearer_token_from_environment()
    try:
        _validate_bearer_token(token)
        resolved = resolve_shared(args)
        resolved.apply(args)
        database = resolved.database
        paths = (args.cuda_cache, args.cuda_e5_snapshot, args.cuda_v2_m3_snapshot)
        if any(paths) and not all(paths):
            raise ValueError("CUDA requires all three --cuda path options")
        config = {}
        if all(paths):
            config = {name: str(Path(getattr(args, name)).expanduser().resolve())
                      for name in ("cuda_cache", "cuda_e5_snapshot", "cuda_v2_m3_snapshot")}
            config["cuda_device"] = args.cuda_device
        config.update(resolved.feedback_identity())
        if args.action == "stop":
            _pause(args, token, database)
        elif args.action == "resume":
            _resume(args, token, database, config)
        else:
            _exit(args, token, database)
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
            user32.FindWindowW.restype = wintypes.HWND
            user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT,
                                            wintypes.WPARAM, wintypes.LPARAM)
            window = user32.FindWindowW(f"NTLSharedMCPTray{args.port}", None)
            if window:
                user32.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(2, f"NTL tray action: {error}\n")


if __name__ == "__main__":
    main()
