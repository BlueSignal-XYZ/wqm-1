#!/bin/bash
# WQM-1 Firmware Setup Script
# Reference host: a 40-pin Raspberry Pi. The Zero W needs the 32-bit card;
# Zero 2 W, Pi 3 and Pi 4 take either card; a Pi 5 takes the 64-bit card
# and drives the RP1 with lgpio. See docs/raspberry-pi.md.
# Full direct-header stack also on the Orange Pi Zero 3W (Allwinner A733,
# Pi-layout 40-pin header; GPIO through lgpio on the kernel gpiochips).
# Runs digital-first on Debian hosts without direct header access
# (Arduino UNO Q / VENTUNO Q).
# See docs/platforms.md.
set -euo pipefail

INSTALL_DIR="/opt/bluesignal"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# The user who invoked sudo (or the login user if run directly). Falls back to
# "pi" only if neither SUDO_USER nor logname resolve — e.g. when running in a
# non-interactive environment on a system without a "pi" user.
INSTALL_USER="${SUDO_USER:-$(logname 2>/dev/null || echo pi)}"

# Persistent data dir. Firmware (bluesignal-wqm) and the Service Window
# (bluesignal-service-window) both run as this user — User=pi in the unit
# files, rewritten to $INSTALL_USER at install. Identity / HTTP / register
# files are 0600 inside a 0700 directory so other accounts cannot list or
# read them. OTA and the card consumer run as root and do not need the seed.
# WQM1_STATE_DIR is for tests; a unit never sets it.
wqm1_ensure_state_dir() {
    local user="${1:-pi}"
    local dir="${WQM1_STATE_DIR:-/var/lib/bluesignal}"
    sudo mkdir -p "$dir"
    sudo chown "$user:$user" "$dir"
    sudo chmod 0700 "$dir"
}

wqm1_runtime_user() {
    local unit="${WQM1_WQM_UNIT:-/etc/systemd/system/bluesignal-wqm.service}"
    local user=""
    if [ -r "$unit" ]; then
        user="$(sed -n 's/^User=//p' "$unit" | head -n1 | tr -d '\r')"
    fi
    if [ -n "$user" ]; then
        printf '%s\n' "$user"
    else
        printf '%s\n' "$INSTALL_USER"
    fi
}

# OTA-managed layout: every install lands in /opt/bluesignal/releases/<version>/
# and /opt/bluesignal/current is a symlink to the active release. The systemd
# units run from current/src, so the OTA agent can swap releases atomically by
# flipping the symlink.
FW_VERSION="$(cat "$SCRIPT_DIR/VERSION")"
RELEASE_DIR="$INSTALL_DIR/releases/$FW_VERSION"
CURRENT_LINK="$INSTALL_DIR/current"

echo "=== BlueSignal WQM-1 Setup (firmware v$FW_VERSION) ==="

# --- Golden-image mode: `sudo bash setup.sh --golden` ---
# Run on unit 1 of a bench run, immediately before its card is pulled and
# imaged for the other units. Installs nothing. It removes only what is unit
# 1's and not the run's: the readings database (rows carry no device id, so a
# card cut from an image that holds them would upload unit 1's bench samples
# under its own label the moment its key is consumed), the cached water
# profile, the OTA/reboot request flags, the first-boot marker and the
# journal. Config (probes, variant, setup not finished) and
# the Wi-Fi the run checks in over stay. Mirrors ops -> Units -> "Bench a
# WQM-1 run" -> Capture the master image.
if [ "${1:-}" = "--golden" ]; then
    for f in /boot/firmware/bluesignal-identity.json /boot/firmware/bluesignal-cloud.json \
             /boot/bluesignal-identity.json /boot/bluesignal-cloud.json; do
        if [ -f "$f" ]; then
            echo "[golden] REFUSING: $f is on this card. A golden image carries no unit's identity." >&2
            exit 1
        fi
    done
    if sudo grep -Eq "setup_completed: *(true|yes)" /etc/bluesignal/config.yaml 2>/dev/null; then
        echo "[golden] REFUSING: setup was finished in the wizard on this unit. Every card cut from" >&2
        echo "         this image would skip first setup on site. Re-flash unit 1 and declare again." >&2
        exit 1
    fi
    echo "[golden] Stopping the firmware and the service window..."
    sudo systemctl stop bluesignal-wqm.service bluesignal-service-window.service 2>/dev/null || true
    echo "[golden] Removing unit 1's state from the image..."
    STATE_DIR="${WQM1_STATE_DIR:-/var/lib/bluesignal}"
    sudo rm -f "$STATE_DIR/wqm1.db" "$STATE_DIR/wqm1.db-wal" "$STATE_DIR/wqm1.db-shm"
    sudo rm -f "$STATE_DIR/water-profile.json" "$STATE_DIR/ota-check-now" "$STATE_DIR/reboot-request"
    sudo rm -f "$STATE_DIR/device-ed25519.key" "$STATE_DIR/device-ed25519.key.tmp" \
               "$STATE_DIR/device-http.key" "$STATE_DIR/device-http.key.tmp" \
               "$STATE_DIR/device-register.json" "$STATE_DIR/device-register.json.tmp"
    sudo rm -f /etc/bluesignal/.provisioned
    # Keep the directory. Clones must find it 0700 and owned by the service
    # user so first boot can write a new identity (never share unit 1's pk).
    wqm1_ensure_state_dir "$(wqm1_runtime_user)"
    sudo journalctl --rotate 2>/dev/null || true
    sudo journalctl --vacuum-time=1s 2>/dev/null || true
    echo "[golden] Done. Power off now (sudo poweroff), move the card to the Mac, run: npm run bench -- golden /dev/diskN"
    exit 0
