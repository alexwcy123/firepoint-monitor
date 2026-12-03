# -*- coding: utf-8 -*-
"""火点监测日报生成器 —— 浏览器前端（零额外 GUI 依赖）

用 Python 标准库起一个本地 HTTP 服务，浏览器即为界面：
  · 原生日期选择器（选择报告日期）
  · 区县多选、自定义输出目录（常用位置快捷选择 / 手动输入）
  · “生成报告” / “重新登录” 按钮，运行日志实时推送（SSE）
  · 登录验证码以图片形式展示，前端输入即可

无需 tkinter / Qt，打包体积小、可移植。带命令行参数（--date 等）时自动走 CLI。
"""
import json
import os
import queue
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- 启动计时（诊断用；写 state/startup.log，正常使用无副作用）----
_T0 = time.time()
_MARK_FIRST = [True]


def _mark(name):
    try:
        if getattr(sys, "frozen", False):
            d = os.path.join(os.path.dirname(sys.executable), "state")
        else:
            d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
        os.makedirs(d, exist_ok=True)
        # 每次启动覆盖，只保留本次的启动耗时，文件不会膨胀
        mode = "w" if _MARK_FIRST[0] else "a"
        _MARK_FIRST[0] = False
        with open(os.path.join(d, "startup.log"), mode, encoding="utf-8") as f:
            f.write("%.3f\t%s\n" % (time.time() - _T0, name))
    except Exception:
        pass


_mark("ui:module begin")

from appdir import load_config, app_dir
import session
import monitor as monitor_mod
import schedule_report
from schedule_report import SCHEDULER
import stats as stats_mod
import push_notify
import tray as tray_mod

CFG = load_config()
REGIONS = [r["name"] for r in CFG["regions"]]
STATE_DIR = os.path.join(app_dir(), "state")
CAPTCHA_IMG = os.path.join(STATE_DIR, "captcha.png")
DEFAULT_OUT = CFG.get("output_dir", "")
_mark("ui:imports done")

APP_ID = "firepoint-daily-report"
APP_BUILD = "1.1"
UI_URL = ""

AUTOSTART_NAME = "FirePointMonitor"

_running = False
_server = None
_shutdown = threading.Event()
_WINDOW = None          # pywebview 窗口
_ICON = None            # 托盘图标
_EXITING = False        # 退出中：允许窗口真正关闭

# 实时监测器（托盘与界面共用同一实例）
MONITOR = monitor_mod.Monitor(open_ui=lambda: _open_ui())


def _open_ui():
    """显示应用窗口（没有窗口时退回浏览器）"""
    w = _WINDOW
    if w is not None:
        try:
            w.show()
            try:
                w.restore()
            except Exception:
                pass
            return
        except Exception:
            pass
    url = UI_URL or "http://127.0.0.1:8765/"
    try:
        webbrowser.open(url)
    except Exception:
        pass

LOG_Q = queue.Queue()
LOG_HISTORY = []

# 登录验证码跨线程传递
_captcha_event = threading.Event()
_captcha_holder = {}
_need_captcha = False


class _Tee:
    """把 print 输出同时写回控制台（若有）和网页日志队列。

    必须全局安装：windowed 打包时 sys.stdout 为 None，若不接管，
    监测线程/接口里的 print 会被静默丢弃，界面日志就"点了没反应"。
    """

    def __init__(self, stream=None):
        self._stream = stream

    def write(self, s):
        if not s:
            return
        if self._stream is not None:
            try:
                self._stream.write(s)
            except Exception:
                pass
        LOG_Q.put(s)
        LOG_HISTORY.append(s)
        if len(LOG_HISTORY) > 5000:
            del LOG_HISTORY[:2000]

    def flush(self):
        if self._stream is not None:
            try:
                self._stream.flush()
            except Exception:
                pass

    def isatty(self):
        return False


_LOG_TEE_INSTALLED = False


def install_log_tee():
    """全局接管 stdout/stderr，使所有 print 都进入网页日志（SSE）"""
    global _LOG_TEE_INSTALLED
    if _LOG_TEE_INSTALLED:
        return
    _LOG_TEE_INSTALLED = True
    sys.stdout = _Tee(sys.stdout)
    try:
        sys.stderr = _Tee(sys.stderr)
    except Exception:
        pass


def _push_report_worker(date_str, regions, output_dir):
    """推送日报：缺的报告先生成 → 上传 filebin → 推送到微信"""
    global _running
    try:
        import report_push
        print("\n[推送日报] 开始：日期 %s，区县 %s\n" % (date_str, "、".join(regions or [])), flush=True)
        res = report_push.push_daily(date_str, regions, output_dir)
        if res.get("ok"):
            print("\n【完成】 日报已推送（%s）；报告 %d 份\n" % (res.get("channel") or "", len(res.get("reports") or {})), flush=True)
        else:
            print("\n【失败】 日报推送未成功：%s\n" % (res.get("msg") or ""), flush=True)
    except Exception as e:
        import traceback
        print("\n【错误】 推送日报失败：%s\n" % e, flush=True)
        traceback.print_exc(file=sys.stdout)
    finally:
        _running = False


def _gen_worker(date_str, regions, output_dir, no_shots):
    global _running
    try:
        # 延迟导入：main 会带起 python-docx / lxml / shapely / numpy / PIL，
        # 等到真正生成报告才加载，避免拖慢启动
        import main
        main.run_report(date_str, regions, output_dir, no_shots,
                        captcha_provider=_web_captcha_provider)
        print("\n【完成】 报告生成结束！\n", flush=True)
    except Exception as e:
        import traceback
        print("\n【错误】 %s\n" % e, flush=True)
        traceback.print_exc(file=sys.stdout)
    finally:
        _running = False


def _web_captcha_provider():
    global _need_captcha
    _need_captcha = True
    _captcha_event.clear()
    print("[登录] 浏览器已打开，请在本网页中查看验证码图片并输入 4 位验证码", flush=True)
    _captcha_event.wait(timeout=600)
    _need_captcha = False
    return _captcha_holder.get("code", "")


def _login_worker():
    global _running
    try:
        auto = session.relogin(captcha_provider=_web_captcha_provider, allow_browser=True)
        print("\n【完成】 %s\n" % ("已自动登录，会话已保存" if auto else "登录成功，会话已保存"),
              flush=True)
    except Exception as e:
        print("\n【错误】 登录失败: %s\n" % e, flush=True)
    finally:
        _running = False


def _captcha_b64():
    if os.path.exists(CAPTCHA_IMG):
        with open(CAPTCHA_IMG, "rb") as f:
            import base64
            return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")
    return ""


def _quick_dirs():
    """常用输出位置（快捷选择）"""
    dirs = [("默认（config.json 指定）", "")]
    try:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(desktop):
            dirs.append(("桌面", desktop))
    except Exception:
        pass
    for d in ("D:\\下载", "D:/下载"):
        if os.path.isdir(d):
            dirs.append(("D:\\下载", d))
            break
    if os.path.isdir("D:\\"):
        dirs.append(("D 盘根目录", "D:\\"))
    return dirs


