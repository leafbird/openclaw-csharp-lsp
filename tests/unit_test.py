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
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.daemon = lsp_query.Daemon()

    def tearDown(self):
        self.daemon.shutdown_all()
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self._env)

    def ask(self, **req):
        return lsp_query._handle_request(self.daemon, req)

    def test_workspace_symbols_needs_no_file(self):
        resp = self.ask(command="workspace-symbols", query="UserService",
                        workspace=str(self.root))
        self.assertNotIn("error", resp)
        self.assertIn("UserService", resp["result"])
        self.assertEqual([s[0] for s in self.daemon.active_servers()], [str(self.root)])

    def test_other_file_types_are_refused(self):
        for name in ("app.py", "app.ts", "Makefile"):
            with self.subTest(name=name):
                resp = self.ask(**self.hover_request(name))
                self.assertIn("Only C# files (.cs, .csx) are supported", resp["error"])
        self.assertEqual(self.daemon.active_servers(), [])

    def test_unwritable_debug_log_does_not_break_queries(self):
        for path in (str(self.root), str(self.root / "missing" / "x.log")):
            with self.subTest(path=path), mock.patch.object(lsp_query, "DEBUG_LOG", path):
                self.daemon.shutdown_all()
                self.assertIn("first line: // text", self.ask(**self.hover_request())["result"])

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
        client = self.daemon.get_client(str(self.root))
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

        self.assertIn("shutdown csharp", self.ask(command="shutdown", language="csharp")["result"])
        self.assertEqual(self.daemon.active_servers(), [])

    def hover_request(self, name="Program.cs"):
        src = self.root / name
        src.write_text("// text\n", encoding="utf-8")
        return dict(command="hover", file=str(src), line=1, col=1, workspace=str(self.root))

    def test_killed_server_is_replaced_on_next_query(self):
        req = self.hover_request()
        self.ask(**req)
        old = self.daemon.get_client(str(self.root))
        old._proc.kill()
        old._proc.wait()
        self.assertIn("text", self.ask(**req)["result"])
        self.assertIsNot(self.daemon.get_client(str(self.root)), old)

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

    FILE_METHODS = {"definition": "definition", "references": "references", "hover": "hover",
                    "symbols": "documentSymbol", "completions": "completion",
                    "signature": "signatureHelp", "rename": "rename"}

    def test_request_without_answer_is_not_an_empty_result(self):
        for command, method in self.FILE_METHODS.items():
            with self.subTest(command=command), mock.patch.object(lsp_query, "REQUEST_TIMEOUT", 0.3):
                self.daemon.shutdown_all()
                os.environ["LSP_SERVER"] = mock_cmd("--hang-on", f"textDocument/{method}")
                with self.assertRaisesRegex(Exception, f"did not answer textDocument/{method}"):
                    self.ask(**{**self.hover_request(), "command": command})
                client = self.daemon.get_client(str(self.root))
                self.assertEqual(client._pending, {})
                client.kill()  # it hangs, so a shutdown request would wait

    def test_error_response_is_not_an_empty_result(self):
        for command, method in self.FILE_METHODS.items():
            with self.subTest(command=command):
                self.daemon.shutdown_all()
                os.environ["LSP_SERVER"] = mock_cmd("--error-on", f"textDocument/{method}")
                with self.assertRaisesRegex(Exception, "mock failure"):
                    self.ask(**{**self.hover_request(), "command": command})
        self.daemon.shutdown_all()
        os.environ["LSP_SERVER"] = mock_cmd("--error-on", "workspace/symbol")
        with self.assertRaisesRegex(Exception, "mock failure"):
            self.ask(command="workspace-symbols", query="Foo", workspace=str(self.root))

    def test_empty_results_are_still_reported_as_such(self):
        for command, text in (("definition", "Not found"), ("references", "Not found"),
                              ("symbols", "No symbols"), ("diagnostics", "No diagnostics")):
            with self.subTest(command=command):
                self.assertEqual(
                    self.ask(**{**self.hover_request(), "command": command})["result"], text)

    def test_missing_diagnostics_are_not_reported_as_none(self):
        os.environ["LSP_SERVER"] = mock_cmd("--no-diagnostics")
        with mock.patch.object(lsp_query, "DIAGNOSTICS_TIMEOUT", 0.3):
            with self.assertRaisesRegex(Exception, "has not sent diagnostics"):
                self.ask(**{**self.hover_request(), "command": "diagnostics"})

    def test_missing_file_is_an_error(self):
        req = self.hover_request()
        self.ask(**req)
        Path(req["file"]).unlink()
        for command in (*self.FILE_METHODS, "diagnostics"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(Exception, "File not found"):
                    self.ask(**{**req, "command": command})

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
        client = self.daemon.get_client(str(ws))
        self.assertTrue(client._send_request("workspace/symbol", {"query": "x"})
                        ["result"][0]["location"]["uri"].isascii())

    def test_diagnostics_match_when_server_encodes_uris_differently(self):
        os.environ["LSP_SERVER"] = mock_cmd("--recode-uris")
        req = self.hover_request("한글 파일 #1.cs")
        start = time.monotonic()
        resp = self.ask(**{**req, "command": "diagnostics"})
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("mock warning", resp["result"])

    def test_first_query_waits_for_solution_load(self):
        for extra in ([], ["--load-on-demand"]):
            with self.subTest(extra=extra):
                self.daemon.shutdown_all()
                os.environ["LSP_SERVER"] = mock_cmd("--load-seconds", 2, *extra)
                start = time.monotonic()
                self.assertIn("first line: // text", self.ask(**self.hover_request())["result"])
                self.assertLess(time.monotonic() - start, 10)

    def test_workspace_symbols_waits_for_solution_load(self):
        os.environ["LSP_SERVER"] = mock_cmd("--load-seconds", 2)
        resp = self.ask(command="workspace-symbols", query="Foo", workspace=str(self.root))
        self.assertIn("Foo", resp["result"])

    def test_unfinished_load_is_an_error_and_the_next_query_keeps_waiting(self):
        os.environ["LSP_SERVER"] = mock_cmd("--load-seconds", 4)
        req = self.hover_request()
        with mock.patch.object(lsp_query, "LOAD_TIMEOUT", 1, create=True):
            with self.assertRaisesRegex(Exception, "still loading.*project 1/3"):
                self.ask(**req)
        client = self.daemon.get_client(str(self.root))
        self.assertIn("first line: // text", self.ask(**req)["result"])
        self.assertIs(self.daemon.get_client(str(self.root)), client)

    def test_missing_project_is_reported_even_if_the_server_exits(self):
        os.environ["LSP_SERVER"] = mock_cmd("--no-project", "--exit-on-load")
        for _ in range(3):
            with self.assertRaisesRegex(Exception, "No .sln, .slnx or .csproj found"):
                self.ask(**self.hover_request())

    def test_missing_project_is_reported_if_the_log_is_read_after_the_exit(self):
        os.environ["LSP_SERVER"] = mock_cmd("--no-project", "--exit-on-load")
        handle = lsp_query.LSPClient._handle_notification

        def slow(client, msg):
            client._proc.wait()
            time.sleep(0.3)
            handle(client, msg)

        with mock.patch.object(lsp_query.LSPClient, "_handle_notification", slow):
            with self.assertRaisesRegex(Exception, "No .sln, .slnx or .csproj found"):
                self.ask(**self.hover_request())

    def test_exit_without_that_log_is_a_server_death(self):
        os.environ["LSP_SERVER"] = mock_cmd("--exit-on-load")
        with self.assertRaisesRegex(Exception, "csharp server died"):
            self.ask(**self.hover_request())

    def test_workspace_without_project_is_an_error(self):
        os.environ["LSP_SERVER"] = mock_cmd("--no-project")
        with self.assertRaisesRegex(Exception, "No .sln, .slnx or .csproj found"):
            self.ask(**self.hover_request())
        os.environ["LSP_SERVER"] = mock_cmd()
        self.assertIn("first line: // text", self.ask(**self.hover_request())["result"])


FAKE_DOTNET = """#!/bin/bash
case "$1 $2" in
  "--version ") echo fake ;;
  "--list-sdks ") for v in $FAKE_SDKS; do echo "$v [/sdk]"; done ;;
  "tool list") echo "Package Id  Version  Commands"
               [ -z "$FAKE_TOOL" ] || echo "csharp-ls  $FAKE_TOOL  csharp-ls" ;;
  "tool install"|"tool update") echo "$*" >> "$HOME/calls" ;;
  "restore "*) echo "$2" > "$HOME/restored" ;;
esac
"""


class SetupTests(unittest.TestCase):
    """setup.sh with a fake dotnet, a temporary HOME and no /usr/local/bin."""

    def run_setup(self, sdks, tool=""):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "scripts").mkdir()
            dotnet = root / "bin" / "dotnet"
            dotnet.write_text(FAKE_DOTNET)
            dotnet.chmod(0o755)
            text = (SCRIPT.parent / "setup.sh").read_text(encoding="utf-8")
            self.assertIn('"/usr/local/bin" ', text)
            setup = root / "scripts" / "setup.sh"
            setup.write_text(text.replace('"/usr/local/bin" ', ""), encoding="utf-8")
            (root / "scripts" / "lsp-query.py").write_text("")
            res = subprocess.run(
                ["bash", str(setup)], capture_output=True, text=True, timeout=30,
                env={"HOME": tmp, "PATH": f"{root}/bin:/usr/bin:/bin",
                     "FAKE_SDKS": sdks, "FAKE_TOOL": tool})
            calls = root / "calls"
            return res, calls.read_text().strip() if calls.exists() else ""

    def test_version_follows_the_newest_supported_sdk(self):
        for sdks, version in (("9.0.300", "0.20.0"), ("10.0.203", "0.28.0"),
                              ("9.0.300 10.0.203", "0.28.0"),
                              ("10.0.203 11.0.101", "0.30.0")):
            with self.subTest(sdks=sdks):
                res, calls = self.run_setup(sdks)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(calls, f"tool install --global csharp-ls --version {version}")

    def test_unsupported_sdk_is_refused(self):
        res, calls = self.run_setup("8.0.400")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(calls, "")

    def test_version_pinned_by_older_setup_is_updated_when_it_cannot_run(self):
        _, calls = self.run_setup("10.0.203", tool="0.20.0")
        self.assertEqual(calls, "tool update --global csharp-ls --version 0.28.0")

    def test_working_version_is_kept(self):
        for sdks, tool in (("9.0.300 10.0.203", "0.20.0"), ("10.0.203", "0.25.0")):
            with self.subTest(sdks=sdks, tool=tool):
                res, calls = self.run_setup(sdks, tool=tool)
                self.assertEqual((res.returncode, calls), (0, ""))

    def test_mismatched_user_version_is_kept_and_command_is_shown(self):
        res, calls = self.run_setup("9.0.300", tool="0.25.0")
        self.assertEqual(calls, "")
        self.assertIn("dotnet tool update --global csharp-ls --version 0.20.0 --allow-downgrade",
                      res.stdout)
        self.assertNotIn("셋업 완료!", res.stdout)


