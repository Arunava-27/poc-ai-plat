"""How things look in the terminal. Plain ANSI codes, no packages."""
import atexit
import itertools
import os
import re
import shutil
import sys
import threading
import time
import unicodedata

from . import keys
from .dock import Dock

try:
    import readline  # line editing and history for input()
except ImportError:
    readline = None  # Windows consoles have line editing built in

if os.name == "nt":
    import msvcrt
else:
    import termios

COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
STYLES = {"dim": "2", "bold": "1", "red": "31", "green": "32", "yellow": "33", "blue": "34",
          "magenta": "35", "cyan": "36", "accent": "1;38;5;141",
          "add": "38;5;114", "del": "38;5;210"}


def _can_print(text):
    try:
        text.encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeError, LookupError):
        return False


UNICODE = _can_print("╭╮╰╯─│●✓✗❯…⠋◆·█░")
SYM = ({"tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│", "dot": "●", "ok": "✓",
        "no": "✗", "prompt": "❯", "sub": "└", "bullet": "•", "logo": "◆", "sep": "·", "full": "█",
        "empty": "░", "more": "…"} if UNICODE else
       {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|", "dot": "*", "ok": "+",
        "no": "x", "prompt": ">", "sub": "\\", "bullet": "-", "logo": "*", "sep": "|", "full": "#",
       "empty": ".", "more": "..."})
# braille spinners do not render in the old Windows console
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if UNICODE and (os.name != "nt" or "WT_SESSION" in os.environ) else "|/-\\"

LABELS = {"list_files": "List", "read_file": "Read", "search": "Search", "write_file": "Write",
          "edit_file": "Edit", "run_command": "Run", "start_background": "Start", "read_background": "Job",
          "stop_background": "Stop", "propose_plan": "Plan", "remember": "Remember", "use_skill": "Skill",
          "fetch_page": "Fetch"}


def clean(text):
    """Make control characters visible, so model or file text cannot rewrite the terminal."""
    return "".join(c if c in "\n\t" or c.isprintable() else repr(c)[1:-1] for c in text)


def style(text, name):
    """Colour text that is already safe to print."""
    return f"\033[{STYLES[name]}m{text}\033[0m" if COLOR else text


def paint(text, name):
    return style(clean(text), name)


def width():
    """The window, less the last column, which some Windows terminals wrap early."""
    return max(40, min(shutil.get_terminal_size().columns - 1, 240))


def disclosure(folder, remembering=True, background=False):
    """What the user must know before letting a command run. It is not sandboxed or undoable."""
    who = os.environ.get("USER") or os.environ.get("USERNAME") or "your user"
    where = f" in {clean(folder)}" if folder else ""
    lines = [f"Runs on this computer as {clean(who)}{where}, with all the access you have.",
             "It can read, change or delete any file you can reach, use the network and install software.",
             "/undo reverts the agent's file edits, not what a command does."]
    if background:
        lines.insert(1, "It keeps running after the agent finishes, until it ends, you stop it (/jobs) or you quit.")
    if remembering:
        lines.append("Session lasts until you quit. Project is remembered for this folder (/permissions).")
    else:
        lines.append("Only 'once' is offered: edits were applied without your review, so nothing can be "
                     "remembered until you review them.")
    return lines


def box(lines, color="dim"):
    """Frame a list of (plain_text, style_or_None)."""
    inner = width() - 4
    out = [style(SYM["tl"] + SYM["h"] * (inner + 2) + SYM["tr"], color)]
    for text, name in lines:
        text = clean(text).replace("\t", "    ")
        for start in range(0, max(len(text), 1), inner):  # wrap, never cut: commands must be fully visible
            part = text[start:start + inner].ljust(inner)
            out.append(style(SYM["v"], color) + " " + (style(part, name) if name else part)
                       + " " + style(SYM["v"], color))
    out.append(style(SYM["bl"] + SYM["h"] * (inner + 2) + SYM["br"], color))
    return "\n".join(out)


def format_diff(diff):
    """A unified diff with line numbers and coloured changes."""
    out, old, new = [], 0, 0
    for line in diff.rstrip("\n").split("\n"):
        line = clean(line.removesuffix("\r")).replace("\t", "    ")
        hunk = re.match(r"@@ -(\d+)\S* \+(\d+)", line)
        if hunk:
            old, new = int(hunk[1]), int(hunk[2])
            if out:
                out.append(style("       ...", "dim"))
        elif not (old or new):
            continue  # file header lines; the file name is shown separately
        elif line.startswith("+"):
            out.append(style(f"  {new:>4} + {line[1:]}", "add"))
            new += 1
        elif line.startswith("-"):
            out.append(style(f"  {old:>4} - {line[1:]}", "del"))
            old += 1
        elif not line.startswith("\\"):
            out.append(style(f"  {new:>4}   ", "dim") + line[1:])
            old += 1
            new += 1
    return "\n".join(out) if out else clean(diff)


