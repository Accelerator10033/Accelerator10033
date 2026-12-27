# -*- coding: utf-8 -*-
"""独立 OCR 子进程：与 GUI 主进程隔离，避免 onnxruntime 与 QWebEngine 冲突崩溃。

两种模式：
1) 一次性：python ocr_worker.py <image_path>  -> 输出一行 JSON
2) 常驻（推荐）：python ocr_worker.py --daemon -> 从 stdin 逐行读图片路径，
   每读一行输出一行 JSON（模型只加载一次，单次识别从 ~1.7s 降到 ~0.27s）。
   写入 "__QUIT__" 行可退出。

输出格式: [{"text":..., "score":..., "box":[[x,y],...]}, ...]
"""
import sys, json
import numpy as np
import cv2

_OCR = None


def _get_ocr():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


def run_one(path: str) -> list:
    try:
        ocr = _get_ocr()
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return []
        rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        result, _ = ocr(rgb)
        out = []
        for item in (result or []):
            try:
                box = [[int(p[0]), int(p[1])] for p in item[0]]
                txt = str(item[1])
                score = float(item[2])
            except Exception:
                continue
            out.append({"text": txt, "score": score, "box": box})
        return out
    except Exception:
        return []


def recognize_one(path: str) -> dict:
    """纯识别模式：跳过文本检测，直接对整张图片做 text_recognizer。

    用于单字符昵称 / 持有数量角标这类检测器会漏掉的小块。必须在子进程
    执行，绝不把 onnxruntime 载入 GUI 主进程（会与 PyQt5 的 MSVCP140.dll
    冲突并触发 0xc0000005 闪退）。
    """
    try:
        ocr = _get_ocr()
        img = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return {"text": "", "score": 0.0}
        res, _ = ocr.text_recognizer([img])
        if res and len(res) > 0:
            return {"text": str(res[0][0]), "score": float(res[0][1])}
    except Exception:
        pass
    return {"text": "", "score": 0.0}


def _daemon():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if line == "__QUIT__":
            break
        if line.startswith("REC:"):
            out = [recognize_one(line[4:].strip())]
        else:
            out = run_one(line)
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--daemon":
        _daemon()
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "--recognize":
        sys.stdout.write(json.dumps(recognize_one(sys.argv[2]), ensure_ascii=False))
        return
    path = sys.argv[1] if len(sys.argv) >= 2 else ""
    sys.stdout.write(json.dumps(run_one(path), ensure_ascii=False))


if __name__ == "__main__":
    main()
