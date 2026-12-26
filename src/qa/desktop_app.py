"""QA Bot as a Windows program: its own window, no browser to open and no command to type.

The program starts the hub inside itself and shows its pages in a window of its own
(WebView2, a part of Windows). The window logs itself in with a key that works once and
that never leaves this process. All data stays where "qa hub serve" keeps it (qa.paths),
so the projects are the same in both.

* One QA Bot for one data folder: a second start brings the first window to the front.
* A hub that already runs on this computer ("qa hub serve") is used as it is: two hubs on
  one data folder would stop each other's runs.
* When the window is closed while a test runs, or while a project has a daily run, QA Bot
  goes on next to the clock. Otherwise closing the window ends it.

"QA Bot.exe" is made from this file, see packaging/windows. The window library (pywebview)
is needed only there; "qa" itself does not use it.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import http.client
import os
import socket
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from qa.hub import DEFAULT_PORT, Hub, make_server
from qa.paths import QaPaths, default_paths
from qa.studio.db import Studio

NAME = "QA Bot"
PORTS = 20  # so many ports are tried, from the first one on
MODELS = ("qwen2.5:3b",)  # the local models that QA Bot knows to work well, the best one first
LOG_BYTES = 1_000_000
BACKGROUND = "#ffffff"
_NO_WEBVIEW = ("QA Bot needs the Microsoft Edge WebView2 Runtime to show its window. It is a part of Windows 11.\n\n"
               "Install it from Microsoft (search for \"WebView2 Runtime\"), then start QA Bot again.")


# ---- the hub ---------------------------------------------------------------


def who_listens(port: int, timeout: float = 2.0) -> str:
    """"hub": a hub of QA Bot answers there, "other": another program does, "": nobody."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            pass
    except OSError:
        return ""
    talk = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        talk.request("HEAD", "/login")
        return "hub" if (talk.getresponse().getheader("Server") or "").startswith("qa-hub") else "other"
    except (OSError, http.client.HTTPException):
        return "other"
    finally:
        talk.close()


def local_model(environ: dict[str, str] | None = None) -> str:
    """A model that Ollama has on this computer, or "". Only the folder is looked at, so Ollama may start later."""
    env = os.environ if environ is None else environ
    root = Path(env["OLLAMA_MODELS"]) if env.get("OLLAMA_MODELS") else Path.home() / ".ollama" / "models"
    for model in MODELS:
        name, tag = model.split(":")
        if (root / "manifests" / "registry.ollama.ai" / "library" / name / tag).is_file():
            return model
    return ""


class Place:
    """The hub that the window shows: one that this program started, or one that ran already."""

    def __init__(self, url: str, hub: Hub | None = None, server: ThreadingHTTPServer | None = None) -> None:
        self.url = url
        self.hub = hub
        self._server = server

    @property
    def first_page(self) -> str:
        return self.url + (self.hub.open_door() if self.hub is not None else "/")

    def busy(self) -> bool:
        """A test runs, or an app is being read."""
        return self.hub is not None and is_busy(self.hub.studio)

    def stay(self) -> str:
        """Why QA Bot goes on when its window is closed. "": it ends."""
        if self.hub is None:
            return ""
        if self.busy():
            return "A test is still running. QA Bot goes on here."
        if any(project.run_at for project in self.hub.studio.projects()):
            return "QA Bot stays here for the daily runs."
        return ""

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def is_busy(studio: Studio) -> bool:
    return (any(project.state in ("exploring", "planning") for project in studio.projects())
            or any(run.state in ("queued", "running") for run in studio.runs(limit=20)))


def open_place(paths: QaPaths, port: int = DEFAULT_PORT, *, share: bool = True, model: str = "") -> Place:
    """Start the hub, or find the one that runs. share=False: never use a running one (it has other data)."""
    for number in range(port, port + PORTS):
        found = who_listens(number)
        if found == "hub" and share:
            return Place(f"http://127.0.0.1:{number}")
        if found:
            continue
        hub = Hub(paths.ensure(), number, model=model)
        try:
            server = make_server(hub)
        except OSError:
            continue  # taken since the look above, or kept by Windows
        hub.schedule.start()
        threading.Thread(target=server.serve_forever, name="hub", daemon=True).start()
        return Place(f"http://127.0.0.1:{number}", hub, server)
    raise OSError(f"No free port between {port} and {port + PORTS - 1}.")


def is_own(url: str, base: str) -> bool:
    """The address is a page of this hub. Everything else belongs into the browser of the user."""
    try:
        there, here = urlsplit(url), urlsplit(base)
        return (there.scheme, there.hostname, there.port) == (here.scheme, here.hostname, here.port)
    except ValueError:
        return False


