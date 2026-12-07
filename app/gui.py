"""The agent in a browser window: `poc-agent --gui`.

A small web server on this computer only (127.0.0.1), using nothing outside the standard library. The page
shows the conversation as it happens and asks for the same approvals the terminal does. It drives the very
same Session, so permissions, plan mode, memory, skills, the queue and the /commands all behave the same.

Safety: the address carries a random token that every request must present, the Host header is checked
(a web page elsewhere cannot reach the server by rebinding a name to 127.0.0.1), and nothing is allowed
from other sites. Whoever has the address can run what the agent can run, so do not share it.
"""
import ctypes
import hmac
import io
import json
import re
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import cli, gitops, ui as terminal
from .complete import COMMANDS

PAGE = Path(__file__).with_name("gui.html")
KEEP_EVENTS = 4000
MAX_BODY = 1_000_000
# commands that only print, so they may run while the agent works
SAFE_WHILE_BUSY = {"/queue", "/jobs", "/usage", "/memory", "/skills", "/status", "/diff", "/log", "/help"}
RESET_PAGE = {"/new", "/resume", "/clear"}
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def plain(text):
    return ESCAPES.sub("", text)


class Router(io.TextIOBase):
    """Standard output, except that a thread that asked for it has what it prints collected."""

    def __init__(self, real):
        self.real = real
        self.local = threading.local()

    def write(self, text):
        buffer = getattr(self.local, "buffer", None)
        if buffer is None:
            return self.real.write(text)
        buffer.append(text)
        return len(text)

    def flush(self):
        if getattr(self.local, "buffer", None) is None:
            self.real.flush()

    def isatty(self):
        return False

    def capture(self, work):
        """Run work() and return (its result, everything it printed)."""
        self.local.buffer = []
        try:
            result = work()
        finally:
            text, self.local.buffer = "".join(self.local.buffer), None
        return result, text


class Hub:
    """The conversation as a numbered list of events that pages read, and the one question being asked."""

    def __init__(self):
        self.cond = threading.Condition()
        self.events, self.last = [], 0
        self.pending = None   # the question waiting for an answer
        self.answers = {}
        self.stopping = False

    def publish(self, event):
        with self.cond:
            self.last += 1
            self.events.append({**event, "id": self.last})
            del self.events[:-KEEP_EVENTS]
            self.cond.notify_all()
            return self.last

    def since(self, after, wait=15.0):
        """Events after number `after`; waits a while for one if there are none."""
        with self.cond:
            if self.last <= after:
                self.cond.wait(wait)
            return [e for e in self.events if e["id"] > after]

    def ask(self, kind, data):
        """Show a question and wait for the answer. Raises KeyboardInterrupt if the user stops the task."""
        with self.cond:  # one step: the question exists as soon as a page can see it
            question = self.publish({"type": "ask", "kind": kind, **data})
            self.pending = {**data, "qid": question, "kind": kind}
            while question not in self.answers and not self.stopping:
                self.cond.wait(1.0)
            self.pending = None
            answer = self.answers.pop(question, None)
            stopping = self.stopping
            self.publish({"type": "answered", "qid": question})
        if stopping and answer is None:
            raise KeyboardInterrupt
        return answer

    def answer(self, qid, value):
        with self.cond:
            if not self.pending or self.pending["qid"] != qid:
                return False
            self.answers[qid] = value
            self.cond.notify_all()
            return True

    def stop(self):
        with self.cond:
            self.stopping = True
            self.cond.notify_all()


