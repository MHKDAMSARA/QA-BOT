"""The login page of the hub: a 5-second intro video, then hold Space to come in.

Holding Space (or touching and holding the button) sends the form /login/hold. The hub
lets a browser in that way only on the machine of the hub itself, or on a device that
was remembered when the token was typed on it once (see qa.hubauth.Devices). Every
other browser types the login token.

The video is made by tools/intro_video/make.py and lies in qa/static. The page loads
one small script of the tool (/static/login.js) and nothing else.
"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

from qa.hubpages import TITLE, Safe, el, logo, note, style_version

STATIC = Path(__file__).parent / "static"
FILES = {"/static/intro.mp4": "video/mp4", "/static/intro.webm": "video/webm", "/static/intro.jpg": "image/jpeg"}
HOLD_MS = 900
LOGIN_CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; media-src 'self'; script-src 'self'; "
             "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
RING = 289.03  # the length of the ring (radius 46)

LOGIN_JS = r"""
(function () {
  'use strict';
  // Hold Space, or touch and hold the button, to send the form. A short press does nothing.
  const form = document.querySelector('form[data-hold]');
  if (!form) return;
  const button = form.querySelector('button');
  const fill = form.querySelector('circle.fill');
  const HOLD_MS = Number(form.dataset.hold) || 900;
  const RING = Number(fill.getAttribute('stroke-dasharray')) || 289;
  let start = 0; let frame = 0; let done = false;
  const show = (part) => { fill.style.strokeDashoffset = String(RING * (1 - part)); form.classList.toggle('holding', part > 0); };
  const tick = () => {
    const part = Math.min(1, (performance.now() - start) / HOLD_MS);
    show(part);
    if (part >= 1) { done = true; form.classList.add('done'); form.submit(); return; }
    frame = requestAnimationFrame(tick);
  };
  const begin = () => { if (start || done) return; start = performance.now(); frame = requestAnimationFrame(tick); };
  const end = () => { if (done) return; cancelAnimationFrame(frame); start = 0; show(0); };
  const typing = (target) => target && target.closest && target.closest('input, textarea, select, summary');
  document.addEventListener('keydown', (e) => { if (e.code === 'Space' && !typing(e.target)) { e.preventDefault(); begin(); } });
  document.addEventListener('keyup', (e) => { if (e.code === 'Space' && !typing(e.target)) { e.preventDefault(); end(); } });
  button.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    if (button.setPointerCapture) button.setPointerCapture(e.pointerId);
    begin();
  });
  ['pointerup', 'pointercancel'].forEach((name) => button.addEventListener(name, end));
  button.addEventListener('click', (e) => { if (!done) e.preventDefault(); });
  button.addEventListener('contextmenu', (e) => e.preventDefault());
  window.addEventListener('blur', end);
  form.classList.add('ready');
})();
"""


@functools.lru_cache(maxsize=None)
def file_bytes(path: str) -> bytes:
    return (STATIC / path.rsplit("/", 1)[-1]).read_bytes()


@functools.lru_cache(maxsize=None)
def version(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


@functools.lru_cache(maxsize=None)
def video_version() -> str:
    return hashlib.sha256(b"".join(file_bytes(path) for path in FILES)).hexdigest()[:10]


def _token_form(remember: bool) -> Safe:
    return el(
        "form",
        el("label", "Login token", for_="token"),
        el("input", type="password", name="token", id="token", autocomplete="current-password", required=True),
        el("label", el("input", type="checkbox", name="remember", value="1", checked=remember),
           el("span", "Remember this device: next time, only hold Space"), class_="check"),
        el("button", "Log in", type="submit", class_="primary"),
        el("p", 'The token is made on the machine of the tool, with "qa hub token".', class_="small"),
        method="post",
        action="/login",
        class_="token-form",
    )


def intro_page(*, may_hold: bool, why: str = "", message: str = "") -> bytes:
    """The login page. may_hold: this browser may come in by holding Space; why says why."""
    v = video_version()
    video = el(
        "video",
        el("source", src=f"/static/intro.webm?v={v}", type="video/webm"),
        el("source", src=f"/static/intro.mp4?v={v}", type="video/mp4"),
        autoplay=True, muted=True, playsinline=True, preload="auto", disablepictureinpicture=True,
        poster=f"/static/intro.jpg?v={v}", class_="intro-video",
        aria_label="QA Bot, your AI QA engineer: it reads your app, writes the tests and finds the bugs.",
    )
    if may_hold:
        ring = Safe(f'<svg viewBox="0 0 100 100" aria-hidden="true"><circle class="track" cx="50" cy="50" r="46"/>'
                    f'<circle class="fill" cx="50" cy="50" r="46" stroke-dasharray="{RING}" stroke-dashoffset="{RING}"/></svg>')
        hold = el(
            "form",
            el("button", ring, el("span", el("span", "Space", class_="k-key"), el("span", "Hold", class_="k-touch"), class_="key"),
               type="submit", class_="hold-key",
               aria_label="Hold to open QA Bot"),
            el("p", el("span", "Hold ", el("kbd", "Space"), " to open QA Bot", class_="keys"),
               el("span", "Touch and hold to open QA Bot", class_="touch"), class_="hold-text"),
            el("p", why, class_="small"),
            method="post",
            action="/login/hold",
            class_="hold",
            data_hold=str(HOLD_MS),
        )
        other = el("details", el("summary", "Log in with the token"), _token_form(remember=True), class_="other")
        body = [video, note(message, "warn"), hold, other]
    else:
        body = [video, note(message, "warn"), el("p", why, class_="intro-why"), _token_form(remember=True)]
    head = el(
        "head",
        el("meta", charset="utf-8"),
        el("meta", name="viewport", content="width=device-width, initial-scale=1"),
        el("title", f"Log in · {TITLE}"),
        el("link", rel="stylesheet", href=f"/static/hub.css?v={style_version()}"),
        el("link", rel="manifest", href="/static/manifest.webmanifest"),
        el("link", rel="icon", href="/static/icon.svg"),
        el("script", src=f"/static/login.js?v={version(LOGIN_JS)}", defer=True),
    )
    # The video shows the name and the mark; without it (the token page), a small brand.
    brand = Safe("") if may_hold else el("div", logo(), el("span", TITLE), class_="intro-brand")
    main = el("main", brand, *body, class_="intro-main")
    return ("<!doctype html>" + el("html", head, el("body", main, class_="intro"), lang="en")).encode("utf-8")
