# -*- coding: utf-8 -*-
"""PTCG Pocket 自动日常助手 - 程序入口（PyQt5 原生桌面窗口）

使用 QWebEngineView 渲染现有 Web UI。选定的原因：本机 pywebview 的
WebView2(edgechromium) 后端无法渲染（白屏），而 Qt WebEngine 实测正常。

窗口是无边框原生窗 + 铺满的网页：标题栏、侧边栏、内容全部由网页绘制，
Qt 层只剩一个空壳 + 边缘缩放 hit-test + 窗口控制桥。整个界面只有 Chromium
一个渲染源，因此不存在 Qt 控件与网页的分界/缝隙/渐变错位。
"""
from __future__ import annotations

import os
import sys
import threading
import time

# pythonw.exe（无控制台窗口）下 stdout/stderr 为 None，print 会抛异常。
# 重定向到 devnull，让同一份代码既能用 python.exe 也能用 pythonw.exe 启动。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from app.config import config
from app.state import state
from app.server import start_server
from app.adb import adb
from app.shutdown import register_quit_callback, request_app_quit


# ---------------------------------------------------------------------------
# 一键清日常（DailyRunner）自动运行模式：--autorun
#   启动后自动执行一次「全部已启用账号」的完整日常（等价于控制台选全部账号点开始运行），
#   运行期间仍显示桌面窗口可围观/随时关闭中止；结束后自动退出，并用退出码告知调度方：
#     0 = 全部启用账号成功；2 = 失败/被中止；4 = 启动条件不满足（如已有实例在跑任务）
# ---------------------------------------------------------------------------
_AUTORUN = ("--autorun" in sys.argv[1:]) or (os.environ.get("PTCGP_AUTORUN") == "1")
_AUTORUN_EXIT_OK = 0
_AUTORUN_EXIT_FAILED = 2
_AUTORUN_EXIT_BLOCKED = 4


def _http_json(url, payload=None, timeout=2.0):
    import json
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _autorun_release_existing(base_url: str):
    """自动运行开始前处理已在运行的助手实例，返回 (是否可继续, 原因)。

    - 没有已运行实例（端口不通）→ 继续；
    - 有实例且空闲 → 通过 /api/quit 让它正常退出并等待端口释放；
    - 有实例正在跑任务 / 旧版无退出接口 → 放弃本次自动运行（退出码 4），绝不并发抢跑。
    """
    try:
        st = _http_json(base_url + "/api/status", timeout=1.5)
    except Exception:
        return True, ""
    if st.get("running"):
        return False, ("已有助手实例正在运行任务（%s），请先等待其结束或手动停止后再运行一键清日常"
                       % st.get("current_step", "运行中"))
    try:
        res = _http_json(base_url + "/api/quit", payload={}, timeout=2.0)
    except Exception:
        return False, "已有旧的助手实例在空闲运行且不支持自动退出，请先手动关闭助手窗口后再运行一键清日常"
    if not isinstance(res, dict) or not res.get("ok"):
        msg = res.get("msg") if isinstance(res, dict) else res
        return False, "已有助手实例拒绝退出：%s" % msg
    deadline = time.time() + 20.0
    quiet = 0
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            _http_json(base_url + "/api/status", timeout=0.8)
            quiet = 0
        except Exception:
            quiet += 1
            if quiet >= 3:   # 端口连续不可用约 1.2s：旧进程已退出并释放单实例互斥体
                return True, ""
    return False, "旧助手实例未能在 20 秒内退出，无法开始自动运行"


def _autorun_worker():
    """自动运行工作线程：执行全部账号日常 → 记录结果 → 让助手自行退出。"""
    try:
        from app.tasks import run_all
        run_all()
    except Exception as e:
        try:
            state.log("ERROR", f"自动运行异常：{e}")
        except Exception:
            pass
    ok = bool(getattr(state, "run_ok", False))
    try:
        summary = state.run_summary or ""
        state.log("INFO", f"自动运行结束（{'成功' if ok else '未成功'}）：{summary}；助手即将退出")
    except Exception:
        pass
    request_app_quit("自动运行结束", delay=1.0)


