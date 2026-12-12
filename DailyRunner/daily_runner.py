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


# 现代化配色：深色导航 + 浅色卡片 + 紫色强调色
UI = {
    "bg": "#F3F5FA",
    "surface": "#FFFFFF",
    "surface_alt": "#FAFBFE",
    "line": "#E4E8F1",
    "text": "#202438",
    "muted": "#7C8598",
    "accent": "#6C5CE7",
    "accent_deep": "#5747D2",
    "accent_soft": "#F0EEFF",
    "accent_line": "#DCD6FF",
    "nav": "#1E2233",
    "nav_hover": "#2B3046",
    "ok": "#1E9E6A",
    "warn": "#D98A2B",
    "err": "#D95252",
    "pc": "#6C5CE7",
    "emu": "#12A5A5",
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
    "emulator_wait", "post_delay", "fixed_seconds",
}

INT_KEYS = {"start_wait", "timeout_minutes", "emulator_wait", "post_delay",
            "fixed_seconds", "between_delay", "default_timeout",
            "click_x", "click_y", "click_delay"}
BOOL_KEYS = {"enabled", "close_script_on_done", "run_as_admin", "elevate_app",
             "click_start"}

DEFAULT_SETTINGS = {
    "between_delay": 5,
    "default_timeout": 90,
    "adb_path": "adb",
    "on_timeout": "ask",
    "on_task_fail": "ask",
    "elevate_app": True,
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


def _check_m7a(cfg=None):
    exe = _task_exe(cfg, "三月七小助手",
                    r"D:/Mihoyo/March7thAssistant_v2025.4.18_full/m7a.exe")
    cwd = _task_dir(cfg, "三月七小助手",
                    r"D:/Mihoyo/March7thAssistant_v2025.4.18_full")
    try:
        out = _run_readonly([exe, "--version"], cwd=cwd, timeout=12)
        local = out.splitlines()[0].strip() if out else ""
    except Exception:
        local = ""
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
    ("明日方舟 · MAA", _check_maa, "MAA.Updater.exe"),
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
    "崩铁 · 三月七": "m7a.exe app_update",
    "绝区零 · 一条龙": "git pull --ff-only",
    "终末地 · MaaEnd": "GitHub Release 官方包 + 自动迁移配置",
    "明日方舟 · MAA": "官方更新器 MAA.Updater.exe",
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


def _git_pull_update(repo, log=None):
    """git 项目安全更新：本地有改动就不动，避免覆盖用户设置。"""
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
    if log:
        log("正在从官方仓库拉取更新：%s" % repo)
    out = _run_update_command([git, "pull", "--ff-only"], cwd=repo, timeout=420)
    if os.path.isfile(os.path.join(repo, ".gitmodules")):
        if log:
            log("正在同步子模块 ...")
        sub = _run_update_command([git, "submodule", "update", "--init", "--recursive"],
                                  cwd=repo, timeout=420)
        out = (out + "\n" + sub).strip()
    return "done", "代码已更新（fast-forward）。%s" % _short_tail(out, 160)


def _download_file(url, dest, progress=None, timeout=60):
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
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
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
    """依次尝试官方源和常用加速源；任何一个成功就返回。"""
    errors = []
    for label, url in sources:
        try:
            if log:
                log("下载源：%s" % label)
            _download_file(url, dest, progress=progress, timeout=45)
            return label
        except Exception as exc:
            errors.append("%s(%s)" % (label, type(exc).__name__))
            if log:
                log("%s 下载失败，换下一个源：%s" % (label, exc))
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
                ("加速源 1", "https://ghproxy.net/" + direct),
                ("加速源 2", "https://gh-proxy.com/" + direct),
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
        out = _run_update_command([exe, "app_update"], cwd=os.path.dirname(exe), timeout=600)
        return "done", "三月七小助手已执行官方更新命令。%s" % _short_tail(out, 160)
    if name == "绝区零 · 一条龙":
        repo = _task_dir(cfg, "绝区零一条龙", r"D:/Mihoyo/ZenlessZoneZero-OneDragon")
        return _git_pull_update(repo, log=log)
    if name == "终末地 · MaaEnd":
        return _maaend_update(cfg, log=log, progress=progress)
    if name == "明日方舟 · MAA":
        exe = _task_exe(cfg, "MAA", r"D:/程序/MAA-v6.5.1-win-x64/MAA.exe")
        root = os.path.dirname(exe)
        return _launch_updater(os.path.join(root, "MAA.Updater.exe"), root, log=log)
    if name == "碧蓝航线 · ALAS":
        repo = _task_dir(cfg, "ALAS", r"D:/程序/AzurLaneAutoScript")
        return _git_pull_update(repo, log=log)
    return "failed", "没有为 %s 配置自动更新方式" % name


class RoundButton(tk.Canvas):
    """圆角按钮，用 Canvas 绘制，不依赖第三方主题库。"""

    def __init__(self, master, text, command=None, width=104, height=34,
                 fill="#F3F3F3", active="#E8E8E8", fg="#1A1A1A",
                 font=None, radius=8, **kw):
        super().__init__(master, width=width, height=height,
                         highlightthickness=0, bd=0, bg="#FFFFFF", **kw)
        self.command = command
        self.fill = fill
        self.active = active
        self.fg = fg
        self.state = "normal"
        self.r = radius
        self._font = font or ("Segoe UI", 10)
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
        self.itemconfigure("bg", fill=self.fill if self.state == "normal" else "#F5F5F5")
        self.configure(cursor="")

    def _on_click(self, event=None):
        if self.state == "normal" and self.command:
            self.command()

    def set_state(self, state):
        self.state = state
        if state == "disabled":
            self.itemconfigure("bg", fill="#F5F5F5")
            self.itemconfigure(self.label, fill="#A9A9A9")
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
                                          font=("Segoe UI", 15), fill="#AEB6CA")
        self.text_item = self.create_text(width / 2, height / 2 + 12, text=text,
                                          font=("Segoe UI", 9), fill="#AEB6CA")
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
        color = "#FFFFFF" if self.active else "#AEB6CA"
        self.itemconfigure(self.icon_item, fill=color)
        self.itemconfigure(self.text_item, fill=color)
        self.configure(cursor="")


