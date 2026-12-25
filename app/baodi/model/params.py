# -*- coding: utf-8 -*-
"""模型超参、分桶先验与增幅策略预设（单一数据源）。

注意：apply_strategy() 在此模块内改写下列常量；其他模块必须用 `params.XXX` 动态读取，
不能 `from .params import XXX`（否则切换策略后读到旧快照）。
"""
from baodi import guard as roi_guard

# ---------------- 可调超参 ----------------
CANDIDATES = [0, 100, 200, 300, 500, 800, 1200, 2000, 3500, 5000]   # 候选增幅动作 ΔB（0=维持不加）；小步长+较大步长混合，实际选谁由分桶反馈学习决定
# ---- 小步长约束（2026-09-28 用户要求）----
# 增幅步长必须与「当前保底基数」挂钩：从最低基数(500)起步时只允许小步推进，
# 避免 500→1300(+800) 这类相对基数过大的跳跃把 ROI 一次性压破（2026-09-28 #142: ROI 0.756→0.55）。
# 规则：单次 ΔB 上限 = max(STEP_ABS_FLOOR, STEP_RATIO_CAP × 当前基数)，随基数增长逐步放宽。
STEP_RATIO_CAP = 0.5    # 单次增幅不超过当前基数的 50%（2026-10-14 用户要求由 40% 放宽；ROI 长期达标允许更激进：500→250，1500→750，3000→1500）
STEP_ABS_FLOOR = 200    # 步长上限的最小值（基数很小时仍允许 +200）
# ---- 步长上限的 ROI 自适应系数（2026-10-01 用户要求；按产品独立）----
# 在 STEP_RATIO_CAP 之上叠加一个「按产品」的系数 cap_mul：cap = max(200, cap_mul × STEP_RATIO_CAP × 当前基数)。
# ROI 破线（< roi_min）→ 收紧（步长过大）；ROI 达标 → 放宽；连续达标记额外加成（2026-10-14 用户要求）。
# 存于 baodi.db.model_params(scope='product', param='cap_mul')。
CAP_MUL_MIN, CAP_MUL_MAX = 0.6, 1.6    # 系数上下限（2026-10-14 上限由 1.4 放宽到 1.6）
CAP_MUL_UP = 1.04                       # 达标时每个反馈样本的放宽倍率（2026-10-14 由 1.02 提高，对冲「惩罚强于奖励」）
CAP_MUL_DOWN = 0.85                     # 破线时每个反馈样本的收紧倍率（快）
CAP_MUL_INIT = 1.0                      # 系数初值（未学习过的产品）
# ---- 连续达标加成（2026-10-14 用户要求）----
# 同产品「连续达标」次数越多，放宽越快：up = CAP_MUL_UP + min(STREAK_UP_MAX, (streak-1)×STREAK_UP_STEP)。
# 破线即清零 streak。这样长期 ROI 达标的账号能逐步获得更大的步长上限（更激进）。
STREAK_UP_STEP = 0.01                   # 每多一次连续达标，放宽倍率额外 +0.01
STREAK_UP_MAX = 0.06                    # 连续达标加成上限（最多把放宽倍率抬到 CAP_MUL_UP+0.06）
# ---- 「维持」候选探索项修正（2026-10-14 用户要求）----
# ΔB=0 从不产生反馈、从不被训练，其 UCB 随 train_n 单调增大 → 模型越训练越倾向「维持」。
# 给维持项按训练量做衰减，避免其探索奖励无限膨胀（修复模型固化）。
MAINTAIN_UCB_DECAY_DEN = 800.0          # train_n 达到该值时衰减到下限（2026-10-21 由 2000 收紧）
MAINTAIN_UCB_DECAY_MIN = 0.15           # 维持项 UCB 的衰减下限（2026-10-21 由 0.3 收紧）
# ---- 人工改动参考值（2026-10-14 用户要求）----
# 读取操作明细中「标记（人工改动）」记录里人工填入的预算金额，作为人工参考值：人工值高于当前
# 基准则放宽该账号本轮的步长上限系数（向人工靠拢、更激进）；低于基准则相应收紧。
# mul_eff = clip(mul × (1 + K×(h/B − 1)), CAP_MUL_MIN, CAP_MUL_MAX)
HUMAN_REF_MUL_K = 0.5                   # 人工参考偏离的折半系数（避免单条人工记录过度放大/收缩）
# ---- 账号级 ROI 余量加成（2026-11-04 用户要求）----
# 同一速度/时段下，ROI 余量大的账号应比贴近增幅线的账号更敢加；余量按连续值换算，
# 避免硬切档。t = clip((余量-DEADZONE)/(FULL_MARGIN-DEADZONE), 0, 1)
# 仅对非零候选加分（ΔB=0 不加），并同步温和放宽步长上限；止损封顶/日上限仍优先。
# 高余量时同时衰减「全局回归」的 ΔB 惩罚：回归是跨账号共享的，容易把好账号压成维持。
ROI_BONUS_DEADZONE = 0.02               # ROI 余量低于该值不加成（0.82 以下保持原保守行为）
ROI_BONUS_FULL_MARGIN = 0.12            # 余量达到 0.12（ROI 0.92）时加成拉满
ROI_BONUS_MAX = 0.28                    # 非零候选的最大加分（中性档；激进档更高）
ROI_CAP_FACTOR_MAX = 1.10               # 步长上限的最大放宽倍数（中性档；激进档更高）
ROI_REG_DAMP_MAX = 0.60                 # 高余量时对全局回归项的衰减比例（0.6=保留40%），避免共享回归压制好账号
ROI_BONUS_RESTORE_COOLDOWN_MIN = 60     # 兜底恢复后冷却分钟数，期间不给 ROI 余量加成
TIME_BUCKETS = [(9, 12, 'morning'), (12, 15, 'noon'), (15, 19, 'afternoon'), (19, 24, 'evening')]
TMUL = {'morning': 0.85, 'noon': 1.00, 'afternoon': 1.20, 'evening': 1.30}   # 时段系数
VBASE = {'stall': 600, 'low': 800, 'mid': 1300, 'high': 1800, 'veryhigh': 2300}  # 各速度档先验中位
# 展示用中文标签（2026-10-01 用户要求看板/日志用中文）：内部键仍保持英文，避免已学习分桶 keys 失效
VB_LABEL = {'stall': '停滞', 'low': '低', 'mid': '中', 'high': '高', 'veryhigh': '很高'}
TB_LABEL = {'morning': '上午', 'noon': '午间', 'afternoon': '下午', 'evening': '晚间'}
STALL_MIN = 120          # 停滞 ≥2h 视为「极端加码」场景
STALL_PRIOR = 4000       # 停滞场景先验中位
C_UCB = 0.35             # UCB 探索系数
REG_LR = 0.05            # 回归学习率
REG_WEIGHT = 0.6         # 回归分数在决策中的权重
# 回归「相对化」幅度（2026-10-23 用户要求）：候选评分先把 reg 减去本轮候选均值、按离散度归一到
# z 分数（再夹到 ±1），最后乘 REG_REL_SCALE × REG_WEIGHT。这样回归只表达「候选之间谁更好」，
# 单侧最大影响 ±0.15，只能打平/微调分桶结论，不再用原始 reward 单位（±1.8）系统性压制大步长。
# 起因：ΔB 权重被学成 -0.798，实测把 ΔB=800 对 ΔB=0 的优势从 +0.40 压到 +0.03。
REG_REL_SCALE = 0.25
# 回归数值稳定（2026-10-21）：reward 实际区间只有 [-3, 2]，SGD 无正则时会发散，
# 实测权重涨到 ±1200、单次预测 +1905，0.6×reg 直接吞掉分桶/探索（±0.3），
# 且「操作后基数」系数为负 → 模型恒定倾向「维持」。故裁剪预测与权重。
REG_CLIP = (-3.0, 2.0)   # 回归预测裁剪到 reward 实际区间
REG_W_CLAMP = 20.0       # 单个回归权重/偏置的绝对值上限
SHRINK = 3.0             # 分桶均值向先验收缩的强度
MIN_FEEDBACK_MIN = 30    # 反馈解算的最小间隔（分钟），过短不判定（2026-09-28 用户要求由 5 延长到 30）
PENDING_EXPIRE_H = 6     # pending 超过该小时数未回收则丢弃（不训练）
# ---- ROI 兜底（2026-10-21 用户新增；2026-10-22 参数与状态机迁至 roi_guard.py）----
# 增幅写入后 3 小时内，若该账号累计 ROI 跌破 0.73（单轮即触发，不要求连续），
# 判定「增幅过大」→ 删除保底；之后每轮观察，ROI 回到 0.80 即按「增幅后基数」重开。
# 触发即按 -3.0 反馈给模型（并收紧产品系数 + 预算区间封顶），对应 pending 同时被消费，避免双罚。
# 以下常量仅为默认值（运行时以 roi_guard 的配置为准，看板可调触发窗口/恢复金额）。
ROI_GUARD_TRIGGER = roi_guard.DEFAULTS['trigger']
ROI_GUARD_RECOVER = roi_guard.DEFAULTS['recover']
ROI_GUARD_MAX_DELETE_TRIES = roi_guard.DEFAULTS['max_tries']
ROI_GUARD_MAX_CYCLES = roi_guard.DEFAULTS['max_cycles']
ROI_GUARD_WIN_START = roi_guard.DEFAULTS['win_start_min']
ROI_GUARD_WIN_END = roi_guard.DEFAULTS['win_end_min']
VEL_MIN_DT_H = 0.05      # 计算速度的最小时间差（小时）