def open_outside(url: str) -> None:
    if urlsplit(url).scheme in ("http", "https"):  # never a file or a program
        webbrowser.open(url)


# ---- the process -----------------------------------------------------------


def quiet_children() -> None:
    """A program without a console: the tools it starts (git, adb, docker) must not open black windows."""
    if os.name != "nt":
        return
    own = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS
    first = subprocess.Popen.__init__

    def start(self: Any, *args: Any, creationflags: int = 0, **named: Any) -> None:
        if not creationflags & own:
            creationflags |= subprocess.CREATE_NO_WINDOW
        first(self, *args, creationflags=creationflags, **named)

    subprocess.Popen.__init__ = start  # type: ignore[method-assign]


def write_log(paths: QaPaths) -> None:
    """A program without a console has no place for messages: they go to app.log in the data folder."""
    log = paths.home / "app.log"
    try:
        mode = "w" if log.is_file() and log.stat().st_size > LOG_BYTES else "a"
        sys.stdout = sys.stderr = open(log, mode, encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115
    except OSError:
        pass


def find_tools(paths: QaPaths) -> None:
    """The scanners in the data folder are found without a change of the PATH of Windows."""
    folders = [str(folder) for folder in sorted((paths.home / "scanners").glob("*")) if folder.is_dir()]
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), *folders])


def say(text: str, *, ask: bool = False) -> bool:
    """A message box. ask: with Yes and No; True means yes."""
    yes_no, warning, information, front = 0x4, 0x30, 0x40, 0x10000
    answer = ctypes.windll.user32.MessageBoxW(None, text, NAME, front | (yes_no | warning if ask else information))
    return bool(answer == 6)


class Single:
    """One QA Bot for one data folder. A later start sends "show" or "quit" to the first one."""

    def __init__(self, home: Path) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.restype = kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CreateEventW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        self._kernel = kernel
        key = hashlib.sha256(os.path.normcase(str(home)).encode("utf-8")).hexdigest()[:16]
        self._mutex_name = f"Local\\QABot-{key}"
        self._events = {word: kernel.CreateEventW(None, 0, 0, f"Local\\QABot-{key}-{word}") for word in ("show", "quit")}
        self._mutex: int | None = None

    def first(self) -> bool:
        mutex = self._kernel.CreateMutexW(None, 0, self._mutex_name)
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            self._kernel.CloseHandle(mutex)
            return False
        self._mutex = mutex
        return True

    def send(self, word: str) -> None:
        self._kernel.SetEvent(self._events[word])

    def listen(self, word: str, action: Callable[[], None]) -> None:
        def wait() -> None:
            while self._kernel.WaitForSingleObject(self._events[word], 0xFFFFFFFF) == 0:
                action()

        threading.Thread(target=wait, name=f"on-{word}", daemon=True).start()


def quit_running(home: Path, wait_s: float = 60.0) -> int:
    """For the Setup program: end the QA Bot that runs. 0: none runs any more."""
    single, pause = Single(home), threading.Event()
    if single.first():
        return 0
    single.send("quit")
    for _ in range(int(wait_s * 4)):
        pause.wait(0.25)
        if Single(home).first():
            return 0
    return 1


# ---- the window ------------------------------------------------------------