fi

# --- Host board detection (mirrors src/platform_support/board.py) ---
# Raspberry Pi hosts get the full direct-header stack (I2C/SPI/1-Wire/GPIO,
# boot overlays, the Pi Python libs). The package set is the same for every
# Pi, including the Pi 5: RPi.GPIO for the boards that use it, lgpio for
# alerts and for the Pi 5's RP1. The firmware names the model at boot from
# the device tree and picks the GPIO backend then. The Orange Pi Zero 3W
# gets the same stack through the kernel's gpiochips (lgpio) with its own
# overlay file and console.
# Anything else — Arduino UNO Q / VENTUNO Q, generic Debian — runs
# digital-first: RS485-USB probes, USB GPS, Wi-Fi sync.
#
# A real boot reads the device tree. The golden-image build runs this script
# in a chroot that has none, and passes WQM1_BOARD_MODEL for that one
# install. The variable is not written to the card. A unit never sets it,
# so the model a unit reports comes from the board, not from the image.
if [ -r /proc/device-tree/model ]; then
    BOARD_MODEL="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo unknown)"
elif [ -n "${WQM1_BOARD_MODEL:-}" ]; then
    BOARD_MODEL="$WQM1_BOARD_MODEL"
    echo "Host: no device tree; WQM1_BOARD_MODEL selects the install path for this run only"
else
    BOARD_MODEL="unknown"
fi
BOARD_COMPACT="$(echo "$BOARD_MODEL" | tr '[:upper:]' '[:lower:]' | tr -d ' _-')"
IS_RPI=0
IS_OPI=0
if echo "$BOARD_MODEL" | grep -qi "raspberry pi"; then
    IS_RPI=1
    echo "Host: $BOARD_MODEL (direct-header install)"
elif echo "$BOARD_COMPACT" | grep -q "orangepizero3w"; then
    IS_OPI=1
    echo "Host: $BOARD_MODEL (direct-header install via gpiochip — see docs/platforms.md)"
else
    echo "Host: $BOARD_MODEL (digital-first install — analog/LoRa/relay skipped)"
fi

# --- System packages ---
echo "[1/9] Installing system packages..."
sudo apt-get update -qq

if [ "$IS_OPI" = "1" ]; then
    # i2c-tools for diagnostics; swig + python3-dev so pip can build lgpio
    # (there is no Debian package for it outside Raspberry Pi OS). No
    # RPi.GPIO here — it only knows Broadcom silicon.
    sudo apt-get install -y -qq \
        python3-pip python3-venv python3-dev \
        i2c-tools         swig build-essential \
        iptables \
        hostapd \
        dnsmasq
    echo "i2c-dev" | sudo tee /etc/modules-load.d/i2c-dev.conf > /dev/null
    sudo modprobe i2c-dev 2>/dev/null || true
    # The service unit asks for these supplementary groups; Raspberry Pi OS
    # ships them, Orange Pi's Debian does not, and systemd refuses to start
    # a unit whose SupplementaryGroups= names a group that does not exist.
    for grp in gpio i2c spi dialout; do
        getent group "$grp" >/dev/null || sudo groupadd "$grp"
    done
    # Pi OS also ships the udev rules that hand the bus nodes to those
    # groups. Without them every node is root:root 0600 and the firmware
    # fails with EACCES on first open (the same shape as the serial0 trap).
    sudo tee /etc/udev/rules.d/90-bluesignal-host.rules > /dev/null <<'EOF'
# BlueSignal WQM-1: bus nodes owned by the groups the service unit joins.
SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"
SUBSYSTEM=="i2c-dev", GROUP="i2c", MODE="0660"
SUBSYSTEM=="spidev", GROUP="spi", MODE="0660"
EOF
    sudo udevadm control --reload-rules 2>/dev/null || true
    sudo udevadm trigger 2>/dev/null || true
elif [ "$IS_RPI" = "1" ]; then
    # Detect libgpiod version: libgpiod3 on Trixie (13+), libgpiod2 on Bookworm.
    if apt-cache show libgpiod3 &>/dev/null; then
        GPIOD_PKG="libgpiod3"
    else
        GPIOD_PKG="libgpiod2"
    fi

    # fake-hwclock + systemd-timesyncd: a Pi has no RTC. fake-hwclock restores
    # the last known time at boot (so the clock starts plausible rather than
    # at the epoch) and timesyncd disciplines it the moment a link exists.
    # GPS RMC is the fallback for a dark site (src/utils/clock.py).
    # iptables: delete a legacy port-80 NAT redirect if one is still installed.
    # The captive portal now binds 192.168.4.1:80 itself. Trixie Lite ships
    # nftables and not iptables; without this package that old rule cannot
    # be removed and the phone is sent to :8080.
    sudo apt-get install -y -qq \
        python3-pip python3-venv python3-dev \
        i2c-tools python3-smbus \
        swig liblgpio-dev \
        fake-hwclock systemd-timesyncd \
        iptables \
        hostapd \
        dnsmasq \
        "$GPIOD_PKG"
    sudo systemctl enable --now fake-hwclock 2>/dev/null || true
    sudo systemctl enable --now systemd-timesyncd 2>/dev/null || true

    # Ensure the i2c-dev module loads on boot. On Trixie, i2c_bcm2835 auto-loads
    # but i2c-dev does not, so /dev/i2c-1 never appears.
    echo "i2c-dev" | sudo tee /etc/modules-load.d/i2c-dev.conf > /dev/null
    sudo modprobe i2c-dev 2>/dev/null || true
