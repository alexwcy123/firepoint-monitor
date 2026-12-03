# -*- coding: utf-8 -*-
"""极简 Edge CDP 客户端（替代 Playwright，省掉 25 MB 的 node.exe）

原理：用系统自带 Edge 的 `--remote-debugging-port` 启动无头浏览器，
通过 WebSocket 直接发 Chrome DevTools Protocol 命令：
  Page.navigate / Runtime.evaluate / Page.captureScreenshot / Network.setCookies

只实现本项目用到的能力（导航、执行 JS、等待函数、截图、取元素矩形），
接口刻意模仿 Playwright，方便逐步替换。
"""
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time

import requests

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class CDPError(RuntimeError):
    pass


def find_edge():
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    raise CDPError("未找到 Microsoft Edge，无法截图")


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Page(object):
    def __init__(self, browser, session_id, viewport):
        self._b = browser
        self._sid = session_id
        self._vw, self._vh = viewport

    # ---------- 基础调用 ----------
    def call(self, method, params=None, timeout=30):
        return self._b._send(method, params or {}, self._sid, timeout)

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000.0)

    # ---------- JS ----------
    def evaluate(self, script, arg=None, timeout=30):
        s = script.lstrip()
        # 仅当整段是一个函数字面量时才包装成调用；裸表达式（如 (a && b ? c : 0)）要原样求值
        is_func = bool(re.search(r"\)\s*=>", s[:200]) or re.match(r"(?:async\s+)?function\b", s))
        if is_func:
            expr = "(%s)(%s)" % (script, json.dumps(arg, ensure_ascii=False)
                                 if arg is not None else "undefined")
        else:
            expr = script
        res = self.call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": True,
            "userGesture": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            d = res["exceptionDetails"]
            msg = (d.get("exception") or {}).get("description") or d.get("text") or "JS 异常"
            raise CDPError(msg[:300])
        return (res.get("result") or {}).get("value")

    def wait_for_function(self, script, arg=None, timeout=10, interval=0.25):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.evaluate(script, arg, timeout=max(3, timeout)):
                    return True
            except CDPError:
                pass
            time.sleep(interval)
        return False

    # ---------- 导航 ----------
    def goto(self, url, timeout=60):
        self.call("Page.navigate", {"url": url}, timeout=timeout)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._b._take_event("Page.loadEventFired"):
                break
            try:
                if self.evaluate("document.readyState") == "complete":
                    break
            except CDPError:
                pass
            time.sleep(0.2)
        # 给页面脚本留一点启动时间（原 Playwright 版本固定等 8s，这里由调用方控制）
        return True

    def wait_for_load_state(self, state="networkidle", timeout=8):
        """近似实现：等网络静默或超时（原代码里本来就是 try/except 软等待）"""
        try:
            self._b._wait_network_idle(timeout=min(timeout, 3))
        except Exception:
            pass

    # ---------- 元素与截图 ----------
    def bounding_box(self, selector):
        return self.evaluate("""(sel) => {
            const els = document.querySelectorAll(sel);
            for (const el of els) {
                const r = el.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) continue;
                if (el.offsetParent === null) continue;
                return {x: r.x, y: r.y, width: r.width, height: r.height};
            }
            return null;
        }""", selector)

    def screenshot(self, path=None):
        res = self.call("Page.captureScreenshot", {"format": "png", "fromSurface": True}, timeout=60)
        data = base64.b64decode((res or {}).get("data", ""))
        if path:
            with open(path, "wb") as f:
                f.write(data)
        return data


