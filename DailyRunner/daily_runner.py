# -*- coding: utf-8 -*-
"""
日常脚本顺序管理器
按顺序启动游戏脚本，等待每个脚本完成日常并关闭游戏后，再启动下一个。
仅使用 Python 标准库，无需安装第三方依赖。
"""

import copy
import ctypes
import glob
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
import urllib.request
import urllib.error
import urllib.parse
import ssl

import tkinter as tk
from tkinter import ttk, messagebox, filedialog, scrolledtext

CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CONFIG_PATH = Path(__file__).resolve().with_name("config.json")


def hidden_flags(extra=0):
    """让子进程完全不弹黑色控制台窗口。"""
    return CREATE_NO_WINDOW | extra


# 深色一体化配色（参考 March 7th Assistant 三月七小助手）：
# 深灰近黑底 + 同色系逐层提亮的卡片 + 玫粉紫点缀，避免深浅拼接的割裂感。
UI = {
    "bg": "#141418",          # 页面底色：深灰近黑
    "surface": "#1E1E24",      # 卡片 / 面板：比底色提亮一档
    "surface_alt": "#26262E",  # 次级表面（日志区、输入框等）
    "line": "#303038",        # 描边：同色系深灰
    "text": "#ECECF2",         # 主文字：近白
    "muted": "#9292A4",        # 次要文字
    "accent": "#D956A0",       # 主色：玫粉紫（三月七风格点缀）
    "accent_deep": "#B83D83",
    "accent_soft": "#3A2434",  # 主色浅底：深紫调，用于选中卡片
    "accent_line": "#6B3D5B",
    "nav": "#101014",          # 侧栏：最深一档
    "nav_hover": "#26262E",
    "ok": "#3FBF7F",           # 成功 / 启用开关：深色底上清晰的绿
    "warn": "#D69A4A",
    "err": "#E05A5A",
    "pc": "#5B9CF0",           # PC 徽章：亮蓝，与选中态玫粉紫区分
    "emu": "#4EC5C5",          # 模拟器徽章：青色
}


def round_poly(canvas, x1, y1, x2, y2, r=10, **kw):
    """用近似圆角多边形画卡片，避免依赖第三方圆角控件。"""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = []
    # 依次：左上 180→270，右上 270→360，右下 0→90，左下 90→180
    corners = ((x1 + r, y1 + r, 180), (x2 - r, y1 + r, 270),
               (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90))
    for cx, cy, start in corners:
        for a in range(start, start + 91, 15):
            rad = a * 3.1415926 / 180
            pts.extend((cx + r * math.cos(rad),
                        cy + r * math.sin(rad)))
    return canvas.create_polygon(pts, smooth=True, **kw)


def gear_icon(canvas, cx, cy, radius, color, width=2, teeth=8):
    """Lucide 风格的极简线性齿轮：8 齿轮廓 + 中心圆，无 emoji、无填充。"""
    inner = radius * 0.76
    step = 2 * math.pi / teeth
    pts = []
    for i in range(teeth):
        base = i * step
        # 每齿四点：齿顶起止、齿根起止
        for frac, r in ((0.13, radius), (0.37, radius),
                        (0.50, inner), (0.87, inner)):
            a = base + frac * step
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
    pts.extend(pts[:2])  # 闭合
    canvas.create_line(pts, fill=color, width=width,
                       capstyle="round", joinstyle="round")
    cr = radius * 0.34
    canvas.create_oval(cx - cr, cy - cr, cx + cr, cy + cr,
                       outline=color, width=width)


def sub_kwargs(extra_flags=0):
    """给 subprocess 用的“隐藏窗口”参数。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": hidden_flags(extra_flags), "startupinfo": si}

DETECT_MODES = {
    "script_exit": "脚本自己退出",
    "game_exit": "游戏窗口关闭（推荐）",
    "adb_exit": "模拟器游戏关闭（推荐）",
    "keep": "一直挂着（不结束脚本）",
    "command": "高级：命令判断",
    "fixed": "高级：固定时间",
}

CHECK_EXPECTS = {
    "empty": "输出为空",
    "nonempty": "输出非空",
    "exit0": "命令退出码为 0",
}
POLICY_LABELS = {"ask": "询问我", "skip": "跳过并继续", "stop": "停止队列"}

TREE_MODE = {
    "script_exit": "脚本退出",
    "game_exit": "游戏关闭",
    "adb_exit": "模拟器关闭",
    "keep": "一直挂着",
    "command": "命令判断",
    "fixed": "固定时间",
}

SHORT_KEYS = {
    "name", "lane", "script_name", "exe", "args", "workdir", "detect_mode",
    "game_process", "adb_package", "check_command", "check_expect",
    "start_wait", "timeout_minutes", "emulator_exe", "emulator_args",
    "emulator_wait", "post_delay", "fixed_seconds", "webui_url",
}

INT_KEYS = {"start_wait", "timeout_minutes", "emulator_wait", "post_delay",
            "fixed_seconds", "between_delay", "default_timeout",
            "click_x", "click_y", "click_delay", "check_port"}
BOOL_KEYS = {"enabled", "close_script_on_done", "run_as_admin", "elevate_app",
             "click_start", "webui_on_start"}

DEFAULT_SETTINGS = {
    "between_delay": 5,
    "default_timeout": 90,
    "adb_path": "adb",
    "on_timeout": "ask",
    "on_task_fail": "ask",
    "elevate_app": True,
    "m7a_update_proxy": "",   # 三月七更新代理，留空表示直连
}

DEFAULT_TASKS = [
    {
        "enabled": True, "name": "原神", "lane": "PC", "script_name": "BetterGenshinImpact (BGI)",
        "exe": "", "args": "--startOneDragon", "workdir": "", "detect_mode": "game_exit",
        "game_process": "Yuanshen.exe;GenshinImpact.exe", "adb_package": "",
        "check_command": "", "check_expect": "empty", "start_wait": 180,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 20, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
    {
        "enabled": True, "name": "崩坏：星穹铁道", "lane": "PC", "script_name": "三月七小助手",
        "exe": "", "args": "main --after-finish Exit", "workdir": "", "detect_mode": "game_exit",
        "game_process": "StarRail.exe", "adb_package": "",
        "check_command": "", "check_expect": "empty", "start_wait": 180,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 20, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
    {
        "enabled": True, "name": "绝区零", "lane": "PC", "script_name": "绝区零一条龙",
        "exe": "", "args": "", "workdir": "", "detect_mode": "game_exit",
        "game_process": "ZenlessZoneZero.exe", "adb_package": "",
        "check_command": "", "check_expect": "empty", "start_wait": 180,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 20, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
    {
        "enabled": True, "name": "明日方舟：终末地", "lane": "PC", "script_name": "MAA-End",
        "exe": "", "args": "", "workdir": "", "detect_mode": "game_exit",
        "game_process": "Endfield.exe", "adb_package": "",
        "check_command": "", "check_expect": "empty", "start_wait": 180,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 20, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
    {
        "enabled": True, "name": "明日方舟 (UU模拟器)", "lane": "模拟器", "script_name": "MAA",
        "exe": "", "args": "", "workdir": "", "detect_mode": "adb_exit",
        "game_process": "", "adb_package": "com.hypergryph.arknights",
        "check_command": "", "check_expect": "empty", "start_wait": 240,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 30, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
    {
        "enabled": True, "name": "碧蓝航线 (UU模拟器)", "lane": "模拟器", "script_name": "ALAS",
        "exe": "", "args": "", "workdir": "", "detect_mode": "keep",
        "game_process": "", "adb_package": "com.bilibili.azurlane",
        "check_command": "", "check_expect": "empty", "start_wait": 240,
        "timeout_minutes": 90, "fixed_seconds": 300, "emulator_exe": "", "emulator_args": "",
        "emulator_wait": 30, "post_delay": 5, "close_script_on_done": True,
        "run_as_admin": True,
        "click_start": False, "click_x": 0, "click_y": 0, "click_delay": 10,
        "click_name": "", "click_auto_id": "", "click_hint": "",
    },
]


# ---------------- 更新检查（全部只读，不改脚本、不自动更新） ----------------

def _http_json(url, timeout=10):
    """只读地取一个 JSON；失败抛异常，由调用方兜底。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _exe_file_version(path):
    """读 Windows  exe 的文件版本号（如 6.23.3），只读不执行。"""
    try:
        ver = ctypes.windll.version
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_unicode_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        root = ctypes.c_void_p()
        length = ctypes.c_uint32()
        if not ver.VerQueryValueW(buf, r"\VarFileInfo\Translation",
                                  ctypes.byref(root), ctypes.byref(length)):
            return ""
        lang = ctypes.c_uint16.from_address(root.value)
        code = ctypes.c_uint16.from_address(root.value + 2)
        sub = r"\StringFileInfo\%04x%04x\FileVersion" % (lang.value, code.value)
        val = ctypes.c_void_p()
        vlen = ctypes.c_uint32()
        if ver.VerQueryValueW(buf, sub, ctypes.byref(val), ctypes.byref(vlen)):
            return ctypes.wstring_at(val.value, vlen.value).rstrip("\x00").strip()
        return ""
    except Exception:
        return ""


def _run_readonly(cmd, cwd="", timeout=15):
    """跑一条只读命令并返回 stdout（隐藏窗口）。"""
    kwargs = sub_kwargs(CREATE_NEW_PROCESS_GROUP)
    if cwd and os.path.isdir(cwd):
        kwargs["cwd"] = cwd
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, **kwargs)
    out = (r.stdout or b"").decode("utf-8", "ignore")
    if not out.strip():
        out = (r.stdout or b"").decode("gbk", "ignore")
    return out.strip()


_GIT_EXE = None


def _git_exe(repo_dir=""):
    """图形界面由 bat 提权启动，PATH 里常常没有 git；这里主动找一份。"""
    global _GIT_EXE
    if _GIT_EXE and os.path.isfile(_GIT_EXE):
        return _GIT_EXE
    candidates = []
    found = shutil.which("git")
    if found:
        candidates.append(found)
    candidates.extend([
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
    ])
    home = os.path.expanduser("~")
    candidates.extend(glob.glob(os.path.join(
        home, ".workbuddy", "binaries", "PortableGit", "versions", "*", "bin", "git.exe")))
    candidates.extend(glob.glob(
        r"C:\Program Files\WorkBuddy\versions\*\resources\vendor\PortableGit\mingw64\bin\git.exe"))
    if repo_dir:
        candidates.extend(glob.glob(os.path.join(repo_dir, "toolkit", "Git", "cmd", "git.exe")))
        candidates.extend(glob.glob(os.path.join(repo_dir, "toolkit", "Git", "bin", "git.exe")))
        candidates.extend(glob.glob(os.path.join(repo_dir, "toolkit", "Git", "mingw64", "bin", "git.exe")))
    for path in candidates:
        if path and os.path.isfile(path):
            _GIT_EXE = path
            # git 还要调用同目录的 git-remote-https 等辅助程序；PATH 里必须带上它。
            git_dir = os.path.dirname(path)
            current = os.environ.get("PATH", "")
            if git_dir not in current.split(os.pathsep):
                os.environ["PATH"] = git_dir + os.pathsep + current if current else git_dir
            return path
    return "git"


def _git_head(repo_dir):
    try:
        return _run_readonly([_git_exe(repo_dir), "rev-parse", "HEAD"],
                             cwd=repo_dir, timeout=8)[:12]
    except Exception:
        return ""


def _git_remote_head(repo_dir):
    try:
        out = _run_readonly([_git_exe(repo_dir), "ls-remote", "origin", "HEAD"],
                            cwd=repo_dir, timeout=15)
        return out.split()[0][:12] if out else ""
    except Exception:
        return ""


def _ver_tuple(text):
    """从版本字符串里提取数字元组，用于比较 0.67.0.0 vs 0.68.0。"""
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:4]) if nums else ()


def _github_latest_tag(repo):
    """优先 API；API 被限流/超时时改用 GitHub 网页跳转，减少“未确认”。"""
    api_error = ""
    try:
        d = _http_json("https://api.github.com/repos/%s/releases/latest" % repo)
        tag = (d.get("tag_name") or "").strip()
        if tag:
            return tag
        api_error = "API 没返回版本号"
    except Exception as exc:
        api_error = "%s: %s" % (type(exc).__name__, exc)
    try:
        url = "https://github.com/%s/releases/latest" % repo
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            final = resp.geturl()
        m = re.search(r"/releases/tag/([^/?#]+)", final)
        if m:
            return urllib.parse.unquote(m.group(1))
        raise RuntimeError("没有从跳转地址取到版本号：%s" % final)
    except Exception as exc:
        raise RuntimeError("%s；网页兜底也失败：%s: %s" %
                           (api_error, type(exc).__name__, exc))


def _compare_version(local, latest):
    """返回 (state, note)。state: up-to-date / outdated / unknown。"""
    if not local or not latest:
        return "unknown", "本地=%s 最新=%s" % (local or "?", latest or "?")
    lt, rt = _ver_tuple(local), _ver_tuple(latest)
    if lt and rt:
        n = max(len(lt), len(rt))
        lt = lt + (0,) * (n - len(lt))
        rt = rt + (0,) * (n - len(rt))
        if lt == rt:
            return "up-to-date", "本地 %s，已是最新" % local
        return ("outdated" if lt < rt else "up-to-date"), "本地 %s → 最新 %s" % (local, latest)
    return "unknown", "本地=%s 最新=%s" % (local, latest)


def _task_for(cfg, script_name):
    """从当前配置里按脚本名找任务，避免更新后主程序仍盯旧路径。"""
    for task in (cfg or {}).get("tasks", []):
        if isinstance(task, dict) and task.get("script_name") == script_name:
            return task
    return {}


def _task_exe(cfg, script_name, default=""):
    value = (_task_for(cfg, script_name).get("exe") or "").strip()
    return value or default


def _task_dir(cfg, script_name, default=""):
    task = _task_for(cfg, script_name)
    value = (task.get("workdir") or "").strip()
    if not value:
        exe = (task.get("exe") or "").strip()
        value = os.path.dirname(exe) if exe else ""
    return value or default


def _check_bettergi(cfg=None):
    exe = _task_exe(cfg, "BetterGenshinImpact (BGI)",
                    r"D:/Mihoyo/BetterGI/BetterGI/BetterGI.exe")
    local = _exe_file_version(exe)
    try:
        latest = _github_latest_tag("babalae/better-genshin-impact")
    except Exception as e:
        return "unknown", "本地 %s；查不到最新版本(%s)" % (local or "?", type(e).__name__)
    return _compare_version(local, latest)


def _m7a_version(exe):
    """读取三月七本地版本号（m7a.exe --version 第一行，如 v2026.12.23）。"""
    try:
        out = _run_readonly([exe, "--version"], cwd=os.path.dirname(exe), timeout=12)
        return out.splitlines()[0].strip() if out else ""
    except Exception:
        return ""


def _check_m7a(cfg=None):
    exe = _task_exe(cfg, "三月七小助手",
                    r"D:/Mihoyo/March7thAssistant_v2025.4.18_full/m7a.exe")
    local = _m7a_version(exe)
    try:
        latest = _github_latest_tag("Moesnow/March7thAssistant")
    except Exception as e:
        return "unknown", "本地 %s；查不到最新版本(%s)" % (local or "?", type(e).__name__)
    return _compare_version(local, latest)


def _check_one_dragon(cfg=None):
    repo = _task_dir(cfg, "绝区零一条龙", r"D:/Mihoyo/ZenlessZoneZero-OneDragon")
    local = _git_head(repo)
    try:
        remote = _git_remote_head(repo)
    except Exception:
        remote = ""
    if not local or not remote:
        return "unknown", "本地 %s 远程 %s" % (local or "?", remote or "?")
    if local == remote:
        return "up-to-date", "代码已是最新 (%s)" % local[:8]
    return "outdated", "本地 %s → 远程 %s" % (local[:8], remote[:8])


def _check_maaend(cfg=None):
    exe = _task_exe(cfg, "MAA-End",
                    r"D:/程序/MaaEnd-win-x86_64-v1.12.3/MaaEnd.exe")
    local = _exe_file_version(exe)
    try:
        latest = _github_latest_tag("MaaEnd/MaaEnd")
    except Exception as e:
        return "unknown", "本地 %s；查不到最新版本(%s)" % (local or "?", type(e).__name__)
    # 版本目录名（如 v2.1.0）常常比 exe 文件版本更直观，二者一致时直接判最新。
    folder = re.search(r"(?:v|-)(\d+\.\d+\.\d+)", os.path.dirname(exe).replace("\\", "/"))
    if folder and _ver_tuple(latest) == _ver_tuple(folder.group(1)):
        return "up-to-date", "本地 %s，已是最新" % latest
    return _compare_version(local, latest)


def _check_maa(cfg=None):
    exe = _task_exe(cfg, "MAA", r"D:/程序/MAA-v6.5.1-win-x64/MAA.exe")
    local = _exe_file_version(exe)
    try:
        latest = _github_latest_tag("MaaAssistantArknights/MaaAssistantArknights")
    except Exception as e:
        return "unknown", "本地 %s；查不到最新版本(%s)" % (local or "?", type(e).__name__)
    return _compare_version(local, latest)


def _check_alas(cfg=None):
    repo = _task_dir(cfg, "ALAS", r"D:/程序/AzurLaneAutoScript")
    local = _git_head(repo)
    try:
        d = _http_json("https://1818706573.cdn.123clouddisk.com/1818706573/"
                       "pack/LmeSzinc_AzurLaneAutoScript_master/latest.json", timeout=10)
        remote = (d.get("commit") or "")[:12]
    except Exception as e:
        return "unknown", "本地 %s；查不到最新版本(%s)" % (local or "?", type(e).__name__)
    if not local or not remote:
        return "unknown", "本地 %s 最新 %s" % (local or "?", remote or "?")
    if local == remote:
        return "up-to-date", "代码已是最新 (%s)" % local[:8]
    return "outdated", "本地 %s → 最新 %s" % (local[:8], remote[:8])


UPDATE_CHECKS = [
    ("原神 · BetterGI", _check_bettergi, "BetterGI.update.exe"),
    ("崩铁 · 三月七", _check_m7a, "m7a.exe app_update"),
    ("绝区零 · 一条龙", _check_one_dragon, "git pull --ff-only"),
    ("终末地 · MaaEnd", _check_maaend, "GitHub Release 官方包"),
    ("明日方舟 · MAA", _check_maa, "GitHub Release 官方包"),
    ("碧蓝航线 · ALAS", _check_alas, "git pull --ff-only"),
]


def check_all_updates(progress=None, cfg=None):
    """逐项检查，返回 [(名称, state, note, 更新入口)]。全部只读。"""
    results = []
    for i, (name, fn, updater) in enumerate(UPDATE_CHECKS):
        try:
            state, note = fn(cfg)
        except Exception as e:
            detail = str(e).strip()
            state, note = "unknown", "检查失败：%s" % (
                (detail[:180] + ("…" if len(detail) > 180 else "")) if detail
                else type(e).__name__)
        results.append((name, state, note, updater))
        if progress:
            progress(i + 1, len(UPDATE_CHECKS), name)
    return results


# ---------------- 一键更新：只调用各脚本自带的更新方式 ----------------
# 原则：不用第三方下载站；git 项目只做 fast-forward，遇到本地改动就跳过；
# MaaEnd 会从 GitHub Release 取官方 zip，并自动迁移用户配置、改好启动路径。

UPDATE_METHOD_LABELS = {
    "原神 · BetterGI": "官方更新器 BetterGI.update.exe",
    "崩铁 · 三月七": "官方完整包 · 多源并发下载 · 核验版本",
    "绝区零 · 一条龙": "git pull --ff-only",
    "终末地 · MaaEnd": "官方包 · 多源并发下载 · 自动迁移配置",
    "明日方舟 · MAA": "官方包 · 多源并发下载 · 保留配置",
    "碧蓝航线 · ALAS": "git pull --ff-only",
}


def _decode_cmd_text(data):
    if not data:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore").strip()


def _short_tail(text, limit=240):
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _run_update_command(cmd, cwd="", timeout=600):
    kwargs = sub_kwargs()
    if cwd and os.path.isdir(cwd):
        kwargs["cwd"] = cwd
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, **kwargs)
    out = _decode_cmd_text(r.stdout or b"") or _decode_cmd_text(r.stderr or b"")
    if r.returncode != 0:
        raise RuntimeError(_short_tail(out) or "命令退出码 %s" % r.returncode)
    return out


