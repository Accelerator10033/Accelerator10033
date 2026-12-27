# -*- coding: utf-8 -*-
"""全局运行状态：任务进度、日志、停止信号、实时截图。供 GUI 与引擎共享。"""
from __future__ import annotations

import base64
import threading
import time
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Optional

from .config import LOGS_DIR


@dataclass
class TaskStatus:
    key: str
    name: str
    state: str = "pending"        # pending / running / success / skipped / failed
    message: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self):
        d = asdict(self)
        d["duration"] = round((self.finished_at - self.started_at), 1) if self.finished_at else 0.0
        return d


class AppState:
    def __init__(self):
        self.lock = threading.RLock()
        self.running = False
        self.stop_event = threading.Event()
        self.current_step = "空闲"
        self.progress = 0.0            # 0~100
        self.logs = deque(maxlen=500)
        self.tasks: dict[str, TaskStatus] = {}
        self.latest_screenshot: Optional[str] = None   # base64 data URI
        self.screenshot_ts = 0.0
        self.started_at = 0.0
        self.run_summary = ""
        self.run_ok = None              # 最近一轮是否正常完成（成功/失败/中止），供 --autorun 退出码使用
        self.error_count = 0
        # 卡住提示：步骤停留计时 + 一次性告警事件队列（前端按 id 去重弹窗）
        self.step_started_at = 0.0
        self.stall_alerted = False
        self.step_stall_threshold = None  # 步骤级覆盖（None=用全局 step_stall_alert）
        self.alerts = []
        self._alert_seq = 0
        self._log_file = LOGS_DIR / "run.log"

    def mark_starting(self, step: str = "第一步：检测模拟器是否已启动…"):
        """点击「开始运行」的瞬间调用（服务端启动任务线程前）。

        在此之前，任务线程还要经历 adb.connect / 切账号 / 等游戏主页等耗时前置阶段；
        若不在此刻置 running=True，前端「停止」按钮会一直是灰色、服务端也无法拦截重复启动。
        这里清掉上一轮的停止信号，标志一轮全新运行开始。tasks 列表仍由 reset_run 初始化。
        """
        with self.lock:
            self.stop_event.clear()
            self.running = True
            self.current_step = step
            self.progress = 0.0
            self.run_summary = ""
            self.started_at = time.time()

    def reset_run(self, tasks: list[tuple[str, str]]):
        with self.lock:
            # 注意：不要再 clear stop_event —— 停止信号在 mark_starting 时已清零，
            # 若在此处再清会把「启动游戏前置阶段」用户点下的停止请求丢掉。
            self.running = True
            self.current_step = "准备中"
            self.progress = 0.0
            self.tasks = {k: TaskStatus(k, n) for k, n in tasks}
            self.started_at = time.time()
            self.run_summary = ""
            self.error_count = 0
            self.step_started_at = time.time()
            self.stall_alerted = False
            self.step_stall_threshold = None
            self.alerts = []
            self._alert_seq = 0

    def request_stop(self):
        with self.lock:
            self.stop_event.set()
        self.log("WARN", "收到停止请求，将在当前步骤结束后中止…")

    def should_stop(self) -> bool:
        return self.stop_event.is_set()

    def log(self, level: str, message: str):
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "level": level,
            "message": message,
        }
        with self.lock:
            self.logs.append(entry)
            try:
                with open(self._log_file, "a", encoding="utf-8") as f:
                    f.write(f"[{entry['ts']}][{level}] {message}\n")
            except Exception:
                pass

    def set_step(self, step: str, progress: Optional[float] = None,
                 stall_threshold: Optional[float] = None):
        with self.lock:
            changed = (step != self.current_step)
            self.current_step = step
            if stall_threshold is not None:
                # 步骤自带停留告警阈值覆盖（如对战长局放宽到 10 分钟）。
                self.step_stall_threshold = stall_threshold
            if progress is not None:
                self.progress = max(0.0, min(100.0, progress))
            if changed:
                # 步骤推进，重置停留计时与告警标记
                self.step_started_at = time.time()
                self.stall_alerted = False

    def push_alert(self, level: str, message: str, kind: str = "stall"):
        """生成一条前端可弹出的告警事件（带递增 id，前端按 id 去重）。"""
        with self.lock:
            self._alert_seq += 1
            self.alerts.append({
                "id": self._alert_seq,
                "ts": time.strftime("%H:%M:%S"),
                "level": level,
                "kind": kind,
                "message": message,
            })
            if len(self.alerts) > 30:
                self.alerts = self.alerts[-30:]

    def check_step_stall(self, threshold: float):
        """若当前步骤停留超过阈值且尚未告警，则生成一次卡住提示。

        步骤可通过 set_step(stall_threshold=...) 覆盖全局阈值：对战单场实耗
        5~8 分钟，120s 全局阈值会误报"可能卡住"，对战步骤放宽到 600s。
        """
        with self.lock:
            if not self.running or self.stall_alerted:
                return
            if self.step_stall_threshold is not None:
                threshold = float(self.step_stall_threshold)
            if threshold <= 0:
                return
            if self.step_started_at <= 0:
                return
            elapsed = time.time() - self.step_started_at
            if elapsed >= threshold:
                self.stall_alerted = True
                step = self.current_step
                msg = f"「{step}」已停留 {int(elapsed)} 秒仍未进入下一步，可能卡住，请查看实时画面。"
                # 在锁内直接构造，避免嵌套加锁
                self._alert_seq += 1
                self.alerts.append({
                    "id": self._alert_seq,
                    "ts": time.strftime("%H:%M:%S"),
                    "level": "WARN",
                    "kind": "stall",
                    "message": msg,
                })
                if len(self.alerts) > 30:
                    self.alerts = self.alerts[-30:]
                # 同时写入日志便于追溯
                try:
                    entry = {"ts": time.strftime("%H:%M:%S"), "level": "WARN", "message": msg}
                    self.logs.append(entry)
                    with open(self._log_file, "a", encoding="utf-8") as f:
                        f.write(f"[{entry['ts']}][WARN] {msg}\n")
                except Exception:
                    pass

    def task_start(self, key: str, message: str = ""):
        with self.lock:
            t = self.tasks.get(key)
            if t:
                t.state = "running"
                t.message = message
                t.started_at = time.time()

    def task_done(self, key: str, state: str, message: str = ""):
        with self.lock:
            t = self.tasks.get(key)
            if t:
                t.state = state
                t.message = message
                t.finished_at = time.time()

    def set_screenshot(self, png_bytes: bytes):
        with self.lock:
            try:
                b64 = base64.b64encode(png_bytes).decode("ascii")
                self.latest_screenshot = "data:image/png;base64," + b64
                self.screenshot_ts = time.time()
            except Exception:
                pass

    def finish(self, summary: str = "", ok: bool = True):
        with self.lock:
            self.running = False
            self.current_step = "已完成" if not self.stop_event.is_set() else "已中止"
            self.progress = 100.0
            self.run_summary = summary
            # 仅当「未被停止 + 调用方判定成功」时记成功；供自动运行模式决定退出码
            self.run_ok = bool(ok) and not self.stop_event.is_set()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "running": self.running,
                "stop_requested": self.stop_event.is_set(),
                "current_step": self.current_step,
                "progress": round(self.progress, 1),
                "tasks": {k: v.to_dict() for k, v in self.tasks.items()},
                "logs": list(self.logs)[-200:],
                "screenshot": self.latest_screenshot,
                "screenshot_ts": self.screenshot_ts,
                "started_at": self.started_at,
                "run_summary": self.run_summary,
                "error_count": self.error_count,
                "alerts": list(self.alerts),
            }


state = AppState()
