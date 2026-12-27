# -*- coding: utf-8 -*-
"""图像识别：模板匹配、颜色探测、画面指纹（卡住检测）、界面判定。"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Optional, Tuple, List

import cv2
import numpy as np

from .config import config, TEMPLATES_DIR
from .state import state


def decode(png_bytes: bytes) -> np.ndarray:
    arr = np.frombuffer(png_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("无法解码 PNG 截图")
    return img


def frame_fingerprint(img: np.ndarray) -> str:
    """生成画面指纹：缩略图灰度后 hash，用于判断画面是否卡住不变。"""
    small = cv2.resize(img, (72, 128), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    return hashlib.md5(gray.tobytes()).hexdigest()


def frame_diff_ratio(a: np.ndarray, b: np.ndarray) -> float:
    """计算两帧画面差异像素比例。"""
    if a is None or b is None or a.shape != b.shape:
        return 1.0
    ga = cv2.cvtColor(cv2.resize(a, (180, 320)), cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(cv2.resize(b, (180, 320)), cv2.COLOR_BGR2GRAY)
    diff = cv2.absdiff(ga, gb)
    _, th = cv2.threshold(diff, 18, 255, cv2.THRESH_BINARY)
    return float(np.count_nonzero(th)) / th.size


def wonder_card_region_sig(img: np.ndarray) -> np.ndarray:
    """得卡列表「一组机会」卡片区的颜色特征向量，用于跨屏定位同一组。

    只取卡片展示区 (300:960, 40:680)，避开顶部倒计时/底部导航的动画干扰；
    缩放成 24x24 RGB 并归一化。实机验证：同一组（即使滚动位置略偏移）相似度≈1.0，
    不同组≤0.82，阈值取 0.92 可稳定区分。
    """
    h, w = img.shape[:2]
    y1, y2 = int(300 * h / 1280.0), int(960 * h / 1280.0)
    x1, x2 = int(40 * w / 720.0), int(680 * w / 720.0)
    roi = img[y1:y2, x1:x2]
    small = cv2.resize(roi, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    return small


def sig_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """两组颜色特征相似度：1.0 完全相同，越小差别越大。"""
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    return float(1.0 - np.abs(a - b).mean())


def wonder_group_orb(img: np.ndarray):
    """提取一组得卡机会的 ORB 局部特征描述子（用于跨屏/跨回顶精确定位同一组）。

    实机验证：同组即使滚动落点不同、重新进入列表后顺序变化，匹配率≈0.62；
    异组≤0.20。远比颜色特征(同组0.83 vs 异组0.88 重叠)可靠。
    """
    h, w = img.shape[:2]
    y1, y2 = int(180 * h / 1280.0), int(860 * h / 1280.0)
    x1, x2 = int(40 * w / 720.0), int(680 * w / 720.0)
    roi = img[y1:y2, x1:x2]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    orb = cv2.ORB_create(nfeatures=500)
    _, des = orb.detectAndCompute(gray, None)
    return des


def orb_match_ratio(des_a, des_b) -> float:
    """两组 ORB 描述子的可靠匹配比例（0~1）。同组≈0.6，异组≤0.2。"""
    if des_a is None or des_b is None or len(des_a) == 0 or len(des_b) == 0:
        return 0.0
    bf = cv2.BFMatcher(cv2.NORM_HAMMING)
    try:
        matches = bf.knnMatch(des_a, des_b, k=2)
    except cv2.error:
        return 0.0
    good = [m for m, n in matches if m.distance < 0.7 * n.distance]
    return float(len(good)) / max(len(des_a), 1)


def wait_stable_frame(shot_fn, sig_fn, max_wait: int = 10,
                      interval: float = 0.25, need: int = 2) -> tuple:
    """等待画面停稳（滚动惯性结束）后再返回截图，避免在动画中间帧做识别。

    shot_fn: 无参函数，返回 png bytes；sig_fn: 接受 img 返回可比对的指纹。
    返回 (img, waited_rounds, stabilized: bool)。连续 need 次指纹一致即视为稳定。
    注：顶部倒计时每秒变化会干扰整屏指纹，所以调用方应传「卡片区」指纹函数。
    """
    prev = None
    stable = 0
    img = None
    rounds = 0
    for k in range(max_wait):
        rounds = k + 1
        img = vision_decode_safe(shot_fn())
        sig = sig_fn(img)
        if sig is not None and prev is not None and _sig_equal(sig, prev):
            stable += 1
            if stable >= need:
                return img, rounds, True
        else:
            stable = 0
        prev = sig
        time.sleep(interval)
    return img, rounds, False


def vision_decode_safe(png_bytes: bytes):
    try:
        return decode(png_bytes)
    except Exception:
        return None


def _sig_equal(a, b) -> bool:
    try:
        if isinstance(a, np.ndarray) and isinstance(b, np.ndarray):
            return a.shape == b.shape and float(np.abs(a - b).mean()) < 0.012
        return a == b
    except Exception:
        return False


def match_template(img: np.ndarray, name: str,
                   threshold: Optional[float] = None) -> Optional[Tuple[float, Tuple[int, int]]]:
    """在截图中匹配指定模板图片，返回 (相似度, 中心坐标) 或 None。"""
    tpl_path = TEMPLATES_DIR / f"{name}.png"
    if not tpl_path.exists():
        return None
    tpl = cv2.imdecode(np.fromfile(str(tpl_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if tpl is None:
        return None
    thr = threshold if threshold is not None else config.get("match_threshold")
    if tpl.shape[0] > img.shape[0] or tpl.shape[1] > img.shape[1]:
        tpl = cv2.resize(tpl, (min(tpl.shape[1], img.shape[1]), min(tpl.shape[0], img.shape[0])))
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    if max_val >= thr:
        cx = max_loc[0] + tpl.shape[1] // 2
        cy = max_loc[1] + tpl.shape[0] // 2
        return round(float(max_val), 3), (cx, cy)
    return None


def match_template_all(img: np.ndarray, name: str,
                       threshold: Optional[float] = None,
                       min_distance: int = 20) -> List[Tuple[int, int]]:
    """返回模板在画面中所有匹配点中心（已做邻近去重），用于统计多个相同图标。"""
    tpl_path = TEMPLATES_DIR / f"{name}.png"
    if not tpl_path.exists():
        return []
    tpl = cv2.imdecode(np.fromfile(str(tpl_path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if tpl is None or tpl.shape[0] > img.shape[0] or tpl.shape[1] > img.shape[1]:
        return []
    thr = threshold if threshold is not None else config.get("match_threshold")
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    ys, xs = np.where(res >= thr)
    pts = []
    for x, y in zip(xs, ys):
        cx = int(x + tpl.shape[1] // 2)
        cy = int(y + tpl.shape[0] // 2)
        if all(abs(cx - px) > min_distance or abs(cy - py) > min_distance
               for px, py in pts):
            pts.append((cx, cy))
    return pts


def find_claim_badges(img: np.ndarray) -> List[Tuple[int, int]]:
    """找出任务一览页卡片右上角的红色感叹号领取徽章中心坐标。

    实机特征（720x1280）：约 31x31 的粉红圆形，中间白色「!」。
    用颜色+形状复合判定，不依赖 OCR：
      - 粉红连通域：R>150 且 R>G+35 且 R>B+35，G 在 60~180
      - 面积 300~1300、宽高 22~48、接近正方、y<1000（排除底部标签红点）
      - 中心 16x16 区域含 >=8 个白色像素（感叹号笔画），排除卡片红色背景误报
    """
    b, g, r = cv2.split(img)
    mask = ((r > 150) & (r > g + 35) & (r > b + 35) &
            (g > 60) & (g < 180)).astype("uint8") * 255
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (300 <= area <= 1300 and 22 <= w <= 48 and 22 <= h <= 48
                and 0.65 <= w / max(h, 1) <= 1.5 and y < 1000):
            continue
        cx, cy = int(cent[i][0]), int(cent[i][1])
        patch = img[max(0, cy - 8):cy + 8, max(0, cx - 8):cx + 8]
        white = int(((patch[:, :, 0] > 190) & (patch[:, :, 1] > 190) &
                     (patch[:, :, 2] > 190)).sum())
        if white >= 8:
            out.append((cx, cy))
    return out


def pixel_color(img: np.ndarray, x: int, y: int) -> Tuple[int, int, int]:
    """返回某点 BGR 颜色。"""
    h, w = img.shape[:2]
    x = max(0, min(w - 1, int(x)))
    y = max(0, min(h - 1, int(y)))
    b, g, r = img[y, x]
    return int(b), int(g), int(r)


def region_mean_color(img: np.ndarray, x1, y1, x2, y2) -> Tuple[float, float, float]:
    h, w = img.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return (0, 0, 0)
    region = img[y1:y2, x1:x2]
    b, g, r = region.mean(axis=(0, 1))
    return float(b), float(g), float(r)


def is_blue(bgr: Tuple[float, float, float]) -> bool:
    """判断是否为 Clash 运行中的蓝色（B 明显大于 R）。"""
    b, g, r = bgr
    return b > 130 and b > r + 40 and g > r


def is_loading_spinner(img: np.ndarray) -> bool:
    """粗略判断是否为纯色加载页（大量浅色 + 中心小 spinner）：用颜色多样性判断。"""
    small = cv2.resize(img, (90, 160))
    std = small.std()
    return float(std) < 12


# ---------- 界面判定（结合模板与像素启发式）----------
def pick_favorite_card_boxes(img: np.ndarray) -> list:
    """图像识别「選1張喜歡的卡牌吧」选卡页的卡背矩形，返回中心点列表。

    实机特征（用户 2026-12-12 截图，720×1280 等比缩放同样成立）：
    5 张蓝色卡背（上 3 下 2），HSV 蓝区连通域宽≈15%屏宽、高≈18%屏高、
    宽高比≈0.7、面积≈4%画面，且只出现在画面中下部。
    返回按 (y, x) 排序的中心点，供直接点击。
    """
    h, w = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([85, 80, 80]), np.array([125, 255, 255]))
    mask[:int(h * 0.25)] = 0  # 顶部横幅不属于卡背
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    boxes = []
    for i in range(1, n):
        x, y, bw, bh, area = [int(stats[i, k]) for k in range(5)]
        if (0.12 * w < bw < 0.32 * w and 0.12 * h < bh < 0.30 * h
                and 0.55 < bw / max(1, bh) < 0.85 and area > 0.015 * w * h):
            boxes.append((x + bw // 2, y + bh // 2))
    return sorted(boxes, key=lambda p: (p[1], p[0]))


def looks_like_pick_favorite_card(img: np.ndarray) -> bool:
    """是否处于「選1張喜歡的卡牌吧」五卡背选卡页（图像特征，非模板/颜色占比）。"""
    return len(pick_favorite_card_boxes(img)) >= 4


def _blue_mask(hsv: np.ndarray) -> np.ndarray:
    """游戏内 UI 蓝/青色（按钮、卡包封面等）的二值掩膜。"""
    return cv2.inRange(hsv, np.array([80, 80, 140]), np.array([115, 255, 255]))


def looks_like_dialog(img: np.ndarray) -> bool:
    """检测是否出现居中弹窗。

    实测结论：所有确认弹窗的青蓝色按钮都位于画面中下部（y≈64%~76%, x≈25%~75%），
    该区域蓝色占比：错误弹窗≈0.50 / OK提示≈0.40，而正常游戏界面均 <0.08。
    因此以此局部占比判定，能精准识别弹窗，且不误判主界面的蓝色卡包。

    2026-12-12 修复：选卡页的 5 张蓝色卡背恰好落进该 ROI，会被误判成弹窗，
    导致在选卡页反复点 OK。先用卡背图像特征反向排除。

    2026-12-18 修复：新版卡包详情页/扩充组页的蓝色卡包封面也落进该 ROI
    （实测占比≈0.33），导致在卡包详情页反复「检测到提示弹窗，点击 OK」。
    改为不再只看蓝色占比，而是要求同时满足弹窗的真实结构：
      1) 错误弹窗（深色面板）单独识别，直接返回 True；
      2) ROI 上方（y 45%~62%）不能是大片蓝色——真弹窗的 OK 按钮上方是浅色
         面板（实测 0.00），而卡包详情的蓝色封面会一直延伸到按钮上方（≈0.45）；
      3) 中下部必须存在独立的胶囊按钮色块（长宽比、高度、填充率受限），
         而不是整块蓝色背景或大幅卡包插画（卡包轮播/揭示页在此被排除）。
    """
    if looks_like_pick_favorite_card(img):
        return False
    if looks_like_error_dialog(img):
        return True
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return False
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = _blue_mask(hsv)
    roi = mask[int(h*0.64):int(h*0.76), int(w*0.25):int(w*0.75)]
    if roi.size == 0:
        return False
    ratio = float(cv2.countNonZero(roi)) / roi.size
    if ratio <= 0.15:
        return False
    # 条件 2：按钮上方应为弹窗面板而非蓝色背景/卡包封面
    upper = mask[int(h*0.45):int(h*0.62), int(w*0.25):int(w*0.75)]
    if upper.size > 0 and float(cv2.countNonZero(upper)) / upper.size > 0.30:
        return False
    # 条件 3：中下部必须存在独立的胶囊形蓝色按钮（而不是整块蓝色区域）
    band = np.zeros_like(mask)
    y1, y2 = int(h * 0.58), int(h * 0.84)
    x1, x2 = int(w * 0.10), int(w * 0.90)
    band[y1:y2, x1:x2] = mask[y1:y2, x1:x2]
    band = cv2.morphologyEx(band, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    try:
        n, _, stats, _ = cv2.connectedComponentsWithStats(band, 8)
    except cv2.error:
        return False
    for i in range(1, n):
        x, y, bw, bh, area = [int(stats[i, k]) for k in range(5)]
        if bw < 0.15 * w or bw > 0.65 * w:
            continue
        if bh < 0.025 * h or bh > 0.10 * h:
            continue
        ar = bw / max(1, bh)
        if not (1.7 <= ar <= 6.0):
            continue
        if area / max(1, bw * bh) < 0.5:
            continue
        cx = (x + bw / 2) / w
        cy = (y + bh / 2) / h
        if 0.22 <= cx <= 0.78 and 0.60 <= cy <= 0.80:
            return True
    return False


def looks_like_weekly_pack_dialog(img: np.ndarray) -> bool:
    """每周六特别包确认弹窗：「有特別包開包力…要開封嗎？」双按钮（取消 / OK）。

    2026-12-19 11:13 周六实机：OCR 把文案读错三个字——
    「開包力→厢包力」「每週→每遇」「開封嗎→开封隅」，旧精确关键词全落空→
    弹窗判 unknown，无法进入开包。改为容错组合判据：
      必须含「特别包/特別包」（这个多次实测都稳定读出），
      且再命中任一辅助词：开封/開封、包力、每週/每周/每遇、要開封/要开封。
    文案特征对所有语言/字体通用，不依赖具体错字形态。
    """
    try:
        texts = ocr_texts(img)
    except Exception:
        return False
    joined = "".join(str(it.get("text", "")).replace(" ", "")
                     for it in texts if it.get("score", 0) >= 0.4)
    # 不能用短词「特包」——卡包详情页「下次：星期六 特别包」OCR 会读成「特包」
    # 导致详情页被误判成弹窗（2026-12-19 实机回归）。必须用完整词「特别包/特別包」。
    if not any(k in joined for k in ("特别包", "特別包")):
        return False
    return any(k in joined for k in (
        "开封", "開封", "包力", "每週", "每周", "每遇", "週1", "周1", "遇1", "要開", "要开"))


def weekly_pack_ok_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """定位每周特别包弹窗右侧 OK 按钮：OCR 文本中心优先，右侧主按钮兜底。"""
    hit = ocr_find(img, "OK", "Ok", "ok", min_score=0.5)
    if hit:
        return int(hit["cx"]), int(hit["cy"])
    h, w = img.shape[:2]
    return int(w * 0.73), int(h * 0.87)


def looks_like_quit_dialog(img: np.ndarray) -> bool:
    """游戏「確定要關閉應用程式嗎？」退出确认弹窗（左右双按钮：取消 / 關閉）。

    2026-12-18 实机：按返回键误触该弹窗；OCR 会把文案读成
    「确定要關阴應用程式喘？」之类的变体，因此用「應用程式/应用程序」+
    「確定/确定/關閉/关闭」组合容错判定。
    """
    try:
        for it in ocr_texts(img):
            if it.get("score", 0) < 0.4:
                continue
            t = str(it.get("text", "")).replace(" ", "")
            if any(k in t for k in ("應用程式", "应用程序", "應用程序", "应用程序")) and \
                    any(k in t for k in ("確定", "确定", "關閉", "关闭", "要關", "要关")):
                return True
    except Exception:
        pass
    return False


def quit_dialog_cancel_point(img: np.ndarray) -> Tuple[int, int]:
    """定位退出确认弹窗的「取消」按钮（左侧白色胶囊）。"""
    hit = ocr_find(img, "取消", min_score=0.35)
    if hit:
        return int(hit["cx"]), int(hit["cy"])
    h, w = img.shape[:2]
    return int(w * 0.27), int(h * 0.70)


def looks_like_notice(img: np.ndarray) -> bool:
    """检测游戏内「通知/公告」模态页。

    实机特征：顶部标题「通知」，底部中央一个圆形 X 关闭按钮。
    单看关闭按钮会误判任务页底部的圆形图标，因此要求
    「底部 X 模板命中」且（「标题模板命中」或「OCR 顶部有通知/公告」）。

    2026-12-11 修复误判：商店底部也有相同的圆形 X，商店标题「商店／兌換處」
    与「通知」模板相似度达 0.735，两者叠加导致在商店页反复误判并点 X。
    - 标题阈值提高到 0.82（真公告≈1.0，商店误匹配仅 0.735）；
    - OCR 兜底改为精确匹配整词，避免「商店」等被切碎误命中；
    - 已知功能页（商店等）加反向排除，彻底避免模态页判定污染。
    """
    # 反向排除：已知功能页顶部标识命中即非公告模态页
    if match_template(img, "shop_loaded", 0.78):
        return False
    close = match_template(img, "notice_close_x", 0.75)
    if not close:
        return False
    title = match_template(img, "notice_title", 0.82)
    if title:
        return True
    # OCR 兜底：顶部标题区出现「通知/公告/お知らせ」整词（提高分数，去误匹配）
    try:
        for it in ocr_texts(img):
            text = str(it.get("text", ""))
            if it.get("score", 0) >= 0.62 and it["cy"] < 170 and \
                    any(k in text for k in ("通知", "公告", "お知らせ")):
                return True
    except Exception:
        pass
    return False


def looks_like_error_dialog(img: np.ndarray) -> bool:
    """检测深色「网络错误」弹窗。

    仅靠中心区域颜色会把模拟器桌面的蓝色壁纸误判成错误弹窗，因此必须
    同时满足颜色特征与 OCR 关键词（网络错误/通信エラー/再试一次/Retry）。
    OCR 失败时返回 False，由通用弹窗判定兜底处理（点击坐标相同）。

    2026-12-21 修复（用户截图「錯誤代碼：101-7101 / 回到標題畫面」）：
      1) 错误码此前只认三段式 NNN-NNN-NNN，两段式 NNN-NNNN 全部漏判；
      2) OCR 把繁体「錯誤代碼」读成「错ｌ代碼」，完整关键词落空；
      3) 该弹窗唯一按钮是「回到標題畫面」，此前的按钮关键词表没有它。
    现在：关键词表补入按钮文案；错误码统一为 2~4 位 1~3 段；标题容错用
    「错/錯 + 0~2 字 + 代」正则覆盖「错ｌ代碼」「錯誤代碼」等变体，并且
    要求错误码与标题/按钮同时出现，避免单独数字被误判。
    """
    h, w = img.shape[:2]
    b, g, r = region_mean_color(img, int(w*0.15), int(h*0.28), int(w*0.85), int(h*0.7))
    # 实测错误弹窗中心 BGR≈(125,101,82)，B 明显大于 R，整体偏暗
    # 条件：偏暗(B<150) 且 偏蓝(B>R) 且 蓝绿差/绿红差在一定范围
    if not (60 < b < 155 and b > r + 18 and b > g + 8 and abs(g - r) < 45):
        return False
    keywords = ("网络错误", "網絡錯誤", "通信エラー", "通信错误", "连线错误",
                "連線異常", "连线异常", "错误代码", "錯誤代碼", "错误代碼",
                "再试一次", "再試一次", "重试", "重試", "retry", "network error",
                "connection error", "communication error",
                "回到標題畫面", "回到标题画面", "回到標題", "回到标题")
    try:
        texts = [str(it.get("text", "")) for it in ocr_texts(img)]
        if any(any(k in text.lower() for k in keywords) for text in texts):
            return True
        import re as _re
        joined = "".join(texts)
        # 错误码：2~4 位数字，1~3 段，分隔符兼容 - / － / | / l（OCR 常把 - 读成 l）
        code_hit = bool(_re.search(
            r"\d{2,4}\s*[-－|l｜]\s*\d{2,4}(?:\s*[-－|l｜]\s*\d{2,4})?", joined))
        if not code_hit:
            return False
        # 错误码存在时，标题变体或按钮文案任一命中即判定
        return any(
            _re.search(r"[错錯].{0,2}(?:代|代碼|代码)", t)
            or any(k in t for k in ("錯誤", "错误", "發生", "发生", "回到標題", "回到标题"))
            for t in texts)
    except Exception:
        pass
    return False


def error_retry_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """定位网络错误弹窗的「再試一次」按钮，返回 720x1280 逻辑坐标。

    只在 looks_like_error_dialog 为真时调用。优先 OCR 实时定位按钮中心
    （不同弹窗文案行数不同，按钮高度会变，固定锚点会点空），OCR 失败时
    回退到 config 的 dialog_retry 锚点。
    """
    h, w = img.shape[:2]
    try:
        # 2026-12-19 00:45 事故：认证错误弹窗（錯誤代碼 103-011-010，
        # 「伺服器的認證程序失敗。遊戲將重新啟動。」）只有「OK」一个按钮，
        # 位于画面中部 y≈0.70h（实测 (360,895)）；旧逻辑只找「再试一次」，
        # 找不到就回退固定锚点 (360,1090)，点在弹窗外，反复 5 次全部无效。
        # 优先用 OCR 定位 OK / 确定类按钮中心，覆盖所有只有确认键的错误弹窗。
        _t = ocr_texts(img)
        joined = "".join(str(it.get("text", "")) for it in _t)
        auth_kind = any(k in joined for k in (
            "认证程序", "認證程序", "认證程序", "韶證程序", "认证程序",
            "遊戲將重新", "游戏将重新", "游戳将重新", "將重新啟動", "将重新启动"))
        button_kw = ("OK", "ok", "Ok", "確定", "确定", "確認", "确认")
        if auth_kind:
            for it in _t:
                txt = str(it.get("text", "")).strip()
                if any(txt == k or txt.upper() == "OK" for k in button_kw):
                    cy = it.get("cy", 0) / h if h else 0
                    if 0.5 < cy < 0.94:
                        x = int(it["cx"] * 720 / w)
                        y = int(it["cy"] * 1280 / h)
                        return (max(0, min(720, x)), max(0, min(1280, y)))
        # 2026-12-21：101-7101 网络错误弹窗的唯一按钮是「回到標題畫面」
        # （实测中心约 (360,895)）；旧逻辑只认「再試一次/OK」，回退固定锚点
        # (360,1090) 点在弹窗外，无法从错误态恢复。新增该文案，OCR 分数约 0.62。
        for kw in ("回到標題畫面", "回到标题画面", "回到標題", "回到标题",
                   "再試一次", "再试一次", "再試", "再试", "重試", "重试", "retry", "Retry"):
            m = ocr_find(img, kw, min_score=0.4)
            if m and 0.5 < m.get("cy", 0) / h < 0.94:
                x = int(m["cx"] * 720 / w)
                y = int(m["cy"] * 1280 / h)
                return (max(0, min(720, x)), max(0, min(1280, y)))
    except Exception:
        pass
    anchor = config.anchor("dialog_retry") or [360, 1090]
    return (int(anchor[0]), int(anchor[1]))


def has_bottom_nav(img: np.ndarray) -> bool:
    """检测底部导航栏：底部一条偏白/浅色带 + 若干深色图标。"""
    h, w = img.shape[:2]
    strip = img[int(h*0.94):h, :, :]
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    # 底部导航有暗图标 => 灰度方差较大；但对战棋盘底部也有手牌/菜单，
    # 单靠方差会把对战中误判成首页。实测首页底部浅色占比>0.90、均值>220，
    # 对战中仅约 0.25 / 148，因此同时要求浅色底带。
    if float(gray.mean()) < 195 or float((gray > 180).mean()) < 0.75:
        return False
    return float(gray.std()) > 18


def home_screen_ocr(img: np.ndarray, items=None) -> bool:
    """首页 OCR 组合特征（不依赖模板/底部导航）。

    2026-12-18 21:41 真机事故：升级后出现一次性新手引导，遮罩把底部导航压暗
    （has_bottom_nav=False）、气泡盖住青色任务按钮（home_task_button=None）、
    home_banner 模板也失配。此时「Lv.N + 得卡挑战 + 新商品登场」三个首页独有
    文案仍稳定可读，用组合判据兜底，避免把首页判成 unknown 后盲点。
    """
    texts = items if items is not None else ocr_texts(img)
    parts = [str(h.get("text", "")).replace(" ", "") for h in texts]
    joined = "".join(parts)
    has_lv = any(_re.search(r"Lv\.?\d", p, _re.I) for p in parts)
    has_wonder = any(k in joined for k in ("得卡挑", "得卡挑战", "得卡挑戰",
                                           "得卡挑戟", "得卡挑載"))
    has_shop = any(k in joined for k in ("新商品登場", "新商品登场",
                                         "可領取每日", "可领取每日",
                                         "每日禮物", "每日礼物",
                                         # 2026-12-19 22:32：奖励领完后首页任务按钮变暗灰，
                                         # home_task_button(青色HSV)与 home_banner 模板双双失配；
                                         # 此时首页卡片「商店／兌換處」被 OCR 读成「商店／允换」。
                                         # 补入该误读变体；由 has_wonder(得卡挑战)共同限定，
                                         # 真正的商店页无「得卡挑战」文案，不会误伤。
                                         "商店／允换", "商店/允换", "商店／兌换",
                                         "商店／兑换", "商店/兑换", "商店／兌換", "商店/兌換"))
    return has_lv and has_wonder and has_shop


def pack_collection_grid_page(img: np.ndarray, items=None) -> bool:
    """开包后的图鉴收集进度页（顶部 N/M 计数 + 三位卡片编号网格 + 底部「繼續」）。

    2026-12-19 01:40 事故：该页底部卡牌网格让 has_bottom_nav 误命中、中央白色
    「繼續」胶囊被 home_task_button 误命中，于是被 home_structure_guard 判成首页，
    _drive_pack_open 入口直接返回 → 礼物盒开包空转 10 次、_go_home 卡死。

    通用判据（对所有扩充包通用，不依赖具体 N/M 数字）：
      ① 有「N/M」收集进度（OCR 正则 \\d+/\\d+，如 39/131、84/155、/286）；
      ② 至少 6 个「三位数字」卡片编号（056/058/060…，网格排列）。
    注意：不能用 has_bottom_nav 排除——图鉴页底部卡牌行会误命中假导航；
    也不能只靠「圖鑑」二字——得卡图鉴/里程碑页也有，且浅灰字常读不出。
    首页/任务页/结果页/单卡展示页都没有「N/M + 多个三位编号」组合。
    """
    try:
        texts = items if items is not None else ocr_texts(img)
    except Exception:
        texts = []
    import re as _re2
    parts = [str(t.get("text", "")).strip().replace(" ", "") for t in texts
             if t.get("score", 0) >= 0.4]
    # 进度 N/M：OCR 常把「/」读成其它符号或连写，放宽为「数字 + 分隔符 + 数字」
    has_progress = any(_re2.search(r"\d{1,3}[/／|l]\d{2,4}", p) for p in parts)
    nums3 = [p for p in parts if _re2.fullmatch(r"\d{3}", p)]
    if has_progress and len(nums3) >= 6:
        return True
    # OCR 漏读分隔符时：大量三位编号（>=10）且卡包标题类文案仍在，也可确认
    if len(nums3) >= 10:
        return True
    return False


def home_structure_guard(img: np.ndarray, items=None) -> bool:
    """首页结构强确认——组合判据，用于把「首页」从其它界面里硬排除。

    2026-12-19 00:57 事故：首页被连续误判成「对战中→加载页→卡包开封页」，
    根因是原有首页判据依赖 home_screen_ocr 三词组合，而 OCR 把「新商品登場」
    误读成「可領取每日禮物」后整条判据失效；同时 pack_slide_open_page 的颜色
    兜底阈值过松（light>0.5），把首页三卡包横幅（light≈0.70）当成开封页。

    本函数用**结构特征**确认首页，不依赖单一 OCR 词的精确读取：
      ① home_screen_ocr（Lv.+得卡挑战+商店入口，已补同义词容错）；或
      ② 底部导航 +（青色任务按钮 或 三卡包横幅模板）。
    注意：绝不能只用 has_bottom_nav——真开封页封面底部深色线稿也会命中（实测 2 张）。
    """
    try:
        texts = items if items is not None else ocr_texts(img)
    except Exception:
        texts = []
    # 2026-12-19 01:40：开包图鉴收集页的卡牌网格会误命中任务按钮 + 假底部导航，
    # 必须在首页结构判定之前硬排除，否则图鉴页被判首页 → 开包流程空转、_go_home 卡死。
    if pack_collection_grid_page(img, texts):
        return False
    if home_screen_ocr(img, texts):
        return True
    try:
        if has_bottom_nav(img) and (
                home_task_button(img) or match_template(img, "home_banner", 0.7)):
            return True
    except Exception:
        pass
    return False


def home_tutorial_overlay(img: np.ndarray, items=None) -> bool:
    """首页一次性新手引导气泡（遮罩 + 「收藏冊/收藏册/收藏板」文案）。

    2026-12-19 00:13 真机：气泡文案是「在『收藏板』可将收集到的卡牌展示在收藏板上。」，
    旧判据只认「收藏冊/收藏册」→ 漏识别 → 对战导航点在气泡上无反应，
    日志「多次点击后仍未进入对战首页」。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(h.get("text", "")) for h in texts)
    return home_screen_ocr(img, texts) and any(
        k in joined for k in ("收藏冊", "收藏册", "收藏冊吧", "收藏册吧",
                              "收藏板", "展示在收藏板"))


