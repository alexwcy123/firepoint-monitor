# -*- coding: utf-8 -*-
"""系统托盘图标（Windows）

托盘菜单：
  · 打开监测界面
  · 立即检测火点
  · 实时监测（勾选开关）
  · 退出程序
"""
import os

try:
    import pystray
    from PIL import Image, ImageDraw
    HAVE_TRAY = True
except Exception:      # pystray 不可用时退化为"无托盘"模式
    HAVE_TRAY = False


def _icon_image(size: int = 64):
    """托盘/窗口图标：优先用随包的 app.png（与 exe 图标一致），
    缺失时退回内置绘制的火焰，保证任何环境都有图标。"""
    # 1) app.png（512/256 皆可，pystray 会缩放）
    try:
        from appdir import app_dir, bundle_dir, resolve_path
        cands = []
        try:
            cands.append(resolve_path("app.png"))
        except Exception:
            pass
        for d in (app_dir(), bundle_dir()):
            cands.append(os.path.join(d, "app.png"))
        for p in cands:
            if p and os.path.exists(p):
                im = Image.open(p).convert("RGBA")
                if im.size[0] > 0:
                    return im.resize((size, size), Image.LANCZOS)
    except Exception:
        pass

    # 2) app.ico
    try:
        from appdir import app_dir, bundle_dir
        for d in (app_dir(), bundle_dir()):
            p = os.path.join(d, "app.ico")
            if os.path.exists(p):
                im = Image.open(p).convert("RGBA")
                return im.resize((size, size), Image.LANCZOS)
    except Exception:
        pass

    # 3) 兜底：手绘火焰
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64.0
    d.ellipse([14 * s, 26 * s, 50 * s, 60 * s], fill=(255, 122, 0, 255))
    d.polygon([(32 * s, 4 * s), (46 * s, 34 * s), (18 * s, 34 * s)], fill=(255, 122, 0, 255))
    d.ellipse([22 * s, 34 * s, 42 * s, 58 * s], fill=(214, 40, 40, 255))
    d.polygon([(32 * s, 18 * s), (40 * s, 40 * s), (24 * s, 40 * s)], fill=(214, 40, 40, 255))
    return img


def build(monitor=None, on_open=None, on_quit=None):
    """构建托盘图标对象（pystray 不可用时返回 None）"""
    if not HAVE_TRAY:
        return None
    if on_open is None:
        def on_open():
            pass
    if on_quit is None:
        def on_quit():
            pass

    def _open(icon=None, item=None):
        try:
            on_open()
        except Exception:
            pass

    def _check(icon=None, item=None):
        try:
            monitor.check_once()
        except Exception:
            pass

    def _toggle(icon=None, item=None):
        try:
            if monitor and monitor.status().get("running"):
                monitor.stop()
            elif monitor:
                monitor.start()
        except Exception:
            pass

    def _quit(icon=None, item=None):
        try:
            on_quit()
        finally:
            try:
                icon.stop()
            except Exception:
                pass

    menu = pystray.Menu(
        pystray.MenuItem("打开监测界面", _open, default=True),
        pystray.MenuItem("立即检测火点", _check),
        pystray.MenuItem("实时监测", _toggle,
                         checked=lambda item: bool(monitor and monitor.status().get("running"))),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出程序", _quit),
    )
    icon = pystray.Icon("火点监测日报", _icon_image(), "火点监测日报", menu)
    return icon
