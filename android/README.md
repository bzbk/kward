# KWARD Android WebView client

最小 Android 客户端：一个全屏 WebView，加载 KWARD Web 客户端。
Web 客户端会自动选择 MSE（Android 没有 WebCodecs H.264）。

## 构建

不依赖 Gradle/AGP，直接用 Android SDK build-tools：

```bash
cd android
./build.sh
# 产物：build/kward.apk
```

默认使用 `/opt/android-sdk`、build-tools 36.0.0、platform android-36；
可通过 `ANDROID_HOME` / `KWARD_BUILD_TOOLS` / `KWARD_PLATFORM` 覆盖。

## 安装与启动

```bash
adb install -r build/kward.apk
adb shell am start -n ltd.gofor.kward/.MainActivity \
  --es url 'http://192.168.1.100:8088/?q=70&fps=60'
```

不传 `url` 时默认打开 `http://192.168.1.100:8088/config.html`。
配置页可手动输入服务器地址、动态 PIN、画质/帧率/音频；配对后保存长期 token。

## 说明

- `minSdk 26`，`targetSdk 36`；Surface Duo（Android 12）实测可用。
- 全屏沉浸、保持屏幕常亮、允许 HTTP 明文（局域网）。
- 这是 MVP 壳；后续原生 MediaCodec + SurfaceView 版本会替换 WebView。