def home_tutorial_close_point(img: np.ndarray, items=None) -> tuple:
    """首页引导气泡的关闭箭头坐标；找不到时给实测右下角兜底。"""
    texts = items if items is not None else ocr_texts(img)
    for h in texts:
        t = str(h.get("text", ""))
        if any(k in t for k in ("收藏冊", "收藏册", "收藏板", "展示在收藏板")):
            # 气泡横跨整屏，关闭箭头在右下角；以文案行 y 为基准下移约 55px。
            return 650, int(h.get("cy", 1060)) + 55
    return 650, 1110


def dark_ratio(img: np.ndarray, box) -> float:
    """区域中暗像素（灰度<110）占比，用于 Wonder Pick 持有数量标签判定。"""
    h, w = img.shape[:2]
    sx, sy = w / 720.0, h / 1280.0
    x1, y1, x2, y2 = [int(v * (sx if i % 2 == 0 else sy))
                      for i, v in enumerate(box)]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return 0.0
    gray = cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    return float((gray < 110).mean())


def wonder_unowned_slots(img: np.ndarray, boxes: Optional[list] = None) -> List[int]:
    """返回 Wonder Pick 中持有数量为 0 的卡片下标(0-4)。

    boxes 可传入列表页的坐标（得卡挑战列表可上下滚动，坐标与选卡页不同）；
    不传则沿用选卡页 anchors。
    实测：已持有(1~9)时卡片左下角是深灰标签+白色数字，暗像素占比>80%；
    未持有(0)时该处是浅蓝底+深灰数字，暗像素占比≈0%。
    """
    boxes = boxes if boxes is not None else (config.anchor("wonder_count_tags") or [])
    out = []
    for i, box in enumerate(boxes[:5]):
        if dark_ratio(img, box) < 0.25:
            out.append(i)
    return out


# 稀有度检测颜色阈值（BGR / HSV）
# PTCG Pocket 卡片右上角稀有度徽章：
#   皇冠=金黄色高饱和; 彩虹(rainbow)=多色高饱和; 星(star)=蓝紫/深蓝; 菱形(diamond)=灰色/白
RARITY_ORDER_LOW_TO_HIGH = ["promo", "diamond1", "diamond2", "diamond3", "diamond4",
                            "star1", "star2", "star3", "rainbow1", "rainbow2", "crown"]
HIGH_RARITY_KEYS = {"star1", "star2", "star3", "rainbow1", "rainbow2", "crown"}


def _rarity_from_badge(patch: np.ndarray) -> str:
    """根据卡片右上角稀有度徽章的颜色判定稀有度 key。

    实测规律（720x1280 截图，卡片右上角小徽章）：
    - 皇冠 crown: 金黄色/橙黄色高饱和（H≈15-35, S>140）
    - 彩虹 rainbow: 一星彩虹为紫粉色高饱和 / 二星为青蓝色
    - 星 star: 天蓝色/深蓝（H≈95-115）
    - 菱形 diamond: 灰白色低饱和（S<60）
    - 无徽章/PROMO: 整块接近白/浅灰
    """
    if patch is None or patch.size == 0:
        return "unknown"
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    # 统计高饱和像素的主色相
    sat = hsv[:, :, 1]
    high = sat > 120
    if high.mean() < 0.06:
        # 低饱和：灰色菱形（依亮度细分为 1~4 菱形，取中位亮度近似）
        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        return "diamond2" if gray.mean() < 215 else "diamond1"
    hue = hsv[:, :, 0][high]
    sat_v = sat[high]
    med_h = float(np.median(hue))
    med_s = float(np.median(sat_v))
    # 金黄皇冠
    if 10 <= med_h <= 38 and med_s > 150:
        return "crown"
    # 彩虹：色相分布很分散（多个色相同时高饱和）
    hist, _ = np.histogram(hue, bins=12, range=(0, 180))
    dominant_ratio = hist.max() / max(hist.sum(), 1)
    if dominant_ratio < 0.55 and med_s > 140:
        return "rainbow2" if med_h > 90 else "rainbow1"
    # 蓝色星
    if 85 <= med_h <= 125:
        return "star2" if med_s > 180 else "star1"
    if 125 < med_h <= 170:
        return "star3"
    return "unknown"


def wonder_card_rarities(img: np.ndarray, boxes: Optional[list] = None) -> List[str]:
    """返回 5 张待选卡的稀有度 key（顺序与卡片位置对应）。

    boxes 可传入得卡挑战列表页的坐标；不传则沿用选卡页 anchors。
    """
    boxes = boxes if boxes is not None else (config.anchor("wonder_card_rarity_tags") or [])
    out = []
    h, w = img.shape[:2]
    for box in boxes[:5]:
        x1, y1, x2, y2 = [int(v * (w / 720.0 if i % 2 == 0 else h / 1280.0))
                          for i, v in enumerate(box)]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        patch = img[y1:y2, x1:x2] if (x2 > x1 and y2 > y1) else None
        out.append(_rarity_from_badge(patch))
    return out


def wonder_card_rarity_by_border(img: np.ndarray, boxes: Optional[list] = None) -> List[str]:
    """在【得卡挑战列表页】不点开卡片，直接按卡面/边框质感判断稀有度档位。

    用户实测判据（2026-12-11）：稀有度星级标在卡片左下角但被持有数量数字标签挡住，
    只能靠卡面质感/边框识别——1、2星是白色边框的普通卡；3星是微亮银边；4星是 ex 卡。

    实机发现强区分信号：卡面下半「招式区」的背景饱和度：
      普通彩色卡（1-2星）招式区为彩色，饱和度很高(>100)；
      珠光/闪卡（3星银边、ex）招式区几乎无色，饱和度很低(<50)。
    再结合插画区饱和度/亮度细分 ex 与 3星。返回 key 与 wonder_rarity_priority 体系兼容：
      diamond2(1-2星普通) / star1(3星银边) / star3(4星ex)。

    boxes: 列表页每张卡的 [x1,y1,x2,y2]（720x1280 基准）。不传时从
           wonder_list_card_slots 的 5 个卡片中心点生成（半宽 90、半高 126）。
    """
    if boxes is None:
        slots = config.anchor("wonder_list_card_slots") or []
        boxes = [[cx - 90, cy - 126, cx + 90, cy + 126] for cx, cy in slots[:5]]
    h, w = img.shape[:2]
    out = []
    for box in boxes[:5]:
        x1, y1, x2, y2 = [int(v * (w / 720.0 if i % 2 == 0 else h / 1280.0))
                          for i, v in enumerate(box)]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 - x1 < 20 or y2 - y1 < 20:
            out.append("unknown")
            continue
        ch, cw = y2 - y1, x2 - x1
        # 招式区：卡片下部 45%~72%，左右留边避开数字标签
        skill = img[y1 + int(ch * 0.45):y1 + int(ch * 0.72),
                    x1 + int(cw * 0.12):x1 + int(cw * 0.88)]
        art = img[y1 + int(ch * 0.10):y1 + int(ch * 0.38),
                  x1 + int(cw * 0.12):x1 + int(cw * 0.88)]
        if skill.size == 0 or art.size == 0:
            out.append("unknown")
            continue
        hsv_s = cv2.cvtColor(skill, cv2.COLOR_BGR2HSV)
        hsv_a = cv2.cvtColor(art, cv2.COLOR_BGR2HSV)
        skill_s = float(hsv_s[:, :, 1].mean())
        art_s = float(hsv_a[:, :, 1].mean())
        art_v = float(hsv_a[:, :, 2].mean())
        # 普通彩色卡：招式区彩色（高饱和）=> 1-2星白边
        if skill_s > 95:
            out.append("diamond2")
        # 珠光闪卡：招式区近无色（低饱和）。插画也近无色且偏亮 => ex(4星)；否则银边3星
        elif skill_s < 45 and art_s < 75 and art_v > 150:
            out.append("star3")
        else:
            out.append("star1")
    return out


def wonder_stamina_cost(img: np.ndarray) -> int:
    """识别选卡弹窗底部"沙漏图标 + 数字"中的数字（本次挑战需消耗的活力）。

    采用模板匹配数字（可选）+ 连通域像素启发式（默认）；识别失败返回 -1。
    """
    box = config.anchor("wonder_stamina_cost") or [360, 963]
    h, w = img.shape[:2]
    cx = int(box[0] * w / 720.0)
    cy = int(box[1] * h / 1280.0)
    # 数字通常在沙漏图标右侧 20~60px 处；扫描一个小窗口找深色数字
    x1, x2 = max(0, cx + 15), min(w, cx + 70)
    y1, y2 = max(0, cy - 22), min(h, cy + 22)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return -1
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    _, th = cv2.threshold(gray, 120, 255, cv2.THRESH_BINARY_INV)
    n = int(cv2.countNonZero(th))
    if n < 8:
        return -1
    # 单个数字 1 笔画最少；宽数字/多位数像素更多。以连通域数量+面积粗分。
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(th, connectivity=8)
    areas = sorted([int(stats[i, cv2.CC_STAT_AREA]) for i in range(1, num_labels)
                    if stats[i, cv2.CC_STAT_AREA] > 4], reverse=True)
    if not areas:
        return -1
    if len(areas) >= 2 and areas[0] > 30 and areas[1] > 30:
        return 2  # 多位数或"10"等，保守按 2 计
    return 1 if areas[0] < 120 else 2


def is_auto_battle_on(img: np.ndarray, xy=(665, 1210)) -> bool:
    """判断对战详情页的「自动」开关是否 ON（实测 ON 为高饱和青色圆圈）。"""
    x, y = xy
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    hh, ww = hsv.shape[:2]
    x = max(0, min(ww - 1, int(x * ww / 720)))
    y = max(0, min(hh - 1, int(y * hh / 1280)))
    h, s, v = [int(q) for q in hsv[y, x]]
    return 75 <= h <= 105 and s > 140


# ---------- OCR（独立子进程，避免与 QWebEngine 冲突崩溃）----------
import subprocess as _sp
import sys as _sys
import os as _os
import tempfile as _tempfile

import threading as _threading
import queue as _queue

_OCR_FAILED = False
_OCR_WORKER = None  # ocr_worker.py 路径
_OCR_LAST_FP = None  # 最近一次 OCR 的图像指纹
_OCR_LAST_RESULT = None  # 对应结果（复用同一帧的多次判定，避免重复启动子进程）

# 常驻 OCR 子进程：模型只加载一次，单次识别从 ~1.7s 降到 ~0.27s。
# 用锁串行化 stdin 写 + stdout 读，避免多线程串扰；崩溃/超时自动重建并回退一次性模式。
_OCR_DAEMON = None       # Popen 对象
_OCR_DAEMON_Q = None     # 读取线程的结果队列
_OCR_LOCK = _threading.Lock()


def _ocr_worker_path() -> str:
    global _OCR_WORKER
    if _OCR_WORKER is None:
        _OCR_WORKER = str(__import__("pathlib").Path(__file__).resolve().parent.parent / "ocr_worker.py")
    return _OCR_WORKER


def _ocr_python() -> str:
    """返回适合跑后台 worker 的 python.exe。
    服务用 pythonw.exe 启动（无控制台），其 stdin/stdout 管道在 GUI 进程里不可靠；
    daemon 需要用同目录的 python.exe。找不到则退回 sys.executable。"""
    py = _sys.executable
    try:
        from pathlib import Path
        p = Path(py)
        if p.name.lower() == "pythonw.exe":
            alt = p.with_name("python.exe")
            if alt.exists():
                return str(alt)
    except Exception:
        pass
    return py


def _start_ocr_daemon():
    """启动常驻 OCR 子进程；返回 (proc, queue)，失败返回 (None, None)。"""
    try:
        py = _ocr_python()
        # 必须隐藏控制台窗口：py 是 python.exe（控制台程序），从 GUI 父进程
        # 启动时默认会弹出黑色 cmd 窗口；daemon 反复重建时会一直闪，非常扰人。
        flags = getattr(_sp, "CREATE_NO_WINDOW", 0)
        proc = _sp.Popen([py, _ocr_worker_path(), "--daemon"],
                         stdin=_sp.PIPE, stdout=_sp.PIPE, stderr=_sp.DEVNULL,
                         text=True, bufsize=1, creationflags=flags)
        q = _queue.Queue()

        def _reader():
            try:
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put("")  # EOF 哨兵

        _threading.Thread(target=_reader, daemon=True).start()
        return proc, q
    except Exception:
        return None, None


