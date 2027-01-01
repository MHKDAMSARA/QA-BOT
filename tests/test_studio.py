from __future__ import annotations

import io
import json
import socket
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qa.browsercheck import find_browser
from qa.lab.android import Adb
from qa.studio import ai, plan, xlsx
from qa.studio.android import AndroidLab
from qa.studio.browse import Browse, Guard, Traffic
from qa.studio.db import Studio, StudioError
from qa.studio.explore import explore, normal, worth_opening
from qa.studio.live import LiveScreen
from qa.studio.run import Runner, bug_title, describe, says_not_found
from qa.studio.web import check_url
from qa.studio.worker import Worker, add_draft
from tests import studio_app

CONTACT_PAGE = {
    'url': 'http://127.0.0.1:9/contact',
    'title': 'Contact | Shop',
    'headings': ['Contact us'],
    'links': [],
    'forms': [
        {
            'sel': 'form',
            'method': 'post',
            'action': '/contact',
            'submit': {'sel': '#send', 'text': 'Send'},
            'fields': [
                {
                    'sel': '#name',
                    'tag': 'input',
                    'type': 'text',
                    'name': 'name',
                    'label': 'Name',
                    'required': True,
                },
                {
                    'sel': '#email',
                    'tag': 'input',
                    'type': 'email',
                    'name': 'email',
                    'label': 'Email',
                    'required': True,
                },
                {
                    'sel': '#msg',
                    'tag': 'textarea',
                    'type': 'textarea',
                    'name': 'message',
                    'label': 'Message',
                    'maxlength': 50,
                },
            ],
        }
    ],
}
LOGIN_PAGE = {
    'url': 'http://127.0.0.1:9/login',
    'title': 'Log in',
    'headings': [],
    'links': [],
    'forms': [
        {
            'sel': 'form',
            'method': 'post',
            'action': '/login',
            'submit': {'sel': '#go', 'text': 'Log in'},
            'fields': [
                {
                    'sel': '#user',
                    'tag': 'input',
                    'type': 'text',
                    'name': 'user',
                    'label': 'User name',
                    'required': True,
                },
                {
                    'sel': '#pw',
                    'tag': 'input',
                    'type': 'password',
                    'name': 'password',
                    'label': 'Password',
                    'required': True,
                },
            ],
        }
    ],
}


def _studio(tmp_path: Path) -> Studio:
    return Studio(tmp_path / 'studio.sqlite')


def test_cases_runs_and_bugs_are_stored_and_a_bug_is_filed_once(tmp_path: Path) -> None:
    studio = _studio(tmp_path)
    project = studio.add_project(
        name='Shop', url='http://x/', description='', devices=['phone', 'nothing'], may_change=False
    )
    assert project.devices == ['phone'] and not project.may_change and project.state == 'new'
    case = studio.add_case(
        project.id,
        feature='Contact',
        title='Send empty',
        kind='negative',
        priority='high',
        page_url='http://x/',
        steps=[{'do': 'open', 'url': 'http://x/'}],
        checks=[{'check': 'rejected'}],
        expected='Refused.',
    )
    assert case.code == 'TC-01'
    with pytest.raises(StudioError):
        studio.add_case(
            project.id,
            feature='x',
            title='x',
            kind='odd',
            priority='high',
            page_url='',
            steps=[],
            checks=[],
            expected='',
        )
    run = studio.add_run(project.id, ['phone'])
    assert run.number == 1 and run.state == 'queued'
    first, new = studio.file_bug(
        project.id,
        title='A',
        severity='high',
        case_id=case.id,
        run_id=run.id,
        device='phone',
        expected='e',
        actual='a',
        fingerprint='f',
    )
    again, new_again = studio.file_bug(
        project.id,
        title='A',
        severity='high',
        case_id=case.id,
        run_id=run.id,
        device='phone',
        expected='e',
        actual='a2',
        fingerprint='f',
    )
    assert new and not new_again and first.id == again.id and again.code == 'BUG-1'
    closed = studio.close_fixed(project.id, 'f', run.id)
    assert closed is not None and studio.bug(first.id).state == 'closed'
    assert studio.end_unfinished() == 1 and studio.run(run.id).state == 'stopped'