def count_changes(diff):
    """Lines added and removed in a unified diff."""
    lines = diff.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    body = lines[start:]
    return sum(line.startswith("+") for line in body), sum(line.startswith("-") for line in body)


def format_line(line, code):
    """Just enough markdown for chat replies. Returns (text or None, inside a code block)."""
    if line.strip().startswith("```"):
        return None, not code
    if code:
        return "    " + style(line, "cyan"), code
    heading = re.match(r"#{1,6}\s+(.*)", line)
    if heading:
        return style(heading[1], "bold"), code
    line = re.sub(r"^(\s*)[-*]\s+", lambda m: m[1] + SYM["bullet"] + " ", line)
    line = re.sub(r"\*\*(.+?)\*\*", lambda m: style(m[1], "bold"), line)
    line = re.sub(r"`([^`]+)`", lambda m: style(m[1], "cyan"), line)
    return line, code


def format_markdown(text):
    out, code = [], False
    for line in clean(text).split("\n"):
        shown, code = format_line(line, code)
        if shown is not None:
            out.append(shown)
    return "\n".join(out)


DOCK = Dock(lambda: key_by_key())
atexit.register(DOCK.release)  # never leave the terminal with a scroll region set


class Spinner:
    """An animated line with elapsed time, so a slow model is not mistaken for a hung one."""

    def __init__(self):
        self.thread = None
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.label = ""
        self.docked = False
        self.panel = None  # lines drawn under the animation: panel(columns) -> [str]. The input area

    def start(self, label):
        self.stop()
        self.label = label
        if not sys.stdout.isatty() or not COLOR:
            print(f"... {label} (Ctrl+C to stop)", flush=True)
            return
        self.done = threading.Event()
        self.docked = DOCK.available()
        self.thread = threading.Thread(target=self._spin, args=(self.done,), daemon=True)
        self.thread.start()

    def _lines(self, frame, seconds):
        hint = "Ctrl+C to stop" if seconds < 90 else "slow: check poc-monitor on the model machine"
        lines = [style(f"{frame} {self.label} {seconds}s  ({hint})"[:width() - 1], "magenta")]
        return lines + (self.panel(width()) if self.panel else [])

    def _draw(self, lines):
        """The animation and the input area under it. In a tall enough terminal they are kept at the
        bottom of the screen while output scrolls above; otherwise they follow the output."""
        if self.docked:
            if not DOCK.active:
                sys.stdout.write("\033[?25l")
            DOCK.draw([truncate(line, width()) for line in lines])
            return
        sys.stdout.write("\r\033[J\033[?25l" + "\n".join(lines))
        if len(lines) > 1:
            sys.stdout.write(f"\033[{len(lines) - 1}A")
        sys.stdout.write("\r")
        sys.stdout.flush()

    def _spin(self, done):
        began = time.monotonic()
        for frame in itertools.cycle(FRAMES):
            with self.lock:
                if done.is_set():
                    return
                self.frame = frame
                self.seconds = int(time.monotonic() - began)
                self._draw(self._lines(frame, self.seconds))
            if done.wait(0.12):
                return

    def write(self, text):
        """Print above the animation and the input area, which carry on below it."""
        with self.lock:
            if self.thread and not self.docked:
                sys.stdout.write("\r\033[J")
            print(text, flush=True)
            if self.thread and not self.docked:
                self._draw(self._lines(getattr(self, "frame", FRAMES[0]), getattr(self, "seconds", 0)))

    def stop(self):
        if self.thread:
            self.done.set()
            self.thread.join()
            self.thread = None
            if self.docked:
                DOCK.release()
                sys.stdout.write("\033[?25h")
            else:
                sys.stdout.write("\r\033[J\033[?25h")
            sys.stdout.flush()


def truncate(line, columns):
    """A line cut to the window by visible characters, keeping its colour codes."""
    out, seen, pieces = [], 0, re.split(r"(\x1b\[[0-9;]*m)", line)
    for piece in pieces:
        if piece.startswith("\x1b["):
            out.append(piece)
            continue
        for char in piece:
            cells = 2 if unicodedata.east_asian_width(char) in "WF" else 1
            if seen + cells > columns:
                return "".join(out) + "\033[0m"
            out.append(char)
            seen += cells
    return "".join(out)


