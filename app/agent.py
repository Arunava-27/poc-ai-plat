"""The agent loop: ask the model, run the tools it requests, repeat."""
import json
import platform
import re

from . import tools
from .llm import LLMError

MAX_STEPS = 25
HISTORY_BUDGET = 36_000  # characters; roughly 10k tokens, leaves room in a 16k context
MAX_BLOCKED = 3  # give up on a turn after this many blocked repeats
INSTRUCTIONS_FILE = "AGENTS.md"
INSTRUCTIONS_LIMIT = 4000
ATTACH_LIMIT = 12_000  # characters of @file content per prompt

SYSTEM_PROMPT = """You are a coding agent working inside the user's project folder.
Use the tools to look at the code before you change it. All paths are relative to the project folder.
Prefer edit_file for small changes and write_file for new files.
Make the changes with tools instead of pasting code into your answer.
The user approves edits and commands; if one is rejected, do not repeat it unchanged.
Do not commit with git; the user does that.
A command succeeded only if its exit code is 0 and the output shows what you expected. Report failures honestly.
When the task is done, reply with a short summary and no tool call."""


class Session:
    """One conversation about one folder.

    ui must provide approve(request) -> bool, show(event), thinking(label), idle(),
    delta(kind, text) and stream_end() -> bool (True if the reply is already on screen).
    Ctrl+C (KeyboardInterrupt) anywhere inside a turn stops that turn.
    """

    def __init__(self, root, client, ui, store=None):
        self.ws = tools.Workspace(root)
        self.client = client
        self.ui = ui
        self.store = store
        self.auto_accept = False
        self.think = "on"  # "on" shows the reasoning, "hidden" only counts it, "off" disables it
        self.reset()

    def reset(self):
        """Start a new conversation."""
        self.id = self.store.new_id() if self.store else None
        self.messages = [{"role": "system", "content": self.system_prompt()}]
        self.turns = []  # one {path: [before, after]} dict per turn that edited files
        self.prompts = []  # what the user typed, for listing and resuming

    def system_prompt(self):
        windows = platform.system() == "Windows"
        shell = "bash" if tools.bash_override() else "cmd.exe" if windows else "/bin/sh"
        system = f"{SYSTEM_PROMPT}\nThe computer runs {platform.system()}; run_command uses {shell}."
        if shell == "cmd.exe":
            system += " Use Windows commands only: there is no printf, true, ls, cat or grep."
        elif shell == "bash" and windows:
            system += " This is Git Bash: use Unix commands and forward slashes. Python is `python`."
        notes = self.instructions()
        if notes:
            system += f"\n\nProject instructions from {INSTRUCTIONS_FILE}:\n{notes}"
        return system

    def instructions(self):
        try:
            full = self.ws.resolve(INSTRUCTIONS_FILE)
            if not full.is_file():
                return ""
            return tools.clip(self.ws.read_text(full).strip(), INSTRUCTIONS_LIMIT)
        except (tools.ToolError, OSError):
            return ""

    def save(self):
        if self.store and self.prompts:
            try:
                self.store.save(self.id, {"prompts": self.prompts, "messages": self.messages,
                                          "turns": self.turns})
            except OSError as e:
                self.emit("error", text=f"Could not save the session: {e}")

    def load(self, saved_id):
        data = self.store.load(saved_id)
        self.id, self.prompts, self.turns = saved_id, data["prompts"], data["turns"]
        self.messages = data["messages"]
        self.messages[0] = {"role": "system", "content": self.system_prompt()}
        self._close_open_calls()

    def attach_mentions(self, prompt):
        """Append the content of files mentioned as @path, saving the model a read."""
        blocks, room, seen = [], ATTACH_LIMIT, set()
        for word in re.findall(r"(?<!\S)@(\S+)", prompt):
            name = word.rstrip(".,;:!?)\"'")
            try:
                full = self.ws.resolve(name)
                text = self.ws.read_text(full)
            except (tools.ToolError, OSError, ValueError) as e:
                if "." in name or "/" in name or "\\" in name:
                    self.emit("info", text=f"Could not attach @{name}: {e}")
                continue
            path = self.ws.rel(full)
            if path in seen:
                continue
            seen.add(path)
            if room <= 0:
                self.emit("info", text=f"Not attached, too much already: {path}")
                continue
            text = tools.clip(text, room)
            room -= len(text)
            blocks.append(f"Content of {path}:\n```\n{text}\n```")
            self.emit("info", text=f"Attached {path}")
        return "\n\n".join([prompt] + blocks)

    def emit(self, kind, **data):
        self.ui.show({"kind": kind, **data})

    def send(self, prompt):
        edits = {}
        self.messages[0] = {"role": "system", "content": self.system_prompt()}
        self.messages.append({"role": "user", "content": self.attach_mentions(prompt)})
        self.prompts.append(prompt)
        # calls the user rejected, and commands that failed, during this turn
        self.rejected, self.failed, self.blocked = set(), set(), 0
        try:
            self._loop(edits)
        except KeyboardInterrupt:
            self._close_open_calls()
            self.emit("info", text="Stopped.")
        except LLMError as e:
            self.emit("error", text=str(e))
        except Exception as e:  # keep the session usable whatever happens
            self._close_open_calls()
            self.emit("error", text=f"Agent crashed: {e!r}")
        finally:
            self.ui.idle()
            self.save()

    def _loop(self, edits):
        for _ in range(MAX_STEPS):
            self._trim()
            self.ui.thinking()
            text, calls = self.client.chat(self.messages, tools.SPECS, on_delta=self.ui.delta,
                                           think=self.think != "off")
            on_screen = self.ui.stream_end()
            reply = {"role": "assistant", "content": text}
            if calls:
                reply["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": c["arguments"]}} for c in calls]
            self.messages.append(reply)
            if text and not on_screen:
                self.emit("assistant", text=text)
            if not calls:
                if not text:
                    self.emit("error", text="The model returned an empty reply.")
                return
            for call in calls:
                result = self._run(call, edits)
                self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                self.save()
            if self.blocked >= MAX_BLOCKED:
                self.emit("error", text="The agent keeps repeating itself, so this turn was stopped. "
                                        "Try rephrasing or giving a hint.")
                return
        self.emit("error", text=f"Stopped after {MAX_STEPS} steps. Type 'continue' to keep going.")

    def _blocked(self, name, summary, key):
        """Refuse a call that was already rejected, or a command that already failed unchanged."""
        if key in self.rejected:
            reason = "The user already rejected exactly this. Do something different, or ask the user."
        elif key in self.failed:
            reason = "This exact command already failed and no file changed since. Try something different."
        else:
            return None
        self.blocked += 1
        self.emit("tool", name=name, summary=summary, status="blocked", detail="")
        return "Not run. " + reason

    def _close_open_calls(self):
        """Every tool call needs a result in the history, even when a turn is cut short."""
        answered = {m["tool_call_id"] for m in self.messages if m["role"] == "tool"}
        missing = [c["id"] for m in self.messages for c in m.get("tool_calls", []) if c["id"] not in answered]
        for call_id in missing:
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": "Cancelled by user."})

    def _run(self, call, edits):
        name = call["name"]
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            return self._failed(name, "Arguments were not a valid JSON object.")
        try:
            if name in tools.EDIT_TOOLS:
                full, before, after = self.ws.plan_edit(name, args)
                path = self.ws.rel(full)
                diff = tools.diff_text(path, before, after)
                key = ("edit", path, after)
                refusal = self._blocked(name, path, key)
                if refusal:
                    return refusal
                # auto_accept is checked first so that the diff is still shown when it is on
                if self.auto_accept:
                    self.emit("diff", path=path, diff=diff)
                elif not self.ui.approve({"type": "edit", "path": path, "diff": diff}):
                    self.rejected.add(key)
                    self.emit("tool", name=name, summary=path, status="rejected", detail="")
                    return "The user rejected this edit. Nothing was written."
                self.ws.apply_edit(full, before, after)
                if not (self.turns and self.turns[-1] is edits):
                    self.turns.append(edits)  # recorded at once, so a saved session can undo it
                edits.setdefault(path, [before, after])[1] = after
                self.failed.clear()
                self.emit("tool", name=name, summary=path, status="ok", detail="")
                return f"Saved {path}."
            if name == "run_command":
                command = str(args["command"])
                typed = str(args.get("input") or "")
                key = ("command", command.strip(), typed.strip())
                refusal = self._blocked(name, command, key)
                if refusal:
                    return refusal
                if not self.ui.approve({"type": "command", "command": command, "input": typed}):
                    self.rejected.add(key)
                    self.emit("tool", name=name, summary=command, status="rejected", detail="")
                    return "The user rejected this command. It was not run."
                self.ui.thinking("running command")
                result = self.ws.run_command(command, input=typed)
                if not result.startswith("exit code 0\n"):
                    self.failed.add(key)
                self.emit("tool", name=name, summary=command, status="ok", detail=result)
                return result
            if name == "list_files":
                summary = args.get("path") or "."
                result = self.ws.list_files(summary)
            elif name == "read_file":
                summary = args["path"]
                result = self.ws.read_file(summary, args.get("start_line", 1))
            elif name == "search":
                summary = args["query"]
                result = self.ws.search(summary)
            else:
                return self._failed(name, f"Unknown tool: {name}")
            self.emit("tool", name=name, summary=summary, status="ok", detail="")
            return result
        except KeyError as e:
            return self._failed(name, f"Missing argument: {e.args[0]}")
        except (tools.ToolError, OSError, ValueError, TypeError) as e:
            return self._failed(name, str(e))

    def _failed(self, name, message):
        self.emit("tool", name=name, summary=message, status="error", detail="")
        return "Error: " + message

    def _trim(self):
        """Blank out old tool traffic so a small context window does not overflow."""
        def size():
            return sum(len(json.dumps(m)) for m in self.messages)

        for message in self.messages[1:-4]:
            if size() <= HISTORY_BUDGET:
                return
            if message["role"] == "tool":
                message["content"] = "[old result removed to save space; call the tool again if needed]"
            for call in message.get("tool_calls", []):
                if len(call["function"]["arguments"]) > 200:
                    call["function"]["arguments"] = "{}"
        # Still too big: drop whole old turns, always starting the history at a user message.
        while size() > HISTORY_BUDGET:
            starts = [i for i, m in enumerate(self.messages) if m["role"] == "user"]
            if len(starts) < 2:
                return
            del self.messages[1:starts[1]]

    def undo(self):
        """Revert the file edits of the latest turn. Command side effects are not reverted."""
        if not self.turns:
            self.emit("info", text="Nothing to undo.")
            return
        edits = self.turns.pop()
        restored, skipped = [], []
        for path, (before, after) in edits.items():
            try:
                full = self.ws.resolve(path)
                if not full.is_file() or full.read_bytes() != after.encode("utf-8"):
                    skipped.append(path)
                    continue
                if before is None:
                    full.unlink()
                else:
                    full.write_bytes(before.encode("utf-8"))
                restored.append(path)
            except (tools.ToolError, OSError):
                skipped.append(path)
        text = "Undid edits to: " + (", ".join(restored) or "nothing")
        if skipped:
            text += ". Left alone because they changed since: " + ", ".join(skipped)
        self.emit("info", text=text)
        self.messages.append({"role": "user", "content": "(Note: " + text + ")"})
        self.save()

    def touched(self):
        return sorted({path for turn in self.turns for path in turn})
