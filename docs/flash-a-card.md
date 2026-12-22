# Flash a WQM-1 card

One file, one app. GitHub builds the card image, and Raspberry Pi Imager
writes it and checks the write. No `dd`, no disk numbers.

## 1. Which file

| Board | File |
|---|---|
| Raspberry Pi Zero W | `wqm1-pi-zero-<commit>.img.xz` |
| Raspberry Pi Zero 2 W | the same `wqm1-pi-zero-<commit>.img.xz` |
| Raspberry Pi 3B, 3B+ | the same `wqm1-pi-zero-<commit>.img.xz` |
| Raspberry Pi 4B | the same `wqm1-pi-zero-<commit>.img.xz` |
| Raspberry Pi 5 | `wqm1-pi-5-<commit>.img.xz` |

The Pi Zero file is 32-bit. It is the only card a Zero W can run, and a
Zero 2 W, Pi 3 and Pi 4 run it too, so one file covers every bench board
but the Pi 5. Its name says "pi-zero" for history; the card label's *Boots*
line lists the boards. A Zero W given the Pi 5 file does not boot. Every
build checks that the card holds the boot files for each board it names.

## 2. Get the file

From GitHub, in the wqm-1 repo:

1. **Actions → Card image.**
2. Open the newest green run for the branch you want. If there is none, click
   **Run workflow**, pick the branch, leave *arch* on `armhf`, and click
   **Run workflow**. A build takes about ten minutes, most of it installing
   the firmware on an emulated Pi.
3. Under **Artifacts**, download `wqm1-pi-zero-<commit>`. Safari unzips it into
   a folder with three files:
   - `wqm1-pi-zero-<commit>.img.xz`: the card. Don't unzip it; Imager reads it as is.
   - `wqm1-pi-zero-<commit>.img.xz.sha256`: its checksum.
   - `wqm1-pi-zero-<commit>.txt`: what is on the card (the same text is written
     onto the card).

If the run was published, the same `.img.xz` is also under
**Releases → card-&lt;commit&gt;**, as a direct download.

The run's summary page prints the firmware version, the commit, the boards it
boots and the setup network name, so you can tell which build you have before
downloading it.

## 3. Write it with Raspberry Pi Imager

Install Raspberry Pi Imager from raspberrypi.com/software if the Mac doesn't
have it.

1. Put the microSD card in the Mac (16 GB is what we use).
2. **Choose Device:** the board you have. **Raspberry Pi 4** and
   **Raspberry Pi Zero 2 W** both take this same `wqm1-pi-zero-<commit>.img.xz`
   file (so do a Zero W and a Pi 3). Pick the board in the list, then use that
   one file. A Pi 5 is the other file, `wqm1-pi-5-<commit>.img.xz`.
3. **Choose OS:** scroll to the bottom, pick **Use custom**, and select the
   `.img.xz`.
4. **Choose Storage:** the SD card. Check the size so it isn't another disk.
5. **Next.** When Imager offers OS customisation (hostname, user, Wi-Fi), choose
   **No**, or skip every step. Customisation writes its own Wi-Fi and user over
   the card's setup files. The unit would then join that Wi-Fi instead of
   raising its setup network, and the card would carry a password. **No** is
   required for both a Pi 4 and a Zero 2 W.
6. Confirm the erase. Imager writes the card, then reads it back to verify it.
   Wait for **Write Successful**. Don't pull the card while it says
   *Verifying*. Imager ejects the card when it's done.

## 4. Check the card (10 seconds, optional)

Put the card back in the Mac. It mounts as `bootfs`.

```bash
cat /Volumes/bootfs/wqm1-card.txt
```

It shows the firmware version and commit, the boards the card boots, and the
setup network name. For a bench burn-in, add the flag, leave the card's folder,
and eject:

```bash
touch /Volumes/bootfs/burnin && cd ~ && diskutil eject /Volumes/bootfs
```

## 5. First boot

1. Card into the Pi. A Zero or Zero 2 W sits on the HAT. A Pi 3 or Pi 4
   connects to P2 with a straight 40-pin cable, pin 1 to pin 1 at both ends
   ([raspberry-pi.md](raspberry-pi.md), *The 40-pin cable*). Power it from the
   24 V screw terminal, or from the Pi's own power port on the bench. **Never
   both at once.**

   A new Pi, or one you are not sure of: boot it once on its own, with nothing
   on the header, from a known-good supply (5 V 3 A USB-C for a Pi 4, 5 V
   2.5 A micro-USB for a Pi 3). The green light flickers within a few seconds
   if the Pi is reading the card. Then cable it to the WQM-1.
2. Give a Pi Zero W up to 10 minutes on its first boot (a Pi 3 or Pi 4 is
   faster). It grows the file
   system, makes its keys, and starts the firmware on one slow core.
3. The green light on the Pi stops blinking once Linux starts. `config.txt`
   turns it off. A light that isn't blinking does not mean the card isn't
   being read.
4. The setup network appears on your phone: **BlueSignal Setup XXXX**.
   Open, no password. `XXXX` is the last 4 characters of the Unit ID
   (uppercase hex of the Pi serial), so two units powered on at the same
   site do not share a name. The *Setup network* line on the card label
   says the same pattern.

## 5b. Phone: Wi-Fi, Copy Cloud link, Cloud

The Wi-Fi page should open by itself (captive portal on port 80). If it
does not, stay on **BlueSignal Setup** and open
`http://192.168.4.1/setup/`.

