from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from pathlib import Path

import pytest

from qa.lab.android import Adb
from qa.studio.android import AndroidLab
from qa.studio.db import Case, Project, Run, Studio
from qa.studio.summary import change, fix_first, gaps, outcome, percent, unread_links, verdict
from qa.studio.web import StudioWeb
from qa.studio.worker import Worker


def _counts(passed: int = 0, failed: int = 0, skipped: int = 0, blocked: int = 0) -> dict[str, int]:
    return {'passed': passed, 'failed': failed, 'skipped': skipped, 'blocked': blocked}


def _app(
    tmp_path: Path, *, may_change: bool = False, devices: tuple[str, ...] = ('desktop',)
) -> tuple[Studio, StudioWeb, Project]:
    studio = Studio(tmp_path / 'studio.sqlite')
    worker = Worker(studio, tmp_path, android_lab=AndroidLab(Adb(exe='Z:/no/such/adb.exe')))
    web = StudioWeb(
        studio,
        worker,
        tmp_path,
        machine=lambda: {
            'browser': 'edge',
            'memory': (16.0, 5.0),
            'disk_free_gb': 100.0,
            'cpus': 4,
            'models': [],
            'adb': '',
            'docker': '',
        },
    )
    project = studio.add_project(
        name='Shop', url='http://x/', description='', devices=list(devices), may_change=may_change
    )
    studio.set_project_state(project.id, 'ready')
    return studio, web, studio.project(project.id)


def _case(studio: Studio, project: Project, title: str) -> Case:
    return studio.add_case(
        project.id,
        feature='Pages',
        title=title,
        kind='positive',
        priority='high',
        page_url='http://x/',
        steps=[],
        checks=[],
        expected='E',
    )


def _run(
    studio: Studio, project: Project, states: dict[int, str], devices: tuple[str, ...] = ('desktop',)
) -> Run:
    run = studio.add_run(project.id, list(devices))
    for case_id, state in states.items():
        for device in devices:
            studio.finish_result(studio.add_result(run.id, case_id, device).id, state, '', 1, 1)
    studio.set_run_state(run.id, 'done')
    return studio.run(run.id)


def _page(web: StudioWeb, path: str) -> str:
    answer = web.get(path, {}, 'c')
    assert answer is not None and answer.status == 200
    return answer.body.decode('utf-8')


@pytest.mark.parametrize(
    ('passed', 'ran', 'share'),
    [(0, 0, 0), (0, 9, 0), (1, 300, 1), (299, 300, 99), (300, 300, 100), (1, 2, 50)],
)
def test_100_percent_means_that_everything_passed(passed: int, ran: int, share: int) -> None:
    assert percent(passed, ran) == share


def test_a_result_is_green_only_when_everything_ran_and_passed() -> None:
    assert verdict(_counts(passed=3)) == ('passed', 'All passed')
    assert verdict(_counts(passed=9, failed=1, skipped=2)) == ('failed', '1 failed')
    assert verdict(_counts(passed=3, skipped=1, blocked=1)) == ('warn', '2 not run')
    assert verdict(_counts()) == verdict(_counts(skipped=4)) == ('unknown', 'Nothing ran')


