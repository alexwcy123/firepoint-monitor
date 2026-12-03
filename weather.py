# -*- coding: utf-8 -*-
"""天气获取：Open-Meteo（免密钥），输出“阴转小雨”式中文描述

性能要点（实测）：
  · 本机 requests/urllib 走系统代理常超时，curl 反而最稳 → curl 优先
  · 结果按“区县+日期”缓存到 state/weather_cache.json，重跑秒回
  · 每次尝试都打日志，避免长时间无输出的“假死”观感
"""
import json
import os
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import date

import requests

from appdir import app_dir, load_config
CFG = load_config()
TZ = CFG["weather"]["timezone"]
CACHE_FILE = os.path.join(app_dir(), "state", "weather_cache.json")

WMO_CN = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾",
    51: "小雨", 53: "小雨", 55: "小雨", 56: "小雨", 57: "小雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪",
    80: "阵雨", 81: "阵雨", 82: "强阵雨",
    85: "阵雪", 86: "阵雪",
    95: "雷阵雨", 96: "雷阵雨", 99: "雷阵雨",
}


def log(*a):
    print(*a, flush=True)


def _mode(codes):
    codes = [c for c in codes if c is not None]
    if not codes:
        return None
    return max(set(codes), key=codes.count)


def _describe(hourly_codes):
    """白天(08-20时)与夜间(20-08时)众数 → X转Y / X"""
    day = _mode(hourly_codes[8:20])
    night = _mode(hourly_codes[20:] + hourly_codes[:8])
    d = WMO_CN.get(day, "多云")
    n = WMO_CN.get(night, "多云")
    if d == n:
        return d
    return "%s转%s" % (d, n)


# ---------- 缓存 ----------

def _load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return {}


def _save_cache(cache: dict):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


# ---------- 取数（多协议兜底，curl 优先） ----------

def _via_curl(url, params, timeout=20):
    qs = urllib.parse.urlencode(params)
    r = subprocess.run(["curl", "-s", "--max-time", str(timeout), url + "?" + qs],
                       capture_output=True, timeout=timeout + 10)
    if r.returncode == 0 and r.stdout:
        return json.loads(r.stdout.decode("utf-8"))
    return None


def _via_requests(url, params, timeout=10):
    r = requests.get(url, params=params, timeout=timeout)
    return r.json()


def _via_urllib(url, params, timeout=12):
    qs = urllib.parse.urlencode(params)
    with urllib.request.urlopen(url + "?" + qs, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch(url, params):
    """按 curl → requests → urllib 顺序尝试，单次失败立即换协议并打日志"""
    tries = [
        ("curl", lambda: _via_curl(url, params)),
        ("requests", lambda: _via_requests(url, params)),
        ("urllib", lambda: _via_urllib(url, params)),
    ]
    for name, fn in tries:
        t0 = time.time()
        try:
            data = fn()
            if data:
                log("    [天气] %s 接口成功 (%.1fs)" % (name, time.time() - t0))
                return data
        except Exception as e:
            log("    [天气] %s 接口失败 (%.1fs): %s" % (name, time.time() - t0, e))
    return None


def get_weather(region: dict, d: date) -> str:
    """获取区县当日天气中文描述（带本地缓存）"""
    ds = d.strftime("%Y-%m-%d")
    key = "%s_%s" % (region["name"], ds)
    cache = _load_cache()
    if key in cache:
        log("  [天气] 使用缓存: %s" % cache[key])
        return cache[key]

    params = {
        "latitude": region["lat"],
        "longitude": region["lon"],
        "start_date": ds,
        "end_date": ds,
        "hourly": "weather_code",
        "timezone": TZ,
    }
    # 优先历史存档 API，其次预报 API（含过去天数）
    for url, extra in [("https://archive-api.open-meteo.com/v1/archive", {}),
                       ("https://api.open-meteo.com/v1/forecast", {"past_days": 7})]:
        data = _fetch(url, dict(params, **extra))
        if data:
            codes = data.get("hourly", {}).get("weather_code") or []
            if codes:
                desc = _describe(codes)
                cache[key] = desc
                _save_cache(cache)
                return desc
    # 降级：天气失败不应导致整份报告丢失，返回默认值并告警
    log("  [天气] 获取失败(%s %s)，已降级为默认天气'多云'，请知悉" % (region["name"], ds))
    return "多云"
