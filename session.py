# -*- coding: utf-8 -*-
"""会话管理：storage_state 校验 / 失效时自动重新登录

登录策略（无人值守优先）：
  1. 自动登录（autologin.py）：纯 HTTP + 验证码自动识别，无浏览器、可反复重试；
  2. 自动登录不可用或失败时，退回浏览器人工输入验证码（原流程，保留兜底）。
"""
import json
import os
import threading
import time

import requests

from appdir import app_dir, load_config
PROJ = app_dir()
CFG = load_config()
STATE_DIR = os.path.join(PROJ, "state")
STATE_FILE = os.path.join(STATE_DIR, "storage_state.json")
CODE_FILE = os.path.join(STATE_DIR, "captcha_code.txt")
CAPTCHA_IMG = os.path.join(STATE_DIR, "captcha.png")
BASE = CFG["site"]["base"]
USER = CFG["account"]["username"]
PWD = CFG["account"]["password"]

_RELOGIN_LOCK = threading.Lock()


def log(*a):
    print(*a, flush=True)


class SessionExpired(Exception):
    """会话缺失/已过期（接口返回登录页）"""
    pass


class PinnedSession(requests.Session):
    """把登录拿到的 JSESSIONID 钉死，任何响应都不得改写它。

    站点是**多后端 + nginx 轮询、无会话粘性**（实测同一 cookie 连打 30 次，
    只有约 53% 落到持有该会话的节点）。命中「不持有该会话」的节点时，服务端
    会回 302 到 login.do，**并 Set-Cookie 一个全新的 JSESSIONID**。requests
    默认会把这个新值写进 cookie jar，于是原本有效的会话被永久覆盖 —— 这就是
    「自动重登后会话仍无效」「反复重登、每次只活几十秒」的真正原因。

    对策：登录后记住 (domain, path, value)，每次响应返回后把 jar 里的
    JSESSIONID 恢复成钉住的值，使 302 无法污染会话。
    """

    def __init__(self, pinned=None):
        super().__init__()
        self._pinned = pinned          # (domain, path, value) 或 None

    def pin(self, domain, path, value):
        self._pinned = (domain or "", path or "/", value)

    def _restore(self):
        if not self._pinned:
            return
        dom, path, val = self._pinned
        try:
            cur = self.cookies.get("JSESSIONID", domain=dom, path=path)
        except Exception:
            cur = None
        if cur == val:
            return
        # 清掉所有 JSESSIONID（含响应新塞进来的），再放回钉住的那个
        for c in list(self.cookies):
            if c.name == "JSESSIONID":
                try:
                    self.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
        self.cookies.set("JSESSIONID", val, domain=dom, path=path or "/")

    def send(self, request, **kwargs):
        resp = super().send(request, **kwargs)
        self._restore()
        return resp


def load_session() -> requests.Session:
    """从 storage_state.json 构建 requests 会话（文件损坏时按无会话处理）

    返回的会话会钉住文件里的 JSESSIONID，避免 302 把它覆盖掉（见 PinnedSession）。
    """
    s = PinnedSession()
    if os.path.exists(STATE_FILE):
        try:
            st = json.load(open(STATE_FILE, encoding="utf-8"))
        except (ValueError, OSError):
            log("[会话] 会话文件损坏，将重新登录")
            return s
        for c in st.get("cookies", []):
            s.cookies.set(c["name"], c["value"], domain=c.get("domain", ""), path=c.get("path", "/"))
            if c.get("name") == "JSESSIONID":
                s.pin(c.get("domain", ""), c.get("path", "/"), c["value"])
    return s


def session_valid(s: requests.Session) -> bool:
    """调用需登录的接口验证会话。

    注意：必须用真正受登录保护的端点（/general/index.do 未登录会 302 到
    login.do）；/mobile/selectSatellite.do 是公开接口，无登录也返回 JSON，
    用它校验会出现“假阳性”（会话已过期却显示有效）。

    站点后端无会话粘性，单次请求约一半概率落到不持有该会话的节点（见
    PROBE_TRIES 注释），所以这里走 probe() 的多试逻辑，避免把有效会话
    误判成失效后触发无谓重登（重登又会让别的实例掉线）。
    """
    return probe(s) is True


def auto_relogin_enabled() -> bool:
    """配置开关：是否允许无人值守自动登录（默认开启）"""
    try:
        return bool((CFG.get("monitor") or {}).get("auto_relogin", True))
    except Exception:
        return True


def manual_fallback_enabled() -> bool:
    """自动登录失败后，是否允许退回"浏览器人工验证码"（默认关闭：不等人）"""
    try:
        return bool((CFG.get("monitor") or {}).get("manual_fallback", False))
    except Exception:
        return False


# 站点是**多后端 + nginx 轮询、无会话粘性**：同一个 JSESSIONID 连打 30 次，
# 只有约 53% 的请求落到「保存了该会话」的那台后端（实测 200=16 / 302=14）。
# 因此单次探测的假阴性率约 47%，必须多试几次，任一次 200 即判定有效。
PROBE_TRIES = 4
PROBE_GAP = 0.25


