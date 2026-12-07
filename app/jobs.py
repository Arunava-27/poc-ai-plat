"""Commands that keep running in the background: a dev server, a watcher, a slow test run.

The agent starts one (after you approve it like any command), carries on, and reads the output
when it wants to. You can list and stop them with /jobs. They are stopped when poc-agent exits.
"""
import codecs
import os
import subprocess
import threading
import time

from . import tools

MAX_RUNNING = 5
KEEP = 100_000      # characters of output kept for each job
SHOWN = 40          # lines given back by default
MOST_SHOWN = 200


class Job:
    def __init__(self, number, command, proc):
        self.number, self.command, self.proc = number, command, proc
        self.started = time.monotonic()
        self.ended = None
        self.output = ""
        self.stopped = False   # stopped by the user or the agent, not ended by itself
        self.reported = False  # the user has been told that it ended
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            try:
                data = self.proc.stdout.read1(4096)
            except (OSError, ValueError):
                break
            if not data:
                break
            text = decoder.decode(data).replace("\r\n", "\n").replace("\r", "\n")
            with self.lock:
                self.output = (self.output + text)[-KEEP:]
        self.proc.wait()
        self.ended = time.monotonic()
        try:
            self.proc.stdout.close()
        except OSError:
            pass

    @property
    def running(self):
        return self.proc.poll() is None

    def status(self):
        seconds = int((self.ended or time.monotonic()) - self.started)
        if self.running:
            return f"running for {seconds}s"
        if self.stopped:
            return f"stopped after {seconds}s"
        return f"exited with code {self.proc.returncode} after {seconds}s"

    def tail(self, lines=SHOWN):
        lines = max(1, min(lines, MOST_SHOWN))
        with self.lock:
            text = self.output
        shown = text.rstrip("\n").split("\n")[-lines:] if text.strip() else []
        return tools.clip("\n".join(shown)) if shown else "(no output yet)"

    def kill(self):
        if self.running:
            self.stopped = True
            try:
                tools.kill_tree(self.proc)
            except (OSError, ProcessLookupError):
                pass
        self.reader.join(2)


class Jobs:
    """The background commands of one session."""

    def __init__(self):
        self.jobs = []
        self.count = 0

    def start(self, root, args, env, shell, command):
        if len(self.running()) >= MAX_RUNNING:
            raise tools.ToolError(f"Already {MAX_RUNNING} jobs are running. Stop one first (stop_background).")
        env = {**(env or os.environ), "PYTHONUNBUFFERED": "1"}
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0  # Ctrl+C must not reach it
        proc = subprocess.Popen(args, shell=shell, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                creationflags=flags)
        self.count += 1
        job = Job(self.count, command, proc)
        self.jobs.append(job)
        return job

    def get(self, number):
        for job in self.jobs:
            if job.number == number:
                return job
        raise tools.ToolError(f"There is no job {number}. Jobs: "
                              + (", ".join(str(j.number) for j in self.jobs) or "none") + ".")

    def running(self):
        return [j for j in self.jobs if j.running]

    def news(self):
        """Jobs that ended since the user was last told."""
        found = [j for j in self.jobs if not j.running and not j.reported]
        for job in found:
            job.reported = True
        return [j for j in found if not j.stopped]

    def stop_all(self):
        for job in self.jobs:
            job.kill()
