"""The portal lockup is the bluesignal.xyz header, served with no remote assets."""

from utils.brand import (
    BRAND_BLUE,
    BRAND_LOCKUP_CSS,
    BRAND_MARK_SVG,
    BRAND_NAME,
    BRAND_SANS,
    CAPTIVE_FONT_PATH,
    OUTFIT_WOFF2_PATH,
    brand_lockup_html,
    read_outfit_woff2,
)


def test_wordmark_is_mixed_case_blue_signal_xyz():
    assert BRAND_NAME == "BlueSignal XYZ"
    html = brand_lockup_html()
    assert BRAND_NAME in html
    assert "BLUESIGNAL" not in html
    assert "text-transform:uppercase" not in html


def test_mark_matches_the_site_header_paths():
    assert BRAND_BLUE == "#2d8cf0"
    assert 'viewBox="0 0 28 28"' in BRAND_MARK_SVG
    assert 'd="M4 8 C8 5, 16 5, 24 8"' in BRAND_MARK_SVG
    assert 'd="M4 14 C8 11, 16 11, 24 14"' in BRAND_MARK_SVG
    assert 'd="M4 20 C8 17, 16 17, 24 20"' in BRAND_MARK_SVG
    assert f'stroke="{BRAND_BLUE}"' in BRAND_MARK_SVG
    assert brand_lockup_html().count("<svg") == 1


def test_outfit_is_a_local_woff2_not_a_cdn():
    raw = read_outfit_woff2()
    assert OUTFIT_WOFF2_PATH.is_file()
    assert raw[:4] == b"wOF2"
    assert 20_000 <= len(raw) <= 50_000
    assert CAPTIVE_FONT_PATH == "/fonts/outfit.woff2"
    assert "'Outfit'" in BRAND_SANS
    assert "url(/fonts/outfit.woff2)" in BRAND_LOCKUP_CSS
    assert "font-display:swap" in BRAND_LOCKUP_CSS
    assert "fonts.googleapis" not in BRAND_LOCKUP_CSS
    ofl = (OUTFIT_WOFF2_PATH.parent / "OFL.txt").read_text()
    assert "Outfit" in ofl
    assert "SIL OPEN FONT LICENSE" in ofl
