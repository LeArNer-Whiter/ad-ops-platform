# -*- coding: utf-8 -*-
"""看板数据聚合（只读 baodi.db / 模型状态 / 计划任务状态）。"""
import datetime
import os
import re
import sqlite3
import subprocess
import threading
import time

from core import paths
from baodi import model as baodi_model
from baodi import guard as roi_guard
from baodi import store
from baodi import config, wallet_alert

TASK_NAME = config.TASK_NAME
CREATE_NO_WINDOW = config.CREATE_NO_WINDOW
ROI_MIN = config.CONFIG.get('roi_min', 0.80)
ROI_MIN_INC = config.CONFIG.get('roi_min_inc', 0.80)
WINDOW_TEXT = '夜窗 00:30~08:30 / 日窗 09:00~%02d:00 · 检测 %d 分钟' % (
    config.CONFIG.get('window_end', 23), config.CONFIG.get('check_minutes', 10))
STRATEGY_LABELS = {'conservative': '保守', 'neutral': '中性', 'aggressive': '激进'}
STRATEGY_ORDER = ['conservative', 'neutral', 'aggressive']


def parse_ledger():
    """返回 (ops, rounds)，均为升序；键名与看板 JS 契约保持一致（见 store.all_ops/all_rounds）。

    夜窗桥接行（op_type 含「夜窗」）只在夜窗分区展示，不进日窗操作明细。"""
    ops = [o for o in store.all_ops() if '夜窗' not in (o.get('type') or '')]
    return ops, store.all_rounds()


def _ro_baodi():
    """只读打开 baodi.db（带忙等待超时），避免看板轮询与保底写入锁冲突。"""
    db_file = paths.DB_FILE
    if not os.path.isfile(db_file):
        return None
    try:
        con = sqlite3.connect('file:%s?mode=ro' % db_file.replace('\\', '/'),
                              uri=True, timeout=10.0)
        con.execute('PRAGMA busy_timeout=5000')
        con.row_factory = sqlite3.Row
        return con
    except Exception:
        return None


def _row_to_op(r):
    t = None
    try:
        t = datetime.datetime.strptime(r['t'], '%Y-%m-%d %H:%M')
    except Exception:
        pass
    return {
        'seq': r['seq'], 'time': r['t'], 't': t, 'type': r['op_type'],
        'name': r['name'], 'acc_id': r['acc_id'], 'product': r['product'],
        'spend': r['spend'], 'roi': r['roi'], 'amount_raw': r['amount_raw'],
        'amount': r['amount'], 'result': r['result'], 'note': r['result'],
    }


