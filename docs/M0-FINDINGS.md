# M0 技术验证记录

日期：2026-11-30
机器：Arch Linux，KDE Plasma 6.8.3 Wayland，Intel Arc A770 + UHD 730

## 1. 虚拟输出（真扩展，不是镜像）

用 KDE 自带的 `krfb-virtualmonitor` 验证 KWin 的虚拟输出能力：

```bash
krfb-virtualmonitor --resolution 1920x1200 --name KWARD-M0 --password x --port 5901
kscreen-doctor -o
```

结果：

```
Output: 1 Virtual-KWARD-M0 67413f03-fd9a-4daf-8102-ba2dce244b9a
    connected
    Geometry: 1920,0 1920x1200
Output: 2 HDMI-A-1 ...
    Geometry: 0,0 1920x1080
```

结论：KWin 创建了一块独立的 1920x1200 输出，位于物理屏右侧，是真正的扩展屏；
`krfb-virtualmonitor` 只是把它通过 VNC 暴露出来。

## 2. VAAPI H.264 编码

```bash
gst-launch-1.0 -q videotestsrc num-buffers=300 \
  ! video/x-raw,width=1920,height=1200,format=NV12,framerate=60/1 \
  ! vah264enc bitrate=12000 rate-control=cbr key-int-max=60 \
  ! h264parse config-interval=-1 \
  ! filesink location=/tmp/kward-m0.h264
```

结果：300 帧 1920x1200，耗时约 1.2 s（≈250 fps 编码），文件 8.0 MB。
`vah264enc` 走 A770 VAAPI；另有 `vah264lpenc` 低功耗编码器可用。

## 3. PipeWire 采集：默认会话拿不到 KWin 的流

KWin 虚拟输出的 PipeWire 节点：

```
pw-cli info 104
  media.class = "Stream/Output/Video"
  media.name = "kwin-screencast-Virtual-KWARD-M0"
  node.name = "kwin_wayland"
  object.serial = "2748"
```

直接从默认 PipeWire 会话连这个节点：

```bash
gst-launch-1.0 -q pipewiresrc path=104 ! fakesink
# 错误：stream error: target not found
```

`pipewiresrc` 在 `vah264enc` 下曾出现
`handle_format_change: assertion 'gst_caps_is_fixed (pwsrc->caps)' failed`，
但最终没有输出帧。

**结论**：这个节点是 KWin 为 screencast 客户端创建的，权限/remote 是隔离的；
必须在创建虚拟输出的同一个 Wayland 客户端里拿到 **PipeWire fd + node id**，
再交给 `pipewiresrc fd=<fd> path=<node>`。这正是 `krfb` 的做法：
`KWayland::Client::Screencasting::createVirtualMonitorStream()`。

因此 KWARD 服务端不能简单地 `pipewiresrc path=<id>` 抓默认会话，必须自己持有
`zkde_screencast_unstable_v1` 会话。

## 4. 环境清单

| 组件 | 版本/状态 |
|---|---|
| KWin / plasma-workspace | 6.8.3 |
| xdg-desktop-portal-kde | 6.8.3 |
| PipeWire | 1.6.11 |
| GStreamer | 1.28.9 |
| `vah264enc` / `webrtcbin` / `pipewiresrc` | 可用（`gst-plugin-va`、`gst-plugins-bad`、`gst-plugin-pipewire`） |
| Qt6 / KWayland / KPipeWire | 6.12.0 / 6.8.3 / 6.8.3 |
| Rust | 未安装；MVP 不依赖 |
| libei | 1.6.0 |

注：`gst-plugin-pipewire` 的 1.6.11-2 包在镜像上 404，已从 Arch Linux Archive
手动安装匹配版本。

## 5. 自研 spike：虚拟输出创建成功，采集仍被 PipeWire 卡住

`server/spike/` 是一个不依赖 KWayland 封装的最小 Wayland 客户端，直接绑定
`zkde_screencast_unstable_v1` v6，调用
`stream_virtual_output_with_description("KWARD-Spike", 1920x1200, dpr=1, cursor=metadata)`。

结果：

```
[kward] bound zkde_screencast_unstable_v1 v6
[kward] stream serial=2832
[kward] stream created, node=120
```

说明 **KWin 允许普通 Wayland 客户端创建虚拟输出**，不需要 KDE 应用身份。

同一进程里直接接 `vah264enc` 会失败：

```
pipewiresrc target-object=2832 ! vah264enc ...
# stream error: no more input formats
```

原因是 `vah264enc` 的 sink caps 同时提供 `VAMemory` / `DMABuf(DMA_DRM)` / 系统内存，
`pipewiresrc` 选中的内存类型与 KWin 的 DMA-BUF 流对不上。中间加 `vapostproc` 做
VAAPI 内存协商即可：

```
pipewiresrc target-object=<serial> ! vapostproc ! vah264enc ...
```

实测成功：120 帧、1920x1200、H.264，文件 1.9 MB；抓到的画面是当前锁屏
（黑底大时钟），说明 PipeWire 采集和 VAAPI 编码链路已经打通。

这一步也回答了“为什么不自己伪装显示器”：KWin 的虚拟输出就是 Linux 侧的
“假显示器”，PipeWire 给我们的就是 GPU 的 DMA-BUF；不需要再写内核驱动。

## 6. 下一步（M1）

1. 把 spike 改成持续输出：`appsink` 取 H.264，按长度前缀写到 stdout。
2. Python 网关读流，WebSocket 广播；`web/` 页面用 WebCodecs 解码到 canvas。
3. 手机 Chrome 打开页面验证，测首帧和端到端延迟。
