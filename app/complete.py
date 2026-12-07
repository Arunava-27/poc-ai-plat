"""Suggestions for the input box: commands after "/", files and folders after "@"."""
import os
import re

from .editor import Item
from .tools import SKIP_DIRS

MAX_ENTRIES = 5000  # a huge folder must not make typing slow
MAX_MATCHES = 50

# name, arguments, description, whether Enter on it should send it at once
COMMANDS = [
    ("/plan", "<request>|on|off", "agree on numbered steps first, then do them one by one", False),
    ("/mode", "ask|auto|plan", "how edits happen (or press Shift+Tab)", True),
    ("/permissions", "[allow|deny|share|remove|clear]", "what runs unasked here, and what never runs", True),
    ("/model", "[name]", "list the models on the server, or switch", True),
    ("/fetch", "<url>", "read a web page into the conversation", False),
    ("/config", "[init|set|unset]", "this project's settings file, .poc-agent.json", True),
    ("/usage", "", "context, memory and token use", True),
    ("/compact", "", "summarise the conversation to free up memory", True),
    ("/autocompact", "[on|off|30-90]", "when to summarise automatically", True),
    ("/status", "", "changed files (* = edited by the agent)", True),
    ("/diff", "[file]", "show uncommitted changes", True),
    ("/commit", "[message]", "commit the files the agent edited (no message: one is drafted)", True),
    ("/commit-all", "[message]", "commit every changed file in this folder", True),
    ("/branch", "[name]", "list branches, or switch to one (created if new)", True),
    ("/merge", "<branch>", "merge a branch into the current one", False),
    ("/log", "", "recent commits", True),
    ("/undo", "", "revert the agent's edits from its last turn", True),
    ("/auto", "on|off", "accept edits without asking (commands always ask)", False),
    ("/init", "", "make this folder a git repository", True),
    ("/think", "on|hidden|off", "show the model's thinking, hide it, or turn it off", False),
    ("/queue", "[add|remove|clear|run]", "messages waiting for the agent (type while it works)", True),
    ("/jobs", "[output n|stop n|stop all]", "commands the agent runs in the background", True),
    ("/memory", "[add|remove|clear]", "what the agent remembers about this project", True),
    ("/skills", "[show name|new name ...]", "instructions the agent loads when a task fits", True),
    ("/clear", "", "clear the screen; the conversation is kept", True),
    ("/new", "", "start a fresh conversation", True),
    ("/sessions", "", "saved conversations for this folder", True),
    ("/resume", "[n]", "continue a saved conversation (default: the latest)", True),
    ("/doctor", "", "check the model server, git and settings", True),
    ("/requests", "[n]", "recent model requests: time, duration, tokens, errors", True),
    ("/limits", "[name n|off]", "what one task may spend: requests, minutes, tokens", True),
    ("/tasks", "[n|stats]", "what each task did: tool calls, approvals and results", True),
    ("/help", "", "list the commands and keys", True),
    ("/exit", "", "quit", True),
]

CHOICES = {"/plan": ["on", "off"], "/mode": ["ask", "auto", "plan"], "/auto": ["on", "off"],
           "/think": ["on", "hidden", "off"], "/autocompact": ["on", "off"],
           "/permissions": ["allow", "deny", "share", "remove", "clear"], "/config": ["init", "set", "unset"],
           "/tasks": ["stats"], "/queue": ["add", "remove", "clear", "run"], "/jobs": ["output", "stop"], "/memory": ["add", "remove", "clear"], "/skills": ["show", "new"],
           "/limits": ["requests", "minutes", "tokens", "reply", "reset"]}

MENTION = re.compile(r'(?<!\S)@(?:"([^"\n]*)|([^\s"]*))$')


def project_files(root, skip=SKIP_DIRS):
    """Every folder (ending in /) and file below root, as forward-slash paths."""
    found = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted((d for d in dirs if d not in skip), key=str.lower)
        prefix = os.path.relpath(base, root).replace(os.sep, "/")
        prefix = "" if prefix == "." else prefix + "/"
        found += [prefix + d + "/" for d in dirs]
        found += [prefix + f for f in sorted(files, key=str.lower)]
        if len(found) >= MAX_ENTRIES:
            break
    return found[:MAX_ENTRIES]


def file_items(paths, query):
    """What is directly in the typed folder first, then matches from deeper down."""
    folder = query[:query.rfind("/") + 1]
    word = query[len(folder):].lower()
    direct, deeper = [], []
    for path in paths:
        if not path.startswith(folder) or path == folder:
            continue
        rest = path[len(folder):]
        name = rest.rstrip("/").rsplit("/", 1)[-1].lower()
        if "/" not in rest.rstrip("/"):
            if name.startswith(word):
                direct.append(path)
            elif word and word in name:
                deeper.append(path)
        elif word and word in name:
            deeper.append(path)
    direct.sort(key=lambda p: (not p.endswith("/"), p.lower()))
    deeper.sort(key=lambda p: (not p.rsplit("/", 1)[-1].lower().startswith(word), p.count("/"), p.lower()))
    items = []
    for path in (direct + deeper)[:MAX_MATCHES]:
        is_folder = path.endswith("/")
        if " " in path:  # quoted, and left open for a folder so that browsing continues
            replacement = f'@"{path}' + ("" if is_folder else '"')
        else:
            replacement = "@" + path
        items.append(Item(path, "folder" if is_folder else "", replacement, more=is_folder))
    return items


class Completer:
    def __init__(self, root, branches=lambda: [], models=lambda: [], skip=lambda: SKIP_DIRS):
        self.root, self.branches, self.models, self.skip = root, branches, models, skip
        self.files = None

    def forget(self):
        """Files may have changed since they were last listed."""
        self.files = None

    def __call__(self, text, cursor):
        before = text[:cursor]
        mention = MENTION.search(before)
        if mention:
            if self.files is None:
                self.files = project_files(self.root, self.skip())
            query = mention[1] if mention[1] is not None else mention[2]
            items = file_items(self.files, query.replace("\\", "/"))
            return (mention.start(), items) if items else None
        if not text.startswith("/") or "\n" in text:
            return None
        if " " not in before:
            items = [Item(name, f"{args:<20} {about}", name, submit=submit)
                     for name, args, about, submit in COMMANDS if name.startswith(before)]
            items.sort(key=lambda item: item.label != before)  # what was typed in full comes first
            return (0, items) if items else None
        name, _, word = before.partition(" ")
        if " " in word:
            return None
        values = CHOICES.get(name) or (self.branches() if name in ("/branch", "/merge") else
                                       self.models() if name == "/model" else [])
        items = [Item(v, "", v, submit=True) for v in values if v.startswith(word)]
        return (len(name) + 1, items) if items else None