def test_a_case_edit_is_checked(tmp_path: Path) -> None:
    studio = _studio(tmp_path)
    project = studio.add_project(
        name='Shop', url='http://x/', description='', devices=['desktop'], may_change=False
    )
    case = studio.add_case(
        project.id,
        feature='F',
        title='T',
        kind='positive',
        priority='low',
        page_url='',
        steps=[],
        checks=[],
        expected='E',
    )
    assert studio.update_case(case.id, title='  New title  ', priority='medium').title == 'New title'
    for bad in ({'priority': 'urgent'}, {'title': '   '}, {'steps': '[]'}):
        with pytest.raises(StudioError):
            studio.update_case(case.id, **bad)
    assert not studio.update_case(case.id, enabled=False).enabled


def test_the_rules_write_what_a_qa_engineer_checks_in_a_form() -> None:
    drafts = plan.form_cases(CONTACT_PAGE['forms'][0], CONTACT_PAGE, None)
    titles = [d.title for d in drafts]
    assert titles == [
        'Contact form with valid data',
        'Contact form with Name empty is refused',
        'Contact form with Email empty is refused',
        'Contact form with a wrong email is refused',
        'Message takes at most 50 characters',
    ]
    valid, empty_name = drafts[0], drafts[1]
    assert valid.changes_data and valid.checks == [{'check': 'accepted'}]
    assert {
        'do': 'fill',
        'sel': '#email',
        'value': 'qa.tester+2@example.com',
        'field': 'Email',
    } in valid.steps
    assert {
        'do': 'fill',
        'sel': '#name',
        'value': '',
        'field': 'Name',
    } in empty_name.steps and 'Name = (empty)' in empty_name.test_data
    limit = drafts[-1]
    assert not limit.changes_data and limit.checks[0] == {
        'check': 'max_length',
        'sel': '#msg',
        'max': 50,
        'field': 'Message',
    }


def test_a_login_gets_a_wrong_password_case_and_the_password_is_never_written() -> None:
    drafts = plan.form_cases(LOGIN_PAGE['forms'][0], LOGIN_PAGE, ('tester', 'Very-Secret-1'))
    assert [d.title for d in drafts] == [
        'Log in with the test account',
        'Log in with a wrong password is refused',
    ]
    good = drafts[0]
    assert {'do': 'secret', 'sel': '#pw', 'field': 'Password'} in good.steps
    assert (
        'Very-Secret-1' not in json.dumps([d.__dict__ for d in drafts])
        and '(the test password)' in good.test_data
    )
    assert drafts[1].checks == [{'check': 'rejected'}, {'check': 'not_logged_in'}]


def test_a_reset_form_may_answer_every_name_the_same_way() -> None:
    page = {
        'url': 'http://x/#/forgot',
        'title': 'App',
        'headings': ['Forgot your password?'],
        'links': [],
        'forms': [
            {
                'sel': 'form',
                'method': 'script',
                'action': '',
                'submit': {'sel': '#go', 'text': 'Send reset link'},
                'fields': [
                    {
                        'sel': '#who',
                        'tag': 'input',
                        'type': 'text',
                        'name': '',
                        'label': 'Username or email',
                        'required': True,
                    }
                ],
            }
        ],
    }
    drafts = plan.form_cases(page['forms'][0], page, None)
    assert [d.title for d in drafts] == [
        'Send reset link with valid data',
        'Send reset link with Username or email empty is refused',
    ]
    assert all(d.changes_data for d in drafts)
    items = ai.elements(page)

    def case(value: str) -> ai.AiCase:
        return ai.AiCase(
            title='T',
            kind='negative',
            priority='low',
            expected='E',
            checks=[ai.AiCheck(check='rejected')],
            steps=[ai.AiStep(do='fill', element=1, value=value), ai.AiStep(do='click', element=2)],
        )

    for value, dropped in (('nobody', True), ('', False)):
        draft = ai.to_draft(case(value), page, items, 'F')
        assert draft is not None and ai.wants_a_reset_refused(case(value), draft, items) is dropped
    assert plan.is_email({'label': 'Email address'}) and not plan.is_email({'label': 'Username or email'})


def _field(label: str, **more: object) -> dict:
    return {'sel': '#f', 'tag': 'input', 'type': 'text', 'name': '', 'label': label, 'required': True, **more}


def test_a_thing_gets_a_new_name_at_each_try_and_a_person_keeps_theirs() -> None:
    assert plan.valid_value(_field('Project name')) == ('fill', plan.NEW_NAME)
    assert (
        plan.fresh(plan.NEW_NAME, 1_234_567) == 'QA test 234567' and plan.fresh('as it is', 5) == 'as it is'
    )
    assert plan.valid_value(_field('Project name', maxlength=8)) == ('fill', 'Test val')
    assert plan.valid_value(_field('Your name')) == ('fill', 'Test User') and plan.valid_value(
        _field('Last name')
    ) == ('fill', 'User')
    _steps, data = plan.fill_steps([_field('Team name')])
    assert data == ['Team name = QA test and a new number']