def _kill_ocr_daemon():
    """关闭常驻 worker，清引用；下一次调用会重建。"""
    global _OCR_DAEMON, _OCR_DAEMON_Q
    proc = _OCR_DAEMON
    _OCR_DAEMON, _OCR_DAEMON_Q = None, None
    if proc is not None:
        try:
            proc.stdin.write("__QUIT__\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass


def _parse_ocr_out(out) -> list:
    """把 worker 输出的 JSON 数组解析为统一的文本项列表。"""
    result = []
    for it in (out or []):
        box = it.get("box") or []
        if not box:
            continue
        xs = [p[0] for p in box]; ys = [p[1] for p in box]
        result.append({"text": it.get("text", ""), "score": float(it.get("score", 0)),
                       "box": box, "x": min(xs), "y": min(ys),
                       "cx": int(sum(xs)/len(xs)), "cy": int(sum(ys)/len(ys))})
    return result


def _recognize_via_daemon(img: np.ndarray) -> tuple:
    """在 OCR 子进程内做纯文本识别（无检测），返回 (文本, 置信度)。

    2026-12-15 分送闪退根因：nickname_crop_text / give_badge_counts 直接
    `from rapidocr_onnxruntime import RapidOCR`，把 onnxruntime 载入 GUI 主
    进程，与 PyQt5 的 MSVCP140.dll 冲突触发 0xc0000005。这里统一走已有的
    常驻子进程，主进程永远不导入 onnxruntime。
    """
    global _OCR_DAEMON, _OCR_DAEMON_Q
    tmp = None
    try:
        fd, tmp = _tempfile.mkstemp(suffix=".png")
        _os.close(fd)
        if not cv2.imwrite(tmp, img):
            return ("", 0.0)
        with _OCR_LOCK:
            if _OCR_DAEMON is None or _OCR_DAEMON.poll() is not None:
                _OCR_DAEMON, _OCR_DAEMON_Q = _start_ocr_daemon()
            if _OCR_DAEMON is not None and _OCR_DAEMON_Q is not None:
                try:
                    _OCR_DAEMON.stdin.write("REC:" + tmp + "\n")
                    _OCR_DAEMON.stdin.flush()
                    line = _OCR_DAEMON_Q.get(timeout=8)
                    if line:
                        out = json.loads(line)
                        if isinstance(out, list) and out:
                            return (str(out[0].get("text", "")),
                                    float(out[0].get("score", 0)))
                except Exception:
                    _kill_ocr_daemon()
        # daemon 不可用：一次性子进程回退（仍在子进程内加载模型）
        py = _ocr_python()
        flags = getattr(_sp, "CREATE_NO_WINDOW", 0)
        proc = _sp.run([py, _ocr_worker_path(), "--recognize", tmp],
                       capture_output=True, timeout=30, creationflags=flags)
        out = json.loads(proc.stdout.decode("utf-8", "ignore").strip() or "{}")
        return (str(out.get("text", "")), float(out.get("score", 0)))
    except Exception:
        return ("", 0.0)
    finally:
        if tmp:
            try:
                _os.unlink(tmp)
            except Exception:
                pass


def _frame_fp(img: np.ndarray):
    """轻量图像指纹：缩略图字节的哈希。同一帧内容一致，镜头变化即失效。"""
    try:
        small = __import__("cv2").resize(img, (32, 32), interpolation=__import__("cv2").INTER_AREA)
        return hash(small.tobytes())
    except Exception:
        return None


def ocr_texts(img: np.ndarray) -> List[dict]:
    """通过独立子进程对画面做 OCR，返回带坐标的文本框列表。
    子进程隔离 onnxruntime，避免与 QWebEngine network service 冲突。
    同一帧的重复调用复用上次结果（判定函数常对同一截图连续调用多次）。
    失败时返回空列表（不影响其它识别）。"""
    global _OCR_FAILED, _OCR_LAST_FP, _OCR_LAST_RESULT
    global _OCR_DAEMON, _OCR_DAEMON_Q
    if _OCR_FAILED:
        return []
    fp = _frame_fp(img)
    if fp is not None and fp == _OCR_LAST_FP and _OCR_LAST_RESULT:
        return _OCR_LAST_RESULT  # 只缓存非空结果，空结果绝不缓存（避免偶发空被复用）

    tmp = None
    try:
        fd, tmp = _tempfile.mkstemp(suffix=".png")
        _os.close(fd)
        if not cv2.imwrite(tmp, img):
            return []
    except Exception:
        return []

    result = []
    daemon_ok = False  # daemon 已正常返回一次结果（含空数组），空结果不应再触发慢速回退
    # 1) 优先走常驻 worker：模型只加载一次，单次 ~0.27s（首次含初始化 ~1s）。
    with _OCR_LOCK:
        if _OCR_DAEMON is None or _OCR_DAEMON.poll() is not None:
            _OCR_DAEMON, _OCR_DAEMON_Q = _start_ocr_daemon()
        if _OCR_DAEMON is not None and _OCR_DAEMON_Q is not None:
            try:
                _OCR_DAEMON.stdin.write(tmp + "\n")
                _OCR_DAEMON.stdin.flush()
                # 短超时：daemon 偶发无响应时快速回退，避免任务长时间卡住（正常单次 <1s）
                line = _OCR_DAEMON_Q.get(timeout=8)
                if line:
                    result = _parse_ocr_out(json.loads(line))
                    daemon_ok = True
                else:
                    _kill_ocr_daemon()  # worker 退出，下次重建
            except Exception as _de:
                try:
                    state.log("WARN", f"OCR daemon 通道异常，回退一次性：{_de}")
                except Exception:
                    pass
                _kill_ocr_daemon()  # 超时/管道断裂，下次重建

    # 2) 仅当 daemon 通道故障（而非“这帧确实没有文字”）才回退一次性子进程。
    # 2026-12-14：开包/转场等无文字画面每帧都会返回 []，旧实现每次再跑
    # 2.5s 一次性 OCR，13 分钟全量里空帧回退累计耗时超过 200 秒。
    if not daemon_ok and not result:
        for _attempt in range(2):
            try:
                py = _ocr_python()
                flags = getattr(_sp, "CREATE_NO_WINDOW", 0)
                proc = _sp.run([py, _ocr_worker_path(), tmp], capture_output=True,
                               timeout=30, creationflags=flags)
                out = json.loads(proc.stdout.decode("utf-8", "ignore").strip() or "[]")
                result = _parse_ocr_out(out)
                if result:
                    break
            except Exception as e:
                if "No module" in str(e) or "not found" in str(e).lower():
                    if not _OCR_FAILED:
                        _OCR_FAILED = True
                        try:
                            state.log("WARN", f"OCR 不可用，活动/存量数字识别将跳过：{e}")
                        except Exception:
                            pass
                    break

    try:
        if tmp:
            _os.remove(tmp)
    except Exception:
        pass
    if result:
        _OCR_LAST_FP, _OCR_LAST_RESULT = fp, result
    return result


# 对战进行中的强特征：对手标签 / 多 HP 数字战场，且无结算强特征。
# 2026-12-18 21:13 事故：对战动画帧含「獲得/點數/繼續」等卡面效果字样，
# 命中 _BATTLE_RESULT_KW 被误判为结算页 → _wait_battle_result 提前返回 →
# _pass_result_pages 把进行中的对局当异常页投降退出、回首页。此判据用于护栏。
_BATTLE_IN_PROGRESS_KW = ("對對手", "对对手", "對戰對手", "对战对手",
                          "對戟對手", "对戟对手", "對载對手", "对载对手",
                          "對战對手", "對戰中", "对战中", "你的回合",
                          "你是先攻", "你是後攻", "你是后攻", "你是俊攻")
_BATTLE_RESULT_STRONG_KW = ("勝利", "胜利", "敗北", "败北", "戰敗", "战败",
                            "VICTORY", "DEFEAT", "查看牌組", "查看牌组",
                            "對手的卡牌", "对手的卡牌", "表現亮眼", "表现亮眼",
                            "對戰紀錄", "对战纪录")


def battle_result_page_hit(img: np.ndarray) -> bool:
    """结算页「戰敗/勝利」艺术字模板强判据（2026-12-19 13:36 事故）。

    战败结算页会叠加「对战课题」达成卡片，其文案「對對手的寶可夢造成總計
    100 點以上的傷害」会命中 _BATTLE_IN_PROGRESS_KW 的「對對手」；同时「戰敗」
    艺术字 OCR 常读不出（读成「VS…牌組」）。于是 battle_in_progress 误判为
    「对战进行中」、_wait_battle_result 的结算护栏永不通过 → 600 秒超时卡死。
    结算艺术字模板在实机 1.0 满分命中，是比 OCR 关键词更可靠的铁证；优先于
    一切「对战进行中」判据，命中即判定为结算页。
    """
    for _tpl in ("battle_result_lose", "battle_result_lose2",
                 "battle_result_win", "battle_result_win2"):
        if match_template(img, _tpl, 0.8):
            return True
    return False


def battle_in_progress(img: np.ndarray, items: Optional[list] = None) -> bool:
    """可靠判定「对战仍在进行中」（棋盘/HP/手牌），用于对结果页判定加护栏。

    判据（OCR 容错「對戰對手」常掉字为「對對手」）：
      1) 命中对手标签（對對手/你的回合/先攻後攻…）→ 对战中；
      2) 否则若 HP 样式数字 >=5 个（战场上双方多只宝可梦）→ 对战中；
      3) 但若同时命中结算强特征（勝利/敗北/查看牌組/對手的卡牌…）→ 不是对战中。
    结算页通常只有 1~3 个数字（如 180/50）且带勝利/敗北，故与对战中区分明确。
    """
    # 2026-12-19 13:36 事故：结算页叠加「对战课题」卡片时，课题文案「對對手」
    # 会命中下方对战关键词、OCR 又读不出「戰敗」艺术字 → 结算页被当成对战中，
    # 结算护栏永不通过。结算艺术字模板 1.0 满分命中，先于关键词硬排除。
    if battle_result_page_hit(img):
        return False
    texts = items if items is not None else ocr_texts(img)
    # 2026-12-19 22:10 死循环：主题任务奖励弹窗显示多张奖励卡（12 个数字），
    # 触发下方数字兜底 len(nums)>=5 被误判成对战 → 投降落空 → 闭环。硬排除。
    if theme_task_reward_popup(img, texts) or quest_detail_popup(img, texts):
        return False
    joined = "".join(str(h.get("text", "")) for h in texts)
    if any(k in joined for k in _BATTLE_RESULT_STRONG_KW):
        return False
    # 2026-12-18 21:26~21:32 真机事故：数字兜底判据把「首页（Lv.5/倒计时/8-8）」、
    # 「分级列表（日期/120/90/150）」「关卡详情（HP150/1000/50）」全判成对战进行中，
    # 于是 _go_home 反复走菜单投降、_is_home_like 永远返回 False。
    # 这三类页面都有稳定结构特征，必须在数字兜底之前硬排除：
    #   首页   = 底部导航 + 任务按钮/三卡包横幅
    #   关卡列表= battle_title_ranked/random 模板（实测 0.93）
    #   关卡详情= battle_start_button 模板（实测 0.94~1.0）
    # 2026-12-19 00:57：旧内联判据依赖 home_screen_ocr 的「新商品登場」，该词被
    # OCR 误读成「可領取每日禮物」后首页硬排除失效 → 首页数字(Lv/倒计时/8-8)≥5 被
    # 判成对战中 → _go_home 误走菜单投降。统一走结构护栏（不依赖易误读单词）。
    if home_structure_guard(img, texts):
        return False
    # 对战棋盘没有游戏底部导航；有底部导航的页面（首页/列表/详情/商店）一律不是对战中。
    if has_bottom_nav(img):
        return False
    if match_template(img, "battle_start_button", 0.6) or \
            match_template(img, "battle_title_ranked", 0.6) or \
            match_template(img, "battle_title_random", 0.6):
        return False
    if has_bottom_nav(img) and any(k in joined for k in
                                   ("分級對戰", "分级对战", "分級對戟", "分级对戟",
                                    "隨機對戰", "随机对战", "隨機對戟", "随机对戟")):
        return False
    if ("首次過關報酬" in joined or "首次过关报酬" in joined or
            "首次过關報酬" in joined) and any(k in joined for k in
                                          ("對戰規則", "对战规则", "對戟规", "对戟规",
                                           "精英牌組", "精英牌组")):
        return False
    if any(k in joined for k in _BATTLE_IN_PROGRESS_KW):
        return True
    nums = _re.findall(r"\d{2,4}", joined)
    return len(nums) >= 5


def battle_card_detail_popup(img: np.ndarray, items: Optional[list] = None) -> bool:
    """对战中玩家点开某张卡查看的「卡牌详情弹窗」（2026-12-19 13:01 事故）。

    这是对战内的无害模态层，绝不能当「误入对战」投降，也不能点中心（会点到
    弹窗里的卡）。判据必须同时满足：
      1) 卡牌类型/插画水印：「寶可夢道具/ pokemon 道具」「訓練家/訓家」或
         「Illus.」画师水印（繁体 OCR 常读成「寶可要道具」「訓家」「Ilus」）；
      2) 卡牌效果说明句：「附有…最大HP」「可以使用」「附上」等；
      3) 仍在对战画面（对手标签/棋盘），排除图鉴/牌组详情页。
    命中后从弹窗外左侧空白区点击关闭（不点中心、不按返回键）。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(h.get("text", "")) for h in texts)
    kind_kw = ("寶可夢道具", "宝可梦道具", "寶可要道具", "宝可要道具",
               "訓練家", "训练家", "訓家", "Illus", "Ilus", "illus")
    effect_kw = ("附有", "最大HP", "最大HP", "可以使用", "可使用", "附上",
                 "附加状态", "附加状", "持有")
    if not any(k in joined for k in kind_kw):
        return False
    if not any(k in joined for k in effect_kw):
        return False
    # 图鉴/牌组详情页也会显示卡牌说明，但不在对战中；用对战中的对手标签确认。
    if not any(k in joined for k in ("對戰對手", "对战对手", "對载對手", "對對手",
                                      "你的回合", "先攻", "後攻", "后攻")):
        return False
    return True


def battle_thanks_popup(img: np.ndarray, items: Optional[list] = None) -> bool:
    """对战结算后的「送出「謝謝！」嗎？」弹窗（2026-12-21 实测）。

    投降/结算页点两次「继续」后弹出：给对手送「謝謝！」（对方得商店券），
    底部有「謝謝！」按钮和圆形 X。此窗会被分类器误判为 shop，且遮挡结算页，
    点画面中心无效 → 旧 _go_home 在未知页死循环直到超时。
    判据：OCR 同时出现「送出」+「謝/谢」，或「商店券」+「謝/谢」。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(h.get("text", "")) for h in texts
                     if h.get("score", 0) >= 0.4)
    has_thanks = ("謝" in joined or "谢" in joined)
    if not has_thanks:
        return False
    if "商店券" in joined:
        return True
    return ("送出" in joined
            and any(k in joined for k in ("嗎", "吗", "？", "?", "謝謝", "谢谢")))


def ocr_find(img: np.ndarray, *keywords: str, min_score: float = 0.45) -> Optional[dict]:
    """在 OCR 结果里找第一个包含任一关键词的文本行，返回该项；否则 None。
    关键词支持繁简混用（调用方传多种写法）。"""
    for it in ocr_texts(img):
        if it["score"] < min_score:
            continue
        for kw in keywords:
            if kw and kw in it["text"]:
                return it
    return None


def ocr_region_digits(img: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> Optional[int]:
    """抽取指定区域内文本中的第一个整数（用于详情页「持有張數」数字）。
    坐标按 720x1280 逻辑尺寸，自动按实际画面缩放。找不到返回 None。
    注意：RapidOCR 对裁剪小块识别差，故对整图 OCR 后按文本中心点落在区域内筛选。"""
    h, w = img.shape[:2]
    rx1, rx2 = x1 * w / 720, x2 * w / 720
    ry1, ry2 = y1 * h / 1280, y2 * h / 1280
    for it in ocr_texts(img):
        if it["score"] < 0.4:
            continue
        # 文本中心需落在区域内（略放宽边界）
        if rx1 - 20 <= it["cx"] <= rx2 + 20 and ry1 - 15 <= it["cy"] <= ry2 + 15:
            m = _re.search(r"\d+", it["text"])
            if m:
                return int(m.group(0))
    # 放宽：区域内上方标签「持有張數」下一行的数字行
    return None


def ocr_hold_count(img: np.ndarray) -> Optional[int]:
    """读取卡牌详情页「持有張數 X > Y」中的 X（当前持有张数）。
    先定位「持有張數」标签行，取其下方最近的一行文本，抽取 '>' 前的数字。"""
    items = ocr_texts(img)
    hold = None
    for it in items:
        t = it["text"].replace(" ", "")
        if any(k in t for k in ("持有張數", "持有张数", "持有枚數", "持有")):
            hold = it
            break
    if hold is None:
        return None
    # 找标签下方 15~70px 内、水平接近的文本行（如 "1>0"）
    candidates = [it for it in items
                  if it is not hold and 15 <= (it["cy"] - hold["cy"]) <= 75
                  and abs(it["cx"] - hold["cx"]) < 140]
    candidates.sort(key=lambda it: it["cy"])
    for it in candidates:
        t = it["text"].replace(" ", "")
        m = _re.match(r"(\d+)\s*[>＞至到]", t) or _re.match(r"(\d+)", t)
        if m:
            return int(m.group(1))
    # 兜底：详情页文字布局变化时，直接找任意「X > Y」并把 X 当持有数。
    # 这样「持有張數」标签与数字被 OCR 拆到不同块时也不会漏检（规则失效根因）。
    for it in items:
        t = str(it.get("text", "")).replace(" ", "")
        m = _re.search(r"(\d+)\s*[>＞]\s*(\d+)", t)
        if m:
            return int(m.group(1))
    return None


import re as _re


def wonder_ended_banner(img: np.ndarray, band: Optional[tuple] = None) -> bool:
    """检测屏幕是否出现「已结束 / 可復活來遊玩此得卡挑戰」红色浮层。

    实机（2026-12-12）：得卡挑战列表中，倒计时归零的机会会被一个红色胶囊
    浮层覆盖（"已结束" + "可復活來遊玩此得卡挑戰"）。这类机会点进去无法进入
    选卡页，是"运行失败/未识别到选卡页"的根因。用户确认：出现它之后的所有
    机会都是已结束，因此扫描一旦命中应立即停止（而不是继续逐屏识别）。

    band=(y1,y2) 逻辑坐标：只在该纵向区间内判定（扫描时只看当前这一组，
    避免被下方别的组的浮层误判）。

    双通道（任一命中）：
      1) OCR 命中「已结束/可復活來遊玩此得卡挑戰」；
      2) 存在【一条贯穿的红色长条】——按行求最长连续红段，长度需 ≥45% 宽度。
         红色卡面最宽约30%屏宽，且卡与卡之间有空隙，不会误判。
    """
    if band is not None:
        try:
            h0 = img.shape[0]
            band = (max(0.0, float(band[0])), min(1280.0, float(band[1])))
            y1 = int(band[0] * h0 / 1280.0)
            y2 = int(band[1] * h0 / 1280.0)
            if y2 - y1 > 20:
                img = img[y1:y2]
        except Exception:
            pass
    # 通道 1：OCR
    try:
        for t in ocr_texts(img):
            if t.get("score", 0) < 0.42:
                continue
            txt = str(t.get("text", "")).replace(" ", "")
            if "已结束" in txt or "已結束" in txt:
                return True
            if ("復活" in txt or "复活" in txt) and "得卡" in txt:
                return True
    except Exception:
        pass
    # 通道 2：贯穿式红色长条（胶囊浮层）
    try:
        h, w = img.shape[:2]
        roi = img[int(0.18*h):int(0.96*h), int(0.03*w):int(0.97*w)]
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        m1 = cv2.inRange(hsv, (0, 110, 110), (10, 255, 255))
        m2 = cv2.inRange(hsv, (170, 110, 110), (180, 255, 255))
        red = cv2.bitwise_or(m1, m2)
        best = 0
        for y in range(0, red.shape[0], 2):
            idx = np.where(red[y] > 0)[0]
            if idx.size < int(0.3 * red.shape[1]):
                continue
            breaks = np.where(np.diff(idx) > 8)[0]
            for seg in np.split(idx, breaks + 1):
                if seg.size >= 2:
                    run = int(seg[-1] - seg[0] + 1)
                    if run > best:
                        best = run
        if best >= 0.45 * red.shape[1]:
            return True
    except Exception:
        pass
    return False


def wonder_stamina_hold(img: np.ndarray) -> int:
    """得卡挑战剩余挑战力（顶部胶囊内【实心】橙色心形数量）。

    2026-12-12 实机重标：胶囊结构是 [票券图标(时有时无)] + [圆饼=下一点充能进度]
    + 4 个心形轮廓。圆饼是「正在充能」的那一点，未满不算可用挑战力；只有填满的
    心形才算 1 点。旧实现把橙色连通域块数当数量，会把「票券图标」和「半满圆饼」
    也算进去（实机 0 点时报 1~2 点），导致误判可挑战。

    由于顶部胶囊会随状态增减图元、位置并不固定，这里只在图像足够干净时才给结论，
    否则返回 -1（未知）；调用方应以【确认面板的按钮状态】为权威判据
    （OK=可挑战 / 恢復=挑战力不足，见 wonder_confirm_panel）。
    """
    try:
        h, w = img.shape[:2]
        sx, sy = w / 720.0, h / 1280.0
        # 2026-12-13 游戏更新：顶部胶囊的实心图标由心形改为橙色票券
        # （实测 bw=32/bh=25/area≈507/fill≈0.63，旧上限 bw>28 会全部排除，
        # 于是首页读到 2 点、列表页读到 0 点并被前置门禁误跳过）。
        # ROI 同步上移/放宽，仍覆盖旧版心形区域。
        roi = img[int(90*sy):int(175*sy), int(180*sx):int(500*sx)]
        if roi.size == 0:
            return -1
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (8, 140, 140), (35, 255, 255))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2)))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        solid = 0
        for i in range(1, n):
            bw, bh, area = stats[i, cv2.CC_STAT_WIDTH], stats[i, cv2.CC_STAT_HEIGHT], \
                           stats[i, cv2.CC_STAT_AREA]
            if area < 150 or bw < 14 or bh < 12 or bw > 42 or bh > 32:
                continue
            fill = area / float(max(1, bw * bh))
            # 实心票券/心形：近方形且内部几乎填满；半满圆饼 fill≈0.2 仍被排除
            if fill >= 0.45 and abs(bw - bh) <= max(12, 0.6 * bh):
                solid += 1
        return min(solid, 5)
    except Exception:
        return -1


def wonder_confirm_panel(img: np.ndarray) -> str:
    """得卡「确认面板」的按钮状态（不消耗任何资源）。

    面板特征：每張卡牌的獲得機率皆為1/5 + 得卡挑戰 + 剩餘遊玩次數 + 右下按钮。
    右下按钮在体力足够时是蓝色 OK，不足时变成「恢復」并出现红字「挑戰力不足」——
    这是判断「能不能挑战」最可靠的图像依据（顶部胶囊会骗人）。

    返回 "ok"（可挑战）/ "insufficient"（挑战力不足）/ ""（不是确认面板）。
    """
    try:
        if match_template(img, "wonder_ok_button", threshold=0.60):
            return "ok"
        # 挑战力不足：面板上方那行红色警示（三角+红字）。实测该行红像素 ~1000，
        # 正常面板/列表页/恢复弹窗在此区域都是 0，是很干净的判据。
        h, w = img.shape[:2]
        sx, sy = w / 720.0, h / 1280.0
        roi = img[int(1000*sy):int(1060*sy), int(250*sx):int(500*sx)]
        if roi.size:
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            m1 = cv2.inRange(hsv, (0, 120, 120), (8, 255, 255))
            m2 = cv2.inRange(hsv, (172, 120, 120), (180, 255, 255))
            if cv2.countNonZero(cv2.bitwise_or(m1, m2)) > 250:
                return "insufficient"
        texts = [str(t.get("text", "")).replace(" ", "")
                 for t in ocr_texts(img) if t.get("score", 0) >= 0.42]
        if any(("挑戰力不足" in t or "挑战力不足" in t or "挑戟力不足" in t
                or "挑載力不足" in t) for t in texts):
            return "insufficient"
        # 面板文字在部分帧 OCR 不出来，此时靠「每張卡牌/剩餘玩」确认面板存在，
        # 按钮既不是 OK 也没有红字 → 多半是面板滑入动画中，返回未知交给调用方再取一帧
        if any(("每張卡牌" in t or "每张卡牌" in t or "獲得機率" in t
                or "获得机率" in t or "剩餘玩" in t or "剩余玩" in t) for t in texts):
            return ""
        return ""
    except Exception:
        return ""


def wonder_restore_dialog(img: np.ndarray) -> int:
    """挑战力恢复弹窗（「全部恢復所需的時間 / 恢復至N挑戰力」列表）。

    返回可用的恢复档位数（1~5，即「恢復至1..5」的行数）；不是该弹窗返回 0。
    """
    try:
        rows = 0
        for t in ocr_texts(img):
            if t.get("score", 0) < 0.42:
                continue
            txt = str(t.get("text", "")).replace(" ", "")
            if "恢復至" in txt or "恢复至" in txt or "自行設定" in txt or "自行设定" in txt:
                if "自行" not in txt:
                    rows += 1
        return min(rows, 5) if rows >= 1 else 0
    except Exception:
        return 0


