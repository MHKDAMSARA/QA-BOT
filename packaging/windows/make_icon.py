"""Draw qa.ico, the mark of QA Bot, with a headless Edge. Only needed when the mark changes.

    python packaging/windows/make_icon.py
"""

from __future__ import annotations

import struct
import subprocess
import tempfile
from pathlib import Path

EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
SIZES = (16, 24, 32, 48, 64, 128, 256)
MARK = """<!doctype html><style>html,body{margin:0;overflow:hidden}svg{display:block;width:100vw;height:100vh}</style>
<svg viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="#1a56b0"/>
<path d="m9 16.6 4.7 4.7L23.2 11" fill="none" stroke="#fff" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/></svg>"""


def draw(size: int, folder: Path) -> bytes:
    page, picture = folder / "mark.html", folder / f"{size}.png"
    page.write_text(MARK, encoding="utf-8")
    # A window of Edge has a smallest size, so a small picture is a big window with a small scale.
    subprocess.run([str(EDGE), "--headless", "--disable-gpu", f"--user-data-dir={folder / 'profile'}", "--window-size=512,512",
                    f"--force-device-scale-factor={size / 512}", "--default-background-color=00000000", f"--screenshot={picture}",
                    page.as_uri()], check=True, capture_output=True, timeout=60)
    data = picture.read_bytes()
    if struct.unpack(">II", data[16:24]) != (size, size):
        raise SystemExit(f"The picture is not {size} pixels wide.")
    return data


def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        pictures = [draw(size, Path(folder)) for size in SIZES]
    head, body, at = struct.pack("<HHH", 0, 1, len(SIZES)), b"", 6 + 16 * len(SIZES)
    for size, data in zip(SIZES, pictures, strict=True):
        head += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), at + len(body))
        body += data
    target = Path(__file__).with_name("qa.ico")
    target.write_bytes(head + body)
    print(target)


if __name__ == "__main__":
    main()
