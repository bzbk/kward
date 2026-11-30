# KWARD Server（Electron 桌面应用）

把 KWARD 服务端打包成一个可独立分发的 Linux 桌面应用：

- Electron 主进程启动打包好的 `kward-gateway`（PyInstaller 单文件）；
- 内置 capture 二进制和 `web/`；
- 窗口直接加载本机 `/admin` 控制台；
- 关闭窗口收进托盘，服务继续运行；
- token/PIN 存在应用自己的数据目录，不污染 `~/.config/kward`。

## 开发运行

```bash
cd electron
npm install

# 普通窗口（KDE Wayland 会话内）
npm start

# 无窗口，只启动服务，适合服务器/测试
npm run start:headless
```

开发模式使用系统的 `/usr/bin/python3` 和仓库里的 `server/gateway.py`。

## 构建 AppImage

```bash
cd electron

# 1. MediaMTX（WebRTC 服务，约 55MB）
./scripts/fetch-mediamtx.sh

# 2. 构建 PyInstaller gateway（需要 pyinstaller）
./scripts/build-gateway.sh

# 3. 打包 Electron
npx electron-builder --linux AppImage

# 产物
ls -lh dist/KWARD-Server-*.AppImage
```

`build:gateway` / `dist` 脚本也可以用：

```bash
npm run build:gateway
npm run dist
```

## 运行 AppImage

```bash
chmod +x dist/KWARD-Server-*.AppImage
./dist/KWARD-Server-*.AppImage
```

如果系统没有 FUSE：

```bash
./KWARD-Server-*.AppImage --appimage-extract-and-run
```

如果 Electron 沙箱报错，可临时：

```bash
./KWARD-Server-*.AppImage --no-sandbox
```

无图形界面测试：

```bash
KWARD_HTTP_PORT=18088 KWARD_WS_PORT=18765 \
  ./KWARD-Server-*.AppImage --appimage-extract-and-run --no-sandbox --headless
```

## 运行环境

KWARD 的虚拟输出依赖 KDE Plasma Wayland / KWin，因此服务端只支持 Linux 桌面会话。
AppImage 内置 Electron、Python gateway 和 capture，但下面这些系统组件必须存在：

```bash
# Arch
sudo pacman -S --needed pipewire pulseaudio-utils ffmpeg \
  gst-plugin-pipewire gst-plugin-va gst-plugins-base gst-plugins-good gst-plugins-bad \
  gst-python cmake
```

启动时 Electron 会检查 `parec`、`pactl`、`gst-inspect-1.0`、`ffmpeg`、
`pipewiresrc`、`vapostproc`、`vah264enc`、`mp4mux`，缺失会弹窗说明。
MediaMTX 已随 AppImage 打包；WebRTC 使用 8554/8889/8189 端口。

## 数据与端口

- 应用数据：`~/.config/kward-server/`（Electron userData）
- gateway 的 PIN/token：`~/.config/kward-server/config/`
- 日志：`~/.config/kward-server/logs/server.log`
- 默认端口：8088（HTTP）/8765（WebSocket），可用
  `KWARD_HTTP_PORT` / `KWARD_WS_PORT` 覆盖。

## 打包内容

```
resources/
  gateway/kward-gateway   PyInstaller 单文件
  capture/kward-spike     C++ capture
  web/                    admin/config/viewer
  mediamtx/mediamtx       WebRTC/RTSP 服务
  app.asar                Electron main
```

## 注意

- AppImage 不是“零依赖”：KWin/PipeWire/GStreamer/VAAPI/ffmpeg 仍由宿主提供。
- 媒体默认走 WebRTC/UDP；不支持 WebRTC 时回退 WebSocket + WebCodecs/MSE。
- 托盘在缺少 StatusNotifier/AppIndicator 的桌面上可能不可用；窗口关闭时仍会隐藏，
  可用菜单里的“退出”或再次启动应用唤出。
