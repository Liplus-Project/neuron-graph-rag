"""Exercise the distribution artifact without importing from the checkout."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MODULES = {
    "__init__", "__main__", "benchmark", "cli", "config_provenance",
    "cpu_shortlist_retrieval", "cuda_shortlist_retrieval", "d1_fixture", "database_home", "dynamics",
    "engine", "evaluation", "evidence_feedback", "exclusion_intent",
    "feedback", "judgments", "home_migration", "models", "ontology", "precision_control",
    "retrieval", "sample", "semantic_retrieval", "storage", "tickets", "user_config",
}


class RuntimeWheelTest(unittest.TestCase):
    def test_isolated_wheel_contents_and_entry_points(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            wheels = temporary / "wheels"
            installed = temporary / "installed"
            wheels.mkdir()
            subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(wheels), str(ROOT)],
                check=True, capture_output=True, text=True,
            )
            wheel, = wheels.glob("neuron_tickets_library-*.whl")
            with zipfile.ZipFile(wheel) as archive:
                paths = set(archive.namelist())
                metadata_path = next(path for path in paths if path.endswith(".dist-info/METADATA"))
                metadata = archive.read(metadata_path).decode("utf-8")
                entry_points_path = next(path for path in paths if path.endswith(".dist-info/entry_points.txt"))
                entry_points = archive.read(entry_points_path).decode("utf-8")
            self.assertNotIn("Requires-Dist: torch", metadata)
            self.assertNotIn("Requires-Dist: transformers", metadata)
            modules = {
                Path(path).stem for path in paths
                if path.startswith("neuron_tickets_library/") and path.endswith(".py")
            }
            self.assertEqual(modules, RUNTIME_MODULES)
            self.assertTrue({"neuron_tickets_library_mcp/__init__.py", "neuron_tickets_library_mcp/server.py",
                             "neuron_tickets_library_mcp/__main__.py", "neuron_tickets_library_mcp/http_server.py",
                             "neuron_tickets_library_mcp/shared_proxy.py",
                             "neuron_tickets_library_mcp/tray_controller.py"} <= paths)
            self.assertIn("neuron-tickets-library-mcp = neuron_tickets_library_mcp.server:main", entry_points)
            self.assertIn("neuron-tickets-library = neuron_tickets_library.cli:main", entry_points)
            # Short aliases; a bare ntl / ngr command is not installed.
            self.assertIn("ntlib = neuron_tickets_library.cli:main", entry_points)
            self.assertIn("ntlib-mcp = neuron_tickets_library_mcp.server:main", entry_points)
            self.assertNotRegex(entry_points, r"(?m)^(ntl|ngr)(-mcp)? =")
            for asset in ("ntl.png", "ntl.ico"):
                relative = f"neuron_tickets_library_mcp/assets/{asset}"
                self.assertIn(relative, paths)
                with zipfile.ZipFile(wheel) as archive:
                    self.assertEqual(archive.read(relative), (ROOT / "src" / relative).read_bytes())
            self.assertNotIn("neuron_tickets_library/decision_wiki_import.py", paths)
            self.assertNotIn("neuron_tickets_library/github_source.py", paths)
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(installed), str(wheel)],
                check=True, capture_output=True, text=True,
            )
            environment = dict(os.environ, PYTHONPATH=str(installed), PYTHONNOUSERSITE="1")

            def run(*args: str) -> str:
                result = subprocess.run(
                    [sys.executable, *args], cwd=temporary, env=environment,
                    check=False, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            location = run("-c", "import neuron_tickets_library; print(neuron_tickets_library.__file__)").strip()
            self.assertTrue(Path(location).is_relative_to(installed), location)
            run("-c", "from neuron_tickets_library.semantic_retrieval import attach_semantic_retriever; "
                "from neuron_tickets_library.cpu_shortlist_retrieval import attach_cpu_shortlist_retriever; "
                "from neuron_tickets_library.cuda_shortlist_retrieval import attach_cuda_shortlist_retriever")
            run("-c", "from neuron_tickets_library.user_config import resolve_shared; "
                "from neuron_tickets_library.home_migration import migrate_home; "
                "assert callable(resolve_shared) and callable(migrate_home)")
            run("-c", "import sys; from neuron_tickets_library.cuda_shortlist_retrieval import LocalPinnedCudaV2M3; "
                "assert 'torch' not in sys.modules and 'transformers' not in sys.modules; "
                "assert LocalPinnedCudaV2M3('missing')._runtime is None")
            run("-c", "import importlib.util; assert importlib.util.find_spec("
                "'neuron_tickets_library.decision_wiki_import') is None")
            demo = json.loads(run("-m", "neuron_tickets_library", "demo"))
            self.assertEqual(demo["feedback_count"], 1)
            evaluation = json.loads(run("-m", "neuron_tickets_library", "eval"))
            self.assertEqual(evaluation["cases"], 3)
            benchmark = json.loads(run(
                "-m", "neuron_tickets_library", "benchmark", "--fixture",
                str(ROOT / "tests/fixtures/d1_liplus_benchmark.json"), "--gold",
                str(ROOT / "tests/fixtures/d1_liplus_benchmark.gold.json"),
            ))
            self.assertIn("cases", benchmark)
            if importlib.util.find_spec("mcp") is not None:
                run(str(ROOT / "tests/test_tray_icon.py"))
                self._check_optional_mcp(run)
                run("-c", "from neuron_tickets_library_mcp.http_server import create_http_app; "
                    "assert callable(create_http_app)")
                self.assertIn("--cuda-cache", run("-m", "neuron_tickets_library_mcp", "--http", "--help"))
                self.assertIn("--confirm-stopped", run("-m", "neuron_tickets_library_mcp", "--migrate-home", "--help"))
                run("-c", "from neuron_tickets_library_mcp.native_registration import register_codex; "
                    "assert callable(register_codex)")

    def _check_optional_mcp(self, run) -> None:
        script = """
