# -*- coding: utf-8 -*-
"""无 GUI 火点监测入口 —— 给 GitHub Actions / Linux VPS 用。

只做「自动登录 → 保活 → 实时检测 → 到达判新 → 推送」这一条链路，刻意不碰以下
只能在 Windows 桌面跑的部分：
    ui.py / tray.py                      -> pywebview + pystray 图形界面
    shots.py / shots_pw.py / edge_cdp.py -> Playwright / Edge CDP 截图
    report.py                            -> python-docx 生成 Word 日报

依赖：requests、numpy、pillow（captcha_ocr 用）、shapely、xlrd。

用法：
    python ci_run.py --dry                          # 单次：登录 → 检测，不推送（默认）
    python ci_run.py --push                         # 单次：检测并推送新增
    python ci_run.py --push --loop --interval 300 --max-minutes 330
                                                    # 常驻：每 5 分钟一轮，保活+检测+推送

密钥优先取环境变量（CI 里必须用这个，别把 token 提交进仓库），缺省回落到 config.json：
    FP_USERNAME  FP_PASSWORD  FP_PUSHPLUS_TOKEN  FP_SERVERCHAN_KEY

已推送的 ID 集合存 state/ci_pushed.json，登录会话存 state/storage_state.json；
CI 里两个文件都用 actions/cache 跨轮次持久化。
"""
import argparse
import json
import os
import random
import sys
import time
import traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import appdir  # noqa: E402

# --- 1) 先把 appdir.load_config 包一层，让环境变量注入对后续所有模块生效 --------
# 其它模块都是 `from appdir import load_config`，必须在它们 import 之前完成替换。
_orig_load_config = appdir.load_config

_ENV_MAP = {
    "FP_PUSHPLUS_TOKEN": ("monitor", "pushplus_token"),
    "FP_SERVERCHAN_KEY": ("monitor", "serverchan_key"),
    "FP_USERNAME": ("account", "username"),
    "FP_PASSWORD": ("account", "password"),
}


def _load_config_with_env():
    cfg = _orig_load_config()
    for env, (sect, key) in _ENV_MAP.items():
        val = os.environ.get(env)
        if val:
            cfg.setdefault(sect, {})[key] = val
    # Linux（GitHub Actions）没有系统 Edge：截图必须用 Playwright 自带 chromium，
    # 不能沿用 Windows 的 channel=msedge，否则启动浏览器直接报错。
    if os.name != "nt":
        q = cfg.setdefault("query", {})
        q["pw_channel"] = ""
        q["shot_backend"] = "playwright"
    return cfg


appdir.load_config = _load_config_with_env

# --- 1b) config.json 必须在 import 其它模块之前就位 ----------------------------
# session.py / firepoints.py 在模块级执行 CFG = load_config()，早于 main()，
# 所以生成骨架文件这一步不能等到后面 ensure_config() 才做，否则 CI 里首轮必炸
# FileNotFoundError: config.json。
def _bootstrap_config():
    path = os.path.join(appdir.app_dir(), "config.json")
    if os.path.exists(path):
        return path
    example = os.path.join(HERE, "config.example.json")
    if not os.path.exists(example):
        raise SystemExit("缺少 config.json 且没有 config.example.json 可用")
    with open(example, "r", encoding="utf-8") as f:
        data = json.load(f)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("已由 config.example.json 生成 config.json（密钥由环境变量提供）", flush=True)
    return path


_bootstrap_config()

import firepoints            # noqa: E402
import push_notify           # noqa: E402
import session as sess_mod   # noqa: E402
from appdir import app_dir, load_config  # noqa: E402

STATE_REL = os.path.join("state", "ci_pushed.json")
EXAMPLE = os.path.join(HERE, "config.example.json")


def log(*a):
    print(*a, flush=True)


def ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_config():
    """CI 里 config.json 不入库；缺失时用 config.example.json 生成骨架。"""
    path = os.path.join(app_dir(), "config.json")
    if os.path.exists(path):
        return path
    if not os.path.exists(EXAMPLE):
        raise SystemExit("缺少 config.json 且没有 config.example.json 可用")
    with open(EXAMPLE, "r", encoding="utf-8") as f:
        data = json.load(f)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log("已由 config.example.json 生成 config.json（密钥需由环境变量提供）")
    return path


# ---------------- 已推送状态（跨轮次/跨运行去重） ----------------
def pushed_path():
    return os.path.join(app_dir(), STATE_REL)


def load_pushed():
    try:
        with open(pushed_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(int(x) for x in data.get("ids") or [])
    except Exception:
        return set()


def save_pushed(ids):
    path = pushed_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "ids": sorted(ids)[-3000:],
                "updated": ts(),
            },
            f,
            ensure_ascii=False,
            indent=1,
        )


