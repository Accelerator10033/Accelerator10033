# -*- coding: utf-8 -*-
"""配置管理：所有路径、坐标、超时参数集中于此，可被 config.json 覆盖。"""
from __future__ import annotations

import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CAPTURES_DIR = BASE_DIR / "captures"
TEMPLATES_DIR = BASE_DIR / "templates"
LOGS_DIR = BASE_DIR / "logs"
CONFIG_FILE = BASE_DIR / "config.json"

for d in (CAPTURES_DIR, TEMPLATES_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)

# 默认配置（已按本机实测环境填好：MuMu Player 12 / 720x1280 / Clash for Android）
DEFAULTS = {
    # ---- 模拟器 / ADB ----
    "adb_path": r"D:\Program Files\Netease\MuMu Player 12\shell\adb.exe",
    "adb_host": "127.0.0.1",
    "adb_ports": [16384, 7555, 5555],   # 按顺序探测，取第一个在线的
    "device": "",                        # 留空=自动探测；也可填 "127.0.0.1:16384"
    "screen_width": 720,
    "screen_height": 1280,
    # 模拟器未启动时自动拉起（MuMu Player 12 / mumu-cli）
    "emulator_auto_start": True,         # 连接不到模拟器时自动启动，而非干等超时
    "emulator_cli_path": r"D:\Program Files\Netease\MuMu Player 12\nx_main\mumu-cli.exe",
    "emulator_vmindex": 0,               # 要启动的 MuMu 实例编号
    "emulator_start_timeout": 90,        # 启动后等待 ADB 就绪的上限（秒）

    # ---- 应用包名 ----
    "game_package": "jp.pokemon.pokemontcgp",
    "clash_package": "com.github.kr328.clash",   # Clash for Android

    # ---- 启动前 VPN ----
    "use_clash": True,
    "clash_start_tap": [360, 213],   # Clash 首页"启动"卡片
    "clash_running_color_probe": [360, 213],  # 运行时该处变蓝
    # 按游戏切换网络：助手启动默认直连（明日方舟），PTCG 任务启动前自动切代理。
    # 关闭自动切换后可在「任务与设置」页手动点「代理/直连模式」。
    "network_auto_switch": True,
    "network_mode": "direct",        # 仅记录当前模式，真实状态以设备查询为准

    # ---- 防死循环 / 超时（秒）----
    "global_timeout": 900,           # 整个日常任务总超时 15 分钟
    "step_timeout": 12,              # 单步等待某画面出现的超时
    "max_retry_per_step": 3,         # 单步最大重试次数
    "max_action_per_task": 40,       # 单个任务最大操作次数（硬上限）
    "settle_delay": 0.8,             # 每次点击后默认等待
    "screenshot_interval": 0.5,      # 轮询截图间隔
    "stuck_frame_threshold": 4,      # 连续 N 帧画面几乎无变化 => 判定卡住
    "stuck_diff_ratio": 0.004,       # 画面差异比例阈值
    "stop_check_every": 1,           # 每 N 次操作检查一次停止信号
    "step_stall_alert": 120,        # 同一步骤停留超过该秒数未推进 => 前端弹提示（0=关闭）

    # ---- 图像识别 ----
    "match_threshold": 0.84,         # 模板匹配相似度阈值
    "ocr_enabled": False,            # 可选 OCR（需自行安装 paddleocr/+tesseract）

    # ---- 任务开关 ----
    "task_free_packs": True,         # 每日两包免费抽卡（不消耗沙漏）
    "task_wonder_pick": True,        # 每日得卡挑战
    "task_daily_rewards": True,      # 领取全部奖励（礼物盒+任务各标签+活动感叹号）
    "claim_all_include_giftbox": True,  # 「领取全部奖励」是否包含右上角礼物盒
    "claim_all_include_shop": False,    # 游戏已取消「每日商店礼物」，默认关闭（UI 中隐藏）
    "claim_row_buttons": False,         # 任务页行内逐条「领取」兜底；默认关闭（全部领已一次领完，行内多为护照锁定项）
    # 以下新增功能：默认全部关闭，仅添加功能代码，按需手动开启
    "task_shop_daily_gift": False,   # 商店每日礼物（免费道具组合）
    "task_monthly_hourglass": False, # 每月沙漏兑换（彩色开包沙漏 / 黄色挑战沙漏）
    "task_gift_box": False,          # 右上角礼物盒领取好友赠送
    "task_give_cards": False,        # 每日分送卡片给好友
    "monthly_buy_color": True,       # 月度：兑换彩色开包沙漏
    "monthly_buy_yellow": True,      # 月度：兑换黄色挑战沙漏
    "monthly_spend_cap": 30,         # 月度沙漏兑换最多使用商店券上限（安全保护）
    "monthly_allow_spend": False,    # 默认仅识别校准，不实际消耗票券；需真实兑换时才开启
    "give_friend_names": [],         # 分送目标好友名称（模糊匹配）；留空则跳过分送
    "give_fallback_other": False,    # 找不到设置中名字的好友时，是否送给其他好友（默认关，防误送）；关闭=只送名单好友且不做存量下限
    "give_max_per_run": 1,           # 每次运行最多赠送几位好友（每位好友每天仅1张）
    "give_prefer_unlogged": True,    # 优先送对方图鉴未登录的卡：开启送其他好友时只送满足 give_min_stock 的卡；当前包无符合项时，切换到对方未集齐(黑字)的扩充包。默认开。

    # ---- 得卡挑战 ----
    "wonder_pick_max_times": 5,      # 单次运行最多挑战次数，包含用沙漏的那些次（防过度消耗活力）
    "wonder_pick_pick_index": 0,     # 固定选第几张卡(0-4)；None=随机
    "wonder_prefer_unowned": True,   # 【旧字段，保留兼容】优先选择数量为 0 的未获得卡
    # 已拥有(数量>0)高星卡的处理策略：
    #   skip=只挑未获得（已拥有机会全部跳过）；backup=未获得优先、已拥有高星备选（默认）；
    #   want=高星优先、已拥有高星也想要。新字段优先，未配置时按旧 wonder_prefer_unowned 兼容。
    "wonder_owned_high_policy": "backup",
    # 稀有度优先级：从高到低拖动排序；高稀有度卡（⭐及以上/彩虹/皇冠）在没有 0 卡时按此顺序优先选
    # 可选 key: diamond1/2/3/4, star1/2/3, rainbow1/2, crown, promo, random
    "wonder_rarity_priority": ["crown", "rainbow2", "rainbow1", "star3", "star2", "star1",
                               "diamond4", "diamond3", "diamond2", "diamond1", "promo", "random"],
    "wonder_random_fallback": True,  # 体力满、无数量0卡且无高稀有度卡时是否仍抽卡（关=跳过纯普通卡机会，省体力）
    "wonder_high_rarity_min": "star1",  # 视为「高稀有度」的最低档（含该档及更高），用于沙漏策略判定
    "wonder_scan_screens": 30,       # 得卡挑战扫描最多滑动多少屏（实测约17组，一屏1组，需约25屏）
    "wonder_swipe_duration": 800,    # 每次上划时长(ms)：实测350ms太快，滚动动画未停就识别导致漏组
    "wonder_swipe_delay": 1.0,       # 每次滑动后等待(s)，配合稳定帧等待
    "wonder_stable_wait": 10,        # 滑动后最多等多少轮(×0.25s)卡片区停稳才识别
    "wonder_match_focus": 0.90,      # 定位目标组时的匹配阈值（同组含落点偏移≥0.90，异组≤0.82）
    "wonder_orb_match_threshold": 0.40,  # ORB 定位目标组阈值（同组≈0.62，异组≤0.20）
    "wonder_patch_threshold": 0.93,  # 图像指纹(模糊降采样)命中阈值：同组实测0.99，异组≤0.87
    "wonder_group_pitch": 773,       # 相邻两组机会的垂直间距(px)：一屏滑一组，实测 773
    "wonder_scan_step": 360,         # 扫描每次推进距离(px)：小于组距一半，防止跳组漏识别
    "wonder_align_tol": 24,          # 「完整一组居中」允许的胶囊位置误差(px)
    "wonder_skip_ended": True,       # 跳过「已结束」机会（红色浮层/可复活），默认开启避免点进去失败
    "wonder_use_hourglass": False,   # 有未抽到的卡(数量0)但体力不足时，是否消耗黄色沙漏抽卡（默认关闭；关闭时识别到体力不足就直接跳过得卡挑战任务）
    "wonder_hourglass_count_key": "yellow",  # 消耗的沙漏类型：yellow=黄色挑战沙漏（仅记录，实际由游戏内弹窗决定）
    "wonder_hourglass_max_per_run": 2,  # 上面次数中最多允许用沙漏补的次数（安全硬上限，开关关闭时不生效）

    # ---- 抽卡安全（抽卡消耗：免费卡包券 + 彩色沙漏；与得卡挑战的黄色体力/黄色沙漏分开）----
    "pack_max_times": 2,             # 每次运行最多开封包数（免费包上限）
    "never_spend_hourglass": True,   # 绝不消耗彩色沙漏：检测到彩色沙漏消耗弹窗立即中止
    "error_retry_max": 5,            # 网络异常弹窗自动点「再试一次」的次数上限（防死循环）
    # 免费包选择：可为首页当期包(rocket/mewtwo/pikachu)或扩充组包(key 见 PACK_CATALOG)
    "free_pack_choice": "mewtwo",

    # ---- 单人对战（新增功能，默认关闭）----
    "task_auto_battle": False,       # 自动单人对战总开关
    "battle_mode": "random",         # random=随机对战 / ranked=分级对战；仅选择本次运行模式

    # 随机对战专属设置（与分级对战完全独立；账号覆盖也按这些 key 生效）
    "battle_random_auto_toggle": True,       # 进战前确保游戏内"自动"开关为 ON
    # 随机对战有初级/中级/高级/精英四档，每档有若干对战课题（列表显示 X/Y）。
    # tier=起始档位；tier_mode=single 只打该档，progressive 打完该档全部课题后自动进下一档。
    "battle_random_tier": "beginner",        # beginner/intermediate/advanced/elite
    "battle_random_tier_mode": "single",     # single=单独挑战一个级别 / progressive=逐级挑战
    "battle_random_rematch_on_loss": True,   # 战败后自动再战
    "battle_random_challenge_rematch": True, # 课题未完成时自动再战（替代旧「循环对战」）
    "battle_random_result_timeout": 300,     # 单场结果等待超时（秒）
    "battle_random_max_seconds": 1800,       # 单次随机对战最长运行秒数（到点自动中止）
    "battle_random_no_progress_limit": 8,    # 同一档位连续 N 场课题进度没增加则提前结束

    # 分级对战专属设置（与随机对战完全独立）
    "battle_ranked_auto_toggle": True,
    "battle_ranked_rematch_on_loss": True,
    "battle_ranked_result_timeout": 300,
    "battle_ranked_max_seconds": 3600,       # 单次分级对战最长运行秒数（到点自动中止）
    # 说明：分级进度完全由列表三态（已完成/未完成/锁定）驱动，天然只打未完成关卡，
    # 故旧的 first_clear_only 开关已无执行逻辑，随 loop / loop_max_matches /
    # max_matches（非循环时每次最多场次）一并移除。次数由完成条件驱动，
    # 另有 tasks.BATTLE_RUN_SAFETY_CAP 内部硬上限与 global_timeout 兜底，不会无限循环。

    # ---- 多人对战（與他人對戰；进入对战后立即投降，按场数循环）----
    # 入口图标/模式图标位置会随活动变化，识别全部走模板+OCR，不写死坐标。
    "task_multi_battle": False,        # 多人对战总开关（默认关闭）
    "battle_multi_mode": "auto",       # auto=优先活动对战赛，无则随机对战赛 / event / random
    "battle_multi_matches": 3,         # 本次运行场数（每场进入后立即投降）
    "battle_multi_wait_seconds": 90,   # 单场等待匹配/加载进入对战的超时（秒）
    "battle_multi_max_seconds": 1800,  # 单次最长运行秒数（到点自动中止）

    # ---- 活动任务（新增功能，默认关闭）----
    "task_activity": False,          # 识别任务页活动并自动完成其中的对战/分送任务
    # 任务执行顺序：前端任务管理可拖动调整；缺失/非法 key 自动按注册表默认顺序补齐
    "task_order": [
        "task_free_packs", "task_wonder_pick", "task_daily_rewards",
        "task_shop_daily_gift", "task_monthly_hourglass", "task_gift_box",
        "task_give_cards", "task_auto_battle", "task_multi_battle", "task_activity",
    ],
    # 活动对战/分送不设业务次数上限：按实际缺口全部做完。
    # 防死循环仍由全局超时(global_timeout)与动作硬上限(按缺口动态计算)保证。
    "activity_scan_screens": 4,      # 活动页最多向下滚动几屏扫描任务（防死循环）
    "activity_do_battle": True,      # 完成活动中的对战任务
    "activity_do_give": True,        # 完成活动中的分送任务
    "activity_claim_rewards": True,  # 活动做完后回一览页领取红色感叹号标记的奖励（只领取不消耗）
    # 活动抽卡任务（使用開包力開封X次）按用户要求跳过，只保留免费抽卡
    "give_min_stock": 3,             # 存量保护阈值，仅在「送给其他好友」开启时生效；关闭时只送名单好友，剩余0张(最后一张)也可送

    # ---- 多账号（MuMu 应用分身 = 安卓多用户）----
    # 关闭时维持单账号行为（沿用 game_package + monkey 启动）；
    # 开启后按 accounts 顺序逐个账号跑完整日常，每个账号可用 overrides 覆盖任意设置。
    "multi_account": False,
    "accounts": [],   # 例：[{"name":"主号","user_id":0,"enabled":True,"overrides":{"give_friend_names":["X"]}}]
    "game_activity": "com.unity3d.player.UnityPlayerActivity",  # 按用户启动时用 am start -n

    # ---- GUI ----
    "web_host": "127.0.0.1",
    "web_port": 8765,
    "auto_open_browser": True,

    # ---- 任务完成后动作（仿 MAA）----
    # 「仅当次」不写 config.json：由内存覆盖保存到本轮结束，随后自动清空。
    "completion_return_home": False,   # 返回模拟器主屏幕
    "completion_quit_game": False,     # 退出游戏（ADB 强制停止，不点游戏内弹窗）
    "completion_quit_emulator": False, # 关闭 MuMu 实例
    "completion_quit_app": False,      # 退出本助手
}