def _wait_process(proc, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc = proc.poll()
        if rc is not None:
            return rc
        time.sleep(0.5)
    return None


def _launch_updater(path, workdir="", timeout=300, log=None):
    """启动官方更新器并尽量等待它结束；GUI 更新器只报告“已启动”。"""
    path = os.path.abspath(path) if path else ""
    if not path or not os.path.isfile(path):
        raise FileNotFoundError("找不到官方更新器：%s" % (path or "(未填写)"))
    name = os.path.basename(path)
    if log:
        log("正在启动 %s ..." % name)
    proc = launch_process(path, "", workdir, elevated=True)
    rc = _wait_process(proc, timeout)
    if rc is None:
        return "started", "%s 已启动，仍在运行；若出现更新窗口，请按提示完成。" % name
    if rc != 0:
        return "failed", "%s 退出码 %s，可能没有更新成功。" % (name, rc)
    return "done", "%s 已完成并退出。" % name


# git 更新镜像源：GitHub 失败时依次尝试国内官方镜像。
# 只做命令级 url.<mirror>.insteadOf 重写，不修改用户的 git 全局/仓库配置。
GIT_MIRROR_SOURCES = (
    ("GitHub 官方", None),
    ("CNB 官方镜像", "https://cnb.cool/"),
    ("Gitee 官方镜像", "https://gitee.com/"),
)


def _git_pull_update(repo, log=None):
    """git 项目安全更新：本地有改动就不动；GitHub 失败时自动切换国内官方镜像。"""
    repo = os.path.abspath(repo) if repo else ""
    if not repo or not os.path.isdir(repo):
        raise FileNotFoundError("找不到项目目录：%s" % (repo or "(未填写)"))
    git = _git_exe(repo)
    if log:
        log("使用 git：%s" % git)
    _run_update_command([git, "rev-parse", "--is-inside-work-tree"],
                        cwd=repo, timeout=15)
    dirty = _run_update_command([git, "status", "--porcelain", "--untracked-files=no"],
                                cwd=repo, timeout=30)
    if dirty.strip():
        lines = dirty.strip().splitlines()[:6]
        raise RuntimeError("本地有未提交的修改，已跳过自动更新以免覆盖设置：\n" + "\n".join(lines))

    has_submodules = os.path.isfile(os.path.join(repo, ".gitmodules"))
    failures = []
    for label, mirror in GIT_MIRROR_SOURCES:
        # 命令级重写：把 https://github.com/ 前缀临时换成镜像地址
        base = [git]
        if mirror:
            base += ["-c", "url.%s.insteadOf=https://github.com/" % mirror]
        if log:
            log("正在从%s拉取更新：%s" % (label, repo))
        try:
            # 探测远程默认分支（兼容未设 upstream 或 HEAD 未指向默认分支的仓库）
            branch = ""
            try:
                sym = _run_update_command(base + ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                                          cwd=repo, timeout=20)
                raw = sym.strip().splitlines()[0]
                branch = raw.split("/")[-1]  # origin/main -> main
            except Exception:
                pass
            if not branch:
                branch = "main"
            out = _run_update_command(base + ["pull", "--ff-only", "origin", branch],
                                      cwd=repo, timeout=420)
            if has_submodules:
                if log:
                    log("正在通过%s同步子模块 ..." % label)
                sub = _run_update_command(
                    base + ["submodule", "update", "--init", "--recursive"],
                    cwd=repo, timeout=420)
                out = (out + "\n" + sub).strip()
            suffix = "（已自动切换到%s）" % label if mirror else ""
            return "done", "代码已更新（fast-forward）%s。%s" % (suffix, _short_tail(out, 160))
        except Exception as exc:
            err = _short_tail(str(exc), 200)
            failures.append("%s：%s" % (label, err))
            if log:
                log("%s更新失败，尝试下一个源：%s" % (label, err))
    raise RuntimeError("所有更新源都失败了：\n" + "\n".join(failures))


def valid_update_proxy(text):
    """校验更新代理地址格式；空表示清空代理。返回 (是否合法, 提示)。"""
    value = (text or "").strip()
    if not value:
        return True, ""
    if not re.match(r"^(https?|socks5)://", value, re.I):
        return False, "代理地址需以 http://、https:// 或 socks5:// 开头，例如 http://127.0.0.1:7890"
    return True, value


def _apply_m7a_proxy(cfg, log=None):
    """把设置页填写的更新代理写入三月七 userdata/config.yaml（幂等 + 自动备份）。

    三月七官方只从配置文件读取 update_download_proxy，没有对应的命令行/环境变量，
    因此在执行 app_update 前临时写入；留空则清空，恢复直连。
    """
    proxy = ""
    try:
        proxy = str(cfg.get("settings", {}).get("m7a_update_proxy", "")).strip()
    except Exception:
        proxy = ""
    ok, reason = valid_update_proxy(proxy)
    if not ok:
        if log:
            log("更新代理格式不对，已忽略：%s" % reason)
        proxy = ""
    cwd = _task_dir(cfg, "三月七小助手",
                    r"D:/Mihoyo/March7thAssistant_v2025.4.18_full")
    candidates = [
        os.path.join(cwd, "userdata", "config.yaml"),
        os.path.join(cwd, "assets", "config", "config.yaml"),
    ]
    conf = next((p for p in candidates if os.path.isfile(p)), "")
    if not conf:
        if proxy and log:
            log("找不到三月七配置文件，无法写入更新代理：%s" % cwd)
        return
    try:
        with open(conf, "r", encoding="utf-8") as f:
            old = f.read()
    except Exception as exc:
        if log:
            log("读取三月七配置失败：%s" % exc)
        return
    key = "update_download_proxy"
    quoted = json.dumps(proxy, ensure_ascii=False)
    new, n = re.subn(r"(?m)^([ \t]*%s[ \t]*:[ \t]*)[^\r\n]*" % re.escape(key),
                     lambda m: m.group(1) + quoted, old)
    if n == 0:
        sep = "\r\n" if "\r\n" in old else "\n"
        new = old.rstrip("\r\n") + sep + "# 一键清日常写入的更新代理" + sep + \
            "%s: %s" % (key, quoted) + sep
    if new == old:
        return
    try:
        bak_dir = os.path.join(cwd, "userdata", "config_backups")
        os.makedirs(bak_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(conf, os.path.join(bak_dir, "config_%s.yaml.bak" % stamp))
    except Exception:
        pass
    try:
        with open(conf, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        if log:
            log("已写入三月七更新代理：%s" % (proxy or "(清空，直连)"))
    except Exception as exc:
        if log:
            log("写入三月七更新代理失败：%s" % exc)


def _download_file(url, dest, progress=None, timeout=60,
                   stall_seconds=0, stall_bytes=0):
    """单流下载。stall_seconds>0 时启用停滞熔断，避免慢源把任务拖死。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        done = 0
        stall_mark = time.time()
        stall_base = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(512 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
                if stall_seconds:
                    if done - stall_base > stall_bytes:
                        stall_base = done
                        stall_mark = time.time()
                    elif time.time() - stall_mark > stall_seconds:
                        raise RuntimeError("下载速度过低，已中止并准备换源")
    return dest


def _probe_speed(url, seconds=2.5, sample=1536 * 1024):
    """限时下载一小段用于测速，返回 KB/s；不可用返回 0。

    采样刻意压小（约 1.5MB / 2.5s），避免频繁探测触发镜像站限流。
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Range": "bytes=0-%d" % (sample - 1),
    })
    got = 0
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            while time.time() - start < seconds:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
    except Exception:
        return 0.0
    span = max(0.2, time.time() - start)
    return got / 1024.0 / span


def _rank_sources(sources, log=None):
    """并发测速后按速度从快到慢排序；全部不可用时保持原顺序。"""
    if len(sources) < 2:
        return list(sources)
    results = []
    lock = threading.Lock()

    def probe(label, url):
        kb = _probe_speed(url)
        with lock:
            results.append((kb, label, url))

    threads = [threading.Thread(target=probe, args=(l, u), daemon=True)
               for l, u in sources]
    for t in threads:
        t.start()
    for t in threads:
        t.join(12)
    results.sort(key=lambda item: -item[0])
    if log:
        log("测速结果：" + "、".join("%s %.0fKB/s" % (l, k) for k, l, _ in results))
    usable = [(l, u) for k, l, u in results if k > 0]
    dead = [(l, u) for k, l, u in results if k <= 0]
    return usable + dead


def _drop(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _download_multipart(url, dest, progress=None, log=None, workers=4,
                        timeout=30, stall_seconds=25, stall_bytes=400 * 1024):
    """分片并发下载。

    单个连接从 GitHub 往往只有几十 KB/s，多连接并行可以叠加数倍带宽。
    源不支持 Range 时自动退回单线程；整体吞吐长时间过低则中止，交给上层换源。
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def open_range(start, end):
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Range": "bytes=%d-%d" % (start, end),
        })
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)

    total = 0
    ranged = False
    try:
        with open_range(0, 0) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            matched = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range") or "")
            if matched:
                total = int(matched.group(1))
            ranged = (status == 206 and total > 0)
    except Exception:
        ranged = False

    if not ranged:
        if log:
            log("该源不支持分片，改用单线程下载。")
        return _download_file(url, dest, progress=progress, timeout=timeout,
                              stall_seconds=stall_seconds, stall_bytes=stall_bytes)

    part_size = max(2 * 1024 * 1024, total // workers)
    spans = []
    cursor = 0
    while cursor < total:
        end = min(cursor + part_size - 1, total - 1)
        spans.append((cursor, end))
        cursor = end + 1

    state = {"done": 0, "error": None, "abort": False}
    lock = threading.Lock()
    part_paths = ["%s.part%d" % (dest, i) for i in range(len(spans))]

    def part_size_of(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    # 上一轮换源留下的分片可以直接续传；但总长超过目标说明不是同一个包，全部作废
    if sum(part_size_of(p) for p in part_paths) > total:
        for p in part_paths:
            _drop(p)

    def worker(start, end, part_path):
        """单片下载；中断后按已落盘大小续传，最多 3 次。"""
        need = end - start + 1
        last_exc = None
        for attempt in range(1, 4):
            if state["abort"]:
                return
            have = part_size_of(part_path)
            if have >= need:
                return
            if have and attempt == 1:
                mode = "ab"          # 复用上次残留，续传
            else:
                mode = "wb"
                have = 0
                if os.path.exists(part_path):
                    _drop(part_path)
            try:
                with open_range(start + have, end) as resp:
                    status = getattr(resp, "status", None) or resp.getcode()
                    if status != 206:
                        raise RuntimeError("该源返回 %s，不支持分片" % status)
                    crange = resp.headers.get("Content-Range") or ""
                    if not crange.startswith("bytes %d-" % (start + have)):
                        raise RuntimeError("分片响应区间不符：%s" % crange)
                    with open(part_path, mode) as fh:
                        while True:
                            if state["abort"]:
                                return
                            chunk = resp.read(512 * 1024)
                            if not chunk:
                                break
                            fh.write(chunk)
                if part_size_of(part_path) >= need:
                    return
                last_exc = RuntimeError("分片 %d 未下满" % start)
            except Exception as exc:
                last_exc = exc
                if state["abort"]:
                    return
                time.sleep(min(4, 1.2 * attempt))
        with lock:
            if state["error"] is None:
                state["error"] = last_exc or RuntimeError("分片下载失败")
        state["abort"] = True

    threads = []
    for idx, (start, end) in enumerate(spans):
        t = threading.Thread(target=worker, args=(start, end, part_paths[idx]),
                             daemon=True)
        t.start()
        threads.append(t)

    last_push = 0.0
    stall_mark = time.time()
    stall_base = 0
    while any(t.is_alive() for t in threads):
        now = time.time()
        # 进度以各分片实际落盘大小为准，续传/重试都不会虚高
        done_now = sum(part_size_of(p) for p in part_paths)
        if progress and now - last_push > 0.3:
            last_push = now
            progress(done_now, total)
        if done_now - stall_base > stall_bytes:
            stall_base = done_now
            stall_mark = now
        elif now - stall_mark > stall_seconds:
            with lock:
                if state["error"] is None:
                    state["error"] = RuntimeError("下载速度过低，已中止并准备换源")
            state["abort"] = True
            break
        time.sleep(0.2)
    for t in threads:
        t.join(5)

    if state["error"] is not None or state["abort"]:
        # 保留已下分片：换下一个源时能接着下，不必从头再来
        raise state["error"] or RuntimeError("下载被中止")

    try:
        for i, (start, end) in enumerate(spans):
            need = end - start + 1
            if not os.path.exists(part_paths[i]) or os.path.getsize(part_paths[i]) != need:
                raise RuntimeError("分片 %d 大小异常，下载不完整" % i)
        with open(dest, "wb") as out:
            for p in part_paths:
                with open(p, "rb") as fh:
                    shutil.copyfileobj(fh, out, 1024 * 1024)
        if os.path.getsize(dest) != total:
            raise RuntimeError("下载不完整（%d/%d 字节）" % (os.path.getsize(dest), total))
    finally:
        for p in part_paths:
            _drop(p)
    if progress:
        progress(total, total)
    return dest


def _safe_extract_zip(zip_path, target_dir):
    unsafe = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            parts = name.split("/")
            if (name.startswith("/") or re.match(r"^[A-Za-z]:", name)
                    or ".." in parts):
                unsafe.append(info.filename)
        if unsafe:
            raise RuntimeError("更新包包含不安全路径，已停止解压：%s" % unsafe[:3])
        os.makedirs(target_dir, exist_ok=True)
        zf.extractall(target_dir)


def _find_exe(root, filename):
    target = filename.lower()
    for dirpath, _dirs, files in os.walk(root):
        # 只看包的前两层，避免钻进缓存目录。
        depth = os.path.relpath(dirpath, root).count(os.sep)
        if os.path.relpath(dirpath, root) == ".":
            depth = 0
        if depth > 2:
            continue
        for f in files:
            if f.lower() == target:
                return os.path.join(dirpath, f)
    return ""


def _copy_user_data(old_root, new_root):
    """把用户数据目录合到新版本目录；冲突时以用户的旧文件为准。"""
    copied = []
    for folder in ("config", "history", "userdata", "cache", "debug"):
        src = os.path.join(old_root, folder)
        dst = os.path.join(new_root, folder)
        if not os.path.isdir(src) or os.path.isfile(dst):
            continue
        try:
            shutil.copytree(src, dst, dirs_exist_ok=True)
            copied.append(folder)
        except Exception:
            continue
    return copied


def _download_with_fallback(sources, dest, progress=None, log=None):
    """先测速排序，再分片并发下载；慢源会被熔断并自动换下一个。"""
    errors = []
    for label, url in _rank_sources(sources, log=log):
        try:
            if log:
                log("下载源：%s" % label)
            _download_multipart(url, dest, progress=progress, log=log)
            return label
        except Exception as exc:
            errors.append("%s(%s)" % (label, type(exc).__name__))
            if log:
                log("%s 下载失败，换下一个源：%s" % (label, exc))
    # 所有源都失败，清掉残留分片，避免占空间
    for leftover in glob.glob(glob.escape(dest) + ".part*"):
        _drop(leftover)
    raise RuntimeError("所有下载源都失败：" + "、".join(errors))


def _open_maaend_fallback(exe, workdir, log=None, reason=""):
    """自动下载走不通时，直接打开 MaaEnd，用它自己的更新菜单完成。"""
    if log:
        log("自动更新不可用（%s），改为打开 MaaEnd。" % reason)
    if not os.path.isfile(exe):
        raise RuntimeError("MaaEnd.exe 不存在，无法改用直接打开：%s" % exe)
    launch_process(exe, "", workdir, elevated=True)
    return "started", ("已打开 MaaEnd，请在它的窗口里完成更新；"
                       "完成后回来点「重新检查」。")


def _maaend_update(cfg, log=None, progress=None):
    """MaaEnd 用 GitHub Release 官方包更新，并自动把 daily_runner 指向新版本。"""
    exe = _task_exe(cfg, "MAA-End",
                    r"D:/程序/MaaEnd-win-x86_64-v1.12.3/MaaEnd.exe")
    if not os.path.isfile(exe):
        raise FileNotFoundError("找不到 MaaEnd.exe：%s" % exe)
    if process_running(os.path.basename(exe)):
        raise RuntimeError("MaaEnd 正在运行，请先关闭它再更新")
    old_root = os.path.dirname(exe)
    try:
        data = _http_json("https://api.github.com/repos/MaaEnd/MaaEnd/releases/latest",
                          timeout=20)
        tag = (data.get("tag_name") or "").strip()
        assets = data.get("assets") or []
        asset = ""
        for item in assets:
            name = item.get("name", "")
            if name.startswith("MaaEnd-win-x86_64-") and name.lower().endswith(".zip"):
                asset = name
                break
        if not tag or not asset:
            raise RuntimeError("没有找到 MaaEnd 的 Windows x64 官方更新包")
        version = tag.lstrip("v")
        parent = os.path.dirname(old_root.rstrip("\\/"))
        target_root = os.path.join(parent, "MaaEnd-win-x86_64-" + version)

        if os.path.isdir(target_root):
            if log:
                log("发现本地已有 %s，直接切换并迁移配置。" % tag)
        else:
            direct = "https://github.com/MaaEnd/MaaEnd/releases/download/%s/%s" % (tag, asset)
            sources = [
                ("官方 GitHub", direct),
                ("加速源 ghfast", "https://ghfast.top/" + direct),
                ("加速源 gh-proxy", "https://gh-proxy.com/" + direct),
                ("加速源 ghproxy", "https://ghproxy.net/" + direct),
            ]
            fd, tmp = tempfile.mkstemp(prefix="maaend-", suffix=".zip", dir=parent)
            os.close(fd)
            try:
                if log:
                    log("正在下载 MaaEnd 官方更新包 %s ..." % asset)
                if progress:
                    progress(0, 0)  # 通知界面开始显示进度条
                used = _download_with_fallback(sources, tmp, progress=progress, log=log)
                if log:
                    log("下载完成（%s），正在解压到 %s" % (used, target_root))
                _safe_extract_zip(tmp, target_root)
            finally:
                if progress:
                    progress(-1, 0)  # 无论成功失败都收起进度条
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
    except Exception as exc:
        return _open_maaend_fallback(exe, old_root, log, str(exc))

    new_exe = _find_exe(target_root, "MaaEnd.exe")
    if not new_exe:
        return _open_maaend_fallback(exe, old_root, log, "解压后没找到 MaaEnd.exe")
    new_root = os.path.dirname(new_exe)
    copied = _copy_user_data(old_root, new_root)
    task = _task_for(cfg, "MAA-End")
    if task:
        task["exe"] = new_exe.replace("\\", "/")
        task["workdir"] = new_root.replace("\\", "/")
        if not save_config(cfg):
            raise RuntimeError("MaaEnd 已解压，但保存 DailyRunner 配置失败，请手动改启动路径")
    migrated = ("，已迁移 %s" % "/".join(copied)) if copied else ""
    return "done", "已更新到 %s%s；启动路径已自动切换，无需重新配置。" % (tag, migrated)


def _maa_update(cfg, log=None, progress=None):
    """MAA 用 GitHub Release 官方包原地覆盖更新，保留 config 等用户数据。

    不能直接启动 MAA.Updater.exe —— 它是 MAA 内部专用更新器，被外部手动启动会弹窗
    "不应被手动启动"并拒绝。这里改为自行下载官方 zip 覆盖，等价于官方更新。
    """
    exe = _task_exe(cfg, "MAA", r"D:/程序/MAA-v6.5.1-win-x64/MAA.exe")
    if not os.path.isfile(exe):
        raise FileNotFoundError("找不到 MAA.exe：%s" % exe)
    if process_running(os.path.basename(exe)):
        raise RuntimeError("MAA 正在运行，请先关闭它再更新")
    root = os.path.dirname(exe)
    data = _http_json("https://api.github.com/repos/MaaAssistantArknights/MaaAssistantArknights/releases/latest",
                      timeout=20)
    tag = (data.get("tag_name") or "").strip()
    assets = data.get("assets") or []
    asset = ""
    for item in assets:
        name = item.get("name", "")
        low = name.lower()
        # 只取 Windows x64 正式包，排除 arm64 / sha256 / 调试符号包
        if ("win-x64" in low and low.endswith(".zip")
                and "sha256" not in low and "debugsymbol" not in low):
            asset = name
            break
    if not tag or not asset:
        raise RuntimeError("没有找到 MAA 的 Windows x64 官方更新包")
    direct = ("https://github.com/MaaAssistantArknights/MaaAssistantArknights/"
              "releases/download/%s/%s" % (tag, asset))
    sources = [
        ("官方 GitHub", direct),
        ("加速源 ghfast", "https://ghfast.top/" + direct),
        ("加速源 gh-proxy", "https://gh-proxy.com/" + direct),
        ("加速源 ghproxy", "https://ghproxy.net/" + direct),
    ]
    parent = os.path.dirname(root.rstrip("\\/")) or root
    fd, tmp = tempfile.mkstemp(prefix="maa-", suffix=".zip", dir=parent)
    os.close(fd)
    extract_dir = tempfile.mkdtemp(prefix="maa-extract-", dir=parent)
    try:
        if log:
            log("正在下载 MAA 官方更新包 %s ..." % asset)
        if progress:
            progress(0, 0)
        used = _download_with_fallback(sources, tmp, progress=progress, log=log)
        if log:
            log("下载完成（%s），正在解压 ..." % used)
        _safe_extract_zip(tmp, extract_dir)
        # 官方包可能带一层顶层目录，先定位真正的 MAA.exe 所在根目录
        src_exe = _find_exe(extract_dir, "MAA.exe")
        if not src_exe:
            raise RuntimeError("更新包里没有 MAA.exe，已停止更新")
        src_root = os.path.dirname(src_exe)
        if log:
            log("正在覆盖安装到 %s（保留 config 等用户数据）" % root)
        # 显式忽略用户数据目录，即使官方包意外带上也不会覆盖用户设置
        shutil.copytree(src_root, root, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("config", "debug", "cache"))
    finally:
        if progress:
            progress(-1, 0)
        for p in (tmp, extract_dir):
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    new_exe = _find_exe(root, "MAA.exe")
    if not new_exe:
        raise RuntimeError("更新后没找到 MAA.exe，请检查目录：%s" % root)
    return "done", "已更新到 %s；配置和设置均已保留，直接运行即可。" % tag


M7A_UPDATE_ASSET = "March7thAssistant_full.7z"
M7A_UPDATE_MIRRORS = (
    "https://hk.gh-proxy.com/",
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
)


def _m7a_direct_update(cfg, tag, log=None, progress=None):
    """用 GitHub Release 官方完整包更新三月七，并核验版本号（保留 userdata）。"""
    exe = _task_exe(cfg, "三月七小助手",
                    r"D:/Mihoyo/March7thAssistant_v2025.4.18_full/m7a.exe")
    root = os.path.dirname(exe)
    if not os.path.isfile(exe):
        raise FileNotFoundError("找不到 m7a.exe：%s" % exe)
    busy = any_process_running("March7th Assistant.exe;March7th Launcher.exe;"
                               "March7th Updater.exe;m7a.exe")
    if busy:
        raise RuntimeError("三月七相关程序（%s）正在运行，请先关闭再更新" % busy)
    seven_zip = os.path.join(root, "assets", "binary", "7za.exe")
    if not os.path.isfile(seven_zip):
        raise FileNotFoundError("找不到三月七自带的解压程序 7za.exe")
    direct = ("https://github.com/moesnow/March7thAssistant/releases/download/%s/%s"
              % (tag, M7A_UPDATE_ASSET))
    sources = [("加速源 hk.gh-proxy", M7A_UPDATE_MIRRORS[0] + direct),
               ("官方 GitHub", direct)]
    for mirror in M7A_UPDATE_MIRRORS[1:]:
        label = mirror.strip("/").split("//")[-1]
        sources.append(("加速源 %s" % label, mirror + direct))
    parent = os.path.dirname(root.rstrip("\\/")) or root
    fd, tmp = tempfile.mkstemp(prefix="m7a-", suffix=".7z", dir=parent)
    os.close(fd)
    extract_dir = tempfile.mkdtemp(prefix="m7a-extract-", dir=parent)
    try:
        if log:
            log("正在下载三月七官方完整包（约 470 MB，多源测速 + 分片并发）...")
        if progress:
            progress(0, 0)
        used = _download_with_fallback(sources, tmp, progress=progress, log=log)
        if log:
            log("下载完成（%s），正在解压..." % used)
        r = subprocess.run([seven_zip, "x", "-y", "-o" + extract_dir, tmp],
                           capture_output=True, timeout=900, **sub_kwargs())
        if r.returncode != 0:
            raise RuntimeError("官方完整包解压失败：%s" %
                               _short_tail(_decode_cmd_text(r.stdout or r.stderr), 160))
        src_exe = _find_exe(extract_dir, "m7a.exe")
        if not src_exe:
            raise RuntimeError("更新包里没有 m7a.exe，已停止更新")
        src_root = os.path.dirname(src_exe)
        preserve = {"userdata", "config", "settings", "temp", "cache", "logs"}
        src_norm = os.path.normcase(os.path.normpath(src_root))

        def ignore_top(dirpath, names):
            if os.path.normcase(os.path.normpath(dirpath)) != src_norm:
                return []
            return [n for n in names
                    if n.lower() in preserve or n.lower().endswith(".bak")]

        if log:
            log("正在覆盖安装到 %s（保留 userdata 等用户数据）" % root)
        shutil.copytree(src_root, root, dirs_exist_ok=True, ignore=ignore_top)
    finally:
        if progress:
            progress(-1, 0)
        for p in (tmp, extract_dir):
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    new_ver = _m7a_version(exe)
    if _ver_tuple(new_ver) != _ver_tuple(tag):
        raise RuntimeError("更新后版本仍是 %s（目标 %s），未确认更新成功" %
                           (new_ver or "?", tag))
    return "done", "已更新到 %s（官方完整包，用户数据已保留）" % new_ver


def perform_update(name, cfg, log=None, progress=None):
    """执行单项更新，返回 (状态, 说明)。状态 done/started/failed。"""
    cfg = cfg or {}
    if name == "原神 · BetterGI":
        exe = _task_exe(cfg, "BetterGenshinImpact (BGI)",
                        r"D:/Mihoyo/BetterGI/BetterGI/BetterGI.exe")
        root = os.path.dirname(exe)
        return _launch_updater(os.path.join(root, "BetterGI.update.exe"), root, log=log)
    if name == "崩铁 · 三月七":
        exe = _task_exe(cfg, "三月七小助手",
                        r"D:/Mihoyo/March7thAssistant_v2025.4.18_full/m7a.exe")
        root = os.path.dirname(exe)
        try:
            tag = _github_latest_tag("Moesnow/March7thAssistant")
            return _m7a_direct_update(cfg, tag, log=log, progress=progress)
        except Exception as first_exc:
            err = _short_tail(str(first_exc), 220)
            if log:
                log("三月七官方完整包自动更新失败（%s），尝试官方更新器 ..." % err)
        # 回退：m7a.exe app_update 只是异步拉起更新器，退出码 0 不代表更新完成
        _apply_m7a_proxy(cfg, log=log)
        try:
            _run_update_command([exe, "app_update"], cwd=root, timeout=120)
        except Exception as exc:
            raise RuntimeError("三月七更新失败：%s；官方更新器也启动失败：%s" %
                               (err, _short_tail(str(exc), 160)))
        updater_alive = False
        for _ in range(8):
            if process_running("March7th Updater.exe"):
                updater_alive = True
                break
            time.sleep(0.5)
        if updater_alive:
            return "started", ("官方完整包自动下载失败（%s）；已启动官方独立更新器，"
                               "但它需从 GitHub 下载约 470 MB，当前网络较慢，尚未更新成功。"
                               "完成后请点「重新检查」确认。" % err)
        raise RuntimeError("三月七未更新成功：%s；官方更新器未能持续运行"
                           "（可在「设置 → 脚本更新」填代理后重试）。" % err)
    if name == "绝区零 · 一条龙":
        repo = _task_dir(cfg, "绝区零一条龙", r"D:/Mihoyo/ZenlessZoneZero-OneDragon")
        return _git_pull_update(repo, log=log)
    if name == "终末地 · MaaEnd":
        return _maaend_update(cfg, log=log, progress=progress)
    if name == "明日方舟 · MAA":
        return _maa_update(cfg, log=log, progress=progress)
    if name == "碧蓝航线 · ALAS":
        repo = _task_dir(cfg, "ALAS", r"D:/程序/AzurLaneAutoScript")
        return _git_pull_update(repo, log=log)
    return "failed", "没有为 %s 配置自动更新方式" % name


class RoundButton(tk.Canvas):
    """圆角按钮，用 Canvas 绘制，不依赖第三方主题库。"""

    def __init__(self, master, text, command=None, width=104, height=34,
                 fill=None, active=None, fg=None,
                 font=None, radius=8, **kw):
        # 圆角外的画布底色跟随父容器，避免深色界面露出白块
        try:
            parent_bg = master.cget("bg")
        except Exception:
            parent_bg = UI["surface"]
        super().__init__(master, width=width, height=height,
                         highlightthickness=0, bd=0, bg=parent_bg, **kw)
        fill = fill or UI["surface_alt"]
        active = active or UI["line"]
        fg = fg or UI["text"]
        self.command = command
        self.fill = fill
        self.active = active
        self.fg = fg
        self.state = "normal"
        self.r = radius
        self._font = font or ("MiSans", 10)
        self._draw()
        self.label = self.create_text(width / 2, height / 2 + 1, text=text,
                                      font=self._font, fill=fg)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def _draw(self):
        w = int(self.cget("width"))
        h = int(self.cget("height"))
        r = self.r
        self.delete("bg")
        parts = [
            self.create_arc(0, 0, 2 * r, 2 * r, start=90, extent=90, style="pieslice"),
            self.create_arc(w - 2 * r, 0, w, 2 * r, start=0, extent=90, style="pieslice"),
            self.create_arc(0, h - 2 * r, 2 * r, h, start=180, extent=90, style="pieslice"),
            self.create_arc(w - 2 * r, h - 2 * r, w, h, start=270, extent=90, style="pieslice"),
            self.create_rectangle(r, 0, w - r, h),
            self.create_rectangle(0, r, w, h - r),
        ]
        for item in parts:
            self.itemconfigure(item, tags="bg", outline="")
        self.itemconfigure("bg", fill=self.fill)
        self.tag_lower("bg")

    def _on_enter(self, event=None):
        if self.state == "normal":
            self.itemconfigure("bg", fill=self.active)
            self.configure(cursor="hand2")

    def _on_leave(self, event=None):
        self.itemconfigure("bg", fill=self.fill if self.state == "normal" else UI["surface_alt"])
        self.configure(cursor="")

    def _on_click(self, event=None):
        if self.state == "normal" and self.command:
            self.command()

    def set_state(self, state):
        self.state = state
        if state == "disabled":
            self.itemconfigure("bg", fill=UI["surface_alt"])
            self.itemconfigure(self.label, fill=UI["muted"])
            self.configure(cursor="")
        else:
            self.itemconfigure("bg", fill=self.fill)
            self.itemconfigure(self.label, fill=self.fg)


class NavButton(tk.Canvas):
    """侧边导航按钮：图标 + 文案，选中态使用强调色。"""

    def __init__(self, master, icon, text, command=None, width=92, height=62):
        super().__init__(master, width=width, height=height, bg=UI["nav"],
                         highlightthickness=0, bd=0)
        self.command = command
        self.active = False
        self.bg_shape = round_poly(self, 8, 6, width - 8, height - 6, 12,
                                   fill=UI["nav"], outline="")
        self.icon_item = self.create_text(width / 2, height / 2 - 9, text=icon,
                                          font=("MiSans", 15), fill=UI["muted"])
        self.text_item = self.create_text(width / 2, height / 2 + 12, text=text,
                                          font=("MiSans", 9), fill=UI["muted"])
        self.tag_raise(self.icon_item)
        self.tag_raise(self.text_item)
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.set_active(False)

    def _click(self, _event=None):
        if self.command:
            self.command()

    def _enter(self, _event=None):
        if not self.active:
            self.itemconfigure(self.bg_shape, fill=UI["nav_hover"])
            self.configure(cursor="hand2")

    def _leave(self, _event=None):
        self.set_active(self.active)

    def set_active(self, active):
        self.active = bool(active)
        self.itemconfigure(self.bg_shape,
                           fill=UI["accent"] if self.active else UI["nav"])
        color = "#FFFFFF" if self.active else UI["muted"]
        self.itemconfigure(self.icon_item, fill=color)
        self.itemconfigure(self.text_item, fill=color)
        self.configure(cursor="")


def now_str():
    return datetime.now().strftime("%H:%M:%S")


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def task_result(ok, status, reason=""):
    """结构化运行结果：ok 决定是否继续本轨道，status 决定是否算今日成功。"""
    return {"ok": bool(ok), "status": status, "reason": reason or "", "time": now_str()}


def ensure_daily(cfg, persist=True):
    """确保当天的结果记录存在；跨天自动清空昨天的完成状态。"""
    daily = cfg.get("daily")
    if not isinstance(daily, dict):
        daily = {}
    changed = daily.get("date") != today_str()
    if changed:
        daily = {"date": today_str(), "results": {}}
    if not isinstance(daily.get("results"), dict):
        daily["results"] = {}
        changed = True
    cfg["daily"] = daily
    if changed and persist:
        save_config(cfg)
    return daily


def merge_daily_results(cfg, results):
    """把本次运行结果并入当天记录并返回失败项；自动跳过已停止的任务。"""
    daily = ensure_daily(cfg, persist=False)
    merged = daily.setdefault("results", {})
    failed = []
    for name, info in (results or {}).items():
        if not isinstance(info, dict):
            info = {"status": "fail" if not info else "ok", "reason": ""}
        status = info.get("status", "ok" if info.get("ok") else "fail")
        if status == "cancelled":
            continue
        record = {
            "status": status,
            "time": info.get("time") or now_str(),
            "reason": info.get("reason") or "",
        }
        merged[name] = record
        if status != "ok":
            failed.append((name, record))
    save_config(cfg)
    return failed


def load_config():
    if CONFIG_PATH.exists():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg.get("tasks"), list):
                settings = dict(DEFAULT_SETTINGS)
                settings.update(cfg.get("settings", {}))
                cfg["settings"] = settings
                for task in cfg["tasks"]:
                    if isinstance(task, dict):
                        task.setdefault("run_as_admin", True)
                        task.setdefault("click_start", False)
                        task.setdefault("click_x", 0)
                        task.setdefault("click_y", 0)
                        task.setdefault("click_delay", 10)
                return cfg
        except Exception as exc:  # 配置损坏时回退到默认
            print("配置文件读取失败，使用默认配置：%s" % exc)
    return {"settings": dict(DEFAULT_SETTINGS), "tasks": [dict(t) for t in DEFAULT_TASKS]}


def save_config(cfg):
    try:
        # 覆盖前留一份备份（只保留最近 5 份），任务被误改时可找回
        if CONFIG_PATH.exists():
            try:
                backup_dir = CONFIG_PATH.parent / "config_backups"
                backup_dir.mkdir(exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                shutil.copy2(CONFIG_PATH, backup_dir / ("config_%s.json" % stamp))
                for old in sorted(backup_dir.glob("config_*.json"))[:-5]:
                    old.unlink()
            except Exception:
                pass
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as exc:
        print("配置保存失败：%s" % exc)
        return False


def split_names(text):
    return [x.strip() for x in text.replace(",", ";").replace("\n", ";").split(";") if x.strip()]


# 失败日志的诊断线索：关键词命中后给出人话解释，帮助判断是不是游戏更新引起的
FAIL_CLUES = (
    (("识别失败", "无法识别", "匹配失败", "找不到模板", "template match", "match failed"),
     "画面识别失败（游戏更新后界面变化最常见）"),
    (("adb", "offline", "device not found", "连接失败", "无法连接", "disconnected"),
     "模拟器 / ADB 连接异常"),
    (("minitouch", "maatouch", "触控", "touch injection"),
     "触控注入异常（可在脚本设置里换 MaaTouch / ADB Input）"),
    (("traceback", "unhandled exception", "未处理异常", "进程异常退出"),
     "脚本内部异常"),
    (("版本过旧", "需要更新", "新版本", "update available", "outdated"),
     "脚本可能需要更新"),
)


def game_exe_paths(process_names):
    """查询正在运行的游戏进程对应的 exe 路径（尽力而为，失败返回空列表）。"""
    names = [n for n in split_names(process_names) if n]
    if not names:
        return []
    try:
        cond = " -or ".join("$_.Name -eq '%s'" % n.replace("'", "''") for n in names)
        cmd = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
               "Get-CimInstance Win32_Process | Where-Object { %s } | "
               "Select-Object -ExpandProperty ExecutablePath" % cond)
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="ignore", timeout=12, **sub_kwargs())
        return [line.strip() for line in (out.stdout or "").splitlines() if line.strip()]
    except Exception:
        return []


def detect_game_update(task):
    """游戏 exe 明显新于脚本 exe 时给出提示（不依赖历史记录）。"""
    script = task.get("exe", "")
    try:
        script_mtime = os.path.getmtime(script)
    except (OSError, TypeError):
        return ""
    for path in game_exe_paths(task.get("game_process", "")):
        try:
            game_mtime = os.path.getmtime(path)
        except OSError:
            continue
        if game_mtime > script_mtime + 86400:
            return ("游戏程序比脚本新（游戏 %s / 脚本 %s），脚本可能还没适配这次游戏更新"
                    % (datetime.fromtimestamp(game_mtime).strftime("%Y-%m-%d"),
                       datetime.fromtimestamp(script_mtime).strftime("%Y-%m-%d")))
    return ""


def _candidate_logs(base, max_depth=2):
    """在脚本目录/工作目录浅层找近期日志文件。"""
    found = []
    if not base or not os.path.isdir(base):
        return found
    for dirpath, dirs, files in os.walk(base):
        depth = os.path.relpath(dirpath, base).count(os.sep)
        if depth >= max_depth:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d.lower() not in ("__pycache__", "node_modules", ".git")]
        for name in files:
            if not name.lower().endswith((".log", ".txt")):
                continue
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size > 32 * 1024 * 1024:
                continue
            found.append((st.st_mtime, path))
    return found


def diagnose_script_log(exe, workdir):
    """读取最近日志的尾部，返回可读的失败线索（空字符串表示没有线索）。"""
    candidates = []
    for base in (os.path.dirname(exe or ""), workdir or ""):
        candidates.extend(_candidate_logs(base))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: -item[0])
    newest = candidates[0][0]
    if time.time() - newest > 6 * 3600:
        return ""  # 日志很久没动，说明这次根本没跑到脚本内部
    hints = []
    for _mtime, path in candidates[:3]:
        try:
            with open(path, "rb") as fh:
                fh.seek(max(0, os.path.getsize(path) - 128 * 1024))
                text = fh.read().decode("utf-8", errors="ignore").lower()
        except OSError:
            continue
        for keywords, hint in FAIL_CLUES:
            if any(k.lower() in text for k in keywords) and hint not in hints:
                hints.append(hint)
    return "；".join(hints[:2])


def diagnose_failure(task):
    """失败时综合游戏更新与日志线索，给出可执行的提示。"""
    hints = []
    update_hint = detect_game_update(task)
    if update_hint:
        hints.append(update_hint)
    log_hint = diagnose_script_log(task.get("exe", ""), task.get("workdir", ""))
    if log_hint:
        hints.append("日志线索：" + log_hint)
    if hints:
        hints.append("建议先点「检查更新」更新脚本，再重新运行一次")
    return "；".join(hints)


def tasklist_text():
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True, **sub_kwargs(),
                             encoding="utf-8", errors="ignore", timeout=10)
        return out.stdout or ""
    except Exception:
        return ""


def process_running(name):
    text = tasklist_text()
    low = name.lower()
    for line in text.splitlines():
        if line.strip().lower().startswith(low + " "):
            return True
    return False


def any_process_running(names):
    for name in split_names(names):
        if process_running(name):
            return name
    return None


def port_in_use(port):
    """检测本机 TCP 端口是否已被监听。返回占用者 PID（查不到返回 -1，空闲返回 0）。"""
    try:
        port = int(port)
    except Exception:
        return 0
    if port <= 0:
        return 0
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    busy = s.connect_ex(("127.0.0.1", port)) == 0
    s.close()
    if not busy:
        return 0
    # 用 netstat 找出监听该端口的 PID
    try:
        out = subprocess.run("netstat -ano -p tcp", shell=True, capture_output=True,
                             text=True, encoding="utf-8", errors="ignore", timeout=15,
                             **sub_kwargs()).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[3].upper() == "LISTENING" and
                    parts[1].endswith(":%d" % port) and parts[4].isdigit()):
                return int(parts[4])
    except Exception:
        pass
    return -1


_ADB_CACHE = {}


def _adb_run(adb_path, args, timeout=8):
    cmd = '"%s" %s' % (adb_path, args)
    out = subprocess.run(cmd, shell=True, capture_output=True, text=True, **sub_kwargs(),
                         encoding="utf-8", errors="ignore", timeout=timeout)
    return (out.stdout or "") + (out.stderr or "")


def _pick_serial(text):
    serials = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials[0] if serials else ""


def adb_serial(adb_path):
    """挑一台在线设备；没在线设备时，主动连一下常见模拟器地址。"""
    cached = _ADB_CACHE.get(adb_path)
    if cached and time.time() - cached[1] < 8:
        return cached[0]
    serial = ""
    try:
        serial = _pick_serial(_adb_run(adb_path, "devices"))
        if not serial:
            for addr in ("127.0.0.1:16384", "127.0.0.1:5555"):
                _adb_run(adb_path, "connect %s" % addr, timeout=3)
            serial = _pick_serial(_adb_run(adb_path, "devices"))
    except Exception:
        serial = ""
    _ADB_CACHE[adb_path] = (serial, time.time())
    return serial


def adb_pids(adb_path, package):
    """查模拟器里某个包名的进程。多开/多设备时自动带上 -s 指定设备。"""
    if not adb_path or not package:
        return []
    try:
        serial = adb_serial(adb_path)
        args = ("-s %s " % serial if serial else "") + "shell pidof %s" % package
        out = _adb_run(adb_path, args)
        return [x for x in out.split() if x.isdigit()]
    except Exception:
        return []


def _run_hidden(cmdline, timeout=10):
    """隐藏窗口执行一行命令，返回 stdout；失败或超时返回空串。"""
    try:
        r = subprocess.run(cmdline, shell=True, capture_output=True, text=True,
                           encoding="utf-8", errors="ignore", timeout=timeout,
                           **sub_kwargs())
        return r.stdout or ""
    except Exception:
        return ""


def find_mumu_manager(adb_path):
    """从已配置的 adb 路径反推 MuMuManager.exe（MuMu 12 的命令行管理器）。
    adb 位于 <MuMu根目录>\\shell\\adb.exe，管理器位于 <MuMu根目录>\\nx_main\\MuMuManager.exe。
    这样小白不用手动填模拟器路径，换电脑/换盘符也能自动找到。"""
    if not adb_path:
        return ""
    adb = os.path.abspath(adb_path)
    root = os.path.dirname(os.path.dirname(adb))
    for rel in ("nx_main\\MuMuManager.exe", "MuMuManager.exe"):
        p = os.path.join(root, rel)
        if os.path.exists(p):
            return p
    return ""


def _mumu_info(manager, idx=0):
    """读取 MuMuManager info -v N 的 JSON；失败返回空 dict。"""
    try:
        out = _run_hidden('"%s" info -v %d' % (manager, idx), timeout=10)
        d = json.loads(out)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _mumu_vm_started(info):
    """从 info 结果判断虚拟机/安卓是否已开始启动。

    返回 True/False；字段缺失或解析失败返回 None（无法判定，保守不做清理）。
    """
    if not isinstance(info, dict):
        return None
    if "is_android_started" in info or "is_process_started" in info:
        return bool(info.get("is_android_started") or info.get("is_process_started"))
    return None


def mumu_android_started(manager, idx=0):
    """查询指定 MuMu 实例的安卓系统是否已真正启动（而非只开了主界面）。"""
    return bool(_mumu_info(manager, idx).get("is_android_started"))


def _mumu_main_running():
    """MuMu 主窗口进程（MuMuNxMain.exe）是否还在。"""
    try:
        r = subprocess.run(["tasklist", "/NH", "/FI", "IMAGENAME eq MuMuNxMain.exe"],
                           capture_output=True, timeout=5, **sub_kwargs())
        return b"mumunxmain.exe" in (r.stdout or b"").lower()
    except Exception:
        return False


def _mumu_close_main(manager):
    """关掉 MuMu 主窗口壳（主窗口卡住时会吞掉 launch 命令）。"""
    try:
        _run_hidden('"%s" main close' % manager, timeout=15)
        return True
    except Exception:
        return False


def _mumu_launch(manager, idx=0):
    """下达一次 MuMu 启动命令；errcode 非 0 视为失败。"""
    out = _run_hidden('"%s" control -v %d launch' % (manager, idx), timeout=20)
    try:
        d = json.loads(out)
        if isinstance(d, dict) and int(d.get("errcode", 0) or 0) != 0:
            return False
    except Exception:
        pass
    return True


def ensure_emulator(adb_path, log, stop_event, wait_seconds=180):
    """需要模拟器的任务开始前，自动启动 MuMu 实例 0 并等 ADB 连上。

    处理 MuMu「主窗口空壳卡死」：主窗口进程（MuMuNxMain.exe）还在、但虚拟机
    没启动时，control launch 会返回成功（errcode 0）却什么都不做——实测复现于
    shutdown 之后；PTCG 脚本助手也遇到同一问题并改用 main close 清理。
    这里的处理：
      1) 启动前：主窗口在且实例/安卓都未启动 → 先 main close 清掉空壳；
      2) 启动后 15 秒虚拟机进程还没起 → 再清一次并重发一次 launch（最多一次）；
      3) info 字段缺失/异常时保守不动作，不打断正常冷启动。
    """
    manager = find_mumu_manager(adb_path)
    if not manager:
        log("没能自动找到模拟器管理工具，若模拟器没开请先手动打开它", "WARN")
        return
    info = _mumu_info(manager, 0)
    if info.get("is_android_started"):
        log("MuMu 模拟器已经在运行", "OK")
        # 已经在跑但窗口可能被最小化/藏在后面：把模拟器画面调出来
        focus_mumu_window(timeout=2.0)
        launched_at = None
    else:
        if _mumu_vm_started(info) is False and _mumu_main_running():
            log("检测到残留的 MuMu 主窗口空壳，先关闭再启动模拟器", "WARN")
            _mumu_close_main(manager)
            time.sleep(1.0)
        log("正在自动启动 MuMu 模拟器（实例 0）...", "INFO")
        _mumu_launch(manager, 0)
        launched_at = time.monotonic()

    recovered = False
    end = time.monotonic() + wait_seconds
    online = False
    while time.monotonic() < end:
        if stop_event.is_set():
            return
        if adb_serial(adb_path):
            online = True
            break
        if (launched_at is not None and not recovered
                and time.monotonic() - launched_at >= 15):
            if _mumu_vm_started(_mumu_info(manager, 0)) is False:
                log("MuMu 启动命令已返回但虚拟机没起来（主窗口卡住），"
                    "关闭主窗口后重新拉起...", "WARN")
                _mumu_close_main(manager)
                time.sleep(1.0)
                _mumu_launch(manager, 0)
                recovered = True
                launched_at = time.monotonic()
            else:
                # 虚拟机进程已起（正在冷启动）或无法判定：不再重复下达启动命令
                launched_at = None
        stop_event.wait(3)
    if online:
        log("模拟器 ADB 已连上，等桌面服务起来...", "OK")
        stop_event.wait(10)
        # 模拟器可能被后台方式/最小化拉起，这里把它的窗口恢复到前台
        focus_mumu_window(timeout=2.0)
    else:
        log("等模拟器连上 ADB 超时，脚本会自己再试", "WARN")


def terminate_tree(pid):
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=10, **sub_kwargs())
    except Exception:
        pass


# ---------------- 管理员权限支持 ----------------
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
WAIT_TIMEOUT = 0x00000102


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIcon", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


_shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
_shell32.ShellExecuteExW.restype = ctypes.c_int
_shell32.IsUserAnAdmin.restype = ctypes.c_int
_kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
_kernel32.WaitForSingleObject.restype = ctypes.c_ulong
_kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
_kernel32.GetExitCodeProcess.restype = ctypes.c_int
_kernel32.GetProcessId.argtypes = [ctypes.c_void_p]
_kernel32.GetProcessId.restype = ctypes.c_ulong
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = ctypes.c_int


def is_admin():
    """当前程序是否已经拥有管理员权限。"""
    try:
        return bool(_shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    """用管理员权限重新启动本程序（会弹一次 UAC 确认）。"""
    exe = sys.executable
    if getattr(sys, "frozen", False):
        params = ""
    else:
        params = '"%s"' % os.path.abspath(__file__)
    # 接力给提权后的新进程：必须先释放单实例锁，否则新进程会以为"已有一个实例"
    # 而直接退出，结果是旧进程关掉、新进程也退出 —— 程序就这么消失了。
    release_single_instance()
    try:
        rc = _shell32.ShellExecuteW(None, "runas", exe, params,
                                    os.path.dirname(os.path.abspath(__file__)), 1)
        if rc <= 32:
            # UAC 被取消 / 启动失败：把锁拿回来，本进程继续正常运行
            acquire_single_instance()
        return rc > 32
    except Exception as exc:
        print("申请管理员权限失败：%s" % exc)
        return False


class ElevatedProcess:
    """以管理员权限启动的进程：能判断有没有结束，但读不到控制台输出。"""

    def __init__(self, handle, pid):
        self._handle = handle
        self.pid = pid or 0
        self.returncode = None

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if not self._handle:
            self.returncode = 0
            return 0
        if _kernel32.WaitForSingleObject(self._handle, 0) == WAIT_TIMEOUT:
            return None
        code = ctypes.c_ulong(0)
        _kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code))
        self.returncode = code.value
        _kernel32.CloseHandle(self._handle)
        self._handle = None
        return self.returncode


def launch_elevated(exe, args="", workdir=""):
    """用“以管理员身份运行”启动一个程序。"""
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = args or None
    info.lpDirectory = workdir or None
    info.nShow = 1
    if not _shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == 1223:  # ERROR_CANCELLED
            raise PermissionError("管理员权限确认被取消，脚本没有启动")
        raise OSError("以管理员身份启动失败（错误码 %s）" % err)
    pid = _kernel32.GetProcessId(info.hProcess) if info.hProcess else 0
    return ElevatedProcess(info.hProcess, pid)


# ---------------- 自动点击「开始」按钮 ----------------
_user32 = ctypes.WinDLL("user32", use_last_error=True)


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


_ENUM_PROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_user32.EnumWindows.argtypes = [_ENUM_PROC, ctypes.c_void_p]
_user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
_user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
_user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar), ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
_user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
_user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
_user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
_user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
_user32.SetFocus.argtypes = [ctypes.c_void_p]
_user32.GetForegroundWindow.restype = ctypes.c_void_p
_user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_user32.GetAncestor.restype = ctypes.c_void_p
_user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int]
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
_user32.mouse_event.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                                ctypes.c_ulong, ctypes.c_void_p]
_kernel32.GetCurrentThreadId.restype = ctypes.c_ulong

GW_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GA_ROOT = 2
_user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar), ctypes.c_int]
_user32.IsIconic.argtypes = [ctypes.c_void_p]
_user32.IsIconic.restype = ctypes.c_bool
_user32.IsWindow.argtypes = [ctypes.c_void_p]
_user32.IsWindow.restype = ctypes.c_bool
_user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar), ctypes.c_int]
_user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
_user32.SendMessageW.restype = ctypes.c_void_p

# 这些是系统/输入法/悬浮层窗口，不是脚本界面
IGNORE_CLASSES = {
    "Windows.UI.Core.CoreWindow", "Progman", "WorkerW", "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd", "TaskListThumbnailWnd", "CEF-OSC-WIDGET",
    "MSCTFIME UI", "IME", "ApplicationFrameWindow_IME",
}


def window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _is_real_window(hwnd):
    """过滤掉输入法、提示气泡之类的假窗口。"""
    if _user32.GetAncestor(hwnd, GA_ROOT) != hwnd:
        return False
    if window_class(hwnd) in IGNORE_CLASSES:
        return False
    ex = _user32.GetWindowLongW(hwnd, GW_EXSTYLE)
    if ex & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE):
        return False
    # 已经最小化的窗口尺寸会被系统记为负数/极小值，但仍是我们关心的真窗口
    if _user32.IsIconic(ctypes.c_void_p(hwnd)):
        return True
    rect = RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return (rect.right - rect.left) >= 200 and (rect.bottom - rect.top) >= 150


def visible_windows():
    """列出当前所有可见、有标题的顶层窗口。"""
    found = []

    def callback(hwnd, _):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return 1
            length = _user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return 1
            buf = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buf, length + 1)
            pid = ctypes.c_ulong(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rect = RECT()
            _user32.GetWindowRect(hwnd, ctypes.byref(rect))
            found.append({"hwnd": hwnd, "pid": pid.value, "title": buf.value,
                          "rect": (rect.left, rect.top, rect.right, rect.bottom),
                          "real": _is_real_window(hwnd)})
        except Exception:
            pass
        return 1

    _user32.EnumWindows(_ENUM_PROC(callback), 0)
    return found


def cursor_pos():
    pt = POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _activate(hwnd):
    """把窗口切到前台（绕过 Windows 的前台锁定限制）。"""
    try:
        _user32.ShowWindow(hwnd, 9)          # SW_RESTORE
        fg = _user32.GetForegroundWindow()
        tid_fg = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tid_me = _kernel32.GetCurrentThreadId()
        attached = False
        if tid_fg and tid_fg != tid_me:
            attached = bool(_user32.AttachThreadInput(tid_me, tid_fg, 1))
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
        _user32.SetFocus(hwnd)
        if attached:
            _user32.AttachThreadInput(tid_me, tid_fg, 0)
    except Exception:
        pass


def _pids_of_image(image_name):
    """按进程名（如 MAA.exe）查当前 PID 列表。"""
    pids = []
    try:
        r = subprocess.run(["tasklist", "/NH", "/FO", "CSV",
                            "/FI", "IMAGENAME eq %s" % image_name],
                           capture_output=True, timeout=5, **sub_kwargs())
        text = (r.stdout or b"").decode("gbk", "ignore")
        target = image_name.lower()
        for line in text.splitlines():
            parts = [x.strip('"') for x in line.strip().split('","')]
            if len(parts) >= 2 and parts[0].lower() == target:
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    pass
    except Exception:
        pass
    return pids


def focus_process_window(image_name, timeout=20, poll=0.6):
    """等某个进程的窗口出现，并把它（含最小化状态）恢复、切到最前面。

    用于脚本启动后确保用户真能看到它的界面：个别 GUI 程序会因启动参数或
    上次保存的窗口位置而以最小化状态启动，看起来就像“没弹窗口”。
    """
    deadline = time.monotonic() + max(0.5, timeout)
    while True:
        pids = set(_pids_of_image(image_name))
        if pids:
            wins = [w for w in visible_windows()
                    if w.get("pid") in pids and w.get("real") and w.get("title")]
            if wins:
                hwnd = wins[0]["hwnd"]
                _activate(ctypes.c_void_p(hwnd))
                try:
                    fg = _user32.GetForegroundWindow()
                    fg_val = fg.value if hasattr(fg, "value") else fg
                    if fg_val != hwnd:
                        _flash_window(hwnd)
                except Exception:
                    pass
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def focus_mumu_window(timeout=2.0):
    """把 MuMu 模拟器窗口（优先实例画面，其次主窗口）恢复并切到最前面。"""
    deadline = time.monotonic() + max(0.2, timeout)
    while True:
        for image in ("MuMuNxDevice.exe", "MuMuPlayer.exe", "MuMuNxMain.exe"):
            pids = set(_pids_of_image(image))
            if not pids:
                continue
            wins = [w for w in visible_windows()
                    if w.get("pid") in pids and w.get("real")]
            if wins:
                wins.sort(key=lambda w: 0 if w.get("title") else 1)
                _activate(ctypes.c_void_p(wins[0]["hwnd"]))
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.4)


# ---------- 单实例（禁止多开） ----------
# 命名互斥量：同一用户会话里只允许一个 DailyRunner。
# 用 Local\ 前缀，管理员 / 普通权限的实例在同一个会话里也能互相识别。
_SINGLE_MUTEX_NAME = r"Local\DailyRunner_SingleInstance_4A7C2E19"
_single_mutex_handle = None       # 持有句柄，防止被 GC 关闭后锁失效
_APP_TITLES = ("一键清日常", "一键清日常 · 正在运行")


class FLASHWINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint), ("uCount", ctypes.c_uint),
                ("dwTimeout", ctypes.c_uint)]


def acquire_single_instance():
    """返回 True 表示本进程是第一个实例；False 表示已有实例在运行。"""
    global _single_mutex_handle
    try:
        _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        _kernel32.CreateMutexW.restype = ctypes.c_void_p
        _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = _kernel32.CreateMutexW(None, True, _SINGLE_MUTEX_NAME)
        if h and ctypes.get_last_error() == 183:   # ERROR_ALREADY_EXISTS
            _kernel32.CloseHandle(h)               # 只是探测，不持有
            return False
        _single_mutex_handle = h                   # 持有到进程结束
        return True
    except Exception:
        return True                                # 拿不到锁也别拦住程序


def release_single_instance():
    """主动放弃单实例锁（仅用于「提权重启自己」这种接力场景）。"""
    global _single_mutex_handle
    h = _single_mutex_handle
    _single_mutex_handle = None
    if not h:
        return
    try:
        _kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        _kernel32.ReleaseMutex(h)
        _kernel32.CloseHandle(h)
    except Exception:
        pass


def _flash_window(hwnd):
    """窗口无法抢到前台时，让任务栏图标闪一下作为提示。"""
    try:
        _user32.FlashWindowEx.argtypes = [ctypes.POINTER(FLASHWINFO)]
        info = FLASHWINFO()
        info.cbSize = ctypes.sizeof(FLASHWINFO)
        info.hwnd = ctypes.c_void_p(hwnd)
        info.dwFlags = 3 | 12        # FLASHW_ALL | FLASHW_TIMERNOFG
        info.uCount = 5
        info.dwTimeout = 0
        _user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


def focus_existing_instance(timeout=8):
    """把已运行的 DailyRunner 窗口切到最前（含从任务栏最小化状态恢复）。

    返回 True 表示确实找到了窗口；False 表示锁在但窗口暂时没枚举到。
    """
    deadline = time.monotonic() + max(1, timeout)
    min_count = 0
    while True:
        wins = [w for w in visible_windows()
                if (w.get("title") or "").strip() in _APP_TITLES]
        if wins:
            # 主配置窗口优先，其次才是「正在运行」的精简窗口
            wins.sort(key=lambda w: 0 if w["title"] == _APP_TITLES[0] else 1)
            for w in wins:
                hwnd = w["hwnd"]
                _activate(ctypes.c_void_p(hwnd))
                try:
                    fg = _user32.GetForegroundWindow()
                    fg_val = fg.value if hasattr(fg, "value") else fg
                    if fg_val == hwnd:
                        return True
                except Exception:
                    pass
                min_count += 1
                if min_count >= 4:
                    _flash_window(hwnd)   # 跨权限可能被系统拦住，闪任务栏兜底
                    return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def notify_already_running():
    """锁在但找不到窗口时，用系统原生弹窗提示，不依赖 tkinter。"""
    try:
        _user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                        ctypes.c_wchar_p, ctypes.c_uint]
        _user32.MessageBoxW(None, "「一键清日常」已经在运行。\n请到任务栏找到它的窗口。",
                            "一键清日常", 0x40)   # MB_ICONINFORMATION
    except Exception:
        pass


def _browser_executable():
    """定位本机浏览器可执行文件。

    不能只依赖 ShellExecuteW(url) 的 http 关联：部分机器上该关联被夸克等
    第三方程序劫持，ShellExecuteW 会返回“成功”却只启动劫持者、并不打开
    目标网址。这里显式找 Edge / Chrome，用命令行参数把网址交给它。
    """
    candidates = (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def open_webui_background(url, log=None, wait=12):
    """用本机浏览器打开可视化面板网址，让面板窗口显示出来但不抢焦点。

    用于 ALAS 这类纯后台脚本：轮到它时把可视化面板打开，窗口真实显示，
    用户能直接看到进度；同时不把焦点从正在运行的其他脚本/游戏上抢走。
    """
    if not url:
        return False
    def say(msg, level="INFO"):
        if log:
            log(msg, level)
    # 打开前：记录前台窗口与已有窗口，便于之后只处理新窗口
    try:
        fg_before = _user32.GetForegroundWindow()
    except Exception:
        fg_before = 0
    before = {w["hwnd"] for w in visible_windows()}

    browser = _browser_executable()
    try:
        if browser:
            # 显式浏览器 + --new-window，绕开被劫持的 http 关联
            subprocess.Popen([browser, "--new-window", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            say("已用 %s 打开面板" % os.path.basename(browser), "INFO")
        else:
            rc = _shell32.ShellExecuteW(None, "open", url, None, None, 1)
            if rc <= 32:
                say("打开面板失败（系统返回 %s）" % rc, "WARN")
                return False
    except Exception as exc:
        say("打开面板失败：%s" % exc, "WARN")
        return False

    # 等待新窗口出现，确认面板真的弹出（浏览器冷启动可能要几秒）
    shown = 0
    shown_hwnd = 0
    deadline = time.monotonic() + max(4, wait)
    seen_new = set()
    # 只认标题里带面板/浏览器强特征的新窗口，去掉会误判的宽泛 " - "
    strong = ("alas", "azur", "碧蓝", "microsoft edge", "google chrome",
              "firefox", "新标签页", "new tab")
    while time.monotonic() < deadline:
        for w in visible_windows():
            hwnd = w["hwnd"]
            if hwnd in before or hwnd in seen_new:
                continue
            title = (w.get("title") or "").strip()
            if not title:
                continue
            low = title.lower()
            if not any(k in low for k in strong):
                continue
            try:
                # SW_SHOWNOACTIVATE=4：显示窗口但不激活，既能看到进度又不抢焦点
                _user32.ShowWindow(ctypes.c_void_p(hwnd), 4)
                shown += 1
                shown_hwnd = hwnd
                seen_new.add(hwnd)
            except Exception:
                pass
        if shown:
            break
        time.sleep(0.6)

    # 焦点还给打开面板前的窗口，避免打断其他脚本/游戏
    if fg_before:
        try:
            if _user32.IsWindow(ctypes.c_void_p(fg_before)):
                _user32.SetForegroundWindow(ctypes.c_void_p(fg_before))
        except Exception:
            pass

    if shown:
        say("已打开 ALAS 可视化面板（窗口已显示，点它即可查看进度）", "OK")
        return True
    say("已请求打开 ALAS 面板 %s；若浏览器没弹出，请手动访问该地址" % url, "WARN")
    return False


def alas_electron_path(base_dir):
    """定位 ALAS 自带的 Electron 原生面板程序。

    只能用 toolkit/WebApp/alas.exe。根目录的 Alas.exe 是官方「安装/更新器」
    （deploy/launcher/Alas.bat 转成的 exe），它会先跑 deploy.installer，
    而 installer 里的 alas_kill() 会 taskkill 掉所有 alas.exe 和 python.exe
    ——把刚启动的 ALAS 后台服务一起杀掉，再开一个不带 --run 的 Electron 窗口。
    用户看到的现象就是「窗口弹出来了，但日常不跑」。所以这里绝不返回它。
    """
    if not base_dir:
        return None
    p = os.path.join(base_dir, "toolkit", "WebApp", "alas.exe")
    return p if os.path.exists(p) else None


ALAS_TITLE_HINTS = ("azurlaneautoscript", "alas", "azur lane", "碧蓝", "azur")
ALAS_TITLE_BLOCK = ("updater", "installer", "更新", "git", "cmd.exe",
                    "命令提示符", "python", "console")


def _looks_like_alas_window(title):
    """判断窗口标题是不是 ALAS 面板；排除更新器/控制台这类同名窗口。"""
    t = (title or "").strip().lower()
    if not t:
        return False
    if any(b in t for b in ALAS_TITLE_BLOCK):
        return False
    return any(k in t for k in ALAS_TITLE_HINTS)


def alas_windows():
    """当前所有像 ALAS 面板的顶层窗口（含已最小化的）。"""
    out = []
    for w in visible_windows():
        if not w.get("real"):
            continue
        if _looks_like_alas_window(w.get("title")):
            out.append(w)
    return out


def ensure_alas_autorun(base_dir, log=None):
    """保证 ALAS 面板一启动就自动清日常（写 deploy.yaml 的 Webui.Run）。

    ALAS 的自动执行只认两处：命令行 `--run <配置名>`，或 config/deploy.yaml
    里的 `Deploy.Webui.Run`。Electron 客户端拉起后端时固定只传
    `gui.py --port N --electron`（源码里写死的），拿不到 --run，所以必须靠
    配置文件。这里只改这一行、其余原样保留，并在改前留一份备份。
    """
    def say(msg, level="INFO"):
        if log:
            log(msg, level)

    path = os.path.join(base_dir, "config", "deploy.yaml")
    if not os.path.isfile(path):
        return False
    crlf = False
    try:
        with open(path, "rb") as f:
            raw = f.read()
        crlf = b"\r\n" in raw
        lines = raw.decode("utf-8").splitlines()
    except Exception as exc:
        say("读取 ALAS 配置失败：%s" % exc, "WARN")
        return False

    in_webui = False
    run_idx = -1
    insert_at = -1
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_webui = stripped == "Webui:"
            continue
        if indent == 2:
            in_webui = stripped == "Webui:"
            continue
        if not in_webui:
            continue
        insert_at = i
        if stripped.startswith("Run:"):
            run_idx = i
            break

    if run_idx >= 0:
        cur = lines[run_idx].split(":", 1)[1].strip().strip("'\"")
        if cur.lower() == "alas":
            return True
        new_line = re.sub(r"(Run\s*:\s*).*", r"\1alas", lines[run_idx])
    elif insert_at >= 0:
        new_line = "    Run: alas"
        insert_at += 1
    else:
        say("ALAS 配置里没找到 Webui 段，无法开启自动清日常", "WARN")
        return False

    try:
        bak = path + ".bak_before_autorun"
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
        if run_idx >= 0:
            lines[run_idx] = new_line
        else:
            lines.insert(insert_at, new_line)
        nl = "\r\n" if crlf else "\n"
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(nl.join(lines) + nl)
    except Exception as exc:
        say("写入 ALAS 配置失败：%s" % exc, "WARN")
        return False

    say("已在 ALAS 配置里开启「启动即清日常」（Webui.Run = alas）", "OK")
    return True


def _minimize_and_hold(hwnds, seconds=7.0, interval=0.3):
    """把窗口最小化，并在一段时间内反复压住。

    Electron 的 BrowserWindow 在 ready-to-show 时才 show()，如果只最小化一次，
    很可能被随后的 show()/focus() 顶回正常状态（用户看到的就是“不会最小化”）。
    这里在若干秒内持续检查，一旦发现被还原就再最小化一次。
    """
    end = time.monotonic() + max(1.0, seconds)
    ok = False
    while True:
        alive = False
        for hwnd in hwnds:
            h = ctypes.c_void_p(hwnd)
            if not _user32.IsWindow(h):
                continue
            alive = True
            if not _user32.IsIconic(h):
                # WM_SYSCOMMAND + SC_MINIMIZE：走窗口消息循环，比 ShowWindow 更难被拦
                _user32.SendMessageW(h, 0x0112, ctypes.c_void_p(0xF020), None)
                _user32.ShowWindow(h, 6)   # SW_MINIMIZE 兜底
        if alive:
            ok = all(_user32.IsIconic(ctypes.c_void_p(h)) or
                     not _user32.IsWindow(ctypes.c_void_p(h)) for h in hwnds)
        if time.monotonic() >= end:
            break
        time.sleep(interval)
    return ok


def verify_alas_alive(base_dir, log=None, seconds=45):
    """确认 ALAS 真的在干活：后台端口起来了、当天日志还在往前走。

    只有「进程没退」不代表在清日常。ALAS 若因为配置/游戏界面问题卡住，
    日志会停在原地，这里把它区分出来，避免误报「保持运行」。
    """
    def say(msg, level="INFO"):
        if log:
            log(msg, level)

    log_path = os.path.join(base_dir, "log", "%s_alas.txt" % datetime.now().strftime("%Y-%m-%d"))
    try:
        start_size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    except Exception:
        start_size = 0

    deadline = time.monotonic() + max(8, seconds)
    port_ok = False
    while time.monotonic() < deadline:
        if not port_ok and port_in_use(22267):
            port_ok = True
            say("ALAS 后台服务已就绪（端口 22267）", "OK")
        try:
            size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
        except Exception:
            size = start_size
        if port_ok and size > start_size:
            say("ALAS 已开始执行日常（日志正在更新）", "OK")
            return True
        time.sleep(1.5)

    if not port_ok:
        say("ALAS 后台服务没起来（端口 22267 未监听），本次不算成功", "ERR")
        return False
    say("ALAS 后台已就绪，但日志暂时没有推进：可能正在连游戏或卡在某个弹窗，"
        "请点任务栏 ALAS 图标看一眼", "WARN")
    return True


def _clean_gui_env():
    """给 Electron 这类 GUI 程序准备干净的环境变量。

    如果本程序是从某些开发工具/终端里启动的，环境里可能带着
    ELECTRON_RUN_AS_NODE=1（Electron 会退化成纯 Node，不开窗口、直接退出）
    和 NODE_OPTIONS（注入的 require 会让 Electron 崩在启动阶段）。
    这两个必须摘掉，否则 ALAS 面板永远弹不出来。
    """
    env = dict(os.environ)
    for key in ("ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "ELECTRON_NO_ATTACH_CONSOLE"):
        env.pop(key, None)
    return env


def open_alas_native_window(base_dir, log=None, wait=40):
    """拉起 ALAS 自己的 Electron 面板，等它真正显示后压到最小化。

    和之前的做法有两点关键不同：
    1. 只启动 toolkit/WebApp/alas.exe（Electron 客户端），它自己会拉起
       `gui.py --port N --electron` 后端；不去碰根目录的 Alas.exe（更新器）。
    2. 窗口不按「新出现的窗口」而是按标题识别，且最小化后持续压住几秒——
       Electron 在 ready-to-show 时才 show()，只最小化一次会被它顶回原状。
    """
    def say(msg, level="INFO"):
        if log:
            log(msg, level)

    exe = alas_electron_path(base_dir)
    if not exe:
        say("没找到 ALAS 原生面板（toolkit\\WebApp\\alas.exe），改用浏览器面板", "WARN")
        return False

    # 让后端一启动就自动执行日常（Electron 不会传 --run，只能靠配置）
    ensure_alas_autorun(base_dir, log=log)

    try:
        fg_before = _user32.GetForegroundWindow()
    except Exception:
        fg_before = 0

    # 已有面板（Electron 单实例）：不再新开进程，直接把它收起来
    existing = alas_windows()
    if existing:
        say("ALAS 面板已经在运行，直接最小化", "INFO")
        ok = _minimize_and_hold([w["hwnd"] for w in existing], seconds=4)
        if fg_before:
            try:
                if _user32.IsWindow(ctypes.c_void_p(fg_before)):
                    _user32.SetForegroundWindow(ctypes.c_void_p(fg_before))
            except Exception:
                pass
        return ok

    try:
        # DETACHED_PROCESS：脱离 DailyRunner，主程序退出也不影响 ALAS
        subprocess.Popen(
            [exe], cwd=base_dir, env=_clean_gui_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        say("已启动 ALAS 原生面板：%s" % os.path.basename(exe), "INFO")
    except Exception as exc:
        say("启动 ALAS 原生面板失败：%s" % exc, "WARN")
        return False

    # 等面板窗口真正出现（Electron 冷启动 + 等后端端口，可能要十几秒）
    targets = []
    deadline = time.monotonic() + max(10, wait)
    while time.monotonic() < deadline:
        found = alas_windows()
        if found:
            targets = [w["hwnd"] for w in found]
            break
        time.sleep(0.5)

    if not targets:
        say("ALAS 面板窗口一直没出现（可能后端启动失败）；请看 ALAS 目录下的 log", "WARN")
        return False

    say("ALAS 面板已出现，正在压到最小化...", "INFO")
    ok = _minimize_and_hold(targets, seconds=8)

    # 焦点还给打开前的窗口，避免打断其他 lane 的脚本/游戏
    if fg_before:
        try:
            if _user32.IsWindow(ctypes.c_void_p(fg_before)):
                _user32.SetForegroundWindow(ctypes.c_void_p(fg_before))
        except Exception:
            pass

    if ok:
        say("ALAS 面板已最小化到任务栏（点任务栏 ALAS 图标即可查看进度）", "OK")
    else:
        say("ALAS 面板已打开，但没能稳定最小化；点任务栏 ALAS 图标可查看", "WARN")
    return True


def click_at(x, y, hwnd=None):
    """切到脚本窗口，在坐标处点一下左键，然后把鼠标放回原处。"""
    old_x, old_y = cursor_pos()
    if hwnd:
        _activate(hwnd)
        time.sleep(0.6)
    _user32.SetCursorPos(int(x), int(y))
    time.sleep(0.25)
    _user32.mouse_event(0x0002, 0, 0, 0, None)   # 左键按下
    time.sleep(0.08)
    _user32.mouse_event(0x0004, 0, 0, 0, None)   # 左键抬起
    time.sleep(0.2)
    _user32.SetCursorPos(old_x, old_y)


def find_script_window(x, y, pid=0, before=None, hints=None):
    """找到脚本的窗口：优先名字能对上、且坐标落在里面的那个。"""
    before = before or set()
    hints = [h.lower() for h in (hints or []) if h and len(h) >= 2]
    me = os.getpid()
    wins = [w for w in visible_windows()
            if w["pid"] != me and w["real"] and w["hwnd"] not in before]

    best, best_score = None, -1
    for w in wins:
        left, top, right, bottom = w["rect"]
        inside = left <= x <= right and top <= y <= bottom
        if not inside and not (pid and w["pid"] == pid):
            continue
        score = 0
        title = w["title"].lower()
        if any(h in title for h in hints):
            score += 1000
        if pid and w["pid"] == pid:
            score += 500
        if inside:
            score += 100 + (right - left) * (bottom - top) // 100000
        if score > best_score:
            best, best_score = w, score
    return best


# ---------------- 自动点「开始」：优先按按钮名字找控件 ----------------
_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vendor")
if os.path.isdir(_VENDOR_DIR) and _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

_AUIA = None
_AUIA_TRIED = False


def uia():
    """按需加载界面自动化库（随程序附带，不需要另外安装）。"""
    global _AUIA, _AUIA_TRIED
    if not _AUIA_TRIED:
        _AUIA_TRIED = True
        try:
            import uiautomation as module
            _AUIA = module
        except Exception:
            _AUIA = None
    return _AUIA


def uia_element_at(x, y):
    """标定时顺手记下这个位置上的按钮名字，以后窗口移动也能认出来。"""
    m = uia()
    if not m:
        return "", ""
    try:
        e = m.ElementFromPoint(int(x), int(y))
        if not e:
            return "", ""
        return (e.Name or "").strip(), (e.AutomationId or "").strip()
    except Exception:
        return "", ""


def uia_click_start(name="", auto_id="", hints=None, title_hints=None, timeout=12):
    """按名字找「开始」按钮并触发；成功返回按钮文字，失败返回空串。"""
    m = uia()
    if not m:
        return ""
    name = (name or "").strip()
    auto_id = (auto_id or "").strip()
    hints = [str(h).strip() for h in (hints or []) if str(h).strip()]
    titles = [str(h).strip().lower() for h in (title_hints or []) if str(h).strip()]
    if not (name or auto_id or hints):
        return ""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            for win in m.GetRootControl().GetChildren():
                try:
                    wtitle = (win.Name or "").lower()
                except Exception:
                    wtitle = ""
                # 没记下确切按钮名时，只在脚本自己的窗口里找，避免点错别的软件
                if titles and not (name or auto_id) and not any(t in wtitle for t in titles):
                    continue
                stack, depth = [win], 0
                while stack and depth < 8:
                    nxt = []
                    for c in stack:
                        try:
                            cname = (c.Name or "").strip()
                            cid = (c.AutomationId or "").strip()
                            ctype = c.ControlTypeName or ""
                        except Exception:
                            continue
                        action = ctype in ("ButtonControl", "MenuItemControl", "HyperlinkControl")
                        exact = bool(name and cname == name) or bool(auto_id and cid and cid == auto_id)
                        fuzzy = (not name and not auto_id and action and
                                 any(h.lower() in cname.lower() for h in hints))
                        if cname and (exact or fuzzy):
                            clicked = False
                            try:
                                c.Invoke()
                                clicked = True
                            except Exception:
                                pass
                            if not clicked:
                                try:
                                    hwnd = win.NativeWindowHandle
                                    if hwnd:
                                        _user32.ShowWindow(ctypes.c_void_p(hwnd), 9)
                                        _user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                                        time.sleep(0.4)
                                    c.Click(simulateMove=False)
                                    clicked = True
                                except Exception:
                                    pass
                            if clicked:
                                return cname
                        nxt.extend(c.GetChildren())
                    stack, depth = nxt, depth + 1
        except Exception:
            pass
        time.sleep(1)
    return ""


def is_gui_executable(path):
    """读 PE 头判断是不是窗口(GUI)程序。控制台程序要隐藏黑框，GUI 程序要正常显示。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(0x40)
            if len(head) < 0x40 or head[:2] != b"MZ":
                return False
            off = int.from_bytes(head[0x3C:0x40], "little")
            fh.seek(off)
            pe = fh.read(24 + 70)
        if len(pe) < 24 + 70 or pe[:4] != b"PE\x00\x00":
            return False
        opt = pe[24:]
        if int.from_bytes(opt[:2], "little") not in (0x10B, 0x20B):
            return False
        subsystem = int.from_bytes(opt[68:70], "little")
        return subsystem == 2   # IMAGE_SUBSYSTEM_WINDOWS_GUI
    except Exception:
        return False


