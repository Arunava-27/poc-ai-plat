"""The last rows of the terminal, kept for the input area.

The rows above them are a scrolling region: whatever is printed scrolls there, and the rows below
stay where they are. Nothing is printed by this module except the footer itself.

Two ways of using it:
  while a program prints (the agent working): the cursor stays where the output goes, and the
  footer is drawn by saving the cursor, writing at fixed rows and restoring it.
  while the user edits: the cursor sits in the footer, and the place where output continues is kept
  in the terminal's one save slot (begin_edit .. end_edit).
"""
import os
import shutil
import sys

SAVE, RESTORE = "\0337", "\0338"
MIN_ROWS = 16


class Dock:
    def __init__(self, usable):
        self.usable = usable  # () -> True in a real terminal
        self.height = 0       # rows kept; 0 when not in use
        self.rows = 0
        self.parked = False   # the cursor is in the footer, and the output position is in the save slot

    @staticmethod
    def screen_rows():
        return shutil.get_terminal_size().lines

    def available(self):
        return bool(self.usable() and "POC_NODOCK" not in os.environ and self.screen_rows() >= MIN_ROWS)

    @property
    def active(self):
        return self.height > 0

    def limit(self):
        """The most rows the footer may take."""
        return max(3, self.screen_rows() // 2)

    def _emit(self, text):
        log = os.environ.get("POC_DOCKLOG")  # a debugging aid: every write, with the terminal size
        if log:
            with open(log, "a", encoding="utf-8") as out:
                out.write(f"{self.screen_rows()}x{shutil.get_terminal_size().columns} {text!r}\n")
        sys.stdout.write(text)
        sys.stdout.flush()

    def begin_edit(self):
        """The cursor is where output continues: remember that before it moves into the footer."""
        self.parked = True
        self._emit(SAVE)

    def reserve(self, height):
        """Keep the last `height` rows. Room is made by scrolling, so nothing already shown is lost."""
        rows, height = self.screen_rows(), min(height, self.limit())
        if self.active and (rows, height) == (self.rows, self.height):
            return height
        grow = height - self.height if self.active else height
        out = RESTORE if self.parked else ""
        if grow > 0:
            out += "\n" * grow + f"\033[{grow}A"  # scrolls only if the cursor is near the bottom
        out += SAVE                              # after any scrolling, so that it is the right place
        out += f"\033[1;{rows - height}r"      # also moves the cursor to the top left
        out += "" if self.parked else RESTORE
        self.rows, self.height = rows, height
        self._emit(out)
        return height

    def draw(self, lines, cursor=None):
        """Write the footer. cursor=(row, column) inside it puts the cursor there (editing)."""
        height = self.reserve(len(lines))
        lines = lines[:height]
        top = self.rows - height + 1
        # one small write per row: Windows Terminal dropped the end of a single large write
        if not self.parked:
            self._emit(SAVE)
        for number, line in enumerate(lines):
            self._emit(f"\033[{top + number};1H\033[2K{line}")
        if cursor:
            self._emit(f"\033[{top + cursor[0]};{cursor[1] + 1}H")
        elif not self.parked:
            self._emit(RESTORE)

    def release(self):
        """Give the rows back, with the cursor where output continues."""
        if not self.active:
            self.parked = False
            return
        top = self.rows - self.height + 1
        out = "" if self.parked else SAVE
        out += "".join(f"\033[{row};1H\033[2K" for row in range(top, self.rows + 1))
        out += "\033[r\033[?25h" + RESTORE
        self.height = 0
        self.parked = False
        self._emit(out)
