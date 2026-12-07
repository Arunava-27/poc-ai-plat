"""Terminal interface. Runs on the machine that holds your projects.

    poc-agent [folder] --model-url http://127.0.0.1:11434/v1 --model qwen3.5:4b
"""
import argparse
import contextlib
import json
import os
import sys
import textwrap
import time
import urllib.parse
from pathlib import Path

from . import editor, gitops, lifecycle, memory, project, tasklog, tools, tunnel, typeahead
from .agent import AUTOCOMPACT, MODES, Session
from .complete import COMMANDS, Completer
from . import providers
from .llm import LLMError
from .monitor import gpu_share
from .settings import ProjectSettings, read_json, write_json
from .store import SessionStore, project_key
from .tools import bash_override, clip
from .ui import SYM, TerminalUI, ask, choose, key_by_key, clean, format_diff, paint, queue_panel, read_prompt, style, width
from .usage import bar, count, describe, read_log, since, totals

KEYS = """
In the input box:
  /                 shows the commands, @ shows files and folders
  up / down         choose in a list, otherwise move a line or recall earlier input
  Tab / Enter       take the choice (Tab keeps editing, Enter also runs simple commands)
  Esc               close a list
  Shift+Tab         switch mode: ask before edits, auto-accept edits, plan first
  Ctrl+T            switch thinking: on, hidden, off
  Alt+Enter, Ctrl+J new line (or end a line with \\)
  Ctrl+C            clear the input; stops the agent while it works
  Ctrl+D            quit

Mention a file or folder as @path to attach it. Instructions in AGENTS.md are always followed."""

GROUPS = {"/plan": "Working", "/status": "Git", "/think": "Conversation and settings"}


def help_text():
    lines = ["Type what you want built or changed."]
    for name, args, about, _ in COMMANDS:
        if name in GROUPS:
            lines += ["", paint(GROUPS[name], "bold")]
        usage = f"{name} {args}".strip()
        lines.append("  " + paint(name, "accent") + paint(usage[len(name):].ljust(28 - len(name)), "dim")
                     + " " + about)
    return "\n".join(lines) + "\n" + KEYS


MODE_NAMES = {"ask": "ask before edits", "auto": "auto-accept edits", "plan": "plan first"}
MODE_COLORS = {"ask": "accent", "auto": "yellow", "plan": "cyan"}
THINKING = ("on", "hidden", "off")

LOG_PATH = Path.home() / ".poc-agent" / "requests.log"
SESSIONS_PATH = Path.home() / ".poc-agent" / "sessions"
MEMORY_PATH = Path.home() / ".poc-agent" / "memory"
PROJECTS_PATH = Path.home() / ".poc-agent" / "projects"
TASKS_PATH = Path.home() / ".poc-agent" / "tasks"
CONFIG_PATH = Path.home() / ".poc-agent" / "config.json"
HISTORY_PATH = Path.home() / ".poc-agent" / "history.json"
HISTORY_KEPT = 200
DEFAULT_MODEL = "qwen3.5:4b"


def require_repo(root):
    if not gitops.is_repo(root):
        raise gitops.GitError("This folder is not a git repository. Use /init to create one.")


def draft_message(session, found):
    """Ask the model for a commit message describing these changes."""
    diffs = "".join(gitops.diff(session.ws.root, c["path"], c["status"]) for c in found
                    if not session.permissions.denies_path("read", c["path"]))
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


def apply_setting(session, key, value):
    """Make a value from the project file take effect now."""
    if key == "model":
        session.client.model, session.measured = value, None
    elif key == "think":
        session.think = value
    elif key == "mode":
        session.mode = value
    elif key == "autocompact":
        session.autocompact = value


