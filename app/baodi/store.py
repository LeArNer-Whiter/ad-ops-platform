# -*- coding: utf-8 -*-
"""快手保底消耗 - 数据存储层（SQLite）

把原先三处「整文件文本读写」的存储统一收口到单个 SQLite 数据库 baodi.db：
  保底消耗操作记录.md  -> 表 ops（操作明细） / rounds（每轮摘要，按自然日编号） / meta（表头、备注）
  auto_baodi.log       -> 表 logs（运行日志）
  model_state.json     -> 表 model_state（在线学习模型状态，单行 JSON）

markdown 台账不再作为主存储，而是每轮由 export_markdown() 从数据库重新导出（报表用途），
可读性/可分享性保留，但不再是数据真相来源。旧文件在首次运行时一次性回填。

用法:
  python -m baodi.store --backfill   首次运行：把旧 md/log/json 回填进 baodi.db
  python -m baodi.store --export     从 baodi.db 重新导出 保底消耗操作记录.md
"""
import os
import re
import sys
import json
import sqlite3
import datetime
from contextlib import contextmanager

from core import paths

# 目录分层（2026-11-02）：代码在 app\，数据库在 data\，日志在 logs\，台账导出在 输出\
BASE = paths.CODE_DIR
DB_FILE = paths.DB_FILE
LEGACY_MD = paths.OUT_MD
LEGACY_LOG = paths.LOG_FILE
LEGACY_STATE = paths.MODEL_STATE

OPS_HEADER = '| 序号 | 操作时间 | 操作类型 | 账号名称 | 账户ID | 产品名称 | 汇总报表日期 | 总花费(元) | 当日ROI | 保底金额(元) | 生效时间 | 生效日期 | 保存结果 |'
OPS_SEP = '|---|---|---|---|---|---|---|---|---|---|---|---|---|'
ROUNDS_HEADER = '| 轮次 | 执行时间 | 命中账号数 | 实际操作 | 备注 |'
ROUNDS_SEP = '|---|---|---|---|---|'

DEFAULT_HEADER = '\n'.join([
    '# 保底消耗操作记录',
    '',
    '> 规则：**每次开启或增幅保底消耗，都要追加一条记录**（本文件由 store.py 每轮从 baodi.db 自动导出）。',
    '> 填写规则：首次开启金额平台最低 500 元；后续上调没有固定步长限制，按模型建议增幅，只要平台不弹「最低预算值」提示即可。',
    '> 生效时间必须选 **单日生效**；生效日期必须选 **当天**。',
])

# rounds 按「自然日」编号：d=运行日，no=当日第几轮（每天从 1 重新开始，隔天清零）
ROUNDS_DDL = """
CREATE TABLE IF NOT EXISTS rounds (
  d TEXT, no INTEGER, t TEXT, hits INTEGER, actions TEXT, note TEXT,
  PRIMARY KEY (d, no)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops (
  seq INTEGER PRIMARY KEY,
  t TEXT, op_type TEXT, name TEXT, acc_id TEXT, product TEXT, report_date TEXT,
  spend REAL, spend_raw TEXT, roi REAL, roi_raw TEXT,
  amount INTEGER, amount_raw TEXT, eff_time TEXT, eff_date TEXT, result TEXT
);
CREATE INDEX IF NOT EXISTS idx_ops_acc ON ops(acc_id, seq);
""" + ROUNDS_DDL + """
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, msg TEXT, key TEXT
);
CREATE INDEX IF NOT EXISTS idx_logs_key ON logs(key, id);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS model_state (
  id INTEGER PRIMARY KEY CHECK (id=1), json TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS model_params (
  scope TEXT, skey TEXT, param TEXT, value REAL, note TEXT, updated_at TEXT,
  PRIMARY KEY (scope, skey, param)
);
CREATE TABLE IF NOT EXISTS guard_watch (
  d TEXT, acc_id TEXT, name TEXT, product TEXT,
  amount INTEGER, spend REAL, roi REAL,
  first_seen TEXT, last_seen TEXT,
  status TEXT DEFAULT 'watching',
  trigger_roi REAL, trigger_at TEXT, deleted_at TEXT, restored_at TEXT,
  cycles INTEGER DEFAULT 0, fail_n INTEGER DEFAULT 0, note TEXT,
  PRIMARY KEY (d, acc_id)
);
CREATE INDEX IF NOT EXISTS idx_gw_status ON guard_watch(d, status);
CREATE TABLE IF NOT EXISTS wallet_snapshot (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t TEXT, d TEXT, acc_id TEXT,
  shared_wallet REAL, shared_wallet_raw TEXT,
  status TEXT, message TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS idx_wallet_acc ON wallet_snapshot(acc_id, id);
CREATE TABLE IF NOT EXISTS fund_snapshot (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t TEXT, d TEXT, acc_id TEXT, name TEXT, product TEXT,
  total_avail REAL, total_avail_raw TEXT,
  status TEXT, message TEXT, source TEXT
);
CREATE INDEX IF NOT EXISTS idx_fund_acc ON fund_snapshot(acc_id, id);
"""

