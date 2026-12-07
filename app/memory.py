"""What the agent keeps between conversations: short notes about a project, and skills.

Notes live in the user's home folder, one file per project, so they are never committed or shared.
They are shown in the system prompt, every one of them visible with /memory and removable there.

Skills are markdown files the agent can load when a task fits: `<project>/.poc-agent/skills/<name>.md`
for the project (it can be committed and shared) and `~/.poc-agent/skills/<name>.md` for the user.
Only the name and a one-line description are in the prompt; the body is read on demand.
"""
import json
import os
import re
import tempfile
import time
from pathlib import Path

from .store import project_key

MAX_NOTES = 30
NOTE_LIMIT = 300        # characters in one note
PROMPT_LIMIT = 2500     # characters of notes shown to the model
SKILL_LIMIT = 6000      # characters of one skill given to the model
MAX_SKILLS = 40
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# a note is advice for later, so anything that looks like a secret is refused
SECRET = re.compile(r"(?i)(password|passwd|secret|api[_-]?key|token|bearer)\s*[:=]|sk-[A-Za-z0-9]{16,}|"
                    r"-----BEGIN [A-Z ]*PRIVATE KEY")


class Memory:
    def __init__(self, base, project):
        self.path = Path(base) / f"{project_key(project)}.json"

    def notes(self):
        """The saved notes, oldest first. A damaged file counts as empty."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [n for n in data if isinstance(n, dict) and isinstance(n.get("text"), str)]
        except (OSError, ValueError, TypeError):
            return []

    def _write(self, notes):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump(notes, f, indent=1)
        os.replace(temporary, self.path)

    def add(self, text, source="agent"):
        """Returns (saved, message)."""
        text = " ".join(str(text).split())
        if not text:
            return False, "There is nothing to remember."
        if len(text) > NOTE_LIMIT:
            return False, f"Too long: keep a note under {NOTE_LIMIT} characters, as one short fact."
        if SECRET.search(text):
            return False, "Not saved: it looks like a password or key. Never store secrets."
        notes = self.notes()
        if any(n["text"].lower() == text.lower() for n in notes):
            return True, "Already remembered."
        if len(notes) >= MAX_NOTES:
            return False, (f"The project already has {MAX_NOTES} notes. Ask the user to remove some "
                           "with /memory remove <n>.")
        notes.append({"text": text, "source": source, "when": time.strftime("%Y-%m-%d")})
        self._write(notes)
        return True, "Remembered."

    def remove(self, number):
        notes = self.notes()
        if not 1 <= number <= len(notes):
            return None
        gone = notes.pop(number - 1)
        self._write(notes)
        return gone["text"]

    def clear(self):
        count = len(self.notes())
        try:
            self.path.unlink()
        except OSError:
            pass
        return count

    def prompt(self):
        """The notes as lines for the system prompt, newest kept when there are too many."""
        lines, used = [], 0
        for note in reversed(self.notes()):
            line = f"- {note['text']}"
            if used + len(line) > PROMPT_LIMIT:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(reversed(lines))


def describe(text):
    """A skill's one-line description: a `description:` line, else its first line of text."""
    first = ""
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        if not line or line == "---":
            continue
        if line.lower().startswith("description:"):
            return line.partition(":")[2].strip()[:120]
        first = first or line
    return first[:120]


class Skills:
    def __init__(self, project_root, personal):
        self.folders = [("project", Path(project_root) / ".poc-agent" / "skills"),
                        ("personal", Path(personal))]

    def find(self):
        """{name: (source, path, description)}. The project's skill wins over a personal one."""
        found = {}
        for source, folder in reversed(self.folders):
            try:
                files = sorted(folder.glob("*.md"))
            except OSError:
                continue
            for file in files:
                name = file.stem.lower()
                if not NAME.match(name) or not file.is_file() or file.is_symlink():
                    continue
                try:
                    with open(file, encoding="utf-8-sig", errors="replace") as f:
                        found[name] = (source, file, describe(f.read(2000)))
                except OSError:
                    continue
        return dict(sorted(found.items())[:MAX_SKILLS])

    def read(self, name):
        """The text of a skill, or None."""
        entry = self.find().get(str(name).strip().lower().removesuffix(".md"))
        if not entry:
            return None
        try:
            with open(entry[1], encoding="utf-8-sig", errors="replace") as f:
                return f.read(SKILL_LIMIT + 1)[:SKILL_LIMIT]
        except OSError:
            return None

    def prompt(self):
        return "\n".join(f"- {name}: {about}" for name, (_, _, about) in self.find().items())

    def exists(self, where, name):
        return self.path(where, name).exists()

    def path(self, where, name):
        folder = dict(self.folders)[where]
        return folder / f"{name}.md"

    def write(self, where, name, text):
        """Save a skill. Returns its path. Raises ValueError for a bad name, OSError if it cannot write."""
        if not NAME.match(name):
            raise ValueError("a skill name uses lower-case letters, digits, - and _, and starts with a letter or digit")
        path = self.path(where, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.strip() + "\n", encoding="utf-8")
        return path


def clean_draft(text):
    """What the model wrote, without a code fence around it."""
    text = text.strip()
    match = re.match(r"^```[a-z]*\n(.*?)\n?```$", text, re.S)
    return (match.group(1) if match else text).strip()
