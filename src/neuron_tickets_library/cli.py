from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .engine import EngineConfig, NeuronTicketsLibrary
from .benchmark import run_benchmark, write_benchmark_result
from .database_home import resolve_database
from .evaluation import evaluate
from .sample import load_sample_corpus
from .tickets import TicketBoard


def run_demo(database: str | Path = ":memory:") -> dict[str, Any]:
    query = "The payment retry policy changed from two attempts to five attempts."
    with NeuronTicketsLibrary(
        database,
        config=EngineConfig(seed_count=1, max_hops=2),
    ) as engine:
        load_sample_corpus(engine)
        edge_before = engine.store.edge(
            "decision", "implementation", "implemented_by"
        ).weight
        first = engine.search(query, limit=5, now=1_000.0)
        first_target = next(
            hit for hit in first.hits if hit.node.node_id == "implementation"
        )
        receipt = engine.record_success(
            first.trace_id, ["implementation"], now=1_001.0
        )
        edge_after = engine.store.edge(
            "decision", "implementation", "implemented_by"
        ).weight
        second = engine.search(query, limit=5, now=1_002.0)
        second_target = next(
            hit for hit in second.hits if hit.node.node_id == "implementation"
        )
        return {
            "query": query,
            "trace_before": first.trace_id,
            "trace_after": second.trace_id,
            "retrieval_count": engine.store.count_retrievals(),
            "feedback_count": engine.store.count_feedback(),
            "target": "implementation",
            "before": {
                "rank": _rank(first, "implementation"),
                "graph_activation": first_target.graph_activation,
                "explanation": first_target.explain(),
            },
            "success_feedback": {
                "feedback_id": receipt.feedback_id,
                "used_node_ids": list(receipt.used_node_ids),
                "reinforced_edges": [
                    {
                        "source_id": edge.source_id,
                        "target_id": edge.target_id,
                        "edge_type": edge.edge_type,
                        "old_weight": edge.old_weight,
                        "new_weight": edge.new_weight,
                    }
                    for edge in receipt.reinforced_edges
                ],
            },
            "after": {
                "rank": _rank(second, "implementation"),
                "graph_activation": second_target.graph_activation,
                "explanation": second_target.explain(),
            },
            "implemented_by_weight": {
                "before": edge_before,
                "after": edge_after,
            },
        }


def expire_nodes(
    database: str | Path | None,
    older_than_days: float,
    *,
    dry_run: bool = False,
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> dict[str, Any]:
    resolution = resolve_database(
        database, environ=os.environ if environ is None else environ, home=home
    )
    if not resolution.path.is_file():
        raise FileNotFoundError(f"database does not exist: {resolution.path}")
    with NeuronTicketsLibrary(resolution.path) as engine:
        result = engine.expire_unused_nodes(older_than_days, now=now, dry_run=dry_run)
    result["database"] = str(resolution.path)
    result["database_source"] = resolution.source
    return result


class _ReadOnlyStore:
    """Minimal store for TicketBoard.list over a read-only SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection


def list_tickets(
    database: str | Path | None,
    *,
    environ: Mapping[str, str] | None = None,
    home: str | Path | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Return the ticket catalogue through the same filter as MCP list_tickets.

    The database is opened read-only (no schema creation, no migration), so it
    is safe while the shared server holds the WAL database open.
    """
    resolution = resolve_database(
        database, environ=os.environ if environ is None else environ, home=home
    )
    if not resolution.path.is_file():
        raise FileNotFoundError(f"database does not exist: {resolution.path}")
    connection = sqlite3.connect(
        f"{resolution.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            listing = TicketBoard(_ReadOnlyStore(connection)).list(**filters)  # type: ignore[arg-type]
        except sqlite3.OperationalError as error:
            raise ValueError(f"database has no readable ticket table: {error}") from error
    finally:
        connection.close()
    return {
        **listing,
        "database": str(resolution.path),
        "database_source": resolution.source,
    }


def _positive_days(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive number of days") from error
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of days")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="neuron-tickets-library")
    subparsers = parser.add_subparsers(dest="command", required=True)
    demo_parser = subparsers.add_parser("demo", help="Run the vertical slice demo")
    demo_parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Optional SQLite path. The default uses an in-memory database.",
    )
    subparsers.add_parser("eval", help="Compare hybrid and graph retrieval")
    benchmark_parser = subparsers.add_parser(
        "benchmark", help="Run a frozen real-corpus benchmark"
    )
    benchmark_parser.add_argument("--fixture", type=Path, required=True)
    benchmark_parser.add_argument("--gold", type=Path, required=True)
    benchmark_parser.add_argument("--output", type=Path, default=None)
    expire_parser = subparsers.add_parser(
        "expire-nodes",
        help="Delete nodes not successfully used within N days (opt-in, explicit only)",
    )
    expire_parser.add_argument(
        "--database",
        default=None,
        help=(
            "Existing SQLite database to expire "
            "(default: NTL_DATABASE or the shared database home)"
        ),
    )
    expire_parser.add_argument(
        "--older-than-days",
        type=_positive_days,
        required=True,
        help="Expire nodes whose last successful use (or creation, if never used) is older",
    )
    expire_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List the nodes that would expire without deleting anything",
    )
    tickets_parser = subparsers.add_parser(
        "list-tickets",
        help="Print the shared ticket catalogue as JSON (read-only, same filter as MCP list_tickets)",
    )
    tickets_parser.add_argument(
        "--database",
        default=None,
        help="Existing SQLite database (default: NTL_DATABASE or the shared database home)",
    )
    tickets_parser.add_argument("--state", choices=("active", "archived", "all"), default=None)
    tickets_parser.add_argument("--due", action="store_true", help="Only tickets whose review_by is on or before as_of")
    tickets_parser.add_argument("--as-of", default=None, help="Cutoff date YYYY-MM-DD for --due (default: today)")
    tickets_parser.add_argument("--owner", default=None)
    tickets_parser.add_argument("--repository", default=None)
    tickets_parser.add_argument(
        "--sort", choices=("newest", "updated", "review_by"), default=None
    )
    tickets_parser.add_argument("--page", type=int, default=None)
    args = parser.parse_args(argv)

    if args.command == "demo":
        result = run_demo(args.db or ":memory:")
    elif args.command == "eval":
        result = evaluate()
    elif args.command == "expire-nodes":
        try:
            result = expire_nodes(
                args.database, args.older_than_days, dry_run=args.dry_run
            )
        except (ValueError, FileNotFoundError) as error:
            parser.error(str(error))
    elif args.command == "list-tickets":
        filters = {
            key: value
            for key, value in {
                "state": args.state,
                "as_of": args.as_of,
                "owner": args.owner,
                "repository": args.repository,
                "sort": args.sort,
                "page": args.page,
            }.items()
            if value is not None
        }
        if args.due:
            filters["due"] = True
        try:
            result = list_tickets(args.database, **filters)
        except (ValueError, FileNotFoundError) as error:
            parser.error(str(error))
    else:
        result = run_benchmark(args.fixture, args.gold)
        if args.output is not None:
            write_benchmark_result(args.output, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _rank(trace: object, node_id: str) -> int:
    hits = getattr(trace, "hits")
    return next(
        index
        for index, hit in enumerate(hits, start=1)
        if hit.node.node_id == node_id
    )