class WebUI:
    """What a Session needs from its user interface, answered by a page instead of a terminal."""

    def __init__(self, hub=None):
        self.hub = hub or Hub()
        self.session = None
        self.streamed = False

    def thinking(self, label="thinking"):
        self.hub.publish({"type": "status", "label": label})

    def idle(self):
        self.hub.publish({"type": "status", "label": None})

    def delta(self, kind, text):
        if kind == "reasoning" and self.session and self.session.think == "hidden":
            self.hub.publish({"type": "status", "label": "thinking"})
            return
        self.streamed = self.streamed or kind != "reasoning"
        self.hub.publish({"type": "delta", "kind": kind, "text": text})

    def stream_end(self):
        shown, self.streamed = self.streamed, False
        self.hub.publish({"type": "stream_end"})
        return shown

    def show(self, event):
        self.hub.publish({"type": "event", **event})

    def review_plan(self, steps):
        """True to start, False to cancel, or a text saying what to change."""
        answer = self.hub.ask("plan", {"steps": steps})
        if answer is True or answer is False:
            return answer
        return str(answer).strip() or False

    def approve(self, request):
        kind = request["type"]
        web = "Asking because a web page was read in this conversation." if request.get("web") else ""
        data = {"request": kind}
        if kind == "edit":
            data.update(title="Proposed change", path=request["path"], diff=request["diff"])
            if request.get("settings"):
                web = web or "This file changes how the agent behaves in this project."
            question, once = "Apply this change?", "Yes, apply it once"
        elif kind == "fetch":
            data.update(title="The page redirects to another site" if request.get("redirect")
                        else "The agent wants to fetch a web page", url=request["url"],
                        notes=["Everything in the address is sent to that site."])
            question, once = "Fetch it?", "Yes, fetch it once"
        else:
            background = bool(request.get("background"))
            if request.get("unreviewed"):
                web = "Asking because edits are being applied without your review."
            data.update(title="The agent wants to start a command in the background" if background
                        else "The agent wants to run a command", command=request["command"],
                        input=request.get("input", ""),
                        disclosure=[plain(line) for line in terminal.disclosure(
                            request.get("folder", ""), bool(request.get("grants")), background)])
            question, once = "Run it?", "Yes, run it once"
        notes = [n for n in (request.get("note"), web) if n]
        data["notes"] = data.get("notes", []) + notes
        data["question"] = question
        data["options"] = [["y", once], *[list(g) for g in request.get("grants", [])], ["n", "No"]]
        answer = self.hub.ask("approve", data)
        return True if answer == "y" else False if answer in ("n", None) else answer


