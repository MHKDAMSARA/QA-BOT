from __future__ import annotations

import os
import stat
from pathlib import Path
from xml.parsers import expat

from qa.models import CoverageFile

MAX_COVERAGE_BYTES = 200 * 1024 * 1024

_MAX_NUMBER_DIGITS = 12


class _Reader:
    def __init__(self) -> None:
        self.sources: list[str] = []
        self.files: dict[str, dict[int, bool]] = {}
        self._root_seen = False
        self._current: dict[int, bool] | None = None
        self._source_text: list[str] | None = None

    def doctype(self, _name: str, _system_id: str | None, _public_id: str | None, _subset: int) -> None:
        raise ValueError('The coverage file has a DOCTYPE. Such a file is not read.')

    def start(self, name: str, attrs: dict[str, str]) -> None:
        if not self._root_seen and name != 'coverage':
            raise ValueError('The file is not a Cobertura coverage file.')
        self._root_seen = True
        if name == 'source':
            self._source_text = []
        elif name == 'class':
            self._current = self.files.setdefault(_file_name(attrs), {})
        elif name == 'line' and self._current is not None:
            self._add_line(self._current, attrs)

    def end(self, name: str) -> None:
        if name == 'source' and self._source_text is not None:
            self.sources.append(''.join(self._source_text).strip())
            self._source_text = None
        elif name == 'class':
            self._current = None

    def text(self, data: str) -> None:
        if self._source_text is not None:
            self._source_text.append(data)

    def _add_line(self, lines: dict[int, bool], attrs: dict[str, str]) -> None:
        number = _to_number(attrs.get('number'))
        hits = _to_number(attrs.get('hits'))
        if number is None or number < 1 or hits is None:
            raise ValueError('The coverage file is not valid: a line has a bad number or a bad hits value.')
        lines[number] = lines.get(number, False) or hits > 0


def _file_name(attrs: dict[str, str]) -> str:
    name = attrs.get('filename', '')
    if not name:
        raise ValueError('The coverage file is not valid: a class has no file name.')
    return name


def _to_number(text: str | None) -> int | None:
    if text is None or not text.isascii() or not text.isdigit() or len(text) > _MAX_NUMBER_DIGITS:
        return None
    return int(text)


def _check_normal_file(path: Path) -> None:
    try:
        info = os.lstat(path)
    except OSError:
        raise ValueError('The coverage file cannot be read.') from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('The coverage file is not a normal file.')
    if info.st_size > MAX_COVERAGE_BYTES:
        raise ValueError('The coverage file is too large.')


def _read(path: Path) -> _Reader:
    _check_normal_file(path)
    reader = _Reader()
    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = reader.doctype
    parser.StartElementHandler = reader.start
    parser.EndElementHandler = reader.end
    parser.CharacterDataHandler = reader.text
    try:
        with path.open('rb') as handle:
            parser.ParseFile(handle)
    except expat.ExpatError as exc:
        raise ValueError(f'The coverage file is not valid XML (line {exc.lineno}).') from None
    except OSError:
        raise ValueError('The coverage file cannot be read.') from None
    return reader


def _inside_project(candidate: Path, root: Path) -> str | None:
    try:
        relative = Path(os.path.realpath(candidate)).relative_to(root)
    except (ValueError, OSError):
        return None
    if not relative.parts:
        return None
    return relative.as_posix()


def _project_path(file_name: str, sources: list[str], root: Path) -> str | None:
    name = file_name.replace('\\', '/')
    candidates = [root / source / name for source in sources] + [root / name]
    inside = [path for path in (_inside_project(c, root) for c in candidates) if path is not None]
    for path in inside:
        if (root / path).is_file():
            return path
    return inside[0] if inside else None


def _project_lines(path: Path, project_dir: Path) -> dict[str, dict[int, bool]]:
    reader = _read(path)
    root = Path(os.path.realpath(project_dir))
    merged: dict[str, dict[int, bool]] = {}
    for file_name, lines in reader.files.items():
        relative = _project_path(file_name, reader.sources, root)
        if relative is None:
            continue
        target = merged.setdefault(relative, {})
        for number, hit in lines.items():
            target[number] = target.get(number, False) or hit
    return merged


def parse_coverage_xml(path: Path, project_dir: Path) -> list[CoverageFile]:
    return [
        CoverageFile(path=relative, lines_valid=len(lines), lines_covered=sum(lines.values()))
        for relative, lines in sorted(_project_lines(path, project_dir).items())
    ]


def covered_lines(path: Path, project_dir: Path) -> dict[str, set[int]]:
    return {
        relative: {number for number, hit in lines.items() if hit}
        for relative, lines in _project_lines(path, project_dir).items()
    }