_initialized = False


def to_float(s):
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None


def leading_int(s):
    m = re.search(r'\d+', str(s).replace(',', ''))
    return int(m.group(0)) if m else None


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=5000')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _set_meta(c, k, v):
    c.execute('INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)', (k, v))


def _get_meta(c, k):
    row = c.execute('SELECT v FROM meta WHERE k=?', (k,)).fetchone()
    return row['v'] if row else None


def _migrate_rounds_daily(c):
    """把旧的「全局连续编号」rounds 表重建为「按自然日编号」，并按天重新编排 no。
    幂等：表里已有 d 列则直接返回。返回重排后的行数。"""
    cols = [r['name'] for r in c.execute('PRAGMA table_info(rounds)')]
    if not cols or 'd' in cols:
        return 0
    c.execute('ALTER TABLE rounds RENAME TO rounds_old')
    c.executescript(ROUNDS_DDL)
    cnt = {}
    n = 0
    for r in c.execute('SELECT no,t,hits,actions,note FROM rounds_old ORDER BY no').fetchall():
        d = (r['t'] or '')[:10]
        cnt[d] = cnt.get(d, 0) + 1
        c.execute('INSERT OR REPLACE INTO rounds (d,no,t,hits,actions,note) VALUES (?,?,?,?,?,?)',
                  (d, cnt[d], r['t'], r['hits'], r['actions'], r['note']))
        n += 1
    c.execute('DROP TABLE rounds_old')
    return n


def init_db(backfill=True):
    """建表；若 ops 为空且存在旧 md，则自动一次性回填（保证首次运行 seq/round 不归零）。
    同时把 rounds 表升级为「按自然日编号」并重排历史轮次。"""
    global _initialized
    with _conn() as c:
        c.executescript(SCHEMA)
        if backfill:
            n = c.execute('SELECT COUNT(*) AS n FROM ops').fetchone()['n']
            if n == 0:
                _backfill_into(c)
        _migrate_rounds_daily(c)
    _initialized = True


def _ensure():
    if not _initialized:
        init_db()


# ---------------- 回填 ----------------

