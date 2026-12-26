"""The test lab (Docker test machines) and the desktop QA engineer.

Most tests use a fake Docker or a fake machine, so they run everywhere. The last test
runs the real thing: the Linux test machine in Docker with tests/desktop_app.py, an app
with two known faults. It runs when Docker works and the machine is built (or when
QA_LAB_BUILD=1 lets the test build it).
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from qa import upload
from qa.lab.docker import Docker, LabError
from qa.lab.machines import LABEL, TEMPLATES, Lab, run_args, template_for
from qa.lab.screen import Look, Window, Word, parse_look
from qa.studio.db import Studio
from qa.studio.desktop import DesktopRunner, buttons, desktop_cases, fields
from qa.studio.worker import Worker

HERE = Path(__file__).parent


# ---- Docker and the machine templates ------------------------------------------


class FakeDocker:
    """Answers like the docker command line, and keeps every call."""

    def __init__(self, *, images: set[str] | None = None, server: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.data: list[bytes | None] = []
        self.images = images or set()
        self.server = server

    def __call__(self, args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        self.calls.append(args[1:])
        self.data.append(data)
        command = args[1:]
        if command[0] == "version":
            return (0, b"27.3.1|linux|amd64\n", b"") if self.server else (1, b"", b"Cannot connect to the Docker daemon")
        if command[0] == "info":
            return 0, b"6.6.87.2-microsoft-standard-WSL2|8|8243200000\n", b""
        if command[:2] == ["image", "inspect"]:
            return (0, b"sha256:1", b"") if command[-1] in self.images else (1, b"", b"No such image")
        if command[0] == "build":
            self.images.add(command[2])
            return 0, b"", b""
        if command[0] == "run" and "--detach" in command:
            return 0, b"c0ffee\n", b""
        if command[0] == "run":
            return 0, b"0\n", b""
        return 0, b"", b""


def test_a_machine_has_no_network_and_hard_limits() -> None:
    args = run_args(TEMPLATES["linux"], "qa-lab-linux-x")
    joined = " ".join(args)
    for part in ("--network none", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 512",
                 "--memory 2g", "--memory-swap 2g", "--cpus 2", f"--label {LABEL}", "--rm", "--init"):
        assert part in joined
    assert "--privileged" not in args and "-v" not in args and "--volume" not in args  # nothing of this machine is shared
    assert args[-1] == TEMPLATES["linux"].image and args[-1].startswith("qa-lab/linux:")


def test_the_kind_of_file_chooses_the_machine() -> None:
    assert template_for("Setup.EXE") is TEMPLATES["windows"] and template_for("tool.msi") is TEMPLATES["windows"]
    assert template_for("App-1.2.AppImage") is TEMPLATES["linux"] and template_for("app.deb") is TEMPLATES["linux"]
    assert template_for("contact.py") is TEMPLATES["linux"]
    assert template_for("photo.jpg") is None and template_for("archive.zip") is None


def test_the_check_says_why_docker_cannot_be_used() -> None:
    lab = Lab(Docker(FakeDocker(server=False), exe="docker"))
    found = lab.check()
    assert not found["server"] and "daemon" in found["why"] and found["images"] == {"linux": False, "windows": False}
    ready = Lab(Docker(FakeDocker(images={TEMPLATES["linux"].image}), exe="docker")).check()
    assert ready["server"]["version"] == "27.3.1" and ready["server"]["cpus"] == "8" and ready["images"]["linux"]
    assert ready["binder"] is False  # the fake kernel has no binder


def test_a_page_does_not_hang_while_docker_starts() -> None:
    fake = FakeDocker()

    def slow(args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        time.sleep(0.6)  # an engine that is starting answers slowly
        return fake(args, data, timeout)

    lab = Lab(Docker(slow, exe="docker"), wait_s=0.05)
    started = time.monotonic()
    first = lab.check()
    assert time.monotonic() - started < 0.5 and not first["server"] and "still asking" in first["why"]
    assert lab.check(fresh=True)["server"]["version"] == "27.3.1"  # the worker waits for the answer
    assert lab.check()["server"]  # and a page then gets it at once


def test_each_machine_is_a_stage_of_one_dockerfile() -> None:
    fake = FakeDocker(images={"qa-lab/windows:old"})
    said: list[str] = []
    lab = Lab(Docker(fake, exe="docker"))
    lab.ensure(TEMPLATES["windows"], said.append)
    lab.ensure(TEMPLATES["linux"], said.append)
    builds = [call for call in fake.calls if call[0] == "build"]
    assert builds == [["build", "--tag", TEMPLATES["windows"].image, "--target", "windows", builds[0][-1]],
                      ["build", "--tag", TEMPLATES["linux"].image, "--target", "linux", builds[1][-1]]]
    assert builds[0][-1].endswith(str(Path("images") / "desktop")) and "once" in said[0]
    lab.ensure(TEMPLATES["linux"], said.append)
    assert len([call for call in fake.calls if call[0] == "build"]) == 2  # built once


def test_a_build_that_the_network_stops_is_tried_again() -> None:
    fake = FakeDocker()
    failures = [b"E: Failed to fetch http://deb.debian.org/... Could not resolve 'deb.debian.org'"]

    def flaky(args: list[str], data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        if args[1] == "build" and failures:
            return 100, b"", failures.pop()
        return fake(args, data, timeout)

    said: list[str] = []
    paused: list[float] = []
    Lab(Docker(flaky, exe="docker"), sleep=paused.append).ensure(TEMPLATES["linux"], said.append)
    assert TEMPLATES["linux"].image in fake.images and paused == [20.0]
    assert "Could not resolve" in said[1] and "2 of 3" in said[1] and "is built" in said[2]


def test_a_new_version_of_the_machine_files_gets_a_new_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from qa.lab import machines

    (tmp_path / "desktop").mkdir()
    (tmp_path / "desktop" / "Dockerfile").write_bytes(b"FROM x\n")
    monkeypatch.setattr(machines, "IMAGES", tmp_path)
    machines._content.cache_clear()
    try:
        first = (TEMPLATES["linux"].image, TEMPLATES["windows"].image)
        assert first[0].split(":")[1] != first[1].split(":")[1]  # two stages, two tags
        (tmp_path / "desktop" / "Dockerfile").write_bytes(b"FROM x\r\n")  # only the line ends: the same machines
        machines._content.cache_clear()
        assert (TEMPLATES["linux"].image, TEMPLATES["windows"].image) == first
        (tmp_path / "desktop" / "Dockerfile").write_bytes(b"FROM y\n")
        machines._content.cache_clear()
        assert TEMPLATES["linux"].image != first[0] and TEMPLATES["windows"].image != first[1]
    finally:
        machines._content.cache_clear()


def test_files_go_into_the_machine_as_a_tar_stream(tmp_path: Path) -> None:
    app = tmp_path / "contact.py"
    app.write_bytes(b"print('hi')\n")
    fake = FakeDocker()
    Docker(fake, exe="docker").put("c0ffee", "/home/tester/app", {"contact.py": app})
    assert fake.calls[-1] == ["cp", "-", "c0ffee:/home/tester/app"]
    with tarfile.open(fileobj=io.BytesIO(fake.data[-1] or b"")) as tar:
        member = tar.getmember("contact.py")
        assert member.mode == 0o755 and member.uid == 1000 and tar.extractfile(member).read() == b"print('hi')\n"  # type: ignore[union-attr]


def test_a_failing_docker_call_says_what_docker_said() -> None:
    docker = Docker(lambda _a, _d, _t: (1, b"", b"Error: No such container: x"), exe="docker")
    with pytest.raises(LabError, match="No such container"):
        docker.run("exec", "x", "true")


# ---- reading the screen --------------------------------------------------------


def word(text: str, x: int, y: int, w: int | None = None, h: int = 20) -> Word:
    return Word(text=text, x=x, y=y, w=w if w is not None else 11 * len(text), h=h)


def test_words_become_lines_and_buttons_stay_apart() -> None:
    look = Look(screen=(1280, 800), words=[
        word("Log", 100, 50), word("in", 137, 51), word("with", 162, 49), word("email", 210, 50),
        word("Save", 120, 250), word("Clear", 260, 251), word("Help", 400, 249),
    ])
    assert [line.text for line in look.lines()] == ["Log in with email", "Save", "Clear", "Help"]
    assert look.find("log in") is not None and look.find("Help") is not None and look.find("Delete") is None
    assert look.find("Help").center == (422, 259)  # type: ignore[union-attr]


def test_the_machine_answer_is_checked() -> None:
    good = parse_look(json.dumps({"screen": [1280, 800], "windows": [{"id": "12", "title": "A", "x": 0, "y": 0, "w": 10, "h": 10}],
                                  "words": []}).encode())
    assert good.windows[0].title == "A"
    with pytest.raises(LabError):
        parse_look(json.dumps({"windows": [{"id": "1; rm -rf /", "title": "A", "x": 0, "y": 0, "w": 1, "h": 1}]}).encode())
    with pytest.raises(LabError):
        parse_look(json.dumps({"words": [{"text": "x", "x": 0, "y": 0, "w": 1, "h": 1}] * 3001}).encode())


# ---- a fake machine with the faults of tests/desktop_app.py ------------------------


WINDOW = Window(id="41943044", title="Contact book", x=60, y=60, w=640, h=360)
BUTTONS = {"Save": (120, 250), "Clear": (260, 250), "Help": (400, 250)}


class FakeMachine:
    started = 0

    def __init__(self, *, starts: bool = True, title: str = "Contact book") -> None:
        self.template = TEMPLATES["linux"]
        self.starts = starts
        self.title = title
        self.saved = self.crashed = self.closed = False
        self.typed = {"Name:": "", "Email:": ""}
        self.focus = ""
        FakeMachine.started += 1

    def __enter__(self) -> FakeMachine:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def windows(self) -> Look:
        shown = [] if (self.crashed or self.closed or not self.starts) else [WINDOW.model_copy(update={"title": self.title})]
        return Look(screen=(1280, 800), windows=shown)

    def look(self) -> Look:
        look = self.windows()
        if look.windows:
            look.words = [word("Contact", 70, 64), word("book", 155, 64), word("Name:", 80, 100), word("Email:", 80, 150),
                          *[word(text, x, y) for text, (x, y) in BUTTONS.items()]] + ([word("Saved.", 80, 200)] if self.saved else []) \
                + [word(text[:40], 200, y) for text, y in ((self.typed["Name:"], 100), (self.typed["Email:"], 150)) if text]
        return look

    def wait_for_window(self, _seconds: float) -> Look | None:
        return self.look() if self.starts else None

    def picture(self) -> bytes:
        return b"\xff\xd8 a picture"

    def alive(self) -> bool:
        return self.starts and not (self.crashed or self.closed)

    def running(self, look: Look) -> bool:
        return self.alive() or bool(look.windows)

    def log(self) -> str:
        return "Traceback: help is broken" if self.crashed else ""

    def click(self, x: int, y: int) -> None:
        self.focus = next((label for label, top in (("Name:", 100), ("Email:", 150)) if x > 150 and abs(y - top - 8) < 20), self.focus)
        for text, (bx, by) in BUTTONS.items():
            if bx <= x <= bx + 11 * len(text) and by <= y <= by + 20:
                self.saved = text == "Save" or (self.saved and text != "Clear")
                self.crashed = self.crashed or text == "Help"

    def type(self, text: str) -> None:
        if self.focus:
            self.typed[self.focus] += text.replace("m", "rn", 1)  # what the OCR makes of it

    def key(self, _keys: str) -> None:
        pass

    def close(self, _window: Window) -> None:
        self.closed = True


def desktop_project(tmp_path: Path, **machine: Any) -> tuple[Studio, Worker, int]:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, machine_factory=lambda _project: FakeMachine(**machine))  # type: ignore[arg-type, return-value]
    project = studio.add_project(name="Contact book", url="app:contact.py", description="", devices=["desktop"], may_change=True, kind="linux")
    worker._prepare(project.id)
    return studio, worker, project.id


def test_the_plan_of_a_desktop_app(tmp_path: Path) -> None:
    look = FakeMachine().look()
    assert buttons(look) == ["Save", "Clear", "Help"] and fields(look) == ["Name:", "Email:"]
    titles = [d.title for d in desktop_cases(look, "Contact book", TEMPLATES["linux"])]
    assert titles == [
        "Contact book starts and shows a window", "Contact book fits the screen", "Contact book keeps running for 15 seconds",
        "The window of Contact book has a title", "Click “Save”: Contact book keeps running", "Click “Clear”: Contact book keeps running",
        "Click “Help”: Contact book keeps running", "“Save” with every field empty is refused",
        "Every field takes text", "A very long text in Name: Contact book keeps running", "“Save” with valid data", "“Save” with a wrong email is refused",
        "Contact book closes with the close button",
    ]
    studio, _worker, project_id = desktop_project(tmp_path)
    assert studio.project(project_id).state == "ready" and len(studio.cases(project_id)) == 13
    assert (tmp_path / "shots" / "apps" / f"{project_id}.jpg").read_bytes().startswith(b"\xff\xd8")
    page = studio.pages(project_id)[0][2]
    assert page["buttons"] == ["Save", "Clear", "Help"] and page["title"] == "Contact book"


def test_a_field_whose_box_is_not_found_is_no_bug(tmp_path: Path) -> None:
    class Odd(FakeMachine):
        def click(self, x: int, y: int) -> None:
            super().click(x, y if y > 200 else 0)  # the boxes are somewhere else
    studio, _worker, project_id = desktop_project(tmp_path)
    for case in studio.cases(project_id):
        studio.update_case(case.id, enabled=case.title == "Every field takes text")
    run = studio.add_run(project_id, ["desktop"])
    DesktopRunner(studio, tmp_path / "shots", machine=lambda _p: Odd(), sleep=lambda _s: None).run(run.id)  # type: ignore[arg-type, return-value]
    assert studio.counts(run.id)["blocked"] == 1 and not studio.bugs(project_id)


def test_a_run_finds_exactly_the_faults(tmp_path: Path) -> None:
    studio, _worker, project_id = desktop_project(tmp_path)
    run = studio.add_run(project_id, ["desktop"])
    FakeMachine.started = 0
    DesktopRunner(studio, tmp_path / "shots", machine=lambda _p: FakeMachine(), sleep=lambda _s: None).run(run.id)  # type: ignore[arg-type, return-value]
    assert studio.run(run.id).state == "done"
    counts = studio.counts(run.id)
    assert counts["passed"] == 10 and counts["failed"] == 3
    assert FakeMachine.started == 13 + 3  # a new machine for every case, and for the second try of a failed one
    bugs = {b.title: b for b in studio.bugs(project_id)}
    assert set(bugs) == {"Click “Help”: Contact book stops (crash)", "“Save” with every field empty is accepted", "“Save” with a wrong email is accepted"}
    assert bugs["Click “Help”: Contact book stops (crash)"].severity == "high"
    assert "Saved." in bugs["“Save” with every field empty is accepted"].actual
    crash = studio.bug_result(bugs["Click “Help”: Contact book stops (crash)"].id)
    assert crash is not None and "Traceback" in "\n".join(crash.evidence["log"])
    assert [s.text for s in studio.steps(crash.id)][:2] == ["Start Contact book", "Click “Help”"]


def test_an_app_that_does_not_start_has_one_bug_and_blocks_the_rest(tmp_path: Path) -> None:
    studio, _worker, project_id = desktop_project(tmp_path, starts=False)
    assert len(studio.cases(project_id)) == 5  # no screen was read, so only the cases of every app
    run = studio.add_run(project_id, ["desktop"])
    DesktopRunner(studio, tmp_path / "shots", machine=lambda _p: FakeMachine(starts=False), sleep=lambda _s: None).run(run.id)  # type: ignore[arg-type, return-value]
    counts = studio.counts(run.id)
    assert counts["failed"] == 1 and counts["blocked"] == 4
    assert [b.title for b in studio.bugs(project_id)] == ["The app does not start: it shows no window"]


def test_a_window_with_the_default_title_is_a_bug(tmp_path: Path) -> None:
    studio, _worker, project_id = desktop_project(tmp_path, title="tk")
    run = studio.add_run(project_id, ["desktop"])
    DesktopRunner(studio, tmp_path / "shots", machine=lambda _p: FakeMachine(title="tk"), sleep=lambda _s: None).run(run.id)  # type: ignore[arg-type, return-value]
    assert "The window has no title" in [b.title for b in studio.bugs(project_id)]


def test_without_docker_a_desktop_project_says_why(tmp_path: Path) -> None:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, lab=Lab(Docker(FakeDocker(server=False), exe="docker")))
    project = studio.add_project(name="X", url="app:x.py", description="", devices=["desktop"], may_change=True, kind="linux")
    worker._prepare(project.id)
    assert studio.project(project.id).state == "failed" and "daemon" in studio.project(project.id).note


# ---- uploads -------------------------------------------------------------------------


def multipart(boundary: str, fields: dict[str, str], files: dict[str, tuple[str, bytes]]) -> bytes:
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{n}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
              + data + b"\r\n" for k, (n, data) in files.items()]
    return b"".join(parts) + f"--{boundary}--\r\n".encode()


@pytest.mark.parametrize("chunk", [5, 7, 64 * 1024])
def test_an_upload_is_written_to_disk_piece_by_piece(tmp_path: Path, chunk: int) -> None:
    content = b"MZ\x00\x01" + b"\r\n--almost-the-boundary\r\n" * 50 + bytes(range(256))
    body = multipart("XyZ123", {"csrf": "secret", "name": "My app"}, {"app": ("C:\\Users\\me\\Set up (1).exe", content)})
    fields, sent = upload.read_form(io.BytesIO(body), len(body), b"XyZ123", tmp_path, max_file=10**6, chunk=chunk)
    assert fields == {"csrf": "secret", "name": "My app"}
    assert sent is not None and sent[0] == "Set_up_1_.exe" and sent[1].read_bytes() == content and sent[1].parent == tmp_path


def test_an_upload_has_limits(tmp_path: Path) -> None:
    big = multipart("b", {}, {"app": ("a.exe", b"x" * 2000)})
    with pytest.raises(upload.UploadError, match="bigger"):
        upload.read_form(io.BytesIO(big), len(big), b"b", tmp_path, max_file=1000)
    two = multipart("b", {}, {"a": ("a.exe", b"1"), "b": ("b.exe", b"2")})
    with pytest.raises(upload.UploadError, match="one file"):
        upload.read_form(io.BytesIO(two), len(two), b"b", tmp_path, max_file=1000)
    cut = big[:300]
    with pytest.raises(upload.UploadError, match="too early"):
        upload.read_form(io.BytesIO(cut), len(cut), b"b", tmp_path, max_file=10**6)
    assert list(tmp_path.iterdir()) == []  # a refused upload leaves nothing behind


def test_the_hub_takes_an_app_file_only_from_a_logged_in_device(tmp_path: Path) -> None:
    from tests.test_hub import World

    world = World(tmp_path)
    try:
        boundary = uuid.uuid4().hex
        stranger = world.browser(logged_in=False)
        body = multipart(boundary, {"csrf": "x", "kind": "desktop"}, {"app": ("contact.py", b"print(1)\n")})
        status, _h, _t = stranger._send("POST", "/test/new", body, {"Content-Type": f"multipart/form-data; boundary={boundary}",
                                                                     "Origin": stranger.origin})
        assert status == 400 and not list(world.hub.uploads.glob("*"))
        owner = world.browser()
        csrf = owner.csrf("/test/new?kind=desktop")
        body = multipart(boundary, {"csrf": csrf, "kind": "desktop", "name": "Contacts"}, {"app": ("contact.py", (HERE / "desktop_app.py").read_bytes())})
        status, headers, _t = owner._send("POST", "/test/new", body, {"Content-Type": f"multipart/form-data; boundary={boundary}",
                                                                      "Origin": owner.origin})
        assert status == 303 and headers["location"].startswith("/p/"), status
        project = world.hub.studio.projects()[0]
        assert project.kind == "linux" and project.url == "app:contact.py" and project.name == "Contacts"
        assert (world.hub.paths.home / "studio" / "apps" / str(project.id) / "contact.py").read_bytes().startswith(b'"""A small desktop app')
        assert not list(world.hub.uploads.glob("*"))  # the upload was moved, nothing is left over
        # A plain form cannot point the hub at a file of this machine.
        status, _h, text = owner.post("/test/new", {"csrf": csrf, "kind": "desktop", "_upload": str(HERE / "desktop_app.py"),
                                                    "_upload_name": "x.py"})
        assert status == 200 and "Choose the file of your app" in text and len(world.hub.studio.projects()) == 1
    finally:
        world.stop()


