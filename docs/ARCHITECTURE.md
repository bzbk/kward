# KWARD 架构

## 1. 目标

在 KDE Plasma Wayland 上为每个客户端创建独立虚拟输出（扩展屏），推送 H.264 视频
和桌面音频；客户端只负责显示，配置在独立页面完成。

- 纯净画面：`/` 无 HUD、按钮、浮层；
- 独立配置：`/config.html`，可手动填服务器地址；
- 动态 PIN 配对 + 长期 token；
- 每客户端一块独立屏、独立 capture 进程；
- 音频走系统 monitor。

## 2. 虚拟输出

Wayland 下虚拟输出只能由合成器创建。KWin 暴露
`zkde_screencast_unstable_v1`：

```
stream_virtual_output(name, width, height, scale, pointer_mode)
  -> stream event: object serial / node id
  -> 同进程 pipewiresrc 消费
```

`krfb-virtualmonitor`/KRDP 都走这套。KWARD capture 用 `wayland-scanner` 生成协议
代码，直接调用，不依赖 KWayland C++ 封装。

## 3. 每客户端一个 capture 进程

```
浏览器/手机 --register--> gateway --spawn--> capture
                                             ├─ Virtual-KWARD-<id>
                                             ├─ pipewiresrc → vapostproc → vah264enc
                                             ├─ Annex B（WebCodecs）或 fMP4（MSE）
                                             └─ stdout: 21B header + payload
gateway <-- framed packets -- capture
   │ WebSocket
   ▼
该客户端
```

- 每个客户端有自己的分辨率、帧率、码率、格式、音频开关；
- 断开只销毁自己的 capture / 虚拟屏；
- 进程隔离，崩溃互不影响；代价是每客户端一份编码/合成开销。

`vapostproc` 负责 DMA-BUF/VAMemory 与编码器之间的协商；直接 `pipewiresrc ! vah264enc`
会报 `no more input formats`。

帧率限制在 `vapostproc` src pad 的 buffer probe 上做整数累加，避免 `videorate`
在缺少 framerate caps 时不生效。

## 4. 鉴权

### 动态 PIN

- gateway 启动生成 6 位 PIN，写入 `~/.config/kward/pin`（0600），打印到终端；
- 每 `KWARD_PIN_ROTATE` 秒（默认 60）轮换；
- `POST /api/pair` 校验 PIN，发放长期 token；
- `/api/pin` 只允许 localhost 读取。

### 长期 token

- `secrets.token_urlsafe(32)`，保存到 `~/.config/kward/tokens.json`（0600）；
- 最多 64 个，按创建时间淘汰最旧；
- 客户端存 localStorage；服务器重启后仍有效；
- WebSocket 必须带 `?token=...`，否则 `close(4001)`。

### 配置页

`/config.html`：

- 手动输入服务器地址；
- 显示动态 PIN 输入、授权状态；
- 画质/帧率/音频；
- 配对调用目标服务器的 `/api/pair`（API 带 CORS）；
- 连接时把 token/server/wsPort/参数放进 URL hash，跳到目标服务器的 `/`；
- 画面页把 hash 参数写入该 origin 的 localStorage，之后直接 `/` 即可。

## 5. 音频

- 服务端 `parec -d <default sink>.monitor --format=s16le --rate=48000 --channels=2 --latency-msec=20`；
- 每 20 ms 读取 3840 字节，封装成音频包（flags bit1=1）；
- 所有 `audio=True` 的客户端共享同一份音频；
- 客户端 WebAudio：Int16 → Float32、双声道 AudioBuffer、`currentTime` 调度，
  约 80 ms 抖动缓冲；
- 首次点击画面时 `AudioContext.resume()`，绕过浏览器自动播放限制。

## 6. 传输格式

### 二进制头（21 字节）

```
u32 length
u64 pts_us
u64 wall_us
u8  flags    # bit0=video keyframe, bit1=audio
bytes payload
```

- 视频：H.264 Annex B（WebCodecs）或 fMP4 分片（MSE）；
- 音频：PCM s16le 48k stereo，20 ms。

### 控制消息

```json
{"t":"register","display":{width,height,dpr,maxFps,quality,audio,transport}}
{"t":"config","width":...,"height":...,"maxFps":...,"bitrate":...,"format":"annexb|mse","audio":true}
{"t":"ping","ts":...} / {"t":"pong","ts":...,"server":...}
```

## 7. 客户端

### 画面页 `/`

- 只有 `<canvas>`（WebCodecs）或 `<video>`（MSE），黑底，无任何 UI；
- 读 localStorage 的 server/token/参数，缺 token 跳 `/config.html`；
- auth 失败跳 `/config.html?error=auth`；
- 首次 pointerdown：启用音频、请求全屏、`video.play()`；
- 不显示状态/错误，错误交给配置页。

### 配置页 `/config.html`

独立页面，无视频；所有配置/配对/授权状态在这里。

### Android

WebView 壳，默认打开 `/config.html`；全屏、常亮、允许 HTTP 明文；
WebView 没有 WebCodecs H.264，自动走 MSE；音频用 WebAudio。

## 8. 安全与限制

- 仅 HTTP，无 TLS；token 长期有效，适合可信局域网；
- PIN 只用于首次配对，token 泄漏等于长期授权；
- 音频/视频无严格 A/V 同步，只有接收缓冲；
- 第二块及之后的虚拟输出可能没有壁纸/panel，初始黑屏；
- 未实现输入注入；未实现 token 撤销 UI。

## 9. Electron 桌面发行版

`electron/` 把服务端包装成可独立分发的 AppImage：

```
Electron main
  ├─ spawn PyInstaller gateway (resources/gateway/kward-gateway)
  │    env: KWARD_CAPTURE / KWARD_WEB_DIR / KWARD_CONFIG_DIR / ports
  ├─ BrowserWindow -> http://127.0.0.1:8088/admin
  ├─ Tray -> 显示控制台 / 客户端配置页 / 退出
  └─ before-quit -> kill gateway
```

- gateway 用 PyInstaller `--onefile` 打包，内置 Python 和 websockets；
- capture 二进制和 `web/` 作为 `extraResources` 一起分发；
- token/PIN 放 Electron userData 下，不污染命令行版的 `~/.config/kward`；
- AppImage 只解决“应用分发”，不解决 KWin/PipeWire/GStreamer/VAAPI 的宿主依赖；
  启动时做 `parec`/`pactl`/GStreamer 插件存在性检查。

## 10. 已知限制（发行版）

- AppImage 体积约 150 MB（Electron + PyInstaller gateway）。
- 首次启动需要解压 PyInstaller onefile 到 /tmp，启动比直接跑 Python 慢。
- 系统没有 FUSE 时需要 `--appimage-extract-and-run`。
- 没有代码签名/自动更新；AppImage 是自签构建产物。

## 11. WebRTC/UDP 媒体路径（2026-11-30）

WebSocket 媒体在弱网下会因 TCP 重传产生队头阻塞。当前默认方案：

- WebSocket：注册、配置、ping、鉴权；
- 媒体：每个客户端 `capture → ffmpeg → MediaMTX → WebRTC/UDP → WHEP`；
- 音频：`KWARD Virtual Audio` null sink，管理员选择捕获源；
- WHEP 路径带随机 secret；
- 不支持 WebRTC 时回退 WebSocket + WebCodecs/MSE。

细节见 `docs/WEBRTC.md`。
