"use strict";

const { app, BrowserWindow, Menu, Tray, dialog, shell } = require("electron");
const { spawn, spawnSync } = require("child_process");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const HEADLESS = process.argv.includes("--headless");
const HTTP_PORT = Number(process.env.KWARD_HTTP_PORT || 8088);
const WS_PORT = Number(process.env.KWARD_WS_PORT || 8765);
const LOG_DIR = path.join(app.getPath("userData"), "logs");
const CONFIG_DIR = path.join(app.getPath("userData"), "config");
const LOG_FILE = path.join(LOG_DIR, "server.log");

let mainWindow = null;
let tray = null;
let gateway = null;
let quitting = false;
let gatewayLog = null;

function resourcePath(...parts) {
  return path.join(process.resourcesPath, ...parts);
}

function projectPath(...parts) {
  return path.join(__dirname, "..", ...parts);
}

function capturePath() {
  return app.isPackaged
    ? resourcePath("capture", "kward-spike")
    : projectPath("server", "spike", "build", "kward-spike");
}

function webPath() {
  return app.isPackaged ? resourcePath("web") : projectPath("web");
}

function mediamtxPath() {
  return app.isPackaged
    ? resourcePath("mediamtx", "mediamtx")
    : projectPath("server", "vendor", "mediamtx");
}

function gatewayCommand() {
  if (app.isPackaged) {
    const binary = resourcePath("gateway", "kward-gateway");
    return { command: binary, args: [], requiresFile: true };
  }
  const python = process.env.KWARD_PYTHON || "/usr/bin/python3";
  return { command: python, args: [projectPath("server", "gateway.py")], requiresFile: false };
}

function lanAddress() {
  const interfaces = os.networkInterfaces();
  let fallback = "127.0.0.1";
  for (const name of Object.keys(interfaces)) {
    for (const entry of interfaces[name] || []) {
      if (entry.family === "IPv4" && !entry.internal) {
        fallback = entry.address;
        if (name.startsWith("en") || name.startsWith("wl")) return entry.address;
      }
    }
  }
  return fallback;
}

function appendLog(text) {
  if (gatewayLog) gatewayLog.write(text);
}

function runtimeIssues() {
  const issues = [];
  const capture = capturePath();
  if (!fs.existsSync(capture)) {
    issues.push(`capture 二进制不存在：${capture}`);
  } else {
    try {
      fs.accessSync(capture, fs.constants.X_OK);
    } catch {
      try {
        fs.chmodSync(capture, 0o755);
      } catch {
        issues.push(`capture 不可执行：${capture}`);
      }
    }
  }

  if (!process.env.WAYLAND_DISPLAY && process.env.XDG_SESSION_TYPE !== "wayland") {
    issues.push("当前不是 Wayland 会话；KWARD 需要 KDE Plasma Wayland。");
  }

  const checks = [
    ["parec", ["--version"], "音频捕获需要 pulseaudio-utils/parec"],
    ["pactl", ["--version"], "需要 pactl 查找默认 sink"],
    ["gst-inspect-1.0", ["--version"], "需要 GStreamer"],
    ["ffmpeg", ["-version"], "WebRTC 发布需要 ffmpeg"],
  ];
  for (const [command, args, hint] of checks) {
    const result = spawnSync(command, args, { encoding: "utf8" });
    if (result.error || result.status !== 0) issues.push(`${hint}（找不到 ${command}）`);
  }

  const plugins = ["pipewiresrc", "vapostproc", "vah264enc", "mp4mux"];
  for (const plugin of plugins) {
    const result = spawnSync("gst-inspect-1.0", [plugin], { encoding: "utf8" });
    if (result.error || result.status !== 0) {
      issues.push(`缺少 GStreamer 插件：${plugin}`);
    }
  }

  return issues;
}

function waitForServer(timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + timeoutMs;
    const attempt = () => {
      const request = http.get(
        { host: "127.0.0.1", port: HTTP_PORT, path: "/api/info", timeout: 800 },
        (response) => {
          response.resume();
          if (response.statusCode === 200) {
            resolve();
          } else {
            retry();
          }
        },
      );
      request.on("error", retry);
      request.on("timeout", () => {
        request.destroy();
        retry();
      });
    };
    const retry = () => {
      if (Date.now() > deadline) {
        reject(new Error(`服务端在 ${timeoutMs}ms 内没有就绪（端口 ${HTTP_PORT}）`));
        return;
      }
      setTimeout(attempt, 250);
    };
    attempt();
  });
}