import asyncio
from mcp import types
from neuron_tickets_library import NeuronTicketsLibrary
from neuron_tickets_library_mcp.server import CONTRACT_VERSION, FeedbackMCPAdapter

async def check():
    with NeuronTicketsLibrary('mcp.db') as engine:
        engine.add_document('source', 'cache invalidation decision')
    adapter = FeedbackMCPAdapter('mcp.db')
    try:
        tools = await adapter.list_tools()
        assert {'search', 'record_source_use', 'record_outcome', 'write_judgment',
                'search_judgments'} <= {tool.name for tool in tools.tools}
        result = await adapter.call_tool(None, types.CallToolRequestParams(
            name='search', arguments={'contract_version': CONTRACT_VERSION,
                                      'query': 'cache invalidation'}))
        assert not result.is_error and result.structured_content['hits']
        trace_id = result.structured_content['trace_id']
        result = await adapter.call_tool(None, types.CallToolRequestParams(
            name='record_source_use', arguments={'contract_version': CONTRACT_VERSION,
              'idempotency_key': 'wheel-source-use', 'trace_id': trace_id,
              'events': [{'node_id': 'source', 'stage': stage}
                         for stage in ('selected', 'validated', 'used')]}))
        assert not result.is_error
        result = await adapter.call_tool(None, types.CallToolRequestParams(
            name='record_outcome', arguments={'contract_version': CONTRACT_VERSION,
              'idempotency_key': 'wheel-outcome', 'trace_id': trace_id,
              'node_ids': ['source'], 'outcome': 'confirmed', 'summary': 'confirmed'}))
        assert not result.is_error
        result = await adapter.call_tool(None, types.CallToolRequestParams(
            name='write_judgment', arguments={'contract_version': CONTRACT_VERSION,
              'action': 'add', 'judgment_id': 'wheel-judgment',
              'statement': 'Use the domain API', 'rationale': 'Wheel API smoke test',
              'provenance': {'source': 'test'}}))
        assert not result.is_error and result.structured_content['judgment']['revision'] == 1
        result = await adapter.call_tool(None, types.CallToolRequestParams(
            name='search_judgments', arguments={'contract_version': CONTRACT_VERSION,
              'query': 'domain API'}))
        assert not result.is_error
        assert 'wheel-judgment' in {
            item['judgment_id'] for item in result.structured_content['judgments']}
    finally:
        adapter.close()

asyncio.run(check())
"""
        run("-c", script)


if __name__ == "__main__":
    unittest.main()