def _backfill_into(c):
    """把旧 md / log / model_state.json 写入给定连接。ops/rounds 用主键 upsert（幂等）；
    logs / model_state 仅在空表时回填，避免覆盖运行中新增的数据。"""
    n_ops = n_rounds = n_logs = 0

    if os.path.exists(LEGACY_MD):
        text = open(LEGACY_MD, encoding='utf-8').read()
        _set_meta(c, 'header', text.split('## 一、')[0].rstrip())
        sec1 = text.split('## 二、')[0]
        for line in sec1.splitlines():
            if not re.match(r'^\|\s*\d+\s*\|', line):
                continue
            cols = [x.strip() for x in line.strip().strip('|').split('|')]
            if len(cols) < 13:
                continue
            seq = leading_int(cols[0])
            if seq is None:
                continue
            c.execute(
                'INSERT OR REPLACE INTO ops (seq,t,op_type,name,acc_id,product,report_date,'
                'spend,spend_raw,roi,roi_raw,amount,amount_raw,eff_time,eff_date,result) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (seq, cols[1], cols[2], cols[3], cols[4], cols[5], cols[6],
                 to_float(cols[7]), cols[7], to_float(cols[8]), cols[8],
                 leading_int(cols[9]), cols[9], cols[10], cols[11], cols[12]))
            n_ops += 1
        sec2 = text.split('## 二、')[1].split('## 三、')[0] if '## 二、' in text else ''
        for line in sec2.splitlines():
            if not re.match(r'^\|\s*\d+\s*\|', line):
                continue
            cols = [x.strip() for x in line.strip().strip('|').split('|')]
            if len(cols) < 5:
                continue
            no = leading_int(cols[0])
            if no is None:
                continue
            c.execute('INSERT OR REPLACE INTO rounds (d,no,t,hits,actions,note) '
                      'VALUES (?,?,?,?,?,?)',
                      ((cols[1] or '')[:10], no, cols[1], leading_int(cols[2]), cols[3], cols[4]))
            n_rounds += 1
        if '## 三、备注' in text:
            _set_meta(c, 'notes', text.split('## 三、备注', 1)[1].strip('\n'))

    if os.path.exists(LEGACY_LOG):
        if c.execute('SELECT COUNT(*) AS n FROM logs').fetchone()['n'] == 0:
            for line in open(LEGACY_LOG, encoding='utf-8', errors='replace').read().splitlines():
                if not line.strip():
                    continue
                m = re.match(r'^\[(.*?)\]\s?(.*)$', line)
                if m:
                    c.execute('INSERT INTO logs (t, msg, key) VALUES (?,?,?)',
                              (m.group(1), m.group(2), None))
                else:
                    c.execute('INSERT INTO logs (t, msg, key) VALUES (?,?,?)', ('', line, None))
                n_logs += 1

    if os.path.exists(LEGACY_STATE):
        if c.execute('SELECT COUNT(*) AS n FROM model_state').fetchone()['n'] == 0:
            try:
                data = json.load(open(LEGACY_STATE, encoding='utf-8'))
                c.execute('INSERT INTO model_state (id, json, updated_at) VALUES (1, ?, ?)',
                          (json.dumps(data, ensure_ascii=False), data.get('updated_at', '')))
            except Exception:
                pass

    return n_ops, n_rounds, n_logs


def backfill_from_legacy():
    _ensure()
    with _conn() as c:
        return _backfill_into(c)


# ---------------- 读 ----------------

def is_unwritten_fail(result):
    """判定一条操作记录是否属于「确定未写入（页面配置未发生变更）」的失败行。

    - 保存未点击 / 被前端校验拦截 / 明确标注「未写入」的 ❌ 行 → True
    - 「回显不符 / 回显超时」（且未标注「未写入」）说明保存已点击、是否落库不确定 → False
    """
    res = (result or '').strip()
    if not res.startswith('❌'):
        return False
    if '未写入' in res:
        return True
    return ('回显不符' not in res) and ('回显超时' not in res)


def last_records(day=None):
    """返回 last_by_id={acc_id:(time_datetime,type,amount,uncertain)}, last_seq, last_round。
    文件顺序=seq 升序，故最后赋值即该账号最新一条。uncertain 由保存结果派生。
    last_round 是 day（默认今天，'YYYY-MM-DD'）当日的最大轮次号——轮次按自然日编号、隔天清零。"""
    _ensure()
    day = day or datetime.date.today().strftime('%Y-%m-%d')
    last_by_id = {}
    last_seq = 0
    with _conn() as c:
        for r in c.execute('SELECT seq, t, op_type, acc_id, amount, result FROM ops ORDER BY seq'):
            t = None
            try:
                t = datetime.datetime.strptime(r['t'], '%Y-%m-%d %H:%M')
            except Exception:
                pass
            res = r['result'] or ''
            typ = r['op_type'] or ''
            if is_unwritten_fail(res):
                # 明确未写入的失败行（未点保存或被前端拒绝）：页面配置未变，不覆盖台账基准，
                # 避免把过期旧值污染成「今日已生效保底」（2026-12-14 #33 根治）。
                pass
            elif '止损监控' in typ:
                # 「监控结束」只是状态通知，页面配置未变 → 不覆盖台账基准
                pass
            else:
                uncertain = res.startswith('❌') and ('回显不符' in res or '回显超时' in res)
                # 「止损删除」后页面已无保底配置：不能把被删金额记成「今日已配置」，
                # 否则下一轮兜底 B 会误判仍有配置并据此增幅（2026-10-21 ROI 兜底）
                amt = None if '止损删除' in typ else r['amount']
                last_by_id[r['acc_id']] = (t, r['op_type'], amt, uncertain)
            if r['seq'] and r['seq'] > last_seq:
                last_seq = r['seq']
        row = c.execute('SELECT MAX(no) AS m FROM rounds WHERE d=?', (day,)).fetchone()
        last_round = row['m'] or 0
    return last_by_id, last_seq, last_round