async function startGateway() {
  fs.mkdirSync(LOG_DIR, { recursive: true });
  fs.mkdirSync(CONFIG_DIR, { recursive: true });
  gatewayLog = fs.createWriteStream(LOG_FILE, { flags: "a" });

  const spec = gatewayCommand();
  if (spec.requiresFile && !fs.existsSync(spec.command)) {
    throw new Error(`找不到 gateway 二进制：${spec.command}`);
  }

  const env = {
    ...process.env,
    KWARD_CAPTURE: capturePath(),
    KWARD_MEDIAMTX: mediamtxPath(),
    KWARD_WEB_DIR: webPath(),
    KWARD_CONFIG_DIR: CONFIG_DIR,
    KWARD_HTTP_PORT: String(HTTP_PORT),
    KWARD_WS_PORT: String(WS_PORT),
  };

  gateway = spawn(spec.command, spec.args, {
    cwd: app.getPath("userData"),
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });

  gateway.stdout.on("data", (data) => {
    process.stdout.write(data);
    appendLog(data.toString());
  });
  gateway.stderr.on("data", (data) => {
    process.stderr.write(data);
    appendLog(data.toString());
  });
  gateway.on("exit", (code, signal) => {
    if (quitting) return;
    const message = `KWARD 服务端已退出：code=${code} signal=${signal}\n日志：${LOG_FILE}`;
    console.error(message);
    if (!HEADLESS && !mainWindow?.isDestroyed()) {
      dialog.showErrorBox("KWARD 服务端退出", message);
    }
    app.quit();
  });

  await waitForServer();
  return spec;
}

function showAdmin() {
  if (!mainWindow) {
    mainWindow = new BrowserWindow({
      width: 1120,
      height: 760,
      minWidth: 900,
      minHeight: 600,
      title: "KWARD Server",
      icon: path.join(__dirname, "assets", "icon.png"),
      backgroundColor: "#0a0e0f",
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });

    mainWindow.loadURL(`http://127.0.0.1:${HTTP_PORT}/admin`);
    mainWindow.on("close", (event) => {
      if (!quitting) {
        event.preventDefault();
        mainWindow.hide();
      }
    });
    mainWindow.webContents.setWindowOpenHandler(({ url }) => {
      shell.openExternal(url);
      return { action: "deny" };
    });
  }

  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function createTray() {
  try {
    tray = new Tray(path.join(__dirname, "assets", "tray.png"));
    tray.setToolTip(`KWARD Server · ${lanAddress()}:${HTTP_PORT}`);
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: "打开服务端控制台", click: showAdmin },
      {
        label: "打开客户端配置页",
        click: () => shell.openExternal(`http://${lanAddress()}:${HTTP_PORT}/config.html`),
      },
      { type: "separator" },
      { label: "退出", click: () => app.quit() },
    ]));
    tray.on("click", showAdmin);
  } catch (error) {
    console.warn("tray unavailable", error);
  }
}

function buildMenu() {
  const template = [
    {
      label: "KWARD",
      submenu: [
        { label: "打开服务端控制台", click: showAdmin },
        {
          label: "在浏览器打开控制台",
          click: () => shell.openExternal(`http://127.0.0.1:${HTTP_PORT}/admin`),
        },
        {
          label: "打开客户端配置页",
          click: () => shell.openExternal(`http://${lanAddress()}:${HTTP_PORT}/config.html`),
        },
        { type: "separator" },
        { role: "quit", label: "退出" },
      ],
    },
    {
      label: "视图",
      submenu: [{ role: "reload" }, { role: "toggleDevTools" }],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => showAdmin());

  app.whenReady().then(async () => {
    app.setName("KWARD Server");
    app.setAppUserModelId("ltd.gofor.kward.server");

    if (!fs.existsSync(mediamtxPath())) {
      console.error(`MediaMTX binary missing: ${mediamtxPath()}`);
    }
    const issues = runtimeIssues();
    if (issues.length > 0) {
      const message = `KWARD 无法启动：\n\n- ${issues.join("\n- ")}\n\n安装提示（Arch）：\n` +
        "gst-plugin-pipewire gst-plugin-va gst-plugins-bad gst-plugins-good pulseaudio-utils";
      console.error(message);
      if (!HEADLESS) dialog.showErrorBox("KWARD 运行环境不满足", message);
      app.quit();
      return;
    }

    try {
      await startGateway();
    } catch (error) {
      const message = `${error.message}\n日志：${LOG_FILE}`;
      console.error(message);
      if (!HEADLESS) dialog.showErrorBox("KWARD 服务端启动失败", message);
      app.quit();
      return;
    }

    if (HEADLESS) {
      console.log(`KWARD_HEADLESS_READY http://${lanAddress()}:${HTTP_PORT}/admin`);
      Menu.setApplicationMenu(null);
    } else {
      buildMenu();
      createTray();
      showAdmin();
    }
  });

  app.on("activate", () => showAdmin());
  app.on("window-all-closed", () => {
    // Keep running in the tray while clients are connected.
  });
  app.on("before-quit", () => {
    quitting = true;
    if (gateway) {
      gateway.kill("SIGTERM");
      setTimeout(() => {
        if (gateway && gateway.exitCode === null) gateway.kill("SIGKILL");
      }, 2000).unref();
    }
  });
}
