# -*- coding: utf-8 -*-
"""运营控制台自动化回归测试套件（零外部依赖，支持 `python -m unittest discover -s tests`）。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, 'app')
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