else
    sudo apt-get install -y -qq python3-pip python3-venv python3-dev iptables hostapd dnsmasq
fi

# The distro units would claim wlan0 and port 53 at boot and fight the setup
# AP. netctl starts wqm1-setup-hostapd.service and wqm1-setup-dnsmasq.service
# only while the hotspot is up. Mask is a symlink to /dev/null; systemctl
# mask does that, and the ln covers a chroot where systemctl cannot.
for unit in hostapd.service dnsmasq.service; do
    sudo systemctl disable --now "$unit" 2>/dev/null || true
    sudo systemctl mask "$unit" 2>/dev/null || sudo ln -sfn /dev/null "/etc/systemd/system/$unit"
done

# --- Python dependencies ---
echo "[2/9] Installing Python packages..."
# --prefer-binary: a Pi Zero W is ARMv6. Building a C or Rust extension from
# source there takes the card out for a long time and often fails. Use a
# wheel when one exists; pip still builds from source when it does not.
sudo pip3 install --break-system-packages --ignore-installed --prefer-binary -r "$SCRIPT_DIR/requirements.txt"
# The Apple Home accessory (src/integrations/apple_home) is optional at
# runtime — off until apple_home_enabled — but its library is installed on
# every host so turning it on is one switch, not a pip step on site.
sudo pip3 install --break-system-packages --ignore-installed --prefer-binary -r "$SCRIPT_DIR/requirements-apple-home.txt" \
    || echo "WARN: HAP-python did not install; Apple Home will report library_missing"
# Same for the Home Assistant MQTT publisher (src/integrations/home_assistant):
# off until mqtt_enabled, library on every host.
sudo pip3 install --break-system-packages --ignore-installed --prefer-binary -r "$SCRIPT_DIR/requirements-home-assistant.txt" \
    || echo "WARN: paho-mqtt did not install; Home Assistant will report library_missing"
if [ "$IS_RPI" = "1" ]; then
    sudo pip3 install --break-system-packages --ignore-installed --prefer-binary -r "$SCRIPT_DIR/requirements-rpi.txt"
elif [ "$IS_OPI" = "1" ]; then
    sudo pip3 install --break-system-packages --ignore-installed --prefer-binary -r "$SCRIPT_DIR/requirements-gpiochip.txt"
fi

# --- Boot overlays: Orange Pi (/boot/orangepiEnv.txt) ---
#
# Orange Pi's Debian enables header functions through U-Boot overlays named
# on the `overlays=` line of /boot/orangepiEnv.txt. The overlay NAMES differ
# per image, so nothing is written blind: each wanted overlay is enabled
# only if a matching .dtbo exists on this image, and what was and was not
# found is printed. A name this script cannot find has to be enabled by hand
# (orangepi-config → System → Hardware) — diagnostics.sh will say which bus
# is still missing after the reboot.
if [ "$IS_OPI" = "1" ]; then
echo "[3/9] Configuring /boot/orangepiEnv.txt..."
OPI_ENV="/boot/orangepiEnv.txt"
[ -f "/boot/armbianEnv.txt" ] && [ ! -f "$OPI_ENV" ] && OPI_ENV="/boot/armbianEnv.txt"
OPI_OVERLAY_DIR="$(find /boot -maxdepth 4 -type d -name overlay 2>/dev/null | head -1)"
opi_enable_overlay() {
    # $1 = label for the log, $2 = grep -E pattern for the .dtbo basename.
    local label="$1" pattern="$2" dtbo name
    [ -n "$OPI_OVERLAY_DIR" ] || { echo "  $label: no overlay directory under /boot — enable by hand"; return; }
    dtbo="$(find "$OPI_OVERLAY_DIR" -maxdepth 1 -name '*.dtbo' 2>/dev/null | xargs -n1 basename 2>/dev/null \
            | grep -E "$pattern" | sort | head -1)"
    if [ -z "$dtbo" ]; then
        echo "  $label: no overlay matching /$pattern/ on this image — enable by hand (orangepi-config)"
        return
    fi
    # U-Boot names overlays without the SoC prefix and the extension:
    # sun55i-a733-i2c0.dtbo → i2c0.
    name="$(echo "$dtbo" | sed -E 's/\.dtbo$//; s/^sun[0-9a-z]+-[0-9a-z]+-//')"
    if grep -qE "^overlays=.*(^| )${name}( |$)" "$OPI_ENV" 2>/dev/null; then
        echo "  $label: $name already enabled"
    elif grep -qE "^overlays=" "$OPI_ENV" 2>/dev/null; then
        sudo sed -i -E "s/^overlays=(.*)$/overlays=\1 ${name}/" "$OPI_ENV"
        echo "  $label: enabled $name"
    else
        echo "overlays=${name}" | sudo tee -a "$OPI_ENV" > /dev/null
        echo "  $label: enabled $name"
    fi
}
if [ -f "$OPI_ENV" ]; then
    sudo cp "$OPI_ENV" "${OPI_ENV}.bak.$(date +%s)" 2>/dev/null || true
    opi_enable_overlay "I2C (TWI0, pins 3/5 → ADS1115)"      '(^|-)(i2c0|twi0)(\.|-|$)'
    opi_enable_overlay "SPI (SPI3 spidev, pins 19-24 → LoRa)" '(^|-)spi3[-_a-z0-9]*spidev|(^|-)spidev3|(^|-)spi-spidev'
    opi_enable_overlay "1-Wire (w1-gpio on PB4, pin 7)"       '(^|-)w1[-_]gpio'
    # The w1-gpio overlay takes its pin as a parameter on most Allwinner
    # images; harmless if this image's overlay ignores it.
    grep -qE "^param_w1_pin=" "$OPI_ENV" || echo "param_w1_pin=PB4" | sudo tee -a "$OPI_ENV" > /dev/null
    grep -qE "^param_w1_pin_int_pullup=" "$OPI_ENV" || echo "param_w1_pin_int_pullup=1" | sudo tee -a "$OPI_ENV" > /dev/null
    # UART0 (pins 8/10) is where the GPS lands AND the board's debug
    # console. Move the kernel console off it; U-Boot's own output on that
    # UART during boot is the one thing this cannot change (see the trap in
    # docs/platforms.md).
    if grep -qE "^console=" "$OPI_ENV"; then
        sudo sed -i -E 's/^console=.*/console=display/' "$OPI_ENV"
    else
        echo "console=display" | sudo tee -a "$OPI_ENV" > /dev/null
    fi
    echo "  console: display (UART0 freed for the GPS)"
