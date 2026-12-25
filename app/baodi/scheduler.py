# -*- coding: utf-8 -*-
"""Windows 计划任务安装/卸载。"""
import os
import sys
import subprocess

from .config import BASE, CREATE_NO_WINDOW, NIGHT_TASK, TASK_NAME
from . import config
from .logger import log

def install_task():
    # 用 pythonw.exe 静默运行，避免每次触发弹出控制台窗口（日志仍写入 auto_baodi.log）
    py = sys.executable
    pyw = os.path.join(os.path.dirname(py), 'pythonw.exe')
    if not os.path.exists(pyw):
        pyw = py
    script = os.path.join(BASE, 'auto_baodi.py')
    rep_min = int(config.CONFIG['check_minutes'])
    # 2026-10-22：触发窗口与运行窗口解耦 —— 00:30 起、每 10 分钟、持续 23.5 小时（到 24:00），
    # 覆盖夜窗 00:30-08:30、日窗 09:00-23:00，以及 23:00 之后的「仅兜底」时段。
    ps = r"""
$ErrorActionPreference='Stop'
$action = New-ScheduledTaskAction -Execute '%s' -Argument '"%s" --once' -WorkingDirectory '%s'
$trigger = New-ScheduledTaskTrigger -Daily -At 00:30
$class = Get-CimClass -ClassName MSFT_TaskRepetitionPattern -Namespace Root/Microsoft/Windows/TaskScheduler
$rep = New-CimInstance -CimClass $class -ClientOnly
$rep.Interval = 'PT%dM'
$rep.Duration = 'PT23H30M'
$trigger.Repetition = $rep
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20)
Register-ScheduledTask -TaskName '%s' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Unregister-ScheduledTask -TaskName '%s' -Confirm:$false -ErrorAction SilentlyContinue
Write-Output 'TASK_INSTALLED'
""" % (pyw, script, BASE, rep_min, TASK_NAME, NIGHT_TASK)
    r = subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True,
                       text=True, creationflags=CREATE_NO_WINDOW)
    log('检测频率 PT%dM（观察基线%d分钟），执行器 %s（静默无窗口）；窗口 夜窗 00:30-08:30 / 日窗 09:00-23:00 / 仅兜底按触发窗口（含 23:00-24:00）'
        % (rep_min, rep_min, os.path.basename(pyw)))
    log(r.stdout.strip() or r.stderr.strip())
    return r.returncode == 0 and 'TASK_INSTALLED' in r.stdout


def uninstall_task():
    ps = "Unregister-ScheduledTask -TaskName '%s' -Confirm:$false; Write-Output 'TASK_REMOVED'" % TASK_NAME
    r = subprocess.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True,
                       text=True, creationflags=CREATE_NO_WINDOW)
    log(r.stdout.strip() or r.stderr.strip())