def config_command(session, rest):
    config = session.project
    session.reload_project()
    action, _, argument = rest.partition(" ")
    key, _, text = argument.strip().partition(" ")
    try:
        if action == "init":
            if config.path.exists():
                print(f"{project.NAME} already exists. /config shows it.")
                return
            values = {"model": session.client.model, "think": session.think,
                      "mode": "plan" if session.plan_mode else "ask",
                      "autocompact": session.autocompact if 30 <= session.autocompact <= 90 else 0,
                      "web": True, "skip": []}
            config.write(values)
            print(paint(f"Created {config.path}", "green"))
        elif action == "set" and key in project.KEYS and text.strip():
            value = project.parse(key, text)
            config.write({key: value})
            apply_setting(session, key, value)
            print(paint(f"Saved {key} in {project.NAME}.", "green"))
        elif action == "unset" and key:
            config.write({key: None})
            print(f"Removed {key} from {project.NAME}.")
        elif not rest:
            print(f"  {config.path}" + ("" if config.path.exists() else "  (not created: /config init)"))
            for name, (meaning, example) in project.KEYS.items():
                shown = json.dumps(config.values[name]) if name in config.values else "-"
                if name == "deny" and name in config.values:
                    shown = f"{sum(map(len, config.values[name].values()))} rules"
                print(f"  {name:<12} {clean(shown):<24} " + paint(meaning, "dim"))
        else:
            print("Use /config, /config init, /config set <name> <value> or /config unset <name>.")
            print("Names: " + ", ".join(project.KEYS))
    except ValueError as e:
        print(paint(f"Not saved: {e}", "red"))
    session.reload_project()
    for problem in config.problems:
        print(paint("  " + clean(problem), "yellow"))


def queue_command(session, rest):
    """Messages typed while the agent works, and sent one after another when it has finished."""
    queue = session.queue
    action, _, argument = rest.partition(" ")
    argument = argument.strip()
    if action == "add" and argument:
        print(f"  queued ({queue.add(argument)} waiting)")
    elif action == "clear" and not argument:
        print(f"  cleared {queue.clear()} queued message(s)")
    elif action == "remove" and argument.isdecimal():
        removed = queue.remove(int(argument))
        print(f"  removed: {clean(removed)}" if removed else f"  there is no message {argument}")
    elif action == "run" and not argument:
        queue.held = False
        print(f"  running {len(queue)} queued message(s)" if len(queue) else "  the queue is empty")
        return
    elif rest:
        print("Use /queue, /queue add <message>, /queue remove <n>, /queue clear or /queue run.")
        return
    if not len(queue):
        print(paint("  Nothing is queued. While the agent works, type a message and press Enter to queue it.", "dim"))
        return
    for number, text in enumerate(queue.items, 1):
        print(f"  {number}. {clean(tasklog.short(text, max(20, width() - 8)))}")
    if queue.held:
        print(paint("  Paused: the last task did not finish. /queue run continues, /queue clear drops them.", "yellow"))


def memory_command(session, rest):
    """What the agent remembers about this project: shown in its prompt, and always yours to change."""
    notes = session.notes
    action, _, argument = rest.partition(" ")
    argument = argument.strip()
    if action == "add" and argument:
        saved, message = notes.add(argument, source="you")
        print("  " + message)
    elif action == "remove" and argument.isdecimal():
        gone = notes.remove(int(argument))
        print(f"  removed: {clean(gone)}" if gone else f"  there is no note {argument}")
    elif action == "clear" and not argument:
        print(f"  removed {notes.clear()} note(s)")
    elif rest:
        print("Use /memory, /memory add <note>, /memory remove <n> or /memory clear.")
        return
    session.messages[0] = {"role": "system", "content": session.system_prompt()}
    items = notes.notes()
    if not items:
        print(paint("  Nothing is remembered yet. The agent saves short facts as it learns them; "
                    "/memory add <note> adds one.", "dim"))
    for number, note in enumerate(items, 1):
        who = "you" if note.get("source") == "you" else "agent"
        print(f"  {number}. {clean(tasklog.short(note['text'], max(20, width() - 22)))} "
              + paint(f"({who}, {note.get('when', '')})", "dim"))


def new_skill(session, argument):
    """Have the model write a skill from a description and this conversation; the user decides where it goes."""
    name, _, topic = argument.partition(" ")
    name = name.lower().removesuffix(".md")
    if not memory.NAME.match(name):
        print("Use /skills new <name> [what it is for]. The name uses lower-case letters, digits, - and _.")
        return
    session.reload_project()
    draft = session.draft_skill(name, topic.strip())
    if draft is None:
        return
    print(paint(f"  Skill '{name}' as the model wrote it:", "bold"))
    print("\n".join("    " + line for line in clean(draft).splitlines()))
    options = [("p", f"Save in this project (.poc-agent/skills/{name}.md), shared with whoever has the project"),
               ("u", f"Save for me, in every project (~/.poc-agent/skills/{name}.md)"),
               ("n", "Do not save")]
    answer = choose("Save this skill?", options)
    where = {"p": "project", "u": "personal"}.get(answer)
    if not where:
        print("  not saved")
        return
    if session.skills.exists(where, name) and ask(f"  {name} already exists there. Replace it? [y/N]: ") not in ("y", "yes"):
        print("  not saved")
        return
    try:
        path = session.skills.write(where, name, draft)
    except (OSError, ValueError) as e:
        print(paint(f"  Not saved: {e}", "red"))
        return
    session.messages[0] = {"role": "system", "content": session.system_prompt()}
    print(f"  saved {path}. The agent will offer it from now on; /skills show {name} prints it.")


