"""Recoverable migration of the legacy default database and the pre-rename ~/.ngr home."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Iterator

from .database_home import _check_database_integrity, _copy_database_without_overwrite
from .user_config import (PATH_FIELDS, atomic_json, config_path, legacy_home, ntl_home, read_config,
                          write_config)


# Process identities before (#361) and after the rename to Neuron Tickets Library.
CURRENT_PROCESS_NAMES = ("NTL.exe", "neuron-tickets-library-mcp")
CURRENT_PROCESS_MODULES = ("neuron_tickets_library_mcp",)
LEGACY_PROCESS_NAMES = ("NGR.exe", "neuron-graph-rag-mcp")
LEGACY_PROCESS_MODULES = ("neuron_graph_rag_mcp",)
LEGACY_HOME_RECEIPT = "legacy-home-migration.json"


def migration_completed(home: Path) -> bool:
    try:
        record = json.loads((ntl_home(home) / "home-migration.json").read_text(encoding="utf-8"))
        # A receipt written before #361 names ~/.ngr; migrate_legacy_home moved it here.
        destinations = {str((base / "db/knowledge.db").resolve()) for base in (ntl_home(home), legacy_home(home))}
        return (record.get("status") == "complete"
                and record.get("source") == str((home / ".ngrdb/knowledge.db").resolve())
                and record.get("destination") in destinations
                and (ntl_home(home) / "db/knowledge.db").is_file())
    except (OSError, ValueError, AttributeError):
        return False


def _runtime_processes(*, legacy_only: bool = False) -> bool:
    """Report whether an NGR (legacy) or NTL runtime process other than this one is running."""
    names = LEGACY_PROCESS_NAMES + (() if legacy_only else CURRENT_PROCESS_NAMES)
    modules = LEGACY_PROCESS_MODULES + (() if legacy_only else CURRENT_PROCESS_MODULES)
    if os.name == "nt":
        # Return only a boolean. Command lines may contain secrets.
        name_test = " -or ".join(f"$_.Name -eq '{name}'" for name in names if name.endswith(".exe"))
        script = ("$p=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { "
                  "$_.ProcessId -ne $env:_NTL_MIGRATOR_PID -and "
                  f"({name_test} -or $_.CommandLine -match '{'|'.join(modules)}') -and "
                  "$_.CommandLine -notmatch '--migrate-home|--version|--configure-clients' }; "
                  "if ($p) { 'running' } else { 'stopped' }")
        environment = dict(os.environ, _NTL_MIGRATOR_PID=str(os.getpid()))
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                env=environment, capture_output=True, text=True, timeout=20)
        if result.returncode != 0 or result.stdout.strip() not in ("running", "stopped"):
            raise RuntimeError("Could not verify that NGR / NTL processes have stopped")
        return result.stdout.strip() == "running"
    proc = Path("/proc")
    if not proc.is_dir():
        raise RuntimeError("Automatic process verification is unavailable on this platform")
    module_args = {module.encode() for module in modules}
    module_args |= {module.encode() + b".tray_controller" for module in modules}
    for item in proc.iterdir():
        if not item.name.isdecimal() or int(item.name) == os.getpid():
            continue
        try:
            args = (item / "cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            continue
        except PermissionError as error:
            raise RuntimeError("Could not inspect processes before migration") from error
        if (module_args.intersection(args)
                or any(Path(os.fsdecode(arg)).name in names for arg in args if arg)):
            return True
    return False


def migrate_legacy_home(home: str | Path | None = None) -> dict | None:
    """Move the pre-#361 ~/.ngr home to ~/.ntl once; None when there is nothing to move.

    Only legacy (NGR) processes can hold ~/.ngr open, so only they block the move.
    Entries are renamed one at a time, never copied or deleted, so an interrupted
    move resumes at the next start; an entry present on both sides stops the move
    and both copies are preserved. Absolute config paths inside ~/.ngr are rewritten.
    """
    root = (Path.home() if home is None else Path(home)).resolve()
    source, target = legacy_home(root), ntl_home(root)
    if not source.is_dir():
        return None
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        lock = _exclusive_file(target / "legacy-home-migration.lock")
        lock.__enter__()
    except OSError as error:
        raise ValueError("Another process is moving ~/.ngr to ~/.ntl; retry shortly") from error
    try:
        if not source.is_dir():
            return None
        if _runtime_processes(legacy_only=True):
            raise ValueError("Legacy ~/.ngr must move to ~/.ntl: exit every NGR client and the old NGR tray, "
                             "then restart or run --migrate-home --confirm-stopped")
        receipt = target / LEGACY_HOME_RECEIPT
        try:
            record = json.loads(receipt.read_text(encoding="utf-8"))
        except FileNotFoundError:
            record = {"status": "planned", "source": str(source), "destination": str(target), "moved": []}
        except (OSError, ValueError) as error:
            raise RuntimeError("Legacy home migration receipt is unreadable; preserve ~/.ngr and ~/.ntl") from error
        entries = sorted(source.iterdir(), key=lambda path: path.name)
        runtime = target / "legacy-runtime"
        for entry in list(entries):
            # Locks and logs of stopped legacy runtimes may already exist under ~/.ntl.
            if (entry.name.startswith("shared-local-mcp-") or entry.suffix == ".lock") and (target / entry.name).exists():
                runtime.mkdir(mode=0o700, exist_ok=True)
                os.replace(entry, runtime / entry.name)
                entries.remove(entry)
        conflicts = [entry.name for entry in entries if (target / entry.name).exists()
                     and entry.name not in record.get("moved", [])]
        if conflicts:
            raise RuntimeError("Both ~/.ngr and ~/.ntl hold " + ", ".join(conflicts)
                               + "; preserve both and resolve the duplicate before retrying")
        atomic_json(receipt, record)
        for entry in entries:
            try:
                os.replace(entry, target / entry.name)
            except OSError as error:
                raise RuntimeError(f"Could not move ~/.ngr/{entry.name}; exit NGR processes and retry") from error
            record["moved"].append(entry.name)
            atomic_json(receipt, record)
        _rewrite_legacy_config_paths(root)
        source.rmdir()
        record["status"] = "complete"
        atomic_json(receipt, record)
        return record
    finally:
        lock.__exit__(None, None, None)


def migrate_legacy_home_on_start(database: object = None) -> None:
    """Runtime entry points call this first: the one automatic move of ~/.ngr (#361).

    An explicit database (argument or environment) is user managed and does not
    need the default home, so it does not trigger the move.
    """
    explicit = database is not None or any(
        os.environ.get(name, "").strip() for name in ("NTL_DATABASE", "NGR_DATABASE"))
    if not explicit and legacy_home().is_dir():
        migrate_legacy_home()


def _rewrite_legacy_config_paths(root: Path) -> None:
    path = config_path(root)
    if not path.is_file():
        return
    document = read_config(root)
    old, new = str(legacy_home(root)), str(ntl_home(root))
    changed = dict(document)
    for name in PATH_FIELDS:
        value = document.get(name)
        if isinstance(value, str) and (value == old or value.startswith((old + "/", old + "\\"))):
            changed[name] = new + value[len(old):]
    if changed != document:
        backup = ntl_home(root) / "backups/config.before-legacy-home-migration.json"
        backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not backup.exists():
            backup.write_bytes(path.read_bytes())
        write_config(changed, home=root)


@contextmanager
def _exclusive_file(path: Path) -> Iterator[None]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if stream.seek(0, 2) == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _logical_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        for row in connection.iterdump():
            digest.update(row.encode("utf-8") + b"\n")
    return digest.hexdigest()


def migrate_home(*, home: str | Path | None = None, confirm_stopped: bool = False) -> dict:
    root = (Path.home() if home is None else Path(home)).resolve()
    if not confirm_stopped:
        raise ValueError("Exit every NGR / NTL client and tray, then pass --confirm-stopped")
    if _runtime_processes():
        raise RuntimeError("NGR / NTL processes are running; exit all clients and the tray before migration")
    moved = migrate_legacy_home(root)
    if moved is not None and not (root / ".ngrdb/knowledge.db").is_file():
        return moved
    document = read_config(root)
    if "database" in document or any(os.environ.get(name, "").strip()
                                     for name in ("NTL_DATABASE", "NGR_DATABASE")):
        raise ValueError("Explicit databases are user managed; clear the override before default-home migration")
    source = root / ".ngrdb/knowledge.db"
    target = ntl_home(root) / "db/knowledge.db"
    backup = ntl_home(root) / "backups/legacy-knowledge.db"
    receipt = ntl_home(root) / "home-migration.json"
    if migration_completed(root):
        (ntl_home(root) / "home-migration.pending").unlink(missing_ok=True)
        return {"status": "complete", "destination": str(target), "backup": str(backup)}
    if not source.is_file():
        raise FileNotFoundError("Legacy default database was not found")
    with ExitStack() as stack:
        stack.enter_context(_exclusive_file(ntl_home(root) / "home-migration.lock"))
        pending = ntl_home(root) / "home-migration.pending"
        pending.touch()
        # Cover both old startup locks and the new runtime lock directory.
        for directory in (root / ".ngrdb", ntl_home(root)):
            for lock in sorted(directory.glob("shared-local-mcp-*.lock")):
                stack.enter_context(_exclusive_file(lock))
        if _runtime_processes():
            raise RuntimeError("NGR / NTL restarted during migration preparation; stop clients and retry")
        writer = stack.enter_context(closing(sqlite3.connect(source, timeout=0)))
        writer.execute("BEGIN IMMEDIATE")
        try:
            signature = _logical_digest(source)
            if receipt.exists():
                record = json.loads(receipt.read_text(encoding="utf-8"))
                if (record.get("source") != str(source) or record.get("destination") != str(target)
                        or record.get("backup") != str(backup) or record.get("source_digest") != signature
                        or record.get("status") not in ("planned", "copied")
                        or record.get("config") != document
                        or (record.get("status") == "copied" and (
                            record.get("destination_digest") != _digest(target)
                            or record.get("backup_digest") != _digest(backup)))):
                    raise RuntimeError("Migration recovery conflicts with current data or configuration; preserve all files and inspect backups")
            else:
                if target.exists() or backup.exists():
                    raise FileExistsError("Unrecorded migration output already exists")
                record = {"status": "planned", "source": str(source), "destination": str(target),
                          "backup": str(backup), "source_digest": signature, "config": document}
                atomic_json(receipt, record)
            for output in (backup, target):
                output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not output.exists():
                    _copy_database_without_overwrite(source if output == backup else backup, output)
                _check_database_integrity(output)
                if _logical_digest(output) != signature:
                    raise RuntimeError("Migration output differs from the stopped source; preserve files and inspect backups")
            record.update(status="copied", destination_digest=_digest(target), backup_digest=_digest(backup))
            atomic_json(receipt, record)
            if _runtime_processes():
                raise RuntimeError("NGR / NTL restarted before configuration cutover; stop clients and retry")
            old_config = config_path(root)
            config_backup = ntl_home(root) / "backups/config.before-home-migration.json"
            if old_config.is_file() and not config_backup.exists():
                # Non-overwriting copy also protects against a concurrent backup publisher.
                with config_backup.open("xb") as stream:
                    stream.write(old_config.read_bytes())
            write_config(document, home=root)
            record["status"] = "complete"
            atomic_json(receipt, record)
            pending.unlink()
            return record
        finally:
            writer.rollback()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Move the stopped legacy ~/.ngr home and ~/.ngrdb database to ~/.ntl")
    parser.add_argument("--confirm-stopped", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = migrate_home(confirm_stopped=args.confirm_stopped)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        parser.exit(2, "NTL migration stopped. Existing data and backups are retained; resolve conflicts and retry.\n")
    if "backup" in result:
        print(f"Migration complete: {result['destination']}; recovery backup: {result['backup']}")
    else:
        print(f"Migration complete: {result['destination']}")


if __name__ == "__main__":
    main()
