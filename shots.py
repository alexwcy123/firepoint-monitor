# -*- coding: utf-8 -*-
"""火点截图：驱动“智慧天眼”地图页面渲染火点并截取属性弹窗"""
import json
import math
import os
import time

from PIL import Image

import edge_cdp

from appdir import app_dir, load_config
PROJ = app_dir()
CFG = load_config()
STATE_DIR = os.path.join(PROJ, "state")
STATE_FILE = os.path.join(STATE_DIR, "storage_state.json")
BASE = CFG["site"]["base"]
CHILD = BASE + CFG["site"]["firepoint_page"]
ZOOM = CFG["query"]["shot_zoom"]
WAIT_MS = CFG["query"]["shot_wait_ms"]

# 截图裁剪参数（围绕弹窗，竖版构图，对标参考报告）
CROP_W, CROP_H = 330, 565
CROP_DX, CROP_DY = -53, 0  # 相对弹窗左上角（无圆形信息时的回退基准）
VIEW_W, VIEW_H = 1600, 900  # 视口尺寸（与 new_context 一致）
DY_PX = 150                # 视野中心相对火点的上偏像素（把火点压到画面下方，给弹窗留位）
TARGET_CIRCLE_PX = 160     # 圆形边界在截图中的目标像素半径（尽量放大地图）
MAX_CIRCLE_PX = 165        # 超过该半径则缩小视野（保证 2R <= 裁剪宽 330）
MIN_CIRCLE_PX = 55         # 圆的最小像素半径（再小就看不清了）


def _crop_window(popover_box: dict, circle: dict):
    """计算裁剪窗口左上角：同时容纳弹窗与火点圆形边界，并夹在视口内。

    弹窗位于火点正上方或正下方（约 350px 高），圆形边界以火点为圆心、
    半径 R 像素；取两者的并集作为必须完整入镜的区域。
    空间不足时优先保证"圆形边界 + 火点"完整（弹窗允许被裁掉一部分）。
    """
    if not popover_box:
        return (VIEW_W - CROP_W) / 2.0, (VIEW_H - CROP_H) / 2.0
    bx = float(popover_box.get("x", 0))
    by = float(popover_box.get("y", 0))
    bw = float(popover_box.get("w", popover_box.get("width", 0)))
    bh = float(popover_box.get("h", popover_box.get("height", 0)))
    r = float((circle or {}).get("r") or 0)
    cx = float((circle or {}).get("cx") or (bx + bw / 2.0))
    cy = float((circle or {}).get("cy") or (by + bh))
    left = min(bx, cx - r)
    right = max(bx + bw, cx + r)
    top = min(by, cy - r)
    bottom = max(by + bh, cy + r)
    if (right - left) <= CROP_W and (bottom - top) <= CROP_H:
        # 水平居中，垂直顶对齐（弹窗贴近画面顶部，与参考报告版式一致）
        win_left = left - (CROP_W - (right - left)) / 2.0
        win_top = top - 6
    else:
        # 空间不足：以圆形边界为准居中，保证火点与圆完整入镜
        win_left = cx - CROP_W / 2.0
        win_top = cy - CROP_H / 2.0
    # 夹到视口范围内
    win_left = max(0.0, min(win_left, VIEW_W - CROP_W))
    win_top = max(0.0, min(win_top, VIEW_H - CROP_H))
    return win_left, win_top


def _save_fixed_crop(im, win_left, win_top, out_path):
    """从 im 中裁出 win_left/win_top 起的固定 CROP_W×CROP_H 窗口，越界处白底补齐，
    保证任何情况下输出图片尺寸/比例完全一致"""
    canvas = Image.new("RGB", (CROP_W, CROP_H), (255, 255, 255))
    src_left = max(0, int(win_left))
    src_top = max(0, int(win_top))
    src_right = min(im.size[0], int(win_left) + CROP_W)
    src_bottom = min(im.size[1], int(win_top) + CROP_H)
    if src_right > src_left and src_bottom > src_top:
        region_img = im.crop((src_left, src_top, src_right, src_bottom))
        dst_left = int(src_left - win_left) if win_left < 0 else 0
        dst_top = int(src_top - win_top) if win_top < 0 else 0
        canvas.paste(region_img, (dst_left, dst_top))
    canvas.save(out_path)


def log(*a):
    print(*a, flush=True)


