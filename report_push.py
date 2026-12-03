# -*- coding: utf-8 -*-
"""推送日报：把所选日期/区县的日报 docx 上传到 filebin.net，再把下载链接推到微信

流程（界面「推送日报」按钮 / 命令行都能调）：
  1. 在输出目录里找对应的 {区县}_{MMDD}_第N期_WCY.docx；
  2. 缺的区县先自动生成（调用 main.run_report，含地图截图）；
  3. 全部上传到 filebin.net（6 天有效，一个 bin 放多份）；
  4. 通过 push_notify 推送「区县清单 + 打包 zip 链接 + 单份链接」到微信。

失败不影响主流程：生成失败的区县跳过；上传失败退回「只推文字清单」。
"""
import glob
import os
import re

import push_notify
from appdir import app_dir, load_config

CFG = load_config()


def log(*a):
    print(*a, flush=True)


def resolve_out_dir(output_dir=None):
    """与 report.generate 一致的输出目录解析（相对路径→程序目录；盘符不存在→程序目录\\报告输出）"""
    out_dir = output_dir or CFG.get("output_dir") or ""
    proj = app_dir()
    if not os.path.isabs(out_dir):
        out_dir = os.path.join(proj, out_dir)
    else:
        drive = os.path.splitdrive(out_dir)[0]
        if drive and not os.path.isdir(drive + "\\"):
            out_dir = os.path.join(proj, "报告输出")
    return out_dir


def _pat(region_name, date_str):
    mmdd = date_str[5:7] + date_str[8:10]
    return "%s_%s_第*期_WCY.docx" % (region_name, mmdd)


def find_reports(date_str, regions, out_dir=None):
    """在输出目录里找已生成的报告，返回 {区县: 路径}（同一期号取最新）"""
    d = resolve_out_dir(out_dir)
    found = {}
    for name in regions:
        hits = glob.glob(os.path.join(d, _pat(name, date_str)))
        if hits:
            found[name] = max(hits, key=os.path.getmtime)
    return found


def _issue_of(path):
    m = re.search(r"_第(\d+)期_", os.path.basename(path))
    return int(m.group(1)) if m else None


def ensure_reports(date_str, regions, out_dir=None):
    """补齐缺失的报告（只生成缺的区县），返回 ({区县: 路径}, 生成失败的区县列表)"""
    have = find_reports(date_str, regions, out_dir)
    missing = [r for r in regions if r not in have]
    failed = []
    if missing:
        log("[推送日报] 这些区县还没有当天报告，先生成：%s" % "、".join(missing))
        try:
            import main
            res = main.run_report(date_str, missing, out_dir, no_shots=False)
            got = set(x[0] for x in res if x)
            failed = [r for r in missing if r not in got]
        except Exception as e:
            log("[推送日报] 生成失败：%s" % e)
            failed = list(missing)
        have = find_reports(date_str, regions, out_dir)
    return have, failed


CN2ASCII = {
    "谯城区": "qiaocheng", "利辛县": "lixin", "蒙城县": "mengcheng",
    "涡阳县": "woyang",
}


def ascii_name(region_name, path):
    """给中文报告取一个可读的 ASCII 名：qiaocheng_1027_30qi.docx"""
    base = os.path.basename(path)
    stem, ext = os.path.splitext(base)
    tag = CN2ASCII.get(region_name) or "".join(
        ch for ch in region_name if ch.isascii() and ch.isalnum()) or "report"
    mmdd = re.search(r"_(\d{4})_第(\d+)期", base)
    if mmdd:
        return "%s_%s_%sqi%s" % (tag, mmdd.group(1), mmdd.group(2), ext)
    return "%s_%s" % (tag, base.replace(base, "report" + ext))


def build_text(date_str, reports, upload=None, failed=None):
    """拼推送正文：区县清单 + 下载链接（每份链接标注区县/期号）"""
    mmdd = "%d月%d日" % (int(date_str[5:7]), int(date_str[8:10]))
    lines = ["【火点监测日报】%s 报告" % mmdd, ""]
    lines.append("区县：")
    for name, path in reports.items():
        n = _issue_of(path)
        size = os.path.getsize(path) / 1024.0 if os.path.exists(path) else 0
        lines.append("· %s 第%s期（%.0f KB）" % (name, n if n else "?", size))
    if failed:
        lines.append("· 未生成：%s" % "、".join(failed))
    if upload:
        lines.append("")
        lines.append("一键下载全部（zip）：")
        lines.append(upload["zip_url"])
        lines.append("")
        lines.append("单份下载：")
        by_local = {f["local"]: f for f in upload["files"]}
        for name, path in reports.items():
            f = by_local.get(os.path.basename(path))
            if f:
                n = _issue_of(path)
                lines.append("· %s 第%s期：%s" % (name, n if n else "?", f["url"]))
        lines.append("")
        lines.append("打开方式：微信里点链接 → 右上角「在浏览器打开」→ 点文件名旁的下载图标。")
        lines.append("有效期：6 天。")
    else:
        lines.append("")
        lines.append("（报告已在本机输出目录生成，上传链接获取失败，稍后可重试推送）")
    return "\n".join(lines)


def push_daily(date_str, regions, out_dir=None, push=True, mcfg=None):
    """推送日报主入口，返回 {ok, msg, channel, reports, upload, text}"""
    reports, failed = ensure_reports(date_str, regions, out_dir)
    if not reports:
        return {"ok": False, "msg": "没有可推送的报告（生成失败）", "channel": "",
                "reports": {}, "upload": None, "failed": failed, "text": ""}

    upload = None
    try:
        log("[推送日报] 正在上传 %d 份报告到 filebin.net ..." % len(reports))
        name_map = {path: ascii_name(name, path) for name, path in reports.items()}
        upload = push_notify.upload_filebin(list(reports.values()), name_map=name_map)
        for f in upload["files"]:
            log("  [上传] %-34s %s" % (f["name"], f["url"]))
        log("  [上传] 打包 zip: %s" % upload["zip_url"])
    except Exception as e:
        log("[推送日报] 上传失败（将只推文字清单）：%s" % e)

    text = build_text(date_str, reports, upload, failed)
    mmdd = "%d月%d日" % (int(date_str[5:7]), int(date_str[8:10]))
    title = "【火点监测日报】%s 报告（%d 份）" % (mmdd, len(reports))
    ok, msg, ch = (False, "未启用推送", "")
    if push:
        cfg = mcfg if isinstance(mcfg, dict) else (CFG.get("monitor") or {})
        ok, msg, ch = push_notify.push(title, text, None, cfg)
        log("[推送日报] 推送结果：%s / %s" % ("成功" if ok else "失败", msg))
    return {"ok": ok, "msg": msg, "channel": ch, "reports": reports,
            "upload": upload, "failed": failed, "text": text}
