"""Terminal panes for the single-window launcher (standard library only).

Each role program writes coloured text to a pipe. A Pane keeps the last few
hundred lines of that text as (character, style) cells so the launcher can
draw three programs side by side in one terminal window.
"""

from __future__ import annotations

import re
import unicodedata

RESET = "\033[0m"
_SGR = re.compile(r"\033\[([0-9;]*)m")


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(char_width(ch) for ch in strip_ansi(text))


def strip_ansi(text: str) -> str:
    return _SGR.sub("", text)


def clip(text: str, width: int) -> str:
    """Cut plain text to a display width, padding with spaces."""
    out, used = [], 0
    for ch in text:
        w = char_width(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out) + " " * (width - used)


def wrap(text: str, width: int) -> list[str]:
    """Wrap plain text to a display width (CJK-aware, no hyphenation)."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        line, used = "", 0
        for ch in paragraph:
            w = char_width(ch)
            if used + w > width:
                lines.append(line)
                line, used = "", 0
                if ch == " ":
                    continue
            line += ch
            used += w
        lines.append(line)
    return lines


class Pane:
    """Accumulates a program's output; understands SGR colours, \\r and \\n."""

    def __init__(self, max_lines: int = 400):
        self.max_lines = max_lines
        self.lines: list[list[tuple[str, str]]] = [[]]
        self.style = ""
        self._params: dict[str, str] = {}
        self._esc = ""
        self._pending_cr = False

    # -- input ----------------------------------------------------------------
    def feed(self, text: str) -> None:
        for ch in text:
            if self._esc:
                self._esc += ch
                if ch.isalpha():
                    if ch == "m":
                        self._apply_sgr(self._esc[2:-1])
                    self._esc = ""
                continue
            if ch == "\033":
                self._esc = ch
            elif ch == "\r":
                self._pending_cr = True
            elif ch == "\n":
                self._pending_cr = False
                self._newline()
            else:
                if self._pending_cr:
                    self.lines[-1] = []
                    self._pending_cr = False
                if ch == "\t":
                    ch = " "
                if ch >= " ":
                    self.lines[-1].append((ch, self.style))

    def echo(self, text: str, style: str = "\033[1;96m") -> None:
        """Show text as if it had been typed into this program."""
        saved = self.style
        self.style = style
        self.feed(text)
        self.style = saved
        self.feed("\n")

    def clear(self) -> None:
        self.__init__(self.max_lines)

    def _newline(self) -> None:
        self.lines.append([])
        if len(self.lines) > self.max_lines:
            del self.lines[: len(self.lines) - self.max_lines]

    def _apply_sgr(self, params: str) -> None:
        for code in (params or "0").split(";"):
            if code in ("", "0"):
                self._params = {}
            elif code in ("1", "2"):
                self._params["weight"] = code
            elif code.startswith("3") or code.startswith("9"):
                self._params["fg"] = code
            elif code.startswith("4") or code.startswith("10"):
                self._params["bg"] = code
        self.style = (
            "\033[" + ";".join(self._params[k] for k in ("weight", "fg", "bg") if k in self._params) + "m"
            if self._params
            else ""
        )

    # -- queries --------------------------------------------------------------
    def partial_line(self) -> str:
        """Text of the last, not yet finished line (e.g. a waiting prompt)."""
        return "".join(ch for ch, _ in self.lines[-1])

    def text(self, blocks: bool = False) -> str:
        """Plain text. blocks=True shows background-coloured spaces as █."""
        def show(ch: str, style: str) -> str:
            if blocks and ch == " " and any(f";{c}" in style or f"[{c}" in style
                                            for c in ("41", "42", "43", "44", "101", "102")):
                return "█"
            return ch
        return "\n".join("".join(show(ch, st) for ch, st in line) for line in self.lines)

    # -- drawing --------------------------------------------------------------
    def render(self, width: int, height: int) -> list[str]:
        """Last `height` lines, each exactly `width` columns, with colours."""
        visible = self.lines[-height:] if height > 0 else []
        rows = [self._render_line(line, width) for line in visible]
        return rows + [" " * width] * (height - len(rows))

    @staticmethod
    def _render_line(cells: list[tuple[str, str]], width: int) -> str:
        out, used, current = [], 0, ""
        for ch, style in cells:
            w = char_width(ch)
            if used + w > width:
                break
            if style != current:
                out.append(RESET + style)
                current = style
            out.append(ch)
            used += w
        if current:
            out.append(RESET)
        out.append(" " * (width - used))
        return "".join(out)