def queue_panel(ahead, columns):
    """The input area shown while the agent works: a box with what is being typed."""
    if not ahead or not ahead.source:
        return []
    inner = columns - 4
    waiting = len(ahead.queue)
    right = f"{waiting} queued" if waiting else ""
    room = max(4, inner - len(right) - 3)
    typed = ahead.text()
    if typed:
        shown, used = [], 0
        for char in reversed(typed):  # the end of what was typed, so the cursor stays in view
            cells = 2 if unicodedata.east_asian_width(char) in "WF" else 1
            if used + cells > room - 1:
                break
            shown.append(char)
            used += cells
        body, color = "".join(reversed(shown)) + SYM["full"], "bold"
        used += 1
    else:
        body = "Type a message to queue it, Enter to send"[:room]
        color, used = "dim", len(body)
    gap = " " * max(1, inner - 2 - used - len(right))
    mark = style(SYM["prompt"], "accent")
    top = style(SYM["tl"] + SYM["h"] * (inner + 2) + SYM["tr"], "dim")
    middle = (style(SYM["v"], "dim") + " " + mark + " " + style(clean(body), color) + gap
              + style(right, "yellow") + " " + style(SYM["v"], "dim"))
    bottom = style(SYM["bl"] + SYM["h"] * (inner + 2) + SYM["br"], "dim")
    waiting_lines = []
    for number, text in enumerate(ahead.queue.items[:3], 1):  # what is already queued, above the box
        text = clean(text).replace("\n", " ")
        waiting_lines.append(style(f"  {number}. {text}"[:columns - 1], "dim"))
    if waiting > 3:
        waiting_lines.append(style(f"  and {waiting - 3} more", "dim"))
    return waiting_lines + [top, middle, bottom]


def key_by_key():
    """True in a real terminal, where keys can be read one at a time."""
    return sys.stdin.isatty() and sys.stdout.isatty() and COLOR and "POC_PLAIN" not in os.environ


def read_answer(source):
    """One typed line, read and echoed key by key. Esc gives an empty answer."""
    typed = []
    while True:
        key = source.read()
        if key in ("enter", "newline"):
            break
        if key == "esc":
            typed = []
            break
        if key == "ctrl-c":
            print()
            raise KeyboardInterrupt
        if key == "ctrl-d" and not typed:
            raise EOFError
        if key in ("backspace", "ctrl-u"):
            for _ in range(len(typed) if key == "ctrl-u" else min(1, len(typed))):
                wide = 2 if unicodedata.east_asian_width(typed.pop()) in "WF" else 1
                sys.stdout.write("\b" * wide + " " * wide + "\b" * wide)
        elif isinstance(key, tuple):
            text = "".join(c for c in key[1] if c.isprintable())
            typed += text
            sys.stdout.write(text)
        sys.stdout.flush()
    print()
    return "".join(typed)


def ask(question, lower=True):
    """Ask something. Keys pressed before the question appeared do not count."""
    try:
        answer = None
        if key_by_key():
            try:  # the same way the input box reads, rather than relying on the console's line mode
                with keys.reader() as source:
                    source.flush()
                    keys.settle(source)
                    sys.stdout.write(question)
                    sys.stdout.flush()
                    answer = read_answer(source)
            except OSError:
                pass
        if answer is None:
            keys.repair()
            if sys.stdin.isatty():
                if os.name == "nt":
                    while msvcrt.kbhit():
                        msvcrt.getwch()
                else:
                    termios.tcflush(sys.stdin, termios.TCIFLUSH)
            answer = input(question)
    except EOFError:
        print()
        return ""
    answer = answer.strip()
    return answer.lower() if lower else answer


def pick(source, options, draw):
    """Move through (key, label) options with the arrows. Returns the chosen key.

    The last option is the refusal. It is selected at the start and is what Esc gives, so that
    Enter alone never allows anything. Pressing an option's letter chooses it at once."""
    selected = len(options) - 1
    while True:
        draw(selected)
        key = source.read()
        if key in ("up", "shift-tab"):
            selected = (selected - 1) % len(options)
        elif key in ("down", "tab"):
            selected = (selected + 1) % len(options)
        elif key in ("enter", "newline"):
            return options[selected][0]
        elif key == "esc":
            return options[-1][0]
        elif key == "ctrl-c":
            print()
            raise KeyboardInterrupt
        elif isinstance(key, tuple) and key[0] == "char":
            for letter, _ in options:
                if key[1].lower() == letter:
                    return letter


def option_line(letter, label, chosen):
    room = width() - 10
    if len(label) > room:
        label = label[:room - 1] + "~"
    mark = style(SYM["prompt"], "accent") if chosen else " "
    return f"  {mark} {style(letter, 'accent')}  {style(clean(label), 'bold' if chosen else 'dim')}"


