# -*- coding: utf-8 -*-
"""实时监测（无人值守）

三条线程：
  · 监测线程   每 N 分钟查询三区县「当日」火点，发现新火点 → 本地提醒（微信可选）
  · 保活线程   每 M 分钟发一次轻量鉴权请求，刷新服务端会话；失效即自动重登
  · 看门狗     监控线程存活与「最近一次成功检测」时间，异常时本地告警并自愈

无人值守要点：
  1. 会话过期不再等人：调用 session.relogin()，纯 HTTP + 验证码自动识别（约 1 秒）；
     自动重登也失败时，才退回浏览器人工验证码，并留下明确告警。
  2. 失败不放弃：单区县查询按 3 次退避重试；整体连续失败按指数退避（上限 45 分钟）。
  3. 首次上电不刷屏：当天第一次检测只建立基线（记录已存在火点），之后新增才提醒。
  4. 全程留痕：state/monitor_events.jsonl 记录登录、检测、新火点、异常。
  5. 火点推送走 HTTP 通道（PushPlus / Server酱，见 push_notify.py），不依赖微信客户端；
     config.monitor.notify_push=false 时不截图、不发推送，只做本地托盘提醒，链路最轻。
  6. 窗口必须宽于站点入库延迟：站点 inserttime 比 observetime 晚约 68~70 分钟，
     窗口若只有 1 小时，这些点永远进不了窗口（2026-10-27 漏两点的真因），
     故默认窗口取「1天内」；断网/休眠恢复后另做一次窗口回补，见 _window()。
  7. 判新以「数据到达」为准：优先走地图接口（含 inserttime）判新，延迟到达的点
     在到站后的下一次检测就会被提醒，不受观测时间窗口限制；接口不可用时自动
     回退到窗口查询（config.monitor.arrival_check=false 可一键关闭到达判新）。
"""
import json
import os
import random
import sys
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta

from appdir import app_dir, load_config
import push_notify
import session

# 站点资源互斥锁：报告生成与实时监测共用，避免同时驱动浏览器/接口
SITE_LOCK = threading.RLock()

STATE_FILE = os.path.join(app_dir(), "state", "monitor_state.json")
EVENT_FILE = os.path.join(app_dir(), "state", "monitor_events.jsonl")
SHOT_DIR = os.path.join(app_dir(), "state", "shots_monitor")

# 监测查询时间范围（与站点筛选按钮一致）：标签 → 回看分钟数
TIME_RANGES = {
    "当前时刻": 10,
    "1小时内": 60,
    "3小时内": 180,
    "1天内": 1440,
    "3天内": 4320,
    "5天内": 7200,
}
# 默认窗口取「1天内」：站点入库延迟约 68~70 分钟（obs 13:23 → 平台 14:33 才可见），
# 窗口短于该延迟时，火点入库的那一刻就已经落在窗口外，必然漏点。
DEFAULT_TIME_RANGE = "1天内"

# 断网/休眠补偿：距上次成功检测超过一个窗口长度时，把窗口起点回补到
# 「上次成功时间 - COMPENSATE_OVERLAP_MIN 分钟」（留重叠量，避免边界记录被漏），
# 回补最多 COMPENSATE_MAX_MIN 分钟，避免一次导出过大。
COMPENSATE_OVERLAP_MIN = 5
COMPENSATE_MAX_MIN = 1440

# 到达判新（按站点 inserttime 判断"数据刚到"）：
#   · 判新容差：上次检测前 30 分钟内到站的点也算"新到"（轮询间隔/时钟偏差余量）；
#   · 突发保护：单轮判新超过该条数时改发一条汇总，避免长时间离线后一次刷屏。
ARRIVAL_GRACE_MIN = 30
ARRIVAL_BURST_MAX = 20

_state_lock = threading.Lock()


def log(*a):
    print(*a, flush=True)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return {}