def test_a_form_that_needs_another_user_gets_no_valid_data_case() -> None:
    form = {
        'sel': 'form',
        'method': 'script',
        'submit': {'sel': '#go', 'text': 'Add Member'},
        'fields': [_field('Person’s username')],
    }
    page = {'url': 'http://x/#/departments/4', 'title': 'Departments', 'forms': [form], 'links': []}
    inside_app = {**page, 'login': {'do': 'login'}}
    assert [d.title for d in plan.form_cases(form, inside_app, None)] == [
        'Add Member with Person’s username empty is refused'
    ]
    assert 'Add Member with valid data' in [d.title for d in plan.form_cases(form, page, None)]


def test_a_form_that_is_cleared_after_saving_was_accepted() -> None:
    class Page:
        def __init__(self, status: int) -> None:
            self.traffic = Traffic()
            self.guard = Guard('http://x/')
            self.traffic.sent = ['POST /old', 'POST /api/tickets']
            self.traffic.answers = [
                ('POST http://x/old', 500 if status == 1 else 200),
                ('POST http://x/api/tickets?a=1', 201 if status == 1 else status),
            ]

    def answer(status: int, before: list[str], after: list[str]) -> bool:
        page = Page(status)
        page.traffic.answers = page.traffic.answers[1:]
        return Runner._form_check(
            'accepted', page, {'invalid': after, 'text': 'a'}, {'invalid': before, 'text': 'b'}, 1, 0
        )[0]

    empty = ['title: Please fill out this field.']
    assert answer(201, [], empty)
    assert not answer(400, [], empty)
    assert not answer(201, empty, empty)


def test_the_bugs_of_a_case_that_is_gone_wait_for_a_retest(tmp_path: Path) -> None:
    studio = _studio(tmp_path)
    project = studio.add_project(
        name='Shop', url='http://x/', description='', devices=['desktop'], may_change=False
    )
    run = studio.add_run(project.id, ['desktop'])
    ids = []
    for n in range(2):
        case = studio.add_case(
            project.id,
            feature='F',
            title=f'T{n}',
            kind='positive',
            priority='low',
            page_url='',
            steps=[],
            checks=[],
            expected='E',
        )
        studio.file_bug(
            project.id,
            title='B',
            severity='low',
            case_id=case.id,
            run_id=run.id,
            device='desktop',
            expected='',
            actual='',
            fingerprint=f'{n}',
        )
        ids.append(case.id)
    assert studio.retire_cases(project.id, 'rule', {ids[0]}) == 1
    assert {b.case_id: b.state for b in studio.bugs(project.id)} == {ids[0]: 'new', ids[1]: 'retest'}


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_a_helper_that_screen_readers_skip_needs_no_label(tmp_path: Path) -> None:
    page = tmp_path / 'p.html'
    page.write_text(
        '<!doctype html><textarea id=helper aria-hidden=true tabindex=-1></textarea><textarea id=reached aria-hidden=true></textarea>'
        '<input id=plain>',
        encoding='utf-8',
    )
    with Browse('http://127.0.0.1:9/') as browse:
        browse.cdp.call(
            'Page.setDocumentContent', {'frameId': browse._frame, 'html': page.read_text(encoding='utf-8')}
        )
        assert browse.snapshot()['unlabelled'] == ['#reached', '#plain']


def test_page_cases_and_names() -> None:
    page = {**CONTACT_PAGE, 'links': [{'href': 'http://127.0.0.1:9/', 'text': 'Home'}], 'noAlt': []}
    titles = [d.title for d in plan.page_cases(page, first=True)]
    assert titles[:3] == ['Open Contact', 'Contact fits the screen', 'Links on Contact work']
    assert plan.page_name({'title': '', 'url': 'http://x/about-us'}) == 'About us'
    assert describe({'do': 'fill', 'value': '', 'field': 'Email'}) == 'Leave Email empty'
    assert describe({'do': 'secret', 'field': 'Password'}) == 'Type the test password in Password'


