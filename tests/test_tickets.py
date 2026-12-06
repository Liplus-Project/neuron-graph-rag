from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library.storage import SQLiteStore
from neuron_tickets_library.tickets import PAGE_SIZE, TicketBoard, TicketError

ISSUE = "https://github.com/Liplus-Project/neuron-tickets-library/issues/351"


def _snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    tables = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
    ]
    return {
        table: sorted(
            (tuple(row) for row in connection.execute(f'SELECT * FROM "{table}"')), key=repr
        )
        for table in tables
    }


class TicketTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.store = SQLiteStore()
        self.board = TicketBoard(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def create(self, title: str = "topic", body: str = "conclusion", **fields: object) -> dict:
        return self.board.create(title=title, body=body, writer=fields.pop("writer", "Lin"), **fields)

    def assertTicketError(self, code: str, call, *args, **kwargs) -> TicketError:
        with self.assertRaises(TicketError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception


class CreateAndNumberTest(TicketTestCase):
    def test_create_assigns_number_and_first_revision_defaults(self) -> None:
        ticket = self.create(writer="Lin")
        self.assertEqual(ticket["ticket_id"], "NTL-1")
        self.assertEqual(ticket["revision"], 1)
        self.assertEqual(ticket["state"], "active")
        self.assertIsNone(ticket["review_by"])
        self.assertIsNone(ticket["owner"])
        self.assertIsNone(ticket["repository"])
        self.assertEqual(ticket["github_links"], [])
        self.assertEqual(ticket["writer"], "Lin")
        self.assertEqual(len(ticket["history"]), 1)
        full = self.create(
            review_by="2026-12-31", owner="Lay", repository="Liplus-Project/neuron-tickets-library",
            github_links=[ISSUE],
        )
        self.assertEqual(full["ticket_id"], "NTL-2")
        self.assertEqual(full["owner"], "Lay")
        self.assertEqual(full["github_links"], [ISSUE])

    def test_invalid_input_is_rejected_without_writing(self) -> None:
        before = _snapshot(self.store.connection)
        invalid = (
            {"title": " "},
            {"body": ""},
            {"writer": ""},
            {"state": "open"},
            {"review_by": "2026-02-30"},
            {"review_by": "tomorrow"},
            {"repository": "neuron-tickets-library"},
            {"github_links": ["https://example.com/issues/1"]},
            {"github_links": ["https://github.com/o/r/issues/0"]},
            {"links": [{"link_type": "blocks", "target_id": "NTL-1"}]},
        )
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(TicketError):
                self.create(**fields)
        self.assertEqual(_snapshot(self.store.connection), before)

    def test_numbers_are_never_reused_after_archive_or_failed_create(self) -> None:
        first = self.create()
        self.board.update(first["ticket_id"], expected_revision=1, writer="Lin", state="archived")
        self.assertTicketError(
            "ticket_not_found", self.create, links=[{"link_type": "similar", "target_id": "NTL-9"}]
        )
        self.store.connection.execute(
            "CREATE TEMP TRIGGER fail_revision BEFORE INSERT ON ticket_revisions "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.create()
        self.store.connection.execute("DROP TRIGGER temp.fail_revision")
        self.assertEqual(
            self.store.connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 1
        )
        self.assertEqual(self.create()["ticket_id"], "NTL-2")
        self.assertEqual(self.create()["ticket_id"], "NTL-3")


class RevisionTest(TicketTestCase):
    def test_update_appends_revision_and_keeps_past_revisions(self) -> None:
        ticket = self.create(body="first conclusion")
        updated = self.board.update(
            ticket["ticket_id"], expected_revision=1, writer="Lay", body="second conclusion",
            reason="new evidence",
        )
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["body"], "second conclusion")
        self.assertEqual(updated["title"], "topic")
        past = self.board.get("NTL-1", revision=1)
        self.assertEqual(past["body"], "first conclusion")
        self.assertEqual(past["current_revision"], 2)
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.connection.execute("UPDATE ticket_revisions SET body = 'x'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.connection.execute("DELETE FROM ticket_revisions")
        self.assertEqual(self.board.get("NTL-1", revision=1)["body"], "first conclusion")

    def test_update_requires_a_change_and_never_changes_owner(self) -> None:
        self.create(owner="Lin")
        self.assertTicketError(
            "invalid_argument", self.board.update, "NTL-1", expected_revision=1, writer="Lay"
        )
        with self.assertRaises(TypeError):
            self.board.update("NTL-1", expected_revision=1, writer="Lay", owner="Lay")
        updated = self.board.update("NTL-1", expected_revision=1, writer="Lay", title="renamed")
        self.assertEqual(updated["owner"], "Lin")


class ConditionalUpdateTest(TicketTestCase):
    def test_stale_update_writes_nothing_and_reports_current_state(self) -> None:
        self.create(owner="Luna")
        self.board.update("NTL-1", expected_revision=1, writer="Lin", body="b2")
        before = _snapshot(self.store.connection)
        error = self.assertTicketError(
            "stale_revision", self.board.update, "NTL-1", expected_revision=1, writer="Lay",
            body="b3",
        )
        self.assertEqual(error.details["current_revision"], 2)
        self.assertEqual(error.details["owner"], "Luna")
        self.assertEqual(_snapshot(self.store.connection), before)
        self.assertTicketError(
            "ticket_not_found", self.board.update, "NTL-7", expected_revision=1, writer="Lay",
            body="b",
        )

    def test_claim_fails_while_another_writer_owns_even_at_current_revision(self) -> None:
        self.create()
        claimed = self.board.claim("NTL-1", expected_revision=1, writer="Lin")
        self.assertEqual(claimed["owner"], "Lin")
        before = _snapshot(self.store.connection)
        error = self.assertTicketError(
            "ticket_claimed", self.board.claim, "NTL-1", expected_revision=2, writer="Lay"
        )
        self.assertEqual(error.details, {"ticket_id": "NTL-1", "current_revision": 2, "owner": "Lin"})
        self.assertTicketError(
            "not_owner", self.board.release, "NTL-1", expected_revision=2, writer="Lay"
        )
        self.assertEqual(_snapshot(self.store.connection), before)
        released = self.board.release("NTL-1", expected_revision=2, writer="Lin")
        self.assertIsNone(released["owner"])
        self.assertEqual(self.board.claim("NTL-1", expected_revision=3, writer="Lay")["owner"], "Lay")

    def test_history_failure_leaves_latest_revision_unchanged(self) -> None:
        self.create()
        before = _snapshot(self.store.connection)
        self.store.connection.execute(
            "CREATE TEMP TRIGGER fail_revision BEFORE INSERT ON ticket_revisions "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )
        with self.assertRaises(sqlite3.DatabaseError):
            self.board.update("NTL-1", expected_revision=1, writer="Lin", body="lost")
        with self.assertRaises(sqlite3.DatabaseError):
            self.board.claim("NTL-1", expected_revision=1, writer="Lin")
        self.store.connection.execute("DROP TRIGGER temp.fail_revision")
        self.assertEqual(_snapshot(self.store.connection), before)
        ticket = self.board.get("NTL-1")
        self.assertEqual((ticket["current_revision"], ticket["owner"]), (1, None))

    def test_concurrent_claims_from_two_connections_let_exactly_one_win(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tickets.sqlite"
            with SQLiteStore(database) as setup:
                TicketBoard(setup).create(title="shared", body="body", writer="Lin")
            barrier = threading.Barrier(2)
            outcomes: dict[str, object] = {}

            def seat(name: str) -> None:
                with SQLiteStore(database) as store:
                    board = TicketBoard(store)
                    revision = board.get("NTL-1")["current_revision"]
                    barrier.wait()
                    try:
                        outcomes[name] = board.claim("NTL-1", expected_revision=revision, writer=name)["owner"]
                    except TicketError as error:
                        outcomes[name] = error.code

            threads = [threading.Thread(target=seat, args=(name,)) for name in ("Lay", "Luna")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            winners = [name for name, outcome in outcomes.items() if outcome == name]
            self.assertEqual(len(winners), 1, outcomes)
            loser = "Luna" if winners == ["Lay"] else "Lay"
            self.assertIn(outcomes[loser], {"ticket_claimed", "stale_revision"})
            with SQLiteStore(database) as store:
                board = TicketBoard(store)
                latest = board.get("NTL-1")
                self.assertEqual(latest["owner"], winners[0])
                error = self.assertTicketError(
                    "ticket_claimed", board.claim, "NTL-1",
                    expected_revision=latest["current_revision"], writer=loser,
                )
                self.assertEqual(error.details["owner"], winners[0])
                self.assertEqual(board.get("NTL-1")["owner"], winners[0])


class StateAndReviewDateTest(TicketTestCase):
    def test_state_is_active_or_archived_and_restorable(self) -> None:
        self.create()
        self.assertTicketError(
            "invalid_argument", self.board.update, "NTL-1", expected_revision=1, writer="Lin",
            state="closed",
        )
        self.board.update("NTL-1", expected_revision=1, writer="Lin", state="archived")
        restored = self.board.update("NTL-1", expected_revision=2, writer="Lin", state="active")
        self.assertEqual(restored["state"], "active")

    def test_due_filter_uses_given_date_or_today_and_never_writes(self) -> None:
        today = date.today()
        self.create(title="past", review_by="2000-01-01")
        self.create(title="today", review_by=today.isoformat())
        self.create(title="future", review_by="9999-12-31")
        self.create(title="undated")
        before = _snapshot(self.store.connection)
        due_today = self.board.list(due=True, sort="review_by")
        self.assertEqual([row["title"] for row in due_today["tickets"]], ["past", "today"])
        due_2000 = self.board.list(due=True, as_of="2000-01-01")
        self.assertEqual([row["title"] for row in due_2000["tickets"]], ["past"])
        self.assertTicketError("invalid_argument", self.board.list, as_of="2000-01-01")
        self.assertEqual(_snapshot(self.store.connection), before)
        self.assertEqual(self.board.get("NTL-1")["current_revision"], 1)
        self.assertEqual(self.board.get("NTL-1")["state"], "active")


class ListTest(TicketTestCase):
    def test_pages_of_twenty_with_remaining_count(self) -> None:
        for index in range(25):
            self.create(title=f"ticket {index}")
        first = self.board.list()
        self.assertEqual(len(first["tickets"]), PAGE_SIZE)
        self.assertEqual((first["remaining"], first["next_page"]), (5, 2))
        self.assertEqual(first["tickets"][0]["ticket_id"], "NTL-25")
        self.assertEqual(
            set(first["tickets"][0]), {"ticket_id", "title", "state", "review_by", "owner"}
        )
        second = self.board.list(page=2)
        self.assertEqual(len(second["tickets"]), 5)
        self.assertEqual((second["remaining"], second["next_page"]), (0, None))
        self.assertEqual(self.board.list(page=3)["tickets"], [])

    def test_default_lists_only_active_and_filters_combine(self) -> None:
        self.create(title="active mine", owner="Lin", repository="o/a")
        self.create(title="active other", owner="Lay", repository="o/a")
        self.create(title="archived mine", owner="Lin", repository="o/a")
        self.board.update("NTL-3", expected_revision=1, writer="Lin", state="archived")
        self.assertEqual([row["title"] for row in self.board.list()["tickets"]], ["active other", "active mine"])
        self.assertEqual([row["title"] for row in self.board.list(state="archived")["tickets"]], ["archived mine"])
        self.assertEqual(len(self.board.list(state="all")["tickets"]), 3)
        archived = self.board.get("NTL-3")
        self.assertEqual(archived["state"], "archived")
        self.assertEqual([item["revision"] for item in archived["history"]], [1, 2])
        mine = self.board.list(state="all", owner="Lin", repository="o/a")
        self.assertEqual([row["title"] for row in mine["tickets"]], ["archived mine", "active mine"])
        self.assertEqual(mine["tickets"][0]["owner"], "Lin")
        self.assertEqual(self.board.list(repository="o/b")["tickets"], [])
        self.assertTicketError("invalid_argument", self.board.list, state="memo")
        self.assertTicketError("invalid_argument", self.board.list, sort="oldest")

    def test_sort_orders(self) -> None:
        self.create(title="alpha", body="cache は関係ない", review_by="2026-12-10")
        self.create(title="beta", body="共有チケットの一覧", review_by="2026-12-01")
        self.create(title="gamma cache", body="cache cache")
        self.create(title="delta", body="共有チケット", review_by="2026-12-01")
        self.board.update("NTL-1", expected_revision=1, writer="Lin", body="cache を更新")

        def ids(**kwargs: object) -> list[str]:
            return [row["ticket_id"] for row in self.board.list(**kwargs)["tickets"]]

        self.assertEqual(ids(), ["NTL-4", "NTL-3", "NTL-2", "NTL-1"])
        self.assertEqual(ids(sort="updated")[0], "NTL-1")
        self.assertEqual(ids(sort="review_by"), ["NTL-2", "NTL-4", "NTL-1", "NTL-3"])
        self.assertEqual(ids(sort="relevance", query="cache"), ["NTL-3", "NTL-1"])
        self.assertEqual(ids(sort="relevance", query="共有チケット"), ["NTL-2", "NTL-4"])
        self.assertTicketError("invalid_argument", self.board.list, sort="relevance")
        self.assertTicketError("invalid_argument", self.board.list, query="cache")


class OpenTicketTest(TicketTestCase):
    def test_open_returns_body_links_and_history_and_past_revisions(self) -> None:
        self.create(title="base")
        self.create(title="child", links=[{"link_type": "depends_on", "target_id": "NTL-1"}])
        self.board.update("NTL-2", expected_revision=1, writer="Lay", body="v2", reason="why")
        child = self.board.get("NTL-2")
        self.assertEqual(child["body"], "v2")
        self.assertEqual(child["links"], [{"link_type": "depends_on", "target_id": "NTL-1"}])
        self.assertEqual(
            [(item["revision"], item["writer"], item["reason"]) for item in child["history"]],
            [(1, "Lin", None), (2, "Lay", "why")],
        )
        self.assertTrue(all("body" not in item for item in child["history"]))
        self.assertEqual(
            self.board.get("NTL-1")["incoming_links"],
            [{"link_type": "depends_on", "source_id": "NTL-2"}],
        )
        self.assertEqual(self.board.get("NTL-2", revision=1)["body"], "conclusion")
        self.assertTicketError("ticket_not_found", self.board.get, "NTL-9")
        self.assertTicketError("ticket_not_found", self.board.get, "NTL-2", revision=3)
        self.assertTicketError("invalid_argument", self.board.get, "42")


class LinkTest(TicketTestCase):
    def test_link_rules_and_cycle_safe_traversal(self) -> None:
        for title in ("a", "b", "c"):
            self.create(title=title)
        self.assertTicketError(
            "invalid_argument", self.board.update, "NTL-1", expected_revision=1, writer="Lin",
            links=[{"link_type": "depends_on", "target_id": "NTL-1"}],
        )
        self.assertTicketError(
            "ticket_not_found", self.board.update, "NTL-1", expected_revision=1, writer="Lin",
            links=[{"link_type": "depends_on", "target_id": "NTL-8"}],
        )
        self.assertTicketError(
            "invalid_argument", self.board.update, "NTL-1", expected_revision=1, writer="Lin",
            links=[{"link_type": "relates", "target_id": "NTL-2"}],
        )
        self.board.update("NTL-1", expected_revision=1, writer="Lin",
                          links=[{"link_type": "depends_on", "target_id": "NTL-2"}])
        self.board.update("NTL-2", expected_revision=1, writer="Lin",
                          links=[{"link_type": "supersedes", "target_id": "NTL-3"}])
        self.board.update("NTL-3", expected_revision=1, writer="Lin",
                          links=[{"link_type": "similar", "target_id": "NTL-1"}])
        before = _snapshot(self.store.connection)
        one = self.board.traverse("NTL-1")
        self.assertEqual(
            [(row["ticket_id"], row["hops"], row["path"]) for row in one["results"]],
            [("NTL-2", 1, ["NTL-1 depends_on NTL-2"])],
        )
        self.assertNotIn("body", one["results"][0])
        cycle = self.board.traverse("NTL-1", max_hops=32)
        self.assertEqual(
            [(row["ticket_id"], row["path"]) for row in cycle["results"]],
            [
                ("NTL-2", ["NTL-1 depends_on NTL-2"]),
                ("NTL-3", ["NTL-1 depends_on NTL-2", "NTL-2 supersedes NTL-3"]),
            ],
        )
        incoming = self.board.traverse("NTL-1", direction="incoming")
        self.assertEqual(incoming["results"][0]["path"], ["NTL-3 similar NTL-1"])
        both = self.board.traverse("NTL-1", direction="both", link_type="depends_on")
        self.assertEqual([row["ticket_id"] for row in both["results"]], ["NTL-2"])
        self.assertTicketError("invalid_argument", self.board.traverse, "NTL-1", max_hops=0)
        self.assertTicketError("ticket_not_found", self.board.traverse, "NTL-5")
        self.assertEqual(_snapshot(self.store.connection), before)


class DeleteTest(TicketTestCase):
    def archive(self, ticket: str = "NTL-1", revision: int = 1) -> None:
        self.board.update(ticket, expected_revision=revision, writer="Lin", state="archived")

    def test_delete_requires_archived_current_unowned_ticket_and_writes_nothing_on_failure(
        self,
    ) -> None:
        self.create()
        before = _snapshot(self.store.connection)
        error = self.assertTicketError(
            "ticket_not_archived", self.board.delete, "NTL-1", expected_revision=1,
            writer="Lin", reason="no longer needed",
        )
        self.assertEqual(error.details["state"], "active")
        self.assertEqual(_snapshot(self.store.connection), before)
        self.board.claim("NTL-1", expected_revision=1, writer="Lay")
        self.archive(revision=2)
        before = _snapshot(self.store.connection)
        self.assertTicketError(
            "ticket_claimed", self.board.delete, "NTL-1", expected_revision=3,
            writer="Lin", reason="no longer needed",
        )
        self.assertTicketError(
            "stale_revision", self.board.delete, "NTL-1", expected_revision=2,
            writer="Lay", reason="no longer needed",
        )
        self.assertTicketError(
            "invalid_argument", self.board.delete, "NTL-1", expected_revision=3,
            writer="Lay", reason=" ",
        )
        self.assertTicketError(
            "ticket_not_found", self.board.delete, "NTL-9", expected_revision=1,
            writer="Lay", reason="no longer needed",
        )
        self.assertEqual(_snapshot(self.store.connection), before)
        deleted = self.board.delete(
            "NTL-1", expected_revision=3, writer="Lay", reason="no longer needed"
        )
        self.assertEqual(
            {key: deleted[key] for key in ("ticket_id", "deleted", "deleted_by", "deletion_reason")},
            {"ticket_id": "NTL-1", "deleted": True, "deleted_by": "Lay",
             "deletion_reason": "no longer needed"},
        )
        self.assertTrue(deleted["deleted_at"].endswith("Z"))

    def test_delete_removes_content_history_and_outgoing_links_and_keeps_a_tombstone(
        self,
    ) -> None:
        self.create(title="kept target")
        self.create(title="secret", body="large body",
                    links=[{"link_type": "depends_on", "target_id": "NTL-1"}],
                    repository="owner/repo", github_links=[ISSUE], review_by="2026-12-31")
        self.create(title="pointer", links=[{"link_type": "supersedes", "target_id": "NTL-2"}])
        self.board.update("NTL-2", expected_revision=1, writer="Lin", body="second body")
        self.archive("NTL-2", 2)
        tombstone = self.board.delete("NTL-2", expected_revision=3, writer="Lin", reason="space")
        connection = self.store.connection
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM ticket_revisions WHERE ticket_number = 2"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM ticket_links WHERE source_number = 2"
            ).fetchone()[0],
            0,
        )
        row = connection.execute(
            "SELECT title, body, review_by, owner, repository, github_links_json "
            "FROM tickets WHERE ticket_number = 2"
        ).fetchone()
        self.assertEqual(tuple(row), ("", "", None, None, None, "[]"))
        self.assertEqual(self.board.get("NTL-2"), tombstone)
        self.assertEqual(self.board.get("NTL-2", revision=1), tombstone)
        self.assertEqual(self.board.get("NTL-1")["incoming_links"], [])
        listed = [row["ticket_id"] for row in self.board.list(state="all")["tickets"]]
        self.assertEqual(listed, ["NTL-3", "NTL-1"])
        self.assertEqual(self.board.list(state="archived")["tickets"], [])
        pointer = self.board.get("NTL-3")
        self.assertEqual(
            pointer["links"],
            [{"link_type": "supersedes", "target_id": "NTL-2", "deleted": True}],
        )
        self.assertEqual(pointer["incoming_links"], [])
        self.assertEqual(self.board.get("NTL-3", revision=1)["links"], pointer["links"])
        traversed = self.board.traverse("NTL-3", max_hops=3)
        self.assertEqual(
            traversed["results"],
            [{"ticket_id": "NTL-2", "deleted": True, "hops": 1,
              "path": ["NTL-3 supersedes NTL-2"]}],
        )
        for call in (self.board.claim, self.board.release):
            self.assertTicketError("ticket_deleted", call, "NTL-2", expected_revision=3, writer="Lin")
        self.assertTicketError(
            "ticket_deleted", self.board.update, "NTL-2", expected_revision=3, writer="Lin",
            state="active",
        )
        self.assertTicketError(
            "ticket_deleted", self.board.delete, "NTL-2", expected_revision=3, writer="Lin",
            reason="again",
        )
        self.assertTicketError(
            "ticket_deleted", self.create,
            links=[{"link_type": "similar", "target_id": "NTL-2"}],
        )
        kept = self.board.update(
            "NTL-3", expected_revision=1, writer="Lin", body="still points",
            links=[{"link_type": "supersedes", "target_id": "NTL-2"}],
        )
        self.assertEqual(kept["links"][0]["deleted"], True)
        self.assertTicketError(
            "ticket_deleted", self.board.update, "NTL-3", expected_revision=2, writer="Lin",
            links=[{"link_type": "similar", "target_id": "NTL-2"}],
        )
        self.assertEqual(self.create()["ticket_id"], "NTL-4")

    def test_revisions_cannot_be_deleted_outside_ticket_deletion(self) -> None:
        self.create()
        self.archive()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.connection.execute("DELETE FROM ticket_revisions WHERE ticket_number = 1")
        self.store.connection.rollback()
        self.assertEqual(len(self.board.get("NTL-1")["history"]), 2)

    def test_deleted_space_is_reused_by_next_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "tickets.sqlite")
            try:
                board = TicketBoard(store)

                def write_large(letter: str) -> str:
                    ticket = board.create(title=letter, body=letter * 90_000, writer="Lin")
                    for revision, other in enumerate("abc", start=1):
                        board.update(
                            ticket["ticket_id"], expected_revision=revision, writer="Lin",
                            body=other * 90_000,
                        )
                    board.update(ticket["ticket_id"], expected_revision=4, writer="Lin",
                                 state="archived")
                    return ticket["ticket_id"]

                first = write_large("x")
                connection = store.connection
                pages = connection.execute("PRAGMA page_count").fetchone()[0]
                self.assertEqual(connection.execute("PRAGMA freelist_count").fetchone()[0], 0)
                board.delete(first, expected_revision=5, writer="Lin", reason="space")
                freed = connection.execute("PRAGMA freelist_count").fetchone()[0]
                self.assertGreater(freed * connection.execute("PRAGMA page_size").fetchone()[0],
                                   5 * 90_000)
                self.assertEqual(connection.execute("PRAGMA page_count").fetchone()[0], pages)
                write_large("y")
                self.assertLessEqual(connection.execute("PRAGMA page_count").fetchone()[0], pages)
            finally:
                store.close()

    def test_existing_database_is_upgraded_for_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old.sqlite"
            store = SQLiteStore(path)
            TicketBoard(store).create(title="old", body="body", writer="Lin")
            connection = store.connection
            connection.execute("DROP TRIGGER ticket_revisions_no_delete")
            connection.execute(
                "CREATE TRIGGER ticket_revisions_no_delete BEFORE DELETE ON ticket_revisions "
                "BEGIN SELECT RAISE(ABORT, 'ticket revisions are append-only'); END"
            )
            for column in ("deleted_at", "deleted_by", "deletion_reason"):
                connection.execute(f"ALTER TABLE tickets DROP COLUMN {column}")
            connection.commit()
            store.close()
            store = SQLiteStore(path)
            try:
                board = TicketBoard(store)
                board.update("NTL-1", expected_revision=1, writer="Lin", state="archived")
                self.assertTrue(
                    board.delete("NTL-1", expected_revision=2, writer="Lin", reason="old")["deleted"]
                )
            finally:
                store.close()


class IsolationTest(unittest.TestCase):
    def test_tickets_do_not_change_search_or_node_expiry(self) -> None:
        with NeuronTicketsLibrary() as engine:
            engine.add_document("doc", "cache invalidation decision", now=0.0)
            baseline = [hit.node.node_id for hit in engine.search("cache invalidation").hits]
            nodes_before = engine.store.connection.execute("SELECT node_id FROM nodes").fetchall()
            engine.tickets.create(title="cache invalidation", body="cache invalidation", writer="Lin")
            self.assertEqual(
                engine.store.connection.execute("SELECT node_id FROM nodes").fetchall(), nodes_before
            )
            self.assertEqual(
                [hit.node.node_id for hit in engine.search("cache invalidation").hits], baseline
            )
            engine.expire_unused_nodes(1, now=10 * 86_400.0)
            self.assertEqual(engine.tickets.get("NTL-1")["title"], "cache invalidation")


if __name__ == "__main__":
    unittest.main()