def _fill_and_search_js(wkt, start, end):
    return """([wkt, start, end]) => {
        try { mapObj.firePointLayer.getSource().clear(); mapObj.circleLayer.getSource().clear(); } catch(e) {}
        $("#startTime").val(start);
        $("#endTime").val(end);
        $("#searchArea").val(JSON.stringify({isCircle: false, geomStr: wkt}));
        $("input[name=satellite]").prop("checked", true);
        $("input[name=verifyStatus-custom]").prop("checked", true);
        $("#frequency").val(1);
        $("#landUse").val("all");
        // 站点「高级查询」提交前会校验区域名/时间等必填项（validateareaName 等），
        // 直接点 #searchSubmit 会被拦下、地图上不出火点；这里直接调用页面内部查询函数绕过校验。
        try {
            if (mapObj.customSearch && mapObj.customSearch.searchFirePointsCount) {
                mapObj.customSearch.searchFirePointsCount(function () {
                    mapObj.customSearch.searchFirePoints();
                });
                return true;
            }
        } catch (e) {}
        $("#searchSubmit").click();
        return false;
    }"""


# 移动视野并等待底图瓦片全部渲染完成（OpenLayers rendercomplete 事件），
# 先注册监听再改视野，避免错过事件导致截到半加载的模糊瓦片
_WAIT_TILES_JS = """([pos, zoom, dyPx]) => new Promise((resolve) => {
    let done = false;
    const finish = () => { if (!done) { done = true; resolve(true); } };
    try {
        mapObj.map.once('rendercomplete', finish);
    } catch (e) {}
    const res = mapObj.view.getResolution();
    mapObj.view.setCenter([pos[0], pos[1] + dyPx * res]);
    mapObj.view.setZoom(zoom);
    setTimeout(finish, 15000);
})"""

# 弹窗信息渲染完成（含该火点的观察时间）
_WAIT_POPOVER_JS = """(t) => {
    const els = document.querySelectorAll('.popover');
    for (const el of els) {
        if (el.offsetParent !== null && el.innerText && el.innerText.indexOf(t) >= 0) return true;
    }
    return false;
}"""

# 隐藏地图页顶部的蓝色日期/时间控件、图层切换、右侧面板等浮层，
# 避免它们出现在截图里（截图区域是地图中央，这些浮层属于界面元素）
_HIDE_OVERLAYS_JS = """() => {
    const pop = document.querySelector('.popover');
    const related = (el) => {
        if (!pop) return false;
        return el === pop || pop.contains(el) || el.contains(pop);
    };
    const sels = ['#toptext', '#layerSwtitch', '#waitDiv', '.main_right2', '.main_right',
                  '.map_tab', '.ol-zoom', '.ol-zoom-wrap', '.ol-rotate-reset'];
    sels.forEach(s => {
        document.querySelectorAll(s).forEach(el => {
            if (related(el)) return;
            el.style.display = 'none';
        });
    });
    // 只隐藏明确列出的界面浮层（不能泛化隐藏，否则会连地图容器一起隐藏掉）
}"""

# 取出该火点的实际像素位置与所属圆形边界的像素半径
# 说明：圆的像素半径 r = 2000m / resolution，zoom 越大 r 越大（与直觉相反）
# 按地图坐标精确匹配圆心（容差 5 米），避免误取邻近火点的圈
_CIRCLE_JS = """(fid) => {
    const res = mapObj.view.getResolution();
    const f = mapObj.firePointLayer.getSource().getFeatures()
        .find(x => x.get('id') === fid);
    if (!f) return null;
    const pos = f.get('position');
    const fp = mapObj.map.getPixelFromCoordinate(pos);
    let exact = null, nearest = null;
    const scan = (src) => {
        try {
            src.getFeatures().forEach(feat => {
                const g = feat.getGeometry && feat.getGeometry();
                if (!g || !g.getRadius || !g.getCenter) return;
                const c = g.getCenter();
                const dMap = Math.sqrt(Math.pow(c[0] - pos[0], 2) + Math.pow(c[1] - pos[1], 2));
                const pc = mapObj.map.getPixelFromCoordinate(c);
                const item = {dMap: dMap, cx: pc[0], cy: pc[1], r: g.getRadius() / res};
                if (dMap < 5) exact = item;                       // 圆心与该火点重合
                if (!nearest || dMap < nearest.dMap) nearest = item;
            });
        } catch (e) {}
    };
    try { if (mapObj.circleSource) scan(mapObj.circleSource); } catch (e) {}
    try {
        mapObj.map.getLayers().getArray().forEach(l => {
            try { if (l.getSource()) scan(l.getSource()); } catch (e) {}
        });
    } catch (e) {}
    const hit = exact || nearest;
    return {cx: hit ? hit.cx : fp[0], cy: hit ? hit.cy : fp[1],
            r: hit ? hit.r : 0, fx: fp[0], fy: fp[1],
            exact: !!exact, zoom: mapObj.view.getZoom()};
}"""

