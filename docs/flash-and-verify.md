# Flash and verify — installer checklist

For a customer install from a card already built from this repo's image
(GitHub **Actions → Card image**). One card, one phone, no SSH.

The older "flash Raspberry Pi OS and run `setup.sh`" path is
[install-day-runbook.md](install-day-runbook.md) §1. Do not mix the two:
Imager customisation on a card image writes Wi-Fi over the setup network.

Writing the card is [flash-a-card.md](flash-a-card.md). This page is what
to prove after that, before you leave the site. The bench script with
expected result and recovery at each step is
[bench-flash-go-no-go.md](bench-flash-go-no-go.md).

The WQM-1 is designed to connect with water-from-air and rainwater
systems. It reports readings. It does not control those systems.

Never target or change the live field unit `BS-WQM1-0000a92e4e7d`.

## 1. Write the card

1. Download the `wqm1-pi-zero-<commit>.img.xz` (Zero W, Zero 2 W, Pi 3, Pi 4) or
   `wqm1-pi-5-<commit>.img.xz` (Pi 5) from the newest green **Card image**
   run on the branch you were told to use. Master is the shipping branch.
2. Raspberry Pi Imager → **Use custom** → that `.img.xz`.
3. When Imager offers OS customisation (hostname, user, Wi-Fi), choose
   **No**. Customisation is the usual reason the setup network never
   appears.
4. Wait for **Write Successful**. Do not pull the card while it says
   *Verifying*.

Optional: put the card back, `cat /Volumes/bootfs/wqm1-card.txt`, and
eject. That file is the label: firmware version, commit, setup network
name.

## 2. First boot

1. Card into the Pi. A Zero sits on the HAT; a Pi 3 or Pi 4 connects to
   P2 with a straight 40-pin cable, pin 1 to pin 1 at both ends
   ([raspberry-pi.md](raspberry-pi.md)). Power from the 24 V screw terminal,
   or from the Pi's own port on the bench. **Never both at once.**
2. A Pi Zero W can take up to 10 minutes the first time (file system
   grow, keys, firmware on one slow core).
3. The green light on the Pi stops blinking once Linux starts.
   `config.txt` turns it off. A light that is not blinking does not mean
   the card is unread.
4. On the phone, join the open network named on the card label
   (**BlueSignal Setup XXXX**, last 4 of the Unit ID). No password.

If the network is missing after 10 minutes, power off, read
`/Volumes/bootfs/wqm1-status.txt`, and use the table in
[flash-a-card.md](flash-a-card.md) §6.

## 3. Commission on the phone

1. The Wi-Fi page should open by itself (captive portal). If it does not,
   open `http://192.168.4.1/setup/`.
2. There is no PIN. The page sets only this unit's Wi-Fi; the probes are
   confirmed in Cloud in §4.
3. Pick the site Wi-Fi, type the password, tap **Connect**. The page shows
   "Connecting to …" and the setup network drops. That is expected.
4. Success: the setup network stays gone. Failure: it comes back within
   five minutes, usually within one. Join it again and the page says which
   check failed (password, not found, no address, no internet, sign-in
   page, or the router blocking new devices). The full list is in
   [installer-mistakes.md](installer-mistakes.md), *After you tap Connect*.

A join is success only when `wlan0` is on that SSID, has a real IPv4
lease (not `169.254.x`), and the unit reached BlueSignal over HTTPS.

## 4. Add Device and first reading

1. On the post-Connect sheet, **Copy Cloud link**. On
   the home Wi-Fi, paste the copied URL in the browser and tap **Add
   Device**
   (`https://cloud.bluesignal.xyz/cloud/commissioning/new?register=<Unit ID>`).
   If the URL was missed, `http://wqm1-xxxx.local:8080/status` or
   `http://<lan-ip>:8080/status`.
2. On the unit's page in Cloud, tick the probes that are actually fitted.
3. Wait one sample interval (default 60 s) for the first
   reading. pH, TDS, turbidity and temperature appear once those probes
   are fitted and the HAT is on 24 V. USB-C on the Pi alone will not
   power the analog rails.
4. If Cloud is empty, pull the card and read `wqm1-status.txt`:

| Line | Meaning |
|---|---|
| `station: ok <ip>` | The unit joined the site Wi-Fi. Cloud Add Device or the ingest URL is the next check. |
| `station: fail: …` | The last join did not hold. `join_1:` gives the reason and NetworkManager's own words. Repeat §3. |
| `hotspot: up` | Still on the setup network. Join did not finish. |
| `hotspot: down` | On neither network. The unit raises the setup network again within a few minutes by itself; if it never does, send `wqm1-status.txt` and `wqm1-apfail.txt`. |
| `COMMISSION: READY` | First-boot checks passed. Look at Cloud and the journal. |

On a bench with SSH (optional): `journalctl -u bluesignal-wqm -n 80`
should show `All subsystems initialised` and a `Stored id=` line. A
pending-command poll that finds nothing, or a Cloud that is unreachable,
must not stop that line.

## 5. Before you leave

- [ ] Setup network is gone; the unit is on the site Wi-Fi.
- [ ] Cloud shows the unit added and at least one reading.
- [ ] No `power: undervoltage seen` on `wqm1-status.txt`.
- [ ] The owner knows the unit is on their Cloud account and that the
      setup network is only for first install, not daily use.

OTA stays on hold. Do not target this unit with a firmware release
until a board has passed the bench test and the Captain has approved it
([ota-hold.md](ota-hold.md)).
