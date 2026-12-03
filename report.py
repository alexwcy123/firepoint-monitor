# -*- coding: utf-8 -*-
"""报告生成：以区县模板为底稿，按日期/期号/火点/天气生成日报 docx"""
import copy
import json
import math
import os
import re
from datetime import date

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
from lxml import etree

from appdir import app_dir, load_config, resolve_path
PROJ = app_dir()
CFG = load_config()
MASTER = resolve_path(CFG["master_template"])

GROUP_ORDER = ["terra_aqua", "noaa", "fy_virr", "himawari"]
# 火点截图插入宽度：2.1 英寸 → 高约 3.6 英寸（330×565 竖图）。
# 2.5 英寸（高 4.28）时 2 行图片≈8.56 英寸，加上题注行会撑满整页，
# 第 3 张图起第 2 个行对的空题注单元格溢出到新页形成"仅页眉"空白页
# （2026-11-29 利辛县 3 火点报告第 5 页）。缩到 2.1 后 2 行≈7.2 英寸，
# 稳进一页；图片清晰度仍足够（原图 330px 宽）。
IMG_WIDTH_IN = 2.1

# 火点表列宽：与参考报告 D:\火点监测\谯城区_1016_第19期_WCY.docx 的表格完全一致
# （直接取自模板的 tblGrid / tcW），行高同样沿用模板原有的 26 磅固定行距。
# 关键是把 tblLayout 由 autofit 改为 fixed —— 否则渲染器会按内容重排列宽，
# 把"116.2900"挤成两行；fixed 布局可保证列宽与参考文档一模一样且内容不换行。
POINT_TABLE_COLS = [
    ("乡镇名", 1043), ("市名", 904), ("县名", 904), ("经度", 941), ("纬度", 933),
    ("像元数", 765), ("土地类型", 1042), ("卫星", 1206), ("时间", 926),
]


def log(*a):
    print(*a, flush=True)


class TemplateMissing(RuntimeError):
    """区县模板未配置或文件不存在

    调用方（main.run_report）应跳过该区县的日报生成，不影响其它区县；
    实时监测与定时时段汇报不依赖模板，仍照常统计该区县。
    """


def template_path(region: dict) -> str:
    """返回区县模板的可用绝对路径；未配置或文件不存在时返回 ""（调用方据此跳过）

    这样 config.json 里为某区县留空 template（或模板文件被删）时，
    只是该区县不出日报，不会让 Document() 抛异常把整轮生成打断。
    """
    tpl = resolve_path((region or {}).get("template") or "")
    if not tpl or not os.path.exists(tpl):
        return ""
    return tpl


# ---------- 基础文本操作（保持 run 格式） ----------

def _re_replace(p, pattern: str, repl) -> bool:
    """正则替换段落文本（跨 run），保留格式"""
    runs = p.runs
    if not runs:
        return False
    texts = [r.text for r in runs]
    full = "".join(texts)
    mt = re.search(pattern, full)
    if not mt:
        return False
    new_seg = re.sub(pattern, repl, mt.group(0))
    _replace_span(runs, texts, full, mt.start(), mt.end(), new_seg)
    return True


def _replace_span(runs, texts, full, idx, end, new_seg):
    """把 full[idx:end] 替换为 new_seg，落入首个受影响 run"""
    pos = 0
    for r, t in zip(runs, texts):
        r_start, r_end = pos, pos + len(t)
        pos = r_end
        if r_end <= idx or r_start >= end:
            continue
        local_s = max(idx, r_start) - r_start
        local_e = min(end, r_end) - r_start
        if r_start <= idx:
            r.text = t[:local_s] + new_seg + t[local_e:]
        else:
            r.text = t[:local_s] + t[local_e:]


def replace_in_paragraph(p, old: str, new: str) -> bool:
    """在段落内做 run 级替换，保留各 run 格式；替换文本落入首个受影响 run"""
    runs = p.runs
    if not runs:
        return False
    texts = [r.text for r in runs]
    full = "".join(texts)
    idx = full.find(old)
    if idx < 0:
        return False
    _replace_span(runs, texts, full, idx, idx + len(old), new)
    return True