else
    echo "  $OPI_ENV not found — enable TWI0, SPI3 spidev and w1-gpio(PB4) by hand (orangepi-config)"
fi
sudo systemctl disable --now serial-getty@ttyS0.service 2>/dev/null || true
sudo systemctl mask serial-getty@ttyS0.service 2>/dev/null || true
fi  # IS_OPI

# --- /boot/config.txt overlays (Raspberry Pi only) ---
if [ "$IS_RPI" = "0" ]; then
[ "$IS_OPI" = "1" ] || echo "[3/9] Skipping /boot/config.txt overlays (non-Pi host)"
else
echo "[3/9] Configuring /boot/config.txt..."
CONFIG="/boot/config.txt"
[ -f "/boot/firmware/config.txt" ] && CONFIG="/boot/firmware/config.txt"
sudo cp "$CONFIG" "${CONFIG}.bak.$(date +%s)" 2>/dev/null || true

declare -a OVERLAYS=(
    "dtoverlay=disable-bt"
    "dtparam=i2c_arm=on"
    "dtparam=i2c_arm_baudrate=100000"
    "dtparam=spi=on"
    "enable_uart=1"
    "dtoverlay=w1-gpio,gpiopin=4"
    "gpu_mem=16"
    "dtparam=act_led_trigger=none"
    "dtparam=act_led_activelow=on"
)

for line in "${OVERLAYS[@]}"; do
    # Escape BRE metacharacters so overlay strings can be used safely in
    # grep/sed patterns (defensive — none of the current overlays contain
    # special chars, but future additions might).
    esc=$(printf '%s\n' "$line" | sed 's/[][\.*^$/]/\\&/g')

    if grep -qE "^[[:space:]]*${esc}[[:space:]]*$" "$CONFIG"; then
        # Already present and uncommented — nothing to do.
        :
    elif grep -qE "^[[:space:]]*#+[[:space:]]*${esc}[[:space:]]*$" "$CONFIG"; then
        # Commented-out version exists — uncomment it in place.
        sudo sed -i -E "s|^[[:space:]]*#+[[:space:]]*${esc}[[:space:]]*$|${line}|" "$CONFIG"
        echo "  Uncommented: $line"
    else
        echo "$line" | sudo tee -a "$CONFIG" > /dev/null
        echo "  Added: $line"
    fi
done

# Free the primary UART for the GPS. enable_uart=1 (above) is necessary but not
# sufficient: by default Raspberry Pi OS attaches a serial console (getty) to
# ttyAMA0, which leaves /dev/ttyAMA0 owned root:tty mode 0600. The firmware
# then can't open /dev/serial0 (a symlink to ttyAMA0) and GPS reads fail with
# EACCES. Disable the getty and strip console=serial0 / console=ttyAMA0 from
# the kernel cmdline so the udev rule reclaims the device as root:dialout 0660.
CMDLINE="/boot/cmdline.txt"
[ -f "/boot/firmware/cmdline.txt" ] && CMDLINE="/boot/firmware/cmdline.txt"
if [ -f "$CMDLINE" ]; then
    sudo cp "$CMDLINE" "${CMDLINE}.bak.$(date +%s)" 2>/dev/null || true
    # Anchor on (^|space), not space alone. On a stock Raspberry Pi cmdline.txt
    # `console=serial0,115200` is the FIRST token with no leading whitespace, so
    # a space-only pattern never matched it — this step has been silently doing
    # nothing on every install since it was written. The symptom is downstream
    # and looks unrelated: the kernel keeps the UART as a console, /dev/serial0
    # stays root:tty 0600 instead of root:dialout 0660, and the firmware fails
    # to open GPS with EACCES on every restart after the first boot.
    sudo sed -i -E 's/(^|[[:space:]])console=(serial0|ttyAMA0)[^[:space:]]*/ /g; s/^[[:space:]]+//; s/[[:space:]]+$//; s/[[:space:]]+/ /g' "$CMDLINE"