def wonder_recommend_row(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """挑战力恢复弹窗里带绿色「推薦」标记的那一行，返回可点击坐标。

    用户 2026-12-12 要求：体力不足要恢复时，选右上角有绿色「推薦」的选项。
    OCR 找「推薦/推荐」的 y，映射到 wonder_restore_rows 中最接近的行；
    OCR 漏识时用右侧区域的绿色徽章像素兜底。
    """
    rows = config.anchor("wonder_restore_rows") or [[360, 663], [360, 782], [360, 900], [360, 1019]]

    def row_index(y):
        return min(range(len(rows)), key=lambda i: abs(int(rows[i][1]) - int(y)))

    # 「已恢復」的行不能选（第一行通常已恢复1点），记下来排除
    done = set()
    for t in ocr_texts(img):
        if t.get("score", 0) >= 0.35 and ("已恢復" in t["text"] or "已恢复" in t["text"]):
            done.add(row_index(t["cy"]))

    idx = None
    hit = ocr_find(img, "推薦", "推荐", min_score=0.35)
    if hit:
        idx = row_index(hit["cy"])
    else:
        # 兜底：右侧 x≈[560,700] 找青绿色徽章，取中心 y 对应的行
        try:
            h, w = img.shape[:2]
            hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
            mask = cv2.inRange(hsv, np.array([35, 90, 120]), np.array([100, 255, 255]))
            roi = mask[int(h*0.15):int(h*0.85), int(w*0.72):int(w*0.98)]
            n, lab, stats, _ = cv2.connectedComponentsWithStats(roi, 8)
            for i in range(1, n):
                bx, by, bw, bh, area = [int(stats[i, k]) for k in range(5)]
                if 20 <= bw <= 110 and 16 <= bh <= 60 and area >= 120:
                    cy = int(h*0.15) + by + bh // 2
                    idx = row_index(cy)
                    break
        except Exception:
            pass
    # 命中「已恢復」行则顺延到下一行
    if idx is not None and idx in done:
        idx = min(idx + 1, len(rows) - 1)
    if idx is None:
        # 最终兜底：第一个非「已恢復」行
        idx = next((i for i in range(len(rows)) if i not in done), 0)
    return int(rows[idx][0]), int(rows[idx][1])


def wonder_restored_dialog(img: np.ndarray) -> bool:
    """恢复体力后的「力量恢復了！」OK 提示弹窗（用户实机会卡在这里）。"""
    return bool(ocr_find(img, "力量恢復了", "力量恢复了", "恢復了！", "恢复了！",
                         min_score=0.4))


def wonder_click_continue_page(img: np.ndarray) -> bool:
    """GET!/挑戰結果等「點擊來繼續」页。

    全图 OCR 常读不到底部浅灰小字（实机只读出过「點擎來縫」），
    因此再裁底部区域放大 3 倍识别，命中「點擎/點擊」即算。
    """
    if ocr_find(img, "點擊來繼續", "点击来继续", "點擊繼續", "点击继续",
                "點擊來繼", "点击来继", "點擊來", "点击来", min_score=0.35):
        return True
    try:
        h, w = img.shape[:2]
        crop = img[int(h * 0.90):h, int(w * 0.15):int(w * 0.85)]
        big = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        return bool(ocr_find(big, "點擎", "點擊", "点击", "點击", min_score=0.3))
    except Exception:
        return False


def wonder_thanks_done_page(img: np.ndarray) -> bool:
    """得卡挑战完成页「謝謝！」+ 底部圆形 X（图像识别兜底）。

    实机 2026-12-12：该页文字很浅，OCR 只认出好友昵称「朋友」，漏掉「謝謝！」，
    导致结果流程误判成 other 后提前停止。这里用「下方大片白色面板 + 底部中央
    圆形 X」的图像特征识别，稳定且不受字体/语言影响。
    """
    try:
        if match_template(img, "wonder_ticket_button", 0.62) or has_bottom_nav(img):
            return False
        # 必须有「朋友/謝謝/送出交友邀」文字佐证（战斗详情页也有大彩色卡+底部X，
        # 但没有这些字）。2026-12-19 21:44 实机：好友昵称页 OCR 只读出昵称 +
        # 「送出交友邀」，浅灰「謝謝！」读不出，旧判据漏判 → _go_home 当未知页
        # 点画面中心无效、卡住后续任务。补入「送出交友邀/邀請」兜底。
        if not ocr_find(img, "朋友", "好友", "謝謝", "谢谢",
                        "送出交友", "交友邀", "交友邀请", "交友邀請", min_score=0.4):
            return False
        h, w = img.shape[:2]
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        white = ((hsv[:, :, 1] < 45) & (hsv[:, :, 2] > 230))
        if float(white[int(h * 0.35):].mean()) < 0.55:
            return False
        # 中部必须有圆形彩色头像（避免把「選擇擴充組」等白底+X 页误判成感谢页）
        avatar = cv2.inRange(hsv[int(h * 0.20):int(h * 0.48),
                                 int(w * 0.30):int(w * 0.70)],
                             np.array([0, 80, 80]), np.array([179, 255, 255]))
        n0, lab0, stats0, _ = cv2.connectedComponentsWithStats(avatar, 8)
        found_avatar = False
        for i in range(1, n0):
            bx, by, bw0, bh0, area0 = [int(stats0[i, k]) for k in range(5)]
            if (0.15 * w < bw0 < 0.45 * w and 0.78 < bw0 / max(1, bh0) < 1.25
                    and 0.015 * w * h < area0 < 0.08 * w * h):
                found_avatar = True
                break
        if not found_avatar:
            return False
        roi = cv2.cvtColor(img[int(h * 0.84):int(h * 0.99),
                               int(w * 0.35):int(w * 0.65)], cv2.COLOR_BGR2GRAY)
        _, th = cv2.threshold(roi, 180, 255, cv2.THRESH_BINARY_INV)
        n, lab, stats, _ = cv2.connectedComponentsWithStats(th, 8)
        for i in range(1, n):
            x, y, bw, bh, area = [int(stats[i, k]) for k in range(5)]
            if 20 <= bw <= 90 and 20 <= bh <= 90 and area >= 180 and \
                    abs((x + bw / 2) - roi.shape[1] / 2) < 25:
                return True
    except Exception:
        pass
    return False


def wonder_card_detail_page(img: np.ndarray) -> bool:
    """单卡详情页：点卡面误入（右上角「好想要！」+ 底部关闭 X）。

    得卡列表里点中卡面不会打开机会，而是这张卡的详情页——必须识别出来并退回，
    否则后续识别全错（实机 3 次点击有 2 次进了这里）。
    """
    try:
        if ocr_find(img, "好想要", "好想要！", "好想要!", min_score=0.5):
            return True
        return bool(ocr_find(img, "全國圖鑑", "全国图鉴", min_score=0.45)
                    and not match_template(img, "wonder_ok_button", 0.6))
    except Exception:
        return False


def _digit_by_geometry(mask: np.ndarray) -> int:
    """从已二值化的单数字掩膜(255=数字)用几何特征判 1/3/4。

    游戏字体(细长无衬线)实测宽高比：1≈0.35(窄竖线)、3≈0.55、4≈0.70(最宽)。
    2 与 3 宽度接近，几何无法可靠区分，交给内置数字 AI（见 wonder_offer_cost）。
    """
    ys, xs = np.where(mask > 0)
    if len(xs) < 12:
        return -1
    bw = xs.max() - xs.min() + 1
    bh = ys.max() - ys.min() + 1
    if bh < 10:
        return -1
    ratio = bw / bh
    area = len(xs)
    # 1: 很窄的竖线
    if ratio < 0.44:
        return 1
    # 4: 最宽,顶部开口有横杠,面积占比低
    if ratio >= 0.63:
        return 4
    # 3: 中等宽度
    return 3


def wonder_offer_cost(img: np.ndarray, y_logical: int = 963) -> int:
    """识别得卡机会底部"票券图标 + 数字"中的消耗数。

    体力数字直接反映稀有度（用户2026-12-12实测）：
      1 = 1钻；2 = 最高2钻（普通卡，非高星）；3 = 1星或4钻ex；4 = 2星。
    支持读到 1/2/3/4（旧版硬限 1~3 会漏掉 2钻和2星）。
    OCR 优先 → 内置数字 AI 区分 2/3/4 → 几何特征兜底。
    返回 1/2/3/4；无法识别返回 -1。
    """
    h, w = img.shape[:2]
    sx, sy = w / 720.0, h / 1280.0
    # 1) 整图 OCR：数字在消耗条附近时直接取
    try:
        cy = y_logical * sy
        for t in ocr_texts(img):
            if t.get("score", 0) < 0.5:
                continue
            if abs(t["cy"] - cy) < 55 and 250 * sx < t["cx"] < 470 * sx:
                txt = str(t["text"]).strip()
                # 必须是纯数字（排除"2/3"这类页数指示）
                if not _re.fullmatch(r"\d+", txt):
                    continue
                val = int(txt)
                if val in (1, 2, 3, 4):
                    return val
    except Exception:
        pass
    # 2) 内置数字 AI + 几何兜底：在消耗条内找票券图标右侧的深色数字。
    #    2 和 3 的宽度很接近，几何分不开，必须用已内置的数字 AI（不增加体积）。
    try:
        x1 = int(300 * sx); x2 = int(430 * sx)
        y1 = int((y_logical - 28) * sy); y2 = int((y_logical + 28) * sy)
        roi = img[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        if roi.size:
            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            _, th = cv2.threshold(gray, 130, 255, cv2.THRESH_BINARY_INV)
            # 连通域取最像数字的那一块(高10~40,宽3~30)
            nlab, lab, stats, _ = cv2.connectedComponentsWithStats(th, 8)
            try:
                from app import digit_ai as _ai
                ai_ready = _ai.is_ready()
            except Exception:
                _ai, ai_ready = None, False
            best = -1
            for i in range(1, nlab):
                bx, by, bw, bh, area = (int(stats[i, cv2.CC_STAT_LEFT]), int(stats[i, cv2.CC_STAT_TOP]),
                                        int(stats[i, cv2.CC_STAT_WIDTH]), int(stats[i, cv2.CC_STAT_HEIGHT]),
                                        int(stats[i, cv2.CC_STAT_AREA]))
                if 10 <= bh <= 40 and 3 <= bw <= 30 and area >= 12:
                    sub = (lab[by:by + bh, bx:bx + bw] == i).astype(np.uint8) * 255
                    ratio = bw / max(1, bh)
                    # AI 优先（能认 2）：高置信度直接采信；低置信度才用几何强特征校验
                    if ai_ready:
                        d, conf = _ai.recognize_digit(sub)
                        odd = (ratio < 0.44 and d != 1) or (ratio >= 0.63 and d != 4)
                        if d in (1, 2, 3, 4) and (conf >= 0.75 or (conf >= 0.5 and not odd)):
                            best = d
                            break
                    d = _digit_by_geometry(sub)
                    if d in (1, 3, 4):
                        best = d
                        break
            if best > 0:
                return best
    except Exception:
        pass
    # 3) 最后回退旧的 1/2 启发式（仅当读到 1 时可信）
    v = wonder_stamina_cost(img)
    return v if v == 1 else -1


# ---------- 得卡列表「组锚定 + 图像指纹比对」（2026-12-12 用户要求重做定位）----------
# 实机标定：每组机会顶部有一个倒计时胶囊（"01小时09分17秒"）。
# 胶囊中心 y ≈ 232 时，该组 5 张卡完整落在屏幕中央（卡片区 y≈367~1000），
# 也正是 anchors(wonder_card_slots / wonder_list_count_tags) 标定时的位置。
WONDER_GRID_TOP_OFF = 135.0    # 胶囊中心 → 卡片区上沿
WONDER_GRID_BOT_OFF = 700.0    # 胶囊中心 → 卡片区下沿（不含底部消耗条）


def wonder_countdown_capsules(img: np.ndarray) -> List[float]:
    """返回画面中各组顶部倒计时胶囊的中心 y（逻辑 720x1280 像素，升序）。

    胶囊文本形如 "01小时09分17秒" / "10小时54分"（OCR 常把前面的时钟图标读成 ?）。
    这是定位「一组机会在屏幕上的垂直位置」的可靠锚点：文字清晰、位置固定。
    """
    ys: List[float] = []
    h = img.shape[0]
    sy = h / 1280.0
    try:
        for t in ocr_texts(img):
            if t.get("score", 0) < 0.42:
                continue
            s = str(t.get("text", "")).replace(" ", "")
            if not any(c.isdigit() for c in s):
                continue
            # 组胶囊在左侧（头像上方），顶部「补充票券」倒计时在中间，须排除
            if float(t.get("cx", 0)) / (img.shape[1] / 720.0) > 260:
                continue
            if ("小时" in s or "小時" in s or "时" in s or "時" in s) and "分" in s:
                ys.append(float(t["cy"]) / sy)
    except Exception:
        pass
    return sorted(ys)


def wonder_group_patch(img: np.ndarray, capsule_cy: float) -> Optional[np.ndarray]:
    """按胶囊位置裁出该组卡片区（5 张卡的卡面），作为该组的「图像指纹」。"""
    h, w = img.shape[:2]
    sy, sx = h / 1280.0, w / 720.0
    y1 = int((capsule_cy + WONDER_GRID_TOP_OFF) * sy)
    y2 = int((capsule_cy + WONDER_GRID_BOT_OFF) * sy)
    x1, x2 = int(40 * sx), int(680 * sx)
    y1 = max(0, min(y1, h - 2))
    y2 = max(y1 + 8, min(y2, h))
    x2 = min(max(x1 + 8, x2), w)
    patch = img[y1:y2, x1:x2]
    return patch.copy() if patch.size else None


def wonder_patch_small(patch: np.ndarray, scale: float = 0.125) -> Optional[np.ndarray]:
    """指纹图 → 高斯模糊 + 降采样的灰度模板。

    为什么先模糊：卡面有动态全息/闪卡效果，逐像素比会抖动；模糊后同组实测
    0.996~0.999，异组最高 0.87（720x1280 实机 6 组统计），区分度足够。
    """
    if patch is None or patch.size == 0:
        return None
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
    gray = cv2.GaussianBlur(gray, (0, 0), 6)
    return cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)


def wonder_patch_sim(a: np.ndarray, b: np.ndarray) -> float:
    """两张同尺寸指纹图的相似度（1.0 完全相同）。用于判断是否同一组。"""
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return float(1.0 - d.mean() / 255.0)


def wonder_patch_locate(img: np.ndarray, patch_small: np.ndarray,
                        scale: float = 0.125) -> tuple:
    """在整屏里滑动匹配某组指纹，返回 (score, 卡片区上沿的逻辑 y)。

    模糊+降采样后做 TM_CCOEFF_NORMED：同组 ~0.99，异组 ≤0.87。
    返回的 y 可用于精确点卡（1/8 采样，精度约 ±8px，足够点中卡片）。
    """
    if img is None or patch_small is None or patch_small.size == 0:
        return 0.0, None
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    gray = cv2.GaussianBlur(gray, (0, 0), 6)
    gs = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    if patch_small.shape[0] >= gs.shape[0] or patch_small.shape[1] >= gs.shape[1]:
        return 0.0, None
    try:
        res = cv2.matchTemplate(gs, patch_small, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
    except cv2.error:
        return 0.0, None
    return float(max_val), float(max_loc[1]) / scale


def collect_templates_info() -> List[dict]:
    """列出已有模板，供 GUI 展示。"""
    out = []
    for p in sorted(TEMPLATES_DIR.glob("*.png")):
        img = cv2.imdecode(np.fromfile(str(p), dtype=np.uint8), cv2.IMREAD_COLOR)
        out.append({"name": p.stem, "file": p.name,
                    "width": int(img.shape[1]) if img is not None else 0,
                    "height": int(img.shape[0]) if img is not None else 0})
    return out


def give_badge_counts(img: np.ndarray) -> List[dict]:
    """识别选卡页每张卡片左下角「持有数量」角标（内置 AI，无模板）。

    流程：
      1) 颜色分割定位所有深灰圆角角标块（BGR≈[117,92,75]，约 98x31）；
      2) 块内白字交给内置 MLP 数字 AI（app.digit_ai）识别，支持 1~3 位任意数字；
      3) AI 不可用时回退到 RapidOCR 识别器（对两位数较准）；
      4) 置信度过低的结果丢弃。

    返回 [{'cx','cy','digit','score','x','y','w','h'}, ...]（像素坐标），
    digit 为整数（可能是两位数）。
    """
    out = []
    try:
        from app import digit_ai as _ai
        mask = cv2.inRange(img, np.array([95, 75, 60]), np.array([145, 118, 100]))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        blocks = []
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            area = cv2.contourArea(c)
            if 600 <= area <= 4000 and 20 <= h <= 48 and 60 <= w <= 140:
                # 角标是实心圆角块：轮廓几乎占满外接框（extent≈0.9）；
                # 纯文字块（如顶部搜索框的「5,034」）extent 很低，直接排除。
                extent = area / float(max(1, w * h))
                if extent < 0.55:
                    continue
                blocks.append((x, y, w, h))

        ai_ready = _ai.is_ready()
        # 绝不在主进程加载 RapidOCR/onnxruntime：与 PyQt5 运行库冲突会闪退。
        # AI 不可用时统一走 OCR 子进程的纯识别模式。
        for (x, y, bw, bh) in blocks:
            block = img[y:y + bh, x:x + bw]
            gray = cv2.cvtColor(block, cv2.COLOR_BGR2GRAY)
            value, score = None, 0.0
            if ai_ready:
                value, score, _digits = _ai.recognize_number(gray)
            if value is None or score < 0.6:
                # 兜底：放大后送 OCR 子进程的纯识别器（无检测）
                big = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
                big = cv2.copyMakeBorder(big, 30, 30, 30, 30,
                                         cv2.BORDER_CONSTANT, value=255)
                txt, rec_score = _recognize_via_daemon(big)
                digits = "".join(ch for ch in txt if ch.isdigit())
                if digits:
                    value, score = int(digits), max(score, rec_score)
            if value is not None and score >= 0.55:
                out.append({"cx": int(x + bw / 2), "cy": int(y + bh / 2),
                            "digit": int(value), "score": round(score, 3),
                            "x": int(x), "y": int(y), "w": int(bw), "h": int(bh)})
    except Exception:
        pass
    return out


def _logical_xy(it: dict, w: int, h: int) -> tuple:
    """把 OCR 像素坐标换算到 720x1280 逻辑坐标。"""
    return (int(it.get("cx", 0) * 720 / max(1, w)),
            int(it.get("cy", 0) * 1280 / max(1, h)))


def give_no_unlogged(img: np.ndarray) -> bool:
    """选卡页是否显示「沒有未登錄到圖鑑的卡牌（已完整收藏）」。"""
    return bool(ocr_find(img, "沒有未登錄", "没有未登录", "沒有未登缘", "没有未登缘",
                         "已完整收藏", "已完整收", "沒有未登", "没有未登", min_score=0.35))


def give_view_other_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """定位「查看其他擴充包」按钮（OCR，含漏字容错「查看其他充包」）。"""
    h, w = img.shape[:2]
    hit = ocr_find(img, "查看其他擴充包", "查看其他扩充包", "查看其他充包",
                   "查看其他擴充", "查看其他扩充", "查看其他", min_score=0.35)
    if hit:
        return _logical_xy(hit, w, h)
    return None


def give_confirm_dialog(img: np.ndarray) -> bool:
    """送卡确认弹窗：普通确认 或「僅剩的1張卡牌」警告。

    实机 OCR 会把「對方」读成「封方」、「僅剩」读成「懂剩」、
    「繼續」读成「继喘」，所以不能只靠精确短语：
    同时出现「取消 + OK」且含卡牌/分送/持有张数字样即判为送卡确认弹窗。
    """
    if ocr_find(img, "確定要送給對方", "确定要送给对方", "確定要送出", "确定要送出",
                "分送僅剩", "分送仅剩", "僅剩的", "仅剩的", "將分送", "将分送",
                "確定要繼續", "确定要继续", min_score=0.35):
        return True
    texts = [str(t.get("text", "")).replace(" ", "")
             for t in ocr_texts(img) if t.get("score", 0) >= 0.35]
    joined = "".join(texts)
    has_buttons = any("取消" in t for t in texts) and any("OK" in t or "Ok" in t for t in texts)
    has_card = any(k in joined for k in ("卡牌", "分送", "送出", "持有张数", "持有張數"))
    return bool(has_buttons and has_card)


def dialog_ok_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """通用「弹窗 确定/OK」按钮定位（720x1280 逻辑坐标），居中或偏右都行。

    实机标定（2026-12-12）：奖励「獲得道具」弹窗的 OK 是**居中**的青色胶囊
    （约 360,825），而分送确认弹窗的 OK 偏右（约 512,920）。
    `give_confirm_ok_point` 只认右半边，导致居中 OK 定位不到、按固定锚点点空。
    这里先 OCR「OK/確定/確認/确定」取最靠下的那个，再用青色胶囊色块中心兜底
    （画面下半部、宽高比 ≥1.8 的最大块，不限制左右）。
    """
    h, w = img.shape[:2]
    sx, sy = 720.0 / max(1, w), 1280.0 / max(1, h)
    best_txt = None
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.3:
            continue
        raw = str(it.get("text", "")).replace(" ", "").upper()
        t = "".join(ch for ch in raw if ch.isalnum())
        if t in ("OK", "0K", "OKOK", "確定", "确定", "確認", "确认"):
            y = int(it["cy"] * sy)
            if y > 500 and (best_txt is None or y > best_txt[1]):
                best_txt = (int(it["cx"] * sx), y)
    if best_txt:
        return best_txt
    try:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array([78, 80, 120]), np.array([115, 255, 255]))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best = None
        for c in cnts:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw < w * 0.12 or bh < h * 0.012:
                continue
            if bw / max(1, bh) < 1.8:
                continue
            if (y + bh / 2) < h * 0.55:
                continue
            if best is None or bw * bh > best[0]:
                best = (bw * bh, x, y, bw, bh)
        if best:
            _, x, y, bw, bh = best
            return int((x + bw / 2) * sx), int((y + bh / 2) * sy)
    except Exception:
        pass
    return None


def give_confirm_ok_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """定位送卡确认弹窗里的 OK 按钮（返回 720x1280 逻辑坐标）。

    主通道：青色胶囊按钮（OK 底色 BGR≈[245,217,79]，HSV H≈95）色块中心——
    色块中心就是按钮中心，比 OCR 文字中心更准；只认画面下半部偏右的那个，
    绝不会误点到左侧「取消」。兜底：OCR 读「OK」文字（兼容 0K/Ok 误识）。
    """
    h, w = img.shape[:2]
    sx, sy = 720.0 / max(1, w), 1280.0 / max(1, h)
    try:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array([85, 90, 150]), np.array([112, 255, 255]))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best = None
        for c in cnts:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw < w * 0.12 or bh < h * 0.015:
                continue
            if bw / max(1, bh) < 1.8:        # 胶囊按钮：宽扁
                continue
            if (y + bh / 2) < h * 0.45:      # 只要下半部
                continue
            if (x + bw / 2) < w * 0.5:       # 只要右侧（取消在左）
                continue
            if best is None or bw * bh > best[0]:
                best = (bw * bh, x, y, bw, bh)
        if best:
            _, x, y, bw, bh = best
            return int((x + bw / 2) * sx), int((y + bh / 2) * sy)
    except Exception:
        pass
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.3:
            continue
        t = str(it.get("text", "")).replace(" ", "").upper()
        t = "".join(ch for ch in t if ch.isalnum())
        if t in ("OK", "0K", "OKOK"):
            x, y = int(it["cx"] * sx), int(it["cy"] * sy)
            if y > 600:                      # 按钮在弹窗下半部
                return x, y
    return None


