# -*- coding: utf-8 -*-
"""手动转账 worker 入口（实现见 transfer/jobs/manual_worker.py）。

保留本文件是为了不改变 manual_service 的子进程启动路径。
"""
import sys

from transfer.jobs.manual_worker import cli

if __name__ == '__main__':
    sys.exit(cli())
