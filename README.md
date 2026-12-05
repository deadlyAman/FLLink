# FLLink - multiplayer for FL Studio 2026

Two (or more) people work in the same FL Studio project over the network. Mixer, plugin and
channel changes show up live on the other PC; playlist clips and recorded takes follow
automatically via a background save + push.

Nothing in FL Studio's settings is changed: FLLink runs inside FL by being loaded at start.

## Setup (each PC)
1. Run `Install.bat` (creates the Start menu folder "FLLink").
2. Start FL Studio with **FL Studio (FLLink)** - plain FL64.exe runs without FLLink.
3. Open **FLLink Hub**.
   - Artist / host: *Host a session*, set a password, **Start**. An **Invite code**
     (`FL-xxxxxxxxxxxx`) appears and is copied to the clipboard - send it to your friend once; it never changes.
     Works from anywhere (free Cloudflare tunnel, no account, no port forwarding). First start downloads
     the tunnel tool once (~60 MB, `%APPDATA%\FLLink`). Turn off in *Options > Online* for LAN only.
   - Engineer / guest: *Join a session*, paste the invite code (or a LAN IP) + password, **Start**.
   - The code always finds the host's current tunnel (looked up via ntfy.sh), across Hub restarts and reboots.
     The tunnel keeps running when the Hub is closed; turning *Online* off closes it.
4. Host: save the project once (Ctrl+Shift+S). The Hub's *Project* chip turns green.

## What syncs
Live (instant):
- tempo, play / stop / record (playhead position is not synced)
- mixer: volume, pan, stereo sep, mute, solo, arm, routing, names, colors, EQ
- effects: adding/removing plugins on inserts, every plugin parameter (e.g. Pro-Q bands)
- channel rack: adding instrument channels / Samplers, volume, pan, mute, names, colors, step grid
- pattern and playlist-track names / colors

By save + push (a few seconds, the other side reopens the project):
- playlist clips, audio clips, automation, notes, recorded takes
- every referenced sample is sent once and cached (`Documents\FLLink\_samples`)
- incoming versions land in `Documents\FLLink\Projects\<name>` (old versions in `_history`)
- host: playlist edits push automatically; guest: push with Ctrl+S
- tick *Options > Open incoming projects without asking* on the engineer side for recording sessions

## Recording (artist + engineer)
- Engineer arms/records remotely; the artist's PC records (*Record on this PC* on the artist side).
- After each take the artist's project is saved and pushed; the engineer gets the take.
- Live monitoring of the artist: use SonoBus (free) next to FLLink.

## Event viewer
Hub > *Events* tab: every change from both sides (yours white, others blue), filters, pause.

## Test on one PC
Start menu > **FLLink Test on one PC**: one Hub window (Artist | Engineer) and two FL copies.
Each FL's title shows which side it is ("FLLink: Artist" / "FLLink: Engineer").

## Files
| | |
|---|---|
| `FLLink.exe` | starts FL Studio and loads `core\fllink_core*.dll` (newest) |
| `core\` | the in-FL engine (C++), `device_FLLink.py` + `bridge.py` (sync logic, runs in FL's Python) |
| `FLLink Hub.exe` | network + project/sample transfer + UI (`hub\`) |
| `%APPDATA%\FLLink\` | Hub settings and logs |

## Limits
- FL Studio 2026 (26.1.x) on Windows. FLLink finds FL's internals by pattern, not fixed
  addresses; if an FL update changes them it logs it and falls back to save + push.
- Live playlist clips / notes are not exposed by FL's scripting API -> save + push.

## Build
- core: `core\build.bat <name>.dll` (VS 2022+ x64)
- launcher: `launcher\build.bat`
- hub: `python -m PyInstaller --onefile --noconsole --name "FLLink Hub" --paths hub hub\fllink_hub.py`
