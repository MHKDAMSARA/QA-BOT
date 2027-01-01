from __future__ import annotations

import json
import os
import re
import shutil
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from qa import hubpages
from qa.browsercheck import find_browser
from qa.hubpages import Safe, el, join
from qa.icons import icon
from qa.lab.android import wireless
from qa.lab.docker import LabError
from qa.lab.emulator import LICENSE_URL
from qa.lab.machines import APP_FILES, TEMPLATES, Lab, template_for
from qa.studio import android, message, schedule, xlsx
from qa.studio.db import (
    BUG_STATES,
    DEVICES,
    PAGE_LIMITS,
    VISITOR,
    Bug,
    Case,
    Project,
    Result,
    Run,
    Studio,
    StudioError,
)
from qa.studio.desktop import app_file
from qa.studio.run import describe
from qa.studio.summary import (
    Change,
    Gap,
    change,
    failed_tests,
    fix_first,
    gaps,
    not_run,
    outcome,
    percent,
    verdict,
)
from qa.studio.worker import Worker
from qa.upload import safe_name

STUDIO_CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; script-src 'self'; connect-src 'self'; "
    "manifest-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
KIND_WORDS = {
    'positive': 'Positive',
    'negative': 'Negative',
    'boundary': 'Boundary',
    'layout': 'Layout',
    'access': 'Accessibility',
    'speed': 'Speed',
    'permission': 'Permission',
}
SEEN_WORDS = {
    'leak': ('bad', 'Refused, data open'),
    'shown': ('warn', 'Sees the same'),
    'refused': ('good', 'Refused'),
    'own': ('plain', 'Other content'),
    'unknown': ('unknown', 'Not known'),
}
STATE_WORDS = {
    'new': 'New',
    'exploring': 'Reading the app',
    'planning': 'Writing test cases',
    'ready': 'Ready',
    'failed': 'Failed',
    'queued': 'Waiting',
    'running': 'Running',
    'done': 'Done',
    'stopped': 'Stopped',
    'passed': 'Passed',
    'skipped': 'Not run',
    'waiting': 'Waiting',
    'blocked': 'Blocked',
    'confirmed': 'Confirmed',
    'fixed': 'Fixed',
    'retest': 'Retest',
    'closed': 'Closed',
    'high': 'High',
    'medium': 'Medium',
    'low': 'Low',
    'working': 'Working',
}
APP_KINDS = {'web': 'Web app', 'linux': 'Linux app', 'windows': 'Windows app', 'android': 'Android app'}
VIRTUAL_CHOICE = 'qa-virtual-phone'
YOURS = 'yours:'
_PORT_WORDS = {
    'other': "Another emulator (not QA Bot's phone) uses {serial}. QA Bot does not touch it; stop it to use the virtual phone.",
    'unknown': 'An emulator on {serial} does not answer, so QA Bot cannot tell whether it is its phone. Try again in a minute.',
    'leftover': "QA Bot's virtual phone from an earlier start of the hub is still running. Nothing is tested on it until "
    'it is started again: Start does that (or Stop ends it).',
    'unsure': 'An emulator named qa-phone that this hub did not start uses {serial}, and it does not tell its folder (it may be '
    'the phone of a second QA Bot on this computer). QA Bot does not touch it: stop it (adb -s {serial} emu kill) '
    'to use the virtual phone.',
}
_PORT_PILLS = {
    'other': 'Port in use',
    'unknown': 'Not answering',
    'leftover': 'Left running',
    'unsure': 'Port in use',
}
_ID = r'(\d{1,9})'


class Auditor(Protocol):
    def start(
        self, url: str, devices: list[str], purpose: str, words: str, client: str, *, strict: bool = True
    ) -> str: ...

    def get(self, report_id: str) -> Any: ...


@dataclass
class Answer:
    status: int = 200
    body: bytes = b''
    content_type: str = 'text/html; charset=utf-8'
    headers: dict[str, str] = field(default_factory=dict)


def redirect(path: str) -> Answer:
    return Answer(303, headers={'Location': path})


def as_json(data: Any, status: int = 200) -> Answer:
    return Answer(status, json.dumps(data).encode('utf-8'), 'application/json; charset=utf-8')


def pill(state: str, label: str | None = None) -> Safe:
    mark = icon(state) if state in ('passed', 'failed') else Safe('')
    return el('span', mark, label or STATE_WORDS.get(state, state.capitalize()), class_=f'pill {state}')


def when(iso: str) -> str:
    if not iso:
        return ''
    try:
        moment = datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone()
    except ValueError:
        return iso
    return moment.strftime('%d %b %Y, %H:%M')


def seconds_between(start: str, end: str) -> int:
    try:
        a = datetime.fromisoformat(start.replace('Z', '+00:00'))
        b = datetime.fromisoformat(end.replace('Z', '+00:00'))
    except ValueError:
        return 0
    return max(0, int((b - a).total_seconds()))


def duration(seconds: int) -> str:
    if seconds < 60:
        return f'{seconds} s'
    return (
        f'{seconds // 60} min {seconds % 60:02d} s'
        if seconds < 3600
        else f'{seconds // 3600} h {seconds % 3600 // 60} min'
    )


def heading(
    title: str,
    *,
    sub: object = '',
    crumbs: list[tuple[str, str]] | None = None,
    actions: list[Safe] | None = None,
) -> Safe:
    trail = Safe('')
    if crumbs:
        parts: list[object] = []
        for n, (name, href) in enumerate(crumbs):
            if n:
                parts.append(el('span', '/', class_='sep'))
            parts.append(el('a', name, href=href))
        trail = el('nav', *parts, class_='crumbs', aria_label='Breadcrumb')
    left = el('div', trail, el('h1', title), el('p', sub, class_='sub') if sub else Safe(''))
    return el('div', left, el('div', *(actions or []), class_='actions-row'), class_='page-head')


def machine_of(project: Project) -> str:
    if project.kind == 'android':
        return 'Android phone'
    return f'{TEMPLATES[project.kind].title} test machine' if project.kind in TEMPLATES else ''


def picture_answer(data: bytes, cache: str) -> Answer:
    kind = 'image/png' if data.startswith(b'\x89PNG') else 'image/jpeg'
    return Answer(200, data, kind, {'Cache-Control': cache})


def run_pill(run: Run, counts: dict[str, int]) -> Safe:
    return pill(*outcome(run, counts))


def run_name(run: Run) -> str:
    return f'Run {run.number}' + (' · failed tests only' if run.picks else '')


def tally(counts: dict[str, int]) -> str:
    left = not_run(counts)
    return f'{counts["passed"]} passed · {counts["failed"]} failed' + (f' · {left} not run' if left else '')


def rate(passed: int, ran: int) -> Safe:
    if not ran:
        return el('span', '-', class_='faint')
    return el('span', f'{percent(passed, ran)}%', el('small', f'{passed} of {ran}'), class_='rate')


def check_url(text: str) -> str:
    text = text.strip()
    if text and not re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://', text):
        if re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)', text):
            raise StudioError(
                'Give a web address that starts with http:// or https://, like https://my-app.example.'
            )
        local = re.match(r'^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)', text)
        text = ('http://' if local else 'https://') + text
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise StudioError(
            'Give a web address that starts with http:// or https://, like https://my-app.example.'
        )
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or '/', parts.query, ''))