# 任务完成后动作的可持久化字段；前端「清空」与账号覆盖校验共用。
COMPLETION_KEYS = (
    "completion_return_home",
    "completion_quit_game",
    "completion_quit_emulator",
    "completion_quit_app",
)

# 卡包目录：首页当期包 + 扩充组各系列包（前端图片选项与后端抽卡导航共用）
# group=home 走首页直接点击；group=weekly 每周六赠送一次（特别系列）；group=group 走"右上角图标→选系列→点包"
# series: special / C / B / A；slot: 该系列页内第几个包条目(0-10)，每屏 4 个，滚动按 slot//4 计算
# variant: 同一条目多封面时的序号(0 起)，后端进入详情后按模板确认并左右切换
# 全部历史包封面均于 2026-12-10 从游戏实机重新截图（模板/资源同步更新）
# 2026-12-16 新卡包 C2 银海传说上线：新增 C2 封面模板/资源，并同步首页当期包三封面
PACK_CATALOG = [
    # 首页 3 个当期包（2026-12-16 更新后实机布局：左=最强的基因·超梦 / 中=银海传说 / 右=双元融合·超梦）
    {"key":"a_gene_home",   "name":"A1 · 最强的基因 · 超梦", "group":"home", "series":"A", "slot":0, "img":"pack_option_a_gene_home.png"},
    {"key":"c2_silver_home","name":"C2 · 银海传说",          "group":"home", "series":"C", "slot":1, "img":"pack_option_c2_silver_home.png"},
    {"key":"mewtwo",        "name":"双元融合 · 超梦",          "group":"home", "series":"C", "slot":2, "img":"pack_option_mewtwo.png"},
    # ---- 特别系列：最初的伙伴（每周六赠送一次抽卡次数，单独挑出）----
    {"key":"sp_first", "name":"最初的伙伴（每周六免费1次）", "group":"weekly", "series":"special", "slot":0, "img":"pack_sp_first.png"},
    # ---- C 系列（2026-12-16 新增 C2 银海传说，slot 0；双元融合顺延 slot 1）----
    {"key":"c2_silver", "name":"C2 · 银海传说",             "group":"group", "series":"C", "slot":0, "img":"pack_c2_silver.png"},
    {"key":"c_dual",   "name":"C · 双元融合 · 超梦(蓝)", "group":"group", "series":"C", "slot":1, "img":"pack_c_dual.png", "variant":0},
    {"key":"c_dual2",  "name":"C · 双元融合 · 皮卡丘(红)","group":"group", "series":"C", "slot":1, "img":"pack_c_dual2.png", "variant":1},
    # ---- B 系列（11 个条目）----
    {"key":"b_mega",   "name":"B · 高级扩充包 MEGA",  "group":"group", "series":"B", "slot":0, "img":"pack_b_mega.png"},
    {"key":"b_rocket", "name":"B · 火箭队的野心",     "group":"group", "series":"B", "slot":1, "img":"pack_b_rocket.png"},
    {"key":"b_sky",    "name":"B · 天空主宰",         "group":"group", "series":"B", "slot":2, "img":"pack_b_sky.png"},
    {"key":"b_miracle","name":"B · 奇迹日常",         "group":"group", "series":"B", "slot":3, "img":"pack_b_miracle.png"},
    {"key":"b_strike", "name":"B · 进击悖谬",         "group":"group", "series":"B", "slot":4, "img":"pack_b_strike.png"},
    {"key":"b_wave",   "name":"B · 波导奏动",         "group":"group", "series":"B", "slot":5, "img":"pack_b_wave.png"},
    {"key":"b_brilliant","name":"B · 超级异彩",       "group":"group", "series":"B", "slot":6, "img":"pack_b_brilliant.png"},
    {"key":"b_paldea", "name":"B · 帕底亚惊奇",       "group":"group", "series":"B", "slot":7, "img":"pack_b_paldea.png"},
    {"key":"b_fantasy","name":"B · 幻梦游行",         "group":"group", "series":"B", "slot":8, "img":"pack_b_fantasy.png"},
    {"key":"b_blaze",  "name":"B · 红莲烈焰",         "group":"group", "series":"B", "slot":9, "img":"pack_b_blaze.png"},
    {"key":"b_rise1",  "name":"B · 超级崛起 ①",      "group":"group", "series":"B", "slot":10, "img":"pack_b_rise1.png", "variant":0},
    {"key":"b_rise2",  "name":"B · 超级崛起 ②",      "group":"group", "series":"B", "slot":10, "img":"pack_b_rise2.png", "variant":1},
    {"key":"b_rise3",  "name":"B · 超级崛起 ③",      "group":"group", "series":"B", "slot":10, "img":"pack_b_rise3.png", "variant":2},
    # ---- A 系列（11 个条目）----
    {"key":"a_ex",     "name":"A · 高级扩充包 ex",   "group":"group", "series":"A", "slot":0, "img":"pack_a_ex.png"},
    {"key":"a_unkwater","name":"A · 未知水域",       "group":"group", "series":"A", "slot":1, "img":"pack_a_unkwater.png"},
    {"key":"a_skysea1","name":"A · 天与海的指引 · 烈焰", "group":"group", "series":"A", "slot":2, "img":"pack_a_skysea1.png", "variant":0},
    {"key":"a_skysea2","name":"A · 天与海的指引 · 沧海", "group":"group", "series":"A", "slot":2, "img":"pack_a_skysea2.png", "variant":1},
    {"key":"a_eevee",  "name":"A · 伊布花园",         "group":"group", "series":"A", "slot":3, "img":"pack_a_eevee.png"},
    {"key":"a_dimension","name":"A · 异次元危机",    "group":"group", "series":"A", "slot":4, "img":"pack_a_dimension.png"},
    {"key":"a_twin1",  "name":"A · 双天之守护者 ①",  "group":"group", "series":"A", "slot":5, "img":"pack_a_twin1.png", "variant":0},
    {"key":"a_twin2",  "name":"A · 双天之守护者 ②",  "group":"group", "series":"A", "slot":5, "img":"pack_a_twin2.png", "variant":1},
    {"key":"a_bloom",  "name":"A · 嗨放果彩",         "group":"group", "series":"A", "slot":6, "img":"pack_a_bloom.png"},
    {"key":"a_ultra",  "name":"A · 超克之光",         "group":"group", "series":"A", "slot":7, "img":"pack_a_ultra.png"},
    {"key":"a_space",     "name":"A · 时空激斗 · 霸牙蓝卡",  "group":"group", "series":"A", "slot":8, "img":"pack_a_space.png", "variant":0},
    {"key":"a_space_red", "name":"A · 时空激斗 · 烈焰红卡",  "group":"group", "series":"A", "slot":8, "img":"pack_a_space_red.png", "variant":1},
    {"key":"a_island", "name":"A · 幻游岛",           "group":"group", "series":"A", "slot":9, "img":"pack_a_island.png"},
    {"key":"a_gene1",  "name":"A · 最强的基因 ①",    "group":"group", "series":"A", "slot":10, "img":"pack_a_gene1.png", "variant":0},
    {"key":"a_gene2",  "name":"A · 最强的基因 ②",    "group":"group", "series":"A", "slot":10, "img":"pack_a_gene2.png", "variant":1},
    {"key":"a_gene3",  "name":"A · 最强的基因 ③",    "group":"group", "series":"A", "slot":10, "img":"pack_a_gene3.png", "variant":2},
]

