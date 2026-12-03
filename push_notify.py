# -*- coding: utf-8 -*-
"""火点推送到微信（HTTP 通道，不依赖微信客户端）

支持两条通道，按 config.monitor.push_channel 选择：
  · pushplus   —— 内容为 HTML；截图须走图床外链（官方不支持 base64 内嵌）
  · serverchan —— 方糖 Server酱，markdown 文本；截图先上传图床再以 ![](url) 内嵌
  · auto       —— 先 PushPlus，失败自动降级 Server酱（默认）
  · none       —— 关闭

前提：
  · PushPlus：微信关注「pushplus推送加」并用同一微信登录 pushplus.plus，确认接收人；
    否则接口返回 999「无用户接收消息」（token 有效但没人能收）。
  · Server酱：微信关注「方糖」公众号，SendKey 即为 https://sct.ftqq.com 上的一串 key。

本模块只做 HTTP 请求，不碰微信窗口，可在无人值守环境放心使用。
"""
import html
import json
import os
import time

import requests

from appdir import load_config

PUSHPLUS_API = "https://www.pushplus.plus/send"
SERVERCHAN_API = "https://sctapi.ftqq.com/%s.send"

# ---- 图床上传适配（2026-10-27 实测：这 4 家在本机可上传并外链访问）----
# 均为免注册、免 token 的匿名图床；按顺序降级，前一个失败自动换下一个。
# 探测结论（同一张 232KB PNG，各测 3 次）：
#   uguu    3/3 成功，返回原图 PNG，约 3 小时有效   ← 首选
#   kappa   2/3 成功（偶发读超时），原图            ← 备选
#   picui   3/3 成功，自动转 webp（28KB，小又快）   ← 备选（国内站，长期保留）
#   quax    连接超时，不可用（保留配置项但默认不排）
IMAGE_HOSTS = {
    "uguu": "https://uguu.se/upload.php",
    "kappa": "https://kappa.lol/api/upload",
    "picui": "https://picui.cn/api/v1/upload",
    "quax": "https://qu.ax/upload.php",
}
DEFAULT_IMAGE_HOSTS = ["uguu", "kappa", "picui"]

# Server酱标题长度限制较紧
SC_TITLE_MAX = 30


def _mcfg():
    try:
        return load_config().get("monitor") or {}
    except Exception:
        return {}


def _post_file(api, path, field="files[]", extra_data=None, timeout=(8, 30)):
    """统一的上传请求：短连接超时 + 较长读超时，避免整体卡死"""
    with open(path, "rb") as f:
        files = {field: (os.path.basename(path), f, "image/png")}
        return requests.post(api, files=files, data=extra_data or {}, timeout=timeout)


def _parse_url(name, r):
    """从各家响应里取出图片直链"""
    if r.status_code != 200:
        raise RuntimeError("HTTP %d" % r.status_code)
    if name == "uguu":
        j = r.json()
        if j.get("success") and j.get("files"):
            return j["files"][0]["url"]
        raise RuntimeError(str(j)[:100])
    if name == "kappa":
        j = r.json()
        for k in ("url", "link"):
            if isinstance(j.get(k), str) and j[k].startswith("http"):
                return j[k]
        raise RuntimeError(str(j)[:100])
    if name == "picui":
        j = r.json()
        d = j.get("data") or {}
        links = d.get("links") if isinstance(d.get("links"), dict) else {}
        for k in ("url", "original_url"):
            v = links.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
        if isinstance(d.get("url"), str) and d["url"].startswith("http"):
            return d["url"]
        raise RuntimeError(str(j)[:130])
    if name == "quax":
        j = r.json()
        if j.get("success") and j.get("files"):
            return j["files"][0]["url"]
        raise RuntimeError(str(j)[:100])
    raise RuntimeError("未知图床 %s" % name)


