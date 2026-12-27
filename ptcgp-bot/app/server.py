# -*- coding: utf-8 -*-
"""本地 HTTP 服务器：提供静态 GUI 页面 + 控制/状态 API。"""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .config import BASE_DIR, config, COMPLETION_KEYS, TEMPLATES_DIR, PACK_CATALOG
from . import config as config_module
from .state import state
from .tasks import run_all, run_single_task, run_single_account, run_current_account, switch_account, TASK_REGISTRY
from .adb import adb
from . import vision

WEB_DIR = BASE_DIR / "web"
_RUN_LOCK = threading.Lock()


def _account_from_body(body: dict):
    """从请求体解析账号：优先 index（列表下标），否则按 user_id 匹配。

    返回账号字典快照；未指定或找不到时返回 None，由调用方决定回退行为。
    """
    accounts = config.get("accounts") or []
    if not isinstance(accounts, list):
        return None
    ref = body.get("index")
    if ref is None:
        ref = body.get("user_id")
    if ref is None:
        return None
    if isinstance(ref, int) and 0 <= ref < len(accounts):
        candidate = accounts[ref]
        return dict(candidate) if isinstance(candidate, dict) else None
    try:
        target_uid = int(ref)
    except (TypeError, ValueError):
        return None
    for a in accounts:
        if isinstance(a, dict) and a.get("user_id") == target_uid:
            return dict(a)
    return None


