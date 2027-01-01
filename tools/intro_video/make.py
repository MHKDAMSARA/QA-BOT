from __future__ import annotations

import base64
import functools
import http.server
import shutil
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from qa.lab.docker import find_docker
from qa.studio.browse import Browse

HERE = Path(__file__).resolve().parent
OUT = ROOT / 'src' / 'qa' / 'static'
WIDTH, HEIGHT, FPS, SECONDS = 1280, 720, 30, 5
FFMPEG_IMAGE = 'qa-tools/ffmpeg:1'
FFMPEG_DOCKERFILE = b"""FROM debian:bookworm-slim
RUN apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install --yes --no-install-recommends ffmpeg \\
 && rm -rf /var/lib/apt/lists/*
"""


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


def pictures(folder: Path) -> None:
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=str(HERE)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_address[1]}/intro.html'
    try:
        with Browse(url) as browse:
            browse.cdp.call(
                'Emulation.setDeviceMetricsOverride',
                {'width': WIDTH, 'height': HEIGHT, 'deviceScaleFactor': 1, 'mobile': False},
            )
            browse.goto(url)
            browse.evaluate('document.fonts.ready.then(() => true)')
            browse.evaluate('document.getAnimations().forEach(a => a.pause()); true')
            for n in range(FPS * SECONDS):
                ms = n * 1000 / FPS
                browse.evaluate(f'document.getAnimations().forEach(a => {{ a.currentTime = {ms}; }}); true')
                shot = browse.cdp.call(
                    'Page.captureScreenshot',
                    {'format': 'png', 'clip': {'x': 0, 'y': 0, 'width': WIDTH, 'height': HEIGHT, 'scale': 1}},
                )
                (folder / f'f{n:03d}.png').write_bytes(base64.b64decode(shot['data']))
    finally:
        server.shutdown()


def encode(folder: Path) -> None:
    docker = find_docker()
    if not docker:
        sys.exit('Docker is needed for ffmpeg.')
    subprocess.run([docker, 'build', '--tag', FFMPEG_IMAGE, '-'], input=FFMPEG_DOCKERFILE, check=True)
    common = [
        '-y',
        '-loglevel',
        'error',
        '-framerate',
        str(FPS),
        '-i',
        '/work/f%03d.png',
        '-an',
        '-pix_fmt',
        'yuv420p',
    ]
    jobs = [
        common
        + ['-c:v', 'libx264', '-preset', 'slow', '-crf', '24', '-movflags', '+faststart', '/work/intro.mp4'],
        common + ['-c:v', 'libvpx-vp9', '-b:v', '0', '-crf', '36', '-row-mt', '1', '/work/intro.webm'],
        [
            '-y',
            '-loglevel',
            'error',
            '-i',
            f'/work/f{FPS * SECONDS - 1:03d}.png',
            '-q:v',
            '3',
            '/work/intro.jpg',
        ],
    ]
    for job in jobs:
        subprocess.run(
            [
                docker,
                'run',
                '--rm',
                '--network',
                'none',
                '-v',
                f'{folder}:/work',
                '--entrypoint',
                'ffmpeg',
                FFMPEG_IMAGE,
                *job,
            ],
            check=True,
        )


def main() -> None:
    folder = HERE / 'build'
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    pictures(folder)
    encode(folder)
    OUT.mkdir(parents=True, exist_ok=True)
    for name in ('intro.mp4', 'intro.webm', 'intro.jpg'):
        shutil.copyfile(folder / name, OUT / name)
        print(f'{name}: {(OUT / name).stat().st_size // 1024} KB')
    shutil.rmtree(folder, ignore_errors=True)


if __name__ == '__main__':
    main()