def set_para_text(p, text: str):
    """整段重写为 text（保留首个文本 run 的格式；含图形的 run 不动）"""
    text_runs = []
    for r in p.runs:
        xml = r._r.xml
        if "graphic" in xml or "pict" in xml:
            continue
        text_runs.append(r)
    if text_runs:
        text_runs[0].text = text
        for r in text_runs[1:]:
            r._r.getparent().remove(r._r)
    else:
        p.add_run(text)


def _strip_drawings(tbl_el):
    """删除表格 XML 中所有图片 drawing（跨文档复制时避免关系悬空）"""
    for d in tbl_el.findall(".//" + qn("w:drawing")):
        r = d.getparent()
        r.getparent().remove(r)
    for d in tbl_el.findall(".//" + qn("w:pict")):
        d.getparent().remove(d)


# ---------- 结构操作 ----------

def _body(doc):
    return doc.element.body


def _append_block(doc, el):
    body = _body(doc)
    sectPr = body.find(qn("w:sectPr"))
    if sectPr is not None:
        sectPr.addprevious(el)
    else:
        body.append(el)


def ensure_tables(doc):
    """确保文档含有火点表 + 图表；缺少则从主模板复制结构"""
    if len(doc.tables) >= 2:
        return
    m = Document(MASTER)
    # 题注段落
    cap_el = None
    for p in m.paragraphs:
        if "疑似热异常点位置表" in p.text:
            cap_el = copy.deepcopy(p._p)
            break
    t0 = copy.deepcopy(m.tables[0]._tbl)
    t1 = copy.deepcopy(m.tables[1]._tbl)
    _strip_drawings(t0)
    _strip_drawings(t1)
    if cap_el is not None:
        _append_block(doc, cap_el)
    _append_block(doc, t0)
    _append_block(doc, t1)
    log("  [报告] 已从主模板复制火点表格结构")


def remove_tables(doc):
    """删除火点表 + 图表 + 题注（无火点时）"""
    for p in list(doc.paragraphs):
        if "疑似热异常点位置表" in p.text:
            p._p.getparent().remove(p._p)
    for tbl in list(doc.tables):
        tbl._tbl.getparent().remove(tbl._tbl)


def _compact_cell(cell, line_pt: float = None):
    """单元格设为不换行（w:noWrap）——列宽与行高完全沿用模板/参考文档原样，
    仅阻止文本折行，避免单元格高度翻倍。"""
    tcPr = cell._tc.find(qn("w:tcPr"))
    if tcPr is None:
        tcPr = OxmlElement("w:tcPr")
        cell._tc.insert(0, tcPr)
    if tcPr.find(qn("w:noWrap")) is None:
        tcPr.append(OxmlElement("w:noWrap"))


def _fix_table_size(tbl):
    """固定表格大小：改为固定布局 + 显式列宽。

    模板原为 autofit（自动布局），渲染时按内容重新分配列宽，导致
    “116.2900” 这类内容被挤到两行、单元格跨行。固定布局后列宽固定，
    表格整体大小与参考报告一致，内容单行显示。
    """
    total = sum(w for _, w in POINT_TABLE_COLS)
    tblPr = tbl._tbl.find(qn("w:tblPr"))
    if tblPr is None:
        tblPr = OxmlElement("w:tblPr")
        tbl._tbl.insert(0, tblPr)

    # tblW（表宽）
    tblW = tblPr.find(qn("w:tblW"))
    if tblW is None:
        tblW = OxmlElement("w:tblW")
        tblPr.append(tblW)
    tblW.set(qn("w:w"), str(total))
    tblW.set(qn("w:type"), "dxa")

    # tblLayout（固定布局）
    layout = tblPr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        tblPr.append(layout)
    layout.set(qn("w:type"), "fixed")

    # tblGrid（列宽）
    grid = tbl._tbl.find(qn("w:tblGrid"))
    if grid is not None:
        cols = grid.findall(qn("w:gridCol"))
        for i, (_, w) in enumerate(POINT_TABLE_COLS):
            if i < len(cols):
                cols[i].set(qn("w:w"), str(w))

    # 每个单元格的 tcW
    for row in tbl.rows:
        for i, cell in enumerate(row.cells):
            if i >= len(POINT_TABLE_COLS):
                break
            tcPr = cell._tc.find(qn("w:tcPr"))
            if tcPr is None:
                tcPr = OxmlElement("w:tcPr")
                cell._tc.insert(0, tcPr)
            tcW = tcPr.find(qn("w:tcW"))
            if tcW is None:
                tcW = OxmlElement("w:tcW")
                tcPr.insert(0, tcW)
            tcW.set(qn("w:w"), str(POINT_TABLE_COLS[i][1]))
            tcW.set(qn("w:type"), "dxa")