def test_the_guard_keeps_a_tested_page_away_from_this_machine_and_the_private_network() -> None:
    def resolve(host: str, _port: object) -> list[tuple]:
        table = {
            'cdn.example': '93.184.216.34',
            'inside.example': '10.0.0.5',
            'metadata.example': '169.254.169.254',
        }
        return [(socket.AF_INET, 0, 0, '', (table[host], 0))]

    public = Guard('https://shop.example/', resolve)
    assert (
        public.allows('https://shop.example/a')
        and public.allows('https://cdn.example/x.js')
        and public.allows('data:,x')
    )
    for url in (
        'http://127.0.0.1:11434/api/tags',
        'http://localhost:8765/',
        'https://inside.example/',
        'http://metadata.example/',
        'http://[::1]/',
        'http://192.168.1.1/',
    ):
        assert not public.allows(url), url
    local = Guard('http://127.0.0.1:3000/', resolve)
    assert (
        local.allows('http://127.0.0.1:3000/page')
        and not local.allows('http://127.0.0.1:8765/')
        and local.allows('https://cdn.example/')
    )
    assert len(local.blocked) == 1


def test_exploring_skips_what_looks_like_a_change() -> None:
    start = 'http://x/'
    assert worth_opening('http://x/shop', 'Shop', start)
    for url, text in (
        ('http://x/logout', ''),
        ('http://x/a', 'Delete account'),
        ('http://x/menu.pdf', ''),
        ('http://y/', ''),
    ):
        assert not worth_opening(url, text, start)


def test_a_route_after_the_hash_is_a_page_and_opens_again(tmp_path: Path) -> None:
    assert normal('http://X/a#top') == 'http://x/a' and normal('http://x/#/') == 'http://x/'
    assert normal('http://x/#/orders') == 'http://x/#/orders'
    assert not worth_opening('http://x/#/logout', '', 'http://x/')
    if find_browser() is None:
        pytest.skip('no browser')

    class App(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None: ...

        def do_GET(self) -> None:
            body = (
                b"<!doctype html><title>App</title><a href='#/one'>One</a> <a href='#/two'>Two</a><p id=p></p>"
                b"<script>const show = () => p.textContent = 'Page ' + location.hash; onhashchange = show; show()</script>"
            )
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        start = f'http://127.0.0.1:{server.server_address[1]}/'
        with Browse(start) as browse:
            assert [p['url'] for p in explore(browse, start)] == [start, start + '#/one', start + '#/two']
            began = time.monotonic()
            browse.goto(start + '#/two')
            browse.goto(start + '#/one')
            assert time.monotonic() - began < 15 and 'Page #/one' in browse.state()['text']
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    'heading',
    [
        'Not Found',
        '404',
        'Page not found',
        '404 - Page Not Found',
        'Error 404',
        'This page could not be found.',
        'The page cannot be found',
        '404 | Not found',
    ],
)
def test_a_page_that_says_it_does_not_exist(heading: str) -> None:
    assert says_not_found(heading)


@pytest.mark.parametrize(
    'heading',
    [
        '',
        'Lost and found',
        '404 Main Street',
        'Orders',
        'Bugs not found by tests',
        'Not found? Ask us',
        'Founders',
    ],
)
def test_other_headings_are_pages(heading: str) -> None:
    assert not says_not_found(heading)


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_a_link_to_a_route_that_a_script_app_does_not_know_is_a_bug(tmp_path: Path) -> None:
    class App(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None: ...

        def do_GET(self) -> None:
            body = (
                b"<!doctype html><html lang=en><title>App</title><a href='#/one'>One</a> <a href='#/oneview=two'>Two</a><h1 id=t></h1>"
                b"<script>const show = () => t.textContent = ['', '#/one'].includes(location.hash) ? 'Page' : 'Not Found';"
                b'onhashchange = show; show()</script>'
            )
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        studio = _studio(tmp_path)
        project = studio.add_project(
            name='App',
            url=f'http://127.0.0.1:{server.server_address[1]}/',
            description='',
            devices=['desktop'],
            may_change=False,
        )
        worker = Worker(studio, tmp_path)
        worker._prepare(project.id)
        Runner(studio, worker.shots).run(studio.add_run(project.id, ['desktop']).id)
    finally:
        server.shutdown()
        server.server_close()
    bugs = [b for b in studio.bugs(project.id) if 'does not open' in b.title]
    assert len(bugs) == 1 and 'the page says “Not Found”' in bugs[0].actual


def test_a_hidden_send_button_is_enter_and_a_slow_answer_is_awaited() -> None:
    if find_browser() is None:
        pytest.skip('no browser')
    html = (
        b"<!doctype html><title>App</title><form onsubmit='event.preventDefault(); m.textContent=&quot;Checking&quot;;"
        b" setTimeout(() => m.textContent=&quot;Wrong password&quot;, 900)'><input id=u value=a><button id=go BTN>Go</button></form><p id=m></p>"
    )

    class App(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None: ...

        def do_GET(self) -> None:
            hidden = (
                b"aria-hidden=true style='opacity:0;pointer-events:none'" if self.path == '/hidden' else b''
            )
            body = html.replace(b'BTN', hidden)
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), App)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        start = f'http://127.0.0.1:{server.server_address[1]}/'
        with Browse(start) as browse:
            for path, note in (('hidden', 'Enter'), ('shown', '')):
                browse.goto(start + path)
                said = browse.click('#go')
                assert (note in said) if note else said == ''
                assert 'Wrong password' in browse.state()['text']
    finally:
        server.shutdown()
        server.server_close()


