from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from qa.studio.browse import ACTS

MAX_REQUIRED_CASES = 4
MAX_BUTTONS = 6
LONG_TEXT = 'A' * 300


@dataclass
class Draft:
    feature: str
    title: str
    kind: str
    priority: str
    page_url: str
    steps: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    expected: str
    test_data: str = ''
    changes_data: bool = False
    source: str = 'rule'
    extra: dict[str, Any] = field(default_factory=dict)


def opening(page: dict[str, Any]) -> list[dict[str, Any]]:
    login = page.get('login')
    return ([login] if login else []) + [{'do': 'open', 'url': str(page['url'])}]


_RISKY = re.compile(
    rf'\b(?:{ACTS}|delete|remove|destroy|erase|wipe|clear|deactivate|disable|close account|log ?-?out|sign ?-?out|logoff|reset|revoke|'
    r'subscribe|unsubscribe|leave|block|ban|suspend|transfer|pay|purchase|buy|checkout|check out|(?:place|submit|complete|confirm)(?: \w+)? order|order now|'
    r'book now|upgrade|downgrade|withdraw|refund|donate|accept|decline|terminate|cancel (?:order|subscription|booking|plan)|restart|shut ?down|restore|import|publish)\b',
    re.I,
)
_DIRECT = re.compile(
    r'\b(?:send|submit|save|post|approve|reject|accept|decline|confirm|invite|generate|run|deploy|execute|start|stop|merge|cancel|archive|'
    r'subscribe|follow|print|download|export|upload|install|uninstall|connect|disconnect|sync|call|record|like|vote|order|book|upgrade|'
    r'rotate|mark|log ?in|sign ?in|continue with|rebuild|retry|apply|update|turn (?:on|off)|enable|undo|empty|kick|mute|lock|unlock|join|request|close|trash|attach|pin|star)\b',
    re.I,
)
_ACCOUNT = re.compile(r'\b(?:profile|account|settings?|preferences|security|password)\b', re.I)


def risky(page: dict[str, Any], text: str) -> bool:
    return bool(page.get('login')) and bool(
        _RISKY.search(re.sub(r'[\W_]+', ' ', text)) or _is_account_page(page)
    )


def _is_account_page(page: dict[str, Any]) -> bool:
    parts = urllib.parse.urlsplit(str(page.get('url', '')))
    return bool(
        _ACCOUNT.search(re.sub(r'[-_/]+', ' ', f'{parts.path} {parts.fragment} {page.get("title") or ""}'))
    )


def risky_form(form: dict[str, Any], page: dict[str, Any]) -> bool:
    if not page.get('login'):
        return False
    parts = urllib.parse.urlsplit(str(form.get('action') or ''))
    action = urllib.parse.unquote_plus(f'{parts.path} {parts.query} {parts.fragment}')
    return any(is_password(f) for f in form.get('fields') or []) or risky(
        page, f'{(form.get("submit") or {}).get("text") or ""} {action}'
    )


def page_name(page: dict[str, Any]) -> str:
    if page.get('name'):
        return str(page['name'])
    title = re.split(r'\s+[|–—·:-]\s+', str(page.get('title') or '').strip())[0].strip()
    if title:
        return title[:40]
    path = urllib.parse.urlsplit(str(page.get('url', ''))).path.strip('/')
    return path.split('/')[-1].replace('-', ' ').replace('_', ' ').capitalize()[:40] or 'Home'


def _words(f: dict[str, Any]) -> str:
    return f'{f.get("name", "")} {f.get("label", "")}'.lower()


def field_label(f: dict[str, Any]) -> str:
    label = str(f.get('label') or f.get('name') or f.get('type') or 'the field').strip()
    return label[:40]


def is_email(f: dict[str, Any]) -> bool:
    if f.get('type') == 'email':
        return True
    return bool(re.search(r'e-?mail', _words(f))) and not re.search(r'user|login|phone|mobile', _words(f))


def is_password(f: dict[str, Any]) -> bool:
    return f.get('type') == 'password'


def asks_for_a_reset(form: dict[str, Any], page: dict[str, Any]) -> bool:
    words = f'{(form.get("submit") or {}).get("text") or ""} {" ".join(page.get("headings") or [])}'
    return not any(is_password(f) for f in form.get('fields') or []) and bool(
        re.search(r'forgot|forgotten|reset|recover', words, re.I)
    )


