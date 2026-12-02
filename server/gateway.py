#!/usr/bin/env python3
"""KWARD gateway: per-client KWin virtual screens, H.264 video, PCM audio,
PIN pairing and long-lived device tokens.

Wire format (little endian, 21-byte header):
    u32 length
    u64 pts_us
    u64 wall_us
    u8  flags   bit0 = video keyframe, bit1 = audio (PCM s16le 48k stereo)

HTTP:
    GET  /                 pure viewer
    GET  /config.html      configuration UI
    GET  /api/info         server capabilities
    POST /api/pair         {"pin":"123456","name":"..."} -> {"token":"..."}

WebSocket:
    ws://host:8765/?token=<token>
"""

from __future__ import annotations

import asyncio
import functools
import hmac
import http.server
import itertools
import json
import os
import secrets
import signal
import struct
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

ROOT = Path(__file__).resolve().parent.parent
CAPTURE = Path(os.environ.get("KWARD_CAPTURE", ROOT / "server" / "spike" / "build" / "kward-spike"))
WEB_DIR = Path(os.environ.get("KWARD_WEB_DIR", ROOT / "web"))
HTTP_PORT = int(os.environ.get("KWARD_HTTP_PORT", "8088"))
WS_PORT = int(os.environ.get("KWARD_WS_PORT", "8765"))
PIN_ROTATE_SECONDS = int(os.environ.get("KWARD_PIN_ROTATE", "60"))
AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_CHUNK_BYTES = AUDIO_RATE * AUDIO_CHANNELS * 2 * 20 // 1000  # 20 ms

MAX_STREAM_WIDTH = 2560
MAX_STREAM_HEIGHT = 1600
MAX_CUSTOM_WIDTH = 3840
MAX_CUSTOM_HEIGHT = 2160
HEADER = struct.Struct("<IQQB")

CONFIG_DIR = Path(os.environ.get("KWARD_CONFIG_DIR", Path.home() / ".config" / "kward"))
TOKENS_FILE = CONFIG_DIR / "tokens.json"
PIN_FILE = CONFIG_DIR / "pin"
AUDIO_CONFIG = CONFIG_DIR / "audio.json"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
os.chmod(CONFIG_DIR, 0o700)

VIRTUAL_SINK_NAME = "KWARD_Virtual_Audio"
VIRTUAL_SINK_DESCRIPTION = "KWARD Virtual Audio"
VIRTUAL_SINK_MODULE = None
AUDIO_SOURCE = ""

MEDIAMTX_BINARY = Path(os.environ.get("KWARD_MEDIAMTX", ROOT / "server" / "vendor" / "mediamtx"))
MEDIAMTX_RTSP_PORT = int(os.environ.get("KWARD_RTSP_PORT", "8554"))
MEDIAMTX_HTTP_PORT = int(os.environ.get("KWARD_WEBRTC_PORT", "8889"))
MEDIAMTX_CONFIG = CONFIG_DIR / "mediamtx.yml"
MEDIAMTX_PROCESS = None
MEDIAMTX_ENABLED = False