def _write_state(st: dict):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _append_event(etype, **kw):
    """事件留痕（JSONL，超过 512KB 自动裁剪为最近 500 行）"""
    rec = {"ts": _now(), "type": etype}
    rec.update(kw)
    try:
        os.makedirs(os.path.dirname(EVENT_FILE), exist_ok=True)
        with open(EVENT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if os.path.getsize(EVENT_FILE) > 512 * 1024:
            with open(EVENT_FILE, encoding="utf-8") as f:
                lines = f.readlines()[-500:]
            with open(EVENT_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines)
    except OSError:
        pass


def read_events(limit=50):
    """读取最近事件（供界面展示）"""
    try:
        with open(EVENT_FILE, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
        return [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError):
        return []


def crash_log(tag, exc_info=None):
    """异常堆栈落盘（无人值守排查用；windowed 模式无控制台，必须留痕）"""
    try:
        import traceback
        path = os.path.join(app_dir(), "state", "monitor_crash.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if exc_info is not None:
            text = "".join(traceback.format_exception(*exc_info))
        else:
            text = traceback.format_exc()
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n===== %s [%s] =====\n%s" % (_now(), tag, text))
        return True
    except Exception:
        return False


class Monitor(object):
    """实时监测器（单例由 UI 持有）"""

    def __init__(self, open_ui=None):
        self.cfg = load_config()
        self.mcfg = dict(self.cfg.get("monitor") or {})
        self.open_ui = open_ui or (lambda: webbrowser.open("http://127.0.0.1:8765/"))
        self.notifier = None          # callable(title, message)
        self._thread = None
        self._ka_thread = None
        self._wd_thread = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._last_success_ts = None
        self._last_relogin_ts = 0.0
        self._last_stale_alert = 0.0
        self._last_auth_alert = 0.0
        self._arrival_fail_streak = 0      # 到达判新连续失败次数（只记首个失败事件，防刷屏）
        self._status = {
            "running": False,
            "enabled": bool(self.mcfg.get("enabled", False)),
            "interval_min": int(self.mcfg.get("interval_min", 5)),
            "keepalive_min": int(self.mcfg.get("keepalive_min", 2)),
            "auto_relogin": bool(self.mcfg.get("auto_relogin", True)),
            "notify_push": bool(self.mcfg.get("notify_push", False)),
            "arrival_check": bool(self.mcfg.get("arrival_check", True)),
            "push_channel": self.mcfg.get("push_channel", "auto"),
            "time_range": self.mcfg.get("time_range", DEFAULT_TIME_RANGE)
                          if self.mcfg.get("time_range") in TIME_RANGES else DEFAULT_TIME_RANGE,
            "push_ok": None,
            "last_push": None,
            "last_push_msg": None,
            "last_check": None,
            "last_check_result": None,
            "last_success": None,
            "next_check_at": None,
            "consecutive_failures": 0,
            "last_keepalive": None,
            "session_ok": None,
            "notified_today": 0,
            "new_last": 0,
            "last_error": None,
            "relogin_count": 0,
            "last_relogin": None,
        }

    # ---------- 配置 ----------
    def update_config(self, **kw):
        """更新监测配置并写回 config.json"""
        m = dict(self.mcfg)
        for k, v in kw.items():
            if v is None:
                continue
            # 凭据字段：空字符串视为"没改动"，避免把已保存的 token 抹掉
            if k in ("pushplus_token", "serverchan_key") and isinstance(v, str) and not v.strip():
                continue
            m[k] = v
        self.mcfg = m
        for key in ("interval_min", "keepalive_min"):
            if key in m:
                self._status[key] = int(m[key])
        for key in ("auto_relogin", "notify_push"):
            if key in m:
                self._status[key] = bool(m[key])
        if m.get("push_channel"):
            self._status["push_channel"] = m["push_channel"]
        if m.get("time_range") in TIME_RANGES:
            self._status["time_range"] = m["time_range"]
        try:
            path = os.path.join(app_dir(), "config.json")
            with open(path, encoding="utf-8") as f:
                full = json.load(f)
            full["monitor"] = m
            with open(path, "w", encoding="utf-8") as f:
                json.dump(full, f, ensure_ascii=False, indent=2)
        except (ValueError, OSError) as e:
            log("[监测] 配置保存失败: %s" % e)

    def status(self) -> dict:
        st = dict(self._status)
        st["push_summary"] = "%s / %s" % (st.get("push_channel") or "auto",
                                          "推送已开启" if st.get("notify_push") else "推送已关闭")
        # 回填推送凭据，让界面能显示已保存的值（否则每次打开都是空的，
        # 一点保存就把磁盘上的 token 覆盖成空串）
        m = self.mcfg or {}
        st["pushplus_token"] = m.get("pushplus_token") or ""
        st["serverchan_key"] = m.get("serverchan_key") or ""
        st["push_image_upload"] = bool(m.get("push_image_upload", True))
        st["push_channel"] = m.get("push_channel") or st.get("push_channel") or "auto"
        st["arrival_check"] = self._arrival_on()
        st["build_ts"] = _now()
        return st

    # ---------- 启停 ----------
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._stop.clear()
            self._status["running"] = True
            self._status["enabled"] = True
            self._started_at = time.time()
            self._thread = threading.Thread(target=self._loop, name="monitor-loop", daemon=True)
            self._thread.start()
            if self.mcfg.get("keepalive_min"):
                self._ka_thread = threading.Thread(target=self._keepalive_loop,
                                                   name="monitor-keepalive", daemon=True)
                self._ka_thread.start()
            self._wd_thread = threading.Thread(target=self._watchdog_loop,
                                               name="monitor-watchdog", daemon=True)
            self._wd_thread.start()
        log("[监测] 实时监测已启动，间隔 %d 分钟，保活 %s 分钟，自动重登 %s"
            % (self._status["interval_min"], self._status["keepalive_min"],
               "开" if self._status["auto_relogin"] else "关"))
        _append_event("monitor_start", interval_min=self._status["interval_min"])
        return True

    def stop(self):
        with self._lock:
            self._stop.set()
            self._status["running"] = False
            self._status["enabled"] = False
        log("[监测] 实时监测已停止")
        _append_event("monitor_stop")

    # ---------- 提醒 ----------
    def _notify(self, title, message, kind="info"):
        log("[提醒] %s | %s" % (title, message.replace("\n", " ")))
        _append_event("alert", title=title, msg=message, kind=kind)
        if self.notifier:
            try:
                self.notifier(title, message)
            except Exception as e:
                log("[提醒] 本地提醒失败: %s" % e)

    def _push_on(self):
        """是否启用火点推送（HTTP 通道，不依赖微信客户端）"""
        if not self._status.get("notify_push"):
            return False
        return (self.mcfg.get("push_channel") or "auto").lower() != "none"

    # ---------- 会话 ----------
    def _cooldown_ok(self, seconds=60):
        return (time.time() - self._last_relogin_ts) >= seconds

    def _note_relogin(self, auto_ok):
        self._last_relogin_ts = time.time()
        self._status["relogin_count"] = int(self._status.get("relogin_count") or 0) + 1
        self._status["last_relogin"] = _now()
        _append_event("relogin", auto=bool(auto_ok))
        if not auto_ok:
            self._notify("需要人工登录",
                         "自动登录未成功，已打开操作界面；请输入验证码后监测自动恢复。",
                         kind="warn")

    def _auth_fail_alert(self, msg):
        """自动登录失败告警（30 分钟内只提醒一次；程序会继续按周期重试，不等人）"""
        now = time.time()
        if now - self._last_auth_alert < 1800:
            return
        self._last_auth_alert = now
        self._notify("自动登录失败（将自动重试）",
                     "会话已过期且自动登录未成功：%s\n程序会继续按周期尝试，无需人工；"
                     "若长时间不恢复，请检查站点是否改版或账号状态。" % msg,
                     kind="warn")

    def _ensure_session(self):
        """返回可用会话；失效时自动重登（含冷却，避免频繁重登）"""
        s = session.load_session()
        state = session.probe(s)
        if state is True:
            return s
        if state is None:
            raise RuntimeError("网络异常，暂时无法校验会话（不做重登）")
        if not self._cooldown_ok(60):
            raise session.SessionExpired("会话失效且距上次重登不足 60 秒")
        log("[监测] 登录会话失效，开始自动重登 ...")
        try:
            auto_ok = session.relogin()
        except Exception as e:
            self._last_relogin_ts = time.time()   # 失败也计冷却，避免两个线程同时猛试
            self._auth_fail_alert(str(e))
            raise
        self._note_relogin(auto_ok)
        s = session.load_session()
        if not session.session_valid(s):
            raise session.SessionExpired("自动重登后会话仍无效（可能账号密码或站点异常）")
        log("[监测] 会话已恢复，继续监测")
        return s

    # ---------- 监测主循环 ----------
    def _next_delay(self, failed: bool) -> float:
        base = max(1, int(self._status.get("interval_min") or 5)) * 60.0
        if not failed:
            return base + random.uniform(0, 15)
        cf = max(1, int(self._status.get("consecutive_failures") or 1))
        return min(base * (2 ** min(cf, 4)), 45 * 60) + random.uniform(0, 30)

    def _loop(self):
        if self._stop.wait(8):
            return
        while not self._stop.is_set():
            failed = False
            try:
                res = self.check_once()
                failed = bool(res.get("error")) and not res.get("skipped")
            except Exception as e:
                failed = True
                crash_log("loop", sys.exc_info())
                self._on_error("%s: %s" % (type(e).__name__, e))
            delay = self._next_delay(failed)
            self._status["next_check_at"] = datetime.fromtimestamp(time.time() + delay).strftime("%H:%M:%S")
            if self._stop.wait(delay):
                break
    def _on_error(self, msg):
        self._status["consecutive_failures"] = int(self._status.get("consecutive_failures") or 0) + 1
        cf = self._status["consecutive_failures"]
        self._status["last_error"] = msg
        log("[监测] 本轮异常（连续 %d 次）: %s" % (cf, msg))
        _append_event("check_error", msg=msg, consecutive=cf)
        if cf in (3, 10, 30) or cf % 50 == 0:
            self._notify("监测连续失败", "已连续 %d 次检测失败：%s" % (cf, msg), kind="warn")

    # ---------- 保活循环 ----------
    def _keepalive_loop(self):
        while not self._stop.wait(20):
            try:
                self.keepalive()
            except Exception as e:
                log("[监测] 保活异常: %s" % e)
            if self._stop.wait(max(1, int(self._status.get("keepalive_min") or 2)) * 60):
                break

    def keepalive(self) -> bool:
        """用受保护的端点探测并刷新会话；失效时自动重登。返回会话是否有效

        注意：不能用 selectExtentsByTableNameAndId.do 之类的公开接口做保活探针，
        它不带 cookie 也返回 200，会把"已过期"误判为"有效"。
        """
        s = session.load_session()
        ok = session.probe(s)
        self._status["last_keepalive"] = _now()
        if ok is None:
            log("[保活] 网络异常（无法判断会话，按网络问题处理，不触发重登）")
            return False
        self._status["session_ok"] = ok
        if ok:
            log("[保活] 会话有效，已刷新（%s）" % datetime.now().strftime("%H:%M:%S"))
            return True
        log("[保活] 会话已失效，触发自动重登 ...")
        try:
            self._ensure_session()
            self._status["session_ok"] = True
            log("[保活] 自动重登完成，会话已刷新")
            return True
        except Exception as e:
            self._status["session_ok"] = False
            log("[保活] 自动重登失败: %s" % e)
            _append_event("keepalive_fail", msg=str(e))
            return False

    # ---------- 看门狗 ----------
    def _stale_min(self):
        try:
            return max(10, int(self.mcfg.get("stale_alert_min", 30)))
        except Exception:
            return 30

    def _watchdog_loop(self):
        while not self._stop.wait(45):
            try:
                self._watchdog_tick()
            except Exception as e:
                log("[看门狗] 自检异常: %s" % e)

    def _watchdog_tick(self):
        # 1) 线程自愈
        if self._thread is None or not self._thread.is_alive():
            log("[看门狗] 监测线程已退出，正在重启 ...")
            _append_event("watchdog_restart")
            t = threading.Thread(target=self._loop, name="monitor-loop", daemon=True)
            self._thread = t
            t.start()
        if self.mcfg.get("keepalive_min") and (self._ka_thread is None or not self._ka_thread.is_alive()):
            log("[看门狗] 保活线程已退出，正在重启 ...")
            t = threading.Thread(target=self._keepalive_loop, name="monitor-keepalive", daemon=True)
            self._ka_thread = t
            t.start()
        # 2) 长时间没有成功检测
        last = self._last_success_ts or self._started_at
        age_min = (time.time() - last) / 60.0
        if age_min > self._stale_min() and (time.time() - self._last_stale_alert) > 1800:
            self._last_stale_alert = time.time()
            self._notify("监测可能中断",
                         "已 %.0f 分钟没有成功完成一次火点检测，请检查网络与登录状态。"
                         % age_min, kind="warn")

    @staticmethod
    def _fire_text(pt: dict, region_name: str) -> str:
        """火点推送文字（与报告口径一致）"""
        village = (" · " + pt["village"]) if pt.get("village") else ""
        lines = [
            "【火点监测日报】发现新火点",
            "区域：%s" % (region_name or pt.get("county", "")),
            "乡镇：%s%s" % (pt.get("town", ""), village),
            "时间：%s" % pt.get("observetime", pt.get("time", "")),
            "经纬度：%.4f, %.4f" % (pt.get("lon", 0), pt.get("lat", 0)),
            "频次：%s　土地类型：%s" % (pt.get("frequency", ""), pt.get("land_type", "")),
            "卫星：%s　核实状态：%s" % (pt.get("satellite", ""), pt.get("verify_status", "")),
        ]
        return "\n".join(lines)

    # ---------- 单次检测 ----------
    def _last_success_dt(self):
        """上次成功检测的时间（内存值 + state 里的 last_success，跨重启也有效）"""
        cands = []
        if self._last_success_ts:
            try:
                cands.append(datetime.fromtimestamp(self._last_success_ts))
            except (OverflowError, OSError, ValueError):
                pass
        st = _read_state()
        try:
            cands.append(datetime.strptime(str(st.get("last_success") or ""),
                                           "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError):
            pass
        return max(cands) if cands else None

    def _window(self):
        """按配置的时间范围返回 (标签, 开始时间, 结束时间, 回补分钟数)

        基准窗口与站点筛选按钮口径一致（默认「1天内」），日报仍按整天查询，互不影响。
        另做「断网/休眠补偿」：若距上次成功检测的间隔已超过窗口长度，说明中间有一段
        时间根本没查过，直接按滑窗查会留下空洞。此时把窗口起点回退到
        「上次成功时间 - 5 分钟」，把中断期间入库的火点捞回来。

        回补的边界（重要）：
          · 最多回补 COMPENSATE_MAX_MIN（1 天），避免长时间离线后一次导出过大；
          · 不回退到「当天 0 点」之前——前一天的积分属于前一天（基线/去重按天记录），
            跨天回补容易把旧点当成新点推送；
          · 只扩大不缩小：若基准窗口本身已比回补起点更早（如默认「1天内」），
            则保持基准窗口不动。
        """
        label = self.mcfg.get("time_range") or DEFAULT_TIME_RANGE
        if label not in TIME_RANGES:
            label = DEFAULT_TIME_RANGE
        minutes = TIME_RANGES[label]
        end_dt = datetime.now()
        start_dt = end_dt - timedelta(minutes=minutes)
        compensated = 0

        last = self._last_success_dt()
        if last is not None:
            gap_min = (end_dt - last).total_seconds() / 60.0
            if gap_min > minutes:                      # 中断时间超过窗口 → 窗口有空洞
                cand = last - timedelta(minutes=COMPENSATE_OVERLAP_MIN)
                floor_dt = end_dt - timedelta(minutes=COMPENSATE_MAX_MIN)
                if cand < floor_dt:                    # 上限：最多回补 1 天
                    cand = floor_dt
                today0 = end_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                if cand < today0:                      # 不跨天
                    cand = today0
                if cand < start_dt:                    # 只扩大、不缩小
                    compensated = int((start_dt - cand).total_seconds() / 60.0)
                    start_dt = cand
        return label, start_dt, end_dt, compensated

    def _fetch_region(self, region, today, start_dt=None, end_dt=None, tries=3):
        """查询一个区县（带退避重试与会话自愈），返回火点列表"""
        import firepoints
        last = None
        for attempt in range(1, tries + 1):
            try:
                return firepoints.fetch_firepoints(self._session, region, today,
                                                   start_dt=start_dt, end_dt=end_dt)
            except session.SessionExpired as e:
                last = e
                if attempt == tries:
                    raise
                log("[监测] %s 查询遭遇会话过期，重登后重试（%d/%d）" % (region["name"], attempt, tries))
                try:
                    self._session = self._ensure_session()
                except Exception as e2:
                    raise session.SessionExpired(str(e2))
            except Exception as e:
                last = e
                if attempt == tries:
                    raise
                wait = min(2 ** attempt, 8)
                log("[监测] %s 查询失败（%d/%d）：%s，%ds 后重试"
                    % (region["name"], attempt, tries, e, wait))
                time.sleep(wait)
        raise last if last else RuntimeError("查询失败")

    # ---------- 判新规则（到达判新） ----------
    @staticmethod
    def _parse_state_dt(v):
        """解析 state 里的时间串（%Y-%m-%d %H:%M:%S）→ datetime 或 None"""
        try:
            return datetime.strptime(str(v or ""), "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None

    def _arrival_on(self):
        """config.monitor.arrival_check（默认 true）：关闭后完全走原来的窗口查询"""
        try:
            return bool(self.mcfg.get("arrival_check", True))
        except Exception:
            return True

    @staticmethod
    def _is_fresh(pt, since):
        """该点是不是「我们上次检测之后才到站」的新数据（按 inserttime 判断）"""
        ins = pt.get("insert_ts")
        if since is None or ins is None:
            return False
        return ins >= since - timedelta(minutes=ARRIVAL_GRACE_MIN)

    # ---------- 提醒/推送 ----------
    def _alert_new(self, region, new_pts, today, label, notify, notified, result):
        """逐条提醒/推送一批新火点（含截图），并把 id 记入 notified"""
        region_name = (region or {}).get("name") or (new_pts[0].get("county") if new_pts else "")
        log("[监测] %s 发现 %d 个新火点" % (region_name or "未知区县", len(new_pts)))
        shots = []
        if self._push_on() and region:
            # 站点偶发加载慢，截图失败重试一次；仍失败则本次只推文字
            for attempt in (1, 2):
                try:
                    import shots as shots_mod
                    os.makedirs(SHOT_DIR, exist_ok=True)
                    shots = shots_mod.take_shots(region, today, new_pts, SHOT_DIR)
                    break
                except Exception as e:
                    log("[监测] %s 截图失败（第 %d 次）: %s" % (region_name, attempt, e))
                    if attempt == 2:
                        log("[监测] %s 本次仅推送文字（截图两次均失败）" % region_name)
        for i, pt in enumerate(new_pts):
            text = self._fire_text(pt, region_name)
            text += "\n范围：最近%s" % label
            shot = shots[i] if i < len(shots) else None
            _append_event("new_point", id=pt["id"], region=region_name,
                          town=pt.get("town"), time=pt.get("observetime"),
                          lon=pt.get("lon"), lat=pt.get("lat"),
                          satellite=pt.get("satellite"), insert=pt.get("inserttime"))
            alerted = False
            if notify:
                self._notify("发现新火点 · %s" % (pt.get("town") or region_name),
                             text, kind="fire")
                alerted = True
            if self._push_on():
                title = "【火点监测】新火点 · %s" % (pt.get("town") or region_name)
                ok, msg, ch = push_notify.push(title, text, shot, self.mcfg)
                self._status["push_ok"] = ok
                self._status["last_push"] = _now()
                self._status["last_push_msg"] = msg
                _append_event("push", ok=ok, channel=ch, msg=msg, id=pt["id"])
                if ok:
                    alerted = True
                    log("[监测] 已推送（%s）%s 火点%d" % (ch, region_name, pt["id"]))
                else:
                    log("[监测] 火点推送失败: %s" % msg)
            if alerted:
                result["notified"] += 1
            notified.add(pt["id"])

    def _alert_burst(self, points, today, notify, result):
        """突发保护：一次判新太多时只发一条汇总（按区县列条数），避免刷屏

        逐条明细仍写入 monitor_events.jsonl（new_point），只是不再逐条提醒/推送。
        """
        counts = {}
        for p in points:
            cname = p.get("county") or "未知区县"
            counts[cname] = counts.get(cname, 0) + 1
        detail = "、".join("%s %d 个" % (k, v) for k, v in counts.items())
        msg = ("本轮新到站火点 %d 个（超过 %d 个阈值），改为汇总提醒：%s。"
               "逐条明细已记录到 state\\monitor_events.jsonl。"
               % (len(points), ARRIVAL_BURST_MAX, detail))
        log("[监测] 突发保护：本轮判新 %d 个 > %d，已改发汇总提醒" % (len(points), ARRIVAL_BURST_MAX))
        _append_event("burst_summary", date=today, total=len(points), counts=counts)
        for p in points:                    # 留痕但不推送
            _append_event("new_point", id=p["id"], region=p.get("county") or "",
                          town=p.get("town"), time=p.get("observetime"),
                          lon=p.get("lon"), lat=p.get("lat"),
                          satellite=p.get("satellite"), insert=p.get("inserttime"),
                          burst=True)
        if notify:
            self._notify("发现批量新火点（%d 个）" % len(points), msg, kind="warn")
            result["notified"] += 1
        if self._push_on():
            ok, pmsg, ch = push_notify.push("【火点监测】批量新火点（%d 个）" % len(points),
                                            msg, None, self.mcfg)
            self._status["push_ok"] = ok
            self._status["last_push"] = _now()
            self._status["last_push_msg"] = pmsg
            _append_event("push", ok=ok, channel=ch, msg=pmsg, burst=True)
            log("[监测] 批量汇总推送%s" % ("成功（%s）" % ch if ok else "失败: %s" % pmsg))

    def _alert_grouped(self, points, today, label, notify, notified, result):
        """按区县分组提醒；超过突发阈值时改发一条汇总"""
        if not points:
            return
        if len(points) > ARRIVAL_BURST_MAX:
            self._alert_burst(points, today, notify, result)
            for p in points:
                notified.add(p["id"])
            return
        by_region = {}
        for p in points:
            by_region.setdefault(p.get("county") or "", []).append(p)
        for region in self.cfg["regions"]:
            pts = by_region.pop(region["name"], [])
            if pts:
                self._alert_new(region, pts, today, label, notify, notified, result)
        for _name, pts in by_region.items():      # 兜底：未在配置里的区县（理论上不会出现）
            self._alert_new(None, pts, today, label, notify, notified, result)

    def _fetch_arrivals(self, start_dt):
        """到达判新：一次请求取回含 inserttime 的全部火点

        返回点列表；接口不可用/异常时返回 None（调用方回退窗口查询）。
        任何异常都在这里吞掉：判新路径不可用不能打断监测循环。
        """
        import firepoints
        names = [r["name"] for r in self.cfg["regions"]]
        cids = [r.get("county_id") for r in self.cfg["regions"] if r.get("county_id")]
        try:
            pts, ok = firepoints.fetch_arrivals(self._session, names, county_ids=cids,
                                               window_start=start_dt)
        except Exception as e:
            log("[监测] 到达判新异常（按不可用处理）: %s" % e)
            return None
        if not ok:
            return None
        return pts

    def _apply_window(self, today, label, notify, notified, baseline, result, start_dt, end_dt):
        """兜底路径：按区县 count+export 查窗口内火点（原有行为，导出无入库时间）"""
        collected = []
        errors = []
        for region in self.cfg["regions"]:
            try:
                pts = self._fetch_region(region, today, start_dt, end_dt)
            except Exception as e:
                errors.append("%s: %s" % (region["name"], e))
                log("[监测] %s 查询失败: %s" % (region["name"], e))
                continue
            collected.append((region, pts))
            result["regions"].append({"name": region["name"], "total": len(pts)})

        if not collected:
            raise RuntimeError("；".join(errors) or "全部区县查询失败")

        # 当天首次检测：建立基线，避免"上电即刷屏"
        if baseline:
            result["baseline"] = True
            total = 0
            for _region, pts in collected:
                for p in pts:
                    notified.add(p["id"])
                total += len(pts)
            if total and notify:
                self._notify("监测已启动（基线）",
                             "最近%s已有 %d 个火点，已记录为基线；此后新增火点将实时提醒。"
                             % (label, total), kind="info")
            log("[监测] 基线（最近%s）：已有 %d 个火点（不逐条提醒）" % (label, total))
            _append_event("baseline", date=today, total=total, time_range=label, path="window")
            result["new"] = 0
        else:
            for region, pts in collected:
                new_pts = [p for p in pts if p["id"] not in notified]
                if not new_pts:
                    continue
                result["new"] += len(new_pts)
                self._alert_new(region, new_pts, today, label, notify, notified, result)
        result["warnings"] = errors

    def _fill_county(self, pts):
        """districtname 段数不足的点：按 townid 补上配置里的区县名（提醒文案更好读）"""
        by_id = {}
        for r in self.cfg["regions"]:
            if r.get("county_id"):
                by_id[r["county_id"]] = r["name"]
        for p in pts:
            if not p.get("county"):
                p["county"] = by_id.get(p.get("county_id"), "")
        return pts

    def _apply_arrivals(self, pts, today, label, notify, notified, since, baseline, result):
        """到达判新路径：按 inserttime 判新，基线段不再一律静默

        判新真值表（每点独立判断）：
          · id 已在 notified           → 老点，跳过
          · since 为空（全新安装）      → 只发汇总基线，全部静默记入 notified
          · 基线轮 + insert_ts >= since → 判新（正是"我们没跑的时候延迟到达"的信息）
          · 非基线轮：insert_ts >= since-30分钟 或 观测时间在窗口内 → 判新
        """
        counts = {}
        for p in self._fill_county(pts):
            cname = p.get("county") or ""
            counts[cname] = counts.get(cname, 0) + 1
        for region in self.cfg["regions"]:
            result["regions"].append({"name": region["name"],
                                      "total": counts.get(region["name"], 0)})

        new_pts = [p for p in pts
                   if p["id"] not in notified
                   and (self._is_fresh(p, since) or (not baseline and p.get("in_window")))]

        if baseline:
            result["baseline"] = True
            if since is None or not new_pts:
                total = len(pts)
                for p in pts:
                    notified.add(p["id"])
                if total and notify:
                    self._notify("监测已启动（基线）",
                                 "最近%s已有 %d 个火点，已记录为基线；此后新增火点将实时提醒。"
                                 % (label, total), kind="info")
                log("[监测] 基线（最近%s）：已有 %d 个火点（不逐条提醒）" % (label, total))
                _append_event("baseline", date=today, total=total, time_range=label, path="arrival")
                result["new"] = 0
                return
            # 基线里"上次检测后才到站"的点照常提醒（重启/离线期间延迟到达的数据）
            log("[监测] 基线（最近%s）：已有 %d 个火点；其中 %d 个是上次检测后新到站的，照常提醒"
                % (label, len(pts), len(new_pts)))
            for p in pts:
                notified.add(p["id"])
            _append_event("baseline", date=today, total=len(pts), time_range=label,
                          path="arrival", fresh=len(new_pts))
            result["new"] = len(new_pts)
            self._alert_grouped(new_pts, today, label, notify, notified, result)
            return

        result["new"] = len(new_pts)
        if new_pts:
            self._alert_grouped(new_pts, today, label, notify, notified, result)

    def check_once(self, notify=True, date_str=None) -> dict:
        """检测一次火点并提醒新增，返回本次结果（date_str 可指定归属日期）

        优先「到达判新」（一次地图接口请求，按 inserttime 判新，能抓到延迟入库的火点）；
        不可用时回退「窗口查询」（原逻辑，按观测时间窗口 + 导出 xls）。
        """
        today = date_str or date.today().strftime("%Y-%m-%d")
        label, start_dt, end_dt, comp_min = self._window()
        result = {"date": today, "time_range": label, "regions": [], "new": 0, "notified": 0,
                  "baseline": False, "skipped": False, "warnings": [], "error": None,
                  "path": None,
                  "window": "%s ~ %s" % (start_dt.strftime("%m-%d %H:%M"),
                                         end_dt.strftime("%m-%d %H:%M")),
                  "compensated_min": comp_min}
        if comp_min:
            log("[监测] 距上次成功检测已超过一个窗口，本次窗口向前回补 %d 分钟（%s ~ %s）"
                % (comp_min, start_dt.strftime("%m-%d %H:%M"), end_dt.strftime("%m-%d %H:%M")))

        if not SITE_LOCK.acquire(blocking=False):
            result["error"] = "报告正在生成，本次检测已跳过"
            result["skipped"] = True
            self._status["last_check"] = datetime.now().strftime("%H:%M:%S")
            self._status["last_check_result"] = result["error"]
            log("[监测] 本次检测跳过：%s" % result["error"])
            return result
        try:
            st = _read_state()
            with _state_lock:
                notified = set(int(x) for x in (st.get("notified") or {}).get(today, []))
                baseline = today not in (st.get("notified") or {})
            # 判新基准：上次成功检测的时间（跨重启有效；全新安装为空）
            cands = [self._parse_state_dt(st.get(k)) for k in ("last_check", "last_success")]
            cands = [c for c in cands if c is not None]
            since = max(cands) if cands else None

            self._session = self._ensure_session()
            self._status["session_ok"] = True

            pts = self._fetch_arrivals(start_dt) if self._arrival_on() else None
            if pts is not None:
                result["path"] = "arrival"
                self._arrival_fail_streak = 0
                self._apply_arrivals(pts, today, label, notify, notified, since, baseline, result)
            else:
                result["path"] = "window"
                if self._arrival_on():
                    self._arrival_fail_streak += 1
                    if self._arrival_fail_streak == 1:
                        _append_event("arrival_fallback", msg="到达判新不可用，回退窗口查询")
                    log("[监测] 到达判新不可用，回退窗口查询（连续 %d 次）"
                        % self._arrival_fail_streak)
                self._apply_window(today, label, notify, notified, baseline, result,
                                   start_dt, end_dt)

            st.setdefault("notified", {})[today] = sorted(notified)
            for k in list(st["notified"].keys())[:-3]:
                st["notified"].pop(k, None)
            st["last_check"] = _now()
            st["last_success"] = _now()
            st["session_alerted"] = False
            with _state_lock:
                _write_state(st)

            self._last_success_ts = time.time()
            self._status["last_success"] = st["last_success"]
            self._status["consecutive_failures"] = 0
            self._status["last_error"] = None
            self._status["notified_today"] = len(notified)
            self._status["new_last"] = result["new"]
            if result["baseline"]:
                self._status["last_check_result"] = ("基线：最近%s已有 %d 个火点"
                                                     % (label, len(notified)))
            else:
                self._status["last_check_result"] = (
                    "%s 新增 %d 个，已提醒 %d 个"
                    % ("到达判新" if result["path"] == "arrival" else "最近%s" % label,
                       result["new"], result["notified"]))
            if result["warnings"]:
                self._status["last_check_result"] += ("（%d 个区县查询失败）"
                                                      % len(result["warnings"]))
        except Exception as e:
            result["error"] = str(e)
            crash_log("check", sys.exc_info())
            self._on_error(str(e))
            self._status["last_check_result"] = result["error"]
        finally:
            self._status["last_check"] = datetime.now().strftime("%H:%M:%S")
            SITE_LOCK.release()

        log("[监测] 检测完成：%s" % (self._status.get("last_check_result") or result.get("error")))
        return result
