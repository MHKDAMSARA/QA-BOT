"""Make "QA Bot.exe" and its Setup file. Windows only.

    py -m venv <folder>\\venv
    <folder>\\venv\\Scripts\\python -m pip install -r packaging\\windows\\requirements.txt
    <folder>\\venv\\Scripts\\python packaging\\windows\\build.py <folder>\\out

The Setup file is made with the C# compiler of Windows itself (setup.cs), so no other tool is
needed. It is not signed: Windows may warn when it is opened on another computer.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
COMPILER = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"


def version() -> str:
    found = re.search(r'^version = "(\d+\.\d+\.\d+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    if found is None:
        raise SystemExit("pyproject.toml has no version like 1.2.3.")
    return found.group(1)


def version_file(folder: Path, number: str) -> Path:
    """What Windows shows under Properties, Details."""
    parts = tuple(int(part) for part in number.split(".")) + (0,)
    texts = {"FileDescription": "QA Bot", "ProductName": "QA Bot", "FileVersion": number, "ProductVersion": number,
             "OriginalFilename": "QA Bot.exe", "LegalCopyright": "MIT License"}
    rows = ", ".join(f"StringStruct({name!r}, {text!r})" for name, text in texts.items())
    target = folder / "version.txt"
    target.write_text(
        f"VSVersionInfo(ffi=FixedFileInfo(filevers={parts}, prodvers={parts}), kids=["
        f"StringFileInfo([StringTable('040904B0', [{rows}])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])",
        encoding="utf-8")
    return target


def compile_cs(target: Path, sources: list[Path], *more: str) -> None:
    subprocess.run([str(COMPILER), "/nologo", "/target:winexe", "/optimize+", "/codepage:65001", f"/out:{target}",
                    f"/win32icon:{HERE / 'qa.ico'}", f"/win32manifest:{HERE / 'setup.manifest'}", "/r:System.Windows.Forms.dll",
                    "/r:System.Drawing.dll", "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll", *more,
                    *[str(source) for source in sources]], check=True)


def make_setup(app: Path, out: Path, number: str) -> Path:
    """One file with the whole program in it. The program that removes it lies next to QA Bot.exe."""
    text = out / "version.cs"
    text.write_text(f'static partial class Setup {{ public const string Version = "{number}"; }}\n', encoding="utf-8")
    sources = [HERE / "setup.cs", text]
    compile_cs(app / "Uninstall.exe", sources, "/define:UNINSTALL")
    packed = out / "app.zip"
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as box:
        for file in sorted(app.rglob("*")):
            if file.is_file():
                box.write(file, file.relative_to(app).as_posix())
    target = out / f"QA-Bot-Setup-{number}.exe"
    compile_cs(target, sources, f"/resource:{packed},app.zip")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="Make QA Bot.exe and its Setup file.")
    parser.add_argument("out", type=Path, help="a folder outside of the repository")
    out, number = parser.parse_args().out.resolve(), version()
    out.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "QA_VERSION_FILE": str(version_file(out, number))}
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(out / "app"),
                    "--workpath", str(out / "work"), str(HERE / "qa-bot.spec")], check=True, env=env, cwd=out)
    print(make_setup(out / "app" / "QA Bot", out, number))


if __name__ == "__main__":
    main()