def load_tokens() -> dict:
    try:
        return json.loads(TOKENS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_tokens():
    tmp = TOKENS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(TOKENS, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(TOKENS_FILE)


TOKENS = load_tokens()
CURRENT_PIN = ""
PIN_EXPIRES_AT = 0.0
STARTED_AT = time.time()
EVENT_LOOP = None


def rotate_pin():
    global CURRENT_PIN, PIN_EXPIRES_AT
    CURRENT_PIN = f"{secrets.randbelow(1_000_000):06d}"
    PIN_EXPIRES_AT = time.monotonic() + PIN_ROTATE_SECONDS
    PIN_FILE.write_text(CURRENT_PIN + "\n")
    os.chmod(PIN_FILE, 0o600)
    print(f"KWARD PIN: {CURRENT_PIN} (valid {PIN_ROTATE_SECONDS}s, rotates automatically)", file=sys.stderr, flush=True)


def issue_token(name: str) -> str:
    token = secrets.token_urlsafe(32)
    TOKENS[token] = {"name": (name or "client")[:120], "created": int(time.time())}
    while len(TOKENS) > 64:
        oldest = min(TOKENS, key=lambda key: TOKENS[key]["created"])
        TOKENS.pop(oldest, None)
    save_tokens()
    return token


def pactl(*args: str) -> str:
    return subprocess.check_output(["pactl", *args], text=True, timeout=4).strip()


def ensure_virtual_sink() -> str | None:
    """Create the selectable KWARD virtual audio device if it does not exist."""
    global VIRTUAL_SINK_MODULE
    try:
        sinks = pactl("list", "short", "sinks")
    except Exception as error:
        print(f"KWARD: pactl unavailable, no virtual audio device: {error}", file=sys.stderr, flush=True)
        return None
    if VIRTUAL_SINK_NAME in sinks:
        return f"{VIRTUAL_SINK_NAME}.monitor"
    try:
        module = pactl(
            "load-module", "module-null-sink",
            f"sink_name={VIRTUAL_SINK_NAME}",
            f"sink_properties=device.description={VIRTUAL_SINK_DESCRIPTION}",
            "rate=48000", "channels=2",
        )
        VIRTUAL_SINK_MODULE = module
        print(f"KWARD: created virtual audio device {VIRTUAL_SINK_DESCRIPTION} ({module})", file=sys.stderr, flush=True)
        return f"{VIRTUAL_SINK_NAME}.monitor"
    except Exception as error:
        print(f"KWARD: failed to create virtual audio device: {error}", file=sys.stderr, flush=True)
        return None


def remove_virtual_sink():
    global VIRTUAL_SINK_MODULE
    if VIRTUAL_SINK_MODULE is None:
        return
    try:
        pactl("unload-module", VIRTUAL_SINK_MODULE)
        print("KWARD: removed virtual audio device", file=sys.stderr, flush=True)
    except Exception:
        pass
    VIRTUAL_SINK_MODULE = None


def available_audio_sources() -> list[str]:
    try:
        output = pactl("list", "short", "sources")
    except Exception:
        output = ""
    names = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2 and fields[1] not in names:
            names.append(fields[1])
    virtual = f"{VIRTUAL_SINK_NAME}.monitor"
    if virtual in names:
        names.remove(virtual)
        names.insert(0, virtual)
    if "@DEFAULT_MONITOR@" not in names:
        names.append("@DEFAULT_MONITOR@")
    return names


def default_audio_source() -> str:
    sources = available_audio_sources()
    if AUDIO_SOURCE and AUDIO_SOURCE in sources:
        return AUDIO_SOURCE
    virtual = f"{VIRTUAL_SINK_NAME}.monitor"
    if virtual in sources:
        return virtual
    try:
        return pactl("get-default-sink") + ".monitor"
    except Exception:
        return "@DEFAULT_MONITOR@"


def load_audio_preference():
    global AUDIO_SOURCE
    try:
        data = json.loads(AUDIO_CONFIG.read_text())
        AUDIO_SOURCE = str(data.get("source") or "")
    except (FileNotFoundError, json.JSONDecodeError):
        AUDIO_SOURCE = ""


def save_audio_preference(source: str):
    tmp = AUDIO_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps({"source": source}, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(AUDIO_CONFIG)


def local_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        address = sock.getsockname()[0]
        sock.close()
        return address
    except Exception:
        return "127.0.0.1"


async def wait_port(port: int, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            return True
        except OSError:
            await asyncio.sleep(0.15)
    return False


async def start_mediamtx() -> bool:
    global MEDIAMTX_PROCESS, MEDIAMTX_ENABLED
    if not MEDIAMTX_BINARY.exists():
        print(f"KWARD: MediaMTX not found ({MEDIAMTX_BINARY}); WebRTC disabled", file=sys.stderr, flush=True)
        return False

    host = local_ip()
    config = f"""logLevel: warn
rtspAddress: :{MEDIAMTX_RTSP_PORT}
webrtcAddress: :{MEDIAMTX_HTTP_PORT}
webrtcAllowOrigins: ['*']
webrtcAdditionalHosts: [{host}]
paths:
  all_others:
"""
    MEDIAMTX_CONFIG.write_text(config)
    os.chmod(MEDIAMTX_CONFIG, 0o600)
    try:
        MEDIAMTX_PROCESS = await asyncio.create_subprocess_exec(
            str(MEDIAMTX_BINARY), str(MEDIAMTX_CONFIG),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as error:
        print(f"KWARD: failed to start MediaMTX: {error}", file=sys.stderr, flush=True)
        return False

    async def log_stderr():
        assert MEDIAMTX_PROCESS is not None and MEDIAMTX_PROCESS.stderr is not None
        while True:
            line = await MEDIAMTX_PROCESS.stderr.readline()
            if not line:
                break
            print(f"mediamtx: {line.decode(errors='replace').rstrip()}", file=sys.stderr, flush=True)

    asyncio.create_task(log_stderr())

    if not await wait_port(MEDIAMTX_HTTP_PORT) or not await wait_port(MEDIAMTX_RTSP_PORT):
        print("KWARD: MediaMTX did not open RTSP/WebRTC ports", file=sys.stderr, flush=True)
        if MEDIAMTX_PROCESS.returncode is None:
            MEDIAMTX_PROCESS.kill()
        MEDIAMTX_PROCESS = None
        return False

    MEDIAMTX_ENABLED = True
    print(
        f"KWARD: MediaMTX ready, WebRTC http://{host}:{MEDIAMTX_HTTP_PORT}/ rtsp :{MEDIAMTX_RTSP_PORT}",
        file=sys.stderr, flush=True,
    )
    return True


def stop_mediamtx():
    global MEDIAMTX_PROCESS, MEDIAMTX_ENABLED
    MEDIAMTX_ENABLED = False
    process = MEDIAMTX_PROCESS
    MEDIAMTX_PROCESS = None
    if process is not None and process.returncode is None:
        process.kill()


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def even(value: int) -> int:
    return value - (value % 2)


def compute_stream_size(display: dict) -> tuple[int, int]:
    requested_width = int(display.get("streamWidth") or 0)
    requested_height = int(display.get("streamHeight") or 0)
    if requested_width >= 320 and requested_height >= 240:
        width = even(clamp(requested_width, 320, MAX_CUSTOM_WIDTH))
        height = even(clamp(requested_height, 240, MAX_CUSTOM_HEIGHT))
        return width, height

    css_width = clamp(int(display.get("width") or 0), 320, 3840)
    css_height = clamp(int(display.get("height") or 0), 240, 2160)
    dpr = clamp(float(display.get("dpr") or 1.0), 1.0, 3.0)
    width = float(css_width) * dpr
    height = float(css_height) * dpr
    scale = min(1.0, MAX_STREAM_WIDTH / width, MAX_STREAM_HEIGHT / height)
    return max(320, even(int(width * scale))), max(240, even(int(height * scale)))


def compute_bitrate(width: int, height: int, quality: int) -> int:
    base = 2000 + 160 * quality
    scale = max(0.3, (width * height) / (1920 * 1200))
    return clamp(int(base * scale), 2500, 30000)


class Client:
    def __init__(self, websocket, client_id: int, token: str):
        self.websocket = websocket
        self.client_id = client_id
        self.token = token
        self.connected_at = time.time()
        self.remote = "?"
        if websocket.remote_address:
            self.remote = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}"
        self.capture_pid: int | None = None
        self.name = f"KWARD-{client_id}"
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        self.writer = asyncio.create_task(self._writer())
        self.capture: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task | None = None
        self.display: dict | None = None
        self.stream_width = 0
        self.stream_height = 0
        self.format = "annexb"
        self.transport = "annexb"
        self.audio_enabled = True
        self.webrtc_audio = True
        self.webrtc_path: str | None = None
        self.webrtc_audio_path: str | None = None
        self.publisher: asyncio.subprocess.Process | None = None
        self.audio_publisher: asyncio.subprocess.Process | None = None
        self.settings = {"maxFps": 60, "bitrate": 12000}
        self.video_frames_sent = 0
        self.video_bytes_sent = 0
        self.video_dropped = 0
        self.last_frame_at = 0.0
        self._control_lock = asyncio.Lock()

    async def _writer(self):
        try:
            while True:
                packet = await self.queue.get()
                await self.websocket.send(packet)
                if len(packet) >= HEADER.size and (packet[20] & 0x02) == 0:
                    self.video_frames_sent += 1
                    self.video_bytes_sent += max(0, len(packet) - HEADER.size)
                    self.last_frame_at = time.time()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def push(self, packet: bytes):
        is_audio = len(packet) >= HEADER.size and (packet[20] & 0x02) != 0
        if self.queue.full():
            try:
                self.queue.get_nowait()
                if not is_audio:
                    self.video_dropped += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(packet)
        except asyncio.QueueFull:
            pass

    async def stop_audio_publisher(self):
        process = self.audio_publisher
        self.audio_publisher = None
        self.webrtc_audio_path = None
        if process is not None and process.returncode is None:
            process.kill()
            try:
                await process.wait()
            except Exception:
                pass

    async def start_audio_publisher(self):
        await self.stop_audio_publisher()
        if not self.webrtc_audio:
            return
        path = f"kward-{self.client_id}-audio-{secrets.token_urlsafe(8)}"
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-f", "pulse", "-i", default_audio_source(),
            "-c:a", "libopus", "-b:a", "96k", "-application", "lowdelay",
            "-f", "rtsp", "-rtsp_transport", "tcp",
            f"rtsp://127.0.0.1:{MEDIAMTX_RTSP_PORT}/{path}",
        ]
        print(
            f"KWARD: client {self.client_id} WebRTC audio publish {path}",
            file=sys.stderr, flush=True,
        )
        self.audio_publisher = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self.webrtc_audio_path = path

        async def log_audio_publisher():
            assert self.audio_publisher is not None and self.audio_publisher.stderr is not None
            while True:
                line = await self.audio_publisher.stderr.readline()
                if not line:
                    break
                print(f"ffmpeg-audio[{self.client_id}]: {line.decode(errors='replace').rstrip()}",
                      file=sys.stderr, flush=True)

        asyncio.create_task(log_audio_publisher())

    async def stop_publisher(self):
        process = self.publisher
        self.publisher = None
        self.webrtc_path = None
        if process is not None and process.returncode is None:
            process.kill()
            try:
                await process.wait()
            except Exception:
                pass

    async def start_publisher(self, width: int, height: int, max_fps: int):
        await self.stop_publisher()
        path = f"kward-{self.client_id}-{secrets.token_urlsafe(8)}"
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-fflags", "+genpts",
            "-flags", "low_delay",
            "-f", "h264", "-framerate", str(max_fps),
            "-use_wallclock_as_timestamps", "1",
            "-i", "pipe:0",
            "-map", "0:v:0",
            "-c:v", "copy",
            "-f", "rtsp", "-rtsp_transport", "tcp",
            f"rtsp://127.0.0.1:{MEDIAMTX_RTSP_PORT}/{path}",
        ]
        print(
            f"KWARD: client {self.client_id} WebRTC video publish {path}",
            file=sys.stderr, flush=True,
        )
        self.publisher = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self.webrtc_path = path

        async def log_publisher():
            assert self.publisher is not None and self.publisher.stderr is not None
            while True:
                line = await self.publisher.stderr.readline()
                if not line:
                    break
                print(f"ffmpeg[{self.client_id}]: {line.decode(errors='replace').rstrip()}",
                      file=sys.stderr, flush=True)

        asyncio.create_task(log_publisher())

    async def stop_capture(self):
        if self.reader is not None:
            self.reader.cancel()
            try:
                await self.reader
            except (asyncio.CancelledError, Exception):
                pass
            self.reader = None
        if self.capture is not None:
            if self.capture.returncode is None:
                self.capture.kill()
            try:
                await self.capture.wait()
            except Exception:
                pass
            self.capture = None
            self.capture_pid = None

    async def start_capture(self, width: int, height: int, max_fps: int, bitrate: int, fmt: str):
        await self.stop_capture()
        self.stream_width = width
        self.stream_height = height
        self.format = fmt
        self.settings = {"maxFps": max_fps, "bitrate": bitrate}
        command = [
            str(CAPTURE), "--stdout",
            "--name", self.name,
            "--width", str(width),
            "--height", str(height),
            "--max-fps", str(max_fps),
            "--bitrate", str(bitrate),
            "--format", fmt,
        ]
        print(
            f"KWARD: client {self.client_id} capture {width}x{height}@{max_fps} "
            f"{bitrate}kbps {fmt} as {self.name}",
            file=sys.stderr,
            flush=True,
        )
        self.capture = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=None,
        )
        self.capture_pid = self.capture.pid
        self.reader = asyncio.create_task(self._read_capture(self.capture))

    async def _read_capture(self, process: asyncio.subprocess.Process):
        assert process.stdout is not None
        try:
            while True:
                header = await process.stdout.readexactly(HEADER.size)
                length, _pts_us, _wall_us, _flags = HEADER.unpack(header)
                payload = await process.stdout.readexactly(length)
                if self.transport == "webrtc":
                    publisher = self.publisher
                    if publisher is not None and publisher.stdin is not None and publisher.returncode is None:
                        try:
                            publisher.stdin.write(payload)
                            await publisher.stdin.drain()
                            self.video_frames_sent += 1
                            self.video_bytes_sent += len(payload)
                            self.last_frame_at = time.time()
                        except (BrokenPipeError, ConnectionResetError):
                            self.video_dropped += 1
                else:
                    self.push(header + payload)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"KWARD: client {self.client_id} capture error: {error}", file=sys.stderr, flush=True)

    async def register(self, display: dict):
        width, height = compute_stream_size(display)
        max_fps = clamp(int(display.get("maxFps") or 60), 15, 60)
        quality = clamp(int(display.get("quality") or 75), 1, 100)
        dpr = float(display.get("dpr") or 1.0)
        bitrate = compute_bitrate(width, height, quality)
        requested = str(display.get("transport") or "webcodecs")
        webrtc = requested == "webrtc" and MEDIAMTX_ENABLED
        fmt = "mse" if requested == "mse" and not webrtc else "annexb"
        self.webrtc_audio = bool(display.get("audio", True))
        self.audio_enabled = self.webrtc_audio and not webrtc
        self.display = {
            "width": int(display.get("width") or 0),
            "height": int(display.get("height") or 0),
            "dpr": dpr,
            "maxFps": max_fps,
            "quality": quality,
            "audio": self.audio_enabled,
        }

        print(
            f"KWARD: client {self.client_id} register "
            f"{self.display['width']}x{self.display['height']} dpr={dpr:g} "
            f"quality={quality} audio={self.webrtc_audio if webrtc else self.audio_enabled} "
            f"-> stream {width}x{height}@{max_fps}",
            file=sys.stderr,
            flush=True,
        )

        if webrtc:
            needs_restart = (
                self.capture is None
                or self.stream_width != width
                or self.stream_height != height
                or self.transport != "webrtc"
                or self.webrtc_path is None
                or self.publisher is None
            )
            if needs_restart:
                self.transport = "webrtc"
                await self.start_publisher(width, height, max_fps)
                await self.start_capture(width, height, max_fps, bitrate, "annexb")
            if self.webrtc_audio and self.audio_publisher is None:
                await self.start_audio_publisher()
            elif not self.webrtc_audio and self.audio_publisher is not None:
                await self.stop_audio_publisher()
            if not needs_restart:
                async with self._control_lock:
                    line = json.dumps({"maxFps": max_fps, "bitrate": bitrate}) + "\n"
                    if self.capture.stdin is not None:
                        try:
                            self.capture.stdin.write(line.encode())
                            await self.capture.stdin.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                self.settings = {"maxFps": max_fps, "bitrate": bitrate}
        else:
            await self.stop_audio_publisher()
            await self.stop_publisher()
            self.transport = fmt
            if (self.capture is None or self.stream_width != width
                    or self.stream_height != height or self.format != fmt):
                await self.start_capture(width, height, max_fps, bitrate, fmt)
            else:
                async with self._control_lock:
                    line = json.dumps({"maxFps": max_fps, "bitrate": bitrate}) + "\n"
                    if self.capture.stdin is not None:
                        try:
                            self.capture.stdin.write(line.encode())
                            await self.capture.stdin.drain()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                self.settings = {"maxFps": max_fps, "bitrate": bitrate}

        config = {
            "t": "config",
            "width": width,
            "height": height,
            "maxFps": max_fps,
            "bitrate": bitrate,
            "audio": self.webrtc_audio,
        }
        if webrtc:
            config.update({
                "transport": "webrtc",
                "webrtcPath": self.webrtc_path,
                "webrtcAudioPath": self.webrtc_audio_path,
                "webrtcPort": MEDIAMTX_HTTP_PORT,
                "format": "webrtc",
            })
        else:
            config.update({"transport": fmt, "format": fmt})
        await self.websocket.send(json.dumps(config))

    async def close(self):
        await self.stop_audio_publisher()
        await self.stop_publisher()
        await self.stop_capture()
        self.writer.cancel()
        try:
            await self.writer
        except (asyncio.CancelledError, Exception):
            pass