def _upload_image(path, cfg=None):
    """上传截图到图床，返回可访问 URL；全部失败返回空串

    实测（2026-10-27）：PushPlus 官方明确不支持 base64 内嵌图，微信不渲染，
    所以图片必须走外链。这里对多家免注册图床依次尝试（每家重试 2 次），
    并把成功的那家写进日志，方便排查。
    可通过 config.monitor.push_image_hosts 调整顺序 / 只用指定几家。
    """
    hosts = (cfg or _mcfg()).get("push_image_hosts") or DEFAULT_IMAGE_HOSTS
    if isinstance(hosts, str):
        hosts = [hosts]
    last_err = ""
    for name in hosts:
        api = IMAGE_HOSTS.get(name)
        if not api:
            continue
        for attempt in (1, 2):
            try:
                # picui 用 file 字段，其余用 files[]
                field = "file" if name in ("kappa", "picui") else "files[]"
                r = _post_file(api, path, field=field)
                url = _parse_url(name, r)
                if not url.startswith("http"):
                    raise RuntimeError("未取到直链")
                # 关键校验：必须真的能取回图片内容。
                # 实测 qu.ax 虽然返回了"链接"，但 GET 回来是 HTML 页面，
                # 微信里加载不出图——所以一定要验证 Content-Type。
                if not _is_real_image(url):
                    raise RuntimeError("直链返回的不是图片（可能被拦截或需鉴权）")
                try:
                    print("[图床] 上传成功（%s，第%d次）: %s" % (name, attempt, url), flush=True)
                except Exception:
                    pass
                return url
            except Exception as e:
                last_err = "%s: %s" % (name, str(e)[:80])
                if attempt == 1:
                    time.sleep(1)
    try:
        print("[图床] 全部失败，最后错误: %s" % last_err, flush=True)
    except Exception:
        pass
    return ""


def _is_real_image(url, timeout=(8, 20)):
    """GET 一次直链，确认返回的确实是图片（Content-Type 或文件头）"""
    try:
        r = requests.get(url, timeout=timeout)
        if r.status_code != 200:
            return False
        ct = (r.headers.get("Content-Type") or "").lower()
        if ct.startswith("image/"):
            return True
        head = r.content[:12]
        return (head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8")
                or head.startswith(b"GIF8") or (head[:4] == b"RIFF" and b"WEBP" in head))
    except Exception:
        return False


def _dedup_tag():
    """生成界面不可见的标记，绕开 PushPlus 的「相同内容」拦截

    PushPlus 对短时间内相同内容会返回
        999 {"data":"请勿频繁推送相同内容"}
    这不是 token 或接收人问题。加一条 HTML 注释即可让内容哈希变化，
    微信里完全看不到，也不影响正文可读性。
    """
    return "<!-- fp:%d-%d -->" % (int(time.time() * 1000), int(time.perf_counter() * 1000) % 9973)


def push_pushplus(token, title, text, image_path=None, timeout=25, _retry=True):
    """PushPlus：HTML 正文 + 截图外链（URL 方式，微信里实测稳定显示）"""
    if not token:
        return False, "未配置 PushPlus token"
    body = "<h3>%s</h3>" % html.escape(title)
    for line in (text or "").splitlines():
        if line.strip():
            body += "<p>%s</p>" % html.escape(line)
    if image_path and os.path.isfile(image_path):
        url = _upload_image(image_path)
        if url:
            body += ('<p><img src="%s" style="max-width:100%%;border:1px solid #ccc;'
                     'border-radius:6px;"/></p>' % url)
        else:
            # PushPlus 官方明确不支持 base64 内嵌图（/doc/help/image.html：「请勿使用base64」），
            # 微信里也不会渲染。图床不通时如实告知，不再塞无效的 base64 长串。
            body += ('<p style="color:#888;font-size:12px;">'
                     '（截图上传图床失败，本条仅文字；火点位置见上方描述）</p>')
    body += _dedup_tag()
    try:
        r = requests.post(PUSHPLUS_API, json={
            "token": token, "title": title, "content": body, "template": "html",
        }, timeout=timeout)
        j = r.json()
        code = j.get("code")
        if code == 200:
            return True, "PushPlus 已发送"
        detail = str(j.get("data") or "").strip()
        raw_msg = str(j.get("msg") or "").strip()
        if code == 999:
            # 999 有多种含义，必须按服务端 data 判断，不能一律当成「无接收人」
            if any(k in detail for k in ("频繁", "频率", "相同", "重复")):
                if _retry:
                    time.sleep(5)          # 频率/重复类，等冷却后重试一次
                    return push_pushplus(token, title, text, image_path, timeout, _retry=False)
                return False, "PushPlus 拦截（999：%s），已重试仍失败" % (detail or raw_msg)
            if detail:
                return False, "PushPlus 失败: code=999 %s" % detail
            return False, ("PushPlus 无接收人（999）：请用同一微信关注 pushplus 服务号"
                           "并登录 pushplus.plus 后重试；未实名认证会返回 905")
        if code == 905:
            return False, "PushPlus 账号未实名认证（905）：pushplus.plus 个人中心完成实名后重试"
        return False, "PushPlus 失败: code=%s %s %s" % (code, detail, raw_msg)
    except Exception as e:
        return False, "PushPlus 请求异常: %s" % e