def test_an_address_is_checked() -> None:
    assert check_url('my-app.example') == 'https://my-app.example/'
    assert check_url('http://localhost:3000/shop?x=1#top') == 'http://localhost:3000/shop?x=1'
    assert check_url('localhost:3000') == 'http://localhost:3000/'
    for bad in ('javascript:alert(1)', 'ftp://x/', 'http://user:pw@x/', ''):
        with pytest.raises(StudioError):
            check_url(bad)


def test_the_excel_file_is_a_real_workbook() -> None:
    sheet = xlsx.Sheet('Test run', ['ID', 'Result'], [8, 10], results_column=1)
    sheet.add('TC-01', 'Passed')
    sheet.add('TC-02 <x>', 'Failed')
    data = xlsx.workbook([sheet])
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        assert {
            '[Content_Types].xml',
            'xl/workbook.xml',
            'xl/styles.xml',
            'xl/worksheets/sheet1.xml',
        } <= names
        text = z.read('xl/worksheets/sheet1.xml').decode('utf-8')
    assert (
        'TC-02 &lt;x&gt;' in text
        and 'state="frozen"' in text
        and '<autoFilter' in text
        and 'Passed,Failed,Blocked,Not run' in text
    )


def test_a_case_of_the_model_must_use_real_elements() -> None:
    items = ai.elements(CONTACT_PAGE)
    assert [e['kind'] for e in items] == ['field', 'field', 'field', 'submit']
    good = ai.AiCase(
        title='Short message is refused',
        kind='boundary',
        priority='low',
        expected='Refused',
        steps=[ai.AiStep(do='fill', element=3, value='x' * 20), ai.AiStep(do='click', element=4)],
        checks=[ai.AiCheck(check='rejected')],
    )
    draft = ai.to_draft(good, CONTACT_PAGE, items, 'Contact')
    assert draft is not None and draft.source == 'ai' and draft.changes_data
    assert (
        draft.steps[0] == {'do': 'open', 'url': CONTACT_PAGE['url']}
        and draft.steps[-1]['sel'] == CONTACT_PAGE['forms'][0]['submit']['sel']
    )
    for steps in (
        [ai.AiStep(do='fill', element=9, value='x')],
        [ai.AiStep(do='tick', element=1)],
        [ai.AiStep(do='click', element=1)],
    ):
        bad = good.model_copy(update={'steps': steps})
        assert ai.to_draft(bad, CONTACT_PAGE, items, 'Contact') is None
    no_click = good.model_copy(update={'steps': [ai.AiStep(do='fill', element=1, value='a')]})
    assert ai.to_draft(no_click, CONTACT_PAGE, items, 'Contact') is None
    assert 'Very-Secret' not in ai.prompt(_project_stub(), CONTACT_PAGE, items, [])


def _project_stub():
    from qa.studio.db import Project

    return Project(
        1, 'Shop', 'web', 'http://x/', 'A shop', 'tester', 'Very-Secret', True, ['desktop'], 'ready', '', ''
    )


