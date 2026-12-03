# -*- coding: utf-8 -*-
"""火点数据获取：区县边界 WKT 缓存 + 按日期查询导出 XLS + 解析
+ 「到达判新」地图接口（含入库时间 inserttime，实时监测用）
"""
import json
import os
import time
from datetime import datetime

import requests
from shapely.geometry import shape

from appdir import app_dir, load_config
import session
PROJ = app_dir()
CFG = load_config()
STATE_DIR = os.path.join(PROJ, "state")
BASE = CFG["site"]["base"]
ALL_SAT = CFG["query"]["all_satellites"]
ALL_VS = CFG["query"]["all_verify_status"]

# ---------- 到达判新（地图接口）常量 ----------
# 站点导出 xls **没有入库时间列**，只有地图接口返回 JSON 明细（含 inserttime）。
# 实时监测因此改判「数据是否刚到」，而不是「观测时间是否落在窗口内」。
ARRIVAL_URL = BASE + "/firepoint/firePoint/selectAllFirePointByTime.do"
SATELLITE_URL = BASE + "/mobile/selectSatellite.do"
SATELLITE_CACHE = os.path.join(STATE_DIR, "satellite_map.json")
# searchTime: 1=当前时刻 2=1小时内 3=3小时内 4=1天内 5=3天内 6=5天内
# 取 6（5 天内）：覆盖所有可能的入库延迟（30 天样本 max 96.5 分钟），
# 多取不影响判新（判新按 inserttime/窗口，见 monitor._apply_arrivals）。
ARRIVAL_SEARCH_TIME = 6
ARRIVAL_TIMEOUT = 60
# 站点后端无会话粘性：同一 cookie 连打 30 次，只有约 53% 落到持有该会话的节点，
# 单次请求很容易拿回登录页。到达判新多试几次，任一次拿到 JSON 即成功。
ARRIVAL_TRIES = 6

# 核实状态数值 → 中文（与站点筛选按钮一致）
VERIFY_STATUS_CN = {0: "未人工校核", 1: "已人工校核", 2: "疑似火点", 3: "高反射", 4: "热异常"}
# 土地类型：取四个字段中数值最大者（并列取先出现的；全 0 时为「农田」）
LAND_FIELDS = (("farmland", "农田"), ("woodland", "林地"),
               ("grassland", "草地"), ("othertype", "其他"))


def log(*a):
    print(*a, flush=True)


def _is_login_page(resp) -> bool:
    """响应是否为登录页（会话过期时后端 302 到 login.do 并返回 HTML）"""
    ct = resp.headers.get("Content-Type", "")
    if "html" not in ct.lower():
        return False
    body = resp.text[:2000]
    return "login.do" in resp.url or "<html" in body.lower()


def county_wkt(s: requests.Session, county_id: int, cache_name: str) -> str:
    """获取区县边界 WKT（带本地缓存）"""
    cache = os.path.join(STATE_DIR, "wkt_%s.txt" % cache_name)
    if os.path.exists(cache):
        return open(cache, encoding="utf-8").read()
    r = s.post(BASE + "/firepoint/firePoint/selectExtentsByTableNameAndId.do",
               data={"tableName": "xian", "id": county_id}, timeout=30)
    if _is_login_page(r):
        raise session.SessionExpired("区县边界接口返回登录页，会话已过期")
    try:
        geom = json.loads(r.text)
    except ValueError:
        raise RuntimeError("区县边界获取失败(响应异常): %s %r" % (r.status_code, r.text[:80]))
    wkt = shape(geom).wkt
    os.makedirs(STATE_DIR, exist_ok=True)
    open(cache, "w", encoding="utf-8").write(wkt)
    return wkt


def _query_form(wkt: str, start_str: str, end_str: str) -> dict:
    return {
        "area": wkt,
        "isCircle": "0",
        "startTime": start_str,
        "endTime": end_str,
        "landUse": "all",
        "frequency": "1",
        "salliteStr": ALL_SAT,
        "verifystatusStr": ALL_VS,   # 审核筛选全选（未值炼/已值炼/疑似火点/高反射/热异常 = 0~4）
        "type": "1",
    }


