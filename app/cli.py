"""Terminal interface. Runs on the machine that holds your projects.

    poc-agent [folder] --model-url http://127.0.0.1:11434/v1 --model qwen3.5:9b
"""
import argparse
import os
import sys
from pathlib import Path

from . import gitops
from .agent import Session
from .llm import LLMClient, LLMError

try:
    import readline  # noqa: F401  (line editing and history for input())
except ImportError:
    pass  # Windows consoles have line editing built in

if os.name == "nt":
    import msvcrt
else:
    import termios

HELP = """Type what you want built or changed. Commands:
  /status            changed files (* = edited by the agent)
  /diff [file]       show uncommitted changes
  /commit <message>  commit the files the agent edited
  /commit-all <msg>  commit every changed file in this folder
  /log               recent commits
  /undo              revert the agent's edits from its last turn
  /auto on|off       accept edits without asking (commands always ask)
  /init              make this folder a git repository
  /help              this text
  /exit              quit (or Ctrl+D)
Ctrl+C stops the agent while it works."""

COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
STYLES = {"dim": "2", "bold": "1", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}


def clean(text):
    """Make control characters visible, so model or file text cannot rewrite the terminal."""
    return "".join(c if c in "\n\t" or c.isprintable() else repr(c)[1:-1] for c in text)


def paint(text, style):
    text = clean(text)
    return f"\033[{STYLES[style]}m{text}\033[0m" if COLOR else text


def format_diff(diff):
    lines = []
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith(("+++", "---")):
            lines.append(paint(line, "bold"))
        elif line.startswith("+"):
            lines.append(paint(line, "green"))
        elif line.startswith("-"):
            lines.append(paint(line, "red"))
        elif line.startswith("@@"):
            lines.append(paint(line, "cyan"))
        else:
            lines.append(clean(line))
    return "\n".join(lines).rstrip("\n")


class TerminalUI:
    def __init__(self):
        self.session = None

    def thinking(self):
        print(paint("… thinking (Ctrl+C to stop)", "dim"), flush=True)

    def show(self, event):
        kind = event["kind"]
        if kind == "assistant":
            print("\n" + clean(event["text"]) + "\n")
        elif kind == "diff":
            print(format_diff(event["diff"]))
        elif kind == "info":
            print(paint(event["text"], "yellow"))
        elif kind == "error":
            print(paint("Error: " + event["text"], "red"))
        elif kind == "tool":
            mark, style = {"ok": ("✓", "dim"), "rejected": ("✗ rejected", "yellow"),
                           "error": ("! failed", "red")}[event["status"]]
            print(paint(f"{mark} {event['name']}: {event['summary']}", style))
            if event["detail"]:
                lines = event["detail"].rstrip().split("\n")
                if len(lines) > 20:
                    lines = lines[:20] + [f"… {len(lines) - 20} more lines"]
                print(paint("\n".join("    " + line for line in lines), "dim"))

    def approve(self, request):
        if request["type"] == "edit":
            print("\n" + format_diff(request["diff"]))
            question = f"Apply this edit to {clean(request['path'])}? [y]es / [N]o / [a]ll edits: "
        else:
            print("\n" + paint("The agent wants to run:", "bold"))
            print("    " + clean(request["command"]).replace("\n", "\n    "))
            question = "Run it? [y]es / [N]o: "
        answer = ask(question)
        if answer == "a" and request["type"] == "edit":
            self.session.auto_accept = True
            return True
        return answer in ("y", "yes")


def ask(question):
    if sys.stdin.isatty():  # keys typed while waiting must not approve anything
        if os.name == "nt":
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    try:
        return input(question).strip().lower()
    except EOFError:
        print()
        return ""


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
    elif name == "/init":
        if gitops.is_repo(root):
            print("Already a git repository.")
        else:
            gitops.init(root)
            print("Initialized an empty git repository.")
    else:
        print("Unknown command. Type /help.")
    return True


def check_model(client):
    try:
        models = client.list_models()
    except LLMError as e:
        return str(e)
    if client.model not in models:
        return f"Model '{client.model}' is not on the server. Available: {', '.join(models) or 'none'}"
    return None


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-agent", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", default=".", help="project folder (default: current)")
    p.add_argument("--model-url", default=os.environ.get("MODEL_URL", "http://127.0.0.1:11434/v1"))
    p.add_argument("--model", default=os.environ.get("MODEL_NAME", "qwen3.5:9b"))
    p.add_argument("--auto-accept", action="store_true", help="accept edits without asking")
    args = p.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # turns on colour codes in the Windows console

    root = Path(args.folder).expanduser()
    if not root.is_dir():
        p.error(f"not a folder: {args.folder}")
    client = LLMClient(args.model_url, args.model, os.environ.get("MODEL_API_KEY", ""))
    ui = TerminalUI()
    session = ui.session = Session(root, client, ui)
    session.auto_accept = args.auto_accept

    print(paint("poc-agent", "bold") + f"  {clean(str(session.ws.root))}")
    print(paint(f"model {args.model} at {args.model_url}   /help for commands", "dim"))
    problem = check_model(client)
    if problem:
        print(paint("Warning: " + problem, "red"))
    if not gitops.is_repo(session.ws.root):
        print(paint("Not a git repository. Use /init to track changes.", "yellow"))

    while True:
        try:
            line = input("\n> ").strip()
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
                session.send(line)
        except KeyboardInterrupt:
            print()
        except (gitops.GitError, OSError) as e:
            print(paint(f"Error: {e}", "red"))


if __name__ == "__main__":
    main()
