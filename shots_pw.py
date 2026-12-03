# -*- coding: utf-8 -*-
"""Playwright 截图后端（可选通道，替代 edge_cdp 驱动 Edge）

为什么需要这个后端：
  · edge_cdp 用「TCP 调试端口 + 浏览器级 WebSocket + 页面会话」驱动系统 Edge；
    个别 Edge 版本/环境下，页面会话的命令（Page.enable 等）会一直无响应，
    表现为 `CDPError CDP 接收失败: Connection timed out`，截图链路整段失败。
  · Playwright 用「管道 + 自带浏览器内核（或 channel=msedge）」驱动，链路更稳；
    本模块把 Playwright 适配成与 `edge_cdp.Browser` 相同的接口，
    shots.py 无需改动算法，只换后端。

接口对齐（shots.py 只用到这些）：
  Browser.launch(viewport, cookies) -> Browser
  Browser.new_page() -> Page；Browser.close()
  Page.goto(url, timeout=ms) / wait_for_timeout(ms) / wait_for_load_state(state, timeout=ms)
  Page.evaluate(js, arg=None) / wait_for_function(js, arg, timeout=秒)
  Page.bounding_box(selector) / screenshot(path=...)

用法（config.json → query.shot_backend）：
  "auto"       Playwright 可用就用，不可用回退 edge_cdp（默认）
  "playwright" 强制 Playwright，失败直接报错
  "edge"       强制 edge_cdp（旧行为）

依赖：pip install playwright，并且
  · 若用 channel="msedge"：本机装 Edge 即可（不额外下载浏览器内核）；
  · 否则先执行 `python -m playwright install chromium`（体积较大）。
"""
import json
import os

VIEW_W, VIEW_H = 1600, 900


def _log(*a):
    print(*a, flush=True)


class PlaywrightPage(object):
    """把 Playwright Page 适配成 edge_cdp.Page 的调用方式"""

    def __init__(self, page):
        self._page = page

    # ---- 导航/等待 ----
    def goto(self, url, timeout=60000):
        self._page.goto(url, wait_until="domcontentloaded", timeout=timeout)

    def wait_for_timeout(self, ms):
        self._page.wait_for_timeout(ms)

    def wait_for_load_state(self, state="networkidle", timeout=8000):
        self._page.wait_for_load_state(state=state, timeout=timeout)

    def wait_for_function(self, js, arg=None, timeout=10):
        # shots.py 传的是「秒」（edge_cdp 口径），Playwright 要毫秒
        ms = int(timeout * 1000) if timeout and timeout < 1000 else int(timeout or 10000)
        self._page.wait_for_function(js, arg=arg, timeout=ms)

    # ---- 执行脚本 ----
    def evaluate(self, js, arg=None):
        if arg is None:
            return self._page.evaluate(js)
        return self._page.evaluate(js, arg)

    # ---- 元素/截图 ----
    def bounding_box(self, selector):
        try:
            return self._page.locator(selector).first.bounding_box()
        except Exception:
            return None

    def screenshot(self, path=None):
        kwargs = {"path": path} if path else {}
        return self._page.screenshot(**kwargs)

    def close(self):
        try:
            self._page.close()
        except Exception:
            pass


class PlaywrightBrowser(object):
    def __init__(self, pw, browser, context):
        self._pw = pw
        self._browser = browser
        self._context = context

    def new_page(self):
        return PlaywrightPage(self._context.new_page())

    def close(self):
        for fn in (lambda: self._context.close(),
                   lambda: self._browser.close(),
                   lambda: self._pw.stop()):
            try:
                fn()
            except Exception:
                pass


def launch(viewport=(VIEW_W, VIEW_H), cookies=None, headless=True, channel="msedge",
           timeout_ms=60000):
    """启动浏览器；channel="msedge" 用系统 Edge，None 则用 Playwright 自带 Chromium"""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        kwargs = {"headless": bool(headless), "timeout": timeout_ms}
        if channel:
            kwargs["channel"] = channel
        browser = pw.chromium.launch(**kwargs)
        context = browser.new_context(
            viewport={"width": int(viewport[0]), "height": int(viewport[1])},
            device_scale_factor=1,
        )
        if cookies:
            clean = []
            for c in cookies:
                item = {"name": c["name"], "value": c.get("value", ""),
                        "domain": c.get("domain") or "120.79.217.177",
                        "path": c.get("path") or "/"}
                if c.get("secure"):
                    item["secure"] = True
                if c.get("httpOnly"):
                    item["httpOnly"] = True
                clean.append(item)
            try:
                context.add_cookies(clean)
            except Exception as e:
                _log("  [截图] Playwright 写入 cookie 失败（继续，页面可能跳登录）: %s" % e)
        _log("  [截图] 已用 Playwright(%s) 启动浏览器" % (channel or "chromium"))
        return PlaywrightBrowser(pw, browser, context)
    except Exception:
        try:
            pw.stop()
        except Exception:
            pass
        raise
