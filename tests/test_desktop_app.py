"""Tests for QA Bot as a Windows program: the hub inside it, the login of its window, when it stays."""

from __future__ import annotations

import http.client
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from qa import desktop_app
from qa.desktop_app import Place, find_tools, is_own, local_model, open_outside, open_place, who_listens
from qa.hub import Hub, make_server
from qa.paths import QaPaths
from tests.test_hub import _free_port


@pytest.fixture
def place(tmp_path: Path) -> Iterator[Place]:
    made = open_place(QaPaths(tmp_path / "home"), _free_port())
    yield made
    made.stop()


def _get(url: str, cookie: str = "", method: str = "GET") -> tuple[int, str, str]:
    parts = urlsplit(url)
    talk = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=10)
    talk.request(method, f"{parts.path}?{parts.query}", headers={"Cookie": cookie} if cookie else {})
    answer = talk.getresponse()
    answer.read()
    talk.close()
    return answer.status, answer.getheader("Location") or "", (answer.getheader("Set-Cookie") or "").split(";")[0]


def test_the_window_logs_itself_in_once(place: Place) -> None:
    page = place.first_page
    status, where, cookie = _get(page)
    assert (status, where) == (303, "/") and cookie
    assert _get(place.url + "/", cookie)[0] == 200
    assert _get(page) == (303, "/login", "")  # the key is used up


def test_only_the_newest_key_opens_the_door(place: Place) -> None:
    old, new = place.first_page, place.first_page
    assert _get(old)[2] == "" and _get(place.url + "/login/app?key=")[2] == "" and _get(place.url + "/login/app")[2] == ""
    assert _get(new, method="HEAD")[2] == ""
    assert _get(new)[2]


def test_without_a_window_there_is_no_key(tmp_path: Path) -> None:
    hub = Hub(QaPaths(tmp_path).ensure(), 8765)
    from qa.hub import Request

    answer = hub.respond(Request("GET", "/login/app", {"key": ""}, {"host": "127.0.0.1:8765"}, {}, "127.0.0.1"))
    assert answer.headers["Location"] == "/login" and "Set-Cookie" not in answer.headers


def test_a_running_hub_is_used_and_another_program_is_not(place: Place, tmp_path: Path) -> None:
    port = urlsplit(place.url).port
    assert port and who_listens(port) == "hub"
    shared = open_place(QaPaths(tmp_path / "home"), port)
    assert shared.hub is None and shared.url == place.url and shared.first_page == place.url + "/" and shared.stay() == ""
    own = open_place(QaPaths(tmp_path / "other"), port, share=False)
    try:
        assert own.hub is not None and own.url != place.url
    finally:
        own.stop()


def test_two_hubs_never_share_a_port(place: Place, tmp_path: Path) -> None:
    port = urlsplit(place.url).port or 0
    with pytest.raises(OSError):
        make_server(Hub(QaPaths(tmp_path / "two").ensure(), port)).server_close()


def test_it_stays_for_a_test_and_for_the_daily_runs(place: Place) -> None:
    assert place.hub is not None and place.stay() == "" and not place.busy()
    studio = place.hub.studio
    project = studio.add_project(name="Shop", url="http://127.0.0.1:1/", description="", devices=["desktop"], may_change=False).id
    studio.set_project_state(project, "ready")
    assert place.stay() == ""
    studio.update_project(project, run_at="02:00")
    assert "daily" in place.stay() and not place.busy()
    studio.set_project_state(project, "exploring")
    assert "running" in place.stay() and place.busy()


@pytest.mark.parametrize(("url", "own"), [
    ("http://127.0.0.1:8765/shot/1/1-1.jpg", True), ("http://127.0.0.1:8766/", False), ("https://127.0.0.1:8765/", False),
    ("http://127.0.0.1:8765@evil.example/", False), ("https://example.org/", False), ("file:///C:/x", False), ("http://[", False),
])
def test_only_pages_of_the_hub_open_in_the_window(url: str, own: bool) -> None:
    assert is_own(url, "http://127.0.0.1:8765") is own


def test_only_web_addresses_go_to_the_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", seen.append)
    for url in ("file:///C:/Windows/System32/calc.exe", "ms-settings:", "https://example.org/"):
        open_outside(url)
    assert seen == ["https://example.org/"]


