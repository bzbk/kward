[English](README.md) | **简体中文**

# 共风-看软德 (KWARD)

**KDE Wayland Android Remote Display** — 把 Android/浏览器变成 KDE Plasma Wayland 的
独立扩展屏。每个客户端一块自己的虚拟输出，不是镜像。

## 功能

- 每客户端独立虚拟屏，分辨率/帧率/画质单独配置。
- **媒体默认走 WebRTC/UDP**（H.264 + Opus）；视频和音频是两条独立 WHEP 流，
  互不阻塞；不支持时回退 WebSocket + WebCodecs/MSE。
- 低延迟：30 帧 GOP、编码器速度优先、浏览器 jitter buffer 0ms（音频 20ms）、
  视频发布不再混入音频时间线。
- **虚拟音频设备**：`KWARD Virtual Audio`，在系统音频设置里选它作为输出，
  服务端捕获后经 WebRTC 送到客户端。
- 服务端控制台可切换音频源（虚拟设备 / 系统默认输出 / 任意 monitor）。
- 纯净画面：`/` 只有视频，没有 HUD、按钮或浮层。
- 独立配置页：`/config.html`，手动输入服务器地址、画质、帧率、音频。
- 动态 PIN 配对（60 秒轮换）+ 长期 token。
- 服务端控制台：`/admin`（仅本机），PIN、在线客户端、token、音频源、断开/吊销。
- Electron AppImage：独立发布，自带 gateway/capture/web/MediaMTX。

## 组成

| 路径 | 组件 | 说明 |
|---|---|---|
| `server/spike/` | capture（C++） | 每客户端一个进程：KWin 虚拟输出、PipeWire、VAAPI H.264 |
| `server/gateway.py` | 网关 | 鉴权/注册、每客户端 capture、MediaMTX、ffmpeg 发布、音频、静态页 |
| `server/vendor/mediamtx` | WebRTC 服务 | UDP/SRTP，WHEP 播放 |
| `web/index.html` | 纯净画面 | WebRTC 优先；回退 WebCodecs/MSE |
| `web/config.html` | 配置面板 | 服务器地址、PIN、画质/帧率/音频、长期授权 |
| `web/admin.html` | 服务端控制台 | 仅本机；PIN、客户端、token、音频源 |
| `electron/` | 桌面发行版 | AppImage，内置以上组件 |

## 媒体路径

```
客户端 --register--> gateway
                       ├─ capture: KWin 虚拟输出 → H.264
                       │    ├─ ffmpeg video: H.264 copy → RTSP video path
                       │    └─ ffmpeg audio: Pulse → Opus → RTSP audio path
                       │         └─ MediaMTX → 两条 WHEP → 浏览器 video/audio
                       └─ 回退：H.264/PCM 经 WebSocket → WebCodecs/MSE
```

- WebRTC 媒体走 UDP/SRTP，避免 TCP 队头阻塞。
- WebSocket 只承载注册、配置、ping/pong、鉴权。
- 每个客户端独立 capture 和独立 WebRTC path。

## 桌面应用（AppImage）

```bash
cd ~/Projects/kward
./electron/dist/KWARD-Server-0.4.1-x86_64.AppImage
```

- 窗口是服务端控制台；关闭窗口进托盘，服务继续运行。
- 内置 Electron、PyInstaller gateway、capture、web、MediaMTX。
- 仍依赖宿主的 KDE Wayland/KWin、PipeWire、GStreamer/VAAPI 和 `ffmpeg`。
- 构建/打包见 [`electron/README.md`](electron/README.md)。

无界面：

```bash
./KWARD-Server-*.AppImage --appimage-extract-and-run --no-sandbox --headless
```

## 从源码运行

```bash
cd ~/Projects/kward
sudo pacman -S --needed gst-plugin-va gst-plugins-bad gst-plugins-good \
  gst-python python-websockets ffmpeg cmake
cmake -S server/spike -B server/spike/build
cmake --build server/spike/build -j4
# 首次需要 MediaMTX 二进制（或使用 AppImage）
./electron/scripts/fetch-mediamtx.sh
/usr/bin/python3 server/gateway.py
```

浏览器打开：

```
http://<服务器IP>:8088/config.html
```

服务器地址填 `http://<服务器IP>:8088`，输入终端里的 6 位 PIN，配对后点连接。
第一次进入画面点一下屏幕以启用音频/全屏。

## 音频虚拟设备

gateway 启动时创建：

```
KWARD Virtual Audio
```

在 KDE 系统设置 → 音频 → 输出设备里选择它，应用的音频就会送到 KWARD 客户端。
服务端控制台的“捕获输出设备”可以切换为系统默认输出或其他 monitor。

默认捕获虚拟设备；如果希望所有桌面声音都转发，选系统默认输出。

## 服务端控制台

```
http://127.0.0.1:8088/admin
```

仅本机可访问。可查看/轮换 PIN、在线客户端、长期 token、音频源、
切换捕获设备、断开客户端、吊销 token。

## Android

```bash
cd android
./build.sh
adb install -r build/kward.apk
adb shell am start -n ltd.gofor.kward/.MainActivity
```

默认打开配置页；配对后保存长期 token。支持 WebRTC 的 WebView 会直接走 UDP；
否则回退 MSE。

## 鉴权

- 动态 6 位 PIN，每 60 秒轮换，终端和 `/admin` 可见。
- `POST /api/pair` 用 PIN 换长期 token；token 存
  `~/.config/kward-server/config/tokens.json`（AppImage）或
  `~/.config/kward/tokens.json`（源码），0600。
- WebSocket 必须带 `?token=...`，否则 close 4001。
- WHEP 路径包含随机 secret，未授权无法猜出。

## 文档

- 架构：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- WebRTC/虚拟音频：[`docs/WEBRTC.md`](docs/WEBRTC.md)
- 历史实测：[`docs/M1-M2.md`](docs/M1-M2.md)

## 许可证

本项目以 **GPL-2.0-or-later** 发布，见 [`LICENSE`](LICENSE)。
源代码为独立实现，不包含任何第三方产品的专有代码、协议实现或素材。

## 已知限制

- 有音频时每客户端 3 个进程（capture + 视频 ffmpeg + 音频 ffmpeg）；资源线性增长。
- WebRTC 视频和音频是两条路径，不保证严格 A/V 同步。
- 浏览器必须支持 WebRTC H.264/Opus；否则回退 TCP 路径。
- 首次点画面才能播放声音/全屏（浏览器自动播放策略）。
- 第二块及之后的虚拟输出可能初始黑屏，拖窗口过去后才有内容。
- 没有 TLS、代码签名、自动更新；AppImage 为自签构建。