def all_ops():
    """全量操作明细（升序），键名与看板 JS 契约一致。"""
    _ensure()
    out = []
    with _conn() as c:
        for r in c.execute('SELECT * FROM ops ORDER BY seq'):
            t = None
            try:
                t = datetime.datetime.strptime(r['t'], '%Y-%m-%d %H:%M')
            except Exception:
                pass
            out.append({
                'seq': r['seq'], 'time': r['t'], 't': t, 'type': r['op_type'],
                'name': r['name'], 'acc_id': r['acc_id'], 'product': r['product'],
                'spend': r['spend'], 'roi': r['roi'], 'amount_raw': r['amount_raw'],
                'amount': r['amount'], 'result': r['result'], 'note': r['result'],
            })
    return out


def all_rounds():
    """全量每轮摘要（升序），no 为当日序号；d 为所属自然日。"""
    _ensure()
    with _conn() as c:
        return [{'d': r['d'], 'no': r['no'], 'time': r['t'], 'hits': r['hits'],
                 'actions': r['actions'], 'note': r['note']}
                for r in c.execute('SELECT * FROM rounds ORDER BY d, no')]


# 模型训练排除名单（异常样本账号不列入训练数据，仍在台账可见，
# 但不进入模型训练样本：bootstrap / velocity / stop_loss 全线排除）。
MODEL_EXCLUDE_ACC = {'800001007', '800001008'}


def model_ops():
    """供 baodi_model 使用：跳过所有「标记…」行（人工改动/人工删除等，金额是页面值或空，非我方写入值）、
    夜窗桥接行（op_type 含「夜窗」，夜窗数据不进模型），
    并排除 MODEL_EXCLUDE_ACC 中的异常账号（误操作，不列入训练数据）。"""
    _ensure()
    ops = []
    with _conn() as c:
        for r in c.execute('SELECT * FROM ops ORDER BY seq'):
            if (r['op_type'] or '').startswith('标记'):
                continue
            if '夜窗' in (r['op_type'] or ''):
                continue
            # ROI 兜底、中台手动批量、写前同步行只作台账审计，不作模型训练样本
            typ = r['op_type'] or ''
            if ('止损' in typ) or ('恢复开启' in typ) or ('手动' in typ) or ('同步' in typ):
                continue
            # 明确未写入的失败行（未点保存/被前端拦截）不作训练样本（2026-12-14）
            if is_unwritten_fail(r['result']):
                continue
            if str(r['acc_id']) in MODEL_EXCLUDE_ACC:
                continue
            try:
                t = datetime.datetime.strptime(r['t'], '%Y-%m-%d %H:%M')
            except Exception:
                continue
            ops.append({
                'seq': r['seq'], 'time': t, 'type': r['op_type'], 'name': r['name'],
                'acc_id': r['acc_id'], 'product': r['product'], 'date': r['report_date'],
                'spend': r['spend'], 'roi': r['roi'], 'amount': r['amount'],
            })
    ops.sort(key=lambda o: (o['time'], o['seq'] or 0))
    return ops


def human_marks():
    """供 baodi_model 使用：返回每个账号「最近一次人工改动」记录里的页面金额，作为人工参考值。

    2026-10-14 用户要求：模型读取操作明细中「标记（人工改动）」行人工填入的预算金额，
    把人工设定的保底水平当作参考，向人工靠拢（人工值高于当前基准则更激进）。
    返回 {acc_id(str): {'amount':int, 'product':str, 'date':str}}；无记录返回空 dict。
    按 seq 升序扫描，后写覆盖前写，故取到的是最近一次。
    """
    _ensure()
    out = {}
    with _conn() as c:
        for r in c.execute('SELECT * FROM ops ORDER BY seq'):
            if '人工改动' not in (r['op_type'] or ''):
                continue
            if r['amount'] is None:
                continue
            out[str(r['acc_id'])] = {
                'amount': r['amount'],
                'product': r['product'] or '',
                'date': r['report_date'] or '',
            }
    return out


def get_meta(k):
    _ensure()
    with _conn() as c:
        return _get_meta(c, k)


def get_model_state():
    _ensure()
    with _conn() as c:
        row = c.execute('SELECT json FROM model_state WHERE id=1').fetchone()
    if row is None:
        return None
    try:
        return json.loads(row['json'])
    except Exception:
        return None


