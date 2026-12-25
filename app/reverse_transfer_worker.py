# -*- coding: utf-8 -*-
"""反向转账 worker 入口（实现见 transfer/jobs/reverse_worker.py）。

保留本文件是为了不改变 reverse_service 的子进程启动路径。
"""
import sys

from transfer.jobs.reverse_worker import cli

if __name__ == '__main__':
    sys.exit(cli())
