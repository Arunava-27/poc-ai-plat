import contextlib
import io
import json
import tempfile
import threading
import os
import subprocess
import sys
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from app import cli, gitops, monitor, tools, tunnel, ui
from app.agent import Session
from app.llm import LLMClient, LLMError, normalise
from app.store import SessionStore
from tests import fake_model


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        gitops.init(self.root)
        gitops.git(self.root, "config", "user.email", "test@example.com")
        gitops.git(self.root, "config", "user.name", "Test")


class WorkspaceTests(Base):
    def test_paths_are_confined(self):
        ws = tools.Workspace(self.root)
        bad_paths = ["../x", "/etc/passwd", ".git/config", ".GIT/hooks/pre-commit", ".git./config", "GIT~1/config"]
        try:
            os.symlink(self.root.parent, self.root / "link")
            bad_paths.append("link/x")
        except OSError:
            pass  # Windows needs extra rights to create symlinks
        for bad in bad_paths:
            with self.assertRaises(tools.ToolError, msg=bad):
                ws.resolve(bad)

    def test_edit_requires_a_unique_match(self):
        ws = tools.Workspace(self.root)
        (self.root / "a.txt").write_text("x\nx\n")
        for old in ("x", "missing", ""):
            with self.assertRaises(tools.ToolError):
                ws.plan_edit("edit_file", {"path": "a.txt", "old_text": old, "new_text": "y"})

    def test_command_timeout(self):
        command = f'"{sys.executable}" -c "import time; time.sleep(5)"'
        self.assertIn("timed out", tools.Workspace(self.root).run_command(command, timeout=1))

    def test_command_input_and_line_endings(self):
        code = "import sys; sys.stdout.buffer.write(('got ' + ' '.join(sys.stdin.read().split()) + '\\r\\nend').encode())"
        result = tools.Workspace(self.root).run_command(f'"{sys.executable}" -c "{code}"', input="17\n-1")
        self.assertEqual(result, "exit code 0\ngot 17 -1\nend")

    def test_slow_command_with_input(self):
        code = "import time; time.sleep(1.5); print(input())"
        result = tools.Workspace(self.root).run_command(f'"{sys.executable}" -c "{code}"', input="hi")
        self.assertEqual(result, "exit code 0\nhi\n")

    def test_windows_line_endings_are_kept(self):
        ws = tools.Workspace(self.root)
        (self.root / "a.txt").write_bytes(b"one\r\ntwo\r\n")
        args = {"path": "a.txt", "old_text": "one\ntwo", "new_text": "one\n2"}
        self.assertEqual(ws.plan_edit("edit_file", args)[2], "one\r\n2\r\n")


class LLMTests(unittest.TestCase):
    def test_tool_call_written_as_text(self):
        msg = {"content": '<think>hm</think><tool_call>{"name": "search", "arguments": {"query": "a"}}</tool_call>'}
        text, calls = normalise(msg, {"search"})
        self.assertEqual((text, calls[0]["name"]), ("", "search"))

    def test_plain_json_answer_is_not_a_tool_call(self):
        text, calls = normalise({"content": '{"name": "bob", "arguments": {}}'}, {"search"})
        self.assertEqual(calls, [])