fi
# Mask, not just disable. A disabled unit can be pulled back in by anything
# that enables it (raspi-config, an OS update, a hand-run systemctl enable), and
# when it returns it takes the UART with it. Masking is what makes it stay off.
sudo systemctl disable --now serial-getty@ttyAMA0.service 2>/dev/null || true
sudo systemctl mask serial-getty@ttyAMA0.service 2>/dev/null || true
fi  # IS_RPI — end of Pi-only boot configuration

# --- Migrate legacy flat layout (pre-OTA) to releases/ + current symlink ---
echo "[4/9] Preparing install layout..."
if [ -d "$INSTALL_DIR/src" ] && [ ! -d "$INSTALL_DIR/releases" ]; then
    echo "  Legacy flat install detected — migrating to $INSTALL_DIR/releases/"
    LEGACY_DIR="$INSTALL_DIR/releases/legacy-1.1.0"
    sudo mkdir -p "$LEGACY_DIR"
    for item in src config scripts requirements.txt VERSION; do
        if [ -e "$INSTALL_DIR/$item" ]; then
            sudo mv "$INSTALL_DIR/$item" "$LEGACY_DIR/"
        fi
    done
    # Point current at the legacy tree so there is never a moment without a
    # resolvable install (the new release flips it below).
    sudo ln -s "$LEGACY_DIR" "$INSTALL_DIR/current.tmp"
    sudo mv -T "$INSTALL_DIR/current.tmp" "$CURRENT_LINK"
    echo "  Migrated old tree to $LEGACY_DIR"
fi

sudo mkdir -p "$RELEASE_DIR"/{config,scripts}
wqm1_ensure_state_dir "$INSTALL_USER"
sudo mkdir -p /var/log/bluesignal
sudo mkdir -p /etc/bluesignal

# --- Install firmware ---
echo "[5/9] Installing firmware to $RELEASE_DIR..."
sudo cp -r "$SCRIPT_DIR/src" "$RELEASE_DIR/"
# Bytecode for THIS python. First boot on a golden Pi Zero W card must not
# compile the Service Window on one ARM1176 core. The OTA tarball also
# ships __pycache__ (scripts/build-ota-bundle.sh); this step is what
# matches Trixie's interpreter inside the image chroot. Hash-based pyc
# stay valid across cp/tar mtimes. A failure is a warning: import will
# compile, which is the old first-boot cost, not an install abort.
sudo python3 -m compileall -q -f --invalidation-mode=checked-hash "$RELEASE_DIR/src" || echo "  WARNING: compileall failed — first import will compile on this python"
sudo cp "$SCRIPT_DIR/requirements.txt" "$RELEASE_DIR/"
for extra in requirements-rpi.txt requirements-gpiochip.txt requirements-apple-home.txt requirements-home-assistant.txt; do
    if [ -f "$SCRIPT_DIR/$extra" ]; then
        sudo cp "$SCRIPT_DIR/$extra" "$RELEASE_DIR/"
    fi
done
sudo cp "$SCRIPT_DIR/VERSION" "$RELEASE_DIR/"
sudo cp "$SCRIPT_DIR/setup.sh" "$RELEASE_DIR/"

# Install example config if none exists
if [ ! -f /etc/bluesignal/config.yaml ]; then
    sudo cp "$SCRIPT_DIR/config/config.yaml.example" /etc/bluesignal/config.yaml
    echo "  Installed default config to /etc/bluesignal/config.yaml"
fi

# Install policies, diagnostics, and the OTA verification public key.
# The live copy of policies.yaml is /etc/bluesignal/policies.yaml — seeded
# once, never overwritten — because the release tree is replaced on every
# upgrade and would take a customer's rules with it. The copy in the release
# tree is only the stock fallback for a unit that has no /etc copy.
sudo cp "$SCRIPT_DIR/config/policies.yaml" "$RELEASE_DIR/config/"
if [ ! -f /etc/bluesignal/policies.yaml ]; then
    sudo cp "$SCRIPT_DIR/config/policies.yaml" /etc/bluesignal/policies.yaml
    echo "  Installed default relay policies to /etc/bluesignal/policies.yaml"
fi
if [ -f "$SCRIPT_DIR/config/ota_public_key.pem" ]; then
    sudo cp "$SCRIPT_DIR/config/ota_public_key.pem" "$RELEASE_DIR/config/"
else
    echo "  WARNING: config/ota_public_key.pem not found — OTA updates will fail"
    echo "           verification until a public key is installed (see docs/ota-runbook.md)."
