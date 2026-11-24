"""Line icons, drawn for QA Bot (no brand logos). Each one is a fixed SVG of this file."""

from __future__ import annotations

from qa.hubpages import Safe

PATHS = {
    "home": '<path d="M3.5 10.5 12 4l8.5 6.5V20a1 1 0 0 1-1 1H15v-6H9v6H4.5a1 1 0 0 1-1-1z"/>',
    "folder": '<path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H9l2 2h7.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/>',
    "bug": '<rect x="8" y="7" width="8" height="12.5" rx="4"/><path d="M12 11v8.5M9.5 4.5 10.8 7M14.5 4.5 13.2 7M4 12.5h4M16 12.5h4M5 18l3-1.6M19 18l-3-1.6M5 7.5l3 1.6M19 7.5l-3 1.6"/>',
    "report": '<path d="M6 3h8l4 4v13a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M14 3v4h4M9 17v-3M12 17v-6M15 17v-4"/>',
    "lab": '<rect x="4" y="4" width="16" height="6.5" rx="2"/><rect x="4" y="13.5" width="16" height="6.5" rx="2"/><path d="M8 7.25h.01M8 16.75h.01M12 7.25h4M12 16.75h4"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "play": '<path d="M8 5.5v13l10.5-6.5z" fill="currentColor" stroke="none"/>',
    "stop": '<rect x="6.5" y="6.5" width="11" height="11" rx="2"/>',
    "check": '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    "x": '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>',
    "alert": '<path d="M12 4 21 19.5H3z"/><path d="M12 10v4.5M12 17h.01"/>',
    "eye": '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
    "cursor": '<path d="M5.5 3.5 19 10l-6 2-2.2 6.3z"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>',
    "download": '<path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/>',
    "sparkle": '<path d="M12 3.5 13.8 8.7 19 10.5l-5.2 1.8L12 17.5l-1.8-5.2L5 10.5l5.2-1.8z"/>',
    "globe": '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.8 3.2 2.8 13.8 0 17M12 3.5c-2.8 3.2-2.8 13.8 0 17"/>',
    "phone": '<rect x="7" y="2.5" width="10" height="19" rx="2.6"/><path d="M11 18.5h2"/>',
    "tablet": '<rect x="4.5" y="2.5" width="15" height="19" rx="2.6"/><path d="M11 18.5h2"/>',
    "laptop": '<rect x="5" y="5" width="14" height="10" rx="1.6"/><path d="M2.5 19h19l-2-4h-15z"/>',
    "window": '<rect x="3" y="4" width="18" height="16" rx="2.2"/><path d="M3 9h18M6.5 6.5h.01M9.5 6.5h.01"/>',
    "terminal": '<rect x="3" y="4" width="18" height="16" rx="2.2"/><path d="m7 9 3 3-3 3M12.5 15h4.5"/>',
    "cpu": '<rect x="7" y="7" width="10" height="10" rx="1.6"/><path d="M10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "back": '<path d="M19 12H5M11 6l-6 6 6 6"/>',
    "refresh": '<path d="M19.5 11A7.5 7.5 0 1 0 17.3 16.3"/><path d="M19.5 4.5V11H13"/>',
    "grid": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9.3h18M3 14.7h18M9 4v16M15 4v16"/>',
    "list": '<path d="M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
    "shield": '<path d="M12 3.5 19.5 6.5v5.6c0 4.7-3.2 7.7-7.5 8.9-4.3-1.2-7.5-4.2-7.5-8.9V6.5z"/><path d="m9 12 2 2 4-4"/>',
    "lock": '<rect x="5" y="11" width="14" height="9.5" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "box": '<path d="M12 3 20 7.5v9L12 21l-8-4.5v-9z"/><path d="m12 12 8-4.5M12 12 4 7.5M12 12v9"/>',
    "trash": '<path d="M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13"/>',
    "edit": '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    "logout": '<path d="M15 4h3.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H15M10 16l4-4-4-4M14 12H4"/>',
    "blocked": '<circle cx="12" cy="12" r="8.5"/><path d="m6 6 12 12"/>',
    "network": '<circle cx="12" cy="5" r="2"/><circle cx="5" cy="19" r="2"/><circle cx="19" cy="19" r="2"/><path d="M12 7v5M12 12l-5.6 5.4M12 12l5.6 5.4"/>',
    "image": '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m21 16-5-5-8.5 8"/>',
    "code": '<path d="m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14"/>',
    "audit": '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2M8.5 11l1.8 1.8 3.4-3.6"/>',
}


