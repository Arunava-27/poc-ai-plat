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
from .settings import ProjectSettings, read_json, write_json
from .store import SessionStore
from .tools import bash_override, clip
from .ui import SYM, TerminalUI, ask, clean, format_diff, paint, read_prompt

HELP = """Type what you want built or changed.

  /plan <request>    agree on numbered steps first, then do them one by one
  /plan on|off       plan every request
  /check <command>   run this after the agent's edits; failures go back to the agent
  /check [now|off]   show, run or remove the check command
  /allowed [clear]   commands that run here without asking (/allowed remove <n>)
  /model [n|name]    list the models on the server, or switch
  /compact           summarise the conversation to free up context

  /status            changed files (* = edited by the agent)
  /diff [file]       show uncommitted changes
  /commit [message]  commit the files the agent edited (no message: the model drafts one)
  /commit-all [msg]  commit every changed file in this folder
  /branch [name]     list branches, or switch to one (created if new)
  /merge <branch>    merge a branch into the current one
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
PROJECTS_PATH = Path.home() / ".poc-agent" / "projects"
CONFIG_PATH = Path.home() / ".poc-agent" / "config.json"
DEFAULT_MODEL = "qwen3.5:9b"


def require_repo(root):
    if not gitops.is_repo(root):
        raise gitops.GitError("This folder is not a git repository. Use /init to create one.")


def draft_message(session, found):
    """Ask the model for a commit message describing these changes."""
    diffs = "".join(gitops.diff(session.ws.root, c["path"], c["status"]) for c in found)
    session.ui.thinking("writing a commit message")
    try:
        text, _ = session.client.chat([
            {"role": "system", "content": "Write a git commit message for this diff: one line, under 70 "
                                          "characters, imperative mood. Reply with the message only."},
            {"role": "user", "content": clip(diffs, 6000)}], [], think=False)
    except LLMError as e:
        print(paint(f"Could not draft a message: {e}", "red"))
        return ""
    finally:
        session.ui.idle()
    lines = [line.strip().strip("`\"'") for line in text.splitlines() if line.strip().strip("`")]
    return lines[0][:100] if lines else ""


def do_commit(session, message, everything):
    root = session.ws.root
    require_repo(root)
    changed = gitops.changes(root)
    found = changed if everything else [c for c in changed if c["path"] in session.touched()]
    paths = [c["path"] for c in found]
    if not paths:
        print("No agent edits to commit. Use /commit-all for other changes."
              if changed else "Working tree is clean.")
        return
    for path in paths:
        print("    " + clean(path))
    if message:
        if ask(f"Commit these {len(paths)} file(s)? [y/N]: ") not in ("y", "yes"):
            return
    else:
        message = draft_message(session, found)
        if not message:
            print("Give a message, for example: /commit add login page")
            return
        print("  message: " + paint(message, "bold"))
        answer = ask(f"Commit these {len(paths)} file(s)? [y] yes  [N] no, or type a better message: ",
                     lower=False)
        if answer.lower() in ("", "n", "no"):
            return
        if answer.lower() not in ("y", "yes"):
            message = answer
    gitops.commit(root, message, paths)
    print(paint("Committed: " + message, "green"))


def branch_command(session, name):
    root = session.ws.root
    require_repo(root)
    if not name:
        current = gitops.current_branch(root)
        for branch in gitops.branches(root) or [current]:
            print(f"  {'*' if branch == current else ' '} {clean(branch)}")
        return
    created = gitops.switch(root, name)
    print(paint(f"{'Created and switched' if created else 'Switched'} to branch {name}.", "green"))


def merge_command(session, name):
    root = session.ws.root
    require_repo(root)
    if not name:
        print("Say which branch to merge, for example: /merge my-feature")
        return
    current = gitops.current_branch(root)
    if ask(f"Merge {clean(name)} into {clean(current)}? [y/N]: ") in ("y", "yes"):
        gitops.merge(root, name)
        print(paint(f"Merged {name} into {current}.", "green"))


def check_command(session, rest):
    settings = session.settings
    if rest == "off":
        settings.check = ""
        settings.save()
        print("No check command for this project.")
    elif rest in ("", "now"):
        if not settings.check:
            print("No check command. Set one, for example: /check python -m unittest")
        elif rest == "now":
            try:
                session.run_check(requested=True)
            finally:
                session.ui.idle()
        else:
            print("Check command: " + clean(settings.check))
    else:
        settings.check = rest
        settings.save()
        print("After the agent edits files, this runs without asking: " + clean(rest))


def allowed_command(session, rest):
    settings = session.settings
    action, _, number = rest.partition(" ")
    if action == "clear":
        settings.allowed = []
        settings.save()
    elif action == "remove" and number.isdigit() and 1 <= int(number) <= len(settings.allowed):
        del settings.allowed[int(number) - 1]
        settings.save()
    elif rest:
        print("Use /allowed, /allowed remove <n> or /allowed clear.")
        return
    if not settings.allowed:
        print("No command runs without asking in this project.")
    for number, (command_text, typed) in enumerate(settings.allowed, 1):
        extra = f"   (typed: {typed!r})" if typed else ""
        print(f"  {number:>2}  {clean(command_text)}{clean(extra)}")


def model_command(session, choice):
    client = session.client
    try:
        models = client.describe_models()
    except LLMError as e:
        print(paint(str(e), "red"))
        return
    if not choice:
        for number, m in enumerate(models, 1):
            size = f"{m['size'] / 1e9:5.1f} GB" if m["size"] else ""
            note = paint("  cannot use tools", "red") if m["tools"] is False else ""
            print(f"  {number:>2} {'*' if m['name'] == client.model else ' '} {clean(m['name']):<28} {size}{note}")
        print(paint("  /model <number or name> to switch. New models: ollama pull on the model machine.", "dim"))
        return
    names = [m["name"] for m in models]
    if choice.isdigit() and 1 <= int(choice) <= len(names):
        choice = names[int(choice) - 1]
    if choice not in names:
        print("That model is not on the server. See /model.")
        return
    if models[names.index(choice)]["tools"] is False:
        print(paint(f"{choice} cannot use tools, so the agent could not work with it.", "red"))
        return
    client.model = choice
    try:
        write_json(CONFIG_PATH, {**read_json(CONFIG_PATH), "model": choice})
    except OSError:
        pass  # the switch still holds for this run
    print(paint(f"Now using {choice}. The first reply is slower while it loads.", "green"))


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
        print(paint(f"  on branch {gitops.current_branch(root) or '(detached)'}", "dim"))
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
    elif name == "/branch":
        branch_command(session, rest)
    elif name == "/merge":
        merge_command(session, rest)
    elif name == "/plan" and rest in ("on", "off"):
        session.plan_mode = rest == "on"
        print("Planning every request is " + rest)
    elif name == "/plan":
        if rest:
            session.plan(rest)
        else:
            print("Say what to plan, for example: /plan add input validation")
    elif name == "/check":
        check_command(session, rest)
    elif name == "/allowed":
        allowed_command(session, rest)
    elif name == "/model":
        model_command(session, rest)
    elif name == "/compact":
        session.compact()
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
    p.add_argument("--model", help=f"default: the one chosen with /model, else {DEFAULT_MODEL}")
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
    model = (args.model or os.environ.get("MODEL_NAME") or read_json(CONFIG_PATH).get("model")
             or DEFAULT_MODEL)
    client = LLMClient(args.model_url, model, os.environ.get("MODEL_API_KEY", ""), log_path=LOG_PATH)
    ui = TerminalUI()
    session = ui.session = Session(root, client, ui, SessionStore(SESSIONS_PATH, root.resolve()),
                                   ProjectSettings(PROJECTS_PATH, root.resolve()))
    session.budget = int(args.context * 2.2)  # characters of history that fit beside a reply
    session.auto_accept = args.auto_accept
    session.think = args.think

    ui.banner(str(session.ws.root), model, args.model_url)
    problem = check_model(client)
    if problem:
        print(paint("Warning: " + problem, "red"))
        print(paint("Is poc-tunnel running in another window? It shows the connection status.", "yellow"))
    if not gitops.is_repo(session.ws.root):
        print(paint("Not a git repository. Use /init to track changes.", "yellow"))

    if session.instructions():
        print(paint("Following the instructions in AGENTS.md.", "dim"))
    if session.settings.check:
        print(paint("Check command: " + session.settings.check, "dim"))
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
                first, began = len(client.history), time.monotonic()
                if not command(session, line):
                    return
                if line.startswith("/plan "):
                    turn_summary(client, first, time.monotonic() - began, args.context)
            else:
                first, began = len(client.history), time.monotonic()
                (session.plan if session.plan_mode else session.send)(line)
                turn_summary(client, first, time.monotonic() - began, args.context)
        except KeyboardInterrupt:
            print()
        except (gitops.GitError, OSError) as e:
            print(paint(f"Error: {e}", "red"))


if __name__ == "__main__":
    main()