fi
sudo cp "$SCRIPT_DIR/scripts/diagnostics.sh" "$RELEASE_DIR/scripts/"
sudo chmod +x "$RELEASE_DIR/scripts/diagnostics.sh"
# The root oneshots below (card consumer, setup hotspot, burn-in) run these
# out of /opt/bluesignal/current/scripts/. They were enabled without
# being copied until 2026-10-12, so no carded unit ever consumed its key or
# raised its setup hotspot; tests/test_setup_installs_service_scripts.py pins
# every ExecStart in systemd/ to a copy line here.
for svc_script in wqm1-consume-card.py wqm1-ap-fallback.py wqm1-apfail.py burn-in.sh; do
    sudo cp "$SCRIPT_DIR/scripts/$svc_script" "$RELEASE_DIR/scripts/"
done
# Units the running tree looks up beside itself (netctl._packaged_unit,
# captive_portal.release_unit_path). /etc/systemd/system gets the same
# files below; this copy is what /opt/bluesignal/current/systemd and an
# OTA extract share. Without it the setup AP reports the unit missing.
sudo mkdir -p "$RELEASE_DIR/systemd"
for unit in wqm1-setup-hostapd.service wqm1-setup-dnsmasq.service bluesignal-captive-portal.service bluesignal-wifi-join.service; do
    sudo cp "$SCRIPT_DIR/systemd/$unit" "$RELEASE_DIR/systemd/"
done
if [ -f "$SCRIPT_DIR/scripts/host-pins.py" ]; then
    sudo cp "$SCRIPT_DIR/scripts/host-pins.py" "$RELEASE_DIR/scripts/"
fi

# --- Host pins (Orange Pi): read the five unpublished header pins off the board ---
#
# The published Orange Pi Zero 3W pinout names the function pins; five plain
# GPIO header pins (12, 15, 22, 29, 31 — LORA_RST, relay 3, LED2, ADS ALERT,
# IO6) are not in it, and the firmware refuses to drive a net it cannot
# place. wiringOP's `gpio readall` on the board itself is the source; the
# result lands in /etc/bluesignal/host-pins.yaml, which the firmware reads.
if [ "$IS_OPI" = "1" ]; then
    if command -v gpio >/dev/null 2>&1; then
        if gpio readall > /tmp/wqm1-gpio-readall.txt 2>/dev/null; then
            PYTHONPATH="$RELEASE_DIR/src" sudo -E python3 "$RELEASE_DIR/scripts/host-pins.py" \
                --from-readall /tmp/wqm1-gpio-readall.txt || \
                echo "  WARNING: host pins still unresolved — see docs/platforms.md (the service will refuse to start relays/LEDs/LoRa until they are)"
        else
            echo "  WARNING: 'gpio readall' failed — run it by hand and pipe into scripts/host-pins.py --from-readall -"
        fi
    else
        echo "  WARNING: wiringOP 'gpio' not found — install it (Orange Pi images ship it) and run:"
        echo "           gpio readall | sudo python3 $RELEASE_DIR/scripts/host-pins.py --from-readall -"
    fi
fi

# Flip the current symlink atomically (symlink + rename, never a dead window).
sudo ln -s "$RELEASE_DIR" "$INSTALL_DIR/current.tmp"
sudo mv -T "$INSTALL_DIR/current.tmp" "$CURRENT_LINK"
echo "  current -> $RELEASE_DIR"

# /etc/bluesignal must be writable by the service user, not just readable.
# The service window provisions the device by rewriting config.yaml (AppKey,
# cloud_enabled, api_key). It runs as $INSTALL_USER, so a root-owned
# /etc/bluesignal makes every save fail with a 500 and the provisioning page
# is read-only in practice — which is the one thing it exists to do.
sudo chown -R "$INSTALL_USER:$INSTALL_USER" "$INSTALL_DIR" /var/lib/bluesignal /var/log/bluesignal /etc/bluesignal
sudo chmod 0700 /var/lib/bluesignal

# --- systemd services ---
echo "[6/9] Installing systemd services..."
# Substitute the actual install user into the service files at install time,
# and rewrite the packaged /opt/bluesignal/src paths to the OTA-managed
# /opt/bluesignal/current/src (the repo unit files keep the documented
# defaults; the rewrite happens only here).
sudo sed -e "s/^User=pi$/User=$INSTALL_USER/" \
         -e "s|/opt/bluesignal/src|/opt/bluesignal/current/src|g" \
    "$SCRIPT_DIR/systemd/bluesignal-wqm.service" \
    | sudo tee /etc/systemd/system/bluesignal-wqm.service > /dev/null
sudo sed -e "s/^User=pi$/User=$INSTALL_USER/" \
         -e "s|/opt/bluesignal/src|/opt/bluesignal/current/src|g" \
    "$SCRIPT_DIR/systemd/bluesignal-service-window.service" \
    | sudo tee /etc/systemd/system/bluesignal-service-window.service > /dev/null
# Port 80 captive portal. The unit file already uses /opt/bluesignal/current.
# User= is the only substitution. It binds with CAP_NET_BIND_SERVICE, not as root.
sudo sed -e "s/^User=pi$/User=$INSTALL_USER/" \
    "$SCRIPT_DIR/systemd/bluesignal-captive-portal.service" \
    | sudo tee /etc/systemd/system/bluesignal-captive-portal.service > /dev/null