# 关键界面锚点坐标（720x1280 基准，按实测截图标注）
# 说明：坐标识别为主 + 模板/像素校验为辅，避免纯坐标误触。
ANCHORS = {
    "home_bottom_nav": {"card_pack": [360, 1240], "community": [360, 1240],
                        "quest": [494, 1240], "menu": [635, 1240]},
    "home_pack_center": [360, 720],
    "home_continue_text": [360, 1080],
    "pack_open_button": [530, 1005],    # 卡包详情展开后的"開封1包"
    "pack_select_center": [360, 620],
    "pack_swipe_from": [120, 850],
    "pack_swipe_to": [600, 850],
    "pack_result_ok": [360, 1210],   # 開封結果页「繼續」按钮（实机 y≈1210）
    # 新版开包：放大卡包后要「对着卡包上面部分横向长划」，短划无效（实机验证 duration≥1100）
    "pack_open_swipe_from": [100, 700],
    "pack_open_swipe_to": [620, 700],
    "pack_open_swipe_duration": 1100,
    "pack_skip_button": [640, 1210],       # 右下角跳过/⏭按钮（翻牌、图鉴登录）
    "pack_collection_continue": [360, 1145], # 图鉴页「繼續」按钮
    "home_wonder_entry": [190, 875],        # 首页"得卡挑战"卡片图标（实测）
    "community_wonder_entry": [190, 920],
    "community_quest_float": [637, 1113],
    "wonder_detail_first_pack": [150, 500],
    "wonder_detail_attack": [360, 970],
    # 得卡挑战「列表页」可上下滚动：每屏完整显示最上方一个机会，坐标实测于 720x1280
    "wonder_list_swipe_from": [360, 880],   # 减小上划距离(原1000->380共620px过大易漏组)，现880->480=400px
    "wonder_list_swipe_to": [360, 480],
    "wonder_align_capsule_y": [360, 232],   # 「完整一组居中」时该组倒计时胶囊的中心 y（实机标定）
    "wonder_list_first_pack": [150, 525],
    "wonder_list_card_slots": [[150, 525], [360, 525], [570, 525], [260, 785], [470, 785]],
    "wonder_list_count_tags": [   # 每张卡左下角"持有同名卡数量"徽章（实机标定，对齐胶囊 y=232 时）
        [60, 600, 140, 630], [270, 600, 350, 630], [480, 600, 560, 630],
        [180, 855, 260, 885], [375, 861, 474, 890],
    ],
    "wonder_list_rarity_tags": [
        [207, 410, 237, 440], [417, 410, 447, 440], [627, 410, 657, 440],
        [317, 680, 347, 710], [527, 680, 557, 710],
    ],

    "wonder_card_slots": [[150, 530], [360, 530], [570, 530], [255, 790], [465, 790]],
    "wonder_card_rarity_tags": [   # 5 张卡稀有度图标区域（卡片右上角小徽章，用于稀有度识别）
        [120, 310, 170, 335], [330, 310, 380, 335], [540, 310, 590, 335],
        [225, 575, 275, 600], [435, 575, 485, 600],
    ],
    "wonder_stamina_cost": [360, 963],     # 选卡弹窗底部"沙漏图标 + 数字"（需消耗的活力）
    "wonder_stamina_bar": [360, 110],      # 顶部活力条（橙色沙漏数量）
    "wonder_hourglass_use": [360, 963],    # 活力不足时点击体力消耗标签弹出"使用沙漏"确认
    "wonder_hourglass_confirm": [520, 900],# 使用沙漏确认弹窗 OK 按钮
    "wonder_confirm_ok": [504, 1090],       # 确认面板右下按钮（体力够=OK / 不够=「恢復」）
    "wonder_close_x": [360, 1210],
    # 打开机会：点组内【空白】处（相对该组胶囊 y 的偏移）。不能点卡面，否则进单卡详情页。
    "wonder_group_tap_offsets": [[255, 390], [360, 720]],
    "wonder_card_detail_x": [356, 1197],   # 误入单卡详情页时的关闭 X（自愈用）
    "wonder_restore_rows": [[360, 663], [360, 782], [360, 900], [360, 1019]],  # 挑战力恢复弹窗「恢復至1..4」
    "wonder_consumable_ok": [519, 1023],   # 「確定要消耗以下道具…」弹窗的 OK
    "wonder_restored_ok": [360, 1040],     # 「力量恢復了！」提示弹窗的 OK（实机中下部）
    # 得卡挑战结果流程（实机 720x1280，按用户6张截图换算）
    "wonder_pick_back_card_slots": [[150, 490], [360, 490], [570, 490], [260, 775], [465, 775]],  # 背面卡随机选1
    "wonder_get_continue": [360, 1210],    # GET! 页点屏幕下方继续（旧锚点，保留兼容）
    "wonder_continue_blank": [360, 1020],  # GET!/挑戰結果页点卡片下方非卡牌空白处
    "wonder_thanks_button": [360, 1030],   # 感谢确认页「謝謝！」按钮
    "wonder_thanks_x": [360, 1200],        # 感谢页 X 关闭
    "wonder_collection_skip": [654, 1210], # 新卡登录图鉴页右下⏭跳过按钮（实机定位）
    "dialog_ok": [360, 825],
    "dialog_retry": [360, 1090],        # 网络错误弹窗「再試一次」按钮（实测 y≈1090，优先 OCR 定位）
    "notice_close_x": [360, 1145],      # 公告/通知页底部圆形 X 关闭按钮（实机）
    "activity_close_x": [360, 1180],    # 活动详情页底部中央 X（关活动页退回，1080/1280 实测约 y≈1180）
    # ---- 新增功能锚点（720x1280 实测）----
    "home_task_float": [640, 1110],       # 主界面右下角「任务」悬浮按钮（进每日任务页；识别失败时兜底）
    "quest_daily_tab": [420, 1093],       # 任务页底部「每日」标签（进页后先切到它）
    "quest_list_tab": [110, 1093],        # 任务页底部「一覽」标签（从子页退回任务一览）
    "theme_collection_back": [360, 1198],  # 主题收藏页底部中央圆形返回箭头（实机 2026-12-19）
    "theme_collection_button": [585, 1205],  # 任务页右下角「主題收藏」按钮中心（实机 2026-12-23 OCR：cx=590,cy=1205）
    "quest_claim_bubble": [456, 178],     # 每日任务页顶部「领取」气泡（点后弹「全部领取」）
    "quest_claim_all": [567, 1002],       # 每日任务「全部领取」按钮（OCR实测中心；灰=已领/绿=可领）
    "gift_box_icon": [660, 128],          # 主界面右上角礼物盒图标中心（实机标定）
    "gift_box_claim_all": [570, 1010],    # 礼物盒"全部领取"
    "gift_box_tab_claim": [195, 1090],    # 礼物盒底部"领取"标签
    "gift_box_close": [360, 1210],        # 礼物盒关闭 X
    "giftbox_reward_ok": [360, 825],      # "獲得道具"弹窗 OK（实机居中）
    "shop_entry": [530, 915],             # 主界面"商店/兑换处"卡片
    "shop_daily_gift": [160, 500],        # 商店"每日礼物"图标
    "shop_daily_gift_claim": [360, 700],  # 每日礼物兑换按钮（"已兑换"时跳过）
    "shop_tab_ticket": [160, 1018],       # 商店"票券"分类
    "shop_scroll_down_from": [360, 900],  # 商店向下滑动
    "shop_scroll_down_to": [360, 400],
    "shop_month_color_pack": [145, 610],  # 每月更新：彩色开包沙漏（左）
    "shop_month_yellow_pack": [360, 610], # 每月更新：黄色挑战沙漏（中）
    "shop_month_color_x6": [575, 610],    # 每月更新：彩色开包沙漏×6（右）
    "shop_ok_button": [520, 904],         # 沙漏兑换确认 OK
    "shop_dialog_close": [360, 1030],     # 沙漏详情关闭
    "shop_close": [360, 1210],            # 商店关闭 X
    "shop_claim_dialog_ok": [360, 850],   # "已完成兌換！"弹窗 OK
    "community_give": [190, 950],         # 社群页"分送"
    "give_start_button": [360, 1005],     # 分送说明页"分送"
    "give_friend_buttons": [552, 380, 552, 640, 552, 900, 552, 1160],  # 好友列表"分送"按钮 y 坐标对（旧版固定坐标兜底；现由 OCR 行识别）
    "give_friend_list_close": [360, 1240],# 好友列表底部中央 X（back 键无效时用它返回上一级）
    "give_view_other_packs": [360, 828],  # 选卡页"查看其他扩充包"
    "give_pack_dialog_close": [360, 1205],# 收集状况弹窗关闭
    "give_card_confirm": [360, 1092],     # 卡牌详情内"分送"按钮（实机）
    "give_confirm_ok": [512, 944],        # 分送确认弹窗 OK（实机「僅剩1張」弹窗实测；运行时优先图像识别青色OK按钮）
    "give_throw_swipe": [360, 900, 360, 300],   # "向上滑动卡片来送给对方"：卡片下部→提示框上方，跨度约600px（2026-12-13 实测；旧 780→420 跨度不足）
    "give_throw_swipe_duration": 500,     # 实测 150ms 太快不被游戏识别为拖拽（送不出），500ms 稳定送出
    # ---- Wonder Pick：卡片持有数量(tag)检测区域（720x1280 实测）----
    "wonder_count_tags": [
        [60, 525, 140, 550], [270, 525, 350, 550], [480, 525, 560, 550],
        [180, 810, 260, 835], [390, 798, 470, 825],
    ],
    # ---- 免费包三选一（2026-12-16 实机：左=A1 最强的基因·超梦 / 中=C2 银海传说 / 右=双元融合·超梦）----
    "home_pack_options": {
        "a_gene_home": [155, 490], "c2_silver_home": [360, 490], "mewtwo": [560, 490],
    },
    # ---- 扩充组选择（首页卡包页右上角图标实测 645,278）----
    "pack_group_entry": [660, 280],          # 首页卡包右上角"选择扩充组"图标（实机）
    "pack_group_series_tabs": {              # 底部系列标签兜底坐标（新版 4 标签会随选中项居中滚动，实际由 OCR 定位）
        "special": [99, 1095], "C": [361, 1095], "B": [622, 1095], "A": [585, 1095],
    },
    "pack_group_tabs_swipe_from": [600, 1095],  # 找"特别"时向左滑标签栏
    "pack_group_tabs_swipe_to": [140, 1095],
    "pack_group_slots": [                    # 系列页内 2 列卡片中心（实机首屏）
        [190, 360], [535, 360], [190, 800], [535, 800],
        [190, 360], [535, 360], [190, 800], [535, 800],
    ],
    "pack_group_list_swipe_from": [360, 1000], # 系列页向下滚动（实机需大幅滑动）
    "pack_group_list_swipe_to": [360, 300],
    "pack_group_close": [360, 1210],          # 扩充组选择页关闭 X
    "pack_group_detail_back": [360, 1110],    # 包详情"返回/选择其他扩充包"区域

    # ---- 单人对战 ----
    "battle_nav": [490, 1240],            # 底部对战图标
    "battle_solo_entry": [530, 945],      # 对战页"单人对战"
    "battle_random_entry": [190, 945],    # 单人对战页"随机对战"
    "battle_ranked_entry": [530, 945],    # 单人对战页"分级对战"
    "battle_card_chevrons": [[610, 620], [610, 850], [610, 1080], [610, 1150]],
    "battle_start": [360, 1090],          # 详情页"对战！"
    "battle_auto_toggle": [665, 1210],    # 详情页"自动"圆圈
    "battle_close": [360, 1210],          # 详情页关闭 X
    "battle_menu": [55, 1055],            # 战斗中菜单
    "battle_surrender": [360, 840],       # 投降
    "battle_surrender_confirm": [360, 728],
    "battle_card_detail_close": [35, 600],  # 对战内卡牌详情弹窗：点左侧空白关闭（非投降）
    "battle_result_tap": [360, 1200],     # 结果页"点击来继续"
    "battle_result_continue": [360, 1210],# 结算页"继续"
}


