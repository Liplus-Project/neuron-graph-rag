from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library.decision_wiki_import import WikiSource, build_payload, import_atomically
from neuron_tickets_library.decision_wiki_incremental import parse_edges
from tools.import_decision_wikis_incremental import dry_run, write


REGISTERED = {"supersedes", "depends_on", "conflicts_with", "refines", "informs"}


def _page(resolution: str, *edges: str) -> str:
    return f"## Current resolution\n\n{resolution}\n\n## Edges\n\n" + "".join(f"{edge}\n" for edge in edges)


class _Wiki:
    """A one-repository Decision Structure Wiki written to disk."""

    def __init__(self, root: Path) -> None:
        self.clone = root / "one.wiki"
        self.clone.mkdir()
        self.rows: dict[str, tuple[str, str]] = {}

    def put(self, slug: str, resolution: str, *edges: str, state: str = "active") -> None:
        self.rows[slug] = (state, resolution)
        (self.clone / f"{slug}.md").write_text(_page(resolution, *edges), encoding="utf-8")

    def source(self, commit: str = "a" * 40) -> WikiSource:
        index = self.clone / "Decision-Structure.md"
        index.write_text(
            "| Node | State | Current resolution |\n| --- | --- | --- |\n"
            + "".join(
                f"| [{slug}](https://github.com/Example/one/wiki/{slug}) | {state} | {resolution} |\n"
                for slug, (state, resolution) in self.rows.items()
            ),
            encoding="utf-8",
        )
        return WikiSource("Example/one", self.clone, index, commit)