# The port-80 page's root half: join and rescan, on a local socket only the
# install user can open (install plan §4). Root, so installed verbatim.
sudo cp "$SCRIPT_DIR/systemd/bluesignal-wifi-join.service" /etc/systemd/system/
# OTA agent runs as root (symlink flip + systemctl restart) — install verbatim.
sudo cp "$SCRIPT_DIR/systemd/bluesignal-ota.service" /etc/systemd/system/
if [ -f "$SCRIPT_DIR/systemd/bluesignal-provision.service" ]; then
    sudo cp "$SCRIPT_DIR/systemd/bluesignal-provision.service" /etc/systemd/system/
fi
# Setup access point (root, oneshot after NetworkManager): if no known Wi-Fi
# network associates within the grace period, raise the unit's own WPA2 AP so
# an installer with a phone can reach the Service Window with no site network
# — commissioning plan, PR 4. Never concurrent with a station link.
sudo cp "$SCRIPT_DIR/systemd/bluesignal-ap-fallback.service" /etc/systemd/system/
# While the hotspot is up and idle, retry the saved site network every 5 min
# (router slower than the Pi after a power cut). Never while a phone is on it.
sudo cp "$SCRIPT_DIR/systemd/bluesignal-wifi-retry.service" /etc/systemd/system/
sudo cp "$SCRIPT_DIR/systemd/bluesignal-wifi-retry.timer" /etc/systemd/system/
# Once a minute: a unit on neither its site Wi-Fi nor its own hotspot gets
# the hotspot back (a restore that failed after a join used to strand it).
sudo cp "$SCRIPT_DIR/systemd/bluesignal-hotspot-guard.service" /etc/systemd/system/
sudo cp "$SCRIPT_DIR/systemd/bluesignal-hotspot-guard.timer" /etc/systemd/system/
# Not enabled. OnFailure= of bluesignal-ap-fallback.service starts it.
sudo cp "$SCRIPT_DIR/systemd/wqm1-apfail.service" /etc/systemd/system/
# Setup AP processes. Not enabled: netctl starts and stops them. The distro
# hostapd.service and dnsmasq.service stay masked above.
sudo cp "$SCRIPT_DIR/systemd/wqm1-setup-hostapd.service" /etc/systemd/system/
sudo cp "$SCRIPT_DIR/systemd/wqm1-setup-dnsmasq.service" /etc/systemd/system/
sudo systemctl disable wqm1-setup-hostapd.service wqm1-setup-dnsmasq.service 2>/dev/null || true
# Bench burn-in. Enabled, but the unit does not start unless an empty
# "burnin" file is on the FAT boot partition (ConditionPathExists).
sudo cp "$SCRIPT_DIR/systemd/bluesignal-burnin.service" /etc/systemd/system/
sudo chmod 755 "$RELEASE_DIR/scripts/burn-in.sh"
# Status file on the FAT boot partition. The firmware runs as the install
# user and cannot write /boot/firmware; this script copies one file and
# takes no arguments. The journal drop-in makes journald persistent with a
# small cap — without /var/log/journal, Raspberry Pi OS keeps the journal
# in tmpfs and a power cycle erases the setup-hotspot script's own log.
sudo cp "$SCRIPT_DIR/scripts/wqm1-publish-status.sh" "$RELEASE_DIR/scripts/"
sudo chmod 755 "$RELEASE_DIR/scripts/wqm1-publish-status.sh"
echo "$INSTALL_USER ALL=(root) NOPASSWD: /opt/bluesignal/current/scripts/wqm1-publish-status.sh" \
    | sudo tee /etc/sudoers.d/bluesignal-status > /dev/null
sudo chmod 440 /etc/sudoers.d/bluesignal-status
sudo visudo -cf /etc/sudoers.d/bluesignal-status > /dev/null || sudo rm -f /etc/sudoers.d/bluesignal-status
sudo mkdir -p /etc/systemd/journald.conf.d /var/log/journal
sudo cp "$SCRIPT_DIR/systemd/journald.conf.d/wqm1.conf" /etc/systemd/journald.conf.d/wqm1.conf
# Wi-Fi power save off on the site network (brcmfmac drops the link with it
# on). NetworkManager reads conf.d at start; the golden image boots with it.
sudo install -D -m 644 "$SCRIPT_DIR/config/NetworkManager/conf.d/wqm1-wifi-powersave.conf" \
    /etc/NetworkManager/conf.d/wqm1-wifi-powersave.conf
sudo systemctl try-restart systemd-journald 2>/dev/null || true
# Captive DNS is not an NM shared-mode drop-in. start_ap writes
# /run/wqm1/dnsmasq-ap.conf (wildcard, DHCP 192.168.4.10-254, option 114)
# and wqm1-setup-dnsmasq.service reads it. The port-80 listener is
# bluesignal-captive-portal. A station join stops that dnsmasq.
# First-boot card consumer (root, oneshot before the firmware): moves the
# bench-written bluesignal-cloud.json off the FAT boot partition into
# /etc/bluesignal/config.yaml and deletes it — commissioning plan, PR 3/5.
sudo cp "$SCRIPT_DIR/systemd/bluesignal-card.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable bluesignal-wqm.service
sudo systemctl enable bluesignal-service-window.service
sudo systemctl enable bluesignal-captive-portal.service
sudo systemctl enable bluesignal-wifi-join.service
sudo systemctl enable bluesignal-ota.service
sudo systemctl enable bluesignal-ap-fallback.service
sudo systemctl enable bluesignal-wifi-retry.timer
sudo systemctl enable bluesignal-hotspot-guard.timer
sudo systemctl enable bluesignal-burnin.service
sudo systemctl enable bluesignal-card.service

