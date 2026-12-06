from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library.cli import list_tickets, main


class ListTicketsCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.database = Path(self._dir.name) / "knowledge.db"
        # Keep the engine open, like a running shared server holding the WAL database.
        self.engine = NeuronTicketsLibrary(self.database)
        board = self.engine.tickets
        board.create(title="due memo", body="secret body", writer="Lin", review_by="2026-12-01", owner="Lay")
        board.create(title="later memo", body="b", writer="Lin", review_by="2027-01-01")
        board.create(title="no date", body="b", writer="Lin", repository="Liplus-Project/neuron-tickets-library")
        board.create(title="archived due", body="b", writer="Lin", review_by="2026-11-01", state="archived")

    def tearDown(self) -> None:
        self.engine.close()
        self._dir.cleanup()

    def _cli(self, *arguments: str) -> dict:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(main(["list-tickets", "--database", str(self.database), *arguments]), 0)
        return json.loads(stdout.getvalue())

    def test_matches_mcp_listing_for_due_filter(self) -> None:
        filters = {"due": True, "as_of": "2026-12-06", "sort": "review_by"}
        result = self._cli("--due", "--as-of", "2026-12-06", "--sort", "review_by")
        expected = self.engine.tickets.list(**filters)
        self.assertEqual({k: result[k] for k in expected}, expected)
        self.assertEqual([t["title"] for t in result["tickets"]], ["due memo"])
        self.assertEqual(set(result["tickets"][0]), {"ticket_id", "title", "state", "review_by", "owner"})
        self.assertNotIn("secret body", json.dumps(result))

    def test_state_owner_repository_filters_pass_through(self) -> None:
        self.assertEqual([t["title"] for t in self._cli("--state", "all", "--due", "--as-of", "2026-12-06")["tickets"]],
                         ["archived due", "due memo"])
        self.assertEqual([t["title"] for t in self._cli("--owner", "Lay")["tickets"]], ["due memo"])
        self.assertEqual(
            [t["title"] for t in self._cli("--repository", "Liplus-Project/neuron-tickets-library")["tickets"]],
            ["no date"],
        )

    def test_read_only_does_not_modify_database(self) -> None:
        before = self.engine.tickets.list(state="all")
        list_tickets(self.database)
        self.assertEqual(self.engine.tickets.list(state="all"), before)
        with self.assertRaises(FileNotFoundError):
            list_tickets(Path(self._dir.name) / "missing.db")
        self.assertFalse((Path(self._dir.name) / "missing.db").exists())

    def test_invalid_filter_is_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            main(["list-tickets", "--database", str(self.database), "--as-of", "2026-12-06"])
        self.assertEqual(raised.exception.code, 2)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "MCP extra not installed")
    def test_exe_entry_passthrough(self) -> None:
        stdout = io.StringIO()
        argv = ["NTL.exe", "--list-tickets", "--database", str(self.database), "--due", "--as-of", "2026-12-06"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(stdout),                 self.assertRaises(SystemExit) as raised:
            runpy.run_module("neuron_tickets_library_mcp.__main__", run_name="__main__")
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual([t["title"] for t in json.loads(stdout.getvalue())["tickets"]], ["due memo"])

if __name__ == "__main__":
    unittest.main()
