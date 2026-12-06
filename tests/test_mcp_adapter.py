from __future__ import annotations

import importlib.util
from importlib.metadata import version as distribution_version
import asyncio
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

NODE_PROVENANCE = {"writer": "Luna", "source_refs": ["https://github.com/Liplus-Project/neuron-tickets-library/issues/311"]}

MCP_AVAILABLE = importlib.util.find_spec("mcp") is not None

if MCP_AVAILABLE:
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    import httpx2

    from neuron_tickets_library_mcp.server import (
        CONFIRMED_OUTCOME_DESCRIPTION,
        CONFIRMED_SOURCE_USE_DESCRIPTION,
        CONTRACT_VERSION,
        DEACTIVATION_OUTCOME_DESCRIPTION,
        OUTCOME_DESCRIPTION,
        SEARCH_DESCRIPTION,
        SOFT_START_OUTCOME_DESCRIPTION,
        SOFT_START_SOURCE_USE_DESCRIPTION,
        SOURCE_USE_DESCRIPTION,
        FeedbackMCPAdapter,
        _build_parser,
    )
    from neuron_tickets_library_mcp.http_server import LEGACY_TOKEN_ENV, TOKEN_ENV, create_http_app
    from neuron_tickets_library_mcp.shared_proxy import _probe

from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library.evidence_feedback import EngineConfig


@unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
class MCPAdapterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "ntl.sqlite"
        with NeuronTicketsLibrary(self.database) as engine:
            engine.add_document("decision", "cache invalidation decision", metadata={"node_provenance": NODE_PROVENANCE})
            engine.add_document("implementation", "implementation detail")
            engine.add_document("alternate", "alternate approach")
            engine.add_edge("decision", "implementation", "implemented_by", weight=0.7)
            engine.add_edge("decision", "alternate", "implemented_by", weight=0.6)
        self.adapter = FeedbackMCPAdapter(self.database)

    def tearDown(self) -> None:
        self.adapter.close()
        self.temporary.cleanup()

    def _persistent_state(self) -> dict[str, list[tuple[object, ...]]]:
        connection = self.adapter.engine.store.connection
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: sorted(
                (tuple(row) for row in connection.execute(f'SELECT * FROM "{table}"')),
                key=repr,
            )
            for table in tables
        }

    async def test_tools_list_contract_and_structured_search_result(self) -> None:
        listed = await self.adapter.list_tools()
        self.assertEqual(
            [tool.name for tool in listed.tools],
            [
                "search", "record_source_use", "record_outcome", "write_judgment",
                "search_judgments", "get_judgment", "traverse_judgments",
                "read_relation_type_registry", "write_relation_type_registry",
                "write_ticket", "list_tickets", "get_ticket", "traverse_tickets",
            ],
        )
        self.assertEqual(
            [tool.description for tool in listed.tools[:3]],
            [SEARCH_DESCRIPTION, SOURCE_USE_DESCRIPTION, OUTCOME_DESCRIPTION],
        )
        self.assertEqual(
            [tool.annotations.idempotent_hint for tool in listed.tools],
            [False, True, True, False, True, True, True, True, False, False, True, True, True],
        )
        for tool in listed.tools[:3]:
            self.assertFalse(tool.annotations.read_only_hint)
            self.assertFalse(tool.annotations.destructive_hint)
            self.assertFalse(tool.annotations.open_world_hint)
            self.assertFalse(tool.input_schema["additionalProperties"])
            self.assertFalse(tool.output_schema["additionalProperties"])
        self.assertTrue(listed.tools[3].annotations.destructive_hint)
        judgment_search = next(tool for tool in listed.tools if tool.name == "search_judgments")
        self.assertIn("read-only", judgment_search.description)
        self.assertIn("decisions or handoff assumptions", judgment_search.description)
        self.assertIn("other AI sessions on this PC", judgment_search.description)
        self.assertIn("without creating a retrieval trace", judgment_search.description)
        self.assertFalse(listed.tools[3].input_schema["additionalProperties"])
        self.assertFalse(listed.tools[3].output_schema["additionalProperties"])
        for tool in listed.tools[4:8]:
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertFalse(tool.annotations.destructive_hint)
            self.assertTrue(tool.annotations.idempotent_hint)
            self.assertFalse(tool.annotations.open_world_hint)
            self.assertFalse(tool.input_schema["additionalProperties"])
            self.assertFalse(tool.output_schema["additionalProperties"])
        self.assertFalse(listed.tools[8].annotations.read_only_hint)
        self.assertFalse(listed.tools[8].annotations.destructive_hint)
        self.assertFalse(listed.tools[8].annotations.idempotent_hint)
        self.assertFalse(listed.tools[8].annotations.open_world_hint)
        self.assertFalse(listed.tools[8].input_schema["additionalProperties"])
        self.assertFalse(listed.tools[8].output_schema["additionalProperties"])

        result = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "cache invalidation",
                },
            ),
        )
        self.assertFalse(result.is_error)
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        self.assertEqual(next(hit for hit in result.structured_content["hits"] if hit["node_id"] == "decision")["metadata"]["node_provenance"], NODE_PROVENANCE)
        self.assertIsNone(result.structured_content["trace_expires_at"])
        provenance = result.structured_content["effective_config_provenance"]
        self.assertEqual(provenance["search_surface"], "combined")
        self.assertEqual(provenance["effective_config"]["retrieval"]["sparse_weight"], 0.55)
        self.assertEqual(provenance["effective_config"]["feedback"]["maximum_edge_weight"], 2.0)
        self.assertTrue(provenance["retrieval_config_fingerprint"].startswith("sha256:"))
        self.assertTrue(provenance["full_config_fingerprint"].startswith("sha256:"))
        self.assertTrue(all(hit["source_use_stage"] == "retrieved" for hit in result.structured_content["hits"]))

    async def test_feedback_loop_and_safe_tool_errors(self) -> None:
        search = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={"contract_version": CONTRACT_VERSION, "query": "cache invalidation", "limit": 2},
            ),
        )
        trace_id = search.structured_content["trace_id"]
        node_id = "implementation"
        source_use_arguments = {
            "contract_version": CONTRACT_VERSION,
            "idempotency_key": "answer-7-source-use-1",
            "trace_id": trace_id,
            "events": [
                {"node_id": node_id, "stage": "selected"},
                {"node_id": node_id, "stage": "validated"},
                {"node_id": node_id, "stage": "used"},
            ],
        }
        source_use = await self.adapter.call_tool(
            None, types.CallToolRequestParams(name="record_source_use", arguments=source_use_arguments)
        )
        replay = await self.adapter.call_tool(
            None, types.CallToolRequestParams(name="record_source_use", arguments=source_use_arguments)
        )
        self.assertFalse(source_use.is_error)
        self.assertEqual(replay.structured_content, source_use.structured_content)
        self.assertEqual(source_use.structured_content["newly_used_node_ids"], [node_id])

        outcome = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_outcome",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "outcome-1",
                    "trace_id": trace_id,
                    "node_ids": [node_id],
                    "outcome": "rolled_back",
                    "summary": "the decision was rolled back",
                },
            ),
        )
        self.assertFalse(outcome.is_error)
        self.assertFalse(outcome.structured_content["reinforcement_applied"])

        invalid = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={"contract_version": "secret query text", "query": "private value"},
            ),
        )
        self.assertTrue(invalid.is_error)
        error = json.loads(invalid.content[0].text)
        self.assertEqual(error["code"], "unsupported_contract_version")
        self.assertNotIn("secret query text", invalid.content[0].text)
        self.assertNotIn("private value", invalid.content[0].text)

    async def test_judgment_write_uses_atomic_domain_surface(self) -> None:
        added = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="write_judgment",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "action": "add",
                    "judgment_id": "mcp-judgment",
                    "statement": "Use the domain API",
                    "rationale": "Raw SQL is outside the model-facing contract",
                    "provenance": {"source": "test"},
                },
            ),
        )
        self.assertFalse(added.is_error)
        self.assertEqual(added.structured_content["judgment"]["revision"], 1)
        stale = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="write_judgment",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "action": "update",
                    "judgment_id": "mcp-judgment",
                    "statement": "Changed",
                    "rationale": "Stale writes fail closed",
                    "provenance": {"source": "test"},
                    "expected_revision": 2,
                },
            ),
        )
        self.assertTrue(stale.is_error)
        self.assertEqual(
            self.adapter.engine.judgments.get("mcp-judgment")["statement"],
            "Use the domain API",
        )

    async def test_judgment_read_tools_are_filtered_exact_and_persist_nothing(self) -> None:
        graph = self.adapter.engine.judgments
        graph.add(
            "one:root", "Root judgment", "Canonical root",
            {"repository": "Liplus-Project/one", "source": "wiki"},
        )
        graph.add(
            "one:child", "Child judgment", "Supports root",
            {"repository": "Liplus-Project/one", "source": "wiki"},
            relations=[{"target_id": "one:root", "relation_type": "supports"}],
        )
        graph.add(
            "two:legacy", "Legacy judgment", "Archived state",
            {"repository": "Liplus-Project/two", "source": "wiki"},
        )
        graph.archive("two:legacy", expected_revision=1)
        before = self._persistent_state()

        searched = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search_judgments",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "judgment",
                    "repository": "one",
                },
            ),
        )
        self.assertFalse(searched.is_error)
        self.assertEqual(
            {item["judgment_id"] for item in searched.structured_content["judgments"]},
            {"one:root", "one:child"},
        )
        self.assertTrue(all("explanation" in item for item in searched.structured_content["judgments"]))

        exact = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="get_judgment",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "judgment_id": "two:legacy",
                },
            ),
        )
        self.assertFalse(exact.is_error)
        self.assertEqual(exact.structured_content["judgment"]["lifecycle"], "archived")

        traversed = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="traverse_judgments",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "judgment_id": "one:root",
                    "direction": "incoming",
                    "relation_type": "supports",
                    "max_hops": 2,
                },
            ),
        )
        self.assertFalse(traversed.is_error)
        self.assertEqual(
            [item["judgment"]["judgment_id"] for item in traversed.structured_content["results"]],
            ["one:child"],
        )

        invalid = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search_judgments",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "judgment",
                    "unexpected": True,
                },
            ),
        )
        self.assertTrue(invalid.is_error)
        self.assertEqual(json.loads(invalid.content[0].text)["code"], "invalid_argument")
        self.assertEqual(self._persistent_state(), before)

    async def test_judgment_reads_drop_duplicate_body_and_offer_body_free_view(self) -> None:
        graph = self.adapter.engine.judgments
        page = "# Root" + chr(10) * 2 + "Full wiki page body"
        graph.add(
            "one:root", "Root judgment", page,
            {"repository": "Liplus-Project/one", "page_body": page, "wiki_url": "u"},
        )
        graph.add(
            "one:child", "Child judgment", "Child rationale",
            {"repository": "Liplus-Project/one", "page_body": "Different page"},
            relations=[{"target_id": "one:root", "relation_type": "supports"}],
        )
        listed = await self.adapter.list_tools(None)
        for name in ("search_judgments", "traverse_judgments"):
            tool = next(item for item in listed.tools if item.name == name)
            self.assertIs(tool.input_schema["properties"]["include_body"]["default"], True)
            self.assertIn("list review candidates", tool.description)
            self.assertIn("read its body with get_judgment", tool.description)
        before = self._persistent_state()

        async def call(name: str, **arguments: object) -> types.CallToolResult:
            return await self.adapter.call_tool(
                None,
                types.CallToolRequestParams(
                    name=name, arguments={"contract_version": CONTRACT_VERSION, **arguments}
                ),
            )

        searched = await call("search_judgments", query="judgment")
        self.assertFalse(searched.is_error)
        by_id = {item["judgment_id"]: item for item in searched.structured_content["judgments"]}
        self.assertEqual(by_id["one:root"]["rationale"], page)
        self.assertEqual(
            by_id["one:root"]["provenance"],
            {"repository": "Liplus-Project/one", "wiki_url": "u"},
        )
        self.assertEqual(by_id["one:child"]["provenance"]["page_body"], "Different page")

        exact = await call("get_judgment", judgment_id="one:root")
        self.assertEqual(exact.structured_content["judgment"]["provenance"]["page_body"], page)

        brief = await call("search_judgments", query="judgment", include_body=False)
        self.assertFalse(brief.is_error)
        for item in brief.structured_content["judgments"]:
            self.assertEqual(
                set(item),
                {"judgment_id", "statement", "lifecycle", "relations", "score", "explanation"},
            )
        self.assertNotIn(page, json.dumps(brief.structured_content))

        traversed = await call(
            "traverse_judgments", judgment_id="one:child", include_body=True
        )
        self.assertFalse(traversed.is_error)
        root = traversed.structured_content["results"][0]["judgment"]
        self.assertNotIn("page_body", root["provenance"])
        self.assertEqual(root["rationale"], page)

        brief_traversal = await call(
            "traverse_judgments", judgment_id="one:root", direction="incoming",
            include_body=False,
        )
        self.assertFalse(brief_traversal.is_error)
        self.assertEqual(
            brief_traversal.structured_content["results"][0]["judgment"],
            {
                "judgment_id": "one:child",
                "statement": "Child judgment",
                "lifecycle": "active",
                "relations": [
                    {
                        "target_id": "one:root",
                        "relation_type": "supports",
                        "relation_type_revision": None,
                        "assertion_kind": "explicit",
                    }
                ],
            },
        )

        invalid = await call("search_judgments", query="judgment", include_body="no")
        self.assertTrue(invalid.is_error)
        self.assertEqual(json.loads(invalid.content[0].text)["code"], "invalid_argument")
        self.assertEqual(self._persistent_state(), before)

    async def test_relation_type_registry_tools_warn_and_enforce_revision_checks(self) -> None:
        before_reads = self._persistent_state()
        active = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="read_relation_type_registry",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "action": "validate",
                    "relation_type": "depends_on",
                },
            ),
        )
        unknown = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="read_relation_type_registry",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "action": "validate",
                    "relation_type": "supports",
                },
            ),
        )
        invalid = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="read_relation_type_registry",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "action": "list",
                    "relation_type": "depends_on",
                },
            ),
        )
        self.assertFalse(active.is_error)
        self.assertEqual(active.structured_content["advisory_warnings"], [])
        self.assertFalse(unknown.is_error)
        self.assertEqual(
            unknown.structured_content["advisory_warnings"][0]["code"],
            "unknown_relation_type",
        )
        self.assertTrue(invalid.is_error)
        self.assertEqual(self._persistent_state(), before_reads)

        created = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="write_relation_type_registry",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "relation_type": "supports",
                    "definition": "Source supports target.",
                    "namespace": "test.relations",
                    "provenance": {"source": "test"},
                    "expected_revision": 0,
                    "lifecycle": "deprecated",
                },
            ),
        )
        self.assertFalse(created.is_error)
        self.assertEqual(created.structured_content["relation_type"]["revision"], 1)
        self.assertEqual(
            created.structured_content["advisory_warnings"][0]["code"],
            "deprecated_relation_type",
        )
        before_stale = self._persistent_state()
        stale = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="write_relation_type_registry",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "relation_type": "supports",
                    "definition": "Retry",
                    "namespace": "test.relations",
                    "provenance": {"source": "test"},
                    "expected_revision": 0,
                },
            ),
        )
        self.assertTrue(stale.is_error)
        self.assertEqual(self._persistent_state(), before_stale)

    async def test_feedback_receipt_exposes_quorum_evidence_and_replays(self) -> None:
        self.adapter.close()
        self.adapter = FeedbackMCPAdapter(
            self.database,
            config=EngineConfig(relation_feedback_evidence_quorum=3),
        )
        search = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "cache invalidation",
                    "limit": 2,
                },
            ),
        )
        arguments = {
            "contract_version": CONTRACT_VERSION,
            "idempotency_key": "evidence-quorum-mcp-1",
            "trace_id": search.structured_content["trace_id"],
            "events": [
                {"node_id": "implementation", "stage": "selected"},
                {"node_id": "implementation", "stage": "validated"},
                {"node_id": "implementation", "stage": "used"},
            ],
        }
        result = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_source_use", arguments=arguments
            ),
        )
        replay = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_source_use", arguments=arguments
            ),
        )

        self.assertFalse(result.is_error)
        self.assertEqual(replay.structured_content, result.structured_content)
        feedback = result.structured_content["feedback"]
        self.assertEqual(feedback["reinforced_edges"], [])
        self.assertEqual(
            feedback["evidence"],
            [
                {
                    "source_id": "decision",
                    "target_id": "implementation",
                    "edge_type": "implemented_by",
                    "count": 1,
                    "quorum": 3,
                    "activated": False,
                }
            ],
        )

    async def test_confirmed_candidate_moves_reinforcement_to_outcome_with_receipt_parity(self) -> None:
        self.adapter.close()
        self.adapter = FeedbackMCPAdapter(
            self.database,
            config=EngineConfig(
                confirmed_outcome_reinforcement=True,
                confirmation_decay_ratio=0.5,
                sibling_feedback_normalization=1.0,
            ),
        )
        listed = await self.adapter.list_tools()
        self.assertEqual(listed.tools[1].description, CONFIRMED_SOURCE_USE_DESCRIPTION)
        self.assertEqual(listed.tools[2].description, CONFIRMED_OUTCOME_DESCRIPTION)
        before = self.adapter.engine.store.edge(
            "decision", "implementation", "implemented_by"
        ).weight
        search = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "cache invalidation",
                    "limit": 3,
                },
            ),
        )
        trace_id = search.structured_content["trace_id"]
        source_use = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_source_use",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "confirmed-candidate-use",
                    "trace_id": trace_id,
                    "events": [
                        {"node_id": "implementation", "stage": "selected"},
                        {"node_id": "implementation", "stage": "validated"},
                        {"node_id": "implementation", "stage": "used"},
                    ],
                },
            ),
        )
        self.assertIsNone(source_use.structured_content["feedback"])
        self.assertEqual(
            self.adapter.engine.store.edge(
                "decision", "implementation", "implemented_by"
            ).weight,
            before,
        )
        arguments = {
            "contract_version": CONTRACT_VERSION,
            "idempotency_key": "confirmed-candidate-outcome",
            "trace_id": trace_id,
            "node_ids": ["implementation"],
            "outcome": "confirmed",
            "summary": "the implementation was verified",
        }
        outcome = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(name="record_outcome", arguments=arguments),
        )
        replay = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(name="record_outcome", arguments=arguments),
        )
        self.assertFalse(outcome.is_error)
        self.assertEqual(replay.structured_content, outcome.structured_content)
        self.assertTrue(outcome.structured_content["reinforcement_applied"])
        confirmation = outcome.structured_content["confirmations"][0]
        self.assertEqual(confirmation["confirmation_count"], 1)
        self.assertEqual(confirmation["multiplier"], 1.0)
        self.assertGreater(confirmation["actual_delta"], 0.0)
        self.assertEqual(
            outcome.structured_content["credited_paths"][0]["steps"][0]["source_id"],
            "decision",
        )

    async def test_soft_start_candidate_receipt_parity_and_provenance(self) -> None:
        self.adapter.close()
        self.adapter = FeedbackMCPAdapter(
            self.database,
            config=EngineConfig(
                soft_start_feedback_reinforcement=True,
                soft_start_feedback_ratio=0.25,
                confirmation_decay_ratio=0.5,
                sibling_feedback_normalization=1.0,
            ),
        )
        listed = await self.adapter.list_tools()
        self.assertEqual(listed.tools[1].description, SOFT_START_SOURCE_USE_DESCRIPTION)
        self.assertEqual(listed.tools[2].description, SOFT_START_OUTCOME_DESCRIPTION)
        before = self.adapter.engine.store.edge(
            "decision", "implementation", "implemented_by"
        ).weight
        sibling_before = self.adapter.engine.store.edge(
            "decision", "alternate", "implemented_by"
        ).weight
        search = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "cache invalidation",
                    "limit": 3,
                },
            ),
        )
        provenance = search.structured_content["effective_config_provenance"]
        self.assertEqual(provenance["search_surface"], "relation")
        feedback_config = provenance["effective_config"]["feedback"]
        self.assertTrue(feedback_config["soft_start_feedback_reinforcement"])
        self.assertEqual(feedback_config["soft_start_feedback_ratio"], 0.25)
        trace_id = search.structured_content["trace_id"]
        source_use = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_source_use",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "soft-start-use",
                    "trace_id": trace_id,
                    "events": [
                        {"node_id": "implementation", "stage": "selected"},
                        {"node_id": "implementation", "stage": "validated"},
                        {"node_id": "implementation", "stage": "used"},
                    ],
                },
            ),
        )
        feedback = source_use.structured_content["feedback"]
        self.assertIsNotNone(feedback)
        provisional = feedback["reinforced_edges"][0]
        provisional_delta = provisional["new_weight"] - provisional["old_weight"]
        self.assertGreater(provisional_delta, 0.0)
        self.assertEqual(
            self.adapter.engine.store.edge(
                "decision", "alternate", "implemented_by"
            ).weight,
            sibling_before,
        )
        outcome = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_outcome",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "soft-start-confirmed",
                    "trace_id": trace_id,
                    "node_ids": ["implementation"],
                    "outcome": "confirmed",
                    "summary": "the implementation was verified",
                },
            ),
        )
        confirmation = outcome.structured_content["confirmations"][0]
        self.assertEqual(confirmation["confirmation_count"], 1)
        self.assertEqual(confirmation["multiplier"], 0.75)
        self.assertGreater(confirmation["actual_delta"], 0.0)
        self.assertAlmostEqual(
            self.adapter.engine.store.edge(
                "decision", "implementation", "implemented_by"
            ).weight
            - before,
            provisional_delta + confirmation["actual_delta"],
        )
        self.assertAlmostEqual(
            sibling_before
            - self.adapter.engine.store.edge(
                "decision", "alternate", "implemented_by"
            ).weight,
            confirmation["actual_delta"],
        )

    async def test_deactivation_candidate_receipt_description_and_provenance(self) -> None:
        self.adapter.close()
        self.adapter = FeedbackMCPAdapter(
            self.database,
            config=EngineConfig(
                soft_start_feedback_reinforcement=True,
                soft_start_feedback_ratio=0.25,
                confirmation_decay_ratio=0.5,
                sibling_feedback_normalization=1.0,
                outcome_driven_feedback_deactivation=True,
            ),
        )
        listed = await self.adapter.list_tools()
        self.assertEqual(listed.tools[2].description, DEACTIVATION_OUTCOME_DESCRIPTION)
        search = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="search",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "query": "cache invalidation",
                    "limit": 3,
                },
            ),
        )
        self.assertTrue(
            search.structured_content["effective_config_provenance"]
            ["effective_config"]["feedback"]
            ["outcome_driven_feedback_deactivation"]
        )
        trace_id = search.structured_content["trace_id"]
        await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_source_use",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "deactivation-mcp-use",
                    "trace_id": trace_id,
                    "events": [
                        {"node_id": "implementation", "stage": "selected"},
                        {"node_id": "implementation", "stage": "validated"},
                        {"node_id": "implementation", "stage": "used"},
                    ],
                },
            ),
        )
        await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_outcome",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "deactivation-mcp-confirmed",
                    "trace_id": trace_id,
                    "node_ids": ["implementation"],
                    "outcome": "confirmed",
                    "summary": "confirmed before correction",
                },
            ),
        )
        corrected = await self.adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name="record_outcome",
                arguments={
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "deactivation-mcp-corrected",
                    "trace_id": trace_id,
                    "node_ids": ["implementation"],
                    "outcome": "corrected",
                    "summary": "credited result was corrected",
                },
            ),
        )
        payload = corrected.structured_content
        self.assertTrue(payload["deactivation_applied"])
        self.assertEqual(len(payload["reversed_contributions"]), 2)
        self.assertEqual(payload["dormancy_changes"], [])
        self.assertEqual(payload["reactivated_edges"], [])
        self.assertEqual(
            {
                mutation["mutation_role"]
                for contribution in payload["reversed_contributions"]
                for mutation in contribution["mutations"]
            },
            {"credited", "sibling"},
        )

    async def test_stdio_protocol_smoke(self) -> None:
        self.adapter.engine.judgments.add(
            "stdio:judgment",
            "Read judgments through stdio",
            "The optional adapter exposes the core read contract",
            {"repository": "Liplus-Project/stdio"},
        )
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "neuron_tickets_library_mcp", "--database", str(self.database)],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        )
        async with (
            stdio_client(parameters) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            initialized = await session.initialize()
            self.assertEqual(initialized.server_info.version, distribution_version("neuron-tickets-library"))
            self.assertIn("AI sessions on the same PC", initialized.instructions)
            self.assertIn("read-only search_judgments", initialized.instructions)
            self.assertIn("decisions or handoff assumptions", initialized.instructions)
            self.assertIn("source-use transitions and delayed outcomes", initialized.instructions)
            self.assertIn("trace_id", initialized.instructions)
            listed = await session.list_tools()
            self.assertEqual(
                [tool.name for tool in listed.tools],
                [
                    "search", "record_source_use", "record_outcome", "write_judgment",
                    "search_judgments", "get_judgment", "traverse_judgments",
                    "read_relation_type_registry", "write_relation_type_registry",
                    "write_ticket", "list_tickets", "get_ticket", "traverse_tickets",
                ],
            )
            result = await session.call_tool(
                "search",
                {"contract_version": CONTRACT_VERSION, "query": "cache"},
            )
            self.assertFalse(result.is_error)
            self.assertEqual(json.loads(result.content[0].text), result.structured_content)
            judgment = await session.call_tool(
                "get_judgment",
                {
                    "contract_version": CONTRACT_VERSION,
                    "judgment_id": "stdio:judgment",
                },
            )
            self.assertFalse(judgment.is_error)
            self.assertEqual(
                judgment.structured_content["judgment"]["statement"],
                "Read judgments through stdio",
            )
            source_use = await session.call_tool(
                "record_source_use",
                {
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": "stdio-default-source-use",
                    "trace_id": result.structured_content["trace_id"],
                    "events": [
                        {"node_id": "implementation", "stage": "selected"},
                        {"node_id": "implementation", "stage": "validated"},
                        {"node_id": "implementation", "stage": "used"},
                    ],
                },
            )
            self.assertFalse(source_use.is_error)
            evidence = source_use.structured_content["feedback"]["evidence"]
            self.assertEqual(evidence[0]["quorum"], 1)
            self.assertTrue(evidence[0]["activated"])

        with NeuronTicketsLibrary(self.database) as engine:
            self.assertGreater(
                engine.store.edge(
                    "decision", "implementation", "implemented_by"
                ).weight,
                0.7,
            )
            self.assertEqual(
                engine.store.edge("decision", "alternate", "implemented_by").weight,
                0.6,
            )

    async def test_stdio_q3_s1_delays_then_normalizes_on_third_evidence(self) -> None:
        database = Path(self.temporary.name) / "stdio-q3-s1.sqlite"
        with NeuronTicketsLibrary(database) as engine:
            engine.add_document("source", "stabilization anchor")
            engine.add_document("target", "credited implementation result")
            engine.add_document("sibling", "uncredited sibling result")
            engine.add_document("other-source", "isolated origin")
            engine.add_document("other-target", "isolated destination")
            engine.add_edge("source", "target", "supports", weight=0.7)
            engine.add_edge("source", "sibling", "supports", weight=0.6)
            engine.add_edge("other-source", "other-target", "isolated", weight=0.8)

        target_weights = []
        sibling_weights = []
        for event_index in range(1, 4):
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m",
                    "neuron_tickets_library_mcp",
                    "--database",
                    str(database),
                    "--relation-feedback-evidence-quorum",
                    "3",
                    "--sibling-feedback-normalization",
                    "1.0",
                ],
            )
            async with (
                stdio_client(parameters) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                search = await session.call_tool(
                    "search",
                    {
                        "contract_version": CONTRACT_VERSION,
                        "query": "stabilization anchor",
                        "limit": 5,
                    },
                )
                arguments = {
                    "contract_version": CONTRACT_VERSION,
                    "idempotency_key": f"stdio-q3-s1-{event_index}",
                    "trace_id": search.structured_content["trace_id"],
                    "events": [
                        {"node_id": "target", "stage": "selected"},
                        {"node_id": "target", "stage": "validated"},
                        {"node_id": "target", "stage": "used"},
                    ],
                }
                source_use = await session.call_tool(
                    "record_source_use", arguments
                )
                retry = await session.call_tool("record_source_use", arguments)
                self.assertFalse(source_use.is_error)
                self.assertEqual(retry.structured_content, source_use.structured_content)
                feedback = source_use.structured_content["feedback"]
                self.assertEqual(feedback["evidence"][0]["count"], event_index)
                self.assertEqual(feedback["evidence"][0]["quorum"], 3)
                self.assertEqual(
                    feedback["evidence"][0]["activated"], event_index == 3
                )
                self.assertEqual(
                    len(feedback["reinforced_edges"]), 1 if event_index == 3 else 0
                )

            with NeuronTicketsLibrary(database) as engine:
                target_weights.append(
                    engine.store.edge("source", "target", "supports").weight
                )
                sibling_weights.append(
                    engine.store.edge("source", "sibling", "supports").weight
                )
                self.assertEqual(
                    engine.store.edge(
                        "other-source", "other-target", "isolated"
                    ).weight,
                    0.8,
                )

        self.assertEqual(target_weights[:2], [0.7, 0.7])
        self.assertEqual(sibling_weights[:2], [0.6, 0.6])
        self.assertGreater(target_weights[2], 0.7)
        self.assertLess(sibling_weights[2], 0.6)
        self.assertAlmostEqual(
            target_weights[2] - 0.7,
            0.6 - sibling_weights[2],
        )

    def test_invalid_cli_feedback_settings_do_not_create_database(self) -> None:
        invalid_values = (
            ("--relation-feedback-evidence-quorum", "0"),
            ("--relation-feedback-evidence-quorum", "1.5"),
            ("--sibling-feedback-normalization", "-0.1"),
            ("--sibling-feedback-normalization", "1.1"),
            ("--sibling-feedback-normalization", "nan"),
            ("--confirmation-decay-ratio", "0"),
            ("--confirmation-decay-ratio", "1"),
            ("--soft-start-feedback-ratio", "0"),
            ("--soft-start-feedback-ratio", "1"),
            ("--soft-start-feedback-ratio", "nan"),
            ("--soft-start-feedback-ratio", "inf"),
        )
        for index, (option, value) in enumerate(invalid_values):
            with self.subTest(option=option, value=value):
                database = Path(self.temporary.name) / f"invalid-{index}.sqlite"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "neuron_tickets_library_mcp",
                        "--database",
                        str(database),
                        option,
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn(option, result.stderr)
                self.assertFalse(database.exists())
                self.assertFalse(Path(f"{database}-wal").exists())
                self.assertFalse(Path(f"{database}-shm").exists())

        missing_pair = Path(self.temporary.name) / "missing-decay.sqlite"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "neuron_tickets_library_mcp",
                "--database",
                str(missing_pair),
                "--confirmed-outcome-reinforcement",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse(missing_pair.exists())

        invalid_combinations = (
            ("--soft-start-feedback-reinforcement", "--confirmation-decay-ratio", "0.5"),
            ("--soft-start-feedback-ratio", "0.25"),
            ("--outcome-driven-feedback-deactivation",),
            (
                "--confirmed-outcome-reinforcement",
                "--soft-start-feedback-reinforcement",
                "--soft-start-feedback-ratio",
                "0.25",
                "--confirmation-decay-ratio",
                "0.5",
            ),
        )
        for index, options in enumerate(invalid_combinations):
            with self.subTest(options=options):
                database = Path(self.temporary.name) / f"invalid-combination-{index}.sqlite"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "neuron_tickets_library_mcp",
                        "--database",
                        str(database),
                        *options,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse(database.exists())

    def test_database_argument_is_optional_and_custom_path_is_preserved(self) -> None:
        parser = _build_parser()

        self.assertIsNone(parser.parse_args([]).database)
        self.assertEqual(
            parser.parse_args(["--database", "custom.sqlite"]).database,
            "custom.sqlite",
        )


@unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
class MCPHttpTest(unittest.IsolatedAsyncioTestCase):
    TOKEN = "shared_local_mcp_test_token_0123456789abcdef"

    async def test_two_clients_share_one_database_and_reject_foreign_host_origin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "shared.sqlite"
            with NeuronTicketsLibrary(database) as engine:
                engine.add_document("decision", "cache invalidation decision")
                engine.add_document("implementation", "implementation detail")
                engine.add_edge("decision", "implementation", "implemented_by", weight=0.7)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "neuron_tickets_library_mcp", "--http",
                "--database", str(database), "--port", str(port),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, TOKEN_ENV: self.TOKEN},
            )
            url = f"http://127.0.0.1:{port}/mcp/"
            try:
                await asyncio.wait_for(process.stdout.readline(), 15)
                for attempt in range(40):
                    try:
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                        break
                    except OSError:
                        await asyncio.sleep(0.1)
                else:
                    self.fail("HTTP server did not listen")
                async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.TOKEN}"}) as http1:
                    async with streamable_http_client(url, http_client=http1) as (read1, write1):
                        await self._exercise_clients(url, read1, write1)
                async with httpx2.AsyncClient() as client:
                    response = await client.post(url, json={})
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers.get("WWW-Authenticate"), "Bearer")
                    response = await client.post(url, headers={"Authorization": "Bearer wrong"}, json={})
                    self.assertEqual(response.status_code, 401)
                    response = await client.post(url, headers=[
                        ("Authorization", f"Bearer {self.TOKEN}"),
                        ("Authorization", "Bearer wrong"),
                    ], json={})
                    self.assertEqual(response.status_code, 401)
                    authorized = {"Authorization": f"Bearer {self.TOKEN}"}
                    response = await client.post(url, headers={**authorized, "Host": "evil.example"}, json={})
                    self.assertEqual(response.status_code, 421)
                    response = await client.post(url, headers={**authorized, "Origin": "http://evil.example"}, json={})
                    self.assertEqual(response.status_code, 403)
            finally:
                process.terminate()
                await asyncio.wait_for(process.communicate(), 15)
            with NeuronTicketsLibrary(database) as engine:
                self.assertGreater(engine.store.count_feedback(), 0)

    async def _exercise_clients(self, url, read1, write1) -> None:
        async with ClientSession(read1, write1) as client1:
            await client1.initialize()
            listed = await client1.list_tools()
            self.assertIn("search_cuda_shortlist", [tool.name for tool in listed.tools])
            search = await client1.call_tool("search", {
                "contract_version": CONTRACT_VERSION, "query": "cache invalidation",
            })
            self.assertFalse(search.is_error)
            trace_id = search.structured_content["trace_id"]
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.TOKEN}"}) as http2:
                async with streamable_http_client(url, http_client=http2) as (read2, write2):
                    async with ClientSession(read2, write2) as client2:
                        await client2.initialize()
                        source_use = await client2.call_tool("record_source_use", {
                            "contract_version": CONTRACT_VERSION,
                            "idempotency_key": "http-two-clients",
                            "trace_id": trace_id,
                            "events": [
                                {"node_id": "decision", "stage": "selected"},
                                {"node_id": "decision", "stage": "validated"},
                                {"node_id": "decision", "stage": "used"},
                            ],
                        })
                        self.assertFalse(source_use.is_error)
                        self.assertEqual(source_use.structured_content["newly_used_node_ids"], ["decision"])
                        unconfigured = await client2.call_tool("search_cuda_shortlist", {
                            "contract_version": CONTRACT_VERSION, "query": "cache invalidation",
                        })
                        self.assertTrue(unconfigured.is_error)
                        self.assertIn("cuda_unavailable", unconfigured.content[0].text)

    def test_http_requires_token_before_opening_db_and_stdio_stays_available(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "missing-token.sqlite"
            environment = {key: value for key, value in os.environ.items() if key not in (TOKEN_ENV, LEGACY_TOKEN_ENV)}
            result = subprocess.run(
                [sys.executable, "-m", "neuron_tickets_library_mcp", "--http", "--database", str(database)],
                env=environment, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(TOKEN_ENV, result.stderr)
            self.assertFalse(database.exists())
            stdio = subprocess.run(
                [sys.executable, "-m", "neuron_tickets_library_mcp", "--help"],
                env=environment, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(stdio.returncode, 0)
            self.assertIn("--database", stdio.stdout)

    async def test_cuda_tool_uses_one_retriever_and_keeps_default_search(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "gpu.sqlite"
            with NeuronTicketsLibrary(database) as engine:
                engine.add_document("decision", "cache invalidation decision", metadata={"node_provenance": NODE_PROVENANCE})

            class FakeRetriever:
                calls = 0
                closed = False

                def search(self, query, nodes, **kwargs):
                    from neuron_tickets_library.cpu_shortlist_retrieval import CpuShortlistHit, CpuShortlistTrace
                    self.calls += 1
                    return CpuShortlistTrace(query, (CpuShortlistHit(nodes[0], 1.0, 1, 0.9, ()),),
                                             {"cuda_device": "fake", "model_loads": 1})

                def close(self):
                    self.closed = True

            retriever = FakeRetriever()
            app = create_http_app(database, cuda_retriever=retriever, bearer_token=self.TOKEN)
            adapter = app.state.ntl_adapter
            try:
                params = types.CallToolRequestParams(name="search_cuda_shortlist", arguments={
                    "contract_version": CONTRACT_VERSION, "query": "cache invalidation",
                })
                first, second = await asyncio.gather(adapter.call_tool(None, params), adapter.call_tool(None, params))
                self.assertFalse(first.is_error)
                self.assertEqual(first.structured_content["hits"][0]["metadata"]["node_provenance"], NODE_PROVENANCE)
                self.assertEqual(first.structured_content, second.structured_content)
                self.assertEqual(retriever.calls, 2)
                default = await adapter.call_tool(None, types.CallToolRequestParams(name="search", arguments={
                    "contract_version": CONTRACT_VERSION, "query": "cache invalidation",
                }))
                self.assertFalse(default.is_error)
                self.assertIn("trace_id", default.structured_content)
            finally:
                adapter.close()
            self.assertTrue(retriever.closed)


@unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
class MCPSharedProxyTest(unittest.IsolatedAsyncioTestCase):
    TOKEN = "shared_proxy_test_token_0123456789abcdef"

    def setUp(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp.shared_proxy import _state_dir

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("NTL_", "_NTL_"))}
        environment.update({
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "HOMEDRIVE": self.home.drive,
            "HOMEPATH": str(self.home)[len(self.home.drive):],
            "APPDATA": str(self.home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
            "CODEX_HOME": str(self.home / ".codex"),
            "TEMP": str(self.home / "temp"), "TMP": str(self.home / "temp"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        })
        for key in ("APPDATA", "LOCALAPPDATA", "TEMP"):
            Path(environment[key]).mkdir(parents=True, exist_ok=True)
        isolated = patch.dict(os.environ, environment, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.assertEqual(Path.home(), self.home)
        self.assertEqual(_state_dir(), self.home / ".ntl")
        _state_dir().mkdir()
        # Exercise the configured-home path, which does not create a legacy alias.
        (_state_dir() / "config.json").write_text("{}\n", encoding="utf-8")

    def _close_test_tray(self, port: int) -> None:
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes
        from neuron_tickets_library_mcp.shared_proxy import _wait_process_exit

        marker = self.home / ".ntl" / f"shared-local-mcp-{port}.tray.json"
        try:
            pid = json.loads(marker.read_text(encoding="utf-8"))["pid"]
        except FileNotFoundError:
            return
        self.assertIs(type(pid), int)
        self.assertGreater(pid, 0)
        if _wait_process_exit(pid, 0):
            return
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
        user32.FindWindowW.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        hwnd = user32.FindWindowW(f"NTLSharedMCPTray{port}", None)
        self.assertTrue(hwnd, "test tray window is missing")
        owner = wintypes.DWORD()
        self.assertTrue(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner)))
        self.assertEqual(owner.value, pid, "tray window does not belong to the test marker PID")
        self.assertTrue(user32.PostMessageW(hwnd, 0x0010, 0, 0))
        self.assertTrue(_wait_process_exit(pid, 10), "test tray did not exit within 10 seconds")
        self.assertFalse(marker.exists(), "test tray left its marker after exit")

    def test_existing_registration_never_echoes_client_output(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration

        arbitrary_secret = "private value\nwith an unknown field name"
        display = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            with (patch.object(windows_registration.shutil, "which", return_value="codex.exe"),
                  patch.object(windows_registration, "_config_path", return_value=path),
                  patch.object(windows_registration.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, arbitrary_secret, "")) as run,
                  patch("builtins.input", return_value="n"), redirect_stdout(display)):
                windows_registration._register("codex")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["codex.exe", "mcp", "get", "ntl-shared"])
        self.assertNotIn(arbitrary_secret, display.getvalue())
        self.assertNotIn("unknown field name", display.getvalue())
        self.assertIn("existing", display.getvalue().lower())

    def test_new_registration_backs_up_before_cli_write_without_token_argument(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            original = b"old config with private value\n"
            path.write_bytes(original)
            calls: list[list[str]] = []

            def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                if command[2] == "get":
                    return subprocess.CompletedProcess(command, 1, "", "No MCP server named ntl-shared")
                backups = list(path.parent.glob("config.toml.ntl-backup-*"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_bytes(), original)
                return subprocess.CompletedProcess(command, 0, "", "")

            output = StringIO()
            with (patch.object(windows_registration.shutil, "which", return_value="codex.exe"),
                  patch.object(windows_registration, "_config_path", return_value=path),
                  patch.object(windows_registration.subprocess, "run", side_effect=fake_run),
                  patch("builtins.input", return_value="y"), redirect_stdout(output)):
                windows_registration._register("codex")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-2:], [sys.executable, "--shared"])
            self.assertNotIn(self.TOKEN, repr(calls) + output.getvalue())

    def test_registration_token_is_only_written_to_user_environment(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from neuron_tickets_library_mcp import windows_registration

        key = MagicMock()
        key.__enter__.return_value = object()
        fake_registry = SimpleNamespace(HKEY_CURRENT_USER=1, KEY_READ=1, KEY_SET_VALUE=2,
                                        REG_SZ=1, CreateKeyEx=MagicMock(return_value=key),
                                        QueryValueEx=MagicMock(side_effect=FileNotFoundError),
                                        SetValueEx=MagicMock())
        output = StringIO()
        with (patch.dict(sys.modules, {"winreg": fake_registry}),
              patch.object(windows_registration.secrets, "token_urlsafe", return_value=self.TOKEN),
              patch.dict(os.environ, {TOKEN_ENV: ""}), redirect_stdout(output)):
            windows_registration._ensure_token()
            self.assertEqual(os.environ[TOKEN_ENV], self.TOKEN)
        fake_registry.SetValueEx.assert_called_once()
        self.assertEqual(fake_registry.SetValueEx.call_args.args[-2:], (1, self.TOKEN))
        self.assertNotIn(self.TOKEN, output.getvalue())

    def test_claude_project_registration_preserves_other_entries_and_user_scope(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration as registration

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selected, other = root / "selected", root / "other"
            selected.mkdir()
            other.mkdir()
            config = selected / ".mcp.json"
            original = '{"mcpServers":{"other":{"command":"private"}}}'
            config.write_text(original, encoding="utf-8")
            user = root / ".claude.json"
            user.write_text('{"mcpServers":{"ntl-shared":{"command":"old"}}}', encoding="utf-8")
            backup_root = root / "localappdata"
            calls = []

            def fake_run(command, **kwargs):
                calls.append((command, kwargs))
                self.assertEqual(kwargs["cwd"], selected)
                self.assertEqual(len(list(backup_root.rglob(".mcp.json.ntl-backup-*"))), 1)
                self.assertEqual(list(selected.glob(".mcp.json.ntl-backup-*")), [])
                config.write_text('{"mcpServers":{"other":{"command":"private"},"ntl-shared":{"command":"NTL.exe","args":["--shared"]}}}', encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "secret CLI output", "")

            output = StringIO()
            with (patch.object(registration.shutil, "which", return_value="claude.exe"),
                  patch.object(registration, "_select_claude_project", return_value=selected),
                  patch.object(registration, "_config_path", return_value=user),
                  patch.object(registration, "_ensure_executable_env"),
                  patch.object(registration.subprocess, "run", side_effect=fake_run),
                  patch.dict(os.environ, {"LOCALAPPDATA": str(backup_root)}),
                  patch("builtins.input", side_effect=["y", "n"]), redirect_stdout(output)):
                registration._register("claude")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][2:6], ["add", "--scope", "project", "--transport"])
            self.assertEqual(calls[0][0][-2:], ["${NTL_MCP_EXE}", "--shared"])
            self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["other"], {"command": "private"})
            self.assertEqual(list(backup_root.rglob(".mcp.json.ntl-backup-*"))[0].read_text(encoding="utf-8"), original)
            self.assertFalse((other / ".mcp.json").exists())
            self.assertIn("ntl-shared", registration._mcp_servers(user))
            self.assertNotIn("secret CLI output", output.getvalue())

    def test_claude_existing_project_entry_is_not_replaced(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration as registration

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            config = project / ".mcp.json"
            config.write_text('{"mcpServers":{"ntl-shared":{"command":"old"}}}', encoding="utf-8")
            with (patch.object(registration.shutil, "which", return_value="claude.exe"),
                  patch.object(registration, "_select_claude_project", return_value=project),
                  patch.object(registration.subprocess, "run") as run,
                  patch("builtins.input", return_value="n")):
                registration._register("claude")
            run.assert_not_called()
            self.assertEqual(registration._mcp_servers(config)["ntl-shared"], {"command": "old"})

    def test_claude_invalid_project_config_stops_before_write(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration as registration

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            config = project / ".mcp.json"
            config.write_text("{invalid private configuration", encoding="utf-8")
            with (patch.object(registration.shutil, "which", return_value="claude.exe"),
                  patch.object(registration, "_select_claude_project", return_value=project),
                  patch.object(registration, "_ensure_executable_env") as set_env,
                  patch.object(registration.subprocess, "run") as run):
                with self.assertRaisesRegex(ValueError, "valid UTF-8 JSON"):
                    registration._register("claude")
            set_env.assert_not_called()
            run.assert_not_called()
            self.assertEqual(config.read_text(encoding="utf-8"), "{invalid private configuration")

    def test_claude_folder_picker_uses_existing_windows_powershell_dependency(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration as registration

        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.CompletedProcess([], 0, directory, "private diagnostic")
            with patch.object(registration.subprocess, "run", return_value=result) as run:
                self.assertEqual(registration._select_claude_project(), Path(directory).resolve())
            self.assertEqual(run.call_args.args[0][:4],
                             ["powershell.exe", "-NoProfile", "-STA", "-Command"])
            self.assertTrue(run.call_args.kwargs["capture_output"])

    def test_claude_user_scope_removal_requires_successful_project_registration(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp import windows_registration as registration

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            config = project / ".mcp.json"
            user = Path(directory) / ".claude.json"
            backup_root = Path(directory) / "localappdata"
            original = '{"mcpServers":{"ntl-shared":{"command":"old"},"other":{}}}'
            user.write_text(original, encoding="utf-8")
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                if command[2] == "add":
                    config.write_text('{"mcpServers":{"ntl-shared":{}}}', encoding="utf-8")
                else:
                    self.assertEqual(list(user.parent.glob(".claude.json.ntl-backup-*")), [])
                    self.assertEqual(len(list((backup_root / "Neuron Tickets Library" / "mcp-backups" / "user").glob(".claude.json.ntl-backup-*"))), 1)
                    user.write_text('{"mcpServers":{"other":{}}}', encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "", "")

            with (patch.object(registration.shutil, "which", return_value="claude.exe"),
                  patch.object(registration, "_select_claude_project", return_value=project),
                  patch.object(registration, "_config_path", return_value=user),
                  patch.object(registration, "_ensure_executable_env"),
                  patch.object(registration.subprocess, "run", side_effect=fake_run),
                  patch.dict(os.environ, {"LOCALAPPDATA": str(backup_root)}),
                  patch("builtins.input", side_effect=["y", "y"])):
                registration._register("claude")
            self.assertEqual(calls[1], ["claude.exe", "mcp", "remove", "ntl-shared", "--scope", "user"])
            self.assertEqual(list((backup_root / "Neuron Tickets Library" / "mcp-backups" / "user").glob(".claude.json.ntl-backup-*"))[0].read_text(encoding="utf-8"), original)
            self.assertTrue(user.is_file())
            self.assertEqual(registration._mcp_servers(user), {"other": {}})

    def test_frozen_children_use_the_same_executable(self) -> None:
        from unittest.mock import patch
        from neuron_tickets_library_mcp.shared_proxy import _entry_command

        with patch.object(sys, "frozen", True, create=True):
            self.assertEqual(_entry_command("--http", "--port", "8765"),
                             [sys.executable, "--http", "--port", "8765"])
            self.assertEqual(_entry_command("--tray-controller"),
                             [sys.executable, "--tray-controller"])
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(_entry_command("--http"),
                             [sys.executable, "-m", "neuron_tickets_library_mcp", "--http"])
            self.assertEqual(_entry_command("--tray-controller"),
                             [sys.executable, "-m", "neuron_tickets_library_mcp.tray_controller"])

    @unittest.skipUnless(os.name == "nt", "Windows notification area")
    def test_tray_startup_failure_writes_redacted_diagnostic(self) -> None:
        from neuron_tickets_library_mcp.shared_proxy import TRAY_CONFIG_ENV, TRAY_LOG_ENV

        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "tray.log"
            environment = {**os.environ, TOKEN_ENV: self.TOKEN,
                           TRAY_CONFIG_ENV: '{"cuda_e5_snapshot":"C:\\private\\model",',
                           TRAY_LOG_ENV: str(log_path)}
            failed = subprocess.run(
                [sys.executable, "-m", "neuron_tickets_library_mcp.tray_controller"],
                env=environment, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(failed.returncode, 1)
            log = log_path.read_text(encoding="utf-8")
            self.assertIn("JSONDecodeError at tray_controller.py:", log)
            self.assertNotIn(self.TOKEN, log + failed.stderr)
            self.assertNotIn("private", log + failed.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows notification area")
    def test_tray_child_exit_reports_log_without_waiting_for_timeout(self) -> None:
        from argparse import Namespace
        from unittest.mock import patch
        from neuron_tickets_library_mcp import shared_proxy

        with tempfile.TemporaryDirectory() as directory:
            args = Namespace(port=54713)
            with (patch.object(shared_proxy, "_state_dir", return_value=Path(directory)),
                  patch.object(shared_proxy, "_launch_windows_detached", return_value=12345),
                  patch.object(shared_proxy, "_wait_process_exit", return_value=True)):
                started = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, r"exited before readiness; see .*\.tray\.log"):
                    shared_proxy._ensure_tray(args, self.TOKEN, Path(directory) / "test.db", {})
                self.assertLess(time.monotonic() - started, 1)

    async def test_two_stdio_clients_start_one_service_and_survive_first_exit(self) -> None:
        from neuron_tickets_library_mcp.shared_proxy import _state_dir

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "shared.sqlite"
            with NeuronTicketsLibrary(database) as engine:
                engine.add_document("one", "shared service document")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            environment = {**os.environ, TOKEN_ENV: self.TOKEN}
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "neuron_tickets_library_mcp", "--shared", "--database", str(database),
                      "--port", str(port)],
                env=environment,
            )
            pid = None
            def identity_pid() -> int:
                import http.client
                for attempt in range(10):
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    try:
                        connection.request("GET", "/_ntl/identity", headers={"Authorization": f"Bearer {self.TOKEN}"})
                        return json.loads(connection.getresponse().read())["pid"]
                    except OSError:
                        if attempt == 9:
                            raise
                        time.sleep(0.1)
                    finally:
                        connection.close()
                raise AssertionError("service identity unavailable")

            def stop_service() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-m", "neuron_tickets_library_mcp", "--stop",
                     "--database", str(database), "--port", str(port)],
                    env=environment, capture_output=True, text=True, timeout=30, check=False,
                )

            def assert_independent_process(service_pid: int) -> None:
                if os.name != "nt":
                    return
                import win32job
                from mcp.os.win32 import utilities

                jobs = list(utilities._process_jobs.values())
                self.assertTrue(jobs, "MCP client did not register a Windows Job Object")
                for job in jobs:
                    members = win32job.QueryInformationJobObject(
                        job, win32job.JobObjectBasicProcessIdList,
                    )
                    self.assertNotIn(service_pid, members, "shared service inherited a client Job Object")

            try:
                async def connect_first():
                    async with stdio_client(parameters) as (reader, writer):
                        async with ClientSession(reader, writer) as client:
                            initialized = await client.initialize()
                            self.assertIn("read-only search_judgments", initialized.instructions)
                            self.assertIn("trace_id", initialized.instructions)
                            listed = await client.list_tools()
                            self.assertIn("search_cuda_shortlist", [tool.name for tool in listed.tools])
                            found = await client.call_tool("search", {
                                "contract_version": CONTRACT_VERSION, "query": "shared service",
                            })
                            self.assertFalse(found.is_error)
                            service_pid = identity_pid()
                            assert_independent_process(service_pid)
                            return found.structured_content["trace_id"], service_pid

                async def connect_second():
                    async with stdio_client(parameters) as (reader, writer):
                        async with ClientSession(reader, writer) as client:
                            await client.initialize()
                            await asyncio.sleep(0.4)
                            found = await client.call_tool("search", {
                                "contract_version": CONTRACT_VERSION, "query": "shared service",
                            })
                            self.assertFalse(found.is_error)
                            service_pid = identity_pid()
                            assert_independent_process(service_pid)
                            return found.structured_content["trace_id"], service_pid

                (first, first_pid), (second, second_pid) = await asyncio.wait_for(
                    asyncio.gather(connect_first(), connect_second()), 30,
                )
                self.assertNotEqual(first, second)
                self.assertEqual(first_pid, second_pid)
                if os.name == "nt":
                    tray_marker = _state_dir() / f"shared-local-mcp-{port}.tray.json"
                    tray_pid = json.loads(tray_marker.read_text(encoding="utf-8"))["pid"]
                await asyncio.sleep(1)
                self.assertTrue(_probe(port, self.TOKEN, database.resolve(), {}))
                with self.assertRaisesRegex(RuntimeError, "rejected the shared MCP token"):
                    _probe(port, "wrong_token_0123456789abcdef0123456789", database.resolve(), {})
                with self.assertRaisesRegex(RuntimeError, "different NTL database"):
                    _probe(port, self.TOKEN, (database.parent / "other.sqlite").resolve(), {})
                pid = identity_pid()
                self.assertEqual(pid, first_pid)
                # A fresh client can also join after both original transports close.
                await asyncio.wait_for(connect_first(), 15)
                self.assertEqual(identity_pid(), pid)
                if os.name == "nt":
                    self.assertEqual(tray_pid, json.loads(tray_marker.read_text(encoding="utf-8"))["pid"])
                stopped = stop_service()
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                first_pid = pid
                pid = None
                _, pid = await asyncio.wait_for(connect_first(), 15)
                self.assertNotEqual(pid, first_pid)
            finally:
                try:
                    stop_service()
                finally:
                    self._close_test_tray(port)

    @unittest.skipUnless(os.name == "nt", "Windows notification area")
    async def test_tray_stop_latches_until_resume(self) -> None:
        from argparse import Namespace
        from neuron_tickets_library_mcp.shared_proxy import (
            _ensure_service, _paused_path, _state_dir, _wait_process_exit,
        )
        from neuron_tickets_library_mcp.tray_controller import _exit, _pause, _resume

        with tempfile.TemporaryDirectory() as directory:
            database = (Path(directory) / "tray.sqlite").resolve()
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            args = Namespace(port=port, cuda_cache=None, cuda_e5_snapshot=None,
                             cuda_v2_m3_snapshot=None, cuda_device=0)
            marker = _state_dir() / f"shared-local-mcp-{port}.tray.json"
            previous = os.environ.get(TOKEN_ENV)
            os.environ[TOKEN_ENV] = self.TOKEN
            tray_pid = None
            try:
                _ensure_service(args, self.TOKEN, database, {})
                tray_pid = json.loads(marker.read_text(encoding="utf-8"))["pid"]
                first_pid = _probe(port, self.TOKEN, database, {})
                _ensure_service(args, self.TOKEN, database, {})
                self.assertEqual(tray_pid, json.loads(marker.read_text(encoding="utf-8"))["pid"])
                _pause(args, self.TOKEN, database)
                self.assertTrue(_paused_path(port).exists())
                self.assertIsNone(_probe(port, self.TOKEN, database, {}))
                # A killed controller must be replaced without clearing pause.
                os.kill(tray_pid, 15)
                self.assertTrue(_wait_process_exit(tray_pid, 5))
                paused = subprocess.run(
                    [sys.executable, "-m", "neuron_tickets_library_mcp", "--shared",
                     "--database", str(database), "--port", str(port)],
                    env={**os.environ, TOKEN_ENV: self.TOKEN},
                    capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(paused.returncode, 2)
                self.assertIn("paused in the Windows tray", paused.stderr)
                replacement_pid = json.loads(marker.read_text(encoding="utf-8"))["pid"]
                self.assertNotEqual(tray_pid, replacement_pid)
                tray_pid = replacement_pid
                self.assertIsNone(_probe(port, self.TOKEN, database, {}))
                _resume(args, self.TOKEN, database, {})
                self.assertFalse(_paused_path(port).exists())
                self.assertNotEqual(first_pid, _probe(port, self.TOKEN, database, {}))
            finally:
                try:
                    _exit(args, self.TOKEN, database)
                except (RuntimeError, OSError):
                    pass
                try:
                    self._close_test_tray(port)
                finally:
                    if previous is None:
                        os.environ.pop(TOKEN_ENV, None)
                    else:
                        os.environ[TOKEN_ENV] = previous

    def test_missing_token_and_foreign_port_fail_before_database_open(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "untouched.sqlite"
            no_token = {key: value for key, value in os.environ.items() if key not in (TOKEN_ENV, LEGACY_TOKEN_ENV)}
            missing = subprocess.run(
                [sys.executable, "-m", "neuron_tickets_library_mcp", "--shared",
                 "--database", str(database)],
                env=no_token, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertIn(TOKEN_ENV, missing.stderr)
            self.assertFalse(database.exists())

            class ForeignHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(404)
                    self.end_headers()

                def log_message(self, *_args):
                    pass

            foreign = http.server.HTTPServer(("127.0.0.1", 0), ForeignHandler)
            thread = threading.Thread(target=foreign.serve_forever, daemon=True)
            thread.start()
            try:
                occupied = subprocess.run(
                    [sys.executable, "-m", "neuron_tickets_library_mcp", "--shared",
                     "--database", str(database), "--port", str(foreign.server_port)],
                    env={**os.environ, TOKEN_ENV: self.TOKEN},
                    capture_output=True, text=True, timeout=10, check=False,
                )
                self.assertEqual(occupied.returncode, 2)
                self.assertIn("incompatible service", occupied.stderr)
                self.assertFalse(database.exists())
            finally:
                foreign.shutdown()
                foreign.server_close()
                thread.join(timeout=5)


@unittest.skipUnless(MCP_AVAILABLE, "optional MCP SDK is not installed")
class TicketMCPTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "shared.sqlite"
        self.lin = FeedbackMCPAdapter(self.database)
        self.lay = FeedbackMCPAdapter(self.database)

    def tearDown(self) -> None:
        self.lin.close()
        self.lay.close()
        self.temporary.cleanup()

    @staticmethod
    async def call(adapter: FeedbackMCPAdapter, name: str, **arguments: object) -> types.CallToolResult:
        return await adapter.call_tool(
            None,
            types.CallToolRequestParams(
                name=name, arguments={"contract_version": CONTRACT_VERSION, **arguments}
            ),
        )

    def _state(self) -> dict[str, list[tuple[object, ...]]]:
        connection = self.lin.engine.store.connection
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return {
            table: sorted((tuple(row) for row in connection.execute(f'SELECT * FROM "{table}"')), key=repr)
            for table in tables
        }

    async def test_one_seat_creates_and_another_lists_opens_and_updates_by_number(self) -> None:
        created = await self.call(
            self.lin, "write_ticket", action="create", writer="Lin",
            title="共有メモ", body="最初の結論", review_by="2026-12-31",
        )
        self.assertFalse(created.is_error, created.content[0].text)
        number = created.structured_content["ticket"]["ticket_id"]
        listed = await self.call(self.lay, "list_tickets")
        self.assertFalse(listed.is_error, listed.content[0].text)
        self.assertEqual(json.loads(listed.content[0].text), listed.structured_content)
        row = next(item for item in listed.structured_content["tickets"] if item["ticket_id"] == number)
        self.assertEqual(set(row), {"ticket_id", "title", "state", "review_by", "owner"})
        self.assertEqual(listed.structured_content["page_size"], 20)
        opened = await self.call(self.lay, "get_ticket", ticket_id=number)
        self.assertEqual(opened.structured_content["ticket"]["body"], "最初の結論")
        updated = await self.call(
            self.lay, "write_ticket", action="update", writer="Lay", ticket_id=number,
            expected_revision=1, body="更新した結論", reason="追加の根拠",
        )
        self.assertFalse(updated.is_error, updated.content[0].text)
        latest = await self.call(self.lin, "get_ticket", ticket_id=number)
        ticket = latest.structured_content["ticket"]
        self.assertEqual((ticket["revision"], ticket["body"]), (2, "更新した結論"))
        self.assertEqual([item["writer"] for item in ticket["history"]], ["Lin", "Lay"])
        first = await self.call(self.lin, "get_ticket", ticket_id=number, revision=1)
        self.assertEqual(first.structured_content["ticket"]["body"], "最初の結論")

    async def test_claim_conflict_and_stale_errors_carry_current_state(self) -> None:
        await self.call(self.lin, "write_ticket", action="create", writer="Lin", title="t", body="b")
        claimed = await self.call(
            self.lin, "write_ticket", action="claim", writer="Lin", ticket_id="NTL-1",
            expected_revision=1,
        )
        self.assertEqual(claimed.structured_content["ticket"]["owner"], "Lin")
        lost = await self.call(
            self.lay, "write_ticket", action="claim", writer="Lay", ticket_id="NTL-1",
            expected_revision=2,
        )
        self.assertTrue(lost.is_error)
        self.assertEqual(
            json.loads(lost.content[0].text),
            {
                "code": "ticket_claimed",
                "message": "another writer already owns this ticket",
                "retryable": False,
                "details": {"ticket_id": "NTL-1", "current_revision": 2, "owner": "Lin"},
            },
        )
        stale = await self.call(
            self.lay, "write_ticket", action="update", writer="Lay", ticket_id="NTL-1",
            expected_revision=1, body="x",
        )
        self.assertEqual(json.loads(stale.content[0].text)["code"], "stale_revision")
        self.assertTrue(json.loads(stale.content[0].text)["retryable"])
        owner_change = await self.call(
            self.lay, "write_ticket", action="update", writer="Lay", ticket_id="NTL-1",
            expected_revision=2, owner="Lay",
        )
        self.assertEqual(json.loads(owner_change.content[0].text)["code"], "invalid_argument")

    async def test_delete_archived_ticket_leaves_tombstone_for_other_seats(self) -> None:
        await self.call(self.lin, "write_ticket", action="create", writer="Lin", title="t", body="b")
        await self.call(
            self.lin, "write_ticket", action="create", writer="Lin", title="p", body="q",
            links=[{"link_type": "supersedes", "target_id": "NTL-1"}],
        )
        active = await self.call(
            self.lay, "write_ticket", action="delete", writer="Lay", ticket_id="NTL-1",
            expected_revision=1, reason="space",
        )
        self.assertEqual(json.loads(active.content[0].text)["code"], "ticket_not_archived")
        await self.call(
            self.lin, "write_ticket", action="update", writer="Lin", ticket_id="NTL-1",
            expected_revision=1, state="archived",
        )
        no_reason = await self.call(
            self.lay, "write_ticket", action="delete", writer="Lay", ticket_id="NTL-1",
            expected_revision=2,
        )
        self.assertEqual(json.loads(no_reason.content[0].text)["code"], "invalid_argument")
        deleted = await self.call(
            self.lay, "write_ticket", action="delete", writer="Lay", ticket_id="NTL-1",
            expected_revision=2, reason="space",
        )
        self.assertFalse(deleted.is_error, deleted.content[0].text)
        tombstone = deleted.structured_content["ticket"]
        self.assertEqual(
            set(tombstone), {"ticket_id", "deleted", "deleted_at", "deleted_by", "deletion_reason"}
        )
        opened = await self.call(self.lin, "get_ticket", ticket_id="NTL-1")
        self.assertEqual(opened.structured_content["ticket"], tombstone)
        listed = await self.call(self.lin, "list_tickets", state="all")
        self.assertEqual(
            [row["ticket_id"] for row in listed.structured_content["tickets"]], ["NTL-2"]
        )
        pointer = await self.call(self.lin, "get_ticket", ticket_id="NTL-2")
        self.assertEqual(
            pointer.structured_content["ticket"]["links"],
            [{"link_type": "supersedes", "target_id": "NTL-1", "deleted": True}],
        )
        again = await self.call(
            self.lin, "write_ticket", action="claim", writer="Lin", ticket_id="NTL-1",
            expected_revision=2,
        )
        self.assertEqual(json.loads(again.content[0].text)["code"], "ticket_deleted")

    async def test_read_tools_are_read_only_and_reject_unknown_fields(self) -> None:
        listed = await self.lin.list_tools()
        tools = {tool.name: tool for tool in listed.tools}
        for name in ("list_tickets", "get_ticket", "traverse_tickets"):
            self.assertTrue(tools[name].annotations.read_only_hint)
            self.assertFalse(tools[name].input_schema["additionalProperties"])
        self.assertFalse(tools["write_ticket"].annotations.read_only_hint)
        await self.call(self.lin, "write_ticket", action="create", writer="Lin", title="a", body="b")
        await self.call(
            self.lin, "write_ticket", action="create", writer="Lin", title="c", body="d",
            links=[{"link_type": "depends_on", "target_id": "NTL-1"}],
        )
        before = self._state()
        calls = (
            ("list_tickets", {}),
            ("list_tickets", {"state": "all", "sort": "relevance", "query": "a"}),
            ("list_tickets", {"sort": "relevance"}),
            ("get_ticket", {"ticket_id": "NTL-2"}),
            ("get_ticket", {"ticket_id": "NTL-9"}),
            ("traverse_tickets", {"ticket_id": "NTL-2", "max_hops": 2}),
            ("traverse_tickets", {"ticket_id": "NTL-2", "unknown": 1}),
        )
        for name, arguments in calls:
            await self.call(self.lay, name, **arguments)
        self.assertEqual(self._state(), before)
        traversed = await self.call(self.lay, "traverse_tickets", ticket_id="NTL-2")
        self.assertEqual(traversed.structured_content["results"][0]["path"], ["NTL-2 depends_on NTL-1"])
        unknown = await self.call(self.lin, "write_ticket", action="create", writer="Lin", title="a", body="b", extra=1)
        self.assertEqual(json.loads(unknown.content[0].text)["code"], "invalid_argument")
        missing = await self.call(self.lin, "get_ticket", ticket_id="NTL-9")
        self.assertEqual(json.loads(missing.content[0].text)["code"], "ticket_not_found")
        self.assertEqual(self._state(), before)


if __name__ == "__main__":
    unittest.main()
