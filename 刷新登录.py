# -*- coding: utf-8 -*-
"""刷新火点监测系统的登录会话（命令行版）。

用法：
    python 刷新登录.py                     # 刷新“发布目录”里的会话（与 exe 共用）
    python 刷新登录.py --state <目录>      # 刷新指定 state 目录

流程：先尝试**自动登录**（纯 HTTP + 验证码本地识别，一般 1 秒内完成，无需人工）；
自动登录失败时才打开 Edge 登录页，让你在 state\\captcha.png 查看验证码并写入
state\\captcha_code.txt，程序自动提交。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import session

DEFAULT_STATE = r"D:\AI scan\火点监测\火点监测日报程序\state"


def main():
    ap = argparse.ArgumentParser(description="刷新火点监测系统登录会话")
    ap.add_argument("--state", default=DEFAULT_STATE, help="state 目录（存放 storage_state.json）")
    args = ap.parse_args()

    state = os.path.abspath(args.state)
    os.makedirs(state, exist_ok=True)
    session.STATE_FILE = os.path.join(state, "storage_state.json")
    session.CODE_FILE = os.path.join(state, "captcha_code.txt")
    session.CAPTCHA_IMG = os.path.join(state, "captcha.png")
    if os.path.exists(session.CODE_FILE):
        os.remove(session.CODE_FILE)

    print("正在尝试自动登录（验证码自动识别，失败才打开浏览器）...", flush=True)
    print("如需人工：验证码图片 %s ，验证码写入 %s" % (session.CAPTCHA_IMG, session.CODE_FILE), flush=True)
    try:
        session.relogin(allow_browser=True)   # 命令行工具：允许失败后打开浏览器人工输入
    except Exception as e:
        print("登录失败: %s" % e, flush=True)
        sys.exit(1)
    ok = session.session_valid(session.load_session())
    print("会话已保存: %s（校验%s）" % (session.STATE_FILE, "通过" if ok else "未通过"), flush=True)
    if not ok:
        sys.exit(2)


if __name__ == "__main__":
    main()