def latest_wallet(acc_id=None):
    """最新一条余额快照（dict）；无记录返回 None。"""
    _ensure()
    with _conn() as c:
        if acc_id:
            row = c.execute('SELECT * FROM wallet_snapshot WHERE acc_id=? ORDER BY id DESC LIMIT 1',
                            (str(acc_id),)).fetchone()
        else:
            row = c.execute('SELECT * FROM wallet_snapshot ORDER BY id DESC LIMIT 1').fetchone()
    return dict(row) if row else None


@contextmanager
def wallet_alert_state(acc_id):
    """短事务读改写预警状态，跨进程竞争时串行领取通知。"""
    _ensure()
    key = 'wallet_alert:' + str(acc_id)
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        raw = _get_meta(c, key)
        state = json.loads(raw) if raw else {}
        yield state
        _set_meta(c, key, json.dumps(state, ensure_ascii=False))


def wallet_history(acc_id=None, limit=24):
    """最近 N 条余额快照（升序），供后续预警/趋势使用。"""
    _ensure()
    with _conn() as c:
        if acc_id:
            rows = c.execute('SELECT * FROM wallet_snapshot WHERE acc_id=? ORDER BY id DESC LIMIT ?',
                             (str(acc_id), int(limit))).fetchall()
        else:
            rows = c.execute('SELECT * FROM wallet_snapshot ORDER BY id DESC LIMIT ?',
                             (int(limit),)).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------- 写 ----------------

def insert_ops(rows, preserve_seq=False):
    """原子追加操作明细（BEGIN IMMEDIATE 分配连续 seq，避免并发写入覆盖历史台账）。
    缺省字段自动补齐（兜底/夜窗生成的行没有 *_raw 文本列）。"""
    if not rows:
        return []
    _ensure()
    assigned = []
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        cur_max = int(c.execute('SELECT COALESCE(MAX(seq), 0) AS m FROM ops').fetchone()['m'])
        for raw in rows:
            r = dict(raw)
            if not preserve_seq or r.get('seq') is None:
                cur_max += 1
                r['seq'] = cur_max
            else:
                seq_v = int(r['seq'])
                if c.execute('SELECT 1 FROM ops WHERE seq=?', (seq_v,)).fetchone():
                    cur_max += 1
                    r['seq'] = cur_max
                else:
                    r['seq'] = seq_v
                    cur_max = max(cur_max, seq_v)
            if r.get('spend_raw') in (None, ''):
                r['spend_raw'] = '-' if r.get('spend') is None else ('%g' % float(r['spend']))
            if r.get('roi_raw') in (None, ''):
                r['roi_raw'] = '-' if r.get('roi') is None else ('%.3f' % float(r['roi']))
            if r.get('amount_raw') in (None, ''):
                r['amount_raw'] = '-' if r.get('amount') is None else str(int(r['amount']))
            r.setdefault('eff_time', '单日生效')
            r.setdefault('eff_date', r.get('report_date'))
            r.setdefault('name', '')
            r.setdefault('product', '')
            r.setdefault('result', '')
            c.execute(
                'INSERT INTO ops (seq,t,op_type,name,acc_id,product,report_date,'
                'spend,spend_raw,roi,roi_raw,amount,amount_raw,eff_time,eff_date,result) '
                'VALUES (:seq,:t,:op_type,:name,:acc_id,:product,:report_date,:spend,:spend_raw,'
                ':roi,:roi_raw,:amount,:amount_raw,:eff_time,:eff_date,:result)', r)
            assigned.append(r['seq'])
    return assigned


def insert_round(r):
    """原子写入轮次摘要；若同日 (d, no) 已存在则顺延至 MAX(no)+1，防止并发覆盖。"""
    _ensure()
    row = dict(r)
    with _conn() as c:
        c.execute('BEGIN IMMEDIATE')
        d = row.get('d')
        no = row.get('no')
        if no is None or c.execute('SELECT 1 FROM rounds WHERE d=? AND no=?', (d, no)).fetchone():
            cur_max = int(c.execute(
                'SELECT COALESCE(MAX(no), 0) AS m FROM rounds WHERE d=?', (d,)
            ).fetchone()['m'])
            row['no'] = cur_max + 1
        c.execute('INSERT INTO rounds (d,no,t,hits,actions,note) '
                  'VALUES (:d,:no,:t,:hits,:actions,:note)', row)
    return row['no']