# 取可见弹窗的矩形（按文字匹配，避免取到残留的旧弹窗）
_POPOVER_BOX_JS = """(t) => {
    const els = document.querySelectorAll('.popover');
    for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10) continue;
        if (el.offsetParent === null) continue;
        const txt = el.innerText || '';
        if (t && txt.indexOf(t) < 0) continue;
        return {x: r.x, y: r.y, w: r.width, h: r.height, text: txt.slice(0, 40)};
    }
    return null;
}"""


def _shot_backend() -> str:
    """截图后端：auto（默认，Playwright 优先/失败回退）| playwright | edge"""
    q = CFG.get("query") or {}
    b = str(q.get("shot_backend") or "auto").strip().lower()
    return b if b in ("auto", "playwright", "edge") else "auto"


def _launch_browser(cookies):
    """启动截图浏览器。

    优先 Playwright（管道驱动，规避某些 Edge 版本「页面会话无响应」的问题）；
    不可用时回退 edge_cdp 驱动系统 Edge（旧行为，保证不会因为新后端缺依赖而整段失败）。
    """
    backend = _shot_backend()
    if backend in ("auto", "playwright"):
        try:
            import shots_pw
            return shots_pw.launch(
                viewport=(VIEW_W, VIEW_H), cookies=cookies,
                channel=(CFG.get("query") or {}).get("pw_channel", "msedge"))
        except Exception as e:
            if backend == "playwright":
                raise
            log("  [截图] Playwright 不可用（%s），回退 Edge CDP" % e)
    return edge_cdp.Browser.launch(headless=True, viewport=(VIEW_W, VIEW_H), cookies=cookies)