def skills_command(session, rest):
    """Skills: markdown instructions the agent loads when a task fits."""
    action, _, argument = rest.partition(" ")
    found = session.skills.find()
    if action == "new":
        new_skill(session, argument)
        return
    if action == "show" and argument:
        text = session.skills.read(argument)
        print(clean(text) if text is not None else f"  there is no skill '{argument.strip()}'")
        return
    if rest:
        print("Use /skills, /skills show <name> or /skills new <name> [what it is for].")
        return
    if not found:
        print(paint("  No skills. Add a markdown file such as .poc-agent/skills/release.md in the project "
                    "(or in ~/.poc-agent/skills/ for all projects). Its first line says when to use it.", "dim"))
    for name, (source, path, about) in found.items():
        print(f"  {name:<18} " + paint(f"{source:<9}", "dim") + clean(tasklog.short(about, max(20, width() - 32))))


def jobs_command(session, rest):
    """Commands the agent started in the background."""
    jobs = session.jobs
    action, _, argument = rest.partition(" ")
    argument = argument.strip()
    try:
        if action == "stop" and (argument.isdecimal() or argument == "all"):
            for job in (jobs.jobs if argument == "all" else [jobs.get(int(argument))]):
                job.kill()
                print(f"  job {job.number} {job.status()}")
            return
        if action in ("output", "show") and argument.isdecimal():
            job = jobs.get(int(argument))
            print(paint(f"  job {job.number}: {clean(job.command)}  ({job.status()})", "dim"))
            print(clean(job.tail(60)))
            return
    except tools.ToolError as e:
        print(paint(f"  {e}", "red"))
        return
    if rest:
        print("Use /jobs, /jobs output <n>, /jobs stop <n> or /jobs stop all.")
        return
    if not jobs.jobs:
        print(paint("  No background jobs. The agent can start one for a server or a slow command.", "dim"))
    for job in jobs.jobs:
        color = "green" if job.running else "dim"
        print(f"  {job.number}. " + paint(f"{job.status():<24}", color) + " " + clean(tasklog.short(job.command, max(20, width() - 36))))


def limits_command(session, rest):
    """Show or change what one task may spend. Changes are remembered for every project."""
    session.reload_project()
    name, _, text = rest.partition(" ")
    text = text.strip().replace(",", "").lower()
    if name == "reset":
        session.own_limits = {}
    elif name in lifecycle.DEFAULTS and (text == "off" or text.isdecimal()):
        session.own_limits = {**session.own_limits, name: 0 if text == "off" else int(text)}
    elif rest:
        print("Use /limits, /limits requests|minutes|tokens|reply <number>|off, or /limits reset.")
        return
    if rest:
        write_json(CONFIG_PATH, {**read_json(CONFIG_PATH), "limits": session.own_limits})
    shared = session.project.values.get("limits", {})
    print("  Limits for each task:")
    for key, value in session.limits().items():
        note = f"  lowered by {project.NAME}" if key in shared and value == shared[key] else ""
        shown = f"{value:,}" if value else "no limit"
        print(f"  {key:<10}{shown:<10}" + paint(lifecycle.MEANINGS[key] + note, "dim"))


PERMISSION_HELP = """  /permissions allow run <pattern>    e.g. allow run npm test *
  /permissions allow edit <pattern>   edits there are applied unasked, e.g. allow edit src/
  /permissions allow web <site>       e.g. allow web docs.python.org
  /permissions deny run|edit|read|web <pattern>     never, e.g. deny read .env
  /permissions share run|edit|read|web <pattern>    a deny rule saved in the project file
  /permissions remove <n>  |  clear"""