def fill_point_table(tbl, points):
    """填充火点位置表，动态增删数据行"""
    while len(tbl.rows) - 1 < len(points):
        new_tr = copy.deepcopy(tbl.rows[-1]._tr)
        tbl.rows[-1]._tr.addnext(new_tr)
    while len(tbl.rows) - 1 > len(points):
        tr = tbl.rows[-1]._tr
        tr.getparent().remove(tr)
    for row, pt in zip(tbl.rows[1:], points):
        vals = [pt["town"], pt["city"], pt["county"],
                "%.4f" % pt["lon"], "%.4f" % pt["lat"],
                str(pt["frequency"]), pt["land_type"], pt["satellite"], pt["time"]]
        for cell, v in zip(row.cells, vals):
            set_para_text(cell.paragraphs[0], v)
    # 固定表格尺寸（列宽与参考文档一致）+ 单元格不换行
    _fix_table_size(tbl)
    for row in tbl.rows:
        for cell in row.cells:
            _compact_cell(cell)


def _strip_cell_pbr(cell):
    """移除单元格内所有段落的强制分页（避免空单元格挤出空白页）"""
    for p in cell._tc.iter(qn("w:p")):
        pbr = p.find(".//" + qn("w:pageBreakBefore"))
        if pbr is not None:
            pbr.getparent().remove(pbr)


def _set_cell_pbr(cell):
    """给单元格第一个段落加 pageBreakBefore（强制该行另起一页）"""
    p = cell._tc.find(qn("w:p"))
    if p is None:
        return
    pPr = p.find(qn("w:pPr"))
    if pPr is None:
        pPr = OxmlElement("w:pPr")
        p.insert(0, pPr)
    if pPr.find(qn("w:pageBreakBefore")) is None:
        pPr.insert(0, OxmlElement("w:pageBreakBefore"))


def fill_image_table(tbl, shots):
    """填充图表：每行2张图，图下配 图N 题注；每页4张（2行×2列）"""
    n = len(shots)
    if n == 0:
        # 无截图时直接移除图片表：原实现保留 1 组空表行（模板行高最高 4397 twips
        # 且首格带 pageBreakBefore），会被挤到下一页形成"仅页眉"空白页
        # （2026-11-28 利辛县报告第4页）。无图就不要图片页，一劳永逸。
        tbl_el = tbl._tbl
        parent = tbl_el.getparent()
        if parent is not None:
            parent.remove(tbl_el)
        log("  [报告] 无截图，已移除图片表（避免空白页）")
        return
    n_pairs = max(1, math.ceil(n / 2))
    row_img = tbl.rows[0]._tr
    row_cap = tbl.rows[1]._tr
    # 复制行对到需要数量
    last = tbl.rows[-1]._tr
    for _ in range(n_pairs - 1):
        ni = copy.deepcopy(row_img)
        nc = copy.deepcopy(row_cap)
        last.addnext(ni)
        ni.addnext(nc)
        last = nc
    # 清空并填充图片
    for i in range(n_pairs * 2):
        r, c = divmod(i, 2)
        cell = tbl.rows[r * 2].cells[c]
        p = cell.paragraphs[0]
        for run in list(p.runs):
            run._r.getparent().remove(run._r)
        if i < n and shots[i]:
            run = p.add_run()
            run.add_picture(shots[i], width=Inches(IMG_WIDTH_IN))
    # 题注
    for i in range(n_pairs * 2):
        r, c = divmod(i, 2)
        set_para_text(tbl.rows[r * 2 + 1].cells[c].paragraphs[0], "图%d" % (i + 1) if i < n else "")
    # 分页控制：每 2 行(4张)一页 —— 偶数行组另起一页，奇数行组紧跟上一组
    for pair in range(n_pairs):
        img_row = tbl.rows[pair * 2]
        if pair % 2 == 0:
            _set_cell_pbr(img_row.cells[0])
        else:
            for c in img_row.cells:
                _strip_cell_pbr(c)
    # 移除“空图片单元格”的强制分页，避免末尾空单元格挤出整页空白
    for i in range(n_pairs * 2):
        r, c = divmod(i, 2)
        cell = tbl.rows[r * 2].cells[c]
        if not list(cell._tc.iter(qn("w:drawing"))):
            _strip_cell_pbr(cell)


