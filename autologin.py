# -*- coding: utf-8 -*-
"""纯 HTTP 自动登录（无人值守）

站点登录链路（逆向自 login.js）：
  1. GET  /captcha/getKaptchaImage.do       取 4 位数字验证码（绑定当前会话）
  2. GET  /captcha/checkCaptchaCode.do      校验验证码，返回「验证成功 / 验证码错误」
  3. POST /j_spring_security_check          提交 j_username / j_password（Spring Security）
  4. GET  /general/index.do                 复核：未跳回 login.do 即登录成功

第 2 步是天然的重试闸门：识别错了直接换一张，不需要人工介入、也不消耗账号
的登录失败次数（验证码环节就被拦下）。因此本模块可以长时间无人值守地反复
尝试，直到拿到有效会话。
"""
import json
import os
import time

import requests

from appdir import app_dir, load_config
from captcha_ocr import CaptchaOCR

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


class AutoLoginError(RuntimeError):
    """自动登录失败（验证码识别持续失败 / 账号密码被拒 / 网络不通）"""


def _text(resp):
    """站点编码不统一，按 UTF-8 → GBK 依次解码"""
    raw = resp.content
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


def _save_state(s, state_file):
    st = {
        "cookies": [{
            "name": c.name, "value": c.value,
            "domain": c.domain or "120.79.217.177", "path": c.path or "/",
            "expires": c.expires if c.expires else -1,
            "httpOnly": bool(c._rest.get("HttpOnly")) if hasattr(c, "_rest") else True,
            "secure": bool(c.secure), "sameSite": "Lax",
        } for c in s.cookies],
        "origins": [],
    }
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    tmp = state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, state_file)


def _save_captcha_png(img_bytes, path):
    """把验证码图片（站点给的是 JPEG）转成 PNG 存盘，供界面直接显示"""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        im.save(path, "PNG")
        return True
    except Exception:
        return False


def login_http(user=None, pwd=None, attempts=10, timeout=20, log=print, state_file=None,
               max_seconds=60, code_provider=None):
    """执行登录并保存会话文件；返回 {"ok", "attempts", "state_file"}

    · 默认：验证码本地 OCR 识别，识别错只换图重试，不消耗账号失败次数；
    · code_provider 给定时（人工兜底）：把验证码图片存到 state/captcha.png，
      由回调取人工输入的 4 位数字；错了重新取图再问。
    max_seconds 用于兜底：网络不通时不至于长时间卡住监测线程。
    """
    cfg = load_config()
    base = cfg["site"]["base"].rstrip("/")
    user = user or cfg["account"]["username"]
    pwd = pwd or cfg["account"]["password"]
    state_file = state_file or os.path.join(app_dir(), "state", "storage_state.json")
    captcha_png = os.path.join(app_dir(), "state", "captcha.png")

    ocr = None
    try:
        ocr = CaptchaOCR.instance()
    except Exception as e:
        if code_provider is None:
            raise AutoLoginError("验证码识别器不可用: %s" % e)

    # 用 PinnedSession：站点多后端无粘性，命中「不持有本会话」的节点会回 302
    # 并 Set-Cookie 一个新 JSESSIONID；若不钉住，登录刚拿到的有效会话会被覆盖，
    # 于是「登录成功却复核不过 / 存盘存的是废 cookie」。
    from session import PinnedSession
    s = PinnedSession()
    s.headers.update({"User-Agent": UA, "Referer": base + "/general/login.do"})
    last_err = "未开始"
    captcha_tries = 0
    t_start = time.time()

    for i in range(1, attempts + 1):
        if time.time() - t_start > max_seconds:
            raise AutoLoginError("登录超时（%.0fs）：%s" % (max_seconds, last_err))
        # 1) 取验证码
        try:
            img = s.get(base + "/captcha/getKaptchaImage.do?d=%d" % int(time.time() * 1000),
                        timeout=timeout)
        except requests.RequestException as e:
            last_err = "取验证码失败: %s" % e
            log("  [登录] %s，稍后重试" % last_err)
            time.sleep(3)
            continue
        if code_provider is not None:
            _save_captcha_png(img.content, captcha_png)
            log("  [登录] 验证码图片已保存: %s，等待人工输入" % captcha_png)
            code = (code_provider() or "").strip()
        else:
            code = ocr.recognize(img.content) if img.status_code == 200 else ""
        if len(code) != 4 or not code.isdigit():
            last_err = "验证码无效（未得到 4 位数字）"
            log("  [登录] 第 %d 次：%s，换一张" % (i, last_err))
            time.sleep(0.4)
            continue

        # 2) 校验验证码（失败不伤账号，直接换图）
        try:
            chk = s.get(base + "/captcha/checkCaptchaCode.do",
                        params={"captchaCode": code}, timeout=timeout)
        except requests.RequestException as e:
            last_err = "验证码校验请求失败: %s" % e
            time.sleep(3)
            continue
        if "验证成功" not in _text(chk):
            captcha_tries += 1
            last_err = "验证码错误（%s）" % code
            log("  [登录] 第 %d 次：%s，换一张" % (i, code))
            time.sleep(0.3)
            continue
        # 站点已确认这 4 位正确 → 写入自学习记忆库（越用越准，无需人工重训）
        try:
            if ocr is not None:
                added = ocr.remember(img.content, code)
                if added:
                    log("  [登录] 验证码 %s 已确认，记忆库 +%d（共 %d 字符）"
                        % (code, added, ocr.memory_size))
        except Exception:
            pass
        log("  [登录] 第 %d 次：验证码 %s 正确，提交账号" % (i, code))

        # 3) 提交登录
        try:
            r = s.post(base + "/j_spring_security_check",
                       data=[("j_username", user), ("j_password", pwd), ("code", code)],
                       allow_redirects=False, timeout=timeout)
        except requests.RequestException as e:
            last_err = "提交登录失败: %s" % e
            time.sleep(3)
            continue
        loc = r.headers.get("Location") or ""
        if r.status_code in (301, 302, 303) and "login" in loc.lower():
            raise AutoLoginError("账号或密码被站点拒绝（跳转 %s）" % loc)

        # 4) 复核会话（后端无粘性，单次约一半概率落到不持有该会话的节点 → 必须多试）
        ok = False
        for _try in range(4):
            try:
                v = s.get(base + "/general/index.do", timeout=timeout, allow_redirects=True)
            except requests.RequestException as e:
                last_err = "登录后复核失败: %s" % e
                time.sleep(1)
                continue
            if v.status_code == 200 and "login.do" not in v.url:
                ok = True
                break
            time.sleep(0.3)
        if ok:
            _save_state(s, state_file)
            log("  [自动登录] 成功（验证码尝试 %d 次 / 总请求 %d 次）" % (captcha_tries + 1, i))
            return {"ok": True, "attempts": i, "captcha_tries": captcha_tries + 1,
                    "state_file": state_file}
        last_err = "登录后仍跳转登录页"

    raise AutoLoginError("自动登录失败（%d 次尝试）：%s" % (attempts, last_err))


def check_login(state_file=None, timeout=15):
    """用已保存的会话探测一次（True/False），供自检与诊断使用"""
    from session import load_session, session_valid
    return session_valid(load_session())


if __name__ == "__main__":
    print(login_http())
