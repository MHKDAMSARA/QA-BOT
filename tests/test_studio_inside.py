from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qa.browsercheck import find_browser
from qa.studio import ai, inside, plan
from qa.studio.db import Studio
from qa.studio.explore import worth_opening
from qa.studio.worker import Worker

USER, PASSWORD = 'tester', 'Right-Pass-1'
STEP = {'do': 'login', 'url': 'http://x/login', 'steps': [], 'shown': ['#u', '#p']}
FORM = (
    '<form method=post action=/login><label for=u>User name</label><input id=u name=user required>'
    '<label for=p>Password</label><input id=p name=password type=password required><button type=submit>Log in</button></form>'
)
MENU = '<p><a href=/notes>Notes</a> <a href=/settings>Settings</a> <a href=/logout>Log out</a> <a href=/notes/delete>Delete all</a></p>'


class App:
    def __init__(self, *, token: bool = False, remembers: bool = True) -> None:
        self.sessions: set[str] = set()
        self.logins = 0
        self.asked: list[str] = []
        self.sent: list[str] = []
        self.wide = ''
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None: ...

            def answer(self, status: int, body: str, *headers: tuple[str, str]) -> None:
                data = f"<!doctype html><meta name=viewport content='width=device-width'>{body}".encode()
                self.send_response(status)
                for name, value in (
                    ('Content-Type', 'text/html'),
                    ('Content-Length', str(len(data))),
                    *headers,
                ):
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def page(self, path: str) -> str:
                if path == '/':
                    return f'<title>App</title><h1>Hello tester</h1>{MENU}'
                if path == '/notes':
                    return (
                        "<title>App</title><h1>Notes</h1><img src='data:image/gif;base64,R0lGODlhAQABAAAAACw=' width=9 height=9>"
                        '<form method=post action=/notes novalidate><label for=t>Title</label><input id=t name=title required>'
                        '<button type=submit>Add</button></form>'
                    )
                return (
                    '<title>App</title><h1>Settings</h1><form method=post action=/settings><label for=n>New password</label>'
                    '<input id=n name=new type=password><button type=submit>Change</button></form>'
                )

            def do_GET(self) -> None:
                path = urllib.parse.urlsplit(self.path).path
                app.asked.append(path)
                if path == '/favicon.ico':
                    return self.answer(404, '')
                if path == '/wide':
                    return self.answer(200, app.wide)
                if token:
                    keep = 'localStorage.t' if remembers else 'window.t'
                    pages = json.dumps({p: self.page(p) for p in ('/', '/notes', '/settings')})
                    return self.answer(
                        200,
                        '<title>App</title><div id=a></div><script>const pages = '
                        + pages
                        + ', form = '
                        + json.dumps(FORM)
                        + ';'
                        'const show = () => { a.innerHTML = ' + keep + ' ? pages[location.pathname] : form;'
                        ' if (!' + keep + ') document.forms[0].onsubmit = e => { e.preventDefault();'
                        " if (p.value === '" + PASSWORD + "') { " + keep + " = 'yes'; show(); }"
                        " else document.body.insertAdjacentHTML('beforeend', '<p role=alert>Wrong password</p>'); }; }; show();</script>",
                    )
                if self.headers.get('Cookie', '').removeprefix('s=') not in app.sessions:
                    return self.answer(200, f'<title>App</title><h1>Welcome</h1>{FORM}')
                if path == '/logout':
                    app.sessions.clear()
                self.answer(200, self.page(path))

            def do_POST(self) -> None:
                body = urllib.parse.parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
                if self.path != '/login':
                    app.sent.append(self.path)
                    if self.path == '/notes' and len(app.sent) == 1:
                        app.sessions.clear()
                    return self.answer(303, '', ('Location', '/notes'))
                if body.get('password') != [PASSWORD]:
                    return self.answer(200, f'<title>App</title><p role=alert>Wrong password</p>{FORM}')
                app.logins += 1
                app.sessions.add(f'n{app.logins}')
                self.answer(303, '', ('Location', '/'), ('Set-Cookie', f's=n{app.logins}; Path=/; HttpOnly'))

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test(self, tmp_path: Path, *, secret: str = PASSWORD, may_change: bool = True, run: bool = True):
        studio = Studio(tmp_path / 'studio.sqlite')
        project = studio.add_project(
            name='App',
            url=self.url,
            description='',
            devices=['desktop'],
            may_change=may_change,
            login_user=USER,
            login_secret=secret,
        )
        worker = Worker(studio, tmp_path)
        try:
            worker.prepare(project.id)
            worker._jobs.join()
            number = worker.run(project.id, ['desktop']) if run else 0
            worker._jobs.join()
        finally:
            self.server.shutdown()
            self.server.server_close()
        cases = {c.id: c for c in studio.cases(project.id)}
        results = {cases[r.case_id].title: r for r in studio.results(number)} if run else {}
        return studio, project, cases.values(), results