def permissions_command(session, rest):
    rules = session.permissions
    session.reload_project()
    action, _, argument = rest.partition(" ")
    kind, _, pattern = argument.strip().partition(" ")
    try:
        if action in ("allow", "deny") and pattern:
            stored = rules.add(action, kind, pattern)
            print(paint(f"Added: {action} {kind} {stored}", "green"))
            if action == "allow" and kind == "run" and "*" in stored:
                print(paint("Anything matching runs unasked. With interpreters such as python or bash that "
                            "means any code.", "yellow"))
        elif action == "share" and pattern:
            print(paint(f"Added to {project.NAME}: deny {kind} {rules.share(kind, pattern)}", "green"))
        elif action == "remove" and argument.strip().isdigit():
            effect, kind, pattern, _ = rules.remove(int(argument))
            print(f"Removed: {effect} {kind} {clean(pattern)}")
        elif action == "clear":
            rules.clear()
            print("Removed your own rules. Rules shared in the project file stay.")
        elif rest:
            print(PERMISSION_HELP)
        else:
            show_permissions(session)
    except ValueError as e:
        print(paint(str(e), "red"))
    session.reload_project()


def show_permissions(session):
    entries = session.permissions.entries()
    for number, (effect, kind, pattern, where) in enumerate(entries, 1):
        note = {"exact": "this exact command", "yours": "yours", "shared": project.NAME,
                "session": "this session only", "session-exact": "this session only"}[where]
        print(f"  {number:>2}  " + paint(f"{effect:<6}", "green" if effect == "allow" else "red")
              + f"{kind:<5} {clean(pattern):<34} " + paint(note, "dim"))
    if not entries:
        print("No rules yet: the agent asks before every edit, command and web address.")
    if session.auto_accept or session.web_read:
        why = "auto-accept is on" if session.auto_accept else "a web page was read"
        print(paint(f"  Allowed commands ask anyway while {why}.", "yellow"))
    print(paint(PERMISSION_HELP, "dim"))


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
    session.measured = None
    remember(model_key(session.client), choice)
    if "model" in session.project.values:
        print(paint(f"The project file names {session.project.values['model']} for next time. "
                    f"To change that: /config set model {choice}", "yellow"))
    print(paint(f"Now using {choice}. The first reply is slower while it loads.", "green"))


def model_key(client):
    """Where the chosen model is remembered: a model of one provider means nothing to another."""
    return "model" if client.kind == "openai" else f"model:{client.kind}"


def remember(key, value):
    try:
        write_json(CONFIG_PATH, {**read_json(CONFIG_PATH), key: value})
    except OSError:
        pass  # the choice still holds for this run


def autocompact_command(session, rest):
    if rest in ("on", "off") or (rest.rstrip("%").isdigit() and 30 <= int(rest.rstrip("%")) <= 90):
        session.autocompact = 0 if rest == "off" else AUTOCOMPACT if rest == "on" else int(rest.rstrip("%"))
        remember("autocompact", session.autocompact)
    elif rest:
        print("Use /autocompact on, off, or a percentage from 30 to 90.")
        return
    print(f"Summarises automatically when memory reaches {session.autocompact}%." if session.autocompact
          else "Automatic summarising is off. Old tool results are dropped when memory is full.")


def show_usage(session):
    def row(label, text):
        print(f"  {label:<14}{clean(text)}")

    share = session.memory()
    row("memory", f"[{bar(share)}] {share:.0%}")
    row("", f"summarised automatically at {session.autocompact}%" if session.autocompact
        else "automatic summarising is off")
    row("context", f"about {session.tokens():,} of {session.context:,} tokens")
    row("this session", describe(session.client.history))
    logged = read_log(LOG_PATH)
    row("today", describe(since(logged, 1)))
    week = since(logged, 7)
    row("last 7 days", describe(week))
    for model in sorted({r["model"] for r in week if r.get("model")}):
        t = totals([r for r in week if r.get("model") == model])
        row("", f"{model}: {count(t['requests'])}, {t['written']:,} tokens written")
    loaded = session.client.loaded_models()
    if loaded is not None:
        row("server", ", ".join(f"{m.get('name')} loaded, {gpu_share(m)}% on GPU" for m in loaded)
            or "no model loaded")


