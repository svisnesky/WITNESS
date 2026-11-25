# WITNESS wake relay (Mac mini)

Lets one NFC tap wake the gaming PC and start the session. The PC can't wake
itself, and Tailscale doesn't carry the Wake-on-LAN broadcast, so an
always-on Mac on the same home network does it: the tag calls the Mac, the
Mac wakes the PC, waits for WITNESS to answer, then passes the tap on.

Off by default. Standard library Python only: the Mac's own `python3` runs
it with nothing to install (macOS may offer to install the Command Line
Tools the first time; that's Apple's, and free).

## What it does

- `POST /launch?game=marathon`: if the PC's WITNESS answers, pass the tap
  straight on. If not, send the magic packet, wait for WITNESS on the PC
  (up to `wake_timeout`, default 120 s), then pass it on. The phone gets the
  PC's one-line summary, e.g. `PC woke up. MARATHON: recording.`
- `POST /wake`: wake only.
- `GET /health`: `{"ok": true}` when the Mac is reachable.

Replies: `200` done, `202` the PC is still booting after
`reply_wait_seconds` (the relay keeps going and launches when it answers),
`401` bad token, `409` it doesn't know the PC's address yet, `503` off,
`504` the PC never answered.

## The PC's network card address

You don't need to look it up. Whenever the PC is on with WITNESS running and
session start enabled, the relay asks it (with the token) for its home
network address and reads the card address from the Mac's own network
table. It checks every 15 minutes and saves it to `relay_state.json`. So
turn the PC on once after installing, and it's learned. To learn it right
away: `python3 witness_relay.py --learn`. To set it by hand instead, put it
in `pc_mac` (on the PC: `getmac /v`, the wired adapter's Physical Address).

## Set up the PC for Wake-on-LAN (once)

Wake-on-LAN only works over a **wired** connection.

1. **BIOS/UEFI:** turn on Wake on LAN (sometimes called "Power On By PCI-E"
   or "Resume by LAN"). Turn off ErP / deep sleep if your board has it.
2. **Windows, Device Manager:** Network adapters, the wired adapter,
   Properties.
   - **Power Management:** tick "Allow this device to wake the computer" and
     "Only allow a magic packet to wake the computer".
   - **Advanced:** set "Wake on Magic Packet" to Enabled.
3. **To wake from shut down** (not just sleep), turn off Fast Startup:
   Control Panel, Power Options, "Choose what the power buttons do", untick
   "Turn on fast startup".
4. **WITNESS has to be running when the PC wakes.** From sleep, leave
   WITNESS open when the PC goes to sleep. From shut down, Windows has to
   sign in and start WITNESS by itself (a shortcut in `shell:startup`, and
   automatic sign-in), or the relay will wake the PC and then time out.

## Set up the Mac mini

1. Copy this folder to the Mac (or clone the WITNESS repo there).
2. `bash macmini_relay/install.sh`. The first run makes `relay.json` from
   the example.
3. Edit `relay.json`:
   - `token`: the same token as `session_start_options: token` on the PC.
   - `pc_host`: the PC's Tailscale name or 100.x address.
   - `broadcast`: leave `255.255.255.255`, or your LAN's broadcast (e.g.
     `192.168.1.255`) if the packet doesn't arrive.
   - `"enabled": true`.
4. `bash macmini_relay/install.sh` again. It asks for your password and
   installs a launch daemon, so the relay starts at boot, before anyone logs
   in, and restarts if it stops. Log: `macmini_relay/relay.log`.

The Mac needs Tailscale running and its sleep set so it never sleeps
(System Settings, Energy, "Prevent automatic sleeping"). If the log shows the
packet sent but the PC never wakes, check System Settings, Privacy &
Security, Local Network, and allow python3 there.

To remove it: `bash macmini_relay/install.sh --uninstall`.

## Point the NFC tag at the Mac

Same Shortcut as in the main README, with one change in step 3: the URL is

    http://<Mac mini's Tailscale name>:8766/launch?game=marathon

The `X-Witness-Token` header and the `summary` notification stay the same.
Test without the tag: `python3 witness_relay.py --wake` on the Mac.
