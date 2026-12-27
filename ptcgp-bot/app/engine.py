# -*- coding: utf-8 -*-
"""任务引擎：带多重防死循环保护的动作执行器。

防死循环机制（用户重点要求）：
1. 全局超时：整个运行有硬时限（global_timeout）。
2. 单步超时：等待某画面最多 step_timeout 秒。
3. 单步重试上限：max_retry_per_step 次后放弃该步。
4. 任务动作上限：每个任务最多 max_action_per_task 次动作。
5. 卡住检测：连续 stuck_frame_threshold 帧画面无变化 => 判定卡住并中止。
6. 停止信号：每 stop_check_every 次动作检查一次，用户可随时中止。
7. 所有等待循环都是有限 for 循环，绝无 while True。
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .adb import adb, ADBError
from .config import config
from .state import state
from . import vision


class AbortTask(Exception):
    """中止当前任务（可继续下一个任务）。"""


class AbortAll(Exception):
    """中止整个运行。"""


class Engine:
    def __init__(self):
        self.action_count = 0
        self.task_action_count = 0
        self.task_action_limit = None
        self.task_timeout_override = None  # 单任务独立超时（如对战多场），begin_task 时设置
        self.run_start = 0.0
        self.last_frame = None
        self.stuck_count = 0
        self._last_shot = None
        self._fg_in_game = None
        self._fg_checked_at = 0.0
        self._error_retry_streak = 0  # 连续网络错误重试计数（防死循环）

    def _in_game(self) -> bool:
        """前台是否为游戏本体（带 2 秒缓存）。

        模拟器桌面的蓝色壁纸会被颜色启发式误判成「网络错误弹窗」，
        因此在任何弹窗判定前先确认前台确实是游戏，避免在桌面乱点其它 App。
        查询失败时不阻断原有流程。
        """
        now = time.time()
        if self._fg_in_game is not None and now - self._fg_checked_at < 2.0:
            return self._fg_in_game
        try:
            act = adb.current_activity()
            pkg = config.get("game_package")
            val = bool(act) and bool(pkg) and pkg in act
        except ADBError:
            val = True
        self._fg_in_game = val
        self._fg_checked_at = now
        return val

    def begin_run(self):
        self.run_start = time.time()
        self.action_count = 0
        self.stuck_count = 0
        self.last_frame = None
        self._error_retry_streak = 0

    def begin_task(self, max_actions=None, timeout_override=None):
        self.task_action_count = 0
        self.task_action_limit = max_actions
        # 独立超时只对本次任务生效；None 表示沿用全局 global_timeout。
        self.task_timeout_override = timeout_override
        self._error_retry_streak = 0

    # ---------- 保护检查 ----------
    def check_budget(self):
        # 停止信号
        if state.should_stop():
            raise AbortAll("用户请求停止")
        # 全局超时（run_start=0 表示尚未开始正式运行，例如手动工具调用，跳过超时判定）
        # 对战等多场任务可用 begin_task(timeout_override=...) 申请独立预算；
        # 仍受场次硬上限（max_actions）约束，不会无限循环。
        if self.run_start > 0:
            elapsed = time.time() - self.run_start
            limit = self.task_timeout_override or config.get("global_timeout")
            if limit and elapsed > float(limit):
                raise AbortAll(f"运行超时 {int(float(limit))}s，自动中止")
        # 单任务动作上限（对战任务可临时放宽，但仍有硬上限）
        limit = self.task_action_limit or config.get("max_action_per_task")
        if self.task_action_count >= limit:
            raise AbortTask(f"任务动作数达上限 {limit}，跳过")

    def shot(self) -> bytes:
        """普通截图：不启用卡住检测（避免正常停留同页被误判）。

        附带自动关闭「通知/公告」弹窗：这类公告会遮挡画面导致后续点击全部落空、
        任务卡住；用 adb 直接点 X（不走引擎计数与 shot，避免递归）。
        """
        data = adb.screenshot()
        try:
            if self._in_game():
                img = vision.decode(data)
                if vision.looks_like_notice(img):
                    anchor = config.anchor("notice_close_x") or [360, 1145]
                    state.log("INFO", "自动关闭通知/公告弹窗")
                    adb.tap(anchor[0], anchor[1], delay=0.8)
                    self.sleep(0.6)
                    data = adb.screenshot()
                elif vision.looks_like_error_dialog(img):
                    # 网络异常弹窗：OCR 定位「再試一次」并点击（按钮高度随文案变化，
                    # 不能用固定锚点）。重试有上限，网络持续不通时放弃，避免死循环。
                    limit = int(config.get("error_retry_max", 5))
                    if self._error_retry_streak < limit:
                        pt = vision.error_retry_point(vision.decode(data))
                        self._error_retry_streak += 1
                        state.log("WARN", f"检测到网络错误弹窗，自动点击「再试一次」({self._error_retry_streak}/{limit}) {pt}")
                        adb.tap(pt[0], pt[1], delay=1.2)
                        self.sleep(1.5)
                        data = adb.screenshot()
                    else:
                        if self._error_retry_streak == limit:
                            state.log("WARN", f"网络错误重试已达上限 {limit} 次，停止重试（避免死循环）")
                            self._error_retry_streak += 1
                elif self._error_retry_streak > 0:
                    # 画面已恢复正常，清零连续重试计数
                    self._error_retry_streak = 0
        except Exception:
            pass
        self._last_shot = data
        return data

    def shot_guarded(self) -> bytes:
        """带卡住检测的截图：仅用于 wait_for 等"等待画面变化"的循环。"""
        data = self.shot()   # 复用 shot 里的公告自动关闭
        self._last_shot = data
        self._check_stuck(data)
        return data

    def _check_stuck(self, png: bytes):
        """卡住检测：连续多帧画面几乎不变则中止（跳过当前任务，非崩溃）。"""
        try:
            img = vision.decode(png)
        except Exception:
            return
        if self.last_frame is not None:
            ratio = vision.frame_diff_ratio(img, self.last_frame)
            # 双重判据：差异比例极低 或 缩略图指纹完全相同 => 视为无变化
            fp_same = vision.frame_fingerprint(img) == vision.frame_fingerprint(self.last_frame)
            if ratio < config.get("stuck_diff_ratio") or fp_same:
                self.stuck_count += 1
            else:
                self.stuck_count = 0
        self.last_frame = img
        if self.stuck_count >= config.get("stuck_frame_threshold"):
            self.stuck_count = 0
            raise AbortTask("检测到画面连续无变化（疑似卡住），中止当前任务")

    def tap(self, x, y, delay=None):
        self.check_budget()
        adb.tap(x, y, delay=delay)
        self.action_count += 1
        self.task_action_count += 1

    def long_press(self, x, y, duration=1300, delay=None):
        """长按按钮（开包流程「長按」双三角）。带预算检查与计数。"""
        self.check_budget()
        adb.long_press(x, y, duration=duration, delay=delay)
        self.action_count += 1
        self.task_action_count += 1

    def swipe(self, x1, y1, x2, y2, duration=500, delay=None):
        self.check_budget()
        adb.swipe(x1, y1, x2, y2, duration, delay=delay)
        self.action_count += 1
        self.task_action_count += 1

    def back(self, delay=None):
        self.check_budget()
        adb.back(delay=delay)
        self.action_count += 1
        self.task_action_count += 1

    def sleep(self, seconds):
        """有限等待，分片以便响应停止信号。"""
        end = time.time() + seconds
        while time.time() < end:
            if state.should_stop():
                raise AbortAll("用户请求停止")
            time.sleep(min(0.3, max(0, end - time.time())))

    # ---------- 等待 ----------
    def wait_for(self, predicate: Callable[[bytes], bool],
                 timeout: Optional[float] = None,
                 desc: str = "目标画面",
                 interval: Optional[float] = None) -> bytes:
        """轮询等待某画面条件成立；有限次数循环，超时抛异常。"""
        timeout = timeout or config.get("step_timeout")
        interval = interval or config.get("screenshot_interval")
        deadline = time.time() + timeout
        last = b""
        attempts = 0
        # 每次等待独立重置卡住计数，避免沿用之前页面的状态误判
        self.stuck_count = 0
        self.last_frame = None
        max_attempts = int(timeout / max(interval, 0.05)) + 2
        while attempts < max_attempts and time.time() < deadline:
            if state.should_stop():
                raise AbortAll("用户请求停止")
            try:
                # shot_guarded 内部已自动关闭公告并返回关闭后的新图
                last = self.shot_guarded()
                if predicate(last):
                    return last
            except AbortTask:
                raise
            except ADBError as e:
                state.log("WARN", f"截图失败: {e}")
            attempts += 1
            self.sleep(interval)
        raise TimeoutError(f"等待「{desc}」超时（{timeout}s）")

    def wait_seconds(self, seconds, desc="动画"):
        self.sleep(seconds)

    # ---------- 弹窗处理 ----------
    def _dismiss_once(self, img, allow_pick: bool = True) -> bool:
        """识别并处理一个弹窗（公告/错误/普通OK），返回是否处理过。"""
        # 前台不是游戏（例如停在 MuMu 桌面）时一律不判定弹窗，更不点击
        if not self._in_game():
            return False
        # 「選1張喜歡的卡牌吧」选卡页：卡背是蓝色，旧颜色判据会误判成弹窗。
        # 图像识别到 5 张卡背后直接选一张，让流程继续（最多两次，防重复点）。
        if allow_pick and vision.looks_like_pick_favorite_card(img):
            boxes = vision.pick_favorite_card_boxes(img)
            pt = boxes[len(boxes) // 2]
            state.log("INFO", f"检测到选卡页（图像识别卡背），选择一张卡牌 {pt}")
            self.tap(pt[0], pt[1], delay=1.8)
            return True
        # 公告/通知页优先级最高：底部 X 关闭
        if vision.looks_like_notice(img):
            anchor = config.anchor("notice_close_x") or [360, 1145]
            state.log("INFO", "检测到「通知/公告」弹窗，自动点击 X 关闭")
            self.tap(anchor[0], anchor[1])
            self.sleep(1.0)
            return True
        if vision.looks_like_error_dialog(img):
            pt = vision.error_retry_point(img)
            state.log("WARN", "检测到网络错误弹窗，点击「再试一次」")
            self.tap(pt[0], pt[1])
            self.sleep(1.5)
            return True
        if vision.looks_like_weekly_pack_dialog(img):
            pt = vision.weekly_pack_ok_point(img)
            state.log("INFO", "检测到每周六特别包确认弹窗，点击 OK 去抽")
            self.tap(pt[0], pt[1])
            self.sleep(1.5)
            return True
        # 「確定要關閉應用程式嗎？」退出确认：点「取消」留在游戏，避免把游戏关掉重启
        if vision.looks_like_quit_dialog(img):
            pt = vision.quit_dialog_cancel_point(img)
            state.log("INFO", f"检测到退出确认弹窗，点击「取消」留在游戏 {pt}")
            self.tap(pt[0], pt[1])
            self.sleep(1.2)
            return True
        if vision.looks_like_dialog(img):
            # 双按钮确认弹窗的确认键在右侧，固定锚点（画面中下）会点空：
            # 先 OCR/青色胶囊定位真实确认按钮，失败再退回锚点。
            pt = vision.dialog_ok_point(img) or tuple(config.anchor("dialog_ok") or [360, 825])
            state.log("INFO", f"检测到提示弹窗，点击确认 {pt}")
            self.tap(pt[0], pt[1])
            self.sleep(1.0)
            return True
        return False

    def dismiss_dialogs(self, max_times=4) -> bool:
        """处理通用弹窗：公告X / 错误弹窗再试 / 普通OK / 选卡页选卡。返回是否处理过。"""
        handled = False
        pick_handled = False
        for _ in range(max_times):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            try:
                png = self.shot()
            except ADBError:
                break
            if self._dismiss_once(vision.decode(png), allow_pick=not pick_handled):
                handled = True
                if vision.looks_like_pick_favorite_card(vision.decode(png)):
                    pick_handled = True
            else:
                break
        return handled


engine = Engine()