def test_a_known_model_of_ollama_is_found(tmp_path: Path) -> None:
    env = {"OLLAMA_MODELS": str(tmp_path)}
    assert local_model(env) == ""
    file = tmp_path / "manifests" / "registry.ollama.ai" / "library" / "qwen2.5" / "3b"
    file.parent.mkdir(parents=True)
    file.write_text("{}")
    assert local_model(env) == "qwen2.5:3b"


def test_the_scanners_of_the_data_folder_are_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "scanners" / "opengrep").mkdir(parents=True)
    monkeypatch.setenv("PATH", "first")
    find_tools(QaPaths(tmp_path))
    assert os.environ["PATH"].split(os.pathsep) == ["first", str(tmp_path / "scanners" / "opengrep")]


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_only_one_runs_for_one_data_folder(tmp_path: Path) -> None:
    import threading

    one, two, other = (desktop_app.Single(tmp_path / name) for name in ("a", "a", "b"))
    assert one.first() and not two.first() and other.first()
    asked = threading.Event()
    one.listen("show", asked.set)
    two.send("show")
    assert asked.wait(5)
    assert desktop_app.quit_running(tmp_path / "free") == 0
    assert desktop_app.quit_running(tmp_path / "a", wait_s=0.5) == 1  # it did not end


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_a_started_tool_opens_no_black_window() -> None:
    code = ("import subprocess, sys; from qa.desktop_app import quiet_children; quiet_children(); "
            "ask = 'import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())'; "
            "print(subprocess.run([sys.executable, '-c', ask], capture_output=True, text=True).stdout.strip())")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(Path(desktop_app.__file__).parents[1])})
    assert done.stdout.strip() == "0", done.stderr


def test_an_app_has_its_parts_as_tabs_and_its_settings_on_one_page(place: Place) -> None:
    assert place.hub is not None
    web, studio = place.hub.studio_web, place.hub.studio
    project = studio.add_project(name="Shop", url="http://127.0.0.1:1/", description="", devices=["desktop"], may_change=False)
    studio.set_project_state(project.id, "ready")
    page = (web.get(f"/p/{project.id}", {}, "c") or pytest.fail()).body.decode()
    assert "<h1>Not ready</h1>" in page and f'href="/p/{project.id}/settings"' in page and "/live" not in page and "Delete project" not in page
    settings = (web.get(f"/p/{project.id}/settings", {}, "c") or pytest.fail()).body.decode()
    assert "Delete project" in settings and "Read the app again" in settings and "Runs by itself" in settings
    studio.set_project_state(project.id, "exploring")
    assert "<h1>Reading the app</h1>" in (web.get(f"/p/{project.id}", {}, "c") or pytest.fail()).body.decode()


# ---- the look of a result, and the Setup file ------------------------------


def test_meter_shows_one_failure_of_thousands() -> None:
    from qa.studio.web import meter

    text = str(meter({"passed": 1999, "failed": 1, "skipped": 0, "blocked": 0}))
    assert 'width="990"' in text and 'width="10"' in text and "1999 passed" in text


def test_meter_of_no_results_is_empty() -> None:
    from qa.studio.web import meter, outcome_line

    none = {"passed": 0, "failed": 0, "skipped": 0, "blocked": 0}
    assert str(meter(none)) == "" and str(outcome_line(none)) == ""


def test_setup_never_names_the_data_folder() -> None:
    """The program and the projects of the user are in different folders; the Setup only knows the first."""
    source = (Path(__file__).parents[1] / "packaging" / "windows" / "setup.cs").read_text(encoding="utf-8")
    assert '"Programs", AppName' in source
    assert ".local" not in source and "QA_HOME" not in source


def test_every_kind_of_app_has_an_icon_and_a_result_is_never_colour_alone() -> None:
    from qa.icons import PATHS, icon
    from qa.studio.web import APP_KINDS, pill

    assert set(APP_KINDS) <= set(PATHS) and 'aria-hidden="true"' in icon("web")
    assert "<svg" in pill("failed", "2 failed") and "<svg" in pill("passed") and "<svg" not in pill("high")
