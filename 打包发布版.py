# -*- coding: utf-8 -*-
"""打包发布版：生成可拷贝到其他电脑使用的 zip

包内结构：
  火点监测日报程序/
    火点监测日报.exe        图形界面版（双击只开网页，无命令窗口）
    火点监测日报CLI.exe     命令行版（带控制台）
    生成报告.bat            双击启动图形界面
    config.json             账号/区县/期号/输出目录配置
    使用说明.txt
    templates/              三区县报告模板
    源码/                   Python 源码（便于二次修改）
    state/                  登录会话 + 区县边界缓存（不含临时截图）
"""
import io
import os
import shutil
import zipfile

SRC = r"D:\AI scan\火点监测"
PROG = os.path.join(SRC, "fire_report")
PUB = os.path.join(SRC, "火点监测日报程序")
STAGE = os.path.join(SRC, "_stage", "火点监测日报程序")
ZIP = os.path.join(SRC, "火点监测日报程序_发布包.zip")

# 1) 清理暂存目录
if os.path.isdir(os.path.join(SRC, "_stage")):
    shutil.rmtree(os.path.join(SRC, "_stage"))
os.makedirs(STAGE)

# 2) 主程序文件
for f in ("火点监测日报.exe", "火点监测日报CLI.exe", "config.json",
          "使用说明.txt", "生成报告.bat"):
    p = os.path.join(PUB, f)
    if os.path.exists(p):
        shutil.copy2(p, os.path.join(STAGE, f))
        print("复制:", f)
    else:
        print("缺失:", f)

# 2.1) 整体说明文档
doc = os.path.join(SRC, "项目说明文档.md")
if os.path.exists(doc):
    shutil.copy2(doc, os.path.join(STAGE, "项目说明文档.md"))
    print("复制: 项目说明文档.md")

# 2.2) 应用图标（窗口/托盘/exe 共用，随包放根目录）
ico = os.path.join(PUB, "app.ico")
if os.path.exists(ico):
    shutil.copy2(ico, os.path.join(STAGE, "app.ico"))
    print("复制: app.ico")
png = os.path.join(PUB, "app.png")
if os.path.exists(png):
    shutil.copy2(png, os.path.join(STAGE, "app.png"))
    print("复制: app.png")

# 3) 模板
shutil.copytree(os.path.join(PUB, "templates"), os.path.join(STAGE, "templates"))
print("复制: templates/")

# 4) 源码（排除缓存与中间数据）
src_dst = os.path.join(STAGE, "源码")
os.makedirs(src_dst, exist_ok=True)
for f in os.listdir(os.path.join(PROG, "源码")) if os.path.isdir(os.path.join(PROG, "源码")) else []:
    pass
for f in sorted(os.listdir(PROG)):
    if (f.endswith(".py") and not f.startswith("_")) or f in (
            "config.json", "使用说明.txt", "打包.bat", "生成报告.bat",
            "requirements.txt", "ocr_templates.npz"):
        shutil.copy2(os.path.join(PROG, f), os.path.join(src_dst, f))
print("复制: 源码/ (%d 个文件)" % len(os.listdir(src_dst)))

# 5) state：只带会话与区县边界缓存（不含截图/导出/验证码等中间文件）
state_dst = os.path.join(STAGE, "state")
os.makedirs(state_dst, exist_ok=True)
for f in os.listdir(os.path.join(PUB, "state")):
    if (f.startswith("storage_state") or f.startswith("wkt_")
            or f in ("服务地址.txt", "captcha_memory.npz")):
        shutil.copy2(os.path.join(PUB, "state", f), os.path.join(state_dst, f))
        print("复制: state/" + f)

# 6) 打包 zip
if os.path.exists(ZIP):
    os.remove(ZIP)
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for root, dirs, files in os.walk(STAGE):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, os.path.dirname(STAGE))
            z.write(full, rel.replace("\\", "/"))

size = os.path.getsize(ZIP)
print("\n压缩包: %s" % ZIP)
print("大小: %.1f MB" % (size / 1024 / 1024))
with zipfile.ZipFile(ZIP) as z:
    names = z.namelist()
    print("内含 %d 个文件" % len(names))
    for n in names:
        print("   ", n)