def is_local(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    return host in ('localhost', '127.0.0.1', '::1') or host.endswith('.localhost')


def memory_gb() -> tuple[float, float] | None:
    if os.name == 'nt':
        import ctypes

        class _Status(ctypes.Structure):
            _fields_ = [
                ('length', ctypes.c_ulong),
                ('load', ctypes.c_ulong),
                ('total', ctypes.c_ulonglong),
                ('free', ctypes.c_ulonglong),
                ('page_total', ctypes.c_ulonglong),
                ('page_free', ctypes.c_ulonglong),
                ('virtual_total', ctypes.c_ulonglong),
                ('virtual_free', ctypes.c_ulonglong),
                ('extended', ctypes.c_ulonglong),
            ]

        status = _Status()
        status.length = ctypes.sizeof(_Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.total / 1024**3, status.free / 1024**3
        return None
    try:
        info = dict(
            line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines() if ':' in line
        )
        return int(info['MemTotal'].split()[0]) / 1024**2, int(info['MemAvailable'].split()[0]) / 1024**2
    except (OSError, KeyError, ValueError):
        return None


def model_server(base_url: str, timeout: float = 2.0) -> list[str] | None:
    try:
        with urllib.request.urlopen(base_url.rstrip('/') + '/api/tags', timeout=timeout) as answer:
            data = json.loads(answer.read().decode('utf-8'))
    except (OSError, ValueError):
        return None
    return [str(m.get('name')) for m in data.get('models') or []]


def meter(counts: dict[str, int]) -> Safe:
    total = sum(counts[state] for state in ('passed', 'failed')) + not_run(counts)
    if not total:
        return Safe('')
    failed = max(10, round(1000 * counts['failed'] / total)) if counts['failed'] else 0
    passed = min(round(1000 * counts['passed'] / total), 1000 - failed)
    return el(
        'svg',
        el('rect', width=str(passed), height='10', class_='meter-passed'),
        el('rect', x=str(passed), width=str(failed), height='10', class_='meter-failed'),
        viewBox='0 0 1000 10',
        preserveAspectRatio='none',
        class_='meter',
        role='img',
        aria_label=tally(counts),
    )


def outcome_line(counts: dict[str, int]) -> Safe:
    line, left = meter(counts), not_run(counts)
    if not line:
        return line
    return el(
        'div',
        line,
        el(
            'p',
            el('span', el('b', str(counts['passed'])), ' passed', class_='passed'),
            el(
                'span',
                el('b', str(counts['failed'])),
                ' failed',
                class_='failed' if counts['failed'] else None,
            ),
            el('span', el('b', str(left)), ' not run') if left else Safe(''),
        ),
        class_='outcome',
    )


class StudioWeb:
    def __init__(
        self,
        studio: Studio,
        worker: Worker,
        folder: Path,
        *,
        model: str = '',
        model_url: str = 'http://127.0.0.1:11434',
        machine: Callable[[], dict[str, Any]] | None = None,
        lab: Lab | None = None,
        uploads: Path | None = None,
        auditor: Auditor | None = None,
    ) -> None:
        self.studio = studio
        self.worker = worker
        self.folder = folder
        self.model = model
        self.model_url = model_url
        self._machine = machine
        self.lab = lab
        self.uploads = uploads or folder / 'uploads'
        self.auditor = auditor

    def sidebar(self, project: Project | None = None, section: str = '') -> Safe:
        code_paths = {path for _name, path in hubpages.CODE_TABS}
        if section in code_paths:
            section = 'code'

        def link(name: str, sign: str, href: str, on: bool, count: int = 0) -> Safe:
            return el(
                'a',
                icon(sign),
                el('span', name, class_='name'),
                el('span', str(count), class_='count') if count else Safe(''),
                href=href,
                class_='nav on' if on else 'nav',
            )

        parts: list[Safe] = [
            link('Projects', 'projects', '/', section == 'projects'),
            link('All bugs', 'bug', '/bugs', section == 'bugs', len(self.studio.bugs(open_only=True))),
        ]
        apps = self.studio.projects()[:8]
        if project is not None and all(p.id != project.id for p in apps):
            apps = [project, *apps[:7]]
        if apps:
            parts.append(el('div', 'Your apps', class_='group-title'))
            parts += [
                link(p.name, p.kind, f'/p/{p.id}', project is not None and p.id == project.id) for p in apps
            ]
        parts += [
            el('div', 'Tools', class_='group-title'),
            link('Audit any website', 'search', '/new', section == '/new'),
            link('Code checks', 'code', '/dashboard', section == 'code'),
            link('Test lab', 'lab', '/machines', section == 'lab'),
            link('Messages', 'mail', '/messages', section == 'messages'),
        ]
        return el('nav', *parts, class_='side-nav', aria_label='Main')

    def tabs(self, project: Project, section: str) -> Safe:
        base = f'/p/{project.id}'
        last = (self.studio.runs(project.id, limit=1) or [None])[0]
        live = last is not None and last.state in ('queued', 'running')
        found = [
            ('overview', 'Overview', base, 0),
            ('cases', 'Test cases', f'{base}/cases', len(self.studio.cases(project.id))),
            ('runs', 'Runs', f'{base}/runs', 0),
            ('pbugs', 'Bugs', f'{base}/bugs', len(self.studio.bugs(project.id, open_only=True))),
        ]
        if live or section == 'live':
            found.insert(1, ('live', 'Live', f'{base}/live', 0))
        found.append(('map', 'App map', f'{base}/map', 0))
        if project.kind == 'web':
            found += [
                ('access', 'Who sees what', f'{base}/access', 0),
                ('audit', 'Website audit', f'{base}/audit', 0),
            ]
        found.append(('settings', 'Settings', f'{base}/settings', 0))
        return el(
            'nav',
            *[
                el(
                    'a',
                    name,
                    el('span', str(count), class_='count') if count else Safe(''),
                    href=href,
                    class_='on' if key == section else None,
                    aria_current='page' if key == section else None,
                )
                for key, name, href, count in found
            ],
            class_='tabs',
            aria_label=project.name,
        )

    def _page(
        self,
        title: str,
        body: Safe,
        csrf: str,
        head: Safe | None = None,
        *,
        status: int = 200,
        project: Project | None = None,
        section: str = '',
        refresh: int = 0,
    ) -> Answer:
        data = hubpages.page(
            title,
            body,
            csrf=csrf,
            script=True,
            head=head,
            nav=self.sidebar(project, section),
            refresh=refresh,
            tabs=self.tabs(project, section) if project is not None else None,
        )
        return Answer(status, data, headers={'Content-Security-Policy': STUDIO_CSP})

    def _project_head(
        self, project: Project, csrf: str, title: str, *, sub: object = '', extra: list[Safe] | None = None
    ) -> Safe:
        busy = project.state in ('exploring', 'planning')
        cases = self.studio.cases(project.id, enabled_only=True)
        run = hubpages.form(
            f'/p/{project.id}/run',
            csrf,
            el(
                'button',
                icon('play'),
                'Run all tests',
                type='submit',
                class_='primary',
                disabled=busy or not cases,
            ),
            class_='inline',
        )
        again = self._again_button(project, csrf)
        return heading(title, sub=sub, actions=[*(extra or []), again, run])

    def get(self, path: str, query: dict[str, str], csrf: str) -> Answer | None:
        try:
            if path == '/':
                return self._home(csrf, query.get('done', ''))
            if path == '/test/new':
                return self._new(csrf, kind=query.get('kind', ''))
            if path == '/bugs':
                return self._bugs(csrf, query.get('show', 'open'))
            if path == '/machines':
                return self._machines(csrf, query.get('done', ''), query.get('problem', ''))
            if path == '/messages':
                return self._messages(csrf, query.get('done', ''))
            if m := re.fullmatch(rf'/p/{_ID}', path):
                return self._overview(int(m[1]), csrf, query.get('done', ''))
            if m := re.fullmatch(rf'/p/{_ID}/settings', path):
                return self._settings(int(m[1]), csrf, query.get('done', ''))
            if m := re.fullmatch(rf'/p/{_ID}/cases', path):
                return self._cases(int(m[1]), csrf)
            if m := re.fullmatch(rf'/p/{_ID}/runs', path):
                return self._runs(int(m[1]), csrf)
            if m := re.fullmatch(rf'/p/{_ID}/live', path):
                return self._live_page(int(m[1]), csrf)
            if m := re.fullmatch(rf'/p/{_ID}/bugs', path):
                return self._project_bugs(int(m[1]), csrf, query.get('show', 'open'))
            if m := re.fullmatch(rf'/p/{_ID}/(?:map|pages)', path):
                return self._map(int(m[1]), csrf)
            if m := re.fullmatch(rf'/p/{_ID}/access', path):
                return self._access(int(m[1]), csrf, query.get('done', ''), query.get('who', ''))
            if m := re.fullmatch(rf'/p/{_ID}/audit', path):
                return self._audit(int(m[1]), csrf)
            if m := re.fullmatch(rf'/p/{_ID}/screen\.jpg', path):
                picture = self.folder / 'shots' / 'apps' / f'{int(m[1])}.jpg'
                if picture.is_file():
                    return picture_answer(picture.read_bytes(), 'no-cache')
                return Answer(404, b'There is no picture.', 'text/plain; charset=utf-8')
            if m := re.fullmatch(rf'/run/{_ID}', path):
                return self._run(int(m[1]), csrf)
            if m := re.fullmatch(rf'/run/{_ID}/r/{_ID}', path):
                return self._result(int(m[1]), int(m[2]), csrf)
            if m := re.fullmatch(rf'/run/{_ID}/report', path):
                return self._report(int(m[1]), csrf)
            if m := re.fullmatch(rf'/run/{_ID}/export\.xlsx', path):
                return self._export(int(m[1]))
            if m := re.fullmatch(rf'/bug/{_ID}', path):
                return self._bug(int(m[1]), csrf, query.get('done', ''))
            if m := re.fullmatch(rf'/api/project/{_ID}/feed', path):
                return self._feed(int(m[1]), _number(query.get('after', '0')))
            if m := re.fullmatch(rf'/api/run/{_ID}/live', path):
                return self._live(int(m[1]), _number(query.get('after', '0')))
            if m := re.fullmatch(rf'/api/run/{_ID}/frame\.jpg', path):
                return self._frame(int(m[1]))
            if m := re.fullmatch(rf'/shot/{_ID}/({_ID}-{_ID}\.jpg)', path):
                return self._shot(int(m[1]), m[2])
        except StudioError as err:
            return self._page('Not found', el('p', str(err), class_='warn'), csrf, status=404)
        return None

    def post(self, path: str, form: dict[str, str], csrf: str) -> Answer | None:
        try:
            if path == '/test/new':
                return self._create(form, csrf)
            if path.startswith('/messages/'):
                return self._save_messages(path.removeprefix('/messages/'), form)
            if m := re.fullmatch(rf'/p/{_ID}/password', path):
                return self._password(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/account', path):
                return self._account(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/schedule', path):
                return self._schedule(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/run', path):
                return self._start(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/run-failed', path):
                return self._start_failed(int(m[1]))
            if m := re.fullmatch(rf'/p/{_ID}/prepare', path):
                project = self.studio.project(int(m[1]))
                if project.kind == 'web' and form.get('pages', '').isdecimal():
                    self.studio.update_project(project.id, max_pages=int(form['pages']))
                self.worker.prepare(project.id)
                return redirect(f'/p/{project.id}')
            if m := re.fullmatch(rf'/p/{_ID}/access', path):
                return self._decide(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/second-user', path):
                return self._second_user(int(m[1]), form)
            if m := re.fullmatch(rf'/p/{_ID}/audit', path):
                return self._start_audit(int(m[1]))
            if m := re.fullmatch(rf'/p/{_ID}/delete', path):
                project = self.studio.project(int(m[1]))
                if project.state in ('exploring', 'planning') or any(
                    r.state in ('queued', 'running') for r in self.studio.runs(project.id, limit=100)
                ):
                    return redirect(
                        f'/p/{project.id}?problem='
                        + urllib.parse.quote(
                            'QA Bot is working on this project now. Stop its run, or wait until the app is read, then delete it.'
                        )
                    )
                for run in self.studio.runs(project.id, limit=100000):
                    shutil.rmtree(self.folder / 'shots' / str(run.id), ignore_errors=True)
                removed = ''
                if project.kind == 'android' and android.installed_on(
                    config := android.load_config(self.folder, project)
                ):
                    self.worker.forget_android(config)
                    removed = (
                        ' QA Bot removes the app from the phone where it installed it, if that phone is connected now '
                        '(the Test lab page says what was done).'
                    )
                shutil.rmtree(self.folder / 'apps' / str(project.id), ignore_errors=True)
                (self.folder / 'shots' / 'apps' / f'{project.id}.jpg').unlink(missing_ok=True)
                self.studio.delete_project(project.id)
                return redirect('/?done=' + urllib.parse.quote(('The project was deleted.' + removed)[:300]))
            if m := re.fullmatch(rf'/run/{_ID}/stop', path):
                run = self.studio.run(int(m[1]))
                self.worker.stop(run.id)
                return redirect(f'/run/{run.id}')
            if m := re.fullmatch(rf'/bug/{_ID}/state', path):
                bug = self.studio.set_bug_state(int(m[1]), form.get('state', ''))
                return redirect(
                    f'/bug/{bug.id}?done='
                    + urllib.parse.quote(f'{bug.code} is now {STATE_WORDS[bug.state].lower()}.')
                )
            if m := re.fullmatch(rf'/api/case/{_ID}', path):
                return self._edit_case(int(m[1]), form)
            if path.startswith('/lab/android/'):
                return self._android_action(path.removeprefix('/lab/android/'), form)
        except StudioError as err:
            if path.startswith('/api/'):
                return as_json({'ok': False, 'error': str(err)}, 400)
            return self._page('Not done', el('p', str(err), class_='warn'), csrf, status=400)
        return None

    def _again_button(self, project: Project, csrf: str) -> Safe:
        if project.state in ('exploring', 'planning') or self._running(project.id):
            return Safe('')
        failed = failed_tests(self.studio.cases(project.id), self.studio.latest(project.id)[2])
        return (
            hubpages.form(
                f'/p/{project.id}/run-failed',
                csrf,
                el(
                    'button',
                    icon('again'),
                    f'Run {len(failed)} failed test{"s" if len(failed) != 1 else ""}',
                    type='submit',
                ),
                class_='inline',
            )
            if failed
            else Safe('')
        )

    def _running(self, project_id: int) -> bool:
        return any(r.state in ('queued', 'running') for r in self.studio.runs(project_id, limit=100))

    def _project_numbers(self, project: Project) -> dict[str, Any]:
        last, again, results = self.studio.latest(project.id)
        counts = self.studio.count(results) if last else {}
        return {
            'last': last,
            'again': again,
            'results': results,
            'counts': counts,
            'passed': counts.get('passed', 0),
            'ran': counts.get('passed', 0) + counts.get('failed', 0),
            'bugs': self.studio.bugs(project.id, open_only=True),
            'cases': len(self.studio.cases(project.id)),
        }

    def _change(self, project: Project, last: Run | None, results: list[Result]) -> Change | None:
        if last is None or last.state != 'done':
            return None
        before = next(
            (
                r
                for r in self.studio.runs(project.id, limit=50)
                if r.number < last.number and r.state == 'done' and not r.picks
            ),
            None,
        )
        return None if before is None else change(before, self.studio.results(before.id), results)

    def _gaps(self, project: Project, last: Run | None, results: list[Result]) -> list[Gap]:
        return gaps(
            project,
            [snap for _url, _title, snap in self.studio.pages(project.id)],
            self.studio.cases(project.id),
            last,
            results,
            self.studio.access(project.id),
        )

    def _change_panel(self, project: Project, found: Change) -> Safe:
        cases = {c.id: c for c in self.studio.cases(project.id, retired=True)}
        parts = []
        for state, label, entries in (
            ('failed', 'Now fail', found.broken),
            ('failed', 'New, and fail', found.new_failed),
            ('passed', 'Now pass', found.fixed),
            ('warn', 'Still fail', found.still),
        ):
            screens: dict[int, list[str]] = {}
            for case_id, device in entries:
                screens.setdefault(case_id, []).append(device)
            if not entries:
                continue
            rows = [
                el(
                    'li',
                    cases[i].title if i in cases else '?',
                    el('span', ', '.join(devices), class_='faint'),
                )
                for i, devices in screens.items()
            ]
            more = [el('li', f'and {len(rows) - 5} more', class_='faint')] if len(rows) > 5 else []
            parts.append(
                el(
                    'div',
                    pill(state, f'{len(entries)} {label[0].lower()}{label[1:]}'),
                    el('ul', *rows[:5], *more),
                    class_='change',
                )
            )
        return el(
            'section',
            el(
                'div',
                el('h2', 'What changed'),
                el('a', f'against run {found.before.number}', href=f'/run/{found.before.id}', class_='small'),
                class_='card-head',
            ),
            *(
                parts
                or [
                    el(
                        'p',
                        'Every test that ran in both runs has the same result, and none of them fails.',
                        class_='faint',
                    )
                ]
            ),
            class_='panel',
        )

    def _gaps_panel(self, found: list[Gap]) -> Safe:
        rows = []
        for gap in found:
            items = (
                el(
                    'details',
                    el('summary', 'Show them'),
                    el(
                        'ul',
                        *[el('li', item) for item in gap.items[:30]],
                        *([el('li', f'and {len(gap.items) - 30} more')] if len(gap.items) > 30 else []),
                    ),
                )
                if gap.items
                else Safe('')
            )
            rows.append(el('li', el('b', gap.title), el('span', gap.text), items))
        return el(
            'section',
            el(
                'div',
                el('h2', 'Not tested'),
                el('span', 'The pass rate says nothing about these.', class_='small'),
                class_='card-head',
            ),
            el('ul', *rows, class_='gaps') if rows else Safe(''),
            el(
                'p',
                'QA Bot never decides who may see whose data, and never checks attacks, many users at once, or whether a text is true. '
                'A person has to look at those.',
                class_='hint',
            ),
            class_='panel',
            id='not-tested',
        )

    def _fix_first(self, bugs: list[Bug], names: dict[int, str]) -> Safe:
        first = fix_first(bugs)
        if not first:
            return Safe('')
        return el(
            'section',
            el(
                'div',
                el('h2', 'Fix these first'),
                el(
                    'a',
                    f'All {len(bugs)} open bugs' if len(bugs) > 1 else 'All bugs',
                    href='/bugs',
                    class_='small',
                ),
                class_='card-head',
            ),
            self._bug_table(first, names, short=True),
            class_='panel',
        )

    def _home(self, csrf: str, done: str) -> Answer:
        projects = self.studio.projects()
        message = el('p', done[:200], class_='note') if done else Safe('')
        head = heading(
            'Projects', actions=[el('a', icon('plus'), 'New project', href='/test/new', class_='btn primary')]
        )
        if not projects:
            empty = el(
                'section',
                el('h2', 'Test your first app'),
                el(
                    'p',
                    'Give QA Bot a web app, or the file of a desktop app. It reads the app, writes the test cases a QA '
                    'engineer would write, runs them and reports every bug with its steps and pictures.',
                ),
                el(
                    'div',
                    el('a', icon('plus'), 'New project', href='/test/new', class_='btn primary'),
                    el('a', 'Website audit (read-only)', href='/new', class_='btn'),
                    class_='actions-row',
                ),
                class_='panel empty',
            )
            return self._page('Projects', join([message, empty]), csrf, head, section='projects')
        runs = self.studio.runs(limit=6)
        bugs = self.studio.bugs(open_only=True)
        rows = []
        for project in projects:
            n = self._project_numbers(project)
            last = n['last']
            moved = self._change(project, last, n['results'])
            where = project.url if project.kind == 'web' else project.url.removeprefix('app:')
            score = [
                el(
                    'div',
                    run_pill(last, n['counts']) if last else pill(project.state),
                    el('span', f'{percent(n["passed"], n["ran"])}% passed', class_='muted')
                    if n['ran']
                    else Safe(''),
                    class_='app-result',
                )
            ]
            if n['ran']:
                score.append(meter(n['counts']))
            if moved:
                score.append(
                    el('span', f'{moved.words()} since run {moved.before.number}'.capitalize(), class_='sub')
                )
            started = (
                f'Run {last.number}{" and " + str(n["again"][-1].number) if n["again"] else ""}'
                if last
                else 'No run yet'
            )
            found = len(n['bugs'])
            rows.append(
                el(
                    'li',
                    el(
                        'div',
                        el('span', icon(project.kind), class_='app-sign'),
                        el(
                            'div',
                            el('a', project.name, href=f'/p/{project.id}', class_='app-name'),
                            el('span', where, class_='sub'),
                        ),
                        class_='app-title',
                    ),
                    el('div', *score, class_='app-score'),
                    el(
                        'div',
                        started,
                        el('span', when(last.started_at or last.created_at), class_='sub')
                        if last
                        else Safe(''),
                        class_='hide-sm',
                    ),
                    el(
                        'a',
                        f'{found} bug{"s" if found != 1 else ""}',
                        href=f'/p/{project.id}/bugs',
                        class_='app-bugs',
                    )
                    if found
                    else el('span', 'No bugs', class_='app-bugs faint'),
                )
            )
        table = el('ul', *rows, class_='apps')
        names = {p.id: p.name for p in projects}
        counts = {r.id: self.studio.counts(r.id) for r in runs}
        recent = [
            el(
                'tr',
                el(
                    'td',
                    el('a', f'{names.get(r.project_id, "?")} · run {r.number}', href=f'/run/{r.id}'),
                    el('span', 'failed tests only', class_='sub') if r.picks else Safe(''),
                ),
                el('td', run_pill(r, counts[r.id])),
                el('td', tally(counts[r.id])),
                el('td', ', '.join(r.devices), class_='hide-sm'),
                el('td', when(r.started_at or r.created_at), class_='faint hide-sm'),
            )
            for r in runs
        ]
        recent_panel = (
            el(
                'section',
                el('div', el('h2', 'Recent runs'), class_='card-head'),
                el(
                    'div',
                    el(
                        'table',
                        el(
                            'thead',
                            el(
                                'tr',
                                el('th', 'Run'),
                                el('th', 'Result'),
                                el('th', 'Tests'),
                                el('th', 'Screens', class_='hide-sm'),
                                el('th', 'Started', class_='hide-sm'),
                            ),
                        ),
                        el('tbody', *recent),
                    ),
                    class_='scroll-x',
                ),
                class_='panel',
            )
            if recent
            else Safe('')
        )
        return self._page(
            'Projects',
            join([message, table, self._fix_first(bugs, names), recent_panel]),
            csrf,
            head,
            section='projects',
        )

    def _kind_picker(self, kind: str) -> Safe:
        browser = bool(self.machine()['browser'])
        docker = self.lab.ready() if self.lab is not None else False
        android_check = self.worker.android.check()
        phone_ok = android_check['virtual']['installed'] or any(
            d['state'] == 'device' for d in android_check['devices']
        )

        def option(key: str, title: str, text: str, ready: bool, href: str) -> Safe:
            inner = [
                icon({'desktop': 'windows', 'mobile': 'android'}.get(key, key)),
                el('b', title),
                el('span', text),
            ]
            if not ready:
                return el('div', *inner, class_='kind-opt off')
            return el('a', *inner, href=href, class_='kind-opt on' if key == kind else 'kind-opt')

        return el(
            'div',
            option(
                'web',
                'Web app',
                'A website or web app, at desktop, tablet and phone size.'
                if browser
                else 'Needs Edge, Chrome or Chromium on this machine.',
                browser,
                '/test/new',
            ),
            option(
                'desktop',
                'Desktop app',
                'A Linux program, or a Windows program (.exe) in Wine, in a sealed machine.'
                if docker
                else 'Needs Docker on this machine (see Test lab).',
                docker,
                '/test/new?kind=desktop',
            ),
            option(
                'mobile',
                'Mobile app',
                "An Android app (.apk), tested on QA Bot's virtual phone (Android 14)."
                if phone_ok
                else "An Android app (.apk). Get QA Bot's virtual phone once in the Test lab.",
                True,
                '/test/new?kind=mobile',
            ),
            class_='kind-picker',
        )

    def _new(
        self, csrf: str, problem: str = '', values: dict[str, str] | None = None, *, kind: str = ''
    ) -> Answer:
        if kind == 'desktop':
            return self._new_desktop(csrf, problem, values)
        if kind == 'mobile':
            return self._new_mobile(csrf, problem, values)
        v = values or {}
        devices = set(v.get('devices', 'desktop,phone').split(','))
        sizes = {'desktop': '1366 × 900', 'tablet': '820 × 1180', 'phone': '390 × 844'}

        def part(title: str, *children: object) -> Safe:
            return el('section', el('div', el('h2', title), class_='card-head'), *children, class_='panel')

        body = join(
            [
                self._kind_picker('web'),
                el('p', problem, class_='warn') if problem else Safe(''),
                hubpages.form(
                    '/test/new',
                    csrf,
                    part(
                        '1. The app',
                        el('label', 'Web address', for_='url'),
                        el(
                            'input',
                            type='url',
                            name='url',
                            id='url',
                            value=v.get('url', ''),
                            placeholder='https://my-app.example',
                            required=True,
                        ),
                        el(
                            'p',
                            'A web app that runs now: on this computer (http://localhost:3000) or on the internet.',
                            class_='hint',
                        ),
                        el('label', 'Name (optional)', for_='name'),
                        el(
                            'input',
                            type='text',
                            name='name',
                            id='name',
                            value=v.get('name', ''),
                            maxlength='60',
                        ),
                    ),
                    part(
                        '2. What the app does',
                        el('label', 'Description', for_='about'),
                        el(
                            'textarea',
                            v.get('about', ''),
                            name='about',
                            id='about',
                            maxlength='2000',
                            placeholder='For example: a hotel website. Guests search for rooms by date and book one with their name and email.',
                        ),
                        el(
                            'p',
                            'Write it the way you would tell a new QA engineer. The local AI model reads it and adds test cases for these journeys.',
                            class_='hint',
                        ),
                    ),
                    part(
                        '3. Test account (optional)',
                        el(
                            'p',
                            'For apps with a login. With the permission below, QA Bot logs in and tests the pages behind the login too. '
                            'The password is only typed into the login form. It never goes to the AI model and is never shown in a report. '
                            'Pictures of these pages are saved, so use an account with made-up data.',
                            class_='hint',
                        ),
                        el(
                            'div',
                            el(
                                'div',
                                el('label', 'User name or email', for_='user'),
                                el(
                                    'input',
                                    type='text',
                                    name='user',
                                    id='user',
                                    value=v.get('user', ''),
                                    autocomplete='off',
                                ),
                            ),
                            el(
                                'div',
                                el('label', 'Password', for_='secret'),
                                el(
                                    'input',
                                    type='password',
                                    name='secret',
                                    id='secret',
                                    autocomplete='new-password',
                                ),
                            ),
                            class_='field-row',
                        ),
                        el(
                            'p',
                            'A second, ordinary user (optional): QA Bot opens the pages of the first one with it too, and shows you who sees what.',
                            class_='hint',
                        ),
                        el(
                            'div',
                            el(
                                'div',
                                el('label', 'Second user name or email', for_='user2'),
                                el(
                                    'input',
                                    type='text',
                                    name='user2',
                                    id='user2',
                                    value=v.get('user2', ''),
                                    autocomplete='off',
                                ),
                            ),
                            el(
                                'div',
                                el('label', 'Password', for_='secret2'),
                                el(
                                    'input',
                                    type='password',
                                    name='secret2',
                                    id='secret2',
                                    autocomplete='new-password',
                                ),
                            ),
                            class_='field-row',
                        ),
                    ),
                    part(
                        '4. Screens and permission',
                        el(
                            'div',
                            *[
                                el(
                                    'label',
                                    el(
                                        'input',
                                        type='checkbox',
                                        name=f'device_{d}',
                                        value='1',
                                        checked=d in devices,
                                    ),
                                    f'{d.capitalize()} ({sizes[d]})',
                                    class_='check',
                                )
                                for d in DEVICES
                            ],
                            class_='device-picks',
                        ),
                        el(
                            'label',
                            el(
                                'input',
                                type='checkbox',
                                name='may_change',
                                value='1',
                                checked=v.get('may_change') == '1',
                            ),
                            el(
                                'span',
                                el(
                                    'b',
                                    'This app is mine, or I am allowed to test it. QA Bot may send its forms.',
                                ),
                                el(
                                    'span',
                                    ' Without this, only read-only checks run: pages, links, layout, speed and field limits. '
                                    'Test a copy of your app, not the live one, when forms change real data.',
                                    class_='faint',
                                ),
                            ),
                            class_='check consent',
                        ),
                    ),
                    el(
                        'div',
                        el('button', 'Create the project and read the app', type='submit', class_='primary'),
                        class_='actions-row',
                    ),
                ),
            ]
        )
        return self._page(
            'New project',
            body,
            csrf,
            heading(
                'New project',
                crumbs=[('Projects', '/')],
                sub='QA Bot reads the app first and writes the test plan. Nothing runs before you start a run.',
            ),
            section='projects',
        )

    def _new_desktop(self, csrf: str, problem: str = '', values: dict[str, str] | None = None) -> Answer:
        v = values or {}
        check = (
            self.lab.check() if self.lab is not None else {'server': {}, 'why': 'This hub has no test lab.'}
        )

        def part(title: str, *children: object) -> Safe:
            return el('section', el('div', el('h2', title), class_='card-head'), *children, class_='panel')

        docker = (
            el(
                'p',
                'Docker is ready: ' + ', '.join(f'{k} {v}' for k, v in check['server'].items() if v),
                class_='info',
            )
            if check['server']
            else el(
                'p',
                f'Desktop apps run in Docker test machines, and Docker cannot be used now: {check["why"]}',
                class_='warn',
            )
        )
        body = join(
            [
                self._kind_picker('desktop'),
                el('p', problem, class_='warn') if problem else Safe(''),
                docker,
                hubpages.form(
                    '/test/new',
                    csrf,
                    el('input', type='hidden', name='kind', value='desktop'),
                    part(
                        '1. The app',
                        el('label', 'The app file', for_='app'),
                        el(
                            'input',
                            type='file',
                            name='app',
                            id='app',
                            required=True,
                            accept=','.join(e for k in APP_FILES.values() for e in k),
                        ),
                        el(
                            'p',
                            f'A Windows program ({", ".join(APP_FILES["windows"])}) runs in Wine; a Linux program '
                            f'({", ".join(APP_FILES["linux"])}) runs as it is. At most 400 MB.',
                            class_='hint',
                        ),
                        el('label', 'Name (optional)', for_='name'),
                        el(
                            'input',
                            type='text',
                            name='name',
                            id='name',
                            value=v.get('name', ''),
                            maxlength='60',
                        ),
                    ),
                    part(
                        '2. What the app does',
                        el('label', 'Description', for_='about'),
                        el(
                            'textarea',
                            v.get('about', ''),
                            name='about',
                            id='about',
                            maxlength='2000',
                            placeholder='For example: a contact book. You add a person with a name and an email, and save it.',
                        ),
                        el('p', 'Write it the way you would tell a new QA engineer.', class_='hint'),
                    ),
                    part(
                        '3. Where it runs',
                        el(
                            'p',
                            'Every test case starts a new test machine: Linux with a 1280 × 800 screen, no network, at most 2 CPUs and '
                            '2 GB of memory, and a user without rights. The app cannot reach this computer or the internet, and the machine '
                            'is deleted after the test. QA Bot reads the screen with OCR and clicks like a person.',
                            class_='hint',
                        ),
                    ),
                    el(
                        'div',
                        el(
                            'button',
                            'Create the project and start the app',
                            type='submit',
                            class_='primary',
                            disabled=not check['server'],
                        ),
                        class_='actions-row',
                    ),
                    enctype='multipart/form-data',
                ),
            ]
        )
        return self._page(
            'New project',
            body,
            csrf,
            heading(
                'New project',
                crumbs=[('Projects', '/')],
                sub='QA Bot starts the app in a sealed test machine, reads its screen and writes the test plan.',
            ),
            section='projects',
        )

    def _new_mobile(self, csrf: str, problem: str = '', values: dict[str, str] | None = None) -> Answer:
        v = values or {}
        check = self.worker.android.check(fresh=True)
        ready = [d for d in check['devices'] if d['state'] == 'device']
        virt = check['virtual']
        virtual_ok = virt['installed'] and virt['accel_ok']
        offer_virtual = virt['installed'] and (virt['accel_ok'] or bool(virt.get('accel_checking')))

        def part(title: str, *children: object) -> Safe:
            return el('section', el('div', el('h2', title), class_='card-head'), *children, class_='panel')

        setup = el('a', 'Set up the virtual phone in the Test lab', href='/machines#virtual')
        if offer_virtual and virt['state'] in _PORT_WORDS:
            state = el(
                'p',
                _PORT_WORDS[virt['state']].format(serial=virt['serial']),
                ' ',
                el('a', 'Test lab', href='/machines#virtual'),
                class_='warn',
            )
        elif virtual_ok:
            state = el(
                'p',
                "The app is tested on QA Bot's virtual phone (Android 14). It starts by itself.",
                class_='info',
            )
        elif virt['installed']:
            state = el(
                'p',
                virt['accel'],
                ' Open this page again in a moment.' if virt.get('accel_checking') else '',
                class_='info' if virt.get('accel_checking') else 'warn',
            )
        else:
            state = el(
                'p', "QA Bot's virtual phone (Android 14) is not downloaded yet. ", setup, class_='warn'
            )
        options = (
            [el('option', "QA Bot's virtual phone · Android 14", value=VIRTUAL_CHOICE)]
            if offer_virtual
            else []
        ) + [
            el(
                'option',
                f'A phone of yours: {d["model"] or "Android device"} · {d["serial"]}',
                value=YOURS + d['serial'],
            )
            for d in ready
        ]
        devices = el('select', *options, name='serial', id='serial') if options else Safe('')
        ready = [*ready, *([{'serial': android.VIRTUAL}] if offer_virtual else [])]
        body = join(
            [
                self._kind_picker('mobile'),
                el('p', problem, class_='warn') if problem else Safe(''),
                state,
                hubpages.form(
                    '/test/new',
                    csrf,
                    el('input', type='hidden', name='kind', value='mobile'),
                    part(
                        '1. The app',
                        el('label', 'The app file (.apk)', for_='app'),
                        el('input', type='file', name='app', id='app', required=True, accept='.apk'),
                        el(
                            'p',
                            'An Android app. QA Bot installs it on the phone; at most 400 MB.',
                            class_='hint',
                        ),
                        el('label', 'Name (optional)', for_='name'),
                        el(
                            'input',
                            type='text',
                            name='name',
                            id='name',
                            value=v.get('name', ''),
                            maxlength='60',
                        ),
                    ),
                    part(
                        '2. What the app does',
                        el('label', 'Description', for_='about'),
                        el(
                            'textarea',
                            v.get('about', ''),
                            name='about',
                            id='about',
                            maxlength='2000',
                            placeholder='For example: a contact book. You add a person with a name and an email, and save it.',
                        ),
                        el('p', 'Write it the way you would tell a new QA engineer.', class_='hint'),
                    ),
                    part(
                        '3. The phone',
                        el('label', 'Device', for_='serial') if ready else Safe(''),
                        devices,
                        el(
                            'p',
                            'QA Bot installs the app with all the permissions it asks for, clears the data of this app before every '
                            'test case, and taps and types like a person. It touches no other app. On a phone of yours it refuses an app '
                            'that was already there (it may hold your data); keep that phone unlocked while it tests.',
                            class_='hint',
                        ),
                    ),
                    el(
                        'div',
                        el(
                            'button',
                            'Create the project and install the app',
                            type='submit',
                            class_='primary',
                            disabled=not ready,
                        ),
                        class_='actions-row',
                    ),
                    enctype='multipart/form-data',
                ),
            ]
        )
        return self._page(
            'New project',
            body,
            csrf,
            heading(
                'New project',
                crumbs=[('Projects', '/')],
                sub='QA Bot installs the app on its virtual Android phone, reads its screen and writes the test plan.',
            ),
            section='projects',
        )

    def _create_mobile(self, form: dict[str, str], csrf: str) -> Answer:
        from qa.lab.android import AndroidError, apk_package
        from qa.studio.android import save_config

        values = {'name': form.get('name', '')[:60], 'about': form.get('about', '')[:2000]}
        sent = Path(form.get('_upload', ''))
        name = safe_name(form.get('_upload_name', ''))
        if not form.get('_upload') or sent.resolve().parent != self.uploads.resolve() or not sent.is_file():
            return self._new_mobile(csrf, 'Choose the .apk file of your app.', values)
        if not name.lower().endswith('.apk'):
            return self._new_mobile(csrf, 'A mobile app is an Android .apk file.', values)
        chosen = form.get('serial', '')[:100].strip()
        if chosen == android.VIRTUAL:
            return self._new_mobile(
                csrf, 'This page is from before an update of QA Bot. Choose the phone again.', values
            )
        if chosen.startswith(YOURS) and not chosen[len(YOURS) :].strip():
            return self._new_mobile(csrf, 'Choose the phone again.', values)
        if chosen.startswith(YOURS):
            virtual, serial = False, chosen[len(YOURS) :].strip()
        elif chosen in ('', VIRTUAL_CHOICE):
            virtual, serial = True, android.VIRTUAL
        else:
            virtual, serial = False, chosen
        try:
            package = apk_package(sent)
        except AndroidError as err:
            return self._new_mobile(csrf, str(err), values)
        project = self.studio.add_project(
            name=values['name'].strip() or Path(name).stem[:60],
            url=f'app:{name}',
            description=values['about'].strip(),
            devices=['phone'],
            may_change=True,
            kind='android',
        )
        target = app_file(self.folder, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(sent), target)
        save_config(
            self.folder, project, {'package': package, 'serial': serial, 'virtual': virtual, 'ours': False}
        )
        self.worker.prepare(project.id)
        return redirect(f'/p/{project.id}')

    def _create_desktop(self, form: dict[str, str], csrf: str) -> Answer:
        values = {'name': form.get('name', '')[:60], 'about': form.get('about', '')[:2000]}
        sent = Path(form.get('_upload', ''))
        name = safe_name(form.get('_upload_name', ''))
        if not form.get('_upload') or sent.resolve().parent != self.uploads.resolve() or not sent.is_file():
            return self._new_desktop(csrf, 'Choose the file of your app.', values)
        template = template_for(name)
        if template is None:
            return self._new_desktop(
                csrf,
                f'QA Bot cannot run a {Path(name).suffix or "file without an ending"}. '
                f'Send one of: {", ".join(e for k in APP_FILES.values() for e in k)}.',
                values,
            )
        if sent.stat().st_size == 0:
            return self._new_desktop(csrf, 'The file is empty.', values)
        project = self.studio.add_project(
            name=values['name'].strip() or Path(name).stem[:60],
            url=f'app:{name}',
            description=values['about'].strip(),
            devices=['desktop'],
            may_change=True,
            kind=template.name,
        )
        target = app_file(self.folder, project)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(sent), target)
        self.worker.prepare(project.id)
        return redirect(f'/p/{project.id}')

    def _create(self, form: dict[str, str], csrf: str) -> Answer:
        if form.get('kind') == 'mobile' or form.get('_upload_name', '').lower().endswith('.apk'):
            return self._create_mobile(form, csrf)
        if form.get('kind') == 'desktop' or form.get('_upload'):
            return self._create_desktop(form, csrf)
        values = {
            'url': form.get('url', '')[:500],
            'name': form.get('name', '')[:60],
            'about': form.get('about', '')[:2000],
            'user': form.get('user', '')[:200],
            'user2': form.get('user2', '')[:200],
            'may_change': form.get('may_change', ''),
            'devices': ','.join(d for d in DEVICES if form.get(f'device_{d}')),
        }
        try:
            url = check_url(values['url'])
        except StudioError as err:
            return self._new(csrf, str(err), values)
        if problem := _second_problem(values['user'], values['user2'], form.get('secret2', '')):
            return self._new(csrf, problem, values)
        devices = [d for d in DEVICES if form.get(f'device_{d}')] or ['desktop']
        name = values['name'].strip() or (urllib.parse.urlsplit(url).hostname or 'My app')
        project = self.studio.add_project(
            name=name,
            url=url,
            description=values['about'].strip(),
            devices=devices,
            may_change=form.get('may_change') == '1',
            login_user=values['user'].strip(),
            login_secret=form.get('secret', '')[:200],
        )
        if values['user2'].strip():
            self.studio.update_project(
                project.id, other_user=values['user2'].strip(), other_secret=form.get('secret2', '')[:200]
            )
        self.worker.prepare(project.id)
        return redirect(f'/p/{project.id}')

    def _overview(self, project_id: int, csrf: str, done: str) -> Answer:
        project = self.studio.project(project_id)
        n = self._project_numbers(project)
        cases = self.studio.cases(project.id)
        bugs: list[Bug] = n['bugs']
        last: Run | None = n['last']
        busy = project.state in ('exploring', 'planning')
        counts = n['counts']
        title, words = self._headline(project, last, counts, len(cases))
        started = (
            el('a', f'Run {last.number}, {when(last.started_at or last.created_at)}', href=f'/run/{last.id}')
            if last
            else Safe('')
        )
        name = el('b', project.name)
        head = self._project_head(
            project,
            csrf,
            title,
            sub=join([name, *(' · ', started) * bool(last), *(' · ', words) * bool(words)]),
        )
        parts: list[Safe] = [el('p', done[:200], class_='note') if done else Safe('')]
        if busy or project.state == 'failed' or not cases:
            parts.append(
                el(
                    'section',
                    el('p', project.note or '', data_state=True, class_='muted'),
                    el('ol', class_='feed'),
                    self._read_again(project, csrf) if not busy else Safe(''),
                    class_='panel',
                    data_feed=f'/api/project/{project.id}/feed',
                )
            )
        if project.login_user and not project.login_secret:
            parts.append(
                el(
                    'p',
                    'No password is kept for the test account, so QA Bot cannot log in. ',
                    el('a', 'Type it in Settings', href=f'/p/{project.id}/settings#account'),
                    '.',
                    class_='warn',
                )
            )
        if last is not None and last.state == 'done':
            parts.append(outcome_line(counts))
        if bugs:
            parts.append(
                el(
                    'section',
                    el(
                        'div',
                        el('h2', 'To fix'),
                        el('a', f'All {len(bugs)} open bugs', href=f'/p/{project.id}/bugs', class_='small')
                        if len(bugs) > 8
                        else Safe(''),
                        class_='card-head',
                    ),
                    self._bug_table(
                        sorted(bugs, key=lambda b: ('high', 'medium', 'low').index(b.severity))[:8],
                        {},
                        with_project=False,
                        short=True,
                    ),
                    class_='panel',
                )
            )
        left: list[Safe] = []
        if last is not None:
            by_feature: dict[str, Counter[str]] = {}
            case_of = {c.id: c for c in self.studio.cases(project.id, retired=True)}
            for result in n['results']:
                case = case_of.get(result.case_id)
                if case is not None:
                    by_feature.setdefault(case.feature, Counter())[result.state] += 1
            rows = [
                el(
                    'tr',
                    el('td', feature),
                    el('td', pill(*verdict(c))),
                    el('td', rate(c['passed'], c['passed'] + c['failed']), class_='num'),
                )
                for feature, c in by_feature.items()
            ]
            left.append(
                el(
                    'section',
                    el(
                        'div',
                        el('h2', 'By feature'),
                        el('a', 'Excel', href=f'/run/{last.id}/export.xlsx', class_='small'),
                        class_='card-head',
                    ),
                    el(
                        'p',
                        'With the newer results of ',
                        *self._run_links(n['again']),
                        ', which ran only failed tests.',
                        class_='small',
                    )
                    if n['again']
                    else Safe(''),
                    el(
                        'div',
                        el(
                            'table',
                            el(
                                'thead',
                                el(
                                    'tr',
                                    el('th', 'Feature'),
                                    el('th', 'Result'),
                                    el('th', 'Passed', class_='num'),
                                ),
                            ),
                            el('tbody', *rows),
                        ),
                        class_='scroll-x',
                    )
                    if rows
                    else Safe(''),
                    class_='panel',
                )
            )
        moved = self._change(project, last, n['results'])
        if moved is not None:
            left.insert(0, self._change_panel(project, moved))
        if cases and not busy:
            left.append(self._gaps_panel(self._gaps(project, last, n['results'])))
        return self._page(
            project.name, join([*parts, *left]), csrf, head, project=project, section='overview'
        )

    @staticmethod
    def _headline(project: Project, last: Run | None, counts: dict[str, int], cases: int) -> tuple[str, str]:
        if project.state in ('exploring', 'planning'):
            return 'Reading the app', ''
        if project.state == 'failed':
            return 'Reading the app stopped', ''
        if not cases:
            return 'Not ready', 'There is no test case yet.'
        if last is None:
            return 'Ready to test', f'{cases} test cases are written. Look at them, or run them all.'
        if last.state in ('queued', 'running'):
            return 'Testing now', ''
        ran, left = counts['passed'] + counts['failed'], not_run(counts)
        rest = f'{left} test{"s" if left != 1 else ""} did not run.' if left else ''
        if last.state != 'done':
            return f'The newest run {STATE_WORDS.get(last.state, last.state).lower()}', last.note
        if not ran:
            return 'No test ran', rest
        if counts['failed']:
            return f'{counts["failed"]} of {ran} tests fail{"s" if counts["failed"] == 1 else ""}', rest
        return f'All {ran} tests pass', rest

    def _read_again(self, project: Project, csrf: str) -> Safe:
        busy = project.state in ('exploring', 'planning')
        how_many = (
            el(
                'select',
                *[
                    el(
                        'option',
                        f'Up to {n} pages' if n else 'The usual few pages',
                        value=str(n),
                        selected=n == project.max_pages,
                    )
                    for n in PAGE_LIMITS
                ],
                name='pages',
                aria_label='How many pages to read',
            )
            if project.kind == 'web'
            else Safe('')
        )
        return hubpages.form(
            f'/p/{project.id}/prepare',
            csrf,
            how_many,
            el('button', 'Read the app again', type='submit', disabled=busy),
            class_='row',
            data_confirm='Read the app again? The cases are written again; their numbers, your changes and '
            'the old results stay.',
        )

    def _settings(self, project_id: int, csrf: str, done: str) -> Answer:
        project = self.studio.project(project_id)
        where = (
            el('a', project.url, href=project.url, rel='noreferrer noopener', target='_blank')
            if project.kind == 'web'
            else el('span', project.url.removeprefix('app:'), class_='code')
        )
        facts = el(
            'dl',
            el('dt', 'Type'),
            el('dd', APP_KINDS.get(project.kind, project.kind)),
            el('dt', 'Address' if project.kind == 'web' else 'File'),
            el('dd', where),
            el('dt', 'Screens'),
            el('dd', ', '.join(project.devices)),
            *(
                [
                    el('dt', 'Forms'),
                    el('dd', 'Sent (the app is yours)' if project.may_change else 'Not sent (read-only)'),
                ]
                if project.kind == 'web'
                else []
            ),
            *(
                [el('dt', 'Machine'), el('dd', TEMPLATES[project.kind].title + ', no network')]
                if project.kind in TEMPLATES
                else []
            ),
            *([el('dt', 'Phone'), el('dd', self._phone_line(project))] if project.kind == 'android' else []),
            *([el('dt', 'Test account'), el('dd', project.login_user)] if project.login_user else []),
            *(
                [
                    el('dt', 'Second user'),
                    el('dd', el('a', project.other_user, href=f'/p/{project.id}/access')),
                ]
                if project.other_user
                else []
            ),
            el('dt', 'Description'),
            el('dd', project.description or '-'),
            el('dt', 'Created'),
            el('dd', when(project.created_at)),
            class_='kv',
        )
        events = self.studio.events(project_id=project.id, limit=1000)[-8:]
        activity = (
            el(
                'ol',
                *[el('li', el('time', when(e.at)[-5:]), el('span', e.text), class_=e.kind) for e in events],
                class_='feed',
            )
            if events
            else Safe('')
        )
        delete = hubpages.form(
            f'/p/{project.id}/delete',
            csrf,
            el('button', 'Delete project', type='submit', class_='danger'),
            class_='inline',
            data_confirm=f'Delete {project.name}, with its runs, pictures and bugs?'
            + (
                ' QA Bot also removes the app from the phone where it installed it.'
                if project.kind == 'android'
                else ''
            ),
        )
        body = join(
            [
                el('p', done[:200], class_='note') if done else Safe(''),
                el('section', el('h2', 'About this app'), facts, class_='panel'),
                self._schedule_panel(project, csrf),
                self._password_panel(project, csrf),
                el(
                    'section',
                    el('h2', 'Read the app again'),
                    el(
                        'p',
                        'After the app has changed: QA Bot looks at its pages again and brings the test cases up to date.',
                        class_='small',
                    ),
                    self._read_again(project, csrf),
                    el('details', el('summary', 'What it did the last time'), activity, class_='more')
                    if events
                    else Safe(''),
                    class_='panel',
                ),
                el(
                    'section',
                    el('h2', 'Delete'),
                    el(
                        'p',
                        'The project goes away with its runs, pictures and bugs. The app itself is not touched.',
                        class_='small',
                    ),
                    delete,
                    class_='panel',
                ),
            ]
        )
        return self._page(
            f'Settings · {project.name}', body, csrf, heading('Settings'), project=project, section='settings'
        )

    def _schedule_panel(self, project: Project, csrf: str) -> Safe:
        ahead = schedule.next_run(project, datetime.now())
        return el(
            'section',
            el(
                'div',
                el('h2', 'Runs by itself'),
                pill('ready', 'On') if ahead else pill('off', 'Off'),
                class_='card-head',
            ),
            el(
                'p',
                f'Next run: {ahead:%A, %d %b, %H:%M}.'
                if ahead
                else 'All tests can run every day at a time you choose, for example at night.',
                class_='small',
            ),
            hubpages.form(
                f'/p/{project.id}/schedule',
                csrf,
                el(
                    'div',
                    el(
                        'div',
                        el('label', 'Days', for_='run-days'),
                        el(
                            'select',
                            *[
                                el('option', words, value=key, selected=key == project.run_days)
                                for key, words in schedule.DAYS.items()
                            ],
                            name='days',
                            id='run-days',
                        ),
                    ),
                    el(
                        'div',
                        el('label', 'Time', for_='run-at'),
                        el(
                            'input',
                            type='time',
                            name='at',
                            id='run-at',
                            value=project.run_at or '02:00',
                            required=True,
                        ),
                    ),
                    class_='field-row',
                ),
                el('div', el('button', 'Save', type='submit'), class_='actions-row'),
            ),
            el(
                'p',
                'The hub must be running and the computer on. A run that was missed starts later on the same day. ',
                el('a', 'Get a message about the result', href='/messages'),
                '.',
                class_='hint',
            ),
            class_='panel',
            id='schedule',
        )

    def _password_panel(self, project: Project, csrf: str) -> Safe:
        if not project.login_user:
            return Safe('')
        return el(
            'section',
            el(
                'div',
                el('h2', 'Test account'),
                Safe('') if project.login_secret else pill('bad', 'No password'),
                class_='card-head',
            ),
            hubpages.form(
                f'/p/{project.id}/password',
                csrf,
                el('label', f'New password of {project.login_user}', for_='new-secret'),
                el(
                    'input',
                    type='password',
                    name='secret',
                    id='new-secret',
                    maxlength='200',
                    required=True,
                    autocomplete='new-password',
                ),
                el('div', el('button', 'Save', type='submit'), class_='actions-row'),
            ),
            el('p', 'A restored backup does not hold the passwords, so type them in again.', class_='hint')
            if not project.login_secret
            else Safe(''),
            class_='panel',
            id='account',
        )

    def _password(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        if not project.login_user or not form.get('secret'):
            raise StudioError('Type the new password of the test account.')
        self.studio.update_project(project.id, login_secret=form['secret'][:200])
        return redirect(
            f'/p/{project.id}/settings?done='
            + urllib.parse.quote('The password was saved. It is used from the next run.')
        )

    def _schedule(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        days, at = form.get('days', ''), form.get('at', '')
        if days not in schedule.DAYS or (days and not schedule.valid_time(at)):
            raise StudioError('Choose the days, and a time like 02:00.')
        self.studio.update_project(
            project.id,
            run_days=days,
            run_at=at if days else '',
            last_auto=schedule.first_day(at, datetime.now()) if days else '',
        )
        words = (
            f'All tests run by themselves: {schedule.DAYS[days].lower()} at {at}.'
            if days
            else 'No run starts by itself any more.'
        )
        return redirect(f'/p/{project.id}/settings?done=' + urllib.parse.quote(words))

    def _messages(self, csrf: str, done: str = '') -> Answer:
        now = message.load(self.studio)
        telegram, mail = bool(now.token and now.chat), bool(now.host and now.to)

        def keep(text: str, on: object) -> str:
            return 'Leave empty to keep it' if on else text

        def remove(way: str, on: bool) -> Safe:
            return (
                hubpages.form(
                    f'/messages/remove-{way}',
                    csrf,
                    el('button', 'Turn off', type='submit', class_='small'),
                    class_='inline',
                )
                if on
                else Safe('')
            )

        parts = [
            el('p', done[:300], class_='note') if done else Safe(''),
            el(
                'section',
                el('div', el('h2', 'When'), class_='card-head'),
                hubpages.form(
                    '/messages/when',
                    csrf,
                    el(
                        'select',
                        *[
                            el('option', words, value=key, selected=key == now.when)
                            for key, words in message.WHEN.items()
                        ],
                        name='when',
                        aria_label='When to send a message',
                    ),
                    el('div', el('button', 'Save', type='submit'), class_='actions-row'),
                ),
                el(
                    'p',
                    'A message says how many tests passed and failed, and the titles of the tests that fail. It leaves this computer, '
                    'through Telegram or your mail server.',
                    class_='hint',
                ),
                hubpages.form(
                    '/messages/test',
                    csrf,
                    el('button', 'Send a test message', type='submit'),
                    class_='inline',
                )
                if now.on
                else Safe(''),
                class_='panel',
            ),
            el(
                'section',
                el(
                    'div',
                    el('h2', 'Telegram'),
                    pill('ready', f'To {now.chat_name}') if telegram else pill('off', 'Off'),
                    class_='card-head',
                ),
                el(
                    'ol',
                    el(
                        'li',
                        'In Telegram, open @BotFather, send /newbot, and choose a name. It gives you a token.',
                    ),
                    el('li', 'Open the chat with your new bot and press Start.'),
                    el(
                        'li',
                        'Paste the token here and save. Messages go to the last person who wrote to the bot: check the name that is shown then.',
                    ),
                    class_='repro',
                ),
                hubpages.form(
                    '/messages/telegram',
                    csrf,
                    el('label', 'Bot token', for_='token'),
                    el(
                        'input',
                        type='password',
                        name='token',
                        id='token',
                        autocomplete='off',
                        maxlength='130',
                        placeholder=keep('123456789:AA…', now.token),
                    ),
                    el(
                        'div',
                        el('button', 'Save Telegram', type='submit', class_='primary'),
                        class_='actions-row',
                    ),
                ),
                remove('telegram', telegram),
                class_='panel',
            ),
            el(
                'section',
                el(
                    'div',
                    el('h2', 'Email'),
                    pill('ready', f'To {now.to}') if mail else pill('off', 'Off'),
                    class_='card-head',
                ),
                hubpages.form(
                    '/messages/email',
                    csrf,
                    el(
                        'div',
                        el(
                            'div',
                            el('label', 'Send to', for_='to'),
                            el('input', type='email', name='to', id='to', value=now.to, required=True),
                        ),
                        el(
                            'div',
                            el('label', 'Mail server', for_='host'),
                            el(
                                'input',
                                type='text',
                                name='host',
                                id='host',
                                value=now.host or 'smtp.gmail.com',
                                required=True,
                            ),
                        ),
                        el(
                            'div',
                            el('label', 'Port', for_='port'),
                            el(
                                'select',
                                *[
                                    el('option', str(p), value=str(p), selected=p == now.port)
                                    for p in (465, 587)
                                ],
                                name='port',
                                id='port',
                            ),
                        ),
                        class_='field-row',
                    ),
                    el(
                        'div',
                        el(
                            'div',
                            el('label', 'Your address at that server', for_='mail-user'),
                            el(
                                'input',
                                type='email',
                                name='user',
                                id='mail-user',
                                value=now.user,
                                required=True,
                                autocomplete='off',
                            ),
                        ),
                        el(
                            'div',
                            el('label', 'Password', for_='mail-secret'),
                            el(
                                'input',
                                type='password',
                                name='secret',
                                id='mail-secret',
                                autocomplete='new-password',
                                maxlength='200',
                                placeholder=keep('', now.password),
                            ),
                        ),
                        class_='field-row',
                    ),
                    el(
                        'p',
                        'Gmail needs an app password (Google account → Security → App passwords), not your normal one.',
                        class_='hint',
                    ),
                    el(
                        'div',
                        el('button', 'Save email', type='submit', class_='primary'),
                        class_='actions-row',
                    ),
                ),
                remove('email', mail),
                class_='panel',
            ),
        ]
        return self._page(
            'Messages',
            join(parts),
            csrf,
            heading('Messages', sub='Hear about a failed run without opening QA Bot.'),
            section='messages',
        )

    def _save_messages(self, action: str, form: dict[str, str]) -> Answer:
        now = message.load(self.studio)
        try:
            if action == 'when' and form.get('when') in message.WHEN:
                now.when, done = form['when'], 'Saved.'
            elif action == 'telegram':
                token = form.get('token', '').strip() or now.token
                now.chat, now.chat_name = message.find_chat(token)
                now.token, done = token, f'Telegram messages go to {now.chat_name}. Send a test message now.'
            elif action == 'email':
                host, user = form.get('host', '').strip(), form.get('user', '').strip()
                secret = form.get('secret', '') or (
                    now.password if (host, user) == (now.host, now.user) else ''
                )
                now.host, now.user, now.to = host, user, form.get('to', '').strip()
                now.port, now.password = _number(form.get('port', '465')), secret[:200]
                message.check_email(now)
                if not secret:
                    raise message.MessageError('The mail server needs a password.')
                done = f'Email goes to {now.to}. Send a test message now.'
            elif action == 'remove-telegram':
                now.token = now.chat = now.chat_name = ''
                done = 'Telegram is off, and its token was removed.'
            elif action == 'remove-email':
                now.host = now.user = now.password = now.to = ''
                done = 'Email is off, and its password was removed.'
            elif action == 'test' and now.on:
                problems = message.send(
                    now, 'QA Bot: a test message', 'It works. Messages about your runs come here.'
                )
                if problems:
                    raise message.MessageError(' '.join(problems))
                done = 'The test message was sent.'
            else:
                raise StudioError('This is not known.')
        except message.MessageError as err:
            raise StudioError(str(err)) from None
        message.save(self.studio, now)
        return redirect('/messages?done=' + urllib.parse.quote(done))

    def _phone_line(self, project: Project) -> str:
        from qa.studio.android import describe_device, load_config

        config = load_config(self.folder, project)
        device = config.get('device') or {}
        return (
            describe_device(device) if device else config.get('serial') or 'the first connected device'
        ) + (f' · {config.get("package")}' if config.get('package') else '')

    def _cases(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        cases = self.studio.cases(project.id)
        runs = self.studio.runs(project.id, limit=1)
        latest = self._latest_results(runs[0].id) if runs else {}
        sub = f'{len(cases)} cases · {sum(c.source == "rule" for c in cases)} from the QA rules · {sum(c.source == "ai" for c in cases)} from the AI model'
        head = self._project_head(project, csrf, 'Test cases', sub=sub)
        if not cases:
            body = el(
                'section',
                el('h2', 'No test cases yet'),
                el('p', 'QA Bot writes them when it reads the app.'),
                class_='panel empty',
            )
            return self._page('Test cases', body, csrf, head, project=project, section='cases')
        features = sorted({c.feature for c in cases})
        rows = [self._case_row(n, case, latest.get(case.id)) for n, case in enumerate(cases, start=1)]
        letters = el(
            'tr', el('th', '', class_='rn'), *[el('th', chr(65 + i)) for i in range(9)], class_='letters'
        )
        heads = el(
            'tr',
            el('th', '#', class_='rn'),
            *[
                el('th', h)
                for h in (
                    'ID',
                    'Feature',
                    'Test case',
                    'Type',
                    'Priority',
                    'Expected result',
                    'Test data',
                    'Last result',
                    'On',
                )
            ],
            class_='heads',
        )
        tools = el(
            'div',
            el(
                'input',
                type='text',
                placeholder='Find a test case',
                data_find=True,
                aria_label='Find a test case',
            ),
            el(
                'select',
                el('option', 'All features', value=''),
                *[el('option', f, value=f) for f in features],
                data_feature=True,
                aria_label='Feature',
            ),
            el(
                'span',
                el('span', str(len(cases)), data_shown=True),
                ' shown · double-click a cell to edit · Enter saves · Esc cancels',
                class_='small',
            ),
            class_='sheet-tools',
        )
        sheet = el(
            'div',
            el('table', el('thead', letters, heads), el('tbody', *rows), class_='sheet'),
            class_='sheet-box',
        )
        return self._page('Test cases', join([tools, sheet]), csrf, head, project=project, section='cases')

    def _latest_results(self, run_id: int) -> dict[int, str]:
        found: dict[int, str] = {}
        for result in self.studio.results(run_id):
            old = found.get(result.case_id)
            if old != 'failed':
                found[result.case_id] = result.state if old is None or result.state == 'failed' else old
        return found

    def _case_row(self, n: int, case: Case, last: str | None) -> Safe:
        source = (
            el('span', 'AI', class_='src', title='Written by the AI model')
            if case.source == 'ai'
            else Safe('')
        )
        return el(
            'tr',
            el('td', str(n), class_='rn'),
            el('td', case.code, class_='code'),
            el('td', case.feature),
            el('td', el('span', case.title), source, data_edit='title'),
            el('td', el('span', KIND_WORDS.get(case.kind, case.kind), class_=f'kind {case.kind}')),
            el('td', case.priority, data_edit='priority'),
            el('td', case.expected, data_edit='expected'),
            el('td', case.test_data or '-'),
            el('td', pill(last) if last else el('span', '-', class_='faint')),
            el(
                'td',
                el(
                    'input',
                    type='checkbox',
                    checked=case.enabled,
                    data_enable=True,
                    aria_label=f'Run {case.code}',
                ),
            ),
            data_case=str(case.id),
            data_feature=case.feature,
            class_='' if case.enabled else 'off',
        )

    def _edit_case(self, case_id: int, form: dict[str, str]) -> Answer:
        name, value = form.get('field', ''), form.get('value', '')
        if name == 'enabled':
            case = self.studio.update_case(case_id, enabled=value == '1')
            return as_json({'ok': True, 'value': '1' if case.enabled else '0'})
        if name == 'priority':
            value = value.strip().lower()
        case = self.studio.update_case(case_id, **{name: value})
        return as_json({'ok': True, 'value': getattr(case, name)})

    @staticmethod
    def _run_links(runs: list[Run]) -> list[Safe]:
        found: list[Safe] = []
        for run in runs[-5:]:
            found += [Safe(', ')] if found else []
            found.append(el('a', f'run {run.number}', href=f'/run/{run.id}'))
        return found

    def _runs(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        runs = self.studio.runs(project.id, limit=200)
        head = self._project_head(
            project, csrf, 'Runs', sub=f'{len(runs)} runs of this project, the newest first.'
        )
        if not runs:
            body = el(
                'section',
                el('h2', 'No run yet'),
                el('p', 'Click Run all tests to run the test cases.'),
                class_='panel empty',
            )
            return self._page('Runs', body, csrf, head, project=project, section='runs')
        rows = []
        for run in runs:
            counts = self.studio.counts(run.id)
            ran = counts['passed'] + counts['failed']
            took = seconds_between(run.started_at, run.ended_at)
            rows.append(
                el(
                    'tr',
                    el(
                        'td',
                        el('a', el('b', f'Run {run.number}'), href=f'/run/{run.id}'),
                        el('span', 'failed tests only' if run.picks else 'scheduled', class_='sub')
                        if run.picks or run.auto
                        else Safe(''),
                    ),
                    el('td', run_pill(run, counts)),
                    el('td', tally(counts)),
                    el('td', rate(counts['passed'], ran), class_='hide-sm'),
                    el('td', ', '.join(run.devices), class_='hide-sm'),
                    el(
                        'td',
                        when(run.started_at or run.created_at),
                        el('span', duration(took) if took else '', class_='sub'),
                        class_='hide-sm',
                    ),
                    el(
                        'td',
                        el('a', 'Excel', href=f'/run/{run.id}/export.xlsx', class_='btn small'),
                        class_='hide-sm',
                    ),
                )
            )
        table = el(
            'section',
            el(
                'div',
                el(
                    'table',
                    el(
                        'thead',
                        el(
                            'tr',
                            el('th', 'Run'),
                            el('th', 'Result'),
                            el('th', 'Tests'),
                            el('th', 'Pass rate', class_='hide-sm'),
                            el('th', 'Screens', class_='hide-sm'),
                            el('th', 'Started', class_='hide-sm'),
                            el('th', '', class_='hide-sm'),
                        ),
                    ),
                    el('tbody', *rows),
                ),
                class_='scroll-x',
            ),
            class_='panel',
        )
        return self._page('Runs', table, csrf, head, project=project, section='runs')

    def _live_page(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        last = (self.studio.runs(project.id, limit=1) or [None])[0]
        if last is not None and last.state in ('queued', 'running'):
            return redirect(f'/run/{last.id}')
        head = self._project_head(project, csrf, 'Live', sub='Watch QA Bot test the app, step by step.')
        body = el(
            'section',
            el('h2', 'No run is working now'),
            el(
                'p',
                'Start a run and this page shows the screen of the test browser or test machine live, with every click and every result.',
            ),
            el(
                'div',
                el('a', f'Open the newest run (run {last.number})', href=f'/run/{last.id}', class_='btn'),
                class_='actions-row',
            )
            if last
            else Safe(''),
            class_='panel empty',
        )
        return self._page('Live', body, csrf, head, project=project, section='live')

    def _project_bugs(self, project_id: int, csrf: str, show: str) -> Answer:
        project = self.studio.project(project_id)
        every = self.studio.bugs(project.id)
        picked = [
            b
            for b in every
            if (b.state != 'closed' if show == 'open' else b.state == 'closed' if show == 'closed' else True)
        ]
        tabs = el(
            'nav',
            *[
                el(
                    'a',
                    f'{label} ({n})',
                    href=f'/p/{project.id}/bugs?show={key}',
                    class_='on' if show == key else '',
                )
                for key, label, n in (
                    ('open', 'Open', sum(b.state != 'closed' for b in every)),
                    ('closed', 'Closed', sum(b.state == 'closed' for b in every)),
                    ('all', 'All', len(every)),
                )
            ],
            class_='sub',
        )
        head = self._project_head(
            project,
            csrf,
            'Bugs',
            sub='Every bug that a run found in this app. A bug closes itself when its test passes again.',
        )
        body = join(
            [
                tabs,
                el('section', self._bug_table(picked, {}, with_project=False), class_='panel')
                if picked
                else el('section', el('p', 'No bugs here.', class_='faint'), class_='panel empty'),
            ]
        )
        return self._page('Bugs', body, csrf, head, project=project, section='pbugs')

    def _map(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        if project.kind != 'web':
            return self._screen(project, csrf)
        rows = []
        for url, title, snap in self.studio.pages(project.id):
            forms = snap.get('forms') or []
            rows.append(
                el(
                    'tr',
                    el('td', el('b', title or '(no title)'), el('span', url, class_='sub')),
                    el('td', str(len(forms)), class_='num'),
                    el('td', str(sum(len(f.get('fields') or []) for f in forms)), class_='num'),
                    el('td', str(len(snap.get('links') or [])), class_='num hide-sm'),
                    el(
                        'td',
                        ', '.join(h for h in snap.get('headings') or [])[:120] or '-',
                        class_='faint hide-sm',
                    ),
                )
            )
        head = self._project_head(
            project,
            csrf,
            'App map',
            sub='The pages QA Bot found when it read the app (by opening pages; the only form it sends is the login of the test account).',
        )
        body = (
            el(
                'section',
                el(
                    'div',
                    el(
                        'table',
                        el(
                            'thead',
                            el(
                                'tr',
                                el('th', 'Page'),
                                el('th', 'Forms', class_='num'),
                                el('th', 'Fields', class_='num'),
                                el('th', 'Links', class_='num hide-sm'),
                                el('th', 'Headings', class_='hide-sm'),
                            ),
                        ),
                        el('tbody', *rows),
                    ),
                    class_='scroll-x',
                ),
                class_='panel',
            )
            if rows
            else el('section', el('p', 'No page was read yet.', class_='faint'), class_='panel empty')
        )
        return self._page('App map', body, csrf, head, project=project, section='map')

    def _access(self, project_id: int, csrf: str, done: str = '', who: str = '') -> Answer:
        project = self.studio.project(project_id)
        order = list(SEEN_WORDS)
        accounts = self.studio.accounts(project.id)
        now = next((a for a in accounts if a.who == who), accounts[0] if accounts else None)
        who = now.who if now else ''
        everything = self.studio.access(project.id)
        rows = sorted(
            (s for s in everything if s.who == who), key=lambda s: (bool(s.decision), order.index(s.state))
        )
        second = 'the second user' if now is None else now.user or 'a visitor'
        path = f'/p/{project.id}/access'
        head = self._project_head(
            project,
            csrf,
            'Who sees what',
            sub=f'The pages of {project.login_user or "the test account"}, opened by {second}.',
        )
        parts: list[Safe] = [el('p', done[:200], class_='note') if done else Safe('')]

        def choice(value: str, words: str, now: str) -> Safe:
            return el(
                'button',
                words,
                type='submit',
                name='decision',
                value=value,
                class_='small primary' if now == value else 'small',
                aria_pressed='true' if now == value else 'false',
            )

        if project.kind != 'web' or not project.login_user or not project.may_change:
            parts.append(
                el(
                    'section',
                    el(
                        'p',
                        'This needs a web app with a login, a test account, and your permission to send its forms. '
                        'Those are given when a project is made.',
                        class_='faint',
                    ),
                    class_='panel empty',
                )
            )
            return self._page('Who sees what', join(parts), csrf, head, project=project, section='access')
        if len(accounts) > 1:
            parts.append(
                el(
                    'nav',
                    *[
                        el(
                            'a',
                            a.user or 'A visitor',
                            href=f'{path}?who={urllib.parse.quote(a.who)}',
                            class_='on' if a is now else None,
                            aria_current='page' if a is now else None,
                        )
                        for a in accounts
                    ],
                    class_='sub',
                    aria_label='Users',
                )
            )
        if rows:
            table = [
                el(
                    'tr',
                    el('td', el('b', s.name), el('span', s.url, class_='sub')),
                    el('td', pill(*SEEN_WORDS[s.state]), el('span', s.reason, class_='sub')),
                    el(
                        'td',
                        hubpages.form(
                            path,
                            csrf,
                            hubpages.hidden('page', str(s.id)),
                            choice('shared', 'May see', s.decision),
                            Safe(' '),
                            choice('private', 'Must not see', s.decision),
                            *([Safe(' '), choice('', 'Undo', '-')] if s.decision else []),
                            class_='inline',
                        ),
                    ),
                    id=f'page-{s.id}',
                )
                for s in rows
            ]
            open_ones = sum(s.state in ('shown', 'leak') and not s.decision for s in rows)
            rest = (
                hubpages.form(
                    path,
                    csrf,
                    hubpages.hidden('page', 'rest'),
                    hubpages.hidden('who', who),
                    hubpages.hidden('decision', 'shared'),
                    el('button', 'The rest is all right', type='submit', class_='small'),
                    class_='inline',
                    data_confirm=f'Mark the {open_ones} pages that both users see, and that have no decision, as May see?',
                )
                if open_ones
                else Safe('')
            )
            parts.append(
                el(
                    'section',
                    el('div', el('h2', 'Pages'), rest, class_='card-head'),
                    el(
                        'p',
                        f'QA Bot does not know what {second} is allowed to see: you decide. A page marked “Must not see” gets a test, and it '
                        'fails as long as the page or its data is open. A page that is refused now gets a test that it stays so. '
                        'Changes count from the next run.',
                        class_='small',
                    ),
                    el(
                        'div',
                        el(
                            'table',
                            el(
                                'thead',
                                el(
                                    'tr',
                                    el('th', 'Page'),
                                    el('th', f'What {second} gets'),
                                    el('th', 'Your decision'),
                                ),
                            ),
                            el('tbody', *table),
                            class_='stack',
                        ),
                        class_='scroll-x',
                    ),
                    class_='panel',
                )
            )
        elif accounts:
            parts.append(
                el(
                    'section',
                    el(
                        'p',
                        'Nothing was compared yet. In Settings, click “Read the app again”.',
                        class_='faint',
                    ),
                    class_='panel empty',
                )
            )
        more = [a for a in accounts if a.who]
        parts.append(
            el(
                'section',
                el('div', el('h2', 'The second user'), class_='card-head'),
                el(
                    'p',
                    'An ordinary account of the app, with fewer rights than the first one, or with data of its own. The password is only typed '
                    'into the login form of the app.',
                    class_='small',
                ),
                hubpages.form(
                    f'/p/{project.id}/second-user',
                    csrf,
                    el(
                        'div',
                        el(
                            'div',
                            el('label', 'User name or email', for_='user2'),
                            el(
                                'input',
                                type='text',
                                name='user2',
                                id='user2',
                                value=project.other_user,
                                maxlength='200',
                                autocomplete='off',
                            ),
                        ),
                        el(
                            'div',
                            el('label', 'Password', for_='secret2'),
                            el(
                                'input',
                                type='password',
                                name='secret2',
                                id='secret2',
                                maxlength='200',
                                autocomplete='new-password',
                                placeholder='Leave empty to keep it' if project.other_user else '',
                            ),
                        ),
                        class_='field-row',
                    ),
                    el(
                        'div',
                        el('button', 'Save and read the app again', type='submit', class_='primary'),
                        class_='actions-row',
                    ),
                ),
                el('p', 'Without a user name the second user is removed.', class_='hint')
                if project.other_user
                else Safe(''),
                class_='panel',
            )
        )
        parts.append(
            el(
                'section',
                el('div', el('h2', 'More users'), class_='card-head'),
                el(
                    'p',
                    'For example a member and a guest. A visitor is somebody who is not logged in at all.',
                    class_='small',
                ),
                el(
                    'ul',
                    *[
                        el(
                            'li',
                            el('b', a.user or 'A visitor'),
                            Safe(' '),
                            hubpages.form(
                                f'/p/{project.id}/account',
                                csrf,
                                hubpages.hidden('remove', a.who),
                                el('button', 'Remove', type='submit', class_='small'),
                                class_='inline',
                                data_confirm=f'Remove {a.user or "the visitor"}, with your decisions for this user?',
                            ),
                        )
                        for a in more
                    ],
                )
                if more
                else Safe(''),
                hubpages.form(
                    f'/p/{project.id}/account',
                    csrf,
                    el(
                        'div',
                        el(
                            'div',
                            el('label', 'User name or email', for_='user3'),
                            el(
                                'input',
                                type='text',
                                name='user',
                                id='user3',
                                maxlength='200',
                                autocomplete='off',
                                required=True,
                            ),
                        ),
                        el(
                            'div',
                            el('label', 'Password', for_='secret3'),
                            el(
                                'input',
                                type='password',
                                name='secret',
                                id='secret3',
                                maxlength='200',
                                autocomplete='new-password',
                                required=True,
                            ),
                        ),
                        class_='field-row',
                    ),
                    el('div', el('button', 'Add this user', type='submit'), class_='actions-row'),
                ),
                hubpages.form(
                    f'/p/{project.id}/account',
                    csrf,
                    hubpages.hidden('visitor', '1'),
                    el('button', 'Add a visitor', type='submit'),
                    class_='inline',
                )
                if not any(a.who == VISITOR for a in more)
                else Safe(''),
                el(
                    'p',
                    'Read the app again after adding everybody: then their pages are compared.',
                    class_='hint',
                ),
                class_='panel',
            )
        )
        return self._page('Who sees what', join(parts), csrf, head, project=project, section='access')

    def _account(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        if project.kind != 'web' or not project.login_user or not project.may_change:
            raise StudioError(
                'Another user needs a web app with a test account, and your permission to send its forms.'
            )
        if project.state in ('exploring', 'planning'):
            raise StudioError('QA Bot is reading this app now. Try again when it is done.')
        if form.get('remove'):
            self.studio.remove_account(project.id, form['remove'])
            self.worker.write_access(project.id)
            return redirect(f'/p/{project.id}/access?done=' + urllib.parse.quote('This user was removed.'))
        who, secret = (
            (VISITOR, '')
            if form.get('visitor')
            else (form.get('user', '').strip()[:200], form.get('secret', '')[:200])
        )
        if who != VISITOR:
            if not who or not secret:
                raise StudioError('Another user needs a user name and a password.')
            if who.lower() in (project.login_user.strip().lower(), project.other_user.strip().lower()):
                raise StudioError('This user is there already.')
        self.studio.add_account(project.id, who, secret)
        name = 'A visitor' if who == VISITOR else who
        return redirect(
            f'/p/{project.id}/access?who={urllib.parse.quote(who)}&done='
            + urllib.parse.quote(f'{name} was added. Click “Read the app again” in Settings to compare.')
        )

    def _decide(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        page, decision = form.get('page', ''), form.get('decision', '')
        if decision not in ('', 'private', 'shared'):
            raise StudioError('This decision is not known.')
        if page == 'rest':
            picked = [
                s.id
                for s in self.studio.access(project.id)
                if s.state in ('shown', 'leak') and not s.decision and s.who == form.get('who', '')
            ]
        else:
            picked = [_number(page)]
        self.studio.decide_access(project.id, dict.fromkeys(picked, decision))
        self.worker.write_access(project.id)
        who = next((s.who for s in self.studio.access(project.id) if s.id in picked), '')
        return redirect(
            f'/p/{project.id}/access'
            + (f'?who={urllib.parse.quote(who)}' if who else '')
            + ('' if page == 'rest' else f'#page-{_number(page)}')
        )

    def _second_user(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        if project.kind != 'web' or not project.login_user or not project.may_change:
            raise StudioError(
                'A second user needs a web app with a test account, and your permission to send its forms.'
            )
        if project.state in ('exploring', 'planning'):
            raise StudioError('QA Bot is reading this app now. Try again when it is done.')
        user, secret = form.get('user2', '').strip()[:200], form.get('secret2', '')[:200]
        if user and user == project.other_user:
            secret = secret or project.other_secret
        if problem := _second_problem(project.login_user, user, secret):
            raise StudioError(problem)
        self.studio.update_project(project.id, other_user=user, other_secret=secret if user else '')
        if user != project.other_user:
            self.studio.save_access(project.id, [])
        self.worker.write_access(project.id)
        if not user:
            return redirect(
                f'/p/{project.id}/access?done='
                + urllib.parse.quote('The second user was removed, and its tests are not run any more.')
            )
        self.worker.prepare(project.id)
        return redirect(f'/p/{project.id}')

    def _screen(self, project: Project, csrf: str) -> Answer:
        found = self.studio.pages(project.id)
        data = found[0][2] if found else {}
        picture = self.folder / 'shots' / 'apps' / f'{project.id}.jpg'
        shot = (
            el(
                'a',
                el(
                    'img',
                    src=f'/p/{project.id}/screen.jpg',
                    alt='The first screen of the app',
                    class_='shot-big',
                ),
                href=f'/p/{project.id}/screen.jpg',
                target='_blank',
            )
            if picture.is_file()
            else el('p', 'No picture.', class_='faint')
        )
        facts = el(
            'dl',
            el('dt', 'Window'),
            el('dd', data.get('title') or '-'),
            el('dt', 'Buttons'),
            el('dd', ', '.join(data.get('buttons') or []) or '-'),
            el('dt', 'Fields'),
            el('dd', ', '.join(data.get('fields') or []) or '-'),
            el('dt', 'Windows'),
            el('dd', str(len(data.get('windows') or []))),
            class_='kv',
        )
        body = el(
            'div',
            el('section', el('div', el('h2', 'The first screen'), class_='card-head'), shot, class_='panel'),
            el(
                'div',
                el(
                    'section',
                    el('div', el('h2', 'What QA Bot found'), class_='card-head'),
                    facts,
                    class_='panel',
                ),
                el(
                    'section',
                    el('div', el('h2', 'Text on the screen (OCR)'), class_='card-head'),
                    el('pre', '\n'.join(data.get('lines') or []) or data.get('log') or '-'),
                    class_='panel',
                ),
            ),
            class_='split',
        )
        head = self._project_head(
            project, csrf, 'App map', sub='What QA Bot saw when it started the app in a test machine.'
        )
        return self._page('App map', body, csrf, head, project=project, section='map')

    def _audit(self, project_id: int, csrf: str) -> Answer:
        project = self.studio.project(project_id)
        head = self._project_head(
            project,
            csrf,
            'Website audit',
            sub='A read-only check of the site: links, speed, safety headers, '
            'accessibility and phone layout, with pictures.',
        )
        if project.kind != 'web':
            body = el(
                'section', el('p', 'A website audit is for web apps.', class_='faint'), class_='panel empty'
            )
            return self._page('Website audit', body, csrf, head, project=project, section='audit')
        start = hubpages.form(
            f'/p/{project.id}/audit',
            csrf,
            el('button', 'Run a website audit', type='submit', class_='primary'),
            class_='inline',
        )
        rows = []
        for report_id, url, made in self.studio.audits(project.id):
            report = self.auditor.get(report_id) if self.auditor is not None else None
            state = report.state if report is not None else 'expired'
            found = len(report.findings) if report is not None and report.state == 'done' else None
            rows.append(
                el(
                    'tr',
                    el(
                        'td',
                        el('a', when(made), href=f'/r/{report_id}') if report is not None else when(made),
                    ),
                    el('td', pill('off', 'Expired') if report is None else pill(state)),
                    el('td', '-' if found is None else f'{found} problem{"s" if found != 1 else ""}'),
                    el('td', url, class_='faint hide-sm'),
                )
            )
        listing = (
            el(
                'div',
                el(
                    'table',
                    el(
                        'thead',
                        el(
                            'tr',
                            el('th', 'Audit'),
                            el('th', 'State'),
                            el('th', 'Found'),
                            el('th', 'Address', class_='hide-sm'),
                        ),
                    ),
                    el('tbody', *rows),
                ),
                class_='scroll-x',
            )
            if rows
            else el('p', 'No audit yet.', class_='faint')
        )
        body = join(
            [
                el(
                    'section',
                    el('div', el('h2', project.url), start, class_='card-head'),
                    el(
                        'p',
                        'The audit never sends a form and never logs in. It opens at most 5 pages of the site, at desktop and phone size. '
                        'A report is kept for a day.',
                        class_='small',
                    ),
                    class_='panel',
                ),
                el(
                    'section',
                    el('div', el('h2', 'Audits of this app'), class_='card-head'),
                    listing,
                    class_='panel',
                ),
            ]
        )
        return self._page('Website audit', body, csrf, head, project=project, section='audit')

    def _start_audit(self, project_id: int) -> Answer:
        project = self.studio.project(project_id)
        if project.kind != 'web' or self.auditor is None:
            raise StudioError('A website audit is for web apps, and it needs the audit tool of the hub.')
        try:
            report_id = self.auditor.start(
                project.url, ['desktop', 'phone'], project.description[:500], '', 'owner', strict=False
            )
        except Exception as err:
            raise StudioError(str(err)) from err
        self.studio.add_audit(project.id, report_id, project.url)
        return redirect(f'/r/{report_id}')

    def _start(self, project_id: int, form: dict[str, str]) -> Answer:
        project = self.studio.project(project_id)
        if project.state in ('exploring', 'planning'):
            raise StudioError('The app is still being read. Wait until the test plan is ready.')
        if not self.studio.cases(project.id, enabled_only=True):
            raise StudioError('There is no test case to run. Read the app again, or turn some cases on.')
        run_id = self.worker.run(project.id, project.devices)
        return redirect(f'/run/{run_id}')

    def _start_failed(self, project_id: int) -> Answer:
        project = self.studio.project(project_id)
        if project.state in ('exploring', 'planning'):
            raise StudioError('The app is still being read. Wait until the test plan is ready.')
        if self._running(project.id):
            raise StudioError(
                'A run is not finished yet. Wait for it, or stop it, then run the failed tests.'
            )
        picks = failed_tests(self.studio.cases(project.id), self.studio.latest(project.id)[2])
        if not picks:
            raise StudioError('No test fails now, so there is nothing to run again.')
        screens = {device for _case, device in picks}
        run_id = self.worker.run(
            project.id,
            [d for d in project.devices if d in screens] + sorted(screens - set(project.devices)),
            picks,
        )
        return redirect(f'/run/{run_id}')

    def _run_crumbs(self, project: Project, run: Run) -> list[tuple[str, str]]:
        return [('Runs', f'/p/{project.id}/runs'), (f'Run {run.number}', f'/run/{run.id}')]

    def _run(self, run_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        title = run_name(run)
        if run.state not in ('queued', 'running'):
            return self._summary(run, project, counts, csrf)
        stop = hubpages.form(
            f'/run/{run.id}/stop',
            csrf,
            el('button', icon('stop'), 'Stop', type='submit', class_='danger'),
            class_='inline',
            data_confirm='Stop this run? The results so far are kept.',
        )
        done = counts['passed'] + counts['failed'] + counts['skipped'] + counts['blocked']
        device = 'android' if project.kind == 'android' else run.devices[0] if run.devices else 'desktop'
        address = (
            project.url
            if project.kind == 'web'
            else f'{project.url.removeprefix("app:")} · {machine_of(project)}'
        )
        frame = el(
            'div',
            el('div', el('i'), el('i'), el('i'), el('span', address, data_address=True), class_='chrome'),
            el('div', class_='notch'),
            el(
                'div',
                el(
                    'div',
                    el('img', alt='The screen of the test browser, live', data_shot=True, hidden=True),
                    el('span', class_='cursor', data_cursor=True, hidden=True),
                    class_='shot-wrap',
                ),
                el(
                    'p', 'The screen shows here as soon as the test starts.', class_='faint', data_noshot=True
                ),
                class_='screen',
            ),
            class_=f'device {device}',
            data_device=True,
        )
        where = (
            f'On {", ".join(run.devices)}'
            if project.kind == 'web'
            else f'On the phone: {self._phone_line(project)}'
            if project.kind == 'android'
            else f'A fresh {TEMPLATES[project.kind].title} machine for each case'
        )
        body = el(
            'div',
            el(
                'section',
                el(
                    'div',
                    el('h2', el('span', 'LIVE', class_='pill live'), el('span', 'Starting…', data_now=True)),
                    class_='card-head',
                ),
                frame,
                el('p', '', data_action=True, class_='action-line'),
                el('p', '', data_step=True, class_='now-line'),
                class_='panel stage',
            ),
            el(
                'section',
                el('div', el('h2', 'This test case'), class_='card-head'),
                el('p', '', data_current=True, class_='small'),
                el('ol', class_='steps live-steps', data_casesteps=True),
                el(
                    'div',
                    el('h2', 'Progress'),
                    el(
                        'span',
                        el('span', str(done), data_count='done'),
                        ' of ',
                        el('span', str(counts['total']), data_count='total'),
                        ' results',
                        class_='small',
                    ),
                    class_='card-head spaced',
                ),
                el('progress', value=str(done), max=str(max(1, counts['total']))),
                el(
                    'div',
                    el(
                        'span',
                        el('b', str(counts['passed']), data_count='passed'),
                        ' passed',
                        class_='pill passed plain',
                    ),
                    el(
                        'span',
                        el('b', str(counts['failed']), data_count='failed'),
                        ' failed',
                        class_='pill failed plain',
                    ),
                    el(
                        'span',
                        el('b', str(counts['skipped']), data_count='skipped'),
                        ' not run',
                        class_='pill skipped plain',
                    ),
                    class_='counts',
                ),
                el('h3', 'What QA Bot is doing'),
                el('ol', class_='feed'),
                class_='panel',
            ),
            class_='live-grid',
            data_live=f'/api/run/{run.id}/live',
        )
        head = heading(
            title,
            crumbs=self._run_crumbs(project, run)[:-1],
            sub=f'{where} · started {when(run.started_at or run.created_at)}',
            actions=[stop],
        )
        return self._page(f'{title} · {project.name}', body, csrf, head, project=project, section='live')

    def _summary(self, run: Run, project: Project, counts: dict[str, int], csrf: str) -> Answer:
        cases = {c.id: c for c in self.studio.cases(project.id, retired=True)}
        results = self.studio.results(run.id)
        ran = counts['passed'] + counts['failed']
        share = percent(counts['passed'], ran)
        new_bugs = [b for b in self.studio.bugs(project.id) if b.first_run_id == run.id]
        open_bugs = self.studio.bugs(project.id, open_only=True)
        high = [b for b in open_bugs if b.severity == 'high']
        ready = (
            ('Not ready', 'bad', f'{len(high)} high bug{"s are" if len(high) > 1 else " is"} open.')
            if high
            else (
                'Ready, with bugs',
                'warn',
                f'{len(open_bugs)} open bug{"s" if len(open_bugs) != 1 else ""}, none of them high.',
            )
            if open_bugs
            else ('Ready', 'good', 'No open bugs.')
        )
        if run.state != 'done':
            ready = (STATE_WORDS.get(run.state, run.state), 'warn', run.note or 'The run did not finish.')
        actions = [
            el('a', icon('download'), 'Excel', href=f'/run/{run.id}/export.xlsx', class_='btn'),
            el('a', icon('report'), 'Report', href=f'/run/{run.id}/report', class_='btn'),
            self._again_button(project, csrf),
            hubpages.form(
                f'/p/{project.id}/run',
                csrf,
                el('button', icon('play'), 'Run all tests', type='submit', class_='primary'),
                class_='inline',
            ),
        ]
        took = seconds_between(run.started_at, run.ended_at)
        stats = el(
            'div',
            el(
                'div',
                el('span', 'Pass rate'),
                el('b', f'{share}%'),
                el('small', f'{counts["passed"]} of {ran} passed'),
                class_='stat good' if share == 100 else 'stat',
            ),
            el(
                'div',
                el('span', 'Failed'),
                el('b', str(counts['failed'])),
                class_='stat bad' if counts['failed'] else 'stat',
            ),
            el(
                'div',
                el('span', 'Not run'),
                el('b', str(counts['skipped'] + counts['blocked'])),
                class_='stat',
            ),
            el(
                'div',
                el('span', 'New bugs'),
                el('b', str(len(new_bugs))),
                class_='stat bad' if new_bugs else 'stat',
            ),
            el(
                'div',
                el('span', 'Verdict'),
                el('b', ready[0]),
                el('small', ready[2]),
                class_=f'stat verdict {ready[1]}',
            ),
            class_='stats',
        )
        by_feature: dict[str, Counter[str]] = {}
        by_device: dict[str, Counter[str]] = {}
        for result in results:
            case = cases.get(result.case_id)
            if case is None:
                continue
            by_feature.setdefault(case.feature, Counter())[result.state] += 1
            by_device.setdefault(result.device, Counter())[result.state] += 1

        def breakdown(name: str, data: dict[str, Counter[str]]) -> Safe:
            rows = [
                el(
                    'tr',
                    el('td', key.capitalize() if name == 'Device' else key),
                    el('td', pill(*verdict(c))),
                    el('td', rate(c['passed'], c['passed'] + c['failed']), class_='num'),
                )
                for key, c in data.items()
            ]
            return el(
                'section',
                el('div', el('h2', f'By {name.lower()}'), class_='card-head'),
                el(
                    'div',
                    el(
                        'table',
                        el(
                            'thead',
                            el('tr', el('th', name), el('th', 'Result'), el('th', 'Passed', class_='num')),
                        ),
                        el('tbody', *rows),
                    ),
                    class_='scroll-x',
                ),
                class_='panel',
            )

        result_rows = []
        for result in sorted(results, key=lambda r: ({'failed': 0, 'passed': 2}.get(r.state, 1), r.id)):
            case = cases.get(result.case_id)
            if case is None:
                continue
            result_rows.append(
                el(
                    'tr',
                    el('td', case.code, class_='code'),
                    el(
                        'td',
                        el('a', case.title, href=f'/run/{run.id}/r/{result.id}'),
                        el('span', case.feature, class_='sub'),
                    ),
                    el('td', result.device, class_='hide-sm'),
                    el('td', pill(result.state)),
                    el('td', result.actual, class_='muted hide-sm'),
                    el('td', self._bug_link(result.bug_id)),
                )
            )
        body = join(
            [
                el(
                    'p',
                    f'This run {STATE_WORDS.get(run.state, run.state).lower()}: {run.note}',
                    class_='warn',
                )
                if run.state in ('failed', 'stopped')
                else Safe(''),
                stats,
                breakdown('Feature', by_feature),
                breakdown('Device', by_device) if len(by_device) > 1 else Safe(''),
                el(
                    'section',
                    el('div', el('h2', 'New bugs'), class_='card-head'),
                    self._bug_table(new_bugs, {}, with_project=False),
                    class_='panel',
                )
                if new_bugs
                else Safe(''),
                el(
                    'section',
                    el('div', el('h2', 'Every result'), class_='card-head'),
                    el(
                        'div',
                        el(
                            'table',
                            el(
                                'thead',
                                el(
                                    'tr',
                                    el('th', 'ID'),
                                    el('th', 'Test case'),
                                    el('th', 'Screen', class_='hide-sm'),
                                    el('th', 'Result'),
                                    el('th', 'Actual result', class_='hide-sm'),
                                    el('th', 'Bug'),
                                ),
                            ),
                            el('tbody', *result_rows),
                        ),
                        class_='scroll-x',
                    ),
                    class_='panel',
                ),
            ]
        )
        sub = (
            f'{", ".join(run.devices)} · {when(run.started_at)} · {duration(took)}'
            if took
            else ', '.join(run.devices)
        )
        head = heading(
            run_name(run),
            crumbs=self._run_crumbs(project, run)[:-1],
            sub=join([run_pill(run, counts), f'  {sub}']),
            actions=actions,
        )
        return self._page(
            f'Run {run.number} · {project.name}', body, csrf, head, project=project, section='runs'
        )

    def _bug_link(self, bug_id: int | None) -> Safe:
        if not bug_id:
            return el('span', '-', class_='faint')
        try:
            bug = self.studio.bug(bug_id)
        except StudioError:
            return el('span', '-', class_='faint')
        return el('a', bug.code, href=f'/bug/{bug.id}', class_='code')

    def _steps(self, result: Result) -> Safe:
        items = []
        for step in self.studio.steps(result.id):
            shot = (
                el(
                    'a',
                    el(
                        'img',
                        src=f'/shot/{step.picture}',
                        alt=f'The screen after step {step.n}',
                        loading='lazy',
                    ),
                    href=f'/shot/{step.picture}',
                    target='_blank',
                    class_='shot',
                    title='Open the picture',
                )
                if step.picture
                else Safe('')
            )
            items.append(el('li', el('div', el('span', step.text), shot), class_=step.state))
        return el('ol', *items, class_='steps')

    def _result(self, run_id: int, result_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        result = self.studio.result(result_id)
        if result.run_id != run.id:
            raise StudioError('This result does not exist.')
        case = self.studio.case(result.case_id)
        project = self.studio.project(run.project_id)
        facts = el(
            'dl',
            el('dt', 'Feature'),
            el('dd', case.feature),
            el('dt', 'Type'),
            el('dd', f'{KIND_WORDS.get(case.kind, case.kind)}, {case.priority} priority'),
            el('dt', 'Screen'),
            el('dd', result.device),
            el('dt', 'Test data'),
            el('dd', case.test_data or '-'),
            el('dt', 'Tries'),
            el('dd', str(result.tries)),
            el('dt', 'Bug'),
            el('dd', self._bug_link(result.bug_id)),
            class_='kv',
        )
        body = join(
            [
                el(
                    'div',
                    el('div', el('b', 'Expected'), case.expected),
                    el(
                        'div',
                        el('b', 'Actual'),
                        result.actual or '-',
                        class_='bad'
                        if result.state == 'failed'
                        else 'plain'
                        if result.state != 'passed'
                        else '',
                    ),
                    class_='ea',
                ),
                el(
                    'div',
                    el(
                        'section',
                        el('div', el('h2', 'Steps'), class_='card-head'),
                        self._steps(result),
                        class_='panel',
                    ),
                    el(
                        'div',
                        el(
                            'section',
                            el('div', el('h2', 'Details'), class_='card-head'),
                            facts,
                            class_='panel',
                        ),
                        self._evidence(result.evidence or {}),
                    ),
                    class_='split',
                ),
            ]
        )
        title = f'{case.code} · {case.title}'
        head = heading(
            title, crumbs=self._run_crumbs(project, run), sub=join([pill(result.state), f'  {result.device}'])
        )
        return self._page(title, body, csrf, head, project=project, section='runs')

    def _evidence(self, evidence: dict[str, Any]) -> Safe:
        rows = []
        names = {
            'script_errors': 'Script errors',
            'failed_files': 'Files that could not be loaded',
            'sent': 'Data sent',
            'answers': 'Answers of the server',
            'blocked': 'Blocked by the network guard',
            'log': 'What the app wrote',
            'windows': 'Windows on the screen',
            'screen_text': 'Text on the screen (OCR)',
        }
        if 'screen_text' in evidence:
            rows = [el('p', str(evidence.get('machine', '')), class_='small')]
            for key in ('log', 'windows', 'screen_text'):
                values = evidence.get(key) or []
                if values:
                    rows.append(el('div', el('h3', names[key]), el('pre', '\n'.join(str(v) for v in values))))
            if not evidence.get('windows'):
                rows.append(
                    el(
                        'p',
                        'At the end no window of the app was on the screen.'
                        + ('' if evidence.get('log') else ' The app wrote nothing.'),
                        class_='faint',
                    )
                )
            return el(
                'section',
                el('div', el('h2', 'What the test machine saw'), class_='card-head'),
                *rows,
                class_='panel',
            )
        for key, label in names.items():
            values = evidence.get(key) or []
            if values:
                rows.append(el('div', el('h3', label), el('pre', '\n'.join(str(v) for v in values))))
        return el(
            'section',
            el('div', el('h2', 'What the browser saw'), class_='card-head'),
            *(rows or [el('p', 'No script errors, no failed files.', class_='faint')]),
            class_='panel',
        )

    def _report(self, run_id: int, csrf: str) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        cases = {c.id: c for c in self.studio.cases(project.id, retired=True)}
        bugs = [
            b for b in self.studio.bugs(project.id) if b.last_run_id == run.id or b.first_run_id == run.id
        ]
        ran = counts['passed'] + counts['failed']
        failed = [r for r in self.studio.results(run.id) if r.state == 'failed']
        body = join(
            [
                el(
                    'section',
                    el('div', el('h2', 'Summary'), class_='card-head'),
                    el(
                        'dl',
                        el('dt', 'App'),
                        el('dd', f'{project.name} ({project.url})'),
                        el('dt', 'Run'),
                        el('dd', f'{run.number}, {when(run.started_at)}'),
                        el('dt', 'Screens'),
                        el('dd', ', '.join(run.devices)),
                        el('dt', 'Test cases'),
                        el('dd', str(len({r.case_id for r in self.studio.results(run.id)}))),
                        el('dt', 'Results'),
                        el(
                            'dd',
                            f'{counts["passed"]} passed, {counts["failed"]} failed, {counts["skipped"]} not run',
                        ),
                        el('dt', 'Pass rate'),
                        el('dd', f'{percent(counts["passed"], ran)}%'),
                        el('dt', 'Bugs'),
                        el('dd', str(len(bugs))),
                        class_='kv',
                    ),
                    class_='panel',
                ),
                el(
                    'section',
                    el('div', el('h2', 'Bugs'), class_='card-head'),
                    el(
                        'div',
                        el(
                            'table',
                            el(
                                'thead',
                                el(
                                    'tr',
                                    el('th', 'Bug'),
                                    el('th', 'Severity'),
                                    el('th', 'Title'),
                                    el('th', 'Device'),
                                    el('th', 'Actual result'),
                                ),
                            ),
                            el(
                                'tbody',
                                *[
                                    el(
                                        'tr',
                                        el('td', b.code),
                                        el('td', b.severity),
                                        el('td', b.title),
                                        el('td', b.device),
                                        el('td', b.actual),
                                    )
                                    for b in bugs
                                ],
                            ),
                        ),
                        class_='scroll-x',
                    )
                    if bugs
                    else el('p', 'No bugs were found.', class_='faint'),
                    class_='panel',
                ),
                el(
                    'section',
                    el('div', el('h2', 'Failed test cases'), class_='card-head'),
                    el(
                        'div',
                        el(
                            'table',
                            el(
                                'thead',
                                el(
                                    'tr',
                                    el('th', 'ID'),
                                    el('th', 'Test case'),
                                    el('th', 'Device'),
                                    el('th', 'Expected'),
                                    el('th', 'Actual'),
                                ),
                            ),
                            el(
                                'tbody',
                                *[
                                    el(
                                        'tr',
                                        el('td', cases[r.case_id].code),
                                        el('td', cases[r.case_id].title),
                                        el('td', r.device),
                                        el('td', cases[r.case_id].expected),
                                        el('td', r.actual),
                                    )
                                    for r in failed
                                    if r.case_id in cases
                                ],
                            ),
                        ),
                        class_='scroll-x',
                    )
                    if failed
                    else el('p', 'No test case failed.', class_='faint'),
                    class_='panel',
                ),
                el(
                    'p',
                    'Made by QA Bot. Every result comes from a real run; the checks are decided by code.',
                    class_='small',
                ),
            ]
        )
        title = f'Test report · run {run.number}'
        head = heading(
            title,
            crumbs=self._run_crumbs(project, run),
            sub=project.name,
            actions=[el('button', 'Print or save as PDF', type='button', data_print=True, class_='primary')],
        )
        return self._page(title, body, csrf, head, project=project, section='runs')

    def _export(self, run_id: int) -> Answer:
        run = self.studio.run(run_id)
        project = self.studio.project(run.project_id)
        counts = self.studio.counts(run.id)
        cases = self.studio.cases(project.id)
        by_id = {c.id: c for c in cases}
        ran = counts['passed'] + counts['failed']
        summary = xlsx.Sheet('Summary', ['', ''], [22, 70], key_value=True)
        for name, value in (
            ('Project', project.name),
            ('App address', project.url),
            ('Run', run.number),
            ('Started', when(run.started_at)),
            ('Ended', when(run.ended_at)),
            ('Screens', ', '.join(run.devices)),
            ('Passed', counts['passed']),
            ('Failed', counts['failed']),
            ('Not run', counts['skipped']),
            ('Pass rate', f'{percent(counts["passed"], ran)}%'),
            ('Open bugs', len(self.studio.bugs(project.id, open_only=True))),
        ):
            summary.add(name, value)
        sheet_cases = xlsx.Sheet(
            'Test cases',
            [
                'ID',
                'Feature',
                'Test case',
                'Type',
                'Priority',
                'Steps',
                'Test data',
                'Expected result',
                'Sends a form',
                'On',
            ],
            [8, 18, 40, 12, 10, 60, 40, 45, 12, 6],
            wrap=(5, 6, 7),
        )
        for case in cases:
            steps = '\n'.join(f'{n}. {describe(step)}' for n, step in enumerate(case.steps, start=1))
            sheet_cases.add(
                case.code,
                case.feature,
                case.title,
                KIND_WORDS.get(case.kind, case.kind),
                case.priority.capitalize(),
                steps,
                case.test_data,
                case.expected,
                'Yes' if case.changes_data else 'No',
                'Yes' if case.enabled else 'No',
            )
        sheet_run = xlsx.Sheet(
            'Test run',
            ['ID', 'Test case', 'Device', 'Result', 'Actual result', 'Seconds', 'Bug'],
            [8, 40, 10, 10, 60, 9, 9],
            results_column=3,
            wrap=(4,),
        )
        for result in self.studio.results(run.id):
            case = by_id.get(result.case_id)
            if case is None:
                continue
            bug = self.studio.bug(result.bug_id).code if result.bug_id else ''
            sheet_run.add(
                case.code,
                case.title,
                result.device,
                {'skipped': 'Not run'}.get(result.state, result.state.capitalize()),
                result.actual,
                round(result.ms / 1000, 1),
                bug,
            )
        sheet_bugs = xlsx.Sheet(
            'Bugs',
            [
                'Bug',
                'Severity',
                'State',
                'Title',
                'Test case',
                'Device',
                'Expected',
                'Actual',
                'Found in run',
            ],
            [8, 10, 11, 45, 9, 10, 45, 50, 12],
            wrap=(6, 7),
        )
        runs = {r.id: r.number for r in self.studio.runs(project.id, limit=1000)}
        for bug in self.studio.bugs(project.id):
            case = by_id.get(bug.case_id or 0)
            sheet_bugs.add(
                bug.code,
                bug.severity.capitalize(),
                STATE_WORDS.get(bug.state, bug.state),
                bug.title,
                case.code if case else '',
                bug.device,
                bug.expected,
                bug.actual,
                runs.get(bug.first_run_id or 0, ''),
            )
        data = xlsx.workbook([summary, sheet_cases, sheet_run, sheet_bugs])
        name = re.sub(r'[^A-Za-z0-9]+', '-', project.name).strip('-').lower() or 'project'
        return Answer(
            200,
            data,
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            {'Content-Disposition': f'attachment; filename="{name}-run{run.number}.xlsx"'},
        )

    def _bug_table(
        self, bugs: list[Bug], names: dict[int, str], *, with_project: bool = True, short: bool = False
    ) -> Safe:
        wide = not short
        rows = [
            el(
                'tr',
                el('td', el('a', b.code, href=f'/bug/{b.id}'), class_='code'),
                el('td', pill(b.severity)),
                el('td', el('a', b.title, href=f'/bug/{b.id}'), el('span', b.actual[:160], class_='sub')),
                *(
                    [
                        el(
                            'td',
                            el('a', names.get(b.project_id, ''), href=f'/p/{b.project_id}/bugs'),
                            class_='hide-sm',
                        )
                    ]
                    if with_project
                    else []
                ),
                *([el('td', b.device, class_='hide-sm')] if wide else []),
                el('td', pill(b.state)),
                *([el('td', when(b.updated_at), class_='faint hide-sm')] if wide else []),
            )
            for b in bugs
        ]
        head = [
            el('th', 'Bug'),
            el('th', 'Severity'),
            el('th', 'Title'),
            *([el('th', 'Project', class_='hide-sm')] if with_project else []),
            *([el('th', 'Screen', class_='hide-sm')] if wide else []),
            el('th', 'State'),
            *([el('th', 'Changed', class_='hide-sm')] if wide else []),
        ]
        return el('div', el('table', el('thead', el('tr', *head)), el('tbody', *rows)), class_='scroll-x')

    def _bugs(self, csrf: str, show: str) -> Answer:
        names = {p.id: p.name for p in self.studio.projects()}
        every = self.studio.bugs()
        picked = [
            b
            for b in every
            if (b.state != 'closed' if show == 'open' else b.state == 'closed' if show == 'closed' else True)
        ]
        tabs = el(
            'nav',
            *[
                el('a', f'{label} ({n})', href=f'/bugs?show={key}', class_='on' if show == key else '')
                for key, label, n in (
                    ('open', 'Open', sum(b.state != 'closed' for b in every)),
                    ('closed', 'Closed', sum(b.state == 'closed' for b in every)),
                    ('all', 'All', len(every)),
                )
            ],
            class_='sub',
        )
        body = join(
            [
                tabs,
                el('section', self._bug_table(picked, names), class_='panel')
                if picked
                else el('section', el('p', 'No bugs here.', class_='faint'), class_='panel empty'),
            ]
        )
        head = heading(
            'All bugs',
            crumbs=[('Projects', '/')],
            sub='The bugs of every project. A bug closes itself when its test passes again.',
        )
        return self._page('All bugs', body, csrf, head, section='bugs')

    def _bug(self, bug_id: int, csrf: str, done: str) -> Answer:
        bug = self.studio.bug(bug_id)
        project = self.studio.project(bug.project_id)
        case = self.studio.case(bug.case_id) if bug.case_id else None
        result = self.studio.bug_result(bug.id, bug.device)
        seen = self.studio.bug_devices(bug.id)
        change = hubpages.form(
            f'/bug/{bug.id}/state',
            csrf,
            el(
                'select',
                *[el('option', STATE_WORDS[s], value=s, selected=s == bug.state) for s in BUG_STATES],
                name='state',
                aria_label='State',
            ),
            el('button', 'Change', type='submit'),
            class_='row',
        )
        start = (
            [
                f'Start {project.url.removeprefix("app:")} in a fresh {TEMPLATES[project.kind].title} test machine'
            ]
            if project.kind in TEMPLATES
            else [
                f'Install {project.url.removeprefix("app:")} on an Android phone, clear its data and open it'
            ]
            if project.kind == 'android'
            else []
        )
        repro = (
            el(
                'ol',
                *[el('li', text) for text in start + [describe(step) for step in case.steps]],
                class_='repro',
            )
            if case
            else el('p', '-')
        )
        facts = el(
            'dl',
            el('dt', 'Test case'),
            el('dd', f'{case.code} · {case.title}' if case else '-'),
            el('dt', 'Seen on'),
            el('dd', ', '.join(seen) or bug.device),
            el('dt', 'Test data'),
            el('dd', case.test_data if case and case.test_data else '-'),
            el('dt', 'Found'),
            el('dd', when(bug.created_at)),
            el('dt', 'Last seen'),
            el('dd', when(bug.updated_at)),
            class_='kv',
        )
        body = join(
            [
                el('p', done[:200], class_='note') if done else Safe(''),
                el(
                    'div',
                    el('div', el('b', 'Expected'), bug.expected),
                    el('div', el('b', 'Actual'), bug.actual, class_='bad'),
                    class_='ea',
                ),
                el(
                    'div',
                    el(
                        'div',
                        el(
                            'section',
                            el('div', el('h2', 'Steps to reproduce'), class_='card-head'),
                            repro,
                            class_='panel',
                        ),
                        el(
                            'section',
                            el(
                                'div',
                                el(
                                    'h2', f'Pictures of the run, on {result.device}' if result else 'Pictures'
                                ),
                                class_='card-head',
                            ),
                            self._steps(result) if result else el('p', '-', class_='faint'),
                            class_='panel',
                        ),
                    ),
                    el(
                        'div',
                        el(
                            'section',
                            el('div', el('h2', 'Details'), class_='card-head'),
                            facts,
                            el('h3', 'State'),
                            change,
                            class_='panel',
                        ),
                        self._evidence(result.evidence) if result else Safe(''),
                    ),
                    class_='split',
                ),
            ]
        )
        title = f'{bug.code} · {bug.title}'
        head = heading(
            title,
            crumbs=[('Bugs', f'/p/{project.id}/bugs')],
            sub=join([pill(bug.severity, f'{bug.severity.capitalize()} severity'), ' ', pill(bug.state)]),
        )
        return self._page(title, body, csrf, head, project=project, section='pbugs')

    def machine(self) -> dict[str, Any]:
        if self._machine is not None:
            return self._machine()
        memory = memory_gb()
        disk = shutil.disk_usage(self.folder) if self.folder.exists() else None
        return {
            'browser': find_browser() or '',
            'memory': memory,
            'disk_free_gb': disk.free / 1024**3 if disk else None,
            'cpus': os.cpu_count() or 0,
            'models': model_server(self.model_url),
            'adb': shutil.which('adb') or '',
            'docker': shutil.which('docker') or '',
            'lab': self.lab.check() if self.lab is not None else None,
        }

    def _android_action(self, action: str, form: dict[str, str]) -> Answer:
        lab = self.worker.android
        try:
            if action == 'virtual-get':
                lab.virtual.get_later()
                done = 'Downloading the virtual phone from Google. This page shows how far it is.'
            elif action in ('virtual-start', 'virtual-stop', 'virtual-reset'):
                if action == 'virtual-reset' and self.worker.busy:
                    raise LabError('QA Bot is working now. Reset the virtual phone when the job is done.')
                lab.virtual.later(action.removeprefix('virtual-'))
                done = {
                    'virtual-start': 'Starting the virtual phone. The first start takes a few minutes.',
                    'virtual-stop': 'Stopping the virtual phone.',
                    'virtual-reset': 'Making the virtual phone fresh.',
                }[action]
            elif action == 'tools':
                done = f'adb is ready: {lab.get_tools()}'
            elif action == 'pair':
                done = f'Paired: {lab.pair(form.get("address", ""), form.get("code", ""))}. Now connect with the address under IP address & Port.'
            elif action == 'connect':
                done = f'Connected: {lab.connect(form.get("address", ""))}'
            elif action == 'disconnect':
                lab.disconnect(form.get('serial', ''))
                done = 'The phone was disconnected.'
            else:
                return Answer(404, b'', 'text/plain; charset=utf-8')
        except Exception as err:
            said = str(err) if isinstance(err, LabError) else f'{type(err).__name__}: {err}'
            return redirect('/machines?problem=' + urllib.parse.quote(said[:300]) + '#android')
        return redirect('/machines?done=' + urllib.parse.quote(done[:300]) + '#android')

    def _virtual_panel(self, csrf: str, v: dict[str, Any]) -> Safe:
        p = v['progress']
        head = el(
            'div',
            el('h2', 'Virtual phone (Android 14)'),
            pill('running', 'Downloading')
            if p['working']
            else pill('off', 'Not downloaded')
            if not v['installed']
            else pill('running', 'Checking')
            if v.get('accel_checking')
            else pill('failed', v.get('accel_label') or 'No hypervisor')
            if not v['accel_ok']
            else pill('failed', _PORT_PILLS[v['state']])
            if v['state'] in _PORT_PILLS
            else pill('ready', 'On')
            if v['state'] == 'ready'
            else pill('running', 'Starting')
            if v['state'] == 'starting'
            else pill('off', 'Off'),
            class_='card-head',
        )
        about = el(
            'p',
            "QA Bot's own phone: the official Android Emulator of Google with Android 14 (Google APIs), 1080 × 2400. "
            'Your apps are tested on it, never on a phone of yours. It starts by itself when a test needs it.',
        )
        parts: list[Safe] = [head, about]
        if p['working']:
            share = int(100 * p['done'] / p['total']) if p['total'] else 0
            parts += [
                el('p', p['step'] + (f': {share}%' if p['total'] else '…')),
                el('progress', value=str(p['done']), max=str(p['total'] or 1), aria_label='Download'),
                el('p', 'This page refreshes by itself.', class_='faint'),
            ]
        elif not v['installed']:
            if p['error']:
                parts.append(el('p', f'The download stopped: {p["error"]}', class_='warn'))
            parts += [
                hubpages.form(
                    '/lab/android/virtual-get',
                    csrf,
                    el('button', 'Get the virtual phone (about 2 GB)', type='submit', class_='primary'),
                    class_='inline',
                ),
                el(
                    'p',
                    'From Google, once. By downloading it you accept the ',
                    el(
                        'a',
                        'Android Software Development Kit License Agreement',
                        href=LICENSE_URL,
                        rel='noopener noreferrer',
                        target='_blank',
                    ),
                    ' of Google. It is kept in the folder of the hub (about 6 GB on disk with the phone).',
                    class_='hint',
                ),
            ]
        elif not v['accel_ok']:
            parts.append(el('p', v['accel'], class_='note' if v.get('accel_checking') else 'warn'))
        else:
            if v['state'] in _PORT_WORDS:
                parts.append(el('p', _PORT_WORDS[v['state']].format(serial=v['serial']), class_='warn'))
            parts += [
                el('p', f'{v["accel"]} adb name: {v["serial"]}.', class_='small'),
                el(
                    'div',
                    *[
                        hubpages.form(
                            f'/lab/android/virtual-{action}',
                            csrf,
                            el('button', label, type='submit', class_=css),
                            class_='inline',
                            **(
                                {
                                    'data_confirm': 'Make the virtual phone fresh? Every app and all data on it are deleted.'
                                }
                                if action == 'reset'
                                else {}
                            ),
                        )
                        for action, label, css in (
                            ('start', 'Start', 'primary'),
                            ('stop', 'Stop', ''),
                            ('reset', 'Reset (fresh phone)', ''),
                        )
                    ],
                    class_='actions-row',
                ),
            ]
        if v.get('note'):
            parts.append(el('p', v['note'], class_='warn' if v['note'].startswith('Problem') else 'note'))
        return el('section', *parts, class_='panel', id='virtual')

    def _android_panel(self, csrf: str) -> Safe:
        check = self.worker.android.check(fresh=True)
        virtual = self._virtual_panel(csrf, check['virtual'])
        if not check['adb']:
            return join(
                [
                    virtual,
                    el(
                        'section',
                        el(
                            'div',
                            el('h2', 'A phone of yours (optional)'),
                            pill('off', 'adb is missing'),
                            class_='card-head',
                        ),
                        el(
                            'p',
                            'QA Bot can also test on a real Android phone, with adb, the official tool of Google (Android platform-tools). '
                            'Get it once; it is kept in the folder of the hub.',
                        ),
                        hubpages.form(
                            '/lab/android/tools',
                            csrf,
                            el(
                                'button',
                                'Get the Android platform-tools from Google (about 8 MB)',
                                type='submit',
                            ),
                            class_='inline',
                        ),
                        class_='panel',
                        id='android',
                    ),
                ]
            )
        rows = [
            el(
                'tr',
                el('td', el('b', d['model'] or 'Android device'), el('span', d['serial'], class_='sub')),
                el('td', f'Android {d["android"]}' if d['android'] else '-'),
                el(
                    'td',
                    pill('ready', 'Ready')
                    if d['state'] == 'device'
                    else pill('failed', 'Tap Allow on the phone')
                    if d['state'] == 'unauthorized'
                    else pill('off', d['state']),
                ),
                el('td', 'Wi-Fi' if wireless(d['serial']) else 'USB', class_='hide-sm'),
                el(
                    'td',
                    hubpages.form(
                        '/lab/android/disconnect',
                        csrf,
                        el('input', type='hidden', name='serial', value=d['serial']),
                        el('button', 'Disconnect', type='submit', class_='small'),
                        class_='inline',
                    )
                    if re.fullmatch(r'.+:\d{1,5}', d['serial'])
                    else Safe(''),
                ),
            )
            for d in check['devices']
        ]
        table = (
            el(
                'div',
                el(
                    'table',
                    el(
                        'thead',
                        el(
                            'tr',
                            el('th', 'Device'),
                            el('th', 'Android'),
                            el('th', 'State'),
                            el('th', 'Link', class_='hide-sm'),
                            el('th', ''),
                        ),
                    ),
                    el('tbody', *rows),
                ),
                class_='scroll-x',
            )
            if rows
            else el('p', 'No phone is connected yet.', class_='faint')
        )
        usb = el(
            'div',
            el('h3', 'With a USB cable'),
            el(
                'ol',
                el(
                    'li',
                    'On the phone: Settings → About device → tap Build number 7 times (Developer options).',
                ),
                el('li', 'Settings → Developer options → turn on USB debugging (and Stay awake).'),
                el('li', 'Connect the phone with a data cable, and tap Allow on the phone.'),
                el('li', 'Open this page again: the phone shows in the list.'),
                class_='repro',
            ),
        )
        wifi = el(
            'div',
            el('h3', 'By Wi-Fi (Android 11 or newer)'),
            el(
                'ol',
                el(
                    'li',
                    'Developer options → turn on Wireless debugging (the phone and this computer in the same Wi-Fi).',
                ),
                el('li', 'Tap Pair device with pairing code, and type here what the phone shows.'),
                class_='repro',
            ),
            hubpages.form(
                '/lab/android/pair',
                csrf,
                el(
                    'div',
                    el(
                        'div',
                        el('label', 'Pairing address', for_='pair-address'),
                        el(
                            'input',
                            type='text',
                            name='address',
                            id='pair-address',
                            placeholder='192.168.1.23:37155',
                            required=True,
                        ),
                    ),
                    el(
                        'div',
                        el('label', 'Pairing code', for_='pair-code'),
                        el(
                            'input',
                            type='text',
                            name='code',
                            id='pair-code',
                            placeholder='123456',
                            inputmode='numeric',
                            maxlength='6',
                            required=True,
                        ),
                    ),
                    class_='field-row',
                ),
                el('div', el('button', 'Pair', type='submit'), class_='actions-row'),
            ),
            el(
                'p',
                'Then type the address under IP address & Port (on the Wireless debugging screen):',
                class_='hint',
            ),
            hubpages.form(
                '/lab/android/connect',
                csrf,
                el(
                    'div',
                    el(
                        'input',
                        type='text',
                        name='address',
                        placeholder='192.168.1.23:41239',
                        required=True,
                        aria_label='IP address and port',
                    ),
                    el('button', 'Connect', type='submit', class_='primary'),
                    class_='row',
                ),
            ),
        )
        ready = sum(d['state'] == 'device' for d in check['devices'])
        notes = (
            el(
                'div',
                el('h3', 'Removed apps'),
                el('ul', *[el('li', line) for line in self.worker.notes[-8:]]),
                class_='spaced',
            )
            if self.worker.notes
            else Safe('')
        )
        return join(
            [
                virtual,
                el(
                    'section',
                    el(
                        'div',
                        el('h2', 'A phone of yours (optional)'),
                        pill('ready', f'{ready} ready') if ready else pill('off', 'No phone'),
                        class_='card-head',
                    ),
                    table,
                    el(
                        'details',
                        el('summary', 'Connect a phone of yours'),
                        el('div', usb, wifi, class_='grid-2 spaced'),
                    ),
                    notes,
                    el('p', f'adb: {check["adb"]}', class_='small'),
                    class_='panel',
                    id='android',
                ),
            ]
        )

    def _machines(self, csrf: str, done: str = '', problem: str = '') -> Answer:
        m = self.machine()
        memory = m['memory']
        models = m['models']
        model_state = (
            ('off', 'Not set')
            if not self.model
            else ('failed', 'No answer')
            if models is None
            else ('ready', 'Ready')
            if self.model in models
            else ('failed', 'Not on the server')
        )
        cards = [
            (
                'This computer',
                'ready',
                'Ready',
                f'{m["cpus"]} CPU cores'
                + (f' · {memory[0]:.1f} GB memory ({memory[1]:.1f} GB free)' if memory else '')
                + (f' · {m["disk_free_gb"]:.0f} GB free disk' if m['disk_free_gb'] is not None else ''),
            ),
            (
                'Web browser',
                'ready' if m['browser'] else 'failed',
                'Ready' if m['browser'] else 'Missing',
                (m['browser'] + ' · tests at desktop, tablet and phone size')
                if m['browser']
                else 'No Edge, Chrome or Chromium was found.',
            ),
            (
                'AI model',
                model_state[0],
                model_state[1],
                f'{self.model or "none"}'
                + (f' · on the server: {", ".join(models)}' if models else '')
                + '. The fixed QA rules work without a model.',
            ),
            (
                'Worker',
                'running' if self.worker.busy else 'ready',
                'Busy' if self.worker.busy else 'Idle',
                f'Now: {self.worker.busy}'
                if self.worker.busy
                else f'{self.worker.waiting()} job(s) waiting. One job runs at a time, so a small server is not filled up.',
            ),
            self._android_card(),
            *self._lab_cards(m.get('lab'), m['docker']),
        ]
        grid = el(
            'div',
            *[
                el(
                    'section',
                    el('div', el('h2', name), pill(state, label), class_='row'),
                    el('p', text),
                    class_='panel machine' + (' off' if state == 'off' else ''),
                )
                for name, state, label, text in cards
            ],
            class_='machines',
        )
        note = el(
            'p',
            'A 7B model needs about 5 GB of memory, a 3B model about 2.5 GB. On a server with 12 GB that also runs other '
            'things, use a 3B model (for example qwen2.5:3b).',
            class_='small',
        )
        head = heading(
            'Test lab', sub='What this computer can test now. Every value is read from this machine.'
        )
        messages = join(
            [
                el('p', done[:300], class_='note') if done else Safe(''),
                el('p', problem[:300], class_='warn') if problem else Safe(''),
            ]
        )
        v = self.worker.android.check()['virtual']
        busy = (
            v['progress']['working']
            or v['state'] in ('starting', 'unknown')
            or v.get('accel_checking')
            or v.get('note', '').endswith('…')
        )
        return self._page(
            'Test lab',
            join([messages, grid, self._android_panel(csrf), note]),
            csrf,
            head,
            section='lab',
            refresh=5 if busy else 0,
        )

    def _android_card(self) -> tuple[str, str, str, str]:
        check = self.worker.android.check()
        v = check['virtual']
        allow = (
            ' A phone of yours waits: unlock it and tap Allow (USB debugging).'
            if any(d['state'] == 'unauthorized' for d in check['devices'])
            else ''
        )
        if v['installed'] and v['accel_ok']:
            if v['state'] in _PORT_WORDS:
                return (
                    'Android apps',
                    'failed',
                    _PORT_PILLS[v['state']],
                    _PORT_WORDS[v['state']].format(serial=v['serial']) + allow,
                )
            now = {'ready': 'It is on now.', 'starting': 'It is starting now.'}.get(
                v['state'], 'It is off now.'
            )
            return (
                'Android apps',
                'ready',
                'Ready',
                f"QA Bot's virtual phone (Android 14) starts by itself when a test needs it. {now}{allow}",
            )
        if v['installed'] and v.get('accel_checking'):
            return ('Android apps', 'running', 'Checking', v['accel'] + allow)
        if v['installed']:
            return ('Android apps', 'failed', v.get('accel_label') or 'No hypervisor', v['accel'] + allow)
        ready = [d for d in check['devices'] if d['state'] == 'device']
        if ready:
            return (
                'Android apps',
                'ready',
                'Ready',
                'A phone of yours is connected: '
                + ', '.join(d['model'] or d['serial'] for d in ready)
                + ". QA Bot's virtual phone is not downloaded yet.",
            )
        if any(d['state'] == 'unauthorized' for d in check['devices']):
            return (
                'Android apps',
                'failed',
                'Allow USB debugging',
                'A phone of yours is connected: unlock it and tap Allow. '
                "Or get QA Bot's virtual phone (Android 14) below, once.",
            )
        return ('Android apps', 'off', 'Not set up', "Get QA Bot's virtual phone (Android 14) below, once.")

    @staticmethod
    def _lab_cards(lab: dict[str, Any] | None, docker: str) -> list[tuple[str, str, str, str]]:
        if not lab or not lab.get('server'):
            why = (lab or {}).get('why') or 'Docker runs the test machines of desktop apps.'
            return [
                (
                    'Desktop apps',
                    'off',
                    'Needs Docker',
                    'Linux programs, and Windows programs in Wine, each in a fresh test machine.',
                ),
                (
                    'Docker',
                    'off' if not docker else 'failed',
                    'Not found' if not docker else 'Not running',
                    why,
                ),
            ]
        server, images = lab['server'], lab.get('images') or {}
        built = [TEMPLATES[name].title for name, ok in images.items() if ok]
        missing = [TEMPLATES[name].title for name, ok in images.items() if not ok]
        machines = ('Built: ' + ', '.join(built) + '. ' if built else '') + (
            'Built on first use: ' + ', '.join(missing) + '.' if missing else ''
        )
        facts = (
            f'Docker {server.get("version", "")} · {server.get("os", "")}/{server.get("arch", "")}'
            + (f' · kernel {server["kernel"]}' if server.get('kernel') else '')
            + (f' · {server["cpus"]} CPUs, {server["memory_gb"]} GB for Docker' if server.get('cpus') else '')
        )
        return [
            ('Desktop apps', 'ready', 'Ready', 'Linux programs, and Windows programs in Wine. ' + machines),
            ('Docker', 'ready', 'Running', facts),
        ]

    def _feed(self, project_id: int, after: int) -> Answer:
        project = self.studio.project(project_id)
        events = self.studio.events(project_id=project.id, after=after)
        return as_json(
            {
                'state': project.state,
                'note': project.note,
                'events': [{'id': e.id, 'at': e.at, 'kind': e.kind, 'text': e.text} for e in events],
            }
        )

    def _live(self, run_id: int, after: int) -> Answer:
        run = self.studio.run(run_id)
        counts = self.studio.counts(run.id)
        counts['done'] = counts['passed'] + counts['failed'] + counts['skipped'] + counts['blocked']
        events = self.studio.events(run_id=run.id, after=after)
        project = self.studio.project(run.project_id)
        now, step, picture, device = '', '', '', run.devices[0] if run.devices else 'desktop'
        case_steps: list[dict[str, str]] = []
        running = [r for r in self.studio.results(run.id) if r.state == 'running']
        if running:
            result = running[-1]
            case = self.studio.case(result.case_id)
            now = f'{case.code} on {result.device}: {case.title}'
            device = result.device
            case_steps = self._case_steps(project, case, result)
            steps = self.studio.steps(result.id)
            if steps:
                step = f'Step {steps[-1].n}: {steps[-1].text}'
                picture = f'/shot/{steps[-1].picture}' if steps[-1].picture else ''
        if project.kind == 'android':
            device = 'android'
        if not picture:
            last = self.studio.last_picture(run.id)
            picture = f'/shot/{last}' if last else ''
        live = self.worker.live.get(run.id)
        return as_json(
            {
                'state': run.state,
                'counts': counts,
                'now': now,
                'step': step,
                'picture': picture,
                'device': device,
                'steps': case_steps,
                **(live.state() if live is not None else {'frame': 0}),
                'events': [{'id': e.id, 'at': e.at, 'kind': e.kind, 'text': e.text} for e in events],
            }
        )

    def _frame(self, run_id: int) -> Answer:
        live = self.worker.live.get(run_id)
        if live is None or not live.jpeg:
            return Answer(404, b'', 'text/plain; charset=utf-8')
        return picture_answer(live.jpeg, 'no-store')

    def _case_steps(self, project: Project, case: Case, result: Result) -> list[dict[str, str]]:
        planned = (
            (
                [f'Start {project.name}']
                if project.kind in TEMPLATES
                else [f'Open {project.name}']
                if project.kind == 'android'
                else []
            )
            + [describe(step) for step in case.steps]
            + [f'Check: {case.expected}']
        )
        done = self.studio.steps(result.id)
        steps = [{'text': s.text, 'state': s.state} for s in done]
        for n, text in enumerate(planned[len(done) :]):
            steps.append({'text': text, 'state': 'now' if n == 0 else 'waiting'})
        return steps[:40]

    def _shot(self, run_id: int, name: str) -> Answer:
        path = self.folder / 'shots' / str(run_id) / name
        if not path.is_file():
            return Answer(404, b'', 'text/plain; charset=utf-8')
        return picture_answer(path.read_bytes(), 'private, max-age=86400')


def _second_problem(first: str, second: str, secret: str) -> str:
    if not second.strip():
        return ''
    if not first.strip():
        return 'A second test account needs a first one.'
    if second.strip().lower() == first.strip().lower():
        return 'The second test account must be another user than the first one.'
    return '' if secret else 'The second test account needs its password.'


def _number(text: str) -> int:
    return int(text) if text.isdigit() and len(text) < 12 else 0