class APIHandler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB_DIR), **kw)

    def log_message(self, fmt, *args):
        pass  # 静默 HTTP 访问日志

    def end_headers(self):
        # 所有响应（含静态 CSS/JS/HTML）都禁止缓存，避免 WebEngine 用旧文件
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/status":
            # 轮询时顺带检测步骤停留超时，生成一次性卡住提示
            try:
                state.check_step_stall(float(config.get("step_stall_alert", 120)))
            except Exception:
                pass
            return self._send_json(state.snapshot())
        if path == "/api/config":
            return self._send_json({"settings": config.data, "anchors": config.anchors})
        if path == "/api/completion":
            # 控制台「任务完成后」设置：区分长期生效与「仅当次」内存覆盖。
            return self._send_json(config.completion_status())
        if path == "/api/packs":
            return self._send_json({"packs": PACK_CATALOG})
        if path == "/api/weekly_pack":
            # 每个账号本周特别包的独立计数状态（账号 + ISO 周隔离）
            accounts = config.data.get("accounts") or []
            try:
                status = config_module.weekly_pack_status(accounts)
            except Exception:
                status = {}
            return self._send_json({"period": config_module.current_period("weekly"), "accounts": status})
        if path == "/api/network_mode":
            # 按游戏切换网络：PTCG 走 Clash 代理，明日方舟直连。
            from .network_mode import status
            try:
                return self._send_json(status())
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})
        if path == "/api/users":
            # 枚举安卓用户（MuMu 应用分身），供账号管理自动填充 user_id。
            # 页面加载时会自动调用本接口，因此绝不能在这里拉起模拟器。
            try:
                online = adb.connect_if_online()
                users = adb.list_users() if online else []
                current = adb.current_user(config.get("game_package")) if online else None
            except Exception as e:
                users, current = [], None
                state.log("WARN", f"枚举分身用户失败：{e}")
            return self._send_json({"users": users, "current_user": current,
                                    "emulator_online": bool(online)})
        if path == "/api/templates":
            return self._send_json({"templates": vision.collect_templates_info()})
        if path == "/api/screenshot":
            if state.latest_screenshot:
                return self._send_json({"data": state.latest_screenshot, "ts": state.screenshot_ts})
            return self._send_json({"data": None})
        # 静态文件
        return super().do_GET()

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}

        if path == "/api/start":
            # body 可选 {index|user_id}：指定时只跑该账号；不指定时按原逻辑跑全部/单账号。
            # 指定了账号但找不到时直接报错，绝不能悄悄回退成「跑全部」造成误操作。
            acc = _account_from_body(body)
            wants_account = body.get("index") is not None or body.get("user_id") is not None
            if wants_account and acc is None:
                return self._send_json({"ok": False, "msg": "账号不存在或索引无效"})
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务已在运行中"})
                if acc is not None:
                    name = acc.get("name") or f"账号{acc.get('user_id')}"
                    t = threading.Thread(target=run_single_account, args=(acc,),
                                         daemon=True, name="single-account")
                    msg = f"已启动账号：{name}"
                else:
                    t = threading.Thread(target=run_all, daemon=True, name="runner")
                    msg = "任务已启动"
                # 立即置运行态：任务线程还有切账号/等游戏主页等耗时前置阶段，
                # 不这样做的话这期间「停止」按钮一直是灰的，且重复点击会启动第二个线程。
                state.mark_starting()
                t.start()
            return self._send_json({"ok": True, "msg": msg})

        if path == "/api/run_current":
            # 首页「开始运行」默认入口：只运行当前前台账号（不跑全部账号）。
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务已在运行中"})
                t = threading.Thread(target=run_current_account, daemon=True, name="current-account")
                state.mark_starting()
                t.start()
            return self._send_json({"ok": True, "msg": "已启动当前账号（只运行该账号）"})

        if path == "/api/run_account":
            # body: {index: 账号列表下标} 或 {user_id: 安卓用户 ID}；只跑这一个账号。
            acc = _account_from_body(body)
            if acc is None:
                return self._send_json({"ok": False, "msg": "账号不存在或索引无效"})
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务已在运行中，请先停止"})
                t = threading.Thread(target=run_single_account, args=(acc,),
                                     daemon=True, name="single-account")
                state.mark_starting()
                t.start()
            name = acc.get("name") or f"账号{acc.get('user_id')}"
            return self._send_json({"ok": True, "msg": f"已独立启动：{name}"})

        if path == "/api/switch_account":
            # 只把游戏切到指定安卓用户，不运行任务；运行中拒绝，避免打断正在执行的任务。
            acc = _account_from_body(body)
            if acc is None:
                return self._send_json({"ok": False, "msg": "账号不存在或索引无效"})
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务运行中，不能切换账号"})
                uid = int(acc.get("user_id"))
                t = threading.Thread(target=switch_account, args=(uid,),
                                     daemon=True, name="switch-account")
                t.start()
            name = acc.get("name") or f"账号{acc.get('user_id')}"
            return self._send_json({"ok": True, "msg": f"正在切换到：{name}"})

        if path == "/api/run_task":
            key = body.get("task")
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务已在运行中，请先停止"})
                if key not in TASK_REGISTRY:
                    return self._send_json({"ok": False, "msg": "未知任务"})
                t = threading.Thread(target=run_single_task, args=(key,),
                                     daemon=True, name=f"single-{key}")
                state.mark_starting()
                t.start()
            return self._send_json({"ok": True, "msg": f"已单独启动：{TASK_REGISTRY[key][0]}"})

        if path == "/api/stop":
            state.request_stop()
            return self._send_json({"ok": True, "msg": "已请求停止"})

        if path == "/api/quit":
            # 供「一键清日常」等外部调度使用：空闲时让助手自行退出，
            # 以便以 --autorun 重新启动接管本轮任务（绝不打断正在运行的日常）。
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务运行中，不能退出"})
            from .shutdown import request_app_quit
            request_app_quit("收到外部退出请求", delay=0.2)
            return self._send_json({"ok": True, "msg": "助手即将退出"})

        if path == "/api/completion":
            # 「仅当次」只改内存，本次正常结束后自动清空；清空按钮同时清除长期设置。
            if body.get("clear"):
                config.clear_completion(include_persistent=True)
                return self._send_json({"ok": True, "msg": "任务完成后设置已清空",
                                        **config.completion_status()})
            raw = body.get("settings")
            raw = raw if isinstance(raw, dict) else {}
            settings = {k: bool(raw.get(k, False)) for k in COMPLETION_KEYS}
            if body.get("once"):
                config.set_completion_runtime(settings, once=True)
                msg = "已设为仅当次生效，本轮结束后自动清空"
            else:
                config.set_persistent_completion(settings)
                msg = "任务完成后设置已保存"
            return self._send_json({"ok": True, "msg": msg, **config.completion_status()})

        if path == "/api/config":
            settings = body.get("settings")
            anchors = body.get("anchors")
            if isinstance(settings, dict):
                config.data.update(settings)
            if isinstance(anchors, dict):
                for k, v in anchors.items():
                    if k in config.anchors and isinstance(v, dict):
                        config.anchors[k].update(v)
            config.save()
            return self._send_json({"ok": True, "msg": "配置已保存"})

        if path == "/api/task_order":
            # body: {order:[task_key,...]} 只接受注册表内合法 key，去重并补全缺失项
            order = body.get("order")
            if not isinstance(order, list):
                return self._send_json({"ok": False, "msg": "顺序格式无效"})
            seen, final = set(), []
            for k in order:
                if k in TASK_REGISTRY and k not in seen:
                    seen.add(k)
                    final.append(k)
            for k in TASK_REGISTRY:
                if k not in seen:
                    final.append(k)
            config.set("task_order", final)
            config.save()
            return self._send_json({"ok": True, "order": final, "msg": "任务顺序已保存"})

        if path == "/api/save_template":
            # body: {name, regions:[{x,y,w,h}]}  从最新截图裁剪
            return self._handle_save_template(body)

        if path == "/api/dismiss":
            # 手动处理弹窗：不受运行预算限制，独立有限循环
            from .adb import adb
            from . import vision
            from .engine import engine
            if not engine._in_game():
                return self._send_json({"ok": True, "handled": False,
                                        "msg": "前台不是游戏，未处理弹窗"})
            handled = False
            try:
                for _ in range(4):  # 硬上限，绝不死循环
                    png = adb.screenshot()
                    img = vision.decode(png)
                    if vision.looks_like_error_dialog(img):
                        # 用统一按钮定位：认证错误弹窗只有中部 OK（实测 (360,895)），
                        # 旧固定锚点 (360,890/1090) 会点空导致反复无效点击。
                        pt = vision.error_retry_point(img)
                        adb.tap(pt[0], pt[1], delay=1.5)
                        handled = True
                    elif vision.looks_like_dialog(img):
                        pt = vision.dialog_ok_point(img) or tuple(config.anchor("dialog_ok") or [360, 825])
                        adb.tap(pt[0], pt[1], delay=1.0)
                        handled = True
                    else:
                        break
                adb.screenshot()
                return self._send_json({"ok": True, "handled": handled})
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})

        if path == "/api/tap":
            from .adb import adb
            x, y = body.get("x"), body.get("y")
            if x is None or y is None:
                return self._send_json({"ok": False, "msg": "缺少坐标"})
            try:
                adb.tap(int(x), int(y), delay=0.2)
                return self._send_json({"ok": True})
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})

        if path == "/api/refresh_shot":
            from .adb import adb
            try:
                adb.screenshot()
                return self._send_json({"ok": True})
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})

        if path == "/api/launch_clash":
            from .adb import adb
            import time
            try:
                adb.start_app(config.get("clash_package"), delay=2.5)
                tap_pt = config.get("clash_start_tap") or [360, 213]
                adb.tap(tap_pt[0], tap_pt[1], delay=3)
                adb.screenshot()
                return self._send_json({"ok": True, "msg": "已启动 Clash"})
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})

        if path == "/api/set_network_mode":
            # body: {mode: "proxy"|"direct"}。切代理需启动 Clash，耗时较长，放后台线程。
            from .network_mode import set_mode
            mode = str(body.get("mode") or "direct").lower()
            if mode not in ("proxy", "direct"):
                return self._send_json({"ok": False, "msg": "未知网络模式"})
            with _RUN_LOCK:
                if state.running:
                    return self._send_json({"ok": False, "msg": "任务运行中，不能切换网络模式"})
            t = threading.Thread(target=set_mode, args=(mode,), daemon=True,
                                 name=f"network-{mode}")
            t.start()
            label = "代理模式（PTCG）" if mode == "proxy" else "直连模式（明日方舟）"
            return self._send_json({"ok": True, "msg": f"正在切换到{label}…"})

        if path == "/api/launch_game":
            from .adb import adb
            try:
                # 2026-12-21：启动前确保代理模式（分身 user 10/11 依赖 http_proxy），
                # 并用 _start_game 保持当前账号用户，避免 monkey 启动漂回 user 0。
                from .tasks import _prepare_network_for_ptcg, _start_game
                if config.get("use_clash"):
                    _prepare_network_for_ptcg()
                _start_game(delay=6)
                adb.screenshot()
                return self._send_json({"ok": True, "msg": "已启动游戏"})
            except Exception as e:
                return self._send_json({"ok": False, "msg": str(e)})

        return self._send_json({"ok": False, "msg": "未知接口"}, 404)

    def _handle_save_template(self, body):
        name = body.get("name")
        region = body.get("region")  # {x,y,w,h}
        if not name or not isinstance(region, dict):
            return self._send_json({"ok": False, "msg": "缺少 name 或 region"})
        if state.latest_screenshot:
            import base64
            data = state.latest_screenshot.split(",", 1)[1]
            png = base64.b64decode(data)
            img = vision.decode(png)
        else:
            from .adb import adb
            img = vision.decode(adb.screenshot())
        x, y = int(region.get("x", 0)), int(region.get("y", 0))
        w, h = int(region.get("w", 0)), int(region.get("h", 0))
        crop = img[y:y+h, x:x+w]
        if crop.size == 0:
            return self._send_json({"ok": False, "msg": "裁剪区域无效"})
        out = TEMPLATES_DIR / f"{name}.png"
        import cv2
        cv2.imencode(".png", crop)[1].tofile(str(out))
        return self._send_json({"ok": True, "msg": f"模板 {name}.png 已保存"})


def start_server(host=None, port=None):
    host = host or config.get("web_host")
    port = port or config.get("web_port")
    server = ThreadingHTTPServer((host, port), APIHandler)
    state.log("INFO", f"GUI 服务已启动: http://{host}:{port}")
    return server