# ---------------- 双窗速度 + 反馈学习权重（2026-09-28 用户要求）----------------
# 用户质疑：单靠一次 ~10 分钟的增量线性外推到「元/小时」，短窗噪声大且窗口不固定。
# 改为同时维护两个固定窗口的消耗速度：
#   v_short = 近 VEL_SHORT_MIN 分钟的平均速度（灵敏、噪声大）
#   v_long  = 近 VEL_LONG_MIN  分钟的平均速度（平滑、滞后）
# 融合 v_use = w*v_short + (1-w)*v_long，w 由反馈逆误差自适应：谁对下一段真实增速预测得准，谁权重高。
VEL_SHORT_MIN = 10.0     # 短窗长度（分钟）
VEL_LONG_MIN = 60.0      # 长窗长度（分钟）
SAMPLE_RETAIN_H = 6      # 滚动观测样本保留时长（小时）
W_INIT = 0.5             # 融合权重初值（短窗占比）
W_MIN, W_MAX = 0.1, 0.9  # 权重上下限，避免完全丢弃某一窗口
W_ALPHA = 0.3            # 速度预测误差 EWMA 平滑系数

FEAT_SCALE = [1000.0, 300.0, 300.0, 5000.0, 500.0, 6.0, 0.5]   # dv, v_short, v_long, B, S, hour-12, roi

