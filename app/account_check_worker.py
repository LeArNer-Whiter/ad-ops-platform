# -*- coding: utf-8 -*-
"""账户预检后台 worker 入口薄壳（实现见 transfer/jobs/check_worker.py）。"""
import argparse
import sys

from transfer.jobs.check_worker import main

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--job-id', required=True)
    args = parser.parse_args()
    sys.exit(main(args.job_id))
