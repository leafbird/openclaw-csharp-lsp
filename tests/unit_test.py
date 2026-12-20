#!/usr/bin/env python3
"""Fast tests for lsp-query.py that need no .NET SDK or Docker.

They drive the real daemon request handler against tests/mock_lsp_server.py.

Usage:
    python3 tests/unit_test.py
"""
import importlib.util
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "lsp-query.py"
MOCK = HERE / "mock_lsp_server.py"

spec = importlib.util.spec_from_file_location("lsp_query", SCRIPT)
lsp_query = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lsp_query)


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["LSP_SERVER"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(MOCK))}"
        os.environ.pop("LSP_LANG", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.daemon = lsp_query.MultiLangDaemon()

    def tearDown(self):
        self.daemon.shutdown_all()
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self._env)

    def ask(self, **req):
        return lsp_query._handle_request(self.daemon, req)

    def test_workspace_symbols_without_file_defaults_to_csharp(self):
        resp = self.ask(command="workspace-symbols", query="UserService",
                        workspace=str(self.root))
        self.assertNotIn("error", resp)
        self.assertIn("UserService", resp["result"])
        self.assertEqual([s[0] for s in self.daemon.active_servers()], ["csharp"])

    def test_language_from_request_wins(self):
        self.ask(command="workspace-symbols", query="x", workspace=str(self.root),
                 language="python")
        self.assertEqual([s[0] for s in self.daemon.active_servers()], ["python"])

    def test_edited_file_is_reread(self):
        src = self.root / "Program.cs"
        src.write_text("// version one\nclass A {}\n", encoding="utf-8")
        req = dict(command="hover", file=str(src), line=1, col=1, workspace=str(self.root))
        self.assertIn("version one", self.ask(**req)["result"])

        src.write_text("// version two, longer\nclass A {}\n", encoding="utf-8")
        st = src.stat()
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.assertIn("version two", self.ask(**req)["result"])

    def test_unchanged_file_is_not_reopened(self):
        src = self.root / "Program.cs"
        src.write_text("// same\n", encoding="utf-8")
        req = dict(command="hover", file=str(src), line=1, col=1, workspace=str(self.root))
        self.ask(**req)
        client = self.daemon.get_client("csharp", str(self.root))
        stamp = dict(client._open_files)
        self.ask(**req)
        self.assertEqual(client._open_files, stamp)

    def test_each_workspace_gets_its_own_server(self):
        a = self.root / "SolutionA"
        b = self.root / "SolutionB"
        a.mkdir()
        b.mkdir()
        ra = self.ask(command="workspace-symbols", query="Foo", workspace=str(a))["result"]
        rb = self.ask(command="workspace-symbols", query="Foo", workspace=str(b))["result"]
        self.assertIn(str(a), ra)
        self.assertIn(str(b), rb)
        self.assertEqual(len(self.daemon.active_servers()), 2)

        self.assertTrue(self.daemon.shutdown_lang("csharp"))
        self.assertEqual(self.daemon.active_servers(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
