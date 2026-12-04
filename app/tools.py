"""Tools the model can call. File access is confined to the opened project folder.

run_command is NOT sandboxed: the only guard is that the user approves every command.
"""
import difflib
import os
import signal
import subprocess
import time
from pathlib import Path

MAX_OUTPUT = 8000
MAX_FILE = 400_000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}


class ToolError(Exception):
    pass


def clip(text, limit=MAX_OUTPUT):
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"


def readable(output):
    """Command output as text, with Windows line endings and progress-bar returns made plain."""
    return clip(output.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n"))


def kill_tree(proc):
    """Kill a command together with everything it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        os.killpg(proc.pid, signal.SIGKILL)


def bash_override():
    """The bash that poc-agent was started from in Git Bash on Windows, or None."""
    path = os.environ.get("POC_SHELL", "")
    return path if path and os.path.isfile(path) else None


def private_folder():
    """Where the agent keeps its own settings, permissions and saved conversations."""
    return (Path.home() / ".poc-agent").resolve()


def is_git_dir(part):
    # Windows also reaches .git as ".git.", ".git ", ".git::$INDEX_ALLOCATION" or "git~1"
    return part.split(":")[0].rstrip(". ").lower() in (".git", "git~1")


def _spec(name, description, props, required):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required},
    }}


_str = {"type": "string"}
_int = {"type": "integer"}

SPECS = [
    _spec("list_files", "List files in the project, or in a sub-directory.", {"path": _str}, []),
    _spec("read_file", "Read a text file. Use start_line to page through long files.",
          {"path": _str, "start_line": _int}, ["path"]),
    _spec("search", "Find lines containing a text (case-insensitive) in project files.",
          {"query": _str}, ["query"]),
    _spec("write_file", "Create a file, or overwrite it with the complete new content.",
          {"path": _str, "content": _str}, ["path", "content"]),
    _spec("edit_file", "Replace old_text with new_text in a file. old_text must match exactly once.",
          {"path": _str, "old_text": _str, "new_text": _str}, ["path", "old_text", "new_text"]),
    _spec("run_command", "Run a one-line shell command in the project folder (tests, builds, etc). "
          "Nobody can type into it: if the program reads from the keyboard, give all of that text in input.",
          {"command": _str, "input": _str}, ["command"]),
    _spec("fetch_page", "Read one public web page as text. The user approves each address. "
          "Use start_char to read further into a long page.", {"url": _str, "start_char": _int}, ["url"]),
]

EDIT_TOOLS = {"write_file", "edit_file"}
READ_TOOLS = {"list_files", "read_file", "search"}

# offered instead of the tools that change things while the agent is planning
PLAN_SPECS = [s for s in SPECS if s["function"]["name"] in READ_TOOLS | {"fetch_page"}] + [
    _spec("propose_plan", "Show the user your plan: 2 to 8 short steps, in order.",
          {"steps": {"type": "array", "items": _str}}, ["steps"])]


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.skip = SKIP_DIRS
        self.denies = lambda kind, path: None  # the rule forbidding "read" or "edit" of a path

    def resolve(self, path):
        full = (self.root / (path or ".")).resolve()
        if full != self.root and self.root not in full.parents:
            raise ToolError(f"Path is outside the project folder: {path}")
        if any(is_git_dir(part) for part in full.relative_to(self.root).parts):
            raise ToolError("The .git directory is off limits.")
        private = private_folder()
        if full == private or private in full.parents:
            raise ToolError("The agent's own settings folder is off limits.")
        return full

    def rel(self, full):
        return full.relative_to(self.root).as_posix()  # forward slashes, as git prints them

    def permit(self, kind, full):
        rule = self.denies(kind, self.rel(full))
        if rule:
            raise ToolError(f"Not allowed: a rule denies {kind} of {self.rel(full)} ({rule}).")

    def read_text(self, full):
        self.permit("read", full)
        if not full.is_file():
            raise ToolError(f"No such file: {self.rel(full)}")
        if full.stat().st_size > MAX_FILE:
            raise ToolError("File is too large for this tool.")
        try:
            return full.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError("File is not UTF-8 text.")

    def walk(self, start):
        for base, dirs, files in os.walk(start):
            dirs[:] = sorted(d for d in dirs if d not in self.skip)
            for name in sorted(files):
                full = Path(base) / name
                try:
                    self.resolve(str(full))
                except ToolError:
                    continue  # symlink pointing outside the project
                yield full

    def list_files(self, path="."):
        start = self.resolve(path)
        if not start.is_dir():
            raise ToolError(f"Not a directory: {path}")
        names = []
        for full in self.walk(start):
            names.append(self.rel(full))
            if len(names) >= 500:
                names.append("... [more files not shown]")
                break
        return clip("\n".join(names) or "(empty)")

    def read_file(self, path, start_line=1):
        lines = self.read_text(self.resolve(path)).splitlines()
        start = max(int(start_line or 1), 1)
        out, size = [], 0
        for number, line in enumerate(lines[start - 1:], start):
            size += len(line) + 1
            if size > MAX_OUTPUT and out:
                out.append(f"... [continue with start_line={number}]")
                break
            out.append(line)
        return clip("\n".join(out), MAX_OUTPUT + 200) or "(empty)"

    def search(self, query):
        if not query:
            raise ToolError("query must not be empty")
        needle, hits = query.lower(), []
        for full in self.walk(self.root):
            try:
                text = self.read_text(full)
            except (ToolError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if needle in line.lower():
                    hits.append(f"{self.rel(full)}:{number}: {line.strip()[:200]}")
            if len(hits) >= 100:
                break
        return clip("\n".join(hits[:100]) or "No matches.")

    def plan_edit(self, name, args):
        """Work out what an edit would do, without writing. Returns (path, before, after)."""
        full = self.resolve(args["path"])
        if full.is_dir():
            raise ToolError("Path is a directory.")
        self.permit("edit", full)
        before = self.read_text(full) if full.exists() else None
        # The model writes "\n"; keep Windows line endings in files that already use them.
        crlf = before is not None and "\r\n" in before

        def match_endings(text):
            return text.replace("\r\n", "\n").replace("\n", "\r\n") if crlf else text

        if name == "write_file":
            after = match_endings(args["content"])
        else:
            if before is None:
                raise ToolError("File does not exist; use write_file to create it.")
            old = match_endings(args["old_text"])
            count = before.count(old) if old else 0
            if count == 0:
                raise ToolError("old_text was not found. Read the file and copy the text exactly.")
            if count > 1:
                raise ToolError(f"old_text matches {count} places. Include more surrounding lines.")
            after = before.replace(old, match_endings(args["new_text"]), 1)
        if after == before:
            raise ToolError("This edit changes nothing.")
        return full, before, after

    def apply_edit(self, full, before, after):
        current = self.read_text(full) if full.exists() else None
        if current != before:
            raise ToolError("The file changed while waiting for approval. Read it again.")
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(after.encode("utf-8"))

    def run_command(self, command, timeout=120, input=""):
        bash = bash_override()
        if os.name == "nt" and not bash and "\n" in command.strip():
            # cmd.exe silently runs only the first line and can still report success
            raise ToolError("Commands must be a single line. Use the input argument for keyboard input.")
        if input and not input.endswith("\n"):
            input += "\n"
        data = input.encode("utf-8") if input else None
        args, env = command, None
        if bash:
            # handed over in a variable, so that Windows argument quoting cannot alter it
            args, env = [bash, "-c", 'eval "$POC_COMMAND"'], {**os.environ, "POC_COMMAND": command}
        proc = subprocess.Popen(
            args, shell=not bash, env=env, cwd=self.root, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:  # short waits, so that Ctrl+C is noticed on Windows too
                    output, _ = proc.communicate(data, timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    data = None  # already handed over; it must not be passed twice
                    if time.monotonic() >= deadline:
                        kill_tree(proc)
                        output, _ = proc.communicate()
                        return f"Command timed out after {timeout}s.\n" + readable(output)
        except KeyboardInterrupt:
            # on Linux the command has its own process group, so Ctrl+C does not reach it by itself
            kill_tree(proc)
            proc.communicate()
            raise
        return f"exit code {proc.returncode}\n" + readable(output)


def diff_text(path, before, after):
    return "".join(difflib.unified_diff(
        (before or "").splitlines(keepends=True), after.splitlines(keepends=True),
        "/dev/null" if before is None else "a/" + path, "b/" + path,
    ))
