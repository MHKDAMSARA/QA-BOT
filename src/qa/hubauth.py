from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from qa.textfiles import load_json

HUB_FILE = 'hub.json'
COOKIE = 'qa_hub'
SESSION_SECONDS = 12 * 60 * 60
DEVICES_FILE = 'hub-devices.json'
DEVICE_COOKIE = 'qa_device'
DEVICE_SECONDS = 90 * 24 * 60 * 60
MAX_DEVICES = 20
MAX_SESSIONS = 20
MAX_FAILED_LOGINS = 5
FAILED_WINDOW_S = 300.0
_SCRYPT = {'n': 2**14, 'r': 8, 'p': 1, 'dklen': 32}
_FILE_MODE = 0o600


class HubAuthError(Exception):
    pass


def hub_file(home: Path) -> Path:
    return home / HUB_FILE


def _hash(token: str, salt: bytes) -> bytes:
    return hashlib.scrypt(token.encode('utf-8'), salt=salt, **_SCRYPT)


def _write_private(path: Path, data: object) -> None:
    temp = path.with_name(path.name + '.tmp')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(data, handle)
    os.replace(temp, path)


def new_token(home: Path) -> str:
    token = secrets.token_urlsafe(32)
    salt = secrets.token_bytes(16)
    data = {
        'version': 1,
        'made_at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'salt': salt.hex(),
        'hash': _hash(token, salt).hex(),
    }
    path = hub_file(home)
    try:
        _write_private(path, data)
    except OSError:
        raise HubAuthError(f'The login data of the hub cannot be written: {path}') from None
    return token


class TokenCheck:
    def __init__(self, home: Path) -> None:
        self._path = hub_file(home)

    def _stored(self) -> tuple[bytes, bytes, str] | None:
        try:
            data = load_json(self._path)
            return bytes.fromhex(data['salt']), bytes.fromhex(data['hash']), str(data['hash'])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            raise HubAuthError(f'The login data of the hub cannot be read: {self._path}') from None

    def generation(self) -> str:
        stored = self._stored()
        return '' if stored is None else stored[2]

    def matches(self, token: str) -> bool:
        stored = self._stored()
        if stored is None or not token or len(token) > 200:
            return False
        salt, wanted, _generation = stored
        return hmac.compare_digest(_hash(token, salt), wanted)


@dataclass
class Session:
    csrf: str
    expires: float
    generation: str


class Sessions:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def start(self, generation: str) -> tuple[str, Session]:
        now = self._clock()
        for key, session in list(self._sessions.items()):
            if session.expires <= now:
                self._sessions.pop(key, None)
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(list(self._sessions.items()), key=lambda item: item[1].expires)[0]
            self._sessions.pop(oldest, None)
        session_id = secrets.token_urlsafe(32)
        session = Session(
            csrf=secrets.token_urlsafe(32), expires=now + SESSION_SECONDS, generation=generation
        )
        self._sessions[session_id] = session
        return session_id, session

    def find(self, session_id: str, generation: str) -> Session | None:
        session = self._sessions.get(session_id) if session_id else None
        if session is None:
            return None
        if session.expires <= self._clock() or session.generation != generation:
            self._sessions.pop(session_id, None)
            return None
        return session

    def end(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def end_all(self) -> None:
        self._sessions.clear()

    def __len__(self) -> int:
        return len(self._sessions)


class Devices:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = home / DEVICES_FILE
        self._clock = clock
        self._lock = threading.Lock()

    def _load(self) -> list[dict[str, object]]:
        try:
            data = load_json(self._path)
            devices = data.get('devices') if isinstance(data, dict) else None
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            return []
        return [d for d in devices or [] if isinstance(d, dict)]

    @staticmethod
    def _digest(secret: str) -> str:
        return hashlib.sha256(secret.encode('utf-8')).hexdigest()

    def remember(self, generation: str) -> str:
        secret = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            devices = [
                d
                for d in self._load()
                if float(d.get('expires', 0)) > now and d.get('generation') == generation
            ]
            devices.append(
                {
                    'hash': self._digest(secret),
                    'expires': now + DEVICE_SECONDS,
                    'generation': generation,
                    'made_at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'),
                }
            )
            devices = devices[-MAX_DEVICES:]
            try:
                _write_private(self._path, {'version': 1, 'devices': devices})
            except OSError:
                raise HubAuthError(f'The devices of the hub cannot be written: {self._path}') from None
        return secret

    def known(self, secret: str, generation: str) -> bool:
        if not secret or len(secret) > 200:
            return False
        digest = self._digest(secret)
        now = self._clock()
        found = False
        for device in self._load():
            same_hash = hmac.compare_digest(str(device.get('hash', '')), digest)
            found = found or (
                same_hash and float(device.get('expires', 0)) > now and device.get('generation') == generation
            )
        return found

    def forget(self, secret: str) -> None:
        digest = self._digest(secret)
        with self._lock:
            devices = [d for d in self._load() if not hmac.compare_digest(str(d.get('hash', '')), digest)]
            try:
                _write_private(self._path, {'version': 1, 'devices': devices})
            except OSError:
                pass


class LoginGuard:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._failed: deque[float] = deque()

    def closed(self) -> bool:
        now = self._clock()
        while self._failed and self._failed[0] <= now - FAILED_WINDOW_S:
            self._failed.popleft()
        return len(self._failed) >= MAX_FAILED_LOGINS

    def failed(self) -> None:
        self._failed.append(self._clock())


def same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode('utf-8'), right.encode('utf-8'))


def allowed_hosts(port: int, names: list[str]) -> set[str]:
    hosts = {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}
    for name in names:
        clean = name.strip().lower()
        if clean:
            hosts.update({clean, f'{clean}:443'})
    return hosts


def allowed_origins(port: int, names: list[str]) -> set[str]:
    origins = {f'http://127.0.0.1:{port}', f'http://localhost:{port}', f'http://[::1]:{port}'}
    origins.update(f'https://{name.strip().lower()}' for name in names if name.strip())
    return origins