def _webview_is_there() -> bool:
    import winreg

    key = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, folder in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
                         (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(root, rf"{folder}\{key}") as found:
                if winreg.QueryValueEx(found, "pv")[0] not in ("", "0.0.0.0"):  # noqa: S104 - a version, not an address
                    return True
        except OSError:
            continue
    return False


class Window:
    """The window of QA Bot and its icon next to the clock."""

    def __init__(self, place: Place, single: Single, folder: Path, *, hidden: bool = False) -> None:
        import webview

        self._webview = webview
        self._place = place
        self._folder = folder
        self._leaving = False
        self._asking = threading.Lock()
        self._told = hidden
        self._tray: Any = None
        self._own_pages()
        webview.settings["ALLOW_DOWNLOADS"] = True  # the Excel files; Windows asks where to save
        webview.settings["ALLOW_FILE_URLS"] = False
        self.main = webview.create_window(NAME, place.first_page, width=1320, height=860, min_size=(420, 560), hidden=hidden,
                                          text_select=True, zoomable=True, background_color=BACKGROUND)
        self.main.events.closing += self._closing
        self.main.events.closed += self._closed
        self.main.events.shown += self._add_tray
        single.listen("show", self.show)
        single.listen("quit", self.leave)

    def run(self) -> None:
        """Show the window. This returns when QA Bot is to end."""
        self._webview.start(gui="edgechromium", private_mode=False, storage_path=str(self._folder))

    def show(self) -> None:
        self.main.show()
        if self.main.native is not None and str(self.main.native.WindowState) == "Minimized":
            self.main.restore()

    def leave(self) -> None:
        """End QA Bot. A test that runs would be cut off, so that is asked first."""
        if not self._asking.acquire(blocking=False):
            return  # the question is open already
        try:
            if self._place.busy() and not say("A test is still running. End QA Bot and stop the test?", ask=True):
                return
            self._leaving = True
            self.main.destroy()
        finally:
            self._asking.release()

    # The methods below are called by the window library.

    def _closing(self) -> bool:
        shutting_down = bool(ctypes.windll.user32.GetSystemMetrics(0x2000))  # SM_SHUTTINGDOWN
        why = "" if self._leaving or shutting_down else self._place.stay()
        if not why:
            return True
        self.main.hide()
        if self._tray is not None and not self._told:
            self._told = True
            self._tray.ShowBalloonTip(8000, NAME, why, self._tip_icon)
        return False

    def _closed(self) -> None:
        if self._tray is not None:
            self._tray.Visible = False
        for other in list(self._webview.windows):  # the windows with a picture
            if other is not self.main:
                other.destroy()

    def _add_tray(self) -> None:
        import System.Windows.Forms as forms
        from System import Action

        def add() -> None:
            menu = forms.ContextMenuStrip()
            menu.Items.Add("Open QA Bot").Click += lambda *_: self.show()
            menu.Items.Add("End QA Bot").Click += lambda *_: threading.Thread(target=self.leave, daemon=True).start()
            tray = forms.NotifyIcon()
            tray.Icon, tray.Text, tray.ContextMenuStrip = self.main.native.Icon, NAME, menu
            tray.MouseClick += lambda _sender, event: self.show() if event.Button == forms.MouseButtons.Left else None
            tray.BalloonTipClicked += lambda *_: self.show()
            tray.Visible = True
            self._tip_icon = getattr(forms.ToolTipIcon, "None")
            self._tray = tray

        if self._tray is None:
            self.main.native.Invoke(Action(add))

    def _own_pages(self) -> None:
        """Pages of the hub open in windows of QA Bot, every other address in the browser of the user."""
        from webview.platforms.edgechromium import EdgeChrome

        base, webview, ready = self._place.url, self._webview, EdgeChrome.on_webview_ready

        def new_window(_view: Any, _sender: Any, args: Any) -> None:
            args.Handled = True
            url = str(args.Uri)
            if not is_own(url, base):
                open_outside(url)
                return
            threading.Thread(target=lambda: webview.create_window(NAME, url, width=1200, height=820, background_color=BACKGROUND,
                                                                  text_select=True, zoomable=True), daemon=True).start()

        def navigate(_sender: Any, args: Any) -> None:
            url = str(args.Uri)
            if urlsplit(url).scheme in ("http", "https") and not is_own(url, base):
                args.Cancel = True
                open_outside(url)

        def menu(_sender: Any, args: Any) -> None:
            # The right button gives copy and paste, and not the menu of a browser.
            target = args.ContextMenuTarget
            args.Handled = not (target.IsEditable or target.HasSelection)

        def on_ready(view: Any, sender: Any, args: Any) -> None:
            ready(view, sender, args)
            if args.IsSuccess:
                core = sender.CoreWebView2
                core.Settings.AreBrowserAcceleratorKeysEnabled = True  # Ctrl+F, Ctrl+P, F5, Alt+Left
                core.Settings.AreDefaultContextMenusEnabled = True
                core.NavigationStarting += navigate
                core.ContextMenuRequested += menu

        EdgeChrome.on_new_window_request = new_window
        EdgeChrome.on_webview_ready = on_ready


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=NAME)
    parser.add_argument("--hidden", action="store_true", help="start next to the clock, without a window")
    parser.add_argument("--quit", action="store_true", help="end the QA Bot that runs")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    options = parser.parse_args(argv)
    paths = default_paths()
    if options.quit:
        return quit_running(paths.home)
    single = Single(paths.home)
    if not single.first():
        single.send("show")
        return 0
    paths.ensure()
    write_log(paths)
    ctypes.windll.kernel32.SetDllDirectoryW(None)  # programs that QA Bot starts must not load its own libraries
    quiet_children()
    find_tools(paths)
    if not _webview_is_there():
        say(_NO_WEBVIEW)
        return 1
    try:
        place = open_place(paths, options.port, share="QA_HOME" not in os.environ, model=local_model())
    except Exception as err:  # noqa: BLE001 - without a console, a message box is the only way to say it
        print(f"QA Bot could not start: {type(err).__name__}: {err}", file=sys.stderr)
        say(f"QA Bot could not start.\n\n{err}")
        return 1
    try:
        Window(place, single, paths.home / "window", hidden=options.hidden).run()
    finally:
        place.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