class SetupVerifyTests(unittest.TestCase):
    """setup.sh --verify next to a daemon on the default socket of a temporary HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.kill_all)
        tools = self.home / ".dotnet" / "tools"
        for d in (self.home / "bin", self.home / "scripts", tools):
            d.mkdir(parents=True)
        dotnet = self.home / "bin" / "dotnet"
        dotnet.write_text(FAKE_DOTNET)
        dotnet.chmod(0o755)
        self.csharp_ls = tools / "csharp-ls"
        self.installed_log = self.home / "installed-pids"

        text = (SCRIPT.parent / "setup.sh").read_text(encoding="utf-8")
        self.assertIn('"/usr/local/bin" ', text)
        self.setup = self.home / "scripts" / "setup.sh"
        self.setup.write_text(text.replace('"/usr/local/bin" ', ""), encoding="utf-8")
        self.script = self.home / "scripts" / "lsp-query.py"
        shutil.copy(SCRIPT, self.script)

        self.src = self.home / "Program.cs"
        self.src.write_text("// text\n", encoding="utf-8")
        self.env = {"HOME": str(self.home), "PATH": f"{self.home}/bin:/usr/bin:/bin",
                    "FAKE_SDKS": "10.0.203", "FAKE_TOOL": "0.28.0",
                    "LSP_SERVER": mock_cmd("--log", self.home / "user-pids"),
                    "LSP_WORKSPACE": str(self.home)}
        self.pid_file = self.home / ".cache" / "lsp-query" / "daemon.sock.pid"
        self.shared = self.hover_shared()

    def processes(self):
        """Pids of the processes that have the temporary HOME in their command line."""
        out = subprocess.run(["ps", "-axww", "-o", "pid=,command="],
                             capture_output=True, text=True, check=True).stdout
        return {int(line.split()[0]) for line in out.splitlines() if str(self.home) in line}

    def kill_all(self):
        for pid in self.processes():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def hover_shared(self):
        res = subprocess.run([sys.executable, str(self.script), "hover", str(self.src), "1", "1"],
                             env=self.env, capture_output=True, text=True, timeout=60)
        self.assertIn("first line: // text", res.stdout, res.stderr)
        return int(self.pid_file.read_text())

    def install_server(self, *mock_args):
        self.csharp_ls.write_text(
            f"#!/bin/sh\nexec {mock_cmd('--log', self.installed_log, *mock_args)}\n")
        self.csharp_ls.chmod(0o755)

    def start_verify(self, **extra):
        self.before = self.processes()
        return subprocess.Popen(
            ["bash", str(self.setup), "--verify"], env={**self.env, **extra},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
            # A shell cannot trap SIGINT if it was ignored when the shell started.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def assert_only_shared_daemon_left(self):
        self.assertEqual(self.processes(), self.before)
        self.assertFalse(Path((self.home / "restored").read_text().strip()).exists())
        self.assertEqual(self.hover_shared(), self.shared)

    def test_success_keeps_the_shared_daemon(self):
        self.install_server("--hover-text", "int Calculator.Add(int a, int b)")
        out, _ = (proc := self.start_verify()).communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("모든 검증 완료", out)
        self.assert_only_shared_daemon_left()

    def test_user_environment_is_not_used(self):
        self.install_server("--hover-text", "int Calculator.Add(int a, int b)")
        debug_log = self.home / "debug.log"
        out, _ = (proc := self.start_verify(
            LSP_SOCK=str(self.pid_file.with_suffix("")), LSP_DEBUG_LOG=str(debug_log),
            LSP_TIMEOUT="not a number")).communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(self.installed_log.exists())
        self.assertFalse(debug_log.exists())
        self.assert_only_shared_daemon_left()

    def test_failure_has_a_nonzero_exit_code(self):
        for args in (["--hover-text", "something else"], ["--die-on", "textDocument/hover"]):
            with self.subTest(args=args):
                self.install_server(*args)
                out, _ = (proc := self.start_verify()).communicate(timeout=60)
                self.assertNotEqual(proc.returncode, 0, out)
                self.assertIn("hover 테스트 실패", out)
                self.assertNotIn("모든 검증 완료", out)
                self.assert_only_shared_daemon_left()

    def test_ctrl_c_leaves_nothing_behind(self):
        self.install_server("--hang-on", "textDocument/hover")
        proc = self.start_verify()
        self.assertTrue(wait_until(
            lambda: self.installed_log.exists() and self.installed_log.read_text().strip()))
        os.killpg(proc.pid, signal.SIGINT)
        out, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 130, out)
        self.assert_only_shared_daemon_left()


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

    def env(self, *mock_args, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("LSP_")}
        env.update(LSP_SOCK=str(self.sock), LSP_WORKSPACE=str(self.root),
                   LSP_TIMEOUT="60", LSP_SERVER=mock_cmd("--log", self.log, *mock_args), **extra)
        return env

    def cli(self, *args, script=SCRIPT, **extra):
        return subprocess.run([sys.executable, str(script), *args], env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)

    def hover(self, **kwargs):
        res = self.cli("hover", str(self.src), "1", "1", **kwargs)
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

    def test_shutdown_of_unknown_language_changes_nothing(self):
        pid = self.hover()
        res = self.cli("shutdown", "python")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Unknown language: python", res.stderr)
        self.assertIn(str(self.root), self.cli("servers").stdout)
        self.assertEqual(self.hover(), pid)

    def test_shutdown_ends_a_daemon_that_ignores_the_request(self):
        # Stands in for a 1.2.1 daemon, which only stopped its servers.
        text = SCRIPT.read_text(encoding="utf-8")
        old_script = self.root / "old.py"
        old_script.write_text(text.replace("stopping = True", "stopping = False"), encoding="utf-8")
        self.assertNotEqual(old_script.read_text(encoding="utf-8"), text)
        old = self.hover(script=old_script)
        self.cli("shutdown")
        self.assertFalse(is_running(old))
        self.assertNotEqual(self.hover(), old)

    def test_debug_log_is_written_only_on_request(self):
        default = Path("/tmp/lsp-query-debug.log")
        before = default.stat().st_mtime_ns if default.exists() else None
        self.hover()
        self.assertEqual(default.stat().st_mtime_ns if default.exists() else None, before)
        self.cli("shutdown")

        log = self.root / "debug.log"
        self.hover(LSP_DEBUG_LOG=str(log))
        self.assertIn("textDocument/publishDiagnostics", log.read_text())
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_shutdown_language_keeps_the_daemon(self):
        pid = self.hover()
        self.assertIn("shutdown csharp", self.cli("shutdown", "csharp").stdout)
        self.assertIn("No active servers", self.cli("servers").stdout)
        self.assertEqual(self.hover(), pid)

    def test_query_after_a_killed_daemon_starts_a_new_one(self):
        old = self.hover()
        os.kill(old, signal.SIGKILL)
        self.assertTrue(wait_until(lambda: not is_running(old)))
        self.assertTrue(self.sock.exists())
        self.assertTrue(self.pid_file.exists())
        self.assertNotEqual(self.hover(), old)

    def test_pid_file_is_not_written_through_a_symlink(self):
        target = self.root / "target"
        for content in (None, "keep"):
            with self.subTest(content=content):
                if content is not None:
                    target.write_text(content)
                self.pid_file.symlink_to(target)
                # Started directly: a query would first remove a link to an existing file.
                daemon = subprocess.Popen(
                    [sys.executable, "-c", "import runpy, sys; "
                     "runpy.run_path(sys.argv[1])['_run_daemon']()", str(SCRIPT)],
                    env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.daemons.add(daemon.pid)
                try:
                    self.assertTrue(wait_until(
                        lambda: self.pid_file.exists()
                        and self.pid_file.read_text() == str(daemon.pid)))
                    self.assertFalse(self.pid_file.is_symlink())
                    self.assertEqual(self.pid_file.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(target.read_text() if target.exists() else None, content)
                finally:
                    daemon.terminate()
                    daemon.wait(timeout=10)
                    self.pid_file.unlink(missing_ok=True)
                    target.unlink(missing_ok=True)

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