def set_meta(k, v):
    _ensure()
    with _conn() as c:
        _set_meta(c, k, v)


def set_model_state(state):
    _ensure()
    with _conn() as c:
        c.execute('INSERT OR REPLACE INTO model_state (id, json, updated_at) VALUES (1, ?, ?)',
                  (json.dumps(state, ensure_ascii=False), state.get('updated_at', '')))


def insert_wallet_snapshot(row, keep=500):
    """写入一条共享钱包余额快照，并按账号保留最近 keep 条。"""
    _ensure()
    r = dict(row)
    r.setdefault('acc_id', '')
    r.setdefault('shared_wallet', None)
    r.setdefault('shared_wallet_raw', '')
    r.setdefault('status', '')
    r.setdefault('message', '')
    r.setdefault('source', '')
    with _conn() as c:
        c.execute('INSERT INTO wallet_snapshot '
                  '(t,d,acc_id,shared_wallet,shared_wallet_raw,status,message,source) '
                  'VALUES (:t,:d,:acc_id,:shared_wallet,:shared_wallet_raw,:status,:message,:source)',
                  {k: r.get(k) for k in ('t', 'd', 'acc_id', 'shared_wallet', 'shared_wallet_raw',
                                         'status', 'message', 'source')})
        c.execute('DELETE FROM wallet_snapshot WHERE acc_id=? AND id NOT IN '
                  '(SELECT id FROM wallet_snapshot WHERE acc_id=? ORDER BY id DESC LIMIT ?)',
                  (r['acc_id'], r['acc_id'], int(keep)))


# ---------------- 备款户余额（余额明细页「总可用余额」，2026-11-02）----------------

def insert_fund_snapshot(row, keep=500):
    """写入一条备款户余额快照，并按账号保留最近 keep 条。"""
    _ensure()
    r = dict(row)
    for k in ('acc_id', 'name', 'product', 'total_avail_raw', 'status', 'message', 'source'):
        r.setdefault(k, '')
    r.setdefault('total_avail', None)
    with _conn() as c:
        c.execute('INSERT INTO fund_snapshot '
                  '(t,d,acc_id,name,product,total_avail,total_avail_raw,status,message,source) '
                  'VALUES (:t,:d,:acc_id,:name,:product,:total_avail,:total_avail_raw,'
                  ':status,:message,:source)',
                  {k: r.get(k) for k in ('t', 'd', 'acc_id', 'name', 'product', 'total_avail',
                                         'total_avail_raw', 'status', 'message', 'source')})
        c.execute('DELETE FROM fund_snapshot WHERE acc_id=? AND id NOT IN '
                  '(SELECT id FROM fund_snapshot WHERE acc_id=? ORDER BY id DESC LIMIT ?)',
                  (r['acc_id'], r['acc_id'], int(keep)))


def latest_fund_map(acc_ids=None):
    """返回 {acc_id: 最新快照 dict}；acc_ids 为空时取全部有记录的账号。"""
    _ensure()
    with _conn() as c:
        if acc_ids:
            out = {}
            for a in acc_ids:
                row = c.execute('SELECT * FROM fund_snapshot WHERE acc_id=? ORDER BY id DESC LIMIT 1',
                                (str(a),)).fetchone()
                if row:
                    out[str(a)] = dict(row)
            return out
        rows = c.execute('SELECT * FROM fund_snapshot ORDER BY id DESC').fetchall()
    out = {}
    for r in rows:
        a = str(r['acc_id'])
        if a not in out:
            out[a] = dict(r)
    return out


# ---------------- 模型参数表（2026-10-01 用户新增）----------------
# 按「产品/账号」维度持久化模型的各项可调参数（如步长上限系数 cap_mul），
# 供模型每轮实时读取反馈并修正。scope='product' 时 skey=产品名，scope='account' 时 skey=账号ID。
def get_param(scope, skey, param, default=None):
    _ensure()
    with _conn() as c:
        row = c.execute('SELECT value FROM model_params WHERE scope=? AND skey=? AND param=?',
                        (scope, skey, param)).fetchone()
    return row['value'] if row else default