def icon(name: str, cls: str = "") -> Safe:
    """An inline icon. ``name`` and ``cls`` come from the code of the tool, never from data."""
    return Safe(f'<svg class="ic{" " + cls if cls else ""}" viewBox="0 0 24 24" aria-hidden="true">{PATHS[name]}</svg>')


# Small pictures of the four kinds of app, for the home page (static; a check mark shows on hover).
ART = {
    "web": ('<svg viewBox="0 0 240 140" aria-hidden="true"><rect class="frame" x="30" y="16" width="180" height="110" rx="12"/>'
            '<path class="sep" d="M30 38h180"/><circle class="d" cx="44" cy="27" r="3.5"/><circle class="d" cx="56" cy="27" r="3.5"/>'
            '<circle class="d" cx="68" cy="27" r="3.5"/><rect class="bar" x="82" y="22" width="100" height="10" rx="5"/>'
            '<rect class="pic" x="44" y="50" width="72" height="48" rx="8"/><rect class="ln" x="126" y="52" width="70" height="8" rx="4"/>'
            '<rect class="ln" x="126" y="66" width="52" height="8" rx="4"/><rect class="cta" x="126" y="82" width="46" height="16" rx="8"/>'
            '<g class="badge"><circle cx="200" cy="46" r="13"/><path d="m194 46 4.5 4.5 8-8.5"/></g></svg>'),
    "tablet": ('<svg viewBox="0 0 240 140" aria-hidden="true"><rect class="frame" x="72" y="10" width="96" height="122" rx="12"/>'
               '<rect class="pic" x="82" y="22" width="76" height="40" rx="7"/><rect class="ln" x="82" y="70" width="34" height="7" rx="3.5"/>'
               '<rect class="ln" x="124" y="70" width="34" height="7" rx="3.5"/><rect class="ln" x="82" y="83" width="26" height="7" rx="3.5"/>'
               '<rect class="cta" x="82" y="100" width="76" height="14" rx="7"/>'
               '<g class="badge"><circle cx="176" cy="26" r="13"/><path d="m170 26 4.5 4.5 8-8.5"/></g></svg>'),
    "mobile": ('<svg viewBox="0 0 240 140" aria-hidden="true"><rect class="frame" x="90" y="10" width="60" height="122" rx="13"/>'
               '<rect class="bar" x="110" y="17" width="20" height="5" rx="2.5"/><rect class="tile" x="99" y="32" width="18" height="18" rx="5"/>'
               '<rect class="tile" x="123" y="32" width="18" height="18" rx="5"/><rect class="tile" x="99" y="56" width="18" height="18" rx="5"/>'
               '<rect class="tile" x="123" y="56" width="18" height="18" rx="5"/><rect class="ln" x="99" y="82" width="42" height="7" rx="3.5"/>'
               '<rect class="cta" x="99" y="96" width="42" height="14" rx="7"/></svg>'),
    "desktop": ('<svg viewBox="0 0 240 140" aria-hidden="true"><rect class="frame" x="48" y="18" width="144" height="92" rx="9"/>'
                '<path class="base" d="M30 120h180l-10-10H40z"/><rect class="pane" x="66" y="32" width="86" height="58" rx="6"/>'
                '<path class="sep" d="M66 44h86"/><rect class="ln" x="74" y="52" width="48" height="6" rx="3"/>'
                '<rect class="ln" x="74" y="64" width="34" height="6" rx="3"/><rect class="cta" x="116" y="74" width="28" height="10" rx="5"/></svg>'),
}


def art(kind: str) -> Safe:
    return Safe(ART[kind])
