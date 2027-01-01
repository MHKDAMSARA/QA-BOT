from __future__ import annotations

import http.client
import ipaddress
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

TOKEN_ENV = 'QA_NTFY_TOKEN'
TIMEOUT_S = 15.0
FAILED_TEXT = 'QA run failed. Look at the report on the machine.'


class NotifyError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _is_this_machine(host: str) -> bool:
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url.strip())
        parts.port
    except ValueError:
        raise NotifyError('The ntfy address in qa.toml is not a valid address.') from None
    host = parts.hostname or ''
    if parts.scheme not in ('https', 'http') or not host or parts.path in ('', '/'):
        raise NotifyError('The ntfy address must look like https://your-server/your-topic.')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise NotifyError('The ntfy address must not hold a user name, a password or a question mark.')
    if parts.scheme == 'http' and not _is_this_machine(host):
        raise NotifyError(
            'The ntfy address must start with https://. Plain http is only for a server on this machine.'
        )
    return urllib.parse.urlunsplit(parts)


def message_for(failed: bool, new_findings: int | None) -> str:
    if failed:
        return FAILED_TEXT
    return f'QA run finished: {int(new_findings or 0)} new item(s).'


def send(url: str, text: str, token: str | None = None, timeout: float = TIMEOUT_S) -> None:
    address = check_url(url)
    token = token if token is not None else (os.environ.get(TOKEN_ENV) or None)
    headers = {'Content-Type': 'text/plain; charset=utf-8'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    request = urllib.request.Request(address, data=text.encode('utf-8'), headers=headers, method='POST')
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            response.read(4096)
    except urllib.error.HTTPError as err:
        raise NotifyError(f'The ntfy server refused the message (status {int(err.code)}).') from None
    except (OSError, http.client.HTTPException):
        raise NotifyError('The ntfy server did not answer.') from None
    if status >= 300:
        raise NotifyError(f'The ntfy server refused the message (status {status}).')
