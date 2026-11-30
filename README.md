**English** | [简体中文](README.zh-CN.md)

# KWARD — KDE Wayland Remote Display

KWARD turns Android devices and modern browsers into **independent extended displays**
for KDE Plasma Wayland. Every client gets its own virtual output; the desktop is not
mirrored.

## Features

- One private virtual display per client, with per-client resolution, frame rate and quality.
- **WebRTC/UDP media by default**: H.264 video and Opus audio travel over two independent
  WHEP streams, so audio cannot block video.
- Low-latency capture path: 30-frame GOP, encoder speed priority, low-latency browser
  playout (0 ms video, 20 ms audio).
- **Virtual audio device**: `KWARD Virtual Audio`. Select it as the system output and its
  audio is forwarded to clients.
- Clean viewer: `/` renders only video, with no HUD, buttons or overlays.
- Separate configuration page at `/config.html` for server address, PIN pairing, quality,
  frame rate and audio.
- Dynamic 6-digit PIN, rotated every 60 seconds, plus long-lived device tokens.
- Host-only admin console at `/admin` for PIN rotation, clients, tokens, audio source,
  disconnect and revoke.
- Electron AppImage distribution containing the gateway, capture process, web UI and
  MediaMTX. No separate server installer is required.
- Graceful fallback to WebSocket + WebCodecs/MSE when WebRTC H.264/Opus is unavailable.

## Architecture

| Path | Component | Purpose |
|---|---|---|
| `server/spike/` | capture (C++) | KWin virtual output, PipeWire capture and VAAPI H.264 encoding |
| `server/gateway.py` | gateway | auth, client registry, capture lifecycle, MediaMTX, ffmpeg publishers, audio, static pages |
| `server/vendor/mediamtx` | MediaMTX | local RTSP ingest and WebRTC/WHEP egress (not committed) |
| `web/index.html` | viewer | WebRTC first, WebCodecs/MSE fallback |
| `web/config.html` | configuration | server address, PIN, quality, frame rate, audio |
| `web/admin.html` | admin console | localhost only |
| `electron/` | desktop distribution | AppImage packaging and tray launcher |

### Media path

```
client ── register/control ──> gateway
                                 ├─ capture: KWin virtual output → H.264
                                 │    ├─ ffmpeg video: H.264 copy → RTSP video path
                                 │    └─ ffmpeg audio: Pulse → Opus → RTSP audio path
                                 │         └─ MediaMTX → two WHEP paths → browser
                                 └─ fallback: H.264/PCM over WebSocket → WebCodecs/MSE
```

- WebRTC media uses UDP/SRTP; WebSocket carries only control, config and auth messages.
- Video and audio are separate WHEP paths and separate ffmpeg processes.
- Each client has its own capture process, virtual output and random WHEP paths.

## Requirements

Tested on Arch Linux with KDE Plasma 6 Wayland. Other distributions should work with
equivalent packages.

- KWin with the `zkde_screencast_unstable_v1` protocol
- PipeWire or PulseAudio
- GStreamer 1.24+ with `pipewiresrc`, `vapostproc`, `vah264enc`, `h264parse` and VAAPI
- `ffmpeg` (with `libopus`)
- Python 3.11+ and the `websockets` package
- CMake and a C++17 compiler
- MediaMTX (downloaded by the helper script; Linux amd64 binary)
- Node.js 20+ and npm only for building the Electron AppImage

On Arch:

```bash
sudo pacman -S --needed gst-plugin-va gst-plugins-bad gst-plugins-good \
  gst-python python-websockets ffmpeg cmake nodejs npm
```

## Run from source

```bash
git clone https://github.com/bzbk/kward.git
cd kward

cmake -S server/spike -B server/spike/build
cmake --build server/spike/build -j4

./electron/scripts/fetch-mediamtx.sh
python3 server/gateway.py
```

The gateway prints a 6-digit PIN. Open:

```
http://<server-ip>:8088/config.html
```

Enter the server address (`http://<server-ip>:8088`), the PIN, then connect. The first
tap on the viewer enables audio and fullscreen.

## Desktop AppImage

```bash
cd electron
npm install
./scripts/fetch-mediamtx.sh
./scripts/build-gateway.sh
npx electron-builder --linux AppImage
```

The AppImage is written to `electron/dist/`. It still requires KDE Wayland/KWin,
PipeWire, GStreamer/VAAPI and `ffmpeg` on the host.

Headless mode:

```bash
./KWARD-Server-*.AppImage --appimage-extract-and-run --no-sandbox --headless
```

## Android client

```bash
cd android
./build.sh
adb install -r build/kward.apk
adb shell am start -n ltd.gofor.kward/.MainActivity
```

The client opens the configuration page. Devices with WebRTC support use UDP/WHEP;
otherwise the viewer falls back to MSE.

## Audio

The gateway creates a virtual sink named:

```
KWARD Virtual Audio
```

Select it as the output device in KDE System Settings → Audio. The admin console can
switch capture between the virtual sink, the system default output and any monitor.

The default source is the virtual device. Select the system default output if you want
all desktop audio forwarded.

## Admin and authentication

```
http://127.0.0.1:8088/admin
```

The admin console is restricted to localhost. It shows the current PIN, connected
clients, long-lived tokens and the audio source.

- PINs rotate every 60 seconds.
- `POST /api/pair` exchanges a PIN for a long-lived token.
- Tokens are stored with mode `0600`:
  - AppImage: `~/.config/kward-server/config/tokens.json`
  - source: `~/.config/kward/tokens.json`
- WebSocket connections require `?token=...`; failures close with code 4001.
- WHEP paths contain random secrets and are not advertised publicly.

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [WebRTC and virtual audio](docs/WEBRTC.md)
- [Milestones and measurements](docs/M1-M2.md)
- [Android notes](android/README.md)
- [Electron packaging](electron/README.md)

Documentation is currently mostly in Chinese.

## License

KWARD is released under **GPL-2.0-or-later**. See [LICENSE](LICENSE).

Commercial use is permitted. Redistributed modifications and derivative works must
comply with the GPL. The repository is an independent implementation and contains no
third-party proprietary code, protocol implementation or assets.

## Known limitations

- With audio enabled, each client uses three processes: capture, video ffmpeg and audio
  ffmpeg. Resource use grows linearly with clients.
- Video and audio are independent paths; strict A/V synchronization is not guaranteed.
- The viewer needs WebRTC H.264/Opus for the UDP path; otherwise it falls back to TCP.
- Browsers require a first tap before audio playback and fullscreen.
- Additional virtual outputs may start black until a window is moved onto them.
- No TLS, code signing or auto-update is provided. AppImages are self-built.
