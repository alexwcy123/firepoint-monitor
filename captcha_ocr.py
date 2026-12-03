# -*- coding: utf-8 -*-
"""验证码识别（离线模板 k-NN + 自学习记忆库，零外部 OCR 依赖）

站点验证码为 4 位数字的 Kaptcha 图片（92×35 JPEG，轻微倾斜 + 灰噪点）。
识别流程：二值化 → 列投影切 4 段（粘连时按着墨区间等分）→ 20×28 保比例归一化
→ 余弦相似度 5 近邻加权投票。

自学习记忆库（参考浏览器脚本 v3.9 的做法）：
  · 每次登录时站点会校验验证码（checkCaptchaCode 返回「验证成功」），这一刻
    验证码的 4 个字形的标签是**确定正确**的；
  · 把这些字形的特征与标签追加到 state/captcha_memory.npz（最多 600 个字符）；
  · 下次识别时记忆库参与投票（权重 2 倍），相当于用真实确认样本持续微调，
    站点字体/噪声风格漂移时也能自动适应，无需人工重训。
"""
import io
import os
import threading

import numpy as np
from PIL import Image

GW, GH = 20, 28
INK_THRESHOLD = 110      # 灰度 < 110 视为墨迹
MIN_SPAN_W = 3
MEM_MAX = 600            # 记忆库最多保存的字符数
MEM_WEIGHT = 2.0         # 记忆库投票权重（相对模板库 1.0）


def _spans(b):
    """按列投影切出 4 个字形的列区间；粘连/断裂时退回着墨区间等分"""
    col = b.sum(axis=0) > 0
    spans, start = [], None
    for x, v in enumerate(col):
        if v and start is None:
            start = x
        elif not v and start is not None:
            spans.append((start, x - 1))
            start = None
    if start is not None:
        spans.append((start, len(col) - 1))
    spans = [s for s in spans if s[1] - s[0] >= MIN_SPAN_W]
    if len(spans) == 4:
        return spans
    cols = np.where(col)[0]
    if len(cols) < 8:
        return None
    x0, x1 = int(cols[0]), int(cols[-1])
    step = (x1 - x0 + 1) / 4.0
    return [(int(x0 + i * step), int(x0 + (i + 1) * step) - 1) for i in range(4)]


def _bits(b, span):
    x0, x1 = span
    sub = b[:, x0:x1 + 1]
    rows = np.where(sub.sum(axis=1) > 0)[0]
    if len(rows) < 3:
        return None
    crop = (sub[rows[0]:rows[-1] + 1] * 255).astype(np.uint8)
    if crop.size == 0:
        return None
    return _norm_crop(crop)


def _norm_crop(crop):
    """保持长宽比缩放到高 28，再水平居中贴到 20×28 画布（避免拉伸变形）"""
    h, w = crop.shape
    scale = float(GH) / h
    nw = max(1, int(round(w * scale)))
    img = np.array(Image.fromarray(crop).resize((nw, GH), Image.BILINEAR), dtype=np.uint8)
    canvas = np.zeros((GH, GW), dtype=np.uint8)
    if nw <= GW:
        off = (GW - nw) // 2
        canvas[:, off:off + nw] = img
    else:
        left = (nw - GW) // 2
        canvas[:, :] = img[:, left:left + GW]
    return canvas.ravel()


def _feat(bits):
    v = bits.astype(np.float32) / 255.0
    v -= v.mean()
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-6 else v


def _empty(shape=0):
    return np.zeros((shape, GW * GH), np.float32)