def give_friend_list_page(img: np.ndarray) -> bool:
    """是否停在「請選擇朋友」好友列表页。

    2026-12-12 实机：旧模板 give_friend_list（整行标题截图）在新版上匹配不到
    （实测最高 0.5x），改用 OCR：
      - 标题区（上部 25% 高度）出现「朋友 / 選擇朋 / 邀请朋」等字样，或
      - 画面右侧出现 ≥2 个「分送」按钮文字（列表独有的多按钮特征）。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return False
    btn_cnt = 0
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.35:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if not t:
            continue
        cy = it.get("cy", 0) / h
        if cy <= 0.25 and ("朋友" in t or "選朋友" in t or "选朋友" in t or
                           "選擇朋" in t or "选择朋" in t):
            return True
        if "分送" in t and len(t) <= 4 and it.get("cx", 0) > w * 0.60 and cy > 0.25:
            btn_cnt += 1
    return btn_cnt >= 2


_RECOGNIZER = None


def nickname_crop_text(img: np.ndarray, x: int, y: int, w: int, h: int) -> str:
    """对给定像素坐标的小块做纯识别器 OCR，返回文本（失败返回空串）。

    通过 OCR 子进程调用 text_recognizer（无检测），对小块放大 + 白边，
    多次缩放取置信度最高的结果。仅用于好友昵称这种单字/短串的兜底。
    2026-12-15：改为子进程执行，避免 onnxruntime 与 PyQt5 冲突闪退。
    """
    if w <= 0 or h <= 0:
        return ""
    crop = img[max(0, y):y + h, max(0, x):x + w]
    if crop.size == 0:
        return ""
    best = ("", 0.0)
    # 小块不能先裁边（12x19 的字符裁掉 3px 会被切没），放大后加白边即可
    for scale in (6, 8):
        big = cv2.resize(crop, None, fx=scale, fy=scale,
                         interpolation=cv2.INTER_CUBIC)
        big = cv2.copyMakeBorder(big, 30, 30, 30, 30,
                                 cv2.BORDER_CONSTANT, value=(255, 255, 255))
        txt, score = _recognize_via_daemon(big)
        if score > best[1]:
            best = (txt, score)
    return best[0]


def give_friend_list_rows(img: np.ndarray) -> List[dict]:
    """识别「請選擇朋友」页当前屏每一行好友（720x1280 逻辑坐标）。

    返回 [{'name','level','y','btn':(x,y),'given'}]，按 y 从上到下排序：
      - name  好友昵称（OCR，可能为空串；调用方可用模板兜底）
      - level Lv 文本（如 "Lv. 55"）
      - y     该行 Lv 文字中心 y
      - btn   该行右侧「分送」按钮中心；OCR 没读到按钮时按实测行高
              （Lv→按钮 ≈ +145）推算，x 取本屏按钮的常见 x
      - given 该好友今天已分送過卡牌（卡片被白色蒙层覆盖 + 灰胶囊
              「今天已分送過卡牌」），已送过的绝不再点，避免空点卡死。

    实机几何（720x1280）：行距≈245，Lv 文字 x≈273，昵称在 Lv 下方 ≈+37，
    「分送」按钮 x≈545（右侧），已分送的灰色小胶囊在 Lv 与按钮之间。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return []
    sx, sy = 720.0 / w, 1280.0 / h
    # 小图（用户截图/低分辨率投屏）先放大再 OCR，否则昵称这种小字基本读不出；
    # 实机 720x1280 截图时 up=1，不额外开销。
    up = 1
    src = img
    if w < 600:
        up = max(2, int(round(600.0 / max(1, w))))
        src = cv2.resize(img, None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC)
        sx, sy = 720.0 / (w * up), 1280.0 / (h * up)
    items = []
    for it in ocr_texts(src):
        sc = it.get("score", 0)
        if sc < 0.3:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if not t:
            continue
        try:
            x = int(float(it["cx"]) * sx)
            y = int(float(it["cy"]) * sy)
        except (KeyError, TypeError, ValueError):
            continue
        items.append({"t": t, "x": x, "y": y, "s": sc})

    def _is_lv(s: str) -> bool:
        k = s.lower().replace(".", "").replace(",", "").replace(" ", "")
        return k.startswith(("lv", "lx", "lν", "1v", "lу"))

    def _is_btn(s: str, x: int) -> bool:
        return ("分送" in s or "分远" in s) and len(s) <= 4 and x > 432

    def _is_badge(s: str) -> bool:
        return "已分送" in s or "已分远" in s or "已分选" in s or ("今天" in s and "卡牌" in s)

    lv_items = [i for i in items if _is_lv(i["t"])]
    btn_items = [i for i in items if _is_btn(i["t"], i["x"]) and not _is_badge(i["t"])]
    badges = [i for i in items if _is_badge(i["t"])]
    if not lv_items and not btn_items:
        return []

    btn_x = int(sum(b["x"] for b in btn_items) / len(btn_items)) if btn_items else 545
    rows: List[dict] = []
    for lv in lv_items:
        # 同一行可能有多个 Lv 误识（极少），按 y 就近去重
        if any(abs(r["y"] - lv["y"]) < 120 for r in rows):
            continue
        # 昵称：Lv 下方 15~80 逻辑像素、卡片中部偏左的那条文字
        names = [i for i in items
                 if 15 <= i["y"] - lv["y"] <= 80
                 and 140 <= i["x"] <= 520
                 and not _is_lv(i["t"]) and not _is_btn(i["t"], i["x"]) and not _is_badge(i["t"])
                 and "公開" not in i["t"] and "公开" not in i["t"] and "公司" not in i["t"]
                 and "公圍" not in i["t"] and "小時" not in i["t"] and "小时" not in i["t"]]
        names.sort(key=lambda i: (-i["s"], abs(i["y"] - lv["y"] - 37)))
        name = names[0]["t"] if names else ""

        # 2026-12-13：单字符昵称（如「6」）整图 OCR 检测器会漏读，name 为空。
        # 用颜色分割 + 连通域在昵称区逐个定位字符块，送纯识别器（无检测）兜底。
        # 只取昵称 x 区（排除左侧头像 x<205、右侧卡片纹理），按 x 拼接。
        if not name:
            # 用原图尺寸换算（sx/sy 在 up 分支被改写为放大图基准，不能直接用）
            rx, ry = w / 720.0, h / 1280.0
            yy0 = int(max(0, lv["y"] + 12) * ry)
            yy1 = int(min(1280, lv["y"] + 82) * ry)
            xx0 = int(205 * rx)
            xx1 = int(340 * rx)
            sub = img[yy0:yy1, xx0:xx1]
            if sub.size:
                gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
                m = cv2.inRange(gray, 0, 205)
                m = cv2.morphologyEx(m, cv2.MORPH_CLOSE,
                                     cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
                cnt, _, st, _ = cv2.connectedComponentsWithStats(m, 8)
                blocks = []
                for ci in range(1, cnt):
                    bx, by, bw, bh, area = st[ci]
                    if 25 <= area <= 600 and 5 <= bw <= 40 and 8 <= bh <= 40:
                        blocks.append((bx, by, bw, bh))
                blocks.sort(key=lambda b: b[0])
                parts = []
                for bx, by, bw, bh in blocks:
                    txt = nickname_crop_text(sub, bx, by, bw, bh)
                    txt = "".join(ch for ch in txt if ch.isalnum())
                    if txt and len(txt) <= 6:
                        parts.append(txt)
                name = "".join(parts)

        # 该行分送按钮：Lv 下方 60~260 逻辑像素内最近的「分送」文字
        cands = [b for b in btn_items if 60 <= b["y"] - lv["y"] <= 260]
        if cands:
            b = min(cands, key=lambda b: abs(b["y"] - lv["y"] - 145))
            btn = (b["x"], b["y"])
        else:
            btn = (btn_x, lv["y"] + 145)     # 实机行高推算
        rows.append({"name": name, "level": lv["t"], "y": lv["y"],
                     "btn": btn, "given": False})

    # 只有按钮、行首被裁掉一半的好友（滚到半行时常见）：补一行，名称留空
    for b in btn_items:
        if any(abs(b["y"] - r["btn"][1]) < 110 for r in rows):
            continue
        rows.append({"name": "", "level": "", "y": b["y"] - 145,
                     "btn": (b["x"], b["y"]), "given": False})

    # 已分送标记：灰胶囊位于 Lv 与按钮之间，就近归属该行
    for r in rows:
        mid = (r["y"] + r["btn"][1]) / 2.0
        if any(abs(b["y"] - mid) < 130 for b in badges):
            r["given"] = True
    rows.sort(key=lambda r: r["y"])
    return rows


def give_card_points(img: np.ndarray) -> List[dict]:
    """识别选卡页上每一张可见卡牌，返回 [{'x','y','digit','src'}]（720x1280 逻辑坐标）。

    目的是「看见卡就点卡」而不是按固定坐标点空白。两条通道并联：
      A) 卡牌左下角的「持有数量」角标（深灰圆角块 + 白字，复用 give_badge_counts）：
         角标一定贴在卡面上，正上方 1.8 个角标高度处必是卡图，顺带得到持有张数；
      B) 卡面彩色插画块（HSV 饱和度分割 + 尺寸/宽高比过滤）：截图缩放后角标常被
         压成一团糊字而识别不到，此时用彩色块证明「这里有卡」，点其下部卡面。
    两通道结果按距离合并去重（A 通道优先，带 digit），按「上→下、左→右」排序。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return []
    sx, sy = 720.0 / w, 1280.0 / h
    found: List[dict] = []
    # A) 数量角标
    for b in give_badge_counts(img):
        if b["cy"] * sy < 0.15 * 1280:       # 顶部搜索栏/标题区，绝不可能是卡牌角标
            continue
        digit = int(b["digit"])
        if digit > 99:                       # 三位以上基本是误连（如把卡面数字连读成 747）
            digit = -1                       # 位置仍可用于点击，持有数交给详情页 OCR
        found.append({"x": int(b["cx"] * sx),
                      "y": int(max(0, b["cy"] - b["h"] * 1.8) * sy),
                      "digit": digit, "src": "badge"})
    # B) 卡面彩色插画块
    try:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        sat, val = hsv[:, :, 1], hsv[:, :, 2]
        mask = ((sat > 55) & (val > 50)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        pieces = []
        for c in cnts:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw < w * 0.03 or bh < h * 0.03 or bh > h * 0.16:
                continue
            if y < h * 0.12:                  # 排除顶部标题/搜索栏
                continue
            pieces.append([x, y, bw, bh])
        # 行内合并：卡面插画常因低饱和区域被切成左右两块，先按「同一行、竖直重叠、
        # 水平几乎相接（间距 ≤2% 宽）」拼回整张卡；卡与卡之间有卡缝(≈3% 宽)，不会被合并。
        pieces.sort(key=lambda b: b[0])
        rows: List[list] = []
        for b in pieces:
            hit = None
            for m in rows:
                y_ov = min(m[1] + m[3], b[1] + b[3]) - max(m[1], b[1])
                gap = b[0] - (m[0] + m[2])
                if y_ov > 0.6 * min(m[3], b[3]) and gap <= max(6, w * 0.02):
                    hit = m
                    break
            if hit:
                x2 = max(hit[0] + hit[2], b[0] + b[2])
                y2 = max(hit[1] + hit[3], b[1] + b[3])
                hit[0], hit[1] = min(hit[0], b[0]), min(hit[1], b[1])
                hit[2], hit[3] = x2 - hit[0], y2 - hit[1]
            else:
                rows.append(list(b))
        for x, y, bw, bh in rows:
            if not (w * 0.09 <= bw <= w * 0.26):
                continue
            if not (h * 0.035 <= bh <= h * 0.14):
                continue
            ar = bw / max(1, bh)
            if not (0.9 <= ar <= 2.0):       # 整张卡插画≈1.4；MEGA 卡包 logo(≈2.2)/底部碎条 被排除
                continue
            found.append({"x": int((x + bw / 2) * sx),
                          "y": int((y + bh * 0.85) * sy),
                          "digit": -1, "src": "art"})
    except Exception:
        pass
    # 合并去重：同一张卡（角标 + 插画 / 插画被切碎）只保留一个点
    merged: List[dict] = []
    for it in sorted(found, key=lambda d: (d["digit"] < 0, d["y"])):
        same = next((m for m in merged
                     if abs(it["x"] - m["x"]) < 86 and abs(it["y"] - m["y"]) < 128), None)
        if same is None:
            merged.append(it)
            continue
        # 同一张卡：点击位置取「卡面彩色块」中心（更贴近卡牌中部，不会点出卡外），
        # 持有数取能读到数字的那一方（角标通道）。
        if it["src"] == "art":
            same["x"], same["y"] = it["x"], it["y"]
        if same["digit"] < 0 <= it["digit"]:
            same["digit"] = it["digit"]
    merged.sort(key=lambda d: (d["y"] // 160, d["x"]))
    # 只保留画面内、避开四边 UI 条（顶部标题/底部导航）的点
    merged = [d for d in merged
              if 0.04 * 720 <= d["x"] <= 0.96 * 720
              and 0.15 * 1280 <= d["y"] <= 0.95 * 1280]
    return merged


def home_task_button(img: np.ndarray) -> Optional[dict]:
    """首页右下角「任務」悬浮按钮：定位按钮并判断是否亮绿 / 挂红感叹号。

    返回 {'x', 'y', 'active', 'dot'}（720x1280 逻辑坐标）；按钮不可见返回 None。
    用户 2026-12-12：按钮亮绿色 = 有任务奖励可领，右上角红感叹号 = 有新任务/奖励。
    实机按钮为青色圆角块（HSV H≈87、S≈210、V≈195），无奖励时会变成暗灰。

    2026-12-12 事故：ROI 原为 (0.45w, 0.70h) 起的整块右下区域，社区页的青色
    「分送 / 交換」卡片、商店页的青色按钮都会命中，并被当成任务按钮点下去——
    活动任务因此在社区页反复点进分送说明页。现把 ROI 收紧到右下角悬浮按钮
    的实测范围（x≥0.68w、y≥0.80h，按钮中心实测 645,1131）。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None
    sx, sy = 720.0 / w, 1280.0 / h
    ox, oy = int(w * 0.68), int(h * 0.80)
    roi = img[oy:, ox:]
    if roi.size == 0:
        return None
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    # 2026-12-19 01:40 收紧：图鉴页青紫卡面(低饱和)与「繼續」白底蓝边胶囊会命中旧
    # 宽松阈值(H75-102/S≥100) → home_structure_guard 把图鉴页判首页。真任务按钮
    # 是高饱和青色实心块(实测 H≈87/S≈210/V≈195)，收紧 S≥170、H 82-96，并要求
    # 轮廓内青色实心占比足够高（排除空心胶囊/线稿卡面）。
    green = cv2.inRange(hsv, np.array([82, 170, 150]), np.array([96, 255, 255]))
    green = cv2.morphologyEx(green, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    cnts, _ = cv2.findContours(green, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cnts:
        x, y, bw, bh = cv2.boundingRect(c)
        if bw < w * 0.05 or bh < h * 0.02:
            continue
        if not (0.6 <= bw / max(1, bh) <= 1.9):
            continue
        # 实心度：轮廓包围盒内青色像素占比须 > 0.55，排除白底胶囊边框与稀疏卡面线稿
        box_mask = green[y:y + bh, x:x + bw]
        if box_mask.size == 0 or float(box_mask.mean()) < 0.55:
            continue
        # 位置锁定：按钮中心实测 (645,1131) 附近，排除 y>1200 的卡牌行与继续按钮
        cx, cy = (x + bw / 2 + ox) * sx, (y + bh / 2 + oy) * sy
        if not (560 <= cx <= 720 and 1040 <= cy <= 1190):
            continue
        if best is None or cv2.contourArea(c) > best[0]:
            best = (cv2.contourArea(c), x, y, bw, bh)
    if best is None:
        return None
    _, x, y, bw, bh = best
    # 红点/红感叹号：紧贴按钮右上角的小圆形红块
    dot = False
    r1 = cv2.inRange(hsv, np.array([0, 130, 130]), np.array([12, 255, 255]))
    r2 = cv2.inRange(hsv, np.array([168, 130, 130]), np.array([179, 255, 255]))
    red = cv2.bitwise_or(r1, r2)
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    rcnts, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for c in rcnts:
        rx, ry, rw, rh = cv2.boundingRect(c)
        # 红点被白「!」切成两半，实测合并后只有 22x12 左右，高度下限放到 8
        if not (8 <= rw <= max(30, w * 0.09) and 8 <= rh <= max(30, w * 0.09)):
            continue
        if not (0.5 <= rw / max(1, rh) <= 2.2):   # 红点被白「!」分成两半，合并后偏扁
            continue
        if abs((rx + rw / 2) - (x + bw)) < bw * 0.7 and abs((ry + rh / 2) - y) < bh * 1.3:
            dot = True
            break
    return {"x": int((x + bw / 2 + ox) * sx),
            "y": int((y + bh / 2 + oy) * sy),
            "active": True, "dot": dot}


def home_task_button_white(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """首页右下角「任務」按钮处于白色（未亮绿 = 无可领奖励）时，返回按钮图标中心。

    用户 2026-12-27：按钮没亮绿、是白色的时候没必要点进任务列表（进去也是逐个
    标签空跑一轮，每号浪费约 40 秒）。强调：亮绿由 `home_task_button` 识别
    （青色 HSV），本函数只认白色圆盘 + 深灰任务清单图标（模板
    `home_task_white`，取真实机 720x1280 截图 62x62 图标区）。
    两者实测互斥：19 张亮绿截图本模板最高分 0.427，15 张白色截图 0.884~1.0，
    546 张历史截图其余画面无 ≥0.72 命中。因此返回 None 时调用方应保留旧兜底
    （按钮被气泡遮挡/状态未知时仍按锚点尝试），绝不把未知态当成白色跳过。
    """
    hit = match_template(img, "home_task_white", 0.78)
    if not hit:
        return None
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None
    _, (cx, cy) = hit
    lx, ly = int(cx * 720 / w), int(cy * 1280 / h)
    # 按钮图标实测中心 (641,1110)；限制在悬浮按钮区域内，排除其它页面同形图标
    if not (600 <= lx <= 690 and 1060 <= ly <= 1160):
        return None
    return lx, ly


def quest_alert_marks(img: np.ndarray) -> List[Tuple[int, int]]:
    """任务一览页卡片右上角的红色感叹号（有新任务 / 有奖励可领）。

    返回 [(x, y)]（720x1280 逻辑坐标，感叹号中心），按上→下、左→右排序。
    判据：红色小块（H 0~12 或 168~179，S>120），面积 30~2500，
    宽高比 0.6~1.6，尺寸不超过画面 6%（排除卡面大红块）。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return []
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    r1 = cv2.inRange(hsv, np.array([0, 120, 120]), np.array([12, 255, 255]))
    r2 = cv2.inRange(hsv, np.array([168, 120, 120]), np.array([179, 255, 255]))
    red = cv2.bitwise_or(r1, r2)
    red = cv2.morphologyEx(red, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(red, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in cnts:
        x, y, bw, bh = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if not (30 <= area <= 2500):
            continue
        if not (0.5 <= bw / max(1, bh) <= 2.2):   # 红感叹号是偏扁的小胶囊
            continue
        if bw > w * 0.06 or bh > h * 0.045:
            continue
        lx, ly = int((x + bw / 2) * 720 / w), int((y + bh / 2) * 1280 / h)
        # 2026-12-23 用户指出：任务页右下角「主題收藏」按钮右上角的新内容红点
        # 也是红色感叹号，位于 x≥610 / y 1130~1235。它不是卡片奖励徽章，
        # 点它进不去「任务子页」，过去被 _claim_quest_alert_cards 当红点卡片
        # 反复空点（18:17:40 实机 [683,1166]），须由主题收藏专项流程处理。
        if lx >= 610 and 1130 <= ly <= 1235:
            continue
        out.append((lx, ly))
    out.sort(key=lambda p: (p[1] // 120, p[0]))
    return out


def theme_collection_badge(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """任务页右下角「主題收藏」按钮右上角的红感叹号（新内容/可领提示）。

    2026-12-23 用户实机截图（720x1280）：红点位于 (684,1174)，直径约 31px，
    白色「!」将其切成上下两半。它会让首页右下角「任務」按钮持续亮绿/挂红点，
    只要进入过一次主题收藏页即清除（无需领取）。返回红点中心逻辑坐标，
    没有红点返回 None。区域限定在按钮右上角，避免把标签栏红点(≈y1096)、
    卡片红感叹号(y<1000) 或底部其它红色元素算进来。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    r1 = cv2.inRange(hsv, np.array([160, 100, 110]), np.array([179, 255, 255]))
    r2 = cv2.inRange(hsv, np.array([0, 100, 110]), np.array([12, 255, 255]))
    red = cv2.bitwise_or(r1, r2)
    x0, x1 = int(610 * w / 720), w
    y0, y1 = int(1125 * h / 1280), min(h, int(1235 * h / 1280))
    roi = np.zeros_like(red)
    roi[y0:y1, x0:x1] = red[y0:y1, x0:x1]
    roi = cv2.morphologyEx(roi, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in cnts:
        x, y, bw, bh = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if area < 40:
            continue
        if not (0.45 <= bw / max(1, bh) <= 2.2):
            continue
        if bw > w * 0.09 or bh > h * 0.06:
            continue
        lx, ly = int((x + bw / 2) * 720 / w), int((y + bh / 2) * 1280 / h)
        if best is None or area > best[0]:
            best = (area, (lx, ly))
    return best[1] if best else None


def home_wonder_stamina(img: np.ndarray) -> Optional[int]:
    """首页「得卡挑戰」卡片上直接读挑战力（体力），不必先进得卡挑战页。

    2026-12-12 用户实机截图（720x1280）：卡片标题「得卡挑戰」正下方那条白色胶囊
    就是体力条，**显示方式与得卡页顶部胶囊完全一致**，所以用同一套判定：
      - 实心橙色图标 = 1 点可用挑战力（最多 5 个）；
      - 扇形饼图 = 正在充能，不算可用；
      - 浅色空心轮廓 = 没有；
      - 一个实心图标都没有（空白）= 0 点体力。
    实测：2 点体力时为两个 25x20 的橙色实心块 + 1 个 11x20 的扇形饼 + 2 个空心。

    流程：先确认在首页（防止把得卡列表页的「得卡挑戰」标题当成首页卡片）
    → OCR 找标题 → 取标题下方窄带（避开底部「09小時21分」倒计时）
    → 有「x/y」文字就直接用（兼容改版）→ 否则数实心橙色图标。
    读不到返回 None（调用方走原流程，不做误判）。
    """
    import re
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return None
    # 必须在首页：得卡列表页顶部同样写「得卡挑戰」，不设这道闸会把列表页读成 0
    try:
        if not (match_template(img, "home_banner", 0.7) or shop_entry_point(img)):
            return None
    except Exception:
        return None
    # 「得卡挑戰」四个字 OCR 常认错（实测「得卡挑戟」），只认「得卡」两字，
    # 并要求在画面下半部——得卡列表页的标题同样写「得卡挑戰」但在顶部。
    hit = None
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.35:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if "得卡" not in t and "得卞" not in t and "得カ" not in t:
            continue
        if not (0.55 * h <= float(it.get("cy", 0)) <= 0.92 * h):
            continue
        if hit is None or it.get("score", 0) > hit.get("score", 0):
            hit = it
    if not hit:
        return None
    cx, cy = _logical_xy(hit, w, h)
    kx, ky = w / 720.0, h / 1280.0
    x1 = max(0, int((cx - 190) * kx))
    x2 = min(w, int((cx + 190) * kx))
    y1 = max(0, int((cy + 12) * ky))
    y2 = min(h, int((cy + 78) * ky))
    if x2 - x1 < 20 or y2 - y1 < 8:
        return None
    roi = img[y1:y2, x1:x2]

    # A) 数字形式（部分版本会写 5/5）：放大 3 倍 OCR，只认 x/y，避免把倒计时当体力
    try:
        big = cv2.resize(roi, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        for it in ocr_texts(big):
            if it.get("score", 0) < 0.3:
                continue
            t = str(it.get("text", "")).replace(" ", "")
            m = re.search(r"(\d{1,3})\s*[/／]\s*(\d{1,3})", t)
            if m:
                return int(m.group(1))
    except Exception:
        pass

    # B) 图标形式：数「实心橙色」图标（与 wonder_stamina_hold 同一判据，按分辨率缩放）
    try:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (6, 100, 120), (38, 255, 255))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        # 实机 720 宽标定：实心图标 ≈25x20、area≈330；扇形饼 ≈11x20、area≈164。
        min_w, min_h = max(3.0, 18 * kx), max(3.0, 13 * ky)
        min_area = max(8.0, 200 * kx * ky)
        solid = 0
        for i in range(1, n):
            bw = float(stats[i, cv2.CC_STAT_WIDTH])
            bh = float(stats[i, cv2.CC_STAT_HEIGHT])
            area = float(stats[i, cv2.CC_STAT_AREA])
            if bw < min_w or bh < min_h or area < min_area:
                continue               # 扇形饼/零碎高光：尺寸不足
            if bw > 70 * kx or bh > 55 * ky:
                continue               # 卡片大图标/描边
            if area / max(1.0, bw * bh) < 0.45:
                continue               # 空心轮廓只剩一圈边
            if not (0.8 <= bw / max(1.0, bh) <= 2.4):
                continue               # 饼图又窄又高
            solid += 1
        return min(solid, 5) if solid >= 0 else 0
    except Exception:
        return None


def quest_tab_points(img: np.ndarray) -> List[dict]:
    """任务页底部标签栏（一覽 / 每日 / 社群週 / 特級…）的位置。

    实机 2026-12-12：标签栏是横向可滚动的，位置会随滚动变化（同一页不同时刻
    实测「每日」在 x≈359 或整条被滚出屏幕），所以只能用 OCR 动态定位，
    绝不能写死坐标。返回 [{'name','x','y'}]（720x1280 逻辑坐标，去重）。
    """
    h, w = img.shape[:2]
    out = []
    seen = set()
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.3:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        x, y = _logical_xy(it, w, h)
        # 2026-12-18：实机标签栏下移到逻辑 y≈1200~1270，旧上限 0.94*1280=1203
        # 会把整条标签栏排除（返回空）。放宽到 0.99，同时仍需排除更下方的系统导航。
        if not (0.80 * 1280 <= y <= 0.99 * 1280):
            continue
        name = None
        if "每日" in t:
            name = "每日"
        elif "社群" in t or "社區" in t:
            name = "社群週"
        elif "特級" in t or "特级" in t or "特別" in t or "特别" in t:
            name = "特級"
        elif "覽" in t or "览" in t or "覺" in t or "宽" in t:
            name = "一覽"
        else:
            # 通用兜底：新增分类标签（便利卡牌 / 30天禮物 / 主題特典卡…）。
            # 2026-12-18 实机修正：标签栏在【固定 y≈1096 那一行】(一覽/高級/每日)，
            # 而「主题收藏」等功能按钮在更下方 y≈1206，旧兜底 y≥1180 会把按钮
            # 误当标签（且它右侧的 ! 红点被当成标签红点 → 反复 tap 死循环）。
            # 故兜底严格限定在标签栏行 y≈1050~1140，并排除含「收藏」字样的按钮。
            if ("收藏" in t or "收藏" in t or "禮物盒" in t):
                continue
            # 2026-12-19 实机：活动详情页的任务行标题（「为牌组定戳卓熟」
            # 等 OCR 乱码）落在 y≈1050，被误当底部标签 → 点了进详情页 →
            # 标签栏消失 → 退回耗尽，真正的「主题特典卡」标签（更右侧）
            # 从未被处理。底部标签栏固定在 y≈1096 一行且是短词，收紧范围：
            # y≥1080 且中文≤5 字，排除任务卡片长标题。
            zh = sum(1 for ch in t if "\u4e00" <= ch <= "\u9fff")
            if 1080 <= y <= 1140 and 2 <= zh <= 5 and len(t) <= 6:
                name = t
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "x": int(x), "y": int(y)})
    out.sort(key=lambda d: d["x"])
    return out


def quest_tab_red_dots(img: np.ndarray) -> List[Tuple[int, int]]:
    """任务页底部标签栏里「带红点」的标签位置（720x1280 逻辑坐标）。

    用户 2026-12-18：进入任务页后默认停在一个可领标签，但底部标签栏左右两侧
    还有「便利卡牌 / 30天禮物 / 特級 / 主題特典卡」等分类，凡有奖励可领的标签
    右上角会挂一枚玫红小圆点（实机裁图 HSV≈(168,150,231)，RGB≈(232,95,151)）。
    旧逻辑只认四种固定标签名、且不检测红点，导致这些分类奖励全部漏领。

    判据：玫红/红小圆块（H 160~179 或 0~12，S≥100，V≥110），面积 12~900，
    接近正方（0.6~1.7），位于底部标签栏 y≈0.88~0.98h（排除上方卡片红感叹号）。
    返回每个红点所属标签的【点击中心】(x, y)（红点中心略下方、即标签文字区），
    按 x 排序去重。
    """
    h, w = img.shape[:2]
    if h <= 0 or w <= 0:
        return []
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    r1 = cv2.inRange(hsv, np.array([160, 100, 110]), np.array([179, 255, 255]))
    r2 = cv2.inRange(hsv, np.array([0, 100, 110]), np.array([12, 255, 255]))
    red = cv2.bitwise_or(r1, r2)
    # 只在【标签栏那一行】统计红点（逻辑 y≈1050~1140）。
    # 2026-12-18 实机修正：旧范围 y 1094~1274 会把右下角「主题收藏」按钮的
    # 红色感叹号(!) 也算进来，被上层当标签红点反复 tap → 死循环。
    # 真正的标签红点挂在「一覽/高級/每日」等标签右上角，均在 y≈1096 这一行。
    y0, y1 = int(h * 1040 / 1280), int(h * 1150 / 1280)
    mask = np.zeros_like(red)
    mask[y0:y1, :] = red[y0:y1, :]
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in cnts:
        x, y, bw, bh = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if not (10 <= area <= 900):
            continue
        if not (0.55 <= bw / max(1, bh) <= 1.8):
            continue
        if bw > w * 0.05 or bh > h * 0.035:
            continue
        lx = int((x + bw / 2) * 720 / w)
        ly = int((y + bh / 2) * 1280 / h)
        # 点击点取红点所在标签的中心偏下（标签文字区），确保命中标签切换
        out.append((lx, max(1180, ly + 20)))
    # 按 x 排序、合并相邻（同一标签可能被闭运算切成多块）
    out.sort()
    merged = []
    for pt in out:
        if merged and abs(pt[0] - merged[-1][0]) < 28:
            continue
        merged.append(pt)
    return merged


def claim_empty_hint(img: np.ndarray) -> str:
    """页面是否已经「没有可领的东西」——按实机文案判断，不靠模板。

    用户 2026-12-12 实机跑通后标定的真实文案：
      - 每日任务/任务子页领完：气泡显示「已獲得所有報酬。」；
      - 礼物盒领完：列表区域显示「沒有可領取的道具」。
    注意「已達成今天的每日任務」「已達成的任務：3」**不代表奖励领完**，
    它们在有可领奖励时也会显示，绝不能当空态（否则会直接跳过不领）。
    返回 "quest" / "giftbox" / ""（无空态文案）。
    """
    texts = []
    try:
        for it in ocr_texts(img):
            if it.get("score", 0) < 0.35:
                continue
            texts.append(str(it.get("text", "")).replace(" ", ""))
    except Exception:
        return ""
    joined = "".join(texts)
    # OCR 常漏字：实机把「已獲得所有報酬。」读成「已得所有酬」，
    # 所以用「所有 + 酬/報/报」组合判定，而不是要求完整四字。
    if ("沒有可領取" in joined or "没有可领取" in joined or
            ("可領取" in joined and "道具" in joined) or
            ("可领取" in joined and "道具" in joined)):
        return "giftbox"
    if "所有" in joined and ("酬" in joined or "報" in joined or "报" in joined):
        return "quest"
    return ""


def claim_row_points(img: np.ndarray) -> List[Tuple[int, int]]:
    """页面上每一行右侧的单个「領取」按钮（720x1280 逻辑坐标，上→下排序）。

    礼物盒行内「領取」、任務頁每行奖励的「領取」都是同一个样式，共用这一份识别。
    实机标定（2026-12-12）：
      - 礼物盒行内按钮 y≈331/553/775；任務頁在 y≈690/931；每日頁进度奖励在 y≈173；
      - 底部固定栏的「領取」「領取紀錄」在 y≈1097 必须排除；
      - 右上/右下「全部領取」由 _find_claim_all 单独处理，不在此列。
    """
    h, w = img.shape[:2]
    out = []
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.3:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if t not in ("領取", "领取", "領収", "領职"):
            continue
        x, y = _logical_xy(it, w, h)
        if not (0.10 * 1280 <= y <= 0.82 * 1280):
            continue
        out.append((int(x), int(y)))
    out.sort(key=lambda p: p[1])
    return out


# 旧名保留（礼物盒任务在用），语义完全相同
giftbox_row_claim_points = claim_row_points


def giftbox_page(img: np.ndarray, items=None) -> bool:
    """礼物盒主面板（含空态「沒有可領取的道具」+ 底部 X）。

    2026-12-19 00:18 事故：开包结束后停在这里，OCR「全部領取/領取」让它被
    `_act_on_quest_page_loose` 误判成任务页，`_go_home` 于是点画面中心无效。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(h.get("text", "")) for h in texts)
    if not any(k in joined for k in ("禮物盒", "礼物盒")):
        return False
    return any(k in joined for k in ("沒有可領取", "没有可领取", "全部領取",
                                      "全部领取", "領取紀錄", "领取纪录"))


def giftbox_thanks_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """礼物盒领取后若弹「向他說謝謝」，定位这个「謝謝」按钮。

    只在短文本「謝謝 / 谢谢 / 說謝謝 / 回送謝謝」时返回，
    排除礼物列表里的「在得卡挑戰收到『謝謝』了」这类描述文字。
    """
    h, w = img.shape[:2]
    for it in ocr_texts(img):
        if it.get("score", 0) < 0.3:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if "收到" in t or "了" in t:
            continue
        if t in ("謝謝", "谢谢", "感謝", "感谢", "說謝謝", "说谢谢",
                 "回送謝謝", "回送谢谢", "送出謝謝", "送出谢谢"):
            return _logical_xy(it, w, h)
    return None


def shop_entry_point(img: np.ndarray) -> Optional[Tuple[int, int]]:
    """主界面商店入口点：优先「可領取每日禮物」标签，其次「商店／兌換處」卡片。

    实机布局：标签在上、购物袋图标在中、名称在下；点标签下方图标区域最稳。
    """
    h, w = img.shape[:2]
    # 实机 OCR 繁简混读：「可领取每日禮物」；也有漏字成「可领取每日」的情况
    hit = ocr_find(img, "可領取每日", "可领取每日", "領取每日", "领取每日",
                   "每日禮物", "每日礼物", min_score=0.35)
    if hit:
        x, y = _logical_xy(hit, w, h)
        return int(x), int(min(1279, y + 80))
    hit = ocr_find(img, "商店／兌換處", "商店/兑换处", "商店／兑換處", "商店/兑換處",
                   "商店／兑换处", "商店／", "商店/", min_score=0.35)
    if hit:
        x, y = _logical_xy(hit, w, h)
        return int(x), int(max(0, y - 75))
    return None


# ============ 通用界面分类器（领奖 / 收尾等流程共用） ============
# 2026-12-18 用户反馈：领奖过程中会弹出其它任务窗口（典型为「冬日佳節 主題特典卡
# 活動」活动详情页），旧流程只认「獲得道具」奖励弹窗，把这种跳页误判成
# 「没点击上 / 出错」，随后从错误页面继续操作。这里用已有的离线 OCR 做统一分类，
# 一次识别服务所有流程，不引入任何外部模型（零积分、完全离线）。

SCREEN_REWARD_POPUP = "reward_popup"      # 「獲得道具」奖励弹窗
SCREEN_ACTIVITY = "activity_event"        # 活动详情页（冬日佳節 / 主题特典卡活动等）
SCREEN_QUEST_OVERVIEW = "quest_overview"  # 任务一览（网格卡片 + 主题收藏）
SCREEN_THEME_COLLECTION = "theme_collection"  # 主题收藏页（卡包主题任务卡片，底部返回箭头）
SCREEN_QUEST_DETAIL = "quest_detail"      # 任务详情弹窗（達成任務後開放 / 底部 X）
SCREEN_QUEST_CLAIM = "quest_claim"        # 任务详情-达成领取弹窗（底部「達成！」按钮）
SCREEN_QUEST_REWARD = "quest_reward"      # 主题任务奖励弹窗（Cx特别任务N + 奖励卡 + 底部 X）
SCREEN_PACK_REGISTER = "pack_register"    # 开包后图鉴登录引导页（向上輕滑卡牌…圖鑑中 / 右下 ▶）
SCREEN_QUEST_SUB = "quest_subpage"        # 任务子页（每日 / 社群週 / 特級）
SCREEN_GIFTBOX = "giftbox"                # 礼物盒
SCREEN_SHOP = "shop"                      # 商店 / 兌換處
SCREEN_WONDER = "wonder"                  # 得卡挑战
SCREEN_HOME = "game_home"                 # 游戏主界面
# 共通界面：跨流程出现、用界面固有特征判定，与「从哪个流程进入」无关
SCREEN_ERROR = "error_dialog"             # 网络错误弹窗（深色面板 + 错误码）
SCREEN_QUIT_CONFIRM = "quit_confirm"      # 「確定要關閉應用程式嗎？」退出确认
SCREEN_THANKS = "thanks_page"             # 感谢页（得卡挑战完成 / 送礼道谢）
SCREEN_CARD_DETAIL = "card_detail"        # 单卡详情 / 全國圖鑑页
SCREEN_GACHA_PACK = "gacha_pack"          # 每周特别包开包确认弹窗
SCREEN_NOTICE = "notice"                  # 公告 / 通知模态页
SCREEN_COLLECTION = "collection_milestone"  # 图鉴收集里程碑（終身獲得 N 張 達成！）
SCREEN_PACK_SLIDE = "pack_slide"          # 卡包「橫向滑動來開封」滑动开包页
SCREEN_PACK_CARD_REVEAL = "pack_card_reveal"  # 开包过程中的单卡展示页（HP/身高/體重）
SCREEN_PACK_COLLECTION = "pack_collection"  # 开包后的图鉴收集进度页（N/M + 三位编号网格 + 繼續）
SCREEN_LOADING = "loading"                # 加载中 / 转圈过渡页（含底部导航）
SCREEN_BATTLE_HOME = "battle_home"        # 对战首页（與他人對戰 / 單人對戰）
SCREEN_BATTLE_MENU = "battle_menu"        # 单人对战入口菜单（隨機/分級）
SCREEN_BATTLE_LIST = "battle_list"        # 单人对战（随机/分级）关卡列表
SCREEN_BATTLE_DETAIL = "battle_detail"    # 对战详情页（开始对战按钮）
SCREEN_BATTLE_ACTIVE = "battle_active"    # 对战进行中（棋盘 / 手牌 / 先攻后攻）
SCREEN_BATTLE_CARD_POPUP = "battle_card_popup"  # 对战中点开卡牌看的详情弹窗（非投降！）
SCREEN_BATTLE_OVERLAY = "battle_overlay"  # 对战内菜单（投降 / 設定 / 對戰紀錄）
SCREEN_SURRENDER_CONFIRM = "surrender_confirm"  # 「確定要投降嗎？」
SCREEN_BATTLE_RESULT = "battle_result"    # 对战结算页（胜/败/NEXT）
SCREEN_BATTLE_SUGGESTION = "battle_suggestion"  # 战后推荐牌组弹窗
SCREEN_DECK_LIST = "deck_list"            # 他人的牌组 / 热门牌组排名
SCREEN_BATTLE_VERSUS = "battle_versus"    # 與他人對戰 模式选择页（活動/私人/隨機/級別）
SCREEN_BATTLE_MULTI = "battle_multi"      # 多人对战模式页（活動對戰賽 / 隨機對戰賽，含「對戰！」）
SCREEN_MATCH_ERROR = "match_error"        # 多人对战连接失败弹窗（「無法於時間內成功連線…視為敗戰」）
SCREEN_DIALOG = "dialog"                  # 通用弹窗（宽松兜底，须在流程层之后判）
SCREEN_UNKNOWN = "unknown"                # 未知

# 與他人對戰页三张模式卡（模板只截「图标+标签」，不含底部「活動舉辦中」角标，
# 因此活动结束/无角标时依然命中；三张卡互相区分，不会把私人/隨機/活動搞混）。
_MULTI_TILE_TEMPLATES = (
    ("event", "battle_multi_event"),
    ("private", "battle_multi_private"),
    ("random", "battle_multi_random"),
)


def multi_versus_tiles(img: np.ndarray, threshold: float = 0.78) -> dict:
    """识别「與他人對戰」页上的模式卡：返回 {mode: (score, (cx, cy))}。

    只认模板完整的图标+文字区域（位置可变，全屏搜索），不依赖固定坐标。
    """
    out = {}
    for mode, name in _MULTI_TILE_TEMPLATES:
        hit = match_template(img, name, threshold)
        if hit:
            out[mode] = hit
    return out

# 活动详情页标题特征。OCR 实测简繁混用（「冬日佳節」+「主题特典卡活動」同时出现），
# 且「任務」常被误识为「任努」，故判据只用标题前半段，避免依赖易错的整串。
_ACT_TITLE_KW = (
    "冬日佳節", "冬日佳节", "冬日", "佳節", "佳节",
    "主題特典卡活動", "主题特典卡活动", "特典卡活動", "特典卡活动", "主题特典卡", "主題特典卡",
    "社群週任", "社群周任", "活动任务", "活動任務",
)


def activity_event_page(img: np.ndarray, items: Optional[list] = None) -> bool:
    """是否为活动 / 任务详情页（领奖点击后最常跳到的「意外窗口」）。

    判据：命中活动标题关键词，且必须同时具备【强详情特征】之一——
    「已達成的任」进度横幅 / 「全部領取」按钮 / 底部「一覽」返回键。
    不采用「任務/收藏/交換」这类宽泛词：首页活动入口卡片也带「冬日」等字样
    与任务预览，用宽泛词会把首页误判成详情页（首页误伤会让领奖流程提前退出）。

    实机 OCR 会把「任務」误识成「任努」，故用「已達成的任」前缀匹配。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    title = any(k in joined for k in _ACT_TITLE_KW)
    if not title:
        return False
    # 奖励弹窗叠在活动页上时 OCR 会同时读到活动标题与「已達成」等字，
    # 排除之：真正的「任務達成！」奖励弹窗必须由 _daily_reward_popup 处理，
    # 误判成活动详情页会点底部 X（落在弹窗外空白）导致弹窗不关、奖励漏领。
    if any(k in joined for k in ("任務達成", "任务达成", "任务達成", "任務达成",
                                 "獲得道具", "获得道具", "道具已被",
                                 "已被發送到禮物盒", "已被发送到礼物盒", "发送至禮物盒",
                                 "發送至禮物盒")):
        return False
    # 强详情特征：这三样首页入口卡片不会出现，出现即可确认已进入详情页
    strong = ("已達成的任", "已达成的任", "已達成", "已达成",
              "全部領取", "全部领取", "一覽", "一览")
    return any(k in joined for k in strong)


def theme_collection_page(img: np.ndarray, items: Optional[list] = None) -> bool:
    """主题收藏页：卡包主题任务卡片列表（C2特別任務等）+ 底部返回箭头。

    2026-12-19 22:00 实机：领奖后误入此页，旧逻辑判成 quest_overview，
    _go_home 点底部 X(360,1210) 落空（该页退出键是底部中央的圆形返回箭头），
    且被开包网格判据短暂误命中 → _drive_pack_open 空转 120 秒。
    判据用该页特有的「主题收藏 + 查看詳情 + Cx特別任務」组合，不与
    任务一览（一覽/每日标签栏）混淆。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    if not any(k in joined for k in ("主题收藏", "主題收藏")):
        return False
    # 2026-12-23 实机：主题收藏页会把当前主题轮换（超級崛起 / A4b 高級擴充包ex 等），
    # 旧判据要求「查看詳情 + Cx特別任務」，换主题后 OCR 只有「主題收藏 + 超級崛起
    # + 查看情 + 收藏1張…卡牌」，判 False → 分类成 quest_overview/activity_event，
    # 导致进入红点清理流程后认不出主题页而放弃。页顶大标题「主題收藏」(y≈83/1280)
    # 是该页独有特征（任务页只在右下角按钮出现该词，y≈1205；查看詳情弹窗标题
    # 在 y≈446），故补充：顶部区域出现「主題收藏」即判定为主题收藏页。
    h = img.shape[0] if img is not None else 1280
    for it in texts:
        t = str(it.get("text", "")).replace(" ", "")
        if ("主题收藏" in t or "主題收藏" in t) and float(it.get("cy", 9999)) < 0.25 * h:
            return True
    # OCR 容错：查看詳情 → 查看鲜情/鲜情/詳情/鲜情，且「詳/鲜/鲜」混用
    # 「查看詳情」OCR 变体极多：查看情 / 查看鲜情 / 查看祥情 / 查看鲜情。
    # 用「查看」+ 后续「情/详情」松散匹配，靠主题收藏标题 + theme_task 双重限定防误伤。
    detail = ("查看" in joined and any(k in joined for k in ("情", "詳情", "详情"))) or \
        any(k in joined for k in ("鲜情", "鮮情", "查看详惜"))
    theme_task = any(k in joined for k in ("特別任", "特别任", "特任", "C2", "C1", "C3"))
    return detail and theme_task


def quest_detail_popup(img: np.ndarray, items: Optional[list] = None) -> bool:
    """任务详情弹窗（可达成的主题任务 / 锁定任务）：「達成任務後開放」+ 底部 X。

    2026-12-19 22:00 实机：点主题收藏页任务卡片进此弹窗，OCR 只读到
    「任務詳情 / 達成任務後開放 / 達成C2特別任務1～3」，旧判 unknown →
    _go_home 点画面中心落在卡图上无效，卡住。退出键是底部圆形 X。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    # 「任務」OCR 常读成「任务/任情」，「後」读成「俊」，「開放」读成「開放」
    locked = any(k in joined for k in ("任務後開放", "任务後開放", "任務後開放",
                                       "任务俊開放", "達成任務俊", "達成任务俊",
                                       "任務後開", "任务俊開"))
    title = any(k in joined for k in ("任務詳情", "任务详情", "任务祥情", "任務祥情",
                                      "任务祥", "任務祥", "任务情", "任務情"))
    theme_task = any(k in joined for k in ("特別任務", "特别任务", "特别任", "C2", "C1", "C3"))
    return (locked or title) and theme_task


def quest_claim_button_point(img: np.ndarray,
                             items: Optional[list] = None) -> Optional[Tuple[int, int]]:
    """定位「任務詳情」弹窗底部的青色「達成！」领取按钮（720x1280 逻辑坐标）。

    2026-12-21 00:01 实机：任务页点行内「領取」先弹「任務詳情（對戰N次 n/n 報酬
    達成！）」确认窗，点「達成！」才会发奖并弹「任務達成！」奖励弹窗。
    该按钮与奖励弹窗的 OK 不同：位于画面最底部（cy≈0.80h），OCR 文本是「達成！」。
    这里只认底部区域（y≥0.68h）：奖励弹窗的「任務達成！」横幅在 0.34h，
    OK 在 0.645h，绝不会被误当成它。
    """
    h, w = img.shape[:2]
    sx, sy = 720.0 / max(1, w), 1280.0 / max(1, h)
    texts = items if items is not None else ocr_texts(img)
    best = None
    for it in texts:
        if float(it.get("score", 0)) < 0.4:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if "達成" not in t and "达成" not in t:
            continue
        if any(k in t for k in ("任務達成", "任务达成", "任務达成", "任务達成")):
            continue
        cy = int(it.get("cy", 0))
        if cy < h * 0.68:
            continue
        if best is None or cy > best[1]:
            best = (int(it.get("cx", 0)), cy)
    if best:
        return int(best[0] * sx), int(best[1] * sy)
    # 兜底：底部区域正中央的青色胶囊按钮（必须是居中大按钮，宽 25%~55% 屏宽）。
    # 2026-12-21 防误伤：任务列表页的「全部領取」按钮虽也是青色，但偏右
    # (cx≈617/720) 且被 CLOSE 拆成 145x28 的小块；限定居中+尺寸后不会命中。
    try:
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, np.array([78, 80, 120]), np.array([115, 255, 255]))
        m[:int(h * 0.68), :] = 0
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        box = None
        for c in cnts:
            x, y, bw, bh = cv2.boundingRect(c)
            if bw < w * 0.25 or bw > w * 0.55 or bh < h * 0.035 or bh > h * 0.10:
                continue
            if bw / max(1, bh) < 1.8:
                continue
            cx = x + bw / 2
            if not (w * 0.40 <= cx <= w * 0.60):
                continue
            if box is None or bw * bh > box[0]:
                box = (bw * bh, x, y, bw, bh)
        if box:
            _, x, y, bw, bh = box
            return int((x + bw / 2) * sx), int((y + bh / 2) * sy)
    except Exception:
        pass
    return None


def quest_claim_popup(img: np.ndarray, items: Optional[list] = None) -> bool:
    """是否为「任務詳情」达成确认弹窗（底部「達成！」按钮，可领取）。

    实机 OCR：标题常读成「任务祥情」/「任務詳情」，正文「對戰3次 / 3/3 / 報酬 /
    12」，按钮「達成！」(355,1024)。必须与「達成任務後開放」的锁定弹窗区分：
    锁定弹窗没有底部「達成！」按钮，且含「開放 / 購買 / 護照」等词。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if float(it.get("score", 0)) >= 0.4)
    if any(k in joined for k in ("後開放", "后开放", "後開", "后开", "購買", "购买",
                                 "護照", "护照", "解鎖", "解锁", "達成任務俊", "达成任务俊")):
        return False
    # 标题是必要条件：任务列表/活动页的进度数字 + 「已獲得所有報酬」不能混入。
    # 实机 OCR：「任務詳情」常读成「任务祥情 / 任务详情 / 任務情」，收全变体。
    title = any(k in joined for k in ("任務詳情", "任务详情", "任务祥情", "任務祥情",
                                      "任务祥", "任務祥", "任务情", "任務情"))
    if not title:
        return False
    progress = bool(_re.search(r"\d+\s*/\s*\d+", joined))
    reward_kw = any(k in joined for k in ("報酬", "报酬"))
    if not quest_claim_button_point(img, texts):
        return False
    # 最稳证据：底部 OCR 直接读到「達成！」按钮（非「任務達成」横幅）；读不到时
    # 才用「居中青色胶囊 + 进度/報酬」兜底，避免普通任务页误判。
    btn_text = any(
        ("達成" in str(it.get("text", "")).replace(" ", "")
         or "达成" in str(it.get("text", "")).replace(" ", ""))
        and not any(k in str(it.get("text", "")) for k in ("任務達成", "任务达成", "任務达成", "任务達成"))
        and int(it.get("cy", 0)) >= img.shape[0] * 0.68
        for it in texts if float(it.get("score", 0)) >= 0.4
    )
    return btn_text or (progress and reward_kw)


def reward_popup_ok(img: np.ndarray,
                    items: Optional[list] = None) -> Optional[Tuple[int, int]]:
    """识别奖励弹窗（「獲得道具」/「任務達成！」），返回 OK 按钮中心；否则 None。

    2026-12-21 00:01 事故：任务页「全部領取」/ 行内确认「達成！」后弹出的
    「任務達成！」奖励弹窗**没有**「道具已被發送至禮物盒」正文（那是另一种
    活动任务弹窗），且 OCR 把横幅读成「任達成！」（漏「務」字）。旧判据
    要求正文 → 永远漏判，奖励弹窗不关、奖励不领。
    新判据：标题（獲得道具/任務達成，模板+OCR 容错）+ 青蓝 OK 按钮共现；
    先排除「任務詳情（達成！）」确认弹窗，避免把确认按钮当 OK。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if float(it.get("score", 0)) >= 0.4)
    if quest_claim_popup(img, texts):
        return None
    title = (match_template(img, "giftbox_reward_dialog", 0.62) is not None
             or match_template(img, "quest_reward_banner", 0.70) is not None
             or any(k in joined for k in ("獲得道具", "获得道具",
                                          "任務達成", "任务达成", "任務达成", "任务達成",
                                          "任達成", "任达成")))
    if not title:
        return None
    m = match_template(img, "wonder_ok_button", 0.62)
    if m:
        return int(m[1][0]), int(m[1][1])
    ok = dialog_ok_point(img)
    if ok:
        h, w = img.shape[:2]
        ox, oy = int(ok[0] * w / 720.0), int(ok[1] * h / 1280.0)
        roi = img[max(0, oy - 30):min(h, oy + 30), max(0, ox - 90):min(w, ox + 90)]
        if roi.size:
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            cyan = cv2.inRange(hsv, (80, 90, 120), (115, 255, 255))
            if cv2.countNonZero(cyan) >= 300:
                return ok
    return None


def theme_task_reward_popup(img: np.ndarray, items: Optional[list] = None) -> bool:
    """主题任务奖励弹窗：「C2特别任务N / 起始海灘 + 報酬 + 奖励卡牌 + 底部 X」。

    2026-12-19 22:10 实机死循环根因：单卡详情点 X 后回到此弹窗（显示任务奖励
    卡「腕力 HP70 / 皮卡丘 HP60」等），OCR 读到 12 个数字触发
    battle_in_progress 数字兜底(len>=5) → 误判 battle_active → 走投降落空 →
    退回单卡详情 → 闭环。此弹窗与「達成任務後開放」锁定弹窗不同（那个是未达成
    提示，无奖励卡），退出键同是底部圆形 X。

    判据：无底部导航（模态弹窗）+ 主题任务标题（C2特别任务N）+ 进度条分数
    （5/7）+ 奖励卡 HP 数字。四者共现，普通任务列表/对战均不满足。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    if has_bottom_nav(img):
        return False
    # 主题任务标题：C2特别任务2 / C2特別任務2（OCR 常掉字成「C2特别任2」）
    if not _re.search(r"C\d(特别|特別)(任务|任務|任)", joined):
        return False
    # 进度条分数 x/y（如 5/7），模态奖励弹窗特有
    if not _re.search(r"\d+/\d+", joined):
        return False
    # 奖励卡 HP 数字（HP60/HP70 等）
    if not _re.search(r"HP\s*\d{1,4}", joined, _re.I):
        return False
    return True


# 图鉴里程碑页：「終身獲得 N 張 達成！」+ TIPS 面板（用户 2026-12-18 实机：100 张图鉴达成）
# OCR 实测会把「終身獲得」读成「终身瘦得」，「達成」读成「達成！」，故用容错前缀。
_COLLECTION_BADGE_KW = ("終身獲得", "终身获得", "终身瘦得", "終身瘦得", "终身获得", "終身獲得")
_COLLECTION_DONE_KW = ("達成", "达成")


def collection_milestone_page(img: np.ndarray, items: Optional[list] = None) -> bool:
    """是否为图鉴收集里程碑庆祝页（「終身獲得 N 張 達成！」+ TIPS 科普面板）。

    实机 2026-12-18：获得 100 张图鉴时弹出。底部「點擊來繼續」是极浅灰字，
    全图与裁剪放大 OCR 都读不到，因此**不依赖底部文字**，改用上半屏三重特征：
      1) 「終身獲得」胶囊标签（OCR 常误读成「终身瘦得」，用容错词）
      2) 「達成」字样
      3) 中部「TIPS」面板标题
    三者共现即可确认；普通卡列表 / 卡牌详情页不会同时出现这三个词。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    if not any(k in joined for k in _COLLECTION_BADGE_KW):
        return False
    if not any(k in joined for k in _COLLECTION_DONE_KW):
        return False
    return "TIPS" in joined or "tips" in joined.lower()


