# -*- mode: python ; coding: utf-8 -*-
# 重建的 GUI 打包 spec（原始 build_gui.spec 丢失）
# 修复：report.py IMG_WIDTH_IN 2.5->2.1 + 无截图删图片表；模板图片表行高已修
a = Analysis(
    ['ui.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('ocr_templates.npz', '.'),
        ('config.json', '.'),
        ('../app.png', '.'),
        ('../app.ico', '.'),
        ('../templates', 'templates'),
    ],
    hiddenimports=[
        'webview', 'webview.platforms', 'webview.platforms.winforms',
        'clr', 'pythonnet', 'webview.js',
        'docx', 'docx.oxml', 'docx.shared',
        'openpyxl', 'xlrd', 'shapely', 'shapely.geometry',
        'PIL', 'PIL.Image', 'requests', 'websocket', 'numpy',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='HuodianMonitor_new',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    icon='../app.ico',
)
