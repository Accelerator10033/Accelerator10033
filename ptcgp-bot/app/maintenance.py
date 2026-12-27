# -*- coding: utf-8 -*-
"""定时清理：释放工作集内存、空闲时回收 OCR 子进程、清理过期诊断截图。

背景（2026-12-21 实测）：长时间运行后
  - 主进程私有内存约 1.2GB、峰值工作集 1.78GB（大量截图/图像临时对象）；
  - 常驻 OCR 子进程私有内存约 0.84GB（onnxruntime 模型常驻）；
  - logs/unknown 诊断留档 600+ 文件约 170MB。
本模块由后台守护线程每 10 分钟执行一次：
  1. 仅当没有任务在跑时：重启（回收）OCR 子进程、清掉最后一帧截图缓存；
  2. gc.collect() + Windows SetProcessWorkingSetSize(-1,-1,-1) 让系统回收工作集；
  3. 按时间/数量裁剪 logs/unknown 诊断截图，防止磁盘无限增长。
"""
from __future__ import annotations

import ctypes
import gc
import os
import threading
import time
from pathlib import Path

from . import config
from .state import state

DEFAULT_INTERVAL = 600.0      # 每 10 分钟清理一次
UNKNOWN_RETENTION_DAYS = 7    # logs/unknown 诊断文件保留天数
UNKNOWN_MAX_FILES = 400       # logs/unknown 最多保留文件数（按时间倒序）

_started = False
_start_lock = threading.Lock()


def _trim_working_set():
    """让操作系统回收当前进程空闲的工作集页（Windows 专用，失败静默）。"""
    try:
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            k32.SetProcessWorkingSetSize(ctypes.c_void_p(-1),
                                         ctypes.c_size_t(-1),
                                         ctypes.c_size_t(-1))
    except Exception:
        pass


def _working_mb() -> float:
    """当前进程工作集内存（MB），仅用于日志；失败返回 0。"""
    try:
        import ctypes.wintypes as wt

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        fn = k32.K32GetProcessMemoryInfo
        fn.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
        fn.restype = wt.BOOL
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if fn(wt.HANDLE(k32.GetCurrentProcess()), ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / 1048576.0, 1)
    except Exception:
        pass
    return 0.0


def _prune_unknown() -> int:
    """裁剪 logs/unknown 下过期的诊断截图/json，返回删除数量。"""
    removed = 0
    try:
        d = Path(config.LOGS_DIR) / "unknown"
        if not d.is_dir():
            return 0
        now = time.time()
        files = []
        for p in d.iterdir():
            try:
                if p.is_file():
                    files.append((p.stat().st_mtime, p))
            except OSError:
                continue
        files.sort(key=lambda t: t[0], reverse=True)
        cutoff = now - UNKNOWN_RETENTION_DAYS * 86400
        for idx, (mtime, p) in enumerate(files):
            if idx >= UNKNOWN_MAX_FILES or mtime < cutoff:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    except Exception:
        pass
    return removed


def cleanup(recycle_ocr_if_idle: bool = True) -> dict:
    """执行一次清理；返回统计信息。任何异常都不抛出，绝不影响主流程。"""
    before = _working_mb()
    result = {"working_before_mb": before, "working_after_mb": before, "pruned_files": 0}
    try:
        if recycle_ocr_if_idle and not state.running:
            # 空闲时回收常驻 OCR 子进程：它常驻 0.8GB+ 私有内存，
            # 下次 OCR 调用会自动重新拉起（首次初始化约 1s，用户无感）。
            try:
                from . import vision
                vision._kill_ocr_daemon()
                vision._OCR_LAST_FP = None
                vision._OCR_LAST_RESULT = None
            except Exception:
                pass
            # 释放最后一帧截图引用（720x1280 BGR 约 2.7MB，长期持有无意义）
            try:
                from .engine import engine
                engine._last_shot = None
                engine.last_frame = None
            except Exception:
                pass
        gc.collect()
        _trim_working_set()
    except Exception:
        pass
    try:
        result["pruned_files"] = _prune_unknown()
    except Exception:
        pass
    result["working_after_mb"] = _working_mb()
    return result


def _loop(interval: float):
    interval = max(60.0, float(interval))
    while True:
        time.sleep(interval)
        try:
            st = cleanup()
            if st["pruned_files"] or st["working_before_mb"]:
                state.log("INFO", f"定时内存清理：主进程工作集 "
                                  f"{st['working_before_mb']}MB → {st['working_after_mb']}MB，"
                                  f"清理过期诊断文件 {st['pruned_files']} 个"
                                  f"{'（空闲：OCR 子进程已回收）' if not state.running else ''}")
        except Exception:
            pass


def start(interval: float = DEFAULT_INTERVAL):
    """启动后台定时清理线程（幂等，只启动一次）。"""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
    t = threading.Thread(target=_loop, args=(interval,), daemon=True, name="housekeeping")
    t.start()