# ---- the real thing: Docker ------------------------------------------------------


_LAB: dict[str, Any] = {}


def _docker_lab(machine: str) -> Lab | None:
    """The lab of this computer when Docker runs and the machine is built (or may be built)."""
    if "check" not in _LAB:
        lab = Lab()
        _LAB["lab"], _LAB["check"] = lab, lab.check(fresh=True)
    found = _LAB["check"]
    if not found["server"] or (not found["images"][machine] and os.environ.get("QA_LAB_BUILD") != "1"):
        return None
    return _LAB["lab"]  # type: ignore[no-any-return]


MINGW = """FROM debian:bookworm-slim
RUN apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install --yes --no-install-recommends gcc-mingw-w64-x86-64 \\
 && rm -rf /var/lib/apt/lists/*
"""


def build_windows_app(lab: Lab, folder: Path) -> Path:
    """tests/windows_app.c as a Windows program, made with mingw-w64 in a container (cached by Docker)."""
    docker = lab.docker
    docker.run("build", "--tag", "qa-test/mingw:1", "-", data=MINGW.encode(), timeout=1800)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "windows_app.c").write_bytes((HERE / "windows_app.c").read_bytes())
    container = docker.run("create", "qa-test/mingw:1", "x86_64-w64-mingw32-gcc", "-mwindows", "-O2", "-o", "/tmp/contact.exe",
                           "/tmp/windows_app.c").decode().strip()
    try:
        docker.put(container, "/tmp", {"windows_app.c": folder / "windows_app.c"})
        docker.run("start", "--attach", container, timeout=300)
        out = docker.run("cp", f"{container}:/tmp/contact.exe", "-", timeout=120)
    finally:
        docker.remove(container)
    with tarfile.open(fileobj=io.BytesIO(out)) as tar:
        member = tar.extractfile("contact.exe")
        assert member is not None
        exe = folder / "contact.exe"
        exe.write_bytes(member.read())
    assert exe.read_bytes()[:2] == b"MZ"
    return exe