browser = pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')


@browser
def test_pages_behind_a_login_are_tested_with_one_login(tmp_path: Path) -> None:
    app = App()
    studio, project, cases, results = app.test(tmp_path)
    urls = [url for url, _title, _snap in studio.pages(project.id)]
    assert urls == [
        app.url,
        app.url + ' (logged in)',
        app.url + 'notes (logged in)',
        app.url + 'settings (logged in)',
    ]
    assert '/logout' not in app.asked and '/notes/delete' not in app.asked
    failed = sorted(title for title, r in results.items() if r.state != 'passed')
    assert failed == ['Add with Title empty is refused', 'Pictures on Notes have alt text'], {
        t: r.actual for t, r in results.items()
    }
    assert '/settings' not in app.sent
    behind = [c for c in cases if c.steps[0]['do'] == 'login']
    assert len(behind) > 12 and app.logins <= 6
    assert PASSWORD not in json.dumps([c.steps for c in cases]) + json.dumps(
        [s for _u, _t, s in studio.pages(project.id)]
    )


@browser
def test_a_login_kept_in_local_storage_works_too(tmp_path: Path) -> None:
    app = App(token=True)
    studio, _project, cases, results = app.test(tmp_path)
    assert results['Open Notes'].state == 'passed' and results['Open Settings'].state == 'passed'
    assert results['Pictures on Notes have alt text'].state == 'failed'
    assert results['Log in with a wrong password is refused'].state == 'passed'


@browser
def test_why_the_pages_were_not_read_is_said(tmp_path: Path) -> None:
    for name, app, args, words in (
        ('wrong', App(), {'secret': 'Old-Pass'}, 'The login form is still on the page'),
        ('off', App(), {'may_change': False}, 'sending forms is off'),
        ('forgets', App(token=True, remembers=False), {}, 'asks for the login again'),
    ):
        folder = tmp_path / name
        folder.mkdir()
        studio, project, cases, _results = app.test(folder, run=False, **args)
        assert any(words in e.text for e in studio.events(project_id=project.id)), name
        assert cases and all(c.steps[0]['do'] == 'open' for c in cases)


@browser
def test_a_login_that_stops_working_blocks_the_cases_and_is_not_tried_again_and_again(tmp_path: Path) -> None:
    app = App()
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App',
        url=app.url,
        description='',
        devices=['desktop'],
        may_change=True,
        login_user=USER,
        login_secret=PASSWORD,
    )
    worker = Worker(studio, tmp_path)
    try:
        worker.prepare(project.id)
        worker._jobs.join()
        for case in studio.cases(project.id):
            if case.steps[0]['do'] != 'login':
                studio.update_case(case.id, enabled=False)
        studio.update_project(project.id, login_secret='Changed-Pass')
        run = worker.run(project.id, ['desktop'])
        worker._jobs.join()
    finally:
        app.server.shutdown()
        app.server.server_close()
    assert {r.state for r in studio.results(run)} == {'blocked'} and not studio.bugs(project.id)
    assert app.logins == 1


