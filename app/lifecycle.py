"""The states a task moves through, and the limits on what it may spend.

Every change of state is checked against NEXT, so a task cannot get somewhere it should not be able
to. Time spent waiting for the user does not count against the time limit.
"""
import contextlib
import math
import time
from enum import Enum


class State(Enum):
    READY = "starting"
    THINKING = "thinking"
    ACTING = "using tools"
    WAITING = "waiting for you"
    CHECKING = "checking"
    SUMMARISING = "summarising"
    ENDED = "ended"


NEXT = {
    State.READY: {State.THINKING, State.SUMMARISING, State.ENDED},
    State.THINKING: {State.THINKING, State.ACTING, State.WAITING, State.CHECKING, State.SUMMARISING,
                     State.ENDED},
    State.ACTING: {State.ACTING, State.THINKING, State.WAITING, State.CHECKING, State.SUMMARISING,
                   State.ENDED},
    State.CHECKING: {State.THINKING, State.WAITING, State.ENDED},
    # interludes: entered with during(), which goes back to where it came from
    State.WAITING: {State.ENDED},
    State.SUMMARISING: {State.ENDED},
    State.ENDED: set(),
}

# per task; 0 means no limit
DEFAULTS = {"requests": 80, "minutes": 30, "tokens": 60_000, "reply": 180}
MEANINGS = {"requests": "replies asked of the model", "minutes": "time working, not counting your answers",
            "tokens": "tokens written by the model", "reply": "seconds one reply may take"}


class OutOfBudget(Exception):
    """The task has used up one of its limits."""


def effective(own, shared):
    """The limits in force: the user's own, which a project file can only lower. 0 is no limit."""
    limits = {}
    for key, default in DEFAULTS.items():
        found = [v for v in (own.get(key, default), shared.get(key, 0)) if type(v) is int and v > 0]
        limits[key] = min(found, default=0)
    return limits


class Lifecycle:
    """One task from start to end."""

    def __init__(self, limits, clock=time.monotonic):
        self.limits, self.clock = limits, clock
        self.state = State.READY
        self.requests = self.tokens = 0
        self.seconds = {}  # state: time spent in it
        self.since = clock()

    def to(self, state):
        if state not in NEXT[self.state]:
            raise RuntimeError(f"A task cannot go from '{self.state.value}' to '{state.value}'.")
        self._enter(state)

    def _enter(self, state):
        now = self.clock()
        self.seconds[self.state] = self.seconds.get(self.state, 0) + now - self.since
        self.state, self.since = state, now

    @contextlib.contextmanager
    def during(self, state):
        """Be in an interlude, then carry on where the task was. If it is cut short by an exception,
        the task stays in the interlude, which records where it ended."""
        before = self.state
        self.to(state)
        yield
        self._enter(before)

    def spent(self):
        """{what the task was doing: seconds}, including the current state."""
        totals = dict(self.seconds)
        if self.state is not State.ENDED:
            totals[self.state] = totals.get(self.state, 0) + self.clock() - self.since
        return {state.value: round(seconds, 1) for state, seconds in totals.items() if seconds >= 0.05}

    def working(self):
        """Seconds spent on the task, leaving out the time it waited for the user."""
        total = sum(seconds for state, seconds in self.seconds.items() if state is not State.WAITING)
        if self.state not in (State.WAITING, State.ENDED):
            total += self.clock() - self.since
        return total

    def check_time(self):
        minutes = self.limits.get("minutes", 0)
        if minutes and self.working() >= minutes * 60:
            raise OutOfBudget(f"this task has worked for its limit of {minutes} minute(s)")

    def check_reply(self, started):
        """Raise if one reply has been arriving for longer than its limit."""
        seconds = self.limits.get("reply", 0)
        if seconds and self.clock() - started >= seconds:
            raise OutOfBudget(f"one reply from the model went on for its limit of {seconds} second(s)")

    def check(self):
        """Raise if another request to the model would go beyond a limit."""
        self.check_time()
        requests, tokens = self.limits.get("requests", 0), self.limits.get("tokens", 0)
        if requests and self.requests >= requests:
            raise OutOfBudget(f"this task has used its limit of {requests} model request(s)")
        if tokens and self.tokens >= tokens:
            raise OutOfBudget(f"this task has used its limit of {tokens:,} tokens written")

    def timeout(self, usual):
        """How long a command may run: no longer than the time the task has left."""
        minutes = self.limits.get("minutes", 0)
        if not minutes:
            return usual
        return max(1, min(usual, math.ceil(minutes * 60 - self.working())))


class Outside(Lifecycle):
    """What the user starts between tasks, such as /compact: nothing is tracked or limited."""

    def __init__(self):
        super().__init__({})

    def to(self, state):
        pass

    @contextlib.contextmanager
    def during(self, state):
        yield
