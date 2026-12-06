from __future__ import annotations

import json
import unittest
from collections import Counter
from pathlib import Path

from neuron_tickets_library.benchmark import _cohort_metrics, read_gold, run_benchmark
from neuron_tickets_library.d1_fixture import read_fixture
from tools.acquire_d1_fixture import assert_connected


FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "d1_liplus_benchmark.json"
GOLD = FIXTURES / "d1_liplus_benchmark.gold.json"
PROVENANCE = FIXTURES / "d1_liplus_benchmark.provenance.json"
RESULT = FIXTURES / "d1_liplus_benchmark.result.json"


class RealCorpusBenchmarkContractTest(unittest.TestCase):
    def test_gold_is_canonical_and_fixes_twelve_balanced_cases(self) -> None:
        gold = read_gold(GOLD)
        canonical = json.dumps(gold, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

        self.assertEqual(GOLD.read_text(encoding="utf-8"), canonical)
        self.assertEqual(len(gold["cases"]), 12)
        self.assertEqual(
            Counter(case["cohort"] for case in gold["cases"]),
            {
                "direct_lookup": 4,
                "relation": 4,
                "negative_control": 4,
            },
        )
        relation_hops = Counter(
            len(case["expected_path"])
            for case in gold["cases"]
            if case["cohort"] == "relation"
        )
        self.assertEqual(relation_hops, {1: 2, 2: 2})

    def test_fixture_is_canonical_connected_and_matches_gold_nodes(self) -> None:
        fixture = read_fixture(FIXTURE)
        gold = read_gold(GOLD)
        canonical = (
            json.dumps(fixture, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )

        self.assertEqual(FIXTURE.read_text(encoding="utf-8"), canonical)
        self.assertEqual(len(fixture["nodes"]), 12)
        self.assertEqual(len(fixture["edges"]), 26)
        self.assertEqual(
            {edge["edge_type"] for edge in fixture["edges"]}, {"mention"}
        )
        assert_connected(fixture)
        node_ids = {node["node_id"] for node in fixture["nodes"]}
        self.assertTrue(
            all(case["expected_node_id"] in node_ids for case in gold["cases"])
        )

    def test_provenance_proves_read_only_acquisition(self) -> None:
        report = json.loads(PROVENANCE.read_text(encoding="utf-8"))

        self.assertEqual(report["result"]["nodes_included"], 12)
        self.assertEqual(report["result"]["edges_included"], 26)
        self.assertTrue(
            all(value == 0 for value in report["read_only_evidence"]["rows_written"])
        )
        self.assertTrue(
            all(value == 0 for value in report["read_only_evidence"]["changes"])
        )
        self.assertFalse(any(report["read_only_evidence"]["changed_db"]))
        self.assertTrue(report["source"]["schema_fingerprint"].startswith("sha256:"))
        self.assertEqual(report["source"]["types"], ["wiki_doc"])
        self.assertEqual(report["known_gaps"], [])

    def test_checked_result_matches_frozen_inputs(self) -> None:
        checked = json.loads(RESULT.read_text(encoding="utf-8"))
        regenerated = run_benchmark(FIXTURE, GOLD)
        canonical = (
            json.dumps(checked, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )

        self.assertEqual(RESULT.read_text(encoding="utf-8"), canonical)
        self.assertEqual(regenerated, checked)
        self.assertEqual(
            {item["id"]: item["status"] for item in checked["hypotheses"]},
            {
                "H1": "supported",
                "H2": "unsupported",
                "H3": "supported",
                "H4": "supported",
            },
        )
        self.assertTrue(all(item["matched"] for item in checked["explanations"]))
        self.assertEqual(checked["feedback"]["uncredited_edge_changes"], [])
        self.assertEqual(checked["feedback"]["non_target_rank_changes"], [])

    def test_mrr_uses_sequential_addition_not_builtin_float_sum(self) -> None:
        # Frozen relation cohort. Left-to-right binary64 addition gives
        # 0.25833333333333336; the compensated built-in sum of Python 3.12+
        # gives 0.2583333333333333. The canonical value is the former on
        # every supported interpreter.
        metrics = _cohort_metrics([{"rank": rank} for rank in (3, 3, 5, 6)])

        self.assertEqual(metrics["mean_reciprocal_rank"], 0.25833333333333336)
        self.assertEqual(metrics["hit_at_3"], 0.5)

    def test_checked_mrr_equals_sequential_sum_of_checked_ranks(self) -> None:
        checked = json.loads(RESULT.read_text(encoding="utf-8"))

        for arm in ("baseline_hybrid", "graph_integrated"):
            summaries = [checked["metrics"][arm]["overall"]]
            summaries.extend(checked["metrics"][arm]["cohorts"].values())
            for summary in summaries:
                ranks = summary["ranks"]
                total = 0.0
                for rank in ranks:
                    total += 1.0 / rank
                with self.subTest(arm=arm, ranks=ranks):
                    self.assertEqual(
                        summary["mean_reciprocal_rank"], total / len(ranks)
                    )


if __name__ == "__main__":
    unittest.main()