class Browser(object):
    def __init__(self, proc, ws, user_dir, port):
        self._proc = proc
        self._ws = ws
        self._user_dir = user_dir
        self._port = port
        self._id = 0
        self._events = []
        self._page_sid = None
        self._target_id = None
        self._closing = False

    # ---------- 协议收发 ----------
    def _send(self, method, params=None, session_id=None, timeout=30):
        if self._closing:
            raise CDPError("浏览器已关闭")
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method}
        if params:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id
        try:
            self._ws.send(json.dumps(msg))
        except Exception as e:
            raise CDPError("CDP 发送失败: %s" % e)
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise CDPError("CDP 超时: %s" % method)
            try:
                self._ws.settimeout(left)
                raw = self._ws.recv()
            except Exception as e:
                raise CDPError("CDP 接收失败: %s" % e)
            if not raw:
                raise CDPError("CDP 连接已断开")
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if data.get("id") == mid:
                if "error" in data:
                    err = data["error"]
                    raise CDPError("%s: %s" % (method, err.get("message") or err))
                return data.get("result") or {}
            self._events.append(data)
            if len(self._events) > 800:
                del self._events[:400]

    def _take_event(self, method):
        for i, ev in enumerate(self._events):
            if ev.get("method") == method:
                del self._events[i]
                return ev.get("params") or {}
        return None

    def _wait_network_idle(self, timeout=2.0, quiet=0.5):
        """等到 network 事件静默 quiet 秒（最多 timeout 秒）"""
        self._send("Network.enable", {}, self._page_sid, 10)
        start = time.time()
        last = time.time()
        while time.time() - start < timeout:
            try:
                self._ws.settimeout(0.2)
                raw = self._ws.recv()
                if raw:
                    ev = json.loads(raw)
                    if str(ev.get("method", "")).startswith("Network."):
                        last = time.time()
            except Exception:
                pass
            if time.time() - last >= quiet:
                return True
        return False

    # ---------- 启动 ----------
    @classmethod
    def launch(cls, headless=True, viewport=(1600, 900), cookies=None, timeout=30):
        exe = find_edge()
        port = _free_port()
        user_dir = tempfile.mkdtemp(prefix="firepoint-edge-")
        args = [
            exe,
            "--headless=new" if headless else "--new-window",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-features=Translate,MediaRouter",
            "--mute-audio",
            "--window-size=%d,%d" % viewport,
            "--remote-debugging-port=%d" % port,
            "--user-data-dir=%s" % user_dir,
            "about:blank",
        ]
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=CREATE_NO_WINDOW)
        ws_url = None
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = requests.get("http://127.0.0.1:%d/json/version" % port, timeout=2)
                ws_url = (r.json() or {}).get("webSocketDebuggerUrl")
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.3)
        if not ws_url:
            try:
                proc.kill()
            except Exception:
                pass
            shutil.rmtree(user_dir, ignore_errors=True)
            raise CDPError("Edge 启动超时（未拿到调试端口）")

        import websocket
        ws = websocket.create_connection(ws_url, timeout=timeout, max_size=None)
        b = cls(proc, ws, user_dir, port)
        b._viewport = viewport
        b._cookies = cookies or []
        return b

    def new_page(self):
        res = self._send("Target.createTarget", {"url": "about:blank"}, None, 20)
        self._target_id = res.get("targetId")
        att = self._send("Target.attachToTarget",
                         {"targetId": self._target_id, "flatten": True}, None, 20)
        self._page_sid = att.get("sessionId")
        if not self._page_sid:
            raise CDPError("无法连接到 Edge 页面")
        page = Page(self, self._page_sid, self._viewport)
        page.call("Page.enable", {}, 20)
        page.call("Runtime.enable", {}, 20)
        page.call("Network.enable", {}, 20)
        page.call("Emulation.setDeviceMetricsOverride", {
            "width": self._viewport[0], "height": self._viewport[1],
            "deviceScaleFactor": 1, "mobile": False,
        }, 20)
        if self._cookies:
            # Network.setCookies 只能在页面会话上生效（浏览器 target 不支持 Network 域）
            page.call("Network.setCookies", {"cookies": self._cookies}, 20)
        return page

    def close(self):
        self._closing = True
        try:
            self._ws.close()
        except Exception:
            pass
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self._proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW, timeout=15)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        shutil.rmtree(self._user_dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def cookies_from_state(state_file):
    """把 Playwright storage_state 的 cookies 转成 CDP Network.setCookies 格式"""
    try:
        st = json.load(open(state_file, encoding="utf-8"))
    except Exception:
        return []
    out = []
    for c in st.get("cookies") or []:
        item = {
            "name": c.get("name"), "value": c.get("value"),
            "domain": c.get("domain") or "120.79.217.177",
            "path": c.get("path") or "/",
        }
        if c.get("secure"):
            item["secure"] = True
        out.append(item)
    return out
