"""Terminal interface. Runs on the machine that holds your projects.

    poc-agent [folder] --model-url http://127.0.0.1:11434/v1 --model qwen3.5:9b
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import gitops
from .agent import Session
from .llm import LLMClient, LLMError
from .store import SessionStore
from .tools import bash_override
from .ui import SYM, TerminalUI, ask, clean, format_diff, paint, read_prompt

HELP = """Type what you want built or changed.

  /status            changed files (* = edited by the agent)
  /diff [file]       show uncommitted changes
  /commit <message>  commit the files the agent edited
  /commit-all <msg>  commit every changed file in this folder
  /log               recent commits
  /undo              revert the agent's edits from its last turn
  /auto on|off       accept edits without asking (commands always ask)
  /init              make this folder a git repository
  /think on|hidden|off   show the model's thinking, hide it, or turn it off (faster)
  /new               start a fresh conversation
  /sessions          saved conversations for this folder
  /resume [n]        continue a saved conversation (default: the latest)
  /doctor            check the model server, git and settings
  /requests [n]      recent model requests: time, duration, tokens, errors
  /help              this text
  /exit              quit (or Ctrl+D; on Windows Ctrl+Z then Enter)

Mention a file as @path to attach it. Instructions in AGENTS.md are always followed.
Ctrl+C stops the agent while it works."""

LOG_PATH = Path.home() / ".poc-agent" / "requests.log"
SESSIONS_PATH = Path.home() / ".poc-agent" / "sessions"


def require_repo(root):
    if not gitops.is_repo(root):
        raise gitops.GitError("This folder is not a git repository. Use /init to create one.")


def do_commit(session, message, everything):
    root = session.ws.root
    require_repo(root)
    changed = [c["path"] for c in gitops.changes(root)]
    paths = changed if everything else [p for p in changed if p in session.touched()]
    if not paths:
        print("No agent edits to commit. Use /commit-all <message> for other changes."
              if changed else "Working tree is clean.")
        return
    if not message:
        print("Give a message, for example: /commit add login page")
        return
    for path in paths:
        print("    " + clean(path))
    if ask(f"Commit these {len(paths)} file(s)? [y/N]: ") in ("y", "yes"):
        gitops.commit(root, message, paths)
        print(paint("Committed: " + message, "green"))


def command(session, line):
    """Handle a /command. Returns False when the user wants to quit."""
    name, _, rest = line.partition(" ")
    rest = rest.strip()
    root = session.ws.root
    if name in ("/exit", "/quit"):
        return False
    if name == "/help":
        print(HELP)
    elif name == "/status":
        require_repo(root)
        touched = set(session.touched())
        found = gitops.changes(root)
        for c in found:
            print(f"  {c['status']:>2} {'*' if c['path'] in touched else ' '} {clean(c['path'])}")
        if not found:
            print("Working tree is clean.")
    elif name == "/diff":
        require_repo(root)
        found = [c for c in gitops.changes(root) if not rest or c["path"] == rest]
        for c in found:
            print(format_diff(gitops.diff(root, c["path"], c["status"])))
        if not found:
            print("No changes.")
    elif name in ("/commit", "/commit-all"):
        do_commit(session, rest, name == "/commit-all")
    elif name == "/log":
        require_repo(root)
        entries = gitops.log(root)
        for c in entries:
            print(f"  {c['hash']} {clean(c['subject'])} ({c['when']})")
        if not entries:
            print("No commits yet.")
    elif name == "/undo":
        session.undo()
    elif name == "/auto" and rest in ("on", "off"):
        session.auto_accept = rest == "on"
        print("Auto-accept edits is " + rest)
    elif name == "/think" and rest in ("on", "hidden", "off"):
        session.think = rest
        print("Thinking is " + rest)
    elif name == "/new":
        session.reset()
        print("Started a new conversation.")
    elif name == "/sessions":
        list_sessions(session)
    elif name == "/resume":
        resume(session, int(rest) if rest.isdigit() else None)
    elif name == "/doctor":
        doctor(session)
    elif name == "/requests":
        show_requests(int(rest) if rest.isdigit() else 10)
    elif name == "/init":
        if gitops.is_repo(root):
            print("Already a git repository.")
        else:
            gitops.init(root)
            print("Initialized an empty git repository.")
    else:
        print("Unknown command. Type /help.")
    return True


def earlier_sessions(session):
    return [s for s in session.store.list() if s["id"] != session.id]


def list_sessions(session):
    found = earlier_sessions(session)
    if not found:
        print("No earlier sessions for this folder.")
    for number, s in enumerate(found, 1):
        title = s["prompts"][0].replace("\n", " ") if s["prompts"] else ""
        print(f"  {number:>2}  {s['when']}  {len(s['prompts']):>2} prompt(s)  {clean(title[:60])}")


def resume(session, number=None):
    found = earlier_sessions(session)
    number = 1 if number is None else number
    if not 1 <= number <= len(found):
        print("No such session. See /sessions.")
        return
    session.load(found[number - 1]["id"])
    print(paint(f"Resumed the session from {found[number - 1]['when']}.", "green"))
    for prompt in session.prompts[-3:]:
        print(paint(f"  {SYM['prompt']} " + prompt.replace("\n", " ")[:100], "dim"))
    answers = [m["content"] for m in session.messages if m["role"] == "assistant" and m.get("content")]
    if answers:
        print(paint("  last reply: " + answers[-1].replace("\n", " ")[:300], "dim"))


def check_model(client):
    try:
        models = client.list_models()
    except LLMError as e:
        return str(e)
    if client.model not in models:
        return f"Model '{client.model}' is not on the server. Available: {', '.join(models) or 'none'}"
    return None


def doctor(session):
    client = session.client

    def report(good, text):
        print(paint(f"  {SYM['ok'] if good else SYM['no']} {text}", "green" if good else "red"))

    began = time.monotonic()
    problem = check_model(client)
    if problem:
        report(False, problem)
        print("    Check that poc-tunnel is running in another window and shows 'connected'.")
    else:
        report(True, f"model server answers in {time.monotonic() - began:.2f}s and has {client.model}")
        print(paint("    sending a test request (the first one can take a minute)...", "dim"))
        began = time.monotonic()
        try:
            client.chat([{"role": "user", "content": "Reply with the single word: ready"}], [])
            report(True, f"model replied in {time.monotonic() - began:.1f}s")
        except LLMError as e:
            report(False, str(e))
    shell = bash_override() or ("cmd.exe" if os.name == "nt" else "/bin/sh")
    print(paint(f"    commands run in {shell}", "dim"))
    try:
        repo = gitops.is_repo(session.ws.root)
        report(repo, "folder is a git repository" if repo else "folder is not a git repository (/init)")
    except OSError:
        report(False, "git is not installed or not on PATH")
    print(paint(f"    request log: {LOG_PATH}", "dim"))


def show_requests(count):
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()[-count:]
    except OSError:
        lines = []
    if not lines:
        print("No requests logged yet.")
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        detail = r.get("error") or (f"{r.get('prompt_tokens', 0)} in, {r.get('reply_tokens', 0)} out  "
                                    + ", ".join(r.get("tools", [])))
        color = {"ok": "green", "error": "red"}.get(r["status"], "yellow")
        print(f"  {clean(r['time'])}  " + paint(f"{r['status']:<7}", color)
              + f" {r['seconds']:>6}s  {clean(detail[:200])}")


def turn_summary(client, first, seconds, context):
    """One line after each turn: how long it took and how full the model's context is."""
    records = client.history[first:]
    if not records:
        return
    used = max(r.get("prompt_tokens", 0) for r in records)
    text = f"{seconds:.0f}s, {len(records)} model request(s)"
    written = sum(r.get("reply_tokens", 0) for r in records)
    if written:
        text += f", {written} tokens written"
    if used:
        text += f", context {used / context:.0%} full"
    print("\n" + paint(text, "dim"))
    if used > 0.85 * context:
        print(paint("The context is nearly full. Use /new before the next task.", "yellow"))


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-agent", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", default=".", help="project folder (default: current)")
    p.add_argument("--model-url", default=os.environ.get("MODEL_URL", "http://127.0.0.1:11434/v1"))
    p.add_argument("--model", default=os.environ.get("MODEL_NAME", "qwen3.5:9b"))
    p.add_argument("--auto-accept", action="store_true", help="accept edits without asking")
    p.add_argument("-c", "--continue", dest="resume", action="store_true",
                   help="continue the latest session for this folder")
    p.add_argument("--think", choices=("on", "hidden", "off"), default="on",
                   help="show the model's thinking (default), hide it, or turn it off")
    p.add_argument("--context", type=int, default=16384, help="context window set on the model server")
    args = p.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # turns on colour codes in the Windows console

    root = Path(args.folder).expanduser()
    if not root.is_dir():
        p.error(f"not a folder: {args.folder}")
    client = LLMClient(args.model_url, args.model, os.environ.get("MODEL_API_KEY", ""), log_path=LOG_PATH)
    ui = TerminalUI()
    session = ui.session = Session(root, client, ui, SessionStore(SESSIONS_PATH, root.resolve()))
    session.auto_accept = args.auto_accept
    session.think = args.think

    ui.banner(str(session.ws.root), args.model, args.model_url)
    problem = check_model(client)
    if problem:
        print(paint("Warning: " + problem, "red"))
        print(paint("Is poc-tunnel running in another window? It shows the connection status.", "yellow"))
    if not gitops.is_repo(session.ws.root):
        print(paint("Not a git repository. Use /init to track changes.", "yellow"))

    if session.instructions():
        print(paint("Following the instructions in AGENTS.md.", "dim"))
    try:
        if args.resume:
            resume(session)
        elif earlier_sessions(session):
            print(paint("There is an earlier session for this folder: /resume to continue it.", "dim"))
    except OSError as e:
        print(paint(f"Error: {e}", "red"))

    while True:
        try:
            line = read_prompt()
        except EOFError:
            print()
            return
        except KeyboardInterrupt:
            print("\n(type /exit to quit)")
            continue
        if not line:
            continue
        try:
            if line.startswith("/"):
                if not command(session, line):
                    return
            else:
                first, began = len(client.history), time.monotonic()
                session.send(line)
                turn_summary(client, first, time.monotonic() - began, args.context)
        except KeyboardInterrupt:
            print()
        except (gitops.GitError, OSError) as e:
            print(paint(f"Error: {e}", "red"))


if __name__ == "__main__":
    main()