def launch_process(exe, args="", workdir="", elevated=False, env=None):
    exe = os.path.abspath(exe.strip()) if exe else ""
    if not exe or not os.path.exists(exe):
        raise FileNotFoundError("找不到脚本文件：%s" % (exe or "(未填写)"))
    workdir = os.path.abspath(workdir) if workdir and os.path.isdir(workdir) else ""
    if elevated and not is_admin():
        # 本程序不是管理员：用 runas 单独提权启动这个脚本
        return launch_elevated(exe, args or "", workdir)
    # 本程序已是管理员：子进程自动继承管理员权限，仍可读输出、可强制结束
    cmdline = '"%s" %s' % (exe, args or "")
    if is_gui_executable(exe):
        # GUI 程序（如 MAA）：不能用 SW_HIDE 的启动信息，否则界面框架可能把首个
        # 窗口按隐藏/最小化状态创建，看起来就是“脚本启动了但没弹窗口”。
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1   # SW_SHOWNORMAL
        kwargs = {"creationflags": CREATE_NEW_PROCESS_GROUP, "startupinfo": si}
    else:
        kwargs = sub_kwargs(CREATE_NEW_PROCESS_GROUP)
    if workdir:
        kwargs["cwd"] = workdir
    # 有些脚本（如一条龙）需要额外的环境变量（PYTHONPATH 等）
    if env:
        child_env = os.environ.copy()
        for k, v in env.items():
            child_env[str(k)] = str(v)
        kwargs["env"] = child_env
    return subprocess.Popen(cmdline, shell=True, **kwargs)


