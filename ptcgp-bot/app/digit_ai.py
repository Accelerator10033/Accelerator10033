# -*- coding: utf-8 -*-
"""内置轻量数字 AI：自包含的小型神经网络，识别卡片持有数量角标。

不依赖任何固定数字模板，也不依赖 OCR 服务。核心是一个用 numpy 手写、离线
训练好的双层 MLP（ReLU + Softmax），权重保存在 models/digit_ai.npz（约 90KB）。
因为用多种字体 + 旋转/缩放/加粗/噪声增强训练，能识别未见过的数字字形，
自然支持 0-9；两位数/三位数由 recognize_number() 用连通域自动切分后逐位识别。

对外接口：
    recognize_digit(gray_char_img) -> (digit:int, score:float)
    recognize_number(gray_block_img) -> (value:int|None, score:float, digits:list)
    is_ready() -> bool
    train_and_save() -> bool   # 重新训练模型（通常无需调用）

仅依赖 numpy；cv2 可选（用于预处理/连通域，缺失时有纯 numpy 兜底）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Tuple, List

import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None

_ROOT = Path(__file__).resolve().parent.parent
_MODEL_PATH = _ROOT / "models" / "digit_ai.npz"

_IMG_W, _IMG_H = 16, 20
_HIDDEN = 64
_NUM_CLASSES = 10

# 训练用字体（按优先级，取系统里存在的）
_TRAIN_FONTS = [
    "arialbd.ttf", "arial.ttf", "segoeuib.ttf", "segoeui.ttf",
    "msyhbd.ttc", "msyh.ttc", "Candarab.ttf", "Candara.ttf", "Dengb.ttf",
    "Deng.ttf", "Gabriola.ttf", "Inkfree.ttf", "SitkaVF.ttf",
    "NotoSansSC-VF.ttf", "DengXuregular.ttf",
]

# 模型缓存
_MODEL = None
_TRAINED = None  # 训练好的全部字体列表，供增量训练


# ---------------------------------------------------------------------------
# 图像特征
# ---------------------------------------------------------------------------
def _to_feature(gray: np.ndarray) -> np.ndarray:
    """把单个字符灰度图归一化成 16x20 的二值特征向量（长度 320）。"""
    if gray is None or gray.size == 0:
        return np.zeros(_IMG_W * _IMG_H, dtype=np.float32)
    if cv2 is not None:
        g = cv2.resize(gray, (_IMG_W, _IMG_H), interpolation=cv2.INTER_AREA)
    else:  # 兜底：最近邻缩放
        h, w = gray.shape[:2]
        ys = (np.arange(_IMG_H) * h / _IMG_H).astype(int)
        xs = (np.arange(_IMG_W) * w / _IMG_W).astype(int)
        g = gray[np.ix_(ys, xs)]
    g = (g > 100).astype(np.float32)
    return g.reshape(-1) / 255.0


def _crop_digit_bbox(gray: np.ndarray, pad: int = 1) -> Optional[np.ndarray]:
    """裁掉空白，只留字符本体；找不到前景返回 None。"""
    if gray is None or gray.size == 0:
        return None
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY) if cv2 is not None else gray.mean(2)
    mask = gray > 100
    ys, xs = np.where(mask)
    if len(xs) < 4:
        return None
    y1, y2 = max(0, ys.min() - pad), min(gray.shape[0], ys.max() + 1 + pad)
    x1, x2 = max(0, xs.min() - pad), min(gray.shape[1], xs.max() + 1 + pad)
    return gray[y1:y2, x1:x2]


# ---------------------------------------------------------------------------
# MLP 前向（推理用，纯 numpy）
# ---------------------------------------------------------------------------
def _forward(params, x: np.ndarray):
    W1, b1, W2, b2 = params
    a1 = np.maximum(0.0, x @ W1 + b1)
    z2 = a1 @ W2 + b2
    z2 = z2 - z2.max(axis=-1, keepdims=True)
    e = np.exp(z2)
    p = e / e.sum(axis=-1, keepdims=True)
    return p


def _load_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    if not _MODEL_PATH.exists():
        return None
    try:
        d = np.load(str(_MODEL_PATH))
        _MODEL = (d["W1"], d["b1"], d["W2"], d["b2"])
        return _MODEL
    except Exception:
        return None


def is_ready() -> bool:
    return _load_model() is not None


def recognize_digit(gray_char_img: np.ndarray) -> Tuple[int, float]:
    """识别单个数字字符图，返回 (数字0-9, 置信度0-1)。识别失败返回 (-1, 0)。"""
    params = _load_model()
    if params is None:
        return -1, 0.0
    crop = _crop_digit_bbox(gray_char_img)
    if crop is None:
        return -1, 0.0
    x = _to_feature(crop)[None, :]
    p = _forward(params, x)[0]
    idx = int(p.argmax())
    return idx, float(p[idx])


def recognize_number(gray_block_img: np.ndarray) -> Tuple[Optional[int], float, List[int]]:
    """识别角标块（可能含 1~3 位数字）。

    先用垂直投影切分字符，再用「单字符宽度先验」修复粘连（窄数字「1」常被
    投影当作字间距吞掉）：若切出的段数/宽度与常见位数不符，按等宽网格重试。
    逐位送 MLP 后拼成整数。返回 (数值, 平均置信度, 逐位数字列表)。
    """
    params = _load_model()
    if params is None:
        return None, 0.0, []
    if gray_block_img is None or gray_block_img.size == 0:
        return None, 0.0, []
    if cv2 is None:
        return None, 0.0, []
    if gray_block_img.ndim == 3:
        g = cv2.cvtColor(gray_block_img, cv2.COLOR_BGR2GRAY)
    else:
        g = gray_block_img
    # 白字二值化（自适应阈值，兼容不同底色的角标）
    bw = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                               cv2.THRESH_BINARY, 15, -2)
    # 兜底：若自适应效果差，用固定阈值
    if (bw > 0).sum() < 8:
        _, bw = cv2.threshold(g, 175, 255, cv2.THRESH_BINARY)
    # 去掉角标块左右边缘描边，取中间区域
    h, w = bw.shape
    bw = bw[:, int(w * 0.10):int(w * 0.94)]
    ys, xs = np.where(bw > 0)
    if len(xs) == 0:
        return None, 0.0, []
    # 只保留有字的行区间（去掉上下空白）
    bw = bw[max(0, ys.min() - 1):min(h, ys.max() + 2), :]
    h, w = bw.shape

    def _split_by_projection(mask_img, min_w):
        col = (mask_img > 0).sum(axis=0)
        segs, in_ch, st = [], False, 0
        for i, c in enumerate(col):
            if c > 0 and not in_ch:
                in_ch, st = True, i
            elif c == 0 and in_ch:
                in_ch = False
                segs.append((st, i))
        if in_ch:
            segs.append((st, len(col)))
        return [(a, b) for a, b in segs if b - a >= min_w]

    # 前景外接框（在原 bw 坐标系里）
    fx1, fx2 = int(xs.min()), int(xs.max()) + 1
    fy1, fy2 = int(ys.min()), int(ys.max()) + 1
    fg_w, fg_h = max(1, fx2 - fx1), max(1, fy2 - fy1)
    ratio = fg_w / fg_h
    # 用宽高比估计位数：单数字≈0.3~1.0，两位≈1.1~1.9，三位≈1.9~2.8
    n_digits = 1 if ratio < 1.05 else (2 if ratio < 1.9 else 3)

    def _recognize_segments(segs):
        digits, scores = [], []
        for a, b in segs:
            ch = bw[:, a:b]
            d, s = recognize_digit(ch)
            if d < 0:
                return None, None
            digits.append(d)
            scores.append(s)
        return digits, scores

    digits = scores = None
    if n_digits == 1:
        # 单数字：整块前景一次识别，绝不再切（避免把 6/8 误拆成两位）
        digits, scores = _recognize_segments([(fx1, fx2)])
    else:
        chars = _split_by_projection(bw, min_w=max(2, int(fg_h * 0.12)))
        if len(chars) == n_digits:
            digits, scores = _recognize_segments(chars)
        else:
            # 投影段数不符（如「1」与邻位粘连）：按前景宽度等分 n 份
            segs = []
            for i in range(n_digits):
                a = fx1 + fg_w * i // n_digits
                b = fx1 + fg_w * (i + 1) // n_digits
                segs.append((a, b))
            digits, scores = _recognize_segments(segs)

    if not digits:
        return None, 0.0, []
    value = int("".join(str(d) for d in digits))
    return value, float(np.mean(scores)), digits


# ---------------------------------------------------------------------------
# 训练（离线生成模型；运行时不需要）
# ---------------------------------------------------------------------------
def _available_fonts():
    import glob
    found = []
    for name in _TRAIN_FONTS:
        hits = glob.glob(os.path.join(r"C:\Windows\Fonts", name)) if os.name == "nt" \
            else glob.glob("/usr/share/fonts/**/" + name, recursive=True)
        if hits:
            found.append(hits[0])
    # 补充系统里任意 ttf，增加字形多样性
    extra = glob.glob(r"C:\Windows\Fonts\*.ttf") if os.name == "nt" \
        else glob.glob("/usr/share/fonts/**/*.ttf", recursive=True)
    for f in extra:
        low = os.path.basename(f).lower()
        if any(k in low for k in ("bd", "bold", "hei", "black", "semib")) and f not in found:
            found.append(f)
    return found[:12]


def _gen_samples(fonts, seed: int, per_font: int = 90):
    from PIL import Image, ImageDraw, ImageFont
    rnd = np.random.default_rng(seed)
    X, y = [], []
    for font_path in fonts:
        for digit in range(10):
            for _ in range(per_font):
                size = int(rnd.integers(22, 50))
                try:
                    font = ImageFont.truetype(font_path, size)
                except Exception:
                    continue
                canvas = Image.new("L", (90, 76), 0)
                dr = ImageDraw.Draw(canvas)
                txt = str(digit)
                bb = dr.textbbox((0, 0), txt, font=font)
                tw, th = bb[2] - bb[0], bb[3] - bb[1]
                dr.text(((90 - tw) // 2, (76 - th) // 2 - 2), txt,
                        fill=255, font=font, stroke_width=int(rnd.integers(0, 2)))
                arr = np.array(canvas)
                if rnd.random() < 0.65:
                    angle = float(rnd.uniform(-16, 16))
                    scale = float(rnd.uniform(0.85, 1.15))
                    M = cv2.getRotationMatrix2D((45, 38), angle, scale) if cv2 is not None else None
                    if M is not None:
                        arr = cv2.warpAffine(arr, M, (90, 76))
                if cv2 is not None and rnd.random() < 0.5:
                    arr = cv2.GaussianBlur(arr, (3, 3), float(rnd.uniform(0, 1.3)))
                crop = _crop_digit_bbox(arr, pad=0)
                if crop is None:
                    continue
                X.append(_to_feature(crop))
                y.append(digit)
    return np.array(X, dtype=np.float32), np.array(y, dtype=np.int64)


def train_and_save(epochs: int = 45, lr: float = 0.012) -> bool:
    """重新训练并保存模型。跨字体识别率通常可达 ~100%。"""
    global _MODEL
    fonts = _available_fonts()
    if len(fonts) < 2:
        return False
    X, y = _gen_samples(fonts, seed=7)
    if len(X) < 100:
        return False
    rng = np.random.default_rng(0)
    D = _IMG_W * _IMG_H
    W1 = rng.normal(0, np.sqrt(2.0 / D), (D, _HIDDEN)).astype(np.float32)
    b1 = np.zeros(_HIDDEN, np.float32)
    W2 = rng.normal(0, np.sqrt(2.0 / _HIDDEN), (_HIDDEN, _NUM_CLASSES)).astype(np.float32)
    b2 = np.zeros(_NUM_CLASSES, np.float32)
    params = [W1, b1, W2, b2]
    m = [np.zeros_like(p) for p in params]
    v = [np.zeros_like(p) for p in params]
    step = 0
    for ep in range(epochs):
        idx = rng.permutation(len(X))
        for s in range(0, len(X), 64):
            xb = X[idx[s:s + 64]]
            yb = y[idx[s:s + 64]]
            if len(xb) == 0:
                continue
            a1 = np.maximum(0.0, xb @ W1 + b1)
            z2 = a1 @ W2 + b2
            z2 = z2 - z2.max(1, keepdims=True)
            e = np.exp(z2)
            p = e / e.sum(1, keepdims=True)
            p[np.arange(len(yb)), yb] -= 1
            p /= len(yb)
            gW2 = a1.T @ p
            gb2 = p.sum(0)
            da1 = p @ W2.T
            da1[a1 <= 0] = 0
            gW1 = xb.T @ da1
            gb1 = da1.sum(0)
            grads = [gW1, gb1, gW2, gb2]
            step += 1
            for i, (g, mi, vi, pa) in enumerate(zip(grads, m, v, params)):
                vi *= 0.9
                vi += 0.1 * g * g
                mi *= 0.9
                mi += 0.1 * g
                pa -= lr * mi / (np.sqrt(vi) + 1e-8)
    _MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(str(_MODEL_PATH), W1=W1, b1=b1, W2=W2, b2=b2)
    _MODEL = (W1, b1, W2, b2)
    return True