def test_the_pages_show_real_data_only_and_an_empty_start(tmp_path: Path) -> None:
    from qa.studio.web import StudioWeb

    studio = _studio(tmp_path)
    worker = Worker(studio, tmp_path, android_lab=AndroidLab(Adb(exe='Z:/no/such/adb.exe')))
    jobs: list[int] = []
    worker.prepare = lambda project_id: jobs.append(project_id)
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
    home = web.get('/', {}, 'c')
    assert (
        home is not None
        and b'Test your first app' in home.body
        and b'<script src="/static/app.js' in home.body
    )
    answer = web.post('/test/new', {'url': 'javascript:alert(1)', 'about': '<b>x</b>'}, 'c')
    assert (
        answer is not None and b'Give a web address' in answer.body and b'&lt;b&gt;x&lt;/b&gt;' in answer.body
    )
    answer = web.post(
        '/test/new',
        {'url': 'http://127.0.0.1:3000', 'name': '<script>', 'device_phone': '1', 'secret': 'pw'},
        'c',
    )
    assert answer is not None and answer.status == 303 and jobs == [1]
    project = studio.project(1)
    assert project.devices == ['phone'] and project.login_secret == 'pw' and not project.may_change
    page = web.get('/p/1', {}, 'c')
    assert (
        page is not None
        and b'&lt;script&gt;' in page.body
        and b'<script>' not in page.body
        and b'pw' not in page.body
    )
    case = studio.add_case(
        1,
        feature='F',
        title='T',
        kind='positive',
        priority='low',
        page_url='',
        steps=[],
        checks=[],
        expected='E',
    )
    edited = web.post(f'/api/case/{case.id}', {'field': 'priority', 'value': 'HIGH'}, 'c')
    assert edited is not None and json.loads(edited.body) == {'ok': True, 'value': 'high'}
    refused = web.post(f'/api/case/{case.id}', {'field': 'steps', 'value': '[]'}, 'c')
    assert refused is not None and refused.status == 400
    assert web.get('/shot/1/../../x.jpg', {}, 'c') is None and web.get('/run/99', {}, 'c').status == 404
    machines = web.get('/machines', {}, 'c')
    assert (
        machines is not None
        and b'16.0 GB memory' in machines.body
        and b'Get the virtual phone (about 2 GB)' in machines.body
    )


class WatchedScreen(LiveScreen):
    def __init__(self) -> None:
        super().__init__()
        self.frames = self.clicks = 0
        self.addresses: list[str] = []

    def frame(self, run_id: int, jpeg: bytes) -> None:
        self.frames += 1
        super().frame(run_id, jpeg)

    def click(self, run_id: int, x: float, y: float, width: float, height: float) -> None:
        self.clicks += 1
        super().click(run_id, x, y, width, height)

    def address(self, run_id: int, url: str) -> None:
        self.addresses.append(url)
        super().address(run_id, url)


def test_the_live_screen_keeps_the_newest_picture_and_the_last_click() -> None:
    live = LiveScreen()
    live.frame(1, b'not a picture')
    assert live.get(1) is None
    live.frame(1, b'\xff\xd8one')
    live.frame(1, b'\xff\xd8two')
    live.click(1, 683, 225, 1366, 900)
    live.doing(1, 'Click “Send”')
    state = live.get(1).state()
    assert state == {'frame': 2, 'url': '', 'doing': 'Click “Send”', 'point': [0.5, 0.25], 'point_seq': 1}
    assert live.get(1).jpeg == b'\xff\xd8two'
    live.end(1)
    assert live.get(1) is None


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_a_long_button_does_not_make_a_page_wider_than_a_phone() -> None:
    from qa import hubpages
    from qa.hubpages import el

    label = 'Get the official platform tools of Google (about 8 MB) and set them up here'
    body = el(
        'section',
        hubpages.form('/x', 'c', el('button', label, type='submit'), class_='inline'),
        class_='panel',
    )
    html = f"<!doctype html><meta name=viewport content='width=device-width, initial-scale=1'><style>{hubpages.CSS}</style><main class=wrap>{body}</main>"

    class Page(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_address[1]}/'
        with Browse(url) as browse:
            browse.use_device('phone')
            browse.goto(url)
            assert browse.evaluate('document.documentElement.scrollWidth') == 390
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')
def test_a_real_run_finds_the_faults_of_the_test_app(tmp_path: Path) -> None:
    server, url = studio_app.start()
    try:
        studio = _studio(tmp_path)
        project = studio.add_project(
            name='Test shop',
            url=url,
            description='',
            devices=['desktop'],
            may_change=True,
            login_user=studio_app.USER,
            login_secret=studio_app.PASSWORD,
        )
        with Browse(url) as browse:
            pages = explore(browse, url)
        assert [p['title'] for p in pages] == ['Shop | Home', 'Contact', 'Log in']
        for draft in plan.rule_cases(pages, (studio_app.USER, studio_app.PASSWORD)):
            add_draft(studio, project.id, draft)
        run = studio.add_run(project.id, ['desktop'])
        live = WatchedScreen()
        Runner(studio, tmp_path / 'shots', live=live).run(run.id)
        assert live.frames > 5 and live.clicks > 3 and live.addresses[0].startswith(url)
        assert live.get(run.id) is None
        cases = {c.id: c for c in studio.cases(project.id)}
        failed = sorted(cases[r.case_id].title for r in studio.results(run.id) if r.state == 'failed')
        assert failed == [
            'Contact form with Email empty is refused',
            'Contact form with Name empty is refused',
            'Contact form with a wrong email is refused',
            'Links on Shop work',
            'Pictures on Shop have alt text',
        ]
        passed = {cases[r.case_id].title for r in studio.results(run.id) if r.state == 'passed'}
        assert {
            'Log in with the test account',
            'Log in with a wrong password is refused',
            'Message takes at most 50 characters',
            'Contact form with valid data',
        } <= passed
        bugs = studio.bugs(project.id)
        assert len(bugs) == 5 and studio.run(run.id).state == 'done'
        assert any(
            b.title == 'Contact form with Name empty is accepted' and b.severity == 'high' for b in bugs
        )
        steps = studio.steps(next(r.id for r in studio.results(run.id) if r.bug_id))
        assert steps and all((tmp_path / 'shots' / s.picture).is_file() for s in steps if s.picture)
        assert bug_title(cases[bugs[0].case_id], 'rejected', '').endswith('is accepted')
    finally:
        server.shutdown()