def _link(slug: str) -> str:
    return f"[{slug}]({slug})"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class IncrementalImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.wiki = _Wiki(self.root)
        self.wiki.put("base", "Base resolution", "- **depends on** none")
        self.wiki.put("old", "Old resolution", "- **depends on** " + _link("base"))
        self.database = self.root / "db" / "knowledge.db"
        payload, _ = build_payload((self.wiki.source(),))
        import_atomically(self.database, payload)

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _judgment(self, identity: str) -> dict:
        with NeuronTicketsLibrary(self.database) as engine:
            return engine.judgments.get(identity)

    def _count(self) -> int:
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute("SELECT COUNT(*) FROM judgments").fetchone()[0]

    def test_dry_run_writes_nothing(self) -> None:
        self.wiki.put("fresh", "Fresh resolution", "- **depends on** " + _link("base"))
        before = _sha(self.database)
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["counts"]["add"], 1)
        self.assertEqual(_sha(self.database), before)
        # A read-only WAL reader may create an empty -wal; it must carry no frames.
        wal = self.database.with_name(self.database.name + "-wal")
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
        self.assertEqual(sorted(path.name for path in self.database.parent.iterdir() if "pre-wiki-increment" in path.name), [])
        self.assertEqual(self._count(), 2)

    def test_add_writes_targets_first_and_backs_up_next_to_database(self) -> None:
        # "a-new" depends on "z-new": alphabetical order would write the dependent first.
        self.wiki.put("a-new", "A new", "- **depends on** " + _link("z-new"))
        self.wiki.put("z-new", "Z new", "- **informs** " + _link("base"))
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual([item["judgment_id"] for item in result["written"]], ["one:z-new", "one:a-new"])
        backup = Path(result["backup"])
        self.assertEqual(backup.parent, self.database.parent)
        with closing(sqlite3.connect(backup)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM judgments").fetchone()[0], 2)
        added = self._judgment("one:a-new")
        self.assertEqual(added["revision"], 1)
        self.assertEqual(added["provenance"]["wiki_commit"], "b" * 40)
        self.assertEqual(added["provenance"]["import_mode"], "incremental")
        self.assertEqual([(r["relation_type"], r["target_id"]) for r in added["relations"]], [("depends_on", "one:z-new")])
        with NeuronTicketsLibrary(self.database) as engine:
            self.assertEqual(engine.store.get_node("one:a-new").text.split("\n")[0], "A new")
        again = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(again["written"], [])
        self.assertIsNone(again["backup"])

    def test_supersede_archives_active_predecessor(self) -> None:
        self.wiki.put("new", "New resolution", "- **supersedes** " + _link("old"))
        self.wiki.rows["old"] = ("superseded", "Old resolution")
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual([(item["action"], item["judgment_id"]) for item in result["written"]], [("supersede", "one:new")])
        old = self._judgment("one:old")
        self.assertEqual((old["lifecycle"], old["superseded_by"]), ("archived", "one:new"))

    def test_supersedes_of_inactive_predecessor_is_skipped(self) -> None:
        self.wiki.put("first", "First", "- **supersedes** " + _link("old"))
        self.wiki.put("second", "Second", "- **supersedes** " + _link("old"))
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        actions = {item["judgment_id"]: item["action"] for item in plan["operations"]}
        self.assertEqual(actions["one:first"], "supersede")
        self.assertEqual(actions["one:second"], "add")
        self.assertIn(
            {"judgment_id": "one:second", "line": "- **supersedes** [old](old)",
             "reason": "supersedes target is not active (superseded by one:first)"},
            plan["skipped_edges"],
        )

    def test_one_successor_supersedes_several_active_predecessors(self) -> None:
        self.wiki.put("first", "First", "- **depends on** " + _link("base"))
        self.wiki.put("merged", "Merged", "- **supersedes** " + _link("old"), "- **supersedes** " + _link("first"))
        self.wiki.rows["old"] = ("superseded", "Old resolution")
        self.wiki.rows["first"] = ("superseded", "First")
        result = write((self.wiki.source("b" * 40),), self.database)
        supersede = [item for item in result["operations"] if item["action"] == "supersede"]
        self.assertEqual(
            supersede[0]["predecessors"],
            [{"judgment_id": "one:old", "expected_revision": 1},
             {"judgment_id": "one:first", "expected_revision": 1}],
        )
        self.assertEqual(result["blocked"], [])
        for identity in ("one:old", "one:first"):
            predecessor = self._judgment(identity)
            self.assertEqual((predecessor["lifecycle"], predecessor["superseded_by"]), ("archived", "one:merged"))
        merged = self._judgment("one:merged")
        self.assertEqual(
            sorted((r["relation_type"], r["target_id"]) for r in merged["relations"]),
            [("supersedes", "one:first"), ("supersedes", "one:old")],
        )

    def test_revise_only_while_store_still_holds_the_imported_revision(self) -> None:
        self.wiki.put("old", "Old resolution, revised", "- **depends on** " + _link("base"))
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual([(item["action"], item["revision"]) for item in result["written"]], [("revise", 2)])
        revised = self._judgment("one:old")
        self.assertEqual(revised["statement"], "Old resolution, revised")
        self.assertEqual(revised["provenance"]["wiki_commit"], "b" * 40)
        self.assertEqual(self._judgment("one:base")["revision"], 1)

    def test_revise_with_an_edge_to_an_unwritable_target_is_blocked(self) -> None:
        # "base" is renamed in the wiki, so "decision-base" is blocked as a possible identity change.
        del self.wiki.rows["base"]
        self.wiki.put("decision-base", "Base resolution", "- **depends on** none")
        self.wiki.put("old", "Old resolution, revised", "- **depends on** " + _link("decision-base"))
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["operations"], [])
        self.assertIn(
            {"judgment_id": "one:old",
             "reason": "relation target cannot be written in this plan, so a revise would drop its edge: one:decision-base"},
            plan["blocked"],
        )
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(result["written"], [])
        old = self._judgment("one:old")
        self.assertEqual(old["revision"], 1)
        self.assertEqual([(r["relation_type"], r["target_id"]) for r in old["relations"]], [("depends_on", "one:base")])

    def test_mutual_conflict_between_new_judgments_is_written_with_a_link(self) -> None:
        self.wiki.put("p-new", "P new", "- **conflicts with** " + _link("q-new"), state="archived")
        self.wiki.put("q-new", "Q new", "- **conflicts with** " + _link("p-new"))
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(
            [(item["action"], item["judgment_id"], item["revision"]) for item in result["written"]],
            [("add", "one:p-new", 1), ("add", "one:q-new", 1), ("link", "one:p-new", 2), ("archive", "one:p-new", 2)],
        )
        self.assertEqual(result["blocked"], [])
        self.assertEqual(result["counts"]["skipped_edges"], 0)
        for source, target in (("one:p-new", "one:q-new"), ("one:q-new", "one:p-new")):
            relations = self._judgment(source)["relations"]
            self.assertEqual([(r["relation_type"], r["target_id"]) for r in relations], [("conflicts_with", target)])
        again = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(again["written"], [])

    def test_link_keeps_the_supersedes_relation_of_a_successor(self) -> None:
        self.wiki.put("p-new", "P new", "- **supersedes** " + _link("old"), "- **informs** " + _link("q-new"))
        self.wiki.put("q-new", "Q new", "- **depends on** " + _link("p-new"))
        self.wiki.rows["old"] = ("superseded", "Old resolution")
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(
            [(item["action"], item["judgment_id"]) for item in result["written"]],
            [("supersede", "one:p-new"), ("add", "one:q-new"), ("link", "one:p-new")],
        )
        relations = self._judgment("one:p-new")["relations"]
        self.assertEqual(
            sorted((r["relation_type"], r["target_id"]) for r in relations),
            [("informs", "one:q-new"), ("supersedes", "one:old")],
        )
        self.assertEqual(self._judgment("one:old")["superseded_by"], "one:p-new")

    def test_changed_on_both_sides_is_listed_and_not_written(self) -> None:
        with NeuronTicketsLibrary(self.database) as engine:
            engine.judgments.update(
                "one:old", "Store-side rewrite", "Edited through write_judgment",
                {"source": "dialogue"}, expected_revision=1,
                relations=[{"target_id": "one:base", "relation_type": "depends_on"}],
            )
        self.wiki.put("old", "Wiki-side rewrite", "- **depends on** " + _link("base"))
        before = _sha(self.database)
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(result["written"], [])
        self.assertEqual(_sha(self.database), before)
        self.assertEqual(
            result["changed_on_both_sides"],
            [{"judgment_id": "one:old", "reason": "changed on both sides", "current_revision": 2, "imported_revision": 1}],
        )
        self.assertEqual(self._judgment("one:old")["statement"], "Store-side rewrite")

    def test_unregistered_relation_is_counted_with_its_line(self) -> None:
        self.wiki.put(
            "fresh", "Fresh",
            "- **depends on** " + _link("base"),
            "- **clarifies** " + _link("old"),
            "- 隣接: `old-entry` —— prose form",
        )
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["skipped_edge_reasons"], {"unparsed edge line": 1, "unregistered relation type: clarifies": 1})
        self.assertIn(
            {"judgment_id": "one:fresh", "line": "- **clarifies** [old](old)", "reason": "unregistered relation type: clarifies"},
            plan["skipped_edges"],
        )
        result = write((self.wiki.source("b" * 40),), self.database)
        relations = self._judgment("one:fresh")["relations"]
        self.assertEqual([(r["relation_type"], r["target_id"]) for r in relations], [("depends_on", "one:base")])
        self.assertEqual(result["counts"]["skipped_edges"], 2)

    def test_relates_to_is_written_as_informs_from_the_writing_page(self) -> None:
        self.wiki.put(
            "fresh", "Fresh",
            "- **relates to** " + _link("old") + " — prose",
            "- `base` に **depends on** — target-first form",
        )
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["skipped_edges"], [])
        write((self.wiki.source("b" * 40),), self.database)
        relations = self._judgment("one:fresh")["relations"]
        self.assertEqual(
            sorted((r["relation_type"], r["target_id"]) for r in relations),
            [("depends_on", "one:base"), ("informs", "one:old")],
        )
        self.assertNotIn("informs", [r["relation_type"] for r in self._judgment("one:old")["relations"]])

    def _restate(self, identity: str, relations: list[dict[str, str]], **content: object) -> None:
        """Write a revision with the given relations; content defaults to the current one."""
        with NeuronTicketsLibrary(self.database) as engine:
            current = engine.judgments.get(identity)
            engine.judgments.update(
                identity, content.get("statement", current["statement"]),
                content.get("rationale", current["rationale"]),
                content.get("provenance", current["provenance"]),
                expected_revision=current["revision"], relations=relations,
            )

    def test_unchanged_page_gets_the_edges_the_store_lacks(self) -> None:
        # The store holds the imported content of "old" but not its depends_on edge, as when the
        # edge reader learns a label after the import; it also holds an edge the wiki lacks.
        self._restate("one:old", [{"target_id": "one:base", "relation_type": "conflicts_with"}])
        before = self._judgment("one:old")
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["counts"]["unchanged"], 2)
        self.assertEqual(
            plan["operations"],
            [{"action": "add_edges", "judgment_id": "one:old", "expected_revision": 2, "relations": [
                {"target_id": "one:base", "relation_type": "conflicts_with"},
                {"target_id": "one:base", "relation_type": "depends_on"},
            ]}],
        )
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual([(item["action"], item["revision"]) for item in result["written"]], [("add_edges", 3)])
        after = self._judgment("one:old")
        for key in ("statement", "rationale", "provenance"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(
            sorted((r["relation_type"], r["target_id"]) for r in after["relations"]),
            [("conflicts_with", "one:base"), ("depends_on", "one:base")],
        )
        again = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(again["operations"], [])
        self.assertEqual(again["blocked"], [])

    def test_edges_after_a_store_side_change_only_while_store_relations_are_in_the_wiki(self) -> None:
        rewrite = {"statement": "Store-side rewrite", "rationale": "Edited", "provenance": {"source": "dialogue"}}
        self._restate("one:old", [{"target_id": "one:base", "relation_type": "conflicts_with"}], **rewrite)
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["operations"], [])
        self.assertEqual(plan["store_only_changed"], ["one:old"])
        self.assertIn(
            {"judgment_id": "one:old", "reason": "wiki has edges the store lacks but store changed after import "
             "and holds relations the wiki lacks"},
            plan["blocked"],
        )
        self.assertEqual(write((self.wiki.source("b" * 40),), self.database)["written"], [])
        self.assertEqual(self._judgment("one:old")["revision"], 2)

        self._restate("one:old", [], **rewrite)
        result = write((self.wiki.source("b" * 40),), self.database)
        self.assertEqual([(item["action"], item["revision"]) for item in result["written"]], [("add_edges", 4)])
        after = self._judgment("one:old")
        self.assertEqual((after["statement"], after["provenance"]), ("Store-side rewrite", {"source": "dialogue"}))
        self.assertEqual([(r["relation_type"], r["target_id"]) for r in after["relations"]], [("depends_on", "one:base")])
        self.assertEqual(dry_run((self.wiki.source("b" * 40),), self.database)["operations"], [])

    def test_slug_change_of_a_stored_judgment_is_blocked(self) -> None:
        del self.wiki.rows["old"]
        self.wiki.put("decision-old", "Old resolution", "- **depends on** " + _link("base"))
        plan = dry_run((self.wiki.source("b" * 40),), self.database)
        self.assertEqual(plan["operations"], [])
        self.assertEqual(plan["absent_from_index"], ["one:old"])
        self.assertEqual(
            plan["blocked"],
            [{"judgment_id": "one:decision-old", "reason": "possible identity change of stored judgment: one:old"}],
        )

    def test_missing_database_is_never_created(self) -> None:
        missing = self.root / "absent" / "knowledge.db"
        with self.assertRaises(FileNotFoundError):
            write((self.wiki.source(),), missing)
        self.assertFalse(missing.parent.exists())


