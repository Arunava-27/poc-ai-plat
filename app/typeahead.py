"""Typing while the agent works.

What you type is kept in a queue and sent, one message after another, when the agent has finished.
Nothing typed here is ever taken as an answer to a question: anything that asks you something makes
this reader step aside first, and the keys it holds are thrown away.
"""
import threading
import time
import unicodedata

from . import keys


class Queue:
    """Messages waiting for the agent."""

    def __init__(self):
        self.items = []
        self.held = False  # a stopped or failed task paused it

    def add(self, text):
        text = text.strip()
        if text:
            self.items.append(text)
        return len(self.items)

    def next(self):
        return self.items.pop(0) if self.items else None

    def remove(self, number):
        if 1 <= number <= len(self.items):
            return self.items.pop(number - 1)
        return None

    def clear(self):
        count = len(self.items)
        self.items = []
        return count

    def __len__(self):
        return len(self.items)


class TypeAhead:
    """Reads keys on a thread while the agent works and puts finished lines in the queue."""

    def __init__(self, queue, enabled=True):
        self.queue = queue
        self.enabled = enabled
        self.typed = []
        self.source = None
        self.thread = None
        self.gate = threading.Lock()   # held by whoever is reading keys
        self.guard = threading.Lock()
        self.depth = 0                 # readers that asked this one to step aside
        self.stop = threading.Event()
        self.queued_at = 0.0

    # what the spinner line shows
    def text(self):
        return "".join(self.typed)

    def __enter__(self):
        if not self.enabled:
            return self
        try:
            self.source = keys.reader(signals=True)
            self.source.__enter__()
        except (OSError, ImportError, AttributeError):
            self.source = None
            return self
        self.thread = threading.Thread(target=self._run, daemon=True)
        keys.watcher = self
        self.thread.start()
        return self

    def __exit__(self, *exc):
        keys.watcher = None
        if self.thread:
            self.stop.set()
            self.thread.join()
            self.thread = None
        if self.source:
            self.source.__exit__(None, None, None)
            self.source = None
        return False

    def _run(self):
        while not self.stop.is_set():
            with self.gate:
                try:
                    key = self.source.poll()
                except (OSError, EOFError, ValueError):
                    return
            if key is None:
                self.stop.wait(0.03)
            else:
                self.handle(key)

    def handle(self, key):
        keys.last_key = time.monotonic()
        if key in ("enter", "newline"):
            if self.queue.add(self.text()):
                self.queued_at = 1
            self.typed = []
        elif key == "esc" or key == "ctrl-u":
            self.typed = []
        elif key == "backspace":
            if self.typed:
                self.typed.pop()
        elif isinstance(key, tuple):
            text = "".join(c for c in key[1] if c.isprintable() or (key[0] == "paste" and c == "\n"))
            if key[0] == "paste":
                text = text.replace("\n", " ")
            self.typed += [c for c in text if unicodedata.category(c) != "Cc"]

    # other readers step aside while they ask something
    def pause(self):
        with self.guard:
            if self.depth == 0:
                self.gate.acquire()
            self.depth += 1

    def resume(self):
        with self.guard:
            self.depth -= 1
            if self.depth == 0:
                self.typed = []  # whatever was half typed before the question is not carried over
                self.gate.release()
                if self.source:
                    try:
                        self.source.refresh()
                    except OSError:
                        pass


def hint(typeahead, room):
    """The words that follow the spinner: how to queue, what is being typed, how many are waiting."""
    if not typeahead or not typeahead.source:
        return ""
    waiting = len(typeahead.queue)
    count = f"{waiting} queued  " if waiting else ""
    typed = typeahead.text()
    if typed:
        room = max(8, room - len(count) - 2)
        return f"  {count}› {typed[-room:]}"
    return f"  {count}type to queue a message"