1. **Pre-Connect.** Pick the site Wi-Fi, paste or type the password, tap
   **Connect**. That screen is Wi-Fi only. Do not copy the Unit ID yet —
   a password already on the clipboard would be overwritten. No QR, no
   Cloud button.
2. **Post-Connect.** The same sheet stays on screen while the hotspot
   drops: spinner + **Connecting to &lt;SSID&gt;**, then the Unit ID with
   **Copy Cloud link**. Copy the Cloud URL *now*. The
   sheet cannot open Cloud while the phone is on BlueSignal Setup.
3. **Cloud.** Once the phone is back on the site Wi-Fi, paste the
   copied URL in the browser
   (`https://cloud.bluesignal.xyz/cloud/commissioning/new?register=<Unit ID>`)
   and tap **Add Device**. The unit then applies the LoRaWAN AppKey
   Cloud minted — no `/lora` form.
4. **On the LAN later.** `http://wqm1-xxxx.local:8080/status` (last four
   of the Unit ID) or `http://<lan-ip>:8080/status`. Read-only identity;
   **Add in BlueSignal Cloud** uses the same Add Device URL.

A failed join brings **BlueSignal Setup** back within about a minute.
Rejoin it; the page already says which check failed. The longer installer
checklist is [flash-and-verify.md](flash-and-verify.md). Phone screens:
[site-flow-v2.md](site-flow-v2.md).

## 5c. Bench: one Pi, several site cards

Field units keep the Unit ID from the Pi hardware serial
(`BS-WQM1-<12-hex>`). Swapping the SD card in a customer Pi does not
change that id.

On the bench, one Pi and several cards can stand in for several Cloud
units at once. Open **Bench / Testing** on the setup page:

1. **New bench unit ID** writes a unique `BS-WQM1-<12-hex>` onto that
   card, rotates the identity key, and updates the Unit ID, DevEUI,
   Copy Cloud link, and setup Wi-Fi name (`BlueSignal Setup XXXX`).
2. **Reset to hardware serial** clears the override so the card is
   again the Pi it is sitting in.

The override lives on the card (`/var/lib/bluesignal/wqm1-unit-id.txt`,
or drop `wqm1-unit-id.txt` onto the boot partition before first boot).
Put the card back in later and it comes online as that same Cloud unit
— no unlink. Field installs leave **Bench / Testing** closed.

## 6. No setup network after 10 minutes

Power the Pi off, put the card in the Mac, and read what the Pi wrote:

```bash
cat /Volumes/bootfs/wqm1-status.txt
```

| What you see | What it means | Do this |
|---|---|---|
| No `wqm1-status.txt` | The Pi never started Linux from this card. | Write it again with Imager, which verifies the write. Check it's the `wqm1-pi-zero` file for a Zero W. Try a second card and a known-good power supply. |
| `BOOT: stage=boot` and little else | Linux started, but the firmware didn't get far. | Paste the file to the firmware team. |
| `hotspot: failed: <reason>` | The radio couldn't raise the setup network. | Paste the file. |
| `hotspot: down`, `station: fail: …` | A join failed and the setup network didn't come back yet. The unit keeps trying to raise it by itself. | Power it on again and wait five minutes. Still missing: paste `wqm1-status.txt` and `wqm1-apfail.txt`. |
| `wqm1-apfail.txt` next to it | The setup network would not come back. It holds hostapd's and NetworkManager's last lines. | Paste both files. |
| `join_1: <time> <network> <reason> - <words>` | The last joins, newest first, with NetworkManager's own words. | Read the reason; the fix is in [installer-mistakes.md](installer-mistakes.md). |
| `COMMISSION: FAIL: adc faulted` | The analog board did not answer. | Expected on a bench Pi with no HAT, or a HAT with no 24 V. On a full unit: reseat the HAT and power it from 24 V. |
| `station: ok <ip>` | The unit joined a Wi-Fi saved on the card, so it doesn't raise the setup network. | The card was customised in Imager. Write it again and choose **No** to customisation. |
| `power: undervoltage seen` | Weak supply or cable. | Use a better supply and a short cable. |
| `COMMISSION: READY` | The unit is fine. | Look for **BlueSignal Setup XXXX** again (last 4 of the Unit ID), and give the phone a minute to rescan. |

## 7. Phone and LAN (after the card has booted)

| What you see | Do this |
|---|---|
| Joined **BlueSignal Setup**, but no Wi-Fi page | Turn mobile data off. Stay on that network. Open `http://192.168.4.1/setup/` (not `:8080`). |
| Wrong Wi-Fi password, or the join fails | Wait. **BlueSignal Setup** comes back within about a minute. Rejoin it. The page names the failure (password, not found, no address, no internet). Fix that and tap **Connect** again. |
| Need the Unit ID after the phone left the setup network | On the home Wi-Fi, open `http://wqm1-xxxx.local:8080/status` (last four of the Unit ID) or `http://<lan-ip>:8080/status`. Copy ID there, then **Add in BlueSignal Cloud**. |
| Setup network never appears | Section 6 above (`wqm1-status.txt`). The usual cause is Imager OS customisation — write the card again and choose **No**. |

## For people building cards

`.github/workflows/card-image.yml` runs `tools/golden/build-golden.sh` on a
GitHub runner. `tools/golden/card-label.py` writes `wqm1-card.txt`, and
`tools/golden/card.sh check` refuses to upload a card that:

- is missing a kernel or boot file for its boards;
- has a `root=` that doesn't match the card's own partition;
- carries Wi-Fi, a password, a burn-in flag or an SSH flag;
- has already booted once.

The base images and their checksums are in `tools/golden/base-images.txt`;
`tools/golden/MANIFEST.md` has the details.
