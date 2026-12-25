# -*- coding: utf-8 -*-
"""手动批量保底/预检子进程入口薄壳（由 baodi.application.dispatcher 拉起）。"""
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from baodi.application.manual_batch import run_worker_cli  # noqa: E402


def main():
    job_id = None
    if '--job-id' in sys.argv:
        i = sys.argv.index('--job-id')
        if i + 1 < len(sys.argv):
            job_id = sys.argv[i + 1].strip()
    sys.exit(run_worker_cli(job_id=job_id))


if __name__ == '__main__':
    main()
