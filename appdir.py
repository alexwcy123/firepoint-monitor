# -*- coding: utf-8 -*-
"""应用目录解析（兼容源码运行 / PyInstaller 打包 exe）"""
import json
import os
import shutil
import sys


def app_dir() -> str:
    """可写数据目录（会话、区县边界缓存、截图、config）：exe 同级目录"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir() -> str:
    """打包内置资源目录（PyInstaller onefile 下为临时解压目录）"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", app_dir())
    return os.path.dirname(os.path.abspath(__file__))


def resolve_path(p: str) -> str:
    """解析模板/资源路径：绝对且存在则直接用；否则按 exe 同级/内置 bundle/templates 回退。

    这样既能沿用既有绝对路径（如 D:/火点监测/xxx.docx），也能让打包后的 exe
    通过内置 templates/ 文件夹自带模板，做到免依赖、可移植。
    """
    if not p:
        return p
    if os.path.isabs(p) and os.path.exists(p):
        return p
    base = os.path.basename(p)
    candidates = []
    for d in (app_dir(), bundle_dir(), os.path.join(app_dir(), "templates"),
             os.path.join(bundle_dir(), "templates")):
        candidates.append(os.path.join(d, p))
        candidates.append(os.path.join(d, base))
    for c in candidates:
        if os.path.exists(c):
            return c
    return p  # 原样返回，缺失时由调用方报错


def load_config() -> dict:
    """加载配置：优先 exe 同级 config.json（用户可编辑），否则复制内置配置出来

    用 utf-8-sig 读取，兼容记事本保存时带 BOM 的情况（否则 json.load 会直接崩）。
    """
    cfg_path = os.path.join(app_dir(), "config.json")
    if not os.path.exists(cfg_path):
        bundled = os.path.join(bundle_dir(), "config.json")
        if os.path.exists(bundled):
            try:
                shutil.copyfile(bundled, cfg_path)
            except OSError:
                return json.load(open(bundled, encoding="utf-8-sig"))
    return json.load(open(cfg_path, encoding="utf-8-sig"))
