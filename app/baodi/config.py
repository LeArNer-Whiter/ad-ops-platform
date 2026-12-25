# -*- coding: utf-8 -*-
"""全局配置与运行常量（原 auto_baodi.py 顶部配置段）。

文档口径与 .trae/skills/kuaishou-baodi-consumption/SKILL.md 一致。
"""
import os

from core import paths

# 代码目录（本文件位于 <root>/app/baodi/config.py）；数据库/日志/产物目录见 paths.py
BASE = paths.CODE_DIR
LOG_FILE = paths.LOG_FILE

# ===== 运行模式与安全护栏 =====
# 展示版默认开启 TEST_MODE=True（拦截一切真实写入/转账/外部通知）；仅显式配置 ADOPS_LIVE_MODE=1 时允许实盘写入
TEST_MODE = os.environ.get('ADOPS_LIVE_MODE') != '1'
# 生产浏览器 profile（与测试环境 .auto_profile 隔离）
_LOCAL = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
PROFILE_DIR = os.path.join(_LOCAL, 'kuaishou_baodi', 'profile')

CONFIG = {
    # 产品不限（2026-10-01 用户要求）：None/空 → 不填产品名，整表拉取全量账户
    'products': None,
    'scan_limit': 200,                        # 每轮只取前 200 个账户（2026-10-01 用户要求）
    'roi_min': 0.80,                          # 【开启】ROI 达标线（含0.80）——2026-10-14 用户要求由 0.75 上调到 0.80
    'roi_min_inc': 0.80,                      # 【增幅】ROI 达标线（含0.80）；同时作为模型训练目标线——2026-10-14 由 0.78 同步上调到 0.80
    'spend_min': 50.0,                        # 消耗下限（>50）——2026-10-21 用户要求由 100 降到 50
    'check_minutes': 10,                      # 观察/检测频率（统一 10 分钟，同时决定计划任务间隔）
    'day_cap': 15000,                         # 日窗单账户当天保底上限「默认值」；看板可改（meta.day_cap 优先，见 day_cap()）
    'window_start': 9,                        # 运行窗口 09:00
    'window_end': 23,                         # 至 23:00
    'proxy_server': os.environ.get('BAODI_PROXY_SERVER', 'http://198.51.100.10:8080'),
    'proxy_user': os.environ.get('BAODI_PROXY_USER', ''),
    'proxy_pass': os.environ.get('BAODI_PROXY_PASS', ''),
    # 增幅策略预设（2026-10-01 用户要求）：'neutral'=中性(原线上行为) / 'conservative'=保守 / 'aggressive'=激进
    'strategy': 'neutral',
}

# ---- 特殊产品规则（2026-10-03 用户要求）----
# 命中 SPECIAL_PRODUCTS 的账户不走全局规则，改用更低门槛与档位；仅在本轮已取到的账户里
# 按 product 字段二次筛选，不额外搜索产品名。步长上限与操作间隔仍沿用模型默认（不做产品专属区分）。
#   开启触发：消耗 > 5 且 ROI > 0.25
#   开启档位：统一 500（平台首次开启最低 500，写更低会被「最低预算值」拦下不生效）
#   增幅门槛：ROI > 0.25
SPECIAL_PRODUCTS = {'星际探索', '幻境奇缘', '深空纪元'}
SPECIAL_SPEND_MIN = 5.0
SPECIAL_ROI_MIN = 0.25
SPECIAL_OPEN_AMOUNT = 500

# 增幅策略预设（来源优先级：baodi.db 的 meta.strategy > CONFIG['strategy']）。
# 注意：不在模块 import 期读 SQLite 或修改 baodi_model 全局常量，避免控制台导入副作用；
# 由运行入口（day.run_once / cycle.run_guard_only / auto_baodi --model-report）显式调用 load_active_strategy()。
STRATEGY = CONFIG.get('strategy', 'neutral')
STRATEGY_LABEL = {'neutral': '中性', 'conservative': '保守', 'aggressive': '激进'}


