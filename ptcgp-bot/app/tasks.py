# -*- coding: utf-8 -*-
"""任务流：VPN 启动、免费抽卡、得卡挑战、每日奖励领取。

设计要点（两套资源体系严格分开，切勿混淆）：
- 抽卡（开封卡包）：消耗【免费卡包券】（胶囊左端粉彩虹卡包）+【彩色沙漏】
  （右侧皮卡丘沙漏，缩短开封等待）。免费抽卡任务只认免费卡包券，绝不消耗彩色沙漏：
  检测到彩色沙漏消耗弹窗立即中止（never_spend_hourglass）。
- 得卡挑战（Wonder Pick）：消耗【黄色体力】（顶部心形活力）+【黄色沙漏】
  （挑战力不足时恢复）。限量次数，体力不足且未开沙漏开关则跳过。
- 每日奖励：只领取，不做任何消耗。
- 每个任务用 try/except AbortTask 包裹，单个失败不影响其它任务。
"""
from __future__ import annotations

import re
import time

import cv2
import numpy as np

from typing import Callable

from .adb import adb, ADBError
from .config import config
from . import config as config_module
from .state import state
from .engine import engine, AbortTask, AbortAll
from .completion import apply_completion_actions, discard_completion_once, has_completion_actions
from . import vision
from . import diagnostics


# 2026-12-19 13:01 事故：自家发起的对战被 _go_home 的通用投降兜底投掉了。
# 显式标志区分「自家对战进行中」与「误入他人对战」：点「對戰！」开始前置 True，
# 确认本场完全结束（回到列表/详情/首页且不再是对战棋盘）后清除。
# _go_home / _return_to_battle_list 看到此标志时绝不投降，只等待本场自然结算。
_BATTLE_IN_MATCH = False

# 2026-12-21 切号串台事故：多账号已精确启动 user 10，但任务内的回主页兜底
# （_go_home / 得卡挑战冷启动 / 收尾保首页）用 adb.start_app() 不带 --user，
# 把游戏重启成系统默认 user 0，导致后续任务全在错误账号上执行。
# 统一记录「本轮正在操作的账号 uid」，所有游戏重启都必须经 _start_game()
# 带上 --user，杜绝重启时漂移回默认账号。
_ACTIVE_UID = None

# 2026-12-27：本轮是否出现过任务级失败（单任务抛异常被 _run_all_once 兜底捕获）。
# 多账号时 state.tasks 每个账号都会 reset，单靠 tasks 字典会漏掉前面账号的失败；
# 用独立标志累计，供 --autorun 判定整体成功/失败并决定退出码。
_RUN_HAD_FAILURE = False


def _reset_run_outcome():
    global _RUN_HAD_FAILURE
    _RUN_HAD_FAILURE = False


def _set_active_uid(uid):
    global _ACTIVE_UID
    _ACTIVE_UID = int(uid) if uid is not None else None


def _start_game(package=None, delay=8.0):
    """启动游戏；多账号上下文按 _ACTIVE_UID 精确启动，避免漂移回默认用户。

    所有「重启游戏/回主页兜底」都必须走这里，不能直接使用 adb.start_app()
    （不带 --user 的启动会落到系统默认 user 0，造成账号串台）。
    """
    pkg = package or config.get("game_package")
    if _ACTIVE_UID is not None:
        adb.start_app_as_user(pkg, _ACTIVE_UID, delay=delay)
    else:
        adb.start_app(pkg, delay=delay)


def _set_battle_in_match(on: bool):
    global _BATTLE_IN_MATCH
    _BATTLE_IN_MATCH = bool(on)


def _finish_ptcg_run(summary: str = "", ok: bool = True):
    """PTCG 任务所有结束路径的统一收口。

    2026-12-21 用户明确（别管明日方舟，先保证 PTCG 大号小号都能正常登录）：
    任务结束不再切回直连。小号（user 10/11 分身，Linux UID 100000+）不在
    Clash TUN 的 uidrange（1-99999）内，只有 http_proxy=127.0.0.1:7890 才能
    联网；直连模式会 clear_all_http_proxy → 小号登录报 101-7101。
    因此结束时保持/恢复代理模式（大号 user0 走 TUN，两者互不影响）。
    失败只告警，绝不阻断任务结束流程。
    """
    try:
        if config.get("use_clash") and config.get("network_auto_switch", True):
            from .network_mode import set_proxy, status
            st = status()
            if st["mode"] != "proxy" or not st["vpn"]:
                set_proxy()
    except Exception as e:
        _log("WARN", f"任务结束后保持代理模式失败：{e}")
    try:
        ok = bool(ok) and not _RUN_HAD_FAILURE and not state.should_stop()
    except Exception:
        ok = bool(ok)
    state.finish(summary, ok=ok)


# ---------- 工具 ----------
def _fp(png: bytes) -> str:
    return vision.frame_fingerprint(vision.decode(png))


def _log(level, msg):
    state.log(level, msg)


def _wait_template(name: str, timeout: float = 8.0, desc: str = "", threshold: float = 0.78):
    """等待某个实机模板出现，返回匹配结果 (score, center)；未出现返回 None。
    不使用无限循环，超时后由调用方决定安全跳过。"""
    # 用普通 shot() 轮询：加载页可能长时间静止，不能启用 wait_for 的卡住检测
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        m = vision.match_template(vision.decode(engine.shot()), name, threshold)
        if m:
            return m
        engine.sleep(0.4)
    return None


def _wait_ocr(*keywords: str, timeout: float = 5.0, min_score: float = 0.4):
    """等待 OCR 命中任一关键词，返回 ocr dict；超时返回 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        hit = vision.ocr_find(img, *keywords, min_score=min_score)
        if hit:
            return hit
        engine.sleep(0.3)
    return None


def _tap_template(name: str, threshold: float = 0.78, delay: float = 1.5) -> bool:
    """若模板存在则点击其中心，返回是否点击。"""
    img = vision.decode(engine.shot())
    m = vision.match_template(img, name, threshold)
    if not m:
        return False
    engine.tap(m[1][0], m[1][1], delay=delay)
    return True


# ============ 0. 启动 VPN + 游戏 ============
def _ensure_clash_vpn():
    """确保 Clash VPN 已连接（有限重试）。返回是否确认连接。"""
    _log("INFO", "检查 Clash VPN 状态…")
    vpn_on = False
    for i in range(3):  # 有限重试
        try:
            vpn_on = adb.is_vpn_on()
        except ADBError:
            vpn_on = False
        if vpn_on:
            break
        # 打开 Clash App 并点击启动卡片
        _log("INFO", f"启动 Clash（第 {i+1} 次）")
        adb.start_app(config.get("clash_package"), delay=2.5)
        time.sleep(1.0)
        tap_pt = config.get("clash_start_tap") or [360, 213]
        png = adb.screenshot()
        img = vision.decode(png)
        probe = config.get("clash_running_color_probe") or tap_pt
        color = vision.region_mean_color(img, probe[0]-25, probe[1]-25, probe[0]+25, probe[1]+25)
        if vision.is_blue(color):
            _log("INFO", "Clash 已在运行，跳过点击")
        else:
            adb.tap(tap_pt[0], tap_pt[1], delay=3.0)
        engine.sleep(3)
    if not vpn_on:
        # 最后再确认一次（VPN 建立可能延迟）
        try:
            vpn_on = adb.is_vpn_on()
        except ADBError:
            vpn_on = False
    if vpn_on:
        _log("INFO", "✅ Clash VPN 已连接")
        # MuMu 分身 UID（10036/1010036/1110036 等高位 UID）不在 Android VPN
        # 默认 uidrange 内，必须补路由，否则 Google 认证超时、游戏卡标题页。
        adb.ensure_multiuser_vpn_route()
    else:
        _log("WARN", "⚠️ 未能确认 VPN 状态，仍尝试启动游戏（可能网络异常）")
    return vpn_on


def _prepare_network_for_ptcg():
    """PTCG 任务启动前切到代理模式；失败时回退到原 Clash 流程，不阻断任务。"""
    try:
        from .network_mode import ensure_for_ptcg
        ensure_for_ptcg()
    except Exception as e:
        _log("WARN", f"自动切换代理模式失败，沿用原 Clash 流程：{e}")
        _ensure_clash_vpn()


def _game_in_foreground() -> bool:
    """判断 PTCG Pocket 是否处于前台；查询失败时不阻断流程。"""
    try:
        act = adb.current_activity()
    except ADBError:
        return True
    pkg = config.get("game_package")
    return bool(act) and bool(pkg) and pkg in act


def _wait_game_home():
    """等待启动画面结束；只对「点击画面继续」页做定点点击。

    2026-12-13：游戏更新后重启会停在上次的「社群」页，旧实现第 3 轮起盲点
    (360,900) 正好落在分送/交换入口上，反而把界面带得更乱。现在只对确认为
    启动画面的页面点击，其它页面直接返回交给调用方（_go_home）处理。
    """
    for _ in range(15):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            png = adb.screenshot()
            img = vision.decode(png)
            if _is_home_like(img):
                _log("INFO", "✅ 已进入游戏主界面")
                return
            if vision.loading_screen(img):
                # 2026-12-18：转圈过场页点任何位置都无效，只需等待它自己结束
                time.sleep(1.0)
                continue
            if _looks_like_start_screen(img):
                hero = config.anchor("home_continue_text") or [360, 900]
                adb.tap(hero[0], hero[1], delay=2.0)
                continue
            # 已进游戏但停在其它页面（社群/任务页等），不盲点
            return
        except ADBError:
            pass
        time.sleep(1.0)
    _log("WARN", "启动等待结束但未识别到主界面，交由后续导航流程处理")


def ensure_game_foreground():
    """游戏在后台或停在模拟器桌面时，把它切回前台并等待主界面。

    典型场景：PTCG Pocket 进程仍在（pidof 有值），但前台是 MuMu 桌面，
    此时截图是蓝色壁纸，纯颜色判定会把桌面误判成「网络错误弹窗」并乱点。
    """
    if _game_in_foreground():
        return
    if config.get("use_clash"):
        try:
            if not adb.is_vpn_on():
                _ensure_clash_vpn()
        except ADBError:
            pass
    _log("INFO", "游戏未在前台，启动 PTCG Pocket…")
    _start_game(delay=8)
    _wait_game_home()


def ensure_emulator_ready(label: str = "") -> bool:
    """运行流程的显式第一步：检测模拟器是否已启动并连接 ADB。

    adb.connect() 内部已含「未启动时按配置自动拉起并等待就绪」。这里额外把
    状态步骤与日志设为「检测模拟器」，让用户在界面上明确看到先做了检测这一步，
    而不是被后续的「启动 VPN / 切换账号」盖住。返回是否检测通过。
    """
    state.set_step(f"{label}检测并启动模拟器…", 3)
    _log("INFO", f"{label}第一步：检测模拟器是否已启动…")
    ok = adb.connect()
    if ok:
        _log("INFO", f"{label}✅ 模拟器已启动并连接 ADB")
        # 启动助手时不再探测模拟器，Clash 方舟直连 / Always-on VPN 的幂等
        # 校验改到此处执行（仅在模拟器就绪后）：防止订阅更新冲掉规则，
        # 只补缺失条目、不写 override.rules、不动 http_proxy 与登录路径。
        try:
            from .network_mode import ensure_ark_direct_rule, ensure_always_on_vpn
            ensure_ark_direct_rule()
            ensure_always_on_vpn()
        except Exception as e:
            _log("WARN", f"{label}Clash 规则幂等校验跳过：{e}")
    else:
        _log("ERROR", f"{label}模拟器未启动且无法自动拉起，中止运行")
    return ok


def ensure_vpn_and_game(uid=None, prechecked=False):
    """启动 Clash VPN（如开启），确认连接后启动游戏。

    uid 为 None（非分身单账号）：沿用原流程，用 monkey 启动游戏。
    uid 不为 None（多账号连续 / 单账号独立运行）：外层 _launch_account_game()
    已用 start_app_as_user 精确启动该 uid 的游戏，这里**绝不能**再用不区分
    用户的 monkey 重启——monkey 会把游戏切回系统默认用户，造成账号串台。
    只校验前台账号是否正确，不符时按 uid 兜底重启。

    prechecked=True（多账号路径）：外层 run_all_accounts 已在本轮开头检测过
    模拟器与 VPN，这里跳过重复检测，只保留前台账号校验，避免每次运行日志里
    出现两次「检测模拟器 / 检查 Clash VPN」的无效操作。
    """
    if not prechecked:
        if not ensure_emulator_ready():
            raise AbortAll("模拟器未连接，且自动启动失败，无法继续")
        state.set_step("启动 VPN 与游戏", 5)
        # PTCG 启动前统一切到代理模式（直连模式下明日方舟可用，两者互斥）。
        # use_clash=false 时尊重用户选择，保持当前网络模式不动。
        if config.get("use_clash"):
            _prepare_network_for_ptcg()

    if uid is None:
        # 2026-12-18：已在游戏首页就不重启（用户点开始时游戏常已停在首页）
        try:
            pkg = config.get("game_package")
            if _game_in_foreground() and _is_home_like(vision.decode(engine.shot())):
                _log("INFO", "游戏已在首页，沿用当前游戏，不重启")
                engine.dismiss_dialogs()
                return
        except (ADBError, TimeoutError):
            pass
        _log("INFO", "启动游戏 PTCG Pocket…")
        _start_game(delay=8)
        _wait_game_home()
    else:
        pkg = config.get("game_package")
        target = int(uid)
        real = adb.current_user(pkg)
        if real is None:
            # 游戏可能仍在加载，稍等再确认一次，避免误判后重复启动
            _wait_game_home()
            real = adb.current_user(pkg)
        if real == target:
            _log("INFO", f"前台已是目标用户 {target}，沿用已启动的游戏，不再重启")
        else:
            _log("WARN", f"前台用户 {real} 与目标 {target} 不符，按 {target} 重新启动游戏")
            adb.start_app_as_user(pkg, target, delay=8)
            _wait_game_home()
    engine.dismiss_dialogs()


def _go_home(max_taps=5):
    """回到主界面。必须用实机模板确认，不能仅凭'有底部导航'就认为已回首页。

    2026-12-13 事故：游戏更新后 back 逐级退出会直接退到模拟器桌面，桌面上的
    其它 App 还被误触打开（实测前台变成碧蓝航线），后续任务全在别的游戏里点。
    修正：**不再用 back 找首页**，不在首页就直接重启游戏（launcher 启动会回到
    主界面），并给启动留足 8 秒 + 启动画面点击等待。
    """
    # 结算页→推荐弹窗→关卡列表→加载过场可能连续出现，3 轮不足以走完，
    # 实测会把加载页误判为卡死；扩到 8 轮并让加载页单独等待。
    err_count = 0
    dialog_fp = None       # 通用弹窗护栏：同一画面连续点 OK 无变化时立即停手
    dialog_stagnant = 0
    for attempt in range(10):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            # 已在游戏前台：先确认是不是首页；弹窗/选卡页就地处理，不退出游戏
            if _game_in_foreground():
                img = vision.decode(engine.shot())
                on_wonder_page = vision.match_template(img, "wonder_ticket_button", 0.62) or \
                    vision.match_template(img, "wonder_ok_button", 0.7)
                if not on_wonder_page and _is_home_like(img):
                    if vision.home_tutorial_overlay(img):
                        # 升级后的新手引导是遮罩+气泡，底部导航被 spotlight 限制，
                        # 直接点导航会毫无反应（21:41 实机「未进入对战首页」根因）。
                        # 2026-12-19：气泡右下角关闭箭头才是有效点，旧 (360,1040)
                        # 点在气泡文字上毫无反应，导致 00:13 对战导航再次失败。
                        pt = vision.home_tutorial_close_point(img)
                        _log("INFO", f"_go_home：首页新手引导气泡，点右下箭头关闭 {pt}")
                        engine.tap(pt[0], pt[1], delay=1.2)
                        continue
                    return
                # 2026-12-18 修复：退出确认弹窗（「確定要關閉應用程式嗎？」）是白/灰
                # 双按钮胶囊，looks_like_dialog 的蓝色判据识别不了它。若不在首页就先
                # 排除它——否则后面按返回键又会触发它，形成「弹窗→取消→又按返回→
                # 又弹窗」的两次循环（用户截图 12:52:26 / 12:52:35）。
                if vision.looks_like_quit_dialog(img):
                    _log("INFO", "_go_home：检测到退出确认弹窗，点取消留在游戏（不按返回键）")
                    engine.dismiss_dialogs()
                    img = vision.decode(engine.shot())
                    if not on_wonder_page and _is_home_like(img):
                        return
                if vision.looks_like_pick_favorite_card(img):
                    boxes = vision.pick_favorite_card_boxes(img)
                    pt = boxes[len(boxes) // 2]
                    _log("INFO", f"检测到选卡页（图像识别卡背），选择一张卡牌 {pt}")
                    engine.tap(pt[0], pt[1], delay=1.8)
                else:
                    kind = _battle_kind(img)
                    if vision.battle_thanks_popup(img):
                        # 2026-12-21 实机：多人对战投降→结算页继续两次后弹出
                        # 「送出「謝謝！」嗎？…對方會收到商店券」。该窗被分类器
                        # 误判为 shop、遮住结算页，旧逻辑点中心无效反复空点到超时。
                        # 点底部 X 关闭后经加载过场回到模式选择页（底部 X 约 (360,1197)）。
                        x = tuple(config.anchor("battle_thanks_close") or [360, 1197])
                        _log("INFO", f"检测到战后「送出謝謝」弹窗，点底部 X 关闭 {list(x)}")
                        engine.tap(int(x[0]), int(x[1]), delay=1.2)
                    elif kind == vision.SCREEN_REWARD_POPUP:
                        # 2026-12-21：奖励弹窗（任務達成/獲得道具）先点 OK 关闭，
                        # 否则回首页流程把它当未知页乱点，弹窗留着挡住所有任务。
                        ok_pt = vision.reward_popup_ok(img) or \
                            tuple(config.anchor("reward_popup_ok") or [360, 825])
                        _log("INFO", f"检测到奖励弹窗（任務達成/獲得道具），点 OK {[int(ok_pt[0]), int(ok_pt[1])]}")
                        engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=1.2)
                    elif kind == vision.SCREEN_QUEST_CLAIM:
                        # 2026-12-21：任务详情确认窗（底部「達成！」）——点它领取后
                        # 会进入奖励弹窗，下一轮用上面的分支关掉，绝不点画面中心。
                        cpt = vision.quest_claim_button_point(img) or [355, 1020]
                        _log("INFO", f"检测到任务详情确认窗（達成！），点按钮领取 {[int(cpt[0]), int(cpt[1])]}")
                        engine.tap(int(cpt[0]), int(cpt[1]), delay=1.0)
                    elif kind == vision.SCREEN_ERROR:
                        # 2026-12-21：网络错误弹窗（錯誤代碼 101-7101，唯一按钮
                        # 「回到標題畫面」）。旧代码没有该分支，弹窗落入「未知页面
                        # 点画面中心」，点在弹窗外无法关闭，后续任务全在错误页执行。
                        # 正确做法：点识别出的恢复按钮回标题画面，再重新进入游戏；
                        # 绝不能按返回键（会弹退出确认）或点画面中心。
                        pt = vision.error_retry_point(img) or \
                            tuple(config.anchor("dialog_retry") or [360, 1090])
                        err_count += 1
                        # 2026-12-21：小号（user 10/11）刚被唤醒时 GMS/Play Games
                        # 尚未稳定，首次进游戏常弹 101-7101。这类错误点一次恢复
                        # 重进即可恢复，所以连续出现时先等待让 GMS 就绪再重试。
                        if err_count >= 2:
                            _log("INFO", f"网络错误弹窗连续第 {err_count} 次，等待 15 秒让网络/GMS 恢复后重试…")
                            time.sleep(15)
                        _log("INFO", f"检测到网络错误弹窗，点恢复按钮 {[int(pt[0]), int(pt[1])]}")
                        engine.tap(int(pt[0]), int(pt[1]), delay=2.5)
                        # 「回到標題畫面」会退出到标题画面，需重新点击进入游戏
                        _wait_game_home()
                        continue
                    elif kind == vision.SCREEN_MATCH_ERROR:
                        # 多人对战匹配/加载超时：游戏弹「錯誤 無法於時間內成功連線…
                        # 本次對戰視為敗戰」，点 OK 返回即可（绝不当网络错误乱点）。
                        ok = vision.ocr_find(img, "OK", min_score=0.45)
                        pt = (int(ok["cx"]), int(ok["cy"])) if ok else (360, 896)
                        _log("INFO", f"检测到多人对战连接失败弹窗，点 OK {list(pt)} 返回")
                        engine.tap(pt[0], pt[1], delay=1.8)
                    elif kind == vision.SCREEN_SURRENDER_CONFIRM:
                        cancel = config.anchor("battle_surrender_cancel") or [360, 855]
                        _log("INFO", "检测到投降确认，点取消留在游戏")
                        engine.tap(cancel[0], cancel[1], delay=1.2)
                    elif kind == vision.SCREEN_BATTLE_OVERLAY:
                        _log("INFO", "检测到对战内菜单，关闭菜单")
                        engine.dismiss_dialogs()
                    elif kind == vision.SCREEN_GIFTBOX or vision.giftbox_page(img):
                        # 礼物盒是独立模态面板，底部 X 才是关闭键；旧逻辑把它当
                        # 任务页后盲点画面中心，导致回首页失败（00:18 事故）。
                        x = config.anchor("giftbox_close") or [360, 1210]
                        _log("INFO", "检测到礼物盒面板，点底部 X 关闭")
                        engine.tap(x[0], x[1], delay=1.2)
                    elif kind == vision.SCREEN_BATTLE_SUGGESTION:
                        x = config.anchor("battle_suggestion_close") or [360, 1030]
                        _log("INFO", "检测到战后推荐牌组弹窗，点 X 关闭")
                        engine.tap(x[0], x[1], delay=1.2)
                    elif kind == vision.SCREEN_BATTLE_ACTIVE:
                        # 2026-12-19 13:01 事故：自家对战被自家投降。若当前是脚本
                        # 自己发起的对战（_BATTLE_IN_MATCH），绝不能投降——等待本场
                        # 自然结算（游戏开了自动对战会自己打完），绝不做投降/点手牌
                        # 这类破坏性动作。只有「误入他人对战」（非对战任务上下文）才
                        # 保留原投降兜底。
                        if _BATTLE_IN_MATCH:
                            _log("INFO", "自家对战进行中，等待本场自然结算（绝不投降）")
                            # 若为误点开的卡牌详情弹窗，先关闭它，否则对局无法继续。
                            if vision.battle_card_detail_popup(img):
                                pt = tuple(config.anchor("battle_card_detail_close") or [35, 600])
                                _log("INFO", "对战内卡牌详情弹窗，点左侧空白关闭（不投降）")
                                engine.tap(pt[0], pt[1], delay=1.0)
                                continue
                            try:
                                _wait_battle_result()
                            except (TimeoutError, AbortTask, ADBError):
                                pass
                            cur = vision.decode(engine.shot())
                            if vision.battle_in_progress(cur):
                                # 仍在打：只等，不点画面、不投降。
                                engine.sleep(2.0)
                            continue
                        # 对战进行中没有底部导航；走游戏内菜单→投降→确认退出，
                        # 否则旧分支会把手牌/「對戰！」当普通画面乱点，越跑越深。
                        _log("WARN", "检测到误入的对战进行中，通过菜单投降退出（避免误点手牌）")
                        menu = config.anchor("battle_menu") or [55, 1055]
                        engine.tap(menu[0], menu[1], delay=1.2)
                        img2 = vision.decode(engine.shot())
                        if (_battle_kind(img2) == vision.SCREEN_BATTLE_OVERLAY
                                or vision.ocr_find(img2, "投降", min_score=0.45)):
                            give = config.anchor("battle_surrender") or [360, 840]
                            engine.tap(give[0], give[1], delay=1.2)
                            img3 = vision.decode(engine.shot())
                            if (_battle_kind(img3) == vision.SCREEN_SURRENDER_CONFIRM
                                    or vision.ocr_find(img3, "確定要投降", "确定要投降",
                                                       "要投降", min_score=0.45)):
                                confirm = config.anchor("battle_surrender_confirm") or [360, 728]
                                engine.tap(confirm[0], confirm[1], delay=1.5)
                    elif kind == vision.SCREEN_CARD_DETAIL:
                        # 误点「查看牌組」进入单卡详情：用识别出的关闭锚点退出，
                        # 绝不能再点画面中心（会点卡牌本身，陷入死循环）。
                        back = vision.classify_screen(img).get("back_point") or \
                               config.anchor("wonder_card_detail_x") or [356, 1197]
                        _log("INFO", "检测到单卡详情/图鉴页，点关闭返回")
                        engine.tap(int(back[0]), int(back[1]), delay=1.5)
                    elif kind == vision.SCREEN_BATTLE_RESULT and \
                            not vision.battle_in_progress(img):
                        # 结算展示卡牌页底部「點擊來繼續」是浅灰字，OCR 常读不到；
                        # 固定锚点必须落在屏幕最底部的继续区，不能落在画面中心的
                        # 「查看牌組」按钮（2026-12-18 18:11 事故根因）。
                        # 护栏：对战进行中被误判结算时（21:13 事故），走上面的
                        # BATTLE_ACTIVE 投降分支，绝不在这里连点「继续」耗尽轮次。
                        pt = _battle_continue_point(img)
                        if pt is None:
                            pt = config.anchor("battle_result_continue") or [360, 1210]
                        # 安全护栏：任何 OCR 命中的 y 若落在查看牌组按钮区(0.78~0.90h)，
                        # 一律改用底部锚点，避免误点。
                        h = img.shape[0]
                        if pt and 0.78 * h <= pt[1] <= 0.90 * h:
                            pt = config.anchor("battle_result_continue") or [360, 1210]
                        _log("INFO", "检测到对战结算页，点击底部继续推进")
                        engine.tap(int(pt[0]), int(pt[1]), delay=1.5)
                    elif kind in (vision.SCREEN_PACK_SLIDE, vision.SCREEN_PACK_CARD_REVEAL,
                                  vision.SCREEN_PACK_COLLECTION, vision.SCREEN_PACK_REGISTER) \
                            or vision.pack_slide_open_page(img) \
                            or vision.pack_card_reveal_page(img) \
                            or vision.pack_collection_grid_page(img) \
                            or vision.pack_register_page(img):
                        # 2026-12-19 00:18 事故：礼物盒奖励送了个卡包，开封页被误判
                        # unknown，_go_home 连续 8 轮点画面中心无效 → 所有后续任务卡住。
                        # 该页必须横向滑动开封；复用完整开包流程（含沙漏保护）回到首页。
                        # 01:40 补充：图鉴收集进度页也纳入，走开包流程点「繼續」推进。
                        _log("INFO", "检测到开包流程页（滑动/单卡/图鉴），走开包流程回首页（不盲点中心）")
                        try:
                            _drive_pack_open()
                        except (TimeoutError, AbortTask, ADBError):
                            pass
                        continue
                    elif kind == vision.SCREEN_GACHA_PACK or \
                            vision.looks_like_weekly_pack_dialog(img):
                        # 2026-12-19 21:26 事故：抽完卡弹出「每周特别包」确认框，旧的
                        # _go_home 没有该分支，落入「未知页面点画面中心」——点在弹窗卡包
                        # 图上无效，8 轮耗尽触发重启兜底，后续任务白等 ~120 秒。
                        # 交给统一处理函数：本周未抽→OK 完整抽掉并记周期；已抽→取消跳过。
                        _log("INFO", "检测到每周特别包确认弹窗，按本账号本周状态处理（不盲点中心）")
                        try:
                            _handle_weekly_pack_popup()
                        except (TimeoutError, AbortTask, ADBError):
                            pass
                        continue
                    elif kind == vision.SCREEN_LOADING:
                        # 过场页点任何位置都无效，原地等待到页面稳定再继续；
                        # 旧逻辑把它当未知页盲点，耗尽外层轮次后误报回首页失败。
                        _log("INFO", "检测到加载过场页，原地等待（不点击）")
                        for _ in range(30):
                            engine.sleep(1.0)
                            if not vision.loading_screen(vision.decode(engine.shot())):
                                break
                    elif vision.looks_like_dialog(img):
                        # 2026-12-25 18:55 事故护栏：图鉴登录引导页等大卡面曾被本分支
                        # 误判成提示弹窗，每 2-3 秒点 (316,1138) 共 60+ 次、空转约 4 分钟，
                        # 其间 MuMu 实例崩溃。用粗量化画面指纹检测「连点无变化」，
                        # 最多点 2 次即停手留档；若 MuMu 实例已退出则直接中止整轮运行，
                        # 不再在 ADB 僵尸连接上继续执行后续任务。
                        fp = (img[::16, ::16, :3] // 24).tobytes()
                        if fp == dialog_fp:
                            dialog_stagnant += 1
                        else:
                            dialog_fp = fp
                            dialog_stagnant = 0
                        if dialog_stagnant >= 2:
                            diagnostics.snapshot_unknown("dialog_click_stuck", img,
                                                         "通用弹窗点击连续 3 次画面无变化，停止重复点击")
                            # headless 模式下 MuMuManager info 的 local 字段可能恒为 false，
                            # 因此崩溃判定必须双重确认：管理器未启动 且 ADB 真实失联。
                            if (not adb._vm_process_started()
                                    and not adb._device_online(adb.device)):
                                _log("ERROR", "MuMu 安卓实例已退出（ADB 已失联），中止整轮运行")
                                raise AbortAll("MuMu 模拟器实例已退出，已停止运行")
                            _log("WARN", "通用弹窗识别疑似误判（连点画面无变化），停止无效点击并中止回首页")
                            raise TimeoutError("未能回到主界面（弹窗误判护栏）")
                        # 每轮只点一次，外层 10 轮会重新识别；避免 dismiss_dialogs
                        # 默认 max_times=4 把一次误判放大成 4 连点。
                        engine.dismiss_dialogs(max_times=1)
                    elif kind == vision.SCREEN_BATTLE_DETAIL:
                        # 对战详情页是全屏模态，没有底部导航；点底部 X 关闭，
                        # 否则旧分支会点画面中心（落在卡牌/「對戰！」上）反复乱跳。
                        close = config.anchor("battle_close") or [360, 1210]
                        _log("INFO", "检测到对战详情页，点 X 关闭（不按返回键）")
                        engine.tap(close[0], close[1], delay=1.5)
                    elif kind in (vision.SCREEN_BATTLE_MENU, vision.SCREEN_BATTLE_LIST,
                                  vision.SCREEN_BATTLE_HOME, vision.SCREEN_DECK_LIST,
                                  vision.SCREEN_BATTLE_VERSUS, vision.SCREEN_BATTLE_MULTI):
                        # 这些页面都带底部导航；即使 OCR 短暂漏读也直接点左下主页，
                        # 不能走「未知页面点画面中心」（会误入他人的牌组 / 多人模式卡）。
                        _log("INFO", f"检测到{kind}，点左下主页图标返回")
                        engine.tap(91, 1230, delay=1.5)
                    elif kind == vision.SCREEN_THEME_COLLECTION:
                        # 2026-12-19 22:00 事故：主题收藏页退出键是底部中央圆形
                        # 返回箭头(360,1198)，不是任务页底部 X(360,1210)。旧逻辑
                        # 把它当 quest_overview 点 X 落空，还被开包网格判据误命中
                        # 空转 _drive_pack_open 120 秒。这里先于 quest 分支处理。
                        back = tuple(config.anchor("theme_collection_back") or [360, 1198])
                        _log("INFO", "检测到主题收藏页，点底部返回箭头退出")
                        engine.tap(back[0], back[1], delay=1.3)
                    elif kind == vision.SCREEN_QUEST_DETAIL:
                        # 任务详情弹窗（達成任務後開放）：底部圆形 X 关闭，
                        # 绝不能点画面中心（落在卡图上无效，2026-12-19 22:00 卡住）。
                        x = tuple(config.anchor("giftbox_close") or [360, 1210])
                        _log("INFO", "检测到任务详情弹窗，点底部 X 关闭")
                        engine.tap(x[0], x[1], delay=1.3)
                    elif kind == vision.SCREEN_QUEST_REWARD:
                        # 主题任务奖励弹窗（C2特别任务N + 奖励卡）：底部圆形 X
                        # 关闭。2026-12-19 22:10 死循环：旧判 battle_active 走投降
                        # 落空 → 与单卡详情闭环。这里先于 battle 分支处理。
                        x = tuple(config.anchor("giftbox_close") or [360, 1210])
                        _log("INFO", "检测到主题任务奖励弹窗，点底部 X 关闭（不投降）")
                        engine.tap(x[0], x[1], delay=1.3)
                    elif (kind in (vision.SCREEN_QUEST_OVERVIEW, vision.SCREEN_QUEST_SUB,
                                   vision.SCREEN_ACTIVITY)
                          or (vision.quest_tab_points(img) and not vision.has_bottom_nav(img))):
                        # 2026-12-19 00:36 事故：任务一览/高级/每日页没有游戏底部导航，
                        # 旧代码里「有底部导航且非任务页」分支被 _act_on_quest_page_loose
                        # 排除后直接落入「未知页面点画面中心」；任务卡片会被误点，
                        # 8 轮耗尽后回首页失败，后续所有任务连带跳过。
                        # 正确退出方式是底部 X（与礼物盒/活动详情同位置）。
                        # 2026-12-20 补充：活动详情页（如「銀海傳說 對戰聲援任務」）的
                        # kind 可能未被分类器覆盖，但底部任务标签栏可见、且无游戏底部导航，
                        # 这是任务页独有结构（对战/首页均不满足），据此兜底点 X，
                        # 避免落入「未知页面点中心」反复乱点直到超时。
                        x = config.anchor("giftbox_close") or [360, 1210]
                        _log("INFO", f"检测到{kind}/任务页结构，点底部 X 关闭任务页")
                        engine.tap(x[0], x[1], delay=1.2)
                    elif vision.has_bottom_nav(img) and not _act_on_quest_page_loose(img):
                        # 社群/卡包等页有游戏底部导航：点左下「主页」图标回首页。
                        # 实测图标中心 (91,1230)；任务页同位置的「«一覽」返回键要先排除。
                        engine.tap(91, 1230, delay=1.5)
                    elif _looks_like_start_screen(img):
                        # 启动/加载/标题画面：不能按返回键（会弹出「確定要關閉應用程式嗎？」
                        # 退出确认，2026-12-18 实机反复卡在这里），只点画面继续并等主界面。
                        _log("INFO", "检测到启动/加载画面，点击画面继续（不按返回键）")
                        _wait_game_home()
                    else:
                        # 2026-12-18 修复：未知中间态按返回键会弹退出确认弹窗。
                        # 游戏内几乎所有页面都能用点画面推进；这里优先点画面中心安全区
                        # （非底部导航、非返回键位置），下一轮重新判定。仅当点击后仍不在
                        # 游戏前台（真的退到桌面）才重启，绝不再主动按返回键触发退出确认。
                        _log("INFO", "未知页面，点画面中心推进（不按返回键，避免退出确认弹窗）")
                        hero = config.anchor("home_continue_text") or [360, 900]
                        engine.tap(hero[0], hero[1], delay=1.2)
                        if not _game_in_foreground():
                            _start_game(delay=8)
                            _wait_game_home()
            else:
                _log("INFO", "游戏不在前台，启动游戏回到主界面")
                _start_game(delay=8)
                _wait_game_home()
            # 重启/弹窗处理后复核
            img_end = vision.decode(engine.shot())
            if _is_home_like(img_end):
                return
        except AbortTask:
            raise
        except (ADBError, TimeoutError):
            pass
    diagnostics.snapshot_unknown("go_home_timeout", None, "多次尝试仍未能回到主界面")
    raise TimeoutError("未能回到主界面")


def _pack_catalog_item(choice: str):
    from .config import PACK_CATALOG
    for it in PACK_CATALOG:
        if it["key"] == choice:
            return it
    return None


def _chosen_home_pack(png: bytes):
    """按配置 free_pack_choice 定位首页卡包；模板找不到时用固定坐标兜底。"""
    choice = str(config.get("free_pack_choice") or "mewtwo")
    img = vision.decode(png)
    m = vision.match_template(img, f"pack_option_{choice}", threshold=0.72)
    if m:
        _log("INFO", f"已识别所选卡包：{choice}")
        return list(m[1])
    options = config.anchor("home_pack_options") or {}
    pt = options.get(choice)
    if pt:
        _log("WARN", f"未识别卡包图片，按预设坐标打开：{choice}")
        return list(pt)
    _log("WARN", f"未知卡包选项 {choice}，使用默认中间卡包")
    return list(config.anchor("home_pack_center") or [360, 720])


def _pack_unavailable(img) -> bool:
    """检测"目前無法無法獲得此擴充包"提示（扩充组历史包不可获得）。"""
    if vision.match_template(img, "pack_unavailable", threshold=0.7):
        return True
    # 备用：顶部提示框区域为浅蓝灰、无强色块，且无底部开封按钮
    return False


def _has_free_pack_ticket(img) -> bool:
    """首页券栏判定【抽卡】是否还有免费卡包券可开。

    两套资源体系严格分开（用户 2026-12-12 11:05 澄清，切勿混淆）：
    - 抽卡（开封卡包）：消耗【免费卡包券】+【彩色沙漏】。
        彩色沙漏 = 倒计时胶囊右侧「皮卡丘 + 彩色沙漏 99+」，用于缩短开封等待时间；
        免费卡包券 = 胶囊左端的粉彩虹皮卡丘卡包（券满带绿色 MAX 徽章）。
    - 得卡挑战（Wonder Pick）：消耗【黄色体力】+【黄色沙漏】，与抽卡完全无关。
        黄色体力 = 顶部心形活力；黄色沙漏 = 挑战力不足时的恢复道具。
    本函数只负责【抽卡的免费卡包券】判定，不碰得卡挑战的任何资源。

    判据细节：
    1. 右侧彩色沙漏虽是抽卡资源，但它是"付费加速"途径，常年 99+，不代表还有
       免费次数。之前误用它当"免费券"判据会导致永远判"有券"、白跑卡包详情，
       已彻底移除，右侧区域不参与本判定。
    2. 免费次数真实位置是【倒计时胶囊左端】（用户截图红框，约 x=240~350）：
       有次数时那里出现【粉彩虹色皮卡丘卡包券】（券满时带绿色 MAX 徽章）；
       次数用完后那里是空的——只剩胶囊的进度条和时钟倒计时。

    正确判据：胶囊左端红框区域存在粉彩虹卡包券图标 / 绿色 MAX 徽章 = 有次数。
    倒计时本身不否决（领过一次也会显示倒计时），但也绝不作为"有次数"依据。

    注意匹配范围限制在胶囊左端，避开右侧彩色沙漏——沙漏里同样有皮卡丘脸，
    全屏匹配 pack_ticket_icon 会被它误命中（实测无券态也能到 0.47）。
    """
    h, w = img.shape[:2]
    # 胶囊左端红框区（720x1280 基准）。仅左上到中部，避开 x>470 的彩色沙漏。
    x1, x2 = int(230 * w / 720.0), int(390 * w / 720.0)
    y1, y2 = int(688 * h / 1280.0), int(795 * h / 1280.0)
    roi = img[y1:y2, x1:x2]
    if roi.size == 0:
        return False
    # 有次数时胶囊左端会出现这两个图标之一：
    #   pack_ticket_icon      = 粉彩虹卡包 + 皮卡丘脸（+ 底部绿色 MAX 条）
    #   pack_ticket_max_badge = 绿色 MAX 徽章（券满）
    # 无券态实测两者在此区域都 <=0.47，阈值 0.66 足以区分。
    if vision.match_template(roi, "pack_ticket_icon", 0.66):
        return True
    if vision.match_template(roi, "pack_ticket_max_badge", 0.66):
        return True
    # 有券但非满（无 MAX 绿条）时只有纯卡包：用去掉绿条的卡包模板兜底。
    if vision.match_template(roi, "pack_coupon_icon", 0.66):
        return True
    return False


def _find_pack_open_button(img):
    """兼容新旧游戏版本：旧版「開封1包」和新版「開封」。返回 (相似度, 中心坐标)。

    2026-12-14：新版详情页同时有「開封10包」和「開封1包」两个蓝色按钮，
    通用的「開封」模板会把左侧 10 包按钮匹配得更像（实测 0.85 vs 右 0.74）。
    必须优先认「開封1包」，否则一键十连会消耗多张免费券/沙漏。
    """
    m = vision.match_template(img, "pack_open_one_button", threshold=0.72)
    if m:
        return m
    return vision.match_template(img, "pack_open_simple_button", threshold=0.75)


def _looks_like_pack_carousel(img) -> bool:
    """卡包 carousel 选择页：中间大卡包 + 「選擇其他擴充包 / 提供比例」，无开封按钮。

    用户 2026-12-12 实机反馈：扩充组点包后先落到这里，必须再点一下中间卡包
    才进到带「開封」按钮的详情页；只等按钮会误判「未出现开封按钮」而跳过。
    """
    if _find_pack_open_button(img):
        return False
    return bool(vision.ocr_find(img, "選擇其他擴充包", "其他充包", "選擇其他",
                                "提供比例", "提供比率", min_score=0.4))


def _find_pack_continue(img):
    """定位開封結果 / 图鉴页的「繼續」按钮：模板优先，OCR 兜底。"""
    for name, thr in (("pack_continue", 0.7), ("pack_continue_collection", 0.75)):
        m = vision.match_template(img, name, thr)
        if m:
            return list(m[1])
    hit = vision.ocr_find(img, "繼續", "继续", min_score=0.4)
    if hit:
        return [int(hit["cx"]), int(hit["cy"])]
    return None


def _is_pack_unlock_popup(img) -> bool:
    """新版「可以開封擴充包了。」提示层（居中白色胶囊 + 皮卡丘卡包图标）。

    2026-12-16 更新后点开扩充组卡包详情会先弹出该提示，遮住底部「開封」按钮；
    不关闭会导致 _wait_pack_open_button 超时误判无开封按钮而跳过。
    OCR 对「開封擴充」偶尔漏字（实测读成「可以封充包了。」），按关键词组合容错。
    """
    try:
        for it in vision.ocr_texts(img):
            if it.get("score", 0) < 0.4:
                continue
            t = str(it.get("text", "")).replace(" ", "")
            if "可以" in t and any(k in t for k in ("充包", "開封", "开封", "擴充", "扩充")):
                return True
            if any(k in t for k in ("開封擴充包", "开封扩充包", "可以封充包")):
                return True
    except Exception:
        pass
    return False


def _is_pack_power_exhausted(img) -> bool:
    """「開包力用完 / 開包沙漏」提示弹窗（开封势能耗尽，需等待恢复）。

    2026-12-18 实机：第 2 包点開封后弹出，正文「若開包力用完了…開包力恢復以前
    無法開封卡牌包…試著使用「開包沙漏」縮短等待時間吧。」，OK 按钮在 y≈0.80。
    该弹窗表示免费开封势能耗尽，应点 OK 后停止抽卡，不消耗沙漏。
    通用 looks_like_dialog 的 ROI 固定在 y 64%~76%，此弹窗 OK 在 y≈80% 会漏判，
    故用 OCR 文案定点识别（OCR 常把「開」漏读，按关键词组合容错）。
    """
    try:
        texts = []
        for it in vision.ocr_texts(img):
            if it.get("score", 0) < 0.4:
                continue
            texts.append(str(it.get("text", "")).replace(" ", ""))
        s = "".join(texts)
        if any(k in s for k in ("開包力用完", "开包力用完", "包力用完")) and \
           any(k in s for k in ("無法開封", "无法开封", "開包沙漏", "开包沙漏", "無法開", "恢复以前", "恢復以前")):
            return True
        # OCR 变体：正文分行时按单条关键词命中即可（避免遗漏）
        if "無法開封卡牌包" in s or "无法开封卡牌包" in s:
            return True
    except Exception:
        pass
    return False


def _wait_pack_open_button(timeout: float = 8.0):
    """等开封按钮出现；卡包 carousel 页要点一下中间卡包才进详情页。

    不再先调 dismiss_dialogs()：它会把 carousel 误判成普通弹窗并点掉底部按钮。
    """
    deadline = time.time() + timeout
    taps = 0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        btn = _find_pack_open_button(img)
        if btn:
            return btn
        # 新版提示层「可以開封擴充包了。」：点一下关闭后继续等开封按钮
        if _is_pack_unlock_popup(img):
            _log("INFO", "关闭「可以開封擴充包了」提示层")
            engine.tap(360, 720, delay=1.0)
            continue
        # 每周六特别包确认弹窗：点右侧 OK 去抽（不是取消）
        if vision.looks_like_weekly_pack_dialog(img):
            pt = vision.weekly_pack_ok_point(img)
            _log("INFO", "每周六特别包确认弹窗，点击 OK 去抽")
            engine.tap(pt[0], pt[1], delay=1.5)
            continue
        if _looks_like_pack_carousel(img) and taps < 3:
            _log("INFO", f"卡包选择页：点击中间卡包进入开封详情（第 {taps+1} 次）")
            engine.tap(360, 720, delay=1.5)
            taps += 1
            continue
        engine.sleep(0.4)
    return None


def _select_pack_group_tab(series: str) -> bool:
    """在扩充组选择页选中目标系列标签（OCR 文本定位，必要时滑动标签栏）。

    2026-12-16 新卡包更新后底部标签变为 特別/C系列/B系列/A系列 四个，且会
    随选中项居中滚动（选中 C 时可见 特別/C/B，选中 B 时可见 C/B/A），旧的
    固定坐标会点到错误系列；这里改为 OCR 读取底部标签文本后点击。
    """
    needles = {
        "special": ("特別", "特别"),
        "C": ("C系列", "C系"),
        "B": ("B系列", "B系"),
        "A": ("A系列", "A系"),
    }.get(series, ())
    if not needles:
        return False
    swf = config.anchor("pack_group_tabs_swipe_from") or [600, 1095]
    swt = config.anchor("pack_group_tabs_swipe_to") or [140, 1095]
    for attempt in range(6):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        target = None
        try:
            for it in vision.ocr_texts(img):
                if it.get("score", 0) < 0.35 or it.get("cy", 0) < 1000:
                    continue
                txt = str(it.get("text", "")).replace(" ", "").upper()
                if any(n.upper() in txt for n in needles):
                    target = (int(it["cx"]), int(it["cy"]))
                    break
        except Exception:
            pass
        if target:
            engine.tap(target[0], target[1], delay=1.4)
            return True
        # 目标标签不在可见区：special 在最左（向右拖出），A 在最右（向左拖出）
        if series == "special":
            engine.swipe(swt[0], swt[1], swf[0], swf[1], duration=400, delay=0.8)
        elif series == "A":
            engine.swipe(swf[0], swf[1], swt[0], swt[1], duration=400, delay=0.8)
        elif attempt % 2 == 0:
            engine.swipe(swf[0], swf[1], swt[0], swt[1], duration=400, delay=0.8)
        else:
            engine.swipe(swt[0], swt[1], swf[0], swf[1], duration=400, delay=0.8)
    return False


def _open_group_pack(item: dict) -> bool:
    """通过首页右上角图标进入扩充组，切到目标系列并点开指定包。
    返回 True 表示成功进入可开封的包详情；False 表示不可获得/失败，应安全跳过。"""
    series = item.get("series", "B")
    slot = int(item.get("slot", 0))
    _log("INFO", f"定位扩充组卡包：{item.get('name')}（{series}系列）")

    # 1) 首页卡包页右上角图标进入"選擇擴充組"（等页面标题出现，避免加载期盲点）
    entry = config.anchor("pack_group_entry") or [660, 280]
    engine.tap(entry[0], entry[1], delay=1.5)
    if not _wait_template("pack_group_title", timeout=6.0, desc="扩充组选择页"):
        engine.tap(entry[0] + 15, entry[1], delay=2.0)
        if not _wait_template("pack_group_title", timeout=6.0, desc="扩充组选择页"):
            _log("WARN", "未能打开扩充组选择页，安全跳过")
            return False

    # 2) 切换到目标系列：优先 OCR 定位可滚动标签栏，失败再用旧固定坐标兜底
    if not _select_pack_group_tab(series):
        tabs = config.anchor("pack_group_series_tabs") or {}
        tab_pt = tabs.get(series)
        if tab_pt:
            engine.tap(tab_pt[0], tab_pt[1], delay=1.5)
            engine.sleep(0.8)
        elif series == "special":
            sw = config.anchor("pack_group_tabs_swipe_from") or [600, 1095]
            sw2 = config.anchor("pack_group_tabs_swipe_to") or [140, 1095]
            engine.swipe(sw[0], sw[1], sw2[0], sw2[1], duration=400, delay=1.0)
            engine.tap(90, 1095, delay=1.2)

    # 3) 等系列列表真正切换（避免刚点标签就截图，拿到旧系列）
    confirm_tpl = {"A": "pack_a_ex", "B": "pack_b_mega", "C": "pack_c_dual",
                   "special": "pack_sp_first"}.get(series)
    if confirm_tpl:
        _wait_template(confirm_tpl, timeout=5.0, desc=f"{series}系列列表", threshold=0.58)

    # 4) 逐屏模板匹配目标封面；不再用 slot 坐标兜底（曾误点第一张卡）
    key = item["key"]
    tpl_names = [item.get("img", "").replace(".png", ""), key, f"pack_option_{key}"]
    swf = config.anchor("pack_group_list_swipe_from") or [360, 1000]
    swt = config.anchor("pack_group_list_swipe_to") or [360, 300]
    hit = None
    for screen in range(6):  # 首屏 + 最多 5 次滚动，覆盖 A 系列 16 包
        img = vision.decode(engine.shot())
        for tpl in tpl_names:
            m = vision.match_template(img, tpl, threshold=0.58)
            if m:
                hit = list(m[1]); break
        if hit:
            break
        if screen < 5:
            engine.swipe(swf[0], swf[1], swt[0], swt[1], duration=600, delay=1.2)
    if not hit:
        _log("WARN", "未在扩充组页找到目标卡包，安全跳过（未误点其它包）")
        return False
    engine.tap(hit[0], hit[1], delay=2.0)

    # 4) 详情页变体选择：同一扩充包有多种封面（如时空激斗蓝/红卡、双元融合蓝/红）
    variant = int(item.get("variant", 0) or 0)
    target_tpl = item.get("img", "").replace(".png", "")  # 如 pack_a_space_red
    if variant > 0:
        _log("INFO", f"该扩充包含多个封面，选择第 {variant+1} 种：{item.get('name')}")
        found = False
        for _ in range(3):  # 有限次数左右切换封面
            img = vision.decode(engine.shot())
            if vision.match_template(img, target_tpl, threshold=0.6) or \
               vision.match_template(img, key, threshold=0.6):
                found = True
                break
            # 详情页封面区域左右滑动切换（右滑=上一种，左滑=下一种）
            engine.swipe(500, 720, 220, 720, duration=400, delay=1.2)
        if not found:
            _log("WARN", "未能切换到目标封面变体，按当前封面继续（可能不是所选变体）")

    # 5) 详情检测：若"無法獲得此擴充包"则跳过
    img = vision.decode(engine.shot())
    if _pack_unavailable(img):
        _log("WARN", "该扩充包目前無法獲得，安全跳过（不消耗沙漏）")
        back = config.anchor("pack_group_detail_back") or [360, 1110]
        engine.tap(back[0], back[1], delay=1.0)
        return False
    return True


# ---------- 新版开包交互（实机校准 2026-12-12）----------
# 实机完整流程（点「開封」之后）：
#   1) 「點擊想開封的擴充包！」——多包选一个，右下角 ▷ 跳过
#   2) 放大单卡包，提示「橫向滑動來開封」——必须对着卡包上半部横向长划（短划不生效），
#      划开后逐张翻牌，右下角 ⏭「長按」按钮可跳过
#   3) 反复点右下角跳过 → 「開封結果」结果页（有「繼續」按钮）
#   4) 有新卡 → 「向上輕滑卡牌，即可將卡牌登錄至圖鑑中」→ 右下角 ▷ 跳过
#   5) 图鉴页（時空激鬥 84/155）——底部「繼續」→ 多次继续直到回主界面
# 注意：has_bottom_nav() 在图鉴/结果页会误判（底部有按钮），必须用「主界面」专用判据。
def _in_pack_open_flow_page(img) -> bool:
    """是否处在开包流程页（卡包详情 / 开封结果 / 图鉴 / 翻牌 / 滑动开封 / 选包）。

    2026-12-18 事故：礼物盒领奖后会落到卡包详情页，该页也带底部导航和 Lv.，
    被 `_is_home_like` 误判成主界面，于是 `_drive_giftbox_packs` 提前 break
    （日志「开包 0 包」），后续任务全在错误页面执行并卡住。这里集中做硬排除。
    """
    # 卡包详情页的「開封」按钮（首页没有）
    if _find_pack_open_button(img):
        return True
    # 2026-12-19 01:40：图鉴收集进度页（N/M + 三位编号网格）——底部卡牌网格会
    # 误命中任务按钮/假导航被判首页，这里显式纳入开包流程页，避免 _is_home_like 误判。
    if vision.pack_collection_grid_page(img):
        return True
    # 2026-12-18：滑动开封页顶部「橫向滑動來開封」是极浅灰字，OCR 读不出
    # （实测读成乱码），旧文字判据全落空。用图像特征兜底：亮绿横条 + 浅蓝背景。
    # 2026-12-19：首页结构硬排除——三卡包横幅曾因颜色兜底被误判成开封页，
    # 导致 _is_home_like 永远 False、_go_home 反复走开包/投降分支卡死。
    if not vision.home_structure_guard(img) and vision.pack_slide_open_page(img):
        return True
    if vision.pack_card_reveal_page(img):
        return True
    # 开包中间页：结果页 / 图鉴页 / 翻牌跳过三角 / 滑动开封 / 多包选择。
    # 只用开包流程独有文案，不放单字「圖鑑」——得卡挑战页也有图鉴入口，
    # 误判会让 _is_home_like 永远返回 False、_go_home 反复重启游戏。
    if vision.match_template(img, "pack_continue", 0.7) or \
       vision.match_template(img, "pack_continue_collection", 0.72) or \
       vision.match_template(img, "pack_skip_triangle", 0.65) or \
       vision.ocr_find(img, "開封結果", "开封结果",
                       "滑動來開封", "滑动来开封", "想開封", "想开封", min_score=0.4):
        return True
    return False


def _is_pack_home(img) -> bool:
    """开包流程里判断『真正回到主界面』：home_banner 模板或 Lv.+底部导航。"""
    if _in_pack_open_flow_page(img):
        return False
    if vision.match_template(img, "home_banner", threshold=0.7):
        return True
    if vision.ocr_find(img, "Lv.", "得卡挑战", "得卡挑战", "得卡挑戰", min_score=0.5) and \
       vision.has_bottom_nav(img):
        return True
    return False


def _looks_like_pack_collection(img) -> bool:
    """开包后图鉴收集进度页：N/M 计数 + 三位编号网格。

    2026-12-19 01:40：旧判据要求 not has_bottom_nav，但图鉴页底部卡牌行会误命中
    假导航 → 该判据永远 False，开包状态落 other 空转。改用 vision 层通用函数，
    不依赖 has_bottom_nav（图鉴页不可靠），对 39/131、84/155 等所有卡包通用。
    """
    return vision.pack_collection_grid_page(img)


def _pack_open_state(img):
    """识别开包流程当前画面，返回状态字符串。
    顺序很重要：先判结果/图鉴（有继续按钮），再判主界面，最后判翻牌。
    沙漏弹窗只用模板判定（颜色启发式会误命中卡包画面），逐帧保留安全网。
    """
    # 沙漏消耗弹窗：只用模板，避免颜色启发式误判卡包
    if vision.match_template(img, "hourglass_cost_prompt", 0.75):
        return "hourglass"
    # 2026-12-19 22:16 死循环根因：开包流程从图鉴登录页(register)点 ▶ 后会跳到
    # 主题收藏/任务奖励/任务详情等任务系页面。旧逻辑判 other → 点右下 (640,1210)
    # 落在「全部领取」按钮/卡图上无效 → 退回图鉴登录页 → 两者震荡 106 秒。
    # 这些页面不属于开包流程，说明开包已结束。返回 left_flow 让主循环直接退出，
    # 交由 _go_home 外层循环用各自正确的分支处理（点返回箭头 / 底部 X）。
    if vision.theme_collection_page(img) or vision.quest_detail_popup(img) \
            or vision.theme_task_reward_popup(img):
        return "left_flow"
    # 2026-12-26 实机：普通包抽完后游戏主动弹「每周特别包」确认框；旧逻辑判 other，
    # _drive_pack_open 在 in_flow=True 下空转（点右下跳过无效）直至 70 步上限，
    # 直接导致免费抽卡任务动作超限失败、特别包也没抽成。先于其它分支识别该弹窗。
    if vision.looks_like_weekly_pack_dialog(img):
        return "weekly_pack"
    # 2026-12-20 23:32 事故：胜利结算大卡页（勝利！+大卡+點擊來繼續）OCR 字段与
    # 开包单卡页重叠被误判，_drive_pack_open 在结算/关卡详情间空转 70 步才停。
    # 开包流程绝不会出现对战结算/关卡详情/对战列表/对战首页，命中即退出流程，
    # 交还外层 _go_home 用各自正确分支推进。
    try:
        if vision.battle_result_card_page(img):
            return "left_flow"
        _bk = vision.classify_screen(img).get("kind")
        if _bk in (vision.SCREEN_BATTLE_RESULT, vision.SCREEN_BATTLE_DETAIL,
                   vision.SCREEN_BATTLE_LIST, vision.SCREEN_BATTLE_HOME,
                   vision.SCREEN_BATTLE_MENU):
            return "left_flow"
    except Exception:
        pass
    # 2026-12-19 01:40：图鉴收集进度页（N/M + 三位编号网格）必须先判，
    # 否则其白色「繼續」胶囊会被下面的 pack_continue 模板/OCR 吞成 result，
    # 或被 home_structure_guard 当首页 → 开包流程空转。对所有卡包通用。
    if _looks_like_pack_collection(img):
        return "collection"
    # 结果页「開封結果」——继续按钮 pack_continue 命中（中心 y≈1210）
    if vision.match_template(img, "pack_continue", 0.82) or \
       vision.ocr_find(img, "開封結果", "開封结果", min_score=0.45):
        return "result"
    # 图鉴页兜底：专门 continue 模板（不同扩充包总数不同，如 /155 /286）
    if vision.match_template(img, "pack_continue_collection", 0.85) or \
       vision.ocr_find(img, "圖鑑", "图鉴", min_score=0.5):
        return "collection"
    # 真正主界面
    if _is_pack_home(img):
        return "home"
    # 新卡登录图鉴「向上輕滑…圖鑑」
    if vision.ocr_find(img, "向上輕滑", "登至圖", "登錄至", "圖鑑中", min_score=0.4):
        return "register"
    # 需要横向划开：「橫向滑動來開封」（含 OCR 变体）
    # 浅灰字 OCR 常读不出（2026-12-18 实测读成乱码），叠加图像特征兜底
    if vision.ocr_find(img, "滑動來開封", "滑動來", "横向滑動", "橫向滑動", min_score=0.4) \
            or vision.pack_slide_open_page(img):
        return "slide"
    # 多包选择「點擊想開封的擴充包！」（OCR 常识别成「點擎想封的充包」）
    # 不能用「充包/擴充包」——详情页「選擇其他擴充包」「使用道具立刻開封擴充包」会误命中
    if vision.ocr_find(img, "想開封", "想封", "點擎想", min_score=0.4):
        return "pick"
    # 翻牌结果/登录：右下角 ⏭ 跳过三角
    if vision.match_template(img, "pack_skip_triangle", 0.7):
        return "skip"
    # 单卡展示（HP + 图鉴字段）：右下跳过继续下一张，绝不能横划。
    if vision.pack_card_reveal_page(img):
        return "register"
    # 回到卡包详情页（带底部导航 + 又有开封按钮）= 整个开包流程已完成
    # 没新卡时结果页之后会直接回这里，而不是回主界面
    if vision.has_bottom_nav(img) and _find_pack_open_button(img):
        return "detail"
    # 2026-12-19 00:55 真机：礼物盒奖励卡包划开、走完全部动画后回到礼物盒
    # 空态（「禮物盒/没有可领取的道具/全部领取」）。旧逻辑判 other → 开包流程
    # 空转到 70 步上限才停（用户看到的「卡住」）。礼物盒 = 已回起点 = 开封完成。
    if vision.giftbox_page(img):
        return "detail"
    return "other"


_PACK_LAST_STATE = None  # 最近一次开包结束落在哪个页面（detail=卡包详情页，home=主界面）


def _drive_pack_open(max_steps: int = 70, allow_weekly: bool = True) -> bool:
    """驱动『開封』之后的整个交互直到回主界面/详情页。返回是否成功开封一张。
    每步截图识别状态，动作有上限；同一画面连续多帧不变则判定卡住并安全退出。

    allow_weekly=False 供特别包流程内部调用，避免「特别包开包中又弹特别包弹窗」递归。
    """
    global _PACK_LAST_STATE
    _PACK_LAST_STATE = None
    last_fp = None
    stagnant = 0
    skipped = 0
    swiped = 0
    held = 0
    in_flow = False   # 是否已进入开包动画（seen pick/slide/skip/result/register/collection）
    home_like_slide = 0  # 2026-12-19：首页结构却一直被判 slide 的连续帧数（语义停滞）
    for step in range(max_steps):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        png = engine.shot()
        img = vision.decode(png)
        # 2026-12-19 00:57 根因防护：若当前其实就在首页（三卡包横幅曾被颜色兜底
        # 误判成开封页），绝不能进入开包流程空划——立即当作已完成返回。
        # 01:40 补充：图鉴收集页的卡牌网格会误命中首页结构，必须排除；图鉴页是
        # 开包流程的中间态，应继续走下面的 collection 分支点「繼續」推进。
        if vision.home_structure_guard(img) and not vision.pack_collection_grid_page(img):
            _PACK_LAST_STATE = "home"
            _log("INFO", "开包入口检测到首页结构，判定无需开包，直接返回")
            return True
        # 「開包力用完」提示弹窗（OK 在 y≈0.80，通用弹窗判定会漏判）：
        # 表示免费开封势能耗尽，点 OK 关闭后安全停止，绝不消耗沙漏。
        if _is_pack_power_exhausted(img):
            _log("INFO", "检测到「開包力用完」提示，点 OK 关闭并停止抽卡（未消耗沙漏）")
            ok = vision.ocr_find(img, "OK", "Ok", "ok", min_score=0.4)
            pt = [int(ok["cx"]), int(ok["cy"])] if ok else [360, 1029]
            engine.tap(pt[0], pt[1], delay=1.2)
            return False

        st = _pack_open_state(img)

        if st == "hourglass":
            _log("WARN", "⛔ 开封过程中出现消耗沙漏提示，停止交互（未点确认）")
            return False
        if st == "weekly_pack":
            # 普通包流程中弹出「每周特别包」确认弹窗：转交专门处理（点 OK 并完成特别包开包），
            # 不再当作 unknown 空转。特别包流程自身再遇到则停止，避免递归。
            if not allow_weekly:
                _log("WARN", "特别包流程中再次出现每周特别包确认弹窗，安全停止（避免递归）")
                return False
            was_done = config_module.weekly_pack_done()
            _log("INFO", "开包流程中出现每周特别包确认弹窗，转交特别包处理")
            handled = _handle_weekly_pack_popup()
            if handled and (not was_done) and config_module.weekly_pack_done():
                _PACK_LAST_STATE = "detail"
                return True
            return False
        if st in ("home", "detail"):
            _PACK_LAST_STATE = st
            where = "主界面" if st == "home" else "卡包详情页"
            _log("INFO", f"开包交互完成（划开 {swiped} 次 / 长按 {held} 次 / 跳过 {skipped} 次），已回{where}")
            return True
        if st == "left_flow":
            # 已进入任务系页面（主题收藏/任务详情/任务奖励）：开包流程实际已结束，
            # 直接交还外层 _go_home 用对应分支退出，避免在此盲点右下角形成震荡。
            _PACK_LAST_STATE = "detail"
            _log("INFO", "开包流程已结束（转到任务系页面），交回主流程处理")
            return True

        fp = _fp(png)
        if fp == last_fp:
            stagnant += 1
        else:
            stagnant = 0
        last_fp = fp
        if stagnant >= 6:
            diagnostics.snapshot_unknown("pack_open_stagnant", img,
                                         f"开包画面连续 {stagnant} 帧无变化，状态={st}")
            _log("WARN", "开包画面连续多步无变化，安全停止（避免死循环）")
            return False

        # 2026-12-19 00:57：首页被误判 slide 时，横幅倒计时动画让帧指纹持续变化，
        # 上面的帧停滞检测失效。这里补语义停滞：页面结构像首页却长期停在 slide、
        # 且从未真正进入开包动画（无 pick/skip/result），连续多帧即中止，避免 70 步空划。
        if st == "slide" and not in_flow and vision.home_structure_guard(img):
            home_like_slide += 1
            if home_like_slide >= 4:
                diagnostics.snapshot_unknown("pack_open_home_false_slide", img,
                                             f"首页结构被误判开包页，连续 {home_like_slide} 帧，安全中止")
                _log("WARN", "检测到首页被误判为开包页，停止空划并退出")
                return True
        else:
            home_like_slide = 0

        if st in ("pick", "slide", "skip", "result", "register", "collection"):
            in_flow = True

        if st == "slide":
            # 对着卡包上半部横向长划，短划不生效（实机 duration≥1100）
            sw = config.anchor("pack_open_swipe_from") or [100, 700]
            sw2 = config.anchor("pack_open_swipe_to") or [620, 700]
            dur = int(config.anchor("pack_open_swipe_duration") or 1100)
            engine.swipe(sw[0], sw[1], sw2[0], sw2[1], duration=dur, delay=2.2)
            swiped += 1
        elif st == "pick":
            # 多包选择页：点右下角 ▷ 跳过选包动画（单三角，短按即可）
            sk = config.anchor("pack_skip_button") or [640, 1210]
            engine.tap(sk[0], sk[1], delay=1.2)
            skipped += 1
        elif st == "skip":
            # 双三角「長按」按钮：必须长按直到图标消失，短按无反应。
            # 模板中心即按钮圆心；用低频截图确认图标消失，避免按一次不够。
            m = vision.match_template(img, "pack_skip_triangle", 0.7)
            pt = list(m[1]) if m else (config.anchor("pack_skip_button") or [640, 1210])
            for _ in range(6):
                engine.long_press(pt[0], pt[1], duration=1300, delay=0.8)
                held += 1
                chk = vision.decode(engine.shot())
                if not vision.match_template(chk, "pack_skip_triangle", 0.65):
                    _log("INFO", "長按按钮已消失，继续开包流程")
                    break
            else:
                _log("WARN", "長按 6 次后按钮仍在，继续下一步观察")
        elif st == "other":
            if in_flow:
                # 过渡帧若出现「繼續」按钮，优先点它（用户 2026-12-12：有继续就点继续）
                cont = _find_pack_continue(img)
                if cont:
                    engine.tap(cont[0], cont[1], delay=1.0)
                else:
                    # 已进入开包流程的过渡帧（如结果页→下一步），点右下跳过继续推进
                    sk = config.anchor("pack_skip_button") or [640, 1210]
                    engine.tap(sk[0], sk[1], delay=0.9)
                    skipped += 1
            else:
                # 尚未确认进入开包（可能还在点開封后的加载）：绝不盲点，避免误触主页菜单
                # 自检留档：若不是短暂加载而是真的识别不出来，留一手证据（去重防刷屏）
                diagnostics.snapshot_unknown("pack_open_unknown", img,
                                             "开包状态=other 且未进入开包流程")
                engine.sleep(0.5)
        elif st == "result":
            # 有「繼續」就点繼續：模板优先，OCR 兜底，最后才用锚点
            pt = _find_pack_continue(img) or (config.anchor("pack_result_ok") or [360, 1210])
            engine.tap(pt[0], pt[1], delay=1.2)
        elif st == "register":
            sk = config.anchor("pack_skip_button") or [640, 1210]
            engine.tap(sk[0], sk[1], delay=1.2)
        elif st == "collection":
            # 图鉴收集进度页：底部中央白底胶囊「繼續」按钮。
            # 2026-12-19 01:40：优先用 pack_collection_continue 专属锚点(360,1145)，
            # 不再依赖跨页通用的 pack_skip_button(640,1210)——那个位置在收集页
            # 是卡牌网格，点了毫无反应导致空转。模板/OCR 命中时仍以识别坐标为准。
            pt = _find_pack_continue(img)
            if not pt:
                pt = config.anchor("pack_collection_continue") or [360, 1145]
            engine.tap(pt[0], pt[1], delay=1.0)
        engine.sleep(0.3)
    diagnostics.snapshot_unknown("pack_open_step_limit", img,
                                 f"开包交互达 {max_steps} 步上限，末状态={st}")
    _log("WARN", "开包交互步数达上限，安全停止")
    return False


def _handle_weekly_pack_popup() -> bool:
    """识别「有特別包開包力…要開封嗎？」确认弹窗并自动处理。

    2026-12-19 21:26 实机：另一个账号（user10）本周未抽特别包，抽完普通卡包后
    游戏主动弹出这个确认弹窗。旧链路只在 _wait_pack_open_button/dismiss_dialogs
    里点 OK，但此时抽卡任务已走到结尾、无人接管开包流程 → 弹窗反复出现，
    后续「得卡挑战」_go_home 又把它当未知页面点中心（点在卡包图上无效），
    8 轮耗尽触发重启兜底，白等约 120 秒。

    本函数统一处理：
      - 本账号本周【已抽】→ 点「取消」跳过，绝不重复消耗次数；
      - 本账号本周【未抽】→ 点 OK，走完整开包流程 _drive_pack_open()，
        成功后按「账号 + ISO 周」记录，本周不再重复。
    返回是否确实处理了一个特别包弹窗（供 _go_home 决定是否 continue）。
    """
    try:
        img = vision.decode(engine.shot())
    except (ADBError, TimeoutError):
        return False
    if not vision.looks_like_weekly_pack_dialog(img):
        return False

    if config_module.weekly_pack_done():
        # 本周已抽：点左侧「取消」，避免重复消耗（其它账号因命名空间不同不受影响）
        cancel = vision.ocr_find(img, "取消", min_score=0.4)
        pt = (int(cancel["cx"]), int(cancel["cy"])) if cancel else (200, 885)
        _log("INFO", f"每周特别包弹窗，但本账号本周（{config_module.current_period('weekly')}）"
                     f"已抽过，点「取消」跳过（不重复消耗）")
        engine.tap(pt[0], pt[1], delay=1.5)
        return True

    # 本周未抽：点 OK 去抽，完整走开包流程，成功后记录本账号本周已完成
    ok = vision.weekly_pack_ok_point(img) or (517, 887)
    _log("INFO", f"检测到每周六特别包确认弹窗（本账号本周未抽），点 OK 去抽 {ok}")
    engine.tap(ok[0], ok[1], delay=2.0)
    try:
        # 2026-12-26 实机：点 OK 后进入「特别包卡包选择页」（中间是 SP1 特別包，
        # 底部「選擇其他擴充包」），必须再点中间卡包进详情、再点「開封」才真正开始。
        # 旧实现直接 _drive_pack_open()：选择页判 other 且未进入流程 → 只留档不动作，
        # 空转到 70 步上限，特别包没抽成且不记录周期。
        btn = _wait_pack_open_button(timeout=10.0)
        if btn:
            _log("INFO", f"特别包需先点「開封」按钮 {list(btn[1])} 开始")
            engine.tap(btn[1][0], btn[1][1], delay=2.0)
            engine.sleep(1.0)
            img2 = vision.decode(engine.shot())
            if _detect_hourglass_cost(img2):
                _log("WARN", "⛔ 特别包出现消耗沙漏提示，停止且未点确认")
                engine.back()
                engine.back()
                opened_ok = False
            elif _pack_open_state(img2) == "detail":
                _log("WARN", "特别包点「開封」后仍停在详情页（可能未生效），停止并留待下次")
                opened_ok = False
            else:
                opened_ok = _drive_pack_open(allow_weekly=False)
        else:
            img_now = vision.decode(engine.shot())
            st_now = _pack_open_state(img_now)
            if st_now in ("slide", "pick", "skip", "result", "register", "collection"):
                opened_ok = _drive_pack_open(allow_weekly=False)
            else:
                diagnostics.snapshot_unknown("weekly_pack_no_open_btn", img_now,
                                             f"特别包点 OK 后未找到开封按钮（状态={st_now}）")
                _log("WARN", f"特别包点 OK 后未找到开封按钮（状态={st_now}），安全退出")
                opened_ok = False
    except (TimeoutError, AbortTask, ADBError) as e:
        _log("WARN", f"特别包开包流程异常：{e}")
        opened_ok = False
    if opened_ok:
        config_module.mark_weekly_pack_done()
        _log("INFO", f"✅ 每周特别包已开封并记录本账号本周"
                     f"（{config_module.current_period('weekly')}）已完成；"
                     f"其它账号本周仍可各抽一次")
    else:
        _log("WARN", "特别包开包流程未确认完成，暂不记录周期，下次会再尝试")
    return True


# ============ 1. 每日免费抽卡 ============
def task_free_packs():
    """每日两包免费抽卡，绝不消耗沙漏。"""
    state.task_start("task_free_packs", "开封免费卡包")
    max_times = config.get("pack_max_times", 2)
    # 新版开包交互每包约 15~25 个动作（多次跳过/继续），按次数放宽预算
    engine.begin_task(max_actions=max(80, max_times * 40))
    _log("INFO", "=== 开始：每日免费抽卡（不消耗沙漏）===")
    opened = 0
    stay_detail = False   # 上一包结束后是否停在卡包详情页

    # 每周六特别包：按「账号 + ISO 周」独立计数（每个号本周各一次，互不干扰）。
    # 若本账号本周已抽过，整段跳过；换到别的账号因命名空间不同不会被这次记录影响。
    _this_pack_weekly = ((_pack_catalog_item(str(config.get("free_pack_choice") or "mewtwo")) or {})
                         .get("group") == "weekly")
    if _this_pack_weekly and config_module.weekly_pack_done():
        _msg = (f"本账号本周（{config_module.current_period('weekly')}）特别包已抽过，"
                f"按账号独立计数，跳过（其它账号不受影响）")
        _log("INFO", _msg)
        state.task_done("task_free_packs", "skipped", _msg)
        _log("INFO", f"=== 免费抽卡结束：{_msg} ===")
        return

    # 2026-12-24 修复：旧版 for attempt in range(max_times) 把「尝试次数」当成
    # 「开包次数」，一次瞬时失败（如「未出现开封按钮」= 加载/提示层遮挡）就永久
    # 少开一包。实机 logs/run.log 19:51:22 账号0 attempt1 失败、attempt2 只开了 1 包，
    # 循环即结束， residual 1 张免费券未用。现改为按 opened 计数收尾，允许额外重试。
    max_attempts = max_times + max(2, max_times)
    for attempt in range(max_attempts):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        if opened >= max_times:
            break
        try:
            state.set_step(f"免费抽卡 {opened+1}/{max_times}（尝试 {attempt+1}/{max_attempts}）",
                           20 + opened*15)

            # 2026-12-14：新版开完一包会停在【卡包详情页】且保留开封按钮。
            # 每日两包时直接就地开下一包，不再回主页重新选扩充组/卡包。
            reuse_detail = False
            btn = None
            if attempt > 0 and stay_detail:
                img_now = vision.decode(engine.shot())
                if _pack_open_state(img_now) == "detail":
                    btn = _find_pack_open_button(img_now)
                    if btn:
                        _log("INFO", "沿用当前卡包详情页开封下一包，不回主页重选卡包")
                        reuse_detail = True
                if not reuse_detail:
                    stay_detail = False

            if not reuse_detail:
                home_ok = _go_home_checked()
                if not home_ok:
                    # 游戏刚启动 / 活动横幅切换时，首页多通道判定偶发漏判，
                    # 旧实现直接 break，导致「明明有一张免费券却说没券」。
                    # 兜底：若券栏 + 底部导航已渲染，说明实际就在主页，继续开封。
                    for _wait in range(2):
                        engine.sleep(1.5)
                        home_img = vision.decode(engine.shot())
                        if vision.has_bottom_nav(home_img) and _has_free_pack_ticket(home_img):
                            home_ok = True
                            _log("INFO", "首页判定兜底：券栏与底部导航已出现，按主页继续")
                            break
                if not home_ok:
                    _log("WARN", "未确认在主界面，跳过免费抽卡")
                    break

                # 按用户选择的卡包进入：首页当期包直接点；扩充组包走右上角图标→系列→包
                choice = str(config.get("free_pack_choice") or "mewtwo")
                item = _pack_catalog_item(choice)
                group = (item or {}).get("group", "home")

                # 抽卡只用【免费卡包券 + 彩色沙漏】，与得卡挑战的【黄色体力 + 黄色沙漏】无关。
                # 免费抽卡任务禁止消耗彩色沙漏，所以只认【免费卡包券】：
                # 判据 = 倒计时胶囊【左端】有没有粉彩虹卡包券 / 绿色 MAX 徽章。
                # 右侧皮卡丘彩色沙漏是抽卡的"付费加速"资源，不代表免费次数，不参与判定。
                home_img = vision.decode(engine.shot())
                free_now = _has_free_pack_ticket(home_img)
                if not free_now:
                    # 刚进首页时券栏/卡包图标可能尚未渲染完成（实机 19:13:14 误判无券），
                    # 延时 1.5s 复核一次，仍无券才认定次数已用完。
                    engine.sleep(1.5)
                    home_img = vision.decode(engine.shot())
                    free_now = _has_free_pack_ticket(home_img)
                    if not free_now:
                        _log("INFO", "首页券栏胶囊左端连续两次无免费卡包券（免费次数已用完），停止抽卡，不进卡包详情")
                        break
                _log("INFO", "首页券栏胶囊左端有免费卡包券（免费次数可用），继续开封")
                group_ok = True
                if group in ("group", "weekly"):
                    if group == "weekly":
                        _log("INFO", "所选为每周六免费包（最初的伙伴），非周六不可获得时会安全跳过")
                    group_ok = _open_group_pack(item)
                    if not group_ok:
                        _log("INFO", "扩充组卡包不可获得，本次跳过")
                        continue
                else:
                    pack = _chosen_home_pack(engine.shot())
                    engine.tap(pack[0], pack[1], delay=1.5)
                    engine.dismiss_dialogs()

            # 点开卡包封面 -> 出现「開封」（新版）或「開封1包」（旧版）按钮
            if not reuse_detail:
                btn = _wait_pack_open_button(timeout=10.0)
            if not btn:
                _log("WARN", "未出现开封按钮，本次跳过（未消耗沙漏，下一轮重试不扣包数）")
                try:
                    engine.dismiss_dialogs()
                except (AbortTask, ADBError):
                    pass
                continue
            engine.tap(btn[1][0], btn[1][1], delay=2.0)

            # 关键安全点：出现"要使用道具缩短等待时间"弹窗 = 需要沙漏，绝不点 OK
            engine.sleep(1.0)
            img2 = vision.decode(engine.shot())
            if _detect_hourglass_cost(img2):
                _log("WARN", "⛔ 检测到需要消耗沙漏（免费包未就绪），已跳过且未消耗沙漏")
                engine.back()
                engine.back()
                break
            if _pack_open_state(img2) == "detail":
                # 券用完后按钮可能只是没反应；再等一帧确认，绝不把空点计成开包。
                engine.sleep(1.5)
                img2 = vision.decode(engine.shot())
                if _detect_hourglass_cost(img2):
                    _log("WARN", "⛔ 检测到需要消耗沙漏（免费包未就绪），已跳过且未消耗沙漏")
                    engine.back()
                    engine.back()
                    break
                if _pack_open_state(img2) == "detail":
                    _log("WARN", "开封按钮点击后仍停在卡包详情页（免费券可能已用完），停止")
                    break

            # 新版开包交互：划开卡包 → 逐张跳过 → 结果继续 → 图鉴登录 → 回详情页/主界面
            if not _drive_pack_open():
                _log("WARN", "开包交互未完成（已停止，未额外消耗沙漏）")
                break

            stay_detail = (_PACK_LAST_STATE == "detail")
            engine.dismiss_dialogs()
            opened += 1
            _log("INFO", f"✅ 已开封第 {opened} 包（免费）"
                         f"{'，留在卡包详情页可继续开下一包' if stay_detail else ''}")

            # 每周六特别包：成功开封后记录本账号本周已完成（按账号 + ISO 周隔离）。
            # 切换账号因命名空间不同各自独立；跨周周期标识变化自动重置。
            if _this_pack_weekly:
                config_module.mark_weekly_pack_done()
                _log("INFO", f"已记录本账号本周（{config_module.current_period('weekly')}）"
                             f"特别包已开封；其它账号本周仍可各抽一次")
                break   # 每周特别包每账号仅一次，开完即止

        except (AbortTask, TimeoutError) as e:
            _log("WARN", f"免费抽卡第 {attempt+1} 次未完成：{e}")
            try:
                engine.dismiss_dialogs()
                _go_home()
            except (AbortTask, ADBError):
                pass
            break

    # 2026-12-19 21:26 实机：抽完普通卡包后游戏会主动弹「每周特别包」确认框，
    # 若本账号本周未抽则自动点 OK 抽掉并记录；这里在收尾前统一处理一次，
    # 避免弹窗残留到后续任务（得卡挑战 _go_home 会把它当未知页卡死）。
    # 仅在「免费抽卡任务实际跑过」时检查；若前面整段跳过（本周 weekly 包已抽），
    # 弹窗也不该出现，无需处理。
    try:
        if vision.looks_like_weekly_pack_dialog(vision.decode(engine.shot())):
            _handle_weekly_pack_popup()
    except (ADBError, TimeoutError):
        pass

    msg = f"完成，开封 {opened} 包免费卡包" if opened else "无可用免费包或失败，已跳过（未消耗沙漏）"
    state.task_done("task_free_packs", "success" if opened else "skipped", msg)
    _log("INFO", f"=== 免费抽卡结束：{msg} ===")


def _detect_hourglass_cost(img) -> bool:
    """【抽卡专用】检测"要使用道具缩短开封等待时间"弹窗——即需消耗彩色沙漏。

    彩色沙漏属于抽卡资源，与得卡挑战的黄色沙漏无关。免费抽卡任务命中即中止，
    绝不点确认消耗彩色沙漏。实机模板优先，命中即判定需要沙漏。
    """
    if vision.match_template(img, "hourglass_cost_prompt", threshold=0.75):
        return True
    # 备用：底部青蓝 OK 按钮 + 多个彩色沙漏图标（避免把普通弹窗误判）
    import cv2, numpy as np
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    yellow = cv2.inRange(hsv, np.array([20, 140, 150]), np.array([40, 255, 255]))
    blue = cv2.inRange(hsv, np.array([85, 100, 140]), np.array([115, 255, 255]))
    h, w = img.shape[:2]
    blue_bottom = blue[int(h*0.78):int(h*0.92), int(w*0.45):int(w*0.85)]
    return cv2_count(yellow) > 1200 and cv2_count(blue_bottom) > 2500


def cv2_count(mask) -> int:
    import cv2
    return int(cv2.countNonZero(mask))


def _is_pack_animating(img) -> bool:
    """判断是否在开包动画（画面色彩单一/接近纯色）。"""
    return vision.is_loading_spinner(img) or float(img.std()) < 10


def _wonder_owned_high_policy() -> str:
    """「已拥有(数量>0)的高星卡」处理策略，供扫描评分/选卡/沙漏门禁共用。

    skip   = 只挑未获得卡；已拥有的机会一律不碰（只想补图鉴的人）
    backup = 未获得优先；已拥有高星仅作为备选（默认，兼容旧配置）
    want   = 高星优先；已拥有高星也主动挑战（想凑卡组/重复高星的人）

    兼容旧字段：未配置新策略时，wonder_prefer_unowned=False 视为 want。
    """
    v = str(config.get("wonder_owned_high_policy", "") or "").strip().lower()
    if v in ("skip", "backup", "want"):
        return v
    return "backup" if config.get("wonder_prefer_unowned", True) else "want"


def _wonder_offer_score(policy, best_unowned, cost_tier, rank_best, is_high, rank_len):
    """返回 (排序分数, 星级分)。三档策略只改变「未获得 vs 高星」谁优先。"""
    rarity_tier = max(cost_tier, rank_best / max(1, rank_len) * 2)
    if policy == "want":
        # 想要已拥有高星：高星/星级为主，未获得只作同档加分
        score = (1 if is_high else 0, rarity_tier, 1 if best_unowned else 0)
    else:
        # 默认/只挑未获得：未获得优先，已拥有高星只作备选
        score = (1 if best_unowned else 0, rarity_tier, 1 if is_high else 0)
    return score, rarity_tier


def _choose_wonder_slot(img, slot_count: int):
    """选卡策略：
    1. 优先持有数量 0 的未获得卡（多张时按稀有度优先级排序）
    2. 其次按稀有度优先级选高稀有度卡
    3. 都没有且开启随机回退时随机选一张
    4. 否则回退到配置的下标

    返回 (index, chosen_rarity, is_high_rarity, is_unowned)
    """
    import random
    slots = list(range(max(slot_count, 0)))
    unowned = [i for i in vision.wonder_unowned_slots(img) if i < slot_count]
    rarities = vision.wonder_card_rarities(img)
    priority = [str(k) for k in (config.get("wonder_rarity_priority") or [])
                if k != "random"]

    def rank(i):
        r = rarities[i] if i < len(rarities) else "unknown"
        return priority.index(r) if r in priority else len(priority)

    policy = _wonder_owned_high_policy()
    if policy == "skip" and not unowned:
        _log("INFO", "按设置「只挑未获得卡」，本组无未获得卡，放弃该机会")
        return -1, "", False, False

    if policy == "want":
        # 高星优先：即使已拥有也主动选；同星级时未获得排前面
        high = [i for i in slots if i < len(rarities) and rarities[i] in vision.HIGH_RARITY_KEYS]
        if high:
            high.sort(key=lambda i: (rank(i), 0 if i in unowned else 1))
            idx = high[0]
            _log("INFO", f"高星优先（含已拥有）：选第 {idx+1} 张（{rarities[idx]}，"
                         f"未获得={idx in unowned}）")
            return idx, rarities[idx], True, idx in unowned

    if unowned:
        unowned.sort(key=rank)
        idx = unowned[0]
        rar = rarities[idx] if idx < len(rarities) else "unknown"
        _log("INFO", f"发现 {len(unowned)} 张未获得卡，优先选第 {idx+1} 张（稀有度 {rar}）")
        return idx, rar, rar in vision.HIGH_RARITY_KEYS, True

    high = [i for i in slots if i < len(rarities) and rarities[i] in vision.HIGH_RARITY_KEYS]
    if high:
        high.sort(key=rank)
        idx = high[0]
        _log("INFO", f"选高稀有度卡：第 {idx+1} 张（{rarities[idx]}）")
        return idx, rarities[idx], True, False

    # 体力够但无数量0卡且无高稀有度卡：按「是否抽普通卡」开关决定，关闭则放弃
    if not config.get("wonder_random_fallback", True):
        _log("INFO", "无数量0卡且无高稀有度卡，按设置不抽普通卡")
        return -1, "", False, False
    idx = random.randint(0, slot_count - 1)
    rar = rarities[idx] if idx < len(rarities) else "unknown"
    _log("INFO", f"无 0 卡且无高稀有度卡，按设置仍抽一张（随机第 {idx+1} 张 {rar}）")
    return idx, rar, False, False

    idx = config.get("wonder_pick_pick_index")
    idx = random.randint(0, slot_count - 1) if idx is None else int(idx)
    idx %= max(slot_count, 1)
    rar = rarities[idx] if idx < len(rarities) else "unknown"
    return idx, rar, rar in vision.HIGH_RARITY_KEYS, False


# ============ 得卡挑战「结果流程」状态机（2026-12-12 用户6张截图实测）============
def _wonder_back_cards_visible(img) -> bool:
    """视觉兜底：背面卡选牌页有 5 张深蓝色精灵球卡背（屏幕中上部），
    且无底部导航、无得卡列表票券按钮。用于 OCR 漏字时识别 pick_back 页。"""
    import cv2, numpy as np
    h, w = img.shape[:2]
    if vision.has_bottom_nav(img) or vision.match_template(img, "wonder_ticket_button", 0.62):
        return False
    # 卡背主体区 y=230..1000, x=40..680，深蓝(高B低R)像素占比
    roi = img[int(230*h/1280):int(1000*h/1280), int(40*w/720):int(680*w/720)]
    if roi.size == 0:
        return False
    b, g, r = roi[:, :, 0].astype(int), roi[:, :, 1].astype(int), roi[:, :, 2].astype(int)
    dark_blue = ((b > 90) & (b > r + 40) & (b > g + 20) & (r < 110))
    return float(dark_blue.mean()) > 0.12


def _wonder_collection_grid(img) -> bool:
    """图鉴目录页：大量 3 位卡片编号 + "X/总数"进度（如 86/155）。
    与抽卡图鉴不同，得卡图鉴底部有返回条会被 has_bottom_nav 误判，故单独判定。"""
    import re
    texts = [t.get("text", "").strip() for t in vision.ocr_texts(img) if t.get("score", 0) >= 0.4]
    nums3 = [t for t in texts if re.fullmatch(r"\d{3}", t)]
    has_progress = any(re.fullmatch(r"\d+/\d+", t) for t in texts)
    return has_progress and len(nums3) >= 5


def _wonder_result_state(img) -> str:
    """识别点 OK 之后各结果页。顺序：沙漏弹窗 > 感谢 > GET > 背面选牌 > 图鉴 > 列表。

    用户实机流程：确认页OK → (能量不足弹"消耗沙漏"提示) → 5张背面卡随机排布选1
    → GET! 卡牌展示 → 点下方继续 → (新卡则进图鉴页右下跳过) → 感谢确认页点"谢谢！"
    → 感谢完成页点X → 回到列表。
    """
    # 选牌页优先用图像识别（5 张蓝卡背），无 OCR 开销，避免加载后长时间判不出
    if vision.looks_like_pick_favorite_card(img):
        return "pick_back"
    # 挑战力恢复弹窗（「全部恢復所需的時間 / 恢復至1挑戰力」）
    if vision.wonder_restore_dialog(img):
        return "restore"
    # 恢复成功提示「力量恢復了！」——点 OK 后进入选牌页
    if vision.wonder_restored_dialog(img):
        return "restored"
    # 消耗道具确认弹窗（「確定要消耗以下道具 來進行得卡挑戰嗎？」）
    if vision.ocr_find(img, "確定要消耗", "确定要消耗", "以下道具", min_score=0.45):
        return "consume"
    # 消耗沙漏确认弹窗
    if vision.match_template(img, "hourglass_cost_prompt", 0.72):
        return "hourglass"
    # 感谢页（先确认页后有"要送出"，完成页只有"谢谢"）——必须在 GET 之前判，
    # 因为感谢页背景也残留卡牌
    if vision.ocr_find(img, "要送出", "送出「", "送出「謝", "送出「谢", min_score=0.42):
        return "thanks_confirm"
    if (vision.ocr_find(img, "謝謝！", "谢谢！", "謝謝!", "谢！", "謝!", "谢!", min_score=0.42)
            or vision.wonder_thanks_done_page(img)) and \
       not vision.match_template(img, "wonder_ticket_button", 0.62) and \
       not vision.ocr_find(img, "要送出", "送出「", min_score=0.42):
        return "thanks_done"
    # GET!/挑戰結果页统一特征「點擊來繼續」：先命中它，避免再逐个 OCR 拖慢
    if vision.wonder_click_continue_page(img):
        return "get"
    # 挑战结果页（5张卡获得概率结果，顶部"挑戰結果"+"點擊來繼續"）
    if vision.ocr_find(img, "挑戰結果", "挑戟结果", "挑战结果", min_score=0.4):
        return "challenge_result"
    # GET! 卡牌展示页
    if vision.ocr_find(img, "GET!", "GET！", "GET", min_score=0.5):
        return "get"
    # 新卡登录/图鉴页（与抽卡一致）——必须放在 pick_back 视觉兜底【之前】：
    # 该页有一张正面彩色卡，会被深蓝特征误判成背面卡选牌页而卡死。
    if vision.match_template(img, "pack_continue_collection", 0.8) or \
       vision.ocr_find(img, "向上輕滑", "向上轻滑", "登至圖", "登至图", "登錄至", "登录至",
                       "圖鑑中", "图鉴中", "圖鑑", "图鉴", min_score=0.4) or \
       _looks_like_pack_collection(img) or _wonder_collection_grid(img):
        return "collection"
    # 背面卡选牌页："選1張喜歡的卡牌吧"——图像识别 5 张蓝色卡背最可靠
    # （OCR 常漏字成"1张喜的卡牌吧"，且恢复体力后页面加载慢会短暂读不到文字）。
    if vision.looks_like_pick_favorite_card(img):
        return "pick_back"
    if vision.ocr_find(img, "選1張", "選1张", "喜歡的卡牌", "喜欢的卡牌", "喜歡的卡吧",
                       "喜的卡牌", "喜的卡吧", "张喜", "張喜歡", min_score=0.4):
        return "pick_back"
    # 视觉兜底：5张深蓝卡背（精灵球）+ 顶部提示条，无底部导航、无票券按钮
    if _wonder_back_cards_visible(img):
        return "pick_back"
    # 确认页（选卡页，有 OK + 剩余游玩次数）——还没点 OK
    if vision.wonder_confirm_panel(img) == "ok" or \
       vision.ocr_find(img, "剩餘遊玩次數", "剩餘玩次數", "剩余游玩次数", min_score=0.45):
        return "confirm"
    # 确认页但挑战力不足（右下按钮变成「恢復」+ 红字提示）
    if vision.wonder_confirm_panel(img) == "insufficient":
        return "insufficient"
    return "other"


def _drive_wonder_result(max_steps: int = 40, use_hourglass: bool = False,
                         max_hourglass: int = 2, allow_hourglass: bool = False) -> dict:
    """驱动点 OK 之后的整个结果流程直到回到得卡列表。

    allow_hourglass：本次机会是否「有未抽到的卡」（用户 2026-12-12 定义：
    只有这种情况才允许体力不足时消耗黄色沙漏），由调用方判定后传入。
    返回 {"ok": bool, "hourglass_used": int, "reason": str}。
    每步识别画面状态并点击对应按钮；同一画面连续多帧无变化则安全退出（防死循环）。
    """
    hourglass_used = 0
    last_fp = None
    stagnant = 0
    unknown = 0
    seen_get = False
    pick_tries = 0
    cont_tries = 0
    # 体力一旦在确认面板点了 OK 就已扣除，站在选牌页/结果页意味着「已消费」。
    # 此后任何体力相关的退出（点 X 关闭弹窗）都会把已消耗的体力白白丢掉，
    # 所以 committed 之后禁止走任何体力中止分支（用户 2026-12-12 明确要求）。
    committed = False
    hg_guard = 0
    confirm_hg = config.anchor("wonder_hourglass_confirm") or [520, 900]
    for step in range(max_steps):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        png = engine.shot()
        img = vision.decode(png)
        st = _wonder_result_state(img)
        if st in ("pick_back", "get", "challenge_result", "collection",
                  "thanks_confirm", "thanks_done"):
            committed = True      # 已扣体力，进入选牌/结果流程

        fp = _fp(png)
        stagnant = stagnant + 1 if fp == last_fp else 0
        last_fp = fp
        if st != "other":
            unknown = 0
        if stagnant >= 6:
            # 保存卡住画面供实机诊断（诊断用，不影响功能）
            try:
                import cv2 as _cv2
                _cv2.imwrite(str(config.LOGS_DIR / "wonder_stuck.png"), img)
            except Exception:
                pass
            ocr_now = [t.get("text", "") for t in vision.ocr_texts(img) if t.get("score", 0) >= 0.35]
            _log("WARN", f"得卡结果页连续 {stagnant} 帧无变化，安全停止；画面OCR={ocr_now[:8]}")
            return {"ok": seen_get, "hourglass_used": hourglass_used,
                    "reason": "画面卡住", "committed": committed}

        if st == "restored":
            # 体力恢复成功提示「力量恢復了！」→ 点 OK 继续进选牌页
            _log("INFO", "「力量恢復了！」提示，点击 OK 继续")
            ok = config.anchor("wonder_restored_ok") or [360, 1040]
            engine.tap(int(ok[0]), int(ok[1]), delay=1.5)
        elif st == "hourglass":
            if committed:
                # 已扣体力：绝不能点 X（会取消选牌/丢弃已消耗的体力），只等画面推进
                hg_guard += 1
                _log("WARN", f"已扣体力后出现沙漏提示（第 {hg_guard} 次），忽略并等待画面推进")
                engine.sleep(0.8)
                continue
            # 体力不足弹窗（用户 2026-12-12 定义）：仅当开启沙漏开关 &&
            # 本次机会「有未抽到的卡(数量0)」&& 未达上限才确认。
            if use_hourglass and allow_hourglass and hourglass_used < max_hourglass:
                _log("INFO", f"体力不足但本次有未抽到的卡，按设置消耗黄色沙漏（{hourglass_used+1}/{max_hourglass}）")
                engine.tap(confirm_hg[0], confirm_hg[1], delay=2.0)
                hourglass_used += 1
            else:
                _log("WARN", "体力不足弹窗：不满足沙漏条件（未开启 / 无未抽到的卡 / 已到上限），点X退出本次")
                engine.tap(360, 1210, delay=1.0)
                return {"ok": False, "hourglass_used": hourglass_used,
                        "reason": "体力不足", "committed": committed}
        elif st == "pick_back":
            # 5张背面卡随机排布，用户要求一到这页就立刻随机选一张（背面无信息）。
            # 首次点击可能被入场动画吞掉，下一轮再点另一张即可，绝不空等。
            import random
            boxes = vision.pick_favorite_card_boxes(img)
            slots = boxes if boxes else (config.anchor("wonder_pick_back_card_slots") or
                                         [[150, 490], [360, 490]])
            pt = random.choice(slots)
            pick_tries += 1
            _log("INFO", f"背面卡随机选 {tuple(pt)}（第 {pick_tries} 次）")
            engine.tap(int(pt[0]), int(pt[1]), delay=1.0)
        elif st in ("get", "challenge_result"):
            # 用户要求：直接点卡片下方非卡牌的空白处；连续两次没反应再点底部文字兜底
            seen_get = True
            cont_tries += 1
            cont = config.anchor("wonder_continue_blank") or [360, 1020]
            if cont_tries > 2:
                cont = config.anchor("wonder_get_continue") or [360, 1210]
            engine.tap(int(cont[0]), int(cont[1]), delay=1.3)
        elif st == "collection":
            # 两种图鉴页：
            #  a) 新卡登录页（"向上輕滑…登至圖鑑"）：右下 ⏭ 跳过
            #  b) 图鉴目录页（大量编号+X/总数，底部"繼續"）：点繼續
            cm = vision.match_template(img, "pack_continue_collection", 0.75) or \
                 vision.match_template(img, "pack_continue", 0.7)
            if cm:
                engine.tap(cm[1][0], cm[1][1], delay=1.4)
            elif _wonder_collection_grid(img) or vision.ocr_find(img, "繼續", "继续", min_score=0.5):
                cont = config.anchor("pack_collection_continue") or [360, 1145]
                engine.tap(cont[0], cont[1], delay=1.4)
            else:
                sk = config.anchor("wonder_collection_skip") or [654, 1210]
                engine.tap(sk[0], sk[1], delay=1.4)
        elif st == "thanks_confirm":
            btn = config.anchor("wonder_thanks_button") or [360, 1030]
            engine.tap(btn[0], btn[1], delay=1.6)
        elif st == "thanks_done":
            x = config.anchor("wonder_thanks_x") or [360, 1200]
            engine.tap(x[0], x[1], delay=1.8)
            _log("INFO", "得卡结果流程完整结束（已送出谢谢）")
            return {"ok": True, "hourglass_used": hourglass_used,
                    "reason": "完成", "committed": committed}
        elif st == "confirm":
            # 还在确认页（OK 没生效）：再点一次 OK
            ok = config.anchor("wonder_confirm_ok") or [504, 1090]
            engine.tap(ok[0], ok[1], delay=2.0)
        elif st == "consume":
            # 「確定要消耗以下道具 來進行得卡挑戰嗎？」→ OK
            cok = config.anchor("wonder_consumable_ok") or [519, 1023]
            engine.tap(cok[0], cok[1], delay=2.4)
        elif st == "insufficient":
            if committed:
                # 已扣体力后不可能再回到「挑战力不足」的确认面板；真出现就等待，绝不退出
                _log("WARN", "已扣体力后仍读到挑战力不足面板，等待画面推进（不退出）")
                engine.sleep(0.8)
                continue
            # 确认面板挑战力不足（没恢复）：退出，不消耗任何资源
            _log("WARN", "确认面板挑战力不足，退出本次")
            engine.tap(360, 1210, delay=1.2)
            return {"ok": False, "hourglass_used": hourglass_used,
                    "reason": "挑战力不足", "committed": committed}
        elif st == "other":
            # 注意：绝不能盲点屏幕下方——得卡列表页底部就是导航栏，
            # 盲点会把界面带到「社群」页（实测踩过），后续全部识别失败。
            if _wonder_list_visible(img) or vision.wonder_countdown_capsules(img):
                _log("INFO", "已回到得卡列表，结果流程结束")
                return {"ok": seen_get, "hourglass_used": hourglass_used,
                        "reason": "完成" if seen_get else "回到列表", "committed": committed}
            unknown += 1
            # 已扣体力时多等一会（选牌/结果页加载慢），别轻易放弃
            if unknown >= (8 if committed else 4):
                diagnostics.snapshot_unknown("wonder_result_unknown", img,
                                             f"连续 {unknown} 帧无法识别得卡结果页")
                ocr_now = [t.get("text", "") for t in vision.ocr_texts(img) if t.get("score", 0) >= 0.35]
                _log("WARN", f"连续 {unknown} 帧无法识别得卡结果页，安全停止；画面OCR={ocr_now[:8]}")
                return {"ok": seen_get, "hourglass_used": hourglass_used,
                        "reason": "无法识别页面", "committed": committed}
            engine.sleep(0.6)
        engine.sleep(0.25)
    diagnostics.snapshot_unknown("wonder_step_limit", None, "得卡结果流程步数达上限")
    _log("WARN", "得卡结果流程步数达上限，安全停止")
    return {"ok": seen_get, "hourglass_used": hourglass_used,
            "reason": "步数上限", "committed": committed}


def _wonder_rank_map() -> dict:
    priority = [str(k) for k in (config.get("wonder_rarity_priority") or [])]
    return {k: len(priority) - i for i, k in enumerate(priority)}


def _wonder_list_visible(img) -> bool:
    """当前画面是否为得卡挑战列表（有票券+数字按钮，或标题文字）。

    注意：选卡页同时含 wonder_ticket_button 和 wonder_ok_button，
    必须先用 OK 按钮排除选卡页，否则会把选卡页误当列表页导致滑动无效。
    """
    if vision.match_template(img, "wonder_ok_button", threshold=0.7):
        return False
    if vision.match_template(img, "wonder_ticket_button", threshold=0.62):
        return True
    return bool(vision.ocr_find(img, "得卡挑战", "得卡挑戰", "得卡挑载"))


def _wonder_frame_loaded(img) -> bool:
    """卡片区是否已渲染出真实卡面（排除骨架屏/加载中）。

    2026-12-14：回顶过程中游戏会短暂显示灰蓝骨架占位，此时连续帧完全相同，
    旧判定会误以为「已经到顶」，后续图像比对自然找不到目标组。
    """
    if img is None or img.size == 0:
        return False
    h, w = img.shape[:2]
    roi = img[int(380 * h / 1280):int(920 * h / 1280),
              int(40 * w / 720):int(680 * w / 720)]
    if roi.size == 0:
        return False
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    return float((hsv[:, :, 1] > 60).mean()) > 0.10


_WONDER_SIG_THRESHOLD = 0.92   # 同组颜色特征相似度阈值（实测同组≈1.0，异组≤0.82）
# 扫描开始时记录的首组指纹：回顶时用它复核，避免仅凭「连续两帧相似」把中途卡住
# 误判成已到顶（2026-12-14：该误判导致后续三组候选都定位失败，白白耗时 1 分钟）。
_WONDER_TOP_SIG = None


def _match_similarity_focus() -> float:
    """定位阶段的匹配阈值：回顶后落点有轻微偏移，同组相似度略低于 1.0，
    但仍明显高于异组(≤0.82)。取 0.90 兼顾容错与不误选。"""
    return float(config.get("wonder_match_focus", 0.90))


def _wonder_anchor_y() -> float:
    """「完整一组居中」时该组倒计时胶囊的中心 y（实机标定 232）。"""
    a = config.anchor("wonder_align_capsule_y") or [360, 232]
    return float(a[1])


def _wonder_tol() -> float:
    return float(config.get("wonder_align_tol", 24))


def _wonder_pitch() -> float:
    return float(config.get("wonder_group_pitch", 773))


# 卡片区(胶囊+135 ~ 胶囊+700)必须整体落在列表可视区内才算「完整可见」：
# 上沿 ≥150（顶部工具栏下）、下沿 ≤1058（底部导航上）→ 胶囊 y ∈ [15, 358]
_WONDER_CAP_MIN, _WONDER_CAP_MAX = 15.0, 358.0


def _wonder_full_cap(img, lo: float = _WONDER_CAP_MIN, hi: float = _WONDER_CAP_MAX):
    """返回「完整可见」的组里最接近屏幕中央的那个胶囊 y；没有则 None。

    lo/hi 为胶囊 y 的允许区间（默认对应卡片区完整可见）。胶囊是该组顶部倒计时，
    位置固定、OCR 稳定；被顶部工具栏遮住时（组与组之间）会检测不到，此时调用方
    应改用指纹追踪。
    """
    caps = vision.wonder_countdown_capsules(img)
    if not caps:
        return None
    full = [y for y in caps if lo <= y <= hi]
    if not full:
        return None
    ty = _wonder_anchor_y()
    return min(full, key=lambda y: abs(y - ty))


def _wonder_shift_boxes(boxes, dy: int):
    return [[b[0], b[1] + dy, b[2], b[3] + dy] for b in boxes]


def _wonder_read_group(img, cap_y: float):
    """按该组在屏幕上的【实际位置】读取 5 张卡的稀有度 / 未获得 / 消耗。

    与旧实现的关键差别：不再假设组一定停在标定位置，而是用该组实测位置
    (cap_y) 把所有锚点整体平移，因此任何滚动落点都能准确读到这一组。
    """
    shift = int(round(cap_y - _wonder_anchor_y()))
    slots = [[c[0], c[1] + shift] for c in (config.anchor("wonder_list_card_slots") or [])]
    boxes = [[cx - 90, cy - 126, cx + 90, cy + 126] for cx, cy in slots[:5]]
    rarities = vision.wonder_card_rarity_by_border(img, boxes) if boxes else []
    count_tags = _wonder_shift_boxes(config.anchor("wonder_list_count_tags") or [], shift)
    unowned = [i for i in vision.wonder_unowned_slots(img, count_tags) if i < len(rarities)]
    cost = vision.wonder_offer_cost(img, y_logical=963 + shift)
    return rarities, unowned, cost


_WONDER_PROBE_THR = 0.82   # 单张卡插画子模板命中阈值（实测同卡 0.9+，不同卡 <0.7）


def _wonder_probes(patch, cap_y: float):
    """从该组指纹里切出前 3 张卡的插画区，作为「防相似组误判」的子模板。

    整组指纹在模糊降采样后，不同组的最高相似度仍有 0.87；只用整组分数可能
    把「长得像的另一组」当成目标。用单卡插画子模板复核（>=2/3 命中）可排除。
    """
    if patch is None or patch.size == 0:
        return []
    ox, oy = 40.0, cap_y + vision.WONDER_GRID_TOP_OFF
    out = []
    for cx, cy in (config.anchor("wonder_list_card_slots") or [])[:3]:
        x1, x2 = int(cx - 70 - ox), int(cx + 70 - ox)
        y1, y2 = int(cy - 108 - oy), int(cy + 16 - oy)
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(patch.shape[1], x2), min(patch.shape[0], y2)
        if x2 - x1 >= 60 and y2 - y1 >= 60:
            out.append(patch[y1:y2, x1:x2].copy())
    return out


def _wonder_verify_probes(img, probes, cap_est: float, win: int = 120):
    """在预计位置附近逐张复核插画子模板，返回 (是否同一组, 最高分)。"""
    if not probes:
        return True, 0.0
    h = img.shape[0]
    sy = h / 1280.0
    y1 = int(max(0.0, cap_est - win) * sy)
    y2 = int(min(1280.0, cap_est + vision.WONDER_GRID_BOT_OFF + 90) * sy)
    roi = img[y1:y2]
    hit, best = 0, 0.0
    for pr in probes:
        if pr.shape[0] >= roi.shape[0] or pr.shape[1] >= roi.shape[1]:
            continue
        try:
            res = cv2.matchTemplate(roi, pr, cv2.TM_CCOEFF_NORMED)
        except cv2.error:
            continue
        _, mx, _, _ = cv2.minMaxLoc(res)
        best = max(best, float(mx))
        if mx >= _WONDER_PROBE_THR:
            hit += 1
    return hit >= max(2, len(probes) - 1), best


def _wonder_patch_of(img, cap_y: float):
    return vision.wonder_patch_small(vision.wonder_group_patch(img, cap_y))


def _wonder_patch_dup(img, small, recorded) -> bool:
    """这张指纹是否与已记录组重复（同一组被连续看到）。

    用整屏模板匹配而非逐像素相似度：卡面相同则匹配度 0.93+，不同组仅 ~0.55。
    """
    if small is None:
        return True
    for p in recorded:
        score, _ = vision.wonder_patch_locate(img, p)
        if score >= 0.93:
            return True
    return False


def _wonder_track_next(img, recorded):
    """用【上一组指纹】在整屏找到它的位置，推出「下一组」的胶囊 y。

    卡片滚动后上一组会被顶栏遮住胶囊（胶囊法失效），但它的卡面仍在屏幕上方
    可见，用模板匹配能精确得到它的 y，加一个组间距就是下一组的 y。
    返回 (下一组胶囊 y, 追踪到的上组胶囊 y) 或 (None, None)。
    """
    pitch = _wonder_pitch()
    for p in reversed(recorded[-2:]):
        score, grid_top = vision.wonder_patch_locate(img, p)
        if score >= 0.92 and grid_top is not None:
            cap_prev = grid_top - vision.WONDER_GRID_TOP_OFF
            return cap_prev + pitch, cap_prev
    return None, None


_WONDER_STEP_PX = 700    # 每次翻页的手指位移：列表按页吸附，大步翻页才会「换一组」
_WONDER_SETTLE_WAIT = 9  # 稳定帧最多等几轮(×0.25s)：松手后吸附动画约 0.6s


def _wonder_page_frame(img=None):
    """等画面完全停稳（吸附动画结束）后返回该帧。

    实机：松手后列表还会被吸附到页边界（最多移动约 250px），必须等它停稳再识别，
    否则测到的位置是「飞行中」的假位置——这正是之前选错卡/漏组的直接原因。
    """
    if img is None:
        img = vision.decode(engine.shot())
    img, _waited, stable = vision.wait_stable_frame(
        engine.shot, vision.wonder_card_region_sig,
        max_wait=_WONDER_SETTLE_WAIT, interval=0.25, need=2)
    if img is None:
        img = vision.decode(engine.shot())
    return img


def _wonder_page(img, step: int = _WONDER_STEP_PX):
    """翻一页（列表按页吸附），返回停稳后的帧。

    step 由调用方按「上一页实测落点偏差」自适应调整：列表每次吸附的位移略小于
    组间距(773)，若一直用固定步长，落点会逐页累积偏移直到该组不再完整可见。
    """
    step = int(max(380, min(900, step)))
    start_y = 980
    engine.swipe(360, start_y, 360, start_y - step, duration=520, delay=0.2)
    return _wonder_page_frame()


def _wonder_next_step(cap: float) -> int:
    """按当前落点偏差算出下一页的步长，使落点回到「整组居中」。"""
    return int(max(380, min(900, _WONDER_STEP_PX + (cap - _wonder_anchor_y()))))


def _scan_wonder_offers(max_screens: int = None) -> list:
    """扫描得卡挑战列表里的全部机会（只滑动，不点开卡片、不消耗活力）。

    2026-12-12 第四次重写（按用户反馈「划动距离/次数不靠谱」）：
      1) 出现「已结束」立即停止扫描——用户确认其后所有机会都是已结束；
      2) 每次只翻一页并等【吸附动画停稳】后再识别，识别的是「卡片区完整可见」
         的那一组（屏幕中央一组），不再靠固定划动距离去凑位置；
      3) 组的身份用【卡面图像指纹（模糊降采样）+ 单卡插画子模板】判定，
         彻底不用屏号/划动次数；胶囊 OCR 只用来提供该组当前屏幕位置。
    """
    if max_screens is None:
        max_screens = max(4, int(config.get("wonder_scan_screens", 30)))
    rank = _wonder_rank_map()
    policy = _wonder_owned_high_policy()
    skip_ended = bool(config.get("wonder_skip_ended", True))
    _log("INFO", f"得卡筛选策略：{ {'skip':'只挑未获得','backup':'未获得优先·已拥有高星备选','want':'高星优先·已拥有也想要'}[policy] }")

    global _WONDER_TOP_SIG
    offers = []
    recorded = []
    idle = 0
    try:
        _enter_wonder_list(force_top=True)
    except (TimeoutError, ADBError):
        pass
    img = _wonder_page_frame()
    if _wonder_frame_loaded(img):
        _WONDER_TOP_SIG = vision.wonder_card_region_sig(img)

    for screen in range(max_screens):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        state.set_step(f"扫描得卡机会（第 {screen + 1} 页）", 57)

        # 该页「完整可见、最接近屏幕中央」的那一组
        cap = _wonder_full_cap(img)
        mode = "胶囊"
        if cap is None and recorded:
            # 胶囊被工具栏遮住：用上一组指纹的实测位置推算下一组
            nxt, prev = _wonder_track_next(img, recorded)
            if prev is not None and _WONDER_CAP_MIN <= nxt <= _WONDER_CAP_MAX:
                cap, mode = nxt, "指纹追踪"
        if cap is None:
            # 已结束的机会没有倒计时（胶囊），永远无法按胶囊定位——必须靠红色浮层判定。
            # 用户确认「出现已结束之后都是已结束」，故此时直接停止扫描。
            if skip_ended and vision.wonder_ended_banner(img):
                _log("INFO", f"第 {len(offers) + 1} 组为「已结束」机会（无倒计时），"
                             f"其后均为已结束，停止扫描")
                break
            idle += 1
            _log("DEBUG", f"第 {screen + 1} 页未找到完整可见的机会组（连续 {idle} 次）")
            if idle >= 3:
                _log("INFO", "连续多页无法识别完整机会组，停止扫描")
                break
            img = _wonder_page(img)
            continue

        band = (max(0, cap - 60), min(1280.0, cap + vision.WONDER_GRID_BOT_OFF))
        if skip_ended and vision.wonder_ended_banner(img, band=band):
            _log("INFO", f"第 {len(offers) + 1} 组出现「已结束」机会，其后均为已结束，停止扫描")
            break

        patch = vision.wonder_group_patch(img, cap)
        small = vision.wonder_patch_small(patch)
        if small is None:
            idle += 1
            if idle >= 3:
                _log("INFO", "无法裁出该组卡面，停止扫描")
                break
            img = _wonder_page(img)
            continue

        if _wonder_patch_dup(img, small, recorded[-2:]):
            idle += 1
            _log("DEBUG", f"第 {screen + 1} 页仍是已记录的组（未翻页 {idle} 次，{mode}）")
            if idle >= 3:
                _log("INFO", "连续多页画面未前进，判定列表已到底，停止扫描")
                break
            img = _wonder_page(img)
            continue
        idle = 0

        rarities, unowned, cost = _wonder_read_group(img, cap)
        best_idx, best_unowned = 0, False
        if unowned:
            best_idx = min(unowned, key=lambda i: -rank.get(rarities[i] if i < len(rarities) else "unknown", 0))
            best_unowned = True
        elif rarities:
            best_idx = max(range(len(rarities)), key=lambda i: rank.get(rarities[i], 0))
        best_rarity = rarities[best_idx] if best_idx < len(rarities) else "unknown"
        if policy == "skip" and not best_unowned:
            _log("DEBUG", f"第 {len(offers) + 1} 组最高卡已拥有，按「只挑未获得」跳过")
            recorded.append(small)  # 仍要记账，避免下一页重复识别同一组
            img = _wonder_page(img, _wonder_next_step(cap))
            continue
        # 体力数字是稀有度的可靠代理（用户2026-12-12实测）：
        #   1=1钻 / 2=最高2钻(普通,非高星) / 3=1星或4钻ex / 4=2星
        # 用它做高星判据，比卡面图像识别(仅87%)可靠。
        cost_tier = {4: 2, 3: 1, 2: 0, 1: 0}.get(int(cost), -1)  # 2=2星,1=1星/ex,0=普通,-1=未知
        is_high_cost = cost_tier >= 1
        # 高星判定：体力数字优先，图像识别兜底
        is_high = is_high_cost or best_rarity in vision.HIGH_RARITY_KEYS
        # 用户 2026-12-12 重定义 wonder_random_fallback：
        # 体力够但本组【既无数量0的卡、也无高稀有度卡】时是否抽一次。
        # 关闭则整组跳过（纯普通卡不值得消耗体力）；体力不足由确认面板另行处理。
        if (not best_unowned) and (not is_high) and not config.get("wonder_random_fallback", True):
            _log("DEBUG", f"第 {len(offers) + 1} 组无数量0卡且无高稀有度卡，按设置不抽普通卡")
            recorded.append(small)  # 记账防重复
            img = _wonder_page(img, _wonder_next_step(cap))
            continue
        # 星级分：体力数字给主分（可靠），图像稀有度给辅分
        score, rarity_tier = _wonder_offer_score(
            policy, best_unowned, cost_tier, rank.get(best_rarity, 0), is_high, len(rank))
        is_owned_high = bool(is_high and not best_unowned)

        offers.append({
            "idx": best_idx, "rarity": best_rarity,
            "is_high": is_high,
            "is_owned_high": is_owned_high,
            "cost_tier": cost_tier,
            "is_unowned": best_unowned, "score": score,
            "screen": screen, "cap_y": cap, "cost": cost,
            "patch": small,                      # 图像指纹（模糊降采样）：整屏定位用
            "probes": _wonder_probes(patch, cap), # 单卡插画子模板：防相似组误判
            "orb": vision.wonder_group_orb(img),
            "rar_seq": tuple(rarities),
        })
        recorded.append(small)
        _log("INFO", f"得卡第 {len(offers)} 组机会：卡{best_idx + 1} {best_rarity}，"
                     f"未获得={best_unowned}，消耗={cost if cost > 0 else '未知'}，"
                     f"稀有度序列={rarities}（位置 {cap:.0f}/{mode}）")

        img = _wonder_page(img, _wonder_next_step(cap))

    _log("INFO", f"得卡列表共识别 {len(offers)} 个机会（全程未点开任何卡）")
    return offers


def _enter_wonder_list(force_top: bool = False):
    """从任意页面回到得卡挑战列表。

    force_top=False（默认）：若已在列表页则直接返回，避免重复进列表误触翻页。
    force_top=True：强制从主页重新进入，保证停在列表【顶部】——扫描后定位目标组时必须。
    """
    entry = config.anchor("home_wonder_entry") or [190, 875]
    wonder_words = ("得卡挑战", "得卡挑戰", "得卡挑载", "得卡挑戟")
    # force_top 快速路径：若当前已在列表页（哪怕停在底部），直接连续下滑回顶，
    # 避免走 _go_home()——实机该路径在"已结束"浮层/列表页偶发"未能回到主界面"。
    if force_top:
        try:
            img0 = vision.decode(engine.shot())
            # 2026-12-14：旧实现见到「已結束」浮层就放弃快速回顶，走 _go_home()
            # 时又被浮层挡住 → 冷启动游戏 + 重进列表，实测多花约 3 分钟。
            # 「已結束」是单张卡片的浮层，滑动不会影响它；只要在列表页就先滑到顶。
            if _wonder_list_visible(img0):
                prev = None
                stall = 0
                for _ in range(40):  # 有限循环：最多 40 次下滑到顶
                    frame = vision.decode(engine.shot())
                    _wait = 0
                    while not _wonder_frame_loaded(frame) and _wait < 6:
                        engine.sleep(0.5)
                        frame = vision.decode(engine.shot())
                        _wait += 1
                    cur = vision.wonder_card_region_sig(frame)
                    same = prev is not None and \
                        vision.sig_similarity(cur, prev) >= _WONDER_SIG_THRESHOLD
                    stall = stall + 1 if same else 0
                    # 首组指纹是扫描开始时记录的，用它复核「连续两帧不动」是不是真到顶；
                    # 中途某次滑动被吞掉也会出现两帧相似，此时必须继续滑。
                    at_top = _WONDER_TOP_SIG is not None and \
                        vision.sig_similarity(cur, _WONDER_TOP_SIG) >= _WONDER_SIG_THRESHOLD
                    if (at_top and stall >= 1) or stall >= 3:
                        break
                    prev = cur
                    engine.swipe(360, 480, 360, 900, duration=450, delay=0.3)
                if _wonder_list_visible(vision.decode(engine.shot())):
                    return
        except (TimeoutError, ADBError):
            pass
        # 快速路径失败：清掉可能存在的「已结束」浮层再走标准路径
        try:
            if vision.wonder_ended_banner(vision.decode(engine.shot())):
                engine.tap(360, 1210, delay=0.8)
        except (TimeoutError, ADBError):
            pass
    for attempt in range(3):
        if not force_top:
            try:
                img0 = vision.decode(engine.shot())
                if _wonder_list_visible(img0):
                    return
                # 若停在选卡页/结果页，先点 X 退出（back 实测无效；adb 直连绕过预算）
                if vision.match_template(img0, "wonder_ok_button", threshold=0.7):
                    adb.tap(360, 1210, delay=1.0)
            except Exception:
                pass
        # 回主页：常规 _go_home 失败时，用重启游戏兜底（"已结束"浮层覆盖时
        # 模板全失效，只有 cold start 能100%回到干净主界面）。adb 直连不耗动作预算。
        try:
            _go_home()
        except (TimeoutError, ADBError):
            _log("WARN", "常规回主页失败，重启游戏兜底回到主界面")
            adb.force_stop(config.get("game_package"), user="all")
            _start_game(delay=10)
            engine.sleep(2.0)
        engine.sleep(2.5)   # 首页切换动画未结束时点入口会被吞掉
        engine.tap(entry[0], entry[1], delay=4.0)
        # 2026-12-14：冷启动后骨架屏加载可能超过固定 3.5s，轮询最多 8s，
        # 避免把「还在加载」误判成「没进列表」而白白重进一次。
        img = None
        for _poll in range(8):
            img = vision.decode(engine.shot())
            if _wonder_list_visible(img):
                break
            engine.sleep(1.0)
        # 必须用「真列表页」判定：弹窗页也有票券按钮 + "得卡挑战"字样，单纯这两个会误判
        if _wonder_list_visible(img):
            return
        # 若误入选卡弹窗，点 X 退出到列表（实测 back 无效）
        if vision.match_template(img, "wonder_ok_button", threshold=0.7):
            adb.tap(360, 1210, delay=1.2)
            img = vision.decode(engine.shot())
            if _wonder_list_visible(img):
                return
        engine.sleep(2.0)
        img = vision.decode(engine.shot())
        if _wonder_list_visible(img):
            return
        _log("WARN", f"未能进入得卡列表，重试 {attempt+1}/3")
    raise TimeoutError("多次尝试后仍未进入得卡挑战列表")


def _goto_wonder_offer(target: dict):
    """用【卡面图像指纹 + 单卡插画复核】在列表里找到目标组，返回其胶囊 y。

    用户反馈「用划屏次数定位太不靠谱」：列表顺序会刷新、落点也不固定。
    这里完全不数屏：每翻一页就把目标组指纹在【整屏】做模板匹配（同组 0.99 /
    异组 ≤0.87），命中再用单卡插画子模板复核（≥2/3），确认后才用匹配到的
    实际位置去点卡——所以点的一定是识别到的那一组。失败返回 None。
    """
    patch_small = target.get("patch")
    if patch_small is None:
        _log("WARN", "目标组缺少图像指纹，无法比对定位")
        return None
    thr = float(config.get("wonder_patch_threshold", 0.93))
    # 扫描结束后列表停在底部，必须先回顶部再逐页比对，否则第一页就是「到底」
    try:
        _enter_wonder_list(force_top=True)
    except (TimeoutError, ADBError) as e:
        _log("WARN", f"定位前回列表顶部失败：{e}")
    img = _wonder_page_frame()

    for i in range(max(4, int(config.get("wonder_scan_screens", 30)))):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        if not _wonder_list_visible(img):
            _log("WARN", "定位目标组时漂出列表页，放弃定位")
            return None
        score, grid_top = vision.wonder_patch_locate(img, patch_small)
        cap = (grid_top - vision.WONDER_GRID_TOP_OFF) if grid_top is not None else None
        if score >= thr and cap is not None:
            ok, probe_best = _wonder_verify_probes(img, target.get("probes") or [], cap)
            if ok:
                _log("INFO", f"✅ 图像比对锁定目标组（整组 {score:.2f} / 插画 {probe_best:.2f}，"
                             f"位置 {cap:.0f}px）")
                return cap
            _log("DEBUG", f"整组匹配 {score:.2f} 但插画复核未过（{probe_best:.2f}），疑似相似组")
        prev_sig = vision.wonder_card_region_sig(img)
        cur = _wonder_full_cap(img)
        img = _wonder_page(img, _wonder_next_step(cur if cur is not None else _wonder_anchor_y()))
        if vision.sig_similarity(vision.wonder_card_region_sig(img), prev_sig) >= _WONDER_SIG_THRESHOLD:
            _log("WARN", f"翻页后画面不再变化（第 {i + 1} 页），已到底仍未找到目标组")
            return None
    _log("WARN", "目标定位超出页数上限，放弃")
    return None


def _relocate_candidate(target):
    """回到列表顶部并用图像比对重新定位候选；target=None 表示只需回到列表顶部。

    返回是否成功。供"点到已结束 / 进不去选卡页"时换候选使用。
    """
    for retry in range(2):
        try:
            _enter_wonder_list(force_top=True)
        except (TimeoutError, ADBError) as e:
            _log("WARN", f"换候选回顶失败 {retry + 1}/2：{e}")
            continue
        if target is None:
            return True
        try:
            if _goto_wonder_offer(target) is not None:
                return True
        except (TimeoutError, ADBError):
            pass
    return False


def _wonder_confirm_page(img) -> bool:
    """是否为得卡「选卡确认页」（5 张卡 + 剩餘玩次數 + OK）。"""
    if vision.match_template(img, "wonder_ok_button", threshold=0.62):
        return True
    return bool(vision.ocr_find(img, "剩餘玩", "剩余玩", "剩餘遊玩", "剩余游玩",
                                "剩餘次數", "剩余次数", min_score=0.45))


def _open_wonder_offer(target):
    """打开一个得卡机会，直到出现「确认面板」。

    target 非空：图像比对锁定该组 → 用【匹配到的实际位置】点它组内空白处；
    target 为空：直接点当前屏幕中央那一组（列表刷新后使用）。
    返回 "ok"（面板可用 OK）/ "nostamina"（面板显示挑战力不足）/ "ended"（已结束）/ "fail"。
    """
    align_y = _wonder_anchor_y()
    if target is not None:
        cap_y = _goto_wonder_offer(target)
        if cap_y is None:
            _log("WARN", "图像比对未能定位到目标组")
            return "fail"
        # 出手前用一帧稳定画面再确认位置（吸附已结束，避免点偏）
        img_v = _wonder_page_frame()
        sc_v, gt_v = vision.wonder_patch_locate(img_v, target["patch"])
        if sc_v >= float(config.get("wonder_patch_threshold", 0.93)) and gt_v is not None:
            cap_y = gt_v - vision.WONDER_GRID_TOP_OFF
        ok_p, best_p = _wonder_verify_probes(img_v, target.get("probes") or [], cap_y)
        if not ok_p:
            _log("WARN", f"出手前插画复核未通过（{best_p:.2f}），本组可能不是目标，放弃")
            return "fail"
        shift = cap_y - align_y
        img_now = img_v
    else:
        img_now = _wonder_page_frame()
        cap = _wonder_full_cap(img_now)
        if cap is None:
            _log("WARN", "未能找到完整可见的得卡机会组")
            return "fail"
        if vision.wonder_ended_banner(img_now, band=(max(0, cap - 60),
                                                    min(1280.0, cap + vision.WONDER_GRID_BOT_OFF))):
            _log("INFO", "当前这一组显示「已结束」，跳过")
            return "ended"
        cap_y = cap
        shift = cap - align_y

    if vision.wonder_ended_banner(img_now, band=(max(0, cap_y - 60),
                                                 min(1280.0, cap_y + vision.WONDER_GRID_BOT_OFF))):
        _log("INFO", "目标这一组显示「已结束」，跳过")
        return "ended"

    # 出手：点【组内空白处】（卡与卡之间的空隙），不能点卡面——
    # 实机点卡面 3 次有 2 次进了「单卡详情页」，根本没打开机会。
    offsets = config.anchor("wonder_group_tap_offsets") or [[255, 390], [360, 720]]
    detail_x = config.anchor("wonder_card_detail_x") or [356, 1197]
    aff = ""
    for i, off in enumerate(offsets):
        tap_x, tap_y = int(off[0]), int(round(off[1] + shift))
        _log("DEBUG", f"点开机会：({tap_x},{tap_y})，组位置偏移 {shift:+.0f}px（第 {i + 1} 次）")
        engine.tap(tap_x, tap_y, delay=2.6)
        engine.dismiss_dialogs()
        img = vision.decode(engine.shot())

        if vision.wonder_card_detail_page(img):
            _log("DEBUG", "点到卡面进了单卡详情页，点 X 退回后换个位置重试")
            engine.tap(int(detail_x[0]), int(detail_x[1]), delay=1.3)
            continue
        if vision.wonder_ended_banner(img):
            _log("INFO", "点进去弹出「已结束」，关闭并换下一个机会")
            engine.tap(360, 1210, delay=0.9)
            return "ended"
        aff = vision.wonder_confirm_panel(img)
        if not aff:                       # 面板还在滑入：再取一帧稳定画面
            time.sleep(0.8)
            aff = vision.wonder_confirm_panel(vision.decode(engine.shot()))
        if aff:
            break

    if aff == "ok":
        return "ok"
    if aff == "insufficient":
        # 面板保持打开：调用方可能还要在这里用黄色沙漏恢复挑战力
        _log("INFO", "该机会需要更多挑战力（确认面板显示「挑戰力不足」）")
        return "nostamina"
    # 没打开：若此刻停在确认面板/详情页，先关掉，保证调用方回到列表
    img = vision.decode(engine.shot())
    if _wonder_confirm_page(img) or vision.wonder_card_detail_page(img):
        engine.tap(int(detail_x[0]), int(detail_x[1]), delay=1.0)
    _log("WARN", "未能打开该机会（点了组内空白也没弹确认面板）")
    return "fail"


def _wonder_restore_stamina(need: int) -> bool:
    """在「挑戰力不足」的确认面板里用黄色沙漏恢复挑战力。

    实测流程（2026-12-12）：
      确认面板(右下=「恢復」) → 打开「全部恢復所需的時間」弹窗
      → 点「恢復至N挑戰力」行 → 弹「確定要消耗以下道具 來進行得卡挑戰嗎？」
      → OK（消耗 1 个黄色沙漏）→ 直接进入背面选牌页。
    返回是否成功进入选牌流程。

    消耗顺序（用户 2026-12-12 确认）：得卡挑战【优先消耗黄色沙漏】（弹窗顶部
    右侧那个沙漏图标，实机 3908 个），【金色金块】（左侧，实机 45 个）只有
    沙漏用完后游戏才会用。实机验证：消耗弹窗里显示的道具就是黄色沙漏图标，
    游戏自动按此优先级选择，我们只需在确认弹窗点 OK，不主动碰金块。
    """
    rows = config.anchor("wonder_restore_rows") or [[360, 663], [360, 782], [360, 900], [360, 1019]]
    btn = config.anchor("wonder_confirm_ok") or [504, 1090]      # OK 与「恢復」同一位置
    cok = config.anchor("wonder_consumable_ok") or [519, 1023]
    engine.tap(int(btn[0]), int(btn[1]), delay=2.2)
    img = vision.decode(engine.shot())
    if not vision.wonder_restore_dialog(img):
        _log("WARN", "未弹出挑战力恢复弹窗，放弃沙漏策略")
        return False
    # 用户 2026-12-12：优先选右上角带绿色「推薦」的选项；找不到再按需要恢复的档位兜底
    rec = vision.wonder_recommend_row(img)
    if rec:
        _log("INFO", f"体力恢复：选择绿色推薦选项 {tuple(rec)}")
        engine.tap(int(rec[0]), int(rec[1]), delay=2.2)
    else:
        idx = max(0, min(len(rows) - 1, int(need) - 1))
        if idx >= len(rows):
            _log("WARN", f"需要恢复 {need} 点挑战力，超过弹窗可选档位")
            return False
        _log("INFO", f"恢复 {idx + 1} 点挑战力（无推薦标记，按需要档位兜底）")
        engine.tap(int(rows[idx][0]), int(rows[idx][1]), delay=2.2)
    img = vision.decode(engine.shot())
    st = _wonder_result_state(img)
    if st == "consume":                 # 「確定要消耗以下道具」→ OK
        engine.tap(int(cok[0]), int(cok[1]), delay=2.6)
        img = vision.decode(engine.shot())
        st = _wonder_result_state(img)
    # 用户实机：消耗确认后还会弹「力量恢復了！」OK 提示，之前在这里卡住
    if vision.wonder_restored_dialog(img):
        _log("INFO", "检测到「力量恢復了！」提示，点击 OK 继续")
        ok = config.anchor("wonder_restored_ok") or [360, 1040]
        engine.tap(int(ok[0]), int(ok[1]), delay=1.8)
        img = vision.decode(engine.shot())
        st = _wonder_result_state(img)
        # 恢复后要重新加载选牌页，画面可能短暂是过渡帧（other）。
        # 用户 2026-12-12 实机就是点 OK 后读成 other 误判失败，这里等它出现。
        for _ in range(8):
            if st in ("pick_back", "confirm", "get", "challenge_result"):
                break
            if st not in ("other", "restored"):
                break
            engine.sleep(0.5)
            img = vision.decode(engine.shot())
            st = _wonder_result_state(img)
    if st in ("pick_back", "confirm", "get", "challenge_result"):
        _log("INFO", f"沙漏恢复成功，已进入挑战（画面={st}）")
        return True
    _log("WARN", f"沙漏恢复后未进入挑战（画面={st}）")
    return False


# ============ 2. 每日得卡挑战 ============
def _wonder_read_hold(tries: int = 2) -> int:
    """读顶部剩余挑战力；体力胶囊图元会抖动，多帧取第一个有效值，读不到返回 -1。"""
    for _ in range(max(1, tries)):
        try:
            v = vision.wonder_stamina_hold(vision.decode(engine.shot()))
        except (TimeoutError, ADBError):
            return -1
        except Exception:
            v = -1
        if v >= 0:
            return v
        engine.sleep(0.4)
    return -1


def _wonder_stamina_precheck(hold: int, use_hourglass_cfg: bool):
    """得卡挑战前置门禁（用户 2026-12-12 要求）。

    得卡挑战只消耗【黄色体力 + 黄色沙漏】，与抽卡的【免费卡包券 + 彩色沙漏】无关；
    游戏里不存在可替代体力的"得卡挑战券"——列表页顶部的票券图标+数字只是页面
    特征（用于识别当前在得卡挑战列表页），不是资源，不能据此放行。
    顺序严格按用户要求：先识别体力 → 再看设置里「使用沙漏」开关 → 再判断要不要挑战。
    - 体力 >= 1 点：正常进行；
    - 体力 = 0 且开启沙漏开关：允许用黄色沙漏恢复，正常进行；
    - 体力 = 0 且未开沙漏开关：直接跳过得卡挑战任务（不扫描、不点机会、不消耗资源）。

    hold 由调用方多帧读取后传入（-1=读不准）。
    返回 (allow: bool, reason: str)。体力读数不可靠(-1)时保守放行，
    交给后续确认面板的权威判据，避免误跳过。
    """
    if hold >= 1:
        return True, f"体力 {hold} 点，正常挑战"
    if hold == 0:
        if use_hourglass_cfg:
            return True, "体力耗尽但已开启「使用沙漏」开关，允许用沙漏恢复"
        return False, "体力耗尽且未开启「使用沙漏」开关，直接跳过得卡挑战"
    return True, "体力读数不可靠，交由确认面板判定"


def task_wonder_pick():
    """每日得卡挑战（Wonder Pick），限量完成，活力不足跳过。"""
    state.task_start("task_wonder_pick", "得卡挑战")
    # 对齐/定位需要多次闭环微调，放宽动作上限（安全类上限不变）
    engine.begin_task(max_actions=420)
    _log("INFO", "=== 开始：每日得卡挑战 ===")
    done = 0
    hourglass_used = 0
    max_times = config.get("wonder_pick_max_times", 5)
    max_hourglass = int(config.get("wonder_hourglass_max_per_run", 2))
    use_hourglass_cfg = bool(config.get("wonder_use_hourglass", False))
    step = int(config.get("wonder_scan_step", 360))
    no_stamina = False
    skip_low_stamina = False   # 开关关闭 + 识别到体力不足 → 跳过得卡挑战任务
    committed_incomplete = False   # 体力已扣但结果流程没走完（需人工确认，不算跳过）
    ceiling = 99          # 依据前置体力 + 确认面板反推的「当前可承受的消耗上限」
    hold_gate = -1        # 列表页前置体力读数（-1=读不准）
    hold_agree = False    # 前置体力与扫描后体力两次读数一致（高可信）

    # 首页就能看到得卡挑战体力（用户 2026-12-12 截图）：先回主界面读卡片上的
    # 体力条，为 0 且未开沙漏就直接跳过任务，不必进入得卡挑战页面白跑一趟。
    try:
        _go_home()
        # 首页卡片动画未结束时图标条可能还没画出来，读到 0 再取两帧确认，
        # 避免把「还没渲染」误判成「没体力」。
        home_hold = None
        for _i in range(3):
            home_hold = vision.home_wonder_stamina(vision.decode(engine.shot()))
            if home_hold is None or home_hold > 0:
                break
            engine.sleep(0.7)
    except (TimeoutError, ADBError):
        home_hold = None
    if home_hold is not None:
        _log("INFO", f"首页「得卡挑戰」卡片读到体力 {home_hold}")
        if home_hold <= 0 and not use_hourglass_cfg:
            _log("INFO", "首页体力为 0 且未开启沙漏，直接跳过得卡挑战（未进入页面）")
            state.task_done("task_wonder_pick", "skipped", "体力为0且未开启沙漏")
            return
    else:
        _log("INFO", "首页未能读出得卡挑战体力，按原流程进入列表再判断")

    try:
        state.set_step("进入得卡挑战", 55)
        _enter_wonder_list()
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"进入得卡挑战失败：{e}")
        state.task_done("task_wonder_pick", "skipped", "无法进入得卡挑战")
        return

    # 前置门禁（用户 2026-12-12）：先识别体力 → 看沙漏开关 → 再决定是否挑战。
    # 体力耗尽且未开沙漏开关时直接跳过得卡挑战任务，不扫描、不点开任何机会。
    try:
        hold_gate = _wonder_read_hold(3)
        allow, reason = _wonder_stamina_precheck(hold_gate, use_hourglass_cfg)
    except (TimeoutError, ADBError):
        allow, reason = True, "体力前置识别截图失败，保守继续"
    _log("INFO", f"得卡挑战前置判断：{reason}")
    if not allow:
        _log("INFO", "体力不足且未允许沙漏，跳过本次得卡挑战（未消耗任何资源）")
        state.task_done("task_wonder_pick", "skipped", reason)
        return
    # 2026-12-24 用户要求：先做体力判定，再决定识别/点开哪些机会。
    # 旧版前置读到体力只用于判断 ==0，1 点体力时 ceiling 仍为 99，
    # 于是扫描后照旧花 40~50s 图像比对定位 4 点消耗的机会，点开确认面板才
    # 发现「挑战力不足」，再换下一个 4 点候选重复浪费（实机 20:42:29~20:44:30）。
    # 现在把前置体力作为候选消耗上界，直接过滤超耗候选，不点开、不定位。
    if hold_gate >= 1:
        ceiling = hold_gate
        _log("INFO", f"先按体力判定：当前体力 {hold_gate} 点，仅考虑消耗≤{ceiling}点的机会")

    # 先扫完所有机会（含图像指纹），再按分数挑目标
    ranked = []
    try:
        offers = _scan_wonder_offers()
        img_now = vision.decode(engine.shot())
        hold = vision.wonder_stamina_hold(img_now)
        _log("DEBUG", f"顶部胶囊挑战力读数 {hold}（-1=无法可靠识别）")
        # 扫描完成后再读一次体力，和前置读数取较小值作为保守上限
        if hold >= 0:
            ceiling = min(ceiling, hold)
            hold_agree = (hold_gate >= 0 and hold_gate == hold)
            _log("INFO", f"扫描后体力复核 {hold} 点，当前可承受消耗≤{ceiling}点"
                         f"{'（与前置读数一致）' if hold_agree else ''}")
        if _wonder_owned_high_policy() == "skip" and not offers:
            _log("INFO", "按设置「只挑未获得卡」，本轮没有未获得的机会，跳过得卡挑战")
            state.task_done("task_wonder_pick", "skipped", "无未获得卡")
            return
        # 排序：先按「未获得/稀有度」分数，同分时消耗少的优先（省挑战力）。
        ranked = sorted(offers, key=lambda o: (o["score"], -(o.get("cost") or 9)), reverse=True)
        if ranked:
            t = ranked[0]
            _log("INFO", f"扫描完成，最优候选：卡{t['idx'] + 1} {t['rarity']}，"
                         f"未获得={t['is_unowned']}，共 {len(ranked)} 个候选")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"扫描得卡机会失败：{e}")
        try:
            _enter_wonder_list(force_top=True)
        except (AbortTask, TimeoutError, ADBError):
            pass

    for attempt in range(max_times):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            state.set_step(f"得卡挑战 {attempt + 1}/{max_times}", 60 + attempt * 4)
            img = vision.decode(engine.shot())

            # 挑战力：顶部胶囊读数只作参考（不可靠），真正判据是确认面板的按钮状态
            hold = vision.wonder_stamina_hold(img)
            if hold >= 0:
                _log("DEBUG", f"顶部胶囊显示挑战力约 {hold} 点")
            if no_stamina:
                _log("INFO", "所有候选机会都挑战力不足，结束得卡挑战")
                break

            # 打开一个机会：优先用扫描里还没用过的候选（图像比对定位）；用完了点中央组。
            # 一次最多试 3 个候选，且挑战力不足会立刻把「可承受消耗」往下压，
            # 免得把 11 个候选全部点一遍（每个都要翻页定位，很慢）。
            opened = False
            cand_used = None
            # 按体力上限先筛候选：超耗候选直接跳过，不做图像比对定位、也不点开确认面板
            seq, remain, skipped = [], [], []
            for c in ranked:
                ccost = int((c or {}).get("cost") or 0)
                if ccost and ceiling < 99 and ccost > ceiling:
                    skipped.append(c)
                elif len(seq) < 3:
                    seq.append(c)
                else:
                    remain.append(c)
            ranked = remain
            if not seq and skipped:
                if hold_agree and ceiling <= 1:
                    _log("INFO", f"前置与扫描后体力均为 {ceiling} 点，"
                                 f"跳过 {len(skipped)} 个超耗候选，不点开确认面板直接结束")
                    break
                # 体力读数不一致时只放宽 1 个最低消耗候选验证，避免读数偏低误跳过
                cheap = min(skipped, key=lambda c: int(c.get("cost") or 99))
                seq = [cheap]
                ranked = [c for c in skipped if c is not cheap] + ranked
                _log("INFO", f"按体力 ≤{ceiling} 点无候选，放宽验证最低消耗 "
                             f"{cheap.get('cost')} 点的候选")
            elif skipped:
                _log("INFO", f"先按体力判定（≤{ceiling} 点），跳过 {len(skipped)} 个超耗候选")
            if not seq:
                if _wonder_owned_high_policy() == "skip":
                    _log("INFO", "按设置只挑未获得卡：当前体力下没有可打开的未获得机会，结束")
                    break
                seq = [None]
            for cand in seq:
                ccost = int((cand or {}).get("cost") or 0)
                if ccost and ceiling < 99 and ccost > ceiling:
                    _log("INFO", f"候选消耗 {ccost} 点 > 当前体力 {ceiling} 点，跳过（不点开）")
                    continue
                res = _open_wonder_offer(cand)
                if res == "ok":
                    opened, cand_used = True, cand
                    if cand:
                        _log("INFO", f"已打开候选机会（卡{cand['idx'] + 1} {cand['rarity']}）")
                    break
                if res == "nostamina":
                    # 用户 2026-12-12 定义：沙漏只在「有未抽到的卡(数量0)」+
                    # 体力不足时用；不再看是否高星，也不论是否已拥有。
                    has_unowned = bool(cand and cand.get("is_unowned"))
                    need = int((cand or {}).get("cost") or 1)
                    if use_hourglass_cfg and has_unowned and hourglass_used < max_hourglass:
                        _log("INFO", f"体力不足，但该组有未抽到的卡：按设置用黄色沙漏恢复 {need} 点")
                        if _wonder_restore_stamina(need):
                            opened, cand_used = True, cand
                            hourglass_used += 1
                            break
                        _log("WARN", "沙漏恢复失败，关闭确认面板")
                    # 面板还开着：先关掉，恢复列表页
                    engine.tap(360, 1210, delay=1.0)
                    ceiling = min(ceiling, need - 1)
                    if not use_hourglass_cfg:
                        # 用户 2026-12-12：开关关闭时不是无条件跳过，而是【先识别体力】。
                        # 面板说不足 → 回列表再读一次顶部体力：确实为 0 才跳过得卡挑战任务；
                        # 还有体力就只放弃这组，换更省体力的候选（否则会把候选一个个点完，卡很久）。
                        hold_now = _wonder_read_hold(2)
                        # 2026-12-14：面板判不足只是「这组太贵」，不等于体力耗尽。
                        # 旧实现用 ceiling=need-1（need=1 时变 0）直接判定耗尽，
                        # 读到体力仍有 1 点却打出「体力已耗尽（剩余 1 点）」并提前收工。
                        if hold_now <= 0:
                            no_stamina = True
                            skip_low_stamina = True
                            _log("INFO", f"体力已耗尽（该机会需 {need} 点，剩余 {hold_now} 点）"
                                         f"且未开启沙漏，跳过得卡挑战任务")
                            break
                        ceiling = max(1, min(ceiling, hold_now))
                        _log("INFO", f"该机会面板判挑战力不足（登记需 {need} 点，"
                                     f"读到剩余 {hold_now} 点），只继续尝试消耗≤{ceiling}点的候选")
                    else:
                        _log("INFO", f"该机会需 {need} 点挑战力，当前不足（可承受 ≤{ceiling}）")
                    if ceiling < 1:
                        no_stamina = True
                        break
                    continue
                _log("INFO", f"候选未打开（{res}），换下一个候选")
                try:
                    if not _wonder_list_visible(vision.decode(engine.shot())):
                        _enter_wonder_list(force_top=True)
                except (TimeoutError, ADBError):
                    break

            if no_stamina:
                if skip_low_stamina:
                    _log("INFO", "体力不足（未开启沙漏），结束本次得卡挑战，不消耗任何资源")
                else:
                    _log("INFO", "挑战力不足，今天无法继续得卡挑战")
                break
            if not opened:
                _log("INFO", "没有可打开的得卡机会，结束得卡挑战")
                break

            img2 = vision.decode(engine.shot())
            st2 = _wonder_result_state(img2)
            has_unowned = False
            if cand_used:
                idx = cand_used["idx"]
                rarity = cand_used["rarity"]
                cost = cand_used.get("cost", -1)
                has_unowned = bool(cand_used.get("is_unowned"))
            else:
                slots0 = config.anchor("wonder_card_slots") or [[150, 530]]
                idx, rarity, is_high, _un = _choose_wonder_slot(img2, len(slots0))
                if idx < 0:
                    _log("INFO", "按设置本组不值得抽卡，关闭面板并结束")
                    engine.tap(360, 1210, delay=0.8)
                    break
                has_unowned = bool(_un)
                # 体力数仅用于日志（沙漏门禁已改看「有无未抽到的卡」，不再看星级）
                cost = vision.wonder_offer_cost(img2, y_logical=1094)
                if not cost or cost <= 0:
                    cost = vision.wonder_stamina_cost(img2)
            # 沙漏门禁（用户 2026-12-12）：本次有机会里的「未抽到的卡」才允许用沙漏
            hg_ok = has_unowned
            if use_hourglass_cfg and not has_unowned:
                _log("INFO", "本次机会无未抽到的卡（全是已拥有），按设置不消耗黄色沙漏")
            _log("INFO", f"本次挑战消耗 {cost if cost and cost > 0 else '未知'} 点，"
                         f"该组最高稀有度 {rarity}，有未抽到的卡={has_unowned}")

            if st2 == "confirm":
                # 面板右下 OK（体力够）→ 进背面选牌页
                okpos = vision.match_template(img2, "wonder_ok_button", 0.6)
                ok_pt = list(okpos[1]) if okpos else (config.anchor("wonder_confirm_ok") or [504, 1090])
                engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=2.6)
            elif st2 == "insufficient":
                engine.tap(360, 1210, delay=1.0)
                if not use_hourglass_cfg:
                    # 先识别体力：确实耗尽才算「跳过得卡挑战任务」，否则只是这组挑战力不够
                    hold_now = _wonder_read_hold(2)
                    if hold_now == 0:
                        skip_low_stamina = True
                        _log("INFO", "确认面板体力不足 + 顶部体力已耗尽 + 未开启沙漏 → 跳过得卡挑战任务")
                    else:
                        _log("WARN", f"确认面板体力不足（剩余约 {hold_now} 点），未开启沙漏，结束本次得卡挑战")
                else:
                    _log("WARN", "确认面板仍显示挑战力不足，结束得卡挑战")
                break

            res = _drive_wonder_result(
                use_hourglass=use_hourglass_cfg, max_hourglass=max_hourglass, allow_hourglass=hg_ok)
            hourglass_used += int(res.get("hourglass_used", 0))
            if not res.get("ok") and res.get("committed"):
                # 用户 2026-12-12：体力在点 OK 时就已经扣掉了，此刻已经在选牌/结果界面，
                # 绝对不能因为「体力变成 0」或识别抖动就结束整轮 / 跳过得卡任务。
                # 这里续跑一次（不再用沙漏），尽量把这一组走到感谢页。
                _log("INFO", f"本次已扣体力，选牌流程未走完（{res.get('reason')}），续跑一次")
                res = _drive_wonder_result(
                    use_hourglass=False, max_hourglass=0, allow_hourglass=False, max_steps=30)
            if res.get("ok"):
                done += 1
                _log("INFO", f"✅ 完成第 {done} 次得卡挑战（{rarity}）")
            else:
                _log("WARN", f"得卡结果流程未完成：{res.get('reason')}")
                if res.get("committed"):
                    # 体力已花掉却没走完：如实标记，绝不当作「跳过」（避免以为没消耗体力）
                    committed_incomplete = True
                    _log("WARN", "本次已消耗体力，但选牌/结果流程未走完，请到游戏里手动确认这张卡")
                    break
                if res.get("reason") == "挑战力不足":
                    break
                if res.get("reason") == "体力不足":
                    # 未开启沙漏时，体力不足就是终局：直接结束整个得卡挑战任务
                    if not use_hourglass_cfg:
                        skip_low_stamina = True
                        _log("INFO", "体力不足且未开启沙漏，跳过得卡挑战任务")
                        break
                    _log("WARN", "体力不足（沙漏条件未满足），结束本次得卡挑战")
                    break

            # 已达成次数上限就直接收尾，不再回得卡列表顶部——
            # 否则视觉上像"得卡挑战结束后又点进去重复操作"，还多耗约 30 秒。
            if done >= max_times:
                _log("INFO", f"已达本次上限 {max_times} 次，收尾不再回得卡列表")
                break
            # 回列表顶部，为下一次做准备；失败也不终止（避免"一跳过全跳过"）
            try:
                _enter_wonder_list(force_top=True)
            except (AbortTask, TimeoutError, ADBError):
                break
            continue

        except (AbortTask, TimeoutError, ADBError) as e:
            _log("WARN", f"得卡挑战第 {attempt + 1} 次未完成：{e}，继续下一次")
            # 已经扣过体力、正停在选牌/结果页时，不能再去开新的一轮（会重复消耗体力
            # 并把已抽到的卡丢在那里），直接停下并如实报告
            try:
                st_ex = _wonder_result_state(vision.decode(engine.shot()))
            except Exception:
                st_ex = "other"
            if st_ex in ("pick_back", "get", "challenge_result", "collection", "thanks_confirm"):
                committed_incomplete = True
                _log("WARN", f"异常发生在已扣体力的选牌/结果阶段（画面={st_ex}），停止自动操作，请手动确认")
                break
            try:
                engine.dismiss_dialogs()
                _enter_wonder_list(force_top=True)
            except (AbortTask, ADBError, TimeoutError):
                pass
            continue

    hg_msg = f"，使用沙漏 {hourglass_used} 次" if hourglass_used else ""
    if done:
        msg = f"完成 {done} 次得卡挑战{hg_msg}"
    elif committed_incomplete:
        msg = "已消耗体力，选牌/结果流程未走完，请手动确认"
    elif skip_low_stamina:
        msg = "体力不足且未开启沙漏，已跳过得卡挑战"
    else:
        msg = "无可用活力或未进入，已跳过"
    status = "success" if done else ("failed" if committed_incomplete else "skipped")
    state.task_done("task_wonder_pick", status, msg)
    _log("INFO", f"=== 得卡挑战结束：{msg} ===")


# ============ 3. 领取全部奖励 ============
# 同一轮运行内的领取备忘：记录哪个领取环节已处理过，避免「领取全部奖励」与
# 独立的「礼物盒领取 / 商店每日礼物」互相重复进出同一页面（无谓的 10~20 秒）。
# 每次运行（run_all / run_single_task）开始时清空。
_RUN_CLAIM_DONE: dict[str, bool] = {}


def _reset_claim_memo():
    _RUN_CLAIM_DONE.clear()


def _claim_mark(kind: str):
    _RUN_CLAIM_DONE[kind] = True


def _claim_was(kind: str) -> bool:
    return bool(_RUN_CLAIM_DONE.get(kind))


def _is_home_like(img) -> bool:
    """主界面判定（多通道）。比只用 home_banner 模板可靠。

    实机问题（2026-12-12）：活动横幅会更换，home_banner 模板随之失配（实测同一
    台机器有时 0.886、有时完全命中不到），任何「没有 home_banner = 已离开主页」
    的推断都会反转错误——活动任务因此在主界面把 17 次盲点全落在首页中间。

    通道：① 三卡包横幅模板；② 商店/每日礼物入口 OCR；③ 右下青色任务按钮；
    ④ 底部导航 + 「得卡挑戰」OCR（排除得卡列表页/选卡页，避免误判）。

    注意（实测 2026-12-12）：任务页底部标签栏也是青绿色的，`home_task_button`
    会在任务页 (485,1204) 误命中；商店页同样含「每日禮物/設有登場期間」文案，
    `shop_entry_point` 也会命中。因此除横幅模板外，**所有通道都要求存在主界面
    底部导航**（任务页/礼物盒/商店都没有该导航），再叠加具体特征。
    """
    if vision.quest_tab_points(img) or _find_claim_all(img) is not None:
        return False
    # 2026-12-18：开包/选包页也带底部导航 + Lv.，单看后两个通道会误判成主界面
    # （礼物盒领奖后卡在开包界面、后续任务全落空的根因）。先用结构特征硬排除。
    if _in_pack_open_flow_page(img):
        return False
    # 2026-12-18：对战棋盘的卡背纹理也会命中 home_banner / home_task_button，
    # _go_home 因此把「正在对战」当成首页直接返回。统一分类器先硬排除。
    if _battle_kind(img) in (vision.SCREEN_BATTLE_ACTIVE, vision.SCREEN_BATTLE_DETAIL,
                             vision.SCREEN_BATTLE_RESULT, vision.SCREEN_BATTLE_SUGGESTION,
                             vision.SCREEN_BATTLE_OVERLAY, vision.SCREEN_SURRENDER_CONFIRM,
                             vision.SCREEN_BATTLE_LIST, vision.SCREEN_BATTLE_HOME,
                             vision.SCREEN_BATTLE_MENU, vision.SCREEN_DECK_LIST,
                             vision.SCREEN_LOADING):
        return False
    # 新手引导遮罩下底部导航/任务按钮都会失效，但 Lv.+得卡+新商品 OCR 组合仍可读。
    if vision.home_screen_ocr(img):
        on_wonder_now = vision.match_template(img, "wonder_ticket_button", 0.62) or \
            vision.match_template(img, "wonder_ok_button", 0.7)
        if not on_wonder_now:
            return True
    if vision.match_template(img, "home_banner", 0.7):
        return True
    if not vision.has_bottom_nav(img):
        return False
    if vision.shop_entry_point(img):
        return True
    if vision.home_task_button(img):
        return True
    on_wonder = vision.match_template(img, "wonder_ticket_button", 0.62) or \
        vision.match_template(img, "wonder_ok_button", 0.7)
    if not on_wonder and \
       vision.ocr_find(img, "得卡挑", "得卡挑战", "得卡挑戰", "得卡挑戟", "得卡挑載"):
        return True
    return False


def _go_home_checked() -> bool:
    """回主界面并【严格确认】——必须 home_banner 模板命中。

    旧 `_go_home` 只凭 OCR「得卡挑战」就当首页，但得卡列表页顶部也写这四个字，
    误判后点商店入口就会进错页面（用户反馈「每日礼物点进得卡挑战」根因之一）。
    """
    try:
        _go_home()
    except (TimeoutError, AbortTask, ADBError):
        pass
    def _is_home(im) -> bool:
        # 主界面特征：卡包横幅 / 商店入口 / 青色任务按钮 / 底部导航+得卡挑战。
        # 单看 home_banner 会被活动横幅更换打挂（实测同一机器时好时坏）。
        return _is_home_like(im)

    img = vision.decode(engine.shot())
    if _is_home(img):
        return True
    # 兜底：再按几次返回键/主页键
    # 2026-12-18 修复：启动/标题画面（「點擊畫面開始」）按返回键会触发退出确认
    # 弹窗或直接退回模拟器桌面（实测本次完整运行结束时游戏停在桌面、后续奖励
    # 阶段连续「未确认在主界面」被跳过）。这类画面必须点画面继续 + 等主界面，
    # 与 _go_home 主流程保持一致。
    for _ in range(4):
        if vision.looks_like_quit_dialog(img):
            # 退出确认弹窗：点取消留在游戏，绝不再按返回（否则又触发一次）
            _log("INFO", "_go_home_checked 兜底：退出确认弹窗点取消，不按返回键")
            engine.dismiss_dialogs()
        elif vision.looks_like_dialog(img):
            engine.dismiss_dialogs()
        elif _looks_like_start_screen(img):
            _log("INFO", "_go_home_checked 兜底：启动画面点画面继续，不按返回键")
            try:
                _wait_game_home()
            except (TimeoutError, AbortTask, ADBError):
                pass
        elif vision.classify_screen(img).get("kind") in (
                vision.SCREEN_QUEST_OVERVIEW, vision.SCREEN_QUEST_SUB,
                vision.SCREEN_ACTIVITY):
            # 任务页没有游戏底部导航，点底部 X 才是关闭键；旧兜底会点画面中心
            # 误触任务卡片，导致 00:36 「未能回到主界面」。仅用明确 kind，避免
            # loose 判据把对战画面误判任务页。
            x = config.anchor("giftbox_close") or [360, 1210]
            _log("INFO", "_go_home_checked 兜底：任务页点底部 X 关闭")
            engine.tap(x[0], x[1], delay=1.2)
        elif vision.has_bottom_nav(img):
            engine.tap(60, 1240, delay=1.2)
        else:
            # 2026-12-18 修复：未知中间态按返回键会弹退出确认弹窗（实测两次）。
            # 改为点画面中心安全区推进，下一轮重新判定，不按返回键。
            _log("INFO", "_go_home_checked 兜底：未知页面点画面中心推进，不按返回键")
            hero = config.anchor("home_continue_text") or [360, 900]
            engine.tap(hero[0], hero[1], delay=1.2)
        img = vision.decode(engine.shot())
        if _is_home(img):
            return True
    return False


def _wait_daily_quest_page(timeout: float = 6.0) -> bool:
    """等待「任意任务子页」（每日任務 / 社群週任務 / 特級任務 / 任務一覽）。

    实机 2026-12-12：任务按钮会记住上次停留的标签（可能直接落在「社群週任務」
    或「特級任務」），旧实现只认「每日任務/任務一覽」，一落到别的子页就判
    「未进入任务页」整段跳过——那页明明有「全部領取」却一条都没领。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.ocr_find(img, "任务一览", "任務一覽", "每日任务", "每日任務",
                           "每日任", "社群週任務", "社群周任务", "特級任務", "特级任务",
                           "已達成的任", "已达成的任", "全部领取", "全部領取",
                           "已獲得所有報酬", "已得所有", min_score=0.4):
            return True
        if vision.quest_tab_points(img) and vision.ocr_find(img, "任務", "任务", min_score=0.5):
            return True
        # 2026-12-20 实机：游戏常记住上次标签，落在「銀海傳說 對戰聲援任務」等
        # 活动详情页；这类页没有 OCR 关键词命中，但有底部标签栏 + 任务行。
        # 用放宽判据兜底，避免误判「未进入任务页」把整个①领奖跳过。
        if _act_on_quest_page_loose(img):
            _log("INFO", "等待任务页：识别到活动详情页（对战聲援/任务行），判定已进入")
            return True
        engine.sleep(0.3)
    return False


def _wait_home_button_stable(timeout: float = 3.5) -> Optional[dict]:
    """领完奖励回首页后，等任务按钮颜色刷新稳定再返回（用户反馈有 1~2 秒延迟）。

    2026-12-20 用户实机指出：奖励领完回到首页瞬间，右下任务按钮仍是绿色旧状态，
    约 1~2 秒后才刷新为灰。截图太快会把「尚未刷新的绿色」误判成还有奖励没领。
    这里连续两帧识别一致（且确认在主界面）才认定稳定，避免读到过渡帧。
    返回稳定后的按钮状态（None=按钮已灰/无奖励，dict=绿色有奖励可领）。
    """
    sentinel = object()
    last = sentinel
    stable = 0
    result = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if not _is_home_like(img):
            engine.sleep(0.4)
            continue
        tb = vision.home_task_button(img)
        sig = None if tb is None else (tb["active"], tb["dot"])
        if sig == last:
            stable += 1
            if stable >= 2:
                result = tb
                break
        else:
            stable = 0
        last = sig
        result = tb
        engine.sleep(0.4)
    if result is None:
        _log("INFO", "首页任务按钮稳定为白色/灰色（奖励已领完，无剩余可领）")
    else:
        _log("INFO", f"首页任务按钮稳定为绿色（仍有奖励可领，dot={result['dot']}）")
    return result


def _quest_tab_line(img):
    """只保留底部标签栏那一行的标签（逻辑 y≈1070~1150），排除误识别。

    vision.quest_tab_points 的关键字分支只校验 1024<=y<=1267；实机里任务卡片标题
    （如「為牌組定戳卓熟」y≈1050）和左下角「≪一覧」返回键（y≈1200）都会被当成
    标签，点进去就进详情页。按真实标签栏所在行过滤，确保遍历的是底部分类标签。
    """
    return [t for t in vision.quest_tab_points(img) if 1070 <= t["y"] <= 1150]


def _claim_all_quest_tabs() -> int:
    """进任务页后先归位最左「一覧」，再严格从左到右逐个标签领取，直到最右「特級」。

    2026-12-20 用户实机截图确认的新要求：
      - 任务页会记住上次停留的标签，进来常停在中间的领取页；必须先归位到最左「一覧」；
      - 从「一覧」往右逐个标签领取，最右是「特級」（未购买护照带锁、无可领），
        中间的「高級 / 每日 / 皮卡皮卡 / 主题特典卡 / 30天禮物 / 對戴聲援」一个都不能漏；
      - 去掉旧的「红点优先排序」（会打乱从左到右顺序、跳着点），改为严格按 x 从小到大；
      - 标签栏横向可滚动，靠滑动露出屏幕外标签，滑动次数放宽到 14；
      - 硬上限（标签数 / 滑动数 / 退回数）+ 连续两次无新标签即停，绝不无限循环。
    """
    MAX_TABS = 20          # 独立处理的标签数上限（含一覧）
    MAX_SWIPE = 14         # 向左滑动查找右侧标签的上限
    MAX_BACK = 3           # 退回任务列表上限
    TAB_Y = 1150           # 标签栏滑动行（实机验证值，避开标签文字点击区）
    total = 0
    handled = set()        # 已处理标签名（唯一去重依据）
    backs = swipes = 0
    no_new = 0

    def _harvest(img) -> int:
        """在当前子页执行领取，返回领到的数量；不负责页面切换。

        2026-12-24 用户明确要求：特级任务只有【已购买特级护照】的号才需要领；
        未购买时页面顶部显示「購買特級護照」+ 金色锁、行内「領取」全是锁定项，
        旧版逐行点「領取」→ 弹「需購買特級護照」说明页 → 点 OK 返回，反复 4 次
        浪费约 40 秒/号（见 logs/run.log 20:14:46~20:15:25）。这里入口处直接
        整页跳过，不点行内「領取」也不点「全部領取」；已购买通行证时不命中该判据，
        仍按下面三条路径完整领取。
        2026-12-20 21:10 事故修复（重要）：旧版用 if/return 短路——
        只要识别到「全部領取」按钮就 return _do_quest_claim_all()，
        即使按钮判灰直接返回 0，也**永远不会执行行内「領取」和红感叹号卡片流程**。
        实机复现：一覧/30天禮物详情页同时有「全部領取」(green) + 行内「領取」+
        红感叹号卡片，旧逻辑只走「全部領取」一条，行内的「登入遊戲第5天」等奖励
        全部漏领，首页任务按钮一直绿。
        新逻辑：三条路径【全部执行、累加】，互不短路：
          ① 行内「領取」按钮（登入奖励 / 累计奖励，「全部領取」管不到）；
          ② 「全部領取」按钮（两轮判断 + 弹窗确认）；
          ③ 一覧网格页的红感叹号活动卡片（点进去领完退回）。
        每条路径内部都幂等、有上限，重复点已领按钮不消耗资源，最多多几秒，
        换取「一条都不漏」。
        """
        if _act_pass_not_owned(img):
            _log("INFO", "当前为未购买特级护照的「特级任务」页，整页跳过（无通行证无需领取）")
            return 0
        total_here = 0
        # ① 行内「領取」按钮：无条件先扫一遍（当前页有才点，内部自带去重/上限）
        if vision.claim_row_points(img):
            row_got = _claim_row_buttons()
            total_here += row_got
            if row_got:
                _log("INFO", f"本页行内「領取」领到 {row_got} 项")
            img = vision.decode(engine.shot())  # 行内领取后页面可能变化，刷新

        # ② 「全部領取」按钮
        if _find_claim_all(img) is not None:
            total_here += _do_quest_claim_all()
            img = vision.decode(engine.shot())

        # ③ 一覧网格页的红感叹号活动卡片（ stricly 只在真正的一覧页才执行）
        if _act_is_task_list_strict(img):
            card_got = _claim_quest_alert_cards()
            total_here += card_got
            if card_got:
                _log("INFO", f"本页红感叹号卡片领到 {card_got} 项")
        return total_here

    # ① 先领取【进入时的当前页】——2026-12-20 21:10 事故根因修复：
    #    游戏会记住上次停留的标签，点任务按钮常直接停在有奖励的领取页
    #    （如「30天禮物」页，行内「登入遊戲第5天 領取」+「全部領取」都是 green）。
    #    旧版一进来就强行归位切页，把眼前的奖励页切走 → 整页漏领。
    #    正确顺序：先就地领当前页，再归位一覧网格领卡片，最后逐个遍历标签。
    img = vision.decode(engine.shot())
    cur_tab = _current_quest_tab(img)
    if cur_tab:
        handled.add(cur_tab)
    got = _harvest(img)
    total += got
    _log("INFO", f"进入任务页先就地领取（当前页「{cur_tab or '未知'}」）领到 {got} 项")
    if got:
        _log("INFO", f"当前页领到 {got} 项奖励")

    # ② 回一覧网格页领红感叹号活动卡片。
    #    【关键】真正的一覧入口是【左下角「≪一覧」返回键 (75,1210)】，
    #    不是 config.anchor("quest_list_tab")=[110,1093]——后者是标签栏位置，
    #    点它会切到「對戰聲援」等子页、把有奖励的页切走（21:10 漏领主因）。
    #    只有当当前确实在任务子页时才点返回键，避免在首页误点底部导航。
    img = vision.decode(engine.shot())
    if _act_is_task_list(img) and not _act_is_task_list_strict(img):
        back_key = tuple(config.anchor("quest_overview_back") or [75, 1210])
        _log("INFO", f"当前在任务子页，点左下「≪一覧」返回键 {back_key} 回一覧网格")
        engine.tap(int(back_key[0]), int(back_key[1]), delay=2.2)
        img = vision.decode(engine.shot())
    if _act_is_task_list_strict(img):
        card_got = _claim_quest_alert_cards()
        total += card_got
        handled.add("一覽")
        if card_got:
            _log("INFO", f"一覧网格红感叹号卡片领到 {card_got} 项")
    else:
        _log("INFO", "未识别到一覧网格页（无红感叹号卡片可领），跳过卡片流程")

    # ② 从左到右逐个处理；可见标签都处理完就向左滑露出右侧标签。
    for _ in range(MAX_TABS):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        tabs = _quest_tab_line(img)

        if not tabs:
            # 领奖后停在详情/说明页，标签栏不可见 → 退回任务列表（限次数）
            if backs >= MAX_BACK:
                _log("INFO", "退回次数已用尽，任务页领取结束")
                break
            engine.back(delay=1.3)
            backs += 1
            if not _wait_daily_quest_page(timeout=4.0):
                break
            continue

        # 严格按 x 从小到大取最左的未处理标签（不再按红点排序跳着点）
        cand = [t for t in sorted(tabs, key=lambda d: d["x"]) if t["name"] not in handled]
        if cand:
            tab = cand[0]
            handled.add(tab["name"])
            # 无通行证时「特級」页无需进入/领取：若当前已停留在该页，直接跳过切页
            if tab["name"] == "特級" and _act_pass_not_owned(img):
                _log("INFO", "跳过「特級」标签（未购买特级护照，无需领取）")
                no_new = 0
                continue
            _log("INFO", f"从左到右切到标签「{tab['name']}」{[tab['x'], tab['y']]} 领取")
            engine.tap(int(tab["x"]), int(tab["y"]), delay=2.2)
            got = _harvest(vision.decode(engine.shot()))
            total += got
            if got:
                _log("INFO", f"标签「{tab['name']}」领到 {got} 项")
            no_new = 0
            continue

        # 当前可见标签都已处理：向左滑露出右侧标签
        if swipes >= MAX_SWIPE:
            _log("INFO", "向右滑动次数已用尽，任务页领取结束")
            break
        engine.swipe(600, TAB_Y, 150, TAB_Y, duration=400, delay=1.0)
        swipes += 1
        new = [t for t in _quest_tab_line(vision.decode(engine.shot()))
               if t["name"] not in handled]
        if not new:
            no_new += 1
            if no_new >= 2:
                _log("INFO", "已到标签栏最右（连续滑动无新标签），任务页领取结束")
                break
        else:
            no_new = 0

    # ③ 最后处理右下角「主題收藏」按钮的红感叹号。
    #    用户 2026-12-23：这个红点会让首页「任務」按钮一直亮着（亮绿+红点），
    #    即使每日任务都已领完；进入一次主题收藏页即清除（有可领奖励时顺便领）。
    #    注意必须在标签栏遍历结束后做：点它跳离任务页，不能打断逐标签领取。
    try:
        theme_got = _handle_theme_collection_badge()
        total += theme_got
    except (AbortTask, TimeoutError, ADBError):
        raise
    except Exception as e:
        _log("WARN", f"清理「主題收藏」红点异常（忽略继续）：{e}")
    return total


def _theme_collection_button_point(img) -> Optional[Tuple[int, int]]:
    """任务页右下角「主題收藏」按钮的点击点（逻辑坐标）。

    用 OCR 最靠下的「主题收藏」文字中心（实机 cx≈590, cy≈1205），
    避免把标题同名文字点错；OCR 未读出时返回 None，由调用方用锚点兜底。
    """
    h, w = img.shape[:2]
    best = None
    for it in vision.ocr_texts(img):
        if float(it.get("score", 0)) < 0.35:
            continue
        t = str(it.get("text", "")).replace(" ", "")
        if "主题收藏" not in t and "主題收藏" not in t:
            continue
        x, y = vision._logical_xy(it, w, h)
        if y < 0.88 * 1280:
            continue
        if best is None or y > best[1]:
            best = (x, y)
    return (int(best[0]), int(best[1])) if best else None


_theme_badge_stuck = False  # 本次任务页扫描后「主題收藏」红点是否仍在（游戏通知标签）


def _handle_theme_collection_badge() -> int:
    """任务页「主題收藏」按钮有红感叹号时，进入页面清除（必要时领奖）。

    2026-12-23 实机：点 (585,1205) 进入主题收藏页（标题「主題收藏」+ 主题卡
    + 查看詳情 + 主题任务卡 + 底部中央返回箭头），再点返回箭头 (360,1198)
    回到任务页。该页有「全部領取」按钮且每点一次只结算一项奖励，必须循环
    点到按钮转灰（实机连点出了 2 个「任務達成！」弹窗）。
    注意：实机确认该红点是游戏的通知标签，进入页面/领完奖励/查看详情后
    仍可能不消失（官方社区有大量「Themed Collection 通知标签点进去也不消」
    反馈，重装/换设备后更易出现）。因此本函数只做尽力清理并领走主题奖励，
    残留时置 `_theme_badge_stuck=True`，由领取全部奖励主流程识别并停止
    无意义的补领循环。

    安全约束：
      - 只在「确实识别到红点」时进入，避免无意义跳页；
      - 未识别到主题收藏页时直接放弃（不盲点屏幕中心）；
      - 页内领奖统一走 `_do_quest_claim_all`（颜色判灰双确认 + 循环）；
      - 无论领奖结果如何，最多点一次返回箭头并校验已退出，绝不循环。
    返回领到的奖励数（清理红点本身通常为 0）。
    """
    global _theme_badge_stuck
    _theme_badge_stuck = False
    img = vision.decode(engine.shot())
    dot = vision.theme_collection_badge(img)
    if not dot:
        return 0
    pt = _theme_collection_button_point(img) or \
        tuple(config.anchor("theme_collection_button") or [585, 1205])
    _log("INFO", f"任务页「主題收藏」按钮有红感叹号 {list(dot)}，点按钮 {list(pt)} 进入清除")
    engine.tap(int(pt[0]), int(pt[1]), delay=1.4)

    entered = False
    deadline = time.time() + 6.0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if (vision.theme_collection_page(img)
                or vision.classify_screen(img).get("kind") == vision.SCREEN_THEME_COLLECTION):
            entered = True
            break
        engine.sleep(0.4)
    if not entered:
        _log("WARN", "点击「主題收藏」后未识别到主题收藏页，放弃本次清理（不盲点）")
        return 0
    _log("INFO", "已进入主题收藏页，检查主题奖励并尝试清除通知红点")

    total = 0
    try:
        img = vision.decode(engine.shot())
        btn = _find_claim_all(img)
        state_c = _claim_all_color_state(img, btn)
        if btn is not None:
            # 2026-12-23 实机：主题收藏页「全部領取」每点一次只结算一项奖励，
            # 结算后回到本页按钮仍可能为绿（还有下一项），必须交给统一循环
            # （颜色判灰双确认 + 反复点到连续无新奖励为止）处理，不能只点一次。
            _log("INFO", f"主题收藏页发现「全部領取」按钮 {list(btn)}（颜色={state_c}），执行统一领取循环")
            total += _do_quest_claim_all()
        else:
            _log("INFO", "主题收藏页未发现「全部領取」按钮，跳过主题奖励领取")
    except (AbortTask, TimeoutError, ADBError):
        raise
    except Exception as e:
        _log("WARN", f"主题收藏页领奖异常（继续退出）：{e}")

    # 点底部中央返回箭头退出（主题收藏页特有的退出键，不是任务页底部 X）
    back = tuple(config.anchor("theme_collection_back") or [360, 1198])
    engine.tap(int(back[0]), int(back[1]), delay=1.3)
    left = False
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if not vision.theme_collection_page(img):
            left = True
            break
        engine.sleep(0.4)
    if not left:
        # 兜底：再点一次返回箭头（只允许一次，避免死循环）
        engine.tap(int(back[0]), int(back[1]), delay=1.3)
        img = vision.decode(engine.shot())
        left = not vision.theme_collection_page(img)
    still = vision.theme_collection_badge(vision.decode(engine.shot()))
    if left and not still:
        _log("INFO", f"已退出主题收藏页，「主題收藏」红点已清除（本页领到 {total} 项）")
    elif left:
        _theme_badge_stuck = True
        _log("WARN", f"已退出主题收藏页，已领 {total} 项，但「主題收藏」红点仍在 {list(still)}"
                     "（游戏通知标签，进入/领取后不消失；不再据此空转补领）")
    else:
        _log("WARN", "点击返回箭头后仍停留在主题收藏页，交给 _go_home 兜底")
    return total


def _current_quest_tab(img) -> Optional[str]:
    """识别当前任务页选中的底部标签名（一覽/每日/…）。

    选中态是浅灰高亮圆角框，OCR 位置在 y≈1097；用「标签文字是否被高亮框包围」
    不可靠，改为：若只有一个标签被 OCR 读出且画面有该子页标题，则认定之。
    返回 None 表示无法确定（调用方按「当前页有无按钮」处理，不依赖本函数）。
    """
    texts = "".join(str(t.get("text", "")).replace(" ", "")
                    for t in vision.ocr_texts(img))
    if "每日任务" in texts or "每日任務" in texts:
        return "每日"
    if any(k in texts for k in ("任務一覽", "任务一览", "任務一覺", "任务一觉", "推薦任", "推荐任")):
        return "一覽"
    for name in ("社群週", "特級", "特级", "必得"):
        if name in texts:
            return name
    return None


def _ensure_daily_tab(timeout: float = 6.0) -> bool:
    """用户要求：进任务页后先确认底部选中的是「每日」标签，不是就点它。

    实机（2026-12-12）：底部标签栏「一覽 / 每日 / 必得★★★卡牌…」，
    「每日」标签中心约 (420,1093)，选中时是浅灰高亮圆角框。
    只有进入「每日任務」子页才有「全部領取」按钮，故必须确保切到该标签。
    """
    deadline = time.time() + timeout
    tab = config.anchor("quest_daily_tab") or [420, 1093]
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        # 已经在每日子页：标题「每日任務」且列表区出现「已達成今天的每日任務」或「全部領取」
        if vision.ocr_find(img, "每日任务", "每日任務", min_score=0.45) and \
           (vision.ocr_find(img, "全部领取", "全部領取", "已達成今天的每日任務",
                            "已达成今天的每日任务", min_score=0.4)):
            return True
        engine.tap(tab[0], tab[1], delay=1.2)
        engine.sleep(0.4)
    return False


def _claim_all_color_state(img, pt=None) -> str:
    """判定「全部領取」按钮是否可点：看按钮**外围发光**的颜色，不看按钮内部。

    实机结构（2026-12-12 跑真机标定）：按钮是「白色药丸 + 一圈发光」：
      - 可领：发光为饱和青绿（H 68~112、S≥120、V≥120），占取样区 25%~45%；
      - 已领：发光退成灰蓝（S≈40~70），青绿像素占比 0.00；
      - 礼物盒页：按钮无发光（白药丸+淡蓝阴影），这里一律返回 unknown，
        由调用方「点了再看结果」判断，绝不再因判灰而漏领。

    旧实现采样按钮中心左右两侧（cx±45~90, cy±14），正好落在**白色药丸内部**
    （实测 S≈15~20），所以永远返回 "gray" → 明明有得领却从来不点。
    现改为整块 ROI 统计青绿像素占比，绿态 0.29~0.46 vs 灰态 0.00，分离极大。
    返回 "green" / "gray" / "unknown"。
    """
    import numpy as np
    h, w = img.shape[:2]
    if pt is None:
        pt = _find_claim_all(img) or config.anchor("quest_claim_all") or [567, 1002]
    cx, cy = int(pt[0] * w / 720.0), int(pt[1] * h / 1280.0)
    hw, hh = int(150 * w / 720.0), int(40 * h / 1280.0)
    x1, x2 = max(0, cx - hw), min(w, cx + hw)
    y1, y2 = max(0, cy - hh), min(h, cy + hh)
    if x2 - x1 < 40 or y2 - y1 < 16:
        return "unknown"
    hsv = cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    cyan = (hue >= 68) & (hue <= 112) & (sat >= 120) & (val >= 120)
    ratio = float(cyan.mean())
    if ratio >= 0.06:
        return "green"
    if ratio <= 0.02:
        return "gray"
    return "unknown"


def _find_claim_all(img):
    """找「全部领取」按钮：OCR 定位优先，返回 (x, y)（720x1280 逻辑坐标）。

    每日任务页、礼物盒页的「全部領取」样式/位置不同，OCR 比旧模板稳。
    """
    h, w = img.shape[:2]
    hit = vision.ocr_find(img, "全部领取", "全部領取", min_score=0.4)
    if hit:
        return vision._logical_xy(hit, w, h)
    m = vision.match_template(img, "claim_all_button", 0.65)
    if m:
        return (int(m[1][0]), int(m[1][1]))
    return None


def _daily_reward_popup(img) -> bool:
    """奖励弹窗判定（獲得道具 / 任務達成）：统一走 vision.reward_popup_ok。

    2026-12-21 00:01 事故（用户截图：任务页奖励没领到）：
      1. 「對戰聲援 / 30天禮物」页点行内「領取」先弹「任務詳情」确认窗
         （底部青色「達成！」按钮），点它之后才弹奖励弹窗；
      2. 奖励弹窗横幅 OCR 常读成「任達成！」（漏「務」），且没有
         「道具已被發送至禮物盒」正文（该正文只属于另一种活动任务弹窗）；
      3. 舊判据强制要求正文 → 恒 False → 奖励弹窗漏认、OK 不点、奖励不领。
    现在由 vision.reward_popup_ok 统一判：横幅（模板 giftbox_reward_dialog /
    quest_reward_banner + OCR 容错）+ 青蓝 OK 按钮，且先排除「任務詳情確認窗」。
    """
    return vision.reward_popup_ok(img) is not None


def _wait_reward_popup(timeout: float = 6.0) -> bool:
    """等待「獲得道具」奖励弹窗（模板 + OCR 双通道，跨页面通用）。

    2026-12-18：领奖点击后可能弹出**其它任务窗口**（典型为活动详情页
    「冬日佳節 主題特典卡活動」）。旧逻辑只认奖励弹窗，把跳页当成"没弹窗"
    空等满超时；这里用界面分类器识别到这类页面后立即返回 False，让上层
    及时按页面类型处理，不再误判"没点击上"。
    """
    deadline = time.time() + timeout
    last_img = None
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        last_img = img
        if _daily_reward_popup(img):
            return True
        # 弹出的是活动/任务详情页而非奖励弹窗：提前结束等待，避免空耗超时
        if vision.activity_event_page(img):
            _log("INFO", "等待奖励时弹出活动详情页（非奖励弹窗），结束本次等待")
            return False
        engine.sleep(0.4)
    # 自检留档：等待奖励超时，若停在未识别界面则留下证据
    diagnostics.snapshot_unknown("reward_popup_timeout", last_img, "等待奖励弹窗超时")
    return False


def _wait_claim_response(timeout: float = 2.6):
    """点完行内「領取」/「達成！」后等待结果。

    返回 (status, img)：
      - "reward"  : 出现了奖励弹窗（獲得道具 / 任務達成）→ 上层点 OK 并计数；
      - "confirm" : 出现「任務詳情（達成！）」确认弹窗 → 上层点「達成！」；
      - None      : 超时/无弹窗（锁定说明页、直接回列表等）。
    """
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        last = img
        if _daily_reward_popup(img):
            return "reward", img
        if vision.quest_claim_popup(img):
            return "confirm", img
        engine.sleep(0.35)
    return None, last


def _claim_reward_popups(max_popups: int = 40) -> int:
    """连点奖励弹窗的 OK，直到画面不再弹「獲得道具」。返回关闭的弹窗数。

    防重复：每次点 OK 后等画面真正切换（连续 2 帧不再命中才退出），
    避免动画期间的同一弹窗被数多次（用户反馈的「13 个」误判）。
    """
    n = 0
    miss = 0
    for _ in range(max_popups):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        # 领奖点击后弹出活动/任务详情页：旧逻辑把它当"没弹窗"空点 OK 锚点
        # (360,825)——该坐标在活动页上正落在任务行，会误点进任务、把界面带乱，
        # 最终被上层判成"出错/没点击上"。识别后用底部 X 安全关闭退回，再继续等弹窗。
        if vision.activity_event_page(img):
            close = tuple(config.anchor("activity_close_x") or [360, 1180])
            _log("INFO", f"领奖后弹出活动详情页，点底部 X {close} 关闭退回（不计为奖励弹窗）")
            engine.tap(int(close[0]), int(close[1]), delay=1.2)
            miss = 0
            engine.sleep(0.5)
            continue
        # 2026-12-21：若先弹「任務詳情（達成！）」确认窗，先点「達成！」才会出奖励弹窗
        if vision.quest_claim_popup(img):
            cpt = vision.quest_claim_button_point(img)
            if cpt:
                _log("INFO", f"领取时弹出任务详情确认窗（達成！），点 {list(cpt)} 领取")
                engine.tap(int(cpt[0]), int(cpt[1]), delay=1.0)
                miss = 0
                engine.sleep(0.5)
                continue
        # 2026-12-23：主题收藏页任务奖励弹窗（C2特别任务N + 奖励卡）退出键是
        # 底部圆形 X（同 giftbox_close），不是通用 OK；不识别它会把弹窗当无奖励
        # 空等/错点，故在通用奖励判定前单独处理。
        if vision.theme_task_reward_popup(img):
            x = tuple(config.anchor("giftbox_close") or [360, 1210])
            _log("INFO", f"主题任务奖励弹窗（底部 X）→ 点 X {list(x)} 关闭并计数")
            engine.tap(int(x[0]), int(x[1]), delay=1.2)
            n += 1
            miss = 0
            engine.sleep(0.5)
            continue
        if not _daily_reward_popup(img):
            miss += 1
            # 2026-12-21：奖励弹窗淡入约 1~2 秒，连续 3 帧（约 1.2s）都不是才退出，
            # 避免点在过渡帧上把刚弹出的「任務達成！」弹窗漏掉。
            if miss >= 3:
                break
            engine.sleep(0.4)
            continue
        miss = 0
        ok_pt = vision.dialog_ok_point(img) or \
            tuple(config.anchor("dialog_ok") or [360, 825])
        engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=0.9)
        n += 1
    return n


def _claim_row_buttons(max_rows: int = 10) -> int:
    """逐个点页面上每一行的「領取」按钮（任務頁 / 礼物盒行内奖励），返回领到的批次。

    用户 2026-12-12 实机：特級任務页「全部領取」是灰的，但每行右侧的「領取」
    是能点的（登入奖励、護照獎勵等）——只点「全部領取」会一条都领不到。
    每次点完都重新截图（点掉一行后列表上移），并对同一点位去重防死循环。

    2026-12-21 00:01 修复（任务奖励没领到的直接根因）：
      - 实机流程是两段：行内「領取」→「任務詳情」确认窗（底部「達成！」）
        → 点「達成！」→「任務達成！」奖励弹窗（OK）→ 回列表。旧版只等 4 秒
        奖励弹窗，等不到就把「達成！」按钮当成说明页 OK 点掉、随即 break，
        既不点奖励弹窗 OK 也不计数；「達成！」后列表行还会上移，旧的坐标去重
        (done 集合) 会把上移后的下一行当成"已点过"跳过。
      - 现在：点完「領取」后由 _wait_claim_response 区分 confirm / reward，
        确认窗点「達成！」，奖励弹窗点 OK 并计数，然后继续下一行；
        只有确认是锁定/说明项（列表仍在、无弹窗）才把该坐标加入 skip 后继续，
        领取成功绝不加入 skip（允许后续行上移到同一坐标继续领）。
    """
    n = 0
    skip = set()
    for _ in range(max_rows):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        pts = [p for p in vision.claim_row_points(img)
               if (p[0] // 24, p[1] // 24) not in skip]
        if not pts:
            break
        x, y = pts[0]
        _log("INFO", f"点行内「領取」{ [x, y] }")
        engine.tap(int(x), int(y), delay=1.2)
        status, img2 = _wait_claim_response(timeout=2.6)
        if status == "confirm":
            cpt = vision.quest_claim_button_point(img2)
            if cpt:
                _log("INFO", f"任务详情确认窗（達成！）→ 点 {list(cpt)} 领取")
                engine.tap(int(cpt[0]), int(cpt[1]), delay=1.0)
            status, img2 = _wait_claim_response(timeout=3.0)
        if status == "reward":
            ok_pt = vision.reward_popup_ok(img2) or vision.dialog_ok_point(img2) or \
                tuple(config.anchor("giftbox_reward_ok") or [360, 825])
            _log("INFO", f"奖励弹窗（任務達成/獲得道具）→ 点 OK {[int(ok_pt[0]), int(ok_pt[1])]}")
            engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=1.2)
            n += 1
            engine.sleep(0.5)
            continue
        # 未弹奖励：可能是锁定项说明页（開放條件）、活动详情页，或领取后列表刷新
        img = vision.decode(engine.shot())
        # 兜底：截图恰好卡在「達成！」确认窗上（例如确认后延时出弹窗）
        if vision.quest_claim_popup(img):
            cpt = vision.quest_claim_button_point(img)
            if cpt:
                _log("INFO", f"仍停在任務詳情确认窗（達成！）→ 点 {list(cpt)} 领取")
                engine.tap(int(cpt[0]), int(cpt[1]), delay=1.0)
                status, img = _wait_claim_response(timeout=2.6)
                if status == "reward":
                    ok_pt = vision.reward_popup_ok(img) or vision.dialog_ok_point(img) or \
                        tuple(config.anchor("giftbox_reward_ok") or [360, 825])
                    engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=1.2)
                    n += 1
                    engine.sleep(0.5)
                    continue
            img = vision.decode(engine.shot())
        if vision.activity_event_page(img):
            close = tuple(config.anchor("activity_close_x") or [360, 1180])
            _log("INFO", f"行内「領取」弹出活动详情页，点底部 X {close} 关闭退回并停止本页领取")
            engine.tap(int(close[0]), int(close[1]), delay=1.2)
            break
        if _find_claim_all(img) is not None or vision.claim_row_points(img):
            # 点了没弹奖励、列表仍在：锁定项/说明项（如未购买特級護照）。
            # 若画面上还有说明弹窗则先点 OK 关掉；然后跳过该坐标继续下一行。
            ok_pt = vision.dialog_ok_point(img)
            if ok_pt and not vision.claim_row_points(img):
                _log("INFO", "行内「領取」弹锁定/说明页，点 OK 返回并跳过该行")
                engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=1.0)
            else:
                _log("INFO", "行内「領取」为锁定/说明项，跳过该行继续")
            skip.add((x // 24, y // 24))
            continue
        ok_pt = vision.dialog_ok_point(img)
        if ok_pt:
            _log("INFO", "行内「領取」打开的是说明页（多为需购买護照的锁定奖励），点 OK 返回")
            engine.tap(int(ok_pt[0]), int(ok_pt[1]), delay=1.2)
            skip.add((x // 24, y // 24))
            continue
        _log("INFO", "行内「領取」后已离开任务列表，按返回")
        engine.back(delay=1.2)
        break
    return n


def _do_quest_claim_all() -> int:
    """在每日任务页点「全部领取」，做两次独立判断，返回确认的奖励弹窗总数。

    用户要求（2026-12-18 更新）：任务奖励分两次领——
      ① 第一次：单个任务各自的奖励；
      ② 第二次：完成多个任务后解锁的累计/达成奖励。
    因此不能在第一次点击后看到「已獲得所有報酬」就停，那会漏掉第二次。
    只有【连续两次点击都没有新奖励弹窗】才认定全部领完。

    按钮颜色判断（2026-12-18 用户要求「灰色时不需点击」）：
      - 亮绿 → 必点；
      - 明确灰色 → 直接跳过，不点击（省去无效点击与等待）；
      - unknown（礼物盒页样式不同 / 按钮形态无法确定）→ 仍点一次验证，
        避免误判漏领（点已领完的按钮是安全的，不消耗任何东西）。
    """
    all_btn = tuple(config.anchor("quest_claim_all") or [567, 1002])
    total = 0
    empty_streak = 0  # 连续「点了却没弹奖励」的次数

    # 单任务 + 累计奖励 + 交错空轮的容错 + 连续两次空确认即收手。
    # 实机存在「第1次空、第2次才弹奖励」的交错模式，故上限留 6 轮。
    # 空点击只点领取按钮、不消耗任何资源，多一两轮仅几秒，换取不漏领。
    MAX_ROUNDS = 6
    for round_no in range(MAX_ROUNDS):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        empty_kind = vision.claim_empty_hint(img)
        btn_pt = _find_claim_all(img)
        state_c = _claim_all_color_state(img, btn_pt)
        tap_pt = btn_pt or all_btn
        _log("INFO", f"「全部領取」第 {round_no+1} 次判断：颜色={state_c}，按钮={list(tap_pt)}，"
                     f"页面空态={empty_kind or '无'}")

        if btn_pt is None and state_c == "unknown":
            # 完全找不到按钮：只在首次、且确认停在「每日任務」子页时点顶部气泡展开。
            # 任务一览页没有气泡，乱点会误进任务卡片，必须用标题确认。
            on_daily = bool(vision.ocr_find(img, "每日任务", "每日任務", min_score=0.45))
            if round_no == 0 and on_daily:
                bubble = config.anchor("quest_claim_bubble") or [456, 178]
                engine.tap(bubble[0], bubble[1], delay=1.2)
                img = vision.decode(engine.shot())
                btn_pt = _find_claim_all(img)
                state_c = _claim_all_color_state(img, btn_pt)
                if btn_pt is None:
                    _log("INFO", "气泡展开后仍未找到「全部領取」按钮，跳过")
                    break
                tap_pt = btn_pt
            else:
                break

        # 2026-12-18 用户明确要求：明确灰色的「全部領取」不点击。
        # 2026-12-20 21:10 修正：实测标签点击后 1.6s 截图常抓到【加载过渡帧】——
        # 同一「30天禮物」页按钮稳定后是 green，过渡帧却判 gray 导致整页漏领、
        # 首页任务按钮一直绿。故 gray 必须【延时二次确认】仍灰才跳过：
        # 等按钮/页面稳定 1.2s 再截一帧重判，转绿则继续点击领取。
        if state_c == "gray":
            engine.sleep(1.2)
            img2 = vision.decode(engine.shot())
            btn2 = _find_claim_all(img2)
            state2 = _claim_all_color_state(img2, btn2)
            if state2 == "gray":
                _log("INFO", "「全部領取」按钮连续两次判灰，跳过点击（无可领奖励）")
                break
            _log("INFO", f"「全部領取」首次判灰但复核为 {state2}（加载过渡帧），继续领取")
            btn_pt, state_c, tap_pt = btn2, state2, (btn2 or all_btn)
        engine.tap(int(tap_pt[0]), int(tap_pt[1]), delay=1.6)
        popped = _claim_reward_popups()
        total += popped
        _log("INFO", f"第 {round_no+1} 次「全部領取」：确认 {popped} 个奖励弹窗")

        if popped > 0:
            empty_streak = 0
        else:
            empty_streak += 1

        # 连续两次点击都没有新奖励 → 单任务奖励与累计奖励都已领完
        if empty_streak >= 2:
            _log("INFO", "连续两次「全部領取」无新奖励，认定全部领完")
            break

        engine.sleep(0.6)

    # 兜底：每行右侧的单独「領取」（特級任務/護照獎勵等，「全部領取」管不到）。
    # 2026-12-15 默认关闭：实机「全部領取」已一次领完，行内「領取」打开的是
    # 「需購買特級護照」说明页（无效点击 + 返回，约 8 秒）。旧版可在设置里开启。
    if config.get("claim_row_buttons", False):
        row_got = _claim_row_buttons()
        if row_got:
            total += row_got
            _log("INFO", f"行内「領取」另领到 {row_got} 项")
    else:
        _log("INFO", "跳过行内逐条「領取」（默认「全部領取」已一次领完）")
    if total:
        _log("INFO", f"✅ 全部领取完成，共 {total} 个奖励弹窗")
    else:
        _log("INFO", "没有可领取的任务奖励（今日已领完或未达成）")
    return total


def _wait_quest_subpage(timeout: float = 8.0) -> bool:
    """等待进入某个任务子页（每日任務 / 社群週任務 / 特級任務 / 全部領取）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.ocr_find(img, "每日任務", "每日任务", "社群週任務", "社群周任务",
                           "特級任務", "特级任务", "全部領取", "全部领取",
                           "已達成的任務", "已达成的任务", min_score=0.4):
            return True
        engine.sleep(0.4)
    return False


def _back_to_quest_list(timeout: float = 6.0) -> bool:
    """从任务子页点底部「一覽」标签退回任务一览。"""
    tab = config.anchor("quest_list_tab") or [150, 1093]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.ocr_find(img, "任務一覽", "任务一览", "任務一覺", "任务一觉", "任務一", "任务一", min_score=0.4):
            return True
        engine.tap(tab[0], tab[1], delay=1.2)
        engine.sleep(0.4)
    return False


def _claim_quest_alert_cards(max_cards: int = 3) -> int:
    """任务一览：点带红感叹号的卡片进去，把能领的奖励领完再退回一览。

    用户 2026-12-12：一览界面看到红色感叹号 = 有新任务或有奖励要领取 → 点进去看；
    是奖励就点「全部領取」（两轮颜色判断 + 弹窗确认）；是未完成的新任务则不做，
    记日志后退出。每张卡片只处理一次，最多 MAX 张，绝不无限循环。
    """
    total = 0
    done_rows = set()
    for _ in range(max_cards):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if not vision.ocr_find(img, "任務一覽", "任务一览", "任務一覺", "任务一觉", "任務一", "任务一", min_score=0.4):
            break
        marks = [m for m in vision.quest_alert_marks(img)
                 if (m[0] // 120, m[1] // 120) not in done_rows]
        if not marks:
            _log("INFO", "任务一览未发现红色感叹号（无新任务/可领奖励）")
            break
        x, y = marks[0]
        done_rows.add((x // 120, y // 120))
        _log("INFO", f"任务一览发现红感叹号 {[x, y]}，点进去查看")
        engine.tap(int(x), int(min(1270, y + 90)), delay=2.5)
        if not _wait_quest_subpage(timeout=8.0):
            _log("WARN", "点进去后未识别到任务子页，退回一览")
            _back_to_quest_list()
            continue
        if _act_pass_not_owned(vision.decode(engine.shot())):
            _log("INFO", "点进的红感叹号卡片为未购买特级护照的「特级任务」页，跳过领取")
            _back_to_quest_list()
            continue
        got = _do_quest_claim_all()
        total += got
        if got == 0:
            _log("INFO", "该任务页没有可点的「全部領取」（多为未完成的新任务），不做任务，退回一览")
        _back_to_quest_list()
    return total


def _open_quest_page_from_home() -> bool:
    """从主界面点「任务」悬浮按钮进入任务页（任意子页）。返回是否进入成功。

    用户 2026-12-12：首页任务按钮亮绿色 = 有任务奖励可领，红感叹号 = 有新任务/奖励。
    按钮位置用图像识别（青色块中心）拿，比固定锚点准；旧 quest=[494,1240] 是
    底部「对战」图标，点错页面。
    用户 2026-12-27：按钮为白色（未亮绿）时直接返回 False 不点进去——没有可领
    奖励，进任务页逐标签空跑只会白耗约 40 秒/号；仅当按钮既非绿色也非白色
    （状态未知，可能被气泡遮挡）时才保留旧锚点兜底点击。
    """
    himg = vision.decode(engine.shot())
    tb = vision.home_task_button(himg)
    if tb:
        _log("INFO", f"首页任务按钮：亮绿色={tb['active']}，红感叹号={tb['dot']}，点({tb['x']},{tb['y']})")
        task_btn = (tb["x"], tb["y"])
    else:
        white_pt = vision.home_task_button_white(himg)
        if white_pt is not None:
            # 2026-12-27 用户要求：任务按钮是白色（未亮绿）说明没有可领奖励，
            # 不必点进任务页逐标签空跑（实机每号白耗约 40 秒、0 项领取）。
            _log("INFO", f"首页任务按钮为白色 {list(white_pt)}（未亮绿=无可领奖励），不进入任务页")
            return False
        # 按钮既非亮绿也非白色：可能被气泡/弹窗遮挡或画面异常，保留旧锚点兜底
        _log("INFO", "首页任务按钮状态未知（非绿非白），按锚点点击兜底")
        task_btn = tuple(config.anchor("home_task_float") or [640, 1110])
    engine.tap(task_btn[0], task_btn[1], delay=2.5)
    # 不调用 dismiss_dialogs：它可能把顶部的「领取」气泡关掉。
    if _wait_daily_quest_page(timeout=10.0):
        return True
    # 2026-12-20 实机兜底：任务按钮点进的是活动详情页（如「銀海傳說 對戰聲援」），
    # 标题 OCR 逐帧波动会让等待函数漏判。这里用结构/分类多重判据再确认一次，
    # 绝不能因为单帧 OCR 抖动就把整个①领奖环节跳过。
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        kind = vision.classify_screen(img).get("kind")
        if (_act_on_quest_page_loose(img)
                or kind in (vision.SCREEN_QUEST_OVERVIEW, vision.SCREEN_QUEST_SUB,
                            vision.SCREEN_ACTIVITY)):
            _log("INFO", f"进入任务页兜底确认：kind={kind}")
            return True
        engine.sleep(0.4)
    return False


def _claim_activity_badge_rewards() -> int:
    """切到任务「一覽」标签，领完所有带红色感叹号的活动/任务奖励。

    一覽页没有「全部領取」按钮，必须逐张卡片点进去领；这里先确保停在一覽，
    再复用 `_claim_quest_alert_cards`（内部对未完成的红点任务只记录不执行）。
    由 `_claim_all_quest_tabs` 在标签识别漏掉「一覽」时兜底调用，避免重复第二遍。
    """
    img = vision.decode(engine.shot())
    tab = next((t for t in vision.quest_tab_points(img)
                if "覽" in t["name"] or "览" in t["name"]), None)
    if tab:
        _log("INFO", f"切到任务标签「{tab['name']}」{ [tab['x'], tab['y']] } 领取活动奖励")
        engine.tap(int(tab["x"]), int(tab["y"]), delay=1.8)
        engine.sleep(0.6)
    return _claim_quest_alert_cards(max_cards=4)


def task_claim_all_rewards():
    """一键领取全部可领奖励（只领取，不消耗任何资源）。

    用户 2026-12-12：「不止领每日奖励，直接领所有奖励」。覆盖三个来源：
    ① 任务页：各标签（每日 / 社群週 / 特級）「全部領取」+ 行内「領取」，
       以及「一覽」页带红色感叹号的活动奖励——同属于任务页一个环节，不重复进入；
    ② 右上角礼物盒：好友赠送礼物 + 领取后自动开包；
    ③ 商店「每日礼物」免费道具组合。
    顺序：2026-12-19 用户要求先任务、后礼物盒——礼物盒自带开包流程会把页面
    停在中间态，先领任务可避免任务页被开包流程波及（历史多次卡死的诱因）。
    每个环节都幂等：已领完的页面在识别到空态/灰色按钮后快速跳过；
    同一轮运行内不重复进同一页面（与独立的礼物盒/商店任务共享领取备忘）。
    """
    global _theme_badge_stuck
    _theme_badge_stuck = False
    key = "task_daily_rewards"
    state.task_start(key, "领取全部奖励")
    engine.begin_task(max_actions=420)
    _log("INFO", "=== 开始：领取全部奖励（任务页含活动红点 / 礼物盒 / 商店）===")
    got = opened = quests = 0
    shop = False
    try:
        # ① 任务页（各标签全部领取 + 一覽红感叹号活动奖励）
        # 2026-12-19 22:30 用户要求：先领任务奖励，再领礼物盒奖励。
        # 礼物盒领取后自带的开包流程容易把页面停在开包中间态，先领任务可
        # 避免任务页被开包流程的震荡波及（历史多次卡死均发生在礼物盒开包后）。
        if _claim_was("quests"):
            _log("INFO", "任务页奖励本轮已领取过，跳过①")
        elif not _go_home_checked():
            _log("WARN", "未确认在主界面，跳过任务页奖励领取")
        else:
            state.set_step("进入任务页领取", 62)
            if not _open_quest_page_from_home():
                _log("INFO", "未进入任务页（按钮白色=无奖励可领，或进入失败），跳过①")
            else:
                quests = _claim_all_quest_tabs()
                _claim_mark("quests")
                _log("INFO", f"① 任务页：领到 {quests} 项奖励（含一覽活动红点）")

        # ② 礼物盒（入口自带 _go_home，从任务页返回后再进安全）
        if not config.get("claim_all_include_giftbox", True):
            _log("INFO", "设置已关闭「包含礼物盒」，跳过②")
        elif _claim_was("giftbox"):
            _log("INFO", "礼物盒本轮已由独立任务领取过，跳过②")
        else:
            state.set_step("领取礼物盒", 40)
            got, opened, loaded = _claim_giftbox_flow()
            if loaded:
                _claim_mark("giftbox")
            _log("INFO", f"② 礼物盒：领取 {got} 批，开包 {opened} 包")

        # ③ 商店每日礼物：游戏已取消该功能，默认关闭（缺键时也按关闭处理）
        if not config.get("claim_all_include_shop", False):
            _log("INFO", "商店每日礼物已无此功能，跳过③")
        elif _claim_was("shop_gift"):
            _log("INFO", "商店每日礼物本轮已由独立任务领取过，跳过③")
        elif not _go_home_checked():
            _log("WARN", "未确认在主界面，跳过商店每日礼物")
        else:
            state.set_step("领取商店每日礼物", 90)
            if _open_shop_from_home():
                _ensure_shop_ticket_top()
                shop = _claim_shop_daily_gift(close_shop=True)
                _claim_mark("shop_gift")
                _log("INFO", f"③ 商店每日礼物：{'已领取' if shop else '无免费礼物/今日已兑换'}")
            else:
                _log("WARN", "商店加载超时，跳过③")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"领取全部奖励异常：{e}")

    # 收尾回主界面：停留在一覽/商店/礼物盒会让后续任务从错页开始
    try:
        _go_home()
    except (AbortTask, TimeoutError, ADBError):
        pass
    # 2026-12-20 21:10 事故修复：闭环收敛——以「首页任务按钮转灰」为最终完成条件。
    # 旧版只记录按钮状态就结束，即便稳定为绿色（仍有奖励）也直接收工，导致漏领。
    # 新版：按钮稳定为绿 → 重新进任务页补领，最多 RECLAIM_MAX 轮；每轮必须有实得，
    # 否则判为「识别盲区」停止空转。按钮转灰才认定全部领完。
    try:
        tb = _wait_home_button_stable()
        RECLAIM_MAX = 3
        # 2026-12-23：若首页任务按钮仍亮是因为右下角「主題收藏」通知红点（游戏自身
        # 通知标签，进入页面/领完主题奖励后仍不消失的已知问题），则不再重复整轮补领
        # （每轮要重扫全部标签约 2 分钟，徒劳且会反复提示卡住）。
        if tb is not None and _theme_badge_stuck:
            _log("INFO", "首页任务按钮仍亮为「主題收藏」通知红点所致（游戏通知标签，进入/领取后不消失），"
                         "确认任务奖励已领完，跳过补领循环")
        else:
            for rnd in range(RECLAIM_MAX):
                if tb is None:
                    _log("INFO", "首页任务按钮已转灰，任务奖励确认领完")
                    break
                _log("INFO", f"首页任务按钮仍为绿色（第 {rnd+1}/{RECLAIM_MAX} 轮补领），重新进任务页找漏领")
                if not _go_home_checked():
                    _log("WARN", "补领前未能回到主界面，停止补领")
                    break
                if not _open_quest_page_from_home():
                    _log("WARN", "补领未能进入任务页，停止补领")
                    break
                extra = _claim_all_quest_tabs()
                quests += extra
                if extra:
                    _log("INFO", f"第 {rnd+1} 轮补领又领到 {extra} 项")
                try:
                    _go_home()
                except (AbortTask, TimeoutError, ADBError):
                    pass
                tb = _wait_home_button_stable()
                if not extra:
                    _log("WARN", "本轮补领未领到任何奖励但按钮仍绿，疑为锁定项/识别盲区，停止补领避免空转")
                    break
    except (AbortTask, TimeoutError, ADBError):
        pass

    parts = []
    if got or opened:
        parts.append(f"礼物盒 {got} 批" + (f"/开包 {opened} 包" if opened else ""))
    if quests:
        parts.append(f"任务页 {quests} 项")
    if shop:
        parts.append("商店礼物")
    hit = bool(parts)
    msg = "已领取：" + "，".join(parts) if hit else "暂无可领取奖励（各页面均已领完）"
    state.task_done(key, "success" if hit else "skipped", msg)
    _log("INFO", f"=== 全部奖励结束：{msg} ===")


# ============ 4. 商店每日礼物 ============
def _ensure_shop_ticket_top():
    """把商店规范化到「票券」标签的顶部：每日礼物与沙漏都在此页签。

    实机发现：商店会记住上次停留的页签/滚动位置，可能停在「特別」页或底部，
    导致顶部「免費」按钮与「每月更新：沙漏」都识别不到。进入商店后先强制复位。
    """
    # 1) 点「票券」标签（顶部 tab，y≈1018），确保不在「特別」页
    tab = config.anchor("shop_tab_ticket") or [160, 1018]
    engine.tap(tab[0], tab[1], delay=1.2)
    # 2) 向上滚回顶部（每日礼物区），有限次数
    up_from = config.anchor("shop_scroll_down_to") or [360, 400]
    up_to = config.anchor("shop_scroll_down_from") or [360, 900]
    for _ in range(5):
        img = vision.decode(engine.shot())
        if vision.match_template(img, "shop_free_button", threshold=0.78) or \
           vision.match_template(img, "shop_redeemed", threshold=0.8):
            return
        engine.swipe(up_from[0], up_from[1], up_to[0], up_to[1], duration=600, delay=0.8)


def _wait_shop_loaded(timeout: float = 20.0) -> bool:
    """等待商店页真正加载完（不是骨架屏）。

    实机：商店首屏要 8~12 秒才从骨架屏变为内容页，模板 shop_loaded 8 秒必超时。
    这里既认模板也认 OCR「商店／兑换处」，并额外确认「每日禮物」已出现。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        # 主界面商店入口也有「商店／兌換處 / 可領取每日禮物」字样，不能当已进商店
        if vision.match_template(img, "home_banner", 0.7):
            engine.sleep(0.5)
            continue
        tpl = vision.match_template(img, "shop_loaded", 0.65)
        ocr_ok = vision.ocr_find(img, "商店／", "商店/", "兑换处", "兌換處", min_score=0.4)
        shop_tab = vision.ocr_find(img, "票券", "票卷", "特別", "特别", "每月更新",
                                   min_score=0.4)
        if (tpl or (ocr_ok and shop_tab)) and \
           vision.ocr_find(img, "每日禮物", "每日礼物", min_score=0.4):
            return True
        engine.sleep(0.5)
    return False


def _claim_shop_daily_gift(close_shop: bool = True) -> bool:
    """领取商店「每日礼物」免费道具组合（幂等，只领免费，绝不消耗票券/沙漏）。

    供「商店每日礼物」独立任务和「每月沙漏兑换」顺带领取共用。
    前提：调用方已进入商店页。返回是否确认领取成功。

    实机布局（720x1280）：每日礼物在页面顶部，免费道具组合下方有「免費」按钮
    （y≈707），领取后按钮变为「已兌換」。红点仅作提示，不单独点击。
    """
    got = False
    try:
        if not _wait_shop_loaded(timeout=20.0):
            _log("WARN", "商店页面加载超时，跳过每日礼物")
            return False

        img = vision.decode(engine.shot())
        # 幂等：顶部每日礼物以是否存在「免費」按钮判断；无免费按钮即视为已兌換/未开放
        free = vision.match_template(img, "shop_free_button", threshold=0.78)
        if not free:
            _log("INFO", "每日礼物无「免費」按钮（今日已兌換或未开放），跳过")
            return False

        # 实机关键点（2026-12-12 标定）：点下方「免費」小按钮不生效，
        # 必须点【礼包图片区域】(约 x=170,y=500) 才会弹「已完成兌換！」。
        gift_pt = config.anchor("shop_daily_gift") or [160, 500]
        engine.tap(gift_pt[0], gift_pt[1], delay=2.5)
        # 若首次没弹窗，再点礼包图中心一次
        if not vision.ocr_find(vision.decode(engine.shot()), "已完成兌換", "已完成兑换", min_score=0.4):
            engine.tap(170, 500, delay=2.0)

        # 等待"已完成兌換！"弹窗 -> 点 OK -> 确认页面变为"已兌換"
        done = _wait_template("shop_claim_done", timeout=6.0, desc="兑换完成弹窗") or \
            _wait_ocr("已完成兌換", "已完成兑换", timeout=4.0)
        if done:
            dialog_ok = config.anchor("shop_claim_dialog_ok") or [360, 850]
            engine.tap(dialog_ok[0], dialog_ok[1], delay=1.5)
            got = True
            _log("INFO", "✅ 已领取商店每日礼物（弹窗确认）")
        else:
            _log("WARN", "未出现兑换完成弹窗，按未领取处理")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"每日礼物领取异常：{e}")
    finally:
        if close_shop:
            close = config.anchor("shop_close") or [360, 1210]
            engine.tap(close[0], close[1], delay=1.0)
    return got


def _open_shop_from_home() -> bool:
    """从主界面进入商店：优先识别「可領取每日禮物」/「商店／兌換處」再点。

    批量运行时旧固定坐标 [530,915] 会落到得卡挑战入口，导致「商店加载超时」。
    这里每次进店前都重新做 OCR 定位，失败就回主界面重试（最多 3 次）。
    """
    for attempt in range(3):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        pt = vision.shop_entry_point(img)
        if pt:
            _log("INFO", f"识别到主界面每日礼物商店入口 {pt}，点击进入（第 {attempt+1} 次）")
            engine.tap(int(pt[0]), int(pt[1]), delay=2.0)
        else:
            shop = config.anchor("shop_entry") or [530, 915]
            _log("WARN", f"未识别到商店入口文字，按锚点 {shop} 兜底")
            engine.tap(shop[0], shop[1], delay=2.0)
        if _wait_shop_loaded(timeout=20.0):
            return True
        _log("WARN", f"进入商店失败（第 {attempt+1} 次），回主界面重试")
        try:
            _go_home()
        except (TimeoutError, AbortTask, ADBError):
            pass
    return False


def task_shop_daily_gift():
    """领取商店"每日礼物"免费道具组合（每天刷新，独立任务）。"""
    state.task_start("task_shop_daily_gift", "商店每日礼物")
    engine.begin_task()
    _log("INFO", "=== 开始：商店每日礼物 ===")
    if _claim_was("shop_gift"):
        msg = "本轮已由「领取全部奖励」处理，跳过"
        _log("INFO", msg)
        state.task_done("task_shop_daily_gift", "skipped", msg)
        return
    got = False
    try:
        if not _go_home_checked():
            _log("WARN", "未确认在主界面，跳过商店每日礼物")
            state.task_done("task_shop_daily_gift", "skipped", "未确认主界面")
            return
        state.set_step("进入商店", 60)
        if not _open_shop_from_home():
            _log("WARN", "商店页面加载超时，跳过每日礼物")
            state.task_done("task_shop_daily_gift", "skipped", "商店加载超时")
            return
        _ensure_shop_ticket_top()
        got = _claim_shop_daily_gift(close_shop=True)
        _claim_mark("shop_gift")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"商店每日礼物异常：{e}")
    msg = "已领取商店每日礼物" if got else "无免费礼物或未确认领取，已跳过"
    state.task_done("task_shop_daily_gift", "success" if got else "skipped", msg)
    _log("INFO", f"=== 商店每日礼物结束：{msg} ===")


# ============ 5. 每月沙漏兑换 ============
def _locate_monthly_section(max_swipes=4) -> bool:
    """向下滚动定位「每月更新：沙漏」标题（有限次数，命中即停）。"""
    sw = config.anchor("shop_scroll_down_from") or [360, 900]
    sw2 = config.anchor("shop_scroll_down_to") or [360, 400]
    for _ in range(max_swipes):
        img = vision.decode(engine.shot())
        if vision.match_template(img, "shop_monthly_section", threshold=0.8):
            return True
        engine.swipe(sw[0], sw[1], sw2[0], sw2[1], duration=700, delay=1.2)
    return False


def task_monthly_hourglass():
    """每月限购沙漏兑换（每月 1 号刷新）。

    周期算法（参考各助手的每周/每月任务）：用「周期标识」持久化到 logs/periodic_tasks.json。
    - 本月已完成 → 直接跳过，不再进商店（省时间）；
    - 跨月（月初）→ 重新进商店检查游戏内「已兌換」状态：
        · 游戏里已兌換 → 记录本周期完成，本月不再重复；
        · 未兌換且开启 allow_spend → 实际兑换并记录；
        · 未兌換但校准模式 → 不消耗、不记录，下次仍会再试。

    每日礼物是【每日刷新】，与本任务周期无关，始终顺带幂等领取一次。
    """
    state.task_start("task_monthly_hourglass", "每月沙漏兑换")
    engine.begin_task()
    period = config_module.current_period("monthly")
    _log("INFO", f"=== 开始：每月沙漏兑换（周期 {period}）===")

    allow_spend = bool(config.get("monthly_allow_spend", False))
    cap = int(config.get("monthly_spend_cap", 30))
    spent = 0
    got = 0

    # ---- 周期判断：本月已完成则整段跳过 ----
    if config_module.period_done("monthly_hourglass", "monthly"):
        msg = f"本月（{period}）沙漏已兑换过，跳过（下月初自动再执行）"
        _log("INFO", msg)
        state.task_done("task_monthly_hourglass", "skipped", msg)
        _log("INFO", f"=== 每月沙漏结束：{msg} ===")
        return

    try:
        if not _go_home_checked():
            _log("WARN", "未确认在主界面，跳过每月沙漏")
            return
        state.set_step("进入商店", 62)
        if not _open_shop_from_home():
            _log("WARN", "商店页面加载超时，跳过每月沙漏")
            return
        engine.dismiss_dialogs()
        # 规范化到「票券」页顶部，避免停在「特別」页或底部导致识别失败
        _ensure_shop_ticket_top()

        # 1) 顺带领取当天每日礼物（幂等；每日刷新，与本任务周期无关）
        state.set_step("顺带领取每日礼物", 64)
        gift = _claim_shop_daily_gift(close_shop=False)
        _log("INFO", f"每日礼物顺带处理：{'已领取' if gift else '已兌換/无需领取'}")
        engine.dismiss_dialogs()
        if not _wait_shop_loaded(timeout=8.0):
            _log("WARN", "领取礼物后商店页未恢复，跳过沙漏识别")
            return

        # 2) 定位"每月更新：沙漏"标题
        state.set_step("定位每月沙漏区块", 66)
        found = _locate_monthly_section(max_swipes=4)
        if not found:
            _log("WARN", "未定位到'每月更新：沙漏'标题，按坐标兜底尝试")

        # 3) 识别第一行沙漏：彩色開包沙漏(左,x≈138)、 yellow 挑戰沙漏(中,x≈360)、
        #    彩色開包沙漏×6(右,x≈581)，「已兌換」按钮在 y≈838。按 x 列映射状态，
        #    比固定锚点距离更稳（锚点 y=610 指向图标，不与按钮重合）。
        img = vision.decode(engine.shot())
        redeemed = vision.match_template_all(img, "shop_redeemed", threshold=0.8, min_distance=60)
        _log("INFO", f"沙漏页检测到 {len(redeemed)} 个「已兌換」按钮：{redeemed}")
        redeemed_cols = set()
        for (cx, cy) in redeemed:
            if cy < 0 or cy > 1280:
                continue
            if cx < 235:
                redeemed_cols.add("color")
            elif cx < 470:
                redeemed_cols.add("yellow")
            else:
                redeemed_cols.add("color6")

        row1 = []
        if config.get("monthly_buy_color"):
            row1.append(("color", "彩色 開包沙漏", config.anchor("shop_month_color_pack")))
            row1.append(("color6", "彩色 開包沙漏×6", config.anchor("shop_month_color_x6")))
        if config.get("monthly_buy_yellow"):
            row1.append(("yellow", "黃色 挑戰沙漏", config.anchor("shop_month_yellow_pack")))

        for key, label, pt in row1:
            if state.should_stop():
                raise AbortAll("用户请求停止")
            if spent >= cap:
                _log("WARN", f"已达券上限 {cap}，停止兑换")
                break
            if key in redeemed_cols:
                _log("INFO", f"{label}：已兌換 → 跳过")
                continue
            _log("INFO", f"{label}：未兌換（识别为可兑换）")
            if not allow_spend:
                _log("INFO", "（识别校准模式，未实际兑换、未消耗票券）")
                continue
            # 实际兑换：点击沙漏图标 -> 弹窗判断 -> 确认（仅在显式开启 allow_spend 时执行）
            if pt:
                engine.tap(pt[0], pt[1], delay=2.5)
            if _wait_template("shop_redeemed", timeout=2.0, threshold=0.8):
                engine.tap(*(config.anchor("shop_dialog_close") or [360, 1030]), delay=1.2)
                continue
            ok = config.anchor("shop_ok_button") or [520, 904]
            engine.tap(ok[0], ok[1], delay=2.5)
            engine.dismiss_dialogs()
            got += 1
            spent += 2  # 保守估算
            _log("INFO", f"✅ 兑换 {label}（累计 {got} 项，约 {spent} 券）")
            close = config.anchor("shop_dialog_close") or [360, 1030]
            engine.tap(close[0], close[1], delay=1.5)

        # 4) 第二行「黃色 挑戰沙漏×6」：需再向下滚动才完整可见。
        #    本次仅识别其状态，不触碰下方「特別商店券 300」等非沙漏项。
        if config.get("monthly_buy_yellow"):
            state.set_step("识别第二行黄色沙漏", 68)
            sw = config.anchor("shop_scroll_down_from") or [360, 900]
            sw2 = config.anchor("shop_scroll_down_to") or [360, 400]
            engine.swipe(sw[0], sw[1], sw2[0], sw2[1], duration=700, delay=1.2)
            img2 = vision.decode(engine.shot())
            # 第二行左侧若出现「已兌換」即本月已兑，否则为价格按钮（未兑）
            r2 = vision.match_template_all(img2, "shop_redeemed", threshold=0.8, min_distance=60)
            y6_redeemed = any(cx < 300 for (cx, cy) in r2)
            if y6_redeemed:
                _log("INFO", "黃色 挑戰沙漏×6：已兌換 → 跳过")
            else:
                _log("INFO", "黃色 挑戰沙漏×6：未兌換（识别为可兑换，本次不实际兑换）")

        close = config.anchor("shop_close") or [360, 1210]
        engine.tap(close[0], close[1], delay=1.0)

        # 5) 周期记录（参考每周/每月任务算法）：只要本月已进商店完成过一次判断，
        #    就记录本周期；下次要等月初（周期标识变化）才会再进去。
        #    - 实际兑换过 → 必然记录；
        #    - 校准模式（未实际兑换）→ 也记录，避免天天白跑商店。
        row_keys = {k for k, _, _ in row1}
        all_redeemed = bool(row_keys) and row_keys.issubset(redeemed_cols)
        if got > 0 or all_redeemed or not allow_spend:
            config_module.mark_period_done("monthly_hourglass", "monthly")
            if got > 0:
                reason = f"兑换 {got} 项"
            elif all_redeemed:
                reason = "游戏内本月已全部兌換"
            else:
                reason = "校准模式已判断本月状态（未实际兑换）"
            _log("INFO", f"已记录本周期（{period}）沙漏：{reason}，下月初才会重新进入")
        else:
            _log("INFO", "本月沙漏本次未处理完，暂不记录周期")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"每月沙漏兑换异常：{e}")

    msg = (f"兑换 {got} 项沙漏（约 {spent} 券），已记录本周期" if got
           else "本月沙漏已兌換或识别完成")
    state.task_done("task_monthly_hourglass", "success" if got else "skipped", msg)
    _log("INFO", f"=== 每月沙漏结束：{msg} ===")


# ============ 6. 礼物盒领取 ============
def _giftbox_pack_open_state(img) -> bool:
    """礼物盒领取后是否出现了「开包界面」（横向滑动来开封 / 多包选择 / 开封按钮）。

    用户 2026-12-12：礼物盒里可能出现开包任务，点全部领取后会跳到开包界面，
    需要用正常开包流程处理。这里只做「确实在开包界面」的严格判定，普通道具
    奖励（获得道具弹窗）不算，避免误触发。
    """
    if vision.ocr_find(img, "滑動來開封", "横向滑動", "橫向滑動", min_score=0.4):
        return True
    # 2026-12-18：浅灰提示字 OCR 读不出时，用图像特征兜底（亮绿横条 + 浅蓝背景）
    if vision.pack_slide_open_page(img):
        return True
    if vision.ocr_find(img, "想開封", "點擎想", min_score=0.4):
        return True
    # 卡包详情页带开封按钮（点了开包券后落到这里，等用户点「開封」）
    if vision.has_bottom_nav(img) and _find_pack_open_button(img):
        return True
    return False


def _drive_giftbox_packs(max_packs: int = 10) -> int:
    """礼物盒领取后若进入开包界面，连续开包直到不再出现开包界面。

    返回实际开封包数。开包全程复用与免费抽卡相同的 _drive_pack_open()，
    其内部的沙漏弹窗保护、卡住检测同样生效，绝不消耗沙漏。
    """
    opened = 0
    for _ in range(max_packs):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        engine.sleep(0.6)
        img = vision.decode(engine.shot())
        st = _pack_open_state(img)
        # 2026-12-18：开包中间页（结果/图鉴/翻牌/选包/详情）不能再被提前 break。
        # 原判据只信 `_pack_open_state`，一旦它把开包页误判成 home/other，就直接
        # 跳过开包（日志「开包 0 包」），画面随后卡在开包页。这里叠加结构判据兜底。
        if not _giftbox_pack_open_state(img) and not _in_pack_open_flow_page(img) \
           and st not in ("slide", "pick", "skip", "result", "register", "collection"):
            # 自检留档：若停在一个「有内容却认不出」的界面（非礼物盒空态/首页），
            # 留下证据供事后补判据；正常结束（无更多奖励）不会命中这里的可疑条件。
            try:
                cls = vision.classify_screen(img)
                if cls.get("kind") == "unknown" and vision.ocr_texts(img):
                    diagnostics.snapshot_unknown("giftbox_after_claim_unknown", img,
                                                 f"领奖后画面无法识别，开包状态={st}")
            except Exception:
                pass
            break
        _log("INFO", f"礼物盒后出现开包界面（状态={st}），执行第 {opened + 1} 次开包")
        # 卡包详情页需先点开封按钮；其余状态（slide/pick/…）由 _drive_pack_open 自行处理
        if st == "detail":
            btn = _find_pack_open_button(img)
            if btn:
                engine.tap(btn[1][0], btn[1][1], delay=2.0)
                engine.sleep(1.0)
                if _detect_hourglass_cost(vision.decode(engine.shot())):
                    _log("WARN", "⛔ 礼物盒开包出现消耗彩色沙漏提示，停止（不消耗）")
                    break
            else:
                break
        if not _drive_pack_open():
            _log("WARN", "礼物盒开包流程未完成，停止后续开包")
            break
        opened += 1
        _log("INFO", f"✅ 礼物盒开包完成（第 {opened} 包）")
    return opened


def _wait_giftbox_page(timeout: float = 8.0) -> bool:
    """等待礼物盒页面（标题「禮物盒」），模板 + OCR 双通道。

    新版页面标题样式改过，旧模板易失配，OCR「禮物盒」更稳。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.match_template(img, "giftbox_title", 0.7) or \
           vision.ocr_find(img, "禮物盒", "礼物盒", min_score=0.4):
            return True
        engine.sleep(0.4)
    return False


def _handle_giftbox_thanks(rounds: int = 2) -> bool:
    """礼物盒领取好友礼物后可能弹「向他說謝謝」→ 点「謝謝」按钮。

    用户 2026-12-12：「如果弹出界面要谢谢就点谢谢」。最多处理两轮
    （点完还可能有一次确认），识别不到就返回，绝不影响后续开包流程。
    """
    done = False
    engine.sleep(1.0)   # 等弹窗动画
    for _ in range(rounds):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        pt = vision.giftbox_thanks_point(img)
        if not pt:
            break
        engine.tap(int(pt[0]), int(pt[1]), delay=1.5)
        _log("INFO", f"礼物盒：弹窗要求道谢，已点「謝謝」{list(pt)}")
        done = True
        engine.sleep(0.8)
    return done


def _giftbox_claim_once(prefer_all: bool = True):
    """点一次「全部領取」（prefer_all=False 时点行内「領取」），处理弹窗/道谢。

    返回 (领到的批次数, 是否真的点了东西)。
    用户 2026-12-12 真机跑通：礼物盒页的「全部領取」是白药丸+淡蓝阴影，
    **没有亮绿发光**，所以绝不能用颜色判灰来跳过，只能「点了再看结果」。
    """
    img = vision.decode(engine.shot())
    pt = _find_claim_all(img) if prefer_all else None
    if pt is None:
        rows = vision.claim_row_points(img)
        pt = rows[0] if rows else None
        prefer_all = False
    if pt is None:
        return 0, False
    _log("INFO", f"礼物盒点{'「全部領取」' if prefer_all else '行内「領取」'} {list(pt)}")
    engine.tap(int(pt[0]), int(pt[1]), delay=2.0)
    # 先处理「向他說謝謝」弹窗（可能在奖励弹窗之前或之后）
    _handle_giftbox_thanks()
    n = 0
    if _wait_reward_popup(timeout=6.0):
        ok_pt = vision.dialog_ok_point(vision.decode(engine.shot())) or \
            tuple(config.anchor("giftbox_reward_ok") or [360, 825])
        engine.tap(ok_pt[0], ok_pt[1], delay=1.5)
        n = 1
        _handle_giftbox_thanks()
    # 2026-12-18：领奖后可能连弹「開封卡牌包時結束了遊戲，但卡牌已正常獲得」
    # /「雖結束了遊戲，但道具已正常獲得」两个 OK 弹窗（上次开包被中断遗留）。
    # 它们共享通用 dialog_ok_point，用 dismiss_dialogs 一次清空，否则后续会把
    # 弹窗误当开包页/主界面，全部落空并卡住。
    engine.dismiss_dialogs(max_times=4)
    return n, True


def _claim_giftbox_flow():
    """礼物盒领取主体（不写任务状态，供独立任务与「领取全部奖励」共用）。

    用户 2026-12-12：进页面直接点下面的「全部领取」；弹窗要谢谢就点谢谢，
    出卡包就自动开包（可能不止一次）。
    返回 (领取批次数, 开包数, 是否成功打开礼物盒页)。
    """
    got = 0
    opened = 0
    # 2026-12-14：活动页转场瞬间 _go_home 偶发超时，导致整个礼物盒任务失败，
    # 紧接着「领取全部奖励」又进同一页面，形成重复进页。这里先严格复核一次。
    try:
        _go_home()
    except (TimeoutError, ADBError):
        if not _go_home_checked():
            raise TimeoutError("未能回到主界面")
    state.set_step("打开礼物盒", 70)
    icon = config.anchor("gift_box_icon") or [645, 115]
    loaded = False
    # 2026-12-12：实机出现过「点图标时页面还在转场 → 礼物盒没打开、等待 8s 超时跳过」，
    # 而紧接着的领取任务再点一次就正常。这里最多重试 2 次，每次前先回主界面。
    for attempt in range(2):
        engine.tap(icon[0], icon[1], delay=2.0)
        if _wait_giftbox_page(timeout=6.0):
            loaded = True
            break
        _log("WARN", f"礼物盒页面未加载（第 {attempt+1} 次），回主界面重试")
        try:
            _go_home()
        except (AbortTask, TimeoutError, ADBError):
            break
    if not loaded:
        _log("WARN", "礼物盒页面未加载，跳过")
        return 0, 0, False

    # 每轮：点「全部領取」-> 道谢/获得道具弹窗 -> 开包界面 -> 清空检测
    # 空态按实机文案「沒有可領取的道具」判断（旧模板已失效，实测 0.6 都不命中）
    for _ in range(8):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.claim_empty_hint(img) == "giftbox" or \
           vision.match_template(img, "giftbox_empty", threshold=0.78):
            _log("INFO", "礼物盒已显示「沒有可領取的道具」，领取结束")
            break
        batch, acted = _giftbox_claim_once(prefer_all=True)
        if not acted:
            _log("INFO", "礼物盒页找不到「全部領取」/行内「領取」，结束领取")
            break
        got += batch
        if batch == 0:
            # 「全部領取」没反应：改点行内「領取」（有行内按钮时继续，否则收尾）
            img = vision.decode(engine.shot())
            rows = vision.claim_row_points(img)
            if rows:
                b2, _ = _giftbox_claim_once(prefer_all=False)
                got += b2
                if b2 == 0:
                    _log("INFO", "行内「領取」点击后也没有奖励弹窗，结束领取")
                    break
            else:
                _log("INFO", "未出现奖励弹窗且无行内「領取」，结束领取")
                break

        # 领取后可能直接跳到开包界面：连续开包（可能不止一次）
        n_pack = _drive_giftbox_packs()
        if n_pack:
            opened += n_pack
            _log("INFO", f"礼物盒本轮开包 {n_pack} 包（累计 {opened}）")
            # 开包结束可能停在主界面/卡包页，不再在礼物盒页则停止领取
            if not _wait_giftbox_page(timeout=2.0):
                _log("INFO", "开包后已离开礼物盒页，结束领取")
                break
        engine.sleep(0.5)
    detail = f"领取 {got} 批奖励"
    if opened:
        detail += f"，开包 {opened} 包"
    _log("INFO", f"礼物盒检查完成（{detail}）" if (got or opened) else "礼物盒无可领礼物")
    if _wait_giftbox_page(timeout=1.5):
        close = config.anchor("gift_box_close") or [360, 1210]
        engine.tap(close[0], close[1], delay=1.0)
    else:
        # 2026-12-18：开包结束可能停在卡包详情/开封结果页（不在礼物盒页）。
        # 必须先把开包流程走完并回主界面，否则后续任务从错误页面开始全部落空。
        try:
            if _in_pack_open_flow_page(vision.decode(engine.shot())):
                _log("INFO", "礼物盒后仍停在开包页，先走完开包流程")
                _drive_pack_open()
            _go_home_checked()
        except (AbortTask, TimeoutError, ADBError):
            pass
    return got, opened, True


def task_gift_box():
    """领取右上角礼物盒内好友赠送的礼物（默认关闭）。
    若同一轮运行的「领取全部奖励」已处理过礼物盒，则直接跳过，避免重复进出页面。"""
    state.task_start("task_gift_box", "礼物盒领取")
    engine.begin_task(max_actions=160)
    _log("INFO", "=== 开始：礼物盒领取 ===")
    if _claim_was("giftbox"):
        msg = "本轮已由「领取全部奖励」处理，跳过"
        _log("INFO", msg)
        state.task_done("task_gift_box", "skipped", msg)
        return
    got = 0
    opened = 0
    try:
        got, opened, loaded = _claim_giftbox_flow()
        if loaded:
            _claim_mark("giftbox")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"礼物盒领取异常：{e}")
    msg = f"礼物盒领取 {got} 批奖励"
    if opened:
        msg += f"，开包 {opened} 包"
    if not got and not opened:
        msg = "无可领礼物，已跳过"
    state.task_done("task_gift_box", "success" if (got or opened) else "skipped", msg)
    _log("INFO", f"=== 礼物盒结束：{msg} ===")


# ============ 7. 好友分送 ============
def _give_name_score(a: str, b: str) -> float:
    """好友昵称相似度（0~1）。OCR 常把中文名认错一两个字、英文名串位，
    所以做「归一化 + 包含 + difflib 相似」三级比较；2 字以内的短名只认完全一致，
    避免「6」「Mangu」这类短名误配上别人。

    2026-12-12 补充：**纯英文且长度 ≤4 的短名（如 pau）只认完全一致**——
    否则「pau 与 paul」相似度 0.86 会把卡送给陌生人。
    """
    import difflib
    na = "".join(ch for ch in str(a or "").lower() if ch.isalnum())
    nb = "".join(ch for ch in str(b or "").lower() if ch.isalnum())
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if min(len(na), len(nb)) <= 2:
        return 0.0
    if na.isascii() and nb.isascii() and min(len(na), len(nb)) <= 4:
        return 0.0            # 短英文名必须完全一致，杜绝 pau/paul 这类误配
    if nb in na or na in nb:
        return 0.92
    return difflib.SequenceMatcher(None, na, nb).ratio()


def _give_match_row(rows, name: str):
    """在好友行里按昵称找目标行，返回行 dict 或 None（阈值 0.62）。"""
    best = None
    for r in rows:
        s = _give_name_score(r.get("name", ""), name)
        if s >= 0.62 and (best is None or s > best[0]):
            best = (s, r)
    return best[1] if best else None


def _give_recipient_ok(img, name: str) -> bool:
    """卡牌详情页「要分送的對象」是否为 name（防误送陌生人的最后一道闸）。

    2026-12-12 事故：设置中的好友今天已送过，其昵称被白色蒙层盖住 → OCR 读不到，
    旧代码退到 friend_{name} 模板（阈值 0.6）却在别人那一行误命中（实测 0.604），
    于是点了同位置陌生人的「分送」并真的送出。所以核验必须双通道、都从严：
      1) OCR 详情页文字与目标昵称模糊比对（≥0.70）；
      2) 「该好友自己的名字截图」模板（≥0.82，事故里那种误命中只有 0.604）；
      3) 两条都不满足 → 视为「不是这个人」，绝不送。
    """
    texts = []
    try:
        for it in vision.ocr_texts(img):
            if it.get("score", 0) < 0.35:
                continue
            t = str(it.get("text", "")).replace(" ", "")
            if t:
                texts.append(t)
    except Exception:
        texts = []
    if texts:
        best = max((_give_name_score(t, name) for t in texts), default=0.0)
        if best >= 0.70:
            return True
    # 昵称模板作为第二通道：只有「这个好友自己的名字截图」才会高分手，阈值 0.82
    # （事故里那种在别人行上的误命中只有 0.604，远低于此）。
    return bool(vision.match_template(img, f"friend_{name}", 0.82))


def _give_friend_list_page(img) -> bool:
    """是否停在「請選擇朋友」好友列表（OCR 标题/多个分送按钮，见 vision）。"""
    return bool(vision.give_friend_list_page(img) or
                vision.give_friend_list_rows(img) or
                vision.match_template(img, "give_friend_list", 0.6))


def _give_escape_to_intro(max_tries: int = 5) -> bool:
    """用 ESC（系统返回键）逐级回退到分送说明页。

    用户 2026-12-12：找不到要送的人时不要再停在那页卡住，
    「所有时候都可以按 esc 返回上一步」。好友列表/选卡页/卡牌详情
    一律按 back 回上一级；已回到主界面则不再乱按。
    """
    for i in range(max_tries):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if vision.match_template(img, "give_intro", 0.72):
            return True
        if _give_friend_list_page(img) and i == 1:
            # 少数版本好友列表对 back 无响应：点底部中央的 X 关闭按钮
            x_pt = config.anchor("give_friend_list_close") or [360, 1240]
            _log("INFO", f"好友列表按 ESC 无效，改用关闭按钮 {x_pt}")
            engine.tap(x_pt[0], x_pt[1], delay=1.2)
            continue
        if vision.match_template(img, "home_banner", 0.7) or vision.shop_entry_point(img):
            return False        # 已经回到主界面，别继续按
        engine.back(delay=1.1)
    img = vision.decode(engine.shot())
    return bool(vision.match_template(img, "give_intro", 0.72))


def _give_open_friend_list() -> bool:
    """从分送说明页进入好友列表（每次分送成功后会回到说明页）。"""
    if not vision.match_template(vision.decode(engine.shot()), "give_intro", 0.72):
        if not _wait_template("give_intro", timeout=3.0, desc="分送说明页"):
            return False
    start = config.anchor("give_start_button") or [360, 1005]
    engine.tap(start[0], start[1], delay=2.5)
    for _ in range(12):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if _give_friend_list_page(img):
            return True
        engine.sleep(0.5)
    return False


def _give_scan_friend_row(target, exclude=()):
    """在好友列表里【翻页】找目标好友，返回 (row, img)；找不到返回 (None, None)。

    用户 2026-12-12：好友往往有好几页，只截第一页会漏人，必须往下翻；
    卡片被白色蒙层覆盖 + 灰胶囊「今天已分送過卡牌」= 今天已经送过，直接跳过。
    target=None 表示「其他好友」兜底：取本屏第一个没送过、且不是设置名单里的好友。
    """
    seen = []
    hidden_given = 0        # 昵称被「今天已分送過卡牌」蒙层遮住、无法核对的行数
    for page in range(8):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if not _give_friend_list_page(img):
            _log("WARN", "已不在好友列表页，停止翻页")
            return None, None
        rows = vision.give_friend_list_rows(img)
        hidden_given += sum(1 for r in rows if r.get("given") and not r.get("name"))
        if target is None:
            for r in rows:
                if r.get("given") or not r.get("name"):
                    continue
                if exclude and any(_give_name_score(r.get("name", ""), n) >= 0.62
                                   for n in exclude):
                    continue
                return r, img
        else:
            row = _give_match_row(rows, target)
            # 2026-12-12 事故教训：绝不再用「名字模板命中 y → 就近取某一行」的兜底。
            # 好友今天已送过时昵称被蒙层盖住、OCR 读不出，模板却在别人那行误命中
            # (实测 0.604)，结果送给了同一位置的陌生人。读不到昵称就当作没找到，
            # 让调用方按 ESC 退回上一步，宁可这轮不送也不误送。
            if row:
                return row, img
        sig = tuple((r.get("name", ""), r.get("given", False),
                     r.get("level", "")) for r in rows)
        if sig in seen:
            break                     # 已滑到列表底部，翻页无变化
        seen.append(sig)
        _log("INFO", f"好友列表第 {page + 1} 屏未找到目标，向下翻页找")
        engine.swipe(360, int(1280 * 0.78), 360, int(1280 * 0.34),
                     duration=380, delay=1.1)
    _log("INFO", "好友列表已翻到最后一屏")
    if hidden_given:
        _log("INFO", f"其中 {hidden_given} 行昵称被「今天已分送過卡牌」蒙层遮住，"
                     f"无法按名字核对（目标若已送过就属于这种，绝不会盲猜送人）")
    return None, None


def task_give_cards():
    """每日分送卡片给指定好友（默认关闭）。

    策略：优先赠送对方未登录图鉴的卡；若该扩充包已收齐（蓝色数字），
    点"查看其他扩充包"找有黑色数字（仍有缺口）的卡包。

    2026-12-12 新增：
      - 好友列表按 OCR 行识别（Lv + 昵称 + 分送按钮），当前屏没有目标就
        **向下翻页**继续找（最多 8 屏），不再只看第一页；
      - 带「今天已分送過卡牌」灰胶囊（白色蒙层）的好友今天已经送过，直接跳过；
      - 任何一步失败都按 **ESC 逐级返回**到「社群-分送」页再继续，不会停在
        好友列表/选卡页（用户反馈的「卡在請選擇朋友界面」）。
    """
    state.task_start("task_give_cards", "好友分送")
    engine.begin_task()
    _log("INFO", "=== 开始：好友分送（默认关闭，已手动开启）===")
    names = config.get("give_friend_names") or []
    give_fallback_other = bool(config.get("give_fallback_other", False))
    if not names and not give_fallback_other:
        _log("WARN", "未设置分送好友名称，且未开启「找不到时送其他人」，跳过分送")
        state.task_done("task_give_cards", "skipped", "未配置好友")
        return 0
    max_give = int(config.get("give_max_per_run", 1))
    # 存量保护只在「会送给其他好友（陌生好友）」时生效：
    # 只送设置名单里的好友（自己人）时不做数量下限，最后一张（送出后剩余 0 张）也可以送。
    if give_fallback_other:
        min_stock = max(1, int(config.get("give_min_stock", 3)))
        _log("INFO", f"存量保护：只分送持有≥{min_stock}张的卡（识别失败则跳过不送）")
    else:
        min_stock = 1
        _log("INFO", "只送设置名单好友（未开启送其他好友）：不做存量保护，"
                     "送出后剩余 0 张（最后一张）也可送")
    prefer_unlogged = bool(config.get("give_prefer_unlogged", True))
    _log("INFO", f"优先送对方未登录卡/未集齐卡包：{'开启' if prefer_unlogged else '关闭'}")
    given = 0
    try:
        # 2026-12-14：得卡失败后立刻接分送，转场瞬间 _go_home 偶发超时，
        # 严格复核一次再放弃，避免整段任务因为一次导航抖动被跳过。
        try:
            _go_home()
        except (TimeoutError, ADBError):
            if not _go_home_checked():
                raise TimeoutError("未能回到主界面")
        state.set_step("进入社群-分送", 74)
        nav = config.anchor("home_bottom_nav") or {}
        comm = nav.get("community", [360, 1240])
        give = config.anchor("community_give") or [190, 950]

        def _on_community(img) -> bool:
            """确认真的停在社群页（有分送/交换入口），避免首屏未加载完就点空。"""
            return bool(vision.ocr_find(img, "他人的收藏", min_score=0.4) or
                        (vision.ocr_find(img, "分送", min_score=0.4) and
                         vision.ocr_find(img, "交换", "交換", min_score=0.4)))

        # 社群页首屏有动画，点早了会点空；先 OCR 确认页面就绪，未就绪再等一轮。
        # 首次没进入说明页时重试一次（实测偶发一次点空，重试即可进入）。
        intro = None
        for attempt in range(2):
            engine.tap(comm[0], comm[1], delay=2.5)
            engine.sleep(1.2)
            img = vision.decode(engine.shot())
            if not _on_community(img):
                engine.sleep(1.8)
                img = vision.decode(engine.shot())
            # 可能上一次点击已生效、只是匹配偏晚，先确认一次
            intro = vision.match_template(img, "give_intro", 0.78)
            if intro:
                break
            if not _on_community(img):
                _log("WARN", f"社群页未就绪（第 {attempt + 1} 次），再等一轮")
                engine.sleep(1.8)
            engine.tap(give[0], give[1], delay=2.5)
            intro = _wait_template("give_intro", timeout=8.0, desc="分送说明页")
            if intro:
                break
            if attempt == 0:
                _log("WARN", "分送说明页首次未出现，重试一次")
        if not intro:
            _log("WARN", "分送说明页未加载，跳过")
            state.task_done("task_give_cards", "skipped", "分送页未加载")
            return 0

        # 好友列表相关动作定义在模块级（_give_*），这里用短名引用便于阅读
        _friend_list_page = _give_friend_list_page
        _escape_to_intro = _give_escape_to_intro
        _scan_friend_row = _give_scan_friend_row
        open_friend_list = _give_open_friend_list

        # 目标队列：优先设置中的名字（按设置顺序）；全部尝试完仍未送满时，
        # 若开启 give_fallback_other，再按好友列表顺序送给"其他好友"（None 表示兜底）。
        targets = [(n, False) for n in names]
        if give_fallback_other:
            targets.append((None, True))
            _log("INFO", "已开启「找不到设置好友时送其他人」，设置名单尝试完后按列表顺序兜底")
        else:
            _log("INFO", "未开启兜底：只送设置中名字的好友，找不到就跳过")

        for target, is_fallback in targets:
            if given >= max_give:
                break
            if state.should_stop():
                raise AbortAll("用户请求停止")
            # 每次尝试前先按 ESC 回到说明页这座「锚点」，保证状态干净
            if not _escape_to_intro():
                _log("WARN", "未能回到分送说明页，跳过分送")
                break
            if not open_friend_list():
                _log("WARN", "好友列表未出现，跳过分送")
                break

            row, img = _scan_friend_row(
                None if is_fallback else target,
                exclude=names if is_fallback else ())
            if not row:
                if is_fallback:
                    _log("WARN", "翻遍好友列表没有可兜底的其他好友，跳过")
                else:
                    _log("WARN", f"翻遍好友列表未找到「{target}」，按 ESC 返回上一步")
                _escape_to_intro()
                continue
            if row.get("given"):
                _log("INFO", f"好友「{row.get('name') or target}」今天已分送過卡牌，跳过（不重复送）")
                _escape_to_intro()
                continue
            if is_fallback:
                target = row.get("name") or "其他好友"
                _log("INFO", f"设置名单未送满，兜底分送给好友「{target}」")
            btn = row.get("btn") or (0, 0)
            if not btn[0] or not btn[1]:
                _log("WARN", f"未找到好友 {target} 的分送按钮，跳过")
                _escape_to_intro()
                continue
            engine.tap(int(btn[0]), int(btn[1]), delay=2.5)

            # 选卡页 -> 选卡：优先对方未登录卡，再按存量过滤；
            # 当前包没有符合的就切到对方未集齐(黑字)的卡包继续找。
            if not _wait_template("give_select_page", timeout=8.0, desc="选卡页"):
                _log("WARN", "选卡页未出现，按 ESC 返回上一步")
                _escape_to_intro()
                continue
            # 兜底送「其他好友」时没有对应名字模板，跳过详情页收件人核验
            target_list = list(names)
            if not _pick_give_card(target, min_stock, target_list,
                                   verify_name=not is_fallback,
                                   prefer_unlogged=prefer_unlogged):
                _log("WARN", (f"未找到持有≥{min_stock}张的可分送卡，跳过 {target}（未送出）"
                              if min_stock > 1 else
                              f"未找到可分送的卡（持有≥1张即可，剩余0张也可送），跳过 {target}（未送出）"))
                _escape_to_intro()
                continue

            # 详情里的"分送"按钮（实机模板）-> 确认弹窗 OK
            if not _tap_template("give_card_give_btn", threshold=0.8, delay=1.5):
                fallback = config.anchor("give_card_confirm") or [360, 1092]
                engine.tap(fallback[0], fallback[1], delay=1.5)
            # 确认弹窗有两种：普通「確定要送給對方這張卡牌嗎？」和
            # 「將分送僅剩的1張卡牌」警告。用户 2026-12-12 要求两种都直接点 OK。
            confirm_ok = False
            for _ in range(14):  # ≈5.6s，覆盖弹窗动画
                if state.should_stop():
                    raise AbortAll("用户请求停止")
                imc = vision.decode(engine.shot())
                if vision.match_template(imc, "give_confirm_dialog", 0.7) or \
                        vision.give_confirm_dialog(imc):
                    confirm_ok = True
                    break
                engine.sleep(0.4)
            if not confirm_ok:
                _log("WARN", "未出现分送确认弹窗，按 ESC 返回上一步")
                _escape_to_intro()
                continue
            # OK 按钮位置随弹窗高度变化（「僅剩1張」警告弹窗比普通确认矮/高不同），
            # 所以先用图像识别定位青色 OK 按钮，识别不到再按配置锚点和实测坐标依次尝试；
            # 每次点击后复查弹窗是否真的消失，没消失就换下一个候选点。
            cand_pts = []
            dyn_ok = vision.give_confirm_ok_point(imc)
            if dyn_ok:
                cand_pts.append(dyn_ok)
            cand_pts.append(config.anchor("give_confirm_ok") or [512, 944])
            cand_pts.append([520, 850])   # 旧版弹窗（按钮偏上）兜底
            ok_tapped = False
            for _i, cand in enumerate(cand_pts):
                engine.tap(int(cand[0]), int(cand[1]), delay=1.6)
                after = vision.decode(engine.shot())
                if not (vision.match_template(after, "give_confirm_dialog", 0.7) or
                        vision.give_confirm_dialog(after)):
                    ok_tapped = True
                    if _i > 0:
                        _log("INFO", f"点 OK 生效（第 {_i+1} 个候选点 {list(cand)}）")
                    break
                _log("WARN", f"点 OK（候选 {_i+1} {list(cand)}）后弹窗仍在，换下一个位置")
            if not ok_tapped:
                _log("WARN", "多次点击 OK 后确认弹窗仍未消失，按 ESC 返回上一步")
                _escape_to_intro()
                continue

            # 最后一步（图1）：出现「向上滑動卡片來送給對方」提示后，把卡片向上滑出送走。
            # 该提示不是点完确认就立刻出现（实机约 8~15 秒后才弹出），且模板图与实际
            # 文字/底色有出入，必须【模板 + OCR】双通道、多轮轮询识别，不能一次 6s
            # 超时就判定失败。多次识别到仍未送出时再重试滑动，避免误跳过。
            def _throw_hint_hit():
                img_t = vision.decode(engine.shot())
                if vision.match_template(img_t, "give_throw_hint", 0.62):
                    return True
                return bool(vision.ocr_find(
                    img_t, "向上滑動卡片", "向上滑动卡片", "向上輕滑卡牌", "向上轻滑卡牌",
                    "向上滑動", "向上滑动", "來送給對方", "来送给对方",
                    "送给对方", "送給對方", min_score=0.45))

            hint_ok = False
            for _poll in range(20):  # 20 轮 × 0.8s ≈ 16 秒，覆盖慢速弹出的情况
                if state.should_stop():
                    raise AbortAll("用户请求停止")
                if _throw_hint_hit():
                    hint_ok = True
                    break
                engine.sleep(0.8)
            if not hint_ok:
                _log("WARN", "多轮识别仍未出现上滑送卡提示，按 ESC 返回上一步")
                _escape_to_intro()
                continue
            _log("INFO", "检测到上滑送卡提示，向上滑动卡片送出")
            # 2026-12-13 实测：卡片下部(y≈900)向上滑到提示框上方(y≈300)才能送出，
            # duration 必须 ≥500ms（旧 150ms 太快不被识别为拖拽，滑动后卡还在原地）；
            # 旧值 780→420 跨度仅 360px 也不够。
            sw = config.anchor("give_throw_swipe") or [360, 780, 360, 420]
            dur = int(config.anchor("give_throw_swipe_duration") or 150)
            engine.swipe(sw[0], sw[1], sw[2], sw[3], duration=dur, delay=1.5)
            success = (_wait_template("give_success", timeout=2.0, desc="分送成功提示") is not None or
                       _wait_template("give_intro", timeout=4.0, desc="分送完成返回") is not None)
            if success:
                given += 1
                _log("INFO", f"✅ 已分送 1 张卡给 {target}（页面已确认）")
            else:
                _log("WARN", f"未能确认分送 {target} 成功，按未送出处理")
                _escape_to_intro()
        # 收尾：无论成功失败都按 ESC 退回说明页，避免停在好友列表/选卡页
        # 让后续任务以为还在分送流程里（用户反馈的「卡在請選擇朋友界面」）。
        try:
            _escape_to_intro(max_tries=3)
        except (AbortTask, TimeoutError, ADBError):
            pass
        # 再回主界面（2026-12-12 补）：停在社群/分送说明页时，后续活动任务会把它
        # 当成「未知页面」，按返回又在社群与分送页之间来回，最终导航超时跳过。
        try:
            _go_home()
        except (AbortTask, TimeoutError, ADBError):
            pass
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"好友分送异常：{e}")

    msg = f"已向 {given} 位好友各赠送 1 张（页面已确认）" if given else "未确认赠送成功，已跳过"
    state.task_done("task_give_cards", "success" if given else "skipped", msg)
    _log("INFO", f"=== 好友分送结束：{msg} ===")
    return given


def _give_section_y(img, *keywords):
    """OCR 定位选卡页某个分区标题的 y 坐标（720x1280 逻辑坐标）。

    新版选卡页从上到下三段（实机 720x1280）：
      对方想要的卡片       标题 y≈392，卡片在标题下方 y≈450~640
      对方未登录到图鉴的卡  标题 y≈838，卡包/卡片在其下方 y≈900~1000
      其他可分送卡          最底部一行 y≈1130
    旧版「可分送的卡牌一览」已不再出现，故改用各段标题定位。
    """
    h, w = img.shape[:2]
    for kw in keywords:
        m = vision.ocr_find(img, kw, min_score=0.35)
        if m:
            # 统一换算到 720x1280 逻辑坐标（截图可能非 720 宽）
            return int(m.get("cy", 0) * 1280 / h)
    return 0


def _give_click_points(img, prefer_unlogged: bool, allow_fallback: bool = False):
    """生成本屏候选点击点 [(x, y, digit)]（720x1280 逻辑坐标，digit=-1 表示未知）。

    **首选图像识别**：vision.give_card_points 直接找出画面上真实存在的卡牌
    （数量角标 / 卡面插画彩色块），点卡面中心，绝不按固定坐标点空白。
    识别到的卡牌再按分区优先级排序：
      1) 对方想要的卡片（最想要，第一优先）
      2) 对方未登录到图鉴的卡（次优先）
      3) 其他可分送卡片（保底）
    一张卡都没识别到时默认返回空（调用方先滚动一屏继续找卡）；
    只有 allow_fallback=True（已滚动过仍找不到）才回退到旧的「分区标题 + 固定
    偏移」坐标，此时 digit 均为 -1，持有数交给详情页 OCR 判定。
    """
    h, w = img.shape[:2]
    # 按 720x1280 归一化实际画面尺寸
    sx, sy = w / 720.0, h / 1280.0

    cards = vision.give_card_points(img)
    if cards:
        y_want = _give_section_y(img, "想要的卡牌", "想要的卡", "想要的", "想要") if prefer_unlogged else 0
        y_unlogged = (_give_section_y(img, "未登錄到圖鑑", "未登录到图鉴", "未登緣到圖",
                                      "未登錄", "未登录", "未登緣", "未登缘",
                                      "到圖鑑", "到图鉴", "到圖", "未登") if prefer_unlogged else 0)

        def _rank(c):
            y = c["y"]
            if prefer_unlogged and y_want and y_unlogged:
                if y_want <= y < y_unlogged:
                    sect = 0          # 对方想要的卡片
                elif y >= y_unlogged:
                    sect = 1          # 未登录到图鉴 / 其他可分送
                else:
                    sect = 2
            else:
                sect = 0
            return (sect, y, c["x"])

        cards.sort(key=_rank)
        _log("INFO", f"识别到 {len(cards)} 张卡牌（角标/卡面色块定位），按分区优先级依次尝试")
        return [(c["x"], c["y"], int(c.get("digit", -1))) for c in cards]

    if not allow_fallback:
        _log("INFO", "本屏未识别到卡牌图像（不回退固定坐标，先滚动找卡）")
        return []

    _log("WARN", "多屏仍未识别到卡牌图像，回退分区固定坐标兜底尝试")
    xs = [int(w * 0.21), int(w * 0.50), int(w * 0.79)]
    pts = []

    def add_row(y_logical):
        y = int(max(90, min(h - 60, y_logical * sy)))
        for x in xs:
            if (x, y) not in pts:
                pts.append((x, y, -1))

    if prefer_unlogged:
        # ① 对方想要的卡片：标题 y≈392，卡片中心约 y≈540
        y_want = _give_section_y(img, "想要的卡牌", "想要的卡", "想要的", "想要")
        if y_want:
            add_row(y_want + 150)
        # ② 对方未登录到图鉴的卡：标题 y≈838，卡片约 y≈950
        # OCR 常把「未登錄到圖鑑」误识为「未登緣到圖」，故加入短容错词
        y_unlogged = _give_section_y(img, "未登錄到圖鑑", "未登录到图鉴", "未登緣到圖",
                                     "未登錄", "未登录", "未登緣", "未登缘",
                                     "到圖鑑", "到图鉴", "到圖", "未登")
        if y_unlogged:
            add_row(y_unlogged + 115)
        # ③ 其他：底部普通卡行 y≈1130
        add_row(1130)
    else:
        add_row(int(h * 0.62 / sy))

    # 去重保序（add_row 已去重，这里只兜底）
    out = []
    for p in pts:
        if p not in out:
            out.append(p)
    return out


def _switch_to_uncollected_pack(tried: set) -> bool:
    """打开「查看其他扩充包」弹窗，用 OCR 读每包进度 N/M：
    N<M = 对方未集齐（黑字，值得送）；N==M = 对方已集齐（高亮，跳过）。
    优先点击未集齐且未试过的卡包，回到选卡页。返回是否成功切换。
    """
    import re
    # 用户 2026-12-12：出现「沒有未登錄到圖鑑的卡牌」时直接点「查看其他擴充包」。
    # OCR 定位最稳（模板/固定锚点在换版后 y 会偏）。
    other_pt = vision.give_view_other_point(vision.decode(engine.shot()))
    if other_pt:
        _log("INFO", f"点「查看其他擴充包」{other_pt} 切换对方未集齐卡包")
        engine.tap(int(other_pt[0]), int(other_pt[1]), delay=1.8)
    elif not _tap_template("give_view_other_btn", threshold=0.7, delay=1.8):
        other = config.anchor("give_view_other_packs") or [360, 828]
        engine.tap(other[0], other[1], delay=1.8)
    if not _wait_template("give_collection_dialog", timeout=5.0, desc="收集状况弹窗"):
        _log("WARN", "收集状况弹窗未出现，无法切换扩充包")
        return False
    img = vision.decode(engine.shot())
    cands = []
    for it in vision.ocr_texts(img):
        t = str(it.get("text", "")).replace(" ", "")
        m = re.match(r"(\d+)[/／](\d+)$", t)
        if not m:
            continue
        have, total = int(m.group(1)), int(m.group(2))
        if total >= 10 and have < total:      # 对方未集齐（黑字）
            cands.append((int(it["cx"]), int(it["cy"]), have, total))
    if not cands:
        _log("INFO", "弹窗里未识别到对方未集齐(黑字)的扩充包")
        close = config.anchor("give_pack_dialog_close") or [360, 1205]
        engine.tap(close[0], close[1], delay=0.8)
        return False
    # 缺口越大的包越值得送，优先尝试
    cands.sort(key=lambda c: -(c[3] - c[2]))
    pick = next((c for c in cands if (c[0] // 40, c[1] // 40) not in tried), None)
    if pick is None:
        _log("INFO", "已试过所有识别到的未集齐卡包")
        close = config.anchor("give_pack_dialog_close") or [360, 1205]
        engine.tap(close[0], close[1], delay=0.8)
        return False
    tried.add((pick[0] // 40, pick[1] // 40))
    engine.tap(pick[0], pick[1], delay=2.4)
    if not _wait_template("give_select_page", timeout=5.0, desc="换包后选卡页"):
        _log("WARN", "切换卡包后未回到选卡页")
        return False
    _log("INFO", f"已切换到对方未集齐的扩充包（收集 {pick[2]}/{pick[3]}）")
    return True


def _pick_give_card(target: str, min_stock: int, names: list,
                    verify_name: bool = True, prefer_unlogged: bool = True) -> bool:
    """挑一张「持有 > min_stock-1 张」的卡并停在其详情页，可直接点分送。

    min_stock=1 表示不做存量下限（只送设置名单好友时使用）：只有 1 张、
    送出后剩余 0 张的卡也可以送。min_stock>1 时用于「会送其他好友」的存量保护。

    prefer_unlogged=True（默认）：优先点「可分送的卡牌一览」上方——对方未登录
    图鉴的卡；本包找不到符合存量的，就「查看其他扩充包」切到对方未集齐(黑字)
    的卡包再找。始终保留存量保护(OCR 读不出/不足一律跳过)与收件人核验。
    """
    tried_packs = set()
    verify_fail = 0        # 详情页收件人核验失败次数（防误送的硬闸）
    pack_rounds = 6 if prefer_unlogged else 1
    for pack_round in range(pack_rounds):
        tried_positions = 0
        max_positions = 12
        no_card_screens = 0
        for _screen in range(4):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            if _wait_template("give_select_page", timeout=2.0, desc="选卡页") is None:
                break
            img = vision.decode(engine.shot())
            # 当前扩充包对方已完整收藏：不要空点，直接切「查看其他擴充包」
            if prefer_unlogged and vision.give_no_unlogged(img):
                _log("INFO", "当前扩充包显示「沒有未登錄到圖鑑的卡牌」，切查看其他擴充包")
                if not _switch_to_uncollected_pack(tried_packs):
                    break
                continue
            # 图像识别优先：识别不到卡牌时先滚动一屏继续找，只有连续两屏都找不到
            # 才回退旧的固定坐标（用户要求「看见卡就点卡」，不要盲点空白处）。
            pts = _give_click_points(img, prefer_unlogged,
                                     allow_fallback=no_card_screens >= 1)
            if not pts:
                no_card_screens += 1
                _log("INFO", "本屏未识别到卡牌图像，向上滚动一屏继续找卡")
                engine.swipe(360, 900, 360, 420, duration=600, delay=1.0)
                continue
            for (x, y, digit) in pts:
                if tried_positions >= max_positions:
                    break
                # 点击点由图像识别给出时已附带该卡持有数（角标读到的），
                # 数量不足的卡直接跳过，不点进详情页，省时且避免误送快用尽的卡。
                if digit >= 0 and min_stock > 1 and digit <= min_stock - 1:
                    _log("INFO", f"卡片持有数量={digit}（≤{min_stock-1}），跳过不点")
                    continue
                tried_positions += 1
                engine.tap(x, y, delay=1.0)
                if _wait_template("give_card_detail", timeout=2.0, desc="卡牌详情") is None:
                    # 点到空白/卡包图标等非卡牌区域时，页面会停住或跳到别处：
                    # 只要不在选卡页就立即返回，避免后续坐标在错误页面上乱点。
                    if _wait_template("give_select_page", timeout=1.5, desc="选卡页") is None:
                        _log("WARN", "点击后未进入卡牌详情且已离开选卡页，返回上一页")
                        engine.back(delay=1.0)
                        if _wait_template("give_select_page", timeout=3.0, desc="返回选卡页") is None:
                            _log("WARN", "返回后仍不在选卡页，结束本次选卡")
                            break
                    continue
                imgd = vision.decode(engine.shot())
                # 二次核验收件人，防止误送他人；兜底好友无模板则校验仍在详情页
                if verify_name:
                    if not _give_recipient_ok(imgd, target):
                        verify_fail += 1
                        _log("WARN", f"详情页收件人与「{target}」不符，不送这张（返回换卡）")
                        engine.back(delay=0.8)
                        if verify_fail >= 3:
                            _log("WARN", f"连续 {verify_fail} 张卡收件人都对不上，放弃本次选卡（避免误送）")
                            return False
                        continue
                elif not vision.match_template(imgd, "give_card_detail", threshold=0.6):
                    _log("WARN", "兜底分送：详情页校验失败，返回换卡")
                    engine.back(delay=0.8)
                    continue
                stock = vision.ocr_hold_count(imgd)
                if stock is None:
                    _log("WARN", "无法识别该卡持有张数，安全跳过（不送）")
                    engine.back(delay=0.8)
                    continue
                if stock < min_stock:
                    _log("INFO", f"该卡持有 {stock} 张 < {min_stock}，跳过换卡")
                    engine.back(delay=0.8)
                    continue
                _log("INFO", f"选中卡：持有 {stock} 张（≥{min_stock}），收件人已核验")
                return True
            engine.swipe(360, 900, 360, 420, duration=600, delay=1.0)
        if not prefer_unlogged:
            break
        _log("INFO", "当前扩充包没有符合的对方未登录卡，查找其他未集齐卡包")
        if not _switch_to_uncollected_pack(tried_packs):
            break
    return False


# ============ 8. 自动单人对战（新增功能，默认关闭）============
def _battle_wait(predicate, timeout: float, desc: str, interval: float = 1.0,
                 scene: str = "battle_wait", loading_grace: float = 30.0):
    """有限轮询等待对战画面，绝不使用无限循环。

    2026-12-18：关卡切换时会经过无文字的绿色转圈过场页，原 12 秒窗口内
    _open_battle_detail 直接超时。现在检测到 loading 页时暂停倒计时，最多
    额外等 loading_grace 秒；仍超时则自动留档当前帧，便于事后直接看证据。
    """
    deadline = time.time() + timeout
    grace_deadline = 0.0
    last_img = None
    while True:
        now = time.time()
        if now >= deadline and (not grace_deadline or now >= grace_deadline):
            break
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            img = vision.decode(engine.shot())
            last_img = img
        except (ADBError, TimeoutError):
            engine.sleep(interval)
            continue
        if predicate(img):
            return img
        if vision.loading_screen(img) and grace_deadline == 0.0:
            grace_deadline = time.time() + loading_grace
            _log("INFO", f"等待「{desc}」时检测到加载中，额外等待 {int(loading_grace)} 秒")
        engine.sleep(interval)
    diagnostics.snapshot_unknown(scene, last_img, f"等待「{desc}」超时")
    raise TimeoutError(f"等待「{desc}」超时")


def _battle_kind(img) -> str:
    """当前画面在对战流程中的类型（复用统一分类器，避免各处模板失配）。"""
    try:
        return vision.classify_screen(img).get("kind", vision.SCREEN_UNKNOWN)
    except Exception:
        return vision.SCREEN_UNKNOWN


def _battle_kw(img):
    try:
        return "".join(str(h.get("text", "")).replace(" ", "")
                       for h in vision.ocr_texts(img) if h.get("score", 0) >= 0.4)
    except Exception:
        return ""


def _detail_matches_level(img, row) -> bool:
    """详情页标题是否与指定关卡一致（OCR 繁简/漏字容错）。

    实测战败后游戏回到同一关详情页，标题 OCR 会把「超级寶石海星ex牌组」
    读成「超级石海星ex牌组」。不能因漏一个字就放弃复用详情页——那会触发
    回主界面→重进列表→重扫 15 关的整串无效点击。
    """
    from difflib import SequenceMatcher
    name = str((row or {}).get("name") or "").replace(" ", "")
    if not name:
        return False
    try:
        head = "".join(str(h.get("text", "")).replace(" ", "")
                       for h in vision.ocr_texts(img) if h.get("cy", 0) < 450)
    except Exception:
        return False
    if not head:
        return False

    def _clean(s):
        return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", str(s)).lower().replace("ex", "")

    a, b = _clean(name), _clean(head)
    if not a:
        return False
    if a in b:
        return True
    return SequenceMatcher(None, a[:8], b[:12]).ratio() >= 0.6


def _battle_at_list(img, mode: str = "") -> bool:
    if _battle_kind(img) != vision.SCREEN_BATTLE_LIST:
        return False
    if not mode:
        return True
    # OCR 常简繁混用（「分级對戟」「分級對战」等），先归一再比对
    text = (_battle_kw(img).replace("级", "級").replace("对", "對")
            .replace("战", "戰").replace("随", "隨").replace("机", "機"))
    # OCR 还可能掉字（「分级戟」「分級戟」），短前缀也接受，避免无谓重进列表。
    # 2026-12-19 15:52 事故：实机把「隨機對戟」读成「隨機對(C2)」「隨機對(高級)」，
    # 「對」后直接跟括号，完整词全部落空 → 误判"不在列表" → 打完一场后三档全跳过。
    # 补「分級對 / 隨機對」短前缀兜住这类缺字变体（已先确认 SCREEN_BATTLE_LIST，误判风险低）。
    kws = ("分級對戰", "分級對戟", "分級戟", "分級戰", "分級對") if mode == "ranked" else \
          ("隨機對戰", "隨機對戟", "隨機戟", "隨機戰", "隨機對")
    return any(k in text for k in kws)


def _return_to_battle_list(mode: str):
    """从关卡详情页返回该模式列表：优先点一次 X，避免整段回主界面再重进。

    2026-12-18 23:38 真机反馈：战败后游戏停在原关卡详情页，旧路径却走
    _go_home（先把详情 X 关掉→ battle_list 又点左下主页→回主界面→再进
    对战首页→单人→列表），产生大量无效点击与 2~3 分钟空档。
    """
    img = vision.decode(engine.shot())
    if _battle_at_list(img, mode):
        return
    # 2026-12-19 13:01 事故：自家对战其实还在打（假结算后点 X 落到手牌、
    # 打开卡牌详情弹窗），此时画面是 battle_active。绝不能走 _open_battle_list
    # （其内部 _go_home 会投降）——等待本场自然结算再推进。
    if _BATTLE_IN_MATCH and (vision.battle_in_progress(img)
                             or _battle_kind(img) == vision.SCREEN_BATTLE_ACTIVE):
        _log("INFO", "自家对战进行中，等待本场结算后再返回列表（不投降）")
        try:
            _wait_battle_result(mode)
        except (TimeoutError, AbortTask, ADBError):
            pass
        _pass_result_pages(mode)
        return
    if _battle_kind(img) == vision.SCREEN_BATTLE_DETAIL:
        close = config.anchor("battle_close") or [360, 1210]
        # 护栏：自家对战进行中时详情页的 X 锚点其实落在手牌上，点了会打开
        # 卡牌详情弹窗。此时不点 X，直接等待结算。
        if _BATTLE_IN_MATCH and vision.battle_in_progress(img):
            _log("INFO", "自家对战进行中，跳过详情页 X 点击，等待结算")
            try:
                _wait_battle_result(mode)
            except (TimeoutError, AbortTask, ADBError):
                pass
            _pass_result_pages(mode)
            return
        _log("INFO", "在关卡详情页点 X 直接返回列表（不绕行主界面）")
        engine.tap(close[0], close[1], delay=1.5)
        try:
            _battle_wait(lambda im: _battle_at_list(im, mode), 12, "对战列表",
                         interval=1.0, scene="battle_list")
            return
        except TimeoutError:
            pass
    _log("INFO", "未能从详情页直接返回列表，走标准入口重新进入")
    _open_battle_list(mode)


def _open_battle_list(mode: str):
    """从主界面进入 对战 → 单人对战 → 随机/分级对战列表。"""
    _go_home()
    state.set_step(f"进入{'随机' if mode=='random' else '分级'}对战", 5)
    nav = config.anchor("battle_nav") or [490, 1240]
    solo = config.anchor("battle_solo_entry") or [530, 945]
    entry_key = "battle_random_entry" if mode == "random" else "battle_ranked_entry"
    entry = config.anchor(entry_key) or ([190, 945] if mode == "random" else [530, 945])

    def _tap_until(pt, predicate, desc, scene):
        for _ in range(3):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            engine.tap(pt[0], pt[1], delay=2.5)
            try:
                return _battle_wait(predicate, 8, desc, interval=1.0, scene=scene)
            except TimeoutError:
                engine.sleep(1.0)
        raise AbortTask(f"多次点击后仍未进入{desc}")

    engine.sleep(1.5)  # 等待 _go_home 的页面动画稳定
    # 2026-12-18：游戏更新后 solo_battle_button / random|ranked_battle_entry 模板
    # 与实机失配（自检留档 17:08:14 证实），改用统一分类器的 OCR 判据。
    _tap_until(nav,
               lambda im: _battle_kind(im) == vision.SCREEN_BATTLE_HOME,
               "对战首页", "battle_nav")
    # 实机有时点「單人對戰」后直接落到列表（跳过菜单），两种结果都接受，
    # 避免继续在列表上误点 [530,945] 跑进「他人的牌组」。
    _tap_until(solo,
               lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_MENU
                           or _battle_at_list(im, mode)),
               "单人对战菜单", "battle_solo_menu")
    _tap_until(entry,
               lambda im: _battle_at_list(im, mode),
               f"{'随机' if mode=='random' else '分级'}对战列表", "battle_list")


# 对战内部安全上限（不暴露给用户设置）：旧版 loop / max_matches 已移除，
# 场次改由「首通 / 课题完成」条件驱动，这里只作为防异常空转的硬上限。
BATTLE_RUN_SAFETY_CAP = 30      # 单次运行最多场次
BATTLE_REMATCH_CAP = 10         # 同一关战败后最多重战次数
BATTLE_STALL_ALERT = 600        # 对战单场实耗 5~8 分钟，卡住告警阈值放宽到 10 分钟

# 随机对战四档级别：OCR 文案（简繁/异体容错）+ 次序。
_RANDOM_TIERS = (
    ("beginner",     ("初級", "初级", "初級對戰", "初级对战")),
    ("intermediate", ("中級", "中级", "中級對戰", "中级对战")),
    ("advanced",     ("高級", "高级", "高級對戰", "高级对战")),
    ("elite",        ("精英", "精英對戰", "精英对战")),
)
_RANDOM_TIER_KEYS = tuple(k for k, _ in _RANDOM_TIERS)


def _random_tier_name(tier: str) -> str:
    return {"beginner": "初级", "intermediate": "中级",
            "advanced": "高级", "elite": "精英"}.get(tier, tier)


def _random_tier_kw(tier: str):
    return next((kw for k, kw in _RANDOM_TIERS if k == tier), ())


def _random_tier_rows(img):
    """读取随机对战列表中可见的档位行：{key, y, tap, done, total}。

    列表页每档显示「初級/中級/高級/精英」标签与课题进度 X/Y（实测 OCR 稳定），
    两档一屏、向下滚动切换。据此既能选单一档位，也能判断是否该进下一档。
    """
    rows = []
    try:
        hits = vision.ocr_texts(img)
    except Exception:
        return rows
    texts = [(str(h.get("text", "")).replace(" ", ""), h) for h in hits
             if h.get("score", 0) >= 0.45]
    for key, kws in _RANDOM_TIERS:
        lh = None
        for text, h in texts:
            if any(k in text for k in kws):
                lh = h
                break
        if lh is None:
            continue
        ly = int(lh.get("cy", 0))
        # 课题进度 X/Y：与档位标签同列（cx 接近），位于其下方 100~220px
        done = total = None
        for text, h in texts:
            m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", text)
            if not m:
                continue
            if abs(int(h.get("cx", 0)) - int(lh.get("cx", 0))) > 140:
                continue
            dy = int(h.get("cy", 0)) - ly
            if 60 <= dy <= 240:
                done, total = int(m.group(1)), int(m.group(2))
                break
        rows.append({"key": key, "y": ly, "tap": (610, min(ly + 70, 1180)),
                     "done": done, "total": total})
    rows.sort(key=lambda r: r["y"])
    return rows


def _random_tier_complete(row) -> bool:
    """档位课题是否全部完成：X>=Y 且 Y>0。"""
    try:
        total = int(row.get("total") or 0)
        done = int(row.get("done") or 0)
        return total > 0 and done >= total
    except (TypeError, ValueError):
        return False


def _find_random_tier_row(tier: str, max_scrolls: int = 4):
    """在当前随机对战列表中找到指定档位行；必要时向下滚动列表。"""
    key = tier if tier in _RANDOM_TIER_KEYS else "beginner"
    kws = _random_tier_kw(key)

    # 2026-12-19 16:19 事故：打完一场后游戏会自动把画面带回「该档位详情页」
    # （课题已 ✓、有「對戰！」按钮、连胜数），而非停在列表。此时 _probe 只会看到
    # battle_detail → 四个档位全部"未定位"→ 任务以"完成1场"提前结束。
    # 修复：定位前若确认停在"打完后的详情页"（非自家对战进行中、且有开始按钮
    # 模板），先点 X 退回列表再找。护栏：对战进行中绝不点 X（X 落在手牌上会
    # 误开卡牌弹窗/投降）。
    _pre = vision.decode(engine.shot())
    if _battle_kind(_pre) == vision.SCREEN_BATTLE_DETAIL:
        _pre_items = vision.ocr_texts(_pre)
        if not vision.battle_in_progress(_pre, _pre_items) and \
                vision.match_template(_pre, "battle_start_button", 0.72) is not None:
            _close = config.anchor("battle_close") or [360, 1210]
            _log("INFO", "定位档位前：打完后的详情页，点 X 退回列表")
            engine.tap(_close[0], _close[1], delay=1.5)
            try:
                _battle_wait(lambda im: _battle_kind(im) == vision.SCREEN_BATTLE_LIST,
                             12, "对战列表", interval=1.0, scene="battle_list")
            except TimeoutError:
                pass

    def _probe():
        """返回 (img, rows)；不在对战列表页返回 (None, None)。"""
        im = vision.decode(engine.shot())
        if _battle_kind(im) != vision.SCREEN_BATTLE_LIST:
            return None, None
        return im, _random_tier_rows(im)

    # 2026-12-19 15:52 事故：原先用 _battle_at_list(img,"random") 做前置门槛，
    # 但它依赖标题 OCR（「隨機對戰/對戟」），实机缺字变体（「隨機對(C2)」）会
    # 误判"不在列表"→直接 None→三档全跳过→任务提前结束。改为：只要分类是
    # 对战列表页即继续读档位行；档位标签「初級/中級/高級/精英」OCR 稳定，
    # 用它自身命中情况决定是否继续滚动，避免标题 OCR 单点故障。
    # 2026-12-19 18:27 实机事故：扫描四档后列表停在底部（advanced/elite），
    # 原「先向下滚 4 屏、再向上滑回顶」的第二遍在滚屏过渡帧 _probe()==None 时
    # 直接 break，回顶根本没完成 —— 初级/中级连续 3 次定位失败，白等 2 分钟。
    # 修复：先用 _scroll_battle_list_top() 无条件回顶（它不依赖页面分类），
    # 再从顶部逐屏向下找全四档；过渡帧只等待重试，绝不提前 break。
    # 从顶部逐屏向下找（覆盖四档）。过渡帧 img is None 时只等待重试，
    # 不把列表往任意方向推——避免误把刚回顶的列表推走。
    _scroll_battle_list_top()
    for _ in range(max_scrolls + 4):
        img, rows = _probe()
        if img is None:
            engine.sleep(1.0)
            img, rows = _probe()
        if img is None:
            continue  # 过渡帧：原地等，绝不盲滑
        hit = next((r for r in rows if r["key"] == key), None)
        if hit:
            return img, hit
        engine.swipe(360, 1000, 360, 560, duration=500, delay=1.2)  # 向下滚一屏（列表区内）
    # 兜底第二遍：再回顶一次，逐屏向下找（应对首次滚动被过渡帧吞掉）
    _scroll_battle_list_top()
    for _ in range(max_scrolls + 4):
        img, rows = _probe()
        if img is None:
            engine.sleep(1.0)
            continue
        hit = next((r for r in rows if r["key"] == key), None)
        if hit:
            return img, hit
        engine.swipe(360, 1000, 360, 560, duration=500, delay=1.2)  # 列表区内
    return None, None


def _scroll_battle_list_top(max_scrolls: int = 6):
    """把随机对战列表滚回顶部，保证从第一档开始扫描。

    2026-12-19 19:22 实机铁证：旧起点 y=420 落在页面顶部「卡包横幅」
    （不可滚动区），swipe 完全无效——列表永远停在底部 advanced/elite，
    初级/中级连续定位失败。起点必须落在【档位卡片区】y≈560~1050，
    实测 swipe(360,560→360,1050) 一次即可回顶读到 beginner。
    """
    for _ in range(max_scrolls):
        engine.swipe(360, 560, 360, 1050, duration=500, delay=1.0)
        img = vision.decode(engine.shot())
        rows = _random_tier_rows(img)
        if rows and rows[0]["key"] == "beginner":
            return


def _random_scan_tiers(mode: str = "random"):
    """扫描随机对战列表四档（初级/中级/高级/精英）的当前课题进度。

    随机对战的完成目标是「刷满所有档位课题」（打赢一场 X+1），与分级
    「只打首通」本质不同，必须能逐档读到 X/Y。列表一次只显示两档，
    逐屏滚动收集；同一档保留最近读到的进度。返回 {key: row}。

    2026-12-19 18:19 重构：替换旧的「单档打到底、回列表失败即跳过」逻辑，
    避免高级打完卡住后精英完全没打。
    """
    img = vision.decode(engine.shot())
    if _battle_kind(img) != vision.SCREEN_BATTLE_LIST:
        _return_to_battle_list(mode)
        img = vision.decode(engine.shot())
        if _battle_kind(img) != vision.SCREEN_BATTLE_LIST:
            return {}
    _scroll_battle_list_top()
    found = {}
    for _ in range(6):  # 4 档分 2 屏，留余量
        img = vision.decode(engine.shot())
        if _battle_kind(img) != vision.SCREEN_BATTLE_LIST:
            break
        for r in _random_tier_rows(img):
            prev = found.get(r["key"])
            # 若已读过带进度的行，别用无进度的同档行覆盖
            if prev is not None and prev.get("total") is not None and r.get("total") is None:
                continue
            found[r["key"]] = r
        if all(found.get(k, {}).get("total") is not None for k in _RANDOM_TIER_KEYS):
            break
        engine.swipe(360, 1000, 360, 560, duration=500, delay=1.0)  # 列表区内
    return found


def _open_random_tier(tier: str):
    """进入随机对战指定档位详情页，返回 (图像, 行信息)。"""
    img, row = _find_random_tier_row(tier)
    if row is None:
        raise AbortTask(f"未找到{_random_tier_name(tier)}对战档位")
    pt = row["tap"]
    engine.tap(pt[0], pt[1], delay=2.5)
    detail = _battle_wait(
        lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_DETAIL
                    or vision.match_template(im, "battle_start_button", 0.75) is not None),
        12, f"{_random_tier_name(tier)}对战详情页", interval=1.0,
        scene="battle_detail", loading_grace=30)
    return detail, row


def _open_battle_detail(level_index: int, mode: str = ""):
    # 先确认仍在对应模式列表，否则绝不按旧坐标盲点（会误入「他人的牌组」）。
    img = vision.decode(engine.shot())
    if not _battle_at_list(img, mode):
        _log("WARN", f"当前不在{('随机' if mode=='random' else '分级')}对战列表，重新进入")
        diagnostics.snapshot_unknown("battle_list_lost", img,
                                     "进入关卡前发现已离开对战列表")
        _open_battle_list(mode or str(config.get("battle_mode") or "random"))
    chevrons = config.anchor("battle_card_chevrons") or []
    if level_index >= len(chevrons):
        raise AbortTask("没有更多可检查的对战关卡")
    pt = chevrons[level_index]
    engine.tap(pt[0], pt[1], delay=2.5)
    return _battle_wait(
        lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_DETAIL
                    or vision.match_template(im, "battle_start_button", 0.75) is not None),
        12, "对战详情页", interval=1.0, scene="battle_detail", loading_grace=30)


def _ensure_auto_on(img, mode: str = None):
    """进战前确保游戏内「自动」开关为 ON（按当前对战模式读取独立设置）。"""
    if mode is None:
        mode = str(config.get("battle_mode") or "random")
    if not config.battle_get(mode, "auto_toggle", True):
        return img
    xy = config.anchor("battle_auto_toggle") or [665, 1210]
    if vision.is_auto_battle_on(img, tuple(xy)):
        _log("INFO", "游戏内「自动对战」已开启")
        return img
    for pt in (xy, [570, 1210]):
        engine.tap(pt[0], pt[1], delay=1.2)
        img = vision.decode(engine.shot())
        if vision.is_auto_battle_on(img, tuple(xy)):
            _log("INFO", "✅ 已勾选游戏内「自动对战」")
            return img
    raise AbortTask("无法开启游戏内自动对战开关，已跳过")


# 分级对战列表：级别标签 OCR 容错（简繁/异体），与随机档位同口径。
_RANKED_TIER_KWS = (
    ("beginner", ("初級", "初级", "初級對戰", "初级对战")),
    ("intermediate", ("中級", "中级", "中級對戰", "中级对战")),
    ("advanced", ("高級", "高级", "高級對戰", "高级对战")),
    ("elite", ("精英", "精英對戰", "精英对战")),
)


def _ranked_level_rows(img):
    """读取分级对战列表当前屏可见的每张关卡卡片。

    以级别标签（初級/中級/高級/精英）为锚点定位卡片，判定三种状态。
    **分级对战只看「首次通关奖励」是否存在，不看课题进度 X/Y**：
      open   = 有首通奖励可领：右侧有青色 EXP 圆标 + 沙漏，无锁图标
      done   = 首通奖励已领：EXP 圆标消失，只剩浅灰大勾（X/Y 旗标可能残留！）
      locked = 锁定（灰化 + 黑锁图标）
    实机关键教训（2026-12-18 20:55 用户反馈）：已通关领奖的关卡 X/Y 旗标会
    残留（如超级妖火红狐ex 显示 2/4 但已是大勾），若用 done<total 或"旗标存在"
    判定会把已领奖关卡误判为可打。故改用 EXP 圆标存在性作为奖励判据：
    圆标中心相对 tier 标签 cy 固定 +148px、x≈637（shot 720x1280 实测）。
    返回 [{key, name, tier, y, tap, state, done, total}, ...]，按 y 排序。
    """
    rows = []
    try:
        hits = vision.ocr_texts(img)
    except Exception:
        return rows
    texts = [(str(h.get("text", "")).replace(" ", ""), h) for h in hits
             if h.get("score", 0) >= 0.4]
    # 每个级别标签命中都是一张卡（同屏可能多张「高級」），逐行识别而非每级只取一个
    tier_anchors = []
    used_y = []
    for text, h in texts:
        cy = int(h.get("cy", 0))
        if cy < 470 or cy > 1190:  # 排除顶部标题/底部导航
            continue
        cx = int(h.get("cx", 0))
        if abs(cx - 370) > 160:    # 级别标签固定在卡片中列
            continue
        if any(abs(cy - uy) < 40 for uy in used_y):
            continue
        for tier, kws in _RANKED_TIER_KWS:
            if any(k in text for k in kws):
                tier_anchors.append((tier, h))
                used_y.append(cy)
                break
    tier_anchors.sort(key=lambda th: int(th[1].get("cy", 0)))
    # 全局锁图标位置（一屏可能多张锁定卡）；match_template_all 返回 (cx, cy) 列表
    lock_pts = vision.match_template_all(img, "ranked_lock_icon", threshold=0.72) or []
    # 全局 EXP 圆标位置：右侧青色「EXP」图标 = 关卡奖励存在（未领）。
    # 实机标定（2026-12-18）：EXP 圆标中心相对 tier 标签 cy 固定 +148px、x≈637。
    # 已领奖关卡该图标消失、只剩浅灰大勾；锁定/可打关卡均有此图标（灰化亦在）。
    # 2026-12-20 事故修复：0.78 阈值在滚动过渡帧会整帧漏检（实测同一关「超級
    # 麻麻鰻魚王ex」在屏7 检出 sat=103、相邻屏8 圆标在 (637,878) 却检不出），
    # 把有首通奖励的关卡误判 done 而漏领。降到 0.62：实测 0.55~0.6 检出的
    # 新增点全是真实圆标位置（x≈637、dy≈145~147），无误报。
    exp_pts = vision.match_template_all(img, "ranked_exp_badge", threshold=0.62) or []

    for tier, ah in tier_anchors:
        ly = int(ah.get("cy", 0))
        ax = int(ah.get("cx", 0))
        # 卡名：级别标签下方 25~85px，取含「牌组/牌組」或最长的横向文本
        names = [(t, h) for t, h in texts
                 if 20 <= int(h.get("cy", 0)) - ly <= 90
                 and abs(int(h.get("cx", 0)) - ax) <= 260
                 and ("牌組" in t or "牌组" in t)]
        if not names:
            names = [(t, h) for t, h in texts
                     if 20 <= int(h.get("cy", 0)) - ly <= 95
                     and abs(int(h.get("cx", 0)) - ax) <= 260
                     and len(t) >= 4]
        name, nh = (names[0] if names else ("", ah))
        # 旗标进度 X/Y：级别标签下方 120~200px，cx 与卡名接近
        done = total = None
        for t, h in texts:
            m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", t)
            if not m:
                continue
            dy = int(h.get("cy", 0)) - ly
            if 120 <= dy <= 205 and abs(int(h.get("cx", 0)) - ax) <= 240:
                done, total = int(m.group(1)), int(m.group(2))
                break
        # 锁图标：级别标签下方 55~135px，cx 接近卡中心（x≈365）
        locked = any(55 <= (int(p[1]) - ly) <= 140 and abs(int(p[0]) - ax) <= 130
                     for p in lock_pts)
        # EXP 圆标（奖励是否存在）：tier 标签下方约 +148px、x≈637（右侧图标区）。
        # 这是区分「已领奖(大勾)」与「有奖励(沙漏+EXP)」的唯一可靠判据：
        # 已通关领奖关卡的 X/Y 旗标会残留（如 2/4），绝不能再用 done<total 判定。
        row_exp = [p for p in exp_pts
                   if 115 <= (int(p[1]) - ly) <= 185 and int(p[0]) >= 560]
        has_reward = bool(row_exp)
        # 2026-12-20 核心修正：饱和度判据不再作为 open/locked 的主判据。
        # 事故根因：滚动过渡帧里真 open 关卡的 EXP 圆标饱和度会从 103 骤降到 ~69
        # （实测「超級麻麻鰻魚王ex」屏7 sat=103=open、相邻屏8 sat=69.7 被误判
        # locked），而锁定卡 sat 也在 55~69，两者区间重叠，旧 >=85 阈值把 open
        # 误判成 locked/done，导致首通漏领。
        # 新原则（宁可多选、不可漏领）：
        #   - 锁图标命中 → locked（锁图标检测稳定，0.72 阈值实测每屏可靠）；
        #   - 有 EXP 圆标 + 无锁 → open（含过渡帧灰化，一律当可打，点进去若锁定
        #     会在详情被拦下，不会误消耗）；
        #   - 无 EXP 圆标 → done（只剩浅灰大勾）。
        # 仅当 EXP 圆标饱和度极低（<40，接近纯灰、几乎不可能是 open 过渡帧）时
        # 才额外判 locked，作为锁图标被 UI 悬浮按钮遮挡漏检的兜底。
        exp_near_gray = False
        if has_reward:
            ex, ey = row_exp[0]
            y1, y2 = max(0, ey - 18), min(img.shape[0], ey + 18)
            x1, x2 = max(0, ex - 18), min(img.shape[1], ex + 18)
            if y2 > y1 and x2 > x1:
                hsv = cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
                exp_near_gray = float(hsv[:, :, 1].mean()) < 40
        if locked or (has_reward and exp_near_gray):
            state = "locked"   # 锁图标命中（可靠），或 EXP 圆标接近纯灰（遮挡兜底）
        elif has_reward:
            state = "open"     # 有 EXP 圆标 + 无锁 = 有首通奖励可打（含过渡帧灰化）
        else:
            state = "done"     # 无 EXP 圆标（只剩浅灰大勾）= 首通奖励已领 = 无奖励
        rows.append({"key": _ranked_level_key(name), "name": name, "tier": tier,
                     "y": ly, "tap": (600, min(ly + 75, 1190)),
                     "state": state, "done": done, "total": total})
    rows.sort(key=lambda r: r["y"])
    return rows


def _ranked_level_key(name: str) -> str:
    """卡名规范化，用于跨滚动去重（繁简、空白、ex 大小写统一后取前 5 字）。"""
    s = re.sub(r"\s+", "", str(name or ""))
    table = str.maketrans({"級": "级", "組": "组", "長": "长", "龍": "龙",
                           "魚": "鱼", "亞": "亚", "紅": "红",
                           "狐": "狐", "厭": "厌", "鯨": "鲸", "奇": "奇"})
    s = s.translate(table).lower().replace("牌组", "")
    # 2026-12-20：OCR 常在卡名里多读/漏读修饰字（「伽勒喵頭目」↔「伽勒丽喵頭目」、
    # 「超級麻麻鰻魚王」↔「超級麻麻魚王」），导致同一关生成不同 key 被重复打。
    # 去掉常见修饰/异体字后再截取，确保同一关在各种 OCR 读法下 key 稳定一致。
    for ch in ("丽", "麗", "超", "級", "级", "鰻", "鳗", "ex", "EX"):
        s = s.replace(ch, "")  # 「鰻/鳗」有时被 OCR 漏读，删掉让两种读法归一
    return s[:4]


def _ranked_scroll_top(max_scrolls: int = 8):
    """把分级列表滚回顶部，保证从第一张卡开始扫描。"""
    for _ in range(max_scrolls):
        engine.swipe(360, 560, 360, 900, duration=350, delay=0.7)
        img = vision.decode(engine.shot())
        rows = _ranked_level_rows(img)
        if rows and rows[0]["tier"] == "beginner":
            return


def _ranked_scan_levels(max_scrolls: int = 22):
    """小幅滚动扫描整张分级列表，按卡名去重收集所有关卡。

    每次仅滚动约一张卡高度（y 900→650，且相邻屏有重叠），避免大幅滑动
    跳过关卡。**到底判据必须是画面不再变化**：2026-12-18 21:57 真机事故中，
    精英档「超级寶石海星ex」在更深的一屏才有鲜艳 EXP 圆标，但此前两屏 OCR
    漏读卡名，旧逻辑「连续两次无新卡即停」在中级/高级档就提前退出，把可打
    关卡判成「无首通奖励」并整轮跳过。
    """
    _ranked_scroll_top()
    seen = {}
    prev_img = None
    still = 0
    for _ in range(max_scrolls):
        img = vision.decode(engine.shot())
        rows = _ranked_level_rows(img)
        # OCR 常把「分級對戰」读丢，导致 _battle_at_list 在关卡仍清晰可读时
        # 返回 False；只要还能识别到关卡卡片就继续扫，绝不能提前 break。
        if not rows and not _battle_at_list(img, "ranked"):
            break
        for r in rows:
            key = r["key"]
            if not key:
                continue
            if key not in seen:
                seen[key] = dict(r)
            else:
                # 2026-12-19 12:17 事故修复：同一关在不同滚动帧饱和度会摇摆
                # （真机实测「超级妖火红狐ex」鲜艳帧 S=101 → open、相邻灰化帧 S=56
                # → locked/done）。旧逻辑「非 done 即覆盖」让 locked 帧把 open 覆盖掉，
                # 导致开场扫描判 open=0 直接跳过，但 _ranked_first_open_level 又能定位到，
                # 用户看到「有首通奖励却没打」。修复：open 拥有最高优先级，一旦捕获
                # 永不被 done/locked 覆盖；同时把更鲜艳帧的进度信息带给该关。
                old_state = seen[key].get("state")
                if r["state"] == "open" or old_state not in ("open",):
                    seen[key].update(r)
        if prev_img is not None and vision.frame_diff_ratio(prev_img, img) < 0.02:
            still += 1
        else:
            still = 0
        prev_img = img
        if still >= 2:
            break
        engine.swipe(360, 900, 360, 650, duration=350, delay=0.7)
    levels = list(seen.values())
    levels.sort(key=lambda r: (_RANKED_TIER_ORDER.get(r["tier"], 9), r["y"]))
    return levels


_RANKED_TIER_ORDER = {t: i for i, (t, _) in enumerate(_RANKED_TIER_KWS)}


def _ranked_first_open_level(max_scrolls: int = 20, exclude_keys=None,
                             from_current: bool = False):
    """定位第一张「有首通奖励且未锁定」关卡并进入详情。

    判据只看 state=='open'（有 EXP 圆标 + 无锁 = 首通奖励可领），不读课题进度。
    2026-12-20 重构（用户明确要求「别每次都全识别一遍，直接打第一个未首通的」）：
      - from_current=False：从列表顶部找（开场 / 当前位置找不到时的回顶兜底）；
      - from_current=True：从当前滚动位置往后找，不滚回顶部、不回头扫已处理区域，
        打完一场后走这条快速路径，避免每场 22 屏全量重扫（慢且受过渡帧污染）。
    两轮 attempt：第一轮排除 exclude_keys（跳过本轮已打过的），第二轮不排除
    （覆盖战败未领奖、需要重打的关卡）。返回 (详情图像, 行信息)；无则 (None,None)。
    """
    exclude = set(exclude_keys or ())
    if not from_current:
        _log("INFO", "从列表顶部寻找有首通奖励的关卡…")
        _ranked_scroll_top()
    else:
        _log("INFO", "从当前位置继续往后找下一个有首通奖励的关卡（不回顶、不全扫）…")
    for attempt in (0, 1):
        cur_exclude = exclude if attempt == 0 else set()
        # 第二轮（不排除）若是从顶部模式，需重新滚回顶部，避免停在上轮扫描底部
        if attempt == 1 and not from_current:
            _ranked_scroll_top()
        for _ in range(max_scrolls + 1):
            img = vision.decode(engine.shot())
            rows = _ranked_level_rows(img)
            # 卡片可读时不因列表标题 OCR 漏读而退出。
            if not rows and not _battle_at_list(img, "ranked"):
                break
            opens = [r for r in rows if r["state"] == "open" and r["key"]]
            target = next((r for r in opens if r["key"] not in cur_exclude), None)
            if target:
                img2 = _open_ranked_level(target)
                return img2, target
            engine.swipe(360, 900, 360, 650, duration=350, delay=0.8)
        # 从当前位置往后找：到底即停，不回顶（回顶兜底交给外层调用方）。
        if from_current:
            break
    return None, None


def _open_ranked_level(row):
    """点击分级列表中的目标卡片进入对战详情，返回详情图像。"""
    pt = row["tap"]
    engine.tap(pt[0], pt[1], delay=2.5)
    return _battle_wait(
        lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_DETAIL
                    or vision.match_template(im, "battle_start_button", 0.75) is not None),
        12, f"{row.get('name') or '关卡'}对战详情", interval=1.0,
        scene="battle_detail", loading_grace=30)


def _random_challenge_incomplete(img) -> bool:
    """随机对战：出现彩色课题图标（非灰色已完成勾）表示课题未完成。"""
    return vision.match_template(img, "challenge_incomplete_icon", 0.8) is not None


_BATTLE_WIN_KW = ("勝利", "胜利", "VICTORY", ">You Win", "WIN", "獲勝", "获胜")
_BATTLE_LOSE_KW = ("敗北", "败北", "戰敗", "战败", "DEFEAT", "LOSE", "You Lose",
                   "輸了", "输了", "失敗", "失败", "惜敗", "惜败", "戰畋", "战畋")
# 结果页通用特征：胜负结算页都会出现，用于兜底判定「这一场已打完」。
# 对战次数任务的规则是「失败也算一次」，所以只要确认进入了结算页就应计数，
# 不必强求分清输赢——分不清时用 "finished" 表示「已结束」即可。
_BATTLE_RESULT_KW = ("NEXT", "Next", "下一步", "接下來", "接下来", "繼續", "继续",
                     "報酬", "报酬", "經驗", "经验", "獲得", "获得", "點數", "点数")


def _battle_result_kind(img):
    """识别对战结果：模板优先，OCR 兜底（新样式结果页也能识别）。

    返回 win / lose / finished / None。win、lose、finished 都表示
    「这一场对战已经打完」，调用方按场数计数时三者一视同仁（失败也算次数）。
    """
    if vision.match_template(img, "battle_result_lose", 0.8) or \
       vision.match_template(img, "battle_result_lose2", 0.8):
        return "lose"
    if vision.match_template(img, "battle_result_win", 0.8) or \
       vision.match_template(img, "battle_result_win2", 0.8):
        return "win"
    texts = "".join(h["text"] for h in vision.ocr_texts(img))
    if any(k in texts for k in _BATTLE_LOSE_KW):
        return "lose"
    if any(k in texts for k in _BATTLE_WIN_KW):
        return "win"
    # 兜底：认出结果页的通用按钮/奖励字样即视为对战已结束，避免失败页
    # 因繁体 OCR 漏识别而空等到超时、导致这一场被漏计。
    if any(k in texts for k in _BATTLE_RESULT_KW):
        return "finished"
    return None


def _wait_battle_result(mode: str = None):
    """等待胜利/战败结算页，超时按当前对战模式的独立设置读取。

    只要识别出结算页（胜/负/通用特征）即返回；「对战X次」任务失败也算次数，
    所以这里返回什么结果都会被计入一场。
    """
    if mode is None:
        mode = str(config.get("battle_mode") or "random")
    timeout = float(config.battle_get(mode, "result_timeout", 300))

    def _is_result(im):
        # 护栏：对战进行中（对手标签/多HP战场，且无勝利/敗北等强特征）时
        # 绝不算结果。2026-12-18 21:13 卡面效果字「獲得/點數」误命中宽泛
        # 关键词导致提前返回，进而把进行中的对局投降退出、跳回首页。
        if vision.battle_in_progress(im):
            return False
        # 2026-12-19 13:01 事故：详情页有「首次過關報酬/獲得」字样，点开始后
        # 画面尚在详情页时被误判 finished（假结算）。结算页绝不会是详情页，
        # 明确排除；同时排除 start 按钮仍在的对战入口页。
        k = _battle_kind(im)
        if k == vision.SCREEN_BATTLE_DETAIL or \
                vision.match_template(im, "battle_start_button", 0.75):
            return False
        return _battle_result_kind(im) is not None

    img = _battle_wait(_is_result, timeout, "对战结果", interval=3.0,
                       scene="battle_result", loading_grace=30)
    return _battle_result_kind(img) or "finished"


def _battle_continue_point(img):
    """优先点结算页 OCR 到的 NEXT / 接下來 / 繼續，避免固定坐标误触底部导航。"""
    hit = vision.ocr_find(img, "NEXT", "Next", "下一步", "接下來", "接下来",
                          "點擊來繼續", "点击来继续", "繼續", "继续", min_score=0.45)
    if hit:
        return int(hit["cx"]), int(hit["cy"])
    return None


def _pass_result_pages(mode: str) -> None:
    """结算页推进到该模式列表；2026-12-18 改为按识别结果分支，不再盲点固定坐标。"""
    seen_result = False
    last_img = None
    # 结算→继续→奖励弹窗→推荐牌组→回列表可能多步，放宽到 14 次避免领奖后步数耗尽
    for i in range(14):
        img = vision.decode(engine.shot())
        last_img = img
        kind = _battle_kind(img)
        if kind == vision.SCREEN_BATTLE_LIST and (not mode or _battle_at_list(img, mode)):
            _log("INFO", "结算后已回到对战列表")
            return
        if kind == vision.SCREEN_BATTLE_DETAIL:
            # 战败后游戏直接回到本关详情页（大「對戰！」+ 首通奖励仍在）。
            # 不在这里做任何点击：外层重战分支会复用这张详情页，或点 X 回列表。
            _log("INFO", "结算后回到关卡详情页，保留页面供重战/返回列表（不重复进列表）")
            return
        if kind in (vision.SCREEN_BATTLE_MENU, vision.SCREEN_BATTLE_HOME):
            _log("INFO", f"结算后到达{kind}，重新进入对战列表")
            _return_to_battle_list(mode)
            return
        if kind == vision.SCREEN_LOADING:
            # 过场页不接受点击；原 8 次轮询会被一次长加载耗尽，误报结果页卡死。
            _log("INFO", "结算后进入加载过场页，原地等待（不点击）")
            for _ in range(30):
                engine.sleep(1.0)
                if not vision.loading_screen(vision.decode(engine.shot())):
                    break
            continue
        if kind == vision.SCREEN_BATTLE_CARD_POPUP or \
                vision.battle_card_detail_popup(img):
            # 2026-12-19 13:01 事故：点 X 误开对战内卡牌详情弹窗，挡住了对局，
            # 自动对战无法继续。点弹窗外左侧空白关闭（不点中心/不投降/不按返回）。
            pt = tuple(config.anchor("battle_card_detail_close") or [35, 600])
            _log("INFO", "对战内卡牌详情弹窗，点左侧空白处关闭（不投降）")
            engine.tap(pt[0], pt[1], delay=1.0)
            continue
        if vision.battle_result_card_page(img):
            # 2026-12-19 18:34 事故：胜利后「勝利！+ 大卡牌」展示页 OCR 读不出
            # 艺术字，分类 unknown → 走未知页重建列表 → _go_home 在详情页/列表
            # 反复横跳超时。这里按结算继续锚点推进（底部「點擊來繼續」区）。
            pt = config.anchor("battle_result_continue") or [360, 1210]
            _log("INFO", "结算后大卡牌展示页（勝利/戰敗），点底部继续推进")
            engine.tap(pt[0], pt[1], delay=1.5)
            continue
        if kind == vision.SCREEN_BATTLE_ACTIVE or vision.battle_in_progress(img):
            # 对局尚未结束（自动对战还在打 / 上一帧结果误判提前返回）：继续等待
            # 真正的结算，绝不能投降退出或当异常页重建列表——否则用户会看到
            # 「没打完就跳回首页」（2026-12-18 21:13 事故的直接触发点）。
            _log("INFO", "对战仍在进行，继续等待本局结算（不投降、不回列表）")
            try:
                _wait_battle_result(mode)
            except (TimeoutError, AbortTask, ADBError):
                pass
            continue
        if _daily_reward_popup(img):
            # 分级首通/活动奖励弹窗：必须先领掉，否则关卡停在「有奖励」态、
            # 后续重扫仍判可打导致重复挑战，甚至卡在弹窗直到全局超时。
            # 用严格判据（标题横幅+OK按钮），避免结算页「報酬」字样误命中。
            info = vision.classify_screen(img)
            pt = tuple(info.get("back_point") or ()) or \
                 tuple(config.anchor("giftbox_reward_ok") or [360, 825])
            _log("INFO", f"结算后弹出奖励弹窗，点击领取 {pt}")
            engine.tap(int(pt[0]), int(pt[1]), delay=1.5)
            continue
        if kind == vision.SCREEN_BATTLE_SUGGESTION:
            # 战后推荐牌组弹窗（实测 17:23 截图）：点 X，不能继续点底部按钮
            x = config.anchor("battle_suggestion_close") or [360, 1030]
            _log("INFO", "结算后弹出推荐牌组，点 X 关闭")
            engine.tap(x[0], x[1], delay=1.5)
            continue
        if kind == vision.SCREEN_BATTLE_RESULT or _battle_result_kind(img):
            if not seen_result:
                diagnostics.snapshot_unknown("battle_result_seen", img,
                                             "对战结算页样本（用于确认 NEXT 按钮位置）",
                                             dedupe_sec=0)
                seen_result = True
            pt = _battle_continue_point(img)
            if pt is None:
                pt = config.anchor("battle_result_continue" if i % 2 else "battle_result_tap") \
                     or [360, 1200]
            # 安全护栏：结算卡面页的「查看牌組」在 y≈0.83h，OCR 若把它读成
            # 「繼續」等字会误点；该区间一律改用最底部继续区。
            h = img.shape[0]
            if pt and 0.78 * h <= pt[1] <= 0.90 * h:
                pt = config.anchor("battle_result_continue") or [360, 1210]
            _log("INFO", f"结算页点击继续推进（第 {i + 1} 步）")
            engine.tap(int(pt[0]), int(pt[1]), delay=1.5)
            continue
        # 其它页面（含上一轮误入的「他人的牌组」）不再连点，留档后安全重建列表
        diagnostics.snapshot_unknown("battle_result_pages_unexpected", img,
                                     f"结算后到达{limitsafe(kind)}")
        _return_to_battle_list(mode)
        return
    diagnostics.snapshot_unknown("battle_result_pages", last_img,
                                 "结算页连续点击后仍未返回对战列表")
    raise AbortTask("结果页连续点击后仍未返回对战列表")


def limitsafe(value) -> str:
    """日志文本清理：分类值只保留短标识，避免异常字符刷屏。"""
    return str(value)[:40]


def _battle_one_match(mode, level, start):
    """进入指定关卡打一场（含自动开关），返回结果字符串。"""
    img = _open_battle_detail(level, mode)
    return _battle_from_detail(img, mode, start)


def _battle_from_detail(img, mode, start):
    """从已打开的对战详情页打一场（不再重复定位关卡），返回结果字符串。

    供列表三态识别后的分级对战使用：详情页已由滚动定位进入，若再走
    _open_battle_detail 的固定锚点会误点其它关卡。
    """
    img = _ensure_auto_on(img, mode)
    # 2026-12-19 13:01 事故根因：点「對戰！」后只 sleep 2s 就直接等结算，
    # 详情页残留的「報酬/獲得」被误判为 finished（假结算），脚本以为打完了，
    # 去详情页点 X 时 X 锚点落在刚加载出的手牌上、点开卡牌详情弹窗，随后
    # _go_home 把真实对战当误入而投降。修复：置自家对战标志 + 先等真正进入
    # 对战棋盘/加载过场，避免把详情页当结算页。
    _set_battle_in_match(True)
    engine.tap(start[0], start[1], delay=2.0)
    try:
        # 先确认离开详情页、进入对局或加载过渡；这一步杜绝「假结算」。
        try:
            _battle_wait(
                lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_ACTIVE
                            or vision.battle_in_progress(im)
                            or vision.loading_screen(im)),
                30, "进入对战棋盘", interval=1.0, scene="battle_enter")
        except (TimeoutError, AbortTask, ADBError):
            # 超时不致命：继续按结算流程处理（可能已经很快打完）。
            pass
        result = _wait_battle_result()
        _pass_result_pages(mode)
        return result
    finally:
        # 只有在确认已离开对局（列表/详情/首页）时才清标志；仍在棋盘上时
        # 交给 _pass_result_pages / _return_to_battle_list 继续等待，避免投降。
        cur_kind = _battle_kind(vision.decode(engine.shot()))
        if cur_kind not in (vision.SCREEN_BATTLE_ACTIVE,):
            _set_battle_in_match(False)


def task_auto_battle():
    """自动单人对战：随机/分级二选一，默认关闭（安全）。

    场次由完成条件驱动：随机=课题完成/档位完成，分级=首通完成；
    旧版「循环对战 / 非循环时每次最多场次」已移除，仅保留内部硬上限
    BATTLE_RUN_SAFETY_CAP 与 global_timeout 双重防呆。
    """
    state.task_start("task_auto_battle", "自动单人对战")
    mode = str(config.get("battle_mode") or "random")
    if mode not in ("random", "ranked"):
        mode = "random"
    max_matches = BATTLE_RUN_SAFETY_CAP
    # 对战单场实耗可达 4~6 分钟，全局 900s 只够 2 场就误判超时（实测 20:28）。
    # 申请与场次数匹配的独立预算；仍受 max_actions（BATTLE_RUN_SAFETY_CAP）硬上限约束。
    # 2026-12-21：独立预算改由 battle_<mode>_max_seconds 配置（默认随机 1800s /
    # 分级 3600s），不再写死 3600s——旧逻辑随机精英档 0/5 打了一整小时才超时中止。
    result_timeout = float(config.battle_get(mode, "result_timeout", 300))
    default_cap = 1800.0 if mode == "random" else 3600.0
    max_seconds = float(config.battle_get(mode, "max_seconds", default_cap) or default_cap)
    max_seconds = max(300.0, min(7200.0, max_seconds))
    # 软预算：循环在两场之间检查，到点正常收尾（不打断进行中的对战）。
    battle_budget = min(max_seconds, max(300.0, result_timeout * max_matches + 300))
    # 引擎硬上限：给最后一场留出结算余量；只有卡死/异常才会触达。
    engine_hard = battle_budget + result_timeout + 120.0
    engine.begin_task(max_actions=max_matches * 30 + 40, timeout_override=engine_hard)
    label = "随机对战" if mode == "random" else "分级对战"
    _log("INFO", f"=== 开始：自动单人对战（{label}，安全上限 {max_matches} 场，"
                 f"单次最长 {int(battle_budget)}s，到点在两场之间收尾）===")
    played = 0
    t_start = time.time()
    start = config.anchor("battle_start") or [360, 1090]
    close = config.anchor("battle_close") or [360, 1210]
    try:
        _open_battle_list(mode)
        if mode == "random":
            # ===== 随机对战：以「刷满所有档位课题进度」为完成条件 =====
            # 与分级的本质区别：分级只打首通奖励（一次性），随机是打赢一场就
            # 给该档课题进度 +1，必须把每个档位的 X/Y 打到 X>=Y 才算完成。
            # 因此每场结束都重新扫描四档最新进度，总挑「第一个未完成档位」打，
            # 直到四档全满或到达场次上限，绝不因某档一次回列表失败就跳过整档。
            tier = str(config.battle_get(mode, "tier", "beginner") or "beginner")
            if tier not in _RANDOM_TIER_KEYS:
                tier = "beginner"
            tier_mode = str(config.battle_get(mode, "tier_mode", "single") or "single")
            if tier_mode not in ("single", "progressive"):
                tier_mode = "single"
            start_idx = _RANDOM_TIER_KEYS.index(tier)
            order = [tier] if tier_mode == "single" else list(_RANDOM_TIER_KEYS[start_idx:])
            plan = (f"单档 {_random_tier_name(tier)}" if tier_mode == "single" else
                    "逐级刷满 " + "→".join(_random_tier_name(t) for t in order))
            _log("INFO", f"随机对战档位策略：{plan}（目标=四档课题全满，场次上限 {max_matches}）")

            stall_count = 0               # 连续读不到档位进度的轮次（防死循环）
            tier_stall = {k: 0 for k in order}   # 每档连续定位失败次数
            # 2026-12-21：真实进度停滞检测。旧逻辑用 played>last_played 判断
            # "有推进"，但 played 每场必 +1 → 条件恒真，tier_stall 恒被清零，
            # 实际从未生效（精英 0/5 连打 11 场、到 3600s 才停）。改为比较
            # 开打前后该档 OCR 进度 done 是否增加；连续 N 场不增则提前结束。
            no_progress = {k: 0 for k in order}
            no_progress_limit = max(1, int(config.battle_get(mode, "no_progress_limit", 8) or 8))
            pending = None                # 上一场结束待核对：(档位, 开打前进度done)
            while played < max_matches:
                if state.should_stop():
                    raise AbortAll("用户请求停止")
                if time.time() - t_start >= battle_budget:
                    _log("WARN", f"已达单次最长运行 {int(battle_budget)}s（已打 {played} 场），"
                                 f"在两场之间结束；未刷满的课题下次运行会继续")
                    break

                # 1) 扫描四档最新课题进度
                tiers = _random_scan_tiers(mode)
                if not tiers:
                    _log("WARN", "未读到任何档位进度，重新进入列表重试")
                    stall_count += 1
                    if stall_count >= 3:
                        _log("WARN", "连续读不到档位进度，随机对战结束")
                        break
                    try:
                        _open_battle_list(mode)
                    except (TimeoutError, AbortTask, ADBError):
                        pass
                    continue

                # 1.5) 上一场是否让该档进度真增加（OCR 进度可能滞后于结算）
                if pending is not None:
                    pend_key, before_done = pending
                    pending = None
                    now_row = tiers.get(pend_key)
                    now_done = now_row.get("done") if now_row else None
                    if (now_done is not None and before_done is not None
                            and int(now_done) > int(before_done)):
                        no_progress[pend_key] = 0
                    else:
                        no_progress[pend_key] = no_progress.get(pend_key, 0) + 1
                        _log("INFO", f"{_random_tier_name(pend_key)}课题进度未增加"
                                     f"（{before_done}→{now_done}，连续 "
                                     f"{no_progress[pend_key]}/{no_progress_limit} 场）")
                    if no_progress[pend_key] >= no_progress_limit:
                        _log("WARN", f"{_random_tier_name(pend_key)}连续 {no_progress_limit} 场"
                                     f"课题进度未增加（当前进度 {now_done}），提前结束随机对战，"
                                     f"避免继续空耗到超时；可稍后重试或调整档位")
                        break

                # 2) 选第一个「未完成」的档位（按 order 顺序）
                cur = None
                row = None
                for k in order:
                    r = tiers.get(k)
                    if r is not None and not _random_tier_complete(r):
                        cur, row = k, r
                        break
                if cur is None:
                    _log("INFO", "随机对战四档课题进度已全部刷满，结束")
                    break

                # 该档连续多次无进展则跳过，避免单档卡死拖住后面档位
                if tier_stall[cur] >= 3:
                    _log("WARN", f"{_random_tier_name(cur)}连续 {tier_stall[cur]} 次无进展，"
                                 f"暂时跳过，尝试其它档位")
                    tier_stall[cur] = 0
                    # 把该档标记为暂缓：从本轮 order 移除，下一轮重新纳入
                    skipped = cur
                else:
                    skipped = None

                if skipped:
                    # 找一个非暂缓的未完成档
                    cur, row = None, None
                    for k in order:
                        if k == skipped:
                            continue
                        r = tiers.get(k)
                        if r is not None and not _random_tier_complete(r):
                            cur, row = k, r
                            break
                    if cur is None:
                        _log("WARN", "除暂缓档外无其它未完成档位，随机对战结束")
                        break

                tname = _random_tier_name(cur)
                _log("INFO", f"瞄准 {tname} 课题进度 {row.get('done')}/{row.get('total')}")
                state.set_step(f"{label} {tname} 第 {played+1}/{max_matches} 场",
                               5 + played * 20, stall_threshold=BATTLE_STALL_ALERT)

                # 3) 定位并进入该档详情
                img, found = _find_random_tier_row(cur)
                if found is None:
                    _dimg = vision.decode(engine.shot())
                    _dtxt = "".join(str(h.get("text", "")) for h in vision.ocr_texts(_dimg))
                    _log("WARN", f"未定位到{tname}档位 kind={_battle_kind(_dimg)} OCR={_dtxt[:100]}")
                    diagnostics.snapshot_unknown("random_tier_locate_fail", _dimg,
                                                 f"未定位到{tname}档位时的画面")
                    tier_stall[cur] += 1
                    try:
                        _open_battle_list(mode)
                    except (TimeoutError, AbortTask, ADBError):
                        pass
                    continue

                pt = found["tap"]
                engine.tap(pt[0], pt[1], delay=2.5)
                detail = _battle_wait(
                    lambda im: (_battle_kind(im) == vision.SCREEN_BATTLE_DETAIL
                                or vision.match_template(im, "battle_start_button", 0.75) is not None),
                    12, f"{tname}对战详情", interval=1.0,
                    scene="battle_detail", loading_grace=30)
                detail = _ensure_auto_on(detail, mode)
                engine.tap(start[0], start[1], delay=2.0)
                result = _wait_battle_result()

                # 2026-12-19 18:34 事故：本场已打出结果（win），但结算后的页面
                # 推进/回列表抛 TimeoutError（胜利大卡牌页未识别 → _go_home
                # 反复横跳），异常冒泡到外层把整轮判成 "0 场、跳过"，伤亡的确
                # 打完的场次。修复：结果一旦确定立即计场次；页面推进/回列表
                # 单独兜底，失败只记 WARN——下一轮 _random_scan_tiers 会自行
                # 重进列表（见该函数入口的 _return_to_battle_list），不吞场次。
                played += 1
                _log("INFO", f"{tname} 第 {played} 场结束：{result}"
                             f"（累计 {played}/{max_matches}）")
                try:
                    _pass_result_pages(mode)
                    _return_to_battle_list(mode)
                except (TimeoutError, AbortTask, ADBError) as e:
                    _log("WARN", f"结算后回列表异常（本场已计入）：{e}；"
                                 f"下一轮扫描将重新进入列表")

                # 4) 本场已打完：记下开打前进度，下一轮扫描时核对是否真推进；
                #    同时清零该档定位失败计数与连续读不到进度的计数。
                pending = (cur, row.get("done"))
                tier_stall[cur] = 0
                stall_count = 0
                retry = ((result == "lose" and config.battle_get(mode, "rematch_on_loss", True))
                         or config.battle_get(mode, "challenge_rematch", True))
                if not retry:
                    _log("INFO", f"按设置不再重战，随机对战结束")
                    break
                if stall_count >= 5:
                    _log("WARN", "连续多轮无场次推进，随机对战结束（防呆）")
                    break
        else:
            # ===== 分级对战：只打「首次通关奖励」，直接打第一个未首通关卡 =====
            # 2026-12-20 重构（用户明确要求「别每次都全识别一遍，直接打识别到的
            # 第一个未首通的关卡就行，又不是得卡挑战」）：
            #   1) 开场不再 _ranked_scan_levels() 全量统计三态，直接找第一个 open；
            #   2) 打完一场回列表后从【当前位置往后】找下一个，不滚回顶部全扫；
            #   3) 只有当从当前位置找不到时，才回顶部找一轮做收敛兜底。
            # 首通判据见 _ranked_level_rows：EXP 圆标 + 无锁 = open，不再读课题 X/Y。
            played_keys = set()      # 本轮已打过关卡 key，跳过已领奖的，防重复
            from_top_next = True     # 开场从顶部找；打完后改从当前位置继续
            top_retry_used = False   # 本轮是否已用过「回顶兜底」，只用一次防死循环
            while played < max_matches:
                if state.should_stop():
                    raise AbortAll("用户请求停止")
                if time.time() - t_start >= battle_budget:
                    _log("WARN", f"已达单次最长运行 {int(battle_budget)}s（已打 {played} 场），"
                                 f"在两场之间结束")
                    break
                state.set_step(f"{label} 第 {played+1}/{max_matches} 场", 5 + played * 10,
                               stall_threshold=BATTLE_STALL_ALERT)

                detail, row = _ranked_first_open_level(
                    exclude_keys=played_keys, from_current=not from_top_next)
                if row is None:
                    if from_top_next or top_retry_used:
                        # 从顶部都找不到（或已回顶兜底过）→ 真正没有可打的关卡
                        _log("INFO", "已无带首通奖励且未锁定的关卡，分级对战正常结束")
                        break
                    # 从当前位置往后找不到 → 回顶部找一轮（覆盖前面未领/新解锁的关卡）
                    _log("INFO", "当前位置往后无可打关卡，回顶部找一轮（兜底）")
                    top_retry_used = True
                    from_top_next = True
                    continue
                # 找到后回到"从当前位置继续"模式
                from_top_next = False
                cur_key = row["key"]
                _log("INFO", f"定位到有首通奖励关卡：{row['name']}")
                # 用已打开的详情直接开打，绝不重新走固定锚点定位
                result = _battle_from_detail(detail, mode, start)
                played += 1
                _log("INFO", f"第 {played} 场（{row['name']}）结束：{result}")
                played_keys.add(cur_key)

                # 战败重战：重新定位仍为 open 的同一关，独立上限防卡死
                retries = 0
                while (result == "lose"
                       and config.battle_get(mode, "rematch_on_loss", True)
                       and played < max_matches
                       and retries < BATTLE_REMATCH_CAP):
                    if state.should_stop():
                        raise AbortAll("用户请求停止")
                    retries += 1
                    _log("INFO", f"战败后自动重战（第 {retries}/{BATTLE_REMATCH_CAP} 次）")
                    # 战败后游戏通常停在同一关详情页，先原地复用；否则短路径回列表。
                    cur = vision.decode(engine.shot())
                    if (_battle_kind(cur) == vision.SCREEN_BATTLE_DETAIL
                            and _detail_matches_level(cur, row)):
                        _log("INFO", "战败后仍在同一关详情页，直接点「对战！」重战"
                                     "（不回列表、不重扫）")
                        detail2, row2 = cur, row
                    else:
                        _return_to_battle_list(mode)
                        detail2, row2 = _ranked_first_open_level()
                    if row2 is None:
                        break
                    result = _battle_from_detail(detail2, mode, start)
                    played += 1
                    _log("INFO", f"重战第 {retries} 次（累计 {played} 场）：{result}")

                # 打完并领奖后回列表，继续从当前位置往后找下一个（不做全量重扫）
                _return_to_battle_list(mode)
                _log("INFO", f"已打 {played} 场，继续找下一个首通关卡（不回顶、不全扫）")

    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"自动对战未完成：{e}")
        try:
            _go_home()
        except (AbortTask, ADBError, TimeoutError):
            pass

    msg = f"{label}完成 {played} 场" if played else f"{label}无符合条件的关卡，已跳过"
    state.task_done("task_auto_battle", "success" if played else "skipped", msg)
    _log("INFO", f"=== 自动对战结束：{msg} ===")


# ============ 8b. 多人对战（與他人對戰，进入后立即投降）============
# 与「自动单人对战」完全独立：不依赖关卡列表，按设置场数反复「匹配→投降」。
# 全部靠图像识别定位（模板含图标+标签），不写死坐标：
#   - 对战首页「與他人對戰」入口：battle_multi_entry（不含「活動舉辦中」角标，
#     平时没有那行字也能命中；OCR 仅作兜底）
#   - 與他人對戰页模式卡：battle_multi_event / _random / _private 三张独立模板，
#     位置随活动/準備中变化也能全屏定位，且互相区分，绝不把私人/級別当目标
#   - 模式准备页「對戰！」：battle_multi_start（活動/隨機两页通用）
#   - 对战棋盘左下菜单按钮：battle_menu_btn（进入对战即点菜单→投降→确认）
_MULTI_MODES = {
    "event": {"tpl": "battle_multi_event", "name": "活動對戰賽",
              "kw": ("活動對戰", "活动对战", "活動對戟", "活动对戟", "活動戟", "活動戰")},
    "random": {"tpl": "battle_multi_random", "name": "隨機對戰賽",
               "kw": ("隨機對戰", "随机对战", "隨機對戟", "随机对戟", "隨機對賽",
                      "隨機戟", "随機對")},
    "private": {"tpl": "battle_multi_private", "name": "私人對戰賽",
                "kw": ("私人對戰", "私人对战", "私人對戟", "私人戟")},
}
_MULTI_ALL_KW = tuple(k for m in _MULTI_MODES.values() for k in m["kw"])


def _multi_on_versus(img) -> bool:
    """当前是否为「與他人對戰」模式选择页（任一模式卡模板命中）。"""
    try:
        return bool(vision.multi_versus_tiles(img, 0.78))
    except Exception:
        return False


def _multi_on_mode_page(img) -> bool:
    """当前是否为多人对战模式准备页（含「對戰！」按钮）。"""
    try:
        return vision.match_template(img, "battle_multi_start", 0.8) is not None
    except Exception:
        return False


def _multi_on_battle_home(img) -> bool:
    """当前是否为「對戰」首页（單人對戰 / 與他人對戰 两张入口卡）。"""
    try:
        if vision.match_template(img, "battle_multi_entry", 0.78) is not None:
            return True
        return _battle_kind(img) == vision.SCREEN_BATTLE_HOME
    except Exception:
        return False


def _multi_find_entry(img):
    """在「對戰」首页定位「與他人對戰」入口，返回 (pt, 方式)。"""
    hit = vision.match_template(img, "battle_multi_entry", 0.78)
    if hit:
        return hit[1], f"template={hit[0]}"
    try:
        hits = vision.ocr_texts(img)
    except Exception:
        hits = []
    for h in hits:
        if h.get("score", 0) < 0.45:
            continue
        t = str(h.get("text", "")).replace(" ", "")
        cy = int(h.get("cy", 0))
        # 只认对战首页下方卡片区（标签在 y≈995）；排除與他人對戰页顶部标题等
        if 850 <= cy <= 1060 and any(k in t for k in (
                "與他人對戰", "与他人对战", "舆他人對", "與他人對戟",
                "舆他人對戟", "與他人對载")):
            return (int(h.get("cx", 188)), cy - 10), "ocr"
    return None, ""


def _multi_tile_label_ok(img, tile_pt, mode) -> bool:
    """模板二次校验：命中位置下方标签 OCR 是否确实属于该模式（防模板混淆）。"""
    kws = _MULTI_MODES[mode]["kw"]
    try:
        hits = vision.ocr_texts(img)
    except Exception:
        return True   # OCR 不可用：信任模板（三模板实测互相区分度 >0.6）
    for h in hits:
        if h.get("score", 0) < 0.4:
            continue
        t = str(h.get("text", "")).replace(" ", "")
        cx, cy = int(h.get("cx", 0)), int(h.get("cy", 0))
        if abs(cx - int(tile_pt[0])) > 150:
            continue
        if not (-90 <= cy - int(tile_pt[1]) <= 150):
            continue
        if any(k in t for k in _MULTI_ALL_KW):
            return any(k in t for k in kws)
    return True


def _multi_choose_mode(img, pref="auto"):
    """在「與他人對戰」页按模板识别选目标模式卡，返回 (mode, pt, 说明)。

    auto/event：活动對戰賽优先，没有（活动结束）才选隨機對戰賽；
    random：只选隨機對戰賽。私人/級別等其它卡永不点击。
    """
    try:
        tiles = vision.multi_versus_tiles(img, 0.78)
    except Exception:
        tiles = {}
    pref = str(pref or "auto").lower()
    order = ("event", "random") if pref in ("auto", "event") else ("random",)
    rejected = []
    for mode in order:
        hit = tiles.get(mode)
        if not hit:
            continue
        score, pt = hit
        if not _multi_tile_label_ok(img, pt, mode):
            rejected.append(f"{mode}标签不符")
            continue
        return mode, pt, f"template={score}"
    return None, None, ("、".join(rejected) if rejected
                        else "未识别到目标模式卡（可能活动未开放且随机入口未显示）")


def _multi_open_versus():
    """从任意页面进入：主界面 → 對戰首页 → 與他人對戰 模式选择页。"""
    _go_home()
    state.set_step("进入多人对战", 5)
    nav = config.anchor("battle_nav") or [490, 1240]
    for attempt in range(3):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if _multi_on_versus(img):
            return img
        if _multi_on_battle_home(img):
            break
        engine.tap(nav[0], nav[1], delay=2.2)
        try:
            _battle_wait(lambda im: (_multi_on_battle_home(im) or _multi_on_versus(im)),
                         8, "对战首页", interval=1.0, scene="battle_nav")
        except TimeoutError:
            engine.sleep(1.0)
    for attempt in range(3):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if _multi_on_versus(img):
            return img
        pt, how = _multi_find_entry(img)
        if pt is None:
            _log("WARN", f"对战首页未识别到「與他人對戰」入口（尝试 {attempt+1}/3）")
            engine.sleep(1.0)
            continue
        _log("INFO", f"点击「與他人對戰」入口 {list(pt)}（{how}）")
        engine.tap(int(pt[0]), int(pt[1]), delay=2.2)
        try:
            return _battle_wait(_multi_on_versus, 8, "與他人對戰选择页",
                                interval=1.0, scene="battle_versus")
        except TimeoutError:
            engine.sleep(1.0)
    raise AbortTask("未能进入「與他人對戰」页面")


def _multi_open_mode_page(pref="auto"):
    """确保进入目标模式的准备页（含「對戰！」），返回 (截图, 模式)。"""
    img = vision.decode(engine.shot())
    if _multi_on_mode_page(img):
        return img, "current"
    if not _multi_on_versus(img):
        img = _multi_open_versus()
    for attempt in range(4):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        mode, pt, desc = _multi_choose_mode(img, pref)
        if mode is None:
            _log("WARN", f"與他人對戰页未找到目标模式卡（{desc}，尝试 {attempt+1}/4）")
            engine.sleep(1.2)
            img = vision.decode(engine.shot())
            if not _multi_on_versus(img):
                img = _multi_open_versus()
            continue
        _log("INFO", f"识别到「{_MULTI_MODES[mode]['name']}」卡片 {list(pt)}（{desc}）")
        engine.tap(int(pt[0]), int(pt[1]), delay=2.2)
        try:
            detail = _battle_wait(_multi_on_mode_page, 8,
                                  f"{_MULTI_MODES[mode]['name']}准备页",
                                  interval=1.0, scene="battle_multi_mode")
            return detail, mode
        except TimeoutError:
            img = vision.decode(engine.shot())
            if _multi_on_mode_page(img):
                return img, mode
            if _multi_on_versus(img):
                continue
            raise AbortTask(f"点击{_MULTI_MODES[mode]['name']}后未进入对战准备页")
    raise AbortTask("未能进入多人对战准备页")


def _multi_cancel_matching():
    """在「正在尋找對戰對手」页点「取消」，退出匹配（超时兜底）。"""
    try:
        img = vision.decode(engine.shot())
        hit = vision.ocr_find(img, "取消", min_score=0.45)
        if hit:
            engine.tap(int(hit["cx"]), int(hit["cy"]), delay=1.5)
            return True
    except (ADBError, TimeoutError, AbortTask):
        pass
    return False


_MULTI_MATCH_FAIL_KW = ("無法於時間", "无法于时间", "成功連線", "成功连线",
                        "本次視為", "本次视为", "因此结束", "因此結束",
                        "連線失敗", "连线失败", "視為敗戰", "视为败战")


def _multi_wait_battle_ready(timeout: float):
    """点「對戰！」后等待：进入棋盘 → "active"；连接失败弹窗 → "error"。"""
    deadline = time.time() + max(20.0, float(timeout))
    saw_matching = False
    last_note = time.time()
    battle_cue_at = 0.0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            img = vision.decode(engine.shot())
        except (ADBError, TimeoutError):
            engine.sleep(1.0)
            continue
        # 1) 对战棋盘就绪：左下角菜单按钮模板最可靠（先于其它判定）
        if vision.match_template(img, "battle_menu_btn", 0.78) is not None:
            _log("INFO", "已进入多人对战棋盘（识别到对战菜单按钮）")
            return "active"
        try:
            texts = vision.ocr_texts(img)
        except Exception:
            texts = []
        joined = "".join(str(h.get("text", "")).replace(" ", "") for h in texts
                         if h.get("score", 0) >= 0.4)
        # 2) 连接失败弹窗（游戏已判败战）：点 OK → 等回到模式/选择页
        if any(k in joined for k in _MULTI_MATCH_FAIL_KW) and "OK" in joined.upper():
            ok_pt = None
            for h in texts:
                if str(h.get("text", "")).strip().upper() == "OK":
                    ok_pt = (int(h.get("cx", 360)), int(h.get("cy", 896)))
                    break
            if ok_pt is None:
                ok_pt = (360, 896)
            _log("WARN", f"多人对战连接失败弹窗（本场游戏判败战）：{joined[:50]}")
            engine.tap(ok_pt[0], ok_pt[1], delay=1.5)
            end = time.time() + 15.0
            while time.time() < end:
                if state.should_stop():
                    raise AbortAll("用户请求停止")
                try:
                    im2 = vision.decode(engine.shot())
                except (ADBError, TimeoutError):
                    engine.sleep(0.8)
                    continue
                if _multi_on_versus(im2) or _multi_on_mode_page(im2):
                    _log("INFO", "连接失败后已回到與他人對戰页面")
                    break
                engine.sleep(0.8)
            return "error"
        # 3) 匹配中：只等待
        if any(k in joined for k in ("正在尋找對戰對手", "正在寻找对战对手",
                                     "尋找對戰對手", "寻找对战对手", "尋找對手")):
            if not saw_matching:
                _log("INFO", "正在匹配多人对战对手…")
                saw_matching = True
            engine.sleep(1.0)
            continue
        # 4) 网络错误弹窗（101-7101 等）：点恢复按钮，不计场次
        if vision.looks_like_error_dialog(img):
            pt = vision.error_retry_point(img) or config.anchor("dialog_retry") or [360, 1090]
            _log("WARN", "等待匹配时出现网络错误弹窗，点恢复按钮后继续等待")
            engine.tap(int(pt[0]), int(pt[1]), delay=2.0)
            engine.sleep(2.0)
            continue
        # 5) 加载/握手/先攻後攻过场：等待棋盘出现，绝不乱点
        if vision.loading_screen(img):
            engine.sleep(1.0)
            continue
        if any(k in joined for k in ("先攻", "後攻", "后攻", "你的回合", "對戰對手", "对战对手",
                                     "選擇出戰", "选择出战", "備戰寶可夢", "备战宝可梦")):
            # 开场动画（先攻/後攻/选初始）期间菜单按钮可能尚未渲染；持续 8 秒后
            # 仍见到对战开场文字即视为已进对战，交给投降流程（menu 模板/锚点兜底）。
            if battle_cue_at == 0.0:
                battle_cue_at = time.time()
            elif time.time() - battle_cue_at >= 8.0:
                _log("INFO", "已检测到对战开场画面，开始执行投降")
                return "active"
            engine.sleep(1.0)
            continue
        if time.time() - last_note > 15.0:
            _log("INFO", "等待多人对战开始中（匹配/加载）…")
            last_note = time.time()
        engine.sleep(1.0)
    raise TimeoutError(f"等待进入多人对战超时（{int(timeout)}s）")


def _multi_surrender(timeout: float = 30.0):
    """在对战棋盘上立即投降：左下菜单 → 投降 → 确认。

    全程优先 OCR 文本定位按钮，OCR 漏字时回退已验证锚点；返回是否点下确认。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        hit = vision.match_template(img, "battle_menu_btn", 0.78)
        pt = hit[1] if hit else (config.anchor("battle_menu") or [55, 1055])
        engine.tap(int(pt[0]), int(pt[1]), delay=1.2)
        # 等对战菜单出现（OCR：投降 / 設定 / 對戰紀錄）
        overlay = False
        for _ in range(6):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            im = vision.decode(engine.shot())
            try:
                joined = _battle_kw(im)
            except Exception:
                joined = ""
            if ("投降" in joined or "對戰紀錄" in joined or "对战纪录" in joined
                    or "設定" in joined or "设置" in joined):
                overlay = True
                break
            engine.sleep(0.6)
        if not overlay:
            engine.sleep(0.8)
            continue
        # 点菜单里的「投降」（OCR 定位 y≈700~950 的那一项；否则用锚点）
        give_pt = None
        try:
            for h in vision.ocr_texts(vision.decode(engine.shot())):
                t = str(h.get("text", ""))
                cy = int(h.get("cy", 0))
                if "投降" in t and 680 <= cy <= 960:
                    give_pt = (int(h.get("cx", 360)), cy)
                    break
        except Exception:
            pass
        if give_pt is None:
            give_pt = tuple(config.anchor("battle_surrender") or [360, 840])
        engine.tap(int(give_pt[0]), int(give_pt[1]), delay=1.2)
        # 等「確定要投降嗎？」确认弹窗
        dialog_ok = False
        for _ in range(5):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            im = vision.decode(engine.shot())
            try:
                joined = _battle_kw(im)
            except Exception:
                joined = ""
            if ("確定要投降" in joined or "确定要投降" in joined
                    or ("投降" in joined and any(k in joined for k in ("嗎", "吗", "？", "?")))):
                dialog_ok = True
                break
            # 菜单已收起且仍有「投降」字样：多为确认弹窗 OCR 漏了标题，按弹窗处理
            if "投降" in joined and not any(k in joined for k in ("對戰紀錄", "設定", "设置")):
                dialog_ok = True
                break
            engine.sleep(0.6)
        if not dialog_ok:
            engine.sleep(0.8)
            continue
        # 确认弹窗按钮：弹窗内 y>=620 的「投降」文本（标题在上方 y≈440）
        conf_pt = None
        try:
            for h in vision.ocr_texts(vision.decode(engine.shot())):
                t = str(h.get("text", ""))
                cy = int(h.get("cy", 0))
                if "投降" in t and cy >= 620:
                    conf_pt = (int(h.get("cx", 360)), cy)
                    break
        except Exception:
            pass
        if conf_pt is None:
            conf_pt = tuple(config.anchor("battle_surrender_confirm") or [360, 728])
        engine.tap(int(conf_pt[0]), int(conf_pt[1]), delay=1.8)
        _log("INFO", f"已确认投降 {list(conf_pt)}")
        return True
    return False


def _multi_wait_surrender_effect(timeout: float = 18.0):
    """确认投降后等结算页/离开棋盘（看到结算或模式页即返回）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        try:
            img = vision.decode(engine.shot())
        except (ADBError, TimeoutError):
            engine.sleep(0.8)
            continue
        if _multi_on_versus(img) or _multi_on_mode_page(img):
            return
        if vision.loading_screen(img):
            engine.sleep(0.8)
            continue
        try:
            if _battle_result_kind(img) is not None:
                engine.sleep(0.8)
                return
        except Exception:
            pass
        engine.sleep(0.8)


def task_multi_battle():
    """多人对战（與他人對戰）：按设置场数进入对战并立即投降。

    入口/模式卡/开始按钮/对战菜单按钮全部图像识别（模板+OCR 校验），
    图标位置变化不影响；每场退出后回主界面重新进入，绝不误点其它模式。
    """
    state.task_start("task_multi_battle", "多人对战")
    pref = str(config.get("battle_multi_mode", "auto") or "auto").lower()
    if pref not in ("auto", "event", "random"):
        pref = "auto"
    try:
        matches = int(config.get("battle_multi_matches", 3) or 3)
    except (TypeError, ValueError):
        matches = 3
    matches = max(1, min(99, matches))
    try:
        wait_sec = float(config.get("battle_multi_wait_seconds", 90) or 90)
    except (TypeError, ValueError):
        wait_sec = 90.0
    wait_sec = max(30.0, min(300.0, wait_sec))
    try:
        budget = float(config.get("battle_multi_max_seconds", 1800) or 1800)
    except (TypeError, ValueError):
        budget = 1800.0
    budget = max(120.0, min(7200.0, budget))
    engine.begin_task(max_actions=matches * 40 + 60,
                      timeout_override=budget + wait_sec + 180.0)
    _log("INFO", f"=== 开始：多人对战（目标 {matches} 场，进入即投降，"
                 f"模式={pref}，单次最长 {int(budget)}s）===")
    played = 0
    surrendered = 0
    failed_streak = 0
    t_start = time.time()
    try:
        while played < matches:
            if state.should_stop():
                raise AbortAll("用户请求停止")
            if time.time() - t_start >= budget:
                _log("WARN", f"已达单次最长运行 {int(budget)}s（已打 {played}/{matches} 场），"
                             f"在下一场前结束")
                break
            state.set_step(f"多人对战 第 {played+1}/{matches} 场",
                           5 + played * int(85 / max(matches, 1)),
                           stall_threshold=BATTLE_STALL_ALERT)
            # 1) 进入目标模式准备页
            try:
                page_img, mode = _multi_open_mode_page(pref)
            except (TimeoutError, AbortTask, ADBError) as e:
                _log("WARN", f"进入多人对战入口失败：{e}")
                failed_streak += 1
                if failed_streak >= 3:
                    _log("WARN", "连续 3 次无法进入多人对战入口，结束")
                    break
                try:
                    _go_home()
                except (AbortTask, TimeoutError, ADBError):
                    pass
                continue
            mname = _MULTI_MODES.get(mode, {}).get("name", "当前模式")
            # 2) 点「對戰！」（模板定位，避免点到牌组/任务等其它按钮）
            hit = vision.match_template(page_img, "battle_multi_start", 0.78)
            if hit is None:
                _log("WARN", "模式准备页未识别到「對戰！」按钮，重试")
                failed_streak += 1
                continue
            start_pt = hit[1]
            _log("INFO", f"第 {played+1}/{matches} 场（{mname}）：点击「對戰！」{list(start_pt)}")
            engine.tap(int(start_pt[0]), int(start_pt[1]), delay=2.0)
            # 3) 等进入棋盘 / 连接失败
            remaining = budget - (time.time() - t_start)
            if remaining <= 10:
                _log("WARN", "运行预算即将用尽，结束多人对战")
                break
            try:
                outcome = _multi_wait_battle_ready(min(wait_sec, remaining))
            except TimeoutError:
                _log("WARN", f"等待进入多人对战超时（上限 {int(wait_sec)}s），未计场次")
                _multi_cancel_matching()
                failed_streak += 1
                if failed_streak >= 3:
                    _log("WARN", "连续 3 场无法进入对战，结束多人对战")
                    break
                try:
                    _go_home()
                except (AbortTask, TimeoutError, ADBError):
                    pass
                continue
            if outcome == "error":
                # 连接失败被游戏判为败战，已消耗一次匹配，按一场计入
                played += 1
                failed_streak = 0
                _log("INFO", f"多人对战第 {played}/{matches} 场：连接失败（游戏判败战，已计入）")
                continue
            # 4) 已进入棋盘：立即投降
            if _multi_surrender():
                surrendered += 1
                played += 1
                failed_streak = 0
                _log("INFO", f"多人对战第 {played}/{matches} 场：已投降"
                             f"（累计投降 {surrendered} 场）")
                _multi_wait_surrender_effect()
                engine.sleep(1.0)
            else:
                failed_streak += 1
                _log("WARN", f"进入对战但未能完成投降（第 {failed_streak} 次），回主界面重试")
                if failed_streak >= 3:
                    _log("WARN", "连续 3 次投降失败，结束多人对战")
                    break
            try:
                _go_home()
            except (AbortTask, TimeoutError, ADBError) as e:
                _log("WARN", f"本场结束后回主界面异常：{e}")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"多人对战未完成：{e}")
        try:
            _go_home()
        except (AbortTask, TimeoutError, ADBError):
            pass
    msg = (f"多人对战完成 {played} 场（投降 {surrendered} 场）"
           if played else "多人对战未完成任何场次")
    state.task_done("task_multi_battle", "success" if played else "skipped", msg)
    _log("INFO", f"=== 多人对战结束：{msg} ===")


# ============ 9. 活动任务（新增功能，默认关闭）============
# 活动任务文字关键词（OCR 结果中可能出现繁简/异体，尽量多列）
_ACT_BATTLE_KW = ("對戰", "对战", "對戟", "对戟", "對夵", "對载", "对载", "對栽", "戰鬥", "战斗", "對决", "對決")
_ACT_GIVE_KW = ("分送", "交換", "交换", "贈送", "赠送")
_ACT_PACK_KW = ("開包力", "开包力", "開封", "开封", "擴充包", "扩充包", "充包")


def _act_on_task_page(img=None) -> bool:
    """统一判定：当前是否为任务页（一览网格 / 活动详情页）。"""
    if img is None:
        img = vision.decode(engine.shot())
    return _act_is_task_list(img) or _act_has_task_rows(img)


def _act_on_quest_page_loose(img) -> bool:
    """任务页判定（放宽版）：标题 OCR 之外，再用结构特征兜底。

    2026-12-12 事故：活动任务在任务列表页上因标题 OCR 漏识别被判成「未知页面」，
    随后每 1.5 秒盲点 (360,1080) 共 17 次——在任务列表页上等于连点任务卡片，
    用户看到的就是「不知道在干什么，一直在点」。底部标签栏（一覽/每日/…）与
    任务页标题是任务页独有的**结构**特征，不依赖单帧完整识别。

    注意：**不能**用「全部領取」当任务页判据——礼物盒页也有「全部領取」，
    会把礼物盒误认成任务页，进而在盒子页上执行任务扫描/点「一覽」返回键。
    """
    if _act_is_task_overview(img) or _act_has_task_rows(img):
        return True
    if vision.quest_tab_points(img):
        return True
    return bool(vision.ocr_find(
        img, "任務一覽", "任务一览", "任務一覺", "任一覺", "任一覽",
        "每日任", "每日任务", "社群週", "社群周", "特級任", "特级任",
        "主題收藏", "主题收藏", "已獲得所有報酬", "已获得所有报酬", "已得所有酬",
        min_score=0.4))


def _looks_like_start_screen(img) -> bool:
    """启动/加载画面（含无文字的绿色转圈过场）——只有这种画面才允许盲点。"""
    if vision.loading_screen(img):
        return True
    if vision.ocr_find(img, "點擊畫面", "点击画面", "點擎畫面", "点擎画面",
                       "擎畫面", "擊畫面", "開始遊戲", "开始游戏", "开始游",
                       "載入中", "载入中", "連接中", "连接中", min_score=0.4):
        return True
    # 2026-12-19 00:47 事故：账号切换/认证错误后游戏重启停在标题画面，
    # 「點擊畫面開始遊戲」OCR 常漏读（实测只读到 Ver.1.8.1 / 服务ID / 卡牌名），
    # 数字兜底把它判成 battle_active，_wait_game_home 不放行 → 对战导航失败。
    # 标题画面结构特征：版本/服务ID 文案 + 无底部导航 + 卡牌展示（非首页）。
    if (not vision.has_bottom_nav(img) and not _is_home_like(img) and
            vision.ocr_find(img, "Ver.", "ver.", "服务ID", "服務ID", min_score=0.4) and
            vision.battle_in_progress(img)):
        return True
    return False


def _act_open_task_page() -> bool:
    """进入任务页（若已在则直接返回）。

    2026-12-12 修正（用户反馈「活动任务这里不知道在干什么，一直在点」）：
    旧实现在「不是任务页」时每 1.5 秒盲点 (360,1080)，只要标题 OCR 漏识别就会
    在任务列表页上连点任务卡片（实测 17 次），还可能点进说明页导致后续全错。
    现在：
    - 已在任务页（含底部标签栏/全部領取等结构特征）→ 直接放行；
    - 等待阶段只有**启动画面**才允许点击（最多 6 次），其它未知页面只观察/按返回；
    - 从主页进任务页用多通道 `_is_home_like` 判定，不再只看 home_banner
      （活动横幅更换后模板会失配，把主界面误判成「已离开主界面」）。
    """
    first_img = vision.decode(engine.shot())
    if _act_on_quest_page_loose(first_img):
        _log("INFO", "已处于任务页，直接进入扫描")
        return True

    state.set_step("进入任务页", 20)
    deadline = time.time() + 25
    start_taps = 0
    unknown_wait = 0.0
    while time.time() < deadline:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if _act_on_quest_page_loose(img):
            _log("INFO", "等待后进入任务页")
            return True
        if _is_home_like(img):
            break
        if vision.looks_like_dialog(img):
            engine.dismiss_dialogs()
            continue
        if _looks_like_start_screen(img) and start_taps < 6:
            engine.tap(360, 1080, delay=1.5)
            start_taps += 1
            continue
        # 启动画面会长时间静止；但若 5 秒以上仍是「未知页面」，就别再干等，交给返回流程
        unknown_wait += 0.7
        if unknown_wait >= 5:
            _log("INFO", "当前页面既不是主界面也不是任务页，停止等待，改按返回回主界面")
            break
        engine.sleep(0.7)
    _log("INFO", f"等待阶段结束（启动画面点击 {start_taps} 次），准备从主页进任务页")

    # 从主界面点右下「任务」按钮。关键教训：绝不能因为 OCR 判定失败就 _go_home()
    # 退回主页再点——实机里任务页 OCR 会偶发漏识别，旧逻辑把刚打开的页面退回主页
    # 再点进去，来回弹窗直到超时（用户明确反馈）。这里用多通道判定 + 有限重试。
    for attempt in range(3):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        if _act_on_quest_page_loose(img):
            _log("INFO", f"已进入任务页（第 {attempt+1} 次确认）")
            return True
        if not _is_home_like(img):
            # 未知页面：先按一次返回；返回也不管用就直接走 _go_home() 的完整流程
            # （识别底部导航点主页图标 / 点弹窗 / 关页面），绝不盲点页面中间。
            _log("INFO", f"当前不在主界面/任务页（第 {attempt+1} 次），先按返回再尝试回主界面")
            engine.back(delay=1.4)
            if not _is_home_like(vision.decode(engine.shot())):
                try:
                    _go_home(max_taps=3)
                except (AbortTask, TimeoutError, ADBError):
                    pass
            continue
        tb = vision.home_task_button(img)
        pt = (tb["x"], tb["y"]) if tb else tuple(
            config.anchor("home_task_float") or [640, 1112])
        _log("INFO", f"点首页任务按钮 {list(pt)}（第 {attempt+1} 次）")
        engine.tap(pt[0], pt[1], delay=2.5)
        if _wait_daily_quest_page(timeout=8.0) or \
           _act_on_quest_page_loose(vision.decode(engine.shot())):
            _log("INFO", f"从主页进入任务页成功（第 {attempt+1} 次）")
            return True
    return False


def _act_parse_progress(text: str):
    """从文本中解析 'x/y' 进度，返回 (x, y)；无则 None。"""
    import re
    m = re.search(r"(\d+)\s*[/／]\s*(\d+)", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def _act_scan_current_screen(seen: set, battle_need: list, give_need: list, img=None):
    """扫描当前活动页画面上的任务行，累加未完成的对战/分送需求。
    img 可复用调用方已截取的帧，避免重复 ADB 截图。返回本次使用的帧供复用。"""
    if img is None:
        img = vision.decode(engine.shot())
    items = vision.ocr_texts(img)
    # 按 y 排序，逐行分类
    items = [it for it in items if it["score"] >= 0.45]
    items.sort(key=lambda it: it["cy"])

    # 注意：页面顶部的「已得所有報酬」是奖励总览文字，不代表任务全部完成
    # （冬日活动页顶也有它，但内部仍有未完成的对战任务），绝不能据此整页跳过。
    # 是否完成完全以逐行的「已领取/已達成」标记为准。

    # 行级完成标记：右侧状态文字（已领取/已達成）在实机中固定出现在任务标题
    # 下方约 110~130px、x≈560 处，OCR 不会和标题同一行，需按位置关联。
    # 用户 2026-12-12 确认：社群週任务「已完成的默认排在最下面」。因此一旦
    # 出现完成水印，其下方所有任务行都视为已完成——这解决了最底部任务的水印
    # 被底部导航遮挡、OCR 看不到而被误判成"未完成还差N次"的问题。
    # 注意：页面顶部的「已得所有報酬」是横幅，不代表任务全完成，绝不能当完成水印，
    # 否则整页未完成任务会被误杀；这里只认右侧卡片上的行级水印。
    _DONE_KW = ("已领取", "已領取", "已達成", "已达成", "CLEAR")
    done_marks = [it for it in items if it["cx"] > 440 and any(
        k in it["text"] for k in _DONE_KW)]
    # 完成区块起点：最靠上的那个完成水印 cy。其下方（含同行）任务行全部算完成。
    # 取 min 而非全部，是因为"最下面都是已完成"——从第一个水印往下就不需要再算缺口。
    done_block_y = min((m["cy"] for m in done_marks), default=None)
    if done_block_y is not None:
        _log("INFO", f"  检测到完成区块起点 cy={done_block_y}，其下方的任务行视为已完成")

    for it in items:
        t = it["text"].replace(" ", "")
        key = t
        if key in seen:
            continue
        # 跳过纯进度行、奖励数字行、已领取行、导航行（提前，避免已完成任务被误分类）
        if _act_parse_progress(t):
            continue
        if any(k in t for k in ("已領取", "已领取", "全部領取", "全部领取", "CLEAR", "已獲得", "已获得",
                                "已領", "已得", "任務一覽", "任务一览", "推薦任", "推荐任")):
            continue
        # 活动卡片标题含"任務/任务"+ 扩展包关键词时其实是卡片名，不是可执行的开包任务
        if ("任務" in t or "任务" in t) and len(t) > 14:
            continue
        kind = None
        if any(k in t for k in _ACT_PACK_KW):
            kind = "pack"          # 开包力抽卡：按用户要求跳过
        elif any(k in t for k in _ACT_BATTLE_KW):
            kind = "battle"
        elif any(k in t for k in _ACT_GIVE_KW):
            kind = "give"
        else:
            continue
        seen.add(key)
        # 只做「左侧带奖励图标」的任务（用户要求：只记录给奖励的任务）。
        # 实机 720x1280 规律：
        #   有奖励图标的卡片（如「對戰5次」「分送10次卡牌」）标题左边界 x≈243~255，
        #   图标/数量占左侧 x≈40~220；无奖励图标的行（如「交換3次」）标题顶格 x≈70。
        # 顶部出现「已獲得所有報酬」后，那些没奖励图标的行一律跳过。
        # 用标题左边界判断，并按实际画面宽度缩放，避免非 720 宽截图误判。
        frame_w = img.shape[1] if hasattr(img, "shape") else 720
        if it["x"] < 200 * frame_w / 720:
            _log("INFO", f"活动任务「{t}」左侧无奖励图标，跳过（只做有奖励的任务）")
            continue
        # 行级完成判断：右侧「已领取/已達成」水印位于标题下方约 110~130px。
        # 若该任务标题下方对应位置有完成标记，视为已完成，不计入需求。
        row_done = any(80 <= (m["cy"] - it["cy"]) <= 150 and abs(m["cx"] - it["cx"]) < 340
                       for m in done_marks)
        # 完成区块传播：已完成的任务统一排在列表最下面。水印在其对应标题下方
        # 约 117px，故只要本行标题位于完成水印上方 150px 之内或更靠下，即属完成区块。
        # 这覆盖了最底部任务水印被底部导航遮挡、OCR 看不到而被误判成
        # "未完成还差N次"的问题（实测「分送7次卡牌」被误算还差7次）。
        in_done_block = done_block_y is not None and it["cy"] >= done_block_y - 150
        if row_done or in_done_block:
            _log("INFO", f"活动任务「{t}」位于已完成区块（下方/已领取），跳过")
            continue
        # 找该行附近的进度 'x/y'（同一行或紧随其下 150px 内）。
        # 实机冬日历：任务标题 cy=813，进度「1/5」在 cy=930（下方 117px），故放宽到 150px。
        prog = _act_parse_progress(t)
        if not prog:
            for other in items:
                if other is it:
                    continue
                if 0 <= (other["cy"] - it["cy"]) <= 150 and abs(other["cx"] - it["cx"]) < 260:
                    p = _act_parse_progress(other["text"].replace(" ", ""))
                    if p:
                        prog = p
                        break
        if kind == "pack":
            _log("INFO", f"活动抽卡任务「{t}」按设置跳过（只做免费抽卡，不消耗开包力）")
            continue
        if prog and prog[0] >= prog[1]:
            _log("INFO", f"活动任务「{t}」进度 {prog[0]}/{prog[1]} 已完成，跳过")
            continue
        # 需求次数按「差额」计算：标题「對戰5次」+进度「2/5」→ 只需再打 3 场，
        # 不再打满标题里的 5 场。同一活动内多个档位共享累计计数（打一场同时推进
        # 2/3 与 2/5），故各任务都记录自己的差额，汇总时取最大差额而非求和。
        import re
        if prog:
            need = prog[1] - prog[0]
        else:
            m = re.search(r"(\d+)\s*次", t)
            need = int(m.group(1)) if m else 1
        need = max(0, min(need, 10))
        if need <= 0:
            continue
        prog_txt = f"{prog[0]}/{prog[1]}" if prog else "未知"
        if kind == "battle":
            battle_need.append(need)
            _log("INFO", f"发现活动对战任务「{t}」进度 {prog_txt}，还差 {need} 场")
        else:
            give_need.append(need)
            _log("INFO", f"发现活动分送任务「{t}」进度 {prog_txt}，还差 {need} 次")
    return img


# 任务首页可点进的活动卡片标题关键词
_ACT_CARD_KW = ("冬日", "佳節", "佳节", "主題特典", "主题特典", "每日任", "社群任", "社群題",
                "特級任", "特级任", "必得", "擴充包任", "扩充包任", "活動", "活动")

# 特级任务通行证（特级护照 / 战斗通行证）：未购买时页面顶部会显示"購買特級護照"
# 按钮、任务卡带金色锁图标。OCR 可能把「買」识别成「貿」、繁简混用，故放宽匹配。
_ACT_PASS_KW = ("護照", "护照", "通行證", "通行证")
_ACT_PASS_BUY_KW = ("購", "购", "貿", "贸", "首次", "免费", "免費")


def _act_pass_not_owned(img) -> bool:
    """判断当前是否为未开通通行证的特级任务页（是则整页跳过）。"""
    for it in vision.ocr_texts(img):
        if it["score"] < 0.45:
            continue
        t = it["text"].replace(" ", "")
        if any(k in t for k in _ACT_PASS_KW) and any(k in t for k in _ACT_PASS_BUY_KW):
            return True
    return False


def _act_is_task_overview(img) -> bool:
    """严格判断：是否为任务一览首页（非活动详情）。
    实机繁体 OCR 常把「任務一覽」误认成「任务一覺 / 任一覺 / 任务一覺」等形近字，
    且「推薦任」也可能漏识别。补充这些变体，避免已进入一览页却判失败而跳过。"""
    joined = "".join(h["text"] for h in vision.ocr_texts(img)).replace(" ", "")
    return any(k in joined for k in (
        "任務一覽", "任务一览", "任務一覺", "任务一覺", "任一覺", "任一覽",
        "推薦任", "推荐任",
        "主題收藏", "主题收藏",  # 一览网格页底部的标签，也是任务页独有特征
        # 注：不能用「設有登場期間」——商店「特別」页也有同样的活动文案，
        # 实测会把商店页误判成任务一览页（活动任务因此对着商店页扫描）。
    ))


def _act_is_task_list_strict(img) -> bool:
    """严格判定「真正的一覧网格页」，排除对戰聲援/30天禮物等活动详情页。

    2026-12-20 事故：_act_is_task_overview 把「主題收藏」当一覧特征，但
    「30天禮物」等活动详情页底部同样有「主題收藏」按钮，导致一覧卡片流程
    在详情页上误跑。真正的一覧页一定有标题「任務一覽/推薦任」或其 OCR 变体；
    活动详情页标题是活动名（對戰聲援/30天禮物/冬日佳節），没有这些词。
    函数内关键词与 _claim_quest_alert_cards 的自检保持一致。
    """
    joined = "".join(h["text"] for h in vision.ocr_texts(img)).replace(" ", "")
    return any(k in joined for k in (
        "任務一覽", "任务一览", "任務一覺", "任务一觉", "任一覺", "任一覽",
        "推薦任", "推荐任", "任務一", "任务一",
    ))


def _act_is_task_list(img) -> bool:
    """判断当前是否为任务相关页面（任务一览页或活动详情页）。"""
    if _act_is_task_overview(img):
        return True
    joined = "".join(h["text"] for h in vision.ocr_texts(img))
    # OCR 对繁体标题常漏字/简繁混用：实机「社群週任務」被识别成「社群任务」「社群凋」，
    # 「已獲得所有報酬」被识别成「已得所有酬」。这些是任务页独有的页面级特征（主页不会出现），
    # 避免用「分送/對戰」等宽泛词导致主页被误判为任务页。
    # 任务详情页（如只显示任务行）由 _act_has_task_rows 单独判定。
    return any(k in joined for k in (
        "冬日佳節", "冬日佳节", "主題特典", "主题特典", "社群週任", "社群任务", "社群凋", "社群週",
        "社群題任务", "社群題任",  # 繁体「社群週任務」OCR 误认变体
        "特級任", "特级任务", "每日任", "每日任务", "推薦任", "推荐任",
        "全部領取", "全部领取", "已獲得所有報酬", "已获得所有报酬", "已得所有酬", "已得所有報酬",
        "任務一覽", "任务一览", "任務一覺", "任务一覺", "任一覺", "任一覽",
        "主題收藏", "主题收藏",
    ))


def _act_has_task_rows(img) -> bool:
    """当前画面是否直接显示可扫描的任务行（分送/对战/交换 + 进度），
    即已是某个活动的任务详情页，可直接扫描，无需再切一览网格。"""
    texts = vision.ocr_texts(img)
    has_kind = any(any(k in it["text"] for k in
                       (_ACT_BATTLE_KW + _ACT_GIVE_KW))
                   for it in texts if it["score"] >= 0.45)
    has_progress = any(_act_parse_progress(it["text"].replace(" ", "")) for it in texts)
    return has_kind and has_progress


def _act_screen_reached_done_block(img) -> bool:
    """当前屏是否出现「已完成」水印（右侧 已領取/已達成/CLEAR）。

    用户 2026-12-12 明确：社群週任务「已完成的默认排在最下面，识别到就别继续下拉」。
    命中即可停止下拉扫描——既省动作，也避免继续下拉点到已完成任务/底部导航
    导致误退出。只认右侧卡片水印（cx>440），不认顶部「已得所有報酬」横幅。
    """
    for it in vision.ocr_texts(img):
        if it["score"] < 0.45 or it["cx"] <= 440:
            continue
        t = it["text"].replace(" ", "")
        if any(k in t for k in ("已领取", "已領取", "已達成", "已达成", "CLEAR")):
            return True
    return False


def _act_ensure_overview_tab():
    """确保处于任务「一覽」标签页（两列卡片网格页）。
    游戏会记住上次离开时的标签，可能停在「每日」「社群週」等详情页。
    - 左下角「一覽」返回键在 (约75,1210)；(140,1090) 是「必得卡牌」标签，点它会切错页。

    2026-12-12 修正：点「一覽」键前必须**确认当前是任务相关页面**。旧实现无条件
    连点 (75,1210) 三次，若当时其实在首页，这一点会落到左下角底部导航，把界面
    带到社群/其它页，后续判定全部错位（活动任务「一直在点」的连带原因）。

    2026-12-13 修正：详情页不再「就地扫描」就直接返回。游戏更新后任务页会记住
    上次停留的「每日」标签，活动扫描若停在详情页会把里面的任务行当成活动卡片，
    得到「发现 0 个活动卡片」。现在优先点 «一覽 切回卡片网格，切不回去才就地扫描。
    """
    # 只有确认是一览网格才直接放行；详情页必须走下面的 «一覽 返回流程。
    # OCR 对繁体标题偶发漏识别（单帧可能只剩「主题收藏」），连续多帧确认。
    for _ in range(3):
        img = vision.decode(engine.shot())
        if _act_is_task_overview(img):
            return True
        engine.sleep(0.3)
    # 左下角「«一覽」返回键（720x1280 固定分辨率），点它回任务一览网格
    for _ in range(4):
        img = vision.decode(engine.shot())
        if _act_is_task_overview(img):
            return True
        on_quest_page = (_act_on_quest_page_loose(img)
                         or _act_is_task_list(img) or _act_has_task_rows(img))
        if not on_quest_page:
            _log("INFO", "当前不是任务页，不点「«一覽」返回键（避免点到首页底部导航）")
            return False
        engine.tap(75, 1210, delay=1.5)
        for _ in range(2):
            img = vision.decode(engine.shot())
            if _act_is_task_overview(img):
                return True
            engine.sleep(0.3)
    # 兜底：确认仍在任务页但切不回网格时，允许就地扫描（兼容 OCR 漏识别）
    img = vision.decode(engine.shot())
    if _act_on_quest_page_loose(img) or _act_has_task_rows(img):
        _log("INFO", "未能切回任务一覽，改为在当前任务页就地扫描")
        return True
    return False


def _act_back_to_list():
    """从活动详情返回任务一览页（用返回键，最多几次）。"""
    for _ in range(5):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        engine.sleep(0.5)
        img = vision.decode(engine.shot())
        if _act_is_task_overview(img):
            return True
        # 返回后可能停在「每日」等其它标签页，主动切回「一覽」卡片网格
        if _act_is_task_list(img) and _act_ensure_overview_tab():
            return True
        # 如果回到了主界面，重新进任务页
        if _is_home_like(img):
            engine.tap(640, 1115, delay=2.5)
            engine.sleep(1.5)
            if _act_is_task_overview(vision.decode(engine.shot())):
                return True
        engine.back(delay=1.2)
    # 最后尝试：强制回主页再进任务页，并点「一覽」标签（游戏会记住上次的标签）
    try:
        _go_home()
        engine.tap(640, 1115, delay=2.5)
        engine.sleep(1.5)
        if _act_is_task_overview(vision.decode(engine.shot())):
            return True
        if _act_ensure_overview_tab():
            return True
    except (AbortTask, ADBError, TimeoutError):
        pass
    return False


def _act_card_done_overview(cy: int, cx: int, items: list) -> bool:
    """从一览页判断某活动卡片是否已完成（不点进去）。
    实机布局：进度标记（CLEAR! 或 x/y）在卡片标题下方约 110~210px，同列。
    左列标题 cx<300、标记 cx<420；右列标题 cx>=300、标记 cx>=420。"""
    col = 0 if cx < 300 else 1
    for m in items:
        mt = m["text"].replace(" ", "")
        dy = m["cy"] - cy
        if not (110 <= dy <= 210):
            continue
        mark_col = 0 if m["cx"] < 420 else 1
        if mark_col != col:
            continue
        if "CLEAR" in mt.upper():
            return True
        prog = _act_parse_progress(mt)
        if prog and prog[0] >= prog[1]:
            return True
    return False


def _act_scan_events(max_screens: int):
    """在任务一览页按卡片完成状态扫描：已 CLEAR/进度满的活动直接跳过不点进，
    只点进未完成的活动扫描其中的对战/分送任务。返回 (seen, battle_need, give_need)。
    """
    seen, battle_need, give_need = set(), [], []

    def collect_detail():
        """扫描当前活动详情的任务列表（向下滚动若干屏），累加任务需求。
        每个活动卡片独立进入，无需横滑底部标签（会重复覆盖其它活动）。
        优化：复用同一次截图做判定+扫描；滚动到底（画面指纹不变）即提前停止，
        不再对静止画面反复截图/OCR。"""
        # 点进卡片后等画面稳定：首帧常是切换过渡（仍是一览页），此时扫不到任务行。
        # 最多等几帧直到出现任务行特征（分送/对战/交换 + 进度）或页面文字变化。
        img = vision.decode(engine.shot())
        for _ in range(3):
            if _act_has_task_rows(img):
                break
            engine.sleep(1.0)
            img = vision.decode(engine.shot())
        # 复用这张已截好的图扫描，不再重复截图
        _act_scan_current_screen(seen, battle_need, give_need, img)
        _log("INFO", f"  详情首屏扫描后：对战缺口={battle_need} 分送缺口={give_need}")
        prev_fp = vision.frame_fingerprint(img)
        still = 0
        for _ in range(max_screens):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            engine.swipe(360, 1000, 360, 350, duration=600, delay=0.9)
            img = vision.decode(engine.shot())
            fp = vision.frame_fingerprint(img)
            # 连续两屏画面完全相同 => 已经滚到底，提前结束，省去后续截图/OCR
            if fp == prev_fp:
                still += 1
                if still >= 1:
                    _log("INFO", "  详情已滚动到底（画面无变化），停止继续扫描")
                    break
            else:
                still = 0
            prev_fp = fp
            _act_scan_current_screen(seen, battle_need, give_need, img)
            # 用户要求：已完成任务都在最下面，识别到就别继续下拉。
            if _act_screen_reached_done_block(img):
                _log("INFO", "  已看到底部「已領取/已達成」完成区块，停止继续下拉")
                break

    # 先扫描任务首页本身（可能有直接陈列的任务），复用该帧找卡片，避免重复截图/OCR。
    # OCR daemon 偶发吐空帧：若这一帧文字太少，重新截图重试，避免误判「0 个活动卡片」。
    img = vision.decode(engine.shot())
    for _ in range(8):
        texts = vision.ocr_texts(img)
        # 2026-12-13：只按「文字条数≥6」判稳定会在任务详情页误放行（那里也有
        # 很多文字，却没有活动卡片）。必须等卡片关键词出现，否则继续等下一帧。
        has_card = any(any(kw in str(t.get("text", "")) for kw in _ACT_CARD_KW)
                       for t in texts if t.get("score", 0) >= 0.5)
        if has_card and len(texts) >= 6:
            break
        engine.sleep(0.6)
        img = vision.decode(engine.shot())
    _act_scan_current_screen(seen, battle_need, give_need, img)

    # 找首页上的活动卡片标题（OCR 定位，去重）
    cards = []
    for it in vision.ocr_texts(img):
        if it["score"] < 0.5:
            continue
        t = it["text"].replace(" ", "")
        if 250 <= it["cy"] <= 1060 and any(k in t for k in _ACT_CARD_KW):
            # 略去总进度行/已领取标记
            if _act_parse_progress(t) or "CLEAR" in t or "已" in t[:2]:
                continue
            cx = max(120, min(600, it["cx"]))
            cards.append((it["cy"], cx, t))
    # 去重：卡片是两列网格，同一行左右各一张（y 接近但 x 相差很大）。
    # 必须按 x+y 二维判断，只按 y 会把右列卡片误判为重复而丢弃。
    # 同一卡片标题常被 OCR 拆成多行（y 相差小、x 接近），这些才应合并。
    cards.sort()
    unique = []
    for cy, cx, t in cards:
        # 只有当 y 接近(<=70) 且 x 接近(<=150) 时才视为同一张卡片的多行文字
        if all(not (abs(cy - u[0]) <= 70 and abs(cx - u[1]) <= 150) for u in unique):
            unique.append((cy, cx, t))
    # 从上到下、从左到右排序，保证扫描顺序稳定
    unique.sort(key=lambda u: (u[0] // 70, u[1]))
    _log("INFO", f"任务首页发现 {len(unique)} 个活动卡片：" + "、".join(u[2] for u in unique))
    # 一览页 OCR 原文，用于判断卡片是否已完成（CLEAR!/进度满），避免逐个点进去空扫
    overview_items = [it for it in vision.ocr_texts(img) if it["score"] >= 0.4]
    for cy, cx, t in unique:
        if state.should_stop():
            raise AbortAll("用户请求停止")
        # 一览页已显示完成（CLEAR! 或进度 x/x）的活动，直接跳过，不点进去翻
        if _act_card_done_overview(cy, cx, overview_items):
            _log("INFO", f"活动「{t}」一览页显示已完成，跳过（不点进去）")
            continue
        _log("INFO", f"进入活动「{t}」扫描任务（点击 {cx},{cy}）")
        engine.tap(cx, cy, delay=2.5)
        engine.sleep(1.0)
        # 点击标题可能落在卡片边缘/进度条上而未进详情：若仍停留在任务一览网格，
        # 改点卡片中心（左右列固定 x≈180/540，标题 y 下方约 60px 是卡片主体）。
        if _act_is_task_overview(vision.decode(engine.shot())):
            card_cx = 180 if cx < 360 else 540
            card_cy = min(1050, cy + 60)
            _log("INFO", f"  「{t}」点击标题未进详情，改点卡片中心 {card_cx},{card_cy}")
            engine.tap(card_cx, card_cy, delay=2.5)
            engine.sleep(1.0)
        # 特级任务：未开通通行证（页面显示"購買特級護照"+锁图标）则整页跳过，
        # 不扫描其内部任务，避免把锁住的奖励/任务误当成可执行需求。
        if ("特级" in t or "特級" in t) and _act_pass_not_owned(vision.decode(engine.shot())):
            _log("INFO", "特级任务未开通通行证，跳过该活动（不扫描内部任务）")
            if not _act_back_to_list():
                _log("WARN", "未能返回任务一览页，停止继续扫描")
                break
            continue
        collect_detail()
        if not _act_back_to_list():
            _log("WARN", "未能返回任务一览页，停止继续扫描")
            break
    return seen, battle_need, give_need


def _act_goto_overview_for_claim():
    """回到任务一览网格页（领奖专用），确保能看到活动卡片的红色感叹号。"""
    for _ in range(6):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        # 主界面 -> 点任务入口（多通道判定：home_banner 会随活动横幅更换失配）
        if _is_home_like(img):
            engine.tap(640, 1115, delay=2.5)
            engine.sleep(1.0)
            continue
        if _act_is_task_overview(img):
            return True
        # 在任务页但停在详情页/其它标签 -> 点左下「一覽」返回键
        if _act_is_task_list(img) or _act_has_task_rows(img):
            engine.tap(70, 1210, delay=1.8)
            engine.sleep(0.8)
            continue
        # 安全护栏（2026-12-12）：已是主界面时绝不再点返回键——游戏主界面再 back
        # 会直接退出到模拟器桌面（用户实机踩到）。此时改为点任务入口重新进入，
        # 而不是继续 back。若认不出是什么页面，也优先当主界面处理，宁可停也别退出游戏。
        if _is_home_like(img):
            _log("INFO", "返回键流程已到主界面，改点任务入口重新进入（不继续 back 退出游戏）")
            engine.tap(640, 1115, delay=2.5)
            engine.sleep(1.0)
            continue
        _log("WARN", "返回键流程遇到未知页面，停止 back 以防退出游戏")
        break
    return _act_is_task_overview(vision.decode(engine.shot()))


def _act_claim_badge_rewards() -> int:
    """回到任务一览页，领取所有带红色感叹号徽章的活动奖励。
    只领取、不消耗资源。有限循环防死循环：每轮领一个徽章，徽章消失后再找下一个。
    返回处理的活动数。"""
    if not _act_goto_overview_for_claim():
        _log("WARN", "未能进入任务一览页，跳过领奖")
        return 0
    claimed = 0
    for _ in range(8):  # 硬上限：最多处理 8 个活动，防死循环
        if state.should_stop():
            raise AbortAll("用户请求停止")
        img = vision.decode(engine.shot())
        badges = vision.find_claim_badges(img)
        if not badges:
            break
        bx, by = badges[0]
        # 徽章在卡片右上角，卡片可点区域约在徽章左下方；clamp 到卡片范围
        tap_x = max(120, min(600, bx - 140))
        tap_y = max(280, min(1050, by + 95))
        _log("INFO", f"发现红色感叹号奖励徽章 @{bx},{by}，点进活动卡片 {tap_x},{tap_y}")
        engine.tap(tap_x, tap_y, delay=2.0)
        engine.sleep(1.0)

        # 详情页：找「全部领取」并点击（OCR 定位，失败回退固定坐标）
        detail = vision.decode(engine.shot())
        claim_pt = None
        for it in vision.ocr_texts(detail):
            t = it["text"].replace(" ", "")
            if ("全部領取" in t or "全部领取" in t) and it["score"] >= 0.45:
                claim_pt = (it["cx"], it["cy"])
                break
        if claim_pt is None:
            # 回退：找单个「领取」
            for it in vision.ocr_texts(detail):
                if "領取" in it["text"] or "领取" in it["text"]:
                    claim_pt = (it["cx"], it["cy"])
                    break
        if claim_pt is None:
            claim_pt = (520, 1003)  # 实测「全部领取」固定位置
        engine.tap(claim_pt[0], claim_pt[1], delay=1.5)

        # 关闭「任务達成！道具已發送至禮物盒」弹窗：点 OK
        time.sleep(0.6)
        after = vision.decode(engine.shot())
        ok_pt = None
        for it in vision.ocr_texts(after):
            if it["text"].strip().upper() == "OK" or it["text"].strip() == "OK":
                ok_pt = (it["cx"], it["cy"])
                break
        if ok_pt:
            engine.tap(ok_pt[0], ok_pt[1], delay=1.2)
        elif vision.looks_like_dialog(after):
            engine.tap(360, 880, delay=1.2)  # 实测 OK 固定位置
        claimed += 1
        _log("INFO", f"✅ 已领取第 {claimed} 个活动的奖励")

        # 返回一览页，徽章消失后再找下一个
        if not _act_goto_overview_for_claim():
            break
    return claimed


def _act_do_battles(count: int) -> int:
    """活动对战 = 单人的随机对战（非分级），打满 count 场，返回实际场数。"""
    played = 0
    mode = "random"   # 单人 → 随机对战
    _log("INFO", f"活动对战采用单人的随机对战，目标 {count} 场")
    try:
        _open_battle_list(mode)
        chevrons = config.anchor("battle_card_chevrons") or []
        start = config.anchor("battle_start") or [360, 1090]
        level = 0
        while played < count:
            if state.should_stop():
                raise AbortAll("用户请求停止")
            if level >= len(chevrons):
                level = 0   # 关卡数量有限，回到第一关继续；总场次仍由 count 硬限制
            try:
                img = _open_battle_detail(level, mode)
                img = _ensure_auto_on(img, mode)
                engine.tap(start[0], start[1], delay=2.0)
                result = _wait_battle_result(mode)
                played += 1
                _log("INFO", f"活动对战（单人随机）第 {played}/{count} 场结束：{result}")
                _pass_result_pages(mode)
                # 活动对战同样复用短路径：结算后若停在同一关详情页，点 X 一次
                # 回列表即可，避免每场都走「主页→对战首页→列表」长链路。
                _return_to_battle_list(mode)
            except (AbortTask, TimeoutError, ADBError) as e:
                _log("WARN", f"活动对战第 {level+1} 关失败：{e}，换一关继续")
                level += 1
                try:
                    # 异常换关也先走短路径；_return_to_battle_list 会按实际画面
                    # 决定 X 返回 / 首页重进，不再无条件绕主界面。
                    _return_to_battle_list(mode)
                except (AbortTask, TimeoutError, ADBError):
                    break
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"活动对战中断：{e}")
        try:
            _go_home()
        except (AbortTask, ADBError):
            pass
    return played


def task_activity():
    """识别任务页中的活动，自动完成未完成的对战/分送任务。
    抽卡类任务（使用開包力開封X次）按用户要求跳过，只保留免费抽卡。
    分送走 task_give_cards（只送名单好友时不做存量下限；开启送其他好友时按 give_min_stock 保护）。
    默认关闭；按实际缺口全部做完、不设业务次数上限，但保留全局超时与
    动作硬上限防死循环，绝不消耗沙漏。"""
    state.task_start("task_activity", "识别活动任务")
    # 扫描阶段给固定预算；扫描到缺口后按缺口重设动作上限（见下方），既不卡住也不失控。
    engine.begin_task(max_actions=400)
    _log("INFO", "=== 开始：活动任务识别与完成（默认关闭已手动开启）===")
    max_screens = max(1, int(config.get("activity_scan_screens", 4)))
    do_battle = bool(config.get("activity_do_battle", True))
    do_give = bool(config.get("activity_do_give", True))
    battles_done = 0
    give_done = 0
    try:
        _log("INFO", "活动步骤1/4：打开任务页")
        if not _act_open_task_page():
            # 导航流程超时也可能是判定漏了：若当前画面本就是任务页/任务详情页，
            # 直接就地扫描，不再整段跳过（用户明确要求带奖励的未完成任务不能被漏掉）。
            img = vision.decode(engine.shot())
            if not _act_on_quest_page_loose(img):
                _log("WARN", "未能进入任务一览页，跳过活动任务")
                state.task_done("task_activity", "skipped", "任务页未加载")
                return
            _log("INFO", "导航超时，但当前画面已是任务页，改为就地扫描")
        _log("INFO", "活动步骤2/4：确认任务一覽/详情页")
        # 游戏记住上次的标签，可能停在「每日」等详情页；先切回「一覽」卡片网格
        if not _act_ensure_overview_tab():
            # 标签判定失败不等于不在任务页：一览网格可能整体没被 OCR 读出标题，
            # 尤其 OCR daemon 首次加载时会吐空帧。连续多帧兜底，任一帧命中即继续。
            on_task_page = False
            for _ in range(4):
                img = vision.decode(engine.shot())
                if _act_on_quest_page_loose(img):
                    on_task_page = True
                    break
                engine.sleep(0.5)
            if on_task_page:
                _log("INFO", "一覽标签未明确识别，但当前已是任务页，改为就地扫描")
            else:
                _log("WARN", "未能切回任务一覽标签页，跳过活动任务")
                state.task_done("task_activity", "skipped", "一覽页未加载")
                return

        _log("INFO", "活动步骤3/4：扫描活动卡片与任务")
        seen, battle_need, give_need = _act_scan_events(max_screens)
        _log("INFO", "活动步骤4/4：汇总并执行")

        # 对战/分送次数为全局累计：打一场会同时推进「對戰3次」「對戰5次」等所有档位，
        # 故只需补最大缺口即可让全部有奖励的档位达标，取 max 而非 sum（避免多打）。
        # 用户要求活动任务不设业务次数上限：直接按缺口全做，不再 min 任何上限。
        battle_gap = max(battle_need) if battle_need else 0
        give_gap = max(give_need) if give_need else 0
        total_battle = battle_gap if do_battle else 0
        total_give = give_gap if do_give else 0
        _log("INFO", f"活动汇总：对战缺口 {battle_gap} 场(全部执行 {total_battle}，无业务上限)，"
                     f"分送缺口 {give_gap} 次(全部执行 {total_give}，无业务上限)")
        # 扫描完成后按缺口重设动作硬上限：留足打完的预算，但仍受 global_timeout 约束防死循环。
        engine.begin_task(max_actions=400 + total_battle * 60 + total_give * 80)

        # 1) 完成活动对战
        if total_battle > 0:
            state.set_step("活动对战", 40)
            battles_done = _act_do_battles(total_battle)
            _log("INFO", f"活动对战完成 {battles_done} 场")

        # 2) 完成活动分送（复用现有分送任务，含存量保护）
        if total_give > 0:
            state.set_step("活动分送", 70)
            old_max = config.get("give_max_per_run", 1)
            try:
                config.set("give_max_per_run", total_give)
                give_done = task_give_cards() or 0  # 内部按名单/存量策略过滤（只送名单好友时不卡数量）
            finally:
                config.set("give_max_per_run", old_max)
            _log("INFO", f"活动分送实际送出 {give_done} 张（游戏当日限制/存量保护可能导致少于需求）")

        # 3) 领奖：在本次任务页会话内就地一次领完（2026-12-15 重构）。
        #    旧实现活动任务只扫描不领、随后总入口又进同一任务页 → 任务页进两次；
        #    且行内「領取」逐条点开的是護照锁定说明页（无效操作，用户反馈「一个一个点」）。
        #    现在扫描/执行活动后就地领完并写入 quests 备忘，总入口据此跳过任务页，
        #    一轮运行任务页只进一次、奖励一次点完。
        if config.get("activity_claim_rewards", True) and not _claim_was("quests"):
            state.set_step("领取任务页全部奖励", 90)
            img = vision.decode(engine.shot())
            on_page = (_act_on_quest_page_loose(img)
                       or _act_is_task_overview(img)
                       or _find_claim_all(img) is not None)
            if not on_page:
                # 执行过对战/分送后可能已离开任务页，重新进页再领
                try:
                    on_page = _open_quest_page_from_home()
                except (AbortTask, TimeoutError, ADBError):
                    on_page = False
            if on_page:
                claimed = _claim_all_quest_tabs()
                _claim_mark("quests")
                _log("INFO", f"活动任务内已就地一次领完任务页奖励 {claimed} 项，"
                             f"后续总入口不再重复进页")
            else:
                _log("WARN", "活动任务执行后未能回到任务页，领奖交由后续总入口处理")
                if not config.get("task_daily_rewards", True):
                    claimed = _act_claim_badge_rewards()
                    _claim_mark("quests")
                    _log("INFO", f"总入口未开启，活动任务兜底领取 {claimed} 个红点奖励")
        elif config.get("activity_claim_rewards", True):
            _log("INFO", "任务页奖励本轮已领取过，活动任务不重复进页")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"活动任务异常：{e}")
        try:
            _go_home()
        except (AbortTask, ADBError):
            pass

    # 收尾回主界面：活动扫描会停在某个活动详情页，若不回首页，
    # 后续任务（礼物盒/分送）会从错误页面开始，表现为「明明有东西却识别不到」。
    try:
        _go_home()
    except (AbortTask, TimeoutError, ADBError):
        pass

    give_msg = (f"，分送 {give_done}/{total_give} 张（页面确认）"
                if total_give > 0 else "，分送无需求")
    msg = (f"活动：对战 {battles_done} 场" if battles_done else "活动对战无需求") + give_msg
    state.task_done("task_activity", "success" if (battles_done or give_done > 0) else "skipped", msg)
    _log("INFO", f"=== 活动任务结束：{msg} ===")


# ============ 主流程 ============
# 全部可运行任务：key -> (显示名, 函数)。run_all 与单任务运行共用，避免遗漏。
TASK_REGISTRY = {
    "task_free_packs":      ("每日免费抽卡", task_free_packs),
    "task_wonder_pick":     ("每日得卡挑战", task_wonder_pick),
    "task_daily_rewards":   ("领取全部奖励", task_claim_all_rewards),
    "task_shop_daily_gift": ("商店每日礼物", task_shop_daily_gift),
    "task_monthly_hourglass": ("每月沙漏兑换", task_monthly_hourglass),
    "task_gift_box":        ("礼物盒领取", task_gift_box),
    "task_give_cards":      ("好友分送", task_give_cards),
    "task_auto_battle":     ("自动单人对战", task_auto_battle),
    "task_multi_battle":    ("多人对战", task_multi_battle),
    "task_activity":        ("活动任务", task_activity),
}


# 完整流程里永久排除的任务：要么已被其它任务覆盖，要么游戏已取消该功能。
# 保留在 TASK_REGISTRY 中，用户仍可通过「单独运行」入口手动触发。
#   - task_gift_box：礼物盒已并入「领取全部奖励」步骤①，独立跑只会重复进页
#   - task_shop_daily_gift：游戏已取消「商店每日礼物」，功能失效
_REDUNDANT_IN_FULL_RUN = {"task_gift_box", "task_shop_daily_gift"}


def _active_task_keys():
    """按界面拖拽保存的顺序返回已开启的任务 key。

    兼容旧配置：task_order 里缺失或未知的 key 一律忽略，未列出的已开启任务
    按 TASK_REGISTRY 默认顺序补到末尾，保证任何情况下都不会漏跑任务。
    已被覆盖/失效的任务（见 _REDUNDANT_IN_FULL_RUN）在完整流程中永久排除，
    避免旧配置残留导致重复进页或无效操作；单任务入口不受此限制。
    """
    order = config.get("task_order") or []
    if not isinstance(order, list):
        order = []
    seen, result = set(), []
    for k in order:
        if k in TASK_REGISTRY and k not in seen:
            seen.add(k)
            if k not in _REDUNDANT_IN_FULL_RUN and config.get(k):
                result.append(k)
    for k in TASK_REGISTRY:
        if k not in seen and k not in _REDUNDANT_IN_FULL_RUN and config.get(k):
            result.append(k)
    return result


def _run_all_once(label: str = "", uid=None, prechecked=False):
    """单账号的一次完整日常（不含 state.reset_run/finish，由调用方管理）。

    label 仅为日志前缀（多账号时标出账号名），不改变任务逻辑。
    uid 不为 None 时传给 ensure_vpn_and_game，避免分身账号被 monkey 重启串台。
    prechecked=True 时跳过重复的模拟器/VPN 检测（多账号外层已检测过）。
    """
    engine.begin_run()
    _reset_claim_memo()
    keys = _active_task_keys()
    tasks = [(k, TASK_REGISTRY[k][0]) for k in keys]
    state.reset_run(tasks)
    ensure_vpn_and_game(uid, prechecked=prechecked)
    total = len(tasks)
    for i, key in enumerate(keys):
        if state.should_stop():
            raise AbortAll("用户请求停止")
        state.set_step(f"{label}执行任务 {i+1}/{total}", 10 + i * int(80/max(total,1)))
        fn = TASK_REGISTRY[key][1]
        try:
            fn()
        except AbortAll:
            raise
        except Exception as e:
            global _RUN_HAD_FAILURE
            _RUN_HAD_FAILURE = True
            _log("ERROR", f"任务 {key} 异常：{e}")
            state.task_done(key, "failed", str(e))
            state.push_alert("ERROR", f"任务「{TASK_REGISTRY[key][0]}」执行异常：{e}", "error")


def _ensure_default_game_home(scope: str = ""):
    """面板全不勾选时，保持游戏停留在主界面。

    新规则：未配置任何「任务完成后」动作 = 不退出游戏 / 模拟器 / 助手，
    也不把游戏停在功能页。多账号场景只在整轮最后一个账号结束后调用；
    中间账号由下一次 _launch_account_game() 正常切换，不做额外收尾。
    """
    prefix = f"{scope} " if scope else ""
    try:
        if not _game_in_foreground():
            _log("INFO", f"{prefix}未配置收尾动作：游戏不在前台，启动后回到主界面")
            _start_game(delay=8)
        _go_home()
        _log("INFO", f"{prefix}未配置收尾动作：已保持游戏主界面")
    except (AbortTask, TimeoutError, ADBError) as e:
        _log("WARN", f"{prefix}保持游戏主界面失败：{e}")


def run_all(force_single: bool = False):
    """按顺序执行全部已启用任务。任何 AbortAll 都会立即终止整个运行。

    若开启「多账号」且配置了账号列表，则按账号串行跑完整日常；否则单账号。
    force_single=True 时忽略多账号开关，强制只跑单账号（首页「只运行当前账号」
    在前台账号未落入配置列表时的兜底路径，避免误跑全部账号）。
    """
    _reset_run_outcome()
    if not force_single and config.get("multi_account", False) and _enabled_accounts():
        run_all_accounts()
        return
    # 单账号路径：按当前前台用户初始化，重启时保持同一分身，避免漂移回默认用户；
    # 识别不到（默认用户/桌面）时置 None，沿用原 monkey 启动行为。
    try:
        _set_active_uid(adb.current_user(config.get("game_package")))
    except (ADBError, TimeoutError):
        _set_active_uid(None)
    try:
        _run_all_once()
        # 面板全不勾选 = 保持游戏主界面，不再默认强制退出游戏。
        if not has_completion_actions():
            _ensure_default_game_home()
        # 正常完成才执行收尾；用户点停止或启动失败时绝不关游戏/模拟器/助手。
        apply_completion_actions()
        summary = "日常任务执行完成，详情见任务卡片。"
        state.log("INFO", "🎉 " + summary)
        _finish_ptcg_run(summary)
    except AbortAll as e:
        discard_completion_once("运行已中止")
        _log("WARN", f"运行已中止：{e}")
        _finish_ptcg_run("运行已中止：" + str(e), ok=False)
    except Exception as e:
        discard_completion_once("未预期异常")
        _log("ERROR", f"未预期异常：{e}")
        _finish_ptcg_run("异常终止：" + str(e), ok=False)


def _enabled_accounts() -> list:
    accs = config.get("accounts") or []
    if not isinstance(accs, list):
        return []
    return [a for a in accs if isinstance(a, dict) and a.get("enabled", True)
            and a.get("user_id") is not None]


def _launch_account_game(uid: int, label: str, force_restart: bool = True):
    """按指定安卓用户精确启动游戏并校验前台（多账号/独立账号共用）。

    参数 force_restart 默认为 True（切号语义 = 无条件彻底清理后再启动）：
    - 多账号连续运行 / 手动切换账号必须传 True：无条件 force_stop 所有用户的
      游戏进程，确保切换后只有一个游戏实例。这是用户反复强调的痛点——绝不能
      为了省几秒加载而赌探测结果，否则上一个账号残留 → 两个游戏并存卡顿。
    - 只有单账号独立运行（首页「开始运行」）在确认前台就是目标账号且停在首页
      时，才传 False 沿用当前游戏，避免每次都多花加载时间。

    2026-12-20 修复：原逻辑默认走「沿用探测」，multi_account 切号也受其影响。
    探测的 `all(u==target for u in running_users)` 在 running_users 为空时恒为
    True（all([])==True），切号瞬间进程退出/启动的时序会让探测失真 → 误判
    「只有目标账号在跑」直接 return，不再清理，导致两个游戏并存。
    """
    pkg = config.get("game_package")
    target = int(uid)
    # 记录本轮目标账号：任务内所有重启都经 _start_game() 带上该 uid，
    # 避免冷启动兜底把游戏漂移回系统默认 user 0（2026-12-21 串台根因）。
    _set_active_uid(target)
    # 仅单账号独立运行时允许沿用；切号一律强制重启。
    if not force_restart:
        # 前置判定：前台=目标账号 + 有确切进程且全为目标 + 游戏在前台 + 已在首页
        # 才沿用。running_users 为空时绝不沿用（all([])==True 是陷阱）。
        try:
            real = adb.current_user(pkg)
            running_users = adb.app_users_running(pkg)
            only_target = bool(running_users) and all(u == target for u in running_users)
            if real == target and only_target and _game_in_foreground():
                if _is_home_like(vision.decode(engine.shot())):
                    _log("INFO", f"{label}前台已是目标用户 {target} 且处于游戏首页，沿用当前游戏，不重启")
                    return
            if running_users and not only_target:
                _log("INFO", f"{label}检测到其它账号残留游戏进程 {running_users}，"
                             f"先全部关闭再启动用户 {target}（避免两个游戏并存卡顿）")
        except (ADBError, TimeoutError):
            pass   # 探测失败按原逻辑重启，保证可靠
    else:
        _log("INFO", f"{label}切号：先无条件关闭所有账号的游戏进程，再启动用户 {target}（杜绝两个游戏并存）")
    # 关键：`--user all` + pidof/kill -9 停掉所有分身用户的游戏进程，
    # force_stop 内部已做多轮确认，确保切换后只有一个游戏实例。
    adb.force_stop(pkg, user="all")
    adb.start_app_as_user(pkg, target, delay=8)
    _wait_game_home()
    real_uid = adb.current_user(pkg)
    if real_uid is not None and real_uid != target:
        _log("WARN", f"{label}前台为用户 {real_uid}，与目标 {target} 不符（可能被系统切回），继续尝试")


def run_all_accounts():
    """按账号列表串行跑完整日常（MuMu 应用分身 = 安卓多用户）。

    每个账号：停掉所有用户的游戏 → 以 --user 精确启动 → 校验前台确为该用户 →
    应用该账号的设置覆盖 → 跑一次完整日常；周期记录与领取备忘按账号隔离。
    """
    accounts = _enabled_accounts()
    if not accounts:
        _log("WARN", "多账号已开启但没有启用账号，回退单账号")
        try:
            _run_all_once()
            if not has_completion_actions():
                _ensure_default_game_home()
            apply_completion_actions()
            _finish_ptcg_run("多账号为空，已按单账号执行")
        except Exception as e:
            _log("ERROR", f"多账号为空，单账号执行异常：{e}")
            _finish_ptcg_run(f"异常终止：{e}", ok=False)
        return

    try:
        if not ensure_emulator_ready("多账号 "):
            raise AbortAll("模拟器未连接，且自动启动失败，无法继续")
        state.set_step("启动 VPN 与游戏", 3)
        if config.get("use_clash"):
            _prepare_network_for_ptcg()
    except (AbortAll, ADBError) as e:
        discard_completion_once("多账号启动失败")
        _finish_ptcg_run(f"多账号启动失败：{e}", ok=False)
        return

    # 在账号覆盖生效前读取全局收尾设置：收尾动作只在整轮结束后执行一次。
    completion_requested = has_completion_actions()
    config.begin_account_mode()
    done, failed = [], []
    try:
        for idx, acc in enumerate(accounts, 1):
            if state.should_stop():
                raise AbortAll("用户请求停止")
            uid = int(acc.get("user_id"))
            name = str(acc.get("name") or f"账号{uid}")
            label = f"[{name}] "
            _log("INFO", f"=== 多账号 {idx}/{len(accounts)}：{name}（用户 {uid}）开始 ===")
            state.set_step(f"{label}切换到该账号", 4 + idx * int(80/len(accounts)))

            # 停掉所有用户的游戏，避免上一个账号残留前台；再按用户精确启动
            try:
                _launch_account_game(uid, label)
            except (ADBError, TimeoutError) as e:
                _log("WARN", f"{label}启动失败：{e}")
                failed.append(name)
                continue

            config.apply_account(acc)
            try:
                # 模拟器/VPN 已在本轮开头检测过，跳过账号内的重复检测
                _run_all_once(label, uid=uid, prechecked=True)
                done.append(name)
                _log("INFO", f"=== 多账号 {idx}/{len(accounts)}：{name} 完成 ===")
                # 仅最后一个账号按面板规则收尾；中间账号交给下一次精确启动切换。
                if idx == len(accounts) and not completion_requested:
                    _ensure_default_game_home(f"[{name}] ")
            except AbortAll:
                raise
            except Exception as e:
                _log("ERROR", f"{label}运行异常：{e}")
                failed.append(name)
    except AbortAll as e:
        discard_completion_once("多账号运行已中止")
        _log("WARN", f"多账号运行已中止：{e}")
        _finish_ptcg_run("多账号运行已中止：" + str(e), ok=False)
        return
    except Exception as e:
        discard_completion_once("多账号未预期异常")
        _log("ERROR", f"多账号未预期异常：{e}")
        _finish_ptcg_run("多账号异常终止：" + str(e), ok=False)
        return
    finally:
        config.end_account_mode()

    apply_completion_actions("多账号")
    parts = [f"完成 {len(done)} 个账号" if done else "无账号完成"]
    if failed:
        parts.append(f"失败/中止 {len(failed)} 个：{'、'.join(failed)}")
    summary = "多账号日常执行，" + "；".join(parts)
    state.log("INFO", "🎉 " + summary)
    _finish_ptcg_run(summary, ok=(not failed and bool(done)))


def run_single_account(account: dict):
    """只运行指定账号的一次完整日常，其它账号完全不动。

    与「多账号连续运行」走同一套切换/覆盖逻辑：按 user_id 精确启动游戏、
    应用该账号的独立设置、周期记录按账号隔离。即使该账号的启用开关关闭，
    这里也按用户显式点击执行；结束时不写回全局配置。
    """
    if not isinstance(account, dict) or account.get("user_id") is None:
        _finish_ptcg_run("账号信息无效，无法独立运行", ok=False)
        return
    _reset_run_outcome()
    try:
        uid = int(account.get("user_id"))
    except (TypeError, ValueError):
        _finish_ptcg_run("账号 user_id 无效，无法独立运行", ok=False)
        return

    name = str(account.get("name") or f"账号{uid}")
    label = f"[{name}] "
    _log("INFO", f"=== 独立运行账号：{name}（用户 {uid}）开始 ===")

    try:
        if not ensure_emulator_ready(f"{label}"):
            raise AbortAll("模拟器未连接，且自动启动失败，无法独立运行")
        if config.get("use_clash"):
            _prepare_network_for_ptcg()
        if state.should_stop():
            raise AbortAll("用户请求停止")
    except (AbortAll, ADBError) as e:
        discard_completion_once("独立运行启动失败")
        _log("WARN", f"独立运行启动失败：{e}")
        _finish_ptcg_run(f"独立运行启动失败：{e}", ok=False)
        return

    completion_requested = has_completion_actions()
    config.begin_account_mode()
    try:
        state.set_step(f"{label}切换到该账号", 5)
        _launch_account_game(uid, label)
        config.apply_account(account)
        _run_all_once(label, uid=uid)
        if not completion_requested:
            _ensure_default_game_home(name)
    except AbortAll as e:
        discard_completion_once("独立运行已中止")
        _log("WARN", f"独立运行已中止：{e}")
        _finish_ptcg_run("独立运行已中止：" + str(e), ok=False)
        return
    except Exception as e:
        discard_completion_once("独立运行异常")
        _log("ERROR", f"{label}独立运行异常：{e}")
        _finish_ptcg_run(f"独立运行异常：{e}", ok=False)
        return
    finally:
        config.end_account_mode()

    apply_completion_actions(name)
    summary = f"账号「{name}」独立日常执行完成"
    state.log("INFO", "🎉 " + summary)
    _finish_ptcg_run(summary, ok=True)


def run_current_account():
    """首页「开始运行」默认入口：只运行当前前台账号的一次完整日常。

    2026-12-19：按用户要求，首页不再提供「运行账号」下拉，点「开始运行」
    默认只跑当前正在前台的账号（MuMu 应用分身 user id）。"全部账号连续运行"
    移到「多账号」视图里显式触发。

    流程：探测前台 user_id → 在账号列表里精确匹配该 user_id 的账号 →
    走 run_single_account（同一套切换/覆盖/周期隔离逻辑）；若前台账号不在
    配置的账号列表里（例如停在默认用户或单账号场景），则按单账号原逻辑跑。
    """
    pkg = config.get("game_package")
    uid = None
    try:
        if adb.connect():
            uid = adb.current_user(pkg)
    except (ADBError, TimeoutError):
        uid = None
    accounts = _enabled_accounts()
    acc = next((a for a in accounts if int(a.get("user_id")) == uid), None) if uid is not None else None
    if acc is not None:
        name = str(acc.get("name") or f"账号{uid}")
        _log("INFO", f"首页「开始运行」：当前前台账号为用户 {uid}（{name}），只运行该账号")
        run_single_account(acc)
        return
    # 前台账号不在配置列表 / 未识别到分身用户：回退单账号日常（不跑全部账号）
    why = f"当前前台用户 {uid} 未在账号列表" if uid is not None else "未识别到分身用户"
    _log("INFO", f"首页「开始运行」：{why}，按单账号原逻辑执行（不连续跑全部账号）")
    run_all(force_single=True)


def switch_account(uid: int):
    """只把游戏切到指定安卓用户，不执行任何任务。

    供控制台「切换游戏」按钮使用：停掉所有用户的游戏后按 uid 精确启动并校验前台。
    """
    try:
        if not adb.connect():
            raise AbortAll("模拟器未连接，且自动启动失败，无法切换")
        _log("INFO", f"=== 切换游戏到用户 {uid} ===")
        # 2026-12-21：小号（分身 user 10/11）依赖 http_proxy 才能联网。
        # 切号前先确保代理模式已就绪（含多用户路由），否则切过去会直接报 101-7101。
        if config.get("use_clash"):
            _prepare_network_for_ptcg()
        _launch_account_game(uid, f"[切换用户 {uid}] ")
        state.log("INFO", f"已切换到用户 {uid} 的游戏（未运行任务）")
    except (AbortAll, ADBError, TimeoutError) as e:
        _log("WARN", f"切换账号失败：{e}")
        state.log("WARN", f"切换账号失败：{e}")


def _relax_count_limits():
    """单任务模式：临时放宽「每次运行最多N次」类上限，返回原值供恢复。

    注意：只放宽业务次数上限；安全类上限（沙漏消耗 wonder_hourglass_max_per_run、
    商店券 monthly_spend_cap、全局超时、单任务动作硬上限）一律保留，防止误操作。
    """
    relaxed = {
        "pack_max_times": 99,
        "wonder_pick_max_times": 99,
        # 对战次数改由完成条件驱动，旧 battle_*_max_matches 键已移除。
        "give_max_per_run": 99,
    }
    old = {k: config.get(k) for k in relaxed}
    for k, v in relaxed.items():
        config.set(k, v)
    return old


def _restore_count_limits(old: dict):
    for k, v in old.items():
        if v is not None:
            config.set(k, v)


def run_single_task(key: str):
    """单独运行一个任务（忽略该任务的开关，不影响其它任务）。

    启动前只确保 ADB 已连接；不强制重启游戏（单任务通常从主界面开始，
    任务内部已有 _go_home()）。任何 AbortAll/异常都会被捕获，绝不影响 GUI 进程。
    """
    if key not in TASK_REGISTRY:
        state.log("ERROR", f"未知任务：{key}")
        return
    _reset_run_outcome()
    name, fn = TASK_REGISTRY[key]
    engine.begin_run()
    _reset_claim_memo()
    state.reset_run([(key, name)])
    _log("INFO", f"=== 单独运行：{name} ===")
    try:
        if not ensure_emulator_ready(f"单独运行「{name}」"):
            raise AbortAll("模拟器未连接，且自动启动失败，无法单独运行")
        # 单任务可能从模拟器桌面启动：先确保游戏在前台，否则桌面壁纸会被
        # 误判成错误弹窗并乱点其它 App 图标。
        ensure_game_foreground()
        # 单任务从任意页面启动：先回主界面，避免停留在对战/任务页导致任务误判
        try:
            _go_home()
        except (AbortTask, TimeoutError, ADBError) as e:
            _log("WARN", f"单独运行前回主界面失败（继续尝试）：{e}")
        # 单任务不受历史次数上限约束：临时放宽，结束后恢复（安全上限保留）
        old_limits = _relax_count_limits()
        _log("INFO", "单任务模式：已临时放宽次数上限（沙漏/商店券/超时等安全上限保留）")
        try:
            fn()
        finally:
            _restore_count_limits(old_limits)
        t = state.tasks.get(key)
        final = (t.message if t and t.state in ("success", "skipped", "failed") else "已完成")
        if not has_completion_actions():
            _ensure_default_game_home(f"单独运行「{name}」")
        apply_completion_actions(f"单独运行「{name}」")
        _finish_ptcg_run(f"单独运行「{name}」：{final}",
                         ok=not (t and t.state == "failed"))
    except AbortAll as e:
        discard_completion_once("单独运行已中止")
        _log("WARN", f"单独运行已中止：{e}")
        _finish_ptcg_run("运行已中止：" + str(e), ok=False)
    except Exception as e:
        discard_completion_once("单独运行异常")
        _log("ERROR", f"单独运行异常：{e}")
        try:
            state.task_done(key, "failed", str(e))
        except Exception:
            pass
        state.push_alert("ERROR", f"单独运行「{name}」异常：{e}", "error")
        _finish_ptcg_run("异常终止：" + str(e), ok=False)