def pack_card_reveal_page(img: np.ndarray, items=None) -> bool:
    """开包过程中的单卡展示页（非卡包滑动页）。

    2026-12-19 00:23 真机：开包长按跳过后出现「輕飄飄 HP60 / 全國圖鑑 NO.0592 /
    身高 / 體重 / 弱點 / 撤退」的大卡展示，背景浅蓝 + 紫色卡面，颜色特征与
    滑动开封页完全相同；若不硬排除会被当成 slide 反复横划并卡住。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts)
    if not _re.search(r"HP\s*\d{1,4}", joined, _re.I):
        return False
    # 2026-12-20 23:29 精度修正：胜利/战败结算大卡页与开包单卡展示页的 OCR 字段
    # 完全相同（HP+身高/體重/全國圖鑑），必须用图像特征排除，否则被误判成开包页。
    if match_template(img, "battle_result_win_big", 0.72) or _battle_result_sparkle_bg(img):
        return False
    card_kw = ("全國圖鑑", "全国图鉴", "全国圆罐", "身高", "體重", "体重",
               "弱點", "弱点", "撤退")
    return sum(1 for k in card_kw if k in joined) >= 2


def pack_register_page(img: np.ndarray, items: Optional[list] = None) -> bool:
    """开包后「向上輕滑卡牌，即可將卡牌登錄至圖鑑中」引导页。

    2026-12-19 22:16 事故：领奖收尾回首页时停在此页（竞技场卡「起始平原」，
    无 HP/身高/體重字段）→ pack_card_reveal_page 不命中 → classify=unknown →
    _go_home 点画面中心推进，8 轮耗尽回首页失败。正确操作：右下角 ▶ 跳过，
    即 _drive_pack_open 的 register 状态。这里只做识别，动作交给开包流程。

    判据：顶部引导词「向上輕滑/登錄至圖鑑/登至圖」（OCR 容错「登至圖中/圖鑑中」）。
    与 pack_card_reveal_page 互补（那个靠 HP 字段，这个靠引导词）。

    2026-12-25 18:55 事故修复：旧版用 `has_bottom_nav(img)` 排除本页，但实机
    （皮卡丘 ex 登录引导）右下角 ▶ 与卡面底部元素会误命中假底部导航，导致本页
    被判 `dialog`，_go_home 每 2-3 秒点 (316,1138) 共 60+ 次空转约 4 分钟，
    随后 MuMu 实例崩溃。与 pack_collection_grid_page 同理，图鉴系页面不能用
    has_bottom_nav 排除；引导词本身已具唯一性，命中即判本页。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    guide = any(k in joined for k in ("向上輕滑", "向上轻滑", "登錄至圖", "登录至图",
                                      "登至圖", "登至图", "圖鑑中", "图鉴中",
                                      "輕滑卡牌", "轻滑卡牌"))
    return guide