def run_for_real(tmp_path: Path, lab: Lab, kind: str, app: Path) -> tuple[Studio, int, float]:
    lab.ensure(TEMPLATES[kind], print)
    target = tmp_path / "apps" / "1" / app.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(app.read_bytes())
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, lab=lab)
    project = studio.add_project(name="Contact book", url=f"app:{app.name}", description="", devices=["desktop"], may_change=True, kind=kind)
    started = time.monotonic()
    worker._prepare(project.id)
    assert studio.project(project.id).state == "ready", [e.text for e in studio.events(project_id=project.id)]
    page = studio.pages(project.id)[0][2]
    assert {"Save", "Clear", "Help"} <= set(page["buttons"]), page
    run = studio.add_run(project.id, ["desktop"])
    DesktopRunner(studio, tmp_path / "shots", machine=worker.machine).run(run.id)
    titles = sorted(b.title for b in studio.bugs(project.id))
    assert titles == ["Click “Help”: Contact book stops (crash)", "“Save” with a wrong email is accepted", "“Save” with every field empty is accepted"], \
        [(r.state, r.actual) for r in studio.results(run.id)]
    assert studio.counts(run.id)["passed"] == 10
    return studio, run.id, time.monotonic() - started


@pytest.mark.skipif(_docker_lab("linux") is None, reason="needs Docker and the Linux test machine (qa lab build linux, or QA_LAB_BUILD=1)")
def test_the_real_linux_machine_finds_the_two_faults(tmp_path: Path) -> None:
    lab = _docker_lab("linux")
    assert lab is not None
    _studio, _run, took = run_for_real(tmp_path, lab, "linux", HERE / "desktop_app.py")
    print(f"the real Linux run took {took:.0f} s")


@pytest.mark.skipif(_docker_lab("windows") is None, reason="needs Docker and the Windows test machine (qa lab build windows, or QA_LAB_BUILD=1)")
def test_the_real_windows_machine_finds_the_two_faults(tmp_path: Path) -> None:
    lab = _docker_lab("windows")
    assert lab is not None
    exe = build_windows_app(lab, tmp_path / "build")
    _studio, _run, took = run_for_real(tmp_path, lab, "windows", exe)
    print(f"the real Windows (Wine) run took {took:.0f} s")