class App:
    """The session, the page's view of it, and the one task that may run at a time."""

    def __init__(self, session, client, link=None):
        self.session, self.client, self.link = session, client, link
        self.ui = session.ui
        self.hub = self.ui.hub
        self.original = (sys.stdout, cli.ask, cli.choose)
        self.out = sys.stdout if isinstance(sys.stdout, Router) else Router(sys.stdout)
        sys.stdout = self.out  # what commands print is collected and shown in the page
        cli.ask, cli.choose = self.ask_text, self.ask_choice  # commands that ask a question use the page
        self.lock = threading.Lock()
        self.thread = None
        self.connected = (0, "")

    def close(self):
        sys.stdout, cli.ask, cli.choose = self.original
        self.session.jobs.stop_all()

    @property
    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    # questions asked by commands such as /commit and /skills new
    def ask_text(self, question, lower=True):
        answer = self.hub.ask("text", {"question": plain(question).strip()})
        answer = (answer or "").strip() if isinstance(answer, str) else ""
        return answer.lower() if lower else answer

    def ask_choice(self, question, options):
        answer = self.hub.ask("choose", {"question": plain(question), "options": [list(o) for o in options]})
        return answer if answer in [o[0] for o in options] else options[-1][0]

    def say(self, text, kind="output"):
        if text.strip():
            self.hub.publish({"type": kind, "text": plain(text).rstrip()})

    def submit(self, text):
        """Returns "started", "queued", "ran" or a reason it was refused."""
        text = text.strip()
        if not text:
            return "empty"
        name = text.split()[0]
        with self.lock:
            if self.busy:
                if not text.startswith("/"):
                    count = self.session.queue.add(text)
                    self.hub.publish({"type": "queued", "text": text, "count": count})
                    return "queued"
                if name not in SAFE_WHILE_BUSY:
                    return "The agent is working. Press Stop first, or use /queue to add this for later."
                self.say(self.out.capture(lambda: self.command(text))[1])
                return "ran"
            self.start(text)
            return "started"

    def start(self, text, queued=False):
        self.hub.stopping = False
        self.hub.publish({"type": "user", "text": text, "queued": queued})
        self.thread = threading.Thread(target=self.run, args=(text,), daemon=True)
        self.thread.start()

    def command(self, line):
        """A /command. Returns False for /exit, which has no meaning in a page."""
        name = line.split()[0]
        if name in ("/exit", "/quit"):
            print("Close this tab to leave. The server stops with Ctrl+C in the terminal.")
            return True
        return cli.command(self.session, line)

    def run(self, line):
        session, text = self.session, ""
        try:
            _, text = self.out.capture(lambda: self._task(session, line))
        except KeyboardInterrupt:
            text = "Stopped."
        except Exception as e:  # the page must go on
            text = f"Error: {e!r}"
        finally:
            self.say(text)
            if line.startswith("/") and line.split()[0] in RESET_PAGE:
                self.reset_page(line.split()[0])
            self.hub.publish({"type": "idle"})
            self.next_queued()

    def _task(self, session, line):
        client = self.client
        try:
            if self.link and not self.link.alive() and not line.startswith("/"):
                print("The tunnel dropped.")
                cli.connect(self.link)
            first, began = len(client.history), time.monotonic()
            if line.startswith("/"):
                self.command(line)
                if line.startswith("/plan "):
                    cli.turn_summary(session, first, time.monotonic() - began)
            else:
                (session.plan if session.plan_mode else session.send)(line)
                cli.turn_summary(session, first, time.monotonic() - began)
                cli.pause_queue(session)
        except KeyboardInterrupt:
            cli.pause_queue(session, stopped=True)
        except (gitops.GitError, OSError) as e:
            print(f"Error: {e}")

    def next_queued(self):
        queue = self.session.queue
        with self.lock:
            if len(queue) and not queue.held and not self.busy_other():
                self.start(queue.next(), queued=True)

    def busy_other(self):
        """True if another task thread is running (this one is about to end)."""
        return self.thread is not None and self.thread is not threading.current_thread() and self.thread.is_alive()

    def reset_page(self, name):
        self.hub.publish({"type": "clear"})
        if name == "/resume":
            for message in self.session.messages[1:]:
                if message["role"] in ("user", "assistant") and message.get("content"):
                    kind = "user" if message["role"] == "user" else "event"
                    self.hub.publish({"type": "user", "text": message["content"]} if kind == "user"
                                     else {"type": "event", "kind": "assistant", "text": message["content"]})

    def stop(self):
        """Stop the running task, as Ctrl+C does in the terminal."""
        thread = self.thread
        if not (thread and thread.is_alive()):
            return False
        self.hub.stop()
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(KeyboardInterrupt))
        return True

    def model_problem(self):
        """Whether the model server answers, checked at most every 15 seconds."""
        when, problem = self.connected
        if time.monotonic() - when > 15:
            try:
                problem = cli.check_model(self.client) or ""
            except Exception as e:
                problem = str(e)
            self.connected = (time.monotonic(), problem)
        return problem

    def state(self):
        s, root = self.session, self.session.ws.root
        try:
            branch = (gitops.current_branch(root) or "(detached)") if gitops.is_repo(root) else ""
        except (gitops.GitError, OSError):
            branch = ""
        problem = self.model_problem()
        return {
            "folder": str(root), "branch": branch, "model": self.client.model, "problem": problem,
            "busy": self.busy, "mode": s.mode, "think": s.think, "memory": round(s.memory() * 100),
            "queue": list(s.queue.items), "held": s.queue.held,
            "jobs": [{"number": j.number, "status": j.status(), "running": j.running, "command": j.command}
                     for j in s.jobs.jobs],
            "notes": [{"text": n["text"], "source": n.get("source", "agent")} for n in (s.notes.notes() if s.notes else [])],
            "skills": [{"name": n, "source": src, "about": about} for n, (src, _, about) in s.skills.find().items()],
            "touched": s.touched(),
            "pending": self.hub.pending,
            "commands": [{"name": c[0], "args": c[1], "about": c[2]} for c in COMMANDS],
            "last": self.hub.last,
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "poc-agent"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def send_body(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'")
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, code=403, why="Forbidden"):
        self.send_body(code, json.dumps({"error": why}))

    def allowed(self, query):
        if self.headers.get("Host", "") not in self.server.hosts:
            return False
        given = self.headers.get("X-Token") or (query.get("t") or [""])[0]
        return hmac.compare_digest(given.encode(), self.server.token.encode())

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if not self.allowed(query):
            return self.refuse()
        if url.path == "/":
            page = PAGE.read_text(encoding="utf-8").replace("__TOKEN__", self.server.token)
            return self.send_body(200, page, "text/html")
        if url.path == "/api/state":
            return self.send_body(200, json.dumps(self.app.state()))
        if url.path == "/events":
            after = (query.get("after") or ["0"])[0] or "0"
            after = self.headers.get("Last-Event-ID") or after  # sent by the browser when it reconnects
            return self.stream(int(after) if after.isdigit() else 0)
        self.refuse(404, "Not found")

    def stream(self, after):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                events = self.app.hub.since(after)
                if not events:
                    self.wfile.write(b": keep-alive\n\n")
                for event in events:
                    after = event["id"]
                    self.wfile.write(f"id: {after}\ndata: {json.dumps(event)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (OSError, ValueError):
            return

    def do_POST(self):
        url = urlparse(self.path)
        if not self.allowed({}) or not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.refuse()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= MAX_BODY:
                return self.refuse(413, "Too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.refuse(400, "Bad request")
        app = self.app
        if url.path == "/api/send":
            result = app.submit(str(body.get("text", "")))
            return self.send_body(200, json.dumps({"result": result}))
        if url.path == "/api/answer":
            ok = app.hub.answer(body.get("qid"), body.get("answer"))
            return self.send_body(200, json.dumps({"ok": ok}))
        if url.path == "/api/stop":
            return self.send_body(200, json.dumps({"ok": app.stop()}))
        if url.path == "/api/mode" and body.get("mode") in ("ask", "auto", "plan"):
            app.session.mode = body["mode"]
            return self.send_body(200, json.dumps({"ok": True}))
        if url.path == "/api/think" and body.get("think") in ("on", "hidden", "off"):
            app.session.think = body["think"]
            return self.send_body(200, json.dumps({"ok": True}))
        self.refuse(404, "Not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app, token):
        self.app, self.token = app, token
        super().__init__(address, Handler)
        port = self.server_address[1]
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}


def make_server(session, client, link=None, port=8765, token=None):
    """The server, ready to serve_forever(), and its app. The session must have been built with a WebUI."""
    if not isinstance(session.ui, WebUI):
        raise TypeError("the session must be built with a WebUI")
    app = App(session, client, link)
    token = token or secrets.token_urlsafe(24)
    try:
        server = Server(("127.0.0.1", port), app, token)
    except OSError:  # the port is taken
        server = Server(("127.0.0.1", 0), app, token)
    return server, app


def serve(args, root, client, link):
    """`poc-agent --gui`: run until Ctrl+C."""
    real = sys.stdout
    terminal.COLOR = False
    session = cli.build_session(args, root, client, WebUI())
    server, app = make_server(session, client, link, args.gui_port)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/?t={server.token}"
        real.write(f"\npoc-agent is running in your browser:\n  {url}\n"
                   "Keep this address private: it lets whoever has it run what the agent can run.\n"
                   "Press Ctrl+C here to stop.\n")
        real.flush()
        if args.resume:
            _, text = app.out.capture(lambda: cli.resume(session))
            app.say(text)
            app.reset_page("/resume")
        if not args.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        server.server_close()
        app.close()