def _cleanup_orphan_images(doc):
    """删除文档中未被引用的图片关系（替换模板旧图后清理）"""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    xml = doc.element.xml
    used = set(re.findall(r'r:embed="(rId\d+)"', xml))
    for rId, rel in list(doc.part.rels.items()):
        if rel.reltype == RT.IMAGE and rId not in used:
            doc.part.drop_rel(rId)


def _para_is_empty(p_el) -> bool:
    """段落是否为“纯空白”：无文本、无图片、无表格

    注意：python-docx 的 element.iter() 返回的是生成器（永远为真），
    必须用 find(...) is not None 判断，否则这里会恒返回 False，
    导致“清理空段落”的整段逻辑失效（2026-10-29 修复）。
    """
    txt = "".join(t.text or "" for t in p_el.iter(qn("w:t"))).strip()
    if txt:
        return False
    for tag in ("w:drawing", "w:pict", "w:object", "w:tbl"):
        if p_el.find(".//" + qn(tag)) is not None:
            return False
    return True


def remove_blank_pages(doc):
    """删除多余正文空白页：
    1) 移除“空段落”上的强制分页属性（含表格单元格内的空段落），此类会挤出空白页；
    2) 裁掉正文末尾的连续空段落（保留最后的 sectPr）；
    3) 去掉「分节符段落」之前的连续空段落——模板里这类空段落是“填充整页”用的，
       在部分渲染器/字体环境下会溢出成一页空白页（如 2026-10-28 利辛县报告第 3 页）。
    """
    body = doc.element.body
    # 1) 清除空段落上的 pageBreakBefore
    for p in list(body.iter(qn("w:p"))):
        if _para_is_empty(p):
            pbr = p.find(".//" + qn("w:pageBreakBefore"))
            if pbr is not None:
                pbr.getparent().remove(pbr)
    # 2) 从末尾向前裁掉连续空段落（直到遇到正文块或分节符段落）
    # 注意：body 级 sectPr 永远是 body 的最后一个子元素；原实现从 children[-1]
    # 起循环、首次即命中 sectPr 而 break，导致本段成为死代码，尾部空段落一个都
    # 删不掉（无火点报告因此多出一页空白页，如 2026-11-29 谯城区报告）。
    children = list(body)
    i = len(children) - 1
    while i >= 0 and etree.QName(children[i]).localname == "sectPr":
        i -= 1
    while i >= 0:
        child = children[i]
        tag = etree.QName(child).localname
        if tag != "p" or not _para_is_empty(child):
            break
        # 含分节符的段落是版式分隔，不能删
        pPr = child.find(qn("w:pPr"))
        if pPr is not None and pPr.find(qn("w:sectPr")) is not None:
            break
        body.remove(child)
        i -= 1
    # 3) 分节符段落之前若连续堆着空段落，一并去掉（消除多出来的空白页）
    trimmed = 0
    for p in list(body.iter(qn("w:p"))):
        pPr = p.find(qn("w:pPr"))
        if pPr is None or pPr.find(qn("w:sectPr")) is None:
            continue
        prev = p.getprevious()
        while (prev is not None and etree.QName(prev).localname == "p"
               and _para_is_empty(prev)
               and prev.find(".//" + qn("w:br")) is None):
            nxt = prev.getprevious()
            body.remove(prev)
            trimmed += 1
            prev = nxt
    if trimmed:
        log("  [报告] 已清理分节符前的 %d 个填充空段落（消除空白页）" % trimmed)
    log("  [报告] 已清理强制分页与尾部空段落")


