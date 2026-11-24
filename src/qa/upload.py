"""Reading a posted form with one file in it (multipart/form-data).

The file goes straight to a new file on disk, piece by piece, so a big upload never sits
in memory. The parts of the form are read strictly: a few text fields with a size limit,
at most one file, and an error for anything else.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import BinaryIO

CHUNK = 64 * 1024


class UploadError(Exception):
    """The upload cannot be read."""


def boundary_of(content_type: str) -> bytes | None:
    match = re.search(r'boundary=(?:"([^"]{1,70})"|([^\s;"]{1,70}))', content_type, re.I)
    if not match:
        return None
    return (match[1] or match[2]).encode("latin-1")


def safe_name(name: str) -> str:
    """The file name without folders, with only plain letters, digits, dots, dashes and underscores."""
    base = re.split(r"[\\/]", name)[-1]
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")[:100]
    return clean or "app"


def read_form(stream: BinaryIO, length: int, boundary: bytes, folder: Path, *, max_file: int,
              max_fields: int = 40, max_field_bytes: int = 64 * 1024,
              chunk: int = CHUNK) -> tuple[dict[str, str], tuple[str, Path] | None]:
    """(the text fields, (the file's name, where it was written) or None)."""
    remaining = length

    def more() -> bytes:
        nonlocal remaining
        if remaining <= 0:
            raise UploadError("The upload ended too early.")
        data = stream.read(min(chunk, remaining))
        if not data:
            raise UploadError("The upload ended too early.")
        remaining -= len(data)
        return data

    delimiter = b"--" + boundary
    after = b"\r\n" + delimiter
    buffer = b""
    while True:  # the text before the first part
        index = buffer.find(delimiter)
        if index >= 0:
            buffer = buffer[index + len(delimiter):]
            break
        if len(buffer) > 4096:
            raise UploadError("The upload does not start like a form.")
        buffer += more()

    fields: dict[str, str] = {}
    upload: tuple[str, Path] | None = None
    written: Path | None = None
    try:
        while True:
            while len(buffer) < 2:
                buffer += more()
            if buffer.startswith(b"--"):
                break  # the end of the form
            if not buffer.startswith(b"\r\n"):
                raise UploadError("The form is broken.")
            buffer = buffer[2:]
            while b"\r\n\r\n" not in buffer:
                if len(buffer) > 16 * 1024:
                    raise UploadError("A part of the form has too long a head.")
                buffer += more()
            head, buffer = buffer.split(b"\r\n\r\n", 1)
            disposition = next((line for line in head.decode("utf-8", "replace").split("\r\n")
                                if line.lower().startswith("content-disposition:")), "")
            name_match = re.search(r'\bname="([^"]{1,100})"', disposition)
            file_match = re.search(r'\bfilename="([^"]{0,300})"', disposition)
            if not name_match:
                raise UploadError("A part of the form has no name.")
            name = name_match[1]
            sink: bytearray | None = None
            handle = None
            if file_match is not None and file_match[1]:
                if upload is not None:
                    raise UploadError("Only one file can be sent.")
                written = folder / f"upload-{uuid.uuid4().hex}.part"
                folder.mkdir(parents=True, exist_ok=True)
                handle = written.open("wb")
                upload = (safe_name(file_match[1]), written)
            elif file_match is None:
                if len(fields) >= max_fields:
                    raise UploadError("The form has too many fields.")
                sink = bytearray()
            size = 0
            try:
                while True:
                    index = buffer.find(after)
                    piece, done = (buffer[:index], True) if index >= 0 else (buffer[: max(0, len(buffer) - len(after) + 1)], False)
                    size += len(piece)
                    if handle is not None:
                        if size > max_file:
                            raise UploadError(f"The file is bigger than {max_file // 1024**2} MB.")
                        handle.write(piece)
                    elif sink is not None:
                        if size > max_field_bytes:
                            raise UploadError("A field of the form is too long.")
                        sink += piece
                    if done:
                        buffer = buffer[index + len(after):]
                        break
                    buffer = buffer[len(piece):] + more()
            finally:
                if handle is not None:
                    handle.close()
            if sink is not None:
                try:
                    fields[name] = sink.decode("utf-8")
                except UnicodeDecodeError as err:
                    raise UploadError("A field of the form is not text.") from err
    except BaseException:
        if written is not None:
            written.unlink(missing_ok=True)
        raise
    while remaining > 0:  # the few bytes after the end of the form
        data = stream.read(min(chunk, remaining))
        if not data:
            break
        remaining -= len(data)
    return fields, upload
