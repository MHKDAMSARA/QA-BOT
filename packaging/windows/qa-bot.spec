# PyInstaller: "QA Bot.exe" with everything it needs in one folder.
# QA_VERSION_FILE names the file with what Windows shows under Properties, Details.
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

here = Path(SPECPATH)
source = here.parents[1] / "src"
# The files of the package that are not Python: the intro video and the files of the test machines.
data = [(str(path), str(path.parent.relative_to(source))) for path in (source / "qa").rglob("*")
        if path.is_file() and path.suffix not in (".py", ".pyc")]

made = Analysis([str(here / "start.py")], pathex=[str(source)], datas=data, hiddenimports=collect_submodules("qa"),
                excludes=["tkinter", "pytest", "PIL", "setuptools"])
exe = EXE(PYZ(made.pure), made.scripts, exclude_binaries=True, name="QA Bot", console=False, icon=str(here / "qa.ico"),
          version=os.environ["QA_VERSION_FILE"], upx=False)
COLLECT(exe, made.binaries, made.datas, name="QA Bot", upx=False)