def fetch_firepoints(s: requests.Session, region: dict, date_str: str,
                     start_dt=None, end_dt=None) -> list:
    """查询指定区县的火点，返回标准化 dict 列表（按 id 升序）

    start_dt/end_dt 给定时按该时间窗查询（实时监测用，默认「1 小时内」）；
    未给定时按 date_str 当天 00:00:00~23:59:59（日报用）。
    """
    import xlrd
    wkt = county_wkt(s, region["county_id"], region["name"])
    if start_dt is not None and end_dt is not None:
        start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
        win_tag = "_win"
        win_desc = "%s ~ %s" % (start_str[5:16], end_str[5:16])
    else:
        start_str = "%s 00:00:00" % date_str
        end_str = "%s 23:59:59" % date_str
        win_tag = ""
        win_desc = date_str
    form = _query_form(wkt, start_str, end_str)
    # 先查数量
    rc = s.post(BASE + "/firepoint/firePoint/selectAllFirePointCountByCustomOptions.do",
                data=form, timeout=60)
    if _is_login_page(rc):
        raise session.SessionExpired("火点查询接口返回登录页，会话已过期")
    count_txt = rc.text.strip()
    try:
        count = int(count_txt)
    except ValueError:
        raise RuntimeError("火点数量查询异常: %r" % count_txt[:100])
    log("  [火点] %s %s 数量=%d" % (region["name"], win_desc, count))
    if count == 0:
        return []
    # 导出明细
    exp = dict(form)
    exp = {
        "frequency_hidden": form["frequency"],
        "landUse_hidden": form["landUse"],
        "satellite_hidden": form["salliteStr"],
        "startTime_hidden": form["startTime"],
        "endTime_hidden": form["endTime"],
        "searchArea_hidden": form["area"],
        "isCircle_hidden": form["isCircle"],
        "verifystatus_hidden": form["verifystatusStr"],
        "type_hidden": form["type"],
    }
    r = s.post(BASE + "/firepoint/firePoint/exportCustomSearchFirePoint.do", data=exp, timeout=180)
    if _is_login_page(r):
        raise session.SessionExpired("导出接口返回登录页，会话已过期")
    if "excel" not in r.headers.get("Content-Type", ""):
        raise RuntimeError("导出火点失败: HTTP %s %s" % (r.status_code, r.headers.get("Content-Type")))
    tmp = os.path.join(STATE_DIR, "export_%s_%s%s.xls" % (region["name"], date_str, win_tag))
    open(tmp, "wb").write(r.content)
    wb = xlrd.open_workbook(tmp)
    sh = wb.sheet_by_index(0)
    headers = [str(sh.cell_value(0, j)).strip() for j in range(sh.ncols)]
    points = []
    for i in range(1, sh.nrows):
        row = {headers[j]: sh.cell_value(i, j) for j in range(sh.ncols)}
        area = str(row.get("区域", ""))
        parts = [p for p in area.split("_") if p]
        # 安徽省_亳州市_谯城区_沙土镇_田楼
        town = parts[3] if len(parts) > 3 else ""
        city = parts[1] if len(parts) > 1 else "亳州市"
        county = parts[2] if len(parts) > 2 else region["name"]
        village = parts[4] if len(parts) > 4 else ""
        land = {"林地": row.get("林地", 0), "草地": row.get("草地", 0),
                "农田": row.get("农田", 0), "其他": row.get("其他", 0)}
        land_type = max(land, key=land.get)
        obs = str(row.get("观察时间", ""))
        points.append({
            "id": int(row.get("id号", 0)),
            "observetime": obs,
            "time": obs[11:16] if len(obs) >= 16 else obs,
            "lon": round(float(row.get("经度", 0)), 4),
            "lat": round(float(row.get("纬度", 0)), 4),
            "frequency": int(row.get("频次", 1) or 1),
            "town": town,
            "village": village,
            "city": city,
            "county": county,
            "land_type": land_type,
            "satellite": str(row.get("卫星", "")).strip(),
            "verify_status": str(row.get("核实状态", "")).strip(),
            "reliability": row.get("区域可信度", 0),
            "hot_area": row.get("热点面积公顷", 0),
        })
    # 按区县归属过滤（县界边界数据可能存在交叉，剔除邻县火点）
    in_region = [p for p in points if p["county"] == region["name"]]
    dropped = len(points) - len(in_region)
    if dropped:
        log("  [火点] 剔除%d个非本区县火点(县界交叉): %s"
            % (dropped, [p["county"] for p in points if p["county"] != region["name"]]))
    points = in_region
    # 排序规则（据两份参考报告推断）：频次降序 → 观测时间降序 → 火点ID升序
    from datetime import datetime as _dt
    def _ts(p):
        try:
            return _dt.strptime(p["observetime"], "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return 0
    points.sort(key=lambda p: p["id"])
    points.sort(key=lambda p: (-p["frequency"], -_ts(p)))
    return points


# ---------- 到达判新：地图接口（含 inserttime），实时监测用 ----------

def _parse_dt(v):
    """宽松解析站点时间串：'2026-10-27 14:33:36.317268' / ISO / '…14:33' → datetime|None"""
    txt = str(v or "").strip().replace("T", " ")
    if len(txt) < 10:
        return None
    for fmt, cut in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(txt[:cut], fmt)
        except ValueError:
            continue
    return None


def _num(v, default=0.0):
    """宽松转 float：None/空串/非法值都返回默认值（站点偶发字段缺失）"""
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _satellite_map(s=None) -> dict:
    """datasource id → 卫星名（站点 /mobile/selectSatellite.do，缓存 state/satellite_map.json）

    只在 memo（卫星名）为空时才需要；获取失败只用缓存/空表，绝不抛异常。
    """
    try:
        if os.path.exists(SATELLITE_CACHE):
            with open(SATELLITE_CACHE, encoding="utf-8") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached:
                return dict((str(k), str(v)) for k, v in cached.items())
    except (ValueError, OSError):
        pass
    out = {}
    try:
        r = (s or requests.Session()).get(SATELLITE_URL, timeout=30)
        txt = (r.text or "").strip()
        data = json.loads(txt) if txt[:1] in ("[", "{") else None
        if isinstance(data, list):
            for it in data:
                if isinstance(it, dict) and it.get("id") is not None:
                    name = str(it.get("cname") or it.get("ename") or "").strip()
                    if name:
                        out[str(it["id"])] = name
        if out:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(SATELLITE_CACHE, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=1)
            log("  [到达] 已缓存卫星名映射 %d 条 → %s" % (len(out), SATELLITE_CACHE))
    except Exception as e:
        log("  [到达] 卫星名映射获取失败（退回 datasource 原值）: %s" % e)
    return out


def _normalize_arrival(raw, window_start=None, sat_map=None) -> dict:
    """把地图接口的一条 JSON 归一成与 fetch_firepoints 相同的字段（另加 insert_ts 等）

    异常字段一律容错：缺字段 / None / 类型不符都不抛异常。
    """
    district = [x for x in str(raw.get("districtname") or "").split("_") if x]
    obs_raw = str(raw.get("observetime") or raw.get("observetimestr") or "").strip()
    obs_dt = _parse_dt(obs_raw)
    observetime = obs_dt.strftime("%Y-%m-%d %H:%M:%S") if obs_dt else obs_raw
    ins_dt = _parse_dt(raw.get("inserttime"))
    land_key, land_cn = max(LAND_FIELDS, key=lambda kv: _num(raw.get(kv[0])))
    ds = raw.get("datasource")
    satellite = str(raw.get("memo") or "").strip()
    if not satellite:
        satellite = (sat_map or {}).get(str(ds)) or ("" if ds is None else str(ds))
    try:
        vs = int(raw.get("verifystatus"))
        verify = VERIFY_STATUS_CN.get(vs, str(vs))
    except (TypeError, ValueError):
        verify = "" if raw.get("verifystatus") in (None, "") else str(raw.get("verifystatus"))
    try:
        cid = int(raw.get("townid"))
    except (TypeError, ValueError):
        cid = 0
    try:
        ds_id = int(ds) if ds not in (None, "") else 0
    except (TypeError, ValueError):
        ds_id = 0
    return {
        "id": int(_num(raw.get("id"), 0)),
        "observetime": observetime,
        "time": observetime[11:16] if len(observetime) >= 16 else observetime,
        "lon": round(_num(raw.get("longitude")), 4),
        "lat": round(_num(raw.get("latitude")), 4),
        "frequency": int(_num(raw.get("frequency"), 1) or 1),
        "town": district[3] if len(district) > 3 else "",
        "village": district[4] if len(district) > 4 else "",
        "city": district[1] if len(district) > 1 else "",
        "county": district[2] if len(district) > 2 else "",
        "land_type": land_cn,
        "satellite": satellite,
        "verify_status": verify,
        "reliability": _num(raw.get("reliability")),
        "hot_area": _num(raw.get("hotarea")),
        "county_id": cid,          # 站点 townid（实测等于区县 id，仅段数不足时兜底用）
        "datasource": ds_id,
        "inserttime": str(raw.get("inserttime") or ""),
        "insert_ts": ins_dt,
        "in_window": bool(window_start is not None and obs_dt is not None
                          and obs_dt >= window_start),
        "source": "arrival",
    }


def fetch_arrivals(s, region_names, county_ids=None, window_start=None):
    """到达判新：一次请求取回「地图口径」的近期全部火点（含 inserttime）

    与 fetch_firepoints 的区别：
      · 走地图接口 selectAllFirePointByTime.do（一次 GET，返回 JSON 明细，含入库时间）；
        导出 xls 没有 inserttime，所以延迟到达的判新只能走这里。
      · 不按 WKT 查，改按 districtname 第 3 段（区县名）过滤配置内的区县；
        districtname 段数不足时用 townid（实测等于区县 id）兜底，避免静默丢点。
      · 返回 (points, ok)：ok=False 表示接口不可用/响应异常，调用方回退窗口查询。
        **本函数绝不抛异常** —— 实时监测靠它判新，任何异常都不能打断监测循环。
      · 站点后端无会话粘性（同一 cookie 约一半请求落到不持有该会话的节点），
        单次请求很容易拿回登录页，所以这里最多试 ARRIVAL_TRIES 次。
    """
    last_body = ""
    for attempt in range(ARRIVAL_TRIES):
        if attempt:
            time.sleep(0.3)
        try:
            r = s.get(ARRIVAL_URL,
                      params={"searchTime": str(ARRIVAL_SEARCH_TIME), "type": "1"},
                      timeout=ARRIVAL_TIMEOUT)
        except Exception as e:
            log("  [到达] 请求失败: %s" % e)
            continue
        body = str(getattr(r, "text", "") or "").strip()
        url = str(getattr(r, "url", "") or "")
        if "login.do" in url or body[:1] not in ("[", "{"):
            last_body = body
            continue
        try:
            data = json.loads(body)
        except ValueError as e:
            log("  [到达] JSON 解析失败: %s" % e)
            last_body = body
            continue
        return _filter_arrivals(data, region_names, county_ids, window_start, s)
    log("  [到达] 响应非 JSON（会话过期或站点异常，已试 %d 次）: %r"
        % (ARRIVAL_TRIES, last_body[:80]))
    return [], False


def _filter_arrivals(data, region_names, county_ids, window_start, s):
    """把地图接口返回的原始列表过滤成本区县火点；返回 (points, ok)"""
    if isinstance(data, dict):                     # 兼容 {"rows":[…]}/{"data":[…]} 包装
        for key in ("rows", "list", "data", "result"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            log("  [到达] 响应结构异常: %r" % str(data)[:80])
            return [], False
    if not isinstance(data, list):
        log("  [到达] 响应结构异常: %r" % str(data)[:80])
        return [], False

    names = set(str(x) for x in (region_names or []) if x)
    ids = set(int(x) for x in (county_ids or []) if x)
    need_map = any(isinstance(x, dict) and not str(x.get("memo") or "").strip()
                   for x in data)
    sat_map = _satellite_map(s) if need_map else {}

    out, bad, other = [], 0, 0
    seen = set()
    for raw in data:
        if not isinstance(raw, dict):
            bad += 1
            continue
        try:
            p = _normalize_arrival(raw, window_start, sat_map)
        except Exception:
            bad += 1
            continue
        if p["id"] <= 0 or p["id"] in seen:
            bad += 1
            continue
        in_names = bool(p["county"]) and p["county"] in names
        in_ids = (not p["county"]) and p["county_id"] in ids   # 段数不足时按 townid 兜底
        if not (in_names or in_ids):
            other += 1
            continue
        seen.add(p["id"])
        out.append(p)
    log("  [到达] 地图接口 %d 条；配置内区县 %d 条，非本区县 %d 条，异常/重复 %d 条"
        % (len(data), len(out), other, bad))
    return out, True


def group_count(points: list) -> dict:
    """按报告的四类卫星分组计数"""
    groups = {k: 0 for k in CFG["satellite_groups"]}
    for p in points:
        sat = p["satellite"].upper()
        for gname, keys in CFG["satellite_groups"].items():
            if any(sat.startswith(k) for k in keys):
                groups[gname] += 1
                break
    return groups