class Runner(threading.Thread):
    """在后台线程中按“并行轨道”运行任务：同一轨道内顺序执行，不同轨道同时开始。"""

    daemon = True

    def __init__(self, cfg, logq, askq, stateq):
        super().__init__()
        self.cfg = cfg
        self.logq = logq
        self.askq = askq
        self.stateq = stateq
        self.stop_event = threading.Event()
        self.lanes = {}
        self.lane_threads = []
        self.results = {}

    def log(self, msg, level="INFO"):
        self.logq.put((now_str(), level, msg))

    def ask(self, question, default=True):
        item = {"q": question, "ans": default, "ev": threading.Event()}
        self.askq.put(item)
        item["ev"].wait()
        return item["ans"]

    def state(self, kind, index=0, total=0, name="", lane="", extra=None):
        self.stateq.put((kind, index, total, name, lane, extra))

    def stop(self):
        self.stop_event.set()
        self.log("收到停止指令，正在结束所有轨道的脚本...", "WARN")
        kept = 0
        for ctx in list(self.lanes.values()):
            if ctx.get("keep"):
                kept += 1
                continue  # 「一直挂着」的脚本（如 ALAS）不受停止指令影响
            for key in ("proc", "emu_proc"):
                proc = ctx.get(key)
                if proc and proc.poll() is None:
                    terminate_tree(proc.pid)
        if kept:
            self.log("有 %d 个脚本设为「一直挂着」，没有被关闭；需要时请自行关闭它的窗口" % kept,
                     "INFO")

    def poll_until(self, check, timeout):
        """check 返回 None 表示继续等待，否则返回结果。返回 (状态, 值)。"""
        start = time.monotonic()
        while not self.stop_event.is_set():
            value = check()
            if value is not None:
                return ("ok", value)
            if timeout and time.monotonic() - start >= timeout:
                return ("timeout", None)
            self.stop_event.wait(0.8)
        return ("stopped", None)

    def remaining(self, deadline):
        if deadline is None:
            return 0
        return max(1, int(deadline - time.monotonic()))

    def handle_timeout(self, task, what, log):
        log("%s：%s 超时" % (task["name"], what), "WARN")
        policy = self.cfg["settings"].get("on_timeout", "ask")
        if policy == "stop":
            return False
        if policy == "skip":
            return True
        return self.ask("「%s」%s超时。\n是否继续本轨道的下一个任务？\n选择“否”将停止所有轨道。" % (task["name"], what), True)

    def finish_process(self, task, ctx, log):
        proc = ctx.get("proc")
        if proc and proc.poll() is None and task.get("close_script_on_done", True):
            log("结束脚本进程 (PID %s)" % proc.pid)
            terminate_tree(proc.pid)
            self.stop_event.wait(1.5)
            if proc.poll() is None:
                log("脚本进程没能结束（多半是权限不够，请用管理员权限运行本程序）", "WARN")

    def run_alas_keep(self, task, log):
        """ALAS 专用：拉起它自己的 Electron 面板 → 最小化 → 确认真的在清日常。

        返回 None 表示「没法用原生面板」（例如缺 WebApp），交回通用流程兜底；
        返回 task_result 表示这条通道已经给出了结论。
        """
        base = (task.get("workdir") or "").strip()
        if not base:
            base = os.path.dirname((task.get("exe") or "").strip())
        if not alas_electron_path(base):
            log("没找到 ALAS 原生面板程序，回退到通用启动方式", "WARN")
            return None

        # 已有面板：视为「本次已在运行」，收起来并确认服务在干活即可
        existing = alas_windows()
        if existing:
            log("检测到 ALAS 面板已在运行（共 %d 个窗口），直接复用" % len(existing), "OK")
            open_alas_native_window(base, log=log)
            if verify_alas_alive(base, log=log):
                log("「%s」保持运行（复用已有 ALAS 实例）" % task.get("name", ""), "OK")
                return task_result(True, "ok", "")
            return task_result(False, "fail", "ALAS 面板开着，但后台服务没在运行")

        # 只有端口被占、却没有面板：多半是上次遗留的后台服务，会顶掉新面板
        owner = port_in_use(22267)
        if owner > 0:
            log("端口 22267 已被占用（PID %s），但没有 ALAS 面板窗口" %
                (owner if owner > 0 else "未知"), "WARN")
            if not self.ask("端口 22267 被占用（PID %s），但没看到 ALAS 面板。\n"
                            "这通常是上次留下的后台服务，会让新面板起不来。\n"
                            "选择「是」结束它后再打开 ALAS；选「否」则放弃这次。" %
                            (owner if owner > 0 else "未知"), True):
                return task_result(False, "fail", "端口 22267 被占用，已取消")
            try:
                subprocess.run(["taskkill", "/PID", str(owner), "/T", "/F"],
                               capture_output=True, timeout=15, **sub_kwargs())
            except Exception as exc:
                log("结束旧服务失败：%s" % exc, "WARN")
            self.stop_event.wait(2)
            if port_in_use(22267):
                return task_result(False, "fail", "端口 22267 仍被占用（可能需管理员权限）")

        log("正在调出 ALAS 原生面板，出现后会自动最小化到任务栏...", "INFO")
        if not open_alas_native_window(base, log=log):
            return None   # 面板起不来时交回通用流程（回退浏览器面板）

        if verify_alas_alive(base, log=log):
            log("「%s」保持运行" % task.get("name", ""), "OK")
            return task_result(True, "ok", "")
        return task_result(False, "fail",
                           "ALAS 面板已打开，但后台服务没就绪（日常没有真正开始）")

    def run_task(self, task, index, total, ctx, lane, log):
        s = self.cfg["settings"]
        want_admin = bool(task.get("run_as_admin", True))
        # 模拟器脚本（走 adb 连接模拟器）必须以普通权限运行：
        # 管理员权限会与模拟器/adb server 的完整性级别不匹配，MAA 等会重启 adb 导致识别不到游戏。
        # 模拟器本身是普通权限进程，故强制这类任务不提权。
        if task.get("adb_package", "").strip():
            if want_admin:
                log("检测到这是模拟器(adb)任务，已自动改用普通权限启动，避免 adb 连接失败", "INFO")
            want_admin = False
        minutes = int(task.get("timeout_minutes") or 0) or int(s.get("default_timeout") or 0)
        deadline = time.monotonic() + minutes * 60 if minutes > 0 else None
        log("超时上限：%s 分钟" % (minutes if minutes > 0 else "不限制"), "INFO")

        # ALAS 走专用通道：它没有「主程序窗口」，只有 Electron 面板 + 后台服务，
        # 面板还会用单实例锁抢已有实例；而且 ALAS 自己会连模拟器，不需要我们先等模拟器。
        # 走通用流程会重复启动/误杀，所以这里提前分流。
        if (task.get("detect_mode") == "keep" and
                (task.get("script_name") or "").strip().lower() == "alas"):
            ctx["keep"] = True
            res = self.run_alas_keep(task, log)
            if res is not None:
                self._post_delay(task)
                return res

        # 可选：先启动模拟器（adb_exit 任务需要）
        adb_path = s.get("adb_path", "adb").strip()
        emu_exe = task.get("emulator_exe", "").strip()
        is_adb_task = task.get("detect_mode") == "adb_exit" or bool(
            task.get("adb_package", "").strip())
        if is_adb_task and not emu_exe:
            # 小白模式：没手填模拟器程序时，自动从 adb 路径找到 MuMu 并启动
            log("自动检测并启动模拟器...", "INFO")
            ensure_emulator(adb_path, log, self.stop_event,
                            int(task.get("emulator_wait") or 180))
        elif emu_exe:
            # 高级模式：用户手动指定了模拟器程序，走原来的逻辑
            try:
                ctx["emu_proc"] = launch_process(emu_exe, task.get("emulator_args", ""), "",
                                                 elevated=want_admin)
                log("已启动模拟器：%s" % os.path.basename(emu_exe))
            except Exception as exc:
                log("模拟器启动失败：%s" % exc, "WARN")
            wait_emu = int(task.get("emulator_wait") or 0)
            if wait_emu > 0:
                log("等待模拟器启动完成（最多 %d 秒）..." % wait_emu)
                end = time.monotonic() + wait_emu
                online = False
                while time.monotonic() < end:
                    if self.stop_event.is_set():
                        return task_result(False, "cancelled", "用户停止")
                    if adb_path and adb_serial(adb_path):
                        online = True
                        break
                    if self.stop_event.wait(3):
                        return task_result(False, "cancelled", "用户停止")
                if online:
                    log("模拟器已连上，等它进桌面", "OK")
                else:
                    log("模拟器还没连上，脚本会自己再试", "WARN")
                # 进桌面后系统服务还要几秒才起全，给脚本留点余量
                if self.stop_event.wait(10):
                    return task_result(False, "cancelled", "用户停止")

        # ALAS 已在上面提前分流（run_alas_keep），这里只处理其他脚本。
        # 单实例程序（如 MAA）若已开着，再启动只激活旧窗口、不会开始跑，需先关掉
        # 只有 single_instance=True 的任务才做这个清理，避免误杀刚启动的 CLI 脚本
        exe_base = os.path.basename(task.get("exe", "")).strip()
        if (exe_base and task.get("single_instance") and
                process_running(exe_base)):
            log("「%s」已经在运行，先关掉再重新启动（否则不会自动开始）" % exe_base, "WARN")
            try:
                subprocess.run(["taskkill", "/IM", exe_base, "/T", "/F"],
                               capture_output=True, timeout=15, **sub_kwargs())
            except Exception:
                pass
            self.stop_event.wait(2)

        # 固定端口服务（如 ALAS 的 22267）：端口被上一回遗留的实例占用时，
        # 新进程会秒退。提前检测并让用户决定是否结束旧实例，避免"启动了却没反应"。
        check_port = int(task.get("check_port") or 0)
        if check_port > 0:
            owner = port_in_use(check_port)
            if owner:
                log("端口 %d 已被占用（PID %s）；多半是上次遗留的同一脚本还在运行。" %
                    (check_port, owner if owner > 0 else "未知"), "WARN")
                if self.ask("端口 %d 已被占用（PID %s）。\n"
                            "如果这是本脚本上次遗留的进程，请选择「是」结束它后重新启动；\n"
                            "若不确定，请选「否」（避免误关其他程序）。\n"
                            "提示：若旧进程是管理员权限启动的，请先用管理员身份运行本程序，"
                            "否则无法结束它。" % (check_port, owner if owner > 0 else "未知"),
                            True):
                    try:
                        subprocess.run(["taskkill", "/PID", str(owner), "/T", "/F"],
                                       capture_output=True, timeout=15, **sub_kwargs())
                        self.stop_event.wait(2)
                        still = port_in_use(check_port)
                        if still:
                            log("端口仍被占用（PID %s）：该进程可能是管理员权限启动，"
                                "普通权限无法结束。请用管理员身份运行本程序后重试。" % still, "WARN")
                            return task_result(False, "fail", "端口仍被占用，无法启动脚本")
                        log("已结束占用端口的旧进程，继续启动", "OK")
                    except Exception as exc:
                        log("结束旧进程失败：%s" % exc, "WARN")
                        return task_result(False, "fail", "结束占用端口的旧进程失败：%s" % exc)
                else:
                    log("已取消：保留占用端口的进程，本次不再启动新实例", "WARN")
                    return task_result(False, "fail", "端口被占用，已取消启动")

        # 启动脚本
        click_start = bool(task.get("click_start"))
        click_x = int(task.get("click_x") or 0)
        click_y = int(task.get("click_y") or 0)
        before_windows = {w["hwnd"] for w in visible_windows()} if click_start else set()
        try:
            ctx["proc"] = launch_process(task.get("exe", ""), task.get("args", ""),
                                         task.get("workdir", ""), elevated=want_admin,
                                         env=task.get("env"))
        except Exception as exc:
            log("脚本启动失败：%s" % exc, "ERR")
            return task_result(False, "fail", "脚本启动失败：%s" % exc)
        proc = ctx["proc"]
        log("脚本已启动：%s (PID %s)%s" % (os.path.basename(task.get("exe", "")), proc.pid,
                                        "（管理员权限）" if want_admin else ""), "OK")
        self.stop_event.wait(2)

        # GUI 脚本启动后确认它的主窗口真的弹出来了（防止被最小化/藏在后面）
        task_exe = task.get("exe", "").strip()
        task_exe_name = os.path.basename(task_exe) if task_exe else ""
        if task_exe_name and os.path.isfile(task_exe) and is_gui_executable(task_exe):
            if focus_process_window(task_exe_name, timeout=20):
                log("已把「%s」窗口切到最前面" % task_exe_name, "OK")

        # 需要手动点「开始」的脚本：先按按钮名字找，找不到再用标定过的坐标
        if click_start:
            delay = int(task.get("click_delay") or 10)
            name_hints = [task.get("name", ""), task.get("script_name", ""),
                          os.path.splitext(os.path.basename(task.get("exe", "")))[0]]
            log("%d 秒后自动点「开始」按钮" % delay)
            if self.stop_event.wait(delay):
                return task_result(False, "cancelled", "用户停止")
            hints = [h.strip() for h in (task.get("click_hint") or "").split(";") if h.strip()]
            clicked = uia_click_start(
                task.get("click_name", ""), task.get("click_auto_id", ""),
                hints, name_hints,
                timeout=max(8, min(25, delay + 12)))
            if clicked:
                log("已自动点击按钮：%s" % clicked[:40], "OK")
                self.stop_event.wait(1)
            elif click_x and click_y:
                win = find_script_window(
                    click_x, click_y, getattr(proc, "pid", 0), before_windows,
                    hints=name_hints)
                if not win:
                    log("没找到脚本窗口，这一次请手动点「开始」；"
                        "下次可以重新点「标定」记录按钮。", "WARN")
                else:
                    click_at(click_x, click_y, win["hwnd"])
                    log("已按标定位置点击：%s" % win["title"][:30], "OK")
                    self.stop_event.wait(1)
            else:
                log("没找到「开始」按钮，也没标定位置，这一次请先手动点", "WARN")

        mode = task.get("detect_mode", "script_exit")
        result = "正常"
        final_status = "ok"
        fail_reason = ""

        if mode == "keep":
            # 常驻脚本（如 ALAS）：启动后一直挂着，不等待退出，也不结束它
            # 但要确认它真的活着——若因端口冲突等原因秒退，不能误报"保持运行"
            alive = proc.poll() is None
            if not alive:
                log("脚本启动后立即退出（退出码 %s）：多半是端口被占用或配置错误，"
                    "请检查日志或先用管理员身份运行本程序" % proc.returncode, "ERR")
                if not self.handle_timeout(task, "常驻脚本启动即退出", log):
                    return task_result(
                        False, "fail", "常驻脚本启动后立即退出（退出码 %s）" % proc.returncode)
                # 用户选择继续，但这一次仍不算成功
                final_status = "fail"
                fail_reason = "常驻脚本启动后立即退出"
                result = "常驻脚本启动即退出"
            else:
                ctx["keep"] = True
                log("设为「一直挂着」：本程序不会关闭它，也不会等它退出", "OK")
                result = "保持运行"
                # 可选：打开脚本的可视化面板，方便随时看进度，又不打断其他 lane。
                # ALAS 用自带的 Electron 原生窗口（连到已运行的服务），出现后最小化；
                # 其他常驻脚本仍走浏览器面板。
                opened = False
                script = (task.get("script_name") or "").strip().lower()
                # ALAS 原生窗口不依赖易被表单保存清掉的开关：只要能找到它自带的
                # Electron 程序就调出并最小化，确保面板每次都能看到。
                if script == "alas":
                    base = (task.get("workdir") or "").strip()
                    if not base:
                        base = os.path.dirname((task.get("exe") or "").strip())
                    if alas_electron_path(base):
                        log("正在调出 ALAS 原生窗口并最小化...", "INFO")
                        opened = open_alas_native_window(base, log=log)
                if not opened:
                    webui = (task.get("webui_url") or "").strip()
                    if webui and task.get("webui_on_start", True):
                        log("正在打开可视化面板：%s" % webui, "INFO")
                        open_webui_background(webui, log=log)
        elif mode == "fixed":
            seconds = int(task.get("fixed_seconds") or 0)
            if seconds <= 0:
                seconds = 300
            log("固定等待 %d 秒后结束脚本" % seconds)
            if self.stop_event.wait(seconds):
                return task_result(False, "cancelled", "用户停止")
            self.finish_process(task, ctx, log)

        elif mode == "script_exit":
            status, _ = self.poll_until(
                lambda: ("exited", proc.returncode) if proc.poll() is not None else None,
                self.remaining(deadline))
            if status == "stopped":
                return task_result(False, "cancelled", "用户停止")
            if status == "timeout":
                if not self.handle_timeout(task, "等待脚本退出", log):
                    return task_result(False, "fail", "等待脚本退出超时")
                self.finish_process(task, ctx, log)
                final_status = "fail"
                fail_reason = "等待脚本退出超时"
                result = "等待脚本退出超时"
            else:
                code = proc.returncode
                bad_exit = code not in (0, None)
                log("脚本已退出，退出码 %s" % code, "WARN" if bad_exit else "OK")
                result = "脚本退出(码 %s)" % code
                if bad_exit:
                    final_status = "fail"
                    fail_reason = "脚本退出码 %s（非正常退出）" % code

        elif mode == "command":
            cmd = task.get("check_command", "").strip()
            expect = task.get("check_expect", "empty")

            def check_cmd():
                if not cmd:
                    return ("matched", "未配置命令，直接完成")
                try:
                    out = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                         encoding="utf-8", errors="ignore", timeout=10,
                                         **sub_kwargs())
                    text = (out.stdout or "").strip()
                    keyword = expect[len("contains:"):] if expect.startswith("contains:") else ""
                    ok = ((expect == "empty" and not text) or
                          (expect == "nonempty" and bool(text)) or
                          (expect == "exit0" and out.returncode == 0) or
                          (bool(keyword) and keyword in text))
                    if ok:
                        return ("matched", text[:80] or "(空输出)")
                except Exception:
                    pass
                return None

            log("等待自定义检测命令满足条件...")
            status, value = self.poll_until(check_cmd, self.remaining(deadline))
            if status == "stopped":
                return task_result(False, "cancelled", "用户停止")
            if status == "timeout":
                if not self.handle_timeout(task, "等待检测命令满足条件", log):
                    return task_result(False, "fail", "检测命令始终未满足条件")
                final_status = "fail"
                fail_reason = "检测命令始终未满足条件"
                result = "检测命令未满足"
            else:
                log("检测命令已满足：%s" % value[1], "OK")
                result = "检测命令满足"
            self.finish_process(task, ctx, log)

        else:
            # 目标出现 -> 目标消失
            package = task.get("adb_package", "").strip()
            adb_path = s.get("adb_path", "adb").strip()
            if mode == "game_exit" and split_names(task.get("game_process", "")):
                log("等待游戏进程出现：%s" % " / ".join(split_names(task.get("game_process", ""))))
            elif mode == "adb_exit" and package:
                log("等待模拟器游戏进程出现：%s" % package)
            else:
                log("检测目标未填写，请检查任务配置", "WARN")

            def find_target():
                if mode == "adb_exit":
                    pids = adb_pids(adb_path, package)
                    return ("adb", pids) if pids else None
                hit = any_process_running(task.get("game_process", ""))
                return ("game", hit) if hit else None

            def check_appear():
                hit = find_target()
                if hit:
                    return ("target", hit)
                if proc.poll() is not None:
                    return ("script_exit", None)
                return None

            appear_limit = int(task.get("start_wait") or 180)
            status, value = self.poll_until(
                check_appear,
                min(appear_limit, self.remaining(deadline)) if deadline else appear_limit)

            if status == "stopped":
                return task_result(False, "cancelled", "用户停止")
            if status == "timeout":
                log("未等到游戏进程启动，按超时处理", "WARN")
                if not self.handle_timeout(task, "等待游戏启动", log):
                    return task_result(False, "fail", "等待游戏启动超时，脚本可能没把游戏拉起来")
                self.finish_process(task, ctx, log)
                self._post_delay(task)
                return task_result(True, "fail", "等待游戏启动超时，脚本可能没把游戏拉起来")
            if status == "ok" and value[0] == "script_exit":
                log("脚本在游戏启动前已退出，这一次不算完成", "WARN")
                self._post_delay(task)
                return task_result(True, "fail", "脚本在游戏启动前就退出了")

            log("检测到游戏已启动：%s" % value[1][1], "OK")

            def target_gone():
                return ("gone", None) if find_target() is None else None

            status, _ = self.poll_until(target_gone, self.remaining(deadline))
            if status == "stopped":
                return task_result(False, "cancelled", "用户停止")
            if status == "timeout":
                if not self.handle_timeout(task, "等待游戏结束", log):
                    return task_result(False, "fail", "等待游戏结束超时，日常可能没跑完")
                final_status = "fail"
                fail_reason = "等待游戏结束超时，日常可能没跑完"
                result = "等待游戏结束超时"
            else:
                log("游戏已关闭，日常完成", "OK")
                result = "游戏关闭"

            self.finish_process(task, ctx, log)

        self._post_delay(task)
        log("「%s」%s（%s）" % (task["name"],
                              "完成" if final_status == "ok" else "未成功", result),
            "OK" if final_status == "ok" else "WARN")
        return task_result(True, final_status, fail_reason)

    def _post_delay(self, task):
        delay = int(task.get("post_delay") or 0)
        if delay > 0 and self.stop_event.wait(delay):
            return

    def _run_lane(self, lane, tasks):
        ctx = {"proc": None, "emu_proc": None}
        self.lanes[lane] = ctx

        def log(msg, level="INFO"):
            self.log("[%s] %s" % (lane, msg), level)

        total = len(tasks)
        log("轨道开始，共 %d 个任务" % total, "OK")
        for i, task in enumerate(tasks, 1):
            if self.stop_event.is_set():
                break
            self.state("running", i, total, task.get("name", ""), lane)
            log("=" * 48)
            log("[%d/%d] %s —— %s" % (i, total, task.get("name", ""), task.get("script_name", "")), "OK")
            res = self.run_task(task, i, total, ctx, lane, log)
            ok = res.get("ok", False) if isinstance(res, dict) else bool(res)
            if isinstance(res, dict):
                self.results[task.get("name", "") or ("任务%d" % i)] = res
                status = res.get("status", "ok" if ok else "fail")
                if status == "fail":
                    extra = diagnose_failure(task)
                    reason = "；".join(x for x in (res.get("reason"), extra) if x)
                    res["reason"] = reason or "未知原因"
                    log("「%s」运行失败：%s" % (task.get("name", ""), res["reason"]), "ERR")
                elif status == "ok":
                    log("「%s」今日已完成%s" % (
                        task.get("name", ""),
                        "（%s）" % res["reason"] if res.get("reason") else ""), "OK")
                self.state("task_done", i, total, task.get("name", ""), lane,
                           {"status": status, "reason": res.get("reason", "")})
            if not ok:
                log("本轨道已中止", "WARN")
                break
            if i < total:
                delay = int(self.cfg["settings"].get("between_delay") or 0)
                if delay > 0:
                    log("等待 %d 秒后启动本轨道的下一个任务..." % delay)
                    if self.stop_event.wait(delay):
                        break
        log("轨道结束", "OK")

    def run(self):
        enabled = [t for t in self.cfg.get("tasks", []) if t.get("enabled", True)]
        groups = {}
        for task in enabled:
            lane = (task.get("lane") or "PC").strip() or "PC"
            groups.setdefault(lane, []).append(task)
        self.log("开始运行：%d 个任务，%d 条并行轨道（%s）" %
                 (len(enabled), len(groups), " / ".join(groups.keys())), "OK")
        for lane, tasks in groups.items():
            thread = threading.Thread(target=self._run_lane, args=(lane, tasks), daemon=True)
            self.lane_threads.append(thread)
            thread.start()
        for thread in self.lane_threads:
            thread.join()
        self.state("results", extra={"results": dict(self.results)})
        self.state("done")
        self.log("全部轨道结束", "OK")