def choose(question, options):
    """A short menu. Returns the key of the chosen (key, label); the last one if in doubt."""
    print(style(question, "bold"))
    if key_by_key():
        try:
            with keys.reader() as source:
                source.flush()
                keys.settle(source)
                drawn = [False]

                def draw(selected):
                    if drawn[0]:
                        sys.stdout.write(f"\033[{len(options)}A")
                    for number, (letter, label) in enumerate(options):
                        sys.stdout.write("\r\033[2K" + option_line(letter, label, number == selected) + "\n")
                    sys.stdout.flush()
                    drawn[0] = True

                chosen = pick(source, options, draw)
                draw([letter for letter, _ in options].index(chosen))
                return chosen
        except EOFError:
            return options[-1][0]
        except OSError:
            keys.repair()
    for letter, label in options:
        print(option_line(letter, label, False))
    answer = ask("Your choice (then Enter): ")
    answer = "y" if answer == "yes" else answer
    return answer if answer in [letter for letter, _ in options] else options[-1][0]


def read_prompt():
    mark = SYM["prompt"] + " "
    if COLOR:
        start, end = f"\033[{STYLES['accent']}m", "\033[0m"
        if readline:  # tell readline the codes take no space
            start, end = f"\001{start}\002", f"\001{end}\002"
        mark = start + mark + end
    print()
    return input(mark).strip()


