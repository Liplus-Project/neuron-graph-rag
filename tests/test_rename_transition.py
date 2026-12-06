"""Transition from the Neuron Graph RAG (NGR) names to Neuron Tickets Library (NTL), #361."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library import home_migration
from neuron_tickets_library.database_home import resolve_database
from neuron_tickets_library.storage import SQLiteStore
from neuron_tickets_library.tickets import TicketBoard, parse_ticket_id, ticket_id
from neuron_tickets_library.user_config import config_path, legacy_home, ntl_home, resolve_shared

MCP_AVAILABLE = importlib.util.find_spec("mcp") is not None


class LegacyEnvironmentTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def test_legacy_database_variable_is_read_only_when_the_new_one_is_unset(self) -> None:
        legacy = resolve_database(environ={"NGR_DATABASE": "~/old.db"}, home=self.home)
        self.assertEqual((legacy.path, legacy.source), (self.home / "old.db", "environment"))
        both = resolve_database(environ={"NGR_DATABASE": "~/old.db", "NTL_DATABASE": "~/new.db"},
                                home=self.home)
        self.assertEqual(both.path, self.home / "new.db")

    def test_legacy_shared_fields_fall_back_and_name_the_variable_read(self) -> None:
        self.assertEqual(resolve_shared(environ={"NGR_PORT": "9001"}, home=self.home).port, 9001)
        self.assertEqual(resolve_shared(environ={"NGR_PORT": "9001", "NTL_PORT": "9002"},
                                        home=self.home).port, 9002)
        with self.assertRaisesRegex(ValueError, "NGR_PORT must not be empty"):
            resolve_shared(environ={"NGR_PORT": " "}, home=self.home)

    @unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
    def test_legacy_bearer_token_is_a_fallback(self) -> None:
        from neuron_tickets_library_mcp.http_server import bearer_token_from_environment

        self.assertEqual(bearer_token_from_environment({"NGR_MCP_HTTP_BEARER_TOKEN": "old"}), "old")
        self.assertEqual(bearer_token_from_environment(
            {"NGR_MCP_HTTP_BEARER_TOKEN": "old", "NTL_MCP_HTTP_BEARER_TOKEN": "new"}), "new")
        self.assertEqual(bearer_token_from_environment({}), "")


class LegacyHomeMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.legacy = legacy_home(self.home)
        (self.legacy / "db").mkdir(parents=True)
        with sqlite3.connect(self.legacy / "db/knowledge.db") as connection:
            connection.execute("CREATE TABLE kept (value TEXT)")
            connection.execute("INSERT INTO kept VALUES ('legacy data')")
        connection.close()
        cache = self.legacy / "cache" / "shortlist.db"
        (self.legacy / "config.json").write_text(json.dumps({
            "port": 9100, "cuda_cache": str(cache), "cuda_e5_snapshot": "relative/e5",
            "cuda_v2_m3_snapshot": str(self.home / "elsewhere"),
        }), encoding="utf-8")

    def _stopped(self):
        return patch.object(home_migration, "_runtime_processes", return_value=False)

    def test_moves_once_rewrites_absolute_paths_and_keeps_data(self) -> None:
        original = (self.legacy / "config.json").read_bytes()
        with self._stopped() as processes:
            record = home_migration.migrate_legacy_home(self.home)
        processes.assert_called_once_with(legacy_only=True)
        self.assertEqual(record["status"], "complete")
        self.assertFalse(self.legacy.exists())
        with sqlite3.connect(ntl_home(self.home) / "db/knowledge.db") as connection:
            self.assertEqual(connection.execute("SELECT value FROM kept").fetchone()[0], "legacy data")
        connection.close()
        config = json.loads(config_path(self.home).read_text(encoding="utf-8"))
        self.assertEqual(config["cuda_cache"], str(ntl_home(self.home) / "cache" / "shortlist.db"))
        self.assertEqual(config["cuda_e5_snapshot"], "relative/e5")
        self.assertEqual(config["cuda_v2_m3_snapshot"], str(self.home / "elsewhere"))
        self.assertEqual(
            (ntl_home(self.home) / "backups/config.before-legacy-home-migration.json").read_bytes(), original)
        with self._stopped():
            self.assertIsNone(home_migration.migrate_legacy_home(self.home))

    def test_running_legacy_process_blocks_without_moving(self) -> None:
        with patch.object(home_migration, "_runtime_processes", return_value=True):
            with self.assertRaisesRegex(ValueError, "exit every NGR client"):
                home_migration.migrate_legacy_home(self.home)
        self.assertTrue((self.legacy / "db/knowledge.db").is_file())
        self.assertFalse((ntl_home(self.home) / "db").exists())

    def test_duplicate_entry_stops_and_preserves_both(self) -> None:
        ntl_home(self.home).mkdir()
        config_path(self.home).write_text("{}", encoding="utf-8")
        with self._stopped(), self.assertRaisesRegex(RuntimeError, "config.json"):
            home_migration.migrate_legacy_home(self.home)
        self.assertTrue((self.legacy / "config.json").is_file())
        self.assertEqual(config_path(self.home).read_text(encoding="utf-8"), "{}")

    def test_runtime_leftovers_on_both_sides_are_kept_aside(self) -> None:
        (self.legacy / "shared-local-mcp-8765.lock").write_text("old", encoding="utf-8")
        ntl_home(self.home).mkdir()
        (ntl_home(self.home) / "shared-local-mcp-8765.lock").write_text("new", encoding="utf-8")
        with self._stopped():
            home_migration.migrate_legacy_home(self.home)
        self.assertFalse(self.legacy.exists())
        self.assertEqual((ntl_home(self.home) / "legacy-runtime/shared-local-mcp-8765.lock")
                         .read_text(encoding="utf-8"), "old")
        self.assertEqual((ntl_home(self.home) / "shared-local-mcp-8765.lock").read_text(encoding="utf-8"), "new")

    def test_default_resolution_waits_for_the_move_but_explicit_paths_do_not(self) -> None:
        with self.assertRaisesRegex(ValueError, "has not moved"):
            resolve_database(environ={}, home=self.home)
        explicit = resolve_database("~/explicit.db", environ={}, home=self.home)
        self.assertEqual(explicit.source, "command_line")

    def test_completed_ngrdb_receipt_written_under_the_old_home_still_counts(self) -> None:
        source = self.home / ".ngrdb/knowledge.db"
        source.parent.mkdir()
        source.write_bytes(b"")
        (self.legacy / "home-migration.json").write_text(json.dumps({
            "status": "complete", "source": str(source.resolve()),
            "destination": str((self.legacy / "db/knowledge.db").resolve()),
        }), encoding="utf-8")
        with self._stopped():
            home_migration.migrate_legacy_home(self.home)
        self.assertTrue(home_migration.migration_completed(self.home))

    def test_explicit_migration_command_moves_the_legacy_home(self) -> None:
        with self._stopped():
            result = home_migration.migrate_home(home=self.home, confirm_stopped=True)
        self.assertEqual(result["status"], "complete")
        self.assertFalse(self.legacy.exists())

    def test_start_hook_skips_explicit_databases(self) -> None:
        with patch.object(home_migration, "legacy_home", return_value=self.legacy), \
                patch.object(home_migration, "migrate_legacy_home") as migrate, \
                patch.dict("os.environ", {}, clear=False):
            home_migration.migrate_legacy_home_on_start("explicit.db")
            migrate.assert_not_called()
            with patch.dict("os.environ", {"NTL_DATABASE": "", "NGR_DATABASE": ""}):
                home_migration.migrate_legacy_home_on_start(None)
            migrate.assert_called_once_with()


class TicketPrefixTest(unittest.TestCase):
    def test_new_ids_use_ntl_and_legacy_ids_still_resolve(self) -> None:
        self.assertEqual(ticket_id(7), "NTL-7")
        self.assertEqual(parse_ticket_id("NTL-7"), 7)
        self.assertEqual(parse_ticket_id("NGR-7"), 7)
        with SQLiteStore() as store:
            board = TicketBoard(store)
            board.create(title="first", body="b", writer="Lin")
            self.assertEqual(board.get("NGR-1")["ticket_id"], "NTL-1")

    def test_stored_legacy_references_are_rewritten_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "knowledge.db"
            with SQLiteStore(path) as store:
                board = TicketBoard(store)
                board.create(title="first", body="b", writer="Lin")
                board.create(title="second", body="see NTL-1, not XNTL-1", writer="Lin",
                             links=[{"link_type": "depends_on", "target_id": "NTL-1"}])
                # Reproduce a database written before the rename.
                connection = store.connection
                connection.execute("DROP TRIGGER ticket_revisions_no_update")
                for table, column in (("tickets", "body"), ("ticket_revisions", "body"),
                                      ("ticket_revisions", "links_json")):
                    connection.execute(f"UPDATE {table} SET {column} = replace({column}, 'NTL-', 'NGR-')")
                connection.execute("DELETE FROM store_migrations")
                connection.commit()
            with SQLiteStore(path) as store:
                second = TicketBoard(store).get("NGR-2")
                self.assertEqual(second["body"], "see NTL-1, not XNGR-1")
                self.assertEqual(second["links"],
                                 [{"link_type": "depends_on", "target_id": "NTL-1"}])
                with self.assertRaises(sqlite3.DatabaseError):
                    store.connection.execute("UPDATE ticket_revisions SET body = 'x'")
                store.connection.rollback()
            with SQLiteStore(path) as store:
                count = store.connection.execute("SELECT count(*) FROM store_migrations").fetchone()[0]
                self.assertEqual(count, 1)


class LegacyContractTest(unittest.TestCase):
    def test_judgment_graph_accepts_pre_rename_formats(self) -> None:
        with NeuronTicketsLibrary() as engine:
            exported = engine.judgments.export()
            self.assertEqual(exported["format"], "ntl-judgment-graph/v2")
            engine.judgments.import_graph({"format": "ngr-judgment-graph/v1", "judgments": []})
            engine.judgments.import_graph({**exported, "format": "ngr-judgment-graph/v2"})

    @unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
    def test_mcp_accepts_the_legacy_contract_version_and_answers_with_the_new_one(self) -> None:
        from mcp import types
        from neuron_tickets_library_mcp.server import (CONTRACT_VERSION, LEGACY_CONTRACT_VERSION,
                                                       FeedbackMCPAdapter)

        async def check(database: str) -> None:
            adapter = FeedbackMCPAdapter(database)
            try:
                result = await adapter.call_tool(None, types.CallToolRequestParams(
                    name="list_tickets", arguments={"contract_version": LEGACY_CONTRACT_VERSION}))
                self.assertFalse(result.is_error, result)
                self.assertEqual(result.structured_content["contract_version"], CONTRACT_VERSION)
                result = await adapter.call_tool(None, types.CallToolRequestParams(
                    name="list_tickets", arguments={"contract_version": "other/v1"}))
                self.assertTrue(result.is_error)
            finally:
                adapter.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(check(str(Path(directory) / "knowledge.db")))

    @unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
    def test_installed_manifest_from_before_the_rename_is_accepted(self) -> None:
        from neuron_tickets_library_mcp.verified_updates import InstalledBuild, installed_build

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package-manifest.json").write_text(json.dumps(
                {"schema": "ngr.windows-package/v1", "version": "0.4.1", "flavor": "cpu"}), encoding="utf-8")
            self.assertEqual(installed_build(root / "NTL.exe"), InstalledBuild("0.4.1", "cpu"))


@unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
class LegacyRegistrationTest(unittest.TestCase):
    def test_json_registration_replaces_the_legacy_entry(self) -> None:
        from neuron_tickets_library_mcp import native_registration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "desktop.json"
            path.write_text(json.dumps({"mcpServers": {"ngr-shared": {"command": "C:/old/NGR.exe"},
                                                       "other": {"command": "kept"}}}), encoding="utf-8")
            output = io.StringIO()
            with patch.object(native_registration, "ntl_home", return_value=root / ".ntl"), \
                    patch("builtins.input", return_value="y"), contextlib.redirect_stdout(output):
                native_registration.register_json("desktop", path)
            servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(servers, {"other": {"command": "kept"},
                                       "ntl-shared": {"command": sys.executable, "args": ["--shared"]}})
            self.assertIn("ngr-shared", output.getvalue())
            backup = next((root / ".ntl/backups/clients").iterdir())
            self.assertIn("ngr-shared", backup.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
