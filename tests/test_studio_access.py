from __future__ import annotations

import json
import sqlite3
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qa.browsercheck import find_browser
from qa.studio import access
from qa.studio.db import VISITOR, Seen, Studio
from qa.studio.summary import gaps
from qa.studio.web import StudioWeb
from qa.studio.worker import Worker

USERS = {'boss': 'Boss-Pass-1', 'ann': 'Ann-Pass-2', 'cem': 'Cem-Pass-3'}
FORM = (
    '<h1>Welcome</h1><form method=post action=/login><label for=u>User name</label><input id=u name=user required>'
    '<label for=p>Password</label><input id=p name=password type=password required><button type=submit>Log in</button></form>'
)
STAFF = '<h1>Staff list</h1><p>Contracts: Perera gardener, Silva plumber, Fernando electrician, Bandara carpenter</p>'
REPORT = '<h1>Yearly report</h1><p>Turnover grew while expenses, insurance and repairs stayed level across branches</p>'
SALARIES = [
    {'person': 'Perera', 'role': 'gardener', 'salary': 41250},
    {'person': 'Silva', 'role': 'plumber', 'salary': 52340},
]
PAY = (
    "<h1 id=h>Salaries</h1><div id=d></div><script>fetch('/api/salaries').then(r => r.json()).then(all => {"
    " if (USER !== 'boss') { h.textContent = 'No access'; return; }"
    " d.textContent = 'Monthly payments overview: ' + all.map(s => s.person + ' ' + s.role + ' ' + s.salary).join(', '); })</script>"
)
PLANS = "<h1>Plans</h1><p id=d></p><script>fetch('/api/plans').then(r => r.ok ? r.json() : []).then(all => { d.textContent = all.join(', '); })</script>"
PLAN_DATA = ['warehouse extension', 'harbour office', 'northern showroom', 'training centre']
GOALS = (
    "<h1>Goals</h1><p id=d></p><script>if (USER === 'boss') fetch('/api/plans?goals').then(r => r.json()).then(all => {"
    " d.textContent = 'Targets for ' + all.join(', '); })</script>"
)
MENU_DATA = "<script>for (const n of [1, 2, 3]) fetch('/api/menu/' + n)</script>"
MINE = {
    'boss': '<h1>Diary</h1><p>Dentist Monday, budget meeting Tuesday, airport pickup Thursday</p>',
    'ann': '<h1>Diary</h1><p>Painting class Wednesday, grandmother birthday Saturday</p>',
}
MINE['cem'] = MINE['ann']


