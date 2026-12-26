"""Line icons, drawn for QA Bot. One stroke width, no colour of their own: they take the colour of the text next to them."""

from __future__ import annotations

from qa.hubpages import Safe

PATHS = {
    "projects": '<rect x="4" y="4" width="6.5" height="6.5" rx="1.6"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.6"/>'
                '<rect x="4" y="13.5" width="6.5" height="6.5" rx="1.6"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.6"/>',
    "bug": '<rect x="8" y="8" width="8" height="12" rx="4"/><path d="M12 12v8M9.5 8a2.5 2.5 0 0 1 5 0M4 13.5h4M16 13.5h4M5 19.5l3.2-1.9M19 19.5l-3.2-1.9M5 7.5l3.4 2.4M19 7.5l-3.4 2.4"/>',
    "web": '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c3.2 3.4 3.2 13.6 0 17M12 3.5c-3.2 3.4-3.2 13.6 0 17"/>',
    "android": '<rect x="7" y="3" width="10" height="18" rx="2.4"/><path d="M11 18h2"/>',
    "windows": '<rect x="3.5" y="4.5" width="17" height="15" rx="2.2"/><path d="M3.5 9h17"/>',
    "linux": '<rect x="3.5" y="4.5" width="17" height="15" rx="2.2"/><path d="m7.5 9.5 2.8 2.5-2.8 2.5M12.5 15h4"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.3-4.3"/>',
    "code": '<path d="m8 7.5-4.5 4.5L8 16.5M16 7.5l4.5 4.5-4.5 4.5M13.6 5l-3.2 14"/>',
    "lab": '<path d="M9.5 3.5h5M10.5 3.5v6L5 18.2a1.6 1.6 0 0 0 1.4 2.3h11.2a1.6 1.6 0 0 0 1.4-2.3L13.5 9.5v-6M7.8 14.5h8.4"/>',
    "mail": '<rect x="3.5" y="5.5" width="17" height="13" rx="2.2"/><path d="m4.5 7.5 7.5 5.5 7.5-5.5"/>',
    "leave": '<path d="M14 4h4a1.5 1.5 0 0 1 1.5 1.5v13A1.5 1.5 0 0 1 18 20h-4M10 16l4-4-4-4M14 12H4"/>',
    "plus": '<path d="M12 5.5v13M5.5 12h13"/>',
    "play": '<path d="M8 5.8v12.4a.6.6 0 0 0 .9.5l10-6.2a.6.6 0 0 0 0-1l-10-6.2a.6.6 0 0 0-.9.5z" fill="currentColor"/>',
    "again": '<path d="M19.5 12a7.5 7.5 0 1 1-2.2-5.3L19.5 9M19.5 4.5V9H15"/>',
    "stop": '<rect x="6.5" y="6.5" width="11" height="11" rx="2"/>',
    "download": '<path d="M12 4v11M7.5 10.8 12 15.3l4.5-4.5M5 19.5h14"/>',
    "report": '<path d="M14 3.5H7A1.5 1.5 0 0 0 5.5 5v14A1.5 1.5 0 0 0 7 20.5h10a1.5 1.5 0 0 0 1.5-1.5V8zM14 3.5V8h4.5M9 12.5h6M9 16h4"/>',
    "passed": '<circle cx="12" cy="12" r="8.5"/><path d="m8.3 12.3 2.5 2.5 4.9-5.3"/>',
    "failed": '<circle cx="12" cy="12" r="8.5"/><path d="m9.2 9.2 5.6 5.6M14.8 9.2l-5.6 5.6"/>',
}


def icon(name: str) -> Safe:
    """An icon next to words; a screen reader skips it. ``name`` comes from the code, never from data."""
    return Safe(f'<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">{PATHS[name]}</svg>')