_PERSON = re.compile(r'\buser ?name\b|\bmember\b|\bcolleague\b', re.I)


_NOT_FOUND = re.compile(
    r'(?:error )?404(?: error)?(?:\W+(?:page )?not found)?[.!]?|'
    r'(?:sorry, )?(?:the |this )?(?:page )?(?:(?:was |is |could |can)?not )(?:be )?found[.!]?',
    re.I,
)


def says_not_found(heading: str) -> bool:
    return bool(_NOT_FOUND.fullmatch(' '.join(heading.split())))


def names_a_person(f: dict[str, Any]) -> bool:
    return (
        f.get('tag') == 'input'
        and f.get('type') in ('text', 'search', '')
        and bool(_PERSON.search(_words(f)))
    )


def needs_a_person(form: dict[str, Any], page: dict[str, Any]) -> bool:
    return bool(page.get('login')) and any(names_a_person(f) for f in form.get('fields') or [])


NEW_NAME = 'QA test {number}'
_THING = re.compile(
    r'\b(?:project|team|group|repo|repository|product|item|company|folder|file|list|channel|board|event|course|category|label|'
    r'tag|workspace|department|organi[sz]ation|package|branch|page|document|role)\b.{0,12}\bname\b|^\W*(?:title|subject)\b|\b(?:title|subject)\W*$',
    re.I,
)
_DATE = re.compile(r'\b(?:date|day|birthday|deadline|due|from|until)\b', re.I)


def fresh(value: str, number: int) -> str:
    return value.replace('{number}', f'{number % 1_000_000:06d}')


def form_name(form: dict[str, Any], page: dict[str, Any]) -> str:
    fields = form.get('fields') or []
    submit = str((form.get('submit') or {}).get('text') or '').strip()
    words = (submit + ' ' + ' '.join(page.get('headings') or [])).lower()
    passwords = sum(1 for f in fields if is_password(f))
    if passwords >= 2 or re.search(r'sign ?up|register|create (an )?account', words):
        return 'Sign up'
    if passwords == 1:
        return 'Login'
    if (
        form.get('method') == 'get'
        and len(fields) <= 3
        and any(f.get('type') in ('search', 'text') for f in fields)
    ):
        return 'Search'
    generic = {'send', 'submit', 'ok', 'go', 'save', 'continue', 'next', 'send message', 'submit form'}
    if submit and len(submit) <= 24 and submit.lower() not in generic:
        return submit[:1].upper() + submit[1:]
    if page_name(page) and page_name(page) != 'Home':
        return f'{page_name(page)} form'
    return f'Form on {page_name(page)}'


