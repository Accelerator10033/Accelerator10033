# -*- coding: utf-8 -*-
"""ADB 控制封装：设备探测、截图、点击、滑动、应用启停。所有调用带超时保护。"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
import time
from typing import Optional, Tuple

from .config import config
from .state import state


class ADBError(Exception):
    pass


class _ProcessFileLock:
    """跨进程互斥锁（文件锁），防止多个助手实例同时拉起模拟器/重启游戏。

    Windows 用 msvcrt.locking，POSIX 用 fcntl.flock；加锁失败（被其它实例持有）
    时短暂轮询直到超时，绝不在持锁状态下死等。用于替代仅进程内有效的
    threading.Lock，跨实例场景下才不会重复下达启动命令、把设备端口切来切去。
    """
    def __init__(self, name: str, timeout: float = 12.0, poll: float = 0.25):
        self.path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "logs", f".lock_{name}")
        self.timeout = timeout
        self.poll = poll
        self._fh = None
        self._locked = False

    def __enter__(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._fh = open(self.path, "a+b")
            import platform
            deadline = time.time() + self.timeout
            while True:
                try:
                    if platform.system() == "Windows":
                        import msvcrt
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._locked = True
                    return self
                except OSError:
                    if time.time() >= deadline:
                        return self  # 超时则放弃加锁，但绝不阻塞主流程
                    time.sleep(self.poll)
        except Exception:
            return self

    def __exit__(self, exc_type, exc, tb):
        if self._locked:
            try:
                import platform
                if platform.system() == "Windows":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            self._locked = False
        if self._fh:
            try:
                self._fh.close()
            except Exception:
                pass
        return False


class _SocketResult:
    """模拟 subprocess.CompletedProcess 的最小接口。"""
    def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class AdbSocketClient:
    """纯 socket 实现的 ADB 客户端，绕过 Windows GUI 进程内 subprocess 启动外部 exe 失败的问题。

    ADB server 协议（host:5037）：
      请求 = 4位十六进制长度 + payload
      响应 = 'OKAY'/'FAIL' (+ 4位长度 + body)，或 'FAIL' + 4位长度 + 错误信息
    设备命令：先 host:transport:<serial> 切换到设备，再发命令（或 host-serial:<serial>:<cmd>）
    """
    def __init__(self, host="127.0.0.1", port=5037, timeout=8):
        self.host = host
        self.port = port
        self.timeout = timeout

    def _conn(self):
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        return s

    @staticmethod
    def _send(s, payload: bytes):
        s.sendall(("%04x" % len(payload)).encode("ascii") + payload)

    @staticmethod
    def _read_exact(s, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = s.recv(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf

    def _request(self, s, payload: bytes, with_body: bool = True) -> Tuple[bytes, bytes]:
        self._send(s, payload)
        status = self._read_exact(s, 4)
        # host:transport: 等命令的 OKAY 后没有长度字段，只有 FAIL 才带错误信息
        if status == b"OKAY":
            if not with_body:
                return status, b""
            ln_b = self._read_exact(s, 4)
            ln = int(ln_b, 16) if ln_b else 0
            body = self._read_exact(s, ln) if ln else b""
            return status, body
        elif status == b"FAIL":
            ln_b = self._read_exact(s, 4)
            ln = int(ln_b, 16) if ln_b else 0
            msg = self._read_exact(s, ln) if ln else b""
            return status, msg
        else:
            return status, b""

    def devices(self) -> _SocketResult:
        s = self._conn()
        try:
            st, body = self._request(s, b"host:devices")
            return _SocketResult(body, body if st == b"FAIL" else b"", 1 if st == b"FAIL" else 0)
        finally:
            s.close()

    def connect(self, addr: str) -> _SocketResult:
        s = self._conn()
        try:
            cmd = f"host:connect:{addr}".encode("ascii")
            st, body = self._request(s, cmd)
            return _SocketResult(body, body if st == b"FAIL" else b"", 1 if st == b"FAIL" else 0)
        finally:
            s.close()

    def shell(self, serial: str, args: list[str]) -> _SocketResult:
        """执行 adb shell <args...>，返回 stdout/stderr。"""
        s = self._conn()
        try:
            st, _ = self._request(s, f"host:transport:{serial}".encode("ascii"), with_body=False)
            if st != b"OKAY":
                return _SocketResult(b"", st, 1)
            cmd = ("shell:" + " ".join(args)).encode("utf-8")
            self._send(s, cmd)
            status = self._read_exact(s, 4)
            if status != b"OKAY":
                return _SocketResult(b"", status, 1)
            # shell 命令的 stdout 是裸流直到连接关闭，直接读到 EOF
            s.settimeout(self.timeout)
            chunks = []
            while True:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
            # adb shell 的 stderr 常混在 stdout（以 \r\n 结尾），这里全部作为 stdout 返回
            return _SocketResult(data, b"", 0)
        finally:
            s.close()

    def exec_out(self, serial: str, args: list[str]) -> _SocketResult:
        """执行 adb exec-out（二进制 stdout，如 screencap -p）。"""
        s = self._conn()
        try:
            st, _ = self._request(s, f"host:transport:{serial}".encode("ascii"), with_body=False)
            if st != b"OKAY":
                return _SocketResult(b"", st, 1)
            cmd = ("exec:" + " ".join(args)).encode("utf-8")
            self._send(s, cmd)
            status = self._read_exact(s, 4)
            if status != b"OKAY":
                return _SocketResult(b"", status, 1)
            chunks = []
            while True:
                try:
                    chunk = s.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            return _SocketResult(b"".join(chunks), b"", 0)
        finally:
            s.close()


class ADB:
    def __init__(self):
        self.adb_path = config.get("adb_path")
        self.device = config.get("device") or ""
        self.timeout = 8
        self._sock = AdbSocketClient(timeout=self.timeout)
        self._use_socket = False  # subprocess 失败后自动切换
        # GUI 启动线程与任务线程可能同时发现设备未连接，用进程内锁保证
        # mumu-cli 启动命令只下达一次，其余线程只需等待设备就绪。
        self._start_lock = threading.Lock()
        self._start_in_progress = False

    # ---------- 底层 ----------
    def _base_cmd(self, with_device: bool = True) -> list[str]:
        cmd = [self.adb_path]
        if with_device and self.device:
            cmd += ["-s", self.device]
        return cmd

    def _run(self, args: list[str], timeout: Optional[int] = None,
             binary: bool = False, with_device: bool = True):
        """优先用 subprocess；若 GUI 进程内无法启动外部 exe（rc=5），自动降级为 socket 协议。"""
        if self._use_socket:
            return self._run_socket(args, timeout, with_device)
        cmd = self._base_cmd(with_device) + args
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout or self.timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            # Windows GUI 进程偶发 CreateProcess 失败：rc=5 且无任何输出 -> 降级 socket
            if r.returncode == 5 and not r.stdout and not r.stderr:
                self._use_socket = True
                state.log("WARN", "检测到本进程无法启动 adb.exe（rc=5），已切换到内置 socket 通道")
                return self._run_socket(args, timeout, with_device)
            return r
        except subprocess.TimeoutExpired:
            raise ADBError(f"ADB 命令超时: {' '.join(args[:3])}")
        except FileNotFoundError:
            self._use_socket = True
            return self._run_socket(args, timeout, with_device)

    def _run_socket(self, args: list[str], timeout: Optional[int] = None,
                    with_device: bool = True):
        """用 socket 协议执行等价的 adb 命令。"""
        self._sock.timeout = timeout or self.timeout
        serial = self.device if with_device and self.device else ""
        if not args:
            return _SocketResult(b"")
        head = args[0]
        # host 级命令
        if head == "devices":
            return self._sock.devices()
        if head == "connect":
            addr = args[1] if len(args) > 1 else ""
            return self._sock.connect(addr)
        if head == "kill-server":
            return _SocketResult(b"")
        if head in ("shell", "exec-out"):
            if not serial:
                # 未指定设备时，取第一个在线设备
                devs = self._sock.devices().stdout.decode("utf-8", "ignore")
                for line in devs.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] == "device":
                        serial = parts[0]
                        self.device = serial
                        break
            if not serial:
                raise ADBError("socket 通道未找到在线设备")
            rest = args[1:]
            if head == "shell":
                return self._sock.shell(serial, rest)
            return self._sock.exec_out(serial, rest)
        # 其它 host 命令（如 host:version 等）暂不常用，留空返回
        return _SocketResult(b"")

    def _device_online(self, addr: str) -> bool:
        """读取 adb devices，判断 addr 是否处于 device(在线)状态。容忍 \r 与多余空白。"""
        try:
            r = self._run(["devices"], timeout=4, with_device=False)
        except (ADBError, OSError):
            return False
        text = r.stdout.decode("utf-8", errors="ignore").replace("\r", " ")
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == addr and parts[1] == "device":
                return True
        return False

    @staticmethod
    def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
        """毫秒级探测端口是否监听，避免对未启动的模拟器反复走 adb 超时。"""
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _try_connect_addr(self, addr: str) -> bool:
        """对单个地址做一次快速 connect + 在线确认（不做多次重试）。"""
        try:
            self._run(["connect", addr], timeout=2)
        except (ADBError, OSError):
            return False
        if self._device_online(addr):
            self.device = addr
            return True
        return False

    def ensure_emulator(self) -> bool:
        """用 mumu-cli 下达模拟器启动命令（不在此等待 ADB 就绪）。

        返回「本次调用是否下达了启动命令」。GUI 启动线程与任务线程可能并发，
        进程内加锁保证同一时间只有一个线程执行启动命令，避免重复拉起 MuMu。
        真正的「等待就绪」统一由 connect() 内的 _wait_until_online() 完成。
        """
        if not config.get("emulator_auto_start", True):
            return False
        with self._start_lock:
            if self._start_in_progress:
                return False
            self._start_in_progress = True
        # 跨进程锁：多个助手实例并发时只允许一个下达启动命令，避免重复拉起、
        # 把 ADB 设备端口切来切去（实测 20:47 端口从 16384 漂到 5555）。
        plock = _ProcessFileLock("emulator_start", timeout=10)
        plock.__enter__()
        if not plock._locked:
            # 另一实例正在下达启动命令，本实例跳过，交给对方，各自继续等待就绪
            state.log("INFO", "其它助手实例正在拉起模拟器，本实例跳过重复启动命令")
            with self._start_lock:
                self._start_in_progress = False
            plock.__exit__(None, None, None)
            return False
        try:
            cli = config.get("emulator_cli_path") or ""
            if not cli or not os.path.exists(cli):
                state.log("WARN", f"未找到模拟器启动程序，跳过自动启动: {cli}")
                return False
            vm = config.get("emulator_vmindex", 0)
            # 残留主窗口空壳会吞掉 launch 命令（rc=0 但虚拟机完全不启动），
            # 导致随后白等 25 秒才自愈。下达命令前先做一次保守清理。
            self._preclean_stuck_main_window()
            state.log("INFO", f"模拟器未连接，正在自动启动 MuMu 实例 {vm} …")
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            cmd = [cli, "control", "--vmindex", str(vm), "launch"]
            # GUI(pythonw) 进程内 CreateProcess 偶发 rc=5（句柄抖动），换 shell 方式重试。
            launched = False
            for attempt in range(4):
                try:
                    kw = {"capture_output": True, "timeout": 30}
                    if attempt == 0:
                        kw["creationflags"] = flags
                    else:
                        # shell=True 走 cmd 中转，可绕过直启的 rc=5；同样隐藏窗口
                        kw["shell"] = True
                        kw["creationflags"] = flags
                    r = subprocess.run(cmd if attempt == 0 else " ".join(f'"{c}"' for c in cmd),
                                       **kw)
                    text = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "ignore")
                    # rc=5 且无输出 = CreateProcess 失败，重试；其余视为已下达
                    if r.returncode == 5 and not text.strip():
                        time.sleep(0.8)
                        continue
                    if r.returncode == 0:
                        launched = True
                        state.log("INFO", "模拟器启动命令已下达，等待 ADB 就绪…")
                        break
                    state.log("WARN", f"模拟器启动命令返回 rc={r.returncode}，重试中…")
                    time.sleep(0.8)
                except Exception as e:
                    state.log("WARN", f"模拟器启动命令异常: {e}，重试中…")
                    time.sleep(0.8)
            if not launched:
                state.log("ERROR", "模拟器启动命令多次失败（GUI 进程 CreateProcess 受限）")
            return launched
        finally:
            plock.__exit__(None, None, None)
            with self._start_lock:
                self._start_in_progress = False

    def shutdown_emulator(self) -> bool:
        """关闭配置中的 MuMu 实例（mumu-cli control --vmindex N shutdown）。

        与 ensure_emulator 对称：GUI(pythonw) 进程偶发 rc=5，保留 shell 兜底重试。
        下达命令后只做有限等待确认 ADB 下线，绝不会自动重新拉起模拟器。
        """
        cli = config.get("emulator_cli_path") or ""
        if not cli or not os.path.exists(cli):
            state.log("WARN", f"未找到模拟器控制程序，跳过关闭模拟器: {cli}")
            return False
        vm = config.get("emulator_vmindex", 0)
        state.log("INFO", f"正在关闭 MuMu 实例 {vm} …")
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        cmd = [cli, "control", "--vmindex", str(vm), "shutdown"]
        issued = False
        for attempt in range(4):
            try:
                kw = {"capture_output": True, "timeout": 30}
                if attempt == 0:
                    kw["creationflags"] = flags
                else:
                    kw["shell"] = True
                    kw["creationflags"] = flags
                r = subprocess.run(cmd if attempt == 0
                                   else " ".join(f'"{c}"' for c in cmd), **kw)
                text = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "ignore")
                if r.returncode == 5 and not text.strip():
                    time.sleep(0.8)
                    continue
                if r.returncode == 0:
                    issued = True
                    break
                state.log("WARN", f"模拟器关闭命令返回 rc={r.returncode}，重试中…")
            except Exception as e:
                state.log("WARN", f"模拟器关闭命令异常: {e}，重试中…")
            time.sleep(0.8)
        if not issued:
            state.log("WARN", "模拟器关闭命令多次失败，未确认模拟器已关闭")
            return False

        host = config.get("adb_host") or "127.0.0.1"
        ports = list(config.get("adb_ports") or [16384])
        addr = self.device or config.get("device") or f"{host}:{ports[0] if ports else 16384}"
        deadline = time.time() + 20
        while time.time() < deadline:
            if not self._device_online(addr):
                state.log("INFO", f"模拟器已关闭（ADB 设备 {addr} 已下线）")
                return True
            time.sleep(1.0)
        state.log("WARN", f"关闭命令已下达，但 ADB 设备 {addr} 仍在线；不再重复关闭")
        return False

    def _mumu_manager_path(self) -> str:
        """由 mumu-cli.exe 路径推导 MuMuManager.exe 路径。"""
        cli = config.get("emulator_cli_path") or ""
        return os.path.join(os.path.dirname(cli), "MuMuManager.exe") if cli else ""

    def _vm_process_started(self) -> bool:
        """读取 MuMuManager info -v N，判断安卓虚拟机是否已开始启动。

        异常或无法判定时返回 True（保守，不做自愈，避免打断正常冷启动）。
        """
        mgr = self._mumu_manager_path()
        if not mgr or not os.path.exists(mgr):
            return True
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        try:
            r = subprocess.run([mgr, "info", "-v", str(config.get("emulator_vmindex", 0))],
                               capture_output=True, timeout=10, creationflags=flags)
            d = json.loads((r.stdout or b"").decode("utf-8", "ignore"))
            if "is_android_started" not in d and "is_process_started" not in d:
                return True  # 字段缺失时保守，不做自愈
            return bool(d.get("is_android_started") or d.get("is_process_started"))
        except Exception:
            return True

    @staticmethod
    def _nx_main_running() -> bool:
        """快速检测是否存在 MuMuNxMain 主窗口进程。"""
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        try:
            r = subprocess.run(
                ["tasklist", "/NH", "/FI", "IMAGENAME eq MuMuNxMain.exe"],
                capture_output=True, timeout=5, creationflags=flags)
            return b"mumunxmain.exe" in (r.stdout or b"").lower()
        except Exception:
            return False

    def _preclean_stuck_main_window(self) -> None:
        """下达 launch 前清理残留主窗口空壳，避免启动命令被吞掉后空等。

        仅当「MuMuNxMain 已存在」且「MuMuManager 明确报告实例与安卓进程均未启动」
        时执行；任何无法判定的情况都不动作，绝不打断正常冷启动。
        """
        if self._vm_process_started() or not self._nx_main_running():
            return
        if self._close_stuck_main_window():
            state.log("INFO", "检测到残留的 MuMu 主窗口空壳，已先关闭再启动实例")
            time.sleep(1.0)

    def _close_stuck_main_window(self) -> bool:
        """关闭卡死的 MuMu 主窗口壳（mumu-cli 已返回 0 但虚拟机始终未启动）。"""
        mgr = self._mumu_manager_path()
        if not mgr or not os.path.exists(mgr):
            return False
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        try:
            subprocess.run([mgr, "main", "close"], capture_output=True,
                           timeout=15, creationflags=flags)
            return True
        except Exception as e:
            state.log("WARN", f"关闭卡死的 MuMu 主窗口失败：{e}")
            return False

    def _wait_until_online(self, timeout: float, allow_start: bool) -> bool:
        """等待模拟器 ADB 就绪：端口刚监听但设备未注册时不能立即判定失败。

        模拟器冷启动要十几秒到几十秒。期间持续探测端口并尝试 adb connect；
        开启自动启动时只下达一次启动命令，其余线程跟着一起等（有限超时防死等）。
        若启动命令已下达 15 秒但虚拟机进程完全未起（残留主窗口壳卡死），
        受控关闭主窗口并重新下达一次启动命令，最多自愈一次。
        实测正常冷启动从有效 launch 到 ADB 在线约 7-8 秒，15 秒阈值不会误伤。
        """
        host = config.get("adb_host")
        deadline = time.time() + max(1.0, float(timeout))
        launch_issued_at = None
        recovered = False
        while time.time() < deadline:
            if state.should_stop():
                state.log("WARN", "等待模拟器就绪期间收到停止请求")
                return False
            for port in config.get("adb_ports"):
                addr = f"{host}:{port}"
                if self._port_open(host, port) and self._try_connect_addr(addr):
                    config.set("device", addr)
                    state.log("INFO", f"✅ 模拟器已就绪并连接: {addr}")
                    return True
            if allow_start:
                if launch_issued_at is None:
                    # 若其它线程/实例正在启动，ensure_emulator 返回 False，继续等待
                    if self.ensure_emulator():
                        launch_issued_at = time.time()
                elif (not recovered and time.time() - launch_issued_at >= 15.0
                      and not self._vm_process_started()):
                    state.log("WARN", "MuMu 启动命令已返回但虚拟机未启动（主窗口卡死），"
                                      "关闭残留主窗口并重新拉起…")
                    if self._close_stuck_main_window():
                        recovered = True
                        launch_issued_at = None
                        time.sleep(1.0)
            time.sleep(1.0)
        state.log("ERROR", f"等待模拟器 ADB 就绪超时（{int(timeout)} 秒）")
        return False

    def connect_if_online(self) -> bool:
        """只连接当前已在线的模拟器，绝不拉起、绝不等待、绝不报 ERROR。

        用于助手启动与界面状态探测：打开助手/加载面板时不能自动启动 MuMu。
        真正的「未启动时拉起 + 等待 ADB 就绪」由 connect() 在用户点击
        「开始运行」后完成。
        """
        host = config.get("adb_host")
        cached = self.device or config.get("device") or ""
        if cached and self._device_online(cached):
            self.device = cached
            return True
        for port in config.get("adb_ports"):
            addr = f"{host}:{port}"
            if self._port_open(host, port) and self._try_connect_addr(addr):
                config.set("device", addr)
                return True
        return False

    def connect(self, allow_start: bool = True) -> bool:
        """探测并连接模拟器，返回是否成功。

        加速点：先用毫秒级端口探测过滤掉未启动的端口，只对在线端口走
        adb connect。端口已监听但 ADB 尚未注册（模拟器正在启动）时，
        进入 _wait_until_online 有限时长等待，而不是立刻判定失败。
        """
        state.log("INFO", "正在连接模拟器 ADB …")
        host = config.get("adb_host")

        # 1) 已缓存设备：先快速确认在线（不在这里反复 connect，统一交给等待流程）
        cached = self.device or config.get("device") or ""
        if cached and self._device_online(cached):
            state.log("INFO", f"已连接设备 {cached}")
            return True

        # 2) 先探测端口，仅对监听中的端口做 adb connect（避免逐个超时）
        ports = list(config.get("adb_ports"))
        online_ports = [p for p in ports if self._port_open(host, p)]
        for port in online_ports:
            addr = f"{host}:{port}"
            if self._try_connect_addr(addr):
                config.set("device", addr)
                state.log("INFO", f"模拟器已连接: {addr}")
                return True

        # 3) 端口未就绪 / 端口在线但 ADB 尚未注册：统一等待就绪。
        #    模拟器冷启动期间这一步是关键，绝不能在这里直接判失败然后停任务。
        timeout = float(config.get("emulator_start_timeout", 90))
        if not allow_start:
            timeout = min(timeout, 20.0)
        if self._wait_until_online(timeout, allow_start):
            return True

        state.log("ERROR", "未能连接任何模拟器 ADB 端口（可开启自动启动以拉起模拟器）")
        return False

    # ---------- 屏幕 ----------
    def screenshot(self) -> bytes:
        # 模拟器冷启动/多实例切换瞬间，screencap 可能返回空数据或 ADB 提示文本，
        # 旧逻辑立即抛错导致整个任务失败。这里重试 2 次（每次短暂等待），
        # 既吸收瞬断，又不掩盖持续故障（仍抛出，交由上层防呆）。
        last_err = None
        for attempt in range(3):
            try:
                r = self._run(["exec-out", "screencap", "-p"], timeout=10, binary=True)
                data = r.stdout or b""
                # 某些 adb 会插入 \r\n，做兼容清理
                if data[:2] == b"\r\n":
                    data = data[2:]
                if not data.startswith(b"\x89PNG"):
                    raise ADBError("截图数据异常（非 PNG）")
                state.set_screenshot(data)
                return data
            except ADBError as e:
                last_err = e
                if attempt < 2:
                    time.sleep(0.4)
        raise last_err

    def save_screenshot(self, path):
        data = self.screenshot()
        with open(path, "wb") as f:
            f.write(data)
        return path

    def screen_size(self) -> Tuple[int, int]:
        r = self._run(["shell", "wm", "size"], timeout=6)
        text = r.stdout.decode("utf-8", errors="ignore")
        for line in text.splitlines():
            if "Physical size:" in line:
                part = line.split(":", 1)[1].strip()
                w, h = part.split("x")
                return int(w), int(h)
        return config.get("screen_width"), config.get("screen_height")

    # ---------- 输入 ----------
    def tap(self, x: int, y: int, delay: Optional[float] = None):
        self._run(["shell", "input", "tap", str(int(x)), str(int(y))], timeout=6)
        time.sleep(delay if delay is not None else config.get("settle_delay"))

    def long_press(self, x, y, duration=1300, delay=None):
        """长按：DOWN 保持 duration 毫秒后 UP。

        开包流程里带「長按」字样的双三角按钮只认长按，短按完全无反应。
        用 motionevent 保证按住时长；设备不支持时降级为同坐标 input swipe。
        """
        x, y = int(x), int(y)
        hold = max(0.3, float(duration) / 1000.0)
        try:
            parts = [f"input motionevent DOWN {x} {y}",
                     f"sleep {hold:.3f}",
                     f"input motionevent UP {x} {y}"]
            self._run(["shell", "; ".join(parts)], timeout=12)
        except Exception:
            self._run(["shell", "input", "touchscreen", "swipe",
                       str(x), str(y), str(x), str(y), str(int(duration))], timeout=8)
        time.sleep(delay if delay is not None else config.get("settle_delay"))

    def double_tap(self, x, y, delay=None):
        self.tap(x, y, delay=0.12)
        self.tap(x, y, delay=delay if delay is not None else config.get("settle_delay"))

    def swipe(self, x1, y1, x2, y2, duration=500, delay=None):
        """滑动手势。默认用分步 motionevent：逐步移动到终点后【停留再抬手】，
        消除系统惯性（用户反馈：提前松手画面仍会继续滑一小段，导致过冲/漏卡）。

        DOWN → 多步 MOVE(线性插值) → 终点停 120ms → 再发一次同点 MOVE → UP。
        失败(设备不支持 motionevent)时降级为单条 input swipe。
        """
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        try:
            steps = 8
            step_sleep = max(0.02, (duration / 1000.0) / steps)
            # 所有事件拼成一条 shell 命令，避免多次 ADB 往返（实测分步调用约2.3s，合并后约1s）
            parts = [f"input motionevent DOWN {x1} {y1}"]
            for i in range(1, steps + 1):
                cx = int(x1 + (x2 - x1) * i / steps)
                cy = int(y1 + (y2 - y1) * i / steps)
                parts.append(f"input motionevent MOVE {cx} {cy}")
                parts.append(f"sleep {step_sleep:.3f}")
            # 终点停留：等待后再发一次同坐标 MOVE，确保抬手前速度为 0
            parts.append("sleep 0.12")
            parts.append(f"input motionevent MOVE {x2} {y2}")
            parts.append(f"input motionevent UP {x2} {y2}")
            self._run(["shell", "; ".join(parts)], timeout=12)
        except Exception:
            # 降级：设备不支持 motionevent 时用传统 swipe
            self._run(["shell", "input", "touchscreen", "swipe",
                       str(x1), str(y1), str(x2), str(y2), str(int(duration))], timeout=8)
        time.sleep(delay if delay is not None else config.get("settle_delay"))

    def back(self, delay=None):
        self._run(["shell", "input", "keyevent", "4"], timeout=6)
        time.sleep(delay if delay is not None else config.get("settle_delay"))

    def home(self, delay=None):
        self._run(["shell", "input", "keyevent", "3"], timeout=6)
        time.sleep(delay if delay is not None else config.get("settle_delay"))

    # ---------- 应用 ----------
    # 注：Clash 网络环境的 102-002-007 认证错误应在 Clash 规则里解决
    # （任天堂认证与游戏 API 域名走 DIRECT，Google 服务走代理），不要按 UID
    # 绕过 TUN——按 UID 直连会让游戏访问 Google 时卡死在 SYN-SENT（102-002-014）。
    def start_app(self, package: str, delay=2.0, user_id=None):
        """启动应用。user_id 非空时用 `am start --user`，用于 MuMu 应用分身
        （同一包名、不同安卓用户）；不指定则沿用旧的 monkey 行为。"""
        if user_id is not None:
            self.start_app_as_user(package, user_id, delay=delay)
            return
        r = self._run(["shell", "monkey", "-p", package,
                       "-c", "android.intent.category.LAUNCHER", "1"], timeout=12)
        if b"Error" in r.stderr or r.returncode != 0:
            state.log("WARN", f"monkey 启动 {package} 返回异常，尝试 am start")
            self._run(["shell", "am", "start",
                       f"{package}/com.unity3d.player.UnityPlayerActivity"], timeout=10)
        time.sleep(delay)

    # ---------- 多用户 / 应用分身 ----------
    def list_users(self) -> list:
        """枚举安卓用户（MuMu 应用分身即多用户）。返回 [{id, name, running}]。"""
        r = self._run(["shell", "pm", "list", "users"], timeout=8)
        text = r.stdout.decode("utf-8", errors="ignore")
        out = []
        for line in text.splitlines():
            # UserInfo{0:擁有者:c13} running / UserInfo{10:nemu_multi_user_10:410} running
            m = re.search(r"UserInfo\{(\d+):([^:}]*):[^}]*\}(\s+running)?", line)
            if m:
                out.append({"id": int(m.group(1)), "name": m.group(2).strip(),
                            "running": bool(m.group(3))})
        return out

    def current_user(self, package: str = None):
        """识别当前前台应用所在的安卓用户 id；不在游戏或无法解析时返回 None。

        `dumpsys window` 的 mCurrentFocus 形如 `Window{... u10 jp.pokemon...}`；
        取最后一条非空 focus 即可（前面可能是历史记录）。package 给定时只在
        焦点属于该包名时才返回用户 id，避免把 Clash/桌面的用户误认成游戏账号。
        """
        r = self._run(["shell", "dumpsys", "window"], timeout=10)
        text = r.stdout.decode("utf-8", errors="ignore")
        focus = None
        for line in text.splitlines():
            if "mCurrentFocus=" in line and "=null" not in line:
                focus = line.strip()
        if not focus:
            return None
        m = re.search(r"\bu(\d+)\s+([^\s/}]+)", focus)
        if not m:
            return None
        if package and m.group(2) != package:
            return None
        return int(m.group(1))

    def ensure_user_started(self, user_id: int) -> bool:
        """确保指定安卓用户（MuMu 分身）已处于 RUNNING 状态（幂等）。

        2026-12-21「小号登录报 101-7101」根因：模拟器重启后系统只启动了
        user 0（dumpsys user 的 Started users 只有 0=RUNNING_UNLOCKED），
        分身 user 10/11 处于 stopped。游戏进程虽能被 am start --user 10
        拉起，但系统服务拒绝为 stopped 用户启动 GMS，日志出现
        `Unable to launch app com.google.android.gms/1010048 ... user 10 is
        stopped` → Play Games 插件报错 → 游戏弹 101-7101。
        启动应用前先 `am start-user <uid>` 即可恢复（已启动时同样返回 Success）。
        """
        uid = int(user_id)
        if uid == 0:
            return True
        # 是否「热」用户：已解锁且 GMS 存活。热用户直接放行，零等待。
        was_running = False
        try:
            r = self._run(["shell", "dumpsys", "user"], timeout=8)
            was_running = f"{uid}=RUNNING_UNLOCKED" in r.stdout.decode("utf-8", "ignore")
        except (ADBError, TimeoutError, OSError):
            pass
        if was_running and self._user_gms_ready(uid):
            return True
        started = False
        for cmd in (["shell", "am", "start-user", str(uid)],
                    ["shell", "cmd", "activity", "start-user", str(uid)]):
            try:
                r = self._run(cmd, timeout=12)
                out = (r.stdout + r.stderr).decode("utf-8", errors="ignore")
                if ("Success" in out) or ("already" in out.lower()) or ("started" in out.lower()):
                    started = True
                    break
            except (ADBError, TimeoutError, OSError):
                continue
        if not started:
            return False
        # 必须等到 RUNNING_UNLOCKED 才可拉起应用：实测 start-user 返回后用户
        # 仍处于 RUNNING_UNLOCKING，此时启动游戏 GMS 依旧无法拉起 → 仍报
        # 「user 10 is stopped」→ 101-7101。最多等 60 秒。
        unlocked = False
        for _ in range(120):  # 实测解锁可能要 ~40s，给足 60s
            try:
                r = self._run(["shell", "dumpsys", "user"], timeout=8)
                text = r.stdout.decode("utf-8", errors="ignore")
                if f"{uid}=RUNNING_UNLOCKED" in text:
                    unlocked = True
                    break
            except (ADBError, TimeoutError, OSError):
                pass
            time.sleep(0.5)
        if not unlocked:
            return False
        # 用户解锁后 GMS 异步拉起且可能自崩重启一次（logcat 实测 DeadObjectException）。
        # 若此时立刻启动游戏，Play Games 绑定 GMS 失败 → 仍报 101-7101。
        # 因此再等该用户的 GMS 进程稳定存活（连续两次检查都在）才放行。
        state.log("INFO", f"用户 {uid} 已启动，等待 GMS/Play Games 服务就绪…")
        if not self._wait_user_gms(uid, timeout=120.0):
            state.log("WARN", f"用户 {uid} 的 GMS 未在 120s 内完全就绪，仍尝试启动游戏")
            return False
        # 给刚就绪的 GMS 一点缓冲再拉起游戏（实测就绪后立刻进游戏可一次登录成功）。
        state.log("INFO", f"用户 {uid} 的 GMS/Play Games 已就绪")
        time.sleep(6.0)
        return True

    def _user_gms_running(self, uid: int) -> bool:
        """判断指定安卓用户的 GMS 进程是否存活（ps USER 形如 u10_a48）。"""
        try:
            r = self._run(["shell", "ps", "-A", "-o", "USER,NAME"], timeout=8)
            pref = f"u{int(uid)}_"
            for line in r.stdout.decode("utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith(pref) and parts[1] == "com.google.android.gms":
                    return True
        except (ADBError, TimeoutError, OSError):
            pass
        return False

    def _user_gms_ready(self, uid: int) -> bool:
        """该用户 GMS 是否真正就绪：com.google.android.gms 与
        com.google.android.gms.unstable 两个进程都在。

        2026-12-21 实机对照：只有 gms 主进程时进游戏，Play Games 插件绑定
        Games 服务失败（ChimeraSrvcProxy 返回 NullBinder → DeadObjectException
        → 游戏弹 101-7101）；等 unstable 进程也起来后再进游戏，日志无任何
        Play Games 报错，一次登录成功。
        """
        try:
            r = self._run(["shell", "ps", "-A", "-o", "USER,NAME"], timeout=8)
            pref = f"u{int(uid)}_"
            main = False
            unstable = False
            for line in r.stdout.decode("utf-8", errors="ignore").splitlines():
                parts = line.split()
                if len(parts) < 2 or not parts[0].startswith(pref):
                    continue
                if parts[1] == "com.google.android.gms":
                    main = True
                elif parts[1] == "com.google.android.gms.unstable":
                    unstable = True
            return main and unstable
        except (ADBError, TimeoutError, OSError):
            return False

    def _wait_user_gms(self, uid: int, timeout: float = 120.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._user_gms_ready(uid):
                time.sleep(3.0)  # 稳定期：排除刚起来又崩溃的短暂进程
                if self._user_gms_ready(uid):
                    return True
            time.sleep(1.5)
        return False

    def start_app_as_user(self, package: str, user_id: int, activity: str = None, delay=2.0):
        """以指定安卓用户启动应用。分身账号共用包名，必须带 --user 才能精确选择。"""
        # 先确保目标用户已启动，否则其 GMS/Play Games 无法拉起（小号 101-7101）。
        self.ensure_user_started(user_id)
        act = activity or (config.get("game_activity")
                           or "com.unity3d.player.UnityPlayerActivity")
        r = self._run(["shell", "am", "start", "--user", str(int(user_id)),
                       "-n", f"{package}/{act}"], timeout=12)
        out = r.stdout.decode("utf-8", errors="ignore")
        err = r.stderr.decode("utf-8", errors="ignore")
        if r.returncode != 0 or "Error" in err:
            raise ADBError(f"启动用户 {user_id} 的 {package} 失败：{err.strip() or out.strip()}")
        time.sleep(delay)

    def force_stop(self, package: str, user=None):
        """强制停止游戏的所有实例（含 MuMu 应用分身）。

        2026-12-19 实测：MuMu 12 应用分身下，同一包名可同时运行在多个安卓
        用户（user 0 / user 10 / user 11），各占 ~840MB。切换账号时若只停
        默认用户，上一个账号的进程会残留 →「两个游戏并存」导致卡顿。

        关键坑（真机验证）：该 MuMu 的 `am force-stop` 命令对【分身用户】进程
        无效——`--user 10` / `--user all` 都返回成功但进程纹丝不动（PID 不变），
        只有默认 user 0 能被 force-stop 停掉。因此必须先 force-stop（停 user 0），
        再对 pidof 返回的所有残留 PID 逐个 `kill -9`，才能彻底清干净。

        `user` 参数保留向后兼容：显式指定时也走同样的「force-stop + kill 残留」，
        因为目标是彻底清进程，而非只停某一个用户。
        """
        if user is None:
            self._run(["shell", "am", "force-stop", package], timeout=6)
        else:
            self._run(["shell", "am", "force-stop", "--user", str(user), package], timeout=6)
        # 兜底：force-stop 对分身用户无效，kill -9 所有仍存活的该包名进程。
        # pidof 返回所有用户的同名进程 PID（实测可跨 user 列出），逐个强杀。
        # 2026-12-20：切号偶发两个游戏并存——kill -9 后进程退出存在时序，
        # 紧接着 start_app 时会短暂残留。这里做最多 3 轮「pidof → kill -9」，
        # 每轮确认已无残留再返回，确保切换前所有用户进程真正清空。
        import time as _time
        for attempt in range(3):
            try:
                r = self._run(["shell", "pidof", package], timeout=6)
                pids = [p for p in r.stdout.decode("utf-8", errors="ignore").split()
                        if p.isdigit()]
                if not pids:
                    break
                for pid in pids:
                    self._run(["shell", "kill", "-9", pid], timeout=6)
                _time.sleep(0.6)
            except Exception as e:
                state.log("WARN", f"force_stop 清理残留进程异常：{e}")
                break
        # 最终确认：仍有存活进程则再补一次 kill（极端时序兜底）。
        try:
            r = self._run(["shell", "pidof", package], timeout=6)
            left = [p for p in r.stdout.decode("utf-8", errors="ignore").split()
                    if p.isdigit()]
            for pid in left:
                self._run(["shell", "kill", "-9", pid], timeout=6)
        except Exception:
            pass

    def app_pids_running(self, package: str) -> list:
        """返回当前仍在运行该包的所有 PID（跨安卓用户，pidof 可列出分身进程）。"""
        try:
            r = self._run(["shell", "pidof", package], timeout=6)
            return [p for p in r.stdout.decode("utf-8", errors="ignore").split() if p.isdigit()]
        except Exception:
            return []

    def app_users_running(self, package: str) -> list:
        """返回当前仍在运行该包的安卓用户 id 列表（MuMu 应用分身）。

        `pidof` 无法区分用户，`ps -A` 的用户名字段形如 u0_a36 / u10_a36。
        用于切换账号时判断是否有上一个账号的残留进程，决定是否必须重启。
        """
        r = self._run(["shell", "ps", "-A"], timeout=10)
        text = r.stdout.decode("utf-8", errors="ignore")
        users = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[-1] != package:
                continue
            m = re.match(r"^u(\d+)_", parts[0])
            if m:
                uid = int(m.group(1))
                if uid not in users:
                    users.append(uid)
        return users

    def is_app_running(self, package: str) -> bool:
        r = self._run(["shell", "pidof", package], timeout=6)
        return bool(r.stdout.strip())

    def current_activity(self) -> str:
        r = self._run(["shell", "dumpsys", "activity", "activities"], timeout=10)
        text = r.stdout.decode("utf-8", errors="ignore")
        for line in text.splitlines():
            if "topResumedActivity" in line or "mResumedActivity" in line:
                return line.strip()
        return ""

    def is_vpn_on(self) -> bool:
        """通过 connectivity 里是否存在 VPN NetworkAgent 判断。"""
        r = self._run(["shell", "dumpsys", "connectivity"], timeout=10)
        text = r.stdout.decode("utf-8", errors="ignore")
        # 运行中的 Clash for Android 会出现 tun0 / VPN 网络
        return ("VPN" in text and ("tun0" in text or "TRANSPORT_VPN" in text))

    # ---------- 按游戏切换网络（PTCG 走代理 / 明日方舟直连） ----------
    def all_user_ids(self) -> list[int]:
        """枚举安卓用户 id（含拥有者 0 与 MuMu 分身）。失败时至少返回 0。"""
        try:
            out = self._run(["shell", "pm", "list", "users"], timeout=8).stdout
            ids = [int(x) for x in re.findall(rb"UserInfo\{(\d+):", out)]
            return ids or [0]
        except Exception:
            return [0]

    def get_all_http_proxy(self) -> dict:
        """返回 {user_id: 代理字符串}，用于前端显示真实网络状态。"""
        result = {}
        for uid in self.all_user_ids():
            try:
                r = self._run(["shell", "settings", "get", "--user", str(uid),
                               "global", "http_proxy"], timeout=6)
                val = r.stdout.decode("utf-8", "ignore").strip()
            except Exception:
                val = ""
            result[str(uid)] = val if val and val.lower() != "null" else ""
        return result

    def clear_all_http_proxy(self) -> bool:
        """清除所有安卓用户的全局 http_proxy（明日方舟直连模式核心步骤）。

        MuMu 分身的 global settings 实测不按用户隔离，只要任一用户残留
        `127.0.0.1:7890`，拥有者 0 上的明日方舟也会被强制走代理而登不上。
        因此必须遍历所有用户逐个 delete，再写 null 覆盖，最后读回校验。
        """
        ok = True
        try:
            for uid in self.all_user_ids():
                u = str(uid)
                # 直接 delete 键；MuMu 的 settings get 在未设置时返回字符串 "null"，
                # 那是「未设置」的正常表现，不要再 put "null" 写成一个假的值。
                self._run(["shell", "settings", "delete", "--user", u,
                           "global", "http_proxy"], timeout=6)
            for uid, val in self.get_all_http_proxy().items():
                if val:
                    ok = False
                    state.log("WARN", f"用户 {uid} 的 http_proxy 未清除：{val}")
            state.log("INFO" if ok else "WARN",
                      "已清除全部安卓用户的全局 http_proxy" if ok
                      else "部分用户的 http_proxy 仍未清除")
        except (ADBError, TimeoutError, OSError) as e:
            state.log("WARN", f"清除全局代理失败：{e}")
            return False
        return ok

    def remove_multiuser_vpn_rules(self) -> bool:
        """删除 ensure_multiuser_vpn_route 添加的分身 ip rule（直连模式兜底）。"""
        try:
            uid = self._run(["shell", "id", "-u"], timeout=6).stdout.strip()
            if uid != b"0":
                self._run(["root"], timeout=8)
                time.sleep(1.2)
            script = (
                "ip rule del from all iif lo uidrange 100000-199999 lookup tun0 pref 15989 2>/dev/null; "
                "ip rule del from all uidrange 100000-199999 lookup tun0 pref 15990 2>/dev/null"
            )
            self._run(["shell", script], timeout=8)
            return True
        except (ADBError, TimeoutError, OSError):
            return False

    def stop_clash_vpn(self) -> bool:
        """停止 Clash VPN（直连模式）。

        仅清 http_proxy 不够：Clash 的 TUN 会按 uidrange 接管流量，
        因此需强制停止 Clash 应用让 VPN 断开。返回是否已确认 VPN 关闭。
        """
        pkg = config.get("clash_package") or "com.github.kr328.clash"
        try:
            if self.is_app_running(pkg):
                state.log("INFO", "正在停止 Clash（直连模式）…")
                self.force_stop(pkg)
                time.sleep(1.5)
            off = not self.is_vpn_on()
            state.log("INFO" if off else "WARN",
                      "✅ Clash VPN 已断开，网络为直连" if off
                      else "⚠️ Clash VPN 仍在运行，明日方舟可能仍走代理")
            return off
        except (ADBError, TimeoutError, OSError) as e:
            state.log("WARN", f"停止 Clash VPN 失败：{e}")
            return False

    def ensure_multiuser_vpn_route(self) -> bool:
        """让 MuMu 分身（UID 100000+）的流量走 Clash 代理。

        根因：Clash for Android 的 VPN 只接管 uidrange 1-99999，分身
        （如 u10=1010036 / u11=1110036、其 gms=1010048）不在范围内，
        于是流量走 wlan0 直连、DNS 被污染成 Google 真实 IP，Google
        Play Games 的 token 请求 ERR_TIMED_OUT，游戏卡在标题页拿不到
        玩家 ID。

        经实机验证有效的解法是给每个分身用户设置系统 HTTP 代理指向
        Clash 的 mixed-port（127.0.0.1:7890），代理不依赖 UID 接管范围，
        gms 与游戏都会建立到 127.0.0.1:7890 的连接并通过认证。
        另外保留两条 ip rule 作为游戏流量的兜底（无害、幂等）。
        """
        if not self.is_vpn_on():
            return False
        proxy = "127.0.0.1:7890"
        ok = True
        try:
            # 枚举全部安卓用户（含拥有者 user0）。
            # 2026-12-21 实测：MuMu 的 `settings --user` 不隔离，写任一分身都会
            # 同时落到所有用户的同一个 global 表（put user10 → 0/10/11 全变，
            # delete user0 → 0/10/11 全空）。因此给包含 user0 在内的所有用户都
            # 写入代理，且绝不删除 user0（旧逻辑删 user0 会把小号代理一起清掉，
            # 直接导致小号登录 101-7101）。
            users_out = self._run(["shell", "pm", "list", "users"], timeout=8).stdout
            users = re.findall(rb"UserInfo\{(\d+):", users_out)
            all_users = [u.decode() for u in users] or ["0"]
            for u in all_users:
                self._run(["shell", "settings", "put", "--user", u,
                           "global", "http_proxy", proxy], timeout=8)
            # 校验：只要有一个用户成功写入即为生效（非隔离环境下实际是共享值）。
            verified = False
            for u in all_users:
                r = self._run(["shell", "settings", "get", "--user", u,
                               "global", "http_proxy"], timeout=8)
                if proxy.encode() in r.stdout:
                    verified = True
            # 保留 ip rule 兜底：不改订阅配置、幂等。需要 root，失败不影响代理结果。
            try:
                uid = self._run(["shell", "id", "-u"], timeout=6).stdout.strip()
                if uid != b"0":
                    self._run(["root"], timeout=8)
                    time.sleep(1.5)
                script = (
                    "ip rule | grep -q 'uidrange 100000-199999 lookup tun0' || { "
                    "ip rule add from all iif lo uidrange 100000-199999 lookup tun0 pref 15989; "
                    "ip rule add from all uidrange 100000-199999 lookup tun0 pref 15990; }"
                )
                self._run(["shell", script], timeout=8)
            except (ADBError, TimeoutError, OSError):
                pass
            # 2026-12-21 性能修正：不要在这里唤醒全部分身用户。
            # 每个已启动用户的 GMS 栈（gms + gms.unstable + vending）约 500MB，
            # 只有两个账号在用时却把 3 个用户全唤醒会白占 1GB+ 内存。
            # 真正切到某账号时，start_app_as_user() → ensure_user_started()
            # 会按需唤醒该用户并等其 GMS/Play Games 就绪（冷启动约 60~90s）。
            # 游戏 API（pokemon-webapi.appspot.com）会被 DNS 污染成国内 IP，
            # 若被 GEOIP,CN 判成直连就 i/o timeout → 错误码 101-8101。
            # 确保有规则让它走代理节点（订阅更新/Clash 重启后可能丢失）。
            self.ensure_game_api_route()
            # 游戏本体/资源更新（dl.google.com / gvt1.com）是大文件下载，
            # 单独分流到「🎮 游戏下载」组，避免落到通用节点导致网络错误。
            self.ensure_game_download_route()

            # 2026-12-21 用户明确：别管明日方舟，先保证 PTCG 大号小号都能登录。
            # 旧逻辑在这里 delete user0 的 http_proxy 想保护方舟直连，但实测
            # MuMu 非隔离会把 0/10/11 一起删空 → 小号必报 101-7101。
            # 故不再删除 user0；全局保留 127.0.0.1:7890，所有账号的 PTCG 都走代理。

            ok = verified
            state.log("INFO" if ok else "WARN",
                      f"已为全部 {len(all_users)} 个用户设置 Clash 代理 {proxy}"
                      "（PTCG 大号/小号均可联网）"
                      if ok else "未能确认 Clash 代理设置")
            return ok
        except (ADBError, TimeoutError, OSError) as e:
            state.log("WARN", f"配置分身代理失败：{e}")
            return False

    # 游戏服务器 API 域名与其应走的代理组。appspot.com 被 DNS 污染成国内 IP，
    # 若落入 GEOIP,CN 规则会直连超时，导致游戏错误码 101-8101。
    _GAME_API_RULE = "DOMAIN-SUFFIX,appspot.com,🚀 节点选择"
    # 游戏本体/资源更新（Google Play 的 dl.google.com 与 gvt1.com CDN）是大文件
    # 下载。若落到兜底 `MATCH → 🚀 节点选择`，会被通用节点限速/超时而报网络错误；
    # 直连又因 DNS 污染绕路而极慢。故单独分流到可切换的「🎮 游戏下载」组。
    # 注意：appspot.com 是登录 API，必须继续走代理，切勿并入下载组。
    _DOWNLOAD_GROUP = "🎮 游戏下载"
    _DOWNLOAD_RULES = (
        "DOMAIN,dl.google.com,🎮 游戏下载",
        "DOMAIN-SUFFIX,gvt1.com,🎮 游戏下载",
    )
    _DOWNLOAD_GROUP_BLOCK = (
        "  -\n"
        "    name: '🎮 游戏下载'\n"
        "    type: select\n"
        "    proxies:\n"
        "      - '香港 01'\n"
        "      - '香港 02'\n"
        "      - '香港 03'\n"
        "      - '台湾 01'\n"
        "      - '台湾 02'\n"
        "      - '日本 01'\n"
        "      - '日本 02'\n"
        "      - '新加坡 01'\n"
        "      - '新加坡 02'\n"
        "      - DIRECT\n"
        "      - '🚀 节点选择'"
    )
    _CLASH_FILES = "/data/data/com.github.kr328.clash/files"
    _CLASH_API = "http://127.0.0.1:{port}"
    _CLASH_SECRET = "C1v2bC0nn3ct5!"

    def ensure_game_api_route(self) -> bool:
        """确保 Clash 里游戏 API 域名走代理，防止重启/订阅更新后丢失规则。

        分身与主账号都用同一套 Clash 配置。pokemon-webapi.appspot.com 的
        DNS 常被污染成国内 IP，若被 `GEOIP,CN` 判成 DIRECT 就会连接超时、
        游戏报 101-8101。这里在 `GEOIP,CN` 之前插入一条 appspot.com 走
        代理组的规则；同时写入运行配置(processing)与订阅源(imported)，
        并触发一次配置重载。全部幂等，重复调用无副作用。
        """
        try:
            uid = self._run(["shell", "id", "-u"], timeout=6).stdout.strip()
            if uid != b"0":
                self._run(["root"], timeout=8)
                time.sleep(1.5)
            # 定位两份配置：运行时 processing 与订阅源 imported。
            find = (
                f"find {self._CLASH_FILES}/processing {self._CLASH_FILES}/imported "
                f"-name config.yaml -type f 2>/dev/null"
            )
            files = [line.decode("utf-8", "ignore").strip()
                     for line in self._run(["shell", find], timeout=8).stdout.splitlines()
                     if line.strip()]
            changed = False
            for f in files:
                chk = self._run(["shell", f"grep -c 'appspot.com,🚀' '{f}'"], timeout=8)
                if chk.stdout.strip() == b"0":
                    # 在 GEOIP,CN 规则前插入（必须在它之前才优先匹配）。
                    script = (
                        f"grep -q 'appspot.com' '{f}' || "
                        f"sed -i \"/GEOIP,CN/i\\  - '{self._GAME_API_RULE}'\" '{f}'"
                    )
                    self._run(["shell", script], timeout=8)
                    changed = True
            if changed:
                # 通过 adb forward + 本机 urllib 触发 Clash 重载（响应可能被断开，
                # 属正常；只求请求送达）。失败不影响已写入的规则文件。
                try:
                    import json as _json
                    import urllib.request as _url
                    port = "46019"
                    self._run(["forward", f"tcp:{port}", "tcp:46011"], timeout=8)
                    proc_cfg = f"{self._CLASH_FILES}/processing/config.yaml"
                    req = _url.Request(
                        self._CLASH_API.format(port=port) + "/configs?force=true",
                        data=_json.dumps({"path": proc_cfg}).encode("utf-8"),
                        headers={"Authorization": f"Bearer {self._CLASH_SECRET}",
                                 "Content-Type": "application/json"},
                        method="PUT")
                    try:
                        _url.urlopen(req, timeout=8)
                    except Exception:
                        pass  # Clash 重载时常直接断连，视为已送达
                except Exception:
                    pass
            state.log("INFO", "已确保游戏 API（appspot）走代理规则"
                      if files else "未找到 Clash 配置文件，跳过游戏 API 规则")
            return bool(files)
        except (ADBError, TimeoutError, OSError) as e:
            state.log("WARN", f"配置游戏 API 路由失败：{e}")
            return False

    def ensure_game_download_route(self) -> bool:
        """确保游戏更新下载域名走独立的「🎮 游戏下载」组，防订阅更新/重启丢失。

        dl.google.com 与 gvt1.com 是 Google Play 下载游戏本体/资源的 CDN，
        属大文件流量。此前无专用规则，落到兜底 `MATCH → 🚀 节点选择`，被
        通用节点限速/超时而报网络错误；关掉 Clash 直连又因 DNS 污染极慢。
        这里新增一个可在 Clash 界面自由切换节点的 select 组，并把这两条
        域名规则插在 `GEOIP,CN` 之前。appspot.com 登录规则保持不变。
        """
        import base64 as _b64
        try:
            uid = self._run(["shell", "id", "-u"], timeout=6).stdout.strip()
            if uid != b"0":
                self._run(["root"], timeout=8)
                time.sleep(1.5)
            find = (
                f"find {self._CLASH_FILES}/processing {self._CLASH_FILES}/imported "
                f"-name config.yaml -type f 2>/dev/null"
            )
            files = [line.decode("utf-8", "ignore").strip()
                     for line in self._run(["shell", find], timeout=8).stdout.splitlines()
                     if line.strip()]
            changed = False
            for f in files:
                raw = self._run(["shell", f"cat '{f}'"], timeout=8).stdout
                text = raw.decode("utf-8", errors="ignore").replace("\r", "")
                if self._DOWNLOAD_GROUP in text and all(
                        rule in text for rule in self._DOWNLOAD_RULES):
                    continue  # 组与规则齐全，幂等跳过
                lines = text.split("\n")
                if self._DOWNLOAD_GROUP not in text:
                    idx = next((i for i, ln in enumerate(lines)
                                if ln.rstrip() == "rules:"), None)
                    if idx is not None:
                        lines[idx:idx] = self._DOWNLOAD_GROUP_BLOCK.split("\n")
                for rule in self._DOWNLOAD_RULES:
                    if rule not in text:
                        idx = next((i for i, ln in enumerate(lines)
                                    if "GEOIP,CN" in ln), None)
                        if idx is not None:
                            lines[idx:idx] = [f"  - '{rule}'"]
                new_text = "\n".join(lines)
                if new_text == text:
                    continue
                # 用 base64 写回，彻底规避中文/引号在 shell 中的转义问题。
                blob = _b64.b64encode(new_text.encode("utf-8")).decode("ascii")
                self._run(["shell", f"echo {blob} | base64 -d > '{f}'"], timeout=10)
                self._run(["shell", f"chmod 600 '{f}'"], timeout=8)
                changed = True
            if changed:
                try:
                    port = "46020"
                    self._run(["forward", f"tcp:{port}", "tcp:46011"], timeout=8)
                    import json as _json
                    import urllib.request as _url
                    proc_cfg = f"{self._CLASH_FILES}/processing/config.yaml"
                    req = _url.Request(
                        self._CLASH_API.format(port=port) + "/configs?force=true",
                        data=_json.dumps({"path": proc_cfg}).encode("utf-8"),
                        headers={"Authorization": f"Bearer {self._CLASH_SECRET}",
                                 "Content-Type": "application/json"},
                        method="PUT")
                    try:
                        _url.urlopen(req, timeout=8)
                    except Exception:
                        pass  # Clash 重载常断连，视为已送达
                except Exception:
                    pass
            state.log("INFO", "已确保游戏下载域名走「🎮 游戏下载」组"
                      if files else "未找到 Clash 配置文件，跳过游戏下载分流")
            return bool(files)
        except (ADBError, TimeoutError, OSError) as e:
            state.log("WARN", f"配置游戏下载分流失败：{e}")
            return False


adb = ADB()