# ---------------------------------------------------------------------------
# 单实例：禁止多开。重复启动时把已有窗口置前，然后立即退出新进程。
# 必须在 main() 最前面执行——否则第二个实例会先启动 HTTP 服务并占用端口，
# 还会再开一条 adb 连接线程，造成端口冲突和重复任务。
# ---------------------------------------------------------------------------
_SINGLE_TITLE = "PTCG Pocket 自动日常助手"
_SINGLE_MUTEX_NAME = "Local\\PTCGPocketAssistant_SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_SW_RESTORE, _SW_SHOW = 9, 5
_HWND_TOPMOST, _HWND_NOTOPMOST = -1, -2
_SWP_FLAGS = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW
_single_instance_mutex = None          # 必须持有强引用，句柄关闭即释放互斥体


def _find_running_windows():
    """枚举当前会话中助手的 Qt 主窗口，返回 HWND 列表。

    同时校验标题、窗口类名和尺寸，避免把启动用的 bat 控制台窗口
    （ConsoleWindowClass，标题同名）误认为主窗口。
    """
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u.GetWindowTextLengthW.restype = ctypes.c_int
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u.EnumWindows.argtypes = [proc_type, wintypes.LPARAM]

    found = []

    @proc_type
    def _cb(hwnd, _):
        if not u.IsWindowVisible(hwnd):
            return True
        length = u.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        u.GetWindowTextW(hwnd, buf, length + 1)
        if _SINGLE_TITLE not in buf.value:
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls_buf, 256)
        if not cls_buf.value.startswith("Qt"):
            return True
        # 最小化窗口的矩形会缩成 160x28，不能按尺寸过滤，否则无法恢复置前
        if not u.IsIconic(hwnd):
            rect = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(rect))
            if (rect.right - rect.left) < 700 or (rect.bottom - rect.top) < 500:
                return True
        found.append(int(hwnd))
        return True

    u.EnumWindows(_cb, 0)
    return found


def _bring_to_front(hwnd):
    """恢复最小化窗口并激活到最前，但不做永久置顶。"""
    import ctypes

    u = ctypes.windll.user32
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, _SW_RESTORE)
    else:
        u.ShowWindow(hwnd, _SW_SHOW)
    u.BringWindowToTop(hwnd)
    if not u.SetForegroundWindow(hwnd):
        # Windows 前台锁定：模拟一次 Alt 按键解锁后再激活
        u.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
        u.keybd_event(0x12, 0, 2, 0)  # VK_MENU up
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    # 短暂 TOPMOST 再取消，确保越过其他窗口但不永久悬浮
    u.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, _SWP_FLAGS)
    u.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, _SWP_FLAGS)


def ensure_single_instance():
    """返回 True 表示当前进程可继续启动；False 表示已有实例且已置前。"""
    global _single_instance_mutex
    if sys.platform != "win32":
        return True
    import ctypes
    import time
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE

    _single_instance_mutex = k32.CreateMutexW(None, False, _SINGLE_MUTEX_NAME)
    if not _single_instance_mutex:
        return True  # 系统 API 异常时不阻断启动
    if ctypes.get_last_error() != _ERROR_ALREADY_EXISTS:
        return True  # 首个实例，正常启动

    # 已有实例：极少数情况下对方仍在启动中，轮询等待窗口出现（最多 3 秒）
    for _ in range(30):
        windows = _find_running_windows()
        if windows:
            for hwnd in windows:
                _bring_to_front(hwnd)
            return False
        time.sleep(0.1)
    return False