def test_a_run_that_did_not_end_says_its_state(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    run = studio.add_run(project.id, ['desktop'])
    assert outcome(run, _counts(passed=1)) == ('queued', None)
    studio.set_run_state(run.id, 'done')
    assert outcome(studio.run(run.id), _counts(failed=1)) == ('failed', '1 failed')


def test_the_worst_bugs_come_first_and_one_marked_as_fixed_waits(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    case = _case(studio, project, 'Home')
    run = _run(studio, project, {case.id: 'failed'})
    ids = {}
    for name, severity in (
        ('old low', 'low'),
        ('old high', 'high'),
        ('new high', 'high'),
        ('fixed high', 'high'),
        ('medium', 'medium'),
    ):
        ids[name] = studio.file_bug(
            project.id,
            title=name,
            severity=severity,
            case_id=case.id,
            run_id=run.id,
            device='desktop',
            expected='',
            actual='',
            fingerprint=name,
        )[0].id
    studio.set_bug_state(ids['fixed high'], 'fixed')
    bugs = studio.bugs(open_only=True)
    assert [b.title for b in fix_first(bugs)] == ['old high', 'new high', 'medium', 'old low']
    assert len(fix_first(bugs, limit=2)) == 2


def test_a_change_is_told_for_each_test_and_screen(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    a, b, c, d, e = (_case(studio, project, t).id for t in 'ABCDE')
    before = _run(studio, project, {a: 'passed', b: 'failed', c: 'failed', d: 'skipped'})
    now = _run(studio, project, {a: 'failed', b: 'passed', c: 'failed', d: 'failed', e: 'passed'})
    found = change(before, studio.results(before.id), studio.results(now.id))
    screen = 'desktop'
    assert (found.broken, found.fixed, found.still, found.new_failed) == (
        [(a, screen)],
        [(b, screen)],
        [(c, screen)],
        [(d, screen)],
    )
    assert found.words() == '1 now fail · 1 new that fail · 1 now pass · 1 still fail'
    assert change(before, [], []).words() == 'no change'


def test_pages_that_were_found_but_not_read_are_named() -> None:
    noted = [
        {'url': 'http://x/', 'links': [], 'not_read': ['http://x/a', 'http://x/b', 'http://x/a']},
        {'url': 'http://x/b', 'links': []},
    ]
    assert unread_links(noted, 'http://x/') == ['http://x/a']
    older = [
        {
            'url': 'http://x/',
            'links': [
                {'href': 'http://x/about', 'text': 'About'},
                {'href': 'http://x/logout', 'text': 'Log out'},
                {'href': 'http://elsewhere/', 'text': 'Other site'},
            ],
        }
    ]
    assert unread_links(older, 'http://x/') == ['http://x/about']


def test_the_gaps_of_an_app(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, devices=('desktop', 'phone'))
    one, two, off = (_case(studio, project, t) for t in ('One', 'Two', 'Off'))
    login = {
        'sel': 'form',
        'submit': {'sel': '#go', 'text': 'Log in'},
        'fields': [
            {'sel': '#u', 'tag': 'input', 'type': 'text', 'name': 'user', 'label': 'User'},
            {'sel': '#p', 'tag': 'input', 'type': 'password', 'name': 'password', 'label': 'Password'},
        ],
    }
    pages = [{'url': 'http://x/', 'links': [], 'forms': [login], 'not_read': ['http://x/far']}]
    assert [g.title for g in gaps(project, pages, studio.cases(project.id), None, [])][0] == 'No run yet'
    run = _run(studio, project, {one.id: 'skipped'})
    studio.update_case(off.id, enabled=False)
    found = {g.title: g for g in gaps(project, pages, studio.cases(project.id), run, studio.results(run.id))}
    assert set(found) == {
        '1 result was not run',
        '1 test case is not in the newest run',
        '1 screen is not in the newest run',
        '1 test case is turned off',
        '1 page was found but not read',
        'The pages behind the login',
        '1 form was not sent',
    }
    assert found['1 test case is not in the newest run'].items == [f'{two.code} Two']
    assert found['1 page was found but not read'].items == ['http://x/far']


def test_a_broken_link_is_a_bug_and_not_an_unread_page(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, may_change=True)
    case = _case(studio, project, 'Links')
    run = _run(studio, project, {})
    studio.finish_result(
        studio.add_result(run.id, case.id, 'desktop').id,
        'failed',
        '1 broken link: http://x/offers answers 404.',
        1,
        1,
    )
    pages = [
        {
            'url': 'http://x/',
            'links': [
                {'href': 'http://x/offers', 'text': 'Offers'},
                {'href': 'http://x/about', 'text': 'About'},
            ],
        }
    ]
    found = gaps(project, pages, studio.cases(project.id), run, studio.results(run.id))
    assert [g.items for g in found] == [['http://x/about']]


def test_nothing_is_missing_when_all_of_it_ran(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path, may_change=True)
    case = _case(studio, project, 'One')
    run = _run(studio, project, {case.id: 'passed'})
    assert (
        gaps(
            project,
            [{'url': 'http://x/', 'links': [], 'not_read': []}],
            studio.cases(project.id),
            run,
            studio.results(run.id),
        )
        == []
    )


def test_a_run_with_failures_is_never_shown_as_just_done(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    good, bad = _case(studio, project, 'Good'), _case(studio, project, 'Bad')
    _run(studio, project, {good.id: 'passed', bad.id: 'passed'})
    run = _run(studio, project, {good.id: 'passed', bad.id: 'failed'})
    studio.file_bug(
        project.id,
        title='It <breaks>',
        severity='high',
        case_id=bad.id,
        run_id=run.id,
        device='desktop',
        expected='',
        actual='',
        fingerprint='f',
    )
    for path in ('/', f'/p/{project.id}', f'/p/{project.id}/runs', f'/run/{run.id}'):
        page = _page(web, path)
        assert '1 failed' in page and '>Done<' not in page, path
    home = _page(web, '/')
    assert 'Fix these first' in home and 'It &lt;breaks&gt;' in home and '1 passed · 1 failed' in home
    assert '1 now fail since run 1' in home and f'/p/{project.id}#not-tested' not in home
    overview = _page(web, f'/p/{project.id}')
    assert 'What changed' in overview and 'against run 1' in overview and '1 now fail' in overview
    assert 'id="not-tested"' in overview and 'who may see whose data' in overview


def test_the_first_run_has_nothing_to_compare_with(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    case = _case(studio, project, 'One')
    _run(studio, project, {case.id: 'passed'})
    home, overview = _page(web, '/'), _page(web, f'/p/{project.id}')
    assert 'All passed' in home and 'Fix these first' not in home and 'since run' not in home
    assert 'What changed' not in overview and 'id="not-tested"' in overview


def test_the_number_of_pages_to_read_is_chosen_for_a_project(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    asked: list[int] = []
    web.worker.prepare = asked.append
    assert project.max_pages == 0 and 'The usual few pages' in _page(web, f'/p/{project.id}')
    answer = web.post(f'/p/{project.id}/prepare', {'pages': '50'}, 'c')
    assert answer is not None and answer.status == 303 and asked == [project.id]
    assert studio.project(project.id).max_pages == 50 and '<option value="50" selected>' in _page(
        web, f'/p/{project.id}'
    )
    web.post(f'/p/{project.id}/prepare', {}, 'c')
    assert studio.project(project.id).max_pages == 50
    web.post(f'/p/{project.id}/prepare', {'pages': '99999'}, 'c')
    assert studio.project(project.id).max_pages == 50 and len(asked) == 2


def test_a_file_from_before_the_page_limit_still_opens(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    with sqlite3.connect(studio.path) as conn:
        conn.execute('ALTER TABLE projects DROP COLUMN max_pages')
    conn.close()
    assert Studio(studio.path).project(project.id).max_pages == 0


def test_the_worker_reads_as_many_pages_as_chosen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from qa.studio import worker as module

    studio, web, project = _app(tmp_path)
    asked: list[int] = []

    def reader(_browse: object, _url: str, *, max_pages: int, say: object) -> list[dict]:
        asked.append(max_pages)
        return []

    monkeypatch.setattr(module, 'explore', reader)
    web.worker._factory = lambda _url: nullcontext()
    web.worker._prepare(project.id)
    studio.update_project(project.id, max_pages=25)
    web.worker._prepare(project.id)
    assert asked == [module.MAX_PAGES, 25]


def _bug(studio: Studio, project: Project, case: Case, run: Run) -> int:
    return studio.file_bug(
        project.id,
        title='It breaks',
        severity='high',
        case_id=case.id,
        run_id=run.id,
        device='desktop',
        expected='',
        actual='',
        fingerprint=f'case:{case.id}:opens',
    )[0].id


def test_the_failed_tests_are_run_again_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qa.studio.run import Runner

    studio, web, project = _app(tmp_path, devices=('desktop', 'phone'))
    a, b, off = (
        studio.add_case(
            project.id,
            feature='Pages',
            title=t,
            kind='positive',
            priority='high',
            page_url='http://x/',
            steps=[],
            checks=[{'check': 'opens'}],
            expected='E',
        )
        for t in ('A', 'B', 'Off')
    )
    full = studio.add_run(project.id, ['desktop', 'phone'])
    for case, device, state in (
        (a, 'desktop', 'passed'),
        (a, 'phone', 'failed'),
        (b, 'desktop', 'failed'),
        (b, 'phone', 'passed'),
        (off, 'desktop', 'failed'),
        (off, 'phone', 'passed'),
    ):
        studio.finish_result(studio.add_result(full.id, case.id, device).id, state, '', 1, 1)
    studio.set_run_state(full.id, 'done')
    studio.update_case(off.id, enabled=False)
    bug_a, bug_b = _bug(studio, project, a, full), _bug(studio, project, b, full)
    web.worker._jobs.put = lambda _job: None
    web.worker.start = lambda: None
    for path in (f'/p/{project.id}', f'/run/{full.id}'):
        assert 'Run 2 failed tests' in _page(web, path)
    answer = web.post(f'/p/{project.id}/run-failed', {}, 'c')
    again = studio.runs(project.id, limit=1)[0]
    assert answer is not None and answer.status == 303 and again.picks == [(a.id, 'phone'), (b.id, 'desktop')]
    assert 'failed tests</button>' not in _page(web, f'/p/{project.id}')
    second = web.post(f'/p/{project.id}/run-failed', {}, 'c')
    assert (
        second is not None
        and b'A run is not finished yet' in second.body
        and len(studio.runs(project.id)) == 2
    )

    def one(
        self: Runner,
        _browse: object,
        _project: object,
        _run: object,
        case: Case,
        _device: str,
        result_id: int,
    ) -> str:
        state = 'passed' if case.id == a.id else 'failed'
        self.studio.finish_result(result_id, state, '', 1, 1)
        return state

    monkeypatch.setattr(Runner, '_one', one)
    Runner(studio, tmp_path / 'shots', browse_factory=lambda _url: nullcontext()).run(again.id)
    assert [(r.case_id, r.device, r.state) for r in studio.results(again.id)] == [
        (b.id, 'desktop', 'failed'),
        (a.id, 'phone', 'passed'),
    ]
    assert studio.bug(bug_a).state == 'closed' and studio.bug(bug_b).state == 'new'


def test_the_dashboard_counts_all_tests_after_a_run_of_the_failed_ones(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    cases = [_case(studio, project, t) for t in 'ABCD']
    _run(studio, project, {c.id: 'passed' for c in cases})
    full = _run(
        studio,
        project,
        {cases[0].id: 'passed', cases[1].id: 'passed', cases[2].id: 'failed', cases[3].id: 'failed'},
    )
    again = studio.add_run(project.id, ['desktop'], [(cases[2].id, 'desktop'), (cases[3].id, 'desktop')])
    studio.finish_result(studio.add_result(again.id, cases[2].id, 'desktop').id, 'passed', '', 1, 1)
    waiting = studio.add_result(again.id, cases[3].id, 'desktop')
    assert studio.count(studio.latest(project.id)[2])['failed'] == 1
    studio.finish_result(waiting.id, 'failed', '', 1, 1)
    studio.set_run_state(again.id, 'done')
    last, later, results = studio.latest(project.id)
    assert last is not None and last.id == full.id and [r.id for r in later] == [again.id]
    assert studio.count(results) == {**studio.count([]), 'passed': 3, 'failed': 1, 'total': 4}
    home, overview = _page(web, '/'), _page(web, f'/p/{project.id}')
    assert (
        'Run 2 and 3' in home
        and 'failed tests only' in home
        and '1 now fail since run 1' in home
        and '75%' in home
    )
    assert (
        '75%' in overview and 'which ran only failed tests' in overview and 'Run 1 failed test<' in overview
    )
    assert 'is not in the newest run' not in overview
    assert 'Run 3 · failed tests only' in _page(web, f'/run/{again.id}') and 'failed tests only' in _page(
        web, f'/p/{project.id}/runs'
    )


def test_without_a_failure_there_is_no_button(tmp_path: Path) -> None:
    studio, web, project = _app(tmp_path)
    case = _case(studio, project, 'One')
    refused = web.post(f'/p/{project.id}/run-failed', {}, 'c')
    assert refused is not None and b'nothing to run again' in refused.body
    _run(studio, project, {case.id: 'passed'})
    assert '/run-failed' not in _page(web, f'/p/{project.id}')


def test_a_file_from_before_the_picks_still_opens(tmp_path: Path) -> None:
    studio, _web, project = _app(tmp_path)
    run = _run(studio, project, {_case(studio, project, 'One').id: 'passed'})
    with sqlite3.connect(studio.path) as conn:
        conn.execute('ALTER TABLE runs DROP COLUMN picks')
    conn.close()
    opened = Studio(studio.path)
    assert opened.run(run.id).picks == [] and opened.latest(project.id)[0] is not None