def get_active_strategy_name():
    """实时读取当前生效策略名（不修改任何模型全局状态）。"""
    from baodi import store
    try:
        raw = store.get_meta('strategy')
    except Exception:
        raw = None
    return raw or CONFIG.get('strategy', 'neutral')


def load_active_strategy():
    """按 meta.strategy 显式应用增幅策略预设到 baodi.model（--loop 也可逐轮热生效）。"""
    global STRATEGY
    from baodi import model as baodi_model
    name = get_active_strategy_name()
    STRATEGY = baodi_model.apply_strategy(name)
    return STRATEGY

# 单账户当日保底上限（2026-10-23 用户要求做成看板可改）：
# 看板写入 baodi.db 的 meta.day_cap，未设置时用 CONFIG['day_cap'] 作为默认值。
# 每轮实时读取，故看板改动下一轮即生效（任务计划每轮独立进程，--loop 模式也逐轮重读）。
DAY_CAP_MIN, DAY_CAP_MAX = 500, 100000

# 余额查看：共享钱包余额只能在「投放管理页」右上角看到，故采集必须进入该页面。
# 默认账户可用 CLI 覆盖：python auto_baodi.py --wallet <账户ID>
WALLET_ACCOUNT_ID = '900000099'

# 钱包页 + 备款户余额页的采集频率（2026-11-20 降低流量）：每 N 轮采一次，首次为当日第 1 轮。
# 两个页面合计单轮约 20MB，每 6 轮采一次可省下约 5/6 的这部分流量。
WALLET_ROUND_EVERY = 6

# 自动转账 Phase 1（2026-11-25；2026-12-07 简化为仅 09:00 第一批）：
# 只生成候选并写台账，不提交。关闭此项即可完全停止自动转账 dry-run。
AUTO_TRANSFER_DRY_RUN = False

# 自动转账 Phase 2（2026-11-25；2026-12-07 开启实装）：
# 真实提交 09:00 第一批，每个命中账户 5,000；dry-run 不再运行。
# 真实执行不可自动重试；改回 False 即可停止真实提交。
AUTO_TRANSFER_EXECUTE = True

# 备款户余额（2026-11-02）：在「财务 → 余额明细」页按账户ID查询「总可用余额」。
# 每项 (账户ID, 看板短标签)；可用 --fund 覆盖。
FUND_ACCOUNTS = [
    ('900000002', '预付'),
    ('900000001', '广告金'),
]


def day_cap():
    """当前生效的单账户当日保底上限（int）。损坏/越界的 meta 值直接回落默认值。"""
    from baodi import store
    raw = store.get_meta('day_cap')
    try:
        v = int(float(raw)) if raw not in (None, '') else None
    except Exception:
        v = None
    if v is None or v < DAY_CAP_MIN or v > DAY_CAP_MAX:
        return int(CONFIG['day_cap'])
    return v


ANALYSIS_URL = 'https://agent.e.kuaishou.com/data-analysis/account-analysis?__staffId__=1000000001'
SKIP_URL = 'https://agent.e.kuaishou.com/rest/ad/login/skip?identityType=AGENT&locationUrl=https%3A%2F%2Fagent.e.kuaishou.com%2F'
GUARANTEED_URL = 'https://ad.e.kuaishou.com/tool/ramp-up/guaranteed-consumption?__accountId__={}'
TASK_NAME = 'KuaishouBaodi'
NIGHT_TASK = 'KuaishouBaodiNight'   # 旧版独立夜窗任务（已合并，仅安装时清理）

PIN_TARGETS = {}         # --set 账户ID=金额：强制指定账号的写入金额（可选）

CREATE_NO_WINDOW = 0x08000000   # 子进程不创建控制台窗口（pythonw 下避免闪 PowerShell 黑框）
