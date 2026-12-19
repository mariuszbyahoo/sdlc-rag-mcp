"""Offline unit tests for the plugin loader and the default-profile override."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from sdlc_rag_mcp.runbook import RunbookStore
from server import SdlcRagService, create_mcp_server
from tests.fakes import CleanServerEnvMixin, FakeFastMCP, FakeGeminiClient

_GOOD_PLUGIN = """
def register(mcp):
    @mcp.tool()
    def demo_ping(name: str = "you") -> str:
        return f"pong {name}"
"""


class TestPlugins(CleanServerEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        sys.path.insert(0, tmp.name)
        self.addCleanup(sys.path.remove, tmp.name)

    def _module(self, name: str, source: str) -> str:
        (self.root / f"{name}.py").write_text(source, encoding="utf-8")
        self.addCleanup(sys.modules.pop, name, None)
        return name

    def _server(self, **service_kwargs) -> FakeFastMCP:
        service = SdlcRagService(
            runbook_store=RunbookStore(self.root / "runbook.db"),
            gemini_client=FakeGeminiClient(),  # type: ignore[arg-type]
            **service_kwargs,
        )
        return create_mcp_server(service=service, fastmcp_cls=FakeFastMCP)

    def test_no_env_var_registers_only_the_core_tools(self) -> None:
        for value in (None, "", " , "):
            with self.subTest(value=value):
                if value is not None:
                    os.environ["SDLC_RAG_PLUGINS"] = value
                self.assertEqual(len(self._server().tools), 11)

    def test_plugin_adds_its_tools(self) -> None:
        os.environ["SDLC_RAG_PLUGINS"] = self._module("sdlc_test_good_plugin", _GOOD_PLUGIN)
        server = self._server()
        self.assertEqual(len(server.tools), 12)
        self.assertEqual(server.tools["demo_ping"](), "pong you")

    def test_broken_plugins_are_logged_and_skipped(self) -> None:
        names = [
            "sdlc_test_missing_plugin",
            self._module("sdlc_test_no_register", "x = 1\n"),
            self._module("sdlc_test_import_error", "raise SystemExit(3)\n"),
            self._module(
                "sdlc_test_register_error",
                "def register(mcp):\n    raise RuntimeError('mail ops@example.com')\n",
            ),
            self._module("sdlc_test_good_after_bad", _GOOD_PLUGIN),
        ]
        os.environ["SDLC_RAG_PLUGINS"] = ", ".join(names)
        with self.assertLogs("sdlc_rag_mcp.plugins", level="WARNING") as logs:
            server = self._server()
        self.assertEqual(len(server.tools), 12)
        self.assertEqual(len(logs.output), 4)
        for name, line in zip(names, logs.output):
            self.assertIn(name, line)
        self.assertNotIn("ops@example.com", "".join(logs.output))

    def test_profile_override_sets_default_and_resolves_by_name(self) -> None:
        project = self.root / "my-app"
        (project / "profiles").mkdir(parents=True)
        (project / "logs").mkdir()
        (project / "logs" / "run.log").write_text("Run summary: evaluated=7\n", encoding="utf-8")
        profile = project / "profiles" / "my-app.yaml"
        profile.write_text("name: my-app\nproject_root: .\n", encoding="utf-8")
        os.environ["SDLC_RAG_PROFILE"] = str(profile)
        tools = self._server().tools

        for label, kwargs, expected in (
            ("default", {}, 7),
            ("by_name", {"project": "my-app"}, 7),
            ("bundled_still_available", {"project": "example"}, 3),
        ):
            with self.subTest(case=label):
                self.assertEqual(json.loads(tools["get_run_report"](**kwargs))["evaluated"], expected)

        with self.subTest(case="missing_file_fails_on_use_not_on_startup"):
            os.environ["SDLC_RAG_PROFILE"] = str(self.root / "nope.yaml")
            server = self._server()
            with self.assertRaises(FileNotFoundError):
                server.tools["get_run_report"]()


if __name__ == "__main__":
    unittest.main()
