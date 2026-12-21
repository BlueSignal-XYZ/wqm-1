"""BlueSignal XYZ lockup for the captive portal and Service Window.

The mark and wordmark match the bluesignal.xyz header (wave SVG + mixed-case
``BlueSignal XYZ``). They stay inline: the setup network is offline, so
nothing here fetches a font, CDN, or the public site.
"""

from __future__ import annotations

BRAND_NAME = "BlueSignal XYZ"
BRAND_BLUE = "#2d8cf0"

# Exact paths from the bluesignal.xyz first-paint header (measured 2026-12-21).
BRAND_MARK_SVG = (
    '<svg width="28" height="28" viewBox="0 0 28 28" fill="none" aria-hidden="true">'
    f'<path d="M4 8 C8 5, 16 5, 24 8" stroke="{BRAND_BLUE}" '
    'stroke-width="2.2" stroke-linecap="round"/>'
    f'<path d="M4 14 C8 11, 16 11, 24 14" stroke="{BRAND_BLUE}" '
    'stroke-width="2.2" stroke-linecap="round"/>'
    f'<path d="M4 20 C8 17, 16 17, 24 20" stroke="{BRAND_BLUE}" '
    'stroke-width="2.2" stroke-linecap="round"/>'
    "</svg>"
)

# Lockup metrics from #fp .fp-brand on bluesignal.xyz: 17px / 700, 10px gap,
# 28×28 mark; 15px on a 390-wide phone. Ink (not white) because these pages
# are a light sheet, not the dark marketing hero.
BRAND_LOCKUP_CSS = """
.site-brand{display:flex;align-items:center;gap:10px;font-size:17px;font-weight:700;
letter-spacing:-.01em;color:#0b1220;white-space:nowrap;text-transform:none;
margin:0 0 1.4rem}
.site-brand svg{display:block;flex:none}
@media (max-width:480px){.site-brand{font-size:15px}}
""".strip()


def brand_lockup_html() -> str:
    """Wave mark + mixed-case wordmark. Never all-caps, never a remote asset."""
    return f'<div class="site-brand">{BRAND_MARK_SVG}<span>{BRAND_NAME}</span></div>'