class CaptchaOCR(object):
    """验证码识别器（模板 + 记忆库，线程安全）"""

    _inst = None

    @classmethod
    def instance(cls):
        if cls._inst is None:
            cls._inst = cls()
        return cls._inst

    def __init__(self, model_path=None, memory_path=None):
        if model_path is None:
            from appdir import resolve_path
            model_path = resolve_path("ocr_templates.npz")
        if not os.path.exists(model_path):
            raise RuntimeError("OCR 模板库缺失: %s" % model_path)
        d = np.load(model_path, allow_pickle=False)
        self._y = d["y"].astype(np.int32)
        self._X = np.stack([_feat(x) for x in d["X"]]) if len(d["X"]) else _empty()
        if len(self._X) == 0:
            raise RuntimeError("OCR 模板库为空: %s" % model_path)
        self.model_path = model_path

        self._lock = threading.RLock()
        if memory_path is None:
            try:
                from appdir import app_dir
                memory_path = os.path.join(app_dir(), "state", "captcha_memory.npz")
            except Exception:
                memory_path = os.path.join(os.path.dirname(model_path), "captcha_memory.npz")
        self._mem_path = memory_path
        self._mem_raw, self._memX, self._memY = self._load_memory()

    # ---------- 记忆库 ----------
    def _load_memory(self):
        """记忆库：raw 为位图（落盘），_memX 为特征（匹配用）"""
        try:
            d = np.load(self._mem_path, allow_pickle=False)
            raw = d["X"].astype(np.uint8)
            y = d["y"].astype(np.int32)
            if len(raw) == 0:
                return np.zeros((0, GW * GH), np.uint8), _empty(), np.zeros(0, np.int32)
            return raw, np.stack([_feat(x) for x in raw]), y
        except Exception:
            return np.zeros((0, GW * GH), np.uint8), _empty(), np.zeros(0, np.int32)

    def _save_memory(self):
        try:
            os.makedirs(os.path.dirname(self._mem_path), exist_ok=True)
            tmp = self._mem_path + ".tmp.npz"
            np.savez_compressed(tmp, X=self._mem_raw, y=self._memY)
            os.replace(tmp, self._mem_path)
        except Exception:
            pass

    @property
    def memory_size(self):
        with self._lock:
            return int(len(self._memY))

    def remember(self, img_bytes, code):
        """把站点已确认（验证码校验通过）的字符写入记忆库，返回新增字符数"""
        code = (code or "").strip()
        if len(code) != 4 or not code.isdigit():
            return 0
        bits_list = self._glyphs(img_bytes)
        if not bits_list:
            return 0
        raw = np.stack(bits_list).astype(np.uint8)
        newf = np.stack([_feat(x) for x in raw])
        newy = np.array([int(c) for c in code], np.int32)
        with self._lock:
            self._mem_raw = raw if len(self._mem_raw) == 0 else np.vstack([self._mem_raw, raw])
            self._memX = newf if len(self._memX) == 0 else np.vstack([self._memX, newf])
            self._memY = newy if len(self._memY) == 0 else np.concatenate([self._memY, newy])
            if len(self._memY) > MEM_MAX:
                keep = len(self._memY) - MEM_MAX
                self._mem_raw = self._mem_raw[keep:]
                self._memX = self._memX[keep:]
                self._memY = self._memY[keep:]
            self._save_memory()
            return len(newy)

    # ---------- 识别 ----------
    def _glyphs(self, img_bytes):
        try:
            im = Image.open(io.BytesIO(img_bytes)).convert("L")
        except Exception:
            return None
        a = np.array(im)
        b = (a < INK_THRESHOLD).astype(np.uint8)
        spans = _spans(b)
        if not spans:
            return None
        out = []
        for s in spans:
            bits = _bits(b, s)
            if bits is None:
                return None
            out.append(bits)
        return out

    def recognize(self, img_bytes):
        """返回 4 位数字串；无法识别时返回空串"""
        bits_list = self._glyphs(img_bytes)
        if not bits_list:
            return ""
        labels = []
        with self._lock:
            for bits in bits_list:
                f = _feat(bits)
                votes = {}
                sims = self._X @ f
                for j in np.argsort(-sims)[:5]:
                    c = int(self._y[j])
                    votes[c] = votes.get(c, 0.0) + float(max(sims[j], 0.0))
                if len(self._memX):
                    ms = self._memX @ f
                    for j in np.argsort(-ms)[:3]:
                        c = int(self._memY[j])
                        votes[c] = votes.get(c, 0.0) + MEM_WEIGHT * float(max(ms[j], 0.0))
                labels.append(str(max(votes, key=votes.get)))
        return "".join(labels)

    def __len__(self):
        return int(len(self._y))


if __name__ == "__main__":
    import sys
    o = CaptchaOCR.instance()
    print("templates:", len(o), "memory:", o.memory_size)
    for p in sys.argv[1:]:
        print(p, "->", o.recognize(open(p, "rb").read()))