class TerminalUI:
    def __init__(self):
        self.session = None
        self.spinner = Spinner()
        self._reset_stream()

    def _reset_stream(self):
        self.kind, self.buffer, self.code = None, "", False
        self.shown = self.held = False
        self.words = 0

    def thinking(self, label="thinking"):
        self._reset_stream()
        self.spinner.start(label)

    def idle(self):
        self._flush()
        self.spinner.stop()

    def delta(self, kind, text):
        """Print a streamed reply line by line as it arrives."""
        if kind == "reasoning" and self.session and self.session.think == "hidden":
            self.words += len(text.split())
            self.spinner.label = f"thinking, about {self.words} words"
            return
        if kind != self.kind:
            self._flush()
            self.kind = kind
            if kind == "reasoning":
                self.spinner.write(style("\n  thinking:", "dim"))
            else:
                self.spinner.label = "writing"
        if self.held:
            return
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self._line(line)
        room = min(width() - 4, 110)  # prose stays readable in a very wide window
        while len(self.buffer) > room:  # long paragraphs appear before their newline does
            cut = self.buffer.rfind(" ", 0, room)
            cut = cut if cut > 0 else room
            line, self.buffer = self.buffer[:cut], self.buffer[cut:].lstrip(" ")
            self._line(line)

    def _line(self, line):
        if self.held:
            return
        if self.kind == "reasoning":
            if line.strip():
                self.spinner.write(paint("  " + line, "dim"))
            return
        if not self.shown:
            if not line.strip():
                return
            if line.lstrip().startswith(("{", "<tool_call", "<think", "```json")):
                self.held = True  # probably a tool call written as text; decided once complete
                return
            self.spinner.write("")
            self.shown = True
        shown, self.code = format_line(clean(line), self.code)
        if shown is not None:
            self.spinner.write(shown)

    def _flush(self):
        if self.buffer:
            line, self.buffer = self.buffer, ""
            self._line(line)

    def stream_end(self):
        self._flush()
        shown = self.shown and not self.held
        self.spinner.stop()
        self._reset_stream()
        return shown

    def show(self, event):
        self.idle()
        kind = event["kind"]
        if kind == "assistant":
            print("\n" + format_markdown(event["text"]))
        elif kind == "diff":
            print(format_diff(event["diff"]))
        elif kind == "info":
            print(paint(event["text"], "yellow"))
        elif kind == "error":
            print("\n" + paint(f"{SYM['no']} {event['text']}", "red"))
        elif kind == "tool":
            self._tool(event)
        elif kind == "plan":
            self._plan(event["steps"], event["current"])

    def _tool(self, event):
        label = LABELS.get(event["name"], event["name"])
        color = {"ok": "green", "rejected": "yellow", "blocked": "yellow", "error": "red",
                 "denied": "red"}[event["status"]]
        note = {"ok": "", "rejected": " (rejected)", "blocked": " (repeat blocked)",
                "error": " failed", "denied": " (denied)"}[event["status"]]
        summary = clean(event["summary"]).replace("\n", " ")
        if len(summary) > width() - 24:
            summary = summary[:width() - 27] + "..."
        print(f"\n{style(SYM['dot'], color)} {style(label, 'bold')}{style(note, color)}  {summary}")
        if event["detail"]:
            lines = event["detail"].rstrip().split("\n")
            if len(lines) > 12:
                lines = lines[:12] + [f"... {len(lines) - 12} more lines"]
            for number, line in enumerate(lines):
                lead = SYM["sub"] if number == 0 else " "
                print(paint(f"  {lead} {line}", "dim"))

    def _plan(self, steps, current):
        """The checklist: done, in progress and still to do."""
        done = current >= len(steps)
        print("\n" + style("Plan finished" if done else f"Step {current + 1} of {len(steps)}", "bold"))
        for number, step in enumerate(steps):
            mark, color = ((SYM["ok"], "green") if number < current else
                           (SYM["dot"], "accent") if number == current else (SYM["bullet"], "dim"))
            text = clean(step).replace("\n", " ")
            if len(text) > width() - 8:
                text = text[:width() - 11] + "..."
            print(f"  {style(mark, color)} {style(text, 'dim') if number != current else text}")

    def review_plan(self, steps):
        """True to start, False to cancel, or a text saying what to change."""
        self.idle()
        print("\n" + style(SYM["dot"], "accent") + " " + style("Proposed plan", "bold"))
        print(box([(f"{n}. {step}", None) for n, step in enumerate(steps, 1)], "magenta"))
        answer = ask(style("Start?  [y] yes  [N] cancel, or type what to change: ", "bold"), lower=False)
        if answer.lower() in ("y", "yes"):
            return True
        return False if answer.lower() in ("", "n", "no") else answer

    def approve(self, request):
        self.idle()
        web = "Asking because a web page was read in this conversation." if request.get("web") else ""
        if request["type"] == "edit":
            print("\n" + style(SYM["dot"], "blue") + " " + style("Proposed change  ", "bold")
                  + clean(request["path"]))
            print(format_diff(request["diff"]))
            added, removed = count_changes(request["diff"])
            # repeated here because a long diff pushes the heading off the screen
            print("\n" + paint(f"{request['path']}  +{added} -{removed}", "dim"))
            if request.get("settings"):
                web = web or "This file changes how the agent behaves in this project."
            if web:
                print(paint(web, "yellow"))
            question, once = "Apply this change?", "Yes, apply it once"
        elif request["type"] == "fetch":
            title = ("The page redirects to another site" if request.get("redirect")
                     else "The agent wants to fetch a web page")
            print("\n" + style(SYM["dot"], "yellow") + " " + style(title, "bold"))
            print(box([(request["url"], None)], "yellow"))
            print(paint("Everything in the address is sent to that site.", "dim"))
            question, once = "Fetch it?", "Yes, fetch it once"
        else:
            title = ("The agent wants to start a command in the background" if request.get("background")
                     else "The agent wants to run a command")
            print("\n" + style(SYM["dot"], "yellow") + " " + style(title, "bold"))
            lines = [(line, None) for line in request["command"].split("\n")]
            if request.get("input"):  # part of what is being approved, so it must be shown
                lines.append(("with this typed into it:", "dim"))
                lines += [("  " + line, "cyan") for line in request["input"].rstrip("\n").split("\n")]
            print(box(lines, "yellow"))
            if request.get("unreviewed"):
                web = "Asking because edits are being applied without your review."
            print()
            for line in disclosure(request.get("folder", ""), bool(request.get("grants")),
                                   bool(request.get("background"))):
                print(paint(line, "yellow" if line.startswith("Runs") else "dim"))
            for note in (request.get("note"), web):
                if note:
                    print(paint(note, "yellow"))
            print()
            question, once = "Run it?", "Yes, run it once"
        options = [("y", once), *request.get("grants", []), ("n", "No")]
        answer = choose(question, options)
        return True if answer == "y" else False if answer == "n" else answer

    def banner(self, folder, model, connected, branch):
        """Two lines: what this is and whether the model answers, then where we are."""
        left = f" {SYM['logo']} poc-agent"
        state = f"{SYM['dot']} {'connected' if connected else 'not connected'}"
        model = clean(model)
        gap = max(2, width() - len(left) - len(model) - len(state) - 3)
        print()
        print(style(left, "accent") + " " * gap + style(model, "bold") + "  "
              + style(state, "green" if connected else "red"))
        folder = clean(folder)
        where = f"  {SYM['sep']}  git: {clean(branch)}" if branch else ""
        room = width() - len(where) - 4
        if len(folder) > room:
            folder = SYM["more"] + folder[-(room - len(SYM["more"])):]
        print(style("   " + folder + where, "dim"))