def _battle_result_sparkle_bg(img: np.ndarray) -> bool:
    """对战结算大卡页独有的「顶部亮白星芒背景」图像特征（不依赖 OCR/模板）。

    实测（720x1280 真机样本）顶部 30% 纯白亮斑(V>235,S<25)占比：
      - 勝利大卡页 0.163~0.176（3 张）
      - 得卡卡详情 0.055~0.098
      - 开包单卡展示页 0.025
    得卡卡详情底部是白色折叠抽屉（底部 10% 纯白占比≈0.47），据此再排除。
    """
    try:
        h, w = img.shape[:2]
        top = cv2.cvtColor(img[:int(h * 0.30)], cv2.COLOR_BGR2HSV)
        white = float(((top[:, :, 2] > 235) & (top[:, :, 1] < 25)).mean())
        bot = cv2.cvtColor(img[int(h * 0.90):], cv2.COLOR_BGR2HSV)
        bot_white = float(((bot[:, :, 2] > 235) & (bot[:, :, 1] < 35)).mean())
        return white >= 0.12 and bot_white < 0.25
    except Exception:
        return False


def battle_result_card_page(img: np.ndarray, items=None) -> bool:
    """对战结算后的「勝利！/戰敗 + 大卡牌展示」页（2026-12-20 23:29 事故重写）。

    旧判据两个致命缺陷：
      1) 要求 `not has_bottom_nav`，但该页底部「點擊來繼續」浅灰字在亮底上
         让 has_bottom_nav 误报 True → 整个判据永远落空；
      2) 只靠「HP+身高/體重」OCR 字段，与 pack_card_reveal_page 完全重叠，
         同一帧两个函数都命中，旧顺序让「开包单卡展示页」抢走 → _go_home
         误走 _drive_pack_open 空转 70 步（23:32 日志「开包交互步数达上限」）。

    新判据用图像特征做区分（与 OCR 无关，不受浅灰提示字/艺术字漏读影响）：
      A. 艺术字模板 battle_result_win_big（勝利！）——42 张真机胜利大卡页
         匹配 ≥0.867、其余 320 张留档全部 ≤0.333，区分度极大；
      B. 亮白星芒背景 `_battle_result_sparkle_bg`（见其注释）；
      C. OCR 直接命中 勝利/敗北/戰敗/點擊來繼續。
    硬排除：开包流程特征（右下▶跳过三角 / 向上輕滑文字 / 開封結果）、
    得卡卡详情（好想要 / 底部白抽屉）、开包白药丸「繼續」。
    """
    texts = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in texts
                     if it.get("score", 0) >= 0.4)
    # ① 开包流程硬排除（真开包单卡页有右下角 ▶ 跳过或引导文案）
    if match_template(img, "pack_skip_triangle", 0.65):
        return False
    if any(k in joined for k in ("向上輕滑", "向上轻滑", "登錄至圖", "登录至图",
                                 "登錄至", "开封结果", "開封結果")):
        return False
    # ② 得卡卡详情硬排除（右上「好想要」或底部白抽屉）
    if "好想要" in joined:
        return False
    # ③ 强正证据 1：勝利！艺术字模板（唯一、区分度极大）
    if match_template(img, "battle_result_win_big", 0.72):
        return True
    # ④ 强正证据 2：星芒背景特征
    sparkle = _battle_result_sparkle_bg(img)
    # ⑤ OCR 直接证据（勝利/敗北/底部提示）
    ocr_strong = any(k in joined for k in (
        "勝利", "胜利", "敗北", "败北", "戰敗", "战败",
        "點擊來繼續", "点击来继续", "點擊來继續", "点击来继续"))
    if not (sparkle or ocr_strong):
        return False
    # ⑥ 确认是大卡展示页：HP 数字 + 至少 1 个卡牌属性字段（OCR 容错变体）
    has_hp = bool(_re.search(r"HP\s*\d{1,4}", joined, _re.I) or
                  _re.search(r"\d{1,4}\s*HP", joined, _re.I))
    if not has_hp:
        return False
    fields = ("全國圖鑑", "全国图鉴", "全国国罐", "全国圆罐", "全国固篷",
              "全國國鑑", "全国国鉴", "身高", "體重", "体重", "醴重",
              "弱點", "弱点", "弱贴", "撤退", "撒退", "NO.")
    if not any(k in joined for k in fields):
        return False
    # ⑦ 开包流程白药丸「繼續」排除
    if match_template(img, "pack_continue", 0.72):
        return False
    return True


def pack_slide_open_page(img: np.ndarray) -> bool:
    """「橫向滑動來開封」开包滑动页（图像特征判定，不依赖浅灰提示字 OCR）。

    实机 2026-12-18：礼物盒领取后跳到卡包开封页，顶部「橫向滑動來開封」是
    极浅灰字，缩略图与全图 OCR 都读不出（实测读成「美问滑助来常封」），
    旧判据全落空 → _pack_open_state 判 other → _drive_giftbox_packs 直接 break
    （日志「开包 0 包」），后续任务全在错误页面执行。

    改用界面固有图像特征，两个条件同时满足才判定，避免误伤卡包详情页/首页：
      1) 卡包中部有一条亮绿色横条（y≈0.51h，横向跨度 ≥ 0.25 屏宽）
      2) 上半屏是大面积浅蓝渐变背景（覆盖 > 50%）
    卡包详情页背景是实拍卡图、首页是三卡包横幅，都不会同时满足这两条。

    2026-12-18 补充护栏：对战结算展示卡牌页同样有「卡面绿 + 浅蓝底」，会被上面
    两条误命中（实测 18:11 误点「查看牌組」后卡死）。这里用 OCR 关键词直接排除，
    由于所有开包流程入口都调用本函数，护栏放在函数内部可一次覆盖全部调用点。

    2026-12-19 补充：紫色动画帧与首页三卡包横幅颜色相近。首页有底部导航与
    Lv./得卡挑战结构，开封页没有；先用这两个结构特征硬排除，避免首页误判。
    """
    try:
        _t = ocr_texts(img)
        _joined = "".join(str(it.get("text", "")).replace(" ", "") for it in _t
                          if it.get("score", 0) >= 0.4)
    except Exception:
        _t, _joined = [], ""
    # 2026-12-19 00:50 真机（用户指出「每个卡包都不一样」）：黄色皮卡丘卡包的
    # 顶部提示「橫向滑動來開封」OCR 稳定可读，却被 has_bottom_nav 误判成首页
    # 硬排除（卡包封面底部深色线稿被当成导航图标）→ 判 unknown → 开包 0 包卡死。
    # 提示文案是**所有卡包通用**的稳定特征（与配色/封面无关），命中即判定，
    # 且必须在首页/导航护栏之前，避免卡包封面图案误触发那些护栏。
    # 必须用「完整短语」：旧判据含「滑動來/滑动来」宽泛子串，首页活动横幅文案
    # 「滑動來切換活動」也会命中 → 首页被判开封页。完整短语既覆盖所有卡包配色，
    # 又不会误伤横幅。正则同时兼容繁简/異體与 OCR 常见掉字。
    _SWIPE_RE = _re.compile(r"(?:橫向|横向)?滑[動动](?:來|来)(?:開封|开封|開|开)")
    if _SWIPE_RE.search(_joined):
        return True
    # 单卡展示页（HP + 圖鑑字段）优先级高于颜色兜底，避免大卡被当滑动页横划。
    if pack_card_reveal_page(img, _t):
        return False
    # 2026-12-19 00:57 首页误判主因：旧判据只用 home_screen_ocr（三词组合），
    # OCR 把「新商品登場」读错后失效 → 首页三卡包横幅落入下面的颜色兜底被判开封页。
    # 改用结构护栏（底部导航+任务按钮/横幅模板，或 home_screen_ocr），前置到颜色兜底前。
    if home_structure_guard(img, _t):
        return False
    try:
        # 2026-12-19 00:40 真机：任务子页（初級/高級任務）顶部有紫色渐变横幅，
        # 与开封页紫色动画帧颜色特征相同；任务页无底部导航、非首页，绕过了上面
        # 两道护栏，被本函数误判成 pack_slide → _go_home 误走开包流程卡住。
        # 任务页独有词（已達成的任/主題收藏/全部領取 + 任務标题）可硬排除，
        # 真正的开封页只有「橫向滑動來開封」浅灰字，不会出现这些词。
        _quest_strong = any(k in _joined for k in (
            "已達成的任", "已达成的任", "已達成", "已达成",
            "主題收藏", "主题收藏", "全部領取", "全部领取"))
        _quest_title = any(k in _joined for k in (
            "初級任務", "初级任务", "高級任務", "高级任务",
            "每日任務", "每日任务", "任務一覽", "任务一览",
            "社群週任", "特级任务", "特級任務"))
        if _quest_strong and _quest_title:
            return False
        if any(k in _joined for k in ("勝利", "胜利", "敗北", "败北", "戰敗", "战败")) and \
                any(k in _joined for k in ("對手的卡牌", "对手的卡牌", "查看牌組", "查看牌组",
                                           "表現亮眼", "表现亮眼", "對戰紀錄", "对战纪录")):
            return False
    except Exception:
        pass
    h, w = img.shape[:2]
    b, g, r = cv2.split(img)
    gi, ri, bi = g.astype(int), r.astype(int), b.astype(int)
    # 1) 亮绿色横条：y in [0.44h, 0.60h] 找一行绿色像素跨度 >= 0.25w
    for y in range(int(h * 0.44), int(h * 0.60)):
        # 开封动画横条先是紫色/洋红，约 2 秒后变亮绿；两种都必须认。
        # 紫色帧 BGR≈(255,80,127)：B 显著高于 G，R 也高于 G；
        # 绿色帧 BGR≈(110,255,100)：G 显著高于 B/R。
        green = ((gi[y] > ri[y] + 18) & (gi[y] > bi[y] + 8) & (g[y] > 125))
        purple = ((bi[y] > gi[y] + 40) & (ri[y] > gi[y] + 10) &
                  (b[y] > 180) & (r[y] > 80))
        for mask in (green, purple):
            if int(mask.sum()) < w * 0.25:
                continue
            # 2) 上半屏浅蓝渐变背景覆盖 > 90%
            # 2026-12-19 00:57：阈值 0.5 会让首页三卡包横幅(light≈0.70)误判开封页。
            # 644 张真机样本实测：15 张真开封页 light≈0.995，首页≤0.741，对战详情≤0.875；
            # 取 0.90 对真开封页零漏判、对首页/对战/关卡详情误判清零，且留 0.095 余量。
            up = slice(0, int(h * 0.44))
            light = ((bi[up] > ri[up] + 8) & (b[up] > 165) & (g[up] > 155))
            if float(light.mean()) > 0.90:
                return True
    return False


