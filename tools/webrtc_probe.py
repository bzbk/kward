#!/usr/bin/env python3
"""Probe one KWARD WebRTC viewer through the Chromium CDP.

Usage: webrtc_probe.py --token TOKEN [--port 8088] [--cdp 9228]
"""
import argparse
import asyncio
import json
import urllib.request

from websockets.asyncio.client import connect


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", required=True)
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument("--ws-port", type=int, default=8765)
    parser.add_argument("--cdp", type=int, default=9228)
    parser.add_argument("--wait", type=float, default=8.0)
    parser.add_argument("--audio", action="store_true")
    parser.add_argument("--width", type=int, default=0)
    parser.add_argument("--height", type=int, default=0)
    args = parser.parse_args()

    origin = f"http://127.0.0.1:{args.port}"
    new_page = urllib.request.Request(
        f"http://127.0.0.1:{args.cdp}/json/new?{origin}/config.html", method="PUT"
    )
    target = json.load(urllib.request.urlopen(new_page))
    ws = await connect(target["webSocketDebuggerUrl"], max_size=None)

    counter = 0

    async def cmd(method: str, params: dict | None = None) -> dict:
        nonlocal counter
        counter += 1
        request_id = counter
        await ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        while True:
            message = json.loads(await ws.recv())
            if message.get("id") == request_id:
                return message

    async def evaluate(expression: str, await_promise: bool = False):
        result = await cmd(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
            },
        )
        return result["result"]["result"].get("value")

    await cmd("Runtime.enable")
    await cmd("Page.enable")
    await asyncio.sleep(1)

    setup = f"""
      localStorage.setItem('kward.server', {json.dumps(origin)});
      localStorage.setItem('kward.wsPort', {json.dumps(str(args.ws_port))});
      localStorage.setItem('kward.token', {json.dumps(args.token)});
      localStorage.setItem('kward.quality', '70');
      localStorage.setItem('kward.width', {json.dumps(str(args.width))});
      localStorage.setItem('kward.height', {json.dumps(str(args.height))});
      localStorage.setItem('kward.fps', '60');
      localStorage.setItem('kward.audio', {json.dumps('1' if args.audio else '0')});
      location.href = '/?v=probe';
    """
    await evaluate(setup)
    await asyncio.sleep(args.wait)

    for kind in ("mousePressed", "mouseReleased"):
        await cmd(
            "Input.dispatchMouseEvent",
            {"type": kind, "x": 400, "y": 300, "button": "left", "clickCount": 1},
        )
    await asyncio.sleep(2)

    debug = json.loads(await evaluate("JSON.stringify(window.__kwardDebug())"))
    video = json.loads(
        await evaluate(
            "JSON.stringify({"
            "width:document.getElementById('video').videoWidth,"
            "height:document.getElementById('video').videoHeight,"
            "paused:document.getElementById('video').paused,"
            "tracks:document.getElementById('video').srcObject"
            "?document.getElementById('video').srcObject.getTracks().map(t=>t.kind+':'+t.readyState)"
            ":[]})"
        )
    )
    stats = await evaluate(
        "(async()=>JSON.stringify(await window.__kwardWebrtcStats()))()", await_promise=True
    )
    print(json.dumps({"debug": debug, "video": video, "stats": json.loads(stats)}, indent=2))
    await ws.close()


if __name__ == "__main__":
    asyncio.run(main())