# ---- ROI 是「最终判据」（2026-09-28 用户明确要求）----
# 所有「预算增幅」与「消耗速度」都只是过程量，胜负只由「回收后端当日 ROI 是否 ≥ roi_min」终判：
# ROI 破线 → 一律判负，且惩罚值严格低于「任何达标情形奖励的下界」，确保速度收益永远无法补偿。
REWARD_SPEED_CLIP = (-1.0, 2.0)   # 仅达标情形：速度提升奖励裁剪区间
REWARD_SIZE_PENALTY = 0.3         # 仅达标情形：大额承诺轻度惩罚系数
REWARD_PASS_FLOOR = REWARD_SPEED_CLIP[0] - REWARD_SIZE_PENALTY   # 达标奖励下界 = -1.3
REWARD_ROI_PENALTY = REWARD_PASS_FLOOR - 1.7                     # 破线判负 = -3.0（严格占优，速度不可补偿）
STATE_VERSION = 3   # v3：ROI 终判线 0.75→0.78（奖励/verdict 口径变更，旧 bucket_stats 按新线重放）
                    # v2：新增滚动观测样本 + 双窗速度 + 反馈学习融合权重 w_short

# ---------------- 自适应双间隔（2026-09-28 用户要求）----------------
# 操作间隔 gate：两次「增幅」之间的最短等待；最低 10 分钟，步长/速度上来后自适应延长（最长 30）。
# 观察间隔 check：脚本多久去平台读一次数（检测频率）；步长越大盯得越紧。
BASE_GATE_MIN = 15.0      # 操作间隔基线（2026-10-01 用户要求：最低 10 分钟；基数取 15 使上限 30 可达）
BASE_CHECK_MIN = 15.0     # 观察间隔基线（中性档；仅用于日志提示）
GATE_FLOOR, GATE_CEIL = 10.0, 30.0     # 操作间隔上下限：最低 10 分钟，随步长/速度自适应延长至 30
CHECK_FLOOR, CHECK_CEIL = 10.0, 30.0   # 观察间隔上下限（下限需 ≥ 调度器检测频率）
MARK_GATE_MIN = 10.0      # 标记（人工改动）后首次门槛（最低 10 分钟）
MATURE_SAMPLES = 40       # 训练样本达到该量视为「成熟」，成熟后观察不再额外加密
NEUTRAL_STEP = 500.0      # 中性步长基准（ΔB）
NEUTRAL_SPEED = 500.0     # 中性速度基准（元/小时）