def command(session, line):
    """Handle a /command. Returns False when the user wants to quit."""
    name, _, rest = line.partition(" ")
    rest = rest.strip()
    root = session.ws.root
    if name in ("/exit", "/quit"):
        return False
    if name == "/help":
        print(help_text())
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
    elif name in ("/permissions", "/allowed"):
        permissions_command(session, rest)
    elif name == "/config":
        config_command(session, rest)
    elif name == "/model":
        model_command(session, rest)
    elif name == "/fetch":
        if rest:
            session.fetch(rest)
        else:
            print("Give an address, for example: /fetch docs.python.org/3/library/json.html")
    elif name == "/compact":
        session.compact()
    elif name == "/autocompact":
        autocompact_command(session, rest)
    elif name == "/limits":
        limits_command(session, rest)
    elif name == "/usage":
        show_usage(session)
    elif name == "/mode" and rest in MODES:
        session.mode = rest
        print("Mode: " + MODE_NAMES[rest])
    elif name == "/mode":
        print(f"Mode: {MODE_NAMES[session.mode]}. Use /mode ask, /mode auto or /mode plan.")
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
    elif name == "/queue":
        queue_command(session, rest)
    elif name == "/jobs":
        jobs_command(session, rest)
    elif name == "/memory":
        memory_command(session, rest)
    elif name == "/skills":
        skills_command(session, rest)
    elif name == "/clear":
        clear_screen(session)
    elif name == "/new":
        session.reset()
        print("Started a new conversation.")
    elif name == "/sessions":
        list_sessions(session)
    elif name == "/resume":
        resume(session, int(rest) if rest.isdigit() else None)
    elif name == "/doctor":
        doctor(session)
    elif name == "/tasks":
        if rest == "stats":
            show_stats(session.log)
        else:
            show_tasks(session.log, int(rest) if rest.isdigit() else None)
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
        print("    Check that the model machine is on. poc-tunnel --status tests the connection.")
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


OUTCOME_COLORS = {"finished": "green", "model error": "red", "crashed": "red"}
STEP_COLORS = {"ok": "green", "invalid": "red", "error": "red", "failed": "red"}


def show_tasks(log, number=None):
    """The recent tasks in this folder, or everything one of them did. 1 is the latest."""
    tasks = log.tasks()
    if log.problem:
        print(paint(f"The task log could not be written: {log.problem}", "red"))
    if not tasks:
        print("No tasks logged yet for this folder.")
    elif number is None:
        for index, task in reversed(list(enumerate(tasks[:10], 1))):
            outcome = task.outcome or "interrupted"
            print(f"  {index:>2}  {clean(task.time[:16])}  "
                  + paint(f"{outcome:<15}", OUTCOME_COLORS.get(outcome, "yellow"))
                  + clean(tasklog.short(task.request, max(20, width() - 40))))
            print(paint(f"      {tasklog.counts(task.steps)}", "dim"))
        print(paint("  /tasks <n> shows each step, /tasks stats the totals", "dim"))
    elif not 1 <= number <= len(tasks):
        print("No such task. See /tasks.")
    else:
        task = tasks[number - 1]
        print(f"  {clean(task.request)}")
        print(paint(f"  {clean(task.time)}  {clean(task.model)}  mode {clean(task.mode)}  "
                    f"{task.outcome or 'interrupted'}  {task.requests} model request(s)  {task.seconds:.0f}s",
                    "dim"))
        for step in task.steps:
            print(f"  {clean(step.tool):<12} " + paint(f"{clean(step.status):<8}", STEP_COLORS.get(step.status, "yellow"))
                  + f" {clean(tasklog.short(step.target, max(20, width() - 26)))}")
            notes = [step.decision if step.decision != "not needed" else "", step.detail]
            if any(notes):
                print(paint("  " + " " * 22 + clean(f" {SYM['sep']} ".join(n for n in notes if n)), "dim"))
        if not task.steps:
            print(paint("  no tools were used", "dim"))
        if task.spent:
            print(paint("  time: " + f" {SYM['sep']} ".join(f"{clean(state)} {seconds:.0f}s"
                                                       for state, seconds in task.spent.items()), "dim"))
        if task.during and task.outcome in ("stopped", "out of budget", "model error", "crashed"):
            print(paint(f"  last state: {clean(task.during)}", "dim"))


def show_stats(log):
    """How the tasks in this folder went, for each model."""
    found = tasklog.by_model(log.tasks())
    if not found:
        print("No tasks logged yet for this folder.")
    for model, number, outcomes, total in found:
        print(paint(f"  {clean(model) or '(unknown model)'}", "bold") + f"  {number} task(s)")
        print("    ended     " + ", ".join(f"{n} {clean(name)}" for name, n in
                                           sorted(outcomes.items(), key=lambda item: -item[1])))
        print(f"    calls     {total['calls']}: {total['invalid']} invalid, {total['errors']} failed or in error, "
              f"{total['repeats']} blocked repeats")
        print(f"    you       answered {total['questions']} question(s), refused {total['refused']}, "
              f"stopped {outcomes.get('stopped', 0)} task(s)")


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


