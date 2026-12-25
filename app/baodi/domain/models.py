# -*- coding: utf-8 -*-
"""领域层不可变数据模型（纯标准库 dataclass）。"""
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class FormState:
    """保底页实时表单状态。"""
    amount: Optional[int]
    eff_date: str = ''
    is_single_day: bool = True
    read_only: bool = False

    def is_active_today(self, today):
        return self.amount is not None and self.eff_date == today


@dataclass(frozen=True)
class ProductRule:
    """产品级 ROI 与开启预算规则。"""
    id: int = 0
    name: str = ''
    match_type: str = 'canonical'          # canonical | exact | prefix | contains
    match_pattern: str = ''
    priority: int = 100
    enabled: bool = True
    spend_min: float = 50.0
    roi_min_open: float = 0.80
    roi_open_op: str = '>='                # '>=' | '>'
    roi_min_inc: Optional[float] = None    # None 时复用 roi_min_open
    roi_inc_op: str = '>='
    open_amount: Optional[int] = None      # None 时走 open_tier(spend)
    day_cap_override: Optional[int] = None
    apply_to_night: bool = False
    exclude_from_model: bool = True


@dataclass(frozen=True)
class GuardRule:
    """止损规则（scope='global' 为兜底，'product' 为特殊产品覆盖/仅监控/豁免；None 表示继承兜底）。"""
    id: int = 0
    scope: str = 'global'                  # global | product
    name: str = '兜底止损'
    match_type: str = 'canonical'
    match_pattern: str = ''
    priority: int = 100
    enabled: bool = True
    action_mode: Optional[str] = None      # delete | monitor_only | exempt
    trigger_roi: Optional[float] = None
    recover_roi: Optional[float] = None
    spend_min_for_guard: Optional[float] = None
    win_start_min: Optional[int] = None
    win_end_min: Optional[int] = None
    max_tries: Optional[int] = None
    max_cycles: Optional[int] = None
    restore_mode: Optional[str] = None     # tier | base | none


@dataclass(frozen=True)
class FloorInfo:
    """从平台校验文案或 API 中解析出的下限信息。"""
    floor: float
    mode: str = 'abs'                      # abs | delta
    strict: bool = False                   # True 表示严格大于
    raw_text: str = ''


@dataclass(frozen=True)
class FloorDecision:
    """命中平台动态下限后的处置判定。"""
    action: str                            # 'retry' | 'fail'
    suggested_target: int
    abs_floor: float
    reason: str


@dataclass(frozen=True)
class WriteIntent:
    """声明式手动保底写入意图。"""
    mode: str                              # SET_AT_LEAST | SET_EXACT_IF_MATCH | ADD_DELTA
    value: int
    on_conflict: str = 'abort_and_sync'    # abort_and_sync | skip_if_already_met | reapply_delta
    allow_reopen: bool = False             # 当线上为 None/未开时是否允许按开启写入


@dataclass(frozen=True)
class ConflictOutcome:
    """OCC 写前冲突判定结果。"""
    status: str                            # write | skipped_already_met | conflict_synced | conflict_deleted | invalid
    target: Optional[int] = None
    sync_needed: bool = False
    live_amount: Optional[int] = None
    reason: str = ''


@dataclass(frozen=True)
class GuardDecision:
    """单账户单轮止损状态机判定结果。"""
    action: str                            # skip | warn_delete | delete | restore | rearm_watch
    target_amount: Optional[int] = None
    next_status: Optional[str] = None
    rule_id: int = 0
    rule_scope: str = 'global'
    rule_name: str = ''
    reason: str = ''
