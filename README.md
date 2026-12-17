# CCTV Bridge

> Source mirror. Installs and updates come from your portal, which serves this code as a signed release;
> this repository is the public copy of the same source and builds the Docker image.

Open-source agent (Apache-2.0) that connects the DVRs, NVRs and IP cameras of one site to a CCTV portal **without
opening anything on the router**. It runs on any always-on computer in the camera network (Windows PC, Linux box,
Raspberry Pi, Mac, NAS with Docker), finds the devices, reads their streams locally and sends pictures to the
portal over outgoing HTTPS.

```
 site network (192.168.x.x)                                     internet
 ┌──────────┐  RTSP/ONVIF  ┌──────────────┐  HTTPS (outgoing only)  ┌────────────┐
 │ DVR / NVR│◄────────────►│ CCTV Bridge  │────────────────────────►│   portal   │
 │ IP cams  │   (LAN only) │ (this repo)  │  signed config, cmds ◄──│            │
 └──────────┘              └──────────────┘                          └────────────┘
```

* DVR passwords and RTSP streams never leave the site network; only JPEG pictures are uploaded.
* Works behind CGNAT / Jio / 4G routers: no public IP and no port forwarding.
* Supports RTSP / RTSPS, ONVIF (Profile S: discovery, device info, stream URIs, main + sub stream), HTTP MJPEG / HLS,
  JPEG snapshot cameras, USB webcams, and built-in templates for Hikvision / Prama / HiLook, Dahua / CP Plus /
  Amcrest, Uniview, TP-Link Tapo / VIGI, Reolink, XMEye, Axis, the Android "IP Webcam" app, and custom URL templates.

## Install

In the portal: **Bridges → Add bridge** shows the right one-line command with a pairing code already filled in.

| System | Command (run as administrator / root) |
|---|---|
| Linux, Raspberry Pi, macOS | `curl -fsSL '<portal>/api/bridge/install.sh?code=123456' \| sudo bash` |
| Windows 10/11, Server 2016+ | `powershell -NoProfile -ExecutionPolicy Bypass -Command "iex ((New-Object Net.WebClient).DownloadString('<portal>/api/bridge/install.ps1?code=123456'))"` |
| Docker / NAS | `docker run -d --name cctv-bridge --restart unless-stopped --network host -v cctv-bridge:/data -e CCTV_SERVER=<portal> -e CCTV_PAIR_CODE=123456 ghcr.io/<owner>/cctv-bridge:2` (image for amd64 + arm64; update with `docker pull` and recreate the container) |

Read the script first if you like: `curl -fsSL <portal>/api/bridge/install.sh | less`.

What the installer does:

* creates a service account (`cctvbridge` on Linux; `SYSTEM` scheduled task on Windows) and a private Python
  environment (`/opt/cctv-bridge`, `C:\Program Files\CCTVBridge`);
* downloads the release, verifies its **Ed25519 signature** and **SHA-256** against the portal's signing key, and
  refuses to install on mismatch;
* installs a service that starts at boot and restarts by itself (systemd with sandboxing, launchd, or a Windows
  scheduled task), and a Start-menu link to the local status page.

Without a code: install without `?code=`, the bridge then shows its own code (like `ABCD-1234`) on
`http://127.0.0.1:47652` and in `cctv-bridge status`; type it into **Bridges → Add bridge → I have a code**.

Uninstall: `curl -fsSL '<portal>/api/bridge/install.sh' | sudo bash -s -- --uninstall [--purge]` · Windows: `"%ProgramFiles%\CCTVBridge\uninstall.ps1"`.

## Use

```
cctv-bridge status          state, portal, cameras, last errors
cctv-bridge doctor          version, pairing, OpenCV/FFmpeg, local networks, portal reachable, disk free
cctv-bridge scan            find devices on this network (ONVIF WS-Discovery + port scan)
cctv-bridge test <url>      read one picture from an RTSP / HTTP address
cctv-bridge pair <code>     pair with a portal code (or the bridge's own code)
cctv-bridge forget          unpair (keeps the program)
cctv-bridge version
```