# 单人对战设置按模式拆分。旧版的共享 key 只用于一次性迁移，不再出现在界面。
_BATTLE_MODE_SPEC = {
    "random": ("auto_toggle", "rematch_on_loss", "challenge_rematch", "result_timeout",
               "tier", "tier_mode", "max_seconds", "no_progress_limit"),
    "ranked": ("auto_toggle", "rematch_on_loss", "result_timeout", "max_seconds"),
}
_BATTLE_LEGACY_KEY = {
    "auto_toggle": "battle_auto_toggle",
    "rematch_on_loss": "battle_rematch_on_loss",
    "challenge_rematch": "battle_random_challenge_rematch",
    "result_timeout": "battle_result_timeout",
}
# 已移除的旧键：升级时从磁盘清除，避免设置面板残留与语义混淆。
# first_clear_only 随分级三态驱动移除：进度由列表已完成/未完成/锁定直接决定，
# 开关已无执行逻辑（旧详情页首通模板校验是空转根源，已删除）。
_BATTLE_RETIRED_KEYS = (
    "battle_loop", "battle_loop_max_matches", "battle_max_matches",
    "battle_random_loop", "battle_random_loop_max_matches", "battle_random_max_matches",
    "battle_ranked_loop", "battle_ranked_loop_max_matches", "battle_ranked_max_matches",
    "battle_ranked_first_clear_only",
)


