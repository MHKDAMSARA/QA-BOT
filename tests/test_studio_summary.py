"""What the numbers of a project mean (qa.studio.summary), and that the dashboard says it."""

from __future__ import annotations

from pathlib import Path

import pytest

from qa.lab.android import Adb
from qa.studio.android import AndroidLab
from qa.studio.db import Case, Project, Run, Studio
from qa.studio.summary import change, fix_first, gaps, outcome, percent, unread_links, verdict
from qa.studio.web import StudioWeb
from qa.studio.worker import Worker


def _counts(passed: int = 0, failed: int = 0, skipped: int = 0, blocked: int = 0) -> dict[str, int]:
    return {"passed": passed, "failed": failed, "skipped": skipped, "blocked": blocked}


def _app(tmp_path: Path, *, may_change: bool = False, devices: tuple[str, ...] = ("desktop",)) -> tuple[Studio, StudioWeb, Project]:
    studio = Studio(tmp_path / "studio.sqlite")
    worker = Worker(studio, tmp_path, android_lab=AndroidLab(Adb(exe="Z:/no/such/adb.exe")))
    web = StudioWeb(studio, worker, tmp_path, machine=lambda: {"browser": "edge", "memory": (16.0, 5.0), "disk_free_gb": 100.0,
                                                               "cpus": 4, "models": [], "adb": "", "docker": ""})
    project = studio.add_project(name="Shop", url="http://x/", description="", devices=list(devices), may_change=may_change)
    studio.set_project_state(project.id, "ready")
    return studio, web, studio.project(project.id)


def _case(studio: Studio, project: Project, title: str) -> Case:
    return studio.add_case(project.id, feature="Pages", title=title, kind="positive", priority="high", page_url="http://x/", steps=[],
                           checks=[], expected="E")


def _run(studio: Studio, project: Project, states: dict[int, str], devices: tuple[str, ...] = ("desktop",)) -> Run:
    run = studio.add_run(project.id, list(devices))
    for case_id, state in states.items():
        for device in devices:
            studio.finish_result(studio.add_result(run.id, case_id, device).id, state, "", 1, 1)
    studio.set_run_state(run.id, "done")
    return studio.run(run.id)


def _page(web: StudioWeb, path: str) -> str:
    answer = web.get(path, {}, "c")
    assert answer is not None and answer.status == 200
    return answer.body.decode("utf-8")


# ---- the numbers ----------------------------------------------------------------


@pytest.mark.parametrize(("passed", "ran", "share"), [(0, 0, 0), (0, 9, 0), (1, 300, 1), (299, 300, 99), (300, 300, 100), (1, 2, 50)])
def test_100_percent_means_that_everything_passed(passed: int, ran: int, share: int) -> None:
    assert percent(passed, ran) == share


def test_a_result_is_green_only_when_everything_ran_and_passed() -> None:
    assert verdict(_counts(passed=3)) == ("passed", "All passed")
    assert verdict(_counts(passed=9, failed=1, skipped=2)) == ("failed", "1 failed")
    assert verdict(_counts(passed=3, skipped=1, blocked=1)) == ("warn", "2 not run")
    assert verdict(_counts()) == verdict(_counts(skipped=4)) == ("unknown", "Nothing ran")