def take_shots(region: dict, date_str: str, points: list, out_dir: str) -> list:
    """对每个火点截图，返回与 points 顺序一致的图片路径列表"""
    if not points:
        return []
    os.makedirs(out_dir, exist_ok=True)
    from firepoints import county_wkt  # 延迟导入避免环
    import session as _s
    s = _s.load_session()
    wkt = county_wkt(s, region["county_id"], region["name"])

    shot_paths = []
    browser = None
    try:
        log("  [截图] 正在启动浏览器（后端=%s）..." % _shot_backend())
        browser = _launch_browser(edge_cdp.cookies_from_state(STATE_FILE))
        page = browser.new_page()
        log("  [截图] 正在加载火点地图页面 ...")
        page.goto(CHILD, timeout=60000)
        page.wait_for_timeout(8000)
        if page.evaluate("typeof mapObj === 'undefined'"):
            raise _s.SessionExpired("地图页面加载失败（会话已过期，请重新登录）")
        page.evaluate(_fill_and_search_js(wkt, "%s 00:00:00" % date_str, "%s 23:59:59" % date_str),
                      [wkt, "%s 00:00:00" % date_str, "%s 23:59:59" % date_str])
        # 等待数据到达
        log("  [截图] 正在等待地图加载火点 ...")
        for _ in range(60):
            time.sleep(1)
            n = page.evaluate("(mapObj.firePointObj && mapObj.firePointObj.all ? mapObj.firePointObj.all.length : 0)")
            if n:
                break
        # 显示全部核实状态
        page.evaluate("""() => {
            mapObj.fireFilterParam.verifyStatus = ["0","1","2","3","4"];
            mapObj.renderFirePointByFilterParams();
        }""")
        time.sleep(2)
        feats = page.evaluate("""() => mapObj.firePointLayer.getSource().getFeatures().map(f => ({
            id: f.get('id'), position: f.get('position')
        }))""")
        log("  [截图] 地图渲染火点数: %d" % len(feats))
        feat_by_id = {f["id"]: f for f in feats}
        missing = [p["id"] for p in points if p["id"] not in feat_by_id]
        if missing:
            log("  [截图] 警告: %d 个火点未在地图上渲染: %s" % (len(missing), missing))

        for idx, pt in enumerate(points):
            f = feat_by_id.get(pt["id"])
            if f is None:
                shot_paths.append(None)
                continue
            pos = f["position"]
            zoom = ZOOM
            dy_px = 0.0          # 火点相对视口中心的期望偏移
            bb = None
            circle = None
            # 定位循环：实测火点像素 → 若被站点视野顶开或圆过大则修正后重来
            for attempt in range(4):
                page.evaluate(_WAIT_TILES_JS, [pos, zoom, dy_px])
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                time.sleep(0.6)
                page.evaluate("""(fid) => {
                    $("#waitDiv").hide();  // 隐藏查询加载遮罩
                    const f = mapObj.firePointLayer.getSource().getFeatures()
                        .find(x => x.get('id') === fid);
                    if (f) mapObj.showFirePointInfo(f);
                }""", pt["id"])
                try:
                    page.wait_for_function(_WAIT_POPOVER_JS,
                                           pt.get("observetime", "")[:16] or pt.get("time", ""),
                                           timeout=10)
                except Exception:
                    pass
                time.sleep(0.4)
                bb = page.evaluate(_POPOVER_BOX_JS,
                                   pt.get("observetime", "")[:16] or pt.get("time", ""))
                if not bb:
                    try:
                        bx = page.bounding_box(".popover")
                        bb = {"x": bx["x"], "y": bx["y"], "w": bx["width"], "h": bx["height"]} if bx else None
                    except Exception:
                        bb = None
                circle = page.evaluate(_CIRCLE_JS, pt["id"]) or {}
                fy = circle.get("fy")
                r_px = float(circle.get("r") or 0)
                if fy is None:
                    break
                off = fy - VIEW_H / 2.0
                if r_px > MAX_CIRCLE_PX and attempt < 3:
                    # 圆太大 → 缩小视野（zoom 每 +1 半径减半）
                    zoom = zoom - math.log2(r_px / TARGET_CIRCLE_PX)
                    log("  [截图] 火点%d 圆形边界半径 %.0fpx 过大，缩放级别调整为 %.2f"
                        % (pt["id"], r_px, zoom))
                    continue
                if abs(off) > 10 and attempt < 3:
                    # 视野被站点顶开 → 用实测偏移反向修正
                    dy_px = VIEW_H / 2.0 - fy
                    log("  [截图] 火点%d 偏离画面中心 %.0fpx，重新定位 (dy=%.0f)"
                        % (pt["id"], off, dy_px))
                    continue
                # 弹窗 + 圆的并集放不进裁剪窗口 → 缩小视野让圆变小，保证两者都完整
                if bb and r_px > MIN_CIRCLE_PX and attempt < 3:
                    gap = float(circle.get("cy") or fy) - float(bb.get("y"))
                    need_r = CROP_H - gap
                    if need_r < r_px:
                        zoom = zoom - math.log2(r_px / max(MIN_CIRCLE_PX, need_r * 0.95))
                        log("  [截图] 火点%d 弹窗与圆放不下，缩小缩放级别到 %.2f"
                            % (pt["id"], zoom))
                        continue
                break
            raw = os.path.join(out_dir, "raw_%s_%d.png" % (region["name"], idx))
            # 隐藏顶部日期控件等界面浮层，避免被截进图片
            page.evaluate(_HIDE_OVERLAYS_JS)
            time.sleep(0.4)
            page.screenshot(path=raw)
            im = Image.open(raw).convert("RGB")
            if not bb:
                # 弹窗未出现：回退为视口中心固定裁剪（保持尺寸/比例一致）
                log("  [截图] 火点%d 弹窗未出现，使用视口中心裁剪" % pt["id"])
                cropped = os.path.join(out_dir, "shot_%s_%d.png" % (region["name"], idx))
                _save_fixed_crop(im, (VIEW_W - CROP_W) / 2.0, (VIEW_H - CROP_H) / 2.0, cropped)
                os.remove(raw)
                shot_paths.append(cropped)
                continue
            # 裁剪窗口：同时包含弹窗与火点的完整圆形边界
            win_left, win_top = _crop_window(bb, circle)
            cropped = os.path.join(out_dir, "shot_%s_%d.png" % (region["name"], idx))
            _save_fixed_crop(im, win_left, win_top, cropped)
            os.remove(raw)
            shot_paths.append(cropped)
            log("  [截图] 火点%d -> %s" % (pt["id"], cropped))
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
    return shot_paths