def turn_summary(session, first, seconds):
    """One line after each turn: how long it took and how full the memory is."""
    records = session.client.history[first:]
    if not records:
        return
    text = f"{seconds:.0f}s, {len(records)} model request(s)"
    written = sum(r.get("reply_tokens", 0) for r in records)
    if written:
        text += f", {written} tokens written"
    share = session.memory()
    text += f", memory {share:.0%}"
    print("\n" + paint(text, "dim"))
    if share > 0.9 and not session.autocompact:
        print(paint("Memory is nearly full. Use /compact, or /new for a new task.", "yellow"))


def meter(share, size=8):
    filled = min(size, max(1 if share > 0 else 0, round(share * size)))
    return SYM["full"] * filled + SYM["empty"] * (size - filled)


def status_line(session):
    share = session.memory()
    level = "red" if share >= 0.9 else "yellow" if share >= 0.7 else "dim"
    mode = MODE_NAMES[session.mode]
    if session.web_read and session.auto_accept:
        mode += " (paused: web page read, /new resumes)"
    return editor.Status(mode, "shift+tab",
                         [(session.client.model, "dim"), (f"thinking {session.think} (ctrl+t)", "dim"),
                          (f"memory {meter(share)} {share:.0%}", level)],
                         MODE_COLORS[session.mode])


class Prompt:
    """Reads what the user types: the input box in a real terminal, a plain prompt otherwise."""

    def __init__(self, session):
        self.session = session
        self.boxed = key_by_key()
        self.cache = {}
        self.completer = Completer(session.ws.root, self._branches, self._models,
                                   lambda: session.ws.skip)
        saved = read_json(HISTORY_PATH).get("inputs")
        self.history = [str(i) for i in saved] if isinstance(saved, list) else []

    def _cached(self, key, fetch):
        if key not in self.cache:
            try:
                self.cache[key] = fetch()
            except (gitops.GitError, LLMError, OSError):
                self.cache[key] = []
        return self.cache[key]

    def _branches(self):
        return self._cached("branches", lambda: gitops.branches(self.session.ws.root))

    def _models(self):
        return self._cached("models", self.session.client.list_models)

    def _next_thinking(self):
        self.session.think = THINKING[(THINKING.index(self.session.think) + 1) % len(THINKING)]

    def read(self, prefill=""):
        if not self.boxed:
            return read_prompt()
        self.cache.clear()
        self.completer.forget()
        box = editor.Editor(self.completer, self.history, lambda: status_line(self.session),
                            {"shift-tab": self.session.next_mode, "ctrl-t": self._next_thinking})
        if prefill:
            box.text, box.cursor = prefill, len(prefill)
            box.refresh()
        try:
            line = editor.read(box)
        except OSError as e:
            self.boxed = False
            print(paint(f"The input box does not work in this terminal ({e}); using a plain prompt.",
                        "yellow"))
            return read_prompt()
        if line and self.history[-1:] != [line]:
            self.history = (self.history + [line])[-HISTORY_KEPT:]
            try:
                write_json(HISTORY_PATH, {"inputs": self.history})
            except OSError:
                pass
        return line


def local_port(url):
    """The port, if the model URL points at this machine, where a tunnel would listen."""
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.port if parsed.hostname in ("127.0.0.1", "localhost", "::1") else None
    except ValueError:
        return None


def connect(link):
    """Open the tunnel and say how it went. Returns True if it is open."""
    print(paint(f" Connecting to {link.target} ...  (type your password if ssh asks)", "dim"), flush=True)
    try:
        opened = link.open()
    except KeyboardInterrupt:
        print()
        opened = False
    if opened:
        print(paint(f" {SYM['ok']} tunnel open", "green"))
    else:
        print(paint(f" {SYM['no']} Could not open the tunnel. Check that this works: ssh {link.target}", "red"))
    return opened