def _probe_once(s, timeout):
    """单次探测：True=有效 / False=明确失效 / None=网络异常"""
    try:
        r = s.get(BASE + CFG["site"]["index_url"], timeout=timeout, allow_redirects=True)
    except Exception:
        return None
    if r.status_code >= 500:
        return None
    if r.status_code != 200:
        return False
    return "login.do" not in r.url


def probe(s=None, timeout=15):
    """探测会话状态：True=有效 / False=已过期 / None=网络异常（无法判断）

    必须用真正受保护的端点（/general/index.do）。注意站点里
    selectExtentsByTableNameAndId.do、mobile/selectSatellite.do 等是**公开接口**，
    不带 cookie 也返回 200 JSON，用它们做保活会出现"会话已过期却显示有效"的假象。

    因为后端无会话粘性（见 PROBE_TRIES 注释），这里最多试 PROBE_TRIES 次：
    任一次命中持有会话的后端就返回 True；全部落空才判失效。
    """
    s = s if s is not None else load_session()
    saw_definitive = False
    for i in range(PROBE_TRIES):
        v = _probe_once(s, timeout)
        if v is True:
            return True
        if v is False:
            saw_definitive = True
        if i + 1 < PROBE_TRIES:
            time.sleep(PROBE_GAP)
    return False if saw_definitive else None


def ensure_session(captcha_provider=None) -> requests.Session:
    s = load_session()
    if session_valid(s):
        log("[会话] 已保存的登录会话有效")
        return s
    log("[会话] 会话缺失或已过期，开始重新登录 ...")
    relogin(captcha_provider)
    s = load_session()
    if not session_valid(s):
        raise SessionExpired("重新登录后会话仍未生效，请检查账号密码或验证码")
    log("[会话] 重新登录成功")
    return s


def try_auto_relogin() -> bool:
    """尝试自动登录（不抛异常），返回是否成功"""
    try:
        import autologin
        autologin.login_http(log=log, attempts=15, max_seconds=90)
        return True
    except Exception as e:
        log("[登录] 自动登录失败：%s" % e)
        return False


def relogin(captcha_provider=None, force_browser=False, allow_browser=None) -> bool:
    """重新登录（线程安全）：默认**全程自动**，失败则抛错由调用方稍后重试。

    allow_browser=None 时按 config.monitor.manual_fallback 决定是否退回浏览器人工验证码；
    默认 false —— 无人值守下绝不弹浏览器等人，只在日志/托盘告警后按周期自动重试。
    """
    with _RELOGIN_LOCK:
        if session_valid(load_session()):
            log("[登录] 会话刚被其他线程刷新，跳过本次登录")
            return True
        allow = manual_fallback_enabled() if allow_browser is None else bool(allow_browser)
        if force_browser:
            log("[登录] 按要求使用浏览器登录")
            _relogin_manual(captcha_provider)
            return False
        if not auto_relogin_enabled():
            if not allow:
                raise RuntimeError("自动登录已关闭且禁用人工兜底，无法重新登录")
            log("[登录] 自动登录已关闭，使用浏览器人工验证码登录")
            _relogin_manual(captcha_provider)
            return False
        log("[登录] 尝试自动登录（验证码自动识别，无需人工）...")
        if try_auto_relogin():
            log("[登录] 自动登录成功，无需人工干预")
            return True
        if not allow:
            raise RuntimeError("自动登录失败（已禁用人工兜底），稍后自动重试")
        log("[登录] 自动登录未成功，转为浏览器人工验证码登录")
        _relogin_manual(captcha_provider)
        return False


def _read_captcha_code(captcha_provider=None) -> str:
    """获取人工输入的验证码：优先界面回调；否则控制台；无 TTY 时轮询 captcha_code.txt"""
    if captcha_provider is not None:
        return captcha_provider()
    try:
        code = input("请输入验证码图片中的4位验证码: ").strip()
        if code:
            return code
    except (EOFError, OSError):
        pass
    log("[登录] 请查看验证码图片: %s" % CAPTCHA_IMG)
    log("[登录] 将4位验证码写入文件: %s （程序会自动继续）" % CODE_FILE)
    deadline = time.time() + 600
    while time.time() < deadline:
        if os.path.exists(CODE_FILE):
            code = open(CODE_FILE, encoding="utf-8").read().strip()
            try:
                os.remove(CODE_FILE)
            except OSError:
                pass
            if code:
                return code
        time.sleep(2)
    raise RuntimeError("等待验证码超时")


def _relogin_manual(captcha_provider=None):
    """人工兜底：纯 HTTP 登录（验证码图片存 state/captcha.png，人在界面/控制台输入）"""
    import autologin
    autologin.login_http(code_provider=lambda: _read_captcha_code(captcha_provider), log=log)
