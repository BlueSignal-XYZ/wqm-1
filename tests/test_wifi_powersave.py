"""Site Wi-Fi runs with 802.11 power save off.

brcmfmac turns power save on by default, and on these radios it stalls the
link on some routers: the unit reads offline while powered and associated.
The fix is one NetworkManager setting that every Wi-Fi profile without its
own value inherits. These checks keep it shipped on every install path.
"""

from __future__ import annotations

import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = ROOT / "config" / "NetworkManager" / "conf.d" / "wqm1-wifi-powersave.conf"
DEST = "/etc/NetworkManager/conf.d/wqm1-wifi-powersave.conf"


def test_conf_disables_wifi_power_save():
    parser = configparser.ConfigParser()
    parser.read_string(CONF.read_text(encoding="utf-8"))
    # NetworkManager: 2 = disable (0 default, 1 ignore, 3 enable).
    assert parser.get("connection", "wifi.powersave") == "2"


def test_setup_installs_the_conf():
    setup = (ROOT / "setup.sh").read_text(encoding="utf-8")
    assert '"$SCRIPT_DIR/config/NetworkManager/conf.d/wqm1-wifi-powersave.conf"' in setup
    assert DEST in setup
    # Installed outside the --golden branch, which exits before installing.
    assert setup.index(DEST) > setup.index('if [ "${1:-}" = "--golden" ]; then')
    golden_end = setup.index("exit 0\nfi", setup.index('if [ "${1:-}" = "--golden" ]; then'))
    assert setup.index(DEST) > golden_end


def test_golden_build_refuses_an_image_without_it():
    script = (ROOT / "tools" / "golden" / "build-golden.sh").read_text(encoding="utf-8")
    assert f"grep -qx 'wifi.powersave = 2' \"$R{DEST}\"" in script


def test_station_profile_does_not_override_it():
    """A profile that sets its own powersave would ignore the global default."""
    netctl = (ROOT / "src" / "utils" / "netctl.py").read_text(encoding="utf-8")
    radio = (ROOT / "src" / "utils" / "wifi_radio.py").read_text(encoding="utf-8")
    assert "802-11-wireless.powersave" not in netctl
    assert "802-11-wireless.powersave" not in radio