HELP_TEXT = """【三步开始用】
1. 左边选一个游戏（比如“原神”）。
2. 右边点「浏览」，选中你平时用来清日常的脚本文件。
3. 点上面的「开始顺序运行」就行了。

脚本路径只要选一次，以后打开程序还在。

【禁止多开】
本程序同时只能开一个：重复双击「启动日常.bat」或桌面快捷方式时，
不会再弹出第二个窗口，而是把已经打开的窗口切到最前面（最小化也会恢复）。

【关于“启动参数”】
那是给懂电脑的人用的高级选项，普通用户完全不用填，留空就行。
我已经把它收进「展开高级设置」里了，不用管它。

【电脑和模拟器可以同时跑】
「和谁一起跑」选“电脑”的游戏，会和选“模拟器”的游戏同时开始。
同一类里面按顺序一个一个来：前一款清完并关闭游戏后，才轮到下一款。
已经默认分好组了，不用改。

【怎么知道清完了 / 有没有失败】
任务卡片右上角会显示「✓ 今日完成」绿色标记或「✗ 今日失败」红色标记，
每天零点自动清空，不用自己记。
程序会看游戏有没有关闭、脚本退出码、有没有超时来判断；即使超时后你选择继续，
这一次也会算失败，并在日志里写清楚原因。
全部跑完后如有失败，会弹出汇总提示，并可以直接跳到「检查更新」。
游戏更新常导致脚本识别失效：失败时会读取脚本最近的日志给出线索
（识别失败 / ADB 断连 / 触控异常 / 脚本内部异常），同时检测游戏是否比脚本新，
提醒你先更新脚本再重跑。

【模拟器里的方舟 / 碧蓝】
已经帮你把模拟器自带的 adb 路径填好了，正常不用再动。
如果模拟器没开，程序会先用 MuMu 自带的命令启动模拟器（实例 0），
等到 adb 真的连上、桌面也起来了，才启动 MAA 或 ALAS。

【管理员权限（很多脚本需要）】
有些脚本必须用管理员身份才能跑（比如要读游戏内存、要控制模拟器）。
程序打开时会自动申请管理员权限：Windows 弹框点「是」，之后所有脚本
都会自动带上管理员权限，不会再一个个问。
- 右上角按钮显示「管理员权限：已开启」就表示成功了。
- 如果当时点了「否」，按钮会变成「开启管理员权限」，点一下就能重新申请。
- 每个任务里还有「用管理员身份启动这个脚本」的勾选，默认是勾上的；
  个别不需要权限的脚本可以取消勾选。
- 注意：如果本程序本身已经是管理员，那它启动的任何脚本也一定是管理员，
  取消勾选也不会降权。

【脚本打开后还要点「开始」怎么办】
有的脚本打开后要自己点一下「开始」才跑，这样就不算一键了。
- 明日方舟 MAA：已经帮你勾上 MAA 自己设置里的「启动 MAA 后直接运行」，
  程序一启动它就会自己点 Link Start，不需要任何操作。
  另外还帮你加了一条「关闭游戏」，清完自动把方舟关掉。
现在每款游戏都是"启动即自动跑"，不用你点任何按钮：
- 原神 BetterGI：启动参数 --startOneDragon（直接执行一条龙）
- 崩铁 三月七：用官方命令行入口 m7a.exe，参数 main --after-finish Exit
  （main 是完整运行，会清体力+每日实训+领奖励，跑完退出游戏。
  注意 daily 只做每日实训和领奖励，不清体力，别改成 daily）
- 绝区零一条龙：用它自带的 Python 直接跑一条龙，
  （绕开启动器会弹的提权报错，跑完自动关游戏）
- 终末地 MaaEnd：用官方命令行 --autostart --instance "快速日常" -q
  （自动跑"快速日常"预设，跑完退出）
- 碧蓝航线 ALAS：入口用 toolkit/WebApp/alas.exe（ALAS 自己的面板程序），
  它会顺手把后台服务拉起来；完成方式已设为「一直挂着（不结束脚本）」。
  注意：入口不要用根目录的 Alas.exe —— 那是官方「安装/更新器」，它会先杀一遍
  alas.exe 和 python.exe 再开窗口，刚起来的后台服务会被它杀掉，
  表现就是"窗口弹出来了，但日常一直不跑"。
  自动清日常靠在 ALAS 的 config/deploy.yaml 里写 Webui.Run: alas（本程序会自动维护）。

【ALAS 进度怎么看（原生窗口）】
ALAS 的日常服务在后台跑，本身没有窗口。已帮你设好：轮到 ALAS 时，
程序会用 toolkit/WebApp/alas.exe 调出 ALAS 自己的面板，显示出来后压到任务栏，
不抢焦点、不遮挡同时运行的其他游戏。点任务栏里的 ALAS 图标就能看实时进度。
窗口弹出后程序会再检查一遍：端口 22267 是否就绪、当天日志有没有往前走，
没跑起来会直接在日志里报失败，不会假装成功。
若窗口没出现，检查 ALAS 是否装完整（根目录下应有 Alas.exe）；
也可以在任务栏找找有没有已最小化的 ALAS 窗口。

万一某个脚本更新后改了界面、自动点击没找到按钮，用「标定」兜底：
  1）选中游戏 → 展开高级设置 → 找到「自动点「开始」」这一段
  2）点「标定」，然后在 5 秒内把鼠标移到那个脚本的「开始」按钮上别动。
     标定除了记位置，还会记住按钮的名字；以后窗口移动了也能按名字找到它。
  3）勾上「启动后自动点一下脚本的「开始」按钮」，设好“启动后等几秒再点”
     （脚本加载慢就调大，默认 10 秒）
  运行时程序会：先按按钮名字找 → 找不到再按标定位置点。

【脚本要更新了怎么办】
点顶部「检查更新」按钮：先只读列出 6 个脚本的版本；看到红色「有更新」，
直接点窗口底部的「一键更新」即可，不用再去打开各个软件找更新入口。
  绿色「最新」= 不用管；红色「有更新」= 可以一键更新；
  灰色「未确认」= 没查到在线版本，一键更新不会动它。
一键更新会走各脚本自带的官方方式：BetterGI 调官方更新器，
三月七 / MAA / MaaEnd 从 GitHub Release 下载官方包并核验版本
（三月七与 MAA 原地覆盖并保留用户数据/配置，MaaEnd 自动迁移配置），
会先给各个下载源测速，再用最快的源分片并发下载；某个源太慢会自动换下一个，
不会像单线程那样卡在一个源上干等。
一条龙 / ALAS 用 git 拉取官方仓库。
如果官方更新器弹出窗口，按它的提示点一下即可；本地有未提交修改的 git 项目会跳过，
不会覆盖你自己改过的设置。MaaEnd 下载官方包时会显示进度条；如果下载不通，
会自动打开 MaaEnd，让它在自己的窗口里更新。更新太久想退出，直接点「关闭」并确认即可。
GitHub 查询偶尔会被限流，程序会自动改用网页查询；仍失败时灰色「未确认」行会写出原因。
- 绝区零一条龙：git 拉取失败会自动依次换官方 CNB / Gitee 镜像重试，
  只在本次命令里临时重写地址，不改你的 git 配置。三个源都失败才会报错。
- 三月七：直接下载 GitHub Release 官方完整包并用自带的 7za.exe 解压覆盖，
  保留 userdata；下载后会核验 m7a.exe --version，版本没变不会报「更新成功」。
  自动下载不通时回退到官方「March7th Updater.exe」，并明确标为「未完成」；
  可在「设置 → 脚本更新」填一个本机代理地址（如 http://127.0.0.1:7890；
  要有代理软件正在运行），留空则直连。填了代理会写进三月七配置并在
  userdata/config_backups 留备份。
更新期间不要清日常；更新完点「重新检查」确认。
游戏大版本更新后脚本一般也要更新。更新后若某游戏不再自动跑，回来找我修配置。

【关掉了什么】
以前每次检查游戏有没有关闭，都会闪一下黑色命令行窗口，现在全部隐藏了，
运行过程中不会再弹黑窗。

【其他】
- 「停止」会结束当前正在跑的脚本，不会关模拟器。
- 所有改动自动保存在 config.json，下次打开还在。
- 想调整顺序：直接拖动左边的游戏行，或用「上移 / 下移」。
- 不懂的字段一律别动，保持默认就好。
"""


