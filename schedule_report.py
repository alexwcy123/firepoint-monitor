# -*- coding: utf-8 -*-
"""定时段汇报：每天 08:00 / 17:30 汇总上一时段火点情况并推送到微信

汇报口径（与值班格式一致）：
  · 08:00 场：前一天 17:30 → 当天 08:00
  · 17:30 场：当天 08:00 → 当天 17:30
文案示例：
  10月21日17:30至10月22日8:00，汇报时间内，平台监测未发现疑似火点、黑斑情况。值班人员将持续关注。
  10月14日8:00至10月14日17:30，汇报时间内，平台监测发现谯城区1处疑似热异常点，
  蒙城县3处疑似热异常点，利辛县6处疑似热异常点，除上述情况外，未发现其他疑似火点、黑斑情况。
  值班人员将持续关注。

实现要点：
  · 独立线程按分钟轮询，到点触发；用 state/report_schedule.json 记录「已发场次」防重复
  · 电脑关机/休眠错过的时间点，启动后只在 30 分钟宽限内补发，避免开机狂发历史消息
  · 查询用区县边界 + 时间窗（与实时监测同一套接口），统计各区县条数
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta

from appdir import app_dir, load_config
import session

SCHEDULE_FILE = os.path.join(app_dir(), "state", "report_schedule.json")
# 错过时间点后的补发宽限（分钟）；超过则跳过该场，避免开机补发一堆历史
CATCHUP_MIN = 30

DEFAULT_TIMES = ["08:00", "17:30"]


def log(*a):
    print(*a, flush=True)


def _load_state():
    try:
        with open(SCHEDULE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return {}


def _save_state(st):
    try:
        os.makedirs(os.path.dirname(SCHEDULE_FILE), exist_ok=True)
        tmp = SCHEDULE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SCHEDULE_FILE)
    except OSError:
        pass


def _fmt(dt):
    """中文时间：10月21日17:30（不补零，与值班写法一致）"""
    return "%d月%d日%d:%02d" % (dt.month, dt.day, dt.hour, dt.minute)


def window_for(now=None):
    """按当前时间判断应该汇报哪个时段，返回 (场次key, 开始dt, 结束dt)

    · 08:00 场：昨天 17:30 → 今天 08:00
    · 17:30 场：今天 08:00 → 今天 17:30
    其他时间返回 None（由调用方决定用哪个最近的场次）
    """
    now = now or datetime.now()
    if now.hour < 12:
        end = now.replace(hour=8, minute=0, second=0, microsecond=0)
        start = (end - timedelta(days=1)).replace(hour=17, minute=30)
        return ("08:00", start, end)
    end = now.replace(hour=17, minute=30, second=0, microsecond=0)
    start = now.replace(hour=8, minute=0, second=0, microsecond=0)
    return ("17:30", start, end)


def build_text(counts: dict, start: datetime, end: datetime) -> str:
    """按值班格式拼接汇报文字

    counts: {区县名: 火点数}，顺序按 config 里的区县顺序
    """
    head = "%s至%s，汇报时间内，平台监测" % (_fmt(start), _fmt(end))
    hits = [(n, c) for n, c in counts.items() if c > 0]
    if not hits:
        return head + "未发现疑似火点、黑斑情况。值班人员将持续关注。"
    parts = "，".join("%s%d处疑似热异常点" % (n, c) for n, c in hits)
    return head + "发现" + parts + "，除上述情况外，未发现其他疑似火点、黑斑情况。值班人员将持续关注。"


def count_firepoints(start: datetime, end: datetime) -> dict:
    """统计时间窗内各区县火点数，返回 {区县名: 数量}（按 config 顺序）"""
    import firepoints
    cfg = load_config()
    s = session.ensure_session()
    out = {}
    for region in cfg["regions"]:
        try:
            pts = firepoints.fetch_firepoints(s, region, start.strftime("%Y-%m-%d"),
                                              start_dt=start, end_dt=end)
            out[region["name"]] = len(pts)
        except Exception as e:
            log("[定时汇报] %s 查询失败: %s" % (region["name"], e))
            out[region["name"]] = 0
    return out


def run_once(slot=None, push=True, now=None):
    """执行一次汇报：统计 + 拼文案 + 推送。返回 {"ok","text","counts","slot"}"""
    import push_notify
    now = now or datetime.now()
    if slot is None:
        slot, start, end = window_for(now)
    else:
        start, end = slot
    counts = count_firepoints(start, end)
    text = build_text(counts, start, end)
    total = sum(counts.values())
    log("[定时汇报] %s ~ %s 共 %d 个火点" % (_fmt(start), _fmt(end), total))
    log("[定时汇报] 文案: %s" % text)

    title = "【火点监测汇报】%s至%s" % (_fmt(start), _fmt(end))
    ok, msg, ch = (False, "未启用推送", "")
    cfg = load_config()
    if push and (cfg.get("monitor") or {}).get("notify_push", True):
        try:
            ok, msg, ch = push_notify.push(title, text, None, cfg.get("monitor") or {})
        except Exception as e:
            ok, msg = False, str(e)
    if ok:
        log("[定时汇报] 已推送（%s）" % ch)
    else:
        log("[定时汇报] 推送未成功: %s" % msg)
    return {"ok": ok, "msg": msg, "channel": ch, "text": text,
            "counts": counts, "total": total,
            "start": start.strftime("%Y-%m-%d %H:%M"), "end": end.strftime("%Y-%m-%d %H:%M")}


def day_slots(d):
    """给定日期，返回该日两个汇报时段 [(名称, 开始, 结束), ...]

    · 早场：前一日 17:30 → 当日 08:00
    · 晚场：当日 08:00 → 当日 17:30
    """
    prev = d - timedelta(days=1)
    s1 = datetime.combine(prev, datetime.min.time()) + timedelta(hours=17, minutes=30)
    e1 = datetime.combine(d, datetime.min.time()) + timedelta(hours=8)
    s2 = e1
    e2 = datetime.combine(d, datetime.min.time()) + timedelta(hours=17, minutes=30)
    return [("早场", s1, e1), ("晚场", s2, e2)]


def _parse_obs(s):
    """解析观测时间：'2026-10-14 09:15' / '2026-10-14 09:15:00' 都兼容"""
    s = str(s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def count_day_slots(d):
    """一次查询拿回「前一日17:30 → 当日17:30」的全部火点，本地按两段分桶

    比分别查两次省一半请求（3 次而不是 6 次），且两段数据来源一致。
    返回 [(名称, 开始, 结束, {区县:数量}), ...]
    """
    import firepoints
    cfg = load_config()
    slots = day_slots(d)
    window_start, window_end = slots[0][1], slots[-1][2]
    counts = [{r["name"]: 0 for r in cfg["regions"]} for _ in slots]

    s = session.ensure_session()
    for region in cfg["regions"]:
        try:
            pts = firepoints.fetch_firepoints(
                s, region, window_start.strftime("%Y-%m-%d"),
                start_dt=window_start, end_dt=window_end)
        except Exception as e:
            log("[定时汇报] %s 查询失败: %s" % (region["name"], e))
            continue
        for p in pts:
            obs = _parse_obs(p.get("observetime"))
            if obs is None:
                continue
            for i, (_name, st, en) in enumerate(slots):
                # 早场 [st, en)，晚场 [st, en]，避免 08:00 整点被重复计入
                if st <= obs <= en and (i == len(slots) - 1 or obs < en):
                    counts[i][region["name"]] += 1
                    break
    return [(slots[i][0], slots[i][1], slots[i][2], counts[i]) for i in range(len(slots))]


def run_day(date_str, push=True, which="both"):
    """按指定日期汇报该日的两个时段（可只报其中一场）

    which: both / morning（早场）/ evening（晚场）
    返回 {"date","ok_count","items":[{slot,text,ok,msg,channel,counts,total,start,end}]}
    """
    import push_notify
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError("日期格式应为 YYYY-MM-DD")

    cfg = load_config()
    mcfg = cfg.get("monitor") or {}
    do_push = bool(push) and mcfg.get("notify_push", True)

    items = []
    for name, start, end, counts in count_day_slots(d):
        if which == "morning" and name != "早场":
            continue
        if which == "evening" and name != "晚场":
            continue
        text = build_text(counts, start, end)
        total = sum(counts.values())
        log("[按日汇报] %s %s %s ~ %s 共 %d 个火点"
            % (date_str, name, _fmt(start), _fmt(end), total))
        log("[按日汇报] 文案: %s" % text)

        title = "【火点监测汇报】%s至%s" % (_fmt(start), _fmt(end))
        ok, msg, ch = (False, "仅预览（未推送）", "")
        if do_push:
            try:
                ok, msg, ch = push_notify.push(title, text, None, mcfg)
            except Exception as e:
                ok, msg = False, str(e)
        items.append({"slot": name, "ok": ok, "msg": msg, "channel": ch,
                      "text": text, "counts": counts, "total": total,
                      "start": start.strftime("%Y-%m-%d %H:%M"),
                      "end": end.strftime("%Y-%m-%d %H:%M")})
    return {"date": d.strftime("%Y-%m-%d"),
            "ok_count": sum(1 for x in items if x["ok"]),
            "items": items}


class Scheduler(object):
    """定时汇报调度器（单例，由 UI 持有）"""

    def __init__(self):
        self._thread = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_result = None

    def _cfg(self):
        cfg = load_config()
        sch = (cfg.get("monitor") or {}).get("report_schedule") or {}
        times = sch.get("times") or DEFAULT_TIMES
        clean = []
        for t in times:
            try:
                hh, mm = str(t).split(":")
                h, m = int(hh), int(mm)
                if 0 <= h <= 23 and 0 <= m <= 59:
                    clean.append("%02d:%02d" % (h, m))
            except Exception:
                continue
        return {"enabled": bool(sch.get("enabled", True)),
                "times": sorted(set(clean)) or list(DEFAULT_TIMES),
                "push": bool(sch.get("push", True))}

    def status(self):
        c = self._cfg()
        st = _load_state()
        running = bool(self._thread and self._thread.is_alive())
        return {"running": running, "enabled": c["enabled"], "times": c["times"],
                "push": c["push"], "sent": st.get("sent") or {},
                "last_result": self._last_result}

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="report-scheduler", daemon=True)
            self._thread.start()
        c = self._cfg()
        log("[定时汇报] 已启动，每天 %s 推送（%s）"
            % ("、".join(c["times"]), "开启" if c["enabled"] else "已关闭"))
        return True

    def stop(self):
        self._stop.set()
        log("[定时汇报] 已停止")

    def _loop(self):
        while not self._stop.wait(20):
            try:
                self._tick()
            except Exception as e:
                log("[定时汇报] 调度异常: %s" % e)

    def _tick(self):
        c = self._cfg()
        if not c["enabled"]:
            return
        now = datetime.now()
        st = _load_state()
        sent = st.get("sent") or {}
        for t in c["times"]:
            hh, mm = [int(x) for x in t.split(":")]
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            key = target.strftime("%Y-%m-%d ") + t
            if key in sent:
                continue
            delta = (now - target).total_seconds() / 60.0
            if delta < 0:
                continue                      # 还没到点
            if delta > CATCHUP_MIN:
                # 错过太久（如关机），标记为已跳过，避免补发历史
                sent[key] = "skipped"
                st["sent"] = sent
                _save_state(st)
                log("[定时汇报] 已错过 %s（超出 %d 分钟宽限），跳过" % (key, CATCHUP_MIN))
                continue
            log("[定时汇报] 触发 %s" % key)
            try:
                res = run_once(push=c["push"], now=target)
                self._last_result = res
                sent[key] = "sent" if res.get("ok") else "failed"
            except Exception as e:
                res = {"ok": False, "msg": str(e)}
                self._last_result = res
                sent[key] = "failed"
                log("[定时汇报] 执行失败: %s" % e)
            # 只保留最近 30 条记录
            if len(sent) > 30:
                for k in sorted(sent)[:len(sent) - 30]:
                    sent.pop(k, None)
            st["sent"] = sent
            _save_state(st)


SCHEDULER = Scheduler()
