from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from qa.browsercheck import find_browser
from qa.studio import plan
from qa.studio.browse import Browse, CannotUse, StepProblem
from qa.studio.db import Studio
from qa.studio.explore import explore
from qa.studio.run import Runner
from qa.studio.summary import gaps
from qa.studio.worker import save_draft

browser = pytest.mark.skipif(find_browser() is None, reason='needs Edge, Chrome or Chromium')

HEAD = "<!doctype html><html lang=en><meta name=viewport content='width=device-width'><title>{t}</title><h1>{t}</h1>"
PROJECTS = (
    HEAD.format(t='Projects')
    + """<form id=f><label for=n>Project name</label><input id=n required><button type=submit>Create project</button></form>
<ul id=list></ul><script>
const show = (name) => { const li = document.createElement('li'); li.textContent = name; list.append(li); };
fetch('/api/projects').then(r => r.json()).then(all => all.forEach(show));
f.onsubmit = async (e) => { e.preventDefault(); const name = n.value;
  const r = await fetch('/api/projects', {method: 'POST', body: JSON.stringify({name})}); n.value = ''; LIST show(name); };
</script>"""
)
BUTTONS = (
    HEAD.format(t='Tools')
    + """<p id=out></p>
<button onclick="out.textContent='open'">Show details</button><button onclick="nothing.here()">New report</button>
<button onclick="fetch('/api/broken')">Edit list</button><button>Filter</button><button onclick="fetch('/api/deleted')">Delete all</button>
<button onclick="fetch('/api/deleted')">Send now</button><div role=tab tabindex=0 onclick="out.textContent='tab'">History</div><button disabled>New thing</button>"""
)
WIDGETS = (
    HEAD.format(t='Booking')
    + """<form id=f><div role=combobox tabindex=0 aria-label=Room aria-required=true id=room onclick="opts.hidden=false">Select a room</div>
<ul id=opts role=listbox hidden><li role=option>Select a room</li><li role=option onclick="room.textContent='Blue room';opts.hidden=true">Blue room</li></ul>
<label for=day>Date</label><input id=day readonly required onclick="cal.hidden=false">
<table id=cal hidden><tr><td class=day onclick="day.value='2026-12-14'">14</td><td class=day onclick="day.value='2026-12-15'">15</td></tr></table>
<label for=from>From</label><input id=from type=date min=2027-02-01 max=2027-03-01>
<label for=size>Size</label><input id=size type=range min=10 max=50 step=5 value=10>
<div role=slider tabindex=0 aria-label=Volume aria-valuenow=3 id=vol></div><div role=slider tabindex=0 aria-label=Stuck aria-valuenow=3 style="width:9px;height:9px"></div>
<div role=switch tabindex=0 aria-checked=false aria-label="I agree" id=ok onclick="this.setAttribute('aria-checked','true')">off</div>
<div contenteditable=true aria-label=Story id=story style="min-height:20px">old</div><button type=submit>Book</button></form><p id=out></p>
<style>#vol{width:80px;height:12px}</style><script>
vol.onkeydown = (e) => { if (e.key === 'ArrowRight') vol.setAttribute('aria-valuenow', +vol.getAttribute('aria-valuenow') + 1); };
f.onsubmit = (e) => { e.preventDefault(); fetch('/api/book', {method: 'POST', body: JSON.stringify({room: room.textContent, when: day.value, from: from.value,
  size: size.value, ok: ok.getAttribute('aria-checked'), story: story.textContent})}); out.textContent = 'Booked'; };</script>"""
)