Local status page: `http://127.0.0.1:47652` (only reachable from the computer itself).

Everything else — adding devices, choosing channels, frames per second, resolution, restart, update, logs — is done
remotely from the portal. Settings arrive **signed**; the bridge rejects anything not signed by its portal.

## Restarts itself when the portal is not reachable (2.7.0+)

If the bridge has had no successful heartbeat for **5 minutes** (setting `watchdog_min`, `0` = off), it checks the
network once (name lookup, connection, the portal's health page), saves the result in `<data>/watchdog.json` and
restarts through the launcher, as after an update. If the clean stop hangs, the process is ended after 30 s. When
the internet itself is down a restart does not help, so the wait doubles after each restart in a row (5, 10, 20, 40,
60 min) and is reset by the first good heartbeat. Once the bridge is back, one line in its log says how long it was
offline, how often it restarted and why. Only installed bridges restart; a bridge run from source only logs.

## Hikvision snapshots (2.6.2+)

For a Hikvision recorder the portal's device editor offers **Picture capture**: *Video stream (RTSP)*, *Snapshots*
or *Automatic*. Snapshots fetch one JPEG per camera per picture from the recorder's web port
(`/ISAPI/Streaming/channels/<ch>02/picture`, Digest login, one kept-alive connection per recorder) instead of decoding
a continuous video stream: far less CPU on the bridge computer, good for 1 picture a second or less. The channels ask
at different moments inside each second and at most 4 requests go to one recorder at the same time (a picture that
cannot get a slot is skipped, never queued). *Automatic* takes one snapshot of the first channel at start and uses
snapshots if that gives a picture, else the video stream (the reason is logged). New Hikvision devices start on
*Automatic*; devices saved before 2.6.2 keep the video stream until changed. Watch live keeps using the video stream.

**Recorder login safety (all makes, RTSP too):** recorders lock the account after a few wrong passwords. Until a
login has worked, only one channel of a device tries; a refused login (HTTP/RTSP 401 or 403) stops every request to
that device at once (camera error "wrong username or password") and nothing is tried again until the password /
username / address is changed in the portal, or after a 30-minute pause (then exactly one try; the pause doubles up
to 2 hours).

## Sleep and laptop lids (2.6.1+)

A computer that sleeps sends nothing. While at least one camera is switched on, the bridge asks the system not to
go to sleep when idle (the display may still turn off); with no camera, or when the bridge stops, the request ends.
Windows: a power request (`PowerSetRequest`, system required) plus `SetThreadExecutionState`, made by the bridge
service itself - check with `powercfg /requests` (as administrator): it lists "CCTV Bridge: sending cameras to the
CCTV portal". macOS: an IOKit assertion (`pmset -g assertions`), else `caffeinate -i`. Linux: `systemd-inhibit
--what=sleep:idle` when systemd is there. Android: the app's own wake lock. The bridge log says
`sleep guard: on (...)` or `sleep guard: failed: <reason>`; the portal shows it on the bridge, with a note when a
laptop runs on battery, and "the computer was asleep from X to Y" after a sleep.

Closing a laptop's lid still makes it sleep. Opt-in per bridge in the portal: **Keep running when the lid is closed
(on charger)** (Windows only, setting `lid_guard`). It sets the active power plan's lid-close action **for AC power
only** to "Do nothing" (`SUB_BUTTONS` / `LIDACTION`), after saving the old value in `<data>\lid_guard.json`; turning
the option off, removing the bridge in the portal or uninstalling puts the old value back. The battery (DC) setting
is never read or changed. macOS / Linux: not supported. The portal setting `keep_awake: false` turns the sleep guard
off for a bridge.

## Internet outages (2.4.0+)

If the portal cannot be reached (internet down, portal restarting, no answer within 8 s) the bridge keeps the
cameras' pictures on its own disk (1 a second per camera by default, at most 2 hours / 500 MB and never when less
than 300 MB is free; settings `buffer` in the portal) and sends them after the connection is back, oldest first, at a
limited rate that always lets live pictures go first. The portal records and indexes them at the time they were
taken; they are never shown as live. Files: `<data>/buffer/<camera>/*.chunk`.

## Recorder sub-stream (2.4.0+)

Admins can read and change a recorder channel's sub-stream (picture size, pictures a second, bitrate) from the
portal: Hikvision (ISAPI) and Dahua (CGI). The bridge uses the password it already holds; the portal keeps the values
from before the first change so they can be restored with one click.

## Updates

Releases are signed by the portal. With auto-update on, the bridge installs a new version into
`versions/<version>`, switches, and if the new version fails to start three times within a minute the launcher
goes back to the previous version and blocks the faulty one. Channel per bridge: stable, beta or pinned.

## Extensions

Drop a Python file into `<data>/plugins/` (Linux `/var/lib/cctv-bridge/plugins`, Windows
`C:\ProgramData\CCTVBridge\plugins`, Docker `/data/plugins`). It must belong to the administrator and must not be
writable by others. The portal can never send code to a bridge.

```python
from cctvbridge.connectors import SourceError

class MyBrand:
    name = "mybrand"
    def handles(self, source): return source.startswith("mybrand://")
    def frames(self, source, opts, stop):          # yield BGR numpy pictures until stop.is_set()
        ...

def register(registry):
    registry.add_connector(MyBrand())
    # registry.add_profile({...})   device template (URL patterns, ports)
    # registry.add_discovery(fn)    fn(settings) -> [found devices]
```

## Resources

Measured on x86 Linux: about 45 MB RAM for the agent itself, plus the stream decoding (a few % CPU per camera at
3 pictures/second from a sub stream). Low-power devices (Raspberry Pi, old PCs): keep the sub stream (default) and
lower pictures per second / height in the portal.

## Develop

```
python -m venv .venv && .venv/bin/pip install -r requirements.txt
CCTV_SERVER=https://portal.example CCTV_BRIDGE_HOME=/tmp/bridge PYTHONPATH=. python -m cctvbridge run
```

Layout: `cctvbridge/` agent (agent, api, crypto, onvif, profiles, discovery, connectors, updater, localui, cli),
`launcher/` version switch + rollback, `install/` installers, `Dockerfile`.

The older `bridge_app.py` / `CCTVBridge.exe` (version 1) keeps working with the portal's Sites page; new sites
should use this agent.

## Licence

Apache License 2.0 — see `LICENSE`.

## Hi-res stills (2.5.0+)

The portal's AI normally sees the cameras' small sub-stream. To recognise small things it can ask the bridge, over
the normal command channel, for a still from the camera's **main** stream: command `still` with normalised boxes.
The bridge opens the main stream only while such requests come in (30 s after the last one), cuts each box out at
the main stream's own resolution (+15 % around it, long side at most 640 px; or one whole picture, at most 1920 px),
and uploads the JPEGs with their SHA-256 to `POST /api/bridge/stills/<request_id>` (multipart, bridge token).
Limits on the bridge as well: one request per camera every 5 s, 12 per minute, one per tracked object, nothing while
the site is at its upload limit; a request past its deadline is dropped (`{status: "skipped", reason}`). Nothing is
written to disk; no video leaves the site. Off unless the portal's service team switches it on for a site.

## Android app updates (app 1.0.17+)

Permanent link: `<portal>/bridge/android/latest.apk` (page with QR code: `<portal>/bridge`). The app checks
`<portal>/bridge/latest.json` when it starts and every 3 hours, downloads a newer APK in the background, checks its
SHA-256, package name, version and signing certificate, and shows "Update ready - tap to install" until it is
installed. Android asks for one tap per update for apps outside the Play Store (no silent install without the Play
Store or device-owner mode). Apps up to 1.0.16 update from this repository's release instead (they then get 1.0.17+).
