# Install-day runbook — one WQM-1, bench to commissioned

Written for a single-operator install: bench prep the evening before, drive out,
commission on site, leave with the unit reporting. Reconciled against the code in
this repo as of 2026-08-18 — where a step differs from the printed installer
manual, the code is right and the manual defect is named in §6.

Companions: [`flash-and-verify.md`](flash-and-verify.md) (customer card
from this repo's image; do not use Imager customisation on that card),
[`getting-started.md`](getting-started.md)
(first install from scratch), [`installer-mistakes.md`](installer-mistakes.md)
(the things that send an installer back to the truck: 2.4 GHz only, weak
signal, the phone on mobile data, enterprise / WPA3 / sign-in Wi-Fi, the
password, and what the page says after Connect), [`ota-runbook.md`](ota-runbook.md) §7 (field
bootstrap), `marketplace/docs/operations/device-reflash-runbook.md`
(taking a unit back to zero).

§1 below is the older "flash Raspberry Pi OS and run `setup.sh`" path. A
card already built by **Actions → Card image** uses
[`flash-and-verify.md`](flash-and-verify.md) instead. The current card flow
is captive handoff → **Copy Cloud link** → Cloud **Add Device**; sections
1.4–1.5 below describe the older manual claim/key-paste path.

**Fill in before you go:**

| | |
|---|---|
| Site / customer | |
| Device id | `BS-WQM1-` + last 12 hex of the Pi serial |
| Uplink | Wi-Fi + cloud ☐ · LoRaWAN ☐ · both ☐ |
| Probes actually fitted | pH ☐ TDS ☐ Turbidity ☐ Temp ☐ RS485 ☐ |
| Relays wired to anything | no ☐ yes ☐ → what: |
| Site Wi-Fi SSID / password | (needed at flash time — see T6) |

---

## 0. Decide which software stack goes on the unit — first, not on site

Two different stacks exist in the tree and they are not compatible:

| Stack | Service(s) | Config | Where it's documented |
|---|---|---|---|
| **v2 firmware (this repo)** | `bluesignal-wqm`, `bluesignal-ota`, `bluesignal-service-window` | `/etc/bluesignal/config.yaml` | this repo |
| Legacy standalone scripts | `wqm1-sensor-read`, `wqm1-relay` | `/etc/bluesignal/wqm1.env` | `marketplace/docs/operations/wqm1-pi-setup.md` |

Units #1 and #2 were commissioned on the legacy stack. **Use the v2 firmware for
this install** — it is the only one with the guided Service Window wizard, signed
OTA, remote reboot, drift detection and per-probe fitment. Everything below
assumes it. `setup.sh` migrates a legacy flat install automatically
(`/opt/bluesignal/src` → `releases/legacy-1.1.0/` + `current` symlink), so a
re-used Pi is fine.

---

## 1. Bench prep (do this tonight, not in a field)

### 1.1 Flash the card

Raspberry Pi Imager → Pi Zero 2W → Raspberry Pi OS Lite (64-bit). In **Edit
Settings**:

| Setting | Value | Why it matters |
|---|---|---|
| Hostname | `wqmbench` | every command here addresses `wqmbench.local`. Never `wqm1`: the field unit answers to that on the shop network (2026-10-07) |
| Username | `pi` | `setup.sh` adapts to any user, but the commands below assume `pi@` |
| Wireless LAN | **the site's SSID + password + country** | see T6 — this is the only chance to set it |
| SSH | enabled, password auth | break-glass access |

Re-using a card? Clear the stale host key or SSH shows a mismatch instead of a
prompt: `ssh-keygen -R wqmbench.local`

### 1.2 Install the firmware

```bash
ssh pi@wqmbench.local
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/bluesignal-xyz/wqm-1.git
cd wqm-1 && sudo bash setup.sh
sudo reboot                     # the boot-config overlays need it
```

### 1.3 Prove the hardware on the bench

```bash
sudo bash /opt/bluesignal/current/scripts/diagnostics.sh
```

Every line **PASS** except the LoRaWAN AppKey warning (expected until §1.4) and
GPS, which may warn indoors — take the unit near a window or accept it and
re-check on site. Any **FAIL** is a bench problem: fix it here, where you have
tools, not at the well.

### 1.4 Claim the device in the cloud — the one irreversible step

`POST /v2/devices/claim` mints **both** secrets and **returns them exactly once.
They are not retrievable afterwards.** Losing them means unclaiming and
re-claiming.

Easiest path for a card image: [`flash-and-verify.md`](flash-and-verify.md)
— the unit registers itself and appears in Cloud **Add Device** (with a
manual Unit ID fallback). For the older manual install, open
`cloud.bluesignal.xyz/cloud/commissioning/new`, enter the Unit ID, and add
it; the unit still registers itself. No installer key paste is needed on
the current path. Command-line alternative:
`marketplace/scripts/commission-device.cjs --pi-serial <16hex> …`
(dry-run first, then `--commit`).

Capture and store all three before closing the page:

- `api_key` — the HTTP ingest key, bound to this device id
- `app_key` + `join_eui` — LoRaWAN OTAA credentials
- `ttn_configured` / `ttn_registered` — **read these two.** See T2.

### 1.5 Walk the Service Window wizard as far as the bench allows

Power the unit and open an SSH tunnel to it:
`ssh -L 8080:127.0.0.1:8080 pi@wqmbench.local`, then `http://localhost:8080`.
The Service Window answers nobody on the network. Until setup completes the
unit serves only the wizard:

`welcome → identity → sensors → network → cloud → done`

On the bench do **identity** (screenshot the QR for your install
records). On a current card the unit registers itself once it has a
link, and Cloud delivers the LoRaWAN credentials on its next register,
heartbeat, or command poll — no key paste. The wizard's **cloud** key
field is a legacy bench/dev override only. Leave **network**, **sensors**
and **done** for site, where the readings and the signal are real.

### 1.6 Prove one reading lands before you drive

Confirm the device appears on its cloud device page and its first reading
arrives. A unit shows `offline` until the first reading lands, then flips itself
online — that is by design, not a fault. **If nothing lands on the bench, nothing
will land at the site.**

### 1.7 Pack

Unit + Pi + HAT (seated), 24 V DC supply and the screw-terminal leads, USB-C 5 V
supply as the bench/debug fallback, LoRa (U.FL) and GPS (SMA) antennas, spare
flashed SD card, laptop with SSH, phone for the Service Window, pH 7.00 buffer +
pH 4.00 or 10.00, distilled water for rinsing, RS485→USB adapter and probe leads
if RS485 is fitted, and the claim secrets somewhere you can read them offline.

---

### 1.8 Flow meter bucket test (2.3.0, AWG sites)

The acceptance criterion for a fitted flow meter — and for firmware 2.3.0 on a
canary — is **a 5-gallon bucket test reading within ±5 % on `flow_total_gal`,
with the total non-decreasing across every sample for 24 h including one
reboot.** Not `otaStatus: success`; the number.

1. Declare the meter (`flow_pulse_enabled: true` on the Sensors step, or the
   RS485 page for a clamp-on meter). Restart the service.
2. Note `flow_total_gal` on the Cloud device page (or the Service Window
   readings table).
3. Run exactly 5.0 gal through the meter into a marked bucket.
4. Read the total again. Pulse meter: the K-factor is
   `pulses ÷ gallons` — set it with `CalibrationManager.calibrate_flow(5.0, pulses)`
   (the Service Window calibration page exposes it) and re-run once; the
   second reading must land within ±5 %. Clamp-on meter: there is no K-factor
   to set — a miss means the register map or the unit/multiplier registers
   (`src/sensors/flow.py FLOW_METER_MODELS`), not the plumbing.
5. Reboot the unit. The total must come back where it was — a total that
   restarts from zero is a persistence fault (`meta.flow_pulse_count`), and the
   cloud will have recorded a counter reset on the device.

## 2. On site

Read [`installer-mistakes.md`](installer-mistakes.md) before the first
join of the day. The setup page repeats the short version.

1. **Mount and wire first, power second.** 24 V DC to the screw terminal is the
   production source; the USB-C supply is for debug only, powers neither the
   analog chain nor the relays, and must never be connected while the 24 V
   supply is.
2. **Wizard → network**, at the final mounting position with the enclosure as it
   will actually sit. This step exists because a unit that associates fine with
   the lid open can drop when it closes, and that failure is invisible until the
   next day.
3. **Wizard → cloud** if not done on the bench.
4. **Wizard → sensors.** Tick only the probes physically fitted. **An unticked
   box is a real declaration of "not fitted"** and is what stops a bare board
   publishing a plausible-looking pH. Leave *ORP (analog)* unticked — see T3.
5. **Wizard → done.** Work the go/no-go checklist; finishing restarts monitoring
   with everything applied.
6. **Calibrate pH** if fitted: rinse in distilled water, stabilize in 7.00, rinse,
   stabilize in 4.00 or 10.00, verify 6.95–7.05 back in 7.00.
7. **RS485 probes**, if any: connect **one at a time** — Service Window → RS485
   Sensors → Add a new probe. Red = +12 V rail, black = ground, yellow = A,
   green/white = B. USB carries data only. A/B must never touch the power wires;
   that kills the probe's transceiver permanently.
8. **Relays**: leave automation inert unless this site is actually dosing. See T5.

---

## 3. Go / no-go before you leave the site

- [ ] `diagnostics.sh` — zero FAIL
- [ ] Heartbeat LED (LED 1) blinking at 1 Hz
- [ ] Every declared probe reading a plausible value; nothing declared that isn't fitted
- [ ] `journalctl -u bluesignal-wqm` shows `Stored id=` lines — **not** `No probes declared fitted`. See T11.
- [ ] A reading visible on the device page in the cloud, timestamped in the last few minutes
- [ ] Wi-Fi signal checked **with the enclosure closed**
- [ ] GPS fix acquired (LED 3), or knowingly accepted as unavailable
- [ ] LoRa joined — or knowingly accepted as not joining, per T2
- [ ] Setup finished: the unit is on the site network (or recorded as LTE /
      no-network) and Cloud shows a recent reading. There is no PIN to replace.
- [ ] Relays confirmed inert, or confirmed clicking on the correct channel
- [ ] Device id, DevEUI and the identity QR recorded for the install record
- [ ] `journalctl -u bluesignal-ota -f` shows the agent polling, and
      `devices/{id}/otaLastCheckAt` is moving — this is what makes SSH
      break-glass instead of load-bearing

---

## 4. If it goes wrong

| Symptom | First move |
|---|---|
| `i2cdetect` finds nothing | HAT seating. Then `sudo modprobe i2c-dev`, then check `dtparam=i2c_arm=on` and reboot |
| No DS18B20 | `dtoverlay=w1-gpio,gpiopin=4` in config.txt, wiring to GPIO 4, reboot |
| GPS silent | `enable_uart=1` + `dtoverlay=disable-bt`; cold start outdoors takes minutes; if bytes are garbled try `gps_baud: 38400` |
| GPS permission denied | `sudo usermod -aG dialout $USER` + reboot |
| Service won't start | `journalctl -u bluesignal-wqm -e` — usually YAML syntax in `/etc/bluesignal/config.yaml` |
| Cloud key rejected | Re-check on the wizard's Finish step; the probe is read-only and says which of key/network failed |
| SSH dead | The Service Window is reachable only through SSH now, so its Reboot button cannot help. Send **Restart** from BlueSignal Cloud (restarts the firmware, not the host) or power-cycle the unit |
| Nothing works and light is fading | Swap in the spare SD card, re-run §1.2, re-use the **same** claim secrets — the device id derives from the Pi's CPU serial and does not change on re-flash |

---

## 5. After the install

SSH is break-glass from here. All routine firmware change goes over signed OTA
(`ota-runbook.md`) — an unsigned SSH change is invisible to the audit trail and
gets clobbered by the next release anyway.

---

## 6. Known traps

**T1 — the claim secrets are shown once.** `api_key`, `app_key` and `join_eui`
come back from a single `POST /v2/devices/claim` response and are never
retrievable. Capture them before you close the page (§1.4).

**T2 — a claim does not register the unit on TTN, so LoRa will not join.**
`functions/v2/devices.js` registers the device on The Things Network only when
`TTN_APP_ID`, `TTN_API_KEY` and `BLUESIGNAL_APP_EUI` exist in the Cloud Functions
runtime. None of the three is written to `functions/.env` by the deploy
workflow's "Write functions runtime env" step, and none is declared as a function
secret — the same shape of gap that left `STRIPE_SECRET_KEY` unset for months.
The claim response tells you the truth: `ttn_configured: false` means the server
is missing those variables, **not** that the unit is faulty. If this site needs
LoRa, register the DevEUI + AppKey by hand in the TTN console before you leave,
or plan on Wi-Fi + cloud for now.

**T3 — there is no analog ORP on Fin_3.** `config/pinmap.yaml` has AIN3 as spare
(`PH_INN`); the BNC front end is pH only. ORP comes from the optional RS485
digital probe. Leave "ORP (analog)" unticked in the wizard. **The installer
manual on the public site (Rev G) still shows ORP as a selectable mode on the pH
BNC** — a known defect awaiting Rev H. The correction is already written up as
item A.5 of [`manual-errata-revD9.md`](manual-errata-revD9.md); the Rev H brief
itself is not in this branch. If the customer reads that page, correct it in
person.

**T4 — version labels.** `VERSION` and `pyproject.toml` are `2.4.0`.
`getting-started.md` still labels some features "v2.2+" / "v2.3+" as
roadmap labels that were never cut. Read the feature list, not the label —
and nothing needs fixing on the unit.

**T5 — relay automation ships inert and should stay that way.** `manual.override:
true` in `config/policies.yaml` holds all four relays off regardless of rules. The
rules in `config.yaml.example` are editable examples, not fixed functions. Enable
only after the driving probes are seated, reading in range, and calibrated.

**T6 — Wi-Fi can be changed after install.** A commissioned unit can be
sent a Cloud `wifi_setup` command: it opens **BlueSignal Setup XXXX** for
10 minutes, you join it and enter the new site network. A unit with no
saved working network also raises **BlueSignal Setup XXXX** by itself. No
reflash is needed.

**T7 — GPS baud, and the port the console steals.** The default is now 38400,
matching the module fitted on every WQM-1; it was 9600, and a mismatch inits
cleanly while never producing a fix. The subtler half: `/dev/serial0` must be
`root:dialout 0660`. If the kernel keeps the UART as a console it stays
`root:tty 0600`, the firmware fails every open with EACCES, and — because it
works on the first boot after imaging and fails on every restart after — a unit
reports a healthy GPS until something restarts it. `diagnostics.sh` now tests
both as the service's own user.

**T8 — every RS485 probe ships at Modbus address 1.** Connect and add them one at
a time or they collide.

**T9 — the cloud always acks a relay command as `done`.** It cannot tell whether
the relay physically moved. The only confirmation is listening for the click at
the unit. Our boards are active-low.

**T10 — a re-flash does not give you a new device.** The device id derives from
the Pi's CPU serial, so a re-flashed unit re-attaches to the old record, readings
and alerts. To genuinely start over, purge first —
`marketplace/scripts/purge-device.cjs`, dry-run then `--apply`.

**T11 — a unit that records nothing looks exactly like a healthy one.** The
fitment declaration is what decides whether a probe is sampled at all, and an
undeclared probe is silently not read. Get it wrong and the unit heartbeats,
passes diagnostics, reports uptime, disk, CPU and link quality, and stores no
water data at all — while the cloud device page keeps showing whatever it last
received, with green sensor cards, for as long as you leave it. A field unit ran
that way for fifteen days: 249 readings stored, 13,938 rejected by the cloud and
marked permanently failed. Since 2.1.0 the firmware refuses to manufacture the
empty rows and says `No probes declared fitted` in the journal instead, but the
declaration is still yours to get right. **Before you leave, confirm the journal
shows `Stored id=` lines carrying real values** — a green dashboard is not
evidence.

`diagnostics.sh` now reads the buffer directly and prints a `Buffer:` line —
synced / pending / permanently rejected. Anything over 100 rejected is a FAIL,
because `failed_permanent` is terminal: those rows are never retried and the
measurements are gone. Read that line on every visit. The sync warning in the
journal also carries the running total now (`… (15409 total rejected on this
unit)`), so a single log line distinguishes a blip from sixteen days of loss.

**T12 — a diagnostic run as root proves nothing about a service that isn't.**
Every bus check now tests access as the firmware's own systemd user, not as
root. This is the fault that cost the longest on 2026-08-19: `/dev/serial0` was
`root:tty 0600` because the kernel still held the UART as a console, so the
firmware failed every open with EACCES while a root-run diagnostic reported a
mild warning. It works on the first boot after imaging and fails on every
restart after, which is the worst possible shape for a fault. The same check now
covers `/dev/i2c-1` and `/dev/spidev0.0` — a read-only I²C node fails an ADS1115
conversion exactly like a missing chip, and presents as a sensor fault.

**T13 — a buffer that is draining is not a buffer that will clear.** The unit
uploads 50 rows per sync (every 300 s by default) and stores one row every 60 s.
A link that is up only 10 % of the time therefore drains at exactly the rate it
fills — 50 rows per 300 s against one row per 60 s — and a backlog never clears;
at `sensor_read_fast_s` it grows. The status page and the finish screen now show
**Waiting to upload** (rows pending, not rows stored — `get_reading_count` was
the total ever written and said nothing about what had left the unit). Read that
number on every visit to a marginal-signal site; if it is not falling between
visits, the link is not good enough and the answer is the LTE option or a better
antenna position, not patience. At the default cadence 100,000 rows is ~69 days,
so a dark site is safe for two months; it is the *partially* connected site that
silently falls behind.

**T14 — the unit raises its own Wi-Fi when it cannot find yours.** A unit with
no site network saved raises **BlueSignal Setup XXXX** (open, no password, last 4 of the Unit ID) as soon as
its radio is up; one with a site network saved tries it for 90 s first. The
phone's captive sheet opens the Wi-Fi page at `http://192.168.4.1/setup/` (port
80). That page sets only Wi-Fi; port 8080 answers nothing on the setup network.
That is how you reach a unit whose saved network does not exist at this site,
and how service reaches it next year. Joining from that page turns the setup
network off for the join; a failed join brings it back within five minutes with
the reason. A unit that later loses both networks raises it again by itself:
within about a minute with nothing saved, after five minutes with a site network
saved (a router reboot gets that long to come back). While no phone is on the
setup network, the saved network is retried every five minutes. After the unit
joins the site network, the local pages answer nobody on that network; use
BlueSignal Cloud, or an SSH tunnel (`ssh -L 8080:127.0.0.1:8080 pi@<unit-ip>`,
then `http://localhost:8080`) for bench work. Probes are confirmed in Cloud on
the unit's page.
