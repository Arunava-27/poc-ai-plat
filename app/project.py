"""The settings file of one project, .poc-agent.json in its top folder. It can be committed and
shared, so it is treated as untrusted: it cannot allow commands or turn on auto-accept, and a check
command from it runs only after the user has approved that exact command.
"""
import json
from pathlib import Path

from .lifecycle import DEFAULTS

NAME = ".poc-agent.json"
MAX_SIZE = 20_000

# key: (what it means, example)
KEYS = {
    "model": ("model to use in this project", "qwen3.5:4b"),
    "think": ("on, hidden or off", "off"),
    "mode": ("mode to start in: ask or plan", "plan"),
    "check": ("command to run after the agent's edits", "npm test"),
    "autocompact": ("summarise at this percentage of memory (30-90), or 0 for never", "70"),
    "web": ("may the agent ask to read web pages: true or false", "false"),
    "skip": ("extra folder names to leave out of listings and search", "target out"),
    "limits": ("lower the task limits here: requests, minutes, tokens", "minutes=10"),
    "sandbox": ("true: commands must run in the sandbox here", "true"),
    "deny": ("what the agent may never do here (/permissions share)", ""),
}
DENY_KINDS = ("run", "edit", "read", "web")


def problem_with(key, value):
    """Why a value is not acceptable, or None."""
    if key == "model" or key == "check":
        good = isinstance(value, str) and value.strip() and "\0" not in value
        return None if good else "must be a non-empty text"
    if key == "think":
        return None if value in ("on", "hidden", "off") else "must be on, hidden or off"
    if key == "mode":
        return None if value in ("ask", "plan") else "must be ask or plan (auto-accept cannot be set here)"
    if key == "autocompact":
        good = type(value) is int and (value == 0 or 30 <= value <= 90)
        return None if good else "must be 0 or a number from 30 to 90"
    if key == "web" or key == "sandbox":
        return None if isinstance(value, bool) else "must be true or false"
    if key == "skip":
        good = isinstance(value, list) and all(
            isinstance(v, str) and v and "/" not in v and "\\" not in v for v in value)
        return None if good else "must be a list of folder names"
    if key == "limits":
        good = isinstance(value, dict) and all(
            name in DEFAULTS and type(number) is int and number > 0 for name, number in value.items())
        return None if good else "must give requests, minutes or tokens as whole numbers above 0"
    if key == "deny":
        good = isinstance(value, dict) and all(
            kind in DENY_KINDS and isinstance(rules, list) and all(isinstance(r, str) and r.strip() for r in rules)
            for kind, rules in value.items())
        return None if good else "must list rules under run, edit, read or web"
    return "is not a known setting"


def parse(key, text):
    """A value typed after /config set."""
    text = text.strip()
    if key == "web" or key == "sandbox":
        return {"true": True, "on": True, "false": False, "off": False}.get(text.lower(), text)
    if key == "autocompact":
        if text.lower() == "off":
            return 0
        return int(text.rstrip("%")) if text.rstrip("%").isdigit() else text
    if key == "limits":
        pairs = [part.partition("=") for part in text.replace(",", " ").split()]
        return {name: int(number) if number.isdecimal() else number for name, _, number in pairs}
    if key == "skip":
        return [part.strip("/\\") for part in text.replace(",", " ").split()]
    return text


class ProjectConfig:
    def __init__(self, root):
        self.path = Path(root) / NAME
        self.load()

    def load(self):
        """Read the file again. Bad entries are left out and described in self.problems."""
        self.values, self.problems, self.data = {}, [], {}
        self.broken = False  # unreadable as a whole, so it must not be overwritten
        try:
            if not self.path.exists():
                return
            if self.path.stat().st_size > MAX_SIZE:
                raise ValueError("it is too large")
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("it must contain a JSON object")
        except (OSError, ValueError, RecursionError) as e:
            self.broken = True
            self.problems.append(f"{NAME} was ignored: {e}")
            return
        self.data = data
        for key, value in data.items():
            problem = problem_with(key, value)
            if problem:
                self.problems.append(f"{NAME}: '{key}' {problem}")
            else:
                self.values[key] = value

    def write(self, changes):
        """Apply changes ({key: value, or None to remove}) and keep whatever else is in the file."""
        self.load()
        if self.broken:
            raise ValueError(f"{NAME} cannot be read. Fix or delete it first.")
        for key, value in changes.items():
            if value is None:
                self.data.pop(key, None)
                continue
            problem = problem_with(key, value)
            if problem:
                raise ValueError(f"'{key}' {problem}")
            self.data[key] = value
        self.path.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        self.load()