def now_str():
    return datetime.now().strftime("%H:%M:%S")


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
        with CONFIG_PATH.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as exc:
        print("配置保存失败：%s" % exc)
        return False


def split_names(text):
    return [x.strip() for x in text.replace(",", ";").replace("\n", ";").split(";") if x.strip()]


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


def mumu_android_started(manager, idx=0):
    """查询指定 MuMu 实例的安卓系统是否已真正启动（而非只开了主界面）。"""
    out = _run_hidden('"%s" info -v %d' % (manager, idx))
    compact = out.replace(" ", "").lower()
    return '"is_android_started":true' in compact


def ensure_emulator(adb_path, log, stop_event, wait_seconds=180):
    """需要模拟器的任务开始前，自动启动 MuMu 实例 0 并等 ADB 连上。"""
    manager = find_mumu_manager(adb_path)
    if not manager:
        log("没能自动找到模拟器管理工具，若模拟器没开请先手动打开它", "WARN")
        return
    if not mumu_android_started(manager):
        log("正在自动启动 MuMu 模拟器（实例 0）...", "INFO")
        _run_hidden('"%s" control -v 0 launch' % manager, timeout=20)
    else:
        log("MuMu 模拟器已经在运行", "OK")
    end = time.monotonic() + wait_seconds
    online = False
    while time.monotonic() < end:
        if stop_event.is_set():
            return
        if adb_serial(adb_path):
            online = True
            break
        stop_event.wait(3)
    if online:
        log("模拟器 ADB 已连上，等桌面服务起来...", "OK")
        stop_event.wait(10)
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
    try:
        rc = _shell32.ShellExecuteW(None, "runas", exe, params,
                                    os.path.dirname(os.path.abspath(__file__)), 1)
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

    def log(self, msg, level="INFO"):
        self.logq.put((now_str(), level, msg))

    def ask(self, question, default=True):
        item = {"q": question, "ans": default, "ev": threading.Event()}
        self.askq.put(item)
        item["ev"].wait()
        return item["ans"]

    def state(self, kind, index=0, total=0, name="", lane=""):
        self.stateq.put((kind, index, total, name, lane))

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

    def run_task(self, task, index, total, ctx, lane, log):
        s = self.cfg["settings"]
        want_admin = bool(task.get("run_as_admin", True))
        minutes = int(task.get("timeout_minutes") or 0) or int(s.get("default_timeout") or 0)
        deadline = time.monotonic() + minutes * 60 if minutes > 0 else None
        log("超时上限：%s 分钟" % (minutes if minutes > 0 else "不限制"), "INFO")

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
                        return False
                    if adb_path and adb_serial(adb_path):
                        online = True
                        break
                    if self.stop_event.wait(3):
                        return False
                if online:
                    log("模拟器已连上，等它进桌面", "OK")
                else:
                    log("模拟器还没连上，脚本会自己再试", "WARN")
                # 进桌面后系统服务还要几秒才起全，给脚本留点余量
                if self.stop_event.wait(10):
                    return False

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
            return False
        proc = ctx["proc"]
        log("脚本已启动：%s (PID %s)%s" % (os.path.basename(task.get("exe", "")), proc.pid,
                                        "（管理员权限）" if want_admin else ""), "OK")
        self.stop_event.wait(2)

        # 需要手动点「开始」的脚本：先按按钮名字找，找不到再用标定过的坐标
        if click_start:
            delay = int(task.get("click_delay") or 10)
            name_hints = [task.get("name", ""), task.get("script_name", ""),
                          os.path.splitext(os.path.basename(task.get("exe", "")))[0]]
            log("%d 秒后自动点「开始」按钮" % delay)
            if self.stop_event.wait(delay):
                return False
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

        if mode == "keep":
            # 常驻脚本（如 ALAS）：启动后一直挂着，不等待退出，也不结束它
            ctx["keep"] = True
            log("设为「一直挂着」：本程序不会关闭它，也不会等它退出", "OK")
            result = "保持运行"
        elif mode == "fixed":
            seconds = int(task.get("fixed_seconds") or 0)
            if seconds <= 0:
                seconds = 300
            log("固定等待 %d 秒后结束脚本" % seconds)
            if self.stop_event.wait(seconds):
                return False
            self.finish_process(task, ctx, log)

        elif mode == "script_exit":
            status, _ = self.poll_until(
                lambda: ("exited", proc.returncode) if proc.poll() is not None else None,
                self.remaining(deadline))
            if status == "stopped":
                return False
            if status == "timeout":
                if not self.handle_timeout(task, "等待脚本退出", log):
                    return False
                self.finish_process(task, ctx, log)
            else:
                code = proc.returncode
                log("脚本已退出，退出码 %s" % code, "OK" if code in (0, None) else "WARN")
                result = "脚本退出(码 %s)" % code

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
                return False
            if status == "timeout":
                if not self.handle_timeout(task, "等待检测命令满足条件", log):
                    return False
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
                return False
            if status == "timeout":
                log("未等到游戏进程启动，按超时处理", "WARN")
                if not self.handle_timeout(task, "等待游戏启动", log):
                    return False
                self.finish_process(task, ctx, log)
                self._post_delay(task)
                return True
            if status == "ok" and value[0] == "script_exit":
                log("脚本在游戏启动前已退出，视为该任务结束", "WARN")
                self._post_delay(task)
                return True

            log("检测到游戏已启动：%s" % value[1][1], "OK")

            def target_gone():
                return ("gone", None) if find_target() is None else None

            status, _ = self.poll_until(target_gone, self.remaining(deadline))
            if status == "stopped":
                return False
            if status == "timeout":
                if not self.handle_timeout(task, "等待游戏结束", log):
                    return False
            else:
                log("游戏已关闭，日常完成", "OK")
                result = "游戏关闭"

            self.finish_process(task, ctx, log)

        self._post_delay(task)
        log("「%s」完成（%s）" % (task["name"], result), "OK")
        return True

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
            ok = self.run_task(task, i, total, ctx, lane, log)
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
        self.state("done")
        self.log("全部轨道结束", "OK")

