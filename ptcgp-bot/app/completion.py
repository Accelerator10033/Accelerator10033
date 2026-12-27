# -*- coding: utf-8 -*-
"""任务完成收尾动作（仿 MAA）。

原则：所有动作前先截图 + 查询前台 Activity 识别当前界面，再做最小必要操作。
不在模拟器桌面乱点、不点游戏的退出确认弹窗、不重复执行被后续动作覆盖的步骤。
"""
from __future__ import annotations

import time

from .adb import adb
from .config import COMPLETION_KEYS, config
from .shutdown import request_app_quit
from .state import state
from . import vision


def _log(message: str, level: str = "INFO"):
    state.log(level, f"[任务完成收尾] {message}")


def _foreground_activity() -> str:
    try:
        return (adb.current_activity() or "").strip()
    except Exception:
        return ""


def _current_image():
    """只读截图，不做任何点击。"""
    try:
        return vision.decode(adb.screenshot())
    except Exception as e:
        _log(f"截图识别失败（不影响只读流程）：{e}", "WARN")
        return None


def recognize_screen() -> dict:
    """识别当前界面：游戏前台/游戏主界面/退出弹窗/模拟器桌面/其它应用。"""
    activity = _foreground_activity()
    lower = activity.lower()
    pkg = (config.get("game_package") or "").lower()
    in_game = bool(pkg and pkg in lower)
    img = _current_image()
    quit_dialog = False
    game_home = False

    if img is not None and in_game:
        try:
            quit_dialog = bool(vision.looks_like_quit_dialog(img))
            game_home = bool(vision.match_template(img, "home_banner", 0.7)
                             or vision.home_task_button(img))
        except Exception as e:
            _log(f"图像特征识别异常：{e}", "WARN")

    launcher_tokens = ("launcher", "lawnchair", "home", "桌面")
    if in_game:
        if quit_dialog:
            kind, desc = "quit_dialog", "游戏前台 · 退出确认弹窗"
        elif game_home:
            kind, desc = "game_home", "游戏前台 · 主界面"
        else:
            kind, desc = "game_page", "游戏前台 · 功能页/弹窗"
    elif activity and any(t in lower for t in launcher_tokens):
        kind, desc = "emulator_desktop", f"模拟器桌面（{activity}）"
    elif activity:
        kind, desc = "other_app", f"其它应用前台（{activity}）"
    else:
        kind, desc = "unknown", "前台未知（截图识别仅供参考）"

    return {
        "kind": kind,
        "desc": desc,
        "activity": activity,
        "in_game": in_game,
        "quit_dialog": quit_dialog,
        "game_home": game_home,
        "image_ok": img is not None,
    }


def discard_completion_once(reason: str = ""):
    """本轮未正常完成时清掉「仅当次」设置，避免误带到下一次运行。"""
    if config.completion_status()["once"]:
        config.clear_completion()
        prefix = f"{reason}；" if reason else ""
        _log(f"{prefix}已丢弃「仅当次」收尾设置", "WARN")


def has_completion_actions() -> bool:
    """本轮是否配置了收尾动作（含「仅当次」覆盖）。"""
    return any(config.completion_status()["effective"].values())


def _consume_settings():
    """取本轮生效设置；「仅当次」取走后立即清空。"""
    once = config.consume_completion_once()
    if once is not None:
        _log("应用「仅当次」收尾设置，本轮结束后自动清空")
    settings = {k: bool(once[k] if once is not None and k in once else config.get(k, False))
                for k in COMPLETION_KEYS}
    return settings, once is not None


def apply_completion_actions(scope: str = ""):
    """在整轮任务正常结束后执行；中止/启动失败不调用，避免误关程序。"""
    if state.should_stop():
        discard_completion_once("收到停止请求")
        _log("收到停止请求，跳过任务完成收尾动作", "WARN")
        return

    settings, once = _consume_settings()
    if not any(settings.values()):
        return

    prefix = f"{scope} " if scope else ""
    state.set_step("任务完成后收尾（界面识别）", 99)
    screen = recognize_screen()
    _log(f"{prefix}界面识别：{screen['desc']}；截图{'可用' if screen['image_ok'] else '不可用'}")

    # 终态动作覆盖前置动作：退出模拟器已包含退出游戏/回桌面，退出游戏已包含回桌面。
    if settings["completion_quit_emulator"]:
        if settings["completion_return_home"] or settings["completion_quit_game"]:
            _log("已选「退出模拟器」，跳过返回主屏幕与退出游戏，避免重复操作")
        if adb.shutdown_emulator():
            _log("模拟器关闭完成")
        else:
            _log("模拟器关闭未确认，已停止重试", "WARN")
    elif settings["completion_quit_game"]:
        if settings["completion_return_home"]:
            _log("已选「退出游戏」，跳过返回主屏幕，避免重复操作")
        pkg = config.get("game_package")
        running = False
        try:
            running = bool(adb.is_app_running(pkg)) if pkg else False
        except Exception:
            running = screen["in_game"]
        if running or screen["in_game"]:
            if screen["quit_dialog"]:
                _log("识别到退出确认弹窗；改用 ADB 强制停止，不点击弹窗")
            # 用 --user all 彻底退出所有分身账号的游戏进程（避免残留后台游戏）。
            adb.force_stop(pkg, user="all")
            time.sleep(0.8)
            try:
                still = bool(adb.is_app_running(pkg)) if pkg else False
            except Exception:
                still = False
            _log("游戏已退出" if not still else "已下达退出游戏命令，进程尚未完全结束",
                 "INFO" if not still else "WARN")
        else:
            _log("未检测到游戏进程，跳过退出游戏")
    elif settings["completion_return_home"]:
        if screen["kind"] == "emulator_desktop":
            _log("已处于模拟器主屏幕，跳过返回桌面")
        else:
            # ADB HOME 不产生触控点击，绝不会误点桌面图标；发送后再识别一次确认。
            adb.home(delay=1.2)
            after = recognize_screen()
            _log(f"返回模拟器主屏幕后识别：{after['desc']}"
                 + ("" if after["kind"] == "emulator_desktop" else "（未确认到桌面，停止重试）"))

    if settings["completion_quit_app"]:
        if once:
            _log("「仅当次」设置已生效并清空，随后退出助手")
        request_app_quit("任务已完成" if not scope else f"{scope}任务已完成", delay=2.0)