def main():
    host = config.get("web_host")
    port = config.get("web_port")
    url = f"http://{host}:{port}"

    if _AUTORUN:
        ok_slot, why = _autorun_release_existing(url)
        if not ok_slot:
            print("自动运行无法开始：" + why)
            return _AUTORUN_EXIT_BLOCKED

    if not ensure_single_instance():
        if _AUTORUN:
            # 旧实例刚退出时单实例互斥体可能尚未释放，短暂重试
            for _ in range(10):
                time.sleep(0.5)
                if ensure_single_instance():
                    break
            else:
                print("助手已在运行，无法开始自动运行。")
                return _AUTORUN_EXIT_BLOCKED
        else:
            print("助手已在运行，已将其窗口显示到最前面；本次启动退出。")
            return 0

    print("=" * 56)
    print("  PTCG Pocket 自动日常助手  (桌面版 / Qt)")
    print("=" * 56)

    # Qt WebEngine 会读取系统代理，确保本地页面不被代理拦截
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost,::1")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost,::1")

    # 启动时只探测「已经在线」的模拟器，绝不自动拉起 MuMu。
    # 用户要求：启动助手脚本时不启动模拟器；只有点击「开始运行」等主动执行
    # 动作时，才由 tasks.ensure_emulator_ready() 拉起模拟器并打开游戏。
    # 后台线程保证端口探测不阻塞 GUI 出现。
    def _bg_connect():
        try:
            if not adb.connect_if_online():
                state.log("INFO", "模拟器未启动：助手已就绪，点击「开始运行」时会自动启动模拟器并打开游戏")
                return
            # 仅当模拟器已在线时做一次 Clash 幂等校验（缺失时补写），
            # 防止订阅更新冲掉方舟直连规则；不读、不写 http_proxy，不触碰方舟。
            try:
                from app.network_mode import ensure_ark_direct_rule, ensure_always_on_vpn
                ensure_ark_direct_rule()
                ensure_always_on_vpn()
            except Exception:
                pass
        except Exception as e:
            state.log("WARN", f"启动时探测模拟器失败: {e}")

    threading.Thread(target=_bg_connect, daemon=True, name="adb-connect").start()

    server = start_server()

    threading.Thread(target=server.serve_forever, daemon=True, name="httpd").start()
    # 定时清理：每 10 分钟释放工作集、空闲时回收 OCR 子进程、裁剪过期诊断截图
    try:
        from app import maintenance
        maintenance.start()
    except Exception:
        pass
    print(f"\n  内部服务: {url}")
    print("  正在启动桌面窗口…\n")

    # ---- Qt 应用 ----
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-proxy-server")
    from PyQt5.QtWidgets import QApplication, QMainWindow, QVBoxLayout, QWidget
    from PyQt5.QtWebEngineWidgets import QWebEngineView, QWebEngineSettings
    from PyQt5.QtWebChannel import QWebChannel
    from PyQt5.QtCore import (
        QUrl, Qt, QPoint, QAbstractNativeEventFilter,
        QObject, pyqtSlot, pyqtSignal, QMetaObject,
    )

    # ---- Windows 原生边缘缩放常量 ----
    # FramelessWindowHint 会去掉 WS_THICKFRAME；这里把它加回来，再用全局
    # native 事件过滤器把窗口边缘判为非客户区，Windows 即可驱动原生缩放。
    # 网页铺满窗口，边缘 hit-test 实测仍落在顶层窗口，故不需要任何占位条。
    import ctypes
    from ctypes import wintypes

    WM_NCHITTEST = 0x0084
    WM_NCCALCSIZE = 0x0083
    GA_ROOT = 2
    GWL_STYLE = -16
    WS_THICKFRAME = 0x00040000
    HTTRANSPARENT = -1
    HTCAPTION = 2                 # 让 Windows 把该区域当原生标题栏拖动（零 IPC，丝滑）
    HT_LEFT, HT_RIGHT, HT_TOP, HT_TOPLEFT, HT_TOPRIGHT, \
        HT_BOTTOM, HT_BOTTOMLEFT, HT_BOTTOMRIGHT = range(10, 18)
    EDGE = 8                      # 边缘感应宽度（px）
    TITLE_H = 38                  # 网页标题栏高度（与 style.css .win-bar 一致）
    BTN_ZONE = 150                # 右上角窗口按钮区宽度（3 个按钮，留出余量）
    SIDEBAR_W = 212               # 侧边栏宽度（--sidebar-w）
    LOGO_H = 64                   # 侧边栏品牌区高度（可拖动）
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_FRAMECHANGED = 0x0001, 0x0002, 0x0004, 0x0020

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]

    _user32 = ctypes.windll.user32
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
    _LONG_PTR = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
    _user32.SetWindowLongPtrW.restype = _LONG_PTR
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL

    class FramelessMainWindow(QMainWindow):
        """无边框主窗口：网页铺满，边缘缩放交给 Windows 原生 hit-test。"""

        def __init__(self, width, height):
            super().__init__()
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowSystemMenuHint)
            self.resize(width, height)
            self.setMinimumSize(860, 600)

        def enable_native_resize(self):
            """在 show() 之前调用：加回 WS_THICKFRAME 以启用系统缩放。

            必须在 show 之前、且过滤器已安装后执行——否则 Qt 会在窗口创建时
            按带边框样式内缩客户区，网页顶端就会露出一条系统 whites 边框。
            """
            hwnd = int(self.winId())
            style = _user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
            _user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style | WS_THICKFRAME)

    class NativeResizeFilter(QAbstractNativeEventFilter):
        """把窗口边缘判为可缩放的非客户区，交给 Windows 原生处理。"""

        def __init__(self, win, main_hwnd):
            super().__init__()
            self._win = win
            self._main_hwnd = main_hwnd

        def nativeEventFilter(self, eventType, message):
            if eventType not in ("windows_generic_MSG", b"windows_generic_MSG"):
                return False, 0
            # PyQt5 传进来的是 sip.voidptr，必须先取整数地址再 cast。
            msg = ctypes.cast(int(message), ctypes.POINTER(MSG)).contents

            # WS_THICKFRAME 会让 Windows 在窗口四周画一圈系统边框——顶部那条
            # 白条就是它。拦截 NCCALCSIZE 并返回 0，让客户区铺满整个窗口，
            # 系统边框不再绘制，但边缘缩放 hit-test 仍然有效（真正一体）。
            if (msg.message == WM_NCCALCSIZE
                    and int(msg.hwnd) == self._main_hwnd):
                return True, 0

            if msg.message != WM_NCHITTEST or self._win.isMaximized():
                return False, 0

            hwnd = int(msg.hwnd)
            root = int(_user32.GetAncestor(hwnd, GA_ROOT) or 0)
            if root != self._main_hwnd:
                return False, 0

            lp = int(msg.lParam)
            x = ctypes.c_short(lp & 0xFFFF).value
            y = ctypes.c_short((lp >> 16) & 0xFFFF).value
            p = self._win.mapFromGlobal(QPoint(x, y))
            w, h = self._win.width(), self._win.height()

            xl = 0 <= p.x() <= EDGE
            xr = w - EDGE <= p.x() < w
            yt = 0 <= p.y() <= EDGE
            yb = h - EDGE <= p.y() < h

            hit = None
            if yt and xl:
                hit = HT_TOPLEFT
            elif yt and xr:
                hit = HT_TOPRIGHT
            elif yb and xl:
                hit = HT_BOTTOMLEFT
            elif yb and xr:
                hit = HT_BOTTOMRIGHT
            elif xl:
                hit = HT_LEFT
            elif xr:
                hit = HT_RIGHT
            elif yt:
                hit = HT_TOP
            elif yb:
                hit = HT_BOTTOM
            else:
                # 标题栏空白区（顶部 TITLE_H，排除右上角按钮）与侧边栏品牌区：
                # 返回 HTCAPTION，让 Windows 原生拖动窗口——不经 JS/QWebChannel
                # 跨进程通信，拖动零延迟、无卡顿（BGI/三月七等桌面应用同款）。
                in_title = 0 <= p.y() <= TITLE_H and p.x() < w - BTN_ZONE
                in_logo = 0 <= p.x() <= SIDEBAR_W and 0 <= p.y() <= LOGO_H
                if in_title or in_logo:
                    hit = HTCAPTION
            if hit is None:
                return False, 0

            if hwnd != self._main_hwnd:
                return True, HTTRANSPARENT
            return True, hit

    class WindowBridge(QObject):
        """暴露给网页的窗口控制接口：最小化/最大化/关闭 + 标题栏拖动。"""

        maximizedChanged = pyqtSignal(bool)

        def __init__(self, win):
            super().__init__()
            self._win = win

        @pyqtSlot()
        def minimize(self):
            self._win.showMinimized()

        @pyqtSlot()
        def toggleMaximize(self):
            if self._win.isMaximized():
                self._win.showNormal()
            else:
                self._win.showMaximized()
            self.maximizedChanged.emit(self._win.isMaximized())

        @pyqtSlot()
        def close(self):
            self._win.close()

        @pyqtSlot(result=bool)
        def isMaximized(self):
            return self._win.isMaximized()
        # 窗口拖动不再走 QWebChannel：由 NativeResizeFilter 返回 HTCAPTION，
        # Windows 原生处理，零 IPC、无卡顿。

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("PTCG Pocket 自动日常助手")

    window = FramelessMainWindow(
        config.get("window_width", 1280), config.get("window_height", 860)
    )
    window.setWindowTitle("PTCG Pocket 自动日常助手")

    # 网页铺满整个窗口：没有 Qt 标题栏、没有缩放占位条。
    central = QWidget()
    central.setStyleSheet("QWidget{background:#14151c;}")
    layout = QVBoxLayout(central)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)

    view = QWebEngineView()
    try:
        view.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
    except Exception:
        pass
    # 禁用 HTTP 缓存：确保每次启动都加载最新的 CSS/JS，避免旧缓存导致改动不生效
    try:
        from PyQt5.QtWebEngineWidgets import QWebEngineProfile
        profile = view.page().profile()
        profile.clearHttpCache()
        try:
            profile.setHttpCacheType(QWebEngineProfile.NoCache)
        except Exception:
            pass
    except Exception:
        pass

    # 桥接：网页里的标题栏按钮 / 拖动调用 Python 原生窗口操作。
    bridge = WindowBridge(window)
    # 任务完成后「退出助手」：后台线程通过 QueuedConnection 回到 Qt 主线程关窗。
    register_quit_callback(
        lambda: QMetaObject.invokeMethod(window, "close", Qt.QueuedConnection)
    )
    channel = QWebChannel()
    channel.registerObject("winBridge", bridge)
    view.page().setWebChannel(channel)

    view.setUrl(QUrl(url))
    layout.addWidget(view, 1)
    window.setCentralWidget(central)

    # 安装原生边缘缩放过滤器：先拿顶层 HWND 再装，避免过滤器里触发窗口创建。
    # 必须保留强引用——若传临时对象，过滤器会被 GC 回收，NCCALCSIZE 拦截失效，
    # 顶端就会露出系统白边。
    main_hwnd = int(window.winId())
    resize_filter = NativeResizeFilter(window, main_hwnd)
    app.installNativeEventFilter(resize_filter)
    # show 之前加回 WS_THICKFRAME：配合上面的 NCCALCSIZE 拦截，客户区铺满
    # 整个窗口，既保留原生边缘缩放，又不会在顶端露出系统白边。
    window.enable_native_resize()

    def on_close(event):
        try:
            if state.running:
                state.request_stop()
        except Exception:
            pass
        threading.Thread(target=server.shutdown, daemon=True).start()
        event.accept()

    window.closeEvent = on_close
    window.show()

    if _AUTORUN:
        from PyQt5.QtCore import QTimer

        def _start_autorun_once():
            if state.running:
                return
            try:
                state.log("INFO", "自动运行模式（一键清日常）：将自动启动模拟器，并依次完成全部已启用账号的日常")
                state.mark_starting()
                threading.Thread(target=_autorun_worker, daemon=True, name="autorun").start()
            except Exception as e:
                state.log("ERROR", f"自动运行启动失败：{e}")
                request_app_quit("自动运行启动失败", delay=0.5)

        # 先让窗口显示出来（可围观进度/随时关闭即中止），稍后自动开始
        QTimer.singleShot(1200, _start_autorun_once)

    try:
        app.exec_()
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        print("\n已退出。")
    if _AUTORUN:
        return _AUTORUN_EXIT_OK if bool(getattr(state, "run_ok", False)) else _AUTORUN_EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