def set_param(scope, skey, param, value, note=None):
    _ensure()
    with _conn() as c:
        c.execute('INSERT OR REPLACE INTO model_params (scope,skey,param,value,note,updated_at) '
                  'VALUES (?,?,?,?,?,?)',
                  (scope, skey, param, float(value), note,
                   datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')))


def all_params(scope=None):
    """返回参数表全部（或指定 scope）的行，升序。"""
    _ensure()
    with _conn() as c:
        if scope:
            rows = c.execute('SELECT * FROM model_params WHERE scope=? ORDER BY skey, param',
                             (scope,)).fetchall()
        else:
            rows = c.execute('SELECT * FROM model_params ORDER BY scope, skey, param').fetchall()
        return [{'scope': r['scope'], 'skey': r['skey'], 'param': r['param'],
                 'value': r['value'], 'note': r['note'], 'updated_at': r['updated_at']}
                for r in rows]


# ---------------- 当日止损排除名单（2026-09-28 用户要求）----------------
# 保底被人工删除（止损）后，该账号当天移出自动保底名单；若之后读到保底金额回归且
# 生效日期为今天，则重新纳入，否则当天一直排除。按自然日存放，隔天自动失效。
def get_excluded(day):
    """返回该自然日被止损移出自动保底名单的账户ID集合（set）；非该日期的存量一律视为空。"""
    _ensure()
    with _conn() as c:
        raw = _get_meta(c, 'excluded')
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except Exception:
        return set()
    if data.get('d') != day:
        return set()
    return set(str(x) for x in data.get('ids', []))


def set_excluded(day, ids):
    """覆盖写入某自然日的止损排除名单。"""
    _ensure()
    data = {'d': day, 'ids': sorted(str(x) for x in ids)}
    with _conn() as c:
        _set_meta(c, 'excluded', json.dumps(data, ensure_ascii=False))


# ---------------- 保底监控注册表（2026-10-22 ROI 兜底重构）----------------

def watch_upsert(d, acc_id, name=None, product=None, amount=None, spend=None, roi=None, now=None):
    """登记/刷新「今日有保底」的账号；已存在则只更新非空字段（first_seen 保留最早）。"""
    _ensure()
    now = now or datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    acc = str(acc_id)
    with _conn() as c:
        c.execute('INSERT OR IGNORE INTO guard_watch '
                  '(d,acc_id,name,product,amount,spend,roi,first_seen,last_seen,status) '
                  'VALUES (?,?,?,?,?,?,?,?,?,?)',
                  (d, acc, name, product, amount, spend, roi, now, now, 'watching'))
        sets, args = ['last_seen=?'], [now]
        for k, v in (('name', name), ('product', product), ('amount', amount),
                     ('spend', spend), ('roi', roi)):
            if v is not None:
                sets.append('%s=?' % k)
                args.append(v)
        args += [d, acc]
        c.execute('UPDATE guard_watch SET %s WHERE d=? AND acc_id=?' % ','.join(sets), args)


def watch_touch(d, acc_id, spend=None, roi=None, now=None):
    """只刷新观测值（不会新建行）：用于报表取数，避免把无保底账号登记进来。"""
    _ensure()
    now = now or datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    sets, args = ['last_seen=?'], [now]
    for k, v in (('spend', spend), ('roi', roi)):
        if v is not None:
            sets.append('%s=?' % k)
            args.append(v)
    args += [d, str(acc_id)]
    with _conn() as c:
        c.execute('UPDATE guard_watch SET %s WHERE d=? AND acc_id=?' % ','.join(sets), args)


def watch_rows(d):
    _ensure()
    with _conn() as c:
        return [dict(r) for r in c.execute(
            'SELECT * FROM guard_watch WHERE d=? ORDER BY status, roi', (d,))]


def watch_all():
    """全量监控行（跨日期）：用于一次性迁移历史止损封顶，只读。"""
    _ensure()
    with _conn() as c:
        return [dict(r) for r in c.execute(
            'SELECT * FROM guard_watch ORDER BY d, acc_id')]


def watch_set(d, acc_id, **kw):
    _ensure()
    if not kw:
        return
    cols = ','.join('%s=?' % k for k in kw)
    with _conn() as c:
        c.execute('UPDATE guard_watch SET %s WHERE d=? AND acc_id=?' % cols,
                  list(kw.values()) + [d, str(acc_id)])


def seed_watch(d):
    """用当日台账回填监控注册表：跳过「明确未写入」失败行后，每个账号「最后一条」
    是 开启/增幅/恢复开启 且有金额的，视为今日有保底 → 单事务批量登记。"""
    _ensure()
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    n = 0
    with _conn() as c:
        rows = list(c.execute(
            'SELECT seq,op_type,name,acc_id,product,amount,spend,roi,result FROM ops '
            'WHERE report_date=? ORDER BY seq', (d,)))
        last = {}
        for r in rows:
            if is_unwritten_fail(r['result']):
                continue
            last[str(r['acc_id'])] = r
        for acc, r in last.items():
            typ = r['op_type'] or ''
            if r['amount'] is None or '删除' in typ:
                continue
            if not ('开启' in typ or '增幅' in typ):
                continue
            c.execute(
                'INSERT OR IGNORE INTO guard_watch '
                '(d,acc_id,name,product,amount,spend,roi,first_seen,last_seen,status) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (d, acc, r['name'], r['product'], r['amount'], r['spend'], r['roi'],
                 now, now, 'watching'))
            sets, args = ['last_seen=?'], [now]
            for k in ('name', 'product', 'amount', 'spend', 'roi'):
                if r[k] is not None:
                    sets.append('%s=?' % k)
                    args.append(r[k])
            args += [d, acc]
            c.execute('UPDATE guard_watch SET %s WHERE d=? AND acc_id=?' % ','.join(sets), args)
            n += 1
    return n


def append_log(msg, key=None, ts=None):
    """写一条运行日志，返回格式化后的 '[ts] msg'。"""
    _ensure()
    ts = ts or datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with _conn() as c:
        c.execute('INSERT INTO logs (t, msg, key) VALUES (?,?,?)', (ts, msg, key))
    return '[%s] %s' % (ts, msg)


def log_once(key, msg):
    """非关键信息去重：同 key 上次内容与 msg 相同则返回 None，否则入库并返回 '[ts] msg'。"""
    _ensure()
    with _conn() as c:
        row = c.execute('SELECT msg FROM logs WHERE key=? ORDER BY id DESC LIMIT 1',
                        (key,)).fetchone()
    if row is not None and row['msg'] == msg:
        return None
    return append_log(msg, key=key)


def log_tail(n=60):
    """返回最近 n 行日志，格式 '[ts] msg'，升序（旧→新）。"""
    _ensure()
    with _conn() as c:
        rows = c.execute('SELECT t, msg FROM logs ORDER BY id DESC LIMIT ?', (n,)).fetchall()
    out = []
    for r in reversed(rows):
        t = r['t'] or ''
        out.append('[%s] %s' % (t, r['msg']) if t else r['msg'])
    return out


# ---------------- 导出 markdown 报表 ----------------

def export_markdown(path=None):
    _ensure()
    path = path or LEGACY_MD
    with _conn() as c:
        header = _get_meta(c, 'header') or DEFAULT_HEADER
        notes = _get_meta(c, 'notes') or ''
        ops = c.execute('SELECT * FROM ops ORDER BY seq').fetchall()
        rounds = c.execute('SELECT * FROM rounds ORDER BY d, no').fetchall()

    lines = [header, '', '## 一、操作记录', '', OPS_HEADER, OPS_SEP]
    for r in ops:
        lines.append('| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |' % (
            r['seq'], r['t'], r['op_type'], r['name'], r['acc_id'], r['product'],
            r['report_date'], r['spend_raw'], r['roi_raw'], r['amount_raw'],
            r['eff_time'], r['eff_date'], r['result']))
    lines += ['', '## 二、每轮执行摘要', '', ROUNDS_HEADER, ROUNDS_SEP]
    for r in rounds:
        lines.append('| %s | %s | %s | %s | %s |' % (
            r['no'], r['t'], r['hits'], r['actions'], r['note']))
    lines += ['', '## 三、备注', '', notes]

    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    return path


if __name__ == '__main__':
    if '--backfill' in sys.argv:
        init_db(backfill=False)
        with _conn() as c:
            n_ops, n_rounds, n_logs = _backfill_into(c)
        _initialized = True
        print('已回填 ops=%d rounds=%d logs=%d -> %s' % (n_ops, n_rounds, n_logs, DB_FILE))
    if '--export' in sys.argv:
        print('已导出: %s' % export_markdown())
    if '--backfill' not in sys.argv and '--export' not in sys.argv:
        print(__doc__)