def _recent_ledger(today, days=14, min_ops=80, max_rounds=60):
    """按自然日边界只读查询近期台账，避免多人轮询触发 ops/rounds 全表扫描。

    返回 (ops, rounds, today_rounds)；按自然日完整切分，保证 derive() 口径与全表完全一致。
    若库未初始化或异常，自动回退 parse_ledger()。"""
    con = _ro_baodi()
    if con is None:
        ops, rounds = parse_ledger()
        today_rounds = max([r['no'] for r in rounds if r.get('d') == today] or [0])
        return ops, rounds, today_rounds
    try:
        today_dt = datetime.datetime.strptime(today, '%Y-%m-%d').date()
        cutoff = (today_dt - datetime.timedelta(days=max(1, days) - 1)).strftime('%Y-%m-%d')
        rows = con.execute(
            "SELECT * FROM ops WHERE t >= ? AND (op_type IS NULL OR op_type NOT LIKE '%夜窗%') "
            "ORDER BY seq",
            (cutoff,),
        ).fetchall()
        if len(rows) < min_ops:
            floor_row = con.execute(
                "SELECT t FROM ops WHERE (op_type IS NULL OR op_type NOT LIKE '%夜窗%') "
                "ORDER BY seq DESC LIMIT 1 OFFSET ?",
                (max(0, min_ops - 1),),
            ).fetchone()
            if floor_row and floor_row['t']:
                d_floor = str(floor_row['t'])[:10]
                rows = con.execute(
                    "SELECT * FROM ops WHERE t >= ? AND (op_type IS NULL OR op_type NOT LIKE '%夜窗%') "
                    "ORDER BY seq",
                    (d_floor,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM ops WHERE (op_type IS NULL OR op_type NOT LIKE '%夜窗%') "
                    "ORDER BY seq"
                ).fetchall()
        ops = [_row_to_op(r) for r in rows]

        r_rows = con.execute(
            "SELECT d, no, t, hits, actions, note FROM rounds "
            "ORDER BY d DESC, no DESC LIMIT ?",
            (max_rounds,),
        ).fetchall()
        rounds = [{'d': r['d'], 'no': r['no'], 'time': r['t'], 'hits': r['hits'],
                   'actions': r['actions'], 'note': r['note']}
                  for r in reversed(r_rows)]
        tr = con.execute("SELECT MAX(no) AS m FROM rounds WHERE d=?", (today,)).fetchone()
        today_rounds = (tr['m'] or 0) if tr else 0
        return ops, rounds, today_rounds
    except Exception:
        ops, rounds = parse_ledger()
        today_rounds = max([r['no'] for r in rounds if r.get('d') == today] or [0])
        return ops, rounds, today_rounds
    finally:
        con.close()


def _fill_missing_names(name_by_id, acc_ids):
    """对速度表中未命中近期窗口的账号，走 idx_ops_acc 索引补全最新账号名。"""
    missing = [str(a) for a in acc_ids if a and str(a) not in name_by_id]
    if not missing:
        return
    con = _ro_baodi()
    if con is None:
        return
    try:
        for acc_id in missing:
            row = con.execute(
                "SELECT name FROM ops WHERE acc_id=? AND name IS NOT NULL AND name != '' "
                "ORDER BY seq DESC LIMIT 1",
                (acc_id,),
            ).fetchone()
            if row and row['name']:
                name_by_id[acc_id] = row['name']
    except Exception:
        pass
    finally:
        con.close()


# ---------------- 派生字段 ----------------

_INTENDED_RE = re.compile(r'\[目标(\d+)')


def derive(ops):
    """派生「同一账号、同一天」的上一条基准：间隔与调整幅度只在当日窗口内有意义。

    另派生 day_seq：「操作明细」展示用的按日序号，每个自然日从 1 重新开始。
    DB 里的 seq 仍是全局唯一主键，日志里的「台账seq=」不受影响。
    明确未写入的失败行（unwritten=True）不更新当日基准 last_amt / last_t，
    避免像 2026-12-14 #33→#34 那样把未落库的页面旧值污染成下一条的「原值」。"""
    last_t = {}
    last_amt = {}
    day_no = {}
    for op in ops:
        t = op['t']
        key = (op['acc_id'], t.date() if t else None)

        d = t.strftime('%Y-%m-%d') if t else (op['time'] or '')[:10]
        day_no[d] = day_no.get(d, 0) + 1
        op['day_seq'] = day_no[d]

        is_mark = (op['type'] or '').startswith('标记')
        is_unwritten = (not is_mark) and store.is_unwritten_fail(op.get('result'))
        op['unwritten'] = is_unwritten
        m_tgt = _INTENDED_RE.search(op.get('result') or '')
        op['intended_target'] = int(m_tgt.group(1)) if m_tgt else None

        gap = None
        if t and last_t.get(key):
            gap = round((t - last_t[key]).total_seconds() / 60, 1)
        op['gap_min'] = gap

        if is_mark:
            op['prev_amt'] = None
            op['delta'] = None
        elif is_unwritten:
            op['prev_amt'] = last_amt.get(key)
            op['delta'] = None
        else:
            pa = last_amt.get(key)
            op['prev_amt'] = pa
            if op['amount'] is not None:
                op['delta'] = (op['amount'] - pa) if pa is not None else op['amount']
                last_amt[key] = op['amount']
            else:
                op['delta'] = None

        if t and not is_unwritten:
            last_t[key] = t

        note = op['note'] or ''
        m = re.search(r'门槛(\d+)', note)
        op['gate'] = int(m.group(1)) if m else None
        m = re.search(r'ΔB=(-?\d+)', note)
        op['model_delta'] = int(m.group(1)) if m else None
    return ops


# ---------------- 模型 / 日志 / 任务 ----------------

def model_info():
    try:
        st = store.get_model_state() or {}
        return {
            'train_n': st.get('train_n'),
            'pending': len(st.get('pending') or []),
            'updated_at': st.get('updated_at'),
            # 双窗速度 + 反馈学习权重
            'w_short': st.get('w_short'),
            'vel_err': st.get('vel_err') or {},
            'last_vel': st.get('last_vel') or {},
            'samples': {k: len(v or []) for k, v in (st.get('samples') or {}).items()},
            # 连续达标次数（2026-10-14）：产品 -> 次数，配合 cap_mul 展示「越稳越激进」
            'pass_streak': st.get('pass_streak') or {},
            # ROI 兜底（2026-10-21）：增幅后 3h 内 ROI<0.73 → 删保底，回 0.80 按 b1 重开
            'roi_guard': st.get('roi_guard') or {},
        }
    except Exception:
        return {}


def strategy_params():
    """当前生效策略的关键参数：实时读取 meta.strategy 对应的预设（切换策略后无需重启看板即同步）。"""
    try:
        cur_name = config.get_active_strategy_name()
        key, p = baodi_model.params.get_strategy_preset(cur_name)
        return {
            'key': key,
            'name': STRATEGY_LABELS.get(key, key),
            'step_ratio_cap': p['step_ratio_cap'],
            'step_abs_floor': p['step_abs_floor'],
            'cap_mul_min': p['cap_mul_min'],
            'cap_mul_max': p['cap_mul_max'],
            'cap_mul_up': p['cap_mul_up'],
            'cap_mul_down': p['cap_mul_down'],
            'streak_up_max': baodi_model.STREAK_UP_MAX,
            'roi_bonus_max': p['roi_bonus_max'],
            'roi_cap_factor_max': p['roi_cap_factor_max'],
            'roi_bonus_deadzone': p['roi_bonus_deadzone'],
            'roi_bonus_full_margin': p['roi_bonus_full_margin'],
            'gate_floor': p['gate_floor'],
            'gate_ceil': p['gate_ceil'],
            'cands_max': max(p['cands']),
        }
    except Exception:
        return {}


def product_params(pass_streak=None):
    """产品级步长参数（2026-10-14 新增展示）：cap_mul + 连续达标次数。

    cap_mul 存 baodi.db.model_params(scope='product', param='cap_mul')；连续达标次数存
    model_state.pass_streak。二者共同决定单次步长上限 cap = mul_eff × STEP_RATIO_CAP × 基数
    （mul_eff 还会按「人工改动」参考值加权，见 baodi_model.suggest）。按 cap_mul 降序排列。
    cap_1k / cap_3k 为按「当前策略比例 × 本产品系数」估算的单次上限（不含人工参考），仅作直观示例。
    """
    try:
        rows = store.all_params('product')
    except Exception:
        return []
    if pass_streak is None:
        streak = (store.get_model_state() or {}).get('pass_streak') or {}
    else:
        streak = pass_streak or {}
    ratio = float(getattr(baodi_model, 'STEP_RATIO_CAP', 0.5))
    floor = float(getattr(baodi_model, 'STEP_ABS_FLOOR', 200))

    def _smp(mul, base):
        return int(max(floor, mul * ratio * base))

    out = []
    for r in rows:
        if r.get('param') != 'cap_mul':
            continue
        key = r.get('skey') or ''
        mul = float(r.get('value') or 0)
        out.append({
            'product': key or '(空)',
            'cap_mul': r.get('value'),
            'streak': streak.get(key, 0),
            'cap_1k': _smp(mul, 1000),
            'cap_3k': _smp(mul, 3000),
            'note': r.get('note') or '',
            'updated_at': r.get('updated_at') or '',
        })
    out.sort(key=lambda x: (x['cap_mul'] is None, -(float(x['cap_mul'] or 0))))
    return out


def log_tail(n=60):
    """最近 n 行日志，格式 '[ts] msg'，升序（旧→新）。"""
    return store.log_tail(n)


_task_cache = {'at': 0.0, 'val': {}}
_data_lock = threading.Lock()
_data_cache = {'at': 0.0, 'val': None}
DATA_CACHE_TTL = 5.0


def invalidate_cache():
    """写操作后主动失效看板聚合缓存，确保下次读取立刻看到最新状态。"""
    with _data_lock:
        _data_cache['at'] = 0.0
        _data_cache['val'] = None


def task_info():
    now = time.time()
    if now - _task_cache['at'] < 20:
        return _task_cache['val']
    val = {}
    try:
        p = subprocess.run(['schtasks', '/query', '/tn', TASK_NAME, '/v', '/fo', 'LIST'],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
        txt = p.stdout.decode('gbk', 'replace')
        # 中文系统返回中文标签，英文系统返回英文标签，两种都尝试
        labels = {
            'Status': ('状态', '模式', 'Status'),
            'Scheduled Task State': ('计划任务状态', 'Scheduled Task State'),
            'Next Run Time': ('下次运行时间', 'Next Run Time'),
            'Last Run Time': ('上次运行时间', 'Last Run Time'),
            'Last Result': ('上次结果', 'Last Result'),
            'Task To Run': ('要运行的任务', 'Task To Run'),
        }
        for out_key, names in labels.items():
            for name in names:
                m = re.search(r'^%s[:：]\s*(.+)$' % re.escape(name), txt, re.M)
                if m:
                    val[out_key] = m.group(1).strip()
                    break
    except Exception as e:
        val['error'] = repr(e)
    _task_cache['at'] = now
    _task_cache['val'] = val
    return val


def task_set_state(enable):
    """启用/禁用 Windows 任务计划 KuaishouBaodi，返回 (ok, message)。"""
    flag = '/enable' if enable else '/disable'
    try:
        p = subprocess.run(['schtasks', '/change', '/tn', TASK_NAME, flag],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        return False, '执行 schtasks 失败：%r' % e
    _task_cache['at'] = 0.0        # 立即失效缓存，让看板马上反映新状态
    invalidate_cache()
    out = (p.stdout or b'').decode('gbk', 'replace').strip()
    err = (p.stderr or b'').decode('gbk', 'replace').strip()
    return p.returncode == 0, (out or err or ('exit=%d' % p.returncode))


def _build_data_uncached():
    today = datetime.date.today().strftime('%Y-%m-%d')
    ops, rounds, today_rounds = _recent_ledger(today)
    derive(ops)
    ops_rev = list(reversed(ops))
    rounds_rev = list(reversed(rounds))
    mdl = model_info()

    # 双窗速度表：账号名从台账取（最新一条有名字的记录）；融合 v 用当时记录的 w
    name_by_id = {}
    for op in ops:
        if op['acc_id']:
            name_by_id[op['acc_id']] = op['name']
    last_vel = mdl.get('last_vel') or {}
    _fill_missing_names(name_by_id, last_vel.keys())
    sample_cnt = mdl.get('samples') or {}
    vel_rows = []
    for acc_id, lv in last_vel.items():
        vs, vl = lv.get('short'), lv.get('long')
        w = lv.get('w')
        w = 0.5 if w is None else w
        if vs is None:
            fused = vl
        elif vl is None:
            fused = vs
        else:
            fused = w * vs + (1.0 - w) * vl
        # 与 baodi_model.velocity_windows 口径一致：负速度（跨天/汇总清零）按 0 展示
        vs = None if vs is None else max(0.0, vs)
        vl = None if vl is None else max(0.0, vl)
        fused = None if fused is None else max(0.0, fused)
        vel_rows.append({
            'acc_id': acc_id,
            'name': name_by_id.get(acc_id, ''),
            'v_short': vs, 'v_long': vl, 'v': fused, 'w': w,
            'samples': sample_cnt.get(acc_id),
            't': lv.get('t'),
        })
    vel_rows.sort(key=lambda r: r['t'] or '', reverse=True)

    # 今日累计（顶部概览条用）：当天自然日内的操作条数与已执行轮次数
    today_ops = sum(1 for op in ops if (op['time'] or '').startswith(today))

    gcfg = roi_guard.load_cfg()
    # 备款户余额（余额明细页「总可用余额」）：按 config.FUND_ACCOUNTS 逐个取最新快照
    fmap = {}
    try:
        fmap = store.latest_fund_map([a for a, _ in config.FUND_ACCOUNTS])
    except Exception:
        fmap = {}
    fund_items, fund_total, fund_t = [], 0.0, ''
    for acc, label in config.FUND_ACCOUNTS:
        r0 = fmap.get(str(acc)) or {}
        v = r0.get('total_avail')
        fund_items.append({
            'acc_id': str(acc), 'label': label,
            'name': r0.get('name') or '', 'product': r0.get('product') or '',
            'total_avail': v, 'raw': r0.get('total_avail_raw') or '',
            'status': r0.get('status') or 'none',
            'message': r0.get('message') or '',
            't': r0.get('t') or '', 'source': r0.get('source') or '',
        })
        if v is not None:
            fund_total += float(v)
            fund_t = max(fund_t, r0.get('t') or '')
    wal = store.latest_wallet() or {
        'acc_id': config.WALLET_ACCOUNT_ID,
        'shared_wallet': None, 'shared_wallet_raw': '',
        'status': 'none', 'message': '尚未采集', 't': '', 'source': '',
    }
    return {
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'today': {'day': today, 'ops': today_ops, 'rounds': today_rounds},
        'roi_min': ROI_MIN,
        'roi_min_inc': ROI_MIN_INC,
        'window_text': WINDOW_TEXT,
        'strategy': store.get_meta('strategy') or config.CONFIG.get('strategy', 'neutral'),
        'strategy_params': strategy_params(),
        'guard_cfg': dict(gcfg, desc=roi_guard.describe(gcfg)),
        'day_cap': config.day_cap(),
        'day_cap_default': int(config.CONFIG.get('day_cap') or 0),
        'guard_watch': store.watch_rows(today),
        'wallet': wal,
        'wallet_alert': wallet_alert.status(),
        'fund': {'items': fund_items,
                 'total': round(fund_total, 3) if fund_t else None,
                 't': fund_t},
        'model': mdl,
        'velocity': vel_rows,
        'params': product_params(mdl.get('pass_streak') or {}),
        'task': task_info(),
        'log': list(reversed(log_tail(60))),
        'ops': [{k: v for k, v in op.items() if k != 't'} for op in ops_rev[:80]],
        'rounds': rounds_rev[:40],
        'latest_round': rounds_rev[0] if rounds_rev else None,
        'latest_op': ({k: v for k, v in ops_rev[0].items() if k != 't'}
                      if ops_rev else None),
    }


def build_data(use_cache=True):
    """看板聚合数据，默认 5 秒进程内共享缓存（带锁防击穿）；返回浅拷贝避免调用方污染缓存。"""
    with _data_lock:
        now = time.time()
        if use_cache and _data_cache['val'] is not None and (now - _data_cache['at'] < DATA_CACHE_TTL):
            return dict(_data_cache['val'])
        val = _build_data_uncached()
        _data_cache['val'] = val
        _data_cache['at'] = time.time()
        return dict(val)