# ---------------- 增幅策略预设（2026-10-01 用户要求：保守 / 激进 两套；全局切换）----------------
# 自适应机制（cap_mul 按产品 ROI 学习 / 步长→间隔联动 / ROI 终判 / 止损封顶）**全部保留**，
# 预设只调整「基准强弱」——即下列常量的起点。切换：auto_baodi.py 的 CONFIG['strategy']，
# 启动时由 apply_strategy() 覆盖模块常量。
#   neutral（中性）    = 2026-10-01 前线上行为，默认值
#   conservative（保守）= 小步慢走、长观察：单次比例 0.25，间隔基线 20
#   aggressive（激进） = 大步快走、短观察：单次比例 0.6，间隔基线 10（2026-10-01 用户要求再激进一档）
PRESETS = {
    'neutral': dict(
        step_ratio_cap=0.5, step_abs_floor=200,
        cands=[0, 100, 200, 300, 500, 800, 1200, 2000, 3500, 5000],
        cap_mul_min=0.6, cap_mul_max=1.6, cap_mul_up=1.04, cap_mul_down=0.85, cap_mul_init=1.0,
        base_gate_min=10.0, gate_floor=10.0, gate_ceil=20.0,
        roi_bonus_max=0.28, roi_cap_factor_max=1.10, roi_reg_damp_max=0.60,
        roi_bonus_deadzone=0.02, roi_bonus_full_margin=0.12,
    ),
    'conservative': dict(
        step_ratio_cap=0.3, step_abs_floor=200,
        cands=[0, 100, 200, 300, 500, 800, 1200, 2000],
        cap_mul_min=0.5, cap_mul_max=1.3, cap_mul_up=1.03, cap_mul_down=0.80, cap_mul_init=0.9,
        base_gate_min=15.0, gate_floor=10.0, gate_ceil=30.0,
        roi_bonus_max=0.15, roi_cap_factor_max=1.05, roi_reg_damp_max=0.40,
        roi_bonus_deadzone=0.02, roi_bonus_full_margin=0.14,
    ),
    'aggressive': dict(
        step_ratio_cap=0.65, step_abs_floor=400,
        cands=[0, 300, 500, 800, 1200, 2000, 3500, 5000, 8000],
        cap_mul_min=0.8, cap_mul_max=1.9, cap_mul_up=1.07, cap_mul_down=0.90, cap_mul_init=1.2,
        base_gate_min=10.0, gate_floor=10.0, gate_ceil=15.0,
        roi_bonus_max=0.40, roi_cap_factor_max=1.15, roi_reg_damp_max=0.80,
        roi_bonus_deadzone=0.02, roi_bonus_full_margin=0.12,
    ),
}
ACTIVE_STRATEGY = 'neutral'


def get_strategy_preset(name):
    """纯只读获取策略预设 (resolved_name, preset_dict)，不修改任何模块全局变量。"""
    key = name if name in PRESETS else 'neutral'
    p = dict(PRESETS[key])
    p['cands'] = list(p['cands'])
    return key, p


def apply_strategy(name):
    """按名称应用增幅策略预设（覆盖模块级常量）。未知名称回退 neutral。返回实际生效名。"""
    global STEP_RATIO_CAP, STEP_ABS_FLOOR, CANDIDATES
    global CAP_MUL_MIN, CAP_MUL_MAX, CAP_MUL_UP, CAP_MUL_DOWN, CAP_MUL_INIT
    global BASE_GATE_MIN, GATE_FLOOR, GATE_CEIL, ACTIVE_STRATEGY
    global ROI_BONUS_MAX, ROI_CAP_FACTOR_MAX, ROI_BONUS_DEADZONE, ROI_BONUS_FULL_MARGIN
    global ROI_REG_DAMP_MAX
    if name not in PRESETS:
        name = 'neutral'
    p = PRESETS[name]
    STEP_RATIO_CAP = p['step_ratio_cap']
    STEP_ABS_FLOOR = p['step_abs_floor']
    CANDIDATES = list(p['cands'])
    CAP_MUL_MIN, CAP_MUL_MAX = p['cap_mul_min'], p['cap_mul_max']
    CAP_MUL_UP, CAP_MUL_DOWN, CAP_MUL_INIT = p['cap_mul_up'], p['cap_mul_down'], p['cap_mul_init']
    BASE_GATE_MIN, GATE_FLOOR, GATE_CEIL = p['base_gate_min'], p['gate_floor'], p['gate_ceil']
    ROI_BONUS_MAX = p['roi_bonus_max']
    ROI_CAP_FACTOR_MAX = p['roi_cap_factor_max']
    ROI_BONUS_DEADZONE = p['roi_bonus_deadzone']
    ROI_BONUS_FULL_MARGIN = p['roi_bonus_full_margin']
    ROI_REG_DAMP_MAX = p['roi_reg_damp_max']
    ACTIVE_STRATEGY = name
    return name
