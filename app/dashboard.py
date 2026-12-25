# -*- coding: utf-8 -*-
"""运营控制台入口（实现见 console/server.py）。

用法：
  python app/dashboard.py --demo                    # 一键启动零外网离线演示模式
  python app/dashboard.py --host 127.0.0.1 --port 8770
"""
import os
import sys

# 离线演示模式默认隔离数据目录到 data/demo/，避免污染其他本地数据库
if '--demo' in sys.argv and not os.environ.get('KS_DATA_DIR'):
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.environ['KS_DATA_DIR'] = os.path.join(_root, 'data', 'demo')

from console.server import main  # noqa: E402

if __name__ == '__main__':
    main()
