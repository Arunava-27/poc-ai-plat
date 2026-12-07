"""Read single key presses. A key is a name ("up", "enter") or ("char"/"paste", text)."""
import codecs
import os
import select
import sys
import time

CTRL = {"\x01": "ctrl-a", "\x03": "ctrl-c", "\x04": "ctrl-d", "\x05": "ctrl-e", "\x08": "backspace",
        "\t": "tab", "\n": "newline", "\x0b": "ctrl-k", "\x0c": "ctrl-l", "\r": "enter",
        "\x14": "ctrl-t", "\x15": "ctrl-u", "\x17": "ctrl-w", "\x7f": "backspace"}

# what terminals send after ESC
SEQUENCES = {"[A": "up", "[B": "down", "[C": "right", "[D": "left", "[H": "home", "[F": "end",
             "OA": "up", "OB": "down", "OC": "right", "OD": "left", "OH": "home", "OF": "end",
             "[1~": "home", "[4~": "end", "[7~": "home", "[8~": "end", "[3~": "delete",
             "[Z": "shift-tab", "[1;5C": "word-right", "[1;5D": "word-left", "\r": "newline"}
PASTE_START, PASTE_END = "[200~", "\x1b[201~"

last_key = 0.0  # when the type-ahead reader last saw a key


def settle(source, quiet=0.8, longest=10.0):
    """Before asking a question: if the user was typing a moment ago, throw away keys until they stop,
    so that the rest of a sentence typed ahead is not taken as an answer."""
    if time.monotonic() - last_key > 1.0:
        return
    end = time.monotonic() + longest
    calm = time.monotonic() + quiet
    while time.monotonic() < min(calm, end):
        if source.poll() is not None:
            calm = time.monotonic() + quiet
        else:
            time.sleep(0.03)


watcher = None  # the TypeAhead reading keys while the agent works, which makes way for any other reader


class Hold:
    """What every reader does on entering and leaving: make way for the type-ahead reader."""
    signals = False

    def _pause(self):
        if watcher and not self.signals:
            watcher.pause()

    def _resume(self):
        if watcher and not self.signals:
            watcher.resume()


def decode(read):
    """Turn characters from a terminal into one key. read(wait) returns "" if nothing arrives
    within wait seconds; read(None) blocks."""
    first = read(None)
    if first != "\x1b":
        return CTRL.get(first) or (("char", first) if first.isprintable() else None)
    sequence = read(0.05)
    if not sequence:
        return "esc"
    if sequence in "[O":
        while True:
            more = read(0.05)
            sequence += more
            if not more or (more.isalpha() or more == "~"):
                break
    if sequence == PASTE_START:
        text = ""
        while not text.endswith(PASTE_END):
            more = read(1.0)
            if not more:
                return ("paste", text)
            text += more
        return ("paste", text[:-len(PASTE_END)])
    return SEQUENCES.get(sequence)


class PosixKeys(Hold):
    def __init__(self, signals=False):
        self.signals = signals  # keep Ctrl+C working as a signal

    def __enter__(self):
        self._pause()
        import termios
        self.termios = termios
        self.fd = sys.stdin.fileno()
        self.saved = termios.tcgetattr(self.fd)
        raw = termios.tcgetattr(self.fd)
        raw[0] &= ~(termios.ICRNL | termios.IXON)
        raw[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN | (0 if self.signals else termios.ISIG))
        raw[6][termios.VMIN], raw[6][termios.VTIME] = 1, 0
        self.raw = raw
        termios.tcsetattr(self.fd, termios.TCSADRAIN, raw)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.pending = ""
        sys.stdout.write("\033[?2004h")  # ask for pastes to be marked, so their newlines do not submit
        return self

    def refresh(self):
        """Back to this reader's mode after another reader has been and gone."""
        self.termios.tcsetattr(self.fd, self.termios.TCSADRAIN, self.raw)
        sys.stdout.write("\033[?2004h")
        sys.stdout.flush()

    def poll(self):
        """The next key if one is waiting, else None. Never blocks for long."""
        if not self.pending and not select.select([self.fd], [], [], 0)[0]:
            return None
        return decode(self._char)

    def flush(self):
        """Throw away keys pressed before now."""
        self.pending = ""
        self.termios.tcflush(self.fd, self.termios.TCIFLUSH)

    def __exit__(self, *exc):
        sys.stdout.write("\033[?2004l")
        sys.stdout.flush()
        self.termios.tcsetattr(self.fd, self.termios.TCSADRAIN, self.saved)
        self._resume()

    def _char(self, wait):
        while not self.pending:
            if wait is not None and not select.select([self.fd], [], [], wait)[0]:
                return ""
            data = os.read(self.fd, 1024)
            if not data:
                raise EOFError
            self.pending = self.decoder.decode(data)
        char, self.pending = self.pending[0], self.pending[1:]
        return char

    def read(self):
        return decode(self._char)


VIRTUAL = {8: "backspace", 9: "tab", 13: "enter", 27: "esc", 35: "end", 36: "home", 37: "left",
           38: "up", 39: "right", 40: "down", 46: "delete"}
