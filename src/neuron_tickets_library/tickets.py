"""Shared ticket knowledge base stored in the NTL SQLite database.

Tickets carry short never-reused numbers (``NTL-<n>``; the pre-rename ``NGR-<n>``
form is still accepted as input), append-only revisions,
an optional review date and a claimable owner. Every write is one conditional
UPDATE on the latest row plus one revision insert inside a single transaction.
An archived ticket can be deleted: its content, revisions and outgoing links are
removed and only a tombstone (when, by whom, why) stays under its number.
Tickets are kept apart from retrieval nodes, judgments and feedback tables.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from datetime import UTC, date, datetime
from typing import Any, Iterable

from .retrieval import tokenize
from .storage import SQLiteStore

PAGE_SIZE = 20
MAX_HOPS = 32
TICKET_STATES = ("active", "archived")
LINK_TYPES = ("depends_on", "supersedes", "failed_approach", "previously_solved", "similar")
STATE_FILTERS = ("active", "archived", "all")
SORT_ORDERS = ("newest", "updated", "review_by", "relevance")
DIRECTIONS = ("outgoing", "incoming", "both")

TICKET_PREFIX = "NTL"
# Accepted as input during the transition after the rename (#361); never emitted.
LEGACY_TICKET_PREFIX = "NGR"
_TICKET_ID = re.compile(r"^(?:NTL|NGR)-([1-9][0-9]{0,17})$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_GITHUB_URL = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/[1-9][0-9]*/?$"
)
_UNSET = object()


class TicketError(ValueError):
    """A fail-closed ticket contract violation carrying a stable error code."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def ticket_id(number: int) -> str:
    return f"{TICKET_PREFIX}-{number}"


def parse_ticket_id(value: Any) -> int:
    if not isinstance(value, str):
        raise TicketError("invalid_argument", "ticket_id must be a string like NTL-42")
    match = _TICKET_ID.fullmatch(value)
    if match is None:
        raise TicketError("invalid_argument", "ticket_id must look like NTL-42")
    return int(match.group(1))