class Hub:
    def __init__(self):
        self.clients: set[Client] = set()
        self.audio_frames = 0
        self.audio_monitor = ""
        self.audio_source = ""
        self.audio_process = None

    def broadcast_audio(self, packet: bytes):
        self.audio_frames += 1
        if self.audio_frames % 250 == 0:
            print(f"KWARD: audio chunks={self.audio_frames} clients={len(self.clients)}",
                  file=sys.stderr, flush=True)
        for client in list(self.clients):
            if client.audio_enabled:
                client.push(packet)


def default_monitor() -> str:
    try:
        sink = subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=2).strip()
        if sink:
            return sink + ".monitor"
    except Exception:
        pass
    return "@DEFAULT_MONITOR@"


async def audio_reader(hub: Hub):
    while True:
        monitor = default_audio_source()
        hub.audio_monitor = monitor
        hub.audio_source = monitor
        print(f"KWARD: audio capture {monitor}", file=sys.stderr, flush=True)
        try:
            process = await asyncio.create_subprocess_exec(
                "parec", "-d", monitor,
                "--format=s16le", "--rate=48000", "--channels=2", "--latency-msec=20",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError:
            print("KWARD: parec not found; audio disabled", file=sys.stderr, flush=True)
            await asyncio.sleep(5)
            continue

        assert process.stdout is not None
        hub.audio_process = process
        try:
            while True:
                data = await process.stdout.readexactly(AUDIO_CHUNK_BYTES)
                packet = HEADER.pack(len(data), 0, int(time.time() * 1_000_000), 0x02) + data
                hub.broadcast_audio(packet)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            hub.audio_process = None
        await asyncio.sleep(1)


def token_from_path(path: str) -> str | None:
    try:
        query = urllib.parse.urlparse(path).query
        values = urllib.parse.parse_qs(query).get("token")
        return values[0] if values else None
    except Exception:
        return None


def admin_state() -> dict:
    clients = []
    for client in HUB.clients:
        display = client.display or {}
        clients.append({
            "id": client.client_id,
            "name": client.name,
            "remote": client.remote,
            "connectedAt": int(client.connected_at),
            "width": client.stream_width,
            "height": client.stream_height,
            "maxFps": client.settings.get("maxFps", 60),
            "bitrate": client.settings.get("bitrate", 0),
            "format": client.format,
            "transport": client.transport,
            "webrtcPath": client.webrtc_path,
            "webrtcAudioPath": client.webrtc_audio_path,
            "audio": client.webrtc_audio if client.transport == "webrtc" else client.audio_enabled,
            "pid": client.capture_pid,
            "framesSent": client.video_frames_sent,
            "bytesSent": client.video_bytes_sent,
            "dropped": client.video_dropped,
            "lastFrameAt": int(client.last_frame_at),
            "displayWidth": display.get("width"),
            "displayHeight": display.get("height"),
            "quality": display.get("quality"),
        })
    tokens = [
        {"token": token, "name": value.get("name", ""), "created": value.get("created", 0)}
        for token, value in sorted(TOKENS.items(), key=lambda item: item[1].get("created", 0), reverse=True)
    ]
    return {
        "server": {
            "version": "0.2",
            "httpPort": HTTP_PORT,
            "wsPort": WS_PORT,
            "uptime": int(time.time() - STARTED_AT),
            "pin": CURRENT_PIN,
            "pinExpiresIn": max(0, int(PIN_EXPIRES_AT - time.monotonic())),
            "audioMonitor": HUB.audio_monitor,
            "audioChunks": HUB.audio_frames,
            "audioSource": HUB.audio_source,
            "audioSources": available_audio_sources(),
            "virtualSink": VIRTUAL_SINK_NAME,
        },
        "clients": clients,
        "tokens": tokens,
    }


async def kick_client(client: Client):
    await client.websocket.close(code=4002, reason="kicked by admin")


def schedule_kick(client: Client):
    if EVENT_LOOP is not None:
        asyncio.run_coroutine_threadsafe(kick_client(client), EVENT_LOOP)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _admin_allowed(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def do_GET(self):
        if self.path.startswith("/admin") or self.path.startswith("/api/admin/"):
            if not self._admin_allowed():
                self._json(403, {"error": "admin is localhost only"})
                return
            if self.path.startswith("/api/admin/state"):
                self._json(200, admin_state())
                return
            self.path = "/admin.html"
        if self.path.startswith("/api/info"):
            self._json(200, {
                "name": "KWARD",
                "version": "0.2",
                "wsPort": WS_PORT,
                "pinRequired": True,
                "audio": True,
            })
            return
        if self.path.startswith("/api/pin"):
            if self.client_address[0] in ("127.0.0.1", "::1"):
                self._json(200, {"pin": CURRENT_PIN, "rotate": PIN_ROTATE_SECONDS})
            else:
                self._json(403, {"error": "local only"})
            return
        if self.path.startswith("/config"):
            self.path = "/config.html"
        super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/admin/"):
            if not self._admin_allowed():
                self._json(403, {"error": "admin is localhost only"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._json(400, {"error": "bad json"})
                return
            if path == "/api/admin/rotate-pin":
                rotate_pin()
                self._json(200, {"ok": True})
                return
            if path == "/api/admin/kick":
                target = next((client for client in HUB.clients if client.client_id == int(body.get("id", -1))), None)
                if target is None:
                    self._json(404, {"error": "client not found"})
                    return
                schedule_kick(target)
                self._json(200, {"ok": True})
                return
            if path == "/api/admin/audio":
                source = str(body.get("source", ""))
                if source not in available_audio_sources():
                    self._json(400, {"error": "unknown audio source"})
                    return
                global AUDIO_SOURCE
                AUDIO_SOURCE = source
                save_audio_preference(source)
                process = HUB.audio_process
                if process is not None and process.returncode is None:
                    process.kill()
                self._json(200, {"ok": True, "source": source})
                return
            if path == "/api/admin/revoke":
                token = str(body.get("token", ""))
                if token not in TOKENS:
                    self._json(404, {"error": "token not found"})
                    return
                TOKENS.pop(token, None)
                save_tokens()
                for client in list(HUB.clients):
                    if client.token == token:
                        schedule_kick(client)
                self._json(200, {"ok": True})
                return
            self._json(404, {"error": "not found"})
            return
        if not path.startswith("/api/pair"):
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._json(400, {"error": "bad json"})
            return
        pin = str(body.get("pin", ""))
        if not CURRENT_PIN or not hmac.compare_digest(pin, CURRENT_PIN):
            self._json(403, {"error": "bad pin"})
            return
        token = issue_token(str(body.get("name", "client")))
        print(f"KWARD: paired new device {body.get('name', 'client')}", file=sys.stderr, flush=True)
        self._json(200, {"token": token, "wsPort": WS_PORT})


def serve_http():
    handler = functools.partial(QuietHandler, directory=str(WEB_DIR))
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), handler)
    httpd.serve_forever()


client_ids = itertools.count(1)
HUB = Hub()


async def handle(websocket):
    token = token_from_path(websocket.request.path)
    if not token or token not in TOKENS:
        await websocket.close(code=4001, reason="auth required")
        return

    client = Client(websocket, next(client_ids), token)
    HUB.clients.add(client)
    print(f"KWARD: client {client.client_id} connected", file=sys.stderr, flush=True)
    await websocket.send(json.dumps({"t": "hello", "v": 3, "codec": "avc1.640028", "audio": True}))
    try:
        async for message in websocket:
            if not isinstance(message, str):
                continue
            try:
                command = json.loads(message)
            except json.JSONDecodeError:
                continue
            if command.get("t") == "register":
                await client.register(command.get("display") or {})
            elif command.get("t") == "ping":
                await websocket.send(json.dumps({
                    "t": "pong",
                    "ts": command.get("ts"),
                    "server": int(time.time() * 1000),
                }))
    except ConnectionClosed:
        pass
    finally:
        HUB.clients.discard(client)
        await client.close()
        print(f"KWARD: client {client.client_id} disconnected", file=sys.stderr, flush=True)


async def pin_rotator():
    while True:
        await asyncio.sleep(PIN_ROTATE_SECONDS)
        rotate_pin()


async def main():
    global EVENT_LOOP
    EVENT_LOOP = asyncio.get_running_loop()
    load_audio_preference()
    ensure_virtual_sink()
    await start_mediamtx()
    rotate_pin()
    tasks = [
        asyncio.create_task(pin_rotator()),
        asyncio.create_task(audio_reader(HUB)),
    ]
    threading.Thread(target=serve_http, daemon=True).start()
    print(f"KWARD: web  http://0.0.0.0:{HTTP_PORT}/", flush=True)
    print(f"KWARD: ws   ws://0.0.0.0:{WS_PORT}/?token=...", flush=True)
    try:
        async with serve(handle, "0.0.0.0", WS_PORT, max_size=None):
            await asyncio.Future()
    finally:
        for task in tasks:
            task.cancel()


def _shutdown(signum, frame):
    stop_mediamtx()
    remove_virtual_sink()
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