def valid_value(f: dict[str, Any], n: int = 1) -> tuple[str, str]:
    kind, words = str(f.get('type') or ''), _words(f)
    if f.get('tag') == 'select':
        options = [o for o in f.get('options') or [] if o]
        return ('choose', options[1] if len(options) > 1 else options[0]) if options else ('skip', '')
    if kind == 'combobox' or f.get('popup'):
        return 'pick', ''
    if kind == 'slider':
        return 'skip', ''
    if f.get('readonly'):
        return ('pick_date', '') if _DATE.search(words) else ('skip', '')
    if kind in ('checkbox', 'radio'):
        return (
            ('tick', '')
            if f.get('required') or re.search(r'agree|terms|accept|consent', words) or kind == 'radio'
            else ('skip', '')
        )
    if is_email(f):
        value = f'qa.tester+{n}@example.com'
    elif is_password(f):
        value = 'Test-Pass-2026!'
    elif kind == 'tel' or re.search(r'phone|mobile|tel\b', words):
        value = '0712345678'
    elif kind == 'url' or 'website' in words:
        value = 'https://example.com'
    elif kind == 'range':
        low, high, step = _number(f.get('min')) or 0, _number(f.get('max')), _number(f.get('step')) or 1
        value = f'{min(low + step, 100 if high is None else high):g}'
    elif kind == 'week':
        value = (date.today() + timedelta(days=30)).strftime('%G-W%V')
    elif kind == 'number':
        low, high = _number(f.get('min')), _number(f.get('max'))
        value = str(int(low) if low is not None else 2 if high is None or high >= 2 else int(high))
    elif kind == 'date':
        value = _in_range(date.today() + timedelta(days=30), f)
    elif kind == 'datetime-local':
        value = (date.today() + timedelta(days=30)).isoformat() + 'T10:30'
    elif kind == 'time':
        value = '10:30'
    elif kind == 'month':
        value = (date.today() + timedelta(days=40)).strftime('%Y-%m')
    elif kind == 'color':
        value = '#336699'
    elif re.search(r'card|ccnum', words):
        value = '4242424242424242'
    elif re.search(r'cvc|cvv|security code', words):
        value = '123'
    elif re.search(r'zip|postal|postcode', words):
        value = '10115'
    elif 'city' in words:
        value = 'Colombo'
    elif 'country' in words:
        value = 'Sri Lanka'
    elif 'address' in words or 'street' in words:
        value = '12 Test Street'
    elif _THING.search(words):
        limit = int(f.get('maxlength') or 0)
        if not limit or limit >= len(fresh(NEW_NAME, 0)):
            return 'fill', NEW_NAME
        value = 'Test value'
    elif 'first' in words:
        value = 'Test'
    elif 'last' in words or 'surname' in words:
        value = 'User'
    elif 'name' in words or 'user' in words:
        value = 'Test User'
    elif f.get('tag') == 'textarea':
        value = 'This is a test message from QA Bot.'
    else:
        value = 'Test value'
    if f.get('maxlength'):
        value = value[: int(f['maxlength'])]
    if f.get('minlength') and len(value) < int(f['minlength']):
        value = value + 'x' * (int(f['minlength']) - len(value))
    return ('fill', value)


def _day(text: object) -> date | None:
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _in_range(day: date, f: dict[str, Any]) -> str:
    low, high = _day(f.get('min')), _day(f.get('max'))
    day = min(day, high) if high else day
    return (max(day, low) if low else day).isoformat()


def _number(text: object) -> float | None:
    try:
        return float(str(text))
    except ValueError:
        return None


