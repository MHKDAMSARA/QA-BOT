from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from qa import devtools
from qa.backup import make_backup, restore_backup
from qa.browsercheck import find_browser
from qa.models import FindingKind, ReviewChoice, SandboxLevel
from qa.paths import QaPaths
from qa.sarif import parse_sarif
from qa.store import Store
from qa.studio import access, ai, inside, plan
from qa.studio.browse import Browse, StepProblem, does_something
from qa.studio.db import VISITOR, Seen, Studio
from qa.studio.run import Runner, _saved
from qa.studio.summary import verdict
from qa.studio.web import StudioWeb
from qa.studio.worker import Worker

browser = pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')


class Site:
    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages, self.got = pages, []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None: ...

            def do_GET(self) -> None:
                site.got.append(self.path)
                status, body = site.pages.get(self.path, (404, '<h1>Not found</h1>'))
                data = ('<!doctype html><title>Site</title>' + body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                site.got.append(f'POST {self.path}')
                self.send_response(204)
                self.end_headers()

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site():
    made = Site({})
    yield made
    made.server.shutdown()
    made.server.server_close()


@browser
def test_the_link_test_never_opens_a_link_that_does_something_with_a_login(site: Site) -> None:
    site.pages['/orders'] = (
        200,
        "<h1>Orders</h1><a href=/orders/17/approve>Go</a><a href=/session/end>Log out</a><a href='/x?do=revoke_all'>All</a>"
        '<a href=/a/9>Approve</a><a href=/a/9>Order 9</a><a href=/orders/17>Order 17</a><a href=/gone>Gone</a>',
    )
    with Browse(site.url) as browse:
        browse.goto(site.url + '/orders')
        site.got.clear()
        found = {url.removeprefix(site.url): status for url, status in browse.same_site_links(inside=True)}
    assert found == {'/orders/17': 404, '/gone': 404} and sorted(site.got) == ['/gone', '/orders/17']
    assert not does_something('http://x/approve', 'Approve', inside=False) and does_something(
        'http://x/log-out', '', inside=False
    )


STEP = {'do': 'login', 'shown': ['#pw'], 'url': 'x', 'steps': []}


def _check(site: Site, path: str, body: tuple[int, str], **wanted: Any) -> tuple[bool, str]:
    site.pages[path] = body
    with Browse(site.url) as browse:
        browse.mark()
        browse.goto(site.url + path)
        browse.wait_until_quiet()
        return access.check(
            browse,
            STEP,
            {
                'url': site.url + path,
                'marks': sorted(access.words('alpha beta gamma delta')),
                'data': [],
                **wanted,
            },
            browse.state(),
        )


@browser
def test_a_broken_app_is_no_refusal(site: Site) -> None:
    for status in (500, 503, 429):
        with pytest.raises(access.Unclear):
            _check(site, '/admin', (status, '<h1>Busy</h1>'))
    assert _check(site, '/admin', (403, '<h1>No</h1>'))[0]


@browser
def test_the_login_form_is_a_refusal_only_for_a_user_who_is_logged_in(site: Site) -> None:
    form = (200, '<h1>Welcome</h1><input id=pw type=password>')
    with pytest.raises(access.Unclear):
        _check(site, '/admin', form)
    site.pages['/mine'] = form
    with pytest.raises(access.Unclear):
        _check(site, '/admin', form, home=site.url + '/mine')
    site.pages['/mine'] = (200, '<h1>My page</h1>')
    assert _check(site, '/admin', form, home=site.url + '/mine') == (True, access.LOGIN)
    assert _check(site, '/admin', form, visitor=True) == (True, access.LOGIN)


@browser
def test_ordinary_words_do_not_hide_a_page_that_is_open(site: Site) -> None:
    footer = '<p>' + 'Our terms are long. ' * 30 + 'Refunds are not allowed after 30 days.</p>'
    ok, actual = _check(site, '/invoices', (200, '<h1>Invoices</h1><p>alpha beta</p>' + footer))
    assert not ok and 'sees' in actual
    assert _check(site, '/invoices', (200, '<h1>You are not allowed here</h1><p>alpha beta</p>' + footer))[0]


@browser
def test_a_blocked_permission_test_does_not_close_the_bug(site: Site, tmp_path: Path) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(name='A', url=site.url, description='', devices=['desktop'], may_change=True)
    url = site.url + '/admin'
    case = studio.add_case(
        project.id,
        feature='Admin',
        title='A visitor cannot see Admin',
        kind='permission',
        priority='high',
        page_url=url,
        steps=[{'do': 'visitor', 'login': STEP}, {'do': 'open', 'url': url}],
        checks=[
            {
                'check': 'private',
                'url': url,
                'marks': sorted(access.words('alpha beta gamma delta')),
                'data': [],
                'visitor': True,
            }
        ],
        expected='Refused.',
    )

    def run() -> str:
        number = studio.add_run(project.id, ['desktop']).id
        Runner(studio, tmp_path / 'shots').run(number)
        return studio.results(number)[0].state

    site.pages['/admin'] = (200, '<h1>Admin</h1>alpha beta gamma delta')
    assert run() == 'failed'
    site.pages['/admin'] = (503, '<h1>Busy</h1>')
    assert run() == 'blocked' and studio.bugs(project.id)[0].state == 'new' and studio.case(case.id).enabled
    site.pages['/admin'] = (403, '<h1>No</h1>')
    assert run() == 'passed' and studio.bugs(project.id)[0].state == 'closed'


def test_the_test_of_a_user_names_a_page_that_the_user_can_see() -> None:
    public = [
        {
            'url': 'http://x/login',
            'title': 'Log in',
            'forms': [
                {
                    'submit': {'sel': '#go', 'text': 'Log in'},
                    'fields': [
                        {'sel': '#u', 'tag': 'input', 'type': 'text', 'name': 'user', 'label': 'User'},
                        {'sel': '#pw', 'tag': 'input', 'type': 'password', 'name': 'p', 'label': 'Password'},
                    ],
                }
            ],
        }
    ]
    from qa.studio.db import Account

    rows = [
        Seen('http://x/a', 'A', 'refused', access.LOGIN),
        Seen('http://x/b', 'B', 'shown', '', decision='private'),
        Seen('http://x/c', 'C', 'own', ''),
    ]
    assert {d.checks[0]['home'] for d in access.drafts(rows, public, Account('', 'ann', 'x'))} == {
        'http://x/c'
    }
    assert access.drafts(rows, public, Account(VISITOR, '', ''))[0].checks[0]['visitor'] is True


@pytest.mark.parametrize(
    'words',
    [
        'Place order',
        'Order now',
        'Subscribe',
        'Upgrade',
        'Withdraw',
        'Approve',
        'Reject',
        'Archive',
        'Complete my order',
        'Log out',
    ],
)
def test_a_button_that_decides_something_is_not_pressed_with_a_login(words: str) -> None:
    page = {'url': 'http://x/cart', 'login': {'do': 'login'}}
    assert plan.risky(page, words) and not plan.risky({'url': 'http://x/cart'}, words)


def test_the_query_of_a_form_counts_too() -> None:
    page = {'url': 'http://x/members', 'title': 'Members', 'login': {'do': 'login'}}
    form = {
        'action': 'http://x/members?do=delete',
        'submit': {'sel': '#go', 'text': 'Confirm'},
        'fields': [{'sel': '#a', 'type': 'text', 'name': 'a'}],
    }
    assert plan.risky_form(form, page) and not plan.risky_form(
        {**form, 'action': 'http://x/members?do=show'}, page
    )


@browser
def test_a_page_that_moves_while_it_is_asked_is_no_broken_browser(site: Site) -> None:
    site.pages['/a'], site.pages['/b'] = (
        (200, "<script>setTimeout(() => location.href = '/b', 400)</script>A"),
        (200, 'B'),
    )
    with Browse(site.url) as browse:
        browse.goto(site.url + '/a')
        with pytest.raises(StepProblem):
            browse.evaluate("location.href = '/b'; new Promise(() => {})")
        browse.goto(site.url + '/a')
        assert access.read(browse, site.url + '/b')[0] in (200, 0)
        assert browse.evaluate('1 + 1') == 2
    assert issubclass(devtools.PageMoved, devtools.BrowserError)


def test_the_pages_behind_the_login_stay_when_the_login_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(
        name='A',
        url='http://x/',
        description='',
        devices=['desktop'],
        may_change=True,
        login_user='u',
        login_secret='p',
    )

    class NoBrowser:
        def __enter__(self) -> NoBrowser:
            return self

        def __exit__(self, *_exc: object) -> None: ...

    answers: list[Any] = [
        [{'url': 'http://x/in', 'title': 'Inside', 'name': 'Inside', 'login': {'do': 'login'}}],
        None,
        [],
    ]
    monkeypatch.setattr('qa.studio.worker.explore', lambda *_a, **_k: [{'url': 'http://x/', 'title': 'Home'}])
    monkeypatch.setattr(inside, 'explore_inside', lambda *_a, **_k: answers.pop(0))
    worker = Worker(studio, tmp_path, browse_factory=lambda _url: NoBrowser())

    def behind() -> set[int]:
        worker._prepare(project.id)
        return {c.id for c in studio.cases(project.id) if c.page_url == 'http://x/in'}

    first = behind()
    studio.file_bug(
        project.id,
        title='B',
        severity='high',
        case_id=min(first),
        run_id=0,
        device='desktop',
        expected='',
        actual='',
        fingerprint='f',
    )
    assert first and behind() == first and studio.bugs(project.id)[0].state == 'new'
    assert behind() == set() and studio.bugs(project.id)[0].state == 'retest'


def test_only_data_that_the_app_took_counts_as_saved() -> None:
    assert _saved(['POST /api/items'], [('POST http://shop.example/api/items', 200)], 'shop.example')
    assert _saved(['POST /items'], [('POST https://api.shop.example/items', 201)], 'www.shop.example')
    assert not _saved(['POST /g/collect'], [('POST https://stats.example/g/collect', 204)], 'shop.example')
    assert not _saved(
        ['POST /api/analytics'], [('POST http://shop.example/api/analytics', 204)], 'shop.example'
    )
    assert not _saved(['POST /x'], [('POST http://127.0.0.9/x', 200)], '127.0.0.1')


@browser
@pytest.mark.parametrize(('counter', 'state'), [('/api/hits', 'failed'), ('', 'passed')])
def test_a_field_that_the_browser_refuses_is_found_although_something_else_was_sent(
    site: Site, tmp_path: Path, counter: str, state: str
) -> None:
    clear = (
        ''
        if counter
        else "f.onsubmit = (e) => { e.preventDefault(); fetch('/save', {method: 'POST'}); a.value = ''; };"
    )
    site.pages['/f'] = (
        200,
        f'<form id=f><input id=a aria-label=Code required {"pattern=[0-9]+" if counter else ""}><button id=go onclick="{"fetch(`" + counter + "`, {method: `POST`})" if counter else ""}">Save</button></form><script>{clear}</script>',
    )
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(name='A', url=site.url, description='', devices=['desktop'], may_change=True)
    studio.add_case(
        project.id,
        feature='F',
        title='F with valid data',
        kind='positive',
        priority='high',
        page_url='',
        expected='ok',
        checks=[{'check': 'accepted'}],
        steps=[
            {'do': 'open', 'url': site.url + '/f'},
            {'do': 'fill', 'sel': '#a', 'value': 'abc'},
            {'do': 'click', 'sel': '#go', 'what': 'Save'},
        ],
    )
    run = studio.add_run(project.id, ['desktop']).id
    Runner(studio, tmp_path / 'shots').run(run)
    assert [r.state for r in studio.results(run)] == [state], studio.results(run)


@browser
def test_a_failure_on_a_public_page_keeps_the_logins(site: Site, tmp_path: Path) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(name='A', url=site.url, description='', devices=['desktop'], may_change=True)
    studio.add_case(
        project.id,
        feature='F',
        title='Open',
        kind='positive',
        priority='high',
        page_url='',
        expected='ok',
        checks=[{'check': 'opens'}],
        steps=[{'do': 'open', 'url': site.url + '/missing'}],
    )
    runner = Runner(studio, tmp_path / 'shots')
    found = studio._conn
    kept = {'': {'cookies': [], 'stored': {}}, 'other': {'cookies': [], 'stored': {}}}
    real = runner._one

    def one(*args: Any) -> str:
        runner._sessions.update(kept)
        return real(*args)

    runner._one = one
    runner.run(studio.add_run(project.id, ['desktop']).id)
    assert runner._sessions == kept and found


def test_a_step_after_sending_with_a_wrong_number_drops_only_this_case() -> None:
    page = {
        'url': 'http://x/',
        'title': 'Home',
        'forms': [
            {
                'method': 'post',
                'action': '/',
                'submit': {'sel': '#go', 'text': 'Send'},
                'fields': [{'sel': '#a', 'tag': 'input', 'type': 'text', 'name': 'a', 'label': 'Text'}],
            }
        ],
    }
    items = ai.elements(page)
    case = ai.AiCase(
        title='T',
        kind='positive',
        priority='low',
        expected='E',
        checks=[ai.AiCheck(check='accepted')],
        steps=[
            ai.AiStep(do='fill', element=1, value='x'),
            ai.AiStep(do='click', element=2),
            ai.AiStep(do='click', element=99),
        ],
    )
    assert ai.to_draft(case, page, items, 'F') is None


def test_a_finding_of_an_older_version_keeps_its_decision(tmp_path: Path) -> None:
    (tmp_path / 'a.py').write_text('eval(x)\n', encoding='utf-8')
    sarif = tmp_path / 'o.sarif'
    sarif.write_text(
        json.dumps(
            {
                'version': '2.1.0',
                'runs': [
                    {
                        'tool': {'driver': {'name': 'opengrep', 'rules': []}},
                        'results': [
                            {
                                'ruleId': 'opt.qa.rules.python.eval',
                                'message': {'text': 'eval'},
                                'locations': [
                                    {
                                        'physicalLocation': {
                                            'artifactLocation': {'uri': 'a.py'},
                                            'region': {'startLine': 1},
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding='utf-8',
    )
    [old] = parse_sarif(sarif, tmp_path, 'opengrep', FindingKind.SAST).findings
    [new] = parse_sarif(sarif, tmp_path, 'opengrep', FindingKind.SAST, rules_prefix='opt.qa.rules.').findings
    assert (
        new.rule_id == 'python.eval'
        and new.former == old.fingerprint != new.fingerprint
        and 'former' not in new.model_dump()
    )
    with Store.open(tmp_path / 'qa.sqlite') as store:
        first = _run_of(store)
        store.record_findings(first, [old])
        store.add_review_decision('p', old.fingerprint, ReviewChoice.REJECT, 'a test file')
        [stored] = store.record_findings(_run_of(store), [new])
        assert not stored.is_new and stored.first_run_id == first
        decisions = store.review_decisions('p')
        assert decisions[new.fingerprint].reason == 'a test file' and old.fingerprint not in decisions
        assert [
            f.finding.rule_id if hasattr(f, 'finding') else f.rule_id
            for f in store.record_findings(_run_of(store), [new])
        ] == ['python.eval']


def _run_of(store: Store) -> int:
    return store.start_run('p', 'abc', SandboxLevel.BASIC)


def test_results_of_a_run_that_broke_off_did_not_run(tmp_path: Path) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(
        name='A', url='http://x/', description='', devices=['desktop'], may_change=True
    )
    cases = [
        studio.add_case(
            project.id,
            feature='F',
            title=f'T{n}',
            kind='positive',
            priority='low',
            page_url='',
            steps=[],
            checks=[],
            expected='',
        )
        for n in range(3)
    ]

    class Dying(Runner):
        def _one(
            self, _browse: Any, _project: Any, _run: Any, case: Any, _device: str, result_id: int
        ) -> str:
            if case.id != cases[0].id:
                raise devtools.BrowserError('gone')
            self.studio.finish_result(result_id, 'passed', '', 1, 1)
            return 'passed'

    class NoBrowser:
        def __enter__(self) -> NoBrowser:
            return self

        def __exit__(self, *_exc: object) -> None: ...

    run = studio.add_run(project.id, ['desktop']).id
    Dying(studio, tmp_path, browse_factory=lambda _url: NoBrowser()).run(run)
    assert studio.run(run).state == 'failed' and verdict(studio.counts(run)) == ('warn', '2 not run')
    second = studio.add_run(project.id, ['desktop']).id
    studio.add_result(second, cases[0].id, 'desktop')
    studio.set_run_state(second, 'running')
    studio.end_unfinished()
    assert studio.counts(second)['skipped'] == 1


def test_the_passwords_are_not_in_a_backup_and_come_back_from_the_file_of_before(tmp_path: Path) -> None:
    home = QaPaths(home=tmp_path / 'hub')
    file = home.home / 'studio' / 'studio.sqlite'
    studio = Studio(file)
    project = studio.add_project(
        name='Shop',
        url='http://x/',
        description='',
        devices=['desktop'],
        may_change=True,
        login_user='u',
        login_secret='First-Secret-1',
    )
    studio.update_project(project.id, other_user='v', other_secret='Second-Secret-2')
    studio.add_account(project.id, 'w', 'Third-Secret-3')
    studio.set_setting('messages', json.dumps({'token': 'Bot-Secret-4'}))
    secrets = (b'First-Secret-1', b'Second-Secret-2', b'Third-Secret-3', b'Bot-Secret-4')
    info = make_backup(home, tmp_path / 'b')
    copy = (Path(info.folder) / 'studio' / 'studio.sqlite').read_bytes()
    assert not any(secret in copy for secret in secrets) and not info.passwords
    assert studio.project(project.id).login_secret == 'First-Secret-1'
    full = (
        Path(make_backup(home, tmp_path / 'full', passwords=True).folder) / 'studio' / 'studio.sqlite'
    ).read_bytes()
    assert all(secret in full for secret in secrets)

    restore_backup(home, Path(info.folder), replace=True)
    back = Studio(file)
    assert (
        back.project(project.id).login_secret,
        back.accounts(project.id)[1].secret,
        back.setting('messages'),
    ) == ('First-Secret-1', 'Third-Secret-3', json.dumps({'token': 'Bot-Secret-4'}))
    empty = QaPaths(home=tmp_path / 'new')
    restore_backup(empty, Path(info.folder))
    fresh = Studio(empty.home / 'studio' / 'studio.sqlite')
    assert fresh.project(project.id).login_secret == ''
    web = StudioWeb(fresh, Worker(fresh, tmp_path), tmp_path)
    assert (
        b'No password' in web.get(f'/p/{project.id}', {}, 'c').body
        and b'No password' in web.get(f'/p/{project.id}/settings', {}, 'c').body
    )
    assert web.post(f'/p/{project.id}/password', {'secret': 'Typed-Again-5'}, 'c').status == 303
    assert (
        fresh.project(project.id).login_secret == 'Typed-Again-5'
        and b'Typed-Again-5' not in web.get(f'/p/{project.id}', {}, 'c').body
    )
    assert sqlite3.sqlite_version
