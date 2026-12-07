"""The input box: editing, a pop-up menu of suggestions, history and a status line."""
import re
import shutil
import sys
import unicodedata

from . import keys
from .ui import DOCK, SYM, style, width

MENU_ROWS = 8
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Status:
    """The line under the box. color also tints the border, so the mode is visible at a glance."""

    def __init__(self, left="", hint="", right=(), color="accent"):
        self.left, self.hint, self.color = left, hint, color
        self.right = list(right)  # (text, style); the first ones are dropped first if space is short


def footer(status, columns):
    room = columns - 2
    left = fit(f"{SYM['dot']} {status.left}", room)
    used = len(left)
    out = " " + style(left, status.color)
    if status.hint and used + len(status.hint) + 2 <= room:
        out += "  " + style(status.hint, "dim")
        used += len(status.hint) + 2
    parts = list(status.right)
    separator = f" {SYM['sep']} "
    while parts and used + 3 + len(separator.join(t for t, _ in parts)) > room:
        parts.pop(0)
    if parts:
        pad = room - used - len(separator.join(t for t, _ in parts))
        out += " " * pad + style(separator, "dim").join(style(t, s) for t, s in parts)
    return out


class Item:
    def __init__(self, label, hint, replacement, submit=False, more=False):
        self.label, self.hint = label, hint
        self.replacement = replacement  # what the word being completed turns into
        self.submit = submit  # choosing it with Enter sends the input straight away
        self.more = more  # the menu stays useful after choosing it (a folder)


def cell(char):
    return 2 if unicodedata.east_asian_width(char) in "WF" else 0 if unicodedata.combining(char) else 1


