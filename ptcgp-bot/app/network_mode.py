# -*- coding: utf-8 -*-
"""按游戏管理网络：PTCG Pocket 走代理，明日方舟直连。

真机实测结论（2026-12-19，MuMu 12 + Clash for Android）：
1. 方舟装在拥有者 user0，PTCG 分身在 user10/11。
2. Clash TUN 的 uidrange 只覆盖 1-99999（含 user0），给 user0 写 http_proxy
   会强制它走代理节点，方舟报 1103；不写 http_proxy 时方舟走 TUN 的 DNS
   解析网关域名、出口直连，能正常登录 —— **方舟需要 Clash 开着，但不能有 http_proxy**。
3. PTCG 分身 UID 100000+ 不被 TUN 接管，必须写 http_proxy=127.0.0.1:7890 才能联网。

因此两种模式的唯一差别就是「有无 http_proxy」，Clash VPN 始终保持不变：
  * proxy  —— 确保 Clash VPN 开 + 给所有用户写 http_proxy（PTCG 任务期间）
  * direct —— 只清所有用户的 http_proxy，绝不停止 Clash VPN（方舟可用）

助手只参与 PTCG 任务：任务开始时切 proxy，结束（含中止/异常）切 direct。
助手启动、方舟启动都不介入网络设置。
"""
from __future__ import annotations

from .adb import adb
from .config import config
from .state import state

PTCG_PACKAGE = "jp.pokemon.pokemontcgp"
ARKNIGHTS_PACKAGE = "com.hypergryph.arknights"
PROXY_ADDR = "127.0.0.1:7890"
# user0 是方舟所在用户，绝不能给它写 http_proxy。
OWNER_USER = "0"


def _log(msg: str, level: str = "INFO"):
    state.log(level, f"[网络模式] {msg}")


def status() -> dict:
    """读取真实设备状态（只读，不修改任何设置），供前端显示。"""
    try:
        proxies = adb.get_all_http_proxy()
    except Exception:
        proxies = {}
    try:
        vpn = bool(adb.is_vpn_on())
    except Exception:
        vpn = False
    proxy_users = [u for u, v in proxies.items() if v]
    # mode 描述的是 http_proxy 状态（VPN 只是基础设施，始终由 Clash 维持）。
    mode = "proxy" if proxy_users else "direct"
    try:
        ptcg = bool(adb.app_pids_running(PTCG_PACKAGE))
    except Exception:
        ptcg = False
    try:
        arknights = bool(adb.app_pids_running(ARKNIGHTS_PACKAGE))
    except Exception:
        arknights = False
    return {
        "mode": mode,
        "vpn": vpn,
        "proxies": proxies,
        "proxy_users": proxy_users,
        "ptcg_running": ptcg,
        "arknights_running": arknights,
        "configured": config.get("network_mode", "direct"),
    }


def set_direct() -> dict:
    """切到直连模式：清掉全部 http_proxy，但**保留 Clash VPN**。

    方舟需要 Clash 的 DNS 解析网关域名（实测关掉 Clash 会报 1103），
    只要 user0 没有 http_proxy，流量就走 TUN 的直连出口，可以正常登录。
    """
    _log("切换到直连模式（明日方舟可用：保留 Clash DNS，清除 http_proxy）…")
    try:
        adb.clear_all_http_proxy()
        # 不调用 stop_clash_vpn / remove_multiuser_vpn_rules：
        # TUN 路由留在原处，方舟靠它解析域名；http_proxy 已清，流量不会走代理节点。
    except Exception as e:
        _log(f"切换直连时出现异常：{e}", "WARN")
    config.set("network_mode", "direct")
    s = status()
    ok = s["mode"] == "direct"
    _log("✅ 当前为直连模式（Clash 保持开启供 DNS，明日方舟可登录）" if ok
         else "⚠️ http_proxy 未完全清除，明日方舟可能报 1103", "INFO" if ok else "WARN")
    return s


def set_proxy() -> dict:
    """切到代理模式：确保 Clash VPN 开 + 给所有用户写 http_proxy（PTCG 可用）。"""
    _log("切换到代理模式（PTCG Pocket）…")
    try:
        from .tasks import _ensure_clash_vpn
        _ensure_clash_vpn()
    except Exception as e:
        _log(f"启动 Clash VPN 出现异常：{e}", "WARN")
    try:
        if adb.is_vpn_on():
            adb.ensure_multiuser_vpn_route()
    except Exception as e:
        _log(f"补充分身代理路由异常：{e}", "WARN")
    config.set("network_mode", "proxy")
    s = status()
    ok = s["mode"] == "proxy" and s["vpn"]
    _log("✅ 当前为代理模式，PTCG Pocket 可联网" if ok
         else "⚠️ 代理模式未完全生效，请检查 Clash", "INFO" if ok else "WARN")
    return s


def set_mode(mode: str) -> dict:
    """mode: proxy / direct。未知值按 direct 处理（安全优先）。"""
    return set_proxy() if str(mode).lower() in ("proxy", "clash", "on") else set_direct()


def ensure_for_ptcg() -> bool:
    """PTCG 任务启动前调用：按配置决定是否自动切代理模式。"""
    if not config.get("network_auto_switch", True):
        _log("已关闭自动切换网络模式，沿用当前设置")
        return True
    if status()["mode"] == "proxy":
        _log("当前已是代理模式，跳过重复切换")
        return True
    set_proxy()
    return status()["mode"] == "proxy"


def ensure_for_direct() -> bool:
    """保留给手动调用：切直连（不停止 Clash）。助手启动流程已不调用它。"""
    return set_direct()