def _battle_key(mode: str, name: str) -> str:
    return f"battle_{mode}_{name}"


def _migrate_battle_keys(target: dict):
    """把旧共享设置复制到随机/分级专属 key；已显式设置的新 key 始终优先。"""
    if not isinstance(target, dict):
        return
    for mode, names in _BATTLE_MODE_SPEC.items():
        for name in names:
            new_key = _battle_key(mode, name)
            if new_key in target:
                continue
            legacy = _BATTLE_LEGACY_KEY.get(name)
            if legacy and legacy != new_key and legacy in target:
                target[new_key] = target[legacy]


class Config:
    def __init__(self):
        self.data = dict(DEFAULTS)
        self.anchors = {k: {kk: list(vv) if isinstance(vv, list) else vv
                            for kk, vv in v.items()}
                        if isinstance(v, dict)
                        else (list(v) if isinstance(v, (list, tuple)) else v)
                        for k, v in ANCHORS.items()}
        # 多账号运行时的设置覆盖上下文（只改内存，不写回 config.json）
        self._base_data = None       # 进入多账号模式前的全局设置快照
        self._account_ns = ""        # 当前账号命名空间，用于周期记录隔离
        # 任务完成后「仅当次」覆盖：只存在内存，进程重启与本轮结束后均不保留。
        self._completion_once = False
        self._completion_runtime = None
        self._load()

    def _load(self):
        if CONFIG_FILE.exists():
            try:
                user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                user_settings = user.get("settings", {})
                # 对战设置拆分迁移：旧共享值复制到随机/分级两套 key；
                # 账号独立设置里的旧覆盖同样迁移，避免升级后静默丢失。
                _migrate_battle_keys(user_settings)
                accounts = user_settings.get("accounts")
                if isinstance(accounts, list):
                    for account in accounts:
                        if isinstance(account, dict):
                            ov = account.get("overrides") or {}
                            _migrate_battle_keys(ov)
                            for key in _BATTLE_RETIRED_KEYS:
                                ov.pop(key, None)
                # 迁移完成后清除废弃键，避免旧值继续影响执行或出现在界面。
                for key in _BATTLE_RETIRED_KEYS:
                    user_settings.pop(key, None)
                    self.data.pop(key, None)
                self.data.update(user_settings)
                # 旧配置迁移：只有旧的「优先未获得」开关、没有新策略字段时，
                # 关掉旧开关等价于新策略的 want（高星优先，已拥有也想要）。
                if ("wonder_owned_high_policy" not in user_settings
                        and "wonder_prefer_unowned" in user_settings):
                    self.data["wonder_owned_high_policy"] = (
                        "backup" if user_settings["wonder_prefer_unowned"] else "want")
                if "anchors" in user:
                    for k, v in user["anchors"].items():
                        if k in self.anchors and isinstance(v, dict):
                            self.anchors[k].update(v)
            except Exception as e:
                print(f"[Config] 读取 config.json 失败，使用默认值: {e}")

    def save(self):
        payload = {"settings": self.data, "anchors": self.anchors}
        CONFIG_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def get(self, key, default=None):
        return self.data.get(key, default)

    def battle_get(self, mode, name, default=None):
        """按对战模式读取专属设置；旧配置缺新 key 时回退到共享 key。"""
        mode = "ranked" if str(mode) == "ranked" else "random"
        key = _battle_key(mode, name)
        if key in self.data:
            return self.data.get(key, default)
        legacy = _BATTLE_LEGACY_KEY.get(name)
        if legacy and legacy in self.data:
            return self.data.get(legacy, default)
        return default

    def set(self, key, value):
        self.data[key] = value

    def anchor(self, name):
        return self.anchors.get(name)

    # ---------- 多账号设置覆盖 ----------
    def begin_account_mode(self):
        """进入多账号模式：保存全局设置快照。后续 apply_account 只改内存。"""
        if self._base_data is None:
            self._base_data = dict(self.data)

    def apply_account(self, account: dict):
        """应用单个账号的覆盖设置（先还原到全局基线，再套该账号 overrides）。"""
        self.begin_account_mode()
        self.data.clear()
        self.data.update(self._base_data)
        self._account_ns = ""
        if not isinstance(account, dict):
            return
        overrides = account.get("overrides") or {}
        if isinstance(overrides, dict):
            # 只覆盖已知键，避免账号里写入无关键污染配置
            for k, v in overrides.items():
                if k in DEFAULTS:
                    self.data[k] = v
        ns = account.get("ns") or account.get("user_id")
        if ns is not None:
            self._account_ns = str(ns)

    def end_account_mode(self):
        """退出多账号模式：恢复全局设置快照，不写回 config.json。"""
        if self._base_data is not None:
            self.data.clear()
            self.data.update(self._base_data)
            self._base_data = None
        self._account_ns = ""

    def account_ns(self) -> str:
        return self._account_ns or ""

    # ---------- 任务完成后动作（含「仅当次」内存覆盖）----------
    def completion_status(self) -> dict:
        """返回持久化值、当次覆盖值与当前生效值，供控制台直接渲染。"""
        persisted = {k: bool(self.data.get(k, False)) for k in COMPLETION_KEYS}
        runtime = (dict(self._completion_runtime)
                   if isinstance(self._completion_runtime, dict) else None)
        effective = dict(persisted)
        if self._completion_once and runtime:
            effective.update(runtime)
        return {
            "once": bool(self._completion_once),
            "persisted": persisted,
            "runtime": runtime,
            "effective": effective,
        }

    def set_completion_runtime(self, values: dict, once: bool = True):
        """设置仅当次生效的收尾动作；不写回 config.json。"""
        src = values if isinstance(values, dict) else {}
        self._completion_runtime = {
            k: bool(src.get(k, self.data.get(k, False))) for k in COMPLETION_KEYS
        }
        self._completion_once = bool(once)

    def set_persistent_completion(self, values: dict):
        """保存长期生效的收尾动作，并清除当次覆盖。"""
        src = values if isinstance(values, dict) else {}
        for k in COMPLETION_KEYS:
            self.data[k] = bool(src.get(k, False))
        self._completion_once = False
        self._completion_runtime = None
        self.save()

    def clear_completion(self, include_persistent: bool = False):
        """清空当次覆盖；include_persistent=True 时同时清空长期设置并落盘。"""
        self._completion_once = False
        self._completion_runtime = None
        if include_persistent:
            for k in COMPLETION_KEYS:
                self.data[k] = False
            self.save()

    def consume_completion_once(self):
        """本轮正常结束后取走「仅当次」设置并立即清空，返回 None 表示未启用。"""
        if not self._completion_once:
            return None
        values = (dict(self._completion_runtime) if isinstance(self._completion_runtime, dict)
                  else {k: bool(self.data.get(k, False)) for k in COMPLETION_KEYS})
        self._completion_once = False
        self._completion_runtime = None
        return values

    def _periodic_key(self, key: str) -> str:
        ns = self.account_ns()
        return f"{ns}:{key}" if ns else key