def _hex_to_colorref(hex_color):
    r = int(hex_color[1:3], 16)
    g = int(hex_color[3:5], 16)
    b = int(hex_color[5:7], 16)
    return (b << 16) | (g << 8) | r


def apply_dark_caption(win, bg_color=None, text_color=None, hide_icon=True):
    """把窗口的系统标题栏染成与界面一致的深色。

    Windows 的标题栏不跟随 Tk 主题，浅色主题下会突然出现一条白色横条，
    与深色界面割裂。这里直接用 DWM 改标题栏底色与文字色。
    text_color 与底色相同即为「隐形文字」。
    """
    bg = bg_color or UI["nav"]
    try:
        # DWM 属性必须作用于顶层根窗口，winfo_id() 只是客户区 HWND
        hwnd = ctypes.windll.user32.GetAncestor(int(win.winfo_id()), 2)  # GA_ROOT
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        # 先启用深色模式，避免它覆盖后面设置的文字色
        dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 34, ctypes.byref(dark), 4)
        cap = ctypes.c_uint(_hex_to_colorref(bg))
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 35, ctypes.byref(cap), 4)
        if text_color:
            txt = ctypes.c_uint(_hex_to_colorref(text_color))
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 36, ctypes.byref(txt), 4)
        if hide_icon:
            user32 = ctypes.windll.user32
            # 标题栏左侧小图标：Tk 会在映射后重设图标，故在此基础上再叠 DLGMODALFRAME
            GWL_EXSTYLE, WS_EX_DLGMODALFRAME = -20, 0x00000001
            SWP_FRAMECHANGED, SWP_NOMOVE, SWP_NOSIZE = 0x0008, 0x0002, 0x0001
            exstyle = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
            user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE,
                                  exstyle | WS_EX_DLGMODALFRAME)
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, 0, 0,
                                SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE)
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        ensure_daily(self.cfg)  # 跨天自动清空昨天的完成标记
        self._daily_date = today_str()
        self.index = 0
        self._form_loaded_index = None   # 表单当前对应的任务索引，防止索引不同步时误写
        self.vars = {}
        self.entries = {}
        self.drag_from = None
        self._calib_left = 0
        self.lane_state = {}
        self.runner = None
        self._loaded = False
        self.logq = queue.Queue()
        self.askq = queue.Queue()
        self.stateq = queue.Queue()

        self.title("一键清日常")  # 任务栏需要名字；标题栏文字靠同色隐形
        self.geometry("1380x900")
        self.minsize(1080, 720)

        self._apply_theme()

        self._build_ui()
        self._select(0)
        self._loaded = True
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._style_caption)
        self.after(120, self._tick)
        self.after(300, self._auto_elevate)

    # ---------- UI 构建 ----------
    def _apply_theme(self):
        self.configure(bg=UI["bg"])
        s = ttk.Style()
        s.theme_use("clam")
        font = ("MiSans", 10)
        s.configure(".", font=font, background=UI["surface"], foreground=UI["text"])
        s.configure("TFrame", background=UI["surface"])
        s.configure("TLabel", background=UI["surface"], foreground=UI["text"], font=font)
        s.configure("TEntry", fieldbackground=UI["surface_alt"], foreground=UI["text"],
                    insertcolor=UI["accent"], padding=8, borderwidth=1,
                    lightcolor=UI["line"], darkcolor=UI["line"])
        s.map("TEntry", bordercolor=[("focus", UI["accent"])])
        s.configure("TCombobox", fieldbackground=UI["surface_alt"],
                    background=UI["surface_alt"],
                    foreground=UI["text"], padding=7, borderwidth=1,
                    lightcolor=UI["line"], darkcolor=UI["line"])
        s.configure("Treeview", background=UI["surface"], fieldbackground=UI["surface"],
                    foreground=UI["text"], borderwidth=0, rowheight=30, font=font)
        s.configure("TNotebook", background=UI["surface"], borderwidth=0)
        s.configure("Card.TNotebook", background=UI["surface"], borderwidth=0)
        # 隐藏原生标签栏，改用侧边导航切换
        s.layout("Card.TNotebook", [("Card.TNotebook.client", {"sticky": "nswe"})])
        s.configure("Card.TFrame", background=UI["surface"])
        s.configure("Vertical.TScrollbar", background=UI["line"], troughcolor=UI["surface"],
                    borderwidth=0, arrowcolor=UI["muted"])
        # ttk 滚动条滑块（thumb）单独设色，避免 clam 主题下露出白色
        try:
            s.element_create("Dark.VScrollbar.thumb", "from", "clam",
                             "Vertical.Scrollbar.thumb")
        except tk.TclError:
            pass  # 元素已存在（重复初始化）
        s.layout("Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"children": [
                ("Dark.VScrollbar.thumb", {"expand": 1, "sticky": "nswe"})],
                "sticky": "ns"})])
        s.configure("Vertical.TScrollbar", background=UI["line"],
                    troughcolor=UI["surface"])
        s.map("Vertical.TScrollbar", background=[
            ("pressed", UI["muted"]), ("!disabled", UI["line"])])

    def _style_caption(self):
        """深色系统标题栏与深色侧栏连成一体，按钮图标用浅色。

        标题文字色 = 标题栏底色 → 标题栏上看不见字；窗口标题本身仍存在，任务栏据此显示名字。
        """
        apply_dark_caption(self, bg_color=UI["nav"], text_color=UI["nav"], hide_icon=True)

    def _build_ui(self):
        body = tk.Frame(self, bg=UI["bg"])
        body.pack(side="top", fill="both", expand=True)

        # ---------- 深色侧栏 ----------
        nav = tk.Frame(body, bg=UI["nav"], width=124)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        logo = tk.Frame(nav, bg=UI["nav"])
        logo.pack(fill="x", pady=(18, 12))
        logo_canvas = tk.Canvas(logo, width=52, height=52, bg=UI["nav"], highlightthickness=0)
        round_poly(logo_canvas, 2, 2, 50, 50, 14, fill=UI["accent"], outline="")
        logo_canvas.create_text(26, 27, text="DR", font=("MiSans", 16, "bold"), fill="#FFFFFF")
        logo_canvas.pack()

        self.nav_buttons = {}
        nav_items = (
            ("tasks", "▤", "任务管理", lambda: self._nav_to("tasks")),
            ("update", "⟳", "检查更新", self._check_updates_clicked),
            ("settings", "⚙", "设置", lambda: self._nav_to("settings")),
            ("help", "?", "使用说明", lambda: self._nav_to("help")),
        )
        for key, icon, text, cmd in nav_items:
            btn = NavButton(nav, icon, text, cmd, width=108, height=58)
            btn.pack(pady=(0, 4))
            self.nav_buttons[key] = btn
        tk.Label(nav, text="v1.0", font=("MiSans", 8),
                 bg=UI["nav"], fg=UI["muted"]).pack(side="bottom", pady=14)

        # ---------- 右侧内容 ----------
        content = tk.Frame(body, bg=UI["bg"])
        content.pack(side="left", fill="both", expand=True)

        # 底部日志（常驻，所有页面共享）
        logframe = tk.Frame(content, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1, padx=14, pady=8)
        logframe.pack(side="bottom", fill="x", padx=20, pady=(0, 16))
        head = tk.Frame(logframe, bg=UI["surface"])
        head.pack(fill="x")
        tk.Label(head, text="运行日志", font=("MiSans", 11, "bold"),
                 bg=UI["surface"], fg=UI["text"]).pack(side="left")
        RoundButton(head, "清空日志", self._clear_log, width=74, height=28,
                    fill=UI["surface_alt"], active=UI["line"],
                    fg=UI["text"], radius=8).pack(side="right")
        self.log_text = scrolledtext.ScrolledText(
            logframe, height=6, wrap="none", font=("Consolas", 9),
            bg=UI["surface_alt"], fg=UI["text"],
            insertbackground=UI["accent"], relief="flat",
            highlightthickness=0, padx=8, pady=6)
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")
        for tag, color in (("INFO", UI["muted"]), ("OK", UI["ok"]),
                           ("WARN", UI["warn"]), ("ERR", UI["err"])):
            self.log_text.tag_configure(tag, foreground=color)

        # 页面容器
        pages = tk.Frame(content, bg=UI["bg"])
        pages.pack(side="top", fill="both", expand=True, padx=20, pady=(16, 8))
        self.pages = {}
        for key in ("tasks", "task_edit", "settings", "help"):
            f = tk.Frame(pages, bg=UI["bg"])
            self.pages[key] = f

        # ===== 任务管理页（控制条 + 任务队列，一体布局）=====
        tp = self.pages["tasks"]

        # 一体化运行控制卡片：进度环 + 状态 + 运行按钮 + 次要按钮
        hero = tk.Frame(tp, bg=UI["surface"], highlightbackground=UI["line"],
                        highlightthickness=1)
        hero.pack(side="top", fill="x")
        hero_in = tk.Frame(hero, bg=UI["surface"])
        hero_in.pack(fill="x", padx=20, pady=14)
        ring = tk.Canvas(hero_in, width=64, height=64, bg=UI["surface"], highlightthickness=0)
        ring.grid(row=0, column=0, rowspan=2, padx=(0, 16))
        ring.create_oval(6, 6, 58, 58, outline=UI["line"], width=7)
        self.progress_canvas = ring
        self.progress_arc = ring.create_arc(6, 6, 58, 58, start=90, extent=0,
                                            style="arc", outline=UI["accent"], width=7)
        self.progress_text = ring.create_text(32, 32, text="0%",
                                              font=("MiSans", 13, "bold"), fill=UI["text"])
        self.hero_title = tk.StringVar(value="准备就绪")
        self.hero_sub = tk.StringVar(value="")
        tk.Label(hero_in, textvariable=self.hero_title, font=("MiSans", 14, "bold"),
                 bg=UI["surface"], fg=UI["text"]).grid(row=0, column=1, sticky="w")
        tk.Label(hero_in, textvariable=self.hero_sub, font=("MiSans", 9),
                 bg=UI["surface"], fg=UI["muted"]).grid(row=1, column=1, sticky="w", pady=(3, 0))
        hero_actions = tk.Frame(hero_in, bg=UI["surface"])
        hero_actions.grid(row=0, column=2, rowspan=2, sticky="e", padx=(20, 0))
        # 状态标签移到一键运行按钮左侧
        self.status = tk.StringVar(value="空闲 — 请先填写脚本路径")
        self.status_lbl = tk.Label(hero_actions, textvariable=self.status,
                                   font=("MiSans", 10), bg=UI["accent_soft"],
                                   fg=UI["accent"], padx=12, pady=7)
        self.status_lbl.pack(side="left", padx=(0, 12))
        self.btn_start = RoundButton(hero_actions, "▶  一键运行", lambda: self._run(False),
                                     width=132, height=42, fill=UI["accent"],
                                     active=UI["accent_deep"], fg="#FFFFFF",
                                     font=("MiSans", 12, "bold"), radius=10)
        self.btn_start.pack(side="left", padx=(0, 8))
        self.btn_stop = RoundButton(hero_actions, "停止", self._stop, width=72, height=42,
                                    fill=UI["surface_alt"], active=UI["line"],
                                    fg=UI["text"], radius=10)
        self.btn_stop.set_state("disabled")
        self.btn_stop.pack(side="left")
        hero_in.columnconfigure(1, weight=1)
        # 次要按钮条（与控制卡同一容器，颜色统一，不突兀）
        tb = tk.Frame(hero, bg=UI["surface_alt"])
        tb.pack(fill="x")
        tb_in = tk.Frame(tb, bg=UI["surface_alt"])
        tb_in.pack(fill="x", padx=20, pady=8)
        RoundButton(tb_in, "单独运行", lambda: self._run(True), width=88, height=30,
                    fill=UI["surface"], active=UI["accent_soft"],
                    fg=UI["accent"], radius=8).pack(side="left", padx=(0, 8))
        RoundButton(tb_in, "保存配置", self._save_clicked, width=84, height=30,
                    fill=UI["surface"], active=UI["line"],
                    fg=UI["text"], radius=8).pack(side="left", padx=(0, 8))
        RoundButton(tb_in, "配置目录", self._open_folder, width=80, height=30,
                    fill=UI["surface"], active=UI["line"],
                    fg=UI["text"], radius=8).pack(side="left", padx=(0, 8))
        self.btn_admin = RoundButton(tb_in, self._admin_text(), self._ask_elevate,
                                     width=120, height=30, radius=8)
        self.btn_admin.pack(side="right")
        self._paint_admin_button()

        # 任务队列标题 + 新增按钮
        q_head = tk.Frame(tp, bg=UI["bg"])
        q_head.pack(fill="x", pady=(14, 6))
        tk.Label(q_head, text="任务队列", font=("MiSans", 13, "bold"),
                 bg=UI["bg"], fg=UI["text"]).pack(side="left")
        tk.Label(q_head, text="拖动卡片调整顺序 · 点右侧开关启用 / 停用 · 点齿轮编辑",
                 font=("MiSans", 9), bg=UI["bg"], fg=UI["muted"]).pack(side="left", padx=(12, 0))
        self.task_count_var = tk.StringVar(value="")
        tk.Label(q_head, textvariable=self.task_count_var, font=("MiSans", 9),
                 bg=UI["bg"], fg=UI["muted"]).pack(side="right", padx=(8, 0))
        RoundButton(q_head, "＋ 新增", self._add_task, width=80, height=28,
                    fill=UI["accent_soft"], active=UI["accent_line"],
                    fg=UI["accent"], radius=8).pack(side="right")

        # 任务卡片列表（占满宽度）
        list_card = tk.Frame(tp, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1)
        list_card.pack(fill="both", expand=True)
        self.task_canvas = tk.Canvas(list_card, bg=UI["surface"], highlightthickness=0)
        self.task_scroll = ttk.Scrollbar(list_card, orient="vertical", command=self.task_canvas.yview)
        self.task_canvas.configure(yscrollcommand=self.task_scroll.set)
        self.task_canvas.pack(side="left", fill="both", expand=True)
        self.task_scroll.pack(side="right", fill="y")
        self.card_bounds = []
        self.drag_items = []
        self.task_canvas.bind("<ButtonPress-1>", self._on_press)
        self.task_canvas.bind("<B1-Motion>", self._drag_motion)
        self.task_canvas.bind("<ButtonRelease-1>", self._drag_drop)
        self.task_canvas.bind("<MouseWheel>",
                              lambda e: self.task_canvas.yview_scroll(int(-e.delta / 120), "units"))
        # 画布首次布局完成前 winfo_width() 为 1，卡片会按 420px 画窄；
        # 宽度就绪后用 Configure 事件按真实宽度重绘一次。
        self._last_canvas_w = 0
        self.task_canvas.bind("<Configure>", self._on_canvas_configure)

        # ===== 任务设置页（二级菜单）=====
        ep = self.pages["task_edit"]
        ep_head = tk.Frame(ep, bg=UI["bg"])
        ep_head.pack(fill="x", pady=(0, 10))
        RoundButton(ep_head, "← 返回任务列表", lambda: self._nav_to("tasks"),
                    width=126, height=30, fill=UI["surface"], active=UI["accent_soft"],
                    fg=UI["accent"], radius=8).pack(side="left")
        self.edit_title = tk.StringVar(value="任务设置")
        tk.Label(ep_head, textvariable=self.edit_title, font=("MiSans", 14, "bold"),
                 bg=UI["bg"], fg=UI["text"]).pack(side="left", padx=(16, 0))
        edit_card = tk.Frame(ep, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1)
        edit_card.pack(fill="both", expand=True)
        edit_outer, edit_inner = self._scroll_frame(edit_card)
        self._build_task_tab(edit_inner)
        edit_foot = tk.Frame(ep, bg=UI["bg"])
        edit_foot.pack(fill="x", pady=(10, 0))
        RoundButton(edit_foot, "保存并返回", lambda: (self._sync_form(), self._save(),
                                                  self._nav_to("tasks")),
                    width=118, height=32, fill=UI["accent"], active=UI["accent_deep"],
                    fg="#FFFFFF", radius=8).pack(side="right")

        # ===== 设置页 =====
        settingspage = self.pages["settings"]
        set_card = tk.Frame(settingspage, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1)
        set_card.pack(fill="both", expand=True)
        set_outer, set_inner = self._scroll_frame(set_card)
        self._build_global_tab(set_inner)

        # ===== 说明页 =====
        helppage = self.pages["help"]
        help_card = tk.Frame(helppage, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1)
        help_card.pack(fill="both", expand=True)
        help_text = scrolledtext.ScrolledText(
            help_card, wrap="word", font=("MiSans", 10), bg=UI["surface"],
            fg=UI["text"], insertbackground=UI["accent"], relief="flat",
            highlightthickness=0, padx=16, pady=12)
        help_text.pack(fill="both", expand=True, padx=6, pady=6)
        help_text.insert("1.0", HELP_TEXT)
        help_text.configure(state="disabled")

        # 默认显示任务管理
        self._nav_to("tasks")
        self._update_progress()

    def _nav_to(self, key):
        """侧栏切换页面：显示目标页，隐藏其余页。"""
        if key not in self.pages:
            return
        for name, page in self.pages.items():
            if name == key:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()
        for name, btn in self.nav_buttons.items():
            btn.set_active(name == key)
        if key == "tasks":
            self.after(40, self._refresh_list)

    def _scroll_frame(self, parent):
        outer = ttk.Frame(parent, style="Card.TFrame")
        canvas = tk.Canvas(outer, highlightthickness=0, bg=UI["surface"])
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas, style="Card.TFrame", padding=(4, 6, 8, 6))
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win_id, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.bind("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        outer.pack(fill="both", expand=True)
        return outer, inner

    def _section(self, parent, text, row):
        ttk.Label(parent, text=text, font=("MiSans", 10, "bold"),
                  foreground=UI["accent"]).grid(row=row, column=0, columnspan=3,
                                             sticky="w", pady=(14, 4), padx=6)
        return row + 1

    def _field(self, parent, label, key, row, browse=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(8, 4), pady=3)
        var = tk.StringVar()
        entry = ttk.Entry(parent, textvariable=var, width=52)
        entry.grid(row=row, column=1, sticky="ew", padx=(0, 6), pady=3)
        self.entries[key] = entry
        self.vars[key] = var
        if browse:
            RoundButton(parent, browse, lambda: self._browse(key), width=62, height=28,
                        fill=UI["accent_soft"], active=UI["accent_line"], fg=UI["accent"]).grid(
                            row=row, column=2, sticky="w", pady=3)
        parent.columnconfigure(1, weight=1)
        return row + 1

    def _combo(self, parent, label, key, row, values, editable=False):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(8, 4), pady=3)
        var = tk.StringVar()
        box = ttk.Combobox(parent, textvariable=var, values=values,
                           state="normal" if editable else "readonly", width=49)
        box.grid(row=row, column=1, sticky="ew", padx=(0, 6), pady=3)
        self.vars[key] = var
        return row + 1

    def _check(self, parent, text, key, row):
        var = tk.BooleanVar(value=False)
        ttk.Checkbutton(parent, text=text, variable=var).grid(row=row, column=1,
                                                              sticky="w", pady=3)
        self.vars[key] = var
        return row + 1

    def _build_task_tab(self, parent):
        self._adv_parent = parent
        self.adv_rows = []
        self._adv_visible = True

        ttk.Label(parent, text="只需填「游戏名称」和「脚本路径」，其他保持默认。",
                  font=("MiSans", 9, "bold"), foreground=UI["accent"]).grid(
                      row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(4, 4))

        row = 1
        row = self._section(parent, "第一步：选好脚本", row)
        row = self._field(parent, "游戏名称", "name", row)
        lanes = sorted({(t.get("lane") or "PC").strip() or "PC" for t in self.cfg["tasks"]})
        row = self._combo(parent, "和谁一起跑", "lane", row, lanes, editable=True)
        row = self._field(parent, "脚本名称", "script_name", row)
        row = self._field(parent, "脚本路径", "exe", row, browse="浏览")
        ttk.Label(parent, text="点「浏览」选文件，不用手打路径。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1

        row = self._section(parent, "第二步：怎么算清完了（已填好，一般不用改）", row)
        row = self._combo(parent, "完成方式", "detect_mode", row,
                          [DETECT_MODES[k] for k in DETECT_MODES])
        ttk.Label(parent, text="保持默认就行；选「一直挂着」的脚本不会被本程序关闭。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1
        r = row
        row = self._check(parent, "用管理员身份启动这个脚本（推荐打开）", "run_as_admin", row)
        ttk.Label(parent, text="脚本要求管理员权限时勾上；不用权限的可以取消。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=r + 1, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1

        adv_tip_row = row
        ttk.Label(parent, text="下面是高级设置，看不懂就别动，藏起来即可。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(6, 2))
        self.adv_rows.append(adv_tip_row)
        row += 1
        btn_row = row
        self.btn_advanced = RoundButton(parent, "展开高级设置 ▾", self._toggle_advanced,
                                        width=132, height=28,
                                        fill=UI["accent_soft"], active=UI["accent_line"], fg=UI["accent"])
        self.btn_advanced.grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=4)
        self.adv_rows.append(btn_row)
        row += 1

        def adv_section(text, current):
            r = current
            current = self._section(parent, text, current)
            self.adv_rows.append(r)
            return current

        def adv_field(label, key, current, browse=None):
            r = current
            current = self._field(parent, label, key, current, browse=browse)
            self.adv_rows.append(r)
            return current

        row = adv_section("高级：脚本启动设置", row)
        row = adv_field("启动参数（一般留空）", "args", row)
        row = adv_field("工作目录（一般留空）", "workdir", row, browse="浏览")
        row = adv_section("高级：游戏识别与等待", row)
        row = adv_field("游戏进程名", "game_process", row)
        row = adv_field("Android 包名", "adb_package", row)
        row = adv_field("检测命令", "check_command", row)
        r = row
        row = self._combo(parent, "判定条件(可输入 contains:关键字)", "check_expect", row,
                          list(CHECK_EXPECTS.values()) + ["contains:关键字"], editable=True)
        self.adv_rows.append(r)
        row = adv_field("等待游戏出现(秒)", "start_wait", row)
        row = adv_field("最多等几分钟（0=用全局）", "timeout_minutes", row)
        r = row
        row = adv_field("固定运行时间(秒)", "fixed_seconds", row)
        RoundButton(parent, "查进程", self._show_processes, width=62, height=28,
                    fill=UI["accent_soft"], active=UI["accent_line"], fg=UI["accent"]).grid(
                        row=r, column=2, sticky="w", pady=3)
        row = adv_section("高级：自动点「开始」（脚本要手动点开始才跑时用）", row)
        r = row
        row = self._check(parent, "启动后自动点一下脚本的「开始」按钮", "click_start", r)
        self.adv_rows.append(r)
        r = row
        ttk.Label(parent, text="开始按钮位置").grid(row=r, column=0, sticky="w", padx=(8, 4), pady=3)
        self.click_var = tk.StringVar(value="还没标定")
        ttk.Label(parent, textvariable=self.click_var, foreground=UI["accent"]).grid(
            row=r, column=1, sticky="w", padx=(0, 6), pady=3)
        RoundButton(parent, "标定", self._calibrate_click, width=62, height=28,
                    fill=UI["accent_soft"], active=UI["accent_line"], fg=UI["accent"]).grid(
                        row=r, column=2, sticky="w", pady=3)
        self.adv_rows.append(r)
        row += 1
        r = row
        row = adv_field("启动后等几秒再点（脚本加载慢就调大）", "click_delay", r)
        ttk.Label(parent, text="点「标定」后 5 秒内把鼠标移到脚本的「开始」按钮上不要动。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        self.adv_rows.append(row)
        row += 1
        row = adv_section("高级：模拟器与收尾", row)

        row = adv_field("模拟器程序", "emulator_exe", row, browse="浏览")
        row = adv_field("模拟器参数（一般留空）", "emulator_args", row)
        row = adv_field("模拟器等待(秒)", "emulator_wait", row)
        row = adv_field("完成后再等几秒", "post_delay", row)
        r = row
        row = self._check(parent, "完成后关闭脚本", "close_script_on_done", row)
        self.adv_rows.append(r)
        # 可视化面板（ALAS 用自带原生窗口，其他脚本用浏览器）：显示进度，不抢焦点
        row = adv_section("高级：可视化面板（看进度，不抢焦点）", row)
        r = row
        row = self._check(parent, "启动后打开可视化面板（推荐）", "webui_on_start", row)
        self.adv_rows.append(r)
        row = adv_field("面板网址（非 ALAS 脚本用浏览器打开）", "webui_url", row)
        ttk.Label(parent, text="ALAS 会自动调出它自己的窗口并最小化，无需网址；"
                               "其他脚本用浏览器打开上面的网址，窗口显示但不抢焦点。留空则不打开。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=1, columnspan=2, sticky="w", padx=(0, 6), pady=(0, 4))
        self.adv_rows.append(row)
        row += 1

        # 记住高级控件，之后靠这份列表显示/隐藏（按钮本身要一直可见）
        self.adv_widgets = [w for r in self.adv_rows
                            for w in parent.grid_slaves(row=r)
                            if w is not self.btn_advanced]
        # 默认收起高级设置
        self._toggle_advanced()

    def _refresh_click_label(self):
        if not hasattr(self, "click_var"):
            return
        if not self.cfg["tasks"]:
            return
        task = self.cfg["tasks"][min(self.index, len(self.cfg["tasks"]) - 1)]
        x, y = int(task.get("click_x") or 0), int(task.get("click_y") or 0)
        nm = (task.get("click_name") or "").strip()
        if nm and (x or y):
            self.click_var.set("%s (%d,%d)" % (nm[:16], x, y))
        else:
            self.click_var.set("%d, %d" % (x, y) if (x and y) else "还没标定 —— 点右边「标定」")

    def _calibrate_click(self):
        self._sync_form()
        self._calib_left = 5
        self._calib_tick()

    def _calib_tick(self):
        if self._calib_left > 0:
            self.status.set("还剩 %d 秒：把鼠标移到脚本的「开始」按钮上，不要动"
                            % self._calib_left)
            self._calib_left -= 1
            self.after(1000, self._calib_tick)
            return
        x, y = cursor_pos()
        task = self.cfg["tasks"][self.index]
        nm, aid = uia_element_at(x, y)
        task["click_x"], task["click_y"] = int(x), int(y)
        task["click_name"], task["click_auto_id"] = nm, aid
        task["click_start"] = True
        self.vars["click_start"].set(True)
        self._refresh_click_label()
        self._save()
        self.status.set("已记下按钮：%s（位置 %d, %d）" % (nm or "未识别名字", x, y))

    def _toggle_advanced(self):
        show = not self._adv_visible
        self._adv_visible = show
        for widget in self.adv_widgets:
            if show:
                widget.grid()
            else:
                widget.grid_remove()
        self.btn_advanced.itemconfigure(
            self.btn_advanced.label,
            text="收起高级设置 ▴" if show else "展开高级设置 ▾")

    def _build_global_tab(self, parent):
        row = 0
        ttk.Label(parent, text="这页基本不用改，只有模拟器识别不了时才填 ADB 路径。",
                  font=("MiSans", 9, "bold"), foreground=UI["accent"]).grid(
                      row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(4, 6))
        row = 1
        row = self._section(parent, "一般不用动", row)
        row = self._field(parent, "两个游戏之间等几秒", "g_between_delay", row)
        row = self._field(parent, "每个游戏最多等几分钟", "g_default_timeout", row)
        row = self._field(parent, "ADB 路径（模拟器用，一般留空）", "g_adb_path", row, browse="浏览")
        row = self._combo(parent, "等太久怎么办", "g_on_timeout", row,
                          ["询问我", "跳过并继续", "停止队列"])
        row = self._combo(parent, "脚本启动失败怎么办", "g_on_task_fail", row,
                          ["询问我", "跳过并继续", "停止队列"])
        row = self._section(parent, "权限", row)
        r = row
        row = self._check(parent, "打开程序时自动申请管理员权限（只弹一次确认框）", "g_elevate_app", row)
        ttk.Label(parent, text="关掉后每个脚本启动时才会单独弹确认框；一般保持勾选。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=r + 1, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1
        ttk.Label(parent, text="如果需要填 ADB：点「浏览」选 UU模拟器安装目录里的 adb.exe。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row + 1, column=0, columnspan=3, sticky="w", padx=8)
        row += 2
        row = self._section(parent, "脚本更新", row)
        row = self._field(parent, "三月七更新代理（留空直连）", "g_m7a_update_proxy", row)
        ttk.Label(parent, text="三月七更新总失败时，可填本机代理，如 http://127.0.0.1:7890；"
                               "留空则直连（官方已内置国内镜像测速）。",
                  font=("MiSans", 9), foreground=UI["muted"]).grid(
                      row=row, column=1, columnspan=2, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1

    # ---------- 表单与列表 ----------
    def _coerce(self, key, value):
        if key in INT_KEYS or key.startswith("g_") and key[2:] in INT_KEYS:
            try:
                return int(str(value).strip() or 0)
            except ValueError:
                return 0
        if key in BOOL_KEYS or key.startswith("g_") and key[2:] in BOOL_KEYS:
            return bool(value)
        return str(value)

    def _reverse_mode(self, text):
        for k, v in DETECT_MODES.items():
            if v == text:
                return k
        return "script_exit"

    def _reverse_expect(self, text):
        for k, v in CHECK_EXPECTS.items():
            if v == text or k == text:
                return k
        if text.startswith("contains:"):
            return text
        if text:
            return "contains:" + text
        return "empty"

    def _sync_form(self):
        if not self._loaded or not self.vars:
            return
        # 表单尚未加载到当前索引时禁止写入，避免把上一个任务的内容覆盖到别的任务上
        if getattr(self, "_form_loaded_index", None) != self.index:
            return
        if not 0 <= self.index < len(self.cfg["tasks"]):
            return
        target = self.cfg["tasks"][self.index]
        for key, var in self.vars.items():
            if key.startswith("g_"):
                real = key[2:]
                if key in ("g_on_timeout", "g_on_task_fail"):
                    raw = var.get()
                    self.cfg["settings"][real] = next(
                        (k for k, v in POLICY_LABELS.items() if v == raw or k == raw), "ask")
                else:
                    self.cfg["settings"][real] = self._coerce(real, var.get())
            elif key == "detect_mode":
                target["detect_mode"] = self._reverse_mode(var.get())
            elif key == "check_expect":
                target["check_expect"] = self._reverse_expect(var.get())
            else:
                target[key] = self._coerce(key, var.get())

    def _load_form(self, task):
        # 标记表单已切换到当前索引，之后 _sync_form 才允许写回
        self._form_loaded_index = self.index
        for key, var in self.vars.items():
            if key.startswith("g_"):
                if key in ("g_on_timeout", "g_on_task_fail"):
                    value = POLICY_LABELS.get(self.cfg["settings"].get(key[2:]), POLICY_LABELS["ask"])
                else:
                    value = self.cfg["settings"].get(key[2:], "")
            elif key == "detect_mode":
                value = DETECT_MODES.get(task.get("detect_mode"), DETECT_MODES["script_exit"])
            elif key == "check_expect":
                exp = task.get("check_expect", "empty")
                value = CHECK_EXPECTS.get(exp, exp)
            else:
                value = task.get(key, "")
            if isinstance(var, tk.BooleanVar):
                var.set(bool(value))
            else:
                var.set(str(value))

    # ---------- 控制台概览 ----------
    def _update_progress(self):
        """把运行状态同步到控制台圆形进度。"""
        if not hasattr(self, "progress_arc"):
            return
        enabled = sum(1 for t in self.cfg["tasks"] if t.get("enabled", True))
        if self.lane_state:
            done = sum(v[0] for v in self.lane_state.values())
            total = sum(v[1] for v in self.lane_state.values())
            pct = max(0, min(100, int(done * 100 / total))) if total else 0
            self.progress_canvas.itemconfigure(self.progress_arc, extent=max(1, pct * 3.6))
            self.progress_canvas.itemconfigure(self.progress_text, text="%d%%" % pct)
            self.hero_title.set("正在运行")
            self.hero_sub.set("按启用顺序清理 %d 个日常任务" % enabled)
        else:
            self.progress_canvas.itemconfigure(self.progress_arc, extent=0)
            self.progress_canvas.itemconfigure(self.progress_text, text="0%")
            self.hero_title.set("准备就绪")
            self.hero_sub.set("已启用 %d 个任务 · 点「一键运行」开始" % enabled)

    def _list_width(self):
        """任务列表的有效绘制宽度；窗口未布局完成时给一个下限。"""
        return max(self.task_canvas.winfo_width(), 420)

    def _on_canvas_configure(self, event=None):
        """画布宽度就绪后按真实宽度重绘；拖动中不重绘以免打断动画。"""
        w = self._list_width()
        if w == getattr(self, "_last_canvas_w", 0):
            return
        if getattr(self, "drag_from", None) is not None:
            return  # 拖动中不重绘，保留待重绘的宽度变化
        self._last_canvas_w = w
        self._refresh_list()

    def _refresh_list(self):
        """把任务列表画成现代卡片，右侧含设置按钮与启用开关。"""
        c = self.task_canvas
        c.delete("all")
        self.card_bounds = []
        self.drag_items = []
        w = self._list_width()
        x1, x2 = 12, w - 14
        h, gap, top = 78, 10, 10
        tasks = self.cfg["tasks"]
        daily_results = ensure_daily(self.cfg, persist=False).get("results", {})
        self.task_count_var.set("共 %d 个任务" % len(tasks))
        for i, task in enumerate(tasks):
            before = set(c.find_all())
            y1 = top + i * (h + gap)
            y2 = y1 + h
            lane = (task.get("lane") or "PC").strip() or "PC"
            lane_color = UI["emu"] if lane != "PC" else UI["pc"]
            enabled = bool(task.get("enabled", True))
            selected = i == self.index

            round_poly(c, x1 + 1, y1 + 3, x2 + 1, y2 + 3, 14,
                       fill="#0C0C11", outline="")
            round_poly(c, x1, y1, x2, y2, 14,
                       fill=UI["accent_soft"] if selected else UI["surface"],
                       outline=UI["accent"] if selected else UI["line"],
                       width=2 if selected else 1)
            c.create_rectangle(x1 + 1, y1 + 14, x1 + 5, y2 - 14, fill=lane_color, outline="")
            round_poly(c, x1 + 14, y1 + 15, x1 + 44, y1 + 45, 11,
                       fill=UI["accent"] if selected else lane_color, outline="")
            c.create_text(x1 + 29, y1 + 30, text=str(i + 1),
                          font=("MiSans", 11, "bold"), fill="#FFFFFF")

            name = task.get("name", "") or "未命名"
            script = task.get("script_name", "") or "未设置脚本"
            mode = TREE_MODE.get(task.get("detect_mode"), "")
            # 右侧交互区起点：齿轮 + 开关，任务名/脚本各行都只用到这里之前
            right_edge = x2 - 108
            def fit_text(s, limit, size=12):
                used, out = 0, ""
                for ch in s:
                    cw = size if ord(ch) > 127 else size * 0.56
                    if used + cw > limit:
                        break
                    used += cw
                    out += ch
                return out if out == s else out.rstrip() + "…"
            # 第一行：任务名 + 今日完成状态（跨天自动清空）
            today_rec = daily_results.get(name) or {}
            if today_rec.get("status") == "ok":
                state_label, state_color = "✓ 今日完成", UI["ok"]
            elif today_rec.get("status"):
                state_label, state_color = "✗ 今日失败", UI["err"]
            else:
                state_label, state_color = "", UI["muted"]
            state_w = 88 if state_label else 0
            text_limit = right_edge - (x1 + 56) - 6 - state_w
            c.create_text(x1 + 56, y1 + 24, text=fit_text(name, text_limit),
                          font=("MiSans", 12, "bold"),
                          fill=UI["text"] if enabled else UI["muted"], anchor="w")
            if state_label:
                c.create_text(right_edge - 2, y1 + 24, text=state_label,
                              font=("MiSans", 9, "bold"), fill=state_color, anchor="e")
            # 第二行：脚本名 + 完成方式，lane 徽章移到本行最右（紧邻齿轮），彻底错开
            sub = "%s  ·  %s" % (script, mode)
            lane_w = 52
            sub_limit = right_edge - lane_w - 10 - (x1 + 56)
            c.create_text(x1 + 56, y1 + 49, text=fit_text(sub, sub_limit, 9),
                          font=("MiSans", 9), fill=UI["muted"], anchor="w")
            badge_x2 = right_edge - 2
            round_poly(c, badge_x2 - lane_w, y1 + 37, badge_x2, y1 + 61, 10,
                       fill=lane_color, outline="")
            c.create_text(badge_x2 - lane_w / 2, y1 + 49, text=lane[:4],
                          font=("MiSans", 9, "bold"), fill="#FFFFFF")

            # 设置按钮：Lucide 风格极简线性齿轮（圆形底，位于卡片右侧中部）
            gear_x = x2 - 96
            round_poly(c, gear_x - 15, y1 + 13, gear_x + 15, y1 + 45, 14,
                       fill=UI["accent_soft"], outline=UI["accent_line"])
            gear_icon(c, gear_x, y1 + 29, 8, UI["accent"], width=2)
            # 启用开关（最右侧）
            sx1, sx2 = x2 - 70, x2 - 14
            sy1, sy2 = y1 + 26, y1 + 50
            round_poly(c, sx1, sy1, sx2, sy2, 11,
                       fill=UI["ok"] if enabled else "#3A3A46", outline="")
            cx = sx2 - 11 if enabled else sx1 + 11
            c.create_oval(cx - 8, sy1 + 3, cx + 8, sy2 - 3, fill="#FFFFFF", outline="")
            self.card_bounds.append((y1, y2, i))
            self.drag_items.append([it for it in c.find_all() if it not in before])
        c.configure(scrollregion=(0, 0, w, top + len(tasks) * (h + gap) + 8))

    def _select(self, index):
        if not 0 <= index < len(self.cfg["tasks"]):
            return
        self._sync_form()
        self.index = index
        self._load_form(self.cfg["tasks"][index])
        self._refresh_list()
        self._refresh_click_label()

    def _card_index_at(self, event):
        y = self.task_canvas.canvasy(event.y)
        for y1, y2, idx in self.card_bounds:
            if y1 <= y <= y2:
                return idx
        return None

    def _on_press(self, event):
        idx = self._card_index_at(event)
        if idx is None:
            return
        x = self.task_canvas.canvasx(event.x)
        w = self._list_width()
        task = self.cfg["tasks"][idx]
        # 点设置按钮 -> 进入任务设置二级页
        gear_x = w - 14 - 96
        if gear_x - 17 <= x <= gear_x + 17:
            self._sync_form()
            self.index = idx
            self._load_form(task)
            self._refresh_list()
            self.edit_title.set("编辑：%s" % (task.get("name") or "任务"))
            self._nav_to("task_edit")
            return "break"
        # 点开关 -> 启用 / 停用
        if x >= w - 72:
            self._sync_form()
            task = self.cfg["tasks"][idx]
            task["enabled"] = not task.get("enabled", True)
            self.index = idx
            self._refresh_list()
            self._save()
            self.status.set("%s 已%s" % (task.get("name", ""),
                                         "启用" if task["enabled"] else "停用"))
            return "break"
        # 其余区域 -> 选中并准备拖动
        if idx != self.index:
            self._select(idx)
        self.drag_from = idx
        cy = self.task_canvas.canvasy(event.y)
        self.drag_offset = cy - self.card_bounds[idx][0]
        self.drag_target_y = self.card_bounds[idx][0]
        self.drag_current_y = self.drag_target_y
        self._drag_animating = False
        self.task_canvas.configure(cursor="fleur")
        for it in self.drag_items[idx]:
            self.task_canvas.tag_raise(it)
        self.status.set("拖动排序：%s —— 上下拖动，松开完成" %
                        self.cfg["tasks"][idx].get("name", ""))
        return "break"

    def _card_index_at_y(self, y):
        for y1, y2, idx in self.card_bounds:
            if y1 <= y <= y2:
                return idx
        return None

    def _animate_drag(self):
        """缓动动画：被拖卡片仅沿纵向跟随鼠标。"""
        if self.drag_from is None:
            self._drag_animating = False
            return
        cur, tgt = self.drag_current_y, self.drag_target_y
        diff = tgt - cur
        if abs(diff) > 0.6:
            dy = diff * 0.35
            self.drag_current_y = cur + dy
            c = self.task_canvas
            for it in self.drag_items[self.drag_from]:
                coords = list(c.coords(it))
                for k in range(1, len(coords), 2):
                    coords[k] += dy
                c.coords(it, *coords)
            self.after(16, self._animate_drag)
        else:
            if diff:
                c = self.task_canvas
                for it in self.drag_items[self.drag_from]:
                    coords = list(c.coords(it))
                    for k in range(1, len(coords), 2):
                        coords[k] += diff
                    c.coords(it, *coords)
            self.drag_current_y = tgt
            self._drag_animating = False

    def _drag_motion(self, event):
        if self.drag_from is None:
            return
        cy = self.task_canvas.canvasy(event.y)
        h = 78
        top = 10
        max_y = max(top, self.card_bounds[-1][1] if self.card_bounds else top)
        target = max(top, min(cy - self.drag_offset, max_y - h))
        self.drag_target_y = target
        if not self._drag_animating:
            self._drag_animating = True
            self.after(16, self._animate_drag)
        over = self._card_index_at_y(target + self.drag_offset)
        if over is not None:
            self.status.set("拖动排序 → 放到第 %d 位" % (over + 1))

    def _drag_drop(self, event):
        if self.drag_from is None:
            return
        self.task_canvas.configure(cursor="")
        src = self.drag_from
        center_y = self.drag_current_y + self.drag_offset
        self.drag_from = None
        self._drag_animating = False
        dst = self._card_index_at_y(center_y)
        if dst is None or dst == src:
            self._refresh_list()
            self.status.set("空闲 — 顺序未变")
            return
        self._sync_form()
        tasks = self.cfg["tasks"]
        item = tasks.pop(src)
        tasks.insert(dst, item)
        self.index = dst
        self._load_form(item)
        self._refresh_list()
        self._save()
        self.status.set("已调整顺序：%s → 第 %d 位" % (item.get("name", ""), dst + 1))

    def _edit_selected(self):
        self._sync_form()
        widget = self.entries.get("name")
        if widget:
            widget.focus_set()
            widget.select_range(0, "end")
        self.status.set("正在编辑：%s（改完自动保存，或点“保存配置”）" %
                        self.cfg["tasks"][self.index].get("name", ""))

    def _toggle_selected(self):
        self._sync_form()
        t = self.cfg["tasks"][self.index]
        t["enabled"] = not t.get("enabled", True)
        self._refresh_list()
        self._save()

    def _add_task(self):
        self._sync_form()
        blank = dict(DEFAULT_TASKS[0])
        blank.update({"enabled": True, "name": "新任务", "script_name": "",
                      "exe": "", "args": "", "workdir": "", "detect_mode": "script_exit",
                      "game_process": "", "adb_package": "", "check_command": "",
                      "start_wait": 180, "emulator_wait": 20, "post_delay": 5,
                      "timeout_minutes": 90, "fixed_seconds": 300,
                      "close_script_on_done": True})
        self.cfg["tasks"].append(blank)
        self.index = len(self.cfg["tasks"]) - 1
        self._load_form(blank)
        self._refresh_list()
        self._save()

    def _delete_task(self):
        if len(self.cfg["tasks"]) <= 1:
            messagebox.showinfo("提示", "至少要保留一个任务。")
            return
        if not messagebox.askyesno("确认", "删除选中的任务？"):
            return
        self._sync_form()
        self.cfg["tasks"].pop(self.index)
        self.index = min(self.index, len(self.cfg["tasks"]) - 1)
        self._load_form(self.cfg["tasks"][self.index])
        self._refresh_list()
        self._save()

    def _copy_task(self):
        self._sync_form()
        t = copy.deepcopy(self.cfg["tasks"][self.index])
        t["name"] = t.get("name", "") + " 副本"
        self.cfg["tasks"].insert(self.index + 1, t)
        self.index += 1
        self._load_form(t)
        self._refresh_list()
        self._save()

    def _move(self, delta):
        tasks = self.cfg["tasks"]
        j = self.index + delta
        if not 0 <= j < len(tasks):
            return
        self._sync_form()
        tasks[self.index], tasks[j] = tasks[j], tasks[self.index]
        self.index = j
        self._refresh_list()
        self._save()
        self.status.set("已调整顺序：%s → 第 %d 位" % (tasks[j].get("name", ""), j + 1))

    def _browse(self, key):
        if key == "workdir":
            path = filedialog.askdirectory(title="选择工作目录")
        else:
            path = filedialog.askopenfilename(
                title="选择文件",
                filetypes=[("可执行文件或脚本", "*.exe;*.bat;*.cmd;*.py"), ("所有文件", "*.*")])
        if path:
            self.vars[key].set(path)
            self._sync_form()
            self._save()

    def _show_processes(self):
        keyword = self.vars["game_process"].get().strip()
        win = tk.Toplevel(self)
        win.title("当前 Windows 进程")
        win.geometry("640x420")
        win.configure(bg=UI["surface"])
        ttk.Label(win, text="输入关键字过滤，例如 StarRail / Yuanshen：").pack(anchor="w", padx=10, pady=(10, 2))
        var = tk.StringVar(value=keyword)
        entry = ttk.Entry(win, textvariable=var)
        entry.pack(fill="x", padx=10)
        text = scrolledtext.ScrolledText(win, wrap="none", font=("Consolas", 9),
                                         bg=UI["surface_alt"], fg=UI["text"], relief="flat",
                                         highlightbackground=UI["line"], highlightthickness=1)
        text.pack(fill="both", expand=True, padx=10, pady=8)

        def refresh():
            text.configure(state="normal")
            text.delete("1.0", "end")
            kw = var.get().strip().lower()
            lines = [line for line in tasklist_text().splitlines()
                     if line.strip() and (not kw or kw in line.lower())]
            text.insert("1.0", "\n".join(lines[:300]) or "(没有匹配的进程)")
            text.configure(state="disabled")

        RoundButton(win, "刷新", refresh, width=80, height=30,
                    fill=UI["accent"], active=UI["accent_deep"], fg="#FFFFFF").pack(pady=(0, 10))
        entry.bind("<Return>", lambda e: refresh())
        refresh()

    def _save(self):
        save_config(self.cfg)

    def _save_clicked(self):
        self._sync_form()
        self._save()
        messagebox.showinfo("保存", "配置已保存到 config.json")

    def _open_folder(self):
        try:
            os.startfile(str(CONFIG_PATH.parent))
        except Exception as exc:
            messagebox.showerror("错误", str(exc))

    # ---------- 更新检查与一键更新 ----------
    def _check_updates_clicked(self):
        """检查 6 个脚本；有更新时可在这里直接一键更新，不用再打开各软件。"""
        win = tk.Toplevel(self)
        win.title("脚本更新")
        win.geometry("720x660")
        win.minsize(680, 560)
        win.transient(self)
        win.configure(bg=UI["surface"])
        try:
            win.iconbitmap(default="")
        except Exception:
            pass
        win.grab_set()
        # 系统标题栏默认是浅白色，与深色界面割裂；这里同样染成深色
        # 窗口映射完成后再设一次，确保 HWND 就绪且不被打回浅色
        _style = lambda: apply_dark_caption(win, bg_color=UI["nav"],
                                            text_color="#E8EAF2", hide_icon=True)
        apply_dark_caption(win, bg_color=UI["nav"], text_color="#E8EAF2", hide_icon=True)
        win.bind("<Map>", lambda e: _style(), add="+")
        win.after(200, _style)

        head = tk.Frame(win, bg=UI["surface"])
        head.pack(fill="x", padx=18, pady=(16, 8))
        ttk.Label(head, text="脚本更新检查", font=("MiSans", 14, "bold")).pack(anchor="w")
        ttk.Label(head, text="检查是只读的；确认后「一键更新」会调用各脚本自带的更新方式。",
                  font=("MiSans", 9), foreground=UI["muted"]).pack(anchor="w", pady=(2, 0))

        status_var = tk.StringVar(value="正在检查 0 / %d ..." % len(UPDATE_CHECKS))
        ttk.Label(win, textvariable=status_var, font=("MiSans", 10),
                  foreground=UI["accent"]).pack(anchor="w", padx=18, pady=(4, 4))

        progress_frame = tk.Frame(win, bg=UI["surface"])
        progress_text = tk.StringVar(value="")
        ttk.Label(progress_frame, textvariable=progress_text, font=("MiSans", 9),
                  foreground=UI["muted"]).pack(anchor="w", pady=(0, 2))
        progress_bar = ttk.Progressbar(progress_frame, mode="determinate",
                                       maximum=100, value=0)
        progress_bar.pack(fill="x")
        progress_frame.pack_forget()

        frame = tk.Frame(win, bg=UI["surface"])
        canvas = tk.Canvas(frame, bg=UI["surface"], highlightthickness=0)
        sb = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=UI["surface"])
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        # 列表宽度跟随窗口，避免右侧「更新方式」被裁掉
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(inner_id, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"))

        # 底部区域自下而上先占位：窗口高度不够时压缩中间列表，按钮和说明始终完整可见
        # pack side=bottom 是「先 pack 的贴最底」，所以顺序为 按钮 → 说明 → 日志 → 标题
        bottom = tk.Frame(win, bg=UI["surface"])
        bottom.pack(side="bottom", fill="x", padx=18, pady=(10, 14))

        tip = ("说明：一键更新只走官方更新器 / 官方仓库；本地有未提交修改的 git 项目会跳过以免覆盖设置。\n"
               "更新器若弹窗请按提示点一下；更新期间不要运行日常任务。\n"
               "下载失败会自动换源重试；想中途退出点「关闭」确认即可，不会卡住。")
        ttk.Label(win, text=tip, font=("MiSans", 9), foreground=UI["muted"],
                  justify="left").pack(side="bottom", anchor="w", padx=18, pady=(2, 6))

        log_text = scrolledtext.ScrolledText(win, wrap="word", height=5,
                                             font=("Consolas", 9), bg=UI["surface_alt"],
                                             fg=UI["text"], relief="flat",
                                             highlightbackground=UI["line"],
                                             highlightthickness=1, state="disabled")
        log_text.pack(side="bottom", fill="x", padx=18, pady=(0, 4))

        ttk.Label(win, text="更新过程", font=("MiSans", 9, "bold")).pack(
            side="bottom", anchor="w", padx=18, pady=(4, 2))

        frame.pack(fill="both", expand=True, padx=18, pady=(0, 6))
        running = {"busy": False}
        cancel_event = threading.Event()
        cache = {"results": [], "cfg": copy.deepcopy(self.cfg)}
        msgq = queue.Queue()

        badge = {"outdated": ("有更新", "#F07272"),
                 "up-to-date": ("最新", UI["ok"]),
                 "unknown": ("未确认", UI["muted"])}

        def set_buttons(state):
            btn_check.set_state(state)
            btn_update.set_state(state)

        def append_log(line):
            log_text.configure(state="normal")
            log_text.insert("end", "[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), line))
            log_text.see("end")
            log_text.configure(state="disabled")

        def format_mb(n):
            try:
                return "%.1f MB" % (float(n) / (1024 * 1024))
            except (TypeError, ValueError):
                return "?"

        def show_download_progress(payload):
            done, total = payload
            if done < 0:  # 下载结束（成功或失败）都收起进度条
                progress_bar.stop()
                progress_frame.pack_forget()
                progress_text.set("")
                return
            progress_frame.pack(fill="x", padx=18, pady=(0, 4))
            if total and total > 0:
                pct = max(0, min(100, float(done) * 100.0 / float(total)))
                progress_bar.configure(mode="determinate", maximum=100, value=pct)
                progress_text.set("正在下载官方包：%.0f%%（%s / %s）" %
                                  (pct, format_mb(done), format_mb(total)))
            else:
                progress_bar.configure(mode="indeterminate")
                progress_bar.start(12)
                progress_text.set("正在下载官方包：已下载 %s" % format_mb(done))

        def progress(done, total, name):
            # 后台线程只往队列塞消息，绝不在线程里碰 tkinter
            msgq.put(("progress", (done, total, name)))

        def render(payload):
            results, cfg = payload
            cache["results"] = results
            cache["cfg"] = cfg
            for child in list(inner.winfo_children()):
                child.destroy()
            pending = [r for r in results if r[1] == "outdated"]
            status_var.set("检查完成 · 共 %d 个脚本 · %d 个有更新" % (len(results), len(pending)))
            for name, state, note, updater in results:
                row = tk.Frame(inner, bg=UI["surface"], highlightbackground=UI["line"],
                               highlightthickness=1)
                row.pack(fill="x", pady=3, ipady=5)
                label, color = badge.get(state, badge["unknown"])
                tag = tk.Label(row, text=label, bg=color, fg="white",
                               font=("MiSans", 9), width=7, padx=4)
                tag.pack(side="left", padx=(10, 8))
                info = tk.Frame(row, bg=UI["surface"])
                info.pack(side="left", fill="x", expand=True)
                ttk.Label(info, text=name, font=("MiSans", 10, "bold")).pack(anchor="w")
                ttk.Label(info, text=note, font=("MiSans", 9),
                          foreground=UI["muted"]).pack(anchor="w")
                method = UPDATE_METHOD_LABELS.get(name, updater)
                ttk.Label(row, text="更新方式：" + method, font=("MiSans", 9),
                          foreground=UI["muted"]).pack(side="right", padx=(0, 10))
            running["busy"] = False
            set_buttons("normal")

        def check_worker():
            try:
                cfg = copy.deepcopy(self.cfg)
                results = check_all_updates(progress=progress, cfg=cfg)
                msgq.put(("done", (results, cfg)))
            except Exception as exc:
                msgq.put(("error", str(exc)))

        def update_worker(pending, cfg):
            current = copy.deepcopy(cfg)
            failed, started, cancelled = [], [], False

            def emit_download(done, total):
                if cancel_event.is_set():
                    raise RuntimeError("用户已取消更新")
                msgq.put(("download", (done, total)))

            for i, (name, _state, _note, _updater) in enumerate(pending):
                if cancel_event.is_set():
                    cancelled = True
                    break
                msgq.put(("update_progress", (i + 1, len(pending), name)))
                try:
                    state, detail = perform_update(
                        name, current,
                        log=lambda line: msgq.put(("log", line)),
                        progress=emit_download)
                    msgq.put(("log", "%s：%s" % (name, detail)))
                    if state == "failed":
                        failed.append(name)
                    elif state == "started":
                        started.append(name)
                except Exception as exc:
                    if cancel_event.is_set():
                        cancelled = True
                        msgq.put(("log", "%s：更新已取消" % name))
                        break
                    msgq.put(("log", "%s：更新失败 - %s" % (name, exc)))
                    failed.append(name)
            if cancelled:
                msgq.put(("log", "已取消更新，剩余脚本没有继续处理。"))
                msgq.put(("update_done", "更新已取消"))
                return
            msgq.put(("config_updated", current))
            time.sleep(2)
            try:
                final = check_all_updates(cfg=current)
                msgq.put(("done", (final, current)))
            except Exception:
                pass
            summary = "共处理 %d 个待更新脚本" % len(pending)
            if failed:
                summary += "，%d 个失败/跳过：%s" % (len(failed), "、".join(failed))
            if started:
                summary += "；%d 个已启动官方更新器，完成后请点「重新检查」" % len(started)
            if not failed and not started:
                summary += "，全部完成。"
            msgq.put(("update_done", summary))

        def pump():
            try:
                while True:
                    kind, payload = msgq.get_nowait()
                    if kind == "progress":
                        done, total, name = payload
                        status_var.set("正在检查 %d / %d：%s" % (done, total, name))
                    elif kind == "update_progress":
                        done, total, name = payload
                        status_var.set("正在更新 %d / %d：%s" % (done, total, name))
                        append_log("开始：%s" % name)
                    elif kind == "log":
                        append_log(str(payload))
                    elif kind == "download":
                        show_download_progress(payload)
                    elif kind == "done":
                        render(payload)
                    elif kind == "config_updated":
                        self.cfg = payload
                        self._sync_form()
                        self._refresh_list()
                        self._save()
                    elif kind == "update_done":
                        show_download_progress((-1, 0))
                        status_var.set(payload)
                        running["busy"] = False
                        set_buttons("normal")
                        messagebox.showinfo("一键更新完成", payload, parent=win)
                    elif kind == "error":
                        show_download_progress((-1, 0))
                        status_var.set("检查出错：%s" % payload)
                        running["busy"] = False
                        set_buttons("normal")
            except queue.Empty:
                pass
            if win.winfo_exists():
                win.after(120, pump)

        def launch_check():
            if running["busy"]:
                return
            running["busy"] = True
            set_buttons("disabled")
            status_var.set("正在检查 ...")
            threading.Thread(target=check_worker, daemon=True).start()

        def launch_update():
            if running["busy"]:
                return
            pending = [r for r in cache["results"] if r[1] == "outdated"]
            if not pending:
                messagebox.showinfo("无需更新", "当前没有检测到需要更新的脚本。", parent=win)
                return
            if self.runner and self.runner.is_alive():
                messagebox.showinfo("请先停止", "日常任务正在运行，请先停止再更新脚本。", parent=win)
                return
            ok = messagebox.askyesno(
                "一键更新",
                "将用各脚本自带的更新方式更新 %d 个有更新的脚本。\n\n"
                "· 更新期间不要运行日常任务\n"
                "· 官方更新器可能弹窗，按提示完成即可\n"
                "· 本地有未提交修改的 git 项目会自动跳过\n\n"
                "是否继续？" % len(pending),
                parent=win)
            if not ok:
                return
            running["busy"] = True
            cancel_event.clear()
            set_buttons("disabled")
            log_text.configure(state="normal")
            log_text.delete("1.0", "end")
            log_text.configure(state="disabled")
            show_download_progress((-1, 0))
            status_var.set("正在一键更新 %d 个脚本 ..." % len(pending))
            threading.Thread(
                target=lambda: update_worker(pending, copy.deepcopy(cache["cfg"])),
                daemon=True).start()

        def on_close():
            if running["busy"]:
                ok = messagebox.askyesno(
                    "确认关闭",
                    "更新 / 检查还在进行中。\n关闭会中断当前这一步，可能留下未完成的更新文件。\n\n确定要关闭吗？",
                    parent=win)
                if not ok:
                    return
                cancel_event.set()
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", on_close)

        btn_check = RoundButton(bottom, "重新检查", launch_check, width=90, height=30,
                                fill=UI["surface_alt"], active=UI["line"])
        btn_check.pack(side="left", padx=(0, 8))
        btn_update = RoundButton(bottom, "一键更新", launch_update, width=110, height=30,
                                 fill=UI["accent"], active=UI["accent_deep"], fg="#FFFFFF")
        btn_update.pack(side="left")
        RoundButton(bottom, "关闭", on_close, width=70, height=30,
                    fill=UI["surface_alt"], active=UI["line"]).pack(side="right")

        win.after(120, pump)
        launch_check()

    # ---------- 运行控制 ----------
    def _run(self, test=False):
        if self.runner and self.runner.is_alive():
            messagebox.showinfo("提示", "正在运行中，请先停止。")
            return
        self._sync_form()
        self._save()
        tasks = self.cfg["tasks"] if not test else [self.cfg["tasks"][self.index]]
        enabled = [t for t in tasks if t.get("enabled", True)]
        if not enabled:
            messagebox.showinfo("提示", "没有启用的任务。")
            return
        missing = [t.get("name", "") for t in enabled if not t.get("exe", "").strip()]
        if missing and not messagebox.askyesno(
                "缺少脚本路径",
                "以下任务没有填写脚本路径：\n%s\n\n仍要继续吗？" % "、".join(missing)):
            return
        if not is_admin() and any(t.get("run_as_admin", True) for t in enabled):
            self._ui_log("当前不是管理员权限：每个脚本启动时都会单独弹 Windows 确认框，点「是」即可；"
                         "建议先点右上角「开启管理员权限」，只弹一次。", "WARN")
        self.runner = Runner({"settings": dict(self.cfg["settings"]),
                              "tasks": copy.deepcopy(enabled)},
                             self.logq, self.askq, self.stateq)
        self.btn_start.set_state("disabled")
        self.btn_stop.set_state("normal")
        self.runner.start()

    def _stop(self):
        if self.runner and self.runner.is_alive():
            self.runner.stop()
            self.btn_stop.set_state("disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    # ---------- 管理员权限 ----------
    def _admin_text(self):
        return "管理员权限：已开启" if is_admin() else "开启管理员权限"

    def _paint_admin_button(self):
        if is_admin():
            self.btn_admin.fill, self.btn_admin.active = "#1E3A2C", "#264536"
            self.btn_admin.fg = UI["ok"]
        else:
            self.btn_admin.fill, self.btn_admin.active = "#3A2E1E", "#463825"
            self.btn_admin.fg = UI["warn"]
        self.btn_admin.set_state("normal")
        self.btn_admin.itemconfigure(self.btn_admin.label, text=self._admin_text())

    def _ask_elevate(self):
        if is_admin():
            messagebox.showinfo(
                "管理员权限",
                "当前程序已经以管理员身份运行。\n\n"
                "从这里启动的脚本、模拟器都会自动带上管理员权限，"
                "不会每次都弹确认框。")
            return
        if not messagebox.askyesno(
                "需要管理员权限",
                "将以管理员身份重新打开本程序。\n\n"
                "Windows 会弹一次确认框，点「是」即可；之后启动脚本都不再询问。\n\n"
                "现在重新打开吗？"):
            return
        if relaunch_as_admin():
            self.destroy()
        else:
            messagebox.showerror("没有成功",
                                 "没能以管理员身份启动，可能是确认框被取消了。\n"
                                 "程序会继续以普通权限运行。")

    def _auto_elevate(self):
        """启动时自动申请一次管理员权限，省得每个脚本都弹框。"""
        if is_admin():
            return
        if os.environ.get("DAILYRUNNER_ELEVATE_TRIED") == "1":
            self._ui_log("提示：当前是普通权限。点右上角「开启管理员权限」可以提权。", "WARN")
            return
        if not self.cfg["settings"].get("elevate_app", True):
            return
        os.environ["DAILYRUNNER_ELEVATE_TRIED"] = "1"
        if relaunch_as_admin():
            self.destroy()
        else:
            self._ui_log("自动申请管理员权限没成功（可能是确认框被取消，或被安全软件拦住）。"
                         "可以点右上角「开启管理员权限」重试，"
                         "或关掉窗口后右键「以管理员身份运行」启动日常.bat。", "WARN")

    def _ui_log(self, msg, level="INFO"):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "[%s] [%s] %s\n" % (now_str(), level, msg), level)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _apply_results(self, results):
        """保存今天的完成结果，刷新卡片，并在有失败时给出汇总提示。"""
        failed = merge_daily_results(self.cfg, results)
        self._refresh_list()
        if not failed:
            return
        lines = ["今天有 %d 个任务没有成功：" % len(failed)]
        for name, rec in failed:
            lines.append("· %s：%s" % (name, rec.get("reason") or "未成功"))
        lines.append("")
        lines.append("常见原因：游戏刚更新导致脚本识别失效、脚本本身需要更新、"
                     "模拟器没连上或触控模式失效。")
        lines.append("建议先更新对应脚本，再重新运行一次。")
        lines.append("")
        lines.append("现在就打开「检查更新」吗？")
        if messagebox.askyesno("今日运行未完成", "\n".join(lines), parent=self):
            self.after(120, self._check_updates_clicked)

    def _tick(self):
        # 程序连续开着跨过零点时，也要自动清空昨天的完成标记
        if today_str() != getattr(self, "_daily_date", ""):
            self._daily_date = today_str()
            ensure_daily(self.cfg)
            self._refresh_list()
            self._ui_log("新的一天，今日完成状态已清空", "INFO")
        while not self.logq.empty():
            ts, level, msg = self.logq.get_nowait()
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "[%s] [%s] %s\n" % (ts, level, msg), level)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        while not self.stateq.empty():
            item = self.stateq.get_nowait()
            kind, i, total, name = item[0], item[1], item[2], item[3]
            lane = item[4] if len(item) > 4 else ""
            if kind == "running":
                self.lane_state[lane or "PC"] = (i, total, name)
                parts = ["%s %d/%d %s" % (k, v[0], v[1], v[2])
                         for k, v in sorted(self.lane_state.items())]
                self.status.set("运行中 · " + " ｜ ".join(parts))
                self._update_progress()
            elif kind == "task_done":
                extra = item[5] if len(item) > 5 else {}
                done_ok = (extra or {}).get("status") == "ok"
                self.status.set("%s %s · %s" % (
                    "✓" if done_ok else "✗", name,
                    "今日完成" if done_ok else "未成功，详见日志"))
                self._update_progress()
            elif kind == "results":
                extra = item[5] if len(item) > 5 else None
                self._apply_results((extra or {}).get("results") or {})
            else:
                self.lane_state.clear()
                daily = ensure_daily(self.cfg, persist=False)
                recs = daily.get("results", {})
                ok_n = sum(1 for v in recs.values() if v.get("status") == "ok")
                fail_n = sum(1 for v in recs.values() if v.get("status") != "ok")
                self.status.set("空闲 · 今日已完成 %d 项%s" % (
                    ok_n, "，失败 %d 项" % fail_n if fail_n else ""))
                self._update_progress()
                self.btn_start.set_state("normal")
                self.btn_stop.set_state("disabled")
        if not self.askq.empty():
            item = self.askq.get_nowait()
            ans = messagebox.askyesno("需要确认", item["q"],
                                      default=messagebox.YES if item["ans"] else messagebox.NO)
            item["ans"] = ans
            item["ev"].set()
        self.after(120, self._tick)

    def _on_close(self):
        self._sync_form()
        self._save()
        if self.runner and self.runner.is_alive():
            if messagebox.askyesno("确认", "任务正在运行，确定停止并退出？"):
                self.runner.stop()
            else:
                return
        self.destroy()


def run_window():
    """一键运行模式：只显示进度和日志，不打开配置界面（供桌面快捷方式调用）。"""
    cfg = load_config()
    ensure_daily(cfg)
    enabled = [t for t in cfg.get("tasks", []) if t.get("enabled", True)]
    logq, askq, stateq = queue.Queue(), queue.Queue(), queue.Queue()

    root = tk.Tk()
    root.title("一键清日常 · 正在运行")
    root.geometry("780x500")
    root.update_idletasks()
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry("+%d+%d" % ((sw - 780) // 2, (sh - 500) // 2))

    outer = ttk.Frame(root, padding=14)
    outer.pack(fill="both", expand=True)

    status = tk.StringVar(value="正在准备…")
    ttk.Label(outer, textvariable=status,
              font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w", pady=(0, 8))

    box = scrolledtext.ScrolledText(outer, height=20, wrap="word",
                                    font=("Consolas", 10))
    box.pack(fill="both", expand=True)
    for tag, color in (("INFO", UI["text"]), ("OK", UI["ok"]),
                       ("WARN", UI["warn"]), ("ERR", UI["err"])):
        box.tag_configure(tag, foreground=color)
    box.configure(state="disabled")

    bar = ttk.Frame(outer)
    bar.pack(fill="x", pady=(10, 0))
    runner = None
    finished = False

    def stop_all():
        if runner and runner.is_alive():
            runner.stop()

    ttk.Button(bar, text="停止", command=stop_all).pack(side="left")
    ttk.Button(bar, text="关闭窗口", command=root.destroy).pack(side="right")

    def on_close():
        if runner and runner.is_alive():
            if not messagebox.askyesno("确认", "任务还在运行，确定停止并退出吗？"):
                return
            runner.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    def save_log():
        try:
            path = CONFIG_PATH.with_name("最近运行日志.txt")
            path.write_text(box.get("1.0", "end"), encoding="utf-8")
        except Exception:
            pass

    def tick():
        nonlocal finished
        while not logq.empty():
            ts, level, msg = logq.get_nowait()
            box.configure(state="normal")
            box.insert("end", "[%s] [%s] %s\n" % (ts, level, msg),
                       level if level in ("INFO", "OK", "WARN", "ERR") else "INFO")
            box.see("end")
            box.configure(state="disabled")

        lanes = {}
        while not stateq.empty():
            item = stateq.get_nowait()
            kind, i, total, name = item[0], item[1], item[2], item[3]
            lane = item[4] if len(item) > 4 else ""
            if kind == "running":
                lanes[lane or "PC"] = (i, total, name)
            elif kind == "task_done":
                extra = item[5] if len(item) > 5 else {}
                done_ok = (extra or {}).get("status") == "ok"
                logq.put((now_str(), "OK" if done_ok else "ERR",
                          "%s %s · %s" % ("✓" if done_ok else "✗", name,
                                          "今日完成" if done_ok else "未成功")))
            elif kind == "results":
                extra = item[5] if len(item) > 5 else None
                bad = merge_daily_results(cfg, (extra or {}).get("results") or {})
                if bad:
                    detail = "；".join("%s：%s" % (n, r.get("reason") or "未成功")
                                     for n, r in bad)
                    logq.put((now_str(), "ERR", "今天有 %d 项没成功 → %s" % (len(bad), detail)))
                    messagebox.showwarning(
                        "今日运行未完成",
                        "今天有 %d 个任务没有成功：\n\n%s\n\n"
                        "常见原因：游戏刚更新、脚本需要更新、模拟器没连上。" % (len(bad), detail),
                        parent=root)
            else:
                finished = True

        if lanes:
            parts = ["%s %d/%d %s" % (k, v[0], v[1], v[2])
                     for k, v in sorted(lanes.items())]
            status.set("运行中 · " + " ｜ ".join(parts))
        elif finished:
            status.set("全部结束，可以关闭窗口")

        if not askq.empty():
            item = askq.get_nowait()
            item["ans"] = messagebox.askyesno(
                "需要确认", item["q"],
                default=messagebox.YES if item["ans"] else messagebox.NO)
            item["ev"].set()

        if runner and runner.is_alive():
            root.after(250, tick)
        else:
            finished = True
            status.set("全部结束，可以关闭窗口")
            save_log()

    if not enabled:
        status.set("没有启用的任务，请先双击「启动日常.bat」设置")
    else:
        runner = Runner({"settings": dict(cfg.get("settings", {})),
                         "tasks": copy.deepcopy(enabled)}, logq, askq, stateq)
        if not is_admin():
            logq.put((now_str(), "WARN",
                      "当前不是管理员权限，脚本启动时可能各弹一次确认框，点「是」即可。"))
        runner.start()
        root.after(200, tick)

    root.mainloop()


if __name__ == "__main__":
    # 禁止多开：重复双击「启动日常.bat」时，把已开的窗口切到最前，本进程直接退出
    if not acquire_single_instance():
        if not focus_existing_instance():
            notify_already_running()
        sys.exit(0)
    if "--run" in sys.argv:
        run_window()
    else:
        App().mainloop()
