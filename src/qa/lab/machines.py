from __future__ import annotations

import functools
import hashlib
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qa.lab.docker import Docker, LabError

IMAGES = Path(__file__).parent / 'images'
LABEL = 'qa.lab=1'


@functools.lru_cache(maxsize=None)
def _content(folder: str) -> str:
    digest = hashlib.sha256()
    for path in sorted((IMAGES / folder).rglob('*')):
        if path.is_file():
            digest.update(path.relative_to(IMAGES).as_posix().encode('utf-8') + b'\0')
            digest.update(path.read_bytes().replace(b'\r\n', b'\n') + b'\0')
    return digest.hexdigest()


@dataclass(frozen=True)
class Template:
    name: str
    title: str
    repo: str
    folder: str
    target: str
    width: int = 1280
    height: int = 800
    cpus: str = '2'
    memory: str = '2g'
    pids: int = 512
    first_window_s: int = 40

    @property
    def image(self) -> str:
        seed = f'{_content(self.folder)}:{self.target}'
        return f'{self.repo}:{hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]}'


TEMPLATES = {
    'linux': Template('linux', 'Linux desktop', 'qa-lab/linux', 'desktop', 'linux'),
    'windows': Template(
        'windows', 'Windows programs (Wine)', 'qa-lab/windows', 'desktop', 'windows', first_window_s=90
    ),
}

APP_FILES = {
    'windows': ('.exe', '.msi'),
    'linux': ('.appimage', '.deb', '.py', '.run', '.bin', '.sh'),
}


def template_for(file_name: str) -> Template | None:
    lower = file_name.lower()
    for name, endings in APP_FILES.items():
        if lower.endswith(endings):
            return TEMPLATES[name]
    return None


def run_args(template: Template, name: str) -> list[str]:
    return [
        'run',
        '--detach',
        '--rm',
        '--init',
        '--name',
        name,
        '--label',
        LABEL,
        '--hostname',
        'test-machine',
        '--network',
        'none',
        '--cpus',
        template.cpus,
        '--memory',
        template.memory,
        '--memory-swap',
        template.memory,
        '--pids-limit',
        str(template.pids),
        '--cap-drop',
        'ALL',
        '--cap-add',
        'CHOWN',
        '--cap-add',
        'DAC_OVERRIDE',
        '--cap-add',
        'FOWNER',
        '--security-opt',
        'no-new-privileges',
        '--shm-size',
        '256m',
        '--env',
        f'QA_SCREEN={template.width}x{template.height}',
        template.image,
    ]


def machine_name(template: Template) -> str:
    return f'qa-lab-{template.name}-{uuid.uuid4().hex[:10]}'


class Lab:
    BUILD_TRIES = 3
    BUILD_PAUSE_S = 20.0

    def __init__(
        self,
        docker: Docker | None = None,
        *,
        cache_s: float = 20.0,
        wait_s: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.docker = docker or Docker()
        self._sleep = sleep
        self._cache_s = cache_s
        self._wait_s = wait_s
        self._clock = clock
        self._checked: tuple[float, dict[str, Any]] | None = None
        self._lock = threading.Lock()
        self._asking: threading.Thread | None = None
        self._build_lock = threading.Lock()

    def check(self, fresh: bool = False) -> dict[str, Any]:
        if fresh:
            return self._ask()
        with self._lock:
            if self._checked is not None and self._clock() - self._checked[0] < self._cache_s:
                return self._checked[1]
            if self._asking is None or not self._asking.is_alive():
                self._asking = threading.Thread(target=self._ask, name='lab-check', daemon=True)
                self._asking.start()
            asking = self._asking
        asking.join(self._wait_s)
        with self._lock:
            if self._checked is not None and not asking.is_alive():
                return self._checked[1]
            if self._checked is not None:
                return self._checked[1]
        return {
            'cli': self.docker.cli(),
            'server': {},
            'why': 'QA Bot is still asking Docker (it answers slowly while it starts).',
            'images': {name: False for name in TEMPLATES},
            'binder': None,
        }

    def _ask(self) -> dict[str, Any]:
        server, why = self.docker.server()
        images = {name: False for name in TEMPLATES}
        binder: bool | None = None
        try:
            images = {name: bool(server) and self.docker.has_image(t.image) for name, t in TEMPLATES.items()}
            if server and images['linux']:
                out = self.docker.run(
                    'run',
                    '--rm',
                    '--network',
                    'none',
                    '--entrypoint',
                    'grep',
                    TEMPLATES['linux'].image,
                    '-cw',
                    'binder',
                    '/proc/filesystems',
                    timeout=60,
                    check=False,
                )
                binder = out.decode('utf-8', 'replace').strip() not in ('', '0')
        except LabError:
            pass
        result = {'cli': self.docker.cli(), 'server': server, 'why': why, 'images': images, 'binder': binder}
        with self._lock:
            self._checked = (self._clock(), result)
        return result

    def ready(self) -> bool:
        return bool(self.check()['server'])

    def ensure(self, template: Template, say: Callable[[str], None] = lambda _text: None) -> None:
        with self._build_lock:
            if not self.docker.has_image(template.image):
                say(
                    f'Building the {template.title} test machine. This happens once and can take a few minutes.'
                )
                started = time.monotonic()
                for attempt in range(1, self.BUILD_TRIES + 1):
                    try:
                        self.docker.build(template.image, IMAGES / template.folder, target=template.target)
                        break
                    except LabError as err:
                        if attempt == self.BUILD_TRIES:
                            raise
                        say(f'The build stopped ({err}). Trying again ({attempt + 1} of {self.BUILD_TRIES}).')
                        self._sleep(self.BUILD_PAUSE_S)
                say(f'The {template.title} test machine is built ({time.monotonic() - started:.0f} s).')
                self._drop_old(template)
            with self._lock:
                self._checked = None

    def _drop_old(self, template: Template) -> None:
        try:
            out = self.docker.run('images', template.repo, '--format', '{{.Tag}}', timeout=30, check=False)
            for tag in out.decode('utf-8', 'replace').split():
                if tag != '<none>' and f'{template.repo}:{tag}' != template.image:
                    self.docker.run('rmi', f'{template.repo}:{tag}', timeout=120, check=False)
        except LabError:
            pass

    def clean(self) -> int:
        try:
            return self.docker.remove_all(LABEL)
        except LabError:
            return 0