class App:
    def __init__(self) -> None:
        self.mode = 'good'
        self.projects: list[str] = []
        self.booked: list[dict] = []
        self.got: list[str] = []
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None: ...

            def answer(self, status: int, body: str, kind: str = 'text/html') -> None:
                data = body.encode()
                self.send_response(status)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                app.got.append(self.path)
                pages = {
                    '/projects': PROJECTS.replace(
                        'LIST', 'if (true)' if app.mode != 'quiet' else 'if (false)'
                    ),
                    '/tools': BUTTONS,
                    '/booking': WIDGETS,
                }
                if self.path == '/':
                    links = ''.join(
                        f'<a href={p}>{p}</a> '
                        for p in (
                            *pages,
                            '/orders/1',
                            '/orders/2',
                            '/people/ann',
                            '/people/bob',
                            '/people/cem',
                            '/people/dan',
                        )
                    )
                    return self.answer(200, HEAD.format(t='Start') + links)
                if self.path in pages:
                    return self.answer(200, pages[self.path])
                if self.path.startswith('/orders/'):
                    return self.answer(
                        200, HEAD.format(t=f'Order {self.path[-1]}') + '<table><tr><td>Tea</table>'
                    )
                if self.path.startswith('/people/'):
                    return self.answer(
                        200,
                        HEAD.format(t=self.path[8:])
                        + (
                            '<form><input name=q aria-label=Q></form>'
                            if self.path.endswith('dan')
                            else '<p class=bio>Hello'
                        ),
                    )
                if self.path == '/api/projects':
                    return self.answer(200, json.dumps(app.projects), 'application/json')
                self.answer(500 if self.path == '/api/broken' else 404, '')

            def do_POST(self) -> None:
                data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path == '/api/book':
                    app.booked.append(data)
                elif app.mode != 'loses':
                    app.projects.append(data['name'])
                self.answer(200, '{}', 'application/json')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def app():
    made = App()
    yield made
    made.server.shutdown()
    made.server.server_close()


def _read(app: App, path: str) -> dict:
    with Browse(app.url) as browse:
        browse.use_device('desktop')
        browse.goto(app.url + path)
        browse.wait_until_quiet()
        return browse.snapshot()


def _run(
    studio: Studio, tmp_path: Path, drafts: list[plan.Draft], url: str, devices: list[str] | None = None
) -> dict[str, tuple[str, str]]:
    found = studio.projects()
    project = (
        found[0]
        if found
        else studio.add_project(
            name='App', url=url, description='', devices=devices or ['desktop'], may_change=True
        )
    )
    for draft in drafts:
        save_draft(studio, project.id, draft)
    run = studio.add_run(project.id, devices or ['desktop'])
    Runner(studio, tmp_path / 'shots').run(run.id)
    cases = {c.id: c for c in studio.cases(project.id)}
    return {
        f'{cases[r.case_id].title}' + ('' if r.device == 'desktop' else f' on {r.device}'): (
            r.state,
            r.actual,
        )
        for r in studio.results(run.id)
    }


@browser
def test_data_that_is_gone_after_saving_is_a_bug(app: App, tmp_path: Path) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    drafts = [d for d in plan.rule_cases([_read(app, '/projects')]) if d.title.endswith('with valid data')]
    assert drafts[0].checks == [{'check': 'accepted'}, {'check': 'saved'}]
    [(state, actual)] = _run(studio, tmp_path, drafts, app.url).values()
    assert state == 'passed' and 'is still there' in actual and app.projects[0].startswith('QA test ')
    app.mode = 'loses'
    [(state, actual)] = _run(studio, tmp_path, drafts, app.url).values()
    assert state == 'failed' and 'was not saved' in actual and studio.bugs(1)[0].severity == 'high'


@browser
def test_data_that_was_never_seen_is_only_a_note_until_a_run_found_it(app: App, tmp_path: Path) -> None:
    drafts = [d for d in plan.rule_cases([_read(app, '/projects')]) if d.title.endswith('with valid data')]

    app.mode = 'quiet'
    studio = Studio(tmp_path / 's.sqlite')
    real, app.projects = app.projects, _Forget()
    [(state, actual)] = _run(studio, tmp_path, drafts, app.url).values()
    assert state == 'passed' and 'Look once by hand' in actual
    app.projects = real
    [(state, actual)] = _run(studio, tmp_path, drafts, app.url).values()
    assert state == 'passed' and 'is still there' in actual
    app.projects = _Forget()
    [(state, actual)] = _run(studio, tmp_path, drafts, app.url).values()
    assert state == 'failed' and 'In an earlier run' in actual


class _Forget(list):
    def append(self, _item: object) -> None: ...


