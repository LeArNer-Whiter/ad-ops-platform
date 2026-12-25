# -*- coding: utf-8 -*-
"""快手保底消耗 - 独立定时自动执行程序（不依赖 Trae 会话）

用法:
  python auto_baodi.py --login       首次登录（弹出浏览器，用户手动登录后程序自动保存登录态）
  python auto_baodi.py --open        弹出浏览器停在分析页供手动调整（如调出隐藏的 ROI 列），关闭窗口即保存
  python auto_baodi.py --once        执行一轮（自动按时间分流：夜窗 00:30-08:30 / 日窗 09:00-23:00）
  python auto_baodi.py --loop        不使用任务计划，直接在本程序内循环（每10分钟一轮）
  python auto_baodi.py --install     注册 Windows 定时任务（每天00:30开始，每10分钟一轮，至23:00）
  python auto_baodi.py --uninstall   取消 Windows 定时任务
  python auto_baodi.py --model-report 打印在线学习模型当前状态（分桶统计/回归权重/待回收）
  python auto_baodi.py --wallet [账户ID] 采集投放页右上角共享钱包余额并写入看板快照
                                       （不填账户ID时用 config.WALLET_ACCOUNT_ID）
  python auto_baodi.py --fund [ID,ID]  采集「余额明细」页指定账户的总可用余额（备款户）
                                       （不填时用 config.FUND_ACCOUNTS）

写入授权（2026-10-02 精简为纯全自动）:
  按规则直接写入，且**每次写入都输出详细日志**（账号ID/名称/产品、原值→目标值、判定依据、
  模型 ΔB 与理由、提交结果）。这是 2026-09-28 用户在事故修复后明确要求的运行形态。
  已移除 confirm（只看不写）模式；如需强制指定某账号的写入金额：
    python auto_baodi.py --once --set 800001003=520       该账号金额锁定 520
规则口径与 .trae/skills/kuaishou-baodi-consumption/SKILL.md 一致；
增幅幅度由 baodi.model 的在线学习模型给出（分桶决策 + 回归趋势修正 + 反馈学习循环）；
操作记录/每轮摘要/运行日志/模型状态统一存入 baodi.db（SQLite，见 baodi/store.py），
每轮再由 baodi.store.export_markdown() 把台账导出为 保底消耗操作记录.md（报表用途）。

代码结构（2026-12-08 按功能域分包）:
  core/paths.py        全局路径（数据/日志/产物/静态资源）
  baodi/               保底消耗域（config/browser/pages/form/submit/decide/execute/day/night/cycle）
  baodi/store.py       保底台账（baodi.db）
  baodi/night_store.py 夜窗独立库（baodi_night.db）
  baodi/model/         在线学习模型
  baodi/guard/         ROI 兜底
  transfer/            转账域（auto/batch/finance/lock/template/control/stores/jobs）
  console/             看板域（server/guarantee_data/transfer_data/http/data_report/static）
  integrations/touniu.py 外部账户平台只读查询
  tools/               独立运维/调试工具
"""
import re
import sys
import time
import json
import datetime

from baodi import model as baodi_model
from baodi import config, diagnostics, fund, scheduler, wallet
from baodi.browser import do_login, open_manual
from baodi.cycle import in_day_window, run_cycle
from baodi.day import run_once
from baodi.logger import log, log_once
from baodi.night import in_night_window, run_night

BASE = config.BASE
CONFIG = config.CONFIG
DAY_CAP_MIN, DAY_CAP_MAX = config.DAY_CAP_MIN, config.DAY_CAP_MAX
day_cap = config.day_cap
PIN_TARGETS = config.PIN_TARGETS

__all__ = ['BASE', 'CONFIG', 'DAY_CAP_MIN', 'DAY_CAP_MAX', 'PIN_TARGETS', 'day_cap',
           'loop', 'run_once', 'run_night', 'run_cycle', 'in_day_window',
           'in_night_window', 'do_login', 'open_manual', 'log', 'log_once']


def loop():
    log('内置循环模式启动（每%d分钟一轮；窗口 00:30-08:30 + 09:00-23:00，入口按时间分流）'
        % CONFIG['check_minutes'])
    while True:
        now = datetime.datetime.now()
        if not (in_night_window(now) or in_day_window(now)):
            log('已离开运行窗口（夜窗 00:30-08:30 / 日窗 09:00-23:00），结束')
            return
        run_cycle()
        time.sleep(CONFIG['check_minutes'] * 60)


if __name__ == '__main__':
    if '--probe-guarantee' in sys.argv:
        i = sys.argv.index('--probe-guarantee')
        if i + 1 < len(sys.argv):
            out = diagnostics.probe_guarantee_page(sys.argv[i + 1].strip())
            if out:
                print(out)
        else:
            print('用法: python auto_baodi.py --probe-guarantee <账户ID>')
        sys.exit(0)
    if '--probe-delete' in sys.argv:
        i = sys.argv.index('--probe-delete')
        if i + 1 < len(sys.argv):
            diagnostics.probe_delete_ui(sys.argv[i + 1].strip())
        else:
            print('用法: python auto_baodi.py --probe-delete <账户ID>')
        sys.exit(0)
    if '--login' in sys.argv:
        sys.exit(0 if do_login() else 1)
    elif '--wallet' in sys.argv:
        i = sys.argv.index('--wallet')
        acc = sys.argv[i + 1].strip() if (
            i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith('--')) else None
        snap = wallet.collect_standalone(acc)
        print(json.dumps(snap, ensure_ascii=False))
        sys.exit(0 if snap.get('status') == 'ok' else 1)
    elif '--fund' in sys.argv:
        i = sys.argv.index('--fund')
        raw = sys.argv[i + 1] if (
            i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith('--')) else ''
        accs = None
        if raw:
            ids = [x for x in re.split(r'[,;，；\s]+', raw) if x.strip()]
            accs = [(x.strip(), '') for x in ids]
        snaps = fund.collect_standalone(accs)
        print(json.dumps(snaps, ensure_ascii=False))
        sys.exit(0 if any(s.get('status') == 'ok' for s in snaps) else 1)
    elif '--once' in sys.argv or '--loop' in sys.argv:
        for i, a in enumerate(sys.argv):
            if a == '--set' and i + 1 < len(sys.argv):
                k, _, v = sys.argv[i + 1].partition('=')
                if k.strip().isdigit() and v.strip().isdigit():
                    PIN_TARGETS[k.strip()] = int(v.strip())
        auth = '全自动（按规则直接写入，输出详细日志）'
        if PIN_TARGETS:
            auth += '；--set %s' % PIN_TARGETS
        log_once('写入授权：', '写入授权：%s' % auth)
        if '--loop' in sys.argv:
            loop()
        else:
            run_cycle()
    elif '--open' in sys.argv:
        sys.exit(0 if open_manual() else 1)
    elif '--install' in sys.argv:
        sys.exit(0 if scheduler.install_task() else 1)
    elif '--uninstall' in sys.argv:
        scheduler.uninstall_task()
    elif '--model-report' in sys.argv:
        config.load_active_strategy()
        m = baodi_model.BaodiModel(roi_min=CONFIG['roi_min_inc'],
                                   special_products=config.SPECIAL_PRODUCTS)
        print(m.summary())
    else:
        print(__doc__)