HELP_TEXT = """【三步开始用】
1. 左边选一个游戏（比如“原神”）。
2. 右边点「浏览」，选中你平时用来清日常的脚本文件。
3. 点上面的「开始顺序运行」就行了。

脚本路径只要选一次，以后打开程序还在。

【关于“启动参数”】
那是给懂电脑的人用的高级选项，普通用户完全不用填，留空就行。
我已经把它收进「展开高级设置」里了，不用管它。

【电脑和模拟器可以同时跑】
「和谁一起跑」选“电脑”的游戏，会和选“模拟器”的游戏同时开始。
同一类里面按顺序一个一个来：前一款清完并关闭游戏后，才轮到下一款。
已经默认分好组了，不用改。

【怎么知道清完了】
程序会看游戏有没有关闭。你的脚本本来就会在清完日常后关掉游戏，
所以不用额外设置，默认选项已经按每个游戏填好了。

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
- 碧蓝航线 ALAS：用它自带的 Python 加 --run alas 直接启动任务，
  完成方式已设为「一直挂着（不结束脚本）」：清日常跑完后 ALAS 继续运行，
  本程序不会关闭它，点「停止」也不会关；要停请自己在 ALAS 窗口里操作。
  注意：入口必须保持 toolkit/python.exe，不要改成 Alas.exe —— 后者只会检查更新
  然后直接退出，不会启动任务（表现就是"双击没反应"）。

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
一键更新会走各脚本自带的官方方式：BetterGI / MAA 调官方更新器，三月七跑 app_update，
一条龙 / ALAS 用 git 拉取官方仓库，MaaEnd 从 GitHub 下载官方包并自动迁移配置。
如果官方更新器弹出窗口，按它的提示点一下即可；本地有未提交修改的 git 项目会跳过，
不会覆盖你自己改过的设置。MaaEnd 下载官方包时会显示进度条；如果下载不通，
会自动打开 MaaEnd，让它在自己的窗口里更新。更新太久想退出，直接点「关闭」并确认即可。
GitHub 查询偶尔会被限流，程序会自动改用网页查询；仍失败时灰色「未确认」行会写出原因。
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


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.index = 0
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

        self.title("日常脚本顺序管理器")
        self.geometry("1380x900")
        self.minsize(1080, 720)

        self._apply_theme()

        self._build_ui()
        self._select(0)
        self._loaded = True
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, self._tick)
        self.after(300, self._auto_elevate)

    # ---------- UI 构建 ----------
    def _apply_theme(self):
        self.configure(bg=UI["bg"])
        s = ttk.Style()
        s.theme_use("clam")
        font = ("Segoe UI", 10)
        s.configure(".", font=font, background=UI["surface"], foreground=UI["text"])
        s.configure("TFrame", background=UI["surface"])
        s.configure("TLabel", background=UI["surface"], foreground=UI["text"], font=font)
        s.configure("TEntry", fieldbackground="#FFFFFF", foreground=UI["text"],
                    insertcolor=UI["accent"], padding=8, borderwidth=1,
                    lightcolor=UI["line"], darkcolor=UI["line"])
        s.map("TEntry", bordercolor=[("focus", UI["accent"])])
        s.configure("TCombobox", fieldbackground="#FFFFFF", background="#FFFFFF",
                    foreground=UI["text"], padding=7, borderwidth=1,
                    lightcolor=UI["line"], darkcolor=UI["line"])
        s.configure("Treeview", background="#FFFFFF", fieldbackground="#FFFFFF",
                    foreground=UI["text"], borderwidth=0, rowheight=30, font=font)
        s.configure("TNotebook", background=UI["surface"], borderwidth=0)
        s.configure("Card.TNotebook", background=UI["surface"], borderwidth=0)
        # 隐藏原生标签栏，改用侧边导航切换
        s.layout("Card.TNotebook", [("Card.TNotebook.client", {"sticky": "nswe"})])
        s.configure("Card.TFrame", background=UI["surface"])
        s.configure("Vertical.TScrollbar", background="#D8DDE8", troughcolor=UI["surface"],
                    borderwidth=0, arrowcolor=UI["muted"])

    def _build_ui(self):
        # 顶部标题区
        header = tk.Frame(self, bg=UI["surface"], height=92)
        header.pack(side="top", fill="x")
        header.pack_propagate(False)
        tk.Frame(header, bg=UI["accent"], width=5).pack(side="left", fill="y")
        title_box = tk.Frame(header, bg=UI["surface"])
        title_box.pack(side="left", fill="y", padx=(22, 0), pady=16)
        tk.Label(title_box, text="日常脚本管理器", font=("Segoe UI Semibold", 19),
                 bg=UI["surface"], fg=UI["text"]).pack(anchor="w")
        tk.Label(title_box, text="多轨道并行 · 一键清日常 · 自动检测更新",
                 font=("Segoe UI", 10), bg=UI["surface"], fg=UI["muted"]).pack(anchor="w", pady=(3, 0))
        self.status = tk.StringVar(value="空闲 — 请先填写脚本路径")
        self.status_lbl = tk.Label(header, textvariable=self.status, font=("Segoe UI", 10),
                                   bg=UI["accent_soft"], fg=UI["accent"],
                                   padx=16, pady=7)
        self.status_lbl.pack(side="right", padx=24)
        tk.Frame(self, bg=UI["line"], height=1).pack(side="top", fill="x")

        body = tk.Frame(self, bg=UI["bg"])
        body.pack(side="top", fill="both", expand=True)

        # 深色侧边导航
        nav = tk.Frame(body, bg=UI["nav"], width=104)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        logo = tk.Frame(nav, bg=UI["nav"])
        logo.pack(fill="x", pady=(18, 14))
        logo_canvas = tk.Canvas(logo, width=52, height=52, bg=UI["nav"], highlightthickness=0)
        round_poly(logo_canvas, 2, 2, 50, 50, 14, fill=UI["accent"], outline="")
        logo_canvas.create_text(26, 27, text="DR", font=("Segoe UI Semibold", 16), fill="#FFFFFF")
        logo_canvas.pack()
        tk.Label(nav, text="DAILY\nRUNNER", font=("Segoe UI", 8, "bold"),
                 bg=UI["nav"], fg="#C9CFDD", justify="center").pack(pady=(6, 12))

        self.nav_buttons = {}
        nav_items = (
            ("tasks", "▤", "任务", lambda: self._nav_to("tasks")),
            ("update", "⟳", "更新", self._check_updates_clicked),
            ("settings", "⚙", "设置", lambda: self._nav_to("settings")),
            ("help", "?", "说明", lambda: self._nav_to("help")),
            ("log", "≡", "日志", lambda: self.log_text.focus_set()),
        )
        for key, icon, text, cmd in nav_items:
            btn = NavButton(nav, icon, text, cmd)
            btn.pack(pady=(0, 6))
            self.nav_buttons[key] = btn
        self.nav_buttons["tasks"].set_active(True)
        tk.Label(nav, text="v1.0", font=("Segoe UI", 8),
                 bg=UI["nav"], fg="#6E768D").pack(side="bottom", pady=14)

        # 右侧内容
        content = tk.Frame(body, bg=UI["bg"])
        content.pack(side="left", fill="both", expand=True)

        toolbar = tk.Frame(content, bg=UI["surface"], padx=18, pady=10)
        toolbar.pack(side="top", fill="x", padx=18, pady=(16, 10))
        self.btn_start = RoundButton(toolbar, "一键运行", lambda: self._run(False),
                                     width=118, height=36, fill=UI["accent"],
                                     active=UI["accent_deep"], fg="#FFFFFF",
                                     font=("Segoe UI", 10, "bold"), radius=10)
        self.btn_start.pack(side="left", padx=(0, 8))
        RoundButton(toolbar, "测试选中", lambda: self._run(True), width=94, height=36,
                    fill=UI["accent_soft"], active=UI["accent_line"],
                    fg=UI["accent"], radius=10).pack(side="left", padx=(0, 8))
        self.btn_stop = RoundButton(toolbar, "停止", self._stop, width=68, height=36,
                                    radius=10)
        self.btn_stop.set_state("disabled")
        self.btn_stop.pack(side="left", padx=(0, 8))
        RoundButton(toolbar, "保存配置", self._save_clicked, width=88, height=36,
                    radius=10).pack(side="left", padx=(0, 8))
        RoundButton(toolbar, "检查 / 更新", self._check_updates_clicked, width=104, height=36,
                    fill=UI["accent_soft"], active=UI["accent_line"],
                    fg=UI["accent"], radius=10).pack(side="left", padx=(0, 8))
        RoundButton(toolbar, "配置目录", self._open_folder, width=82, height=36,
                    radius=10).pack(side="left")
        self.btn_admin = RoundButton(toolbar, self._admin_text(), self._ask_elevate,
                                     width=126, height=36, radius=10)
        self.btn_admin.pack(side="right")
        self._paint_admin_button()

        main = tk.Frame(content, bg=UI["bg"])
        main.pack(side="top", fill="both", expand=True, padx=18)

        # 左：任务卡片列表
        left = tk.Frame(main, bg=UI["surface"], highlightbackground=UI["line"],
                        highlightthickness=1, width=540)
        left.pack(side="left", fill="both", padx=(0, 10), pady=(0, 10))
        left.pack_propagate(False)
        head = tk.Frame(left, bg=UI["surface"])
        head.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(head, text="任务队列", font=("Segoe UI Semibold", 13),
                 bg=UI["surface"], fg=UI["text"]).pack(side="left")
        self.task_count_var = tk.StringVar(value="")
        tk.Label(head, textvariable=self.task_count_var, font=("Segoe UI", 9),
                 bg=UI["surface"], fg=UI["muted"]).pack(side="right")
        tk.Label(left, text="拖动卡片调整顺序 · 点右侧开关启用 / 停用",
                 font=("Segoe UI", 9), bg=UI["surface"], fg=UI["muted"]).pack(
                     anchor="w", padx=16, pady=(0, 6))
        list_frame = tk.Frame(left, bg=UI["surface"])
        list_frame.pack(fill="both", expand=True, padx=(10, 4))
        self.task_canvas = tk.Canvas(list_frame, bg=UI["surface"], highlightthickness=0)
        self.task_scroll = ttk.Scrollbar(list_frame, orient="vertical",
                                         command=self.task_canvas.yview)
        self.task_canvas.configure(yscrollcommand=self.task_scroll.set)
        self.task_canvas.pack(side="left", fill="both", expand=True)
        self.task_scroll.pack(side="right", fill="y")
        self.card_bounds = []
        self.task_canvas.bind("<ButtonPress-1>", self._on_press)
        self.task_canvas.bind("<B1-Motion>", self._drag_motion)
        self.task_canvas.bind("<ButtonRelease-1>", self._drag_drop)
        self.task_canvas.bind("<MouseWheel>",
                              lambda e: self.task_canvas.yview_scroll(int(-e.delta / 120), "units"))

        btns = tk.Frame(left, bg=UI["surface"])
        btns.pack(fill="x", padx=12, pady=(6, 4))
        for text, cmd, w in (("编辑", self._edit_selected, 58), ("新增", self._add_task, 58),
                             ("删除", self._delete_task, 58), ("复制", self._copy_task, 58)):
            RoundButton(btns, text, cmd, width=w, height=30,
                        fill=UI["surface_alt"], active=UI["line"],
                        fg=UI["text"], radius=8).pack(side="left", padx=(0, 5))
        btns2 = tk.Frame(left, bg=UI["surface"])
        btns2.pack(fill="x", padx=12, pady=(0, 12))
        for text, cmd, w in (("上移", lambda: self._move(-1), 62),
                             ("下移", lambda: self._move(1), 62),
                             ("启用 / 停用", self._toggle_selected, 104)):
            RoundButton(btns2, text, cmd, width=w, height=30,
                        fill=UI["surface_alt"], active=UI["line"],
                        fg=UI["text"], radius=8).pack(side="left", padx=(0, 5))

        # 右：表单卡片
        right = tk.Frame(main, bg=UI["surface"], highlightbackground=UI["line"],
                         highlightthickness=1)
        right.pack(side="left", fill="both", expand=True, pady=(0, 10))
        self.nb = ttk.Notebook(right, style="Card.TNotebook")
        self.nb.pack(fill="both", expand=True, padx=10, pady=10)

        basic_outer, basic = self._scroll_frame(self.nb)
        self.nb.add(basic_outer, text="任务设置")
        self._build_task_tab(basic)

        glob = ttk.Frame(self.nb, style="Card.TFrame", padding=14)
        self.nb.add(glob, text="全局设置")
        self._build_global_tab(glob)

        help_frame = ttk.Frame(self.nb, style="Card.TFrame")
        self.nb.add(help_frame, text="使用说明")
        help_text = scrolledtext.ScrolledText(
            help_frame, wrap="word", font=("Segoe UI", 10), bg=UI["surface"],
            fg=UI["text"], insertbackground=UI["accent"], relief="flat",
            highlightthickness=0, padx=12, pady=10)
        help_text.pack(fill="both", expand=True)
        help_text.insert("1.0", HELP_TEXT)
        help_text.configure(state="disabled")

        # 底部日志
        logframe = tk.Frame(content, bg=UI["surface"], highlightbackground=UI["line"],
                            highlightthickness=1, padx=14, pady=8)
        logframe.pack(side="bottom", fill="x", padx=18, pady=(0, 16))
        head = tk.Frame(logframe, bg=UI["surface"])
        head.pack(fill="x")
        tk.Label(head, text="运行日志", font=("Segoe UI Semibold", 11),
                 bg=UI["surface"], fg=UI["text"]).pack(side="left")
        RoundButton(head, "清空日志", self._clear_log, width=74, height=28,
                    fill=UI["surface_alt"], active=UI["line"],
                    fg=UI["text"], radius=8).pack(side="right")
        self.log_text = scrolledtext.ScrolledText(
            logframe, height=7, wrap="none", font=("Consolas", 9),
            bg=UI["surface_alt"], fg=UI["text"],
            insertbackground=UI["accent"], relief="flat",
            highlightthickness=0, padx=8, pady=6)
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")
        for tag, color in (("INFO", "#4A5266"), ("OK", UI["ok"]),
                           ("WARN", UI["warn"]), ("ERR", UI["err"])):
            self.log_text.tag_configure(tag, foreground=color)

    def _nav_to(self, key):
        pages = {"tasks": 0, "settings": 1, "help": 2}
        if key in pages:
            self.nb.select(pages[key])
            for name, btn in self.nav_buttons.items():
                btn.set_active(name == key)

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
        ttk.Label(parent, text=text, font=("Segoe UI Semibold", 10),
                  foreground="#6C5CE7").grid(row=row, column=0, columnspan=3,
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
                  font=("Segoe UI", 9, "bold"), foreground="#6C5CE7").grid(
                      row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(4, 4))

        row = 1
        row = self._section(parent, "第一步：选好脚本", row)
        row = self._field(parent, "游戏名称", "name", row)
        lanes = sorted({(t.get("lane") or "PC").strip() or "PC" for t in self.cfg["tasks"]})
        row = self._combo(parent, "和谁一起跑", "lane", row, lanes, editable=True)
        row = self._field(parent, "脚本名称", "script_name", row)
        row = self._field(parent, "脚本路径", "exe", row, browse="浏览")
        ttk.Label(parent, text="点「浏览」选文件，不用手打路径。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
                      row=row, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1

        row = self._section(parent, "第二步：怎么算清完了（已填好，一般不用改）", row)
        row = self._combo(parent, "完成方式", "detect_mode", row,
                          [DETECT_MODES[k] for k in DETECT_MODES])
        ttk.Label(parent, text="保持默认就行；选「一直挂着」的脚本不会被本程序关闭。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
                      row=row, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1
        r = row
        row = self._check(parent, "用管理员身份启动这个脚本（推荐打开）", "run_as_admin", row)
        ttk.Label(parent, text="脚本要求管理员权限时勾上；不用权限的可以取消。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
                      row=r + 1, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1

        adv_tip_row = row
        ttk.Label(parent, text="下面是高级设置，看不懂就别动，藏起来即可。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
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
        ttk.Label(parent, textvariable=self.click_var, foreground="#6C5CE7").grid(
            row=r, column=1, sticky="w", padx=(0, 6), pady=3)
        RoundButton(parent, "标定", self._calibrate_click, width=62, height=28,
                    fill=UI["accent_soft"], active=UI["accent_line"], fg=UI["accent"]).grid(
                        row=r, column=2, sticky="w", pady=3)
        self.adv_rows.append(r)
        row += 1
        r = row
        row = adv_field("启动后等几秒再点（脚本加载慢就调大）", "click_delay", r)
        ttk.Label(parent, text="点「标定」后 5 秒内把鼠标移到脚本的「开始」按钮上不要动。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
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
                  font=("Segoe UI", 9, "bold"), foreground="#6C5CE7").grid(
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
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
                      row=r + 1, column=1, sticky="w", padx=(0, 6), pady=(0, 4))
        row += 1
        ttk.Label(parent, text="如果需要填 ADB：点「浏览」选 UU模拟器安装目录里的 adb.exe。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").grid(
                      row=row + 1, column=0, columnspan=3, sticky="w", padx=8)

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

    def _refresh_list(self):
        """把任务列表画成现代卡片，保留原有的点击/拖动交互。"""
        c = self.task_canvas
        c.delete("all")
        self.card_bounds = []
        w = max(c.winfo_width(), 420)
        x1, x2 = 12, w - 14
        h, gap, top = 82, 10, 10
        tasks = self.cfg["tasks"]
        self.task_count_var.set("共 %d 个任务" % len(tasks))
        for i, task in enumerate(tasks):
            y1 = top + i * (h + gap)
            y2 = y1 + h
            lane = (task.get("lane") or "PC").strip() or "PC"
            lane_color = UI["emu"] if lane != "PC" else UI["pc"]
            enabled = bool(task.get("enabled", True))
            selected = i == self.index

            round_poly(c, x1 + 1, y1 + 3, x2 + 1, y2 + 3, 14,
                       fill="#E8ECF5", outline="")
            round_poly(c, x1, y1, x2, y2, 14,
                       fill=UI["accent_soft"] if selected else UI["surface"],
                       outline=UI["accent"] if selected else UI["line"],
                       width=2 if selected else 1)
            c.create_rectangle(x1 + 1, y1 + 16, x1 + 5, y2 - 16, fill=lane_color, outline="")
            round_poly(c, x1 + 14, y1 + 17, x1 + 46, y1 + 49, 12,
                       fill=UI["accent"] if selected else lane_color, outline="")
            c.create_text(x1 + 30, y1 + 33, text=str(i + 1),
                          font=("Segoe UI Semibold", 12), fill="#FFFFFF")

            name = task.get("name", "") or "未命名"
            script = task.get("script_name", "") or "未设置脚本"
            mode = TREE_MODE.get(task.get("detect_mode"), "")
            c.create_text(x1 + 60, y1 + 27,
                          text=name if len(name) <= 22 else name[:21] + "…",
                          font=("Segoe UI Semibold", 12),
                          fill=UI["text"] if enabled else UI["muted"], anchor="w")
            c.create_text(x1 + 60, y1 + 51,
                          text="%s  ·  %s" % (script[:18], mode),
                          font=("Segoe UI", 9), fill=UI["muted"], anchor="w")

            pill_x = x2 - 176
            round_poly(c, pill_x, y1 + 17, pill_x + 66, y1 + 43, 12,
                       fill=lane_color, outline="")
            c.create_text(pill_x + 33, y1 + 30, text=lane[:6],
                          font=("Segoe UI", 9, "bold"), fill="#FFFFFF")

            sx1, sx2 = x2 - 84, x2 - 18
            sy1, sy2 = y1 + 32, y1 + 54
            round_poly(c, sx1, sy1, sx2, sy2, 11,
                       fill=UI["ok"] if enabled else "#D7DCE7", outline="")
            cx = sx2 - 11 if enabled else sx1 + 11
            c.create_oval(cx - 8, sy1 + 3, cx + 8, sy2 - 3, fill="#FFFFFF", outline="")
            self.card_bounds.append((y1, y2, i))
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
        if x > self.task_canvas.winfo_width() - 100:  # 点击开关
            self._sync_form()
            task = self.cfg["tasks"][idx]
            task["enabled"] = not task.get("enabled", True)
            self.index = idx
            self._refresh_list()
            self._save()
            self.status.set("%s 已%s" % (task.get("name", ""),
                                         "启用" if task["enabled"] else "停用"))
            return "break"
        self.drag_from = idx
        if idx != self.index:
            self._select(idx)
        self.task_canvas.configure(cursor="hand2")
        self.status.set("拖动排序：%s —— 拖到目标卡片松开" %
                        self.cfg["tasks"][idx].get("name", ""))

    def _drag_motion(self, event):
        if self.drag_from is None:
            return
        idx = self._card_index_at(event)
        if idx is not None:
            self.status.set("拖动排序 → 放到第 %d 位" % (idx + 1))

    def _drag_drop(self, event):
        if self.drag_from is None:
            return
        self.task_canvas.configure(cursor="")
        src = self.drag_from
        self.drag_from = None
        dst = self._card_index_at(event)
        if dst is None:
            self._refresh_list()
            return
        if dst == src:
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
        win.configure(bg="#FFFFFF")
        ttk.Label(win, text="输入关键字过滤，例如 StarRail / Yuanshen：").pack(anchor="w", padx=10, pady=(10, 2))
        var = tk.StringVar(value=keyword)
        entry = ttk.Entry(win, textvariable=var)
        entry.pack(fill="x", padx=10)
        text = scrolledtext.ScrolledText(win, wrap="none", font=("Consolas", 9),
                                         bg="#FFFFFF", fg="#1A1A1A", relief="flat",
                                         highlightbackground="#E6E6E6", highlightthickness=1)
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
                    fill="#6C5CE7", active="#5747D2", fg="#FFFFFF").pack(pady=(0, 10))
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
        win.geometry("720x600")
        win.transient(self)
        win.configure(bg="#FFFFFF")
        try:
            win.iconbitmap(default="")
        except Exception:
            pass
        win.grab_set()

        head = tk.Frame(win, bg="#FFFFFF")
        head.pack(fill="x", padx=18, pady=(16, 8))
        ttk.Label(head, text="脚本更新检查", font=("Segoe UI Semibold", 14)).pack(anchor="w")
        ttk.Label(head, text="检查是只读的；确认后「一键更新」会调用各脚本自带的更新方式。",
                  font=("Segoe UI", 9), foreground="#8A8A8A").pack(anchor="w", pady=(2, 0))

        status_var = tk.StringVar(value="正在检查 0 / %d ..." % len(UPDATE_CHECKS))
        ttk.Label(win, textvariable=status_var, font=("Segoe UI", 10),
                  foreground="#6C5CE7").pack(anchor="w", padx=18, pady=(4, 4))

        progress_frame = tk.Frame(win, bg="#FFFFFF")
        progress_text = tk.StringVar(value="")
        ttk.Label(progress_frame, textvariable=progress_text, font=("Segoe UI", 9),
                  foreground="#606060").pack(anchor="w", pady=(0, 2))
        progress_bar = ttk.Progressbar(progress_frame, mode="determinate",
                                       maximum=100, value=0)
        progress_bar.pack(fill="x")
        progress_frame.pack_forget()

        frame = tk.Frame(win, bg="#FFFFFF")
        frame.pack(fill="both", expand=True, padx=18, pady=(0, 6))
        canvas = tk.Canvas(frame, bg="#FFFFFF", highlightthickness=0)
        sb = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg="#FFFFFF")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"))

        ttk.Label(win, text="更新过程", font=("Segoe UI Semibold", 9)).pack(
            anchor="w", padx=18, pady=(2, 2))
        log_text = scrolledtext.ScrolledText(win, wrap="word", height=6,
                                             font=("Consolas", 9), bg="#FAFAFA",
                                             fg="#1A1A1A", relief="flat",
                                             highlightbackground="#E6E6E6",
                                             highlightthickness=1, state="disabled")
        log_text.pack(fill="x", padx=18, pady=(0, 6))

        tip = ("说明：一键更新只走官方更新器 / 官方仓库；本地有未提交修改的 git 项目会跳过以免覆盖设置。\n"
               "官方更新器若弹出窗口，请按它的提示点一下；更新期间不要运行日常任务。\n"
               "MaaEnd 下载时会显示进度条；下载失败会自动打开 MaaEnd 让它自己更新。\n"
               "更新太久想退出：直接点「关闭」并确认即可，不会卡住。")
        ttk.Label(win, text=tip, font=("Segoe UI", 9), foreground="#606060",
                  justify="left").pack(anchor="w", padx=18, pady=(2, 0))
        bottom = tk.Frame(win, bg="#FFFFFF")
        bottom.pack(fill="x", padx=18, pady=(8, 14))
        running = {"busy": False}
        cancel_event = threading.Event()
        cache = {"results": [], "cfg": copy.deepcopy(self.cfg)}
        msgq = queue.Queue()

        badge = {"outdated": ("有更新", "#C0392B"),
                 "up-to-date": ("最新", "#1E8449"),
                 "unknown": ("未确认", "#7F8C8D")}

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
                row = tk.Frame(inner, bg="#FFFFFF", highlightbackground="#E6E6E6",
                               highlightthickness=1)
                row.pack(fill="x", pady=3, ipady=5)
                label, color = badge.get(state, badge["unknown"])
                tag = tk.Label(row, text=label, bg=color, fg="white",
                               font=("Segoe UI", 9), width=7, padx=4)
                tag.pack(side="left", padx=(10, 8))
                info = tk.Frame(row, bg="#FFFFFF")
                info.pack(side="left", fill="x", expand=True)
                ttk.Label(info, text=name, font=("Segoe UI Semibold", 10)).pack(anchor="w")
                ttk.Label(info, text=note, font=("Segoe UI", 9),
                          foreground="#606060").pack(anchor="w")
                method = UPDATE_METHOD_LABELS.get(name, updater)
                ttk.Label(row, text="更新方式：" + method, font=("Segoe UI", 9),
                          foreground="#8A8A8A").pack(side="right", padx=(0, 10))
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
                                fill="#F5F5F5", active="#E9E9E9")
        btn_check.pack(side="left", padx=(0, 8))
        btn_update = RoundButton(bottom, "一键更新", launch_update, width=110, height=30,
                                 fill="#6C5CE7", active="#5747D2", fg="#FFFFFF")
        btn_update.pack(side="left")
        RoundButton(bottom, "关闭", on_close, width=70, height=30,
                    fill="#F5F5F5", active="#E9E9E9").pack(side="right")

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
            self.btn_admin.fill, self.btn_admin.active = "#E7F5EC", "#D9EEE1"
            self.btn_admin.fg = "#0A7A28"
        else:
            self.btn_admin.fill, self.btn_admin.active = "#FFF4E0", "#FBE7C8"
            self.btn_admin.fg = "#B26A00"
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

    def _tick(self):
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
            else:
                self.lane_state.clear()
                self.status.set("空闲 — 全部轨道结束")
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
    for tag, color in (("INFO", "#333333"), ("OK", "#0A7A28"),
                       ("WARN", "#B26A00"), ("ERR", "#C42B1C")):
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
    if "--run" in sys.argv:
        run_window()
    else:
        App().mainloop()
