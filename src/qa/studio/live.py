"""What a run shows live: the newest picture of the screen, where QA Bot clicks, what it does.

The runner puts pictures in (from the screencast of the browser, or from the test
machine a few times a second); the hub hands the newest one to the live page. Only the
newest picture of each run is kept, in memory: a picture of every step is saved on disk
by the runner anyway.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

MAX_FRAME = 6 * 1024 * 1024  # a bigger picture is not kept (a phone screen as PNG can be a few MB)


@dataclass
class Live:
    seq: int = 0
    jpeg: bytes = b""
    url: str = ""
    doing: str = ""  # the step in words, for example: Type “Test User” in Name
    point: tuple[float, float] | None = None  # the last click, as a part of the width and the height (0..1)
    point_seq: int = 0
    at: float = field(default_factory=time.monotonic)

    def state(self) -> dict[str, Any]:
        return {"frame": self.seq, "url": self.url, "doing": self.doing,
                "point": list(self.point) if self.point else None, "point_seq": self.point_seq}


class LiveScreen:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[int, Live] = {}
        self._ended: set[int] = set()

    def _live(self, run_id: int) -> Live:
        if run_id in self._ended:
            return Live()  # a late picture of a run that is over: thrown away
        return self._runs.setdefault(run_id, Live())

    def begin(self, run_id: int) -> None:
        """A run starts (a new run can get the id of a deleted one)."""
        with self._lock:
            self._ended.discard(run_id)
            self._runs.pop(run_id, None)

    def frame(self, run_id: int, jpeg: bytes) -> None:
        if not (jpeg.startswith(b"\xff\xd8") or jpeg.startswith(b"\x89PNG")) or len(jpeg) > MAX_FRAME:
            return
        with self._lock:
            live = self._live(run_id)
            live.jpeg, live.seq, live.at = jpeg, live.seq + 1, time.monotonic()

    def address(self, run_id: int, url: str) -> None:
        with self._lock:
            self._live(run_id).url = url[:500]

    def doing(self, run_id: int, text: str) -> None:
        with self._lock:
            self._live(run_id).doing = text[:300]

    def click(self, run_id: int, x: float, y: float, width: float, height: float) -> None:
        if width <= 0 or height <= 0:
            return
        with self._lock:
            live = self._live(run_id)
            live.point = (min(max(x / width, 0.0), 1.0), min(max(y / height, 0.0), 1.0))
            live.point_seq += 1

    def new_case(self, run_id: int) -> None:
        """A new case starts: the pointer of the last one goes away."""
        with self._lock:
            live = self._live(run_id)
            live.point = None
            live.point_seq += 1

    def get(self, run_id: int) -> Live | None:
        with self._lock:
            return self._runs.get(run_id)

    def end(self, run_id: int) -> None:
        with self._lock:
            self._runs.pop(run_id, None)
            self._ended.add(run_id)
            if len(self._ended) > 10000:
                self._ended = set(sorted(self._ended)[-1000:])