# The firmware runs unprivileged but must be able to set the system clock
# from GPS on a dark site (src/utils/clock.py). One command, no arguments
# beyond the timestamp, for the service user only.
echo "$INSTALL_USER ALL=(root) NOPASSWD: /usr/bin/date -u -s *" \
    | sudo tee /etc/sudoers.d/bluesignal-clock > /dev/null
sudo chmod 440 /etc/sudoers.d/bluesignal-clock
sudo visudo -cf /etc/sudoers.d/bluesignal-clock > /dev/null || sudo rm -f /etc/sudoers.d/bluesignal-clock
# One-shot first-boot check (prints the provisioning hint to the journal
# until /etc/bluesignal/.provisioned exists). It was copied but never enabled.
sudo systemctl enable bluesignal-provision.service 2>/dev/null || true

# --- Service window + provisioning ---
echo "[7/9] Installing service window and provisioning tools..."

# /var/run is tmpfs and clears on reboot, so install a tmpfiles.d entry
# that recreates /var/run/bluesignal owned by the install user on every boot.
sudo tee /etc/tmpfiles.d/bluesignal.conf > /dev/null <<EOF
d /var/run/bluesignal 0755 $INSTALL_USER $INSTALL_USER -
d /var/lib/bluesignal 0700 $INSTALL_USER $INSTALL_USER -
d /run/wqm1 0755 root root -
EOF
sudo mkdir -p /var/run/bluesignal
if [ -f "$SCRIPT_DIR/scripts/provision.py" ]; then
    sudo cp "$SCRIPT_DIR/scripts/provision.py" "$RELEASE_DIR/scripts/"
fi
if [ -f "$SCRIPT_DIR/scripts/first-boot-check.sh" ]; then
    sudo cp "$SCRIPT_DIR/scripts/first-boot-check.sh" "$RELEASE_DIR/scripts/"
    sudo chmod +x "$RELEASE_DIR/scripts/first-boot-check.sh"
fi
sudo chown -R "$INSTALL_USER:$INSTALL_USER" /var/run/bluesignal "$RELEASE_DIR"

# GPS UART (/dev/serial0) requires dialout group membership.
sudo usermod -aG dialout "$INSTALL_USER"

# --- Restart services onto the new release ---
echo "[8/9] Restarting services..."
sudo systemctl restart bluesignal-wqm.service bluesignal-service-window.service 2>/dev/null \
    || echo "  Services not running yet — start them after configuration (step 6 below)."
sudo systemctl restart bluesignal-ota.service 2>/dev/null || true

echo "[9/9] Setup complete!"
echo ""
echo "Note: $INSTALL_USER was added to the 'dialout' group for GPS UART access."
echo "      A reboot (or re-login) is required for the group change to take effect."
if [ "$IS_OPI" = "1" ]; then
echo ""
echo "Orange Pi Zero 3W — read before the reboot (docs/platforms.md has the detail):"
echo "  * The GPS shares UART0 with U-Boot's console. If the board stops at the"
echo "    U-Boot prompt with the GPS connected, NMEA bytes aborted autoboot: set"
echo "    bootdelay=0 in the U-Boot environment, or power the GPS after boot."
echo "  * Bus nodes to expect after reboot: /dev/i2c-0, /dev/spidev3.0, /dev/ttyS0."
echo "    If a number differs on this image, record it in /etc/bluesignal/host-pins.yaml"
echo "    (i2c_bus / spi_bus / spi_device / gps_port) and restart the service."
fi
echo ""
echo "Next steps:"
echo "  1. Edit config:      sudo nano /etc/bluesignal/config.yaml"
echo "  2. Set LoRaWAN key:  app_key field (from TTN/Chirpstack)"
echo "  3. Review policies:  sudo nano /etc/bluesignal/policies.yaml"
echo "  4. Reboot:           sudo reboot"
echo "  5. Run diagnostics:  sudo bash /opt/bluesignal/current/scripts/diagnostics.sh"
echo "  6. Start service:    sudo systemctl start bluesignal-wqm"
echo "  7. View logs:        journalctl -u bluesignal-wqm -f"
echo ""
echo "Service Window:"
echo "  Bench access:        ssh -L 8080:127.0.0.1:8080 $INSTALL_USER@$(hostname).local"
echo "                       then open http://localhost:8080"
echo "  Local page:          hotspot setup only; owners use BlueSignal Cloud. There is no PIN."
echo ""
echo "Provisioning:"
echo "  CLI wizard:          sudo python3 /opt/bluesignal/current/scripts/provision.py"
echo "  Web wizard:          http://localhost:8080/provision (through the bench tunnel)"
echo ""
echo "OTA updates:"
echo "  Layout:              releases in $INSTALL_DIR/releases/, active = $CURRENT_LINK"
echo "  Agent logs:          journalctl -u bluesignal-ota -f"
echo "  Runbook:             docs/ota-runbook.md"