def auto_tunnel(url, wanted):
    """Open the tunnel to the model machine if nothing answers on the port yet. Returns it or None."""
    port = local_port(url)
    if not port or tunnel.port_open(port):
        return None  # a remote URL, a model on this machine, or a tunnel that is already open
    target = wanted or tunnel.saved_target()
    if not target and sys.stdin.isatty():
        try:
            target = ask("Model machine as user@address (Enter to skip): ", lower=False)
        except KeyboardInterrupt:
            print()
    if not target:
        return None
    if not tunnel.valid_target(target):
        print(paint("The model machine must look like user@address.", "red"))
        return None
    link = tunnel.Link(target, port)
    if not connect(link):
        return None
    tunnel.save_target(target)  # only an address that worked is remembered
    return link


def main(argv=None):
    p = argparse.ArgumentParser(prog="poc-agent", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", default=".", help="project folder (default: current)")
    p.add_argument("--provider", choices=sorted(providers.kinds()), default=os.environ.get("MODEL_PROVIDER", "openai"),
                   help="openai (default): any OpenAI-compatible server such as Ollama; "
                        "anthropic: the Anthropic API, with ANTHROPIC_API_KEY set")
    p.add_argument("--model-url", default=os.environ.get("MODEL_URL"),
                   help="the server's address (default: the provider's own, http://127.0.0.1:11434/v1 for Ollama)")
    p.add_argument("--tunnel", metavar="USER@ADDRESS",
                   help="the model machine; remembered, and connected to when you start")
    p.add_argument("--no-tunnel", action="store_true", help="never open an SSH tunnel")
    p.add_argument("--model", help=f"default: the one chosen with /model, else {DEFAULT_MODEL}")
    p.add_argument("--auto-accept", action="store_true", help="accept edits without asking")
    p.add_argument("-c", "--continue", dest="resume", action="store_true",
                   help="continue the latest session for this folder")
    p.add_argument("--think", choices=("on", "hidden", "off"),
                   help="show the model's thinking (default), hide it, or turn it off")
    p.add_argument("--context", type=int, default=16384, help="context window set on the model server")
    p.add_argument("--gui", action="store_true", help="use a window in your browser instead of the terminal")
    p.add_argument("--gui-port", type=int, default=8765, help="port for --gui (0 picks a free one)")
    p.add_argument("--no-open", action="store_true", help="with --gui, do not open the browser by itself")
    args = p.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")
    if os.name == "nt":
        os.system("")  # turns on colour codes in the Windows console

    root = Path(args.folder).expanduser()
    if not root.is_dir():
        p.error(f"not a folder: {args.folder}")
    shared = project.ProjectConfig(root).values  # command line first, then the project, then your own
    kind = providers.kinds()[args.provider]
    key = "model" if kind.kind == "openai" else f"model:{kind.kind}"
    model = (args.model or os.environ.get("MODEL_NAME") or shared.get("model")
             or read_json(CONFIG_PATH).get(key) or kind.default_model)
    secret = os.environ.get("MODEL_API_KEY") or (os.environ.get("ANTHROPIC_API_KEY") if kind.needs_key else "")
    client = providers.create(args.provider, args.model_url, model, secret or "", log_path=LOG_PATH)
    if kind.needs_key and not secret:
        p.error(f"the {kind.kind} provider needs an API key: set ANTHROPIC_API_KEY (or MODEL_API_KEY)")
    link = None if args.no_tunnel or not kind.local else auto_tunnel(client.base_url, args.tunnel)
    try:
        if args.gui:
            from . import gui  # not loaded for the terminal
            gui.serve(args, root, client, link)
        else:
            converse(args, root, model, client, link)
    finally:
        if link:
            link.close()


def show_banner(session, connected):
    try:
        root = session.ws.root
        branch = (gitops.current_branch(root) or "(detached)") if gitops.is_repo(root) else ""
    except (gitops.GitError, OSError):
        branch = ""
    session.ui.banner(str(session.ws.root), session.client.model, connected, branch)


def clear_screen(session):
    """Wipe the screen and scrollback and draw the heading again. The conversation is not touched."""
    if sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[3J\033[H")
        sys.stdout.flush()
    else:
        print()
    show_banner(session, not check_model(session.client))


def build_session(args, root, client, ui):
    """A session with the user's saved settings applied. ui is the terminal or the browser."""
    session = ui.session = Session(root, client, ui, SessionStore(SESSIONS_PATH, root.resolve()),
                                   ProjectSettings(PROJECTS_PATH, root.resolve()),
                                   tasklog.TaskLog(TASKS_PATH / f"{project_key(root.resolve())}.jsonl"),
                                   notes=memory.Memory(MEMORY_PATH, root.resolve()),
                                   personal_skills=Path.home() / ".poc-agent" / "skills")
    session.context = args.context
    session.budget = int(args.context * 2.2)  # characters of history that fit beside a reply
    shared = session.project.values
    own = read_json(CONFIG_PATH).get("limits")
    session.own_limits = own if isinstance(own, dict) else {}
    saved = shared.get("autocompact", read_json(CONFIG_PATH).get("autocompact"))
    if isinstance(saved, int):
        session.autocompact = saved
    session.mode = "auto" if args.auto_accept else shared.get("mode", "ask")
    session.think = args.think or shared.get("think", "on")
    return session


def converse(args, root, model, client, link):
    """Set up the session and handle input until the user leaves."""
    session = build_session(args, root, client, TerminalUI())
    ui = session.ui
    problem = check_model(client)
    try:
        repo = gitops.is_repo(session.ws.root)
    except (gitops.GitError, OSError):
        repo = False
    show_banner(session, not problem)
    notices = []
    if problem:
        notices += [(problem, "red"),
                    ("Is the model machine on? Start with --tunnel user@address, or run poc-tunnel "
                     "in another window to see the connection status.", "yellow")]
    if not repo:
        notices.append(("Not a git repository. Use /init to track changes.", "yellow"))
    if session.instructions():
        notices.append(("Following the instructions in AGENTS.md.", "dim"))
    if session.project.values:
        notices.append((f"Using the project settings in {project.NAME} (/config shows them).", "dim"))
    notices += [(problem, "yellow") for problem in session.project.problems]
    try:
        if not args.resume and earlier_sessions(session):
            notices.append((f"Earlier session found {SYM['sep']} /resume to continue it", "dim"))
        if notices:
            print()
        for text, color in notices:
            for part in textwrap.wrap(clean(text), width() - 3):
                print("   " + paint(part, color))
        if args.resume:
            resume(session)
    except OSError as e:
        print(paint(f"Error: {e}", "red"))

    prompt = Prompt(session)
    try:
        while True:
            for job in session.jobs.news():
                print(paint(f"  {SYM['dot']} background job {job.number} {job.status()}: "
                            f"{clean(tasklog.short(job.command, 50))}  (/jobs output {job.number})", "yellow"))
            queue = session.queue
            if len(queue) and not queue.held:
                line = queue.next()
                print("\n" + paint(f"Next in the queue ({len(queue)} more waiting):", "dim"))
                print(style(SYM["prompt"], "accent") + " " + clean(line))
            else:
                try:
                    line = prompt.read(leftover.pop() if leftover else "")
                except EOFError:
                    print()
                    return
                except KeyboardInterrupt:
                    print("\n(type /exit to quit)")
                    continue
            if not line:
                continue
            try:
                if link and not link.alive() and line not in ("/exit", "/quit"):
                    print(paint("The tunnel dropped.", "yellow"))
                    connect(link)
                if line.startswith("/"):
                    first, began = len(client.history), time.monotonic()
                    if not command(session, line):
                        return
                    if line.startswith("/plan "):
                        turn_summary(session, first, time.monotonic() - began)
                else:
                    first, began = len(client.history), time.monotonic()
                    with typing_ahead(session, leftover):
                        (session.plan if session.plan_mode else session.send)(line)
                    turn_summary(session, first, time.monotonic() - began)
                    pause_queue(session)
            except KeyboardInterrupt:
                print()
                pause_queue(session, stopped=True)
            except (gitops.GitError, OSError) as e:
                print(paint(f"Error: {e}", "red"))
    finally:
        session.jobs.stop_all()


leftover = []  # text half typed when the last task ended, offered again at the next prompt


@contextlib.contextmanager
def typing_ahead(session, keep):
    """Let the user type while the agent works; what they send is queued."""
    ahead = typeahead.TypeAhead(session.queue, enabled=key_by_key())
    session.ui.spinner.panel = lambda columns: queue_panel(ahead, columns)
    try:
        with ahead:
            yield
    finally:
        session.ui.spinner.panel = None
        if ahead.text():
            keep.append(ahead.text())


def pause_queue(session, stopped=False):
    """A task that was stopped or did not finish holds the rest of the queue back."""
    queue = session.queue
    if len(queue) and (stopped or session.last_outcome != "finished"):
        queue.held = True
        print(paint(f"Queue paused: {len(queue)} message(s) waiting. /queue run continues, /queue clear drops them.",
                    "yellow"))


if __name__ == "__main__":
    main()
