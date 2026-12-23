#!/usr/bin/env python3
"""Fast tests for lsp-query.py that need no .NET SDK or Docker.

They drive the real daemon request handler, and for the lifecycle tests real
daemon processes on a temporary socket, against tests/mock_lsp_server.py.

Usage:
    python3 tests/unit_test.py
"""
import importlib.util
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "lsp-query.py"
MOCK = HERE / "mock_lsp_server.py"

spec = importlib.util.spec_from_file_location("lsp_query", SCRIPT)
lsp_query = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lsp_query)


def mock_cmd(*args):
    return " ".join(shlex.quote(str(a)) for a in (sys.executable, MOCK, *args))


def is_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def wait_until(cond, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["LSP_SERVER"] = mock_cmd()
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

    def hover_request(self, name="Program.cs"):
        src = self.root / name
        src.write_text("// text\n", encoding="utf-8")
        return dict(command="hover", file=str(src), line=1, col=1, workspace=str(self.root))

    def test_killed_server_is_replaced_on_next_query(self):
        req = self.hover_request()
        self.ask(**req)
        old = self.daemon.get_client("csharp", str(self.root))
        old._proc.kill()
        old._proc.wait()
        self.assertIn("text", self.ask(**req)["result"])
        self.assertIsNot(self.daemon.get_client("csharp", str(self.root)), old)

    def assert_death_reported_quickly(self, method):
        os.environ["LSP_SERVER"] = mock_cmd("--die-on", method)
        start = time.monotonic()
        with self.assertRaisesRegex(Exception, "server died"):
            self.ask(**self.hover_request())
        self.assertLess(time.monotonic() - start, 10)

    def test_server_death_while_opening_file_is_reported_quickly(self):
        self.assert_death_reported_quickly("textDocument/didOpen")

    def test_server_death_during_request_is_reported_quickly(self):
        self.assert_death_reported_quickly("textDocument/hover")

    def test_server_death_during_startup_is_not_registered_or_retried(self):
        log = self.root / "pids"
        os.environ["LSP_SERVER"] = mock_cmd("--die-on", "initialize", "--log", log)
        start = time.monotonic()
        resp = self.ask(**self.hover_request())
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("Failed to start csharp server", resp["error"])
        self.assertEqual(self.daemon.active_servers(), [])
        self.assertEqual(len(log.read_text().split()), 1)

    def test_uri_is_percent_encoded_and_round_trips(self):
        self.assertEqual(lsp_query.uri("/a b/한#%41.cs"),
                         "file:///a%20b/%ED%95%9C%23%2541.cs")
        for path in ("/a b/한글/c#/100%.cs", "/x/%20/y.cs", "/plain/Program.cs"):
            with self.subTest(path=path):
                self.assertEqual(lsp_query.path_from_uri(lsp_query.uri(path)), path)

    def test_uris_from_server_are_decoded_in_results(self):
        ws = self.root / "내 솔루션 #1"
        ws.mkdir()
        resp = self.ask(command="workspace-symbols", query="Foo", workspace=str(ws))
        self.assertIn(f"{ws}/Found.cs", resp["result"])
        client = self.daemon.get_client("csharp", str(ws))
        self.assertTrue(client._send_request("workspace/symbol", {"query": "x"})
                        ["result"][0]["location"]["uri"].isascii())

    def test_diagnostics_match_when_server_encodes_uris_differently(self):
        os.environ["LSP_SERVER"] = mock_cmd("--recode-uris")
        req = self.hover_request("한글 파일 #1.cs")
        start = time.monotonic()
        resp = self.ask(**{**req, "command": "diagnostics"})
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("mock warning", resp["result"])


class DaemonProcessTests(unittest.TestCase):
    """Real daemon processes, isolated from the user's daemon by LSP_SOCK."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sock = self.root / "d.sock"
        self.pid_file = self.root / "d.sock.pid"
        self.log = self.root / "pids"
        self.src = self.root / "Program.cs"
        self.src.write_text("// text\n", encoding="utf-8")
        self.daemons = set()

    def tearDown(self):
        if self.pid_file.exists():
            self.daemon_pid()
        servers = [int(p) for p in self.log.read_text().split()] if self.log.exists() else []
        for pid in [*self.daemons, *servers]:
            if is_running(pid):
                os.kill(pid, signal.SIGKILL)
        self.tmp.cleanup()

    def env(self, *mock_args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("LSP_")}
        env.update(LSP_SOCK=str(self.sock), LSP_WORKSPACE=str(self.root),
                   LSP_TIMEOUT="60", LSP_SERVER=mock_cmd("--log", self.log, *mock_args))
        return env

    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env(),
                              capture_output=True, text=True, timeout=60)

    def hover(self):
        res = self.cli("hover", str(self.src), "1", "1")
        self.assertIn("first line: // text", res.stdout, res.stderr)
        return self.daemon_pid()

    def daemon_pid(self):
        pid = int(self.pid_file.read_text())
        self.daemons.add(pid)
        return pid

    def test_shutdown_ends_the_daemon_and_next_query_starts_a_new_one(self):
        pid = self.hover()
        for _ in range(3):
            self.assertIn("shutdown all", self.cli("shutdown").stdout)
            new_pid = self.hover()
            self.assertNotEqual(new_pid, pid)
            self.assertTrue(wait_until(lambda: not is_running(pid)))
            self.assertTrue(self.sock.exists())
            pid = new_pid
        self.cli("shutdown")
        self.assertTrue(wait_until(lambda: not is_running(pid)))
        self.assertFalse(self.sock.exists())
        self.assertFalse(self.pid_file.exists())

    def test_shutdown_language_keeps_the_daemon(self):
        pid = self.hover()
        self.assertIn("shutdown csharp", self.cli("shutdown", "csharp").stdout)
        self.assertIn("No active servers", self.cli("servers").stdout)
        self.assertEqual(self.hover(), pid)

    def test_old_daemon_leaves_files_of_new_daemon(self):
        old = self.hover()
        self.sock.unlink()
        self.pid_file.unlink()
        new = self.hover()
        self.assertNotEqual(new, old)
        os.kill(old, signal.SIGTERM)
        self.assertTrue(wait_until(lambda: not is_running(old)))
        self.assertTrue(self.sock.exists())
        self.assertEqual(self.hover(), new)

    def test_sigterm_during_server_startup_leaves_nothing_behind(self):
        query = subprocess.Popen(
            [sys.executable, str(SCRIPT), "hover", str(self.src), "1", "1"],
            env=self.env("--hang-on", "initialize"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(wait_until(lambda: self.log.exists() and self.log.read_text().strip()))
        daemon, server = self.daemon_pid(), int(self.log.read_text())
        os.kill(daemon, signal.SIGTERM)
        ended = wait_until(lambda: not is_running(daemon) and not is_running(server))
        if not ended:
            query.kill()
        query.wait(timeout=10)
        self.assertTrue(ended)
        self.assertFalse(self.sock.exists())
        self.assertFalse(self.pid_file.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