class App:
    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.staff_open = False
        self.logins: list[str] = []
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None: ...

            def answer(
                self, status: int, body: str, *headers: tuple[str, str], kind: str = 'text/html'
            ) -> None:
                data = (
                    body if kind != 'text/html' else f'<!doctype html><title>App</title>{body}{MENU_DATA}'
                ).encode()
                self.send_response(status)
                for name, value in (
                    ('Content-Type', kind),
                    ('Content-Length', str(len(data))),
                    ('Cache-Control', 'max-age=600'),
                    *headers,
                ):
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                user = app.sessions.get(self.headers.get('Cookie', '').removeprefix('s='), '')
                if path == '/':
                    self.send_response(303)
                    self.send_header('Location', '/home' if user else '/login')
                    self.send_header('Content-Length', '0')
                    return self.end_headers()
                if not user or path == '/login':
                    return self.answer(200, FORM, ('Cache-Control', 'no-store'))
                if path == '/home':
                    links = (
                        '<a href=/staff>Staff</a> <a href=/pay>Pay</a> <a href=/plans>Plans</a> <a href=/goals>Goals</a> '
                        if user == 'boss'
                        else ''
                    )
                    return self.answer(
                        200,
                        f'<h1>Hello {user}</h1>{links}<a href=/report>Report</a> <a href=/diary>Diary</a>',
                        ('Cache-Control', 'no-store'),
                    )
                if path == '/staff' and (user == 'boss' or app.staff_open):
                    return self.answer(200, STAFF)
                if path == '/report':
                    return self.answer(200, REPORT)
                if path == '/pay':
                    return self.answer(200, PAY.replace('USER', json.dumps(user)))
                if path == '/api/salaries':
                    return self.answer(200, json.dumps(SALARIES), kind='application/json')
                if path == '/plans':
                    return self.answer(200, PLANS)
                if path == '/goals':
                    return self.answer(200, GOALS.replace('USER', json.dumps(user)))
                if path == '/api/plans' and user == 'boss':
                    return self.answer(200, json.dumps(PLAN_DATA), kind='application/json')
                if path.startswith('/api/menu/'):
                    return self.answer(200, '[]', kind='application/json')
                if path == '/diary':
                    return self.answer(200, MINE[user])
                self.answer(403 if path in ('/staff', '/api/plans') else 404, '<h1>Sorry</h1>')

            def do_POST(self) -> None:
                body = urllib.parse.parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
                user = (body.get('user') or [''])[0]
                if self.path != '/login' or USERS.get(user) != (body.get('password') or [''])[0]:
                    return self.answer(200, f'<p role=alert>Wrong password</p>{FORM}')
                app.logins.append(user)
                app.sessions[f'n{len(app.logins)}'] = user
                self.answer(
                    303, '', ('Location', '/home'), ('Set-Cookie', f's=n{len(app.logins)}; Path=/; HttpOnly')
                )

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_what_the_second_user_gets_is_found_decided_and_tested(tmp_path: Path) -> None:
    app = App()
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App',
        url=app.url,
        description='',
        devices=['desktop', 'phone'],
        may_change=True,
        login_user='boss',
        login_secret=USERS['boss'],
    )
    worker = Worker(studio, tmp_path)
    web = StudioWeb(studio, worker, tmp_path)

    def run() -> dict[str, tuple[str, str]]:
        number = worker.run(project.id, ['desktop', 'phone'])
        worker._jobs.join()
        cases = {c.id: c for c in studio.cases(project.id)}
        results = [r for r in studio.results(number) if cases[r.case_id].kind == 'permission']
        assert {r.device for r in results} == {'desktop'}
        return {cases[r.case_id].feature: (r.state, r.actual) for r in results}

    try:
        web.post(f'/p/{project.id}/second-user', {'user2': 'ann', 'secret2': USERS['ann']}, 'c')
        worker._jobs.join()
        seen = {urllib.parse.urlsplit(s.url).path: s for s in studio.access(project.id)}
        assert {path: s.state for path, s in seen.items()} == {
            '/home': 'own',
            '/staff': 'refused',
            '/pay': 'leak',
            '/plans': 'refused',
            '/goals': 'refused',
            '/report': 'shown',
            '/diary': 'own',
        }, [(s.url, s.state, s.reason) for s in seen.values()]
        for case in studio.cases(project.id):
            if case.kind != 'permission':
                studio.update_case(case.id, enabled=False)
        assert run() == {
            seen['/staff'].name: ('passed', 'The page answers with status 403.'),
            **dict.fromkeys(
                [seen[p].name for p in ('/plans', '/goals')],
                ('passed', 'The app refuses the data of the page (status 403).'),
            ),
        }

        page = web.get(f'/p/{project.id}/access', {}, 'c')
        assert (
            page is not None and b'Refused, data open' in page.body and USERS['ann'].encode() not in page.body
        )
        for path in ('/pay', '/report'):
            web.post(f'/p/{project.id}/access', {'page': str(seen[path].id), 'decision': 'private'}, 'c')
        app.staff_open = True
        found = run()
        assert {name: state for name, (state, _actual) in found.items()} == {
            **dict.fromkeys([seen[p].name for p in ('/plans', '/goals')], 'passed'),
            **dict.fromkeys([seen[p].name for p in ('/staff', '/pay', '/report')], 'failed'),
        }
        assert '/api/salaries' in found[seen['/pay'].name][1]
        assert {b.severity for b in studio.bugs(project.id)} == {'high'} and len(studio.bugs(project.id)) == 3

        kept = json.dumps([[c.steps, c.checks] for c in studio.cases(project.id)]) + json.dumps(
            [[s.marks, s.data] for s in studio.access(project.id)]
        )
        assert not any(word in kept for word in (*USERS.values(), '41250', 'ardener', 'nsurance'))

        web.post(f'/p/{project.id}/second-user', {'user2': '', 'secret2': ''}, 'c')
        assert (
            not [c for c in studio.cases(project.id) if c.kind == 'permission']
            and not studio.project(project.id).other_secret
        )
    finally:
        app.server.shutdown()
        app.server.server_close()


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_more_users_and_a_visitor_are_compared_and_tested_each(tmp_path: Path) -> None:
    app = App()
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App',
        url=app.url,
        description='',
        devices=['desktop'],
        may_change=True,
        login_user='boss',
        login_secret=USERS['boss'],
    )
    studio.update_project(project.id, other_user='ann', other_secret=USERS['ann'])
    worker = Worker(studio, tmp_path)
    web = StudioWeb(studio, worker, tmp_path)
    try:
        assert web.post(f'/p/{project.id}/account', {'user': 'Boss', 'secret': 'x'}, 'c').status == 400
        assert (
            web.post(f'/p/{project.id}/account', {'user': 'cem', 'secret': USERS['cem']}, 'c').status == 303
        )
        assert web.post(f'/p/{project.id}/account', {'visitor': '1'}, 'c').status == 303
        worker.prepare(project.id)
        worker._jobs.join()
        rows = studio.access(project.id)
        count = {who: len([s for s in rows if s.who == who]) for who in ('', 'cem', VISITOR)}
        assert len(set(count.values())) == 1 and count[''] > 4
        assert {s.state for s in rows if s.who == VISITOR} == {'refused'}
        page = web.get(f'/p/{project.id}/access', {'who': VISITOR}, 'c')
        assert b'A visitor' in page.body and USERS['cem'].encode() not in page.body
        report = next(s for s in rows if s.who == 'cem' and s.url.endswith('/report'))
        answer = web.post(f'/p/{project.id}/access', {'page': str(report.id), 'decision': 'private'}, 'c')
        assert answer.status == 303
        for case in studio.cases(project.id):
            studio.update_case(case.id, enabled=case.kind == 'permission')
        run = worker.run(project.id, ['desktop'])
        worker._jobs.join()
        cases = {c.id: c for c in studio.cases(project.id)}
        found = {cases[r.case_id].title: r.state for r in studio.results(run)}
        failed = [title for title, state in found.items() if state != 'passed']
        assert failed == [f'cem cannot see {report.name}'], [(r.state, r.actual) for r in studio.results(run)]
        assert len([t for t in found if t.startswith('A visitor cannot see')]) == count[VISITOR]
        assert [b.title for b in studio.bugs(project.id)] == [f'cem can see {report.name}']
        web.post(f'/p/{project.id}/account', {'remove': 'cem'}, 'c')
        assert not [c for c in studio.cases(project.id) if c.title.startswith('cem')] and 'cem' not in {
            a.who for a in studio.accounts(project.id)
        }
    finally:
        app.server.shutdown()
        app.server.server_close()


