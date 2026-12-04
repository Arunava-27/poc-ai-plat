"""Preferences kept in the user's home folder, outside any project, so file edits cannot change them."""
import json
from pathlib import Path

from .store import project_key


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class ProjectSettings:
    """The check command and the always-allowed commands of one project. In memory if base is None."""

    def __init__(self, base=None, project=None):
        self.path = Path(base) / f"{project_key(project)}.json" if base else None
        data = read_json(self.path) if self.path else {}
        check = data.get("check")
        self.check = check if isinstance(check, str) else ""
        box = data.get("sandbox")
        box = box if isinstance(box, dict) else {}
        self.sandbox_on = box.get("on") is True
        image = box.get("image")
        self.sandbox_image = image if isinstance(image, str) else ""
        trusted = data.get("trusted")
        self.trusted = trusted if isinstance(trusted, str) else ""  # approved check from the project file
        rules = data.get("rules")
        self.rules = {"allow": {}, "deny": {}}
        for effect in self.rules:
            kinds = rules.get(effect) if isinstance(rules, dict) else None
            if isinstance(kinds, dict):
                self.rules[effect] = {k: [str(r) for r in v] for k, v in kinds.items() if isinstance(v, list)}
        allowed = data.get("allowed")
        self.allowed = [list(map(str, entry)) for entry in allowed if isinstance(entry, list) and len(entry) == 2] \
            if isinstance(allowed, list) else []

    def save(self):
        if self.path:
            write_json(self.path, {"check": self.check, "allowed": self.allowed, "trusted": self.trusted,
                                   "rules": self.rules,
                                   "sandbox": {"on": self.sandbox_on, "image": self.sandbox_image}})

    def is_allowed(self, command, typed):
        """Only the very same command with the very same keyboard input counts."""
        return [command, typed] in self.allowed

    def allow(self, command, typed):
        if not self.is_allowed(command, typed):
            self.allowed.append([command, typed])
            self.save()