def test_the_model_chooses_the_inputs_and_code_decides_the_result() -> None:
    items = ai.elements(CONTACT_PAGE)
    page = {**CONTACT_PAGE, 'summary': 'Contact us Name Email Message Send'}
    guessed = ai.AiCase(
        title='Valid message is sent',
        kind='positive',
        priority='high',
        expected='Sent',
        steps=[ai.AiStep(do='fill', element=1, value='Ann'), ai.AiStep(do='click', element=4)],
        checks=[ai.AiCheck(check='text_visible', text='Message sent successfully')],
    )
    assert ai.to_draft(guessed, page, items, 'Contact').checks == [{'check': 'accepted'}]
    seen = guessed.model_copy(update={'checks': [ai.AiCheck(check='text_visible', text='Contact us')]})
    assert ai.to_draft(seen, page, items, 'Contact').checks == [
        {'check': 'text_visible', 'text': 'Contact us'}
    ]
    long = ai.AiCase(
        title='Too long message',
        kind='boundary',
        priority='low',
        expected='Refused',
        steps=[ai.AiStep(do='fill', element=3, value='LONG:300'), ai.AiStep(do='click', element=4)],
        checks=[ai.AiCheck(check='rejected')],
    )
    draft = ai.to_draft(long, page, items, 'Contact')
    assert (
        draft is not None
        and len(draft.steps[1]['value']) == 300
        and len(draft.steps) == 2
        and not draft.changes_data
    )
    assert draft.checks == [{'check': 'max_length', 'sel': '#msg', 'max': 50, 'field': 'Message'}]
    assert ai.similar(
        'Contact form with invalid email format is refused', 'Contact form with a wrong email is refused'
    )
    assert not ai.similar('Log in with an empty password', 'Log in with a wrong password is refused')


def test_the_model_cannot_write_a_login_that_works(tmp_path: Path) -> None:
    def case(title: str, kind: str, check: str, value: str = 'secret') -> ai.AiCase:
        return ai.AiCase(
            title=title,
            kind=kind,
            priority='high',
            expected='E',
            steps=[
                ai.AiStep(do='fill', element=1, value='ann'),
                ai.AiStep(do='fill', element=2, value=value),
                ai.AiStep(do='click', element=3),
            ],
            checks=[ai.AiCheck(check=check, text='Welcome')],
        )

    class Model:
        def __init__(self, *cases: ai.AiCase) -> None:
            self.cases = list(cases)

        def ask_json(self, *_args: object, **_more: object) -> tuple[ai.AiPlan, str]:
            return ai.AiPlan(cases=self.cases), ''

    form = LOGIN_PAGE['forms'][0]
    no_form = {**LOGIN_PAGE, 'forms': [], 'loose': form['fields'], 'buttons': [form['submit']]}
    model = Model(
        case('Correct account works', 'positive', 'accepted'),
        case('Welcome is shown', 'positive', 'text_visible'),
        case('Goes to the account page', 'negative', 'url_contains'),
    )
    refused = Model(case('Unknown user cannot enter', 'negative', 'rejected'))
    for n, page in enumerate((LOGIN_PAGE, no_form)):
        studio = Studio(tmp_path / f'{n}.sqlite')
        project = studio.add_project(
            name='Shop', url='http://127.0.0.1:9/', description='', devices=['desktop'], may_change=True
        )
        assert ai.make_planner(model)(studio, project, [page]) == 0 and studio.cases(project.id) == []
        assert sum('made up' in e.text for e in studio.events(project_id=project.id)) == 3
        assert ai.make_planner(refused)(studio, project, [page]) == 1
        assert 'must be rejected' in ai.prompt(project, page, ai.elements(page), [])
    assert 'must be rejected' not in ai.prompt(_project_stub(), CONTACT_PAGE, ai.elements(CONTACT_PAGE), [])
    sign_up = {**LOGIN_PAGE, 'headings': ['Create an account']}
    assert not any(e['login'] for e in ai.elements(sign_up))