SHIFT, CONTROL, ALT = 0x10, 0x0C, 0x03  # bits of dwControlKeyState


def windows_key(code, char, state):
    """Name of a Windows console key press, given its virtual key code, character and modifiers."""
    if code == 9 and state & SHIFT:
        return "shift-tab"
    if code == 13 and state & (SHIFT | ALT):
        return "newline"
    if code in (37, 39) and state & CONTROL:
        return "word-left" if code == 37 else "word-right"
    if code in VIRTUAL:
        return VIRTUAL[code]
    if char in CTRL:
        return CTRL[char]
    return ("char", char) if char.isprintable() and char else None  # includes AltGr characters


class WindowsKeys(Hold):
    """Reads console key events, which (unlike msvcrt) tell Shift+Tab apart from Tab."""

    def __init__(self, signals=False):
        self.signals = signals  # keep Ctrl+C working as a signal

    def __enter__(self):
        self._pause()
        import ctypes
        from ctypes import wintypes

        class KeyEvent(ctypes.Structure):
            _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                        ("wVirtualKeyCode", wintypes.WORD), ("wVirtualScanCode", wintypes.WORD),
                        ("UnicodeChar", wintypes.WCHAR), ("dwControlKeyState", wintypes.DWORD)]

        class Event(ctypes.Union):
            _fields_ = [("KeyEvent", KeyEvent), ("padding", ctypes.c_byte * 16)]

        class Record(ctypes.Structure):
            _fields_ = [("EventType", wintypes.WORD), ("Event", Event)]

        self.ctypes, self.wintypes, self.Record = ctypes, wintypes, Record
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.GetStdHandle.restype = wintypes.HANDLE
        self.handle = wintypes.HANDLE(self.kernel.GetStdHandle(wintypes.DWORD(-10 & 0xFFFFFFFF)))
        self.saved = wintypes.DWORD()
        if not self.kernel.GetConsoleMode(self.handle, ctypes.byref(self.saved)):
            raise OSError("not a Windows console")
        # off: Ctrl+C as a signal (unless kept), line buffering, echo, and keys as escape sequences
        self.mode = self.saved.value & ~((0 if self.signals else 0x1) | 0x2 | 0x4 | 0x200)
        self.kernel.SetConsoleMode(self.handle, self.mode)
        self.queue = []
        return self

    def refresh(self):
        self.kernel.SetConsoleMode(self.handle, self.mode)

    def poll(self):
        """The next key if one is waiting, else None. Never blocks."""
        record, count = self.Record(), self.wintypes.DWORD()
        while True:
            if not self.kernel.PeekConsoleInputW(self.handle, self.ctypes.byref(record), 1,
                                                 self.ctypes.byref(count)) or not count.value:
                return None
            if record.EventType == 1 and record.Event.KeyEvent.bKeyDown:
                return self.read()  # a key is there, so this does not wait
            self.kernel.ReadConsoleInputW(self.handle, self.ctypes.byref(record), 1, self.ctypes.byref(count))

    def flush(self):
        """Throw away keys pressed before now."""
        self.kernel.FlushConsoleInputBuffer(self.handle)

    def __exit__(self, *exc):
        # never leave the console without line input, echo and Ctrl+C, whatever it was before
        self.kernel.SetConsoleMode(self.handle, normal_mode(self.saved.value))
        self._resume()

    def _next(self):
        record, count = self.Record(), self.wintypes.DWORD()
        while True:
            if not self.kernel.ReadConsoleInputW(self.handle, self.ctypes.byref(record), 1,
                                                 self.ctypes.byref(count)):
                raise OSError("cannot read the console")
            event = record.Event.KeyEvent
            if record.EventType == 1 and event.bKeyDown:
                return event.wVirtualKeyCode, event.UnicodeChar, event.dwControlKeyState

    def _typed_ahead(self):
        """True if more characters are already waiting, which means text is being pasted."""
        records, count = (self.Record * 32)(), self.wintypes.DWORD()
        if not self.kernel.PeekConsoleInputW(self.handle, records, 32, self.ctypes.byref(count)):
            return False
        return any(r.EventType == 1 and r.Event.KeyEvent.bKeyDown and r.Event.KeyEvent.UnicodeChar != "\0"
                   for r in records[:count.value])

    def read(self):
        code, char, state = self._next()
        if "\ud800" <= char <= "\udbff":  # first half of an emoji or other wide character
            char = (char + self._next()[1]).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        key = windows_key(code, char.replace("\0", ""), state)
        if key == "enter" and self._typed_ahead():
            return "newline"
        return key


def normal_mode(mode):
    """A console input mode with Ctrl+C, line input and echo on, and keys not sent as escape codes."""
    return (mode | 0x1 | 0x2 | 0x4) & ~0x200


def repair():
    """Put a Windows console back into normal input, in case another program changed it."""
    if os.name != "nt":
        return
    try:
        with WindowsKeys():
            pass  # leaving restores a normal mode
    except (OSError, AttributeError):
        pass  # not a console


def reader(signals=False):
    """A key reader to use in a with block. With signals, Ctrl+C still interrupts the program."""
    return WindowsKeys(signals) if os.name == "nt" else PosixKeys(signals)