def ensure_always_on_vpn() -> bool:
    """把 Clash 设为 Android「始终连接的 VPN」，实现开机自动连 VPN。

    真机实测（2026-12-19，MuMu 12）：
    - Clash 的「自动重启」开关只拉起进程，不会自动建立 VPN 隧道；
      重启后进程在、VPN 不连，方舟/PTCG 都无法联网。
    - Android 原生 Always-on VPN（`settings secure always_on_vpn_app`）会在
      开机后由系统自动重连指定 VPN。设为 Clash 后实测：开机约 18 秒内
      tun0 自动建立、vpn=True，全程无人工点击。
    - lockdown 设为 0，避免 Clash 未就绪时系统封锁所有网络（否则方舟
      在 Clash 起来前会短暂断网）。

    幂等：已是 Clash 时不改动；只在缺失/不一致时写入。
    """
    clash = config.get("clash_package", "com.github.kr328.clash")
    try:
        cur = (adb._run(["shell", "settings get secure always_on_vpn_app"],
                        timeout=6).stdout or b"").decode("utf-8", "ignore").strip()
        lock = (adb._run(["shell", "settings get secure always_on_vpn_lockdown"],
                         timeout=6).stdout or b"").decode("utf-8", "ignore").strip()
        if cur == clash and lock == "0":
            _log("Always-on VPN 已指向 Clash（开机自动连 VPN 就绪）")
            return True
        if cur != clash:
            adb._run(["shell", f"settings put secure always_on_vpn_app {clash}"], timeout=6)
        if lock != "0":
            adb._run(["shell", "settings put secure always_on_vpn_lockdown 0"], timeout=6)
        cur2 = (adb._run(["shell", "settings get secure always_on_vpn_app"],
                         timeout=6).stdout or b"").decode("utf-8", "ignore").strip()
        ok = cur2 == clash
        _log("✅ 已设置 Clash 为始终连接的 VPN（开机自动连）" if ok
             else "⚠️ Always-on VPN 设置失败", "INFO" if ok else "WARN")
        return ok
    except Exception as e:
        _log(f"设置 Always-on VPN 失败：{e}", "WARN")
        return False


def ensure_ark_direct_rule() -> bool:
    """幂等校验 Clash 里的方舟域名直连规则（助手启动时后台调用）。

    重要（2026-12-21 实测踩坑）：**绝不能把 rules 写进 override.json**。
    Clash for Android 的 override `rules` 会整体替换订阅规则列表，导致
    除这几条外的所有域名「doesn't match any rule → DIRECT」：Google 服务
    超时、游戏无法进入对战。规则必须写进 imported/<uuid>/config.yaml 与
    processing/config.yaml 的 rules: 段（与 PTCG 直连规则、GCP 对战网段
    直连规则同处）；override.json 只保留 dns/redir-port 等字段。

    这里只做只读校验，缺失时插入到 rules: 顶部；不触碰 http_proxy、不重启方舟。
    """
    import re
    import tempfile
    import os

    rules = [
        "DOMAIN-SUFFIX,hypergryph.com,DIRECT",
        "DOMAIN-SUFFIX,hypergryph.net,DIRECT",
        "DOMAIN-SUFFIX,arknights.com,DIRECT",
        "DOMAIN-SUFFIX,arknights.global,DIRECT",
    ]
    base = "/data/data/com.github.kr328.clash/files"
    try:
        uid = (adb._run(["shell", "id -u"], timeout=6).stdout or b"").decode("utf-8", "ignore").strip()
        if uid != "0":
            _log("ADB shell 非 root，跳过写入方舟直连规则（仅校验 imported 是否已有）", "WARN")

        dirs = (adb._run(["shell", f"ls {base}/imported"], timeout=6).stdout or b"").decode("utf-8", "ignore").split()
        paths = [f"{base}/imported/{d}/config.yaml" for d in dirs if d]
        paths.append(f"{base}/processing/config.yaml")

        changed = 0
        for path in paths:
            r = adb._run(["exec-out", "cat", path], timeout=10)
            if not getattr(r, "stdout", None):
                continue
            raw = r.stdout
            missing = [x for x in rules if x.encode("utf-8") not in raw]
            if not missing:
                continue
            if uid != "0":
                _log(f"方舟直连规则缺失且非 root 无法补写: {path}", "WARN")
                continue
            nl = b"\r\n" if b"\r\n" in raw else b"\n"
            add = b"".join(f"  - '{x}'".encode("utf-8") + nl for x in missing)
            m = re.search(rb"^rules:[ \t]*" + re.escape(nl), raw, re.M)
            if not m:
                _log(f"方舟直连规则补写失败（找不到 rules: 段）: {path}", "WARN")
                continue
            new = raw[:m.end()] + add + raw[m.end():]
            tmp = os.path.join(tempfile.gettempdir(), "_ark_cfg.yaml")
            with open(tmp, "wb") as f:
                f.write(new)
            rp = adb._run(["push", tmp, "/data/local/tmp/_ark_cfg.yaml"], timeout=10)
            if getattr(rp, "returncode", 1) != 0:
                _log("方舟直连规则补写失败（push 失败）", "WARN")
                continue
            adb._run(["shell", f"cat /data/local/tmp/_ark_cfg.yaml > {path}"], timeout=10)
            changed += 1
        if changed:
            _log("✅ 已补写方舟域名直连规则到 Clash 配置（需重启 Clash 生效）")
        else:
            _log("方舟域名直连规则已就绪")
        return True
    except Exception as e:
        _log(f"校验方舟直连规则失败：{e}", "WARN")
        return False