def push_serverchan(key, title, text, image_path=None, upload_image=True, timeout=25):
    """Server酱：markdown 文本；可选把截图上传图床后内嵌"""
    if not key:
        return False, "未配置 Server酱 SendKey"
    desp = text or ""
    if image_path and os.path.isfile(image_path) and upload_image:
        url = _upload_image(image_path)
        if url:
            desp += "\n\n![火点截图](%s)" % url
        else:
            desp += "\n\n（截图上传失败，已只发文字）"
    try:
        r = requests.post(SERVERCHAN_API % key,
                          data={"title": (title or "")[:SC_TITLE_MAX], "desp": desp}, timeout=timeout)
        j = r.json()
        if j.get("code") == 0:
            return True, "Server酱 已发送"
        return False, "Server酱 失败: code=%s %s" % (j.get("code"), j.get("message") or j.get("msg"))
    except Exception as e:
        return False, "Server酱 请求异常: %s" % e


# PushPlus 接口限制（官方文档 /doc/help/limit.html，实名用户）：
#   · 请求频率 1 分钟 5 次，超出不推送
#   · 相同内容 1 小时 3 条
#   · 单日 200 次；标题 100 字、内容 2 万字
# 这里用滑动窗口主动限速，避免「立即汇报」连点或火点突发时把自己限流
_PUSH_TS = []          # 最近 60 秒内成功发出的时刻
MIN_PUSH_INTERVAL = 3.0
WINDOW_SEC = 60.0
WINDOW_MAX = 5


def _wait_push_interval():
    """按 PushPlus 的 1 分钟 5 次限制主动排队"""
    now = time.time()
    _PUSH_TS[:] = [t for t in _PUSH_TS if now - t < WINDOW_SEC]
    if len(_PUSH_TS) >= WINDOW_MAX:
        wait = WINDOW_SEC - (now - _PUSH_TS[0]) + 0.5
        if wait > 0:
            time.sleep(min(wait, WINDOW_SEC))
    now = time.time()
    if _PUSH_TS and now - _PUSH_TS[-1] < MIN_PUSH_INTERVAL:
        time.sleep(MIN_PUSH_INTERVAL - (now - _PUSH_TS[-1]))


def push(title, text, image_path=None, mcfg=None):
    """按配置推送，返回 (ok, msg, channel)"""
    cfg = mcfg if isinstance(mcfg, dict) else _mcfg()
    channel = (cfg.get("push_channel") or "auto").lower()
    if channel == "none":
        return False, "推送通道已关闭", ""
    token = (cfg.get("pushplus_token") or "").strip()
    key = (cfg.get("serverchan_key") or "").strip()
    upload = bool(cfg.get("push_image_upload", True))

    _wait_push_interval()
    order = ["pushplus", "serverchan"] if channel == "auto" else [channel]
    errors = []
    for ch in order:
        if ch == "pushplus":
            if not token:
                errors.append("PushPlus 未配置 token")
                continue
            ok, msg = push_pushplus(token, title, text, image_path)
        elif ch == "serverchan":
            if not key:
                errors.append("Server酱 未配置 key")
                continue
            ok, msg = push_serverchan(key, title, text, image_path, upload_image=upload)
        else:
            errors.append("未知通道 %s" % ch)
            continue
        if ok:
            _PUSH_TS.append(time.time())
            return True, msg, ch
        errors.append(msg)
    return False, "；".join(errors) if errors else "没有可用推送通道", ""


