# -*- coding: utf-8 -*-
"""未识别界面自检留档。

设计目标：**用户不再需要手动截图发助手**。当任务流程遇到识别不出来 /
超时 / 卡住的界面时，调用 snapshot_unknown() 自动：

  1. 把当前帧原图存到 logs/unknown/<时间>_<场景>.png（不覆盖、可回溯）
  2. 把该帧 OCR 全文 + classify_screen 分类结果写成同名 .json
  3. 打一条自描述 WARN 日志（含 OCR 文本摘要），仅看日志就能判断是什么界面
  4. 追加到 logs/unknown/index.jsonl 汇总索引

内置去重：同一画面（OCR 指纹）在 dedupe_sec 秒内只留一次档，避免反复卡住
时刷屏。所有异常都被吞掉——自检绝不能影响主流程。

助手侧用法：用户跑完说「又卡住了」，直接读 logs/unknown/index.jsonl 与
对应 .json/.png 即可拿到一手证据，无需用户再截图。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Optional

from . import config
from .state import state

_UNKNOWN_DIR: Optional[Path] = None
_LAST_FP: dict = {"fp": "", "ts": 0.0}


def _dir() -> Path:
    global _UNKNOWN_DIR
    if _UNKNOWN_DIR is None:
        _UNKNOWN_DIR = Path(config.LOGS_DIR) / "unknown"
        try:
            _UNKNOWN_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return _UNKNOWN_DIR


def _ocr_fingerprint(ocr_items) -> str:
    """用 OCR 文本（归一化）算指纹；文本相同视为同一界面。"""
    try:
        from . import vision
        text = "".join(
            str(it.get("text", "")).replace(" ", "")
            for it in ocr_items if it.get("score", 0) >= 0.35
        )
        return hashlib.md5(text.encode("utf-8", "ignore")).hexdigest()[:12]
    except Exception:
        return ""


def snapshot_unknown(scene: str, img=None, reason: str = "",
                     dedupe_sec: float = 20.0, max_chars: int = 240) -> Optional[dict]:
    """识别失败时自动留档。返回留档记录 dict；失败返回 None（绝不影响主流程）。

    参数：
      scene      场景标识，如 giftbox_pack_open / go_home / reward_popup
      img        BGR 图像（np.ndarray）；None 时从最近一次 shot 取
      reason     失败原因描述（写进日志与 json）
      dedupe_sec 同一画面指纹的留档冷却秒数，默认 20 秒
      max_chars  日志里 OCR 摘要最多字符数，避免刷屏
    """
    try:
        from . import vision

        # 1) 取图
        if img is None:
            try:
                from .engine import engine
                img = vision.decode(engine._last_shot) if getattr(engine, "_last_shot", None) else None
            except Exception:
                img = None
        if img is None:
            return None

        # 2) OCR 一次，供分类与留档共用（避免重复识别）
        try:
            ocr_items = vision.ocr_texts(img)
        except Exception:
            ocr_items = []
        ocr_texts = [
            {"text": str(it.get("text", "")), "score": round(float(it.get("score", 0)), 2),
             "x": int(it.get("cx", 0)), "y": int(it.get("cy", 0))}
            for it in ocr_items if it.get("score", 0) >= 0.3
        ]
        joined = "".join(d["text"].replace(" ", "") for d in ocr_texts)

        # 3) 去重
        fp = _ocr_fingerprint(ocr_items)
        now = time.time()
        if fp and fp == _LAST_FP["fp"] and (now - _LAST_FP["ts"]) < dedupe_sec:
            return None
        _LAST_FP["fp"], _LAST_FP["ts"] = fp, now

        # 4) 分类结果（复用本次 OCR，不重复识别）
        try:
            cls = vision.classify_screen(img, items=ocr_items)
            kind, desc = cls.get("kind", "?"), cls.get("desc", "?")
        except Exception:
            kind, desc = "?", "?"

        # 5) 落盘：时间戳 + 场景 + 指纹前缀，不覆盖
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = f"{stamp}_{scene}_{fp[:6]}" if fp else f"{stamp}_{scene}"
        png_path = _dir() / f"{base}.png"
        json_path = _dir() / f"{base}.json"
        try:
            import cv2
            cv2.imwrite(str(png_path), img)
        except Exception:
            png_path = None
        record = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "scene": scene,
            "reason": reason,
            "kind": kind,
            "desc": desc,
            "ocr_count": len(ocr_texts),
            "ocr": ocr_texts,
            "joined": joined,
            "fingerprint": fp,
            "shot": str(png_path) if png_path else None,
        }
        try:
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        try:
            with open(_dir() / "index.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

        # 6) 自描述日志：仅看日志就能判断界面
        summary = joined[:max_chars] + ("…" if len(joined) > max_chars else "")
        state.log(
            "WARN",
            f"🩺 未识别界面已自动留档[{scene}] 分类={kind}（{desc}）"
            f" OCR摘要=「{summary}」→ {os.path.basename(str(png_path)) if png_path else '图未存'}",
        )
        return record
    except Exception as e:
        try:
            state.log("WARN", f"自检留档失败（不影响运行）：{e}")
        except Exception:
            pass
        return None


def reset_dedupe() -> None:
    """新一轮运行开始时调用，清除去重窗口，确保能重新留档。"""
    _LAST_FP["fp"], _LAST_FP["ts"] = "", 0.0