# ---------------- 会话：保活 / 自动登录 ----------------
def keepalive(s=None):
    """用受保护端点探测会话，失效则自动重登。返回 (session, ok)

    ok: True=会话有效 / False=已失效且重登失败 / None=网络异常（不判会话）
    探针必须用 /general/index.do：selectExtentsByTableNameAndId.do 之类是公开接口，
    不带 cookie 也返回 200，会把「已过期」误判成「有效」。
    """
    if s is None:
        s = sess_mod.load_session()          # 已保存的 storage_state（CI 里通常为空）
    st = sess_mod.probe(s)
    if st is True:
        return s, True
    if st is None:
        log("[保活] 网络异常，无法判断会话（本轮不重登）")
        return s, None

    log("[保活] 会话缺失或已失效，开始自动登录 ...")
    try:
        sess_mod.relogin()
    except Exception as e:
        log("[保活] 自动登录失败：%s" % e)
        return s, False
    s = sess_mod.load_session()
    if not sess_mod.session_valid(s):
        log("[保活] 重登后会话仍无效（站点或账号异常）")
        return s, False
    log("[保活] 自动登录成功，会话已恢复")
    return s, True


# ---------------- 推送 ----------------
def fire_text(pt, region):
    loc = "%s%s" % (pt.get("town") or "", pt.get("village") or "")
    return "\n".join(
        [
            "区县：%s" % region,
            "位置：%s" % (loc or "（无乡镇信息）"),
            "时间：%s" % (pt.get("observetime") or ""),
            "经纬度：%s, %s" % (pt.get("lon"), pt.get("lat")),
            "卫星：%s" % (pt.get("satellite") or "-"),
            "核实状态：%s" % (pt.get("verify_status") or "-"),
            "下垫面：%s" % (pt.get("land_type") or "-"),
            "频次：%s" % pt.get("frequency"),
            "火点ID：%s" % pt.get("id"),
        ]
    )


def push_new(new, cfg, limit, regions=None):
    """按区县分组推送（带截图外链）；返回成功推送的 id 列表。

    CI 里截图走 Playwright 自带 chromium（见 _load_config_with_env 的 Linux 分支），
    截不到就退化为纯文字推送——绝不因为截图失败而漏掉火点告警。
    """
    if not new:
        return []
    by_region = {}
    for p in new[:limit]:
        by_region.setdefault(p.get("county") or "未知", []).append(p)
    mon = cfg.get("monitor") or {}
    region_by_name = {r.get("name"): r for r in (regions or []) if r.get("name")}
    shot_dir = os.path.join(app_dir(), "state", "shots_ci")
    ok_ids = []
    for region, pts in by_region.items():
        title = "【火点监测】%s 新增 %d 个火点" % (region, len(pts))
        text = "\n\n".join(fire_text(p, region) for p in pts)
        shot = None
        reg = region_by_name.get(region)
        if reg:
            try:
                import shots as shots_mod
                os.makedirs(shot_dir, exist_ok=True)
                today = (pts[0].get("observetime") or ts())[:10]
                shots = shots_mod.take_shots(reg, today, pts, shot_dir)
                shot = next((x for x in (shots or []) if x), None)
                log("  截图[%s] -> %s" % (region, shot or "无"))
            except Exception as e:
                log("  截图[%s] 失败，本条改发纯文字: %s" % (region, e))
        good, msg, ch = push_notify.push(title, text, shot, mon)
        log("  推送[%s %d条 图=%s] -> %s %s %s"
            % (region, len(pts), bool(shot), good, msg, ch))
        if good:
            ok_ids.extend(p["id"] for p in pts)
    return ok_ids