def fill_steps(
    fields: list[dict[str, Any]],
    *,
    empty: str = '',
    replace: dict[str, str] | None = None,
    login: tuple[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    steps: list[dict[str, Any]] = []
    data: list[str] = []
    radios: set[str] = set()
    for n, f in enumerate(fields, start=1):
        label, sel = field_label(f), str(f['sel'])
        if f.get('type') == 'radio':
            if f.get('name') in radios:
                continue
            radios.add(str(f.get('name')))
        if sel == empty and valid_value(f, n)[0] in ('pick', 'pick_date'):
            data.append(f'{label} = (nothing chosen)')
            continue
        if sel == empty:
            steps.append({'do': 'fill', 'sel': sel, 'value': '', 'field': label})
            data.append(f'{label} = (empty)')
            continue
        if replace and sel in replace:
            steps.append({'do': 'fill', 'sel': sel, 'value': replace[sel], 'field': label})
            data.append(f'{label} = {_short(replace[sel])}')
            continue
        if login and is_password(f):
            steps.append({'do': 'secret', 'sel': sel, 'field': label})
            data.append(f'{label} = (the test password)')
            continue
        if login and (is_email(f) or re.search(r'user|login|name', _words(f))) and login[0]:
            steps.append({'do': 'fill', 'sel': sel, 'value': login[0], 'field': label})
            data.append(f'{label} = {login[0]}')
            continue
        action, value = valid_value(f, n)
        if action == 'skip':
            continue
        step: dict[str, Any] = {'do': action, 'sel': sel, 'field': label}
        if action in ('pick', 'pick_date'):
            steps.append(step)
            data.append(f'{label} = {"the first choice" if action == "pick" else "a day of this month"}')
            continue
        if action != 'tick':
            step['value'] = value
        steps.append(step)
        shown = value.replace('{number}', 'and a new number') if value == NEW_NAME else _short(value)
        data.append(f'{label} = {shown if action != "tick" else "ticked"}')
    return steps, data


def _short(value: str) -> str:
    return value if len(value) <= 30 else f'{value[:12]}… ({len(value)} characters)'


def page_cases(page: dict[str, Any], *, first: bool) -> list[Draft]:
    url, name = str(page['url']), page_name(page)
    open_step = opening(page)
    found = [
        Draft(
            name,
            f'Open {name}',
            'positive',
            'high' if first else 'medium',
            url,
            open_step,
            [{'check': 'opens'}, {'check': 'no_script_errors'}, {'check': 'no_broken_files'}],
            'The page opens with no script errors and no missing files.',
        ),
        Draft(
            name,
            f'{name} fits the screen',
            'layout',
            'medium',
            url,
            open_step,
            [{'check': 'fits_screen'}],
            'Nothing on the page is wider than the screen, so there is no side scrolling.',
        ),
    ]
    links = [link for link in page.get('links') or [] if _same_origin(str(link.get('href', '')), url)]
    if links:
        found.append(
            Draft(
                name,
                f'Links on {name} work',
                'positive',
                'medium',
                url,
                open_step,
                [{'check': 'links_ok'}],
                'Every link of this page to the app opens a page (no 404 or error page).',
            )
        )
    if page.get('forms') or page.get('loose'):
        found.append(
            Draft(
                name,
                f'Fields on {name} have names for screen readers',
                'access',
                'low',
                url,
                open_step,
                [{'check': 'fields_labelled'}],
                'Every field has a label that a screen reader can read.',
            )
        )
    found.append(
        Draft(
            name,
            f'Pictures on {name} have alt text',
            'access',
            'low',
            url,
            open_step,
            [{'check': 'images_alt'}],
            'Every picture has an alt text.',
        )
    )
    found.append(
        Draft(
            name,
            f'{name} loads in under 3 seconds',
            'speed',
            'low',
            url,
            open_step,
            [{'check': 'fast', 'ms': 3000}],
            'The page has loaded in less than 3 seconds.',
        )
    )
    return found


def _same_origin(a: str, b: str) -> bool:
    x, y = urllib.parse.urlsplit(a), urllib.parse.urlsplit(b)
    return (x.scheme, x.netloc.lower()) == (y.scheme, y.netloc.lower())


def form_cases(form: dict[str, Any], page: dict[str, Any], login: tuple[str, str] | None) -> list[Draft]:
    url = str(page['url'])
    fields = [f for f in form.get('fields') or [] if f.get('sel')]
    submit = form.get('submit')
    if not fields:
        return []
    name = form_name(form, page)
    feature = page_name(page)
    sends = form.get('method') != 'get'
    found: list[Draft] = []
    click = [{'do': 'click', 'sel': submit['sel'], 'what': submit.get('text') or 'Send'}] if submit else []
    open_step = opening(page)
    if risky_form(form, page):
        pass
    elif name == 'Login':
        if login and login[0]:
            steps, data = fill_steps(fields, login=login)
            found.append(
                Draft(
                    feature,
                    'Log in with the test account',
                    'positive',
                    'high',
                    url,
                    open_step + steps + click,
                    [{'check': 'accepted'}, {'check': 'logged_in'}],
                    'The login works and the login form is gone.',
                    '; '.join(data),
                    changes_data=sends,
                )
            )
        password = next((f for f in fields if is_password(f)), None)
        if password and click:
            steps, data = fill_steps(fields, replace={str(password['sel']): 'wrong-Pass-123'})
            found.append(
                Draft(
                    feature,
                    'Log in with a wrong password is refused',
                    'negative',
                    'high',
                    url,
                    open_step + steps + click,
                    [{'check': 'rejected'}, {'check': 'not_logged_in'}],
                    'The login is refused with a message, and no one is logged in.',
                    '; '.join(data),
                    changes_data=sends,
                )
            )
    elif click:
        steps, data = fill_steps(fields)
        if not needs_a_person(form, page):
            found.append(
                Draft(
                    feature,
                    f'{name} with valid data',
                    'positive',
                    'high',
                    url,
                    open_step + steps + click,
                    [{'check': 'accepted'}]
                    + (
                        [{'check': 'saved'}]
                        if sends and any(s.get('value') == NEW_NAME for s in steps)
                        else []
                    ),
                    'The form is accepted: no error message and no server error.',
                    '; '.join(data),
                    changes_data=sends,
                )
            )
        required = [
            f for f in fields if f.get('required') and f.get('type') not in ('checkbox', 'radio', 'hidden')
        ]
        for f in required[:MAX_REQUIRED_CASES]:
            steps, data = fill_steps(fields, empty=str(f['sel']))
            found.append(
                Draft(
                    feature,
                    f'{name} with {field_label(f)} empty is refused',
                    'negative',
                    'high' if f is required[0] else 'medium',
                    url,
                    open_step + steps + click,
                    [{'check': 'rejected'}],
                    f'The form is not sent, and it says that {field_label(f)} is needed.',
                    '; '.join(data),
                    changes_data=sends,
                )
            )
        if not required and sends and len(fields) >= 2:
            steps = [
                {'do': 'fill', 'sel': str(f['sel']), 'value': '', 'field': field_label(f)}
                for f in fields
                if f.get('tag') not in ('select', 'custom')
                and f.get('type') not in ('checkbox', 'radio', 'range', 'color')
                and not f.get('readonly')
            ]
            found.append(
                Draft(
                    feature,
                    f'{name} sent empty is refused',
                    'negative',
                    'medium',
                    url,
                    open_step + steps + click,
                    [{'check': 'rejected'}],
                    'An empty form is not sent; the form says what is missing.',
                    'every field empty',
                    changes_data=True,
                )
            )
        email = next((f for f in fields if is_email(f)), None)
        if email and not asks_for_a_reset(form, page):
            steps, data = fill_steps(fields, replace={str(email['sel']): 'not-an-email'})
            found.append(
                Draft(
                    feature,
                    f'{name} with a wrong email is refused',
                    'negative',
                    'high',
                    url,
                    open_step + steps + click,
                    [{'check': 'rejected'}],
                    'The form is not sent, and it says that the email is wrong.',
                    '; '.join(data),
                    changes_data=sends,
                )
            )
        for f in fields:
            low = _number(f.get('min'))
            if f.get('type') == 'number' and low is not None:
                steps, data = fill_steps(fields, replace={str(f['sel']): str(int(low) - 1)})
                found.append(
                    Draft(
                        feature,
                        f'{name} with {field_label(f)} below {int(low)} is refused',
                        'boundary',
                        'medium',
                        url,
                        open_step + steps + click,
                        [{'check': 'rejected'}],
                        f'{field_label(f)} below its lowest value ({int(low)}) is refused.',
                        '; '.join(data),
                        changes_data=sends,
                    )
                )
            for word, edge, days in (('before', _day(f.get('min')), -1), ('after', _day(f.get('max')), 1)):
                if f.get('type') == 'date' and edge and not f.get('readonly'):
                    steps, data = fill_steps(
                        fields, replace={str(f['sel']): (edge + timedelta(days=days)).isoformat()}
                    )
                    end = 'first' if days < 0 else 'last'
                    found.append(
                        Draft(
                            feature,
                            f'{name} with {field_label(f)} {word} its {end} day is refused',
                            'boundary',
                            'medium',
                            url,
                            open_step + steps + click,
                            [{'check': 'rejected'}],
                            f'{field_label(f)} {word} its {end} day ({edge}) is refused.',
                            '; '.join(data),
                            changes_data=sends,
                        )
                    )
    for f in fields:
        if f.get('type') == 'slider':
            found.append(slider_case(f, page))
        limit = f.get('maxlength')
        if (
            limit
            and f.get('tag') in ('input', 'textarea')
            and f.get('type') not in ('checkbox', 'radio', 'number', 'date')
        ):
            text = 'A' * (int(limit) + 20)
            found.append(
                Draft(
                    feature,
                    f'{field_label(f)} takes at most {limit} characters',
                    'boundary',
                    'low',
                    url,
                    open_step
                    + [{'do': 'fill', 'sel': str(f['sel']), 'value': text, 'field': field_label(f)}],
                    [
                        {
                            'check': 'max_length',
                            'sel': str(f['sel']),
                            'max': int(limit),
                            'field': field_label(f),
                        }
                    ],
                    f'{field_label(f)} keeps only {limit} characters.',
                    f'{field_label(f)} = {_short(text)}',
                )
            )
    return found


def slider_case(f: dict[str, Any], page: dict[str, Any]) -> Draft:
    label = field_label(f)
    return Draft(
        page_name(page),
        f'{label} moves with the arrow keys',
        'access',
        'low',
        str(page['url']),
        opening(page) + [{'do': 'slide', 'sel': str(f['sel']), 'field': label}],
        [],
        f'The arrow keys change the value of {label}.',
    )


def button_cases(page: dict[str, Any], seen: set[str]) -> list[Draft]:
    found: list[Draft] = []
    for button in page.get('buttons') or []:
        text = str(button.get('text') or '')
        if (
            text.lower() in seen
            or not re.search(r'[^\W\d_]', text)
            or len(text) > 40
            or re.search(r'\d', text)
        ):
            continue
        seen.add(text.lower())
        plain = re.sub(r'[-_/]+', ' ', text)
        if len(found) >= MAX_BUTTONS or _RISKY.search(plain) or _DIRECT.search(plain) or risky(page, text):
            continue
        found.append(
            Draft(
                page_name(page),
                f'The button “{text}” on {page_name(page)} works',
                'positive',
                'medium',
                str(page['url']),
                opening(page) + [{'do': 'press', 'sel': str(button['sel']), 'what': text}],
                [{'check': 'button_works'}],
                'The button does its work without a script error or an error of the server.',
                changes_data=True,
            )
        )
    return found


_ID = re.compile(r'\d+|(?=[^/]*\d)[0-9a-f-]{8,}|[A-Za-z]{1,8}[-_]?\d+')


def _route(url: str) -> tuple[list[str], tuple[Any, ...]]:
    parts = urllib.parse.urlsplit(url)
    path, _, asked = (parts.fragment if parts.fragment.startswith(('/', '!/')) else parts.path).partition('?')
    query = tuple(
        (k, ':id' if _ID.fullmatch(v) else v) for k, v in sorted(urllib.parse.parse_qsl(asked or parts.query))
    )
    return [':id' if _ID.fullmatch(s) else s for s in path.strip('/').split('/')], (
        parts.netloc,
        parts.path if parts.fragment else '',
        query,
    )


def _alike(a: dict[str, Any], b: dict[str, Any], least: float) -> bool:
    x, y = set(a.get('shape') or []), set(b.get('shape') or [])

    def asks(page: dict[str, Any]) -> list[Any]:
        return [
            [(_words(f), f.get('type')) for f in form.get('fields') or []] for form in page.get('forms') or []
        ]

    return (
        bool(x and y)
        and len(x & y) / len(x | y) >= least
        and asks(a) == asks(b)
        and bool(a.get('login')) == bool(b.get('login'))
    )


def mark_twins(pages: list[dict[str, Any]]) -> int:
    routes = [_route(str(page['url'])) for page in pages]
    count = 0
    for i, page in enumerate(pages):
        page.pop('like', None)
        segments, rest = routes[i]
        for j in range(i):
            if pages[j].get('like') or routes[j][1] != rest:
                continue
            others = routes[j][0]
            by_number = others == segments and (':id' in segments or ':id' in [v for _k, v in rest[2]])
            near = (
                sum(
                    r[0][:-1] == segments[:-1] and len(r[0]) == len(segments) and r[1] == rest for r in routes
                )
                if len(segments) > 1
                else 0
            )
            if (by_number and _alike(page, pages[j], 0.6)) or (
                near >= 4
                and others[:-1] == segments[:-1]
                and len(others) == len(segments)
                and _alike(page, pages[j], 0.9)
            ):
                page['like'] = page_name(pages[j])
                count += 1
                break
    return count


def rule_cases(
    pages: list[dict[str, Any]], login: tuple[str, str] | None = None, *, buttons: bool = False
) -> list[Draft]:
    drafts: list[Draft] = []
    seen_forms: set[tuple[str, ...]] = set()
    seen_buttons: set[str] = set()
    for index, page in enumerate(pages):
        if page.get('like'):
            drafts += page_cases(page, first=False)[:1]
            continue
        drafts += page_cases(page, first=index == 0)
        drafts += [slider_case(f, page) for f in page.get('loose') or [] if f.get('type') == 'slider']
        if buttons:
            drafts += button_cases(page, seen_buttons)
        for form in page.get('forms') or []:
            key = tuple(sorted(str(f.get('name') or f.get('sel')) for f in form.get('fields') or [])) + (
                str(form.get('action')),
            )
            if key in seen_forms:
                continue
            seen_forms.add(key)
            drafts += form_cases(form, page, login)
    return drafts
