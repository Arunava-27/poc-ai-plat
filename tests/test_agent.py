import tempfile
import threading
import os
import sys
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from app import cli, gitops, tools
from app.agent import Session
from app.llm import LLMClient, normalise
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
        self.answers, self.events, self.requests = [], [], []

    def thinking(self):
        pass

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


class TerminalTests(unittest.TestCase):
    def test_control_characters_are_made_visible(self):
        self.assertEqual(cli.clean("rm -rf x\r\x1b[2Kls\n"), "rm -rf x\\r\\x1b[2Kls\n")


if __name__ == "__main__":
    unittest.main()
