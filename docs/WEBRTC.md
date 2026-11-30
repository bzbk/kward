# WebRTC/UDP 媒体与虚拟音频

## 为什么改

WebSocket 媒体走 TCP：丢包/抖动时 TCP 重传会造成队头阻塞，延迟会累积。
现在浏览器/Android 默认走 WebRTC（UDP/SRTP），WebSocket 只保留控制/鉴权。

浏览器不能直接收裸 UDP；WebRTC 是浏览器可用的 UDP 媒体方案。

## 服务端链路

每个客户端：

```
capture（C++）
  KWin 虚拟输出 → pipewiresrc → vapostproc → vah264enc → H.264/Annex B
        ├─ ffmpeg video：H.264 copy → RTSP video path
        └─ ffmpeg audio：Pulse → Opus → RTSP audio path
              └─ MediaMTX → 两条独立 WHEP（video / audio）→ 浏览器
```

- MediaMTX 由 gateway 启动，RTSP 8554、WebRTC HTTP 8889、UDP 8189。
- 视频 ffmpeg：`-f h264 -i pipe:0 -c:v copy`，不混音频。
- 音频 ffmpeg：`-f pulse -i <source> -c:a libopus`，单独发布。
- 这样音频输入不会阻塞视频时间线；实测视频 60fps、音频独立。
- 视频和音频各一条 WHEP URL：`http://<server>:8889/<path>/whep`。
- WebSocket 只传 register/config/ping；媒体不再走 WS（WebRTC 客户端）。

## 虚拟音频设备

gateway 启动时通过 Pulse/PipeWire 创建 null sink：

```
KWARD Virtual Audio
```

- 在系统音频设置里选择它作为输出，应用的音频进入该设备；
- gateway 默认捕获它的 `.monitor`；
- 管理页可切换捕获源：虚拟设备 / 系统默认输出 / 任意 monitor；
- 切换时 kill 当前 `parec`/ffmpeg，音频任务重启。

验证：`paplay --device=KWARD_Virtual_Audio tone.wav`，
`parec -d KWARD_Virtual_Audio.monitor` 得到非零 RMS（实测 RMS≈2042）。

## 客户端

- 页面检测 `RTCPeerConnection`，默认 `transport:"webrtc"`；
- 服务端返回 `{transport:"webrtc", webrtcPath, webrtcAudioPath, webrtcPort}`；
- 页面创建两个 recvonly PeerConnection：video 和 audio，分别 POST WHEP；
- `<video>` 播放视频，隐藏的 `<audio>` 播放音频；画面上没有 HUD；
- 视频 receiver `jitterBufferTarget=0`，音频 receiver 20ms；
- 不支持/失败时自动回退 WebSocket + WebCodecs/MSE，并清理旧 publisher。

## 实测

- 桌面 Chrome：video 800x600@60fps；video/audio 两条 WHEP 均 connected。
- Surface Duo WebView：video 1800x1350@60fps，audio track live。
- 播放 440 Hz 到虚拟设备后，Android 入站音频：
  `audioLevel=0.089`、`totalAudioEnergy≈0.0236`，音频字节持续增长。
- 桌面 video `jitterBufferDelay/frames` 约 9ms；Android 约 68ms（Wi-Fi）。
- AppImage 0.4.1 包含上述改动。

## 限制

- WHEP 路径用随机 secret，但 MediaMTX 本身没有账号体系；适合可信局域网。
- 有音频时每客户端 3 个进程（capture + 视频 ffmpeg + 音频 ffmpeg）。
- 音频/视频是两条独立路径，不保证严格 A/V 同步；WebRTC jitter buffer 仍会波动。
- 没有做长时间 UDP 丢包/延迟漂移测试；Wi-Fi 下 Android jitter buffer 实测约 68ms。
