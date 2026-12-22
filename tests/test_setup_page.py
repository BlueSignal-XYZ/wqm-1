"""The Wi-Fi page on port 80 (install plan §4).

The listener serves the page and its API itself. These tests run it on
127.0.0.1 with the Service Window and the firmware not running, against the
virtual radio (``utils.netsim``) or a cached scan. They pin:

* I7: the page and a join work with nothing else running;
* I1: nothing but the page, the local Outfit font, and its API answers on port 80;
* I5: the page never reloads itself or replaces its form;
* I2: the typed password reaches no response, log, or file;
* the same keys in ``setup_copy.en`` and ``setup_copy.es``.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import string
import threading
import time
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import pytest

from utils import captive_portal, join, netsim, setup_copy
from utils.wifi_setup import annotate_network

PASSWORD = "riverstone42"  # nosec B105 — the virtual network's demo password


@pytest.fixture
def unit(tmp_path, monkeypatch):
    """A virtual unit on its setup network. No firmware, no Service Window."""
    monkeypatch.setenv("WQM1_VIRTUAL_NET", str(tmp_path / "netsim.json"))
    monkeypatch.setenv("BLUESIGNAL_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WQM1_PORTAL_MODE_FILE", str(tmp_path / "mode"))
    state = netsim._default_state()
    state.update(ap=True, ap_ssid="WQM1-0001")
    netsim._write(state)
    return tmp_path


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def portal(unit):
    server = captive_portal.make_server("127.0.0.1", 0)
    thread = _serve(server)
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _call(server, method, path, body=None, headers=None, raw=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    sent = {"Host": "192.168.4.1", "Connection": "close"}
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    conn.request(method, path, body=data, headers=sent)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp, payload


def _json(server, method, path, body=None, headers=None):
    resp, payload = _call(server, method, path, body=body, headers=headers)
    return resp.status, json.loads(payload)


def _wait_done(timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not join._lock_held():
            return join.read_state()
        time.sleep(0.02)
    raise AssertionError("join did not finish")


# --- I7: works with nothing else running -------------------------------------


class TestWorksAlone:
    def test_the_page_and_a_join_need_no_service_window_and_no_firmware(self, portal):
        resp, page = _call(portal, "GET", "/setup/")
        assert resp.status == 200
        assert b'id="status"' in page

        status, nets = _json(portal, "GET", "/api/networks")
        assert status == 200
        assert netsim.DEMO_HOME_SSID in [n["ssid"] for n in nets["networks"]]

        status, answer = _json(
            portal, "POST", "/api/join", {"ssid": netsim.DEMO_HOME_SSID, "password": PASSWORD}
        )
        assert status == 202
        assert answer == {"state": "joining", "ssid": netsim.DEMO_HOME_SSID}
        assert _wait_done()["state"] == "joined"
        assert netsim.read_state()["station"] == netsim.DEMO_HOME_SSID

        status, state = _json(portal, "GET", "/api/state")
        assert status == 200
        assert state["state"] == "joined"
        assert state["ssid"] == netsim.DEMO_HOME_SSID

    def test_a_wrong_password_comes_back_as_its_reason(self, portal):
        status, _answer = _json(
            portal, "POST", "/api/join", {"ssid": netsim.DEMO_HOME_SSID, "password": "wrongpass1"}
        )
        assert status == 202
        _wait_done()
        status, state = _json(portal, "GET", "/api/state")
        assert state["state"] == "failed"
        assert state["reason"] == "wrong_password"
        assert netsim.ap_active(), "the setup network is back (I6)"

    def test_the_join_goes_through_the_join_service(self, portal):
        seen = []
        portal.join_request = lambda ssid, password, hidden: (
            seen.append((ssid, password, hidden)) or {"state": "joining", "ssid": ssid}
        )
        status, _ = _json(
            portal, "POST", "/api/join", {"ssid": netsim.DEMO_HOME_SSID, "password": PASSWORD}
        )
        assert status == 202
        assert seen == [(netsim.DEMO_HOME_SSID, PASSWORD, False)]


# --- I1: nothing else answers --------------------------------------------------


class TestNothingElseAnswers:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/settings"),
            ("GET", "/relays"),
            ("POST", "/relays/1"),
            ("GET", "/setup/network"),
            ("POST", "/setup/network"),
            ("GET", "/setup/identity"),
            ("GET", "/calibration"),
            ("POST", "/provision"),
            ("GET", "/api/unknown"),
            ("GET", "/api/join"),
            ("POST", "/api/state"),
            ("PUT", "/api/join"),
            ("DELETE", "/api/state"),
            ("POST", "/setup/"),
        ],
    )
    def test_service_window_paths_are_404(self, portal, method, path):
        resp, page = _call(portal, method, path)
        assert resp.status == 404
        assert b'href="/setup/"' in page
        assert b"BlueSignal XYZ" in page
        assert b"fonts.googleapis" not in page
        assert resp.getheader("Location") is None

    def test_classify_names_only_the_page_and_api_routes(self):
        assert captive_portal.classify_request("/", "192.168.4.1") == "page"
        assert captive_portal.classify_request("/setup/", "192.168.4.1") == "page"
        assert captive_portal.classify_request("/api/networks", "192.168.4.1") == "api:networks"
        assert captive_portal.classify_request("/api/state", "192.168.4.1") == "api:state"
        assert captive_portal.classify_request("/api/identity", "192.168.4.1") == "api:identity"
        assert captive_portal.classify_request("/api/join", "192.168.4.1", "POST") == "api:join"
        assert captive_portal.classify_request("/api/rescan", "192.168.4.1", "POST") == "api:rescan"
        named = captive_portal.classify_request("/api/bench-id", "192.168.4.1", "POST")
        assert named == "api:bench_id"
        assert (
            captive_portal.classify_request("/api/bench-id-reset", "192.168.4.1", "POST")
            == "api:bench_id_reset"
        )
        font_path = "/fonts/outfit.woff2"
        assert captive_portal.classify_request(font_path, "192.168.4.1") == "font"
        assert captive_portal.classify_request(font_path, "192.168.4.1", "HEAD") == "font"
        assert captive_portal.classify_request("/settings", "192.168.4.1") == "not_found"
        assert captive_portal.classify_request("/api/join", "example.com", "POST") == "redirect"
        assert captive_portal.classify_request("/api/bench-id", "192.168.4.1") == "not_found"

    def test_another_sites_post_is_refused(self, portal):
        for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://evil.example"}):
            status, answer = _json(
                portal,
                "POST",
                "/api/join",
                {"ssid": netsim.DEMO_HOME_SSID, "password": PASSWORD},
                headers=headers,
            )
            assert status == 403, headers
            assert answer == {"error": "try_again"}
        assert not join._lock_held()
        assert join.read_state()["state"] == "idle"

    def test_the_page_itself_may_post(self, portal):
        portal.join_request = lambda ssid, password, hidden: {"state": "joining", "ssid": ssid}
        status, _ = _json(
            portal,
            "POST",
            "/api/join",
            {"ssid": netsim.DEMO_HOME_SSID, "password": PASSWORD},
            headers={"Sec-Fetch-Site": "same-origin", "Origin": "http://192.168.4.1"},
        )
        assert status == 202


# --- I5: no reload, no form replacement ----------------------------------------


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts: list[str] = []
        self.meta: list[dict[str, str]] = []
        self.srcs: list[str] = []
        self.links: list[str] = []
        self.forms = 0
        self.ids: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "script":
            self._in_script = True
            self.scripts.append("")
        if tag == "meta":
            self.meta.append(a)
        if tag == "form":
            self.forms += 1
        if tag == "link":
            self.links.append(a.get("href", ""))
        for key in ("src", "href", "action"):
            if key in a:
                self.srcs.append(a[key])
        if "id" in a:
            self.ids.append(a["id"])

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            self.scripts[-1] += data


def _parse(lang: str) -> _Page:
    parser = _Page()
    parser.feed(captive_portal.render_page(lang).decode("utf-8"))
    return parser


@pytest.mark.parametrize("lang", ["en", "es"])
class TestNoReload:
    def test_the_rendered_page_never_reloads_or_navigates(self, lang):
        page = _parse(lang)
        code = "\n".join(page.scripts)
        for banned in ("location.reload", "location.href =", "location.href=", "location.replace("):
            assert banned not in code, banned
        assert re.search(r"\blocation\s*\.\s*(assign|reload|replace)\b", code) is None
        assert re.search(r"\blocation\s*=", code) is None
        for meta in page.meta:
            assert meta.get("http-equiv", "").lower() != "refresh"
        html_text = captive_portal.render_page(lang).decode("utf-8").lower()
        assert 'http-equiv="refresh"' not in html_text

    def test_status_changes_edit_text_and_never_rebuild_the_form(self, lang):
        page = _parse(lang)
        code = "\n".join(page.scripts)
        assert page.forms == 1
        assert "innerHTML" not in code
        assert "outerHTML" not in code
        assert "document.write" not in code
        assert ".submit()" not in code
        assert "status.textContent" in code
        assert "setInterval(poll,3000)" in code

    def test_nothing_on_the_page_is_fetched_from_elsewhere(self, lang):
        page = _parse(lang)
        assert page.links == []
        for target in page.srcs:
            if target.startswith("https://cloud.bluesignal.xyz/"):
                continue
            assert not target.startswith(("http:", "https:", "//")), target
        code = "\n".join(page.scripts)
        assert re.search(r"fetch\(\s*\"https?:", code) is None

    def test_the_page_shows_the_unit_id_and_a_cloud_link(self, lang):
        from utils.identity import cloud_claim_url, get_device_id

        device_id = get_device_id()
        body = captive_portal.render_page(lang, device_id=device_id).decode("utf-8")
        assert 'id="unit-id"' in body
        assert device_id in body
        assert 'id="copy-id"' not in body
        assert 'data-copy="' + device_id + '"' not in body
        assert cloud_claim_url(device_id) in body
        assert 'id="cloud-link"' in body
        assert 'id="copy-cloud"' in body
        assert 'data-copy="' + cloud_claim_url(device_id) + '"' in body
        assert body.count('id="copy-cloud"') == 1
        assert body.count("data-copy=") == 1
        assert "copy_cloud_failed" in body
        assert "/cloud/commissioning/new?register=" in body
        assert f'href="{cloud_claim_url(device_id)}"' in body
        assert body.count(cloud_claim_url(device_id)) >= 2
        assert b"192.168.4.1" not in body.encode()
        # The Cloud link is a user tap after the phone has internet, not a
        # fetch the page makes while it is on the setup network.
        scripts = "\n".join(_parse(lang).scripts)
        assert "fetch(" in scripts
        assert 'fetch("https://' not in scripts
        assert "navigator.clipboard" in scripts
        assert 'execCommand("copy")' in scripts
        assert "copy_cloud_failed" in scripts

    def test_copy_failure_labels_wrap_inside_the_card(self, lang):
        """Spanish copy_cloud_failed is longer than Copy Cloud link and
        must not grow the button past a phone-width unit card."""
        css = captive_portal.render_page(lang).decode("utf-8").split("<style>", 1)[1]
        css = css.split("</style>", 1)[0]
        block = css.split("#copy-cloud", 1)[1].split("}", 1)[0]
        compact = block.replace(" ", "")
        assert "max-width:100%" in compact
        assert "white-space:normal" in compact
        assert "overflow-wrap:anywhere" in compact
        assert "align-self:flex-start" not in compact

    def test_pre_connect_is_wifi_only_and_handoff_holds_the_id(self, lang):
        """Clipboard trap, live bench 2026-12-21: a copy button before Connect
        wiped the Wi-Fi password already on the clipboard. One copy after
        Connect: the Cloud URL already carries the Unit ID."""
        body = captive_portal.render_page(lang).decode("utf-8")
        handover = body.split('id="handover"', 1)[1]
        form = body.split('id="form"', 1)[1].split('id="handover"', 1)[0]
        intro = body.split('id="intro"', 1)[1].split('id="handover"', 1)[0]
        assert 'id="unit-card"' in handover
        assert 'id="copy-id"' not in handover
        assert 'id="copy-cloud"' in handover
        assert 'id="unit-card"' not in form
        assert 'id="copy-id"' not in form
        assert 'id="copy-cloud"' not in form
        assert 'id="copy-id"' not in intro
        assert 'id="copy-cloud"' not in intro
        assert "Copy this ID before" not in body
        assert "Copie este ID antes" not in body
        assert "qr-wrap" not in body.lower()
        assert "qr code" not in body.lower()
        assert "<svg" in body  # brand mark only
        assert body.count("<svg") == 1
        assert 'id="handover" hidden' in body
        assert "<ol>" not in body
        cloud_css = [
            line for line in body.split("</style>", 1)[0].splitlines() if "#cloud-link" in line
        ]
        assert cloud_css
        assert "background:#0b5cad" not in "".join(cloud_css)

    def test_brand_lockup_matches_bluesignal_xyz(self, lang):
        from utils.brand import BRAND_MARK_SVG, BRAND_NAME

        body = captive_portal.render_page(lang).decode("utf-8")
        assert BRAND_NAME in body
        assert BRAND_MARK_SVG in body
        assert 'd="M4 8 C8 5, 16 5, 24 8"' in body
        assert 'stroke="#2d8cf0"' in body
        assert "BLUESIGNAL" not in body
        assert "fonts.googleapis" not in body
        assert "fonts.gstatic" not in body
        css = body.split("</style>", 1)[0]
        assert "@font-face" in css
        assert "font-family:Outfit" in css
        assert "url(/fonts/outfit.woff2)" in css
        assert "font-display:swap" in css
        assert "'Outfit'" in css
        brand_rule = css.split(".site-brand{", 1)[1].split("}", 1)[0]
        assert "text-transform:none" in brand_rule
        assert "uppercase" not in brand_rule
        assert "letter-spacing:.12em" not in brand_rule

    def test_signal_bars_are_css_not_font_glyphs(self, lang):
        """Outfit has no block glyphs, so ▮▯ rendered as tofu on the iPhone sheet."""
        body = captive_portal.render_page(lang).decode("utf-8")
        css, _, rest = body.partition("</style>")
        code = "\n".join(_parse(lang).scripts)
        assert "bars.textContent" not in code
        assert "bar_text" not in code
        assert 'createElement("i")' in code
        assert 'className="ssid"' in code
        assert 'className="why"' in code
        assert "flex-direction:column" in css
        assert ".net .ssid{display:block" in css
        assert ".net .why{display:block" in css
        assert ".net .bars i.on{background:var(--blue)}" in css
        assert "▮" not in body
        assert "▯" not in body
        assert rest  # page continues after CSS


class TestHeaders:
    def test_the_page_forbids_anything_external(self, portal):
        resp, _ = _call(portal, "GET", "/setup/")
        policy = resp.getheader("Content-Security-Policy") or ""
        assert "default-src 'none'" in policy
        assert "connect-src 'self'" in policy
        assert "font-src 'self'" in policy
        assert resp.getheader("Cache-Control") == "no-store"

    def test_head_has_headers_and_no_body(self, portal):
        resp, payload = _call(portal, "HEAD", "/setup/")
        assert resp.status == 200
        assert payload == b""
        assert int(resp.getheader("Content-Length") or 0) > 0


class TestOutfitFont:
    def test_the_portal_serves_the_bundled_woff2(self, portal):
        from utils.brand import read_outfit_woff2

        body = read_outfit_woff2()
        resp, payload = _call(portal, "GET", "/fonts/outfit.woff2")
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "font/woff2"
        assert resp.getheader("Cache-Control") == "public, max-age=86400"
        assert payload[:4] == b"wOF2"
        assert payload == body
        head, empty = _call(portal, "HEAD", "/fonts/outfit.woff2")
        assert head.status == 200
        assert empty == b""
        assert int(head.getheader("Content-Length") or 0) == len(body)

    def test_the_404_page_uses_outfit(self, portal):
        resp, page = _call(portal, "GET", "/no-such-page")
        assert resp.status == 404
        html = page.decode("utf-8")
        assert "url(/fonts/outfit.woff2)" in html
        assert "font-display:swap" in html
        assert "'Outfit'" in html
        assert "fonts.googleapis" not in html


# --- Language -------------------------------------------------------------------


class TestCopy:
    def test_english_and_spanish_have_the_same_keys(self):
        assert set(setup_copy.en) == set(setup_copy.es)

    def test_every_sentence_is_filled_and_keeps_its_placeholders(self):
        fields = string.Formatter()
        for key, english in setup_copy.en.items():
            spanish = setup_copy.es[key]
            assert english.strip() and spanish.strip(), key
            names_en = {f for _, f, _, _ in fields.parse(english) if f}
            names_es = {f for _, f, _, _ in fields.parse(spanish) if f}
            assert names_en == names_es, key
            assert names_en <= {"ssid"}, key

    def test_every_reason_the_join_can_return_has_a_sentence(self):
        from utils.netctl import _STATION_FAIL

        for reason in [*_STATION_FAIL, "interrupted", "no_bluesignal", "internal_error"]:
            assert reason in setup_copy.en, reason
            assert reason in setup_copy.es, reason

    def test_no_association_does_not_blame_the_password(self):
        assert "password" not in setup_copy.en["no_association"].lower()
        assert "contraseña" not in setup_copy.es["no_association"].lower()

    def test_new_join_reasons_do_not_blame_the_password(self):
        for key in ("device_unavailable", "internal_error"):
            assert "password" not in setup_copy.en[key].lower(), key
            assert "contraseña" not in setup_copy.es[key].lower(), key

    def test_every_refusal_and_password_code_has_a_sentence(self):
        for key in (
            "band_soft",
            "refused_band",
            "refused_enterprise",
            "refused_sae_only",
            "refused_wep",
            "password_needed",
            "password_char",
            "password_short",
            "password_long",
            "trailing_space",
            "pick_first",
            "network_name_bad",
            "try_again",
            "rescan_failed",
        ):
            assert key in setup_copy.en, key

    @pytest.mark.parametrize(
        ("header", "lang"),
        [
            ("", "en"),
            ("es", "es"),
            ("es-MX,es;q=0.9,en;q=0.5", "es"),
            ("en-US,en;q=0.9,es;q=0.8", "en"),
            ("fr-FR,es;q=0.6", "es"),
            ("de-DE", "en"),
            ("es;q=bad,en", "en"),
        ],
    )
    def test_language_follows_accept_language(self, header, lang):
        assert setup_copy.pick_language(header) == lang

    def test_the_page_is_served_in_the_phones_language(self, portal):
        resp, page = _call(portal, "GET", "/setup/", headers={"Accept-Language": "es-US,es"})
        assert b'<html lang="es">' in page
        assert setup_copy.es["connect"].encode() in page
        resp, page = _call(portal, "GET", "/setup/", headers={"Accept-Language": "en-US"})
        assert b'<html lang="en">' in page

    def test_copy_in_the_script_cannot_close_it(self):
        assert "</" not in captive_portal._script_json({"x": "</script><b>"})


# --- The network list ---------------------------------------------------------


def _cached(server, rows):
    server.networks_source = lambda: [annotate_network(r) for r in rows]


class TestNetworks:
    def test_joinable_first_then_refused_with_a_code(self, portal):
        _cached(
            portal,
            [
                {"ssid": "Office5G", "signal": 90, "secured": True, "freq_mhz": 5180},
                {"ssid": "Corp", "signal": 80, "security": "enterprise"},
                {"ssid": "PondHouse", "signal": 60, "secured": True, "freq_mhz": 2437},
                {"ssid": "Cafe", "signal": 50, "secured": False, "freq_mhz": 2412},
                {"ssid": "", "signal": 40, "hidden": True},
            ],
        )
        status, view = _json(portal, "GET", "/api/networks")
        assert status == 200
        names = [n["ssid"] for n in view["networks"]]
        assert names == ["Office5G", "PondHouse", "Cafe", "Corp"]
        by = {n["ssid"]: n for n in view["networks"]}
        assert by["Office5G"]["joinable"] is True
        assert by["Office5G"]["note"] == "band_soft"
        assert by["Corp"]["note"] == "refused_enterprise"
        assert by["Corp"]["joinable"] is False
        assert by["Cafe"]["note"] == "open_network"
        assert by["Cafe"]["joinable"] is True
        assert isinstance(by["PondHouse"]["bars"], int)
        assert 0 <= by["PondHouse"]["bars"] <= 4
        assert view["hidden"] is True
        assert view["only_24"] is False
        assert "" not in names

    def test_an_open_network_heard_only_on_5ghz_keeps_its_open_warning(self, portal):
        """Bugbot on #181 (medium): the 5 GHz note replaced the open-network
        warning, so an installer could join a sign-in network, drop the
        setup hotspot, and fail."""
        _cached(portal, [{"ssid": "HotelFree", "signal": 70, "secured": False, "freq_mhz": 5745}])
        _status, view = _json(portal, "GET", "/api/networks")
        row = view["networks"][0]
        assert row["note"] == "open_network"
        assert row["joinable"] is True

    def test_only_5ghz_in_range_says_so(self, portal):
        _cached(portal, [{"ssid": "Office5G", "signal": 90, "secured": True, "freq_mhz": 5180}])
        _status, view = _json(portal, "GET", "/api/networks")
        assert view["only_24"] is True

    def test_weak_and_phone_hotspot_are_flagged(self, portal):
        _cached(
            portal,
            [
                {"ssid": "Barn", "signal": 10, "secured": True, "freq_mhz": 2412},
                {"ssid": "Dana's iPhone", "signal": 70, "secured": True, "freq_mhz": 2412},
            ],
        )
        _status, view = _json(portal, "GET", "/api/networks")
        by = {n["ssid"]: n for n in view["networks"]}
        assert by["Barn"]["weak"] is True
        assert by["Dana's iPhone"]["phone"] is True
        assert by["Barn"]["phone"] is False

    def test_a_hostile_network_name_is_data_not_markup(self, portal):
        _cached(portal, [{"ssid": "<img src=x onerror=alert(1)>", "signal": 70, "secured": True}])
        resp, payload = _call(portal, "GET", "/api/networks")
        assert resp.getheader("Content-Type") == "application/json"
        assert json.loads(payload)["networks"][0]["ssid"] == "<img src=x onerror=alert(1)>"

    def test_the_cached_scan_is_what_a_real_unit_lists(self, tmp_path, monkeypatch):
        from utils import netctl

        monkeypatch.delenv("WQM1_VIRTUAL_NET", raising=False)
        monkeypatch.setenv("WQM1_SCAN_CACHE", str(tmp_path / "scan.json"))
        assert captive_portal.load_networks() == []
        netctl.write_scan_cache([{"ssid": "PondHouse", "signal": 60, "secured": True}])
        assert [n["ssid"] for n in captive_portal.load_networks()] == ["PondHouse"]
        assert (tmp_path / "scan.json").stat().st_mode & 0o777 == 0o644


# --- Join validation ------------------------------------------------------------


class TestJoinValidation:
    @pytest.fixture
    def started(self, portal):
        calls = []

        def fake(ssid, password, hidden):
            calls.append({"ssid": ssid, "password": password, "hidden": hidden})
            return {"state": "joining", "ssid": ssid}

        portal.join_request = fake
        _cached(
            portal,
            [
                {"ssid": "PondHouse", "signal": 60, "secured": True, "freq_mhz": 2437},
                {"ssid": "Cafe", "signal": 50, "secured": False, "freq_mhz": 2412},
                {"ssid": "Office5G", "signal": 90, "secured": True, "freq_mhz": 5180},
                {"ssid": "OldRouter", "signal": 40, "security": "wep"},
            ],
        )
        return portal, calls

    def _post(self, server, body):
        return _json(server, "POST", "/api/join", body)

    @pytest.mark.parametrize(
        ("body", "error"),
        [
            ({}, "pick_first"),
            ({"ssid": ""}, "pick_first"),
            ({"ssid": "   ", "hidden": True}, "pick_first"),
            ({"ssid": "x" * 33, "password": "hunter2222"}, "network_name_bad"),
            ({"ssid": "Bad\nName", "password": "hunter2222"}, "network_name_bad"),
            ({"ssid": "Office5G", "password": "short"}, "password_short"),
            ({"ssid": "OldRouter", "password": "hunter2222"}, "refused_wep"),
            ({"ssid": "PondHouse"}, "password_needed"),
            ({"ssid": "PondHouse", "password": "short"}, "password_short"),
            ({"ssid": "PondHouse", "password": "x" * 64}, "password_long"),
            ({"ssid": "PondHouse", "password": "tab\there1"}, "password_char"),
            ({"ssid": "PondHouse", "password": 12345678}, "try_again"),
            ({"ssid": "PondHouse", "password": "hunter2222 "}, "trailing_space"),
        ],
    )
    def test_refused_before_the_radio_is_touched(self, started, body, error):
        server, calls = started
        status, answer = self._post(server, body)
        assert status == 400
        assert answer == {"error": error}
        assert calls == []

    def test_an_acknowledged_trailing_space_is_trimmed(self, started):
        server, calls = started
        status, _ = self._post(
            server, {"ssid": "PondHouse", "password": "hunter2222 ", "trim_ack": True}
        )
        assert status == 202
        assert calls[-1]["password"] == "hunter2222"

    def test_a_kept_trailing_space_is_kept(self, started):
        server, calls = started
        status, _ = self._post(
            server, {"ssid": "PondHouse", "password": "hunter2222 ", "keep_space": True}
        )
        assert status == 202
        assert calls[-1]["password"] == "hunter2222 "

    def test_an_open_network_needs_no_password(self, started):
        server, calls = started
        status, _ = self._post(server, {"ssid": "Cafe", "password": ""})
        assert status == 202
        assert calls[-1] == {"ssid": "Cafe", "password": None, "hidden": False}

    def test_a_typed_name_joins_as_hidden(self, started):
        server, calls = started
        status, answer = self._post(
            server, {"ssid": "  Barn Loft ", "password": "hunter2222", "hidden": True}
        )
        assert status == 202
        assert answer["ssid"] == "Barn Loft"
        assert calls[-1] == {"ssid": "Barn Loft", "password": "hunter2222", "hidden": True}

    def test_a_name_not_in_the_list_joins_as_hidden(self, started):
        server, calls = started
        status, _ = self._post(server, {"ssid": "Elsewhere", "password": "hunter2222"})
        assert status == 202
        assert calls[-1]["hidden"] is True

    def test_busy_names_the_running_join(self, portal):
        portal.join_request = lambda *a, **k: {"state": "busy", "ssid": "SmithHome"}
        _cached(portal, [{"ssid": "PondHouse", "signal": 60, "secured": True}])
        status, answer = _json(
            portal, "POST", "/api/join", {"ssid": "PondHouse", "password": "hunter2222"}
        )
        assert status == 409
        assert answer == {"state": "busy", "ssid": "SmithHome"}

    def test_a_join_service_that_is_down_says_try_again(self, portal):
        portal.join_request = lambda *a, **k: {"error": "unavailable"}
        _cached(portal, [{"ssid": "PondHouse", "signal": 60, "secured": True}])
        status, answer = _json(
            portal, "POST", "/api/join", {"ssid": "PondHouse", "password": "hunter2222"}
        )
        assert status == 503
        assert answer == {"error": "try_again"}

    def test_a_large_or_broken_body_is_refused(self, portal):
        resp, payload = _call(
            portal,
            "POST",
            "/api/join",
            raw=b"{" + b" " * (captive_portal.MAX_BODY + 1),
            headers={"Content-Type": "application/json"},
        )
        assert resp.status == 413
        resp, payload = _call(portal, "POST", "/api/join", raw=b"not json")
        assert resp.status == 400
        assert json.loads(payload) == {"error": "try_again"}

    def test_a_started_join_is_watched_for_registration(self, started, monkeypatch):
        server, _calls = started
        kicks = []
        monkeypatch.setattr(captive_portal, "_kick_register", lambda: kicks.append(1))
        monkeypatch.setattr(join, "read_state", lambda: {"state": "joined", "ssid": "PondHouse"})
        status, _ = self._post(server, {"ssid": "PondHouse", "password": "hunter2222"})
        assert status == 202
        assert captive_portal.check_watched_join() == "joined"
        assert kicks == [1]
        assert captive_portal.check_watched_join() is None


class TestWatchedJoin:
    def test_a_failed_join_kicks_nothing(self, monkeypatch):
        kicks = []
        monkeypatch.setattr(captive_portal, "_kick_register", lambda: kicks.append(1))
        monkeypatch.setattr(join, "read_state", lambda: {"state": "failed", "ssid": "PondHouse"})
        captive_portal.watch_join("PondHouse")
        assert captive_portal.check_watched_join() == "failed"
        assert kicks == []

    def test_a_running_join_is_checked_again_later(self, monkeypatch):
        kicks = []
        monkeypatch.setattr(captive_portal, "_kick_register", lambda: kicks.append(1))
        states = iter(
            [{"state": "joining", "ssid": "PondHouse"}, {"state": "joined", "ssid": "PondHouse"}]
        )
        monkeypatch.setattr(join, "read_state", lambda: next(states))
        captive_portal.watch_join("PondHouse")
        now = time.monotonic()
        assert captive_portal.check_watched_join(now) == "joining"
        assert captive_portal.check_watched_join(now + 0.5) is None, "throttled"
        assert captive_portal.check_watched_join(now + 3) == "joined"
        assert kicks == [1]

    def test_the_watch_ends(self, monkeypatch):
        monkeypatch.setattr(join, "read_state", lambda: {"state": "joining", "ssid": "x"})
        captive_portal.watch_join("x")
        late = time.monotonic() + captive_portal.JOIN_WATCH_FOR_S + 1
        assert captive_portal.check_watched_join(late) is None
        assert captive_portal._watching == {}


# --- Rescan -----------------------------------------------------------------


class TestRescan:
    def test_a_good_rescan_says_ok(self, portal):
        portal.rescan_request = lambda: {"ok": True, "count": 3}
        assert _json(portal, "POST", "/api/rescan", {}) == (200, {"ok": True})

    def test_a_failed_rescan_keeps_the_list_and_says_so(self, portal):
        portal.rescan_request = lambda: {"ok": False, "count": 0}
        assert _json(portal, "POST", "/api/rescan", {}) == (
            200,
            {"ok": False, "error": "rescan_failed"},
        )
        portal.rescan_request = lambda: {"error": "unavailable"}
        assert _json(portal, "POST", "/api/rescan", {})[1]["error"] == "rescan_failed"


class TestOneSlowRequestStallsNoOne:
    """#169 review: a Rescan waits up to 30 s on the root service. Served in
    turn, every status poll and captive probe queued behind it."""

    def test_state_answers_while_a_rescan_waits(self, portal):
        scanning = threading.Event()
        release = threading.Event()

        def slow_rescan():
            scanning.set()
            assert release.wait(timeout=10)
            return {"ok": True, "count": 2}

        portal.rescan_request = slow_rescan
        rescans: list = []
        worker = threading.Thread(
            target=lambda: rescans.append(_json(portal, "POST", "/api/rescan", body={}))
        )
        worker.start()
        try:
            assert scanning.wait(timeout=3)
            began = time.monotonic()
            status, _body = _json(portal, "GET", "/api/state")
            assert status == 200
            resp, _ = _call(portal, "GET", "/generate_204")
            assert resp.status == 302
            assert time.monotonic() - began < 2.0
        finally:
            release.set()
            worker.join(timeout=5)
        assert rescans and rescans[0][0] == 200

    def test_requests_over_the_limit_are_closed_not_queued(self, unit, monkeypatch):
        monkeypatch.setattr(captive_portal, "MAX_CLIENTS", 1)
        server = captive_portal.make_server("127.0.0.1", 0)
        thread = _serve(server)
        release = threading.Event()
        holding = threading.Event()

        def slow_rescan():
            holding.set()
            assert release.wait(timeout=10)
            return {"ok": True, "count": 0}

        server.rescan_request = slow_rescan
        worker = threading.Thread(target=lambda: _json(server, "POST", "/api/rescan", body={}))
        worker.start()
        try:
            assert holding.wait(timeout=3)
            began = time.monotonic()
            with pytest.raises((ConnectionError, http.client.HTTPException, OSError)):
                _call(server, "GET", "/api/state")
            assert time.monotonic() - began < 2.0
        finally:
            release.set()
            worker.join(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_a_silent_client_is_dropped(self):
        assert captive_portal.PortalHandler.timeout == captive_portal.CLIENT_TIMEOUT_S
        assert 0 < captive_portal.CLIENT_TIMEOUT_S <= 30


# --- State ------------------------------------------------------------------


class TestState:
    def _write(self, **fields):
        join._write_state(fields)

    def test_a_fresh_failure_is_shown_by_its_code(self, unit):
        self._write(state="failed", ssid="PondHouse", reason="no_dhcp", message="x")
        view = captive_portal.state_view()
        assert view["state"] == "failed"
        assert view["reason"] == "no_dhcp"
        assert "message" not in view

    def test_an_old_failure_is_not_news(self, unit):
        old = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._write(state="failed", ssid="PondHouse", reason="no_dhcp", at=old)
        assert captive_portal.state_view()["state"] == "idle"

    def test_an_unknown_reason_reads_as_could_not_join(self, unit):
        self._write(state="failed", ssid="PondHouse", reason="mystery")
        assert captive_portal.state_view()["reason"] == "no_association"

    def test_device_unavailable_and_internal_error_keep_their_codes(self, unit):
        for reason in ("device_unavailable", "internal_error"):
            self._write(state="failed", ssid="PondHouse", reason=reason)
            assert captive_portal.state_view()["reason"] == reason

    def test_no_join_yet_is_idle(self, unit):
        assert captive_portal.state_view() == {
            "state": "idle",
            "ssid": None,
            "reason": None,
            "at": None,
        }


# --- I2: the password stays out of everything the page touches ---------------


class TestPasswordStaysOut:
    SECRET = "Sp3cial-Pa55-wqm"  # nosec B105 — a test value searched for below

    def test_a_join_through_the_page_never_writes_or_logs_the_password(self, portal, unit, caplog):
        caplog.set_level(logging.DEBUG)
        status, answer = _json(
            portal,
            "POST",
            "/api/join",
            {"ssid": netsim.DEMO_HOME_SSID, "password": self.SECRET},
        )
        assert status == 202
        assert self.SECRET not in json.dumps(answer)
        _wait_done()
        _status, state = _json(portal, "GET", "/api/state")
        assert self.SECRET not in json.dumps(state)
        assert self.SECRET not in caplog.text
        for path in Path(unit).rglob("*"):
            if path.is_file():
                assert self.SECRET.encode() not in path.read_bytes(), path


class TestBenchUnitIdPortal:
    PI_SERIAL = "10000000a92e4e7d"

    @pytest.fixture(autouse=True)
    def _pi(self, unit, monkeypatch):
        from utils import identity

        monkeypatch.setattr(identity, "get_pi_serial", lambda: self.PI_SERIAL)
        monkeypatch.setenv(identity.IDENTITY_FILE_ENV, str(unit / "missing.json"))
        captive_portal.clear_page_cache()

    def test_identity_api_reports_pi_serial_by_default(self, portal):
        from utils.identity import cloud_claim_url

        status, view = _json(portal, "GET", "/api/identity")
        assert status == 200
        assert view["device_id"] == "BS-WQM1-0000a92e4e7d"
        assert view["dev_eui"] == "0018B200A92E4E7D"
        assert view["ap_ssid"] == "BlueSignal Setup 4E7D"
        assert view["cloud_claim_url"] == cloud_claim_url("BS-WQM1-0000a92e4e7d")
        assert view["override"] is False

    def test_new_bench_id_persists_rotates_key_and_updates_ssid(self, portal):
        from utils import device_keys, identity

        pk_before = device_keys.ensure_keypair()
        status, view = _json(portal, "POST", "/api/bench-id", {})
        assert status == 200
        assert view["ok"] is True
        assert identity.DERIVED_ID_RE.match(view["device_id"])
        assert view["device_id"] != "BS-WQM1-0000a92e4e7d"
        assert view["override"] is True
        assert view["ap_ssid"] == identity.ap_name(view["device_id"])
        assert view["dev_eui"] == identity.get_dev_eui_hex()
        assert view["cloud_claim_url"].endswith(view["device_id"])
        assert identity.get_device_id() == view["device_id"]
        assert identity.persistent_unit_id_override_path().is_file()
        assert device_keys.ensure_keypair() != pk_before

        status, again = _json(portal, "GET", "/api/identity")
        assert status == 200
        assert again["device_id"] == view["device_id"]
        assert again["ap_ssid"] == view["ap_ssid"]

    def test_reset_restores_hardware_serial(self, portal):
        from utils import identity

        created = _json(portal, "POST", "/api/bench-id", {})[1]
        assert created["override"] is True
        status, view = _json(portal, "POST", "/api/bench-id-reset", {})
        assert status == 200
        assert view["ok"] is True
        assert view["override"] is False
        assert view["device_id"] == "BS-WQM1-0000a92e4e7d"
        assert view["dev_eui"] == "0018B200A92E4E7D"
        assert view["ap_ssid"] == "BlueSignal Setup 4E7D"
        assert view["cloud_claim_url"].endswith("BS-WQM1-0000a92e4e7d")
        assert identity.read_unit_id_override() is None

    def test_bench_post_from_another_site_is_refused(self, portal):
        status, answer = _json(
            portal,
            "POST",
            "/api/bench-id",
            {},
            headers={"Origin": "http://evil.example"},
        )
        assert status == 403
        assert answer["error"] == "try_again"

    def test_page_hides_bench_controls_in_a_details_block(self, portal):
        resp, page = _call(portal, "GET", "/setup/")
        assert resp.status == 200
        html = page.decode("utf-8")
        assert 'class="bench"' in html
        assert "bench-new" in html
        assert setup_copy.en["bench_new"] in html
        assert setup_copy.en["bench_reset"] in html
        assert 'id="bench-reset" hidden' in html or 'id="bench-reset"hidden' in html