def test_a_run_that_did_not_end_says_its_state(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    run = studio.add_run(project.id, ["desktop"])
    assert outcome(run, _counts(passed=1)) == ("queued", None)
    studio.set_run_state(run.id, "done")
    assert outcome(studio.run(run.id), _counts(failed=1)) == ("failed", "1 failed")


def test_the_worst_bugs_come_first_and_one_marked_as_fixed_waits(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    case = _case(studio, project, "Home")
    run = _run(studio, project, {case.id: "failed"})
    ids = {}
    for name, severity in (("old low", "low"), ("old high", "high"), ("new high", "high"), ("fixed high", "high"), ("medium", "medium")):
        ids[name] = studio.file_bug(project.id, title=name, severity=severity, case_id=case.id, run_id=run.id, device="desktop",
                                    expected="", actual="", fingerprint=name)[0].id
    studio.set_bug_state(ids["fixed high"], "fixed")
    bugs = studio.bugs(open_only=True)
    assert [b.title for b in fix_first(bugs)] == ["old high", "new high", "medium", "old low"]
    assert len(fix_first(bugs, limit=2)) == 2


def test_a_change_is_told_for_each_test_and_screen(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    a, b, c, d, e = (_case(studio, project, t).id for t in "ABCDE")
    before = _run(studio, project, {a: "passed", b: "failed", c: "failed", d: "skipped"})
    now = _run(studio, project, {a: "failed", b: "passed", c: "failed", d: "failed", e: "passed"})
    found = change(before, studio.results(before.id), studio.results(now.id))
    screen = "desktop"
    assert (found.broken, found.fixed, found.still, found.new_failed) == ([(a, screen)], [(b, screen)], [(c, screen)], [(d, screen)])
    assert found.words() == "1 now fail · 1 new that fail · 1 now pass · 1 still fail"
    assert change(before, [], []).words() == "no change"


# ---- what was not tested ----------------------------------------------------------


def test_pages_that_were_found_but_not_read_are_named() -> None:
    noted = [{"url": "http://x/", "links": [], "not_read": ["http://x/a", "http://x/b", "http://x/a"]}, {"url": "http://x/b", "links": []}]
    assert unread_links(noted, "http://x/") == ["http://x/a"]
    older = [{"url": "http://x/", "links": [{"href": "http://x/about", "text": "About"}, {"href": "http://x/logout", "text": "Log out"},
                                            {"href": "http://elsewhere/", "text": "Other site"}]}]
    assert unread_links(older, "http://x/") == ["http://x/about"]


def test_the_gaps_of_an_app(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, devices=("desktop", "phone"))
    one, two, off = (_case(studio, project, t) for t in ("One", "Two", "Off"))
    login = {"sel": "form", "submit": {"sel": "#go", "text": "Log in"}, "fields": [
        {"sel": "#u", "tag": "input", "type": "text", "name": "user", "label": "User"},
        {"sel": "#p", "tag": "input", "type": "password", "name": "password", "label": "Password"}]}
    pages = [{"url": "http://x/", "links": [], "forms": [login], "not_read": ["http://x/far"]}]
    assert [g.title for g in gaps(project, pages, studio.cases(project.id), None, [])][0] == "No run yet"
    run = _run(studio, project, {one.id: "skipped"})
    studio.update_case(off.id, enabled=False)
    found = {g.title: g for g in gaps(project, pages, studio.cases(project.id), run, studio.results(run.id))}
    assert set(found) == {"1 result was not run", "1 test case is not in the newest run", "1 screen is not in the newest run",
                          "1 test case is turned off", "1 page was found but not read", "The pages behind the login", "1 form was not sent"}
    assert found["1 test case is not in the newest run"].items == [f"{two.code} Two"]
    assert found["1 page was found but not read"].items == ["http://x/far"]


def test_a_broken_link_is_a_bug_and_not_an_unread_page(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, may_change=True)
    case = _case(studio, project, "Links")
    run = _run(studio, project, {})
    studio.finish_result(studio.add_result(run.id, case.id, "desktop").id, "failed", "1 broken link: http://x/offers answers 404.", 1, 1)
    pages = [{"url": "http://x/", "links": [{"href": "http://x/offers", "text": "Offers"}, {"href": "http://x/about", "text": "About"}]}]
    found = gaps(project, pages, studio.cases(project.id), run, studio.results(run.id))
    assert [g.items for g in found] == [["http://x/about"]]


def test_nothing_is_missing_when_all_of_it_ran(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, may_change=True)
    case = _case(studio, project, "One")
    run = _run(studio, project, {case.id: "passed"})
    assert gaps(project, [{"url": "http://x/", "links": [], "not_read": []}], studio.cases(project.id), run, studio.results(run.id)) == []


# ---- the pages --------------------------------------------------------------------


def test_a_run_with_failures_is_never_shown_as_just_done(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    good, bad = _case(studio, project, "Good"), _case(studio, project, "Bad")
    _run(studio, project, {good.id: "passed", bad.id: "passed"})
    run = _run(studio, project, {good.id: "passed", bad.id: "failed"})
    studio.file_bug(project.id, title="It <breaks>", severity="high", case_id=bad.id, run_id=run.id, device="desktop", expected="", actual="",
                    fingerprint="f")
    for path in ("/", f"/p/{project.id}", f"/p/{project.id}/runs", f"/run/{run.id}"):
        page = _page(web, path)
        assert "1 failed" in page and ">Done<" not in page, path
    home = _page(web, "/")
    assert "Fix these first" in home and "It &lt;breaks&gt;" in home and "1 passed · 1 failed" in home
    assert "1 now fail since run 1" in home and f"/p/{project.id}#not-tested" not in home  # no page was read, all cases ran
    overview = _page(web, f"/p/{project.id}")
    assert "What changed" in overview and "against run 1" in overview and "1 now fail" in overview
    assert 'id="not-tested"' in overview and "who may see whose data" in overview


def test_the_first_run_has_nothing_to_compare_with(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    case = _case(studio, project, "One")
    _run(studio, project, {case.id: "passed"})
    home, overview = _page(web, "/"), _page(web, f"/p/{project.id}")
    assert "All passed" in home and "Fix these first" not in home and "since run" not in home
    assert "What changed" not in overview and 'id="not-tested"' in overview