def printable(text):
    """Typed or pasted text, with nothing in it that could disturb the screen."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    return "".join(c for c in text if c == "\n" or c.isprintable())


def fit(text, room):
    out, used = "", 0
    for char in text:
        used += cell(char)
        if used > room:
            return out[:-1] + "~"
        out += char
    return out


class Editor:
    """State of one input. complete(text, cursor) returns (start of the word, [Item]) or None."""

    def __init__(self, complete=None, history=(), status=None, hotkeys=None):
        self.complete = complete or (lambda text, cursor: None)
        self.history = list(history)
        self.status = status or Status
        self.hotkeys = hotkeys or {}
        self.text, self.cursor = "", 0
        self.recalled, self.draft = len(self.history), ""
        self.items, self.start, self.selected = [], 0, 0
        self.closed = None  # the text for which Esc closed the menu
        self.moved = False
        self.columns = 80

    def refresh(self):
        found = None if self.text == self.closed else self.complete(self.text, self.cursor)
        self.start, self.items = found if found else (0, [])
        self.selected, self.moved = 0, False

    def insert(self, text):
        self.text = self.text[:self.cursor] + text + self.text[self.cursor:]
        self.cursor += len(text)

    def accept(self):
        item = self.items[self.selected]
        self.text = self.text[:self.start] + item.replacement + self.text[self.cursor:]
        self.cursor = self.start + len(item.replacement)
        return item

    def key(self, key):
        """Apply one key. Returns the finished text, or None to carry on."""
        if isinstance(key, tuple):
            self.insert(printable(key[1]))
        elif key in self.hotkeys:
            self.hotkeys[key]()
            return None
        elif key == "esc":
            if self.items:
                self.closed = self.text
        elif key in ("up", "down"):
            step = -1 if key == "up" else 1
            if self.items:
                self.selected = (self.selected + step) % len(self.items)
                self.moved = True
                return None
            if not self._move_line(step):
                self._recall(step)
        elif key == "tab":
            if self.items:
                item = self.accept()
                if not item.more and not self.text[self.cursor:].startswith(" "):
                    self.insert(" ")
        elif key == "enter":
            return self._enter()
        elif key == "newline":
            self.insert("\n")
        elif key == "backspace" and self.cursor:
            self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
            self.cursor -= 1
        elif key == "delete":
            self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
        elif key == "left":
            self.cursor = max(self.cursor - 1, 0)
        elif key == "right":
            self.cursor = min(self.cursor + 1, len(self.text))
        elif key in ("home", "ctrl-a"):
            self.cursor = self.text.rfind("\n", 0, self.cursor) + 1
        elif key in ("end", "ctrl-e"):
            end = self.text.find("\n", self.cursor)
            self.cursor = len(self.text) if end < 0 else end
        elif key == "word-left":
            self.cursor = self._word_start()
        elif key == "word-right":
            after = self.text[self.cursor:]
            skipped = len(after) - len(after.lstrip())
            rest = after[skipped:].split(maxsplit=1)
            self.cursor += skipped + (len(rest[0]) if rest else 0)
        elif key == "ctrl-w":
            start = self._word_start()
            self.text, self.cursor = self.text[:start] + self.text[self.cursor:], start
        elif key == "ctrl-u":
            self.text, self.cursor = self.text[self.cursor:], 0
        elif key == "ctrl-k":
            self.text = self.text[:self.cursor]
        elif key == "ctrl-c":
            if not self.text:
                raise KeyboardInterrupt
            self.text, self.cursor = "", 0
        elif key == "ctrl-d":
            if not self.text:
                raise EOFError
        elif key == "ctrl-l":
            sys.stdout.write("\033[H\033[2J")
        else:
            return None
        self.refresh()
        return None

    def _enter(self):
        if self.items:
            item = self.items[self.selected]
            typed = self.text[self.start:self.cursor]
            # an argument menu only takes over once something was typed or chosen
            wanted = self.moved or typed
            if wanted and typed != item.replacement.rstrip():
                self.accept()
                if not item.submit:
                    if not item.more and not self.text[self.cursor:].startswith(" "):
                        self.insert(" ")
                    self.refresh()
                    return None
        if self.text[:self.cursor].endswith("\\"):  # a backslash before Enter continues the line
            self.text = self.text[:self.cursor - 1] + "\n" + self.text[self.cursor:]
            self.refresh()
            return None
        return self.text

    def _word_start(self):
        before = self.text[:self.cursor].rstrip()
        return max(before.rfind(" "), before.rfind("\n")) + 1

    def _rows(self, room):
        """Wrap the text. Returns [(start index, row text)]."""
        rows, start, used = [], 0, 0
        for index, char in enumerate(self.text):
            if char == "\n":
                rows.append((start, self.text[start:index]))
                start, used = index + 1, 0
                continue
            if used + cell(char) > room:
                rows.append((start, self.text[start:index]))
                start, used = index, 0
            used += cell(char)
        rows.append((start, self.text[start:]))
        if used >= room and self.cursor == len(self.text):
            rows.append((len(self.text), ""))
        return rows

    def _room(self):
        return self.columns - 6  # borders, spaces and the prompt mark

    def _position(self, rows):
        row = max(i for i, (start, _) in enumerate(rows) if start <= self.cursor)
        return row, sum(map(cell, self.text[rows[row][0]:self.cursor]))

    def _move_line(self, step):
        rows = self._rows(self._room())
        row, column = self._position(rows)
        if not 0 <= row + step < len(rows):
            return False
        start, text = rows[row + step]
        used = offset = 0
        while offset < len(text) and used + cell(text[offset]) <= column:
            used += cell(text[offset])
            offset += 1
        self.cursor = start + offset
        return True

    def _recall(self, step):
        target = self.recalled + step
        if not 0 <= target <= len(self.history):
            return
        if self.recalled == len(self.history):
            self.draft = self.text
        self.recalled = target
        self.text = self.history[target] if target < len(self.history) else self.draft
        self.cursor = len(self.text)
        self.closed = self.text  # browsing history should not open menus

    def render(self, columns, height=24):
        """Returns (lines, cursor row, cursor column)."""
        self.columns = max(columns, 20)
        room = self._room()
        rows = self._rows(room)
        row, column = self._position(rows)
        shown = max(3, height - MENU_ROWS - 5)  # the cursor cannot move above the screen
        first = max(0, min(row - shown + 1, len(rows) - shown))
        inner = self.columns - 2
        status = self.status()
        edge = status.color
        lines = [style(SYM["tl"] + SYM["h"] * inner + SYM["tr"], edge)]
        for number, (_, text) in enumerate(rows[first:first + shown], first):
            mark = style(SYM["prompt"], edge) if number == 0 else " "
            pad = " " * (room - sum(map(cell, text)))
            body = text + pad
            if not self.text:
                hint = f"Ask for a change{SYM['more']}     / commands     @ files"
                body = style(fit(hint, room).ljust(room), "dim")
            lines.append(style(SYM["v"], edge) + f" {mark} {body} " + style(SYM["v"], edge))
        lines.append(style(SYM["bl"] + SYM["h"] * inner + SYM["br"], edge))
        cursor = (1 + row - first, 4 + column)
        if self.items:
            top = max(0, min(self.selected - MENU_ROWS // 2, len(self.items) - MENU_ROWS))
            visible = self.items[top:top + MENU_ROWS]
            wide = min(max(len(i.label) for i in visible), self.columns // 2)
            for number, item in enumerate(visible, top):
                chosen = number == self.selected
                text = fit(f"{SYM['prompt'] if chosen else ' '} {item.label:<{wide}}", self.columns - 1)
                hint = fit(item.hint, max(self.columns - len(text) - 3, 0)) if item.hint else ""
                lines.append(" " + style(text, "accent" if chosen else "bold") + " " + style(hint, "dim"))
            more = f"{len(self.items)} choices, " if len(self.items) > MENU_ROWS else ""
            lines.append(style(fit(f"   {more}up/down select, Tab complete, Enter choose, Esc close",
                                   self.columns - 1), "dim"))
        else:
            lines.append(footer(status, self.columns))
        return lines, cursor[0], cursor[1]


class Screen:
    """Redraws a block of lines in place at the bottom of the terminal."""

    def __init__(self):
        self.row = self.column = 0  # where the cursor sits inside the block
        self.widths = []

    def _above(self):
        """Rows between the top of the block and the cursor. A narrower window rewraps old lines."""
        columns = max(shutil.get_terminal_size().columns, 1)
        return sum(max(1, -(-w // columns)) for w in self.widths[:self.row]) + self.column // columns

    def _top(self):
        up = self._above()
        return (f"\033[{up}A" if up else "") + "\r\033[J"

    def draw(self, lines, row, column):
        out = self._top() + "\n".join(lines)
        up = len(lines) - 1 - row
        out += (f"\033[{up}A" if up else "") + "\r" + (f"\033[{column}C" if column else "")
        sys.stdout.write(out)
        sys.stdout.flush()
        self.row, self.column = row, column
        self.widths = [sum(map(cell, ANSI.sub("", line))) for line in lines]

    def clear(self):
        sys.stdout.write(self._top())
        sys.stdout.flush()
        self.row = self.column = 0
        self.widths = []


def read(editor):
    """Show the box until the user submits. Raises EOFError, KeyboardInterrupt, or OSError if
    the terminal cannot be read key by key."""
    screen = Screen()
    docked = DOCK.available()  # kept at the bottom of the window, with the output scrolling above it
    with keys.reader() as source:
        if docked:
            DOCK.begin_edit()
        else:
            print()
        try:
            while True:
                size = shutil.get_terminal_size()
                if docked:
                    lines, row, column = editor.render(width(), DOCK.limit())
                    DOCK.draw(lines, (row, column))
                else:
                    screen.draw(*editor.render(width(), size.lines))
                done = editor.key(source.read())
                if done is not None:
                    break
        finally:
            if docked:
                DOCK.release()
                print()
            else:
                screen.clear()
    shown = done.strip().split("\n")
    for number, line in enumerate(shown):  # leave what was sent in the scrollback
        print((style(SYM["prompt"], "accent") if number == 0 else " ") + " " + line)
    return done.strip()
