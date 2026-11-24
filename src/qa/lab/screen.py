"""One test machine with one app in it: start it, look at the screen, use it, throw it away.

What the machine sends back (window titles, words read from the screen) comes from the
app under test, so it is data: it is checked against fixed shapes and limits here, and
always shown as text.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from pydantic import BaseModel, Field, ValidationError

from qa.lab.docker import Docker, LabError
from qa.lab.machines import Template, machine_name, run_args

APP_FOLDER = "/home/tester/app"


class Word(BaseModel):
    text: str = Field(max_length=100)
    x: int
    y: int
    w: int = Field(ge=0)
    h: int = Field(ge=0)
    conf: int = 0


class Window(BaseModel):
    id: str = Field(pattern=r"^\d{1,12}$")
    title: str = Field(max_length=200)
    x: int
    y: int
    w: int = Field(ge=0)
    h: int = Field(ge=0)


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    @property
    def right(self) -> int:
        return self.x + self.w


@dataclass(frozen=True)
class Line:
    text: str
    box: Box
    words: tuple[Word, ...]


def _norm(text: str) -> str:
    return re.sub(r"[^\w@.+-]+", " ", text.lower()).strip()


class Look(BaseModel):
    """The screen at one moment: its size, its windows, and the words on it."""

    screen: tuple[int, int] = (0, 0)
    windows: list[Window] = Field(default_factory=list, max_length=80)
    words: list[Word] = Field(default_factory=list, max_length=3000)

    def lines(self) -> list[Line]:
        """The words put together into lines, as a person reads them (left to right, top to bottom).

        Two words belong to one line when they sit at the same height and the gap between
        them is not wider than a letter. Buttons side by side stay apart.
        """
        rows: list[list[Word]] = []
        for word in sorted(self.words, key=lambda w: w.y + w.h / 2):
            first = rows[-1][0] if rows else None
            if first is not None and abs((first.y + first.h / 2) - (word.y + word.h / 2)) <= max(first.h, word.h, 1) * 0.5:
                rows[-1].append(word)
            else:
                rows.append([word])
        lines: list[list[Word]] = []
        for row in rows:
            row.sort(key=lambda w: w.x)
            current = [row[0]]
            for word in row[1:]:
                last = current[-1]
                if word.x - (last.x + last.w) <= max(last.h, word.h, 1) * 0.9:
                    current.append(word)
                else:
                    lines.append(current)
                    current = [word]
            lines.append(current)
        found = []
        for words in lines:
            x, y = min(w.x for w in words), min(w.y for w in words)
            right, bottom = max(w.x + w.w for w in words), max(w.y + w.h for w in words)
            found.append(Line(" ".join(w.text for w in words), Box(x, y, right - x, bottom - y), tuple(words)))
        return sorted(found, key=lambda line: (line.box.y // 8, line.box.x))

    def text(self) -> str:
        return "\n".join(line.text for line in self.lines())

    def find(self, wanted: str) -> Box | None:
        """Where a text is on the screen: a whole line first, then a run of words inside a line."""
        target = _norm(wanted)
        if not target:
            return None
        lines = self.lines()
        for line in lines:
            if _norm(line.text) == target:
                return line.box
        parts = target.split()
        for line in lines:
            words = [_norm(w.text) for w in line.words]
            for start in range(len(words) - len(parts) + 1):
                if words[start:start + len(parts)] == parts:
                    chosen = line.words[start:start + len(parts)]
                    x, y = chosen[0].x, min(w.y for w in chosen)
                    right, bottom = chosen[-1].x + chosen[-1].w, max(w.y + w.h for w in chosen)
                    return Box(x, y, right - x, bottom - y)
        return None

    def main_window(self) -> Window | None:
        """The biggest window: the main window of the app."""
        return max(self.windows, key=lambda w: w.w * w.h, default=None)

    def window_text(self, window: Window) -> str:
        """The words inside a window."""
        inside = [line.text for line in self.lines()
                  if window.x <= line.box.x and line.box.right <= window.x + window.w + 4
                  and window.y - 30 <= line.box.y and line.box.y + line.box.h <= window.y + window.h + 4]
        return " ".join(inside)


def parse_look(raw: bytes) -> Look:
    try:
        return Look.model_validate_json(raw)
    except ValidationError as err:
        raise LabError(f"The test machine sent a screen that cannot be read ({err.error_count()} problems).") from err


class Machine:
    """A fresh machine of a template with one app file in it. Use it with `with`.

    On exit the machine is deleted, whatever happened in it.
    """

    def __init__(self, docker: Docker, template: Template, app: Path, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.docker = docker
        self.template = template
        self.app = app
        self.name = machine_name(template)
        self.container = ""
        self._sleep = sleep
        self.started_s = 0.0

    def __enter__(self) -> Machine:
        self.container = self.docker.start(run_args(self.template, self.name))
        try:
            self.helper("ready", timeout=30)
            self.docker.put(self.container, APP_FOLDER, {self.app.name: self.app})
            inside = f"{APP_FOLDER}/{self.app.name}"
            if self.app.name.lower().endswith(".deb"):
                self.docker.exec(self.container, "qa-screen", "install", inside, user="root", timeout=600)
            started = time.monotonic()
            self.helper("start", self.template.name, inside, timeout=60)
            self.started_s = time.monotonic() - started
        except BaseException:
            self.docker.remove(self.container)
            raise
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, trace: TracebackType | None) -> None:
        if self.container:
            self.docker.remove(self.container)

    # ------------------------------------------------------------------ eyes

    def helper(self, *args: str, timeout: float = 60) -> bytes:
        return self.docker.exec(self.container, "qa-screen", *args, timeout=timeout)

    def windows(self) -> Look:
        return parse_look(self.helper("windows", timeout=30))

    def look(self) -> Look:
        return parse_look(self.helper("look", timeout=180))

    def picture(self) -> bytes:
        try:
            data = self.helper("shot", timeout=60)
        except LabError:
            return b""
        return data if data.startswith(b"\xff\xd8") else b""

    def wait_for_window(self, seconds: float) -> Look | None:
        """The screen once the app shows a window, or None when it shows none in time."""
        deadline = time.monotonic() + seconds
        while True:
            look = self.windows()
            if look.windows:
                self._sleep(1.5)  # let it draw its content
                return self.look()
            if time.monotonic() >= deadline or not self.alive():
                return None
            self._sleep(0.5)

    def alive(self) -> bool:
        return self.helper("alive", timeout=20).strip() == b"yes"

    def running(self, look: Look) -> bool:
        """The app still runs: its process is there, or it still shows a window (a launcher may have ended)."""
        return self.alive() or bool(look.windows)

    def log(self) -> str:
        try:
            raw = self.helper("log", timeout=20)
        except LabError:
            return ""
        lines = [line for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
        return "\n".join(lines[-15:])

    # ----------------------------------------------------------------- hands

    def click(self, x: int, y: int) -> None:
        width, height = self.template.width, self.template.height
        self.helper("click", str(min(max(x, 0), width - 1)), str(min(max(y, 0), height - 1)))
        self._sleep(0.8)

    def type(self, text: str) -> None:
        self.helper("type", text[:2000], timeout=180)
        self._sleep(0.4)

    def key(self, keys: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_+]{1,40}", keys):
            raise LabError(f"The keys {keys!r} cannot be pressed.")
        self.helper("key", keys)
        self._sleep(0.6)

    def close(self, window: Window) -> None:
        self.helper("close", window.id)
        self._sleep(2.5)