# ---------- 主流程 ----------

def generate(region: dict, d: date, issue_no: int, points: list, shots: list, weather: str,
             output_dir: str = None) -> str:
    tpl = template_path(region)
    if not tpl:
        raise TemplateMissing("区县模板未配置或不存在: %s（config.json → regions[].template；"
                              "该区县日报已跳过，实时监测与定时汇报不受影响）"
                              % ((region or {}).get("template") or "（空）"))
    doc = Document(tpl)
    # 过滤未成功截图的火点（None），保证 图N 题注与实际图片一一对应
    shots = [s for s in (shots or []) if s]
    y, m, dd = d.year, d.month, d.day
    date_cn = "%d年%d月%d日" % (y, m, dd)
    date_sp = "%d 年 %d 月 %d 日" % (y, m, dd)
    paras = doc.paragraphs
    region_names = [r["name"] for r in CFG["regions"]]

    # 1) 日期（先带空格格式，后紧凑格式，避免互相重复匹配）
    for p in paras:
        _re_replace(p, r"\d{4}\s+年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", date_sp)
        _re_replace(p, r"\d{4}年\d{1,2}月\d{1,2}日", date_cn)
    if y != 2026:
        for p in paras:
            _re_replace(p, r"(?<!\d)2026(?!\d)", str(y))

    # 2) 期号（任意 第N期 → 目标期号）
    for p in paras:
        _re_replace(p, r"第\d+期", "第%d期" % issue_no)

    # 3) 区县名（模板中任意已知区县名 → 目标区县）
    for p in paras:
        for rn in region_names:
            if rn != region["name"]:
                replace_in_paragraph(p, rn, region["name"])

    # 4) 四段卫星监测描述：天气 + 火点数
    sat_paras = [p for p in paras if p.text.strip().startswith("利用")]
    from firepoints import group_count
    groups = group_count(points)
    for p, gname in zip(sat_paras, GROUP_ORDER):
        _re_replace(p, r"(结果显示%s)([^，]+)(，)" % re.escape(region["name"]),
                    lambda mo: mo.group(1) + weather + mo.group(3))
        n = groups.get(gname, 0)
        new_clause = ("监测到%d处疑似热异常点。" % n) if n > 0 else "未监测到疑似热异常点。"
        mt = re.search(r"(未监测到|监测到\d+处)疑似热异常点。", p.text)
        if mt:
            replace_in_paragraph(p, mt.group(0), new_clause)

    # 5) 表格与图片
    if points:
        ensure_tables(doc)
        fill_point_table(doc.tables[0], points)
        fill_image_table(doc.tables[1], shots)
    else:
        remove_tables(doc)

    out_dir = output_dir or CFG["output_dir"]
    if not os.path.isabs(out_dir):
        out_dir = os.path.join(PROJ, out_dir)
    else:
        # 配置里是绝对路径，但拷贝到没有该磁盘的电脑时（如无 D 盘）→ 回退到程序目录
        drive = os.path.splitdrive(out_dir)[0]
        if drive and not os.path.isdir(drive + "\\"):
            out_dir = os.path.join(PROJ, "报告输出")
            log("  [报告] 配置的输出目录不可用，已改为 %s" % out_dir)
    os.makedirs(out_dir, exist_ok=True)
    _cleanup_orphan_images(doc)
    remove_blank_pages(doc)
    out = os.path.join(out_dir, "%s_%02d%02d_第%d期_WCY.docx" % (region["name"], m, dd, issue_no))
    doc.save(out)
    log("  [报告] 已生成 %s" % out)
    return out
