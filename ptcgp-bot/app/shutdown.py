# -*- coding: utf-8 -*-
"""助手自身退出的线程安全桥。

任务线程不能直接操作 Qt 控件；main.py 注册一个回 QueuedConnection 的回调，
这里只负责延迟触发，确保状态先写入日志/界面，再关闭窗口。
"""
from __future__ import annotations

import threading

from .state import state

_LOCK = threading.Lock()
_CALLBACK = None


def register_quit_callback(callback):
    """由 Qt 主线程注册窗口关闭回调。"""
    global _CALLBACK
    with _LOCK:
        _CALLBACK = callback


def request_app_quit(reason: str = "", delay: float = 2.0):
    """请求退出助手。delay 给前端留出显示最终日志/状态的时间。"""
    prefix = f"{reason}；" if reason else ""
    state.log("INFO", f"{prefix}{delay:.1f} 秒后退出助手")

    def _fire():
        with _LOCK:
            cb = _CALLBACK
        if cb is None:
            state.log("WARN", "当前运行模式未注册窗口回调，跳过退出助手")
            return
        try:
            cb()
        except Exception as e:
            state.log("ERROR", f"退出助手失败：{e}")

    timer = threading.Timer(max(0.0, float(delay)), _fire)
    timer.daemon = True
    timer.start()