# ---------- 开机自启（HKCU Run，无需管理员） ----------
def _autostart_cmd():
    """自启命令行：打包版直接用 exe；源码版用 pythonw + ui.py"""
    if getattr(sys, "frozen", False):
        return '"%s"' % sys.executable
    exe_dir = os.path.dirname(sys.executable)
    pyw = os.path.join(exe_dir, "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    return '"%s" "%s"' % (pyw, os.path.join(app_dir(), "ui.py"))


def autostart_get():
    """返回当前自启命令行（未设置为空串）"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            v, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return str(v)
    except Exception:
        return ""


def autostart_set(on: bool):
    """启用/取消开机自启；返回 (ok, msg)"""
    try:
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                cmd = _autostart_cmd()
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
                return True, "已设置开机自启：" + cmd
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except FileNotFoundError:
                pass
            return True, "已取消开机自启"
    except Exception as e:
        return False, "设置开机自启失败: %s" % e


# 注意：此字符串必须是 raw 字符串（r"""），否则 JS 里的 \n 会被 Python 提前转义成
# 真实换行，导致浏览器 JS 语法错误、所有按钮失效。
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>火点监测日报生成器</title>
<style>
  :root{
    --bg:#eef2f8; --panel:#fff; --line:#e2e8f0; --txt:#1b2430; --muted:#6b7a90;
    --pri:#2563eb; --pri-d:#1d4ed8; --shadow:0 2px 10px rgba(15,23,42,.06);
  }
  *{box-sizing:border-box}
  html,body{height:100%}
  body{margin:0;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;background:var(--bg);color:var(--txt);font-size:13.5px;}
  .app{display:flex;height:100vh;overflow:hidden}
  .sidebar{width:376px;flex:0 0 376px;background:linear-gradient(180deg,#f8fafc,#f1f5f9);border-right:1px solid var(--line);display:flex;flex-direction:column}
  .brand{display:flex;align-items:center;gap:10px;padding:16px 18px 10px}
  .brand .logo{width:40px;height:40px;border-radius:11px;background:linear-gradient(135deg,#f97316,#ef4444);display:flex;align-items:center;justify-content:center;font-size:20px;color:#fff}
  .brand h1{font-size:15px;margin:0}
  .brand .sub{font-size:11px;color:var(--muted);margin-top:2px}
  .scroll{flex:1;overflow-y:auto;padding:2px 14px 16px}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0;box-shadow:var(--shadow)}
  .panel h2{font-size:12px;margin:0 0 8px;color:#334155;display:flex;align-items:center;gap:6px}
  .panel h2::before{content:"";width:3px;height:12px;border-radius:2px;background:var(--pri)}
  label{display:block;font-size:12px;color:#475569;margin:8px 0 4px}
  input[type=date],input[type=text],select{width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:8px;font-size:13px;background:#fff;color:var(--txt);outline:none}
  input:focus,select:focus{border-color:#93b4f5;box-shadow:0 0 0 3px rgba(37,99,235,.10)}
  .row{display:flex;gap:8px;align-items:flex-end}
  .row>div{flex:1;min-width:0}
  .regions{display:flex;gap:12px;flex-wrap:wrap}
  .regions label{display:flex;align-items:center;gap:5px;margin:2px 0;font-size:12.5px}
  label.check{display:flex;align-items:center;gap:6px;margin:6px 0;font-size:12.5px;color:#334155}
  button{font:inherit;font-size:13px;border:none;border-radius:8px;padding:8px 14px;cursor:pointer;background:var(--pri);color:#fff;font-weight:600;transition:.15s}
  button:hover{background:var(--pri-d)}
  button.ghost{background:#eef2f8;color:#1e40af}
  button.ghost:hover{background:#e2e9f6}
  button.danger{background:#fee2e2;color:#b91c1c}
  button.tiny{padding:3px 9px;font-size:11.5px;border-radius:6px}
  button:disabled{opacity:.5;cursor:not-allowed}
  .btns{display:flex;gap:8px;margin-top:10px;align-items:center;flex-wrap:wrap}
  .hint{font-size:11.5px;color:var(--muted);line-height:1.6;margin-top:4px;word-break:normal;overflow-wrap:anywhere}
  .main{flex:1;display:flex;flex-direction:column;padding:14px 16px;gap:12px;min-width:0}
  .topbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .pill{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;background:#e0edff;color:#1d4ed8;font-size:12px;font-weight:600}
  .pill.soft{background:#f1f5f9;color:#64748b;font-weight:500}
  .monitor-line{font-size:12.5px;color:#334155;line-height:1.75;word-break:normal;overflow-wrap:anywhere}
  .console-panel{flex:1;display:flex;flex-direction:column;min-height:0}
  .console-panel .log{flex:1;min-height:140px}
  .log{background:#0b1220;color:#cfe0f7;font-family:Consolas,Menlo,monospace;font-size:12px;border-radius:10px;padding:12px 14px;overflow:auto;white-space:pre-wrap;line-height:1.55}
  .report-line{font-size:12.5px;color:#334155;word-break:break-all}
  .cap{display:none;padding:10px 12px;background:#fff7e6;border:1px solid #ffd591;border-radius:10px}
  .cap img{max-width:160px;border:1px solid #ddd;border-radius:6px;display:block;margin:6px 0}
  /* 二级设置页 */
  .settings{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;z-index:50;padding:26px}
  .settings.open{display:flex;align-items:flex-start;justify-content:center}
  .sheet{background:#fff;border-radius:14px;width:100%;max-width:860px;max-height:calc(100vh - 52px);display:flex;flex-direction:column;box-shadow:0 20px 50px rgba(15,23,42,.28)}
  .sheet-head{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--line)}
  .sheet-head h3{font-size:15px;margin:0}
  .sheet-head .close{margin-left:auto;background:#f1f5f9;color:#475569;border-radius:8px;padding:6px 12px;font-weight:600}
  .sheet-body{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:16px 18px;overflow-y:auto}
  .sheet-body .panel{margin:0}
  .sheet-body .full{grid-column:1 / -1}
  @media(max-width:820px){.sheet-body{grid-template-columns:1fr}}
  .icon-btn{background:#f1f5f9;color:#334155;padding:8px 12px;border-radius:8px;font-size:13px;display:inline-flex;align-items:center;gap:6px}
  .icon-btn:hover{background:#e2e9f6}
  .brand .logo img{width:26px;height:26px;display:block}
  /* 分段选择（单日 / 批量区间） */
  .seg{display:inline-flex;background:#eef2f8;border-radius:9px;padding:3px;margin-bottom:6px}
  .segbtn{background:transparent;color:#475569;font-weight:600;font-size:12.5px;padding:5px 14px;border-radius:7px}
  .segbtn:hover{background:transparent;color:#1e40af}
  .segbtn.on{background:#fff;color:#1d4ed8;box-shadow:0 1px 3px rgba(15,23,42,.12)}
  /* 统计结果弹窗 */
  .modal{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;z-index:60;padding:24px}
  .modal.open{display:flex;align-items:center;justify-content:center}
  .modal .sheet{background:#fff;border-radius:14px;width:100%;max-width:940px;max-height:calc(100vh - 48px);display:flex;flex-direction:column;box-shadow:0 20px 50px rgba(15,23,42,.28)}
  .modal .sheet-body{display:block;padding:14px 18px;overflow:auto}
  /* 统计表 */
  table.stat{border-collapse:collapse;width:100%;font-size:12.5px}
  table.stat th,table.stat td{border:1px solid var(--line);padding:5px 8px;text-align:center;white-space:nowrap}
  table.stat th{background:#f1f5f9;color:#334155;font-weight:600;position:sticky;top:0;z-index:1}
  table.stat td.hot{color:#b91c1c;font-weight:700;background:#fff5f5}
  table.stat td.zero{color:#cbd5e1}
  table.stat td.sum{font-weight:600;color:#334155}
  table.stat tr.total td{background:#f8fafc;font-weight:700;color:#0f172a}
  @media(max-width:980px){.app{flex-direction:column;height:auto;overflow:auto}.sidebar{width:100%;flex:none}.main{height:auto}.console-panel{min-height:320px}}
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand">
      <div class="logo"><img src="/app.png" alt=""></div>
      <div>
        <h1>火点监测日报</h1>
        <div class="sub">卫星火点 · 日报生成 + 实时监测</div>
      </div>
      <button class="icon-btn" style="margin-left:auto" type="button" onclick="openSettings()" title="设置">⚙ 设置</button>
    </div>
    <div class="scroll">
      <section class="panel">
        <h2>报告生成</h2>
        <div class="seg" id="genMode">
          <button class="segbtn on" type="button" data-mode="single" onclick="setGenMode('single')">单日</button>
          <button class="segbtn" type="button" data-mode="range" onclick="setGenMode('range')">批量区间</button>
        </div>
        <div id="singleBox">
          <label>报告日期</label>
          <input type="date" id="repDate">
        </div>
        <div id="rangeBox" style="display:none">
          <div class="row">
            <div><label>开始日期</label><input type="date" id="repDate1"></div>
            <div><label>结束日期</label><input type="date" id="repDate2"></div>
          </div>
        </div>
        <label>生成区县</label>
        <div class="regions" id="regions"></div>
        <label>输出目录（留空用默认）</label>
        <div class="row">
          <div><input type="text" id="outDir" placeholder="默认：__DEFAULT_OUT__" oninput="outDirChanged()"></div>
          <div style="flex:0 0 auto;width:118px"><select id="quickDir"></select></div>
        </div>
        <div class="btns">
          <button id="genBtn" onclick="generate()">生成报告</button>
          <button id="pushRepBtn" class="ghost" type="button" onclick="pushReport()">推送日报</button>
        </div>
        <div class="hint" id="genHint">批量区间：按天逐个生成。想只出「有火点」的日期，请到左侧「火点统计」→ 统计后点「生成有火点报告」。</div>
      </section>

      <section class="panel">
        <h2>实时监测</h2>
        <label class="check"><input type="checkbox" id="monEnabled"> 启用实时监测</label>
        <div class="hint" id="monSummary">检测间隔 / 时间范围 / 推送等，在「⚙ 设置」里调整。</div>
        <div class="btns">
          <button id="monStart" type="button" onclick="monStart()">启动监测</button>
          <button class="ghost" type="button" onclick="monStop()">停止</button>
        </div>
      </section>

      <section class="panel">
        <h2>火点统计</h2>
        <div class="row">
          <div><label>开始日期</label><input type="date" id="stDate1"></div>
          <div><label>结束日期</label><input type="date" id="stDate2"></div>
        </div>
        <div class="regions" id="stRegions" style="margin-top:6px"></div>
        <div class="btns">
          <button class="ghost" type="button" onclick="statsRun()">开始统计</button>
        </div>
        <div class="hint" id="stState">选好区间与区县后点「开始统计」，结果会弹窗显示。</div>
      </section>
    </div>
  </aside>

  <main class="main">
    <div class="topbar">
      <span class="pill" id="status">空闲</span>
      <span class="pill soft" id="verTag">v1.1</span>
      <div class="btns" style="margin:0 0 0 auto">
        <button class="ghost" type="button" onclick="monCheck()">立即检测</button>
      </div>
    </div>

    <section class="panel" style="margin:0">
      <h2>监测状态</h2>
      <div class="monitor-line" id="monStatus">监测状态：未启动</div>
      <div class="hint" id="monEvents"></div>
    </section>

    <section class="panel console-panel" style="margin:0">
      <h2>运行日志</h2>
      <div class="log" id="log"></div>
    </section>

    <section class="panel" style="margin:0">
      <h2>报告导出</h2>
      <div class="report-line">输出目录：<b id="outDirView">__DEFAULT_OUT__</b></div>
      <div class="hint">生成完成后 .docx 出现在该目录，命名：区县_MMDD_第N期_WCY.docx</div>
    </section>

    <div class="cap" id="capBox">
      <div>请输入验证码：</div>
      <img id="capImg" src="" alt="captcha">
      <div class="row">
        <div><input type="text" id="capCode" placeholder="4位验证码" maxlength="4"></div>
        <div style="flex:0 0 auto"><button type="button" onclick="submitCaptcha()">提交</button></div>
      </div>
    </div>
  </main>
</div>

<!-- ============ 统计结果弹窗 ============ -->
<div class="modal" id="statsModal">
  <div class="sheet">
    <div class="sheet-head">
      <h3>火点统计</h3>
      <span class="hint" id="stState" style="margin:0">准备统计 ...</span>
      <button class="close" type="button" onclick="closeStats()">关闭</button>
    </div>
    <div class="sheet-body">
      <div id="stResult"></div>
    </div>
    <div class="sheet-head" style="border-top:1px solid var(--line);border-bottom:none">
      <div class="btns" style="margin:0">
        <button class="ghost" type="button" onclick="statsExport('csv')">导出 CSV</button>
        <button class="ghost" type="button" onclick="statsExport('xlsx')">导出 Excel</button>
        <button class="ghost" type="button" onclick="statsExport('docx')">导出 Word</button>
        <button id="stGenBtn" type="button" onclick="statsGenReports()" disabled>生成有火点报告</button>
      </div>
      <span class="hint" style="margin:0 auto 0 12px">「生成有火点报告」只给统计里有火点的日期出日报</span>
    </div>
  </div>
</div>

<!-- ============ 二级设置页 ============ -->
<div class="settings" id="settingsPage">
  <div class="sheet">
    <div class="sheet-head">
      <h3>⚙ 设置</h3>
      <span class="hint" style="margin:0" id="setState">改完点右下「保存全部设置」</span>
      <button class="close" type="button" onclick="closeSettings()">关闭</button>
    </div>
    <div class="sheet-body">
      <section class="panel">
        <h2>监测参数</h2>
        <div class="row">
          <div><label>检测间隔（分钟）</label><input type="text" id="monInterval" value="5"></div>
          <div><label>保活间隔（分钟）</label><input type="text" id="monKeepalive" value="2"></div>
        </div>
        <label>查询时间范围</label>
        <select id="monRange">
          <option>当前时刻</option>
          <option>1小时内</option>
          <option>3小时内</option>
          <option selected>1天内</option>
          <option>3天内</option>
          <option>5天内</option>
        </select>
        <label class="check"><input type="checkbox" id="monAutoRelogin"> 会话失效自动重登</label>
        <label class="check"><input type="checkbox" id="autoStart" onchange="toggleAutostart()"> 开机自启</label>
        <div class="btns">
          <button class="ghost" type="button" onclick="monRelogin()">立即重登</button>
        </div>
        <div class="hint">审核筛选（未值炼 / 已值炼 / 疑似火点 / 高反射 / 热异常）始终全选。
          站点入库比观测时间晚约 70 分钟，时间范围请保持「1天内」，选 1 小时内会漏点。</div>
      </section>

      <section class="panel">
        <h2>微信推送</h2>
        <label>通道</label>
        <select id="pushChannel">
          <option value="auto">自动（PushPlus 优先，失败走 Server酱）</option>
          <option value="pushplus">只用 PushPlus（图床外链）</option>
          <option value="serverchan">只用 Server酱（图床外链）</option>
          <option value="none">不用推送</option>
        </select>
        <label>PushPlus token</label>
        <input type="text" id="pushToken" placeholder="32 位 token">
        <label>Server酱 SendKey</label>
        <input type="text" id="pushKey" placeholder="SCT...">
        <label class="check"><input type="checkbox" id="monPush"> 火点推送到微信</label>
        <label class="check"><input type="checkbox" id="pushImage"> 截图上传图床（约 3 小时有效）</label>
        <div class="btns">
          <button class="ghost" type="button" onclick="pushTest(false)">测试文字</button>
          <button class="ghost" type="button" onclick="pushTest(true)">测试图文</button>
        </div>
        <div class="hint" id="pushState">推送通道：未测试</div>
      </section>

      <section class="panel">
        <h2>定时汇报</h2>
        <label class="check"><input type="checkbox" id="schEnabled"> 启用定时汇报（推送到微信）</label>
        <div class="row">
          <div><label>第 1 次</label><input type="text" id="schTime1" placeholder="08:00"></div>
          <div><label>第 2 次</label><input type="text" id="schTime2" placeholder="17:30"></div>
        </div>
        <div class="btns">
          <button class="ghost" type="button" onclick="schPreview()">预览文案</button>
          <button class="ghost" type="button" onclick="schRunNow()">立即汇报</button>
        </div>
        <div class="hint" id="schState">定时汇报：未启动</div>

        <div style="border-top:1px dashed var(--line);margin:12px 0 0;padding-top:10px">
          <label>选定日期汇报（该日两场：前一日17:30→08:00、08:00→17:30）</label>
          <div class="row">
            <div><input type="date" id="schDate"></div>
            <div style="flex:0 0 auto"><button class="ghost" type="button" onclick="schDay(false)">只预览</button></div>
            <div style="flex:0 0 auto"><button type="button" onclick="schDay(true)">汇报该日</button></div>
          </div>
          <div class="hint" id="schDayState">选日期后可先预览，确认无误再推送（会发两条）。</div>
          <div id="schDayResult"></div>
        </div>
      </section>

      <section class="panel">
        <h2>报告期号</h2>
        <div class="hint">设「已知日期 ↔ 已知期号」锚点，之后自动推算。</div>
        <div id="issueRows"></div>
        <div class="hint" id="issueState"></div>
      </section>

      <section class="panel full">
        <h2>其他</h2>
        <div class="btns" style="margin:0">
          <button class="ghost" type="button" onclick="doLogin()">重新登录（人工验证码）</button>
          <span class="status" id="loginHint" style="margin-left:0"></span>
          <button class="ghost danger" type="button" onclick="exitApp()" style="margin-left:auto">退出程序</button>
        </div>
        <div class="hint">日常不需要手动登录：会话过期会自动重登（验证码本地识别）。</div>
      </section>
    </div>
    <div class="sheet-head" style="border-top:1px solid var(--line);border-bottom:none">
      <button type="button" onclick="saveAllSettings()">保存全部设置</button>
      <span class="hint" style="margin:0 0 0 12px" id="saveHint">
        监测参数 / 推送凭据 / 定时汇报 / 报告期号 一次性保存
      </span>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
const DEFAULT_OUT_TEXT = $('outDirView') ? $('outDirView').textContent : '';
function outDirChanged(){
  const v = $('outDir').value.trim();
  if($('outDirView')) $('outDirView').textContent = v || DEFAULT_OUT_TEXT;
}
const regions = __REGIONS__;
const quickDirs = __QUICK_DIRS__;

// ---------- 二级设置页 ----------
function openSettings(){
  $('settingsPage').classList.add('open');
  if($('schDate') && !$('schDate').value){
    const d = new Date();
    const pad = n => String(n).padStart(2,'0');
    $('schDate').value = d.getFullYear() + '-' + pad(d.getMonth()+1) + '-' + pad(d.getDate());
  }
  schRefresh(); issueLoad();
}
function closeSettings(){
  $('settingsPage').classList.remove('open');
}
$('settingsPage').addEventListener('click', function(e){
  if(e.target === this) closeSettings();
});

// 区县多选
regions.forEach(function(r){
  const l = document.createElement('label');
  const cb = document.createElement('input');
  cb.type = 'checkbox'; cb.checked = true; cb.value = r;
  l.appendChild(cb);
  l.appendChild(document.createTextNode(r));
  $('regions').appendChild(l);
});

// 常用输出位置
(function(){
  const sel = $('quickDir');
  const opt0 = document.createElement('option');
  opt0.value = ''; opt0.textContent = '快捷选择…';
  sel.appendChild(opt0);
  quickDirs.forEach(function(d){
    const o = document.createElement('option');
    o.value = d[1]; o.textContent = d[0];
    sel.appendChild(o);
  });
  sel.onchange = function(){ $('outDir').value = sel.value; };
})();

// 日期默认今天（本地时区）
(function(){
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  $('repDate').value = d.getFullYear() + '-' + pad(d.getMonth()+1) + '-' + pad(d.getDate());
})();

function appendLog(s){ const el = $('log'); el.textContent += s; el.scrollTop = el.scrollHeight; }
function setStatus(t){ $('status').textContent = t; }

async function postJSON(url, body){
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})});
  return r.json();
}

// ---------- 生成模式：单日 / 批量区间 ----------
let GEN_MODE = 'single';
function setGenMode(mode){
  GEN_MODE = mode;
  document.querySelectorAll('#genMode .segbtn').forEach(function(b){
    b.classList.toggle('on', b.dataset.mode === mode);
  });
  $('singleBox').style.display = (mode === 'single') ? '' : 'none';
  $('rangeBox').style.display = (mode === 'range') ? '' : 'none';
  $('genBtn').textContent = (mode === 'single') ? '生成报告' : '批量生成';
}
function _pickRegions(){
  return Array.from(document.querySelectorAll('#regions input:checked')).map(c=>c.value);
}
async function generate(){
  const regs = _pickRegions();
  if(!regs.length){ alert('请至少选择一个区县'); return; }
  const outDir = $('outDir').value.trim() || null;
  if(GEN_MODE === 'single'){
    const d = $('repDate').value;
    if(!d){ alert('请选择日期'); return; }
    $('genBtn').disabled = true; var _lb=$('loginBtn'); if(_lb) _lb.disabled = true;
    appendLog('\n=== 开始生成 ' + d + ' ===\n');
    setStatus('运行中...');
    try{
      await postJSON('/api/generate', {date: d, regions: regs, output_dir: outDir, no_shots: false});
    }catch(e){
      appendLog('\n【错误】 无法连接本地服务: ' + e + '\n');
      $('genBtn').disabled = false; var _lb=$('loginBtn'); if(_lb) _lb.disabled = false;
      setStatus('空闲');
    }
    return;
  }
  // 批量区间（全部日期）
  const d1 = $('repDate1').value, d2 = $('repDate2').value;
  if(!d1 || !d2){ alert('请选择开始与结束日期'); return; }
  $('genBtn').disabled = true;
  appendLog('\n=== 批量生成 ' + d1 + ' ~ ' + d2 + ' ===\n');
  setStatus('批量生成中...');
  try{
    const r = await postJSON('/api/generate_batch', {start: d1, end: d2, regions: regs,
                                                    output_dir: outDir});
    if(!r.ok){ appendLog('[批量] 启动失败：' + (r.msg||'') + '\n'); }
  }catch(e){
    appendLog('\n【错误】 无法连接本地服务: ' + e + '\n');
    $('genBtn').disabled = false;
    setStatus('空闲');
  }
}

async function pushReport(){
  const regs = _pickRegions();
  if(!regs.length){ alert('请至少选择一个区县'); return; }
  const d = $('repDate').value;
  if(!d){ alert('请选择日期'); return; }
  const outDir = $('outDir').value.trim() || null;
  $('pushRepBtn').disabled = true;
  appendLog('\n=== 推送日报 ' + d + '（缺的报告会先生成，然后上传并推送到微信）===\n');
  setStatus('推送日报中...');
  try{
    const r = await postJSON('/api/report/push', {date: d, regions: regs, output_dir: outDir});
    if(!r.ok){ appendLog('[推送日报] 启动失败：' + (r.msg || '') + '\n'); $('pushRepBtn').disabled = false; }
  }catch(e){
    appendLog('\n【错误】 无法连接本地服务: ' + e + '\n');
    $('pushRepBtn').disabled = false;
    setStatus('空闲');
  }
}

async function doLogin(){
  $('genBtn').disabled = true; var _lb=$('loginBtn'); if(_lb) _lb.disabled = true;
  appendLog('\n=== 重新登录 ===\n');
  setStatus('登录中...');
  try{
    await postJSON('/api/login', {});
  }catch(e){
    appendLog('\n【错误】 无法连接本地服务: ' + e + '\n');
    $('genBtn').disabled = false; var _lb=$('loginBtn'); if(_lb) _lb.disabled = false;
    setStatus('空闲');
  }
}

async function submitCaptcha(){
  const code = $('capCode').value.trim();
  if(!code) return;
  await postJSON('/api/captcha', {code: code});
  $('capBox').style.display = 'none';
  $('capCode').value = '';
}

async function exitApp(){
  await fetch('/api/exit', {method:'POST'});
  setStatus('已退出，可关闭此页面');
}

// 实时监测相关
function monCfg(){
  return {
    enabled: $('monEnabled').checked,
    interval_min: parseInt($('monInterval').value||'5',10),
    keepalive_min: parseInt($('monKeepalive').value||'2',10),
    time_range: $('monRange').value,
    auto_relogin: $('monAutoRelogin').checked,
    notify_push: $('monPush').checked,
    push_channel: $('pushChannel').value,
    pushplus_token: $('pushToken').value.trim(),
    serverchan_key: $('pushKey').value.trim(),
    push_image_upload: $('pushImage').checked
  };
}
async function pushTest(withImage){
  appendLog('\n=== 测试推送（' + (withImage ? '图文' : '文字') + '）===\n');
  try{
    // 先把当前填写的 token/Key 落盘，避免测试用的和保存的不是一套
    await postJSON('/api/monitor/config', monCfg());
    const r = await postJSON('/api/push/test', {image: !!withImage});
    appendLog('[推送] ' + (r.msg || JSON.stringify(r)) + '\n');
    $('pushState').textContent = '推送通道：' + (r.ok ? '正常（' + (r.channel || '') + '）' : '失败 — ' + (r.msg || ''));
  }catch(e){
    appendLog('[推送] 测试失败: ' + e + '\n');
  }
}

// ---------- 定时汇报 ----------
async function schSave(){
  const t1 = $('schTime1').value.trim() || '08:00';
  const t2 = $('schTime2').value.trim() || '17:30';
  const r = await postJSON('/api/schedule/config', {
    enabled: $('schEnabled').checked,
    times: [t1, t2],
    push: $('monPush').checked
  });
  appendLog('\n[定时汇报] ' + (r.msg || '已保存') + '\n');
  schRefresh();
}
async function schPreview(){
  const r = await fetch('/api/schedule/preview').then(x => x.json());
  appendLog('\n[定时汇报] 预览：' + (r.text || r.msg || '') + '\n');
  $('schState').textContent = '定时汇报：' + (r.text || r.msg || '');
}
async function schRunNow(){
  appendLog('\n=== 立即汇报（会真实推送）===\n');
  const r = await postJSON('/api/schedule/run', {});
  appendLog('[定时汇报] ' + (r.msg || '') + '\n');
  if(r.text) appendLog('[定时汇报] 文案：' + r.text + '\n');
  schRefresh();
}
async function schRefresh(){
  try{
    const s = await fetch('/api/schedule/status').then(r => r.json());
    const parts = [];
    parts.push(s.running ? '运行中' : '未启动');
    parts.push(s.enabled ? '已启用' : '已停用');
    if(s.times && s.times.length) parts.push(s.times.join(' / '));
    $('schState').textContent = '定时汇报：' + parts.join('  |  ');
    if(document.activeElement !== $('schTime1')) $('schTime1').value = (s.times && s.times[0]) || '08:00';
    if(document.activeElement !== $('schTime2')) $('schTime2').value = (s.times && s.times[1]) || '17:30';
    $('schEnabled').checked = !!s.enabled;
  }catch(e){}
}

// ---------- 选定日期汇报（该日两场） ----------
async function schDay(doPush){
  const d = $('schDate').value;
  if(!d){ alert('请先选择日期'); return; }
  if(doPush && !confirm('将向微信推送 ' + d + ' 的两条汇报（前一日17:30→08:00、08:00→17:30），继续？')) return;
  $('schDayState').textContent = doPush ? '正在查询并推送 ...（约 10 秒）' : '正在查询 ...（约 10 秒）';
  $('schDayResult').innerHTML = '';
  try{
    const r = await postJSON('/api/schedule/day', {date: d, push: !!doPush});
    if(!r.ok){ $('schDayState').textContent = '启动失败：' + (r.msg || ''); return; }
    schDayPoll();
  }catch(e){
    $('schDayState').textContent = '请求失败：' + e;
  }
}
async function schDayPoll(){
  try{
    const s = await fetch('/api/schedule/day/status').then(x => x.json());
    if(s.running){ setTimeout(schDayPoll, 900); return; }
    if(s.error){ $('schDayState').textContent = '失败：' + s.error; return; }
    const res = s.result;
    if(!res){ $('schDayState').textContent = '没有结果'; return; }
    renderSchDay(res);
  }catch(e){ $('schDayState').textContent = '读取状态失败：' + e; }
}
function renderSchDay(res){
  let h = '<table class="stat" style="margin-top:6px"><thead><tr>' +
          '<th>场次</th><th>时段</th><th>火点</th><th>推送</th></tr></thead><tbody>';
  (res.items || []).forEach(function(it){
    h += '<tr><td>' + it.slot + '</td><td style="text-align:left">' +
         it.start.slice(5) + ' ~ ' + it.end.slice(5) + '</td>' +
         '<td class="' + (it.total > 0 ? 'hot' : 'zero') + '">' + (it.total || '') + '</td>' +
         '<td>' + (it.ok ? '✔ ' + (it.channel || '') : '—') + '</td></tr>';
  });
  h += '</tbody></table>';
  (res.items || []).forEach(function(it){
    h += '<div class="hint" style="margin-top:6px;color:#334155">【' + it.slot + '】' + it.text + '</div>';
    if(!it.ok) h += '<div class="hint" style="color:#b91c1c">推送未成功：' + (it.msg || '') + '</div>';
  });
  $('schDayResult').innerHTML = h;
  const pushed = (res.items || []).filter(function(x){ return x.ok; }).length;
  $('schDayState').textContent = res.date + ' 完成：' + pushed + '/' + (res.items || []).length + ' 条已推送';
  appendLog('\n[按日汇报] ' + res.date + ' 完成，推送 ' + pushed + ' 条\n');
}

// ---------- 报告期号 ----------
let ISSUE_REGIONS = [];
async function issueLoad(){
  try{
    const r = await fetch('/api/issue/config').then(x => x.json());
    ISSUE_REGIONS = r.regions || [];
    const box = $('issueRows');
    box.innerHTML = '';
    ISSUE_REGIONS.forEach(function(it, i){
      const d = document.createElement('div');
      d.className = 'row';
      d.style.marginTop = '6px';
      d.innerHTML = '<div style="flex:0 0 62px;font-size:12px;line-height:32px;">' + it.name + '</div>' +
        '<div><input type="date" id="issDate' + i + '" value="' + (it.anchor_date || '') + '"></div>' +
        '<div style="flex:0 0 92px;"><input type="text" id="issNo' + i + '" value="' + (it.anchor_issue || '') + '" placeholder="期号"></div>';
      box.appendChild(d);
    });
    $('issueState').textContent = '当前：' + ISSUE_REGIONS.map(function(x){
      return x.name + ' ' + (x.anchor_date || '-') + ' 第' + (x.anchor_issue || '-') + '期';
    }).join('；');
  }catch(e){ appendLog('[期号] 读取失败: ' + e + '\n'); }
}
async function issueSave(){
  const payload = ISSUE_REGIONS.map(function(it, i){
    return {
      name: it.name,
      anchor_date: $('issDate' + i).value.trim(),
      anchor_issue: parseInt($('issNo' + i).value.trim() || '0', 10)
    };
  });
  const r = await postJSON('/api/issue/config', {regions: payload});
  appendLog('\n[期号] ' + (r.msg || '已保存') + '\n');
  issueLoad();
}
async function monSave(){
  await postJSON('/api/monitor/config', monCfg());
  monRefresh();
}

// ---------- 设置页：一次性保存全部 ----------
async function saveAllSettings(){
  const hint = $('saveHint');
  hint.textContent = '正在保存 ...';
  try{
    // 1) 监测参数 + 推送凭据
    await postJSON('/api/monitor/config', monCfg());
    // 2) 定时汇报
    await postJSON('/api/schedule/config', {
      enabled: $('schEnabled').checked,
      times: [$('schTime1').value.trim() || '08:00', $('schTime2').value.trim() || '17:30'],
      push: $('monPush').checked
    });
    // 3) 报告期号
    const payload = ISSUE_REGIONS.map(function(it, i){
      return { name: it.name,
               anchor_date: $('issDate' + i).value.trim(),
               anchor_issue: parseInt($('issNo' + i).value.trim() || '0', 10) };
    });
    const r3 = await postJSON('/api/issue/config', {regions: payload});
    hint.textContent = '已保存 ' + new Date().toLocaleTimeString();
    appendLog('\n[设置] 已保存全部设置（监测参数/推送/定时汇报/期号）\n');
    if(r3 && r3.msg) appendLog('[设置] 期号：' + r3.msg + '\n');
    monRefresh(); schRefresh();
  }catch(e){
    hint.textContent = '保存失败：' + e;
    appendLog('\n[设置] 保存失败: ' + e + '\n');
  }
}
async function monStart(){
  await monSave();
  const r = await postJSON('/api/monitor/start', {});
  appendLog('\n[监测] ' + ((r && r.msg) || '启动结果未知') + '\n');
  monRefresh();
}
async function monStop(){
  await postJSON('/api/monitor/stop', {});
  appendLog('\n=== 实时监测已停止 ===\n');
  monRefresh();
}
async function monCheck(){
  appendLog('\n=== 立即检测火点 ===\n');
  const r = await postJSON('/api/monitor/once', {});
  appendLog('[监测] ' + ((r && r.msg) || '已提交') + '\n');
  setTimeout(monRefresh, 1500);
}
async function monRelogin(){
  appendLog('\n=== 手动重新登录 ===\n');
  const r = await postJSON('/api/monitor/relogin', {});
  appendLog('[登录] ' + ((r && r.msg) || '已提交') + '\n');
  setTimeout(monRefresh, 3000);
}
async function monRefresh(){
  try{
    const r = await fetch('/api/monitor/status'); const s = await r.json();
    const parts = [];
    parts.push(s.running ? '运行中' : '未启动');
    if(s.time_range) parts.push('范围 ' + s.time_range);
    if(s.last_check) parts.push('上次检测 ' + s.last_check);
    if(s.last_check_result) parts.push(s.last_check_result);
    if(s.last_success) parts.push('上次成功 ' + String(s.last_success).slice(11));
    if(s.consecutive_failures) parts.push('连续失败 ' + s.consecutive_failures + ' 次');
    if(s.relogin_count) parts.push('自动重登 ' + s.relogin_count + ' 次' + (s.last_relogin ? '（最近 ' + String(s.last_relogin).slice(11) + '）' : ''));
    if(s.next_check_at) parts.push('下次 ' + s.next_check_at);
    if(s.last_keepalive) parts.push('保活 ' + s.last_keepalive);
    if(s.session_ok === false) parts.push('会话已过期');
    if(s.notify_push && s.last_push) parts.push('推送 ' + (s.push_ok ? '成功' : '失败') + ' ' + String(s.last_push).slice(11));
    $('monStatus').textContent = '监测状态：' + parts.join('  |  ');
    $('monEnabled').checked = !!s.enabled;
    $('monAutoRelogin').checked = !!s.auto_relogin;
    $('monPush').checked = !!s.notify_push;
    if(document.activeElement !== $('monInterval')) $('monInterval').value = s.interval_min;
    if(document.activeElement !== $('monKeepalive')) $('monKeepalive').value = s.keepalive_min;
    if(document.activeElement !== $('monRange')) $('monRange').value = s.time_range || '1天内';
    if(document.activeElement !== $('pushChannel')) $('pushChannel').value = s.push_channel || 'auto';
    // 回填已保存的推送凭据（document.activeElement 判断避免打断正在输入）
    if($('pushToken') && document.activeElement !== $('pushToken'))
      $('pushToken').value = s.pushplus_token || '';
    if($('pushKey') && document.activeElement !== $('pushKey'))
      $('pushKey').value = s.serverchan_key || '';
    if($('pushImage')) $('pushImage').checked = (s.push_image_upload !== false);
    if(s.last_push_msg) $('pushState').textContent = '推送通道：' + (s.push_ok ? '上次成功（' + (s.push_channel || '') + '）' : '上次失败 — ' + s.last_push_msg);
    // 主界面只显示摘要，详细参数在设置页
    var summ = '检测间隔 ' + (s.interval_min || 5) + ' 分钟 · 范围 ' + (s.time_range || '1天内')
             + ' · 推送 ' + (s.notify_push ? '开' : '关') + ' · 自动重登 ' + (s.auto_relogin ? '开' : '关');
    if($('monSummary')) $('monSummary').textContent = summ + '（点右上「⚙ 设置」修改）';
  }catch(e){
    $('monStatus').textContent = '监测状态：读取失败（' + e.message + '）';
  }
}
async function monEventsPoll(){
  try{
    const r = await fetch('/api/monitor/events?limit=3'); const j = await r.json();
    const evs = (j.events || []).map(function(e){
      return e.ts.slice(11) + ' ' + (e.title || e.type) + (e.msg ? '：' + String(e.msg).replace(/\n/g,' ') : '');
    });
    $('monEvents').textContent = evs.length ? ('最近事件：' + evs.join('；')) : '';
  }catch(e){}
}
// ---------- 火点统计 ----------
(function(){
  const box = $('stRegions');
  if(!box) return;
  regions.forEach(function(r){
    const l = document.createElement('label');
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.checked = true; cb.value = r; cb.className = 'stRegion';
    l.appendChild(cb);
    l.appendChild(document.createTextNode(r));
    box.appendChild(l);
  });
  // 默认查最近 7 天
  const pad = n => String(n).padStart(2,'0');
  const fmt = d => d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate());
  const today = new Date();
  const ago = new Date(today.getTime() - 6*86400000);
  $('stDate1').value = fmt(ago);
  $('stDate2').value = fmt(today);
})();

let ST_DATA = null;
function openStats(){
  $('statsModal').classList.add('open');
}
function closeStats(){
  $('statsModal').classList.remove('open');
}
$('statsModal').addEventListener('click', function(e){
  if(e.target === this) closeStats();
});
async function statsRun(){
  const d1 = $('stDate1').value, d2 = $('stDate2').value;
  if(!d1 || !d2){ alert('请选择开始与结束日期'); return; }
  const regs = Array.from(document.querySelectorAll('.stRegion:checked')).map(c=>c.value);
  if(!regs.length){ alert('请至少勾选一个区县'); return; }
  // 先弹窗显示进度，结果直接落在弹窗里
  ST_DATA = null;
  $('stResult').innerHTML = '<div class="hint" style="padding:18px 0">正在统计，请稍候 ...</div>';
  $('stState').textContent = '统计中 ...';
  openStats();
  const r = await postJSON('/api/stats/run', {start: d1, end: d2, regions: regs});
  if(!r.ok){ $('stState').textContent = '统计失败：' + (r.msg||''); return; }
  statsPoll();
}
async function statsPoll(){
  try{
    const s = await fetch('/api/stats/status').then(x=>x.json());
    if(s.running){
      const pct = s.total ? Math.round(100*s.done/s.total) : 0;
      $('stState').textContent = '统计中 ' + pct + '% — ' + (s.message||'');
      setTimeout(statsPoll, 700);
      return;
    }
    if(s.error){ $('stState').textContent = '统计失败：' + s.error;
      $('stResult').innerHTML = '<div class="hint">' + s.error + '</div>'; return; }
    if(s.result){ renderStats(s.result); }
    else { $('stState').textContent = '没有结果'; }
  }catch(e){ $('stState').textContent = '读取状态失败：' + e; }
}
function renderStats(res){
  ST_DATA = res;
  const dates = res.dates, regs = res.regions;
  let h = '<table class="stat"><thead><tr><th>日期</th>';
  regs.forEach(function(r){ h += '<th>' + r + '</th>'; });
  h += '<th>当日合计</th></tr></thead><tbody>';
  dates.forEach(function(dk){
    const cell = res.cells[dk];
    const rt = res.row_totals[dk];
    h += '<tr><td>' + dk.slice(5) + '</td>';
    regs.forEach(function(r){
      const v = cell[r];
      h += '<td class="' + (v>0 ? 'hot' : 'zero') + '">' + (v || '') + '</td>';
    });
    h += '<td class="sum">' + (rt || '') + '</td></tr>';
  });
  h += '<tr class="total"><td>合计</td>';
  regs.forEach(function(r){ h += '<td>' + res.col_totals[r] + '</td>'; });
  h += '<td>' + res.total + '</td></tr>';
  h += '</tbody></table>';
  const span = res.days + ' 天（' + res.start + ' ~ ' + res.end + '）';
  $('stResult').innerHTML = h;
  $('stState').textContent = '统计完成：' + span + '，共 ' + res.total + ' 个火点。';
  $('stState').textContent += '（结果可导出 CSV / Excel / Word）';
  // 有火点的日期才允许「生成有火点报告」
  const hotDates = res.dates.filter(function(dk){ return (res.row_totals[dk] || 0) > 0; });
  const btn = $('stGenBtn');
  if(btn){
    btn.disabled = hotDates.length === 0;
    btn.textContent = hotDates.length ? ('生成有火点报告（' + hotDates.length + ' 天）')
                                      : '生成有火点报告';
    btn.title = hotDates.length ? ('将生成：' + hotDates.join('、')) : '本次统计区间内没有火点';
  }
}
async function statsExport(fmt){
  if(!ST_DATA){ alert('请先统计'); return; }
  const r = await postJSON('/api/stats/export', {result: ST_DATA, format: fmt || 'csv'});
  $('stState').textContent = r.ok ? ('已导出：' + r.path) : ('导出失败：' + (r.msg||''));
  if(r.ok) appendLog('\n[统计] 已导出 ' + String(fmt||'csv').toUpperCase() + ': ' + r.path + '\n');
}
// 用统计结果直接生成「有火点日期」的日报（不再重复查询火点）
async function statsGenReports(){
  if(!ST_DATA){ alert('请先统计'); return; }
  const dates = ST_DATA.dates.filter(function(dk){ return (ST_DATA.row_totals[dk] || 0) > 0; });
  if(!dates.length){ alert('本次统计区间内没有火点'); return; }
  if(!confirm('将为以下 ' + dates.length + ' 天生成日报：\n' + dates.join('\n') + '\n\n继续？')) return;
  $('stGenBtn').disabled = true;
  const r = await postJSON('/api/generate_batch', {
    dates: dates,
    regions: ST_DATA.regions,
    output_dir: $('outDir').value.trim() || null
  });
  $('stState').textContent = r.ok ? ('已开始生成 ' + dates.length + ' 天报告，进度见顶部状态与日志')
                                  : ('启动失败：' + (r.msg||''));
  if(r.ok) appendLog('\n=== 按统计结果生成 ' + dates.length + ' 天日报：' +
                     dates.join('、') + ' ===\n');
}
setInterval(function(){
  if(!$('stState')) return;
  fetch('/api/stats/status').then(x=>x.json()).then(function(s){
    if(s.running){
      const pct = s.total ? Math.round(100*s.done/s.total) : 0;
      $('stState').textContent = '统计中 ' + pct + '% — ' + (s.message||'');
    }
  }).catch(function(){});
}, 1200);

// ---------- 批量生成进度 ----------
setInterval(function(){
  fetch('/api/batch/status').then(x=>x.json()).then(function(s){
    if(!s.running && !s.total) return;
    if(s.running){
      setStatus('批量 ' + s.done + '/' + s.total + '（' + (s.current||'') + '）');
      $('genBtn').disabled = true;
      if($('stGenBtn')) $('stGenBtn').disabled = true;
      return;
    }
    // 结束：恢复按钮并汇总
    if(!window._batchDone){
      window._batchDone = true;
      $('genBtn').disabled = false;
      if($('stGenBtn')) $('stGenBtn').disabled = false;
      setStatus('空闲');
      appendLog('\n=== 批量完成：成功 ' + s.ok + ' 天，跳过 ' + s.skipped +
                ' 天，失败 ' + s.failed + ' 天，共 ' + s.results.length + ' 份报告 ===\n');
      window._batchDone = false;
    }
  }).catch(function(){});
}, 2000);

setInterval(monRefresh, 3000);
setInterval(monEventsPoll, 15000);
monRefresh(); monEventsPoll(); schRefresh(); issueLoad();
setInterval(schRefresh, 30000);

async function toggleAutostart(){
  const want = $('autoStart').checked;
  try{
    const r = await postJSON('/api/autostart', {on: want});
    appendLog('\n[自启] ' + (r.msg || '无返回') + '\n');
    $('autoStart').checked = !!r.on;
  }catch(e){
    appendLog('\n[自启] 设置失败: ' + e + '\n');
  }
}

// SSE 日志推送
const es = new EventSource('/api/logs');
es.onmessage = e => { if(e.data) appendLog(e.data + '\n'); };
es.onerror = function(){};

// 状态轮询（运行中/验证码）
async function poll(){
  try{
    const r = await fetch('/api/status'); const s = await r.json();
    // 验证码框：只要需要验证码就显示（生成流程中 running 也为 true，不能据此隐藏）
    if(s.need_captcha){ $('capBox').style.display = 'block'; $('capImg').src = s.captcha; }
    else { $('capBox').style.display = 'none'; }
    if(!s.running){
      $('genBtn').disabled = false; var _lb=$('loginBtn'); if(_lb) _lb.disabled = false;
      var _pb=$('pushRepBtn'); if(_pb) _pb.disabled = false;
    }
    if(window._autostartInit === undefined){
      window._autostartInit = true;
      $('autoStart').checked = !!s.autostart;
    }
    if(s.build) $('verTag').textContent = 'v' + String(s.build).split(' ')[0];
    setStatus(s.need_captcha ? '等待输入验证码...' : (s.running ? '运行中...' : '空闲'));
  }catch(e){}
  setTimeout(poll, 1500);
}
poll();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            html = (INDEX_HTML
                    .replace("__REGIONS__", json.dumps(REGIONS, ensure_ascii=False))
                    .replace("__QUICK_DIRS__", json.dumps(_quick_dirs(), ensure_ascii=False))
                    .replace("__DEFAULT_OUT__", DEFAULT_OUT.replace("\\", "\\\\")))
            self._send(200, html, "text/html; charset=utf-8")
        elif p == "/api/status":
            self._send(200, json.dumps({
                "app": APP_ID,
                "build": APP_BUILD,
                "running": _running,
                "need_captcha": _need_captcha,
                "captcha": _captcha_b64(),
                "autostart": bool(autostart_get()),
            }, ensure_ascii=False))
        elif p == "/api/focus":
            # 第二个实例启动时调用：把已有窗口弹出来
            threading.Thread(target=_open_ui, daemon=True).start()
            self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        elif p == "/api/monitor/status":
            self._send(200, json.dumps(MONITOR.status(), ensure_ascii=False))
        elif p == "/api/monitor/events":
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = int((q.get("limit") or ["20"])[0])
            except (TypeError, ValueError):
                limit = 20
            self._send(200, json.dumps(
                {"events": monitor_mod.read_events(max(1, min(limit, 200)))},
                ensure_ascii=False))
        elif p == "/api/schedule/status":
            self._send(200, json.dumps(SCHEDULER.status(), ensure_ascii=False))
        elif p == "/api/schedule/day/status":
            with DAY_LOCK:
                st = dict(DAY_STATE)
            self._send(200, json.dumps(st, ensure_ascii=False))
        elif p == "/api/stats/status":
            self._send(200, json.dumps(stats_mod.STATS.status(), ensure_ascii=False))
        elif p == "/api/batch/status":
            self._send(200, json.dumps(_batch_status(), ensure_ascii=False))
        elif p == "/api/schedule/preview":
            try:
                import schedule_report
                _slot, start, end = schedule_report.window_for()
                counts = schedule_report.count_firepoints(start, end)
                text = schedule_report.build_text(counts, start, end)
                self._send(200, json.dumps({"ok": True, "text": text, "counts": counts},
                                           ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "预览失败: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/issue/config":
            try:
                cfg = load_config()
                rows = []
                for r in cfg["regions"]:
                    a = r.get("issue_anchor") or {}
                    rows.append({"name": r["name"],
                                 "anchor_date": a.get("date") or "",
                                 "anchor_issue": a.get("issue") or 0})
                self._send(200, json.dumps({"ok": True, "regions": rows}, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": str(e), "regions": []},
                                           ensure_ascii=False))
        elif p == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif p == "/app.png":
            ico = os.path.join(app_dir(), "app.png")
            if not os.path.exists(ico):
                try:
                    from appdir import bundle_dir
                    ico = os.path.join(bundle_dir(), "app.png")
                except Exception:
                    pass
            if os.path.exists(ico):
                with open(ico, "rb") as f:
                    self._send(200, f.read(), "image/png")
            else:
                self.send_response(204)
                self.end_headers()
        elif p == "/api/logs":
            self._sse()
        elif p == "/captcha.png":
            if os.path.exists(CAPTCHA_IMG):
                with open(CAPTCHA_IMG, "rb") as f:
                    self._send(200, f.read(), "image/png")
            else:
                self._send(404, "no captcha")
        else:
            self._send(404, "not found")

    def _sse(self):
        import time
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        # 打开页面时先补发最近 300 条日志，否则启动阶段的记录看不到
        idx = max(0, len(LOG_HISTORY) - 300)
        try:
            while not _shutdown.is_set():
                if idx < len(LOG_HISTORY):
                    chunk = "".join(LOG_HISTORY[idx:])
                    idx = len(LOG_HISTORY)
                    self.wfile.write(("data: " + chunk.replace("\n", "\ndata: ")).encode("utf-8"))
                    self.wfile.write(b"\n\n")
                    self.wfile.flush()
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                for _ in range(10):
                    if _shutdown.is_set():
                        return
                    time.sleep(0.1)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        global _running
        p = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}

        if p == "/api/report/push":
            if _running:
                self._send(200, json.dumps({"ok": False, "msg": "正在运行，请稍候"}))
                return
            date_str = str(data.get("date") or "").strip()
            regs = data.get("regions") or []
            if not date_str or not regs:
                self._send(200, json.dumps({"ok": False, "msg": "请选择日期和区县"}))
                return
            _running = True
            t = threading.Thread(target=_push_report_worker, args=(
                date_str, regs, data.get("output_dir")))
            t.daemon = True
            t.start()
            self._send(200, json.dumps({"ok": True}))
        elif p == "/api/generate":
            if _running:
                self._send(200, json.dumps({"ok": False, "msg": "正在运行，请稍候"}))
                return
            _running = True
            t = threading.Thread(target=_gen_worker, args=(
                data.get("date"), data.get("regions"), data.get("output_dir"), data.get("no_shots", False)))
            t.daemon = True
            t.start()
            self._send(200, json.dumps({"ok": True}))
        elif p == "/api/login":
            if _running:
                self._send(200, json.dumps({"ok": False, "msg": "正在运行"}))
                return
            _running = True
            t = threading.Thread(target=_login_worker)
            t.daemon = True
            t.start()
            self._send(200, json.dumps({"ok": True}))
        elif p == "/api/captcha":
            _captcha_holder["code"] = (data.get("code") or "").strip()
            _captcha_event.set()
            self._send(200, json.dumps({"ok": True}))
        elif p == "/api/monitor/config":
            MONITOR.update_config(
                enabled=bool(data.get("enabled")),
                interval_min=int(data.get("interval_min") or 5),
                keepalive_min=int(data.get("keepalive_min") or 2),
                time_range=data.get("time_range"),
                auto_relogin=bool(data.get("auto_relogin", True)),
                notify_push=bool(data.get("notify_push", False)),
                push_channel=data.get("push_channel"),
                pushplus_token=data.get("pushplus_token"),
                serverchan_key=data.get("serverchan_key"),
                push_image_upload=bool(data.get("push_image_upload", True)),
            )
            self._send(200, json.dumps({"ok": True, "status": MONITOR.status()}, ensure_ascii=False))
        elif p == "/api/autostart":
            ok, msg = autostart_set(bool(data.get("on")))
            self._send(200, json.dumps({"ok": ok, "msg": msg, "on": bool(autostart_get())},
                                       ensure_ascii=False))
        elif p == "/api/stats/run":
            try:
                ok = stats_mod.STATS.start(str(data.get("start") or ""),
                                           str(data.get("end") or ""),
                                           data.get("regions"))
                self._send(200, json.dumps(
                    {"ok": ok, "msg": "" if ok else "已有统计任务在运行"},
                    ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "启动失败: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/stats/export":
            try:
                res = data.get("result") or {}
                fmt = (data.get("format") or "csv").lower()
                if fmt == "xlsx":
                    p2 = _export_stats_xlsx(res)
                elif fmt == "docx":
                    p2 = _export_stats_docx(res)
                else:
                    p2 = _export_stats_csv(res)
                self._send(200, json.dumps({"ok": True, "path": p2}, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "导出失败: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/generate_batch":
            with BATCH_LOCK:
                if BATCH_STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "已有批量任务在运行"},
                                               ensure_ascii=False))
                    return
            try:
                from datetime import datetime as _dt, timedelta as _td
                raw_dates = data.get("dates")
                if raw_dates:
                    # 直接指定日期列表（来自统计结果，已确认有火点，不再重复查询）
                    dates = []
                    for x in raw_dates:
                        try:
                            dates.append(_dt.strptime(str(x), "%Y-%m-%d").strftime("%Y-%m-%d"))
                        except ValueError:
                            continue
                    dates = sorted(set(dates))
                    if not dates:
                        self._send(200, json.dumps({"ok": False, "msg": "没有有效日期"},
                                                   ensure_ascii=False))
                        return
                else:
                    d1 = _dt.strptime(str(data.get("start")), "%Y-%m-%d").date()
                    d2 = _dt.strptime(str(data.get("end")), "%Y-%m-%d").date()
                    if d2 < d1:
                        d1, d2 = d2, d1
                    n = (d2 - d1).days + 1
                    if n > 60:
                        self._send(200, json.dumps(
                            {"ok": False, "msg": "批量最多 60 天（当前 %d 天）" % n},
                            ensure_ascii=False))
                        return
                    dates = [(d1 + _td(days=k)).strftime("%Y-%m-%d") for k in range(n)]
                if len(dates) > 60:
                    self._send(200, json.dumps({"ok": False, "msg": "批量最多 60 天"}, ensure_ascii=False))
                    return
                t = threading.Thread(target=_batch_worker,
                                     args=(dates, data.get("regions"), data.get("output_dir")),
                                     name="batch-gen", daemon=True)
                t.start()
                self._send(200, json.dumps({"ok": True, "msg": "已开始批量生成 %d 天" % len(dates),
                                            "days": len(dates)}, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "参数错误: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/schedule/config":
            try:
                times = [str(t).strip() for t in (data.get("times") or []) if str(t).strip()]
                _save_schedule_cfg(bool(data.get("enabled", True)), times,
                                   bool(data.get("push", True)))
                self._send(200, json.dumps({"ok": True, "msg": "定时汇报已保存",
                                            "status": SCHEDULER.status()}, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "保存失败: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/schedule/run":
            def _run_now():
                try:
                    import schedule_report
                    res = schedule_report.run_once(push=True)
                    SCHEDULER._last_result = res
                    print("[定时汇报] 手动汇报完成: ok=%s msg=%s"
                          % (res.get("ok"), res.get("msg")), flush=True)
                except Exception as e:
                    print("[定时汇报] 手动汇报失败: %s" % e, flush=True)
            threading.Thread(target=_run_now, daemon=True).start()
            self._send(200, json.dumps({"ok": True, "msg": "已开始汇报，结果见日志"},
                                       ensure_ascii=False))
        elif p == "/api/schedule/day":
            with DAY_LOCK:
                if DAY_STATE["running"]:
                    self._send(200, json.dumps({"ok": False, "msg": "上一次按日汇报还在进行"},
                                               ensure_ascii=False))
                    return
                DAY_STATE.update({"running": True, "result": None, "error": None})
            try:
                ds = str(data.get("date") or "")
                do_push = bool(data.get("push", True))
            except Exception:
                ds, do_push = "", True
            threading.Thread(target=_day_worker, args=(ds, do_push), daemon=True).start()
            self._send(200, json.dumps({"ok": True, "msg": "已开始按日汇报"}, ensure_ascii=False))
        elif p == "/api/issue/config":
            try:
                rows = data.get("regions") or []
                msg = _save_issue_anchors(rows)
                self._send(200, json.dumps({"ok": True, "msg": msg}, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "保存失败: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/monitor/relogin":
            def _relogin_now():
                try:
                    auto = session.relogin()
                    print("[登录] 手动触发重登完成（自动登录=%s）" % auto, flush=True)
                except Exception as e:
                    print("[登录] 手动触发重登失败: %s" % e, flush=True)
            threading.Thread(target=_relogin_now, daemon=True).start()
            self._send(200, json.dumps({"ok": True, "msg": "已开始重新登录，结果见日志"},
                                       ensure_ascii=False))
        elif p == "/api/monitor/start":
            MONITOR.update_config(enabled=True)
            already = MONITOR.status().get("running")
            MONITOR.start()
            self._send(200, json.dumps({
                "ok": True,
                "msg": "监测已在运行中" if already else "实时监测已启动",
                "status": MONITOR.status(),
            }, ensure_ascii=False))
        elif p == "/api/monitor/stop":
            MONITOR.stop()
            self._send(200, json.dumps({"ok": True, "status": MONITOR.status()}, ensure_ascii=False))
        elif p == "/api/monitor/once":
            def _run_once():
                try:
                    print("[监测] 手动检测开始 ...", flush=True)
                    r = MONITOR.check_once()
                    if r.get("error"):
                        msg = r["error"]
                    elif r.get("baseline"):
                        msg = "基线（最近%s已有 %d 个火点，已记录）" % (
                            r.get("time_range", ""), MONITOR.status().get("notified_today", 0))
                    else:
                        msg = "%s 新增 %d 个，已提醒 %d 个" % (
                            "到达判新" if r.get("path") == "arrival"
                            else "最近%s" % r.get("time_range", ""),
                            r.get("new", 0), r.get("notified", 0))
                    print("[监测] 手动检测结束：%s" % msg, flush=True)
                except Exception as e:
                    print("[监测] 立即检测失败: %s" % e, flush=True)
            threading.Thread(target=_run_once, daemon=True).start()
            self._send(200, json.dumps({"ok": True, "msg": "已开始检测（约 1~3 秒），结果见下方日志"},
                                       ensure_ascii=False))
        elif p in ("/api/push/test", "/api/monitor/test"):
            try:
                want_image = bool(data.get("image")) if p == "/api/push/test" else False
                r = push_notify.test_push(want_image, MONITOR.mcfg)
                print("[推送] 测试结果: %s" % json.dumps(r, ensure_ascii=False), flush=True)
                self._send(200, json.dumps(r, ensure_ascii=False))
            except Exception as e:
                self._send(200, json.dumps({"ok": False, "msg": "测试异常: %s" % e},
                                           ensure_ascii=False))
        elif p == "/api/exit":
            self._send(200, json.dumps({"ok": True}))
            threading.Thread(target=_do_exit).start()
        else:
            self._send(404, json.dumps({"ok": False}))


def _save_schedule_cfg(enabled, times, push):
    """把定时汇报配置写回 config.json（保留其他 monitor 字段）"""
    path = os.path.join(app_dir(), "config.json")
    with open(path, encoding="utf-8-sig") as f:
        full = json.load(f)
    mon = full.setdefault("monitor", {})
    mon["report_schedule"] = {"enabled": bool(enabled),
                              "times": times or ["08:00", "17:30"],
                              "push": bool(push)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(full, f, ensure_ascii=False, indent=2)


def _save_issue_anchors(rows):
    """保存各区县期号锚点（date + issue）到 config.json"""
    path = os.path.join(app_dir(), "config.json")
    with open(path, encoding="utf-8-sig") as f:
        full = json.load(f)
    by_name = {r.get("name"): r for r in (rows or [])}
    changed = []
    for region in full.get("regions", []):
        r = by_name.get(region["name"])
        if not r:
            continue
        d = (r.get("anchor_date") or "").strip()
        n = int(r.get("anchor_issue") or 0)
        if not d or n <= 0:
            continue
        region["issue_anchor"] = {"date": d, "issue": n}
        changed.append("%s %s→第%d期" % (region["name"], d, n))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(full, f, ensure_ascii=False, indent=2)
    return "已保存：" + "；".join(changed) if changed else "没有有效的期号设置"


def _export_stats_csv(res):
    """把统计结果导出 CSV（UTF-8 BOM，Excel 直接可读）"""
    import csv
    if not res or not res.get("dates"):
        raise ValueError("没有可导出的统计数据")
    out_dir = load_config().get("output_dir") or os.path.join(app_dir(), "报告输出")
    if not os.path.isdir(out_dir):
        out_dir = os.path.join(app_dir(), "报告输出")
    os.makedirs(out_dir, exist_ok=True)
    name = "火点统计_%s_%s.csv" % (res["start"].replace("-", ""), res["end"].replace("-", ""))
    path = os.path.join(out_dir, name)
    regs = res["regions"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["日期"] + regs + ["当日合计"])
        for dk in res["dates"]:
            row = [dk] + [res["cells"][dk].get(r, 0) for r in regs] + [res["row_totals"][dk]]
            w.writerow(row)
        w.writerow(["合计"] + [res["col_totals"].get(r, 0) for r in regs] + [res["total"]])
    return path


def _stats_out_dir():
    out_dir = load_config().get("output_dir") or os.path.join(app_dir(), "报告输出")
    if not os.path.isdir(out_dir):
        out_dir = os.path.join(app_dir(), "报告输出")
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def _export_stats_xlsx(res):
    """导出 Excel（openpyxl）：带表头样式与合计行"""
    if not res or not res.get("dates"):
        raise ValueError("没有可导出的统计数据")
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    regs = res["regions"]
    wb = Workbook()
    ws = wb.active
    ws.title = "火点统计"
    ws.append(["火点统计（%s ~ %s，共 %d 天）" % (res["start"], res["end"], res["days"])])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(regs) + 2)
    ws["A1"].font = Font(bold=True, size=12)
    ws["A1"].alignment = Alignment(horizontal="center")

    head = ["日期"] + regs + ["当日合计"]
    ws.append(head)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    fill = PatternFill("solid", fgColor="EFF4FB")
    hot_fill = PatternFill("solid", fgColor="FDECEC")
    for c in ws[2]:
        c.font = Font(bold=True)
        c.fill = fill
        c.border = border
        c.alignment = Alignment(horizontal="center")

    for dk in res["dates"]:
        row = [dk] + [res["cells"][dk].get(r, 0) for r in regs] + [res["row_totals"][dk]]
        ws.append(row)
        r = ws.max_row
        for i, c in enumerate(ws[r], start=1):
            c.border = border
            c.alignment = Alignment(horizontal="center")
            if 2 <= i <= len(regs) + 1 and c.value:
                c.fill = hot_fill
                c.font = Font(bold=True, color="B91C1C")

    ws.append(["合计"] + [res["col_totals"].get(r, 0) for r in regs] + [res["total"]])
    r = ws.max_row
    for c in ws[r]:
        c.border = border
        c.font = Font(bold=True)
        c.fill = fill
        c.alignment = Alignment(horizontal="center")

    ws.column_dimensions["A"].width = 13
    for i in range(2, len(regs) + 3):
        ws.column_dimensions[ws.cell(row=2, column=i).column_letter].width = 12

    path = os.path.join(_stats_out_dir(), "火点统计_%s_%s.xlsx"
                        % (res["start"].replace("-", ""), res["end"].replace("-", "")))
    wb.save(path)
    return path


def _export_stats_docx(res):
    """导出 Word 报表（python-docx）：标题 + 统计表 + 结论句"""
    if not res or not res.get("dates"):
        raise ValueError("没有可导出的统计数据")
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt
    doc = Document()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run("火点监测统计报表")
    run.bold = True
    run.font.size = Pt(16)
    sub = doc.add_paragraph()
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    sub.add_run("统计区间：%s 至 %s（共 %d 天）" % (res["start"], res["end"], res["days"]))

    regs = res["regions"]
    tbl = doc.add_table(rows=1, cols=len(regs) + 2)
    tbl.style = "Table Grid"
    hdr = tbl.rows[0].cells
    hdr[0].text = "日期"
    for i, r in enumerate(regs, start=1):
        hdr[i].text = r
    hdr[-1].text = "当日合计"

    for dk in res["dates"]:
        cells = tbl.add_row().cells
        cells[0].text = dk
        for i, r in enumerate(regs, start=1):
            cells[i].text = str(res["cells"][dk].get(r, 0))
        cells[-1].text = str(res["row_totals"][dk])

    cells = tbl.add_row().cells
    cells[0].text = "合计"
    for i, r in enumerate(regs, start=1):
        cells[i].text = str(res["col_totals"].get(r, 0))
    cells[-1].text = str(res["total"])

    doc.add_paragraph()
    hits = [(r, res["col_totals"].get(r, 0)) for r in regs if res["col_totals"].get(r, 0) > 0]
    if hits:
        txt = "统计区间内，%s，共 %d 个疑似热异常点。" % (
            "、".join("%s %d 处" % (n, c) for n, c in hits), res["total"])
    else:
        txt = "统计区间内，平台未发现疑似热异常点。"
    doc.add_paragraph(txt)

    path = os.path.join(_stats_out_dir(), "火点统计_%s_%s.docx"
                        % (res["start"].replace("-", ""), res["end"].replace("-", "")))
    doc.save(path)
    return path


# ---------- 按日汇报（选定日期，两场） ----------
DAY_LOCK = threading.Lock()
DAY_STATE = {"running": False, "result": None, "error": None}


def _day_worker(date_str, do_push):
    try:
        import schedule_report
        res = schedule_report.run_day(date_str, push=do_push)
        with DAY_LOCK:
            DAY_STATE.update({"result": res, "error": None})
    except Exception as e:
        with DAY_LOCK:
            DAY_STATE.update({"error": str(e)})
        print("[按日汇报] 失败: %s" % e, flush=True)
    finally:
        with DAY_LOCK:
            DAY_STATE["running"] = False


# ---------- 批量生成 ----------
BATCH_LOCK = threading.Lock()
BATCH_STATE = {"running": False, "total": 0, "done": 0, "ok": 0,
               "failed": 0, "skipped": 0, "message": "", "current": "",
               "results": [], "started_at": None, "finished_at": None}


def _batch_status():
    with BATCH_LOCK:
        st = dict(BATCH_STATE)
        st["results"] = list(st["results"])
        return st


def _batch_worker(dates, regions, output_dir):
    """批量生成：按天逐个生成日报（日期已由调用方确定）"""
    import main as main_mod
    with BATCH_LOCK:
        BATCH_STATE.update({"running": True, "total": len(dates), "done": 0, "ok": 0,
                            "failed": 0, "skipped": 0, "message": "准备中",
                            "current": "", "results": [],
                            "started_at": time_str_now(), "finished_at": None})
    try:
        for i, ds in enumerate(dates, start=1):
            with BATCH_LOCK:
                BATCH_STATE["current"] = ds
                BATCH_STATE["message"] = "处理 %s" % ds
            try:
                res = main_mod.run_report(ds, regions, output_dir, no_shots=False)
                with BATCH_LOCK:
                    BATCH_STATE["ok"] += 1
                    BATCH_STATE["results"].extend(res)
            except Exception as e:
                with BATCH_LOCK:
                    BATCH_STATE["failed"] += 1
                print("[批量] %s 生成失败: %s" % (ds, e), flush=True)
            finally:
                with BATCH_LOCK:
                    BATCH_STATE["done"] = i
        with BATCH_LOCK:
            BATCH_STATE["message"] = "批量完成"
            BATCH_STATE["finished_at"] = time_str_now()
    except Exception as e:
        with BATCH_LOCK:
            BATCH_STATE["message"] = "批量失败: %s" % e
            BATCH_STATE["finished_at"] = time_str_now()
    finally:
        with BATCH_LOCK:
            BATCH_STATE["running"] = False


def time_str_now():
    from datetime import datetime
    return datetime.now().strftime("%H:%M:%S")


def _do_exit():
    """退出程序：停监测、关窗口、退托盘、停服务"""
    global _EXITING
    _EXITING = True
    _shutdown.set()
    try:
        MONITOR.stop()
    except Exception:
        pass
    try:
        if _WINDOW is not None:
            _WINDOW.destroy()
    except Exception:
        pass
    try:
        if _ICON is not None:
            _ICON.stop()
    except Exception:
        pass
    if _server:
        try:
            _server.shutdown()
        except Exception:
            pass


def _find_port():
    """找一个可用端口（8765 起）"""
    import socket
    for cand in range(8765, 8780):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", cand))
            s.close()
            return cand
        except OSError:
            continue
    return 8765


def _probe_port(port, timeout=0.15):
    """快速判断本地端口是否有进程监听

    用 connect_ex 比发 HTTP 请求快一个数量级：端口没人监听时 Windows 会立即
    回 RST（connect_ex 返回非 0），不必等 HTTP 超时。这是启动慢的主要元凶——
    原来对 15 个端口各等 0.6 秒超时，合计 9 秒。
    """
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def _running_instance():
    """检测是否已有本程序在运行，返回其端口号（没有则 None）

    优化后的探测顺序：先看上次用的端口（一次命中），再扫常规范围；
    每个候选端口先做 socket 探活，只有真有人监听才发 HTTP 请求。
    """
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    cands = []
    # 1) 上次保存的端口优先（读 state/服务地址.txt）
    try:
        p = os.path.join(STATE_DIR, "服务地址.txt")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                txt = f.read().strip()
            tail = txt.rsplit(":", 1)[-1].rstrip("/")
            if tail.isdigit():
                cands.append(int(tail))
    except Exception:
        pass
    # 2) 常规端口范围补齐
    for c in range(8765, 8780):
        if c not in cands:
            cands.append(c)

    for cand in cands:
        if not _probe_port(cand):
            continue                     # 端口空着，立刻跳过（不等超时）
        try:
            r = opener.open("http://127.0.0.1:%d/api/status" % cand, timeout=1.5)
            data = json.loads(r.read().decode("utf-8"))
            if data.get("app") == APP_ID:
                return cand
        except Exception:
            continue
    return None


_MUTEX = None


def _acquire_single_instance():
    """用 Windows 命名互斥体判断是否首个实例（毫秒级）

    原来靠逐个端口发 HTTP 探测，未监听端口在本机会被静默丢弃，
    15 个端口各等 0.6 秒 → 启动平白多花 9 秒。互斥体由内核维护，
    进程退出自动释放，判断成本接近 0。

    返回 True = 我是第一个实例；False = 已有实例在运行。
    """
    global _MUTEX
    try:
        import ctypes
        ERROR_ALREADY_EXISTS = 183
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _MUTEX = k32.CreateMutexW(None, True, "Local\\FirePointDailyReport_%s" % APP_ID)
        return ctypes.get_last_error() != ERROR_ALREADY_EXISTS
    except Exception:
        return True          # 判断失败就当首个实例，别挡住启动


def _read_saved_port():
    """读上次保存的端口（state/服务地址.txt），并确认确实有人监听"""
    try:
        p = os.path.join(STATE_DIR, "服务地址.txt")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            txt = f.read().strip()
        tail = txt.rsplit(":", 1)[-1].rstrip("/")
        if tail.isdigit() and _probe_port(int(tail)):
            return int(tail)
    except Exception:
        pass
    return None


def _focus_existing(port):
    """把已运行实例的窗口弹到前台（失败则开浏览器）"""
    import urllib.request
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open("http://127.0.0.1:%d/api/focus" % port, timeout=3).read()
        return
    except Exception:
        pass
    try:
        webbrowser.open("http://127.0.0.1:%d/" % port)
    except Exception:
        pass


def main_web():
    global _server, UI_URL
    _mark("main_web enter")
    # 先把 print 接到网页日志（windowed 模式 stdout 为 None，否则界面看不到日志）
    install_log_tee()
    _mark("log tee ready")
    # 单实例判断：互斥体毫秒级完成；只有确实已有实例才去探端口
    if not _acquire_single_instance():
        port = _read_saved_port() or _running_instance()
        if port:
            _focus_existing(port)
        return
    _mark("single instance ok")

    port = _find_port()
    _server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    UI_URL = "http://127.0.0.1:%d/" % port
    # 无控制台窗口模式（windowed 打包）下 stdout 为 None，这里写文件留档
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "服务地址.txt"), "w", encoding="utf-8") as f:
            f.write(UI_URL + "\n")
    except OSError:
        pass
    try:
        print("火点监测日报生成器 已启动，请在浏览器打开: %s" % UI_URL)
    except Exception:
        pass

    # 后台线程跑 HTTP 服务
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    _mark("http server up")

    # 图标（窗口 + 托盘共用）
    icon_path = ""
    try:
        from appdir import resolve_path
        icon_path = resolve_path("app.ico")
    except Exception:
        icon_path = ""

    # 托盘图标：放到独立线程，主线程留给原生窗口
    global _ICON
    _ICON = tray_mod.build(monitor=MONITOR, on_open=_open_ui, on_quit=_do_exit)
    if _ICON is not None:
        def _notify(title, message):
            try:
                _ICON.notify(message, title)
            except Exception:
                pass
        MONITOR.notifier = _notify
        threading.Thread(target=_ICON.run, name="tray", daemon=True).start()

    # 若上次启用了实时监测，启动后自动恢复
    try:
        if (MONITOR.mcfg or {}).get("enabled"):
            MONITOR.start()
            print("[监测] 已按上次配置自动启动实时监测", flush=True)
    except Exception:
        pass

    # 定时汇报调度（每天 08:00 / 17:30）
    try:
        SCHEDULER.start()
    except Exception as e:
        print("[定时汇报] 启动失败: %s" % e, flush=True)
    _mark("background ready")

    app_cfg = CFG.get("app") or {}
    start_min = bool(app_cfg.get("start_minimized", True))

    # ---- 原生窗口（WebView2）；不可用时退回浏览器 ----
    global _WINDOW
    try:
        import webview
        _WINDOW = webview.create_window(
            "火点监测日报", UI_URL,
            width=1280, height=840, min_size=(1024, 660),
            background_color="#eef2f8",
            hidden=start_min,
        )

        def _on_closing():
            """点关闭 = 收进托盘，后台监测继续；退出程序走托盘菜单"""
            if _EXITING:
                return True
            try:
                _WINDOW.hide()
                print("[界面] 窗口已收进托盘，后台监测继续", flush=True)
            except Exception:
                pass
            return False

        try:
            _WINDOW.events.closing += _on_closing
        except Exception:
            pass

        def _after_start():
            if start_min:
                print("[界面] 已最小化到托盘，双击托盘图标打开窗口", flush=True)
            else:
                try:
                    _WINDOW.show()
                except Exception:
                    pass

        webview.start(_after_start, icon=icon_path or None)
    except Exception as e:
        print("[界面] 原生窗口不可用（%s），改用浏览器界面" % e, flush=True)
        try:
            webbrowser.open(UI_URL)
        except Exception:
            pass
        while not _shutdown.is_set():
            _shutdown.wait(0.5)
    finally:
        _shutdown.set()
        try:
            MONITOR.stop()
        except Exception:
            pass
        try:
            if _ICON is not None:
                _ICON.stop()
        except Exception:
            pass
        try:
            if _server:
                _server.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    cli_flags = ("--date", "--regions", "--no-shots", "--login", "--output-dir")
    if any(a.startswith(cli_flags) for a in sys.argv[1:]):
        import main
        main.main()
    else:
        main_web()