def make_test_image(path):
    """生成一张测试图片（验证图文推送链路）"""
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGB", (640, 240), (11, 42, 74))
        d = ImageDraw.Draw(img)
        d.rectangle([6, 6, 633, 233], outline=(0, 170, 255), width=2)
        font = None
        for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
            try:
                font = ImageFont.truetype(fp, 22)
                break
            except Exception:
                continue
        if font is None:
            lines = [("Fire Point Monitor - Push Channel Test", 40),
                     ("If you can see this image,", 90),
                     ("text + screenshot push works.", 120),
                     (time.strftime("%Y-%m-%d %H:%M:%S"), 180)]
        else:
            lines = [("火点监测 · 推送通道测试", 40),
                     ("如果你看到这张图，说明", 90),
                     ("文字 + 截图 推送链路已打通。", 120),
                     (time.strftime("%Y-%m-%d %H:%M:%S"), 180)]
        for txt, y in lines:
            d.text((24, y), txt, fill=(255, 255, 255) if y < 150 else (150, 200, 240), font=font)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        img.save(path, "PNG")
        return path
    except Exception:
        return ""


# ---------- 文件中转：把 docx 报告上传到 filebin.net，拿到下载链接 ----------
# 说明：PushPlus / Server酱 都不支持附件，只能「上传取链接 + 推送链接」。
# filebin.net：匿名免注册、单文件/打包 zip 均可、保留 6 天；实测 uguu(限图片)、
# 0x0.st(已停)、litterbox(403)、tmpfiles/gofile(网络不可达) 均不可用。
FILEBIN_BASE = "https://filebin.net"


def _ascii_filename(name):
    """filebin 的文件名走 URL/HTTP 头，中文会触发 Latin-1 编码错误 → 只保留 ASCII"""
    stem, ext = os.path.splitext(name or "")
    keep = "".join(ch for ch in stem if ch.isascii() and (ch.isalnum() or ch in "-_"))
    return (keep or "report") + (ext or "")


def upload_filebin(paths, timeout=(10, 180), name_map=None):
    """把若干文件上传到同一个 bin，返回 {bin, bin_url, zip_url, files:[{local,name,bytes,url}]}

    name_map: {本地路径: 期望的 ASCII 文件名}，用于把中文报告名转成可读的拼音名；
              未提供时自动过滤出 ASCII 字符（可能只剩数字，仅作兜底）。
    """
    import secrets
    files, bin_id = [], "firepoint-" + secrets.token_hex(4)
    for p in paths or []:
        if not p or not os.path.isfile(p):
            continue
        want = (name_map or {}).get(p)
        name = _ascii_filename(want or os.path.basename(p))
        if want and "." not in name:
            name += os.path.splitext(p)[1]
        data = open(p, "rb").read()
        url = "%s/%s/%s" % (FILEBIN_BASE, bin_id, name)
        r = requests.post(url, data=data, headers={
            "User-Agent": "Mozilla/5.0", "Content-Type": "application/octet-stream"}, timeout=timeout)
        if r.status_code not in (200, 201):
            raise RuntimeError("filebin 上传失败 %s: HTTP %s" % (name, r.status_code))
        files.append({"local": os.path.basename(p), "name": name, "bytes": len(data), "url": url})
    if not files:
        raise RuntimeError("没有可上传的报告文件")
    return {"bin": bin_id,
            "bin_url": "%s/%s" % (FILEBIN_BASE, bin_id),
            "zip_url": "%s/archive/%s/zip" % (FILEBIN_BASE, bin_id),
            "files": files}


def test_push(with_image=True, mcfg=None):
    """界面「测试推送」用：发一条测试消息（可选带测试图）"""
    cfg = mcfg if isinstance(mcfg, dict) else _mcfg()
    title = "【火点监测】推送通道测试"
    text = "这是一条测试消息。\n时间：%s\n通道：%s" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), cfg.get("push_channel") or "auto")
    img = ""
    if with_image:
        try:
            from appdir import app_dir
            img = make_test_image(os.path.join(app_dir(), "state", "push_test.png"))
        except Exception:
            img = ""
    ok, msg, ch = push(title, text, img, cfg)
    return {"ok": ok, "msg": msg, "channel": ch, "with_image": bool(img)}


if __name__ == "__main__":
    print(json.dumps(test_push(True), ensure_ascii=False))