# ---------------- 单轮检测 ----------------
def one_cycle(s, cfg, names, ids, do_push, pushed, limit, regions=None, force=False):
    """执行一轮：保活 → 拉取 → 判新 → 推送。返回 (session, 新增数, 本轮状态)"""
    s, ka = keepalive(s)
    if ka is False:
        return s, 0, "login_fail"
    if ka is None:
        return s, 0, "net"

    points, ok = firepoints.fetch_arrivals(s, names, ids)
    if not ok:
        log("到达接口不可用，本轮不判新（不改状态）")
        return s, 0, "api_down"

    new = [p for p in points if p["id"] not in pushed]
    new.sort(key=lambda p: p.get("observetime") or "")
    log("接口返回 %d 条，已推送 %d 条，新增 %d 条" % (len(points), len(pushed), len(new)))
    for p in new[:limit]:
        log("  新增 %s %s %s %s" % (p["id"], p.get("county"), p.get("town"), p.get("observetime")))

    if force:
        # 验证用：不看判新状态，直接拿最新一条真实火点走完整「截图 + 推送」链路
        if not points:
            log("接口无火点，无法做推送验证")
            return s, 0, "ok"
        sample = sorted(points, key=lambda p: p.get("observetime") or "")[-1:]
        log("强制推送验证：取最新火点 %s %s %s"
            % (sample[0]["id"], sample[0].get("county"), sample[0].get("observetime")))
        ok_ids = push_new(sample, cfg, limit, regions)
        log("验证推送结果：%s" % ("成功" if ok_ids else "失败"))
        return s, len(new), "ok"

    if not (do_push and new):
        if not new:
            log("无新增，不推送")
        return s, len(new), "ok"

    ok_ids = push_new(new, cfg, limit, regions)
    if ok_ids:
        pushed |= set(ok_ids)
        save_pushed(pushed)
        log("已推送 %d 条，累计记录 %d 条" % (len(ok_ids), len(pushed)))
    else:
        log("推送未成功，本轮不计入已推送（下轮重试）")
    return s, len(new), "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="推送新增火点")
    ap.add_argument("--dry", action="store_true", help="只检测不推送（默认）")
    ap.add_argument("--limit", type=int, default=20, help="单轮最多推送几条")
    ap.add_argument("--loop", action="store_true", help="常驻循环（保活+实时监测）")
    ap.add_argument("--interval", type=int, default=300, help="循环间隔秒数，默认 300")
    ap.add_argument("--max-minutes", type=int, default=330,
                    help="本进程最长运行分钟数，默认 330（GitHub 单 job 上限 6 小时）")
    ap.add_argument("--force-push", action="store_true",
                    help="验证用：无视判新，取最新一条真实火点跑一次「截图+推送」")
    args = ap.parse_args()
    do_push = args.push and not args.dry

    ensure_config()
    cfg = load_config()
    regions = [r for r in cfg.get("regions") or [] if r.get("name")]
    names = [r["name"] for r in regions]
    ids = [r.get("county_id") for r in regions if r.get("county_id")]

    pushed = load_pushed()
    log("启动：区县=%s 推送=%s 模式=%s"
        % (",".join(names), do_push, "常驻" if args.loop else "单次"))

    if args.force_push:
        s = None
        s, n_new, st = one_cycle(s, cfg, names, ids, do_push, pushed,
                                 args.limit, regions, force=True)
        log("完成（验证模式）：状态=%s 新增=%d" % (st, n_new))
        return 0 if st == "ok" else 2

    if not args.loop:
        s = None
        s, n_new, st = one_cycle(s, cfg, names, ids, do_push, pushed, args.limit, regions)
        log("完成：状态=%s 新增=%d 累计记录=%d" % (st, n_new, len(pushed)))
        return 0 if st == "ok" else 2

    # ---------------- 常驻模式 ----------------
    interval = max(60, args.interval)
    deadline = time.time() + max(1, args.max_minutes) * 60
    s = None
    cycle = 0
    fails = 0
    stat = {"ok": 0, "net": 0, "api_down": 0, "login_fail": 0, "exception": 0, "new": 0}

    while True:
        cycle += 1
        log("===== 第 %d 轮 %s =====" % (cycle, ts()))
        try:
            s, n_new, st = one_cycle(s, cfg, names, ids, do_push, pushed,
                                     args.limit, regions)
            stat[st] = stat.get(st, 0) + 1
            stat["new"] += n_new
            fails = 0 if st == "ok" else fails + 1
        except sess_mod.SessionExpired as e:
            log("[会话] %s" % e)
            stat["login_fail"] += 1
            fails += 1
            s = None
        except Exception as e:
            log("[异常] %s: %s" % (type(e).__name__, e))
            traceback.print_exc()
            stat["exception"] += 1
            fails += 1
            s = None

        # 失败时退避（指数，最多 8 倍），成功按 interval
        wait = interval * (2 ** min(fails, 3)) if fails else interval
        wait = min(wait, 1800)
        wait += random.uniform(0, min(30, wait * 0.1))
        remain = deadline - time.time()
        if remain <= wait:
            log("时间预算用尽（已跑 %d 轮），结束本进程；下一次定时任务会接上" % cycle)
            break
        log("等待 %d 秒后进入下一轮" % int(wait))
        time.sleep(wait)

    save_pushed(pushed)
    log("会话汇总：%s 累计记录 %d 条" % (stat, len(pushed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