def test_nothing_that_can_hurt_the_test_account_is_pressed() -> None:
    def page(url: str, submit: str, kind: str = 'text', **more: object) -> dict:
        return {
            'url': url,
            'title': 'T',
            'headings': [],
            'links': [],
            'buttons': [{'sel': '#b', 'text': 'Delete note'}, {'sel': '#c', 'text': 'New note'}],
            'forms': [
                {
                    'sel': 'form',
                    'method': 'post',
                    'action': 'http://x/do',
                    'submit': {'sel': '#s', 'text': submit},
                    'fields': [
                        {
                            'sel': '#f',
                            'tag': 'input',
                            'type': kind,
                            'name': 'title',
                            'label': 'Title',
                            'required': True,
                        }
                    ],
                }
            ],
            **more,
        }

    def clicks(p: dict) -> bool:
        return any(s['do'] == 'click' for d in plan.rule_cases([p]) for s in d.steps)

    assert clicks(page('http://x/notes', 'Add', login=STEP))
    assert not clicks(page('http://x/notes', 'Delete', login=STEP)) and clicks(
        page('http://x/notes', 'Delete')
    )
    assert not clicks(page('http://x/#/settings', 'Save', login=STEP)) and not clicks(
        page('http://x/notes', 'Change', 'password', login=STEP)
    )
    assert [e['label'] for e in ai.elements(page('http://x/notes', 'Add', login=STEP))] == [
        'Title',
        'Add',
        'New note',
    ]
    assert ai.elements(page('http://x/#/settings', 'Save', login=STEP)) == []
    assert not worth_opening('http://x/users/3/approve', '', 'http://x/', inside=True) and worth_opening(
        'http://x/users/3', '', 'http://x/', inside=True
    )
    draft = plan.rule_cases([page('http://x/notes', 'Add', login=STEP)])[0]
    assert [s['do'] for s in draft.steps] == ['login', 'open']


@browser
def test_a_click_waits_for_a_page_that_moves() -> None:
    import base64

    from qa.studio.browse import Browse

    html = (
        "<!doctype html><style>html{scroll-behavior:smooth} button{transition:margin .4s}</style><div id=m style='height:60px'>Menu</div><div style='height:3000px'></div>"
        "<input id=i onfocus=\"b.style.marginLeft='300px'\"><button id=b onclick=\"document.title='pressed'\">Go</button><div style='height:3000px'></div>"
        "<script>onmousemove = () => m.style.display = 'none'</script><style>html{overflow-anchor:none}</style>"
    )
    with Browse('http://127.0.0.1:9/') as page:
        page.cdp.call(
            'Page.navigate', {'url': 'data:text/html;base64,' + base64.b64encode(html.encode()).decode()}
        )
        page.cdp.wait_for('Page.loadEventFired', 10)
        page.fill('#i', 'x')
        page.evaluate("scrollTo({top: 0, behavior: 'instant'}); 1")
        page.click('#b')
        assert page.state()['title'] == 'pressed'


@browser
def test_a_case_of_the_model_for_a_part_that_a_phone_hides_is_no_bug(tmp_path: Path) -> None:
    app = App()
    studio = Studio(tmp_path / 'studio.sqlite')
    project = studio.add_project(
        name='App', url=app.url, description='', devices=['desktop', 'phone'], may_change=True
    )
    steps = [
        {'do': 'open', 'url': app.url + 'wide'},
        {'do': 'fill', 'sel': '#q', 'value': 'x', 'field': 'Search'},
    ]
    for source in ('ai', 'rule'):
        studio.add_case(
            project.id,
            feature='F',
            title=source,
            kind='positive',
            priority='low',
            page_url=app.url,
            steps=steps,
            checks=[{'check': 'opens'}],
            expected='It opens.',
            source=source,
        )
    app.wide = '<title>W</title><style>@media (max-width:600px){#q{display:none}}</style><input id=q>'
    worker = Worker(studio, tmp_path)
    run = worker.run(project.id, ['desktop', 'phone'])
    worker._jobs.join()
    app.server.shutdown()
    app.server.server_close()
    assert [r.state for r in studio.results(run)] == ['passed', 'passed', 'blocked', 'failed']


def test_a_check_for_the_pressed_button_itself_is_left_out() -> None:
    page = {
        'url': 'http://x/n',
        'title': 'N',
        'headings': [],
        'summary': 'Mark all as read',
        'forms': [],
        'buttons': [{'sel': '#m', 'text': 'Mark all as read'}],
    }
    case = ai.AiCase(
        title='Mark',
        kind='positive',
        priority='low',
        steps=[{'do': 'click', 'element': 1}],
        checks=[{'check': 'text_visible', 'text': 'Mark all as read'}],
        expected='Read.',
    )
    assert ai.to_draft(case, page, ai.elements(page), 'N') is None


def test_pages_of_a_script_app_with_one_title_get_their_own_names() -> None:
    pages = [{'title': 'App', 'url': f'http://x/#/{r}'} for r in ('home', 'calendar', 'u/ann', '')] + [
        {'title': 'Login', 'url': 'http://x/#/in'}
    ]
    inside.name_pages(pages, [{'title': 'Login', 'url': 'http://x/'}])
    assert [p['name'] for p in pages] == ['Home', 'Calendar', 'U ann', 'Start page', 'In']