def loading_screen(img: np.ndarray) -> bool:
    """是否为「浅蓝底 + 中央绿色转圈」的加载 / 过场页。

    2026-12-18 对战流程事故：第一场结束后进入该过场页，OCR 只读到导航图标
    「8-8」，旧分类器判 unknown，_go_home 又点画面中心，12 秒后等待「对战详情页」
    超时。该页没有文字特征，必须用图像特征判定：
      1) 全屏有成片亮绿或黄色像素，且包围盒很小（宽/高 < 0.15 屏）
         （实机转圈位置不固定：16:50 中央黄色、16:57 中央绿色、17:25 右下角绿色）
      2) 背景整体为低方差浅蓝：上部 88% 画面浅蓝像素占比 > 85%，BGR 标准差 < 15
         （2026-12-18 重跑事故：对战列表卡片里有黄/绿卡图，旧局部判据误判成加载页）
    """
    try:
        h, w = img.shape[:2]
        up = img[:int(h * 0.88)]
        if float(up.std()) > 15:
            return False
        ub, ug, ur = [up[:, :, i].astype(int) for i in range(3)]
        pale = ((ub > 200) & (ub > ur + 5) & (ug > 190))
        if float(pale.mean()) < 0.85:
            return False
        b, g, r = cv2.split(img)
        x1, x2, y1, y2 = 0, w, 0, h
        roi_b, roi_g, roi_r = b[y1:y2, x1:x2], g[y1:y2, x1:x2], r[y1:y2, x1:x2]
        gi, ri, bi = roi_g.astype(int), roi_r.astype(int), roi_b.astype(int)
        green = (gi > ri + 25) & (gi > bi + 10) & (roi_g > 140)
        yellow = (ri > bi + 40) & (gi > bi + 30) & (roi_r > 170) & (roi_g > 140)
        mask = green | yellow
        ys, xs = np.where(mask)
        if len(xs) < 80:
            # 17:27 实机出现「无转圈、纯浅蓝底 + 底部导航」的空白过场页，
            # 同样只能等待，不能点画面；全局低方差浅蓝即可确认。
            # 2026-12-19 00:57：首页被误判加载页，需在 return True 前硬排除首页结构。
            if home_structure_guard(img):
                return False
            return True
        if (xs.max() - xs.min()) >= w * 0.15 or (ys.max() - ys.min()) >= h * 0.15:
            return False
        bg = img[int(h * 0.05):int(h * 0.30), int(w * 0.05):int(w * 0.30)]
        return bool((bg[:, :, 0].mean() > bg[:, :, 2].mean() + 5)
                    and (bg[:, :, 0].mean() > 200))
    except Exception:
        return False


def classify_screen(img: np.ndarray, items: Optional[list] = None) -> dict:
    """一次 OCR 判定当前游戏界面类型，供领奖 / 收尾等流程复用。

    判据顺序（先共通后流程、先严格后宽松）：
      共通层（界面固有特征，与流程无关）：
        0. 无文字转圈加载页 → 1. 奖励弹窗 → 2. 网络错误 → 3. 退出确认
        → 4. 感谢页 → 5. 单卡详情/图鉴 → 5b. 图鉴里程碑达成
        → 5c. 卡包滑动开包页 → 6. 每周特别包确认 → 7. 公告
      流程层：
        8. 活动详情 → 9. 任务一览 → 10. 任务子页 → 11. 游戏首页（必须先于商店关键词）
        → 12. 得卡/礼物盒/商店 → 12b. 对战结算/详情/列表
      兜底：13. 通用弹窗（宽松判据，必须在流程层之后，否则活动页蓝色
                「全部領取」按钮会被误判成弹窗）→ 14. 未知

    返回 {'kind', 'desc', 'texts', 'back_point', 'ocr'}：
      - texts     本次 OCR 的拼接文本，供调用方复用，避免重复识别
      - back_point  安全的退出 / 返回点（720x1280 逻辑坐标）；无则 None
      - ocr        OCR 文本项列表，供调用方复用
    """
    ocr = items if items is not None else ocr_texts(img)
    joined = "".join(str(it.get("text", "")).replace(" ", "") for it in ocr
                     if it.get("score", 0) >= 0.4)
    base = {"kind": SCREEN_UNKNOWN, "desc": "未知界面", "texts": joined,
            "back_point": None, "ocr": ocr}

    def done(kind, desc, back=None):
        base.update(kind=kind, desc=desc, back_point=back)
        return base

    # ===== 共通层：跨流程界面，用各自成熟的专用函数判定，与入口流程无关 =====
    # 首页结构判据提前算好，但短路判定放在所有模态弹窗之后（见流程层前），
    # 避免奖励弹窗/礼物盒面板叠在首页上时抢先被判成首页而漏处理。
    _home_now = home_structure_guard(img, ocr)

    # 0) 加载 / 过场页：没有可用文字，图像特征优先；否则会被判 unknown 并盲点画面
    if loading_screen(img):
        return done(SCREEN_LOADING, "加载中 / 转圈过渡页")

    # 1) 奖励弹窗：标题横幅 + OK 按钮（与任务领取同一套判据，见 reward_popup_ok）
    #    2026-12-21：新增「任務達成！」无正文变体；必须在得卡 OK 模板之前判，
    #    否则被 SCREEN_WONDER 抢走导致奖励弹窗不关、奖励不领。
    _rpop = reward_popup_ok(img, ocr)
    if _rpop:
        return done(SCREEN_REWARD_POPUP, "奖励弹窗（獲得道具/任務達成）", _rpop)
    # 1a) 任务详情确认弹窗（底部青色「達成！」按钮，可领取）：单独分类，
    #     不落入 unknown / 得卡/说明页；back_point 就是「達成！」领取按钮。
    _qclaim = quest_claim_button_point(img, ocr)
    if _qclaim and quest_claim_popup(img, ocr):
        return done(SCREEN_QUEST_CLAIM, "任务详情-达成领取弹窗（達成！按钮）", _qclaim)

    # 1b) 礼物盒面板：底部 X 才是关闭键，任务页判据会把「全部領取」误认成任务
    if giftbox_page(img, ocr):
        x = tuple(config.anchor("giftbox_close") or [360, 1210])
        return done(SCREEN_GIFTBOX, "礼物盒面板（底部 X 关闭）", x)

    # 2) 网络错误弹窗：颜色 + 关键词 + 错误码格式，最严格
    if looks_like_error_dialog(img):
        retry = error_retry_point(img) or tuple(config.anchor("dialog_retry") or [360, 1090])
        return done(SCREEN_ERROR, "网络错误弹窗", (int(retry[0]), int(retry[1])))

    # 2b) 多人对战连接失败弹窗（深色面板 + 「無法於時間內成功連線…本次對戰視為敗戰」+ OK）。
    #     实机 OCR：「無法於時間内成功連線，」「因此结束。」「本次視為·」「OK」。
    #     它不是网络错误（不能点重试/回标题），唯一正确动作是点 OK 返回模式页。
    if (any(k in joined for k in ("無法於時間", "无法于时间", "成功連線", "成功连线",
                                  "本次視為", "本次视为", "因此结束", "因此結束"))
            and "ok" in joined.lower()):
        ok_pt = None
        for it in ocr:
            if str(it.get("text", "")).strip().upper() == "OK" and it.get("score", 0) >= 0.4:
                ok_pt = (int(it.get("cx", 360)), int(it.get("cy", 896)))
                break
        if ok_pt is None:
            ok_pt = (360, 896)
        return done(SCREEN_MATCH_ERROR, "多人对战连接失败弹窗（视为败战）", ok_pt)

    # 2) 退出确认弹窗：识别后 back_point 指向「取消」，避免误触真的退出游戏
    if looks_like_quit_dialog(img):
        cancel = quit_dialog_cancel_point(img)
        return done(SCREEN_QUIT_CONFIRM, "退出确认弹窗（取消键）", (int(cancel[0]), int(cancel[1])))

    # 3) 感谢页：得卡挑战完成页（图像特征，文字浅时 OCR 也能兜底）
    if wonder_thanks_done_page(img):
        x = tuple(config.anchor("wonder_thanks_x") or [360, 1200])
        return done(SCREEN_THANKS, "感谢页（得卡挑战完成）", (int(x[0]), int(x[1])))
    # 礼物盒道谢弹窗：命中「謝謝」短文本按钮
    gift_thanks = giftbox_thanks_point(img)
    if gift_thanks:
        return done(SCREEN_THANKS, "感谢页（礼物盒道谢）", (int(gift_thanks[0]), int(gift_thanks[1])))

    # 3d) 对战结算大卡展示页（勝利！/戰敗 艺术字 + 大卡 + 星芒背景）：
    #     必须先于单卡详情与开包单卡页——OCR 可能把卡面「全國圖鑑」读出来
    #     让 wonder_card_detail_page 误命中，或与 pack_card_reveal 字段重叠。
    if battle_result_card_page(img, ocr):
        cont = tuple(config.anchor("battle_result_continue") or [360, 1210])
        return done(SCREEN_BATTLE_RESULT, "对战结算大卡展示页（勝利/戰敗）", cont)

    # 4) 单卡详情 / 圖鑑页：点卡面误入，需识别并退回
    if wonder_card_detail_page(img):
        x = tuple(config.anchor("wonder_close_x") or [360, 1210])
        return done(SCREEN_CARD_DETAIL, "单卡详情 / 全國圖鑑页", (int(x[0]), int(x[1])))

    # 4b) 图鉴收集里程碑页：底部极浅「點擊來繼續」OCR 读不到，用上半屏三重特征判定；
    #     back_point 指向底部继续区（点任意处继续）
    if collection_milestone_page(img, ocr):
        cont = tuple(config.anchor("wonder_get_continue") or [360, 1210])
        return done(SCREEN_COLLECTION, "图鉴里程碑达成（終身獲得 N 張）", (int(cont[0]), int(cont[1])))

    # 4c) 对战结算卡片页：卡牌插画（亮绿）+ 浅蓝背景会误命中 pack_slide 图像判据，
    #     且底部「點擊來繼續」极浅 OCR 读不到。必须用「勝利/敗北 + 对手卡牌/查看牌組」
    #     提前判定为结算页，否则 _go_home 会把「查看牌組」按钮当画面中心盲点（
    #     2026-12-18 18:11 事故：误入单卡详情后卡住）。
    if (battle_result_page_hit(img) or
            any(k in joined for k in ("勝利", "胜利", "敗北", "败北", "戰敗", "战败"))) and \
            any(k in joined for k in ("對手的卡牌", "对手的卡牌", "查看牌組", "查看牌组",
                                      "表現亮眼", "表现亮眼", "對戰紀錄", "对战纪录",
                                      "對戰課題", "对战课题", "對題", "课题", "課題",
                                      "點擊來繼續", "点击来继续")):
        cont = tuple(config.anchor("battle_result_continue") or [360, 1210])
        return done(SCREEN_BATTLE_RESULT, "对战结算页（对手卡牌 / 查看牌組 / 對戰課題）", cont)

    # 5a) 开包后图鉴登录引导页（向上輕滑…圖鑑中）：竞技场/训练家卡无 HP 字段，
    #     pack_card_reveal_page 不命中 → 旧判 unknown 点中心卡住（22:16 事故）。
    #     back_point 指向右下角 ▶，交给开包流程 register 状态处理。
    if pack_register_page(img, ocr):
        sk = tuple(config.anchor("pack_skip_button") or [640, 1210])
        return done(SCREEN_PACK_REGISTER, "图鉴登录引导页（右下 ▶ 跳过）", sk)

    # 5b) 开包中的单卡展示页：颜色近似滑动页，但 OCR 有 HP + 卡牌图鉴字段。
    if pack_card_reveal_page(img, ocr):
        sk = tuple(config.anchor("pack_skip_button") or [640, 1210])
        return done(SCREEN_PACK_CARD_REVEAL, "开包单卡展示页", sk)

    # 5c) 卡包滑动开包页：浅灰提示字 OCR 读不出，用亮绿横条 + 浅蓝背景判定；
    #     这是开包流程中的正常中间态，back_point 指向卡包上半部（滑动区），
    #     供流程层确认「确实在开包页」而非当作需要关闭的意外窗口。
    if pack_slide_open_page(img):
        return done(SCREEN_PACK_SLIDE, "卡包滑动开包页（橫向滑動來開封）", (360, 700))

    # 5) 每周特别包开包确认弹窗：back_point 指向「OK」去抽
    if looks_like_weekly_pack_dialog(img):
        ok = weekly_pack_ok_point(img) or tuple(config.anchor("dialog_ok") or [360, 825])
        return done(SCREEN_GACHA_PACK, "每周特别包开包确认", (int(ok[0]), int(ok[1])))

    # 6) 公告 / 通知模态页：底部圆形 X 关闭
    if looks_like_notice(img):
        close = tuple(config.anchor("notice_close_x") or [360, 1145])
        return done(SCREEN_NOTICE, "公告 / 通知页", (int(close[0]), int(close[1])))

    # 6a) 开包图鉴收集进度页（2026-12-19 01:40 事故）：N/M 计数 + 三位编号网格。
    #     必须先于首页短路——否则卡牌网格误命中任务按钮/假导航被判成首页，
    #     _drive_pack_open 入口直接返回、开包流程空转卡死。对所有卡包通用。
    if pack_collection_grid_page(img, ocr):
        cont = tuple(config.anchor("pack_collection_continue") or [360, 1145])
        return done(SCREEN_PACK_COLLECTION, "图鉴收集进度页（N/M + 卡牌网格）", cont)

    # 6b) 首页结构强短路（2026-12-19 00:57 事故）：放在所有模态弹窗之后，
    #     避免弹窗叠在首页上时漏处理；又先于 pack_slide/battle 等易误判分支，
    #     保证「明明是首页」不再落入开包流程空划。得卡挑战页须排除，避免把
    #     每日礼物误点进得卡挑战（历史事故）。
    _wonder_now = match_template(img, "wonder_ticket_button", 0.62) or \
        match_template(img, "wonder_ok_button", 0.7)
    if _home_now and not _wonder_now:
        return done(SCREEN_HOME, "游戏主界面")

    # ===== 流程层：依赖具体流程的界面 =====

    # 7a) 任务详情弹窗（達成任務後開放 / 底部圆形 X）：2026-12-19 22:00 实机，
    #     点主题收藏页任务卡片进入，旧判 unknown → 点画面中心落在卡图上无效卡住。
    #     退出键是底部圆形 X，与活动详情页同位置。
    if quest_detail_popup(img, ocr):
        x = tuple(config.anchor("giftbox_close") or [360, 1210])
        return done(SCREEN_QUEST_DETAIL, "任务详情弹窗（達成任務後開放）", x)

    # 7b) 主题收藏页（卡包主题任务卡片 + 底部返回箭头）：必须先于第 9 项
    #     quest_overview 判定，否则「主题收藏」关键词被它抢先命中、退出点
    #     错用标签栏坐标(110,1093) → _go_home 点空卡住 120 秒。
    if theme_collection_page(img, ocr):
        back = tuple(config.anchor("theme_collection_back") or [360, 1198])
        return done(SCREEN_THEME_COLLECTION, "主题收藏页（底部返回箭头）", back)

    # 7c) 主题任务奖励弹窗（C2特别任务N + 奖励卡）：必须先于第 10 项
    #     battle_in_progress 判定，否则 12 个数字触发兜底被误判成对战 → 投降
    #     落空 → 与单卡详情形成死循环（2026-12-19 22:10 事故）。
    if theme_task_reward_popup(img, ocr):
        x = tuple(config.anchor("giftbox_close") or [360, 1210])
        return done(SCREEN_QUEST_REWARD, "主题任务奖励弹窗（底部 X）", x)

    # 8) 活动 / 任务详情页：领奖点击后最常见的「意外窗口」
    if activity_event_page(img, ocr):
        close = tuple(config.anchor("activity_close_x") or [360, 1180])
        return done(SCREEN_ACTIVITY, "活动详情页（主题特典卡活动等）", close)

    # 9) 任务一览页：网格卡片 + 「主题收藏」，但无活动详情标题
    if any(k in joined for k in ("任務一覽", "任务一览", "任務一覺", "任务一览",
                                 "主題收藏", "主题收藏", "推薦任", "推荐任")):
        tab = tuple(config.anchor("quest_list_tab") or [110, 1093])
        return done(SCREEN_QUEST_OVERVIEW, "任务一览页", tab)

    # 10) 任务子页：每日 / 社群週 / 特級任务 + 全部領取
    if any(k in joined for k in ("每日任務", "每日任务", "社群週任", "社群周任",
                                 "特級任務", "特级任务", "全部領取", "全部领取")):
        tab = tuple(config.anchor("quest_list_tab") or [110, 1093])
        return done(SCREEN_QUEST_SUB, "任务子页（每日/社群/特級）", tab)

    # 10b) 对战进行中与模态层：棋盘/卡背纹理会误命中 home_banner 模板，必须先判。
    # OCR 实机容错：「嗎」读成「隅」、「後」读成「俊」、「對戰紀錄」读成「對紀錄」
    if "投降" in joined and any(k in joined for k in ("嗎", "吗", "隅", "？」", "？", "?", "要投降")):
        x = tuple(config.anchor("battle_surrender_cancel") or [360, 855])
        return done(SCREEN_SURRENDER_CONFIRM, "投降确认弹窗", x)
    if ("投降" in joined and any(k in joined for k in ("設定", "设置", "對紀錄", "对纪录",
                                                       "對戰紀錄", "对战纪录", "對戰記錄", "对战记录"))):
        return done(SCREEN_BATTLE_OVERLAY, "对战内菜单（投降 / 設定）")
    # 对战中点开卡牌看的详情弹窗：是 battle_active 的特例，但绝不能投降/点中心。
    # 必须先于 battle_in_progress 判定，从弹窗外左侧空白点击关闭。
    if battle_card_detail_popup(img, ocr):
        close = tuple(config.anchor("battle_card_detail_close") or [35, 600])
        return done(SCREEN_BATTLE_CARD_POPUP, "对战内卡牌详情弹窗（关窗，不投降）", close)
    if battle_in_progress(img, ocr):
        return done(SCREEN_BATTLE_ACTIVE, "对战进行中（棋盘 / 手牌）")
    if any(k in joined for k in ("推薦使用", "推荐使用", "前往租用牌組", "前往租用牌组")):
        x = tuple(config.anchor("battle_suggestion_close") or [360, 1030])
        return done(SCREEN_BATTLE_SUGGESTION, "战后推荐牌组弹窗", x)

    # 11) 游戏首页必须先判：首页卡片本身带「商店／兌換處」「得卡挑戰」字样，
    #     若先按关键词判商店会把首页误判走；home_banner 还会在对战棋盘卡背上误命中，
    #     因此模板分支必须同时要求底部导航存在（2026-12-18 两次事故实测）。
    # 新手引导遮罩会压暗底部导航并盖住任务按钮，此时用 Lv.+得卡+新商品 OCR 组合兜底。
    if _home_now and not _wonder_now:
        return done(SCREEN_HOME, "游戏主界面")

    # 12) 其它功能页：得卡挑战 / 礼物盒 / 商店
    if match_template(img, "wonder_ticket_button", 0.62) or \
            match_template(img, "wonder_ok_button", 0.7):
        return done(SCREEN_WONDER, "得卡挑战页")
    if any(k in joined for k in ("禮物盒", "礼物盒", "赠礼", "贈禮")):
        return done(SCREEN_GIFTBOX, "礼物盒页")
    if any(k in joined for k in ("商店", "兌換處", "兑换处", "可領取每日", "可领取每日")):
        return done(SCREEN_SHOP, "商店页")

    # 12a) 多人对战（與他人對戰）两页：必须排在「单人对战入口菜单」之前——
    #      与人对战选择页同样带「隨機對戰/活動對戰」字样，旧判据会误判成
    #      SCREEN_BATTLE_MENU。页面图标位置会随活动/準備中状态变化，统一用
    #      模板识别（模板含图标+标签，彼此区分，绝不把私人/隨機/活動搞混）。
    if match_template(img, "battle_multi_start", 0.8) is not None:
        return done(SCREEN_BATTLE_MULTI, "多人对战模式页（對戰！）", (91, 1230))
    if any(match_template(img, n, 0.78) is not None
           for _, n in _MULTI_TILE_TEMPLATES):
        return done(SCREEN_BATTLE_VERSUS, "與他人對戰选择页", (91, 1230))

    # 12b) 对战流程页：模板在 2026-12-18 游戏更新后部分失配，统一加 OCR 兜底。
    #      顺序：结算 → 详情 → 对战首页 → 他人的牌组 → 入口菜单 → 关卡列表
    if (match_template(img, "battle_result_win", 0.8)
            or match_template(img, "battle_result_win2", 0.8)
            or match_template(img, "battle_result_lose", 0.8)
            or match_template(img, "battle_result_lose2", 0.8)
            or any(k in joined for k in ("勝利", "胜利", "VICTORY", "You Win",
                                         "敗北", "败北", "戰敗", "战败", "DEFEAT"))):
        return done(SCREEN_BATTLE_RESULT, "对战结算页（胜/败）")
    if (match_template(img, "battle_start_button", 0.75)
            or any(k in joined for k in ("開始對戰", "开始对战", "對戰開始", "对战开始",
                                         "自動對戰", "自动对战"))):
        return done(SCREEN_BATTLE_DETAIL, "对战详情页（开始对战按钮）")
    # OCR 实机把「單」读成「軍」、「與」读成「舆」，两种写法都要收
    _solo_kw = ("單人對戰", "单人对战", "單人對戟", "单人对戟",
                "軍人對戟", "军人対戟", "軍人對戰")
    _with_kw = ("與他人對戰", "与他人对战", "與他人對戟", "与他人对戟",
                "舆他人對戟", "舆他人对战", "與他人對戟")
    if any(k in joined for k in _solo_kw) and any(k in joined for k in _with_kw):
        return done(SCREEN_BATTLE_HOME, "对战首页（單人對戰 / 與他人對戰）")
    if ("他人的牌組" in joined or "他人的牌组" in joined) and \
            any(k in joined for k in ("近期熱門", "近期热门", "排名", "朋友")):
        return done(SCREEN_DECK_LIST, "他人的牌组 / 热门牌组排名")
    # OCR 实机读成「随機對分级對」（简体 随 / 缺尾字），用短前缀容错
    _mode_kw = ("隨機對戰", "随机对战", "隨機對戟", "随机对戟",
                "分級對戰", "分级对战", "分級對戟", "分级对戟",
                "随機對", "隨機對", "分级對", "分級對")
    _level_kw = ("初級", "初级", "中級", "中级", "高級", "高级",
                 "首次通關報酬", "首次通关报酬")
    if any(k in joined for k in _mode_kw) and not any(k in joined for k in _level_kw):
        return done(SCREEN_BATTLE_MENU, "单人对战入口菜单（隨機 / 分級）")
    if (match_template(img, "battle_title_random", 0.8)
            or match_template(img, "battle_title_ranked", 0.8)
            or (any(k in joined for k in _mode_kw) and any(k in joined for k in _level_kw))):
        return done(SCREEN_BATTLE_LIST, "单人对战关卡列表")

    # 13) 通用弹窗兜底：宽松判据，必须放在流程层之后；
    #     错误/公告/奖励已在共通层判过，这里主要兜其它确认弹窗
    if looks_like_dialog(img):
        close = tuple(config.anchor("notice_close_x") or [360, 1145])
        return done(SCREEN_DIALOG, "弹窗 / 公告", close)

    return base
