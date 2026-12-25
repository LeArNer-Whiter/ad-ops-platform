# -*- coding: utf-8 -*-
"""本地转发代理入口（实现见 tools/local_proxy.py）。

保留本文件是为了不改变 KuaishouLocalProxy 计划任务的启动路径。
"""
from tools.local_proxy import main

if __name__ == '__main__':
    main()
