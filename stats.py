# -*- coding: utf-8 -*-
"""火点统计：按日期 × 区县 交叉统计指定时间段内的火点情况

设计要点：
  · 每个区县只查**一次**（用时间段查询），拿回全部火点后按观测时间在本地分日，
    避免逐天发请求（30 天 × 3 区县 = 3 次请求，而不是 90 次）
  · 结果为 {dates:[...], regions:[...], cells:{date:{region:count}}, row_totals, col_totals, total}
  · 统计跑在后台线程，界面轮询进度，不阻塞
"""
import threading
import time
from datetime import date, datetime, timedelta

from appdir import load_config
import session

# 注：firepoints 会带起 shapely/numpy（约 100ms），改为在 collect() 里延迟导入，
# 避免拖慢程序启动

# 单次统计最多允许的跨度（天），防止误选一年导致查很久
MAX_DAYS = 92


def log(*a):
    print(*a, flush=True)


def _date_range(start_str, end_str):
    try:
        d0 = datetime.strptime(start_str, "%Y-%m-%d").date()
        d1 = datetime.strptime(end_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    if d1 < d0:
        d0, d1 = d1, d0
    days = (d1 - d0).days + 1
    if days > MAX_DAYS:
        raise ValueError("统计跨度最多 %d 天（当前 %d 天）" % (MAX_DAYS, days))
    out = []
    d = d0
    while d <= d1:
        out.append(d)
        d += timedelta(days=1)
    return out


def collect(start_str, end_str, region_names=None, progress=None):
    """统计时间段内各区县逐日火点数

    progress: 回调 (done, total, message) 供界面显示进度
    返回 dict（见模块说明）
    """
    import firepoints          # 延迟导入：shapely/numpy 只在真正统计时才需要
    days = _date_range(start_str, end_str)
    cfg = load_config()
    all_regions = cfg["regions"]
    if region_names:
        sel = [r for r in all_regions if r["name"] in region_names]
        if not sel:
            raise ValueError("未匹配任何区县: %s" % region_names)
    else:
        sel = all_regions

    date_keys = [d.strftime("%Y-%m-%d") for d in days]
    cells = {dk: {r["name"]: 0 for r in sel} for dk in date_keys}

    s = session.ensure_session()
    start_dt = datetime.combine(days[0], datetime.min.time())
    end_dt = datetime.combine(days[-1], datetime.max.time())

    total = len(sel)
    for i, region in enumerate(sel, 1):
        if progress:
            progress(i - 1, total, "正在查询 %s ..." % region["name"])
        try:
            pts = firepoints.fetch_firepoints(
                s, region, days[0].strftime("%Y-%m-%d"),
                start_dt=start_dt, end_dt=end_dt)
        except Exception as e:
            log("[统计] %s 查询失败: %s" % (region["name"], e))
            pts = []
        for p in pts:
            obs = str(p.get("observetime") or "")
            dk = obs[:10]
            if dk in cells:
                cells[dk][region["name"]] += 1
        if progress:
            progress(i, total, "%s 完成：%d 个火点" % (region["name"], len(pts)))

    row_totals = {dk: sum(cells[dk].values()) for dk in date_keys}
    col_totals = {r["name"]: sum(cells[dk][r["name"]] for dk in date_keys) for r in sel}
    return {
        "start": date_keys[0], "end": date_keys[-1],
        "days": len(date_keys),
        "dates": date_keys,
        "regions": [r["name"] for r in sel],
        "cells": cells,
        "row_totals": row_totals,
        "col_totals": col_totals,
        "total": sum(row_totals.values()),
    }


class StatsRunner(object):
    """统计任务（单例）：后台跑，界面轮询状态"""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = None
        self._state = {"running": False, "done": 0, "total": 0,
                       "message": "", "result": None, "error": None,
                       "started_at": None, "finished_at": None}

    def status(self):
        with self._lock:
            return dict(self._state)

    def running(self):
        with self._lock:
            return bool(self._state["running"])

    def start(self, start_str, end_str, region_names=None):
        with self._lock:
            if self._state["running"]:
                return False
            self._state.update({"running": True, "done": 0, "total": 0,
                                "message": "准备中 ...", "result": None,
                                "error": None,
                                "started_at": datetime.now().strftime("%H:%M:%S"),
                                "finished_at": None})
        t = threading.Thread(target=self._run, args=(start_str, end_str, region_names),
                             name="stats-runner", daemon=True)
        self._thread = t
        t.start()
        return True

    def _progress(self, done, total, msg):
        with self._lock:
            self._state.update({"done": done, "total": total, "message": msg})

    def _run(self, start_str, end_str, region_names):
        try:
            res = collect(start_str, end_str, region_names, progress=self._progress)
            with self._lock:
                self._state.update({"result": res, "message": "统计完成",
                                    "finished_at": datetime.now().strftime("%H:%M:%S")})
            log("[统计] 完成：%s ~ %s 共 %d 个火点"
                % (res["start"], res["end"], res["total"]))
        except Exception as e:
            with self._lock:
                self._state.update({"error": str(e), "message": "统计失败",
                                    "finished_at": datetime.now().strftime("%H:%M:%S")})
            log("[统计] 失败: %s" % e)
        finally:
            with self._lock:
                self._state["running"] = False


STATS = StatsRunner()
