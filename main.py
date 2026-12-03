# -*- coding: utf-8 -*-
"""火点监测日报自动生成程序

用法:
    python main.py                         # 生成今天(3个区县)的报告
    python main.py --date 2026-10-16       # 生成指定日期
    python main.py --regions 谯城区         # 仅生成指定区县(可多次)
    python main.py --output-dir D:/out      # 自定义输出目录
    python main.py --no-shots               # 跳过地图截图(无火点时自动跳过)
    python main.py --login                  # 仅重新登录并保存会话

也可作为模块被前端 UI 调用：run_report(date_str, regions, output_dir, no_shots)
"""
import argparse
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import session
import firepoints
import weather as weather_mod
import shots as shots_mod
import report as report_mod


def log(*a):
    print(*a, flush=True)


def issue_no(region: dict, d: date) -> int:
    """期号推算：优先用 issue_anchor（已知日期↔已知期号）作为基准，
    否则退回旧口径（issue1_date 为第 1 期）。

    锚点方式的好处：中途改了起始日也不用重算历史，只要设一个近期已知点即可。
    """
    anchor = region.get("issue_anchor") or {}
    try:
        ad = anchor.get("date")
        an = int(anchor.get("issue") or 0)
        if ad and an > 0:
            d0 = datetime.strptime(ad, "%Y-%m-%d").date()
            return an + (d - d0).days
    except (TypeError, ValueError):
        pass
    d0 = datetime.strptime(region["issue1_date"], "%Y-%m-%d").date()
    return (d - d0).days + 1


def run_report(date_str: str, regions: list = None, output_dir: str = None,
              no_shots: bool = False, captcha_provider=None) -> list:
    """生成报告的核心流程，供 CLI 与 UI 共用。

    captcha_provider: 重新登录时获取验证码的回调（UI 网页输入用）；
                     为 None 时走控制台/文件方式（CLI）。

    返回 [(区县名, 期号, 火点数, 输出路径), ...]
    """
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    if d > date.today():
        raise ValueError("报告日期不能晚于今天")

    all_regions = report_mod.CFG["regions"]
    if regions:
        sel = [r for r in all_regions if r["name"] in regions]
        if not sel:
            raise ValueError("未匹配任何区县: %s" % regions)
    else:
        sel = all_regions

    log("=" * 60)
    log("火点监测日报生成 | 日期: %s | 区县: %s" % (d, "、".join(r["name"] for r in sel)))
    if output_dir:
        log("输出目录: %s" % output_dir)
    log("=" * 60)

    s = session.ensure_session(captcha_provider)

    results = []
    skipped = []          # 未配置/缺少模板而跳过的区县（不影响监测与时段汇报）
    for region in sel:
        # 模板缺失的区县直接跳过：既不查火点也不截图，避免白跑一轮再抛异常；
        # 其它区县照常生成（日后 config 里只加一行区县、暂不配模板也能先纳入监测）。
        if not report_mod.template_path(region):
            skipped.append(region["name"])
            log("  [跳过] %s 未配置可用的日报模板（config.json → regions[].template = %r），"
                "本次不生成该区县日报；实时监测与定时时段汇报仍照常统计该区县。"
                % (region["name"], region.get("template") or ""))
            continue
        for attempt in (1, 2):
            try:
                no = issue_no(region, d)
                log("[%s] 第%d期" % (region["name"], no))
                log("  [查询] 正在获取火点数据 ...")
                pts = firepoints.fetch_firepoints(s, region, d.strftime("%Y-%m-%d"))
                log("  [天气] 正在获取 %s %s 天气 ..." % (region["name"], d))
                w = weather_mod.get_weather(region, d)
                log("  [天气] %s" % w)
                shot_list = []
                if pts and not no_shots:
                    log("  [截图] 正在打开地图并截取 %d 个火点 ..." % len(pts))
                    shot_dir = os.path.join(report_mod.PROJ, "state", "shots")
                    shot_list = shots_mod.take_shots(region, d.strftime("%Y-%m-%d"), pts, shot_dir)
                log("  [报告] 正在生成文档 ...")
                out = report_mod.generate(region, d, no, pts, shot_list, w, output_dir)
                results.append((region["name"], no, len(pts), out))
                break
            except session.SessionExpired as e:
                # 运行中会话过期：重新登录后重试该区县一次
                if attempt == 1:
                    log("  [会话] %s，正在重新登录 ..." % e)
                    s = session.ensure_session(captcha_provider)
                    continue
                log("  [错误] %s 报告生成失败: %s" % (region["name"], e))
                break
            except report_mod.TemplateMissing as e:
                # 生成过程中才发现模板不可用（如模板文件被删）：只跳过该区县
                log("  [跳过] %s：%s" % (region["name"], e))
                skipped.append(region["name"])
                break
            except Exception as e:
                # 其他失败不影响其余区县继续生成
                log("  [错误] %s 报告生成失败: %s" % (region["name"], e))
                break

    log("=" * 60)
    log("完成，共生成 %d 份报告:" % len(results))
    for name, no, n, out in results:
        log("  %s 第%d期: 火点%d个 -> %s" % (name, no, n, out))
    if skipped:
        log("跳过 %d 个区县（未配置可用模板，仅影响日报）：%s"
            % (len(skipped), "、".join(skipped)))
    log("=" * 60)
    return results


def main():
    ap = argparse.ArgumentParser(description="火点监测日报自动生成")
    ap.add_argument("--date", default=date.today().strftime("%Y-%m-%d"), help="报告日期 YYYY-MM-DD，默认今天")
    ap.add_argument("--regions", nargs="*", default=None, help="区县名称，默认全部3个")
    ap.add_argument("--output-dir", default=None, help="自定义输出目录（默认用 config 配置）")
    ap.add_argument("--no-shots", action="store_true", help="跳过火点地图截图")
    ap.add_argument("--login", action="store_true", help="仅重新登录")
    args = ap.parse_args()

    if args.login:
        session.relogin()
        log("登录完成，会话已保存")
        return

    try:
        run_report(args.date, args.regions, args.output_dir, args.no_shots)
    except ValueError as e:
        ap.error(str(e))


if __name__ == "__main__":
    main()