class EdgeParsingTests(unittest.TestCase):
    def test_target_is_taken_from_the_head_before_the_dash(self) -> None:
        page = _page("R", "- **supersedes** [`a`](https://github.com/Example/one/wiki/a) — prose naming [`b`](https://github.com/Example/one/wiki/b)")
        edges, skipped = parse_edges(page, "Example/one", REGISTERED)
        self.assertEqual([(kind, slug) for kind, _, slug, _ in edges], [("supersedes", "a")])
        self.assertEqual(skipped, [])

    def test_unparsed_lines_are_reported_not_raised(self) -> None:
        page = _page(
            "R",
            "- 隣接する判断として `a-entry` を参照",
            "- **depends on** [a](a), [b](b)",
            "- なし",
        )
        edges, skipped = parse_edges(page, "Example/one", REGISTERED)
        self.assertEqual(edges, [])
        self.assertEqual([reason for _, reason in skipped], ["unparsed edge line", "edge line has multiple targets"])

    def test_relates_to_is_read_as_informs_toward_the_target(self) -> None:
        page = _page("R", "- **relates to** [`a-entry`](https://github.com/Example/two/wiki/a-entry) — prose")
        edges, skipped = parse_edges(page, "Example/one", REGISTERED)
        self.assertEqual([(kind, repository, slug) for kind, repository, slug, _ in edges], [("informs", "Example/two", "a-entry")])
        self.assertEqual(skipped, [])

    def test_relates_to_stays_unregistered_without_informs(self) -> None:
        page = _page("R", "- **relates to** [a](a)")
        edges, skipped = parse_edges(page, "Example/one", REGISTERED - {"informs"})
        self.assertEqual(edges, [])
        self.assertEqual([reason for _, reason in skipped], ["unregistered relation type: relates to"])

    def test_target_first_form_is_read_like_the_label_first_form(self) -> None:
        page = _page(
            "R",
            "- `a-entry` に **depends on** — target in backticks",
            "- `b-entry` に **relates to** — bold label",
            "- `c-entry` に relates to —— plain label, prose naming [d](d)",
            "- `e-entry` に **clarifies** — unregistered label",
            "- `f-entry` で扱った論点とは別の軸",
        )
        edges, skipped = parse_edges(page, "Example/one", REGISTERED)
        self.assertEqual(
            [(kind, repository, slug) for kind, repository, slug, _ in edges],
            [("depends_on", "Example/one", "a-entry"), ("informs", "Example/one", "b-entry"), ("informs", "Example/one", "c-entry")],
        )
        self.assertEqual(
            [reason for _, reason in skipped],
            ["unregistered relation type: clarifies", "unparsed edge line"],
        )

if __name__ == "__main__":
    unittest.main()
