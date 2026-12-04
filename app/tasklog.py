"""What happened in each task: every tool call, who allowed it and how it ended. Kept per project as
JSON lines in the user's home folder. File contents, keyboard input and command output are not stored.
"""
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

MAX_BYTES = 2_000_000  # then the log moves to a .old file and a new one is started
CLIP = 200

Decision = Literal["not needed", "approved", "approved for the session", "approved always",
                   "approved always, exact", "allowed earlier", "auto-accept", "rejected",
                   "denied by rule"]
Status = Literal["ok", "failed", "invalid", "error", "rejected", "denied", "blocked", "stopped"]
Outcome = Literal["finished", "unfinished", "check failed", "check not run", "stopped",
                  "out of budget", "model error", "crashed"]


@dataclass
class Step:
    """One tool call, or one run of the check."""
    tool: str
    target: str = ""  # the path, command, address or search text
    decision: Decision = "not needed"
    status: Status = "ok"
    detail: str = ""  # why it failed, or the exit code
    seconds: float = 0.0  # including any time spent waiting for the user
    sandbox: str = ""  # the image a command ran in, if it was sandboxed


@dataclass
class Task:
    """One request from the user, put back together from the log."""
    id: str
    time: str
    request: str
    mode: str
    model: str
    steps: list[Step]
    outcome: str = ""  # empty if the program ended in the middle of it
    requests: int = 0
    seconds: float = 0.0
    spent: dict[str, float] = field(default_factory=dict)  # state: seconds in it
    during: str = ""  # the state it was in when it ended


def short(text, limit=CLIP):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


class TaskLog:
    """Appends to a file, or only remembers in memory when there is no path."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.current = None  # id of the task under way
        self.memory = []
        self.problem = ""  # why the file could not be written

    def start(self, request, mode, model):
        self.current = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self._write({"event": "start", "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "request": short(request), "mode": mode, "model": model})

    def step(self, step):
        if self.current:
            step.target, step.detail = short(step.target), short(step.detail)
            self._write({"event": "step", **asdict(step)})

    def end(self, outcome: Outcome, requests, seconds, spent=None, during=""):
        if self.current:
            self._write({"event": "end", "outcome": outcome, "requests": requests,
                         "seconds": round(seconds, 1), "spent": spent or {}, "during": during})
            self.current = None

    def _write(self, record):
        record = {"task": self.current, **record}
        if not self.path:
            self.memory.append(record)
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_file() and self.path.stat().st_size > MAX_BYTES:
                self.path.replace(self.path.with_suffix(".old"))
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError as e:
            self.problem = str(e)  # logging must never break a task

    def records(self):
        if not self.path:
            return list(self.memory)
        found = []
        for path in (self.path.with_suffix(".old"), self.path):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    found.append(json.loads(line))
                except ValueError:
                    continue
        return found

    def tasks(self):
        """Newest first. Damaged records are left out."""
        tasks = {}
        for record in self.records():
            try:
                key = record["task"]
                if record["event"] == "start":
                    tasks[key] = Task(key, str(record["time"]), str(record["request"]),
                                      str(record["mode"]), str(record["model"]), [])
                elif record["event"] == "step":
                    tasks[key].steps.append(Step(**{k: v for k, v in record.items()
                                                    if k not in ("task", "event")}))
                elif record["event"] == "end":
                    task = tasks[key]
                    task.outcome, task.requests = str(record["outcome"]), int(record["requests"])
                    task.seconds = float(record["seconds"])
                    task.spent = {str(k): float(v) for k, v in dict(record.get("spent", {})).items()}
                    task.during = str(record.get("during", ""))
            except (KeyError, TypeError, ValueError):
                continue
        return list(reversed(tasks.values()))


def asked(step):
    """Whether the user had to answer something for this step."""
    return step.decision.startswith("approved") or step.decision == "rejected"


def tally(steps):
    """The measures used to compare models and to see how often the user had to step in."""
    calls = [s for s in steps if s.tool != "check"]
    return {"calls": len(calls),
            "invalid": sum(s.status == "invalid" for s in calls),
            "errors": sum(s.status in ("error", "failed") for s in calls),
            "repeats": sum(s.status == "blocked" for s in calls),
            "questions": sum(asked(s) for s in steps),
            "refused": sum(s.decision == "rejected" for s in steps)}


def by_model(tasks):
    """[(model, its tasks, outcome counts, totals of tally())], the most used model first."""
    groups = {}
    for task in tasks:
        groups.setdefault(task.model, []).append(task)
    found = []
    for model, group in sorted(groups.items(), key=lambda item: -len(item[1])):
        outcomes = {}
        for task in group:
            outcome = task.outcome or "interrupted"
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        found.append((model, len(group), outcomes, tally([s for task in group for s in task.steps])))
    return found


def counts(steps):
    """The totals worth showing for a task, as words."""
    def plural(n, one, many=None):
        return f"{n} {one if n == 1 else many or one + 's'}"

    parts = [plural(len(steps), "call")]
    for status, word in (("invalid", "invalid"), ("error", "error"), ("failed", "failed"),
                         ("blocked", "blocked"), ("denied", "denied"), ("rejected", "rejected")):
        n = sum(s.status == status for s in steps)
        if n:
            parts.append(plural(n, word, None if word == "error" else word))
    n = sum(asked(s) for s in steps)
    if n:
        parts.append(plural(n, "question"))
    return ", ".join(parts)