@browser
def test_safe_buttons_are_clicked_once_and_the_others_never(app: App, tmp_path: Path) -> None:
    page = _read(app, '/tools')
    drafts = plan.button_cases(page, set())
    assert [d.steps[-1]['what'] for d in drafts] == [
        'Show details',
        'New report',
        'Edit list',
        'Filter',
        'History',
    ] and all(d.changes_data for d in drafts)
    assert not [d for d in plan.rule_cases([page]) if 'button' in d.title]
    found = _run(Studio(tmp_path / 's.sqlite'), tmp_path, drafts, app.url, ['desktop', 'phone'])
    by = {title.split('“')[1].split('”')[0]: value for title, value in found.items()}
    assert len(found) == 5 and by['Show details'] == by['History'] == ('passed', 'As expected.')
    assert by['New report'][0] == 'failed' and 'Script error' in by['New report'][1]
    assert by['Edit list'][0] == 'failed' and '500' in by['Edit list'][1]
    assert by['Filter'][0] == 'passed' and 'Nothing on the page changed' in by['Filter'][1]
    assert '/api/deleted' not in app.got


@browser
def test_a_button_is_not_clicked_when_another_one_is_in_its_place(app: App) -> None:
    with Browse(app.url) as browse:
        browse.goto(app.url + '/tools')
        with pytest.raises(CannotUse):
            browse.press('button:nth-of-type(5)', 'Open the door')
        browse.press('button:nth-of-type(5)', 'Show details')
        assert browse.evaluate('out.textContent') == 'open'
    assert '/api/deleted' not in app.got


@browser
def test_drawn_fields_are_used_like_a_person_does(app: App, tmp_path: Path) -> None:
    page = _read(app, '/booking')
    kinds = {f['label']: f['type'] for f in page['forms'][0]['fields']}
    assert kinds == {
        'Room': 'combobox',
        'Date': 'text',
        'From': 'date',
        'Size': 'range',
        'Volume': 'slider',
        'Stuck': 'slider',
        'I agree': 'checkbox',
        'Story': 'richtext',
    }
    drafts = plan.rule_cases([page])
    titles = [d.title for d in drafts]
    assert (
        'Book with From before its first day is refused' in titles
        and 'Book with From after its last day is refused' in titles
    )
    wanted = ('Book with valid data', 'Volume moves', 'Stuck moves')
    found = _run(
        Studio(tmp_path / 's.sqlite'), tmp_path, [d for d in drafts if d.title.startswith(wanted)], app.url
    )
    assert found['Book with valid data'][0] == 'passed', found
    assert app.booked[-1] == {
        'room': 'Blue room',
        'when': '2026-12-15',
        'from': '2027-02-01',
        'size': '15',
        'ok': 'true',
        'story': 'Test value',
    }
    assert (
        found['Volume moves with the arrow keys'][0] == 'passed'
        and found['Stuck moves with the arrow keys'][0] == 'failed'
    )


@browser
def test_pages_of_one_kind_are_opened_and_only_the_first_gets_every_check(app: App) -> None:
    with Browse(app.url) as browse:
        pages = explore(browse, app.url, max_pages=20)
    assert plan.mark_twins(pages) == 3
    like = {str(p['url']).removeprefix(app.url): p.get('like') for p in pages}
    assert (
        like['/orders/2'] == 'Order 1'
        and like['/people/bob'] == like['/people/cem'] == 'ann'
        and not like['/people/dan']
        and not like['/tools']
    )
    drafts = plan.rule_cases(pages)
    assert [d.title for d in drafts if d.page_url.endswith('/orders/2')] == ['Open Order 2']
    assert len([d for d in drafts if d.page_url.endswith('/orders/1')]) > 3


def test_twins_are_told_as_not_fully_tested(tmp_path: Path) -> None:
    studio = Studio(tmp_path / 's.sqlite')
    project = studio.add_project(
        name='App', url='http://x/', description='', devices=['desktop'], may_change=True
    )
    found = gaps(
        project,
        [{'url': 'http://x/', 'title': 'Home'}, {'url': 'http://x/o/2', 'title': 'Two', 'like': 'One'}],
        [],
        None,
        [],
    )
    assert [g.items for g in found if g.title == '1 page is only opened'] == [['Two (like One)']]


def test_a_list_that_cannot_be_used_is_no_bug_of_the_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert issubclass(CannotUse, StepProblem)
    assert plan.valid_value({'tag': 'input', 'type': 'date', 'min': '2030-01-05', 'label': 'Day'}) == (
        'fill',
        '2030-01-05',
    )
    assert plan.valid_value({'tag': 'input', 'type': 'text', 'readonly': True, 'label': 'Total'}) == (
        'skip',
        '',
    )
