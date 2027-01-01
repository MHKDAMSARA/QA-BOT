from __future__ import annotations

import io
import os
import socket
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

from qa import hubauth
from qa.hub import Hub, Request, make_server
from qa.paths import QaPaths
from qa.publiccheck import PublicError, check_address
from qa.studio import xlsx
from qa.studio.browse import _not_global
from qa.studio.db import Studio

TAILNET = 'my-pc.my-net.ts.net'


@pytest.fixture
def hub(tmp_path: Path) -> Hub:
    paths = QaPaths(home=(tmp_path / 'home').resolve()).ensure()
    hubauth.new_token(paths.home)
    return Hub(paths, 8765, [TAILNET])


def hold(hub: Hub, host: str, origin: str, **extra: str) -> int:
    headers = {'host': host, 'origin': origin, **{k.replace('_', '-'): v for k, v in extra.items()}}
    return hub.respond(Request('POST', '/login/hold', {}, headers, {}, '127.0.0.1')).status


@pytest.mark.parametrize('host', ['127.0.0.1:8765', 'localhost:8765'])
def test_own_machine_may_hold_space(hub: Hub, host: str) -> None:
    assert hold(hub, host, f'http://{host}') == 303


def test_tailscale_visitor_needs_the_token(hub: Hub) -> None:
    assert hold(hub, TAILNET, f'https://{TAILNET}') == 403


@pytest.mark.parametrize(
    'header', ['x_forwarded_for', 'x_forwarded_host', 'forwarded', 'x_real_ip', 'tailscale_user_login']
)
def test_forwarded_request_is_not_this_machine(hub: Hub, header: str) -> None:
    assert hold(hub, '127.0.0.1:8765', 'http://127.0.0.1:8765', **{header: '100.64.0.9'}) == 403


@pytest.mark.parametrize(
    'address', ['64:ff9b::7f00:1', '64:ff9b::c0a8:101', '::127.0.0.1', '::ffff:10.0.0.1', '2002:7f00:1::1']
)
def test_private_ipv4_inside_ipv6_is_refused(address: str) -> None:
    def resolver(_host: str, port: int, **_kwargs: object) -> list[object]:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', (address, port, 0, 0))]

    with pytest.raises(PublicError):
        check_address('https://shop.example', resolve=resolver)
    assert _not_global(address)


def test_slow_clients_are_dropped(hub: Hub) -> None:
    hub.port = 0
    server = make_server(hub)
    try:
        assert server.RequestHandlerClass.timeout == 60
    finally:
        server.server_close()


def test_finding_an_expired_session_twice_is_harmless() -> None:
    now = [0.0]
    sessions = hubauth.Sessions(lambda: now[0])
    made, _session = sessions.start('g1')
    now[0] = 10.0**9
    assert sessions.find(made, 'g1') is None
    assert sessions.find(made, 'g1') is None


@pytest.mark.skipif(os.name == 'nt', reason='Windows has no mode bits')
def test_database_is_readable_by_its_owner_only(tmp_path: Path) -> None:
    Studio(tmp_path / 'studio.sqlite')
    assert (tmp_path / 'studio.sqlite').stat().st_mode & 0o077 == 0


def test_long_cell_stays_valid_xml() -> None:
    sheet = xlsx.Sheet('Run', ['Text'], [10])
    sheet.rows.append(['a' * 31_998 + '&&&&'])
    with zipfile.ZipFile(io.BytesIO(xlsx.workbook([sheet]))) as book:
        for name in book.namelist():
            if name.endswith('.xml'):
                ElementTree.fromstring(book.read(name))