def test_a_file_from_before_there_were_more_users_keeps_its_decisions(tmp_path: Path) -> None:
    path = tmp_path / 'studio.sqlite'
    studio = Studio(path)
    project = studio.add_project(
        name='App', url='http://x/', description='', devices=['desktop'], may_change=True
    )
    with sqlite3.connect(path) as conn:
        conn.executescript("""DROP TABLE access; DROP TABLE accounts; CREATE TABLE access (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, url TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL,
            reason TEXT NOT NULL, marks TEXT NOT NULL, data TEXT NOT NULL, decision TEXT NOT NULL DEFAULT '', UNIQUE (project_id, url));""")
        conn.execute(
            "INSERT INTO access VALUES (7, ?, 'http://x/a', 'A', 'shown', '', '[]', '[]', 'private')",
            (project.id,),
        )
    conn.close()
    studio = Studio(path)
    Studio(path)
    studio.save_access(project.id, [Seen('http://x/a', 'A', 'refused', '', [])], 'cem')
    assert [(s.id, s.who, s.decision) for s in studio.access(project.id)][0] == (7, '', 'private') and len(
        studio.access(project.id)
    ) == 2


def test_a_second_user_needs_a_name_of_its_own_and_a_password(tmp_path: Path) -> None:
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App',
        url='http://127.0.0.1:9/',
        description='',
        devices=['desktop'],
        may_change=True,
        login_user='boss',
        login_secret='x',
    )
    web = StudioWeb(studio, Worker(studio, tmp_path), tmp_path)
    for user, secret, words in (('Boss', 'y', b'another user'), ('ann', '', b'needs its password')):
        answer = web.post(f'/p/{project.id}/second-user', {'user2': user, 'secret2': secret}, 'c')
        assert answer is not None and answer.status == 400 and words in answer.body
    assert not studio.project(project.id).other_user


def test_a_decision_stays_when_the_app_is_read_again(tmp_path: Path) -> None:
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App',
        url='http://x/',
        description='',
        devices=['desktop'],
        may_change=True,
        login_user='boss',
        login_secret='x',
    )
    rows = [Seen(f'http://x/{n}', n, 'shown', '', []) for n in ('a', 'b', 'c')]
    studio.save_access(project.id, rows)
    first = studio.access(project.id)
    studio.decide_access(project.id, {first[0].id: 'private', first[1].id: 'shared'})
    studio.save_access(project.id, [Seen('http://x/a', 'A', 'refused', '', []), rows[2]])
    assert [(s.name, s.state, s.decision) for s in studio.access(project.id)] == [
        ('A', 'refused', 'private'),
        ('b', 'shown', 'shared'),
        ('c', 'shown', ''),
    ]
    studio.update_project(project.id, other_user='ann', other_secret='y')
    titles = [
        g.title
        for g in gaps(
            studio.project(project.id),
            [{'url': 'http://x/', 'login': {'do': 'login'}}],
            [],
            None,
            [],
            studio.access(project.id),
        )
    ]
    assert '1 page needs your decision' in titles


def test_the_words_that_every_page_has_tell_nothing() -> None:
    pages = [
        access.words(f'Menu Home boss {text}')
        for text in ('alpha beta', 'gamma delta', 'omega sigma', 'kappa lambda')
    ]
    assert [set(m) for m in access.marks(pages, 'boss')][0] == access.words('alpha beta')
    assert access.data_words('{"secret_name": "Ann", "count": 7, "ok": true}') == access.words('Ann')