class TicketBoard:
    """Atomic domain API for the shared ticket knowledge base."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ validation

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _text(value: Any, name: str, maximum: int) -> str:
        if not isinstance(value, str):
            raise TicketError("invalid_argument", f"{name} must be a string")
        trimmed = value.strip()
        if not trimmed or len(trimmed) > maximum:
            raise TicketError("invalid_argument", f"{name} length is invalid")
        return trimmed

    @classmethod
    def _optional_text(cls, value: Any, name: str, maximum: int) -> str | None:
        return None if value is None else cls._text(value, name, maximum)

    @staticmethod
    def _date(value: Any, name: str) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _DATE.fullmatch(value) is None:
            raise TicketError("invalid_argument", f"{name} must be YYYY-MM-DD")
        try:
            date.fromisoformat(value)
        except ValueError as error:
            raise TicketError("invalid_argument", f"{name} is not a calendar date") from error
        return value

    @staticmethod
    def _state(value: Any) -> str:
        if value not in TICKET_STATES:
            raise TicketError("invalid_argument", "state must be active or archived")
        return value

    @staticmethod
    def _repository(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _REPOSITORY.fullmatch(value) is None:
            raise TicketError("invalid_argument", "repository must look like owner/repo")
        return value

    @staticmethod
    def _github_links(value: Any) -> list[str]:
        if not isinstance(value, list) or len(value) > 50:
            raise TicketError("invalid_argument", "github_links must be a list of at most 50 URLs")
        for url in value:
            if not isinstance(url, str) or _GITHUB_URL.fullmatch(url) is None:
                raise TicketError(
                    "invalid_argument",
                    "github_links accepts only GitHub issue or pull request URLs",
                )
        if len(set(value)) != len(value):
            raise TicketError("invalid_argument", "duplicate github link")
        return list(value)

    @staticmethod
    def _links(value: Any, *, source: int | None) -> list[tuple[str, int]]:
        if not isinstance(value, list) or len(value) > 100:
            raise TicketError("invalid_argument", "links must be a list of at most 100 items")
        normalized: list[tuple[str, int]] = []
        for link in value:
            if not isinstance(link, dict) or set(link) != {"link_type", "target_id"}:
                raise TicketError("invalid_argument", "each link requires link_type and target_id")
            if link["link_type"] not in LINK_TYPES:
                raise TicketError("invalid_argument", "unknown link_type")
            target = parse_ticket_id(link["target_id"])
            if source is not None and target == source:
                raise TicketError("invalid_argument", "a ticket cannot link to itself")
            normalized.append((link["link_type"], target))
        if len(set(normalized)) != len(normalized):
            raise TicketError("invalid_argument", "duplicate link")
        return sorted(normalized, key=lambda item: (item[1], item[0]))

    @staticmethod
    def _begin(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _require_targets(
        connection: sqlite3.Connection,
        links: list[tuple[str, int]],
        kept: Iterable[tuple[str, int]] = (),
    ) -> None:
        """Reject missing targets, and deleted targets unless the link is already held."""
        kept = set(kept)
        for link in links:
            target = link[1]
            row = connection.execute(
                "SELECT deleted_at FROM tickets WHERE ticket_number = ?", (target,)
            ).fetchone()
            if row is None:
                raise TicketError(
                    "ticket_not_found", "link target does not exist", ticket_id=ticket_id(target)
                )
            if row["deleted_at"] is not None and link not in kept:
                raise TicketError(
                    "ticket_deleted", "link target has been deleted",
                    ticket_id=ticket_id(target), deleted_at=row["deleted_at"],
                )

    @staticmethod
    def _links_json(links: list[tuple[str, int]]) -> str:
        return json.dumps(
            [{"link_type": kind, "target_id": ticket_id(target)} for kind, target in links],
            ensure_ascii=False,
        )

    @staticmethod
    def _current_links(connection: sqlite3.Connection, number: int) -> list[tuple[str, int]]:
        return [
            (row["link_type"], int(row["target_number"]))
            for row in connection.execute(
                "SELECT link_type, target_number FROM ticket_links WHERE source_number = ? "
                "ORDER BY target_number, link_type",
                (number,),
            )
        ]

    @staticmethod
    def _replace_links(
        connection: sqlite3.Connection, number: int, links: list[tuple[str, int]]
    ) -> None:
        connection.execute("DELETE FROM ticket_links WHERE source_number = ?", (number,))
        connection.executemany(
            "INSERT INTO ticket_links(source_number, target_number, link_type) VALUES (?, ?, ?)",
            [(number, target, kind) for kind, target in links],
        )

    @staticmethod
    def _append_revision(
        connection: sqlite3.Connection,
        number: int,
        writer: str,
        reason: str | None,
        now: str,
    ) -> None:
        """Copy the latest row into an immutable revision; called after its UPDATE."""
        row = connection.execute(
            "SELECT * FROM tickets WHERE ticket_number = ?", (number,)
        ).fetchone()
        links = TicketBoard._current_links(connection, number)
        connection.execute(
            """
            INSERT INTO ticket_revisions(
                ticket_number, revision, title, body, state, review_by, owner, repository,
                github_links_json, links_json, writer, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                number, row["current_revision"], row["title"], row["body"], row["state"],
                row["review_by"], row["owner"], row["repository"], row["github_links_json"],
                TicketBoard._links_json(links), writer, reason, now,
            ),
        )

    def _conflict(self, connection: sqlite3.Connection, number: int) -> sqlite3.Row:
        row = connection.execute(
            "SELECT current_revision, owner, state, deleted_at FROM tickets "
            "WHERE ticket_number = ?",
            (number,),
        ).fetchone()
        if row is None:
            raise TicketError("ticket_not_found", "ticket does not exist", ticket_id=ticket_id(number))
        if row["deleted_at"] is not None:
            raise TicketError(
                "ticket_deleted", "ticket has been deleted",
                ticket_id=ticket_id(number), deleted_at=row["deleted_at"],
            )
        return row

    @staticmethod
    def _expected(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise TicketError("invalid_argument", "expected_revision must be a positive integer")
        return value

    # ---------------------------------------------------------------------- writes

    def create(
        self,
        *,
        title: str,
        body: str,
        writer: str,
        state: str = "active",
        review_by: str | None = None,
        owner: str | None = None,
        repository: str | None = None,
        github_links: Iterable[str] = (),
        links: Iterable[dict[str, str]] = (),
        reason: str | None = None,
    ) -> dict[str, Any]:
        title = self._text(title, "title", 300)
        body = self._text(body, "body", 100_000)
        writer = self._text(writer, "writer", 128)
        state = self._state(state)
        review_by = self._date(review_by, "review_by")
        owner = self._optional_text(owner, "owner", 128)
        repository = self._repository(repository)
        github = self._github_links(list(github_links))
        normalized = self._links(list(links), source=None)
        reason = self._optional_text(reason, "reason", 2000)
        now = self._now()
        with self.store.transaction() as connection:
            self._begin(connection)
            self._require_targets(connection, normalized)
            cursor = connection.execute(
                """
                INSERT INTO tickets(
                    current_revision, title, body, state, review_by, owner, repository,
                    github_links_json, created_at, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (title, body, state, review_by, owner, repository,
                 json.dumps(github, ensure_ascii=False), now, now),
            )
            number = int(cursor.lastrowid)
            self._replace_links(connection, number, normalized)
            self._append_revision(connection, number, writer, reason, now)
        return self.get(ticket_id(number))

    def update(
        self,
        ticket: str,
        *,
        expected_revision: int,
        writer: str,
        title: Any = _UNSET,
        body: Any = _UNSET,
        state: Any = _UNSET,
        review_by: Any = _UNSET,
        repository: Any = _UNSET,
        github_links: Any = _UNSET,
        links: Any = _UNSET,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Update content fields. The owner changes only through claim / release."""
        number = parse_ticket_id(ticket)
        expected = self._expected(expected_revision)
        writer = self._text(writer, "writer", 128)
        reason = self._optional_text(reason, "reason", 2000)
        changes: dict[str, Any] = {}
        if title is not _UNSET:
            changes["title"] = self._text(title, "title", 300)
        if body is not _UNSET:
            changes["body"] = self._text(body, "body", 100_000)
        if state is not _UNSET:
            changes["state"] = self._state(state)
        if review_by is not _UNSET:
            changes["review_by"] = self._date(review_by, "review_by")
        if repository is not _UNSET:
            changes["repository"] = self._repository(repository)
        if github_links is not _UNSET:
            changes["github_links_json"] = json.dumps(
                self._github_links(github_links), ensure_ascii=False
            )
        normalized = None if links is _UNSET else self._links(links, source=number)
        if not changes and normalized is None:
            raise TicketError("invalid_argument", "update requires at least one field to change")
        now = self._now()
        with self.store.transaction() as connection:
            self._begin(connection)
            if normalized is not None:
                self._conflict(connection, number)
                self._require_targets(
                    connection, normalized, self._current_links(connection, number)
                )
            assignments = "".join(f"{column} = ?, " for column in changes)
            cursor = connection.execute(
                f"UPDATE tickets SET {assignments}current_revision = current_revision + 1, "
                "updated_at = ? WHERE ticket_number = ? AND current_revision = ? "
                "AND deleted_at IS NULL",
                (*changes.values(), now, number, expected),
            )
            if cursor.rowcount != 1:
                row = self._conflict(connection, number)
                raise TicketError(
                    "stale_revision", "expected_revision is not the current revision",
                    ticket_id=ticket_id(number), current_revision=row["current_revision"],
                    owner=row["owner"],
                )
            if normalized is not None:
                self._replace_links(connection, number, normalized)
            self._append_revision(connection, number, writer, reason, now)
        return self.get(ticket_id(number))

    def claim(
        self, ticket: str, *, expected_revision: int, writer: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Take ownership; fails while another writer holds the ticket."""
        number = parse_ticket_id(ticket)
        expected = self._expected(expected_revision)
        writer = self._text(writer, "writer", 128)
        reason = self._optional_text(reason, "reason", 2000)
        now = self._now()
        with self.store.transaction() as connection:
            self._begin(connection)
            cursor = connection.execute(
                "UPDATE tickets SET owner = ?, current_revision = current_revision + 1, "
                "updated_at = ? WHERE ticket_number = ? AND current_revision = ? "
                "AND (owner IS NULL OR owner = ?) AND deleted_at IS NULL",
                (writer, now, number, expected, writer),
            )
            if cursor.rowcount != 1:
                row = self._conflict(connection, number)
                if row["owner"] is not None and row["owner"] != writer:
                    raise TicketError(
                        "ticket_claimed", "another writer already owns this ticket",
                        ticket_id=ticket_id(number), current_revision=row["current_revision"],
                        owner=row["owner"],
                    )
                raise TicketError(
                    "stale_revision", "expected_revision is not the current revision",
                    ticket_id=ticket_id(number), current_revision=row["current_revision"],
                    owner=row["owner"],
                )
            self._append_revision(connection, number, writer, reason, now)
        return self.get(ticket_id(number))

    def release(
        self, ticket: str, *, expected_revision: int, writer: str, reason: str | None = None
    ) -> dict[str, Any]:
        """Give up ownership; only the current owner can release."""
        number = parse_ticket_id(ticket)
        expected = self._expected(expected_revision)
        writer = self._text(writer, "writer", 128)
        reason = self._optional_text(reason, "reason", 2000)
        now = self._now()
        with self.store.transaction() as connection:
            self._begin(connection)
            cursor = connection.execute(
                "UPDATE tickets SET owner = NULL, current_revision = current_revision + 1, "
                "updated_at = ? WHERE ticket_number = ? AND current_revision = ? AND owner = ? "
                "AND deleted_at IS NULL",
                (now, number, expected, writer),
            )
            if cursor.rowcount != 1:
                row = self._conflict(connection, number)
                if row["owner"] != writer:
                    raise TicketError(
                        "not_owner", "only the current owner can release this ticket",
                        ticket_id=ticket_id(number), current_revision=row["current_revision"],
                        owner=row["owner"],
                    )
                raise TicketError(
                    "stale_revision", "expected_revision is not the current revision",
                    ticket_id=ticket_id(number), current_revision=row["current_revision"],
                    owner=row["owner"],
                )
            self._append_revision(connection, number, writer, reason, now)
        return self.get(ticket_id(number))

    def delete(
        self, ticket: str, *, expected_revision: int, writer: str, reason: str
    ) -> dict[str, Any]:
        """Delete an archived ticket, leaving only a tombstone under its number.

        The content, every revision and the ticket's outgoing links are removed.
        Links other tickets hold to it stay part of their revisions and read back
        as deleted. Freed pages go to the SQLite freelist for the next writes;
        shrinking the file (VACUUM) is a separate maintenance operation.
        """
        number = parse_ticket_id(ticket)
        expected = self._expected(expected_revision)
        writer = self._text(writer, "writer", 128)
        reason = self._text(reason, "reason", 2000)
        now = self._now()
        with self.store.transaction() as connection:
            self._begin(connection)
            cursor = connection.execute(
                """
                UPDATE tickets SET
                    title = '', body = '', review_by = NULL, owner = NULL, repository = NULL,
                    github_links_json = '[]', updated_at = ?,
                    deleted_at = ?, deleted_by = ?, deletion_reason = ?
                WHERE ticket_number = ? AND current_revision = ? AND state = 'archived'
                    AND (owner IS NULL OR owner = ?) AND deleted_at IS NULL
                """,
                (now, now, writer, reason, number, expected, writer),
            )
            if cursor.rowcount != 1:
                row = self._conflict(connection, number)
                details = {
                    "ticket_id": ticket_id(number),
                    "current_revision": row["current_revision"],
                    "owner": row["owner"],
                }
                if row["owner"] is not None and row["owner"] != writer:
                    raise TicketError(
                        "ticket_claimed", "another writer already owns this ticket", **details
                    )
                if row["current_revision"] != expected:
                    raise TicketError(
                        "stale_revision", "expected_revision is not the current revision",
                        **details,
                    )
                raise TicketError(
                    "ticket_not_archived", "only an archived ticket can be deleted",
                    state=row["state"], **details,
                )
            connection.execute("DELETE FROM ticket_links WHERE source_number = ?", (number,))
            connection.execute("DELETE FROM ticket_revisions WHERE ticket_number = ?", (number,))
        return self.get(ticket_id(number))

    # ----------------------------------------------------------------------- reads

    @staticmethod
    def _tombstone(number: int, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "ticket_id": ticket_id(number),
            "deleted": True,
            "deleted_at": row["deleted_at"],
            "deleted_by": row["deleted_by"],
            "deletion_reason": row["deletion_reason"],
        }

    @staticmethod
    def _catalogue(row: sqlite3.Row) -> dict[str, Any]:
        if "deleted_at" in row.keys() and row["deleted_at"] is not None:
            return {"ticket_id": ticket_id(int(row["ticket_number"])), "deleted": True}
        return {
            "ticket_id": ticket_id(int(row["ticket_number"])),
            "title": row["title"],
            "state": row["state"],
            "review_by": row["review_by"],
            "owner": row["owner"],
        }

    def get(self, ticket: str, *, revision: int | None = None) -> dict[str, Any]:
        number = parse_ticket_id(ticket)
        if revision is not None and (
            isinstance(revision, bool) or not isinstance(revision, int) or revision < 1
        ):
            raise TicketError("invalid_argument", "revision must be a positive integer")
        connection = self.store.connection
        latest = connection.execute(
            "SELECT current_revision, created_at, updated_at, deleted_at, deleted_by, "
            "deletion_reason FROM tickets WHERE ticket_number = ?",
            (number,),
        ).fetchone()
        if latest is None:
            raise TicketError("ticket_not_found", "ticket does not exist", ticket_id=ticket_id(number))
        if latest["deleted_at"] is not None:
            return self._tombstone(number, latest)
        wanted = latest["current_revision"] if revision is None else revision
        row = connection.execute(
            "SELECT * FROM ticket_revisions WHERE ticket_number = ? AND revision = ?",
            (number, wanted),
        ).fetchone()
        if row is None:
            raise TicketError(
                "ticket_not_found", "revision does not exist",
                ticket_id=ticket_id(number), current_revision=latest["current_revision"],
            )
        deleted = {
            int(item["ticket_number"])
            for item in connection.execute(
                "SELECT ticket_number FROM tickets WHERE deleted_at IS NOT NULL"
            )
        }
        incoming = [
            {"link_type": item["link_type"], "source_id": ticket_id(int(item["source_number"]))}
            for item in connection.execute(
                "SELECT source_number, link_type FROM ticket_links WHERE target_number = ? "
                "ORDER BY source_number, link_type",
                (number,),
            )
        ]
        history = [
            {
                "revision": item["revision"],
                "created_at": item["created_at"],
                "writer": item["writer"],
                "reason": item["reason"],
            }
            for item in connection.execute(
                "SELECT revision, created_at, writer, reason FROM ticket_revisions "
                "WHERE ticket_number = ? ORDER BY revision",
                (number,),
            )
        ]
        return {
            "ticket_id": ticket_id(number),
            "revision": row["revision"],
            "current_revision": latest["current_revision"],
            "title": row["title"],
            "body": row["body"],
            "state": row["state"],
            "review_by": row["review_by"],
            "owner": row["owner"],
            "repository": row["repository"],
            "github_links": json.loads(row["github_links_json"]),
            "links": [
                {**link, "deleted": True} if parse_ticket_id(link["target_id"]) in deleted else link
                for link in json.loads(row["links_json"])
            ],
            "incoming_links": incoming,
            "writer": row["writer"],
            "reason": row["reason"],
            "revision_created_at": row["created_at"],
            "created_at": latest["created_at"],
            "updated_at": latest["updated_at"],
            "history": history,
        }

    def list(
        self,
        *,
        state: str = "active",
        due: bool = False,
        as_of: str | None = None,
        owner: str | None = None,
        repository: str | None = None,
        sort: str = "newest",
        query: str | None = None,
        page: int = 1,
    ) -> dict[str, Any]:
        if state not in STATE_FILTERS:
            raise TicketError("invalid_argument", "state must be active, archived, or all")
        if sort not in SORT_ORDERS:
            raise TicketError("invalid_argument", "sort must be newest, updated, review_by, or relevance")
        if not isinstance(due, bool):
            raise TicketError("invalid_argument", "due must be a boolean")
        if as_of is not None and not due:
            raise TicketError("invalid_argument", "as_of requires due")
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise TicketError("invalid_argument", "page must be a positive integer")
        owner = self._optional_text(owner, "owner", 128)
        repository = self._repository(repository)
        terms: list[str] = []
        if query is not None:
            query = self._text(query, "query", 8192)
            terms = sorted(set(tokenize(query)))
            if not terms:
                raise TicketError("invalid_argument", "query has no searchable terms")
        if sort == "relevance" and not terms:
            raise TicketError("invalid_argument", "relevance sort requires query")
        if sort != "relevance" and terms:
            raise TicketError("invalid_argument", "query is used only with relevance sort")
        where: list[str] = []
        parameters: list[Any] = []
        if "deleted_at" in {
            row["name"] for row in self.store.connection.execute("PRAGMA table_info(tickets)")
        }:
            where.append("deleted_at IS NULL")
        if state != "all":
            where.append("state = ?")
            parameters.append(state)
        if due:
            cutoff = self._date(as_of, "as_of") if as_of is not None else date.today().isoformat()
            where.append("review_by IS NOT NULL AND review_by <= ?")
            parameters.append(cutoff)
        if owner is not None:
            where.append("owner = ?")
            parameters.append(owner)
        if repository is not None:
            where.append("repository = ?")
            parameters.append(repository)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        rows = self.store.connection.execute(
            f"SELECT ticket_number, title, body, state, review_by, owner, updated_at "
            f"FROM tickets {clause}",
            parameters,
        ).fetchall()
        scores: dict[int, float] = {}
        if terms:
            for row in rows:
                title = row["title"].casefold()
                body = row["body"].casefold()
                score = sum(2 * title.count(term) + body.count(term) for term in terms)
                if score > 0:
                    scores[int(row["ticket_number"])] = float(score)
            rows = [row for row in rows if int(row["ticket_number"]) in scores]
        number = lambda row: int(row["ticket_number"])  # noqa: E731
        if sort == "newest":
            rows.sort(key=lambda row: -number(row))
        elif sort == "updated":
            rows.sort(key=lambda row: number(row), reverse=True)
            rows.sort(key=lambda row: row["updated_at"], reverse=True)
        elif sort == "review_by":
            rows.sort(key=lambda row: (row["review_by"] is None, row["review_by"] or "", number(row)))
        else:
            rows.sort(key=lambda row: (-scores[number(row)], number(row)))
        start = (page - 1) * PAGE_SIZE
        selected = rows[start:start + PAGE_SIZE]
        remaining = max(0, len(rows) - start - len(selected))
        return {
            "tickets": [self._catalogue(row) for row in selected],
            "page": page,
            "page_size": PAGE_SIZE,
            "remaining": remaining,
            "next_page": page + 1 if remaining else None,
        }

    def traverse(
        self,
        ticket: str,
        *,
        direction: str = "outgoing",
        link_type: str | None = None,
        max_hops: int = 1,
    ) -> dict[str, Any]:
        start = parse_ticket_id(ticket)
        if direction not in DIRECTIONS:
            raise TicketError("invalid_argument", "direction must be outgoing, incoming, or both")
        if link_type is not None and link_type not in LINK_TYPES:
            raise TicketError("invalid_argument", "unknown link_type")
        if (
            isinstance(max_hops, bool)
            or not isinstance(max_hops, int)
            or not 1 <= max_hops <= MAX_HOPS
        ):
            raise TicketError("invalid_argument", f"max_hops must be an integer from 1 through {MAX_HOPS}")
        connection = self.store.connection
        if connection.execute(
            "SELECT 1 FROM tickets WHERE ticket_number = ?", (start,)
        ).fetchone() is None:
            raise TicketError("ticket_not_found", "ticket does not exist", ticket_id=ticket_id(start))
        type_clause = " AND link_type = ?" if link_type is not None else ""
        type_parameters: tuple[Any, ...] = (link_type,) if link_type is not None else ()

        def steps(number: int) -> list[tuple[int, str]]:
            found: list[tuple[int, str]] = []
            if direction in {"outgoing", "both"}:
                for row in connection.execute(
                    "SELECT target_number, link_type FROM ticket_links WHERE source_number = ?"
                    + type_clause + " ORDER BY target_number, link_type",
                    (number, *type_parameters),
                ):
                    target = int(row["target_number"])
                    found.append((target, f"{ticket_id(number)} {row['link_type']} {ticket_id(target)}"))
            if direction in {"incoming", "both"}:
                for row in connection.execute(
                    "SELECT source_number, link_type FROM ticket_links WHERE target_number = ?"
                    + type_clause + " ORDER BY source_number, link_type",
                    (number, *type_parameters),
                ):
                    source = int(row["source_number"])
                    found.append((source, f"{ticket_id(source)} {row['link_type']} {ticket_id(number)}"))
            return sorted(found)

        seen = {start}
        frontier: deque[tuple[int, list[str]]] = deque([(start, [])])
        results: list[tuple[int, int, list[str]]] = []
        while frontier:
            number, path = frontier.popleft()
            if len(path) >= max_hops:
                continue
            for neighbour, step in steps(number):
                if neighbour in seen:
                    continue
                seen.add(neighbour)
                route = [*path, step]
                results.append((len(route), neighbour, route))
                frontier.append((neighbour, route))
        results.sort(key=lambda item: (item[0], item[1]))
        catalogue = {
            number: connection.execute(
                "SELECT ticket_number, title, state, review_by, owner, deleted_at FROM tickets "
                "WHERE ticket_number = ?",
                (number,),
            ).fetchone()
            for _, number, _ in results
        }
        return {
            "ticket_id": ticket_id(start),
            "results": [
                {**self._catalogue(catalogue[number]), "hops": hops, "path": route}
                for hops, number, route in results
            ],
        }