def test_small_slips_of_the_model_are_put_right() -> None:
    items = ai.elements(CONTACT_PAGE)
    slip = ai.AiCase(
        title='Name and email empty',
        kind='negative',
        priority='high',
        expected='Refused',
        steps=[
            ai.AiStep(do='fill', element=1, value=''),
            ai.AiStep(do='click', element=2),
            ai.AiStep(do='fill', element=4, value='Send'),
            ai.AiStep(do='click', element=4),
            ai.AiStep(do='fill', element=1, value='after'),
        ],
        checks=[ai.AiCheck(check='rejected')],
    )
    draft = ai.to_draft(slip, CONTACT_PAGE, items, 'Contact')
    assert (
        draft is not None
        and [s['do'] for s in draft.steps] == ['open', 'fill', 'click']
        and draft.changes_data
    )


def test_one_page_without_an_answer_does_not_stop_the_others(tmp_path: Path) -> None:
    from qa.llm import LlmError

    class Model:
        fails = ''

        def ask_json(
            self, _purpose: str, _version: str, _system: str, user: str, *_args: object, **_more: object
        ) -> tuple[ai.AiPlan, str]:
            if self.fails and self.fails in user:
                raise LlmError('The answer was cut.')
            button = 4 if '/contact' in user else 3
            return ai.AiPlan(
                cases=[
                    ai.AiCase(
                        title='Name of spaces' if button == 4 else 'Unknown user',
                        kind='negative',
                        priority='low',
                        expected='Refused',
                        steps=[
                            ai.AiStep(do='fill', element=1, value='  '),
                            ai.AiStep(do='click', element=button),
                        ],
                        checks=[ai.AiCheck(check='rejected')],
                    )
                ]
            ), ''

    studio, model = _studio(tmp_path), Model()
    project = studio.add_project(
        name='Shop', url='http://127.0.0.1:9/', description='', devices=['desktop'], may_change=True
    )
    planner = ai.make_planner(model)
    model.fails = '/contact'
    assert planner(studio, project, [CONTACT_PAGE, LOGIN_PAGE]) == 1
    model.fails = ''
    assert planner(studio, project, [CONTACT_PAGE, LOGIN_PAGE]) == 2
    model.fails = '/contact'
    planner(studio, project, [CONTACT_PAGE, LOGIN_PAGE])
    assert len(studio.cases(project.id)) == 2


def test_reading_the_app_again_keeps_ids_history_and_your_choices(tmp_path: Path) -> None:
    studio = _studio(tmp_path)
    project = studio.add_project(
        name='Shop', url='http://x/', description='', devices=['desktop'], may_change=True
    )
    drafts = plan.form_cases(CONTACT_PAGE['forms'][0], CONTACT_PAGE, None)
    first = [studio.save_case(project.id, source='rule', **_fields(d))[0] for d in drafts]
    run = studio.add_run(project.id, ['desktop'])
    result = studio.add_result(run.id, first[1].id, 'desktop')
    studio.update_case(first[0].id, enabled=False)
    again = [studio.save_case(project.id, source='rule', **_fields(d)) for d in drafts[:3]]
    assert [c.id for c, _new in again] == [c.id for c in first[:3]] and not any(new for _c, new in again)
    assert studio.retire_cases(project.id, 'rule', {c.id for c, _new in again}) == 2
    assert [c.code for c in studio.cases(project.id)] == ['TC-01', 'TC-02', 'TC-03']
    assert len(studio.cases(project.id, retired=True)) == 5 and not studio.case(first[0].id).enabled
    assert studio.result(result.id).case_id == first[1].id


def _fields(draft: plan.Draft) -> dict:
    return {
        k: getattr(draft, k)
        for k in (
            'feature',
            'title',
            'kind',
            'priority',
            'page_url',
            'steps',
            'checks',
            'expected',
            'test_data',
            'changes_data',
        )
    }