# ---- 周期性任务记录（参考各助手的每周/每月任务算法）----
# 思路：用"周期标识"持久化到独立 json，周期未变则跳过，跨周期才重新执行。
# 每周标识 = ISO 年-周（如 2026-W50）；每月标识 = 年-月（如 2026-12）。
# 与 config.json 分开存放，避免与用户设置互相覆盖。
PERIODIC_FILE = BASE_DIR / "logs" / "periodic_tasks.json"

# 每周六特别包（最初的伙伴）：按「账号 + ISO 周」独立计数。
# 实际存储的 key 会由 _periodic_key() 再叠加账号命名空间，
# 例如 u0 => "0:weekly_special_pack"，u10 => "10:weekly_special_pack"，
# 每个号各自记录本周是否已抽，互不干扰；跨周周期标识变化时自动重置。
WEEKLY_SPECIAL_PACK_KEY = "weekly_special_pack"


def _load_periodic() -> dict:
    try:
        if PERIODIC_FILE.exists():
            data = json.loads(PERIODIC_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def current_period(kind: str = "monthly") -> str:
    """返回当前周期标识：monthly=YYYY-MM，weekly=YYYY-Www。"""
    now = __import__("datetime").datetime.now()
    if kind == "weekly":
        iso = now.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    return now.strftime("%Y-%m")


def period_done(key: str, kind: str = "monthly") -> bool:
    """该任务在本周期是否已完成。多账号时按账号命名空间隔离。"""
    k = config._periodic_key(key)
    return _load_periodic().get(k) == current_period(kind)


def mark_period_done(key: str, kind: str = "monthly"):
    """把任务标记为当前周期已完成。多账号时按账号命名空间隔离。"""
    k = config._periodic_key(key)
    data = _load_periodic()
    data[k] = current_period(kind)
    data[k + "_at"] = __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        PERIODIC_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[Config] 写入周期记录失败: {e}")


def clear_period(key: str):
    """清除某任务的周期记录（供用户手动重置）。多账号时按账号命名空间隔离。"""
    k = config._periodic_key(key)
    data = _load_periodic()
    data.pop(k, None)
    data.pop(k + "_at", None)
    try:
        PERIODIC_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---- 每周六特别包：按账号独立计数 ----
def weekly_pack_done() -> bool:
    """当前账号本周是否已抽过特别包。key 自动叠加账号命名空间 + ISO 周。"""
    return period_done(WEEKLY_SPECIAL_PACK_KEY, "weekly")


def mark_weekly_pack_done():
    """记录当前账号本周已抽过特别包（下次本周不再重复）。"""
    mark_period_done(WEEKLY_SPECIAL_PACK_KEY, "weekly")


def weekly_pack_status(accounts: list | None = None) -> dict:
    """返回各账号本周特别包计数状态，供前端展示/排查。

    返回 {账号标识: {"period": ISO周, "done": bool, "at": 时间}}。
    未传 accounts 时只返回当前账号命名空间（单账号场景）。
    """
    data = _load_periodic()
    period = current_period("weekly")
    result = {}
    keys = []
    if accounts:
        for a in accounts:
            if not isinstance(a, dict):
                continue
            ns = a.get("ns") or a.get("user_id")
            if ns is not None:
                # 与前端账号列表的显示名保持一致：有 name 用 name，否则「账号 + 空格 + uid」
                keys.append((str(a.get("name") or f"账号 {ns}"), str(ns)))
    if not keys:
        ns = config.account_ns() or "默认账号"
        keys = [(ns, config.account_ns())]
    for label, ns in keys:
        k = f"{ns}:{WEEKLY_SPECIAL_PACK_KEY}" if ns else WEEKLY_SPECIAL_PACK_KEY
        val = data.get(k)
        result[label] = {
            "period": period,
            "done": val == period,
            "at": data.get(k + "_at") or "",
        }
    return result


config = Config()