class ScriptedUI:
    """Answers approval requests from a list; an exception in the list is raised."""

    def __init__(self):
        self.answers, self.events, self.requests, self.streamed = [], [], [], []

    def thinking(self, label="thinking"):
        pass

    def idle(self):
        pass

    def delta(self, kind, text):
        self.streamed.append((kind, text))

    def stream_end(self):
        return False

    def show(self, event):
        self.events.append(event)

    def approve(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class AgentTests(Base):
    def setUp(self):
        super().setUp()
        server = serve(fake_model.Handler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = LLMClient(f"http://127.0.0.1:{server.server_address[1]}/v1", "fake")
        self.ui = ScriptedUI()
        self.session = Session(self.root, client, self.ui)

    def drive(self, answers):
        self.ui.answers = answers
        self.session.send("build hello")

    def test_accept_then_commit(self):
        self.drive([True, True])
        self.assertTrue((self.root / "hello.py").exists())
        self.assertTrue(any("hello from the agent" in e.get("detail", "") for e in self.ui.events))
        self.assertEqual(gitops.changes(self.root), [{"status": "??", "path": "hello.py"}])
        gitops.commit(self.root, "add hello", self.session.touched())
        self.assertEqual(gitops.changes(self.root), [])
        self.assertEqual(gitops.log(self.root)[0]["subject"], "add hello")

    def test_reject_writes_nothing(self):
        self.drive([False, False])
        self.assertFalse((self.root / "hello.py").exists())
        self.assertEqual(self.session.turns, [])

    def test_auto_accept_still_asks_for_commands(self):
        self.session.auto_accept = True
        self.drive([False])
        self.assertTrue((self.root / "hello.py").exists())
        self.assertEqual([r["type"] for r in self.ui.requests], ["command"])

    def test_undo(self):
        self.drive([True, False])
        self.session.undo()
        self.assertFalse((self.root / "hello.py").exists())

    def test_undo_keeps_later_manual_changes(self):
        self.drive([True, False])
        (self.root / "hello.py").write_text("mine\n")
        self.session.undo()
        self.assertEqual((self.root / "hello.py").read_text(), "mine\n")

    def test_ctrl_c_leaves_a_valid_history(self):
        self.drive([True, KeyboardInterrupt()])
        calls = [c["id"] for m in self.session.messages for c in m.get("tool_calls", [])]
        results = [m["tool_call_id"] for m in self.session.messages if m["role"] == "tool"]
        self.assertEqual(calls, results)
        self.assertEqual(self.session.touched(), ["hello.py"])


class EmptyReplyTests(unittest.TestCase):
    def test_retried_with_thinking_off(self):
        sent = []

        def request(path, payload=None, timeout=None):
            sent.append(payload)
            content = "" if len(sent) == 1 else "done"
            return {"choices": [{"message": {"content": content, "reasoning": "hm"}}]}

        client = LLMClient("http://unused", "fake")
        client._request = request
        self.assertEqual(client.chat([], tools.SPECS), ("done", []))
        self.assertEqual([p.get("reasoning_effort") for p in sent], [None, "none"])


class RequestLogTests(unittest.TestCase):
    def test_requests_are_logged_without_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = LLMClient("http://127.0.0.1:9/v1", "fake", log_path=Path(tmp) / "log")
            with self.assertRaises(LLMError):
                client.chat([{"role": "user", "content": "secret prompt"}], [])
            text = (Path(tmp) / "log").read_text()
        self.assertIn('"status": "error"', text)
        self.assertNotIn("secret prompt", text)


class MonitorTests(unittest.TestCase):
    def test_log_parsing(self):
        log = (
            'x ollama[1]: [GIN] 2026/12/03 - 17:56:45 | 200 |    2.21s |  127.0.0.1 | POST     "/v1/chat/completions"\n'
            'x ollama[1]: [GIN] 2026/12/03 - 17:57:00 | 500 |     1m2s |  127.0.0.1 | POST     "/v1/chat/completions"\n'
            'x ollama[1]: [GIN] 2026/12/03 - 17:57:01 | 200 |    28.4µs |  127.0.0.1 | GET      "/api/ps"\n'
            'x ollama[1]: time=1 level=WARN msg="truncating input prompt"\n')
        requests, problems = monitor.parse_log(log)
        self.assertEqual([(r["status"], r["took"]) for r in requests], [(200, "2.21s"), (500, "1m2s")])
        self.assertEqual(problems, ['time=1 level=WARN msg="truncating input prompt"'])


class DisplayTests(unittest.TestCase):
    def test_diff_has_line_numbers(self):
        shown = ui.format_diff(tools.diff_text("a", "one\ntwo\n", "one\n2\n"))
        self.assertIn("2 - two", shown)
        self.assertIn("2 + 2", shown)

    def test_long_commands_are_wrapped_not_cut(self):
        command = "echo " + "a" * 300 + " && rm END"
        shown = ui.box([(command, None)])
        self.assertEqual("".join(line[2:-2].strip() for line in shown.split("\n")[1:-1]).replace(" ", ""),
                         command.replace(" ", ""))


class StreamingTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        server = serve(fake_model.Handler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.client = LLMClient(f"http://127.0.0.1:{server.server_address[1]}/v1", "fake")

    def test_pieces_are_reassembled(self):
        seen = []
        text, calls = self.client.chat([{"role": "user", "content": "x"}], tools.SPECS,
                                       on_delta=lambda kind, part: seen.append(kind))
        self.assertEqual((text, calls[0]["name"], calls[0]["arguments"]), ("", "list_files", "{}"))
        self.assertIn("reasoning", seen)
        self.assertEqual(self.client.history[-1]["prompt_tokens"], 100)

    def test_cut_off_stream_is_an_error(self):
        class Cut(fake_model.Handler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices": [{"delta": {"content": "half"}}]}\n\n')

        server = serve(Cut)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = LLMClient(f"http://127.0.0.1:{server.server_address[1]}/v1", "fake")
        with self.assertRaises(LLMError):
            client.chat([], [], on_delta=lambda *a: None)

    def test_tool_call_text_is_not_shown_live(self):
        screen = ui.TerminalUI()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            screen.delta("content", '{"name": "search",\n "arguments": {}}')
            self.assertFalse(screen.stream_end())
            screen.delta("content", "Hello\nthere")
            self.assertTrue(screen.stream_end())
        self.assertNotIn("search", out.getvalue())
        self.assertIn("there", out.getvalue())


class SmartAgentTests(Base):
    def setUp(self):
        super().setUp()
        self.ui = ScriptedUI()
        self.client = LLMClient("http://127.0.0.1:9/v1", "fake")
        self.session = Session(self.root, self.client, self.ui)

    def script(self, *replies):
        replies = list(replies)
        self.client.chat = lambda *a, **k: replies.pop(0) if replies else ("done", [])

    def command(self, text):
        return "", [{"id": os.urandom(4).hex(), "name": "run_command",
                     "arguments": json.dumps({"command": text})}]

    def test_rejected_call_is_not_asked_again(self):
        self.script(*[self.command("echo hi")] * 6)
        self.ui.answers = [False]
        self.session.send("go")
        self.assertEqual(len(self.ui.requests), 1)
        self.assertIn("repeating", self.ui.events[-1]["text"])

    def test_failed_command_is_not_rerun_unchanged(self):
        self.script(self.command("exit 3"), self.command("exit 3"))
        self.ui.answers = [True]
        self.session.send("go")
        self.assertEqual(len(self.ui.requests), 1)
        self.session.send("again")  # a new request from the user may retry
        self.assertEqual(self.session.rejected, set())

    def test_mentions_and_instructions(self):
        (self.root / "AGENTS.md").write_text("Always use tabs.")
        (self.root / "a.py").write_text("x = 1\n")
        self.script()
        self.session.send("explain @a.py, and @Override and @../secret.txt")
        self.assertIn("Always use tabs.", self.session.messages[0]["content"])
        sent = self.session.messages[1]["content"]
        self.assertIn("x = 1", sent)
        notes = [e["text"] for e in self.ui.events if e["kind"] == "info"]
        self.assertEqual(len(notes), 2)  # attached a.py, refused ../secret.txt

    def test_saved_session_can_be_resumed_and_undone(self):
        with tempfile.TemporaryDirectory() as home:
            store = SessionStore(home, self.root)
            first = Session(self.root, self.client, self.ui, store)
            self.script(("", [{"id": "w", "name": "write_file",
                               "arguments": json.dumps({"path": "n.txt", "content": "new\r\n"})}]))
            self.ui.answers = [True]
            first.send("make a file")
            second = Session(self.root, self.client, self.ui, store)
            self.assertEqual([s["id"] for s in store.list()], [first.id])
            second.load(first.id)
            self.assertEqual((second.prompts, second.touched()), (["make a file"], ["n.txt"]))
            second.undo()
            self.assertFalse((self.root / "n.txt").exists())
            self.assertEqual(store.load(first.id)["turns"], [])


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = {"/api/version": {"version": "9.9"}, "/api/tags": {"models": [{"name": "m"}]},
                "/api/ps": {"models": [{"name": "m", "size": 100, "size_vram": 86}]}}[self.path]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


class TunnelTests(unittest.TestCase):
    def test_health_is_read_through_the_port(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            health = tunnel.probe(port, "m")
            self.assertEqual((health["version"], health["installed"], health["loaded"]),
                             ("9.9", True, "m loaded, 86% on GPU"))
            self.assertFalse(tunnel.probe(port, "other")["installed"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertIsNone(tunnel.probe(port, "m", timeout=1))

    def test_ssh_options_cannot_be_injected(self):
        self.assertTrue(tunnel.valid_target("me@192.168.1.10"))
        for bad in ("", "-oProxyCommand=x", "me@host -v"):
            self.assertFalse(tunnel.valid_target(bad), bad)
        command = tunnel.ssh_command("me@host", 1, 2)
        self.assertEqual((command[0], command[-1]), ("ssh", "me@host"))
        self.assertIn("127.0.0.1:1:127.0.0.1:2", command)


@unittest.skipIf(os.name == "nt", "uses /bin/bash to stand in for Git Bash")
class BashTests(Base):
    def test_commands_run_in_the_given_bash(self):
        with mock.patch.dict(os.environ, {"POC_SHELL": "/bin/bash"}):
            command = "printf '%s\\n' \"a b\" '$HOME' > out.txt\n[[ -f out.txt ]] && cat out.txt"
            result = tools.Workspace(self.root).run_command(command)
        self.assertEqual(result, "exit code 0\na b\n$HOME\n")

    def test_launcher_starts_a_tool(self):
        launcher = Path(__file__).resolve().parent.parent / "poc-tunnel"
        done = subprocess.run(["bash", str(launcher), "--help"], capture_output=True, text=True, cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--status", done.stdout)


class TerminalTests(unittest.TestCase):
    def test_control_characters_are_made_visible(self):
        self.assertEqual(cli.clean("rm -rf x\r\x1b[2Kls\n"), "rm -rf x\\r\\x1b[2Kls\n")


if __name__ == "__main__":
    unittest.main()
