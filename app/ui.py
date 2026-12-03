"""How things look in the terminal. Plain ANSI codes, no packages."""
import itertools
import os
import re
import shutil
import sys
import threading
import time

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
          "add": "38;5;157;48;5;22", "del": "38;5;217;48;5;52"}


def _can_print(text):
    try:
        text.encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeError, LookupError):
        return False


UNICODE = _can_print("╭╮╰╯─│●✓✗❯…⠋")
SYM = ({"tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│", "dot": "●", "ok": "✓",
        "no": "✗", "prompt": "❯", "sub": "└", "bullet": "•"} if UNICODE else
       {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|", "dot": "*", "ok": "+",
        "no": "x", "prompt": ">", "sub": "\\", "bullet": "-"})
# braille spinners do not render in the old Windows console
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if UNICODE and (os.name != "nt" or "WT_SESSION" in os.environ) else "|/-\\"

LABELS = {"list_files": "List", "read_file": "Read", "search": "Search", "write_file": "Write",
          "edit_file": "Edit", "run_command": "Run"}


def clean(text):
    """Make control characters visible, so model or file text cannot rewrite the terminal."""
    return "".join(c if c in "\n\t" or c.isprintable() else repr(c)[1:-1] for c in text)


def style(text, name):
    """Colour text that is already safe to print."""
    return f"\033[{STYLES[name]}m{text}\033[0m" if COLOR else text


def paint(text, name):
    return style(clean(text), name)


def width():
    return max(40, min(shutil.get_terminal_size().columns, 100))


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
    size = width() - 2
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
            out.append(style(f"  {new:>4} + {line[1:]}".ljust(size), "add"))
            new += 1
        elif line.startswith("-"):
            out.append(style(f"  {old:>4} - {line[1:]}".ljust(size), "del"))
            old += 1
        elif not line.startswith("\\"):
            out.append(style(f"  {new:>4}   ", "dim") + line[1:])
            old += 1
            new += 1
    return "\n".join(out) if out else clean(diff)


def format_markdown(text):
    """Just enough markdown for chat replies: headings, bullets, bold, code."""
    out, code = [], False
    for line in clean(text).split("\n"):
        if line.strip().startswith("```"):
            code = not code
            continue
        if code:
            out.append("    " + style(line, "cyan"))
            continue
        heading = re.match(r"#{1,6}\s+(.*)", line)
        if heading:
            out.append(style(heading[1], "bold"))
            continue
        line = re.sub(r"^(\s*)[-*]\s+", lambda m: m[1] + SYM["bullet"] + " ", line)
        line = re.sub(r"\*\*(.+?)\*\*", lambda m: style(m[1], "bold"), line)
        line = re.sub(r"`([^`]+)`", lambda m: style(m[1], "cyan"), line)
        out.append(line)
    return "\n".join(out)


class Spinner:
    """An animated line with elapsed time, so a slow model is not mistaken for a hung one."""

    def __init__(self):
        self.thread = None
        self.done = threading.Event()

    def start(self, label):
        self.stop()
        if not sys.stdout.isatty() or not COLOR:
            print(f"... {label} (Ctrl+C to stop)", flush=True)
            return
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._spin, args=(label, self.done), daemon=True)
        self.thread.start()

    def _spin(self, label, done):
        began = time.monotonic()
        for frame in itertools.cycle(FRAMES):
            seconds = int(time.monotonic() - began)
            hint = "Ctrl+C to stop" if seconds < 90 else "slow: check poc-monitor on the model machine"
            line = f"{frame} {label} {seconds}s  ({hint})"[:width() - 1]
            sys.stdout.write("\r\033[2K" + style(line, "magenta"))
            sys.stdout.flush()
            if done.wait(0.12):
                return

    def stop(self):
        if self.thread:
            self.done.set()
            self.thread.join()
            self.thread = None
            sys.stdout.write("\r\033[2K")
            sys.stdout.flush()


def ask(question):
    if sys.stdin.isatty():  # keys typed while waiting must not approve anything
        if os.name == "nt":
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    try:
        return input(question).strip().lower()
    except EOFError:
        print()
        return ""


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

    def thinking(self, label="thinking"):
        self.spinner.start(label)

    def idle(self):
        self.spinner.stop()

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

    def _tool(self, event):
        label = LABELS.get(event["name"], event["name"])
        color = {"ok": "green", "rejected": "yellow", "error": "red"}[event["status"]]
        note = {"ok": "", "rejected": " (rejected)", "error": " failed"}[event["status"]]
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

    def approve(self, request):
        self.idle()
        if request["type"] == "edit":
            print("\n" + style(SYM["dot"], "blue") + " " + style("Proposed change  ", "bold")
                  + clean(request["path"]))
            print(format_diff(request["diff"]))
            answer = ask(style("Apply?  [y] yes  [N] no  [a] yes to all edits: ", "bold"))
            if answer == "a":
                self.session.auto_accept = True
                return True
        else:
            print("\n" + style(SYM["dot"], "yellow") + " " + style("The agent wants to run a command", "bold"))
            lines = [(line, None) for line in request["command"].split("\n")]
            if request.get("input"):  # part of what is being approved, so it must be shown
                lines.append(("with this typed into it:", "dim"))
                lines += [("  " + line, "cyan") for line in request["input"].rstrip("\n").split("\n")]
            print(box(lines, "yellow"))
            answer = ask(style("Run it?  [y] yes  [N] no: ", "bold"))
        return answer in ("y", "yes")

    def banner(self, folder, model, url):
        if len(folder) > width() - 16:
            folder = "..." + folder[-(width() - 19):]
        print(box([("poc-agent", "accent"), (f"folder  {folder}", None),
                   (f"model   {model}  at {url}", "dim"),
                   ("/help for commands, /doctor if something seems wrong", "dim")], "magenta"))
